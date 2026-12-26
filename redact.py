#!/usr/bin/env python3
"""Redact secrets from text, and scan files for them.

redact(text) replaces every recognized secret with '[REDACTED:<kind>]' and
leaves all other text byte for byte. `python3 redact.py --scan PATH...` walks
files and directories read-only and reports which files contain findings,
never the findings themselves.
"""

import argparse
import os
import re
import sys

_PLACEHOLDER = "[REDACTED:{}]"
_MIN_VALUE = 8

# Every pattern uses bounded quantifiers only. On adversarial input
# ('eyJ-' * 80000, 'sk-' * 100000, 'password=' * 40000, an unterminated PEM
# block, 'Bearer ' * 50000) each candidate start costs a bounded amount of
# work, so redacting is linear in the input length: no nested or overlapping
# repeats, and the remainder of the text is never rescanned from every start.

# The label is optional: PKCS#8 uses 'BEGIN PRIVATE KEY' with no label. The
# body stays bounded so an unterminated block still costs bounded work per
# start position. The header alone is a finding for a caller that only reports
# what it sees; redacting a key needs the whole block.
_PEM_HEADER = r"-----BEGIN (?P<label>[A-Z0-9 ]*)PRIVATE KEY-----"
_PEM = re.compile(
    _PEM_HEADER
    + r"[A-Za-z0-9+/=\s]{0,16384}"
    + r"-----END (?P=label)PRIVATE KEY-----"
)
# A real JWT header starts with '{"', so the 4th base64 char after 'eyJ' is
# always alphanumeric; requiring one keeps 'eyJ-' repeated input from ever
# entering the bounded segment quantifiers. The caps are sized by the longest
# segment a real token carries, not the shortest: an RS256 header with a 'kid'
# runs to about 100 base64 characters and a claim set passes 1024, so a tighter
# cap stops matching in the middle of the token and leaves the token itself in
# the text. Bounded they stay, so each start position still costs bounded work.
_JWT = re.compile(
    r"eyJ[A-Za-z0-9][A-Za-z0-9_-]{0,1023}"
    r"\.[A-Za-z0-9_-]{1,4095}"
    r"\.[A-Za-z0-9_-]{1,1023}"
)
_ANTHROPIC_KEY = re.compile(r"sk-ant-[A-Za-z0-9_-]{16,256}")
# 'sk-' must not be preceded by a letter or a digit, so ordinary words like
# 'task-2026-...' or 'risk-...' are not mistaken for a key -- but the guard
# looks only for letters and digits, so '_sk-...' and '-sk-...' are keys and
# stay caught ('_' is itself a word character, '-' is not). The body floor
# stays at 16 characters: these are the patterns
# the cockpit's apply and push scans refuse (see SECRET_PATTERNS), so every
# character of floor a pattern gains is a token those scans stop refusing.
_OPENAI_KEY = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,255}")
# Same 16-character floor, for the same reason: 'ghp_short' is not a token, but
# a 16 to 29 character body is one the older diff scan already refused.
_GITHUB_TOKEN = re.compile(r"gh[pousr]_[A-Za-z0-9]{16,255}")
_GITHUB_PAT = re.compile(r"github_pat_[A-Za-z0-9_]{20,100}")
# No leading \b: a key glued to a preceding character ('xAKIA...') is still a
# key, and the 16 uppercase characters are what make the shape. The trailing
# guard refuses only a longer run of them, so 'AKIA123' stays benign.
_AWS_KEY_ID = re.compile(r"AKIA[A-Z0-9]{16}(?![A-Z0-9])")
# A trailing \b will not do here: '-' is not a word character, so a
# 39-character key whose last character is one would fail the boundary and slip
# through. The guard refuses a longer run of key characters instead, so a key
# whose last character is '_' is refused the same way.
_GOOGLE_API_KEY = re.compile(r"\bAIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")
_SLACK_TOKEN = re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,100}")
_BEARER = re.compile(
    r"""(?P<prefix>authorization\s*:\s*bearer\s+)(?P<token>[^\s"']+)""",
    re.IGNORECASE,
)
# key=value and JSON-style assignments. The key is a sensitive word, or a name
# ending in _TOKEN/_KEY/_SECRET. The value may sit on the next line
# ('"password":\n  "..."') and may contain brackets. An unquoted value that is
# code (contains '(') is not a secret and is left alone.
_ASSIGNMENT = re.compile(
    r"""(?P<key>\b(?:api_?key|secret|token|password|passwd)\b|(?<=_)(?:token|key|secret)\b)"""
    r"""(?P<sep>["']?\s*[:=]\s*)"""
    r"""(?P<value>"[^"\n]{1,512}"|'[^'\n]{1,512}'|[^\s"']+)""",
    re.IGNORECASE,
)

_SIMPLE = (
    (_PEM, "private-key"),
    (_JWT, "jwt"),
    (_ANTHROPIC_KEY, "anthropic-key"),
    (_OPENAI_KEY, "openai-key"),
    (_GITHUB_TOKEN, "github-token"),
    (_GITHUB_PAT, "github-token"),
    (_AWS_KEY_ID, "aws-access-key-id"),
    (_GOOGLE_API_KEY, "google-api-key"),
    (_SLACK_TOKEN, "slack-token"),
)

#: The shapes a secret is recognizable by on its own, as ``(kind, pattern)``
#: pairs: ``_SIMPLE`` reordered, plus the bare PEM header -- a caller that only
#: reports what it sees flags a key still being pasted, before its block is
#: complete. A caller that must *refuse* text rather than rewrite it (the
#: cockpit's apply and push diff scans) matches these same patterns, so a shape
#: added here can never be caught by the redactor and missed by the scan. The
#: contextual forms are deliberately absent: without :func:`_assignment_repl`'s
#: code check, an ordinary ``api_key = settings.api_key`` line would read as a
#: secret. Every floor and cap above is therefore part of that scan's coverage
#: too: tightening one narrows what a push is allowed to land, not only what a
#: log line shows.
SECRET_PATTERNS = tuple((kind, pattern) for pattern, kind in _SIMPLE) + (
    ("private-key", re.compile(_PEM_HEADER)),
)


def _assignment_repl(match, kinds):
    value = match.group("value")
    if value[0] in "\"'":
        if len(value) - 2 < _MIN_VALUE:
            return match.group(0)
    elif len(value) < _MIN_VALUE or "(" in value:
        return match.group(0)
    kinds.append("assignment")
    return match.group("key") + match.group("sep") + _PLACEHOLDER.format("assignment")


def _bearer_repl(match, kinds):
    if len(match.group("token")) < _MIN_VALUE:
        return match.group(0)
    kinds.append("bearer-token")
    return match.group("prefix") + _PLACEHOLDER.format("bearer-token")


# A log line is short by construction: the live agents panel and the log
# modal show tails, never a whole transcript.
LOG_LINE_CHARS = 400
LOG_LINES_MAX = 200
# Control characters a terminal would obey (cursor moves, bell, screen
# switches) but a human never wants to read. Tabs and newlines are handled
# separately, so a line can never carry a line break of its own. The C1 range
# (including the 8-bit CSI, \x9b) goes too: a terminal obeys those as well.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]")
# A whole ANSI control sequence, not only its ESC: dropping the ESC of
# '\x1b[31m' would leave the parameter bytes '[31m' behind as readable text.
_ANSI_CSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def sanitize_line(text, limit=LOG_LINE_CHARS):
    """One log line that can never carry a secret or a terminal escape.

    Every ANSI control sequence and every control character is dropped (``ESC``
    and its parameters included, and the C1 controls too, so a child's coloured
    output cannot move the cursor of whatever reads the line), every run of
    whitespace -- tabs and newlines too -- becomes one space, a recognized
    secret becomes ``[REDACTED:<kind>]`` and the result is capped at ``limit``
    characters, its last three being the ellipsis. ``None`` renders as ``""``.
    """
    if text is None:
        return ""
    line = _ANSI_CSI.sub("", str(text).replace("\t", " "))
    line = _CONTROL_CHARS.sub("", line)
    line = " ".join(line.split())
    line = redact(line)
    if limit is not None and limit > 0:
        limit = int(limit)
        if len(line) > limit:
            if limit <= 3:
                # Too narrow for an ellipsis: the cap still holds.
                line = line[:limit]
            else:
                line = line[: limit - 3] + "..."
    return line


def sanitize_lines(lines, max_lines=LOG_LINES_MAX, limit=LOG_LINE_CHARS):
    """The last ``max_lines`` of ``lines``, each sanitized, empty ones dropped.

    A ``str`` is split on its own newlines first, so a caller that already
    holds a blob can hand it over unchanged; every resulting line is then
    sanitized on its own and the empty ones are dropped.
    """
    if isinstance(lines, str):
        lines = lines.splitlines()
    kept = []
    for line in lines or []:
        clean = sanitize_line(line, limit)
        if clean:
            kept.append(clean)
    if max_lines is not None and max_lines > 0:
        kept = kept[-int(max_lines):]
    return kept


def find_secrets(text):
    """Return (redacted text, list of kinds), one entry per match."""
    kinds = []
    out = text
    for pattern, kind in _SIMPLE:
        def repl(match, kind=kind, kinds=kinds):
            kinds.append(kind)
            return _PLACEHOLDER.format(kind)
        out = pattern.subn(repl, out)[0]
    out = _BEARER.subn(lambda m: _bearer_repl(m, kinds), out)[0]
    out = _ASSIGNMENT.subn(lambda m: _assignment_repl(m, kinds), out)[0]
    return out, kinds


def redact(text: str) -> str:
    """Replace secrets with '[REDACTED:<kind>]'; all other text is unchanged."""
    return find_secrets(text)[0]


def _iter_paths(paths):
    for path in paths:
        if os.path.isdir(path):
            for root, _dirs, files in os.walk(path):
                for name in sorted(files):
                    yield os.path.join(root, name)
        elif os.path.exists(path):
            yield path
        else:
            print(f"redact.py: no such path: {path}", file=sys.stderr)


def scan(paths):
    """Print one line per file that has findings. Return the number of hits."""
    hits = 0
    for path in _iter_paths(paths):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError as error:
            print(f"redact.py: cannot read {path}: {error.strerror}", file=sys.stderr)
            continue
        _redacted, kinds = find_secrets(text)
        if kinds:
            hits += 1
            print(f"{path}: {len(kinds)} finding(s) ({', '.join(sorted(set(kinds)))})")
    return hits


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan", nargs="+", metavar="PATH",
                        help="files or directories to scan (read-only)")
    args = parser.parse_args(argv)
    if not args.scan:
        parser.error("nothing to scan; pass --scan PATH...")
    return 1 if scan(args.scan) else 0


if __name__ == "__main__":
    sys.exit(main())
