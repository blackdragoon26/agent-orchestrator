"""Subprocess wrapper around the Vibe CLI for the cockpit server.

Threat model: the prompt we hand to vibe is user input from the TUI, so the
argv is always a list (never a shell string), the process runs in its own
session with stdin closed, and on our side a timeout kills the whole process
group. stdout/stderr are captured as text but never logged whole — only short
tails, and never a token. Stdlib only.

stdout is read as it arrives (``--output streaming``: one JSON entry per
line, see ``parse_entries``), so the server can count steps live while the
turn runs. A single JSON array of entries — what ``--output json`` prints, and
what the test stubs write — is still understood.

The usage the run reports is read twice over: ``new_tokens`` says how much it
really spent fresh (output plus input that was NOT served from the prompt cache),
which is what the caller's runaway guard charges, while ``cached_usage`` reports
the cache read beside it so nothing is hidden. A cached prompt read is re-sent on
every tool turn of a long turn and costs a fraction, so charging it would end a
healthy turn that had barely begun.
"""

import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time

TAIL_CHARS = 400
KILL_GRACE = 5.0
STOPPED_EXIT_CODES = (3,)
STOPPED_SIGNALS = (signal.SIGTERM, signal.SIGINT)
# Entry types that are one step of the agent's loop: a model call's reasoning,
# one tool effect, one callback. An assistant message is a step too.
STEP_ENTRY_TYPES = ("reasoning", "effect", "callback")
# TurnResult.stop_reason values that mean "vibe stopped because it hit a
# per-subprocess chunk limit, not because the work is finished": the message
# may be continued silently.
CHUNK_STOP_REASONS = frozenset({"turn_limit", "token_limit", "price_limit",
                                "deadline", "length", "limit"})
# The export's error.code for a prompt that no longer fits the model window.
CONTEXT_ERROR_CODE = "context_too_long"
# Phrases that mean the same thing when a provider reports it in
# error.message or on stderr instead of as a structured code.
CONTEXT_PHRASES = ("context_too_long", "context too long", "context length",
                   "context window", "maximum context", "prompt is too long",
                   "prompt too long", "too many tokens")
PREVIEW_CHARS = 4000


class ProviderUnavailableError(Exception):
    """The provider cannot serve this turn at all: its CLI is not installed,
    it is signed out, it answered 429 / RESOURCE_EXHAUSTED, or the plan's quota
    is gone. Every session runner in the cockpit raises this one error (the
    Vibe-backed runner inherits it too), so the chat engine can answer it the
    same way wherever it comes from: fall back to Mistral for this turn and say
    so in plain words.

    `provider` names the one that is unavailable and `message` is one safe
    line (never a token, never a URL).
    """

    def __init__(self, provider, message, raw=None):
        super().__init__(message)
        self.provider = str(provider)
        self.message = " ".join(str(message).split())
        self.raw = raw


class VibeFailure(ProviderUnavailableError):
    """The turn failed before producing a usable reply. `message` is sent to
    the client as the failure body; `raw` (a stdout/stderr tail) is for the
    server log only and is never returned to the client.

    It is a ProviderUnavailableError, which is what makes the chat engine's
    automatic Mistral fallback fire when the boss is configured on a
    non-Mistral Vibe model (deepseek, glm) and the turn cannot be served.
    """

    def __init__(self, message, raw=None, provider="vibe"):
        super().__init__(provider, message, raw=raw)


# Phrases that mean "this provider will not serve another call right now" when
# they turn up in a CLI's status line or on stderr. The chat and the worker
# paths both treat them as a fallback trigger rather than a failed turn.
QUOTA_PHRASES = ("resource_exhausted", "resource exhausted",
                 "quota", "rate limit", "rate_limit", "rate-limited",
                 "too many requests", "usage limit", "usage_limit",
                 "usage is used up", "exhausted your capacity",
                 "insufficient credits", "out of credits", "exceeded your")
QUOTA_PATTERNS = (
    re.compile(r"\b(?:hit|reached)\s+your\s+(?:[\w -]{1,30}\s+)?limit\b"),
    re.compile(r"\blimit\s+will\s+reset\b"),
    re.compile(r"\bexhausted\s+your\s+(?:[\w -]{1,20}\s+)?(?:capacity|quota|usage|credits)\b"),
)
AUTH_PHRASES = ("unauthorized", "unauthenticated", "not signed in",
                "signed out", "login required", "please log in",
                "auth failed", "authentication failed", "invalid api key",
                "missing credentials", "permission denied", "forbidden")
# The HTTP status that means "too many requests" is matched as a standalone
# number: a log line that merely contains those digits ("indexed 1429 files")
# says nothing about the provider's quota.
STATUS_CODE_PATTERNS = (re.compile(r"(?<!\d)429(?!\d)"),)


def looks_provider_unavailable(text):
    """True when ``text`` says the provider is out of quota or signed out."""
    haystack = (text or "").lower()
    if not haystack:
        return False
    for pattern in STATUS_CODE_PATTERNS + QUOTA_PATTERNS:
        if pattern.search(haystack):
            return True
    for phrase in QUOTA_PHRASES + AUTH_PHRASES:
        if phrase in haystack:
            return True
    return False


class ConfirmWaits:
    """How long each conversation has been waiting on a human ``y``/``n``.

    The boss's admin actions block the turn's tool call while a plain-words
    card is pending (up to the card's TTL, an hour by default). That time is
    the human thinking, not the agent working, so it must not count against
    the message's runaway guard and must not trip the per-run hard kill. The
    board, the chat engine and the runner all share one of these, so a wait
    that starts in one place is seen everywhere.

    ``clock`` is the caller's own clock: the engine measures its guard in
    ``time.time``, so the waits do too, and tests drive both with one fake.
    """

    def __init__(self, clock=time.time):
        self._lock = threading.Lock()
        self._clock = clock
        self._open = {}
        self._closed = {}

    def begin(self, key):
        """A card just appeared: the conversation starts waiting."""
        key = str(key)
        with self._lock:
            self._open.setdefault(key, self._clock())

    def end(self, key):
        """The card was answered or expired: bank the time it stayed pending."""
        key = str(key)
        with self._lock:
            started = self._open.pop(key, None)
            if started is not None:
                self._closed[key] = self._closed.get(key, 0.0) + max(
                    0.0, self._clock() - started)

    def waiting(self, key):
        """True while a card of this conversation is still pending."""
        with self._lock:
            return str(key) in self._open

    def paused(self, key):
        """Seconds this conversation has spent waiting on a human so far."""
        key = str(key)
        with self._lock:
            total = self._closed.get(key, 0.0)
            started = self._open.get(key)
            if started is not None:
                total += max(0.0, self._clock() - started)
            return max(0.0, total)

    def forget(self, key):
        """Drop a conversation's waits: the turn that owned them is over."""
        key = str(key)
        with self._lock:
            self._open.pop(key, None)
            self._closed.pop(key, None)


class TurnResult:
    """One finished vibe subprocess run.

    ``reply`` is the assistant text the run produced ("" when it produced
    none), ``stopped`` says it ended on a limit rather than finishing,
    ``stop_reason`` names that limit ("turn_limit", "token_limit", "length",
    "deadline", "limit", "timeout", "interrupted", ...), ``context_too_long``
    marks a prompt-too-long failure, ``usage`` is export.json's usage dict (or
    None) and ``steps`` counts the step entries the run streamed.
    """

    def __init__(self, reply, stopped, usage, stop_reason=None,
                 context_too_long=False, steps=0):
        self.reply = reply
        self.stopped = stopped
        self.usage = usage
        self.stop_reason = stop_reason
        self.context_too_long = bool(context_too_long)
        self.steps = int(steps)

    def __repr__(self):
        return ("TurnResult(reply=%r, stopped=%r, stop_reason=%r, steps=%d)"
                % (tail(self.reply or "", 40), self.stopped, self.stop_reason,
                   self.steps))


def tail(text, limit=TAIL_CHARS):
    """The last `limit` characters of text, for logs and error messages."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def last_stderr_line(stderr):
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def entry_text(entry):
    """The joined text blocks of one message entry ("" when it has none)."""
    parts = []
    content = entry.get("content") if isinstance(entry, dict) else None
    if isinstance(content, list):
        for part in content:
            if (isinstance(part, dict) and part.get("type") == "text"
                    and isinstance(part.get("text"), str)):
                parts.append(part["text"])
    return "".join(parts)


def is_step_entry(entry):
    """True for one real step of the agent's loop (not the user's message)."""
    if not isinstance(entry, dict):
        return False
    kind = entry.get("type")
    if kind in STEP_ENTRY_TYPES:
        return True
    return kind == "message" and entry.get("role") == "assistant"


def reply_from_entries(entries):
    """The joined text of the last assistant message entry, or None when the
    output holds no assistant message at all."""
    reply = None
    for entry in entries or []:
        if (isinstance(entry, dict) and entry.get("type") == "message"
                and entry.get("role") == "assistant"):
            reply = entry_text(entry)
    return reply


def parse_entries(stdout_text):
    """Parse vibe's stdout into a list of conversation entries.

    Two shapes are understood: the ``--output json`` array (one JSON document
    for the whole run) and ``--output streaming`` (one JSON entry per line, as
    printed by Vibe 3.2.3). A repeated entry id keeps its place and its last
    version, so a live-updated entry is never counted twice. Raises ValueError
    when the text is neither.
    """
    text = (stdout_text or "").strip()
    if not text:
        raise ValueError("empty stdout")
    try:
        doc = json.loads(text)
    except ValueError:
        doc = None
    if isinstance(doc, list):
        return [entry for entry in doc if isinstance(entry, dict)]
    if isinstance(doc, dict):
        return [doc]
    entries = []
    positions = {}
    seen_line = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            raise ValueError("stdout line is not JSON: %s" % tail(line, 80)) from None
        seen_line = True
        if not isinstance(entry, dict):
            raise ValueError("stdout line is not a JSON object")
        key = entry.get("id")
        if isinstance(key, str) and key in positions:
            entries[positions[key]] = entry
        else:
            if isinstance(key, str):
                positions[key] = len(entries)
            entries.append(entry)
    if not seen_line:
        raise ValueError("stdout is not JSON")
    return entries


def parse_reply(stdout_text):
    """Extract the assistant reply from vibe's headless output: the joined
    text of the last entry with type == "message" and role == "assistant".
    Raises ValueError when the output holds no such entry."""
    reply = reply_from_entries(parse_entries(stdout_text))
    if reply is None:
        raise ValueError("no assistant message entry in the output")
    return reply


def read_export(output_dir):
    """The fields of <output_dir>/export.json the server uses, or {} when the
    file is missing or unreadable: {usage, outcome, error_code,
    error_message, steps}. ``usage`` is None unless it is the full
    {input_tokens, output_tokens, total_tokens} trio; the cache figures the
    provider states are carried beside it (see cached_usage) so the guard can
    discount cached prompt reads while the usage strip still reports them."""
    try:
        with open(os.path.join(str(output_dir), "export.json"), "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    result = {"usage": None, "outcome": None, "error_code": None,
              "error_message": None, "steps": None}
    usage = doc.get("usage")
    if isinstance(usage, dict):
        clean = {}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                clean = None
                break
            clean[key] = int(value)
        if clean is not None:
            # Only the cache figures the provider really stated: a plain export
            # keeps exactly the trio it always did.
            clean.update(_stated_cache(usage))
        result["usage"] = clean
    outcome = doc.get("outcome")
    if isinstance(outcome, str) and outcome:
        result["outcome"] = outcome
    error = doc.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and code:
            result["error_code"] = code
        message = error.get("message")
        if isinstance(message, str) and message:
            result["error_message"] = message
    steps = doc.get("steps")
    if isinstance(steps, int) and not isinstance(steps, bool) and steps > 0:
        result["steps"] = steps
    return result


# Where a usage block may state how much of the prompt came from the provider's
# cache. Two families, told apart by what the figure means for the prompt count
# beside it: a *details* figure (OpenAI/Mistral shapes, and Vibe's own
# normalised `cached_tokens`) is a SUBSET of the prompt count, while a bare
# `cache_read_*` figure (Anthropic's shape) is a SEPARATE counter the prompt
# count already excludes.
CACHED_SUBSET_PATHS = (("cached_tokens",), ("cached_input_tokens",),
                       ("prompt_tokens_details", "cached_tokens"),
                       ("input_tokens_details", "cached_tokens"))
CACHED_SEPARATE_PATHS = (("cache_read_input_tokens",), ("cache_read_tokens",))
# The top-level spellings a cleaned usage dict carries forward, and the nested
# detail dict each of them may hide a cached figure in.
_CACHE_SCALARS = ("cached_tokens", "cached_input_tokens",
                  "cache_read_input_tokens", "cache_read_tokens")
_CACHE_DETAILS = ("prompt_tokens_details", "input_tokens_details")


def _stated_cache(usage):
    """The cache figures one raw usage block really states, ready to be carried
    in a cleaned usage dict: a top-level ``cached_tokens`` style count and/or a
    ``prompt_tokens_details`` style dict holding one. Empty when it states none.
    """
    stated = {}
    for key in _CACHE_SCALARS:
        value = usage.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value >= 0:
            stated[key] = int(value)
    for key in _CACHE_DETAILS:
        details = usage.get(key)
        if not isinstance(details, dict):
            continue
        cached = details.get("cached_tokens")
        if isinstance(cached, bool):
            continue
        if isinstance(cached, (int, float)) and cached >= 0:
            stated[key] = {"cached_tokens": int(cached)}
    return stated


def _cached_from(usage, paths):
    """The largest readable cache figure among ``paths`` (a stated zero counts
    and stays 0), or None when the block states no readable figure at all."""
    found = None
    for path in paths:
        value = usage
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
            if value is None:
                break
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        # Two spellings of one figure never disagree; the larger keeps a partial
        # one from charging tokens that really were cached.
        found = max(found or 0, int(value))
    return found


def cached_usage(usage):
    """How many of one usage dict's prompt tokens came from the provider's
    cache, or None when it states no cache figure at all."""
    subset = _cached_from(usage, CACHED_SUBSET_PATHS)
    separate = _cached_from(usage, CACHED_SEPARATE_PATHS)
    if subset is None or separate is None:
        return subset if separate is None else separate
    return max(subset, separate)


def _count(usage, *keys):
    """The first of ``keys`` the usage states as a non-negative count: None when
    it states none, and False when it states something that is not a count."""
    for key in keys:
        value = usage.get(key) if isinstance(usage, dict) else None
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return max(0, int(value))
    return None


def new_tokens(usage):
    """The tokens one usage block really spent fresh: output plus the input that
    was NOT served from the prompt cache.

    This is what the hidden runaway guard counts. A cached prompt read is
    re-sent on every tool turn of a long message and costs a fraction, so
    charging it would end a healthy message that had barely begun; the cached
    figure is still reported (``cached_usage``) and stored with the totals,
    never counted against the guard.

    The rule, in order:
    * a *subset* cache figure (``cached_tokens``, ``cached_input_tokens``,
      ``prompt_tokens_details.cached_tokens``,
      ``input_tokens_details.cached_tokens``) means the prompt count includes
      it: fresh input = prompt - cached, clamped to >= 0 for a provider whose
      two figures do not quite agree;
    * a *separate* cache figure (``cache_read_input_tokens``,
      ``cache_read_tokens``) is reported beside an already-uncached prompt: the
      prompt count is charged as it stands, and only a ``total_tokens`` figure
      (which does count the cache read) has it subtracted;
    * with no cache figure at all, an explicit ``total_tokens`` is charged as it
      stands -- the provider gave no breakdown, so nothing is known to be cached
      -- and prompt + output is charged when there is no total either;
    * a figure stated as something other than a count makes the block
      unreadable: 0, never an exception.

    workers/_vibe_loop.py applies the same rule to export.json in the worker and
    review adapters; test_vibe_loop asserts the two agree.
    """
    if not isinstance(usage, dict):
        return 0
    prompt = _count(usage, "input_tokens", "prompt_tokens")
    output = _count(usage, "output_tokens", "completion_tokens")
    total = _count(usage, "total_tokens")
    if prompt is False or output is False or total is False:
        return 0
    output = 0 if output is None else output
    subset = _cached_from(usage, CACHED_SUBSET_PATHS)
    separate = _cached_from(usage, CACHED_SEPARATE_PATHS)
    if subset is not None:
        if prompt is not None:
            return max(0, prompt - subset) + output
        if total is not None:
            return max(0, total - subset)
        return output
    if separate is not None:
        if prompt is not None:
            return prompt + output
        if total is not None:
            return max(0, total - separate)
        return output
    if prompt is not None:
        return prompt + output
    if total is not None:
        return total
    return output


def read_usage(output_dir):
    """usage from <output_dir>/export.json as {input_tokens, output_tokens,
    total_tokens}, or None when the file is missing or has no usage."""
    return read_export(output_dir).get("usage")


def looks_context_too_long(info, stderr=None):
    """True when a run failed because the prompt no longer fits the model's
    window.

    The structured ``error.code`` is not the only place a provider says this,
    so ``error.message`` and the child's stderr are matched against the usual
    phrasings too. Any other failure keeps its own meaning."""
    info = info or {}
    if (info.get("error_code") or "") == CONTEXT_ERROR_CODE:
        return True
    haystacks = ((info.get("error_code") or ""), (info.get("error_message") or ""),
                 (stderr or ""))
    for haystack in haystacks:
        text = haystack.lower()
        if not text:
            continue
        for phrase in CONTEXT_PHRASES:
            if phrase in text:
                return True
    return False


def clear_export(output_dir):
    """Remove <output_dir>/export.json so a run can never read the export a
    previous run wrote there."""
    try:
        os.unlink(os.path.join(str(output_dir), "export.json"))
    except OSError:
        pass


def _kill_process_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


class _StreamReader(threading.Thread):
    """Read one child pipe line by line on its own thread.

    stdout lines are parsed as streaming entries: every new step entry bumps
    ``steps`` and is handed to ``on_step(step, entry)`` (a callback that raises
    never breaks the read). The last ``PREVIEW_CHARS`` characters the child
    printed are kept as an error tail, and every field below is read under a
    lock: a leaked descendant can hold the pipe open long after the run ended,
    so another thread may look at this reader while it is still writing.

    ``stop_callbacks()`` ends the callback stream: the turn this reader belongs
    to is over, so a lingering reader must never report into a later turn.
    """

    def __init__(self, stream, on_step=None, parse=True):
        super().__init__(daemon=True)
        self.stream = stream
        self.on_step = on_step
        self.parse = parse
        self.entries = []
        self.positions = {}
        self.steps = 0
        self.finished = threading.Event()
        self._lock = threading.Lock()
        self._live = threading.Event()
        self._live.set()
        self._preview = ""

    def _remember(self, line):
        """Keep a rolling tail of what was printed, never just the head."""
        entry = line + "\n"
        with self._lock:
            tail_text = self._preview + entry
            if len(tail_text) > PREVIEW_CHARS:
                tail_text = tail_text[-PREVIEW_CHARS:]
            self._preview = tail_text

    def preview(self):
        """The last ``PREVIEW_CHARS`` characters the pipe produced."""
        with self._lock:
            return self._preview.rstrip("\n")

    def stop_callbacks(self):
        """No more ``on_step`` calls: this reader's turn is finished."""
        self._live.clear()

    def entries_snapshot(self):
        with self._lock:
            return list(self.entries)

    def step_count(self):
        with self._lock:
            return int(self.steps)

    def run(self):
        try:
            for raw in self.stream:
                line = raw.strip()
                if not line:
                    continue
                self._remember(line)
                if not self.parse:
                    continue
                self._consume(line)
        except (OSError, ValueError):
            pass
        finally:
            self.finished.set()
            try:
                self.stream.close()
            except (OSError, ValueError):
                pass

    def _consume(self, line):
        try:
            payload = json.loads(line)
        except ValueError:
            return
        entries = payload if isinstance(payload, list) else [payload]
        calls = []
        with self._lock:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                key = entry.get("id")
                if isinstance(key, str) and key in self.positions:
                    self.entries[self.positions[key]] = entry
                    continue
                if isinstance(key, str):
                    self.positions[key] = len(self.entries)
                self.entries.append(entry)
                if not is_step_entry(entry):
                    continue
                self.steps += 1
                calls.append((self.steps, entry))
        if self.on_step is None:
            return
        for step, entry in calls:
            # The callback runs outside the lock (the board takes its own), and
            # never after the turn it belongs to has finished.
            if not self._live.is_set():
                return
            try:
                self.on_step(step, entry)
            except Exception:
                pass

    def reply(self):
        with self._lock:
            return reply_from_entries(list(self.entries))


class VibeRunner:
    """One vibe CLI invocation per turn. `cmd` is the argv prefix (--vibe-cmd);
    create() starts a session pinned to a workdir and model, resume() reuses
    the session and must not carry --workdir/--model again.

    ``--max-turns``/``--max-tokens``/``--time-limit`` are the per-subprocess
    chunk limits: the server passes its runaway-guard numbers here, so vibe
    never stops a message on its own tiny defaults and the caller's loop sees a
    chunk boundary it may continue past. Every call also takes an optional
    ``budget`` (what the message's guard has *left*), so the limits and the
    hard kill shrink with each continued chunk and a long message can never
    outspend or outlast the guard."""

    def __init__(self, cmd, vibe_home, model, max_turns, max_tokens, time_limit,
                 turn_timeout, environ=None, effort=None):
        self.cmd = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if not self.cmd:
            raise ValueError("empty vibe command")
        self.vibe_home = os.path.abspath(os.path.expanduser(str(vibe_home)))
        self.model = str(model)
        # The resolved role's effort, when one was asked for: vibe takes it as
        # --thinking and only on a new session. None keeps every existing argv
        # exactly as it was.
        self.effort = None if not effort else str(effort)
        self.max_turns = int(max_turns)
        self.max_tokens = int(max_tokens)
        self.time_limit = int(time_limit)
        self.turn_timeout = float(turn_timeout)
        if self.turn_timeout <= 0:
            raise ValueError("turn timeout must be positive")
        self._environ = os.environ if environ is None else environ

    def build_create_argv(self, session_id, workdir, prompt, output_dir,
                          max_tokens=None, time_limit=None):
        argv = self.cmd + [
            "-p", prompt,
            "--session-id", str(session_id),
            "--workdir", os.path.abspath(str(workdir)),
            "--model", self.model,
        ]
        if self.effort:
            argv += ["--thinking", self.effort]
        return argv + [
            "--output", "streaming",
            "--output-dir", str(output_dir),
            "--max-turns", str(self.max_turns),
            "--max-tokens", str(self._limit(max_tokens, self.max_tokens)),
            "--time-limit", str(self._limit(time_limit, self.time_limit)),
            "--auto-approve",
        ]

    def build_resume_argv(self, session_id, prompt, output_dir, max_tokens=None,
                          time_limit=None):
        # --workdir and --model are decided by the create call; vibe refuses
        # or ignores them on resume, so they are not passed again.
        return self.cmd + [
            "-p", prompt,
            "--resume", str(session_id),
            "--output", "streaming",
            "--output-dir", str(output_dir),
            "--max-turns", str(self.max_turns),
            "--max-tokens", str(self._limit(max_tokens, self.max_tokens)),
            "--time-limit", str(self._limit(time_limit, self.time_limit)),
        ]

    @staticmethod
    def _limit(value, fallback):
        """One positive chunk limit: the per-run override when it is sane, else
        the runner's own setting."""
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return int(fallback)
        return max(1, int(value))

    @staticmethod
    def _timeout(value, fallback):
        """One positive wall-clock timeout: never longer than the runner's."""
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return float(fallback)
        return max(0.01, min(float(value), float(fallback)))

    def _env(self):
        env = dict(self._environ)
        env["VIBE_HOME"] = self.vibe_home
        return env

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        """Start a new session in workdir and run the prompt.

        ``budget`` is what the caller's guard has left for this run:
        ``max_tokens``/``time_limit`` (vibe's own chunk limits) and
        ``turn_timeout`` (our hard kill). None keeps the runner's settings."""
        budget = budget or {}
        argv = self.build_create_argv(session_id, workdir, prompt, output_dir,
                                      max_tokens=budget.get("max_tokens"),
                                      time_limit=budget.get("time_limit"))
        return self._run(argv, workdir, output_dir, on_step,
                         turn_timeout=budget.get("turn_timeout"),
                         waiting=budget.get("waiting"),
                         stop=budget.get("stop"))

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        """Continue the session; workdir is only the process cwd (the session
        already remembers its own). ``budget`` as in create()."""
        budget = budget or {}
        argv = self.build_resume_argv(session_id, prompt, output_dir,
                                      max_tokens=budget.get("max_tokens"),
                                      time_limit=budget.get("time_limit"))
        return self._run(argv, workdir, output_dir, on_step,
                         turn_timeout=budget.get("turn_timeout"),
                         waiting=budget.get("waiting"),
                         stop=budget.get("stop"))

    def _wait(self, proc, timeout, waiting=None, stop=None):
        """Wait for ``proc`` for at most ``timeout`` of the agent's own time.

        A run blocked on a pending confirmation keeps running while the human
        thinks: every poll that finds ``waiting()`` true pushes the deadline out
        by the time that poll just spent, so the hard kill only ever counts the
        seconds the agent actually had. ``stop`` is the human's stop request:
        when it answers true the run is killed at once, exactly like a timeout.
        Returns True when the run has to be killed.
        """
        step = min(0.2, max(0.01, timeout))
        deadline = time.monotonic() + timeout
        while True:
            left = max(0.01, deadline - time.monotonic())
            started = time.monotonic()
            try:
                proc.wait(timeout=min(step, left))
                return False
            except subprocess.TimeoutExpired:
                spent = max(0.0, time.monotonic() - started)
                if stop is not None and stop():
                    return True
                if waiting is not None and waiting():
                    deadline += spent
                    continue
                if time.monotonic() >= deadline:
                    return True

    def _run(self, argv, workdir, output_dir, on_step=None, turn_timeout=None,
             waiting=None, stop=None):
        os.makedirs(os.path.dirname(str(output_dir)), mode=0o700, exist_ok=True)
        os.chmod(os.path.dirname(str(output_dir)), 0o700)
        os.makedirs(output_dir, mode=0o700, exist_ok=True)
        os.chmod(output_dir, 0o700)
        # Never read a previous run's export.json as this run's answer.
        clear_export(output_dir)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(workdir),
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except OSError as error:
            # The CLI is not installed (or not executable) on this machine: the
            # provider cannot serve the turn, so the caller falls back instead
            # of reporting a broken turn.
            raise ProviderUnavailableError(
                "vibe", "the vibe CLI is not installed or not executable: %s"
                % (error.strerror or "cannot be started"))
        out_reader = _StreamReader(proc.stdout, on_step, parse=True)
        err_reader = _StreamReader(proc.stderr, None, parse=False)
        out_reader.start()
        err_reader.start()
        timed_out = self._wait(proc, self._timeout(turn_timeout,
                                                   self.turn_timeout),
                               waiting=waiting, stop=stop)
        stopped = bool(stop is not None and stop())
        if timed_out:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                pass
        # A descendant that left our process group can hold the pipes open
        # after the kill: wait for the readers only for the grace period, then
        # drop the pipes and answer the turn instead of wedging the caller.
        deadline = time.monotonic() + KILL_GRACE
        for thread in (out_reader, err_reader):
            thread.join(max(0.0, deadline - time.monotonic()))
        # The turn is over for this reader: a leaked descendant still draining
        # its pipe must not report steps into whatever runs next.
        out_reader.stop_callbacks()
        # A reader still waiting on a descriptor a descendant kept open is left
        # to its own daemon thread: it closes its pipe when that write end
        # finally goes away. Joining (or closing from here) would trade the
        # hang for a deadlock, and the turn must answer now.
        if stopped:
            # The human stopped this turn: keep what it answered before the
            # kill, and say plainly why it ended.
            return TurnResult(out_reader.reply() or "", True, read_usage(output_dir),
                              stop_reason="stopped", steps=out_reader.step_count())
        if timed_out:
            # Whatever the run did answer before the kill is still the user's.
            return TurnResult(out_reader.reply() or "", True, read_usage(output_dir),
                              stop_reason="timeout", steps=out_reader.step_count())
        return self._finish(proc.returncode, out_reader, err_reader.preview(),
                            output_dir)

    def _finish(self, returncode, out_reader, stderr, output_dir):
        info = read_export(output_dir)
        stopped_codes = STOPPED_EXIT_CODES + tuple(-s for s in STOPPED_SIGNALS)
        steps = max(out_reader.step_count(), info.get("steps") or 0)
        reply = out_reader.reply() or ""
        outcome = info.get("outcome")
        context_code = (info.get("error_code") or "") == CONTEXT_ERROR_CODE
        if context_code:
            # The export's error.code is structured evidence, not a reading of
            # the child's stderr, so it outranks a reply the run also happened
            # to write, a chunk stop it also recorded, and the exit status
            # itself: a run that overflowed its window cannot be continued in
            # this session whatever else it says.
            return TurnResult(reply, True, info.get("usage"),
                              stop_reason="context_too_long",
                              context_too_long=True, steps=steps)
        if returncode == 0:
            if outcome in CHUNK_STOP_REASONS:
                # Exit 0 with a chunk stop (turn_limit/token_limit/length/
                # deadline): vibe stopped on its own chunk limit rather than
                # finishing, so the caller continues the message exactly as it
                # does for exit 3. A chunk stop that answered nothing is no
                # chunk: the export and stderr are the only evidence of why,
                # so an overflow rolls over and an outage falls back instead of
                # continuing an empty answer.
                if not reply.strip():
                    if looks_context_too_long(info, stderr):
                        return TurnResult(reply, True, info.get("usage"),
                                          stop_reason="context_too_long",
                                          context_too_long=True, steps=steps)
                    self._raise_unavailable(stderr)
                return TurnResult(reply, True, info.get("usage"),
                                  stop_reason=outcome, steps=steps)
            # A clean exit that answered is served. Whatever the child wrote to
            # stderr ("context window", "permission denied", a 429 in a URL)
            # describes something it survived, so it can never turn a delivered
            # reply into a rollover or an outage. The reply text is the test,
            # not the entry list: streaming echoes the user's own message
            # first, so entries alone prove nothing was answered.
            if reply.strip():
                return TurnResult(reply, False, info.get("usage"), steps=steps)
            # Exit 0 that answered nothing: the export and stderr are the only
            # evidence of why there is no answer.
            if looks_context_too_long(info, stderr):
                return TurnResult(reply, True, info.get("usage"),
                                  stop_reason="context_too_long",
                                  context_too_long=True, steps=steps)
            self._raise_unavailable(stderr)
            if out_reader.entries_snapshot():
                # The run spoke our format and its assistant entry carries no
                # text: an empty reply, not a failure.
                return TurnResult(reply, False, info.get("usage"), steps=steps)
            raise VibeFailure("vibe output unreadable",
                              raw=tail(out_reader.preview()) + "\n" + tail(stderr))
        # A non-zero exit failed to serve the turn, so what it says about the
        # cause outranks the exit status itself.
        if looks_context_too_long(info, stderr):
            # The prompt no longer fits the model window: a stop the caller
            # answers with a fresh session, whatever exit code vibe chose.
            return TurnResult(reply, True, info.get("usage"),
                              stop_reason="context_too_long",
                              context_too_long=True, steps=steps)
        self._raise_unavailable(stderr)
        if returncode in stopped_codes:
            reason = outcome
            if not reason:
                reason = ("limit" if returncode in STOPPED_EXIT_CODES
                          else "interrupted")
            return TurnResult(reply, True, info.get("usage"), stop_reason=reason,
                              steps=steps)
        detail = tail(stderr)
        if detail:
            # What the CLI itself said, with the status that carries it: neither
            # alone tells the operator (or the chat's fallback note) what broke.
            raise VibeFailure("vibe exited with status %d: %s"
                              % (returncode, detail), raw=detail)
        raise VibeFailure("vibe exited with status %d" % returncode)

    @staticmethod
    def _raise_unavailable(stderr):
        """Signed out, rate limited, out of quota or over the plan's usage cap:
        no chunk of this turns it into an answer, so the caller switches to the
        fallback provider instead of continuing here."""
        if looks_provider_unavailable(stderr):
            raise ProviderUnavailableError(
                "vibe", "vibe is unavailable (signed out or out of quota)",
                raw=tail(stderr))


class SessionEnvMixin:
    """Tags every turn's environment with the fleet-submit wiring, for any
    session runner: the session id (so a spool entry can be tied to the
    conversation), the queue url / submit token file / project list / spool
    paths, and <vibe-home>/bin on PATH so the agent can call fleet-submit by
    name. The session id is thread-local because conversations run in
    parallel; the token itself never enters the environment.

    ``admin_env`` is the boss-only extra: a callable
    ``(session_id, conversation_id, boss) -> {} | {"FLEET_ADMIN_URL",
    "FLEET_ADMIN_TOKEN", "FLEET_ADMIN_CONVERSATION"}``. It answers empty for
    every coding-only conversation, so those sessions get neither the variables
    nor ``<vibe-home>/admin-bin`` on PATH.

    Mixed in ahead of a runner class (``class X(SessionEnvMixin, VibeRunner)``)
    so whichever CLI runs the turn -- vibe or agy -- the Neon boss gets exactly
    the same submit and admin powers.
    """

    def __init__(self, *args, submit_env=None, admin_env=None, admin_bin=None,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self._submit_env = dict(submit_env or {})
        self._admin_env = admin_env
        self._admin_bin = admin_bin
        self._local = threading.local()

    def _tag(self, session_id, budget):
        """Remember which turn this thread is running, for ``_env``."""
        budget = budget or {}
        self._local.session = str(session_id)
        self._local.conversation = str(budget.get("conversation") or "")
        self._local.boss = budget.get("boss")

    def _untag(self):
        self._local.session = None
        self._local.conversation = None
        self._local.boss = None

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        self._tag(session_id, budget)
        try:
            return super().create(session_id, workdir, prompt, output_dir,
                                  on_step=on_step, budget=budget)
        finally:
            self._untag()

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        self._tag(session_id, budget)
        try:
            return super().resume(session_id, workdir, prompt, output_dir,
                                  on_step=on_step, budget=budget)
        finally:
            self._untag()

    def _env(self):
        env = super()._env()
        env.update(self._submit_env)
        conversation = getattr(self._local, "conversation", None)
        if conversation:
            env["FLEET_COCKPIT_CONVERSATION"] = conversation
        session = getattr(self._local, "session", None)
        if session:
            env["FLEET_COCKPIT_SESSION"] = session
            # The admin wiring exists only for the pinned boss session: a
            # coding-only turn gets no token, no url and no helper on PATH.
            # The turn's own conversation travels with it, so a session
            # rollover cannot lose the wiring to a store that has not caught up.
            extra = {}
            if self._admin_env is not None:
                try:
                    extra = dict(self._admin_env(
                        session,
                        getattr(self._local, "conversation", "") or None,
                        getattr(self._local, "boss", None)) or {})
                except Exception:
                    extra = {}
            if extra:
                env.update(extra)
                if self._admin_bin:
                    env["PATH"] = (str(self._admin_bin) + os.pathsep
                                   + env.get("PATH", ""))
        return env
