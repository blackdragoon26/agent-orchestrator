#!/usr/bin/env python3
"""fleet - phase 1 of the agent orchestrator (single machine, one worker).

The Controller. Plain software, no model in its path. It owns the job
lifecycle in SQLite, runs a worker in a disposable git worktree, captures the
result as a patch bound to (base commit, tree id, digest), gets a fresh-context
review, and lets the human export + apply the approved patch. Nothing is ever
pushed by this tool.

Worker and reviewer are external commands (adapters), so swapping Codex for
another CLI is one env var. Defaults target the Codex adapters.

Commands:
  fleet.py submit  --repo PATH --base REF --task "..." [--paths p1,p2]
                   [--acceptance "shell cmd"] [--work-limit SECONDS] [--id ID]
  fleet.py run     [--once]        # claim one queued task, run worker+review
  fleet.py close   (--id ID | --status STATUS) [--as applied|dropped]
  fleet.py status  [--id ID] [--all]
  fleet.py export  --id ID [--out DIR]
  fleet.py reconcile               # resolve attempts left ambiguous by a crash

Env:
  FLEET_HOME         state dir (default ~/.fleet)
  FLEET_CONFIG       workers.json to read instead of config/workers.json beside fleet.py
  ORCH_WORKER_CMD    worker adapter (default: <pkg>/workers/codex.sh)
  ORCH_REVIEW_CMD    review adapter (default: <pkg>/workers/codex_review.sh)
  FLEET_AUTH_TIMEOUT seconds an auth_check command may run before it is killed (default 30)
  FLEET_AUTH_TTL     seconds a signed-in check is reused per process (default 600; 0 checks every launch)
  FLEET_AUTH_BENCH   seconds a signed-out provider is benched (default 1800)
"""
import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import budget
import guardrails
import memory
import preflight
import redact

PKG = Path(__file__).resolve().parent
HOME = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet"))
DB_PATH = HOME / "fleet.db"
ATTEMPTS_DIR = HOME / "attempts"
DEFAULT_WORK_LIMIT = 1800
MAX_INTERRUPTED = 2
USAGE_PATH = HOME / "usage.json"
LIMIT_COOLDOWN = int(os.environ.get("FLEET_COOLDOWN", "1200"))
MISMATCH_EXIT = 86                              # an adapter exits 86 when Vibe ran the wrong model
MISMATCH_BENCH = int(os.environ.get("FLEET_MISMATCH_BENCH", "21600"))
# A long-running process hands its environment to every process it spawns
# through /proc/<pid>/environ while it is dumpable, and this one holds tokens
# (queue token, provider credentials) that no adapter run may read back.
# PR_SET_DUMPABLE 0 closes that door for the whole life of the process; execve
# resets the flag in the child, so adapters still read their own environment.
PR_SET_DUMPABLE = 4


def _harden_process_procfs():
    """Best effort prctl(PR_SET_DUMPABLE, 0) for this process: True when it is
    non-dumpable afterwards. False -- never an exception -- on a platform without
    prctl or a libc without the symbol, so startup cannot be broken by it."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_DUMPABLE, ctypes.c_ulong(0), 0, 0, 0) >= 0
    except (AttributeError, OSError, TypeError, ValueError):
        return False


# The wordings that name a real provider limit. A bare number (a traceback's
# "line 429"), a bare "quota", "rate limit" or "usage limit" is NOT one: prose
# mentions those, so each wording needs its provider phrase around it.
_LIMIT_WORDING_RE = re.compile(
    r"429\s+too many requests"
    r"|(?:status|http|code|error)[:\s]+429\b"
    r"|too many requests"
    r"|rate[- ]?limit(?:ed| exceeded| reached|error)\b"
    r"|quota\s+(?:exceeded|exhausted|reached|limit)"
    r"|(?:you(?:['’]ve|\s+have)\s+)?(?:hit|reached)\s+your\s+(?:[\w -]{1,30}\s+)?limit\b"
    r"|claude\s+[\w -]{1,30}\s+limit\s+(?:reached|exceeded)\b"
    r"|usage limit\s+(?:reached|exceeded)\b"
    r"|usage is used up"
    r"|\bresource[_ ]exhausted\b"
    r"|exhausted your (?:[\w -]{1,20}\s+)?(?:capacity|quota|usage|credits)\b"
    r"|insufficient credits|out of credits"
    r"|\blimit will reset\b"
    r"|overloaded_error"
    r"|please try again in \d",
    re.I)
# A leading ISO date or log timestamp, which a CLI prints in front of its own
# error prefix: "2026-01-01T00:00:00Z ERROR client: ..." and
# "[2026-01-01 00:00:00] ERROR: ...".
_LOG_TS_PREFIX = r"(?:\[?\s*\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*\]?\s+)?"
# The shapes a provider limit takes on STDOUT: the CLI's own error prefix, a
# bracketed "[API Error: ...]" beside it, and the CLI's own line-start notice.
# Anything else on stdout is model prose, which can talk about rate limits
# without ever hitting one (issue #24).
_STDOUT_ERROR_PREFIX_RE = re.compile(
    r"^\s*(?:(?:ERROR|Error|API Error|FATAL|Exception):\s*"
    r"|\[\s*API\s+Error\s*:\s*)")
_STDOUT_NOTICE_RE = re.compile(
    r"^\s*(?:(?:you(?:['’]ve|\s+have)\s+)?(?:hit|reached)\s+your\s+(?:[\w -]{1,30}\s+)?limit\b"
    r"|(?:your\s+(?:[\w -]{1,30}\s+)?)?limit\s+will\s+reset\b"
    r"|(?:(?:session|weekly|daily|monthly|usage|rate|token|message|plan|account|5[- ]hour|five[- ]hour)\s+){1,2}limit\s+will\s+reset\b"
    r"|your\s+plan['’]s\s+(?:[\w -]{1,50}\s+)?usage\s+is\s+used\s+up\b"
    r"|resource[_ ]exhausted\s*:"
    r"|claude\s+[\w -]{1,30}\s+limit\s+(?:reached|exceeded)\b"
    r"|(?:429\s+too many requests|too many requests|rate[- ]?limit\s+(?:exceeded|reached))"
    r"\s*(?:[:.\-·(].*)?$)",
    re.I)
# The shapes a provider limit takes on STDERR. A CLI writes its own errors
# there, but a worker's traceback, a test failure and a grep hit land there too,
# so a line counts only when it opens with the CLI's own error prefix, one of
# the CLI's own notices, or is a whole line of JSON carrying an error. Each
# prefix needs an explicit colon, a closed bracket or a 429, after an optional
# log timestamp: a bare word followed by prose ("Error handling for rate limit
# exceeded") is not one, and neither is a lowercase "errors.py:12: ...".
_STDERR_ERROR_PREFIX_RE = re.compile(
    r"^\s*" + _LOG_TS_PREFIX +
    r"(?:(?:ERROR|FATAL|API\s+Error|Exception|stream\s+error)\s*:"
    r"|\[\s*(?:ERROR|FATAL|API\s+Error)\s*(?:\](?:\s*[:\-])?(?:\s|$)|:)"
    r"|(?-i:ERROR|FATAL)\s+[A-Za-z0-9_.\[\]/@-]{1,60}(?:\s+[A-Za-z0-9_.\[\]/@-]{1,40}){0,2}\s*:"
    r"|(?:agy|claude|vibe|codex)\s*:"
    r"|RESOURCE_EXHAUSTED\s*:"
    r"|HTTP(?:/\d+(?:\.\d+)?)?\s+429\b"
    r"|(?:status(?:\s+code)?|error\s+code)\s*[:\s]\s*429\b"
    r"|(?:[A-Za-z_]\w*\.)*(?:RateLimitError|APIStatusError|OverloadedError"
    r"|QuotaExceededError|TooManyRequestsError|ResourceExhausted)\s*:)",
    re.I)
_STDERR_NOTICE_RE = re.compile(
    r"^\s*(?:(?:you(?:['’]ve|\s+have)\s+)?(?:hit|reached)\s+your\s+(?:[\w -]{1,30}\s+)?limit\b"
    r"|(?:your\s+(?:[\w -]{1,30}\s+)?)?limit\s+will\s+reset\b"
    r"|(?:(?:session|weekly|daily|monthly|usage|rate|token|message|plan|account|5[- ]hour|five[- ]hour)\s+){1,2}limit\s+will\s+reset\b"
    r"|your\s+plan['’]s\s+(?:[\w -]{1,50}\s+)?usage\s+is\s+used\s+up\b"
    r"|resource[_ ]exhausted\s*:"
    r"|claude\s+[\w -]{1,30}\s+limit\s+(?:reached|exceeded)\b"
    r"|429\s+too\s+many\s+requests\b"
    r"|too\s+many\s+requests\b"
    r"|rate[- ]?limit(?:ed|\s+(?:exceeded|reached))\b"
    r"|rate\s+(?:exceeded|reached)\b"
    r"|quota\s+(?:exceeded|exhausted|reached)\b"
    r"|usage\s+limit\s+(?:reached|exceeded)\b"
    r"|overloaded_error\b"
    r"|please\s+try\s+again\s+in\s+\d)",
    re.I)
_MAX_RESET_DELAY = 8 * 24 * 60 * 60
_DURATION_PART = (r"([0-9]+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)"
                  r"(?![^\W\d_])")
_DURATION_RE = re.compile(_DURATION_PART, re.I)
_MONTH_NUM = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_PART = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
               r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
# A clock time. The minutes may be left out only when am/pm is printed
# ("resets 7:30pm", "resets 7pm"), so a bare number ("reset 3 amounts") is never
# read as an hour; the word boundary keeps "9:31 PMX" out.
_CLOCK_PART = (r"(?P<hour>[0-9]{1,2})(?::(?P<minute>[0-9]{2})(?![0-9]))?"
               r"(?:\s*(?P<period>[ap]m)\b)?")
# "(Asia/Calcutta)" or bare "UTC"/"GMT" after the clock: the zone the reset
# time is printed in.
_ZONE_PART = (r"(?:\s*\((?P<zone>[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*)\)"
              r"|\s+(?P<bare_zone>UTC|GMT)\b)")
_ISO_ZONE_PART = (
    r"(?:(?P<offset>[+-][0-9]{2}:?[0-9]{2})(?![0-9])"
    r"|\s*(?P<bare_zone>UTC|GMT|Z)\b"
    r"|\s*\((?P<zone>[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*)\))"
)
# "try again at 9:31 PM", "resets 7:30pm (Asia/Calcutta)", "resets at 07:26",
# and dated forms like "try again at Dec 8th, 2026 2:46 AM", "try again at
# Dec 9th 9:05 PM", or "Resets Jan 2 at 10:00 AM UTC" (no year: the next such
# date not in the past).
_RESET_AT_RE = re.compile(
    r"\b(?:(?:try\s+again|will\s+reset|resets?)\s+(?:at\s+)?"
    rf"(?:(?P<mon>{_MONTH_PART})\s+(?P<day>[0-9]{{1,2}})(?:st|nd|rd|th)?\s*,?\s*"
    rf"(?:(?P<year>[0-9]{{4}})\s*,?\s*)?(?:at\s+)?)?"
    rf"{_CLOCK_PART})"
    rf"(?:{_ZONE_PART})?",
    re.I)
# ISO timestamps after "resets"/"resets at"/"try again at":
# "resets 2027-01-01 00:00 UTC" and "Resets at 2026-12-29T12:00:00Z".
_RESET_ISO_RE = re.compile(
    r"\b(?:try\s+again|will\s+reset|resets?)\s+(?:at\s+)?"
    r"(?P<year>[0-9]{4})-(?P<month>[0-9]{2})-(?P<day>[0-9]{2})"
    r"[T ](?P<hour>[0-9]{2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2})(?:\.[0-9]+)?)?(?![0-9])"
    rf"{_ISO_ZONE_PART}?",
    re.I)
_RESET_IN_RE = re.compile(
    rf"\b(?:(?:try\s+again|will\s+reset|resets?)\s+(?:in|after)\s+(?P<duration>(?:{_DURATION_PART}\s*)+))",
    re.I)


def _json_limit_error(parsed):
    """True when a parsed JSON object carries a provider error (top-level or a
    nested {"event": "result", "result": {"status": "RESOURCE_EXHAUSTED"|error}})."""
    if not isinstance(parsed, dict):
        return False
    if parsed.get("type") == "error" or "error" in parsed:
        return True
    if parsed.get("event") == "result":
        result = parsed.get("result")
        if isinstance(result, dict):
            return result.get("status") == "RESOURCE_EXHAUSTED" or "error" in result
    return False


def _stdout_limit_line(line):
    """Whether one trimmed stdout line is the provider's own limit error rather
    than model prose that mentions one. Fail closed: the CLI's error prefix, a
    line-start notice the CLI prints, or a whole line of JSON carrying an error.
    A JSON object quoted inside a sentence stays prose, so it never counts."""
    if not _LIMIT_WORDING_RE.search(line):
        return False
    if _STDOUT_ERROR_PREFIX_RE.match(line) or _STDOUT_NOTICE_RE.match(line):
        return True
    try:
        parsed = json.loads(line)
    except (ValueError, RecursionError):
        return False
    return _json_limit_error(parsed)


def _stderr_limit_line(line):
    """Whether one trimmed stderr line is the provider's own limit error rather
    than a traceback or prose that mentions one. Fail closed: the CLI's error
    prefix, a line-start notice the CLI prints, or a whole line of JSON carrying
    an error. A JSON object quoted inside a sentence stays prose, so it never
    counts."""
    if not _LIMIT_WORDING_RE.search(line):
        return False
    if _STDERR_ERROR_PREFIX_RE.match(line) or _STDERR_NOTICE_RE.match(line):
        return True
    try:
        parsed = json.loads(line)
    except (ValueError, RecursionError):
        return False
    return _json_limit_error(parsed)


def limit_error_lines(out_text, err_text):
    """The lines that name a real provider limit: the stderr lines that are the
    provider's own error (a traceback or prose that mentions a limit is not),
    then only the stdout lines that are the provider's own error notice. Empty
    when nothing real was printed."""
    lines = [stripped for stripped in
             (line.strip() for line in (err_text or "").splitlines())
             if stripped and _stderr_limit_line(stripped)]
    for line in (out_text or "").splitlines():
        stripped = line.strip()
        if stripped and _stdout_limit_line(stripped):
            lines.append(stripped)
    return lines


def _reset_text(out_text, err_text):
    """The text parse_reset reads for a usage limit: the matched provider error
    lines (stderr first, then stdout), plus the rest of stderr. Never the
    unmatched stdout prose, which is model text and may print any clock time."""
    stderr = [line.strip() for line in (err_text or "").splitlines() if line.strip()]
    matched = limit_error_lines(out_text, err_text)
    return "\n".join(matched + [line for line in stderr if line not in matched])


# Legacy IANA link names for a zone that a CLI still prints but a host's tzdata
# may have dropped (GitHub Actions' Ubuntu has no Asia/Calcutta). Read as the
# zone they name instead of as this host's local time. Lowercased keys.
_ZONE_ALIASES = {
    "asia/calcutta": "Asia/Kolkata",
    "asia/saigon": "Asia/Ho_Chi_Minh",
    "asia/katmandu": "Asia/Kathmandu",
    "asia/rangoon": "Asia/Yangon",
    "asia/dacca": "Asia/Dhaka",
    "asia/chungking": "Asia/Shanghai",
    "asia/harbin": "Asia/Shanghai",
    "asia/kashgar": "Asia/Urumqi",
    "asia/macao": "Asia/Macau",
    "asia/thimbu": "Asia/Thimphu",
    "asia/ujung_pandang": "Asia/Makassar",
    "asia/ulan_bator": "Asia/Ulaanbaatar",
    "europe/kiev": "Europe/Kyiv",
    "america/buenos_aires": "America/Argentina/Buenos_Aires",
    "america/godthab": "America/Nuuk",
    "us/eastern": "America/New_York",
    "us/central": "America/Chicago",
    "us/mountain": "America/Denver",
    "us/pacific": "America/Los_Angeles",
    "us/alaska": "America/Anchorage",
    "us/hawaii": "Pacific/Honolulu",
    "gmt": "UTC",
    "utc": "UTC",
    "etc/gmt": "UTC",
    "etc/utc": "UTC",
    "z": "UTC",
}


def _zone(name):
    """The zoneinfo.ZoneInfo a printed "(Asia/Calcutta)" names; None for no zone
    and for a name this host cannot load. A legacy link name the host has
    dropped is read as the zone it aliases, so the printed zone always wins over
    this host's."""
    if not name:
        return None
    canonical = _ZONE_ALIASES.get(name.lower(), name)
    try:
        from zoneinfo import ZoneInfo
    except Exception:
        return None
    candidates = (canonical,) if canonical == name else (canonical, name)
    for candidate in candidates:
        try:
            return ZoneInfo(candidate)
        except Exception:
            continue
    return None


def _clock_epoch(clock, now, deadline, tz=None):
    """Epoch of the wall-clock time clock=(y, m, d, H, M, S) when it lies in
    (now, deadline]; tz=None means this host's local zone. Rejects nonexistent
    times and picks the first future time when a clock time repeats across a
    DST fall-back."""
    candidates = []
    for fold in (0, 1):
        try:
            t = datetime(*clock, tzinfo=tz, fold=fold).timestamp()
            wall = (time.localtime(t)[:6] if tz is None
                    else datetime.fromtimestamp(t, tz).timetuple()[:6])
            if now < t <= deadline and tuple(wall) == clock:
                candidates.append(t)
        except (OverflowError, ValueError, OSError):
            continue
    return min(candidates, default=None)


def _day(epoch, tz=None):
    """The calendar date of epoch in tz (this host's zone when tz is None)."""
    if tz is None:
        return date(*time.localtime(epoch)[:3])
    return datetime.fromtimestamp(epoch, tz).date()


def _duration(match):
    """The seconds a "try again in 2 hours 5 minutes" match prints."""
    unit_seconds = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    try:
        return sum(int(count) * unit_seconds[unit[0].lower()]
                   for count, unit in _DURATION_RE.findall(match["duration"]))
    except ValueError:
        return None


def _at_reset(match, now, deadline):
    """The epoch a "try again at ..." match prints, or None when it is not a
    clock time at all or lies outside (now, deadline]."""
    hour, minute_text = int(match["hour"]), match["minute"]
    period = match["period"]
    if minute_text is None and period is None:
        return None                     # a bare number ("reset 3 amounts")
    minute = int(minute_text or 0)
    if period is not None:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if period.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None

    zone_name = match["zone"] or match["bare_zone"]
    tz = _zone(zone_name)
    if zone_name and tz is None:
        # an unknown printed zone leaves the clock unreadable: guessing this
        # host's zone would bench until the wrong moment, so no reset at all
        return None
    mon = match["mon"]
    if mon is None:
        day, last_day = _day(now, tz), _day(deadline, tz)
        while day <= last_day:
            reset = _clock_epoch((day.year, day.month, day.day, hour, minute, 0),
                                 now, deadline, tz)
            if reset is not None:
                return reset
            day += timedelta(days=1)
        return None

    # dated reset: that date and clock time itself, not tomorrow's clock time;
    # no year printed means the next such date not in the past
    month = _MONTH_NUM[mon[:3].lower()]
    day_num = int(match["day"])
    if match["year"] is not None:
        years = (int(match["year"]),)
    else:
        years = (_day(now, tz).year, _day(now, tz).year + 1)
    for year in years:
        reset = _clock_epoch((year, month, day_num, hour, minute, 0), now, deadline, tz)
        if reset is not None:
            return reset
    return None


def _iso_reset(match, now, deadline):
    """The epoch an ISO timestamp after "resets"/"try again" prints, or None
    when invalid or outside (now, deadline]."""
    year = int(match["year"])
    month = int(match["month"])
    day_num = int(match["day"])
    hour = int(match["hour"])
    minute = int(match["minute"])
    second = int(match["second"] or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    offset = match["offset"]
    if offset is not None:
        sign = 1 if offset[0] == "+" else -1
        digits = offset[1:].replace(":", "")
        oh, om = int(digits[:2]), int(digits[2:])
        if oh > 23 or om > 59:
            return None
        tz = timezone(timedelta(minutes=sign * (oh * 60 + om)))
    else:
        zone_name = match["zone"] or match["bare_zone"]
        tz = _zone(zone_name)
        if zone_name and tz is None:
            return None
    return _clock_epoch((year, month, day_num, hour, minute, second),
                        now, deadline, tz)


def parse_reset(text, now=None) -> float | None:
    """Return the first printed reset as an epoch in the next eight days.

    Every match is tried in printed order and one that is not a clock time at
    all (a bare "reset 3 amounts") is skipped, so it neither parses as 03:00
    nor hides a later "try again at 9:31 PM".
    """
    if now is None:
        now = time.time()
    deadline = now + _MAX_RESET_DELAY
    found = []
    for match in _RESET_ISO_RE.finditer(text or ""):
        reset = _iso_reset(match, now, deadline)
        if reset is not None:
            found.append((match.start(), reset))
    for match in _RESET_AT_RE.finditer(text or ""):
        reset = _at_reset(match, now, deadline)
        if reset is not None:
            found.append((match.start(), reset))
    for match in _RESET_IN_RE.finditer(text or ""):
        delay = _duration(match)
        if delay is not None and 0 < delay <= _MAX_RESET_DELAY:
            found.append((match.start(), float(now + delay)))
    return min(found)[1] if found else None


# Verdicts a reviewer may return; anything else is unparseable.
_REVIEW_VERDICTS = ("pass", "reject")
# How many '{' or '[' candidates to try, so pathological input (tens of
# thousands of '{') cannot make the scan slow.
_VERDICT_MAX_CANDIDATES = 4096


# Smart quotes and dashes a reviewer -- or a document it quotes -- prints
# instead of ASCII: normalized before the marker scan so one pattern reads every
# shape of the same marker.
_SMART_PUNCT_TABLE = str.maketrans({
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u2013": "-", "\u2014": "-",
})
# Any of these outside the parsed verdict object(s) means the reviewer said
# something else about the verdict too, so the answer is not an unambiguous
# pass. An agreeing marker -- "verdict": "pass", verdict: pass, **Verdict:**
# pass, | Verdict | Pass | -- is not one of them: only a rejected, failed,
# escalated, retried, errored, negated or otherwise non-pass verdict counts,
# however it is spelled, quoted, emphasized or laid out.
# What may follow a verdict word: anything that is not a letter or digit, since
# that is where the word ends -- "failover" is not "fail". '_' is a word
# character, so a '\b' would refuse __Reject__, _fail_ and __No__, the
# underscore forms markdown emphasis uses.
_VERDICT_WORD_END = r"(?![A-Za-z0-9])"
# A bare negative word that *is* the verdict: nothing, punctuation, a table pipe
# or a dash closes it. "error handling", "invalid input" and "blocked paths"
# carry on with more letters, so they stay prose about the code. Horizontal
# whitespace only, so a run of blank lines is not a value to scan across.
_VERDICT_ALONE = r"""[\*_`"']{0,3}(?:[ \t]*(?:$|[.,;:!?)}\]\(\[|]|[-—–](?:[ \t]|$)))"""
# What may sit between a label and its value: a separator -- ':', an arrow, '=',
# a table pipe, a dash or an "is" -- the emphasis that may close the label, at
# most one line break, and the emphasis that may open the value. So
# "**Verdict:**\nReject" and "## Verdict\n- Reject" are labelled verdicts.
_VERDICT_LABEL_SEP = (
    r"""(?::|->|=>|=|\||-|\bis[ \t]+to\b|\bis\b)"""
    r"""[\*_`"']{0,3}(?:[ \t]*\r?\n)?[ \t\*_`"']*"""
)
# A verdict word however the sentence runs on: reject, rejected, rejecting,
# fail, failed, failure, failing, escalate, escalated, and the negations and
# changes-requested phrasings spelled out in full.
_VERDICT_HARD_VALUES = (
    r"""(?:reject(?:ed|ing)?|fail(?:ed|ure|ing)?|escalate(?:d)?"""
    r"""|not[ \t]+(?:pass(?:ed|ing)?|approv(?:ed|ing)|ready|ok|good)"""
    r"""|cannot[ \t]+(?:pass|approve|merge)|can'?t[ \t]+(?:pass|approve|merge)"""
    r"""|do[ \t]+not[ \t]+(?:pass|approve|merge)|don'?t[ \t]+(?:pass|approve|merge)"""
    r"""|changes?[ \t]+requested|request(?:ing|ed)?[ \t]+changes?"""
    r"""|needs?[ \t]+(?:work|changes?|fixes?|revision)|must[ \t]+fix"""
    r"""|den(?:y|ied)|declin(?:e|ed)|disapprov(?:e|ed)"""
    r"""|unsatisfactory)""" + _VERDICT_WORD_END
)
# A word that ends the verdict at its own end, for the labels that judge rather
# than summarize: "Verdict: error in auth check" says error, so the label alone
# makes these the answer however the rest of the phrase runs on.
_VERDICT_SOFT_STRICT = r"""(?:retry|error|no|invalid|incomplete|block(?:ed|ing)?)""" + _VERDICT_WORD_END
# The same words for a label that introduces a summary -- assessment,
# recommendation, conclusion: "Assessment: error handling is correct" and "no
# issues found" are prose about the code, so the word must close the phrase, or
# be joined to the decision itself ("no-go", "no pass", "no merge").
_VERDICT_SOFT_PROSE = (
    r"""(?:retry|error|no|invalid|incomplete|block(?:ed|ing)?)""" + _VERDICT_ALONE
    + r"""|no(?:[ \t-]+go|[ \t]+(?:pass|merge|approv(?:al|e|ed)))""" + _VERDICT_WORD_END
)
# The thumbs-down symbols a reviewer prints instead of the word.
_VERDICT_EMOJI = r"""❌|✗|✘|✖|👎"""
_VERDICT_MARKER_RE = re.compile(
    # A quoted or backticked verdict key whose value is anything but pass.
    r"""["'`]verdict["'`]\s*[:=](?!\s*["'`*_]{0,3}pass["'`*_]{0,3}(?![A-Za-z0-9_-]))"""
    # A verdict or decision -- the labels a reviewer writes to answer -- with or
    # without markdown emphasis around either side, behind a separator or an
    # "is", and in front of a negative verdict value. The label may not continue
    # a word (a letter or digit in front of it), but it may sit right against
    # markdown emphasis: '_' is a word character, so a '\b' here would refuse
    # __Verdict__, _Verdict_ and Verdict__ alike.
    r"""|(?<![A-Za-z0-9])(?:verdict|decision)[\*_`]{0,3}\s*""" + _VERDICT_LABEL_SEP +
    r"""(?:""" + _VERDICT_HARD_VALUES + r"""|""" + _VERDICT_SOFT_STRICT + r"""|""" + _VERDICT_EMOJI + r""")"""
    # The same for the labels that introduce a summary. Every value alternative
    # stays inside this one group, so a negative word with no label in front of
    # it -- "Callers do not pass None here", "Access is denied for bad tokens"
    # -- is prose about the code, not a verdict about it.
    r"""|(?<![A-Za-z0-9])(?:assessment|recommendation|conclusion)[\*_`]{0,3}\s*""" + _VERDICT_LABEL_SEP +
    r"""(?:""" + _VERDICT_HARD_VALUES + r"""|""" + _VERDICT_SOFT_PROSE + r"""|""" + _VERDICT_EMOJI + r""")"""
    # A whole line that is nothing but a negative verdict, however decorated.
    # Horizontal whitespace only, so the scan of a long run of blank lines stays
    # linear instead of backtracking across them.
    r"""|^[ \t#>*_\-\[\]("'`]*(?:reject(?:ed)?|fail(?:ed)?|escalate(?:d)?|changes?[ \t]+requested|needs?[ \t]+(?:work|changes?|fixes?)|do[ \t]+not[ \t]+merge|not[ \t]+approved)[ \t*_\-\]\)"'`!.:;]*$""",
    re.IGNORECASE | re.MULTILINE,
)


class _VerdictObject(dict):
    """A decoded JSON object that keeps what plain dict construction loses: a
    duplicated "verdict" key, and a "verdict" nested in any of its values --
    including under a sibling key that a later duplicate of the same name
    erases from the built dict."""

    nested_verdict = False
    duplicate_verdict = False


def _carries_verdict(value):
    """Whether a decoded JSON value names a verdict anywhere inside it."""
    if isinstance(value, _VerdictObject) and (value.nested_verdict or value.duplicate_verdict):
        return True
    if isinstance(value, dict):
        return "verdict" in value or any(_carries_verdict(v) for v in value.values())
    if isinstance(value, list):
        return any(_carries_verdict(v) for v in value)
    return False


def _verdict_pairs_hook(pairs):
    """Build the object, then record what dict construction hides. Every pair is
    inspected, never the built object's values: a duplicate key keeps only the
    last value, and the discarded one may have carried a verdict."""
    obj = _VerdictObject(pairs)
    obj.duplicate_verdict = sum(1 for key, _value in pairs if key == "verdict") > 1
    obj.nested_verdict = any(_carries_verdict(value) for _key, value in pairs)
    return obj


def _all_passes_clean(found, text):
    """Whether every object in ``found`` is a clean pass with nothing but
    agreement around them.

    ``found`` holds the top-level verdict objects of ``text`` as
    ``(obj, start, end)``. An empty ``found`` is not a pass, and neither is a
    list carrying any non-pass object: every object must itself be ``pass``.
    Two agreeing passes say what one says, so repeats are fine; a pass that
    carries a duplicated or nested 'verdict' key, or any non-pass verdict
    marker outside every one of those objects, is not.
    Smart quotes and dashes are normalized first, so a curly-quoted marker
    counts exactly like an ASCII one.
    """
    if not found:
        return False
    if any(obj.duplicate_verdict or obj.nested_verdict
           or str(obj.get("verdict") or "").strip().lower() != "pass"
           for obj, _start, _end in found):
        return False
    outside = []
    cursor = 0
    for _obj, start, end in found:
        outside.append(text[cursor:start])
        cursor = end
    outside.append(text[cursor:])
    return not _VERDICT_MARKER_RE.search(
        "\n".join(outside).translate(_SMART_PUNCT_TABLE))


def parse_verdict(text) -> dict | None:
    """Return the reviewer's verdict object, or None when it is not unambiguous.

    Reviewers print chatter before or after the JSON (and ``` fences), and a
    reason may itself contain '{' or '}' (quoted regexes, JSON snippets), so
    every '{' or '[' is a candidate start for json.JSONDecoder.raw_decode.
    Objects that decode but carry no valid 'verdict' are skipped.

    Only top-level values are inspected: after a successful decode the scan
    resumes past its end, so a 'verdict' nested inside an outer object or array
    is never read as the reviewer's verdict.

    A reject always wins over a pass. A pass is returned only when every
    top-level verdict object is a clean pass -- one or more agreeing
    {"verdict": "pass"} objects, none with a duplicated 'verdict' key and none
    with a 'verdict' nested inside it -- and nothing but agreement about the
    verdict sits outside them: an agreeing 'verdict: pass' in the prose is
    fine, a rejected, failed, escalated, errored, negated or otherwise non-pass
    marker is not. Anything else is None, so a broken or conflicting answer is
    never read as a pass.
    """
    if not text:
        return None
    decoder = json.JSONDecoder(object_pairs_hook=_verdict_pairs_hook)
    found = []
    idx = 0
    candidates = 0
    while idx < len(text) and candidates < _VERDICT_MAX_CANDIDATES:
        if text[idx] not in "{[":
            idx += 1
            continue
        candidates += 1
        try:
            obj, end = decoder.raw_decode(text, idx)
        except ValueError:
            idx += 1
            continue
        if isinstance(obj, dict) and obj.get("verdict") in _REVIEW_VERDICTS:
            found.append((obj, idx, end))
        idx = end if end > idx else idx + 1
    if not found:
        return None
    rejects = [obj for obj, _start, _end in found if obj.get("verdict") == "reject"]
    if rejects:
        return rejects[-1]
    if _all_passes_clean(found, text):
        return found[-1][0]
    return None


# ---------- per-project memory (DESIGN.md 'Per-project memory') ----------
def _project_of(repo):
    """The project name is the basename of the task's repo path."""
    return os.path.basename(os.path.normpath(str(repo)))


def _memory_context(repo):
    """context_for(project) to prepend to worker prompts. Any memory failure is
    one printed warning; memory must never change a task's outcome."""
    project = _project_of(repo)
    try:
        return memory.context_for(project)
    except Exception as error:
        print(f"warning: project memory for {project!r} unavailable: {error}", file=sys.stderr)
        return ""


def _lesson(repo, task_id, reason):
    """Append '<task_id>: <reason>' to the project's lessons. A memory failure is
    printed, never raised. The lesson text is redacted first: lessons are fed back
    into future worker prompts, so they must not carry a secret."""
    project = _project_of(repo)
    try:
        memory.append_lesson(project, redact.redact(f"{task_id}: {reason}"))
    except Exception as error:
        print(f"warning: could not record a lesson for {project!r}: {error}", file=sys.stderr)


# ---------- live view: every attempt streams to ~/.fleet/live/<provider>/ ----------
LIVE_DIR = HOME / "live"
LIVE_KEEP = 2 * 86400            # live logs are a view, not a record; receipts are the record
_CHILD_PGIDS = set()             # process groups of running attempts, killed on shutdown
_SHUTDOWN = threading.Event()
_SHUTDOWN_CODE = None


def _live_path(cmd, task_id, kind):
    provider = Path(cmd).stem.split("_")[0]          # workers/codex_review.sh -> codex
    d = LIVE_DIR / provider
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in d.glob("*.log"):
        try:
            if now - old.stat().st_mtime > LIVE_KEEP:
                old.unlink()
        except OSError:
            pass
    return d / f"{time.strftime('%m%d-%H%M%S')}.{task_id}.{kind}.log"


def _check_shutdown():
    if _SHUTDOWN.is_set():
        raise SystemExit(_SHUTDOWN_CODE)


def _signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


def _wait_for_adapter(proc, timeout):
    deadline = time.monotonic() + timeout
    while True:
        _check_shutdown()
        remaining = deadline - time.monotonic()
        try:
            return proc.wait(timeout=min(0.25, max(0, remaining)))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout) from None


def _stream_run(argv, timeout, live, provider, kind):
    """Run argv, teeing stdout and stderr line by line into the live log while
    keeping both captured. Returns (code, stdout, stderr); raises
    subprocess.TimeoutExpired after killing the whole process group.

    Every line written to the live log is redacted; the returned stdout/stderr
    stay RAW in memory, because usage-limit detection, parse_reset and verdict
    parsing need the original text. Only what is stored or shown is masked."""
    out_buf, err_buf = [], []
    with open(live, "a", buffering=1, errors="replace") as lf:
        lf.write(redact.redact(f"=== {' '.join(argv[:2])} start {time.strftime('%H:%M:%S')} ===\n"))
        _check_shutdown()
        started = time.monotonic()
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, errors="replace",
                                bufsize=1, start_new_session=True)
        _CHILD_PGIDS.add(proc.pid)
        lock = threading.Lock()

        def pump(stream, buf):
            # A private key spans lines, so redact() on one line cannot see the
            # block: mask from its BEGIN line through END (or 512 lines).
            in_key = 0
            with stream:
                for line in stream:
                    buf.append(line)          # raw, for limit/reset/verdict parsing
                    if not in_key and "-----BEGIN " in line and "PRIVATE KEY-----" in line \
                            and "-----END " not in line:
                        in_key = 512
                        shown = "[REDACTED:private-key]\n"
                    elif in_key:
                        in_key = 0 if "-----END " in line else in_key - 1
                        shown = ""
                    else:
                        shown = redact.redact(line)
                    if shown:
                        with lock:
                            lf.write(shown)

        pumps = []
        try:
            for stream, buf in ((proc.stdout, out_buf), (proc.stderr, err_buf)):
                thread = threading.Thread(target=pump, args=(stream, buf), daemon=True)
                thread.start()
                pumps.append(thread)
            code = _wait_for_adapter(proc, timeout)
        except subprocess.TimeoutExpired:
            _signal_group(proc.pid, signal.SIGKILL)
            proc.wait()
            with lock:
                lf.write(redact.redact(f"=== killed after {timeout}s timeout ===\n"))
            raise
        finally:
            try:
                if _SHUTDOWN.is_set() or proc.poll() is None:
                    _signal_group(proc.pid, signal.SIGKILL)
                    proc.wait()
                for thread in pumps:
                    thread.join(timeout=5)
                if _SHUTDOWN.is_set():
                    _signal_group(proc.pid, signal.SIGKILL)
            finally:
                _CHILD_PGIDS.discard(proc.pid)
                try:
                    budget.record(provider, time.monotonic() - started, kind=kind)
                except Exception as error:
                    print(f"{provider}: could not record {kind} budget usage: {error}", file=sys.stderr)
        with lock:
            lf.write(redact.redact(f"=== exit {code} at {time.strftime('%H:%M:%S')} ===\n"))
    return code, "".join(out_buf), "".join(err_buf)


# ---------- acceptance failure feedback ----------
# A failed acceptance run must say what failed, not drown it in output noise, so
# the reject reason leads with the key lines of the run and keeps a raw tail.
_FAILURE_MAX_LINES = 30        # at most this many key lines
_FAILURE_LINE_CHARS = 300      # each key line is cut to this length
_FAILURE_TOTAL_CHARS = 2400    # stop adding key lines once they total this much
_FAILURE_REASON_CHARS = 4000   # cap on the whole failure reason
_OUTPUT_TAIL_CHARS = 1500      # raw output tail kept after the key lines


def _is_dotted_name(name):
    """True when name is Python identifiers joined by dots ('a.b.C')."""
    return all(part.isidentifier() for part in name.split("."))


def _key_line(line):
    """Return line when it is a key failure line, else None. line must already be
    rstripped. Key lines are column-0 unittest 'FAIL: '/'ERROR: ' headers, pytest
    short-summary 'FAILED <nodeid>'/'ERROR <nodeid>' lines whose nodeid contains
    '::', and exception lines whose column-0 dotted name ends in Error or
    Exception and is followed by ':' or end of line. Indented lines, 'Traceback',
    'FAILED (failures=1)' and 'Ran N tests' do not qualify. Linear time: only
    prefix/suffix checks and one partition, never a regex over the line."""
    if not line or line[0].isspace():
        return None
    if line.startswith("FAIL: ") or line.startswith("ERROR: "):
        return line
    if line.startswith("FAILED ") or line.startswith("ERROR "):
        prefix = "FAILED " if line.startswith("FAILED ") else "ERROR "
        parts = line[len(prefix):].split(None, 1)
        return line if parts and "::" in parts[0] else None
    head, colon, _rest = line.partition(":")
    name = head if colon else line
    if (name.endswith("Error") or name.endswith("Exception")) and _is_dotted_name(name):
        return line
    return None


def failure_lines(output):
    """The key lines of a test run, in order of appearance, exact duplicates
    dropped, trailing whitespace stripped, each cut to 300 characters, at most 30
    lines, stopping once the lines total 2400 characters."""
    lines = []
    seen = set()
    total = 0
    for raw in output.splitlines():
        key = _key_line(raw.rstrip())
        if key is None:
            continue
        if len(key) > _FAILURE_LINE_CHARS:
            key = key[:_FAILURE_LINE_CHARS]
        if key in seen:
            continue
        if len(lines) >= _FAILURE_MAX_LINES or total + len(key) > _FAILURE_TOTAL_CHARS:
            break
        seen.add(key)
        lines.append(key)
        total += len(key)
    return lines


def _failure_reason(header, output):
    """'<header>:' + newline + the key failure lines + the output tail, capped at
    4000 characters. This is the reject reason of a failed or timed-out acceptance
    run, so a revision prompt leads with what actually failed."""
    reason = (f"{header}:\n" + "\n".join(failure_lines(output))
              + f"\n--- output tail ---\n" + output[-_OUTPUT_TAIL_CHARS:])
    return reason[:_FAILURE_REASON_CHARS]


def _run_acceptance(wt, acceptance, work_limit):
    """Run the task's acceptance command in the review worktree: 'bash -c
    <acceptance>' with cwd=wt, stdin from /dev/null, every GIT_* variable
    removed from the environment, its own process group registered in
    _CHILD_PGIDS, and timeout=work_limit (the whole group is killed on
    timeout). Returns (timed_out, exit_code, combined_output). This is not a
    worker/review run, so nothing is recorded in the budget ledger."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.Popen(["bash", "-c", acceptance], cwd=str(wt),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace",
                            bufsize=1, env=env, start_new_session=True)
    _CHILD_PGIDS.add(proc.pid)
    buf = []

    def pump():
        with proc.stdout:
            for line in proc.stdout:
                buf.append(line)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    timed_out = False
    try:
        deadline = time.monotonic() + work_limit
        while True:
            _check_shutdown()
            remaining = deadline - time.monotonic()
            try:
                proc.wait(timeout=min(0.25, max(0.0, remaining)))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
    finally:
        if proc.poll() is None:
            _signal_group(proc.pid, signal.SIGKILL)  # timeout or shutdown: kill the group
        code = proc.wait()
        thread.join(timeout=5)
        _CHILD_PGIDS.discard(proc.pid)
    return timed_out, code, "".join(buf)


def _kill_children_and_exit(signum, _frame):
    # Check shutdown at safe points so a signal cannot interrupt setup or cleanup.
    global _SHUTDOWN_CODE
    if _SHUTDOWN_CODE is None:
        _SHUTDOWN_CODE = 128 + signum
        _SHUTDOWN.set()
        for pg in list(_CHILD_PGIDS):
            _signal_group(pg, signal.SIGTERM)


# ---------- worker pool (multi-provider, fair-use) ----------
# A single-adapter override keeps the old env-based tests working.
_SINGLE_WORKER = os.environ.get("ORCH_WORKER_CMD")
_SINGLE_REVIEW = os.environ.get("ORCH_REVIEW_CMD")


def _workers_config_path():
    """FLEET_CONFIG points worker_pool at another workers.json; unset, the
    default is config/workers.json beside fleet.py."""
    env = os.environ.get("FLEET_CONFIG")
    return Path(env) if env else PKG / "config" / "workers.json"


def worker_pool():
    """Enabled workers as {name, weight, drain, fallback, worker, review} dicts.
    Adapter paths resolve relative to fleet.py's folder unless absolute. A
    review-only provider (claude: the critic) has no worker adapter, so it is
    never in the pool -- nothing here can hand it work."""
    if _SINGLE_WORKER:
        # A single-adapter override keeps the old env-based tests working. With
        # exactly one provider there is nobody else to review, so it is treated
        # as a drain provider and may review its own work.
        return [{"name": "single", "weight": 1.0, "drain": True,
                 "worker": _SINGLE_WORKER, "review": _SINGLE_REVIEW or _SINGLE_WORKER}]
    cfg = json.loads(_workers_config_path().read_text())
    pool = []
    for w in cfg.get("workers", []):
        if not w.get("enabled", True):
            continue
        if list(w.get("roles") or []) == ["review"]:
            continue
        pool.append({
            "name": w["name"], "weight": float(w.get("weight", 1.0)) or 1.0,
            "drain": bool(w.get("drain", False)),
            "fallback": bool(w.get("fallback", False)),
            "worker": str(PKG / w["worker"]),
            "review": str(PKG / w.get("review", w["worker"])),
            "auth_check": w.get("auth_check"),
        })
    return pool


_LIMIT_LOCK = threading.Lock()   # one bench per provider: keep the longest under concurrent limit reports


def _limit_flag(name):
    return HOME / f"limit.{name}.flag"


def _limited(name):
    try:
        with _limit_flag(name).open() as flag_file:
            try:
                flag = json.load(flag_file)
            except ValueError:
                flag = None
            if isinstance(flag, dict) and flag.get("source") in ("reset", "cooldown", "model-mismatch",
                                                                  "outage", "signed-out"):
                until = flag.get("until")
                if type(until) in (int, float) and -float("inf") < until < float("inf"):
                    return time.time() < until
            return time.time() < os.fstat(flag_file.fileno()).st_mtime + LIMIT_COOLDOWN
    except FileNotFoundError:
        return False


_BENCH_REASON = {"reset": "provider reset", "cooldown": "cooldown", "model-mismatch": "model mismatch",
                 "outage": "outage", "signed-out": "signed out"}


def _write_limit_flag(name, new_until, new_source):
    """Write the bench flag under one lock and return the flag kept. A
    concurrent or later report never shortens an active bench (the longest
    until wins); an expired or old-format flag is replaced."""
    now = time.time()
    HOME.mkdir(parents=True, exist_ok=True)
    flag = _limit_flag(name)
    # Read-compare-write under one lock, so concurrent limit reports keep the
    # longest bench: a later message without a reset time must not shorten an
    # active provider-reset bench.
    with _LIMIT_LOCK:
        try:
            with flag.open() as flag_file:
                existing = json.load(flag_file)
        except (OSError, ValueError):
            existing = None
        keep = (isinstance(existing, dict)
                and type(existing.get("until")) in (int, float)
                and -float("inf") < existing["until"] < float("inf")
                and now < existing["until"] > new_until)
        if keep:
            return existing
        kept = {"until": new_until, "source": new_source}
        with tempfile.TemporaryDirectory(dir=HOME) as temp_dir:
            pending = Path(temp_dir) / flag.name
            pending.write_text(json.dumps(kept))
            pending.replace(flag)
        return kept


def _set_limited(name, output, err=None):
    """Bench a provider until 60 s after the reset it printed, else for
    FLEET_COOLDOWN. ``output`` is the run's stdout and ``err`` its stderr when
    they are still separate: only the provider's own error lines are read for a
    reset time, never stdout prose that mentions some clock."""
    now = time.time()
    reset = parse_reset(output if err is None else _reset_text(output, err), now)
    if reset is None:
        new_until, new_source = now + LIMIT_COOLDOWN, "cooldown"
    else:
        new_until, new_source = reset + 60, "reset"
    kept = _write_limit_flag(name, new_until, new_source)
    try:
        budget.record_limit(name)
    except Exception as error:
        print(f"   [{name}] could not record the usage limit in the budget ledger: {error}",
              file=sys.stderr)
    clock = time.strftime("%H:%M", time.localtime(kept["until"]))
    reason = _BENCH_REASON.get(kept.get("source"), "cooldown")
    print(f"   [{name} benched until {clock} ({reason})]")


def _mismatch_line(out, err):
    """The adapter's MODEL MISMATCH line, redacted, stderr first: a stray
    'MODEL MISMATCH' in stdout must not beat the adapter's own stderr line."""
    for text in (err, out):
        if not text:
            continue
        for line in redact.redact(text).splitlines():
            if "MODEL MISMATCH" in line:
                return line.strip()
    return None


def _bench_mismatch(name, out, err):
    """Exit 86 means the adapter ran the wrong model: bench the provider with the
    same flag file and never-shorter rule as a usage limit, but never record it
    as a usage-limit hit in the budget ledger (it is not one)."""
    kept = _write_limit_flag(name, time.time() + MISMATCH_BENCH, "model-mismatch")
    line = _mismatch_line(out, err) or "MODEL MISMATCH"
    clock = time.strftime("%H:%M", time.localtime(kept["until"]))
    print(f"   [{name} benched until {clock} (model-mismatch)] {line}")


# ---------- sign-in check before a launch ----------
# A worker entry may carry "auth_check": an argv list that exits 0 when its CLI
# is signed in. preflight.check_auth runs it; a nonzero exit (or a command that
# cannot start) benches the provider instead of launching it and failing tasks
# on it. A timeout is unknown, not signed out: it never blocks a launch.
_AUTH_LOCK = threading.Lock()   # pool mode runs threads; the ok-cache is per process
_AUTH_OK = {}                   # provider name -> epoch of the last ok True check


def _auth_ttl():
    """FLEET_AUTH_TTL seconds a signed-in result is reused; 0 checks before every
    launch; missing, invalid or < 0 means the default 600."""
    try:
        value = int(os.environ.get("FLEET_AUTH_TTL", ""))
    except ValueError:
        return 600
    return value if value >= 0 else 600


def _provider_auth(provider):
    """The sign-in state of provider right before a launch, or None when there
    is nothing to check: no auth_check configured, or this process already saw
    ok True for it within the last FLEET_AUTH_TTL seconds. Only ok True is
    cached; a timeout (ok None) is never cached and never blocks."""
    if not provider.get("auth_check"):
        return None
    name = provider["name"]
    ttl = _auth_ttl()
    if ttl > 0:
        with _AUTH_LOCK:
            seen = _AUTH_OK.get(name)
        if seen is not None and time.time() - seen <= ttl:
            return None
    result = preflight.check_auth(provider)
    if result.get("ok") is True:
        with _AUTH_LOCK:
            _AUTH_OK[name] = time.time()
    return result


def _bench_signed_out(name, reason):
    """Bench a signed-out provider through the same limit flag and never-shorter
    rule as a usage limit, with source "signed-out", for FLEET_AUTH_BENCH seconds
    (default 1800; invalid or < 1 means 1800). A signed-out bench is NOT a usage
    limit: nothing is recorded in the budget ledger's limits table."""
    kept = _write_limit_flag(name, time.time() + _env_positive("FLEET_AUTH_BENCH", 1800),
                             "signed-out")
    clock = time.strftime("%H:%M", time.localtime(kept["until"]))
    print(f"{name} benched until {clock} (signed out: {reason})")


# ---------- outage breaker: a provider that fails without producing anything ----------
# A worker or review run that exits nonzero without leaving anything usable (an
# empty patch, no parseable verdict) is a provider problem, not bad work. Each
# provider's CONSECUTIVE such failures are counted in breaker.json; at
# FLEET_BREAKER_THRESHOLD the provider is benched for FLEET_OUTAGE_BENCH seconds.
BREAKER_PATH = HOME / "breaker.json"
_BREAKER_LOCK = threading.Lock()   # pool mode runs threads; breaker.json is shared
PROVIDER_FAILURE_CAP = 3           # a task escalates after its third provider failure


def _env_positive(name, default):
    """The positive integer env var name holds; default when missing, invalid or < 1."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value >= 1 else default


def _breaker_counts():
    """The {provider: consecutive provider failures} map stored in breaker.json."""
    try:
        data = json.loads(BREAKER_PATH.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: n for name, n in data.items()
            if isinstance(name, str) and type(n) is int and n > 0}


def _write_breaker(counts):
    """Write breaker.json atomically, the way the limit flags are written."""
    HOME.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=HOME) as temp_dir:
        pending = Path(temp_dir) / BREAKER_PATH.name
        pending.write_text(json.dumps(counts))
        pending.replace(BREAKER_PATH)


def _breaker_reset(provider):
    """A good run (worker exit 0, a review verdict that parsed) zeroes the
    provider's consecutive-failure count."""
    with _BREAKER_LOCK:
        counts = _breaker_counts()
        if provider in counts:
            del counts[provider]
            _write_breaker(counts)


def _note_provider_failure(provider):
    """Count one more consecutive provider failure for provider and bench it when
    the count reaches FLEET_BREAKER_THRESHOLD (default 3). The outage bench is a
    limit flag with source "outage" lasting FLEET_OUTAGE_BENCH seconds (default
    1800) under the same never-shorter rule; it is NOT a usage limit, so nothing
    is recorded in the budget ledger. Returns the new count."""
    threshold = _env_positive("FLEET_BREAKER_THRESHOLD", 3)
    with _BREAKER_LOCK:
        counts = _breaker_counts()
        n = counts.get(provider, 0) + 1
        if n >= threshold:
            counts.pop(provider, None)
            _write_breaker(counts)
            kept = _write_limit_flag(
                provider, time.time() + _env_positive("FLEET_OUTAGE_BENCH", 1800), "outage")
            clock = time.strftime("%H:%M", time.localtime(kept["until"]))
            print(f"{provider} benched until {clock} (outage: {n} failures in a row)")
        else:
            counts[provider] = n
            _write_breaker(counts)
        return n


def _last_stderr_line(err, limit=200):
    """The last non-empty stderr line, redacted, cut to at most limit characters."""
    line = ""
    for candidate in (err or "").splitlines():
        if candidate.strip():
            line = candidate
    return redact.redact(line)[:limit]


def _mark_provider_failure(conn, attempt_id):
    conn.execute("UPDATE attempts SET provider_failure=1 WHERE id=?", (attempt_id,))


def _provider_failure_count(conn, task_id):
    """A task's provider failures (worker and review attempts together), counted
    from the attempts table so the count survives restarts."""
    return conn.execute(
        "SELECT COUNT(*) c FROM attempts WHERE task_id=? AND COALESCE(provider_failure,0)=1",
        (task_id,)).fetchone()["c"]


def _escalate_provider_failures(conn, task_id, provider, code):
    """The per-task cap is reached: escalate the task (revisions unchanged, no
    lesson) and print the line."""
    conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task_id,))
    print(f"{task_id}: provider failed {PROVIDER_FAILURE_CAP} times without output "
          f"(last: {provider} exit {code}) -> escalated")


def _worker_provider_failure(conn, task, att_id, provider, code):
    """A worker run that exited nonzero and changed nothing: requeue the task
    (revisions unchanged, no lesson, no review) or escalate it at the per-task
    cap, and count the failure for the provider's outage breaker."""
    _mark_provider_failure(conn, att_id)
    _note_provider_failure(provider)
    n = _provider_failure_count(conn, task["id"])
    if n >= PROVIDER_FAILURE_CAP:
        _escalate_provider_failures(conn, task["id"], provider, code)
    else:
        conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {provider} failed (exit {code}, no changes) -> requeued "
              f"(provider failure {n}/{PROVIDER_FAILURE_CAP})")


def all_limited(pool):
    return bool(pool) and all(_limited(w["name"]) for w in pool)


def load_usage():
    try:
        return json.loads(USAGE_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def record_use(name):
    HOME.mkdir(parents=True, exist_ok=True)
    u = load_usage()
    u.setdefault(name, {"calls": 0})
    u[name]["calls"] += 1
    USAGE_PATH.write_text(json.dumps(u, indent=2))


def pick(pool, exclude=()):
    """Fair use: the available (not benched, not excluded) worker with the
    lowest calls-per-weight, chosen by tier -- drain providers first (the
    expiring seat is spent first), then providers that are neither drain nor
    fallback, then fallback providers, but only when every drain provider in
    the pool is benched (a disabled one is not in the pool; an available but
    excluded drain provider still blocks the fallback tier)."""
    usage = load_usage()
    avail = [w for w in pool if w["name"] not in exclude and not _limited(w["name"])]
    if not avail:
        return None
    drains = [w for w in avail if w.get("drain")]
    if drains:
        tier = drains
    else:
        plain = [w for w in avail if not w.get("fallback")]
        if plain:
            tier = plain
        elif all(_limited(w["name"]) for w in pool if w.get("drain")):
            tier = [w for w in avail if w.get("fallback")]
            if not tier:
                return None
        else:
            return None
    return min(tier, key=lambda w: usage.get(w["name"], {"calls": 0})["calls"] / w["weight"])


def _pick_any(pool, exclude=()):
    """Any available (not benched, not excluded) provider, lowest calls/weight
    first, with no drain/fallback tier gating. Used to review a pinned task:
    every other enabled provider may review it, fallback providers included
    even while a drain provider is unbenched."""
    usage = load_usage()
    avail = [w for w in pool if w["name"] not in exclude and not _limited(w["name"])]
    if not avail:
        return None
    return min(avail, key=lambda w: usage.get(w["name"], {"calls": 0})["calls"] / w["weight"])


# ---------- fallback mode (persisted in FLEET_HOME; one log line per switch) ----------
FALLBACK_MODE_PATH = HOME / "fallback_mode"
_MODE_LOCK = threading.Lock()


def _fallback_mode():
    try:
        return FALLBACK_MODE_PATH.read_text().strip() == "1"
    except OSError:
        return False


def _set_fallback_mode(on):
    HOME.mkdir(parents=True, exist_ok=True)
    if on:
        FALLBACK_MODE_PATH.write_text("1\n")
    else:
        FALLBACK_MODE_PATH.unlink(missing_ok=True)


def _note_worker_pick(pool, w):
    """Track fallback mode across picks, restarts and separate run invocations.
    A worker pick that lands on a fallback provider enters fallback mode; a
    worker pick that lands on a drain provider leaves it. Each switch is
    printed exactly once, guarded by a lock for pool mode."""
    with _MODE_LOCK:
        mode = _fallback_mode()
        if w.get("fallback") and not mode:
            _set_fallback_mode(True)
            drains = ",".join(p["name"] for p in pool if p.get("drain"))
            print(f"{drains} benched, falling back to {w['name']}")
        elif w.get("drain") and mode:
            _set_fallback_mode(False)
            print(f"{w['name']} back, resuming")


# ---------- git helpers ----------
def git(repo, *args, check=True, text=True):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=text, check=check)


def rev_parse(repo, ref):
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def add_worktree(repo, base_sha):
    wt = Path(tempfile.mkdtemp(prefix="fleet-wt-"))
    git(repo, "worktree", "add", "--detach", str(wt), base_sha)
    return wt


def drop_worktree(repo, wt):
    try:
        git(repo, "worktree", "remove", "--force", str(wt), check=False)
    finally:
        shutil.rmtree(wt, ignore_errors=True)


def capture_patch(wt, base_sha, paths="", task="", return_dropped=False):
    """Stage everything in the worktree, drop clear junk and out-of-paths
    scratch/log files the worker added (unless the task names one), and return
    (patch_bytes, tree_id) -- or (patch_bytes, tree_id, dropped) when
    return_dropped is True -- for the cleaned index, so verify_patch and the
    reviewer's apply match the stored patch byte for byte."""
    git(wt, "add", "-A")
    added = [os.fsdecode(name) for name in git(
        wt, "diff", "--cached", "--name-only", "--no-renames",
        "--diff-filter=A", "-z", base_sha, text=False).stdout.split(b"\0") if name]
    dropped = droppable_scratch_files(added, paths, task)
    if dropped:
        git(wt, "rm", "--cached", "-q", "--", *dropped)
    tree_id = git(wt, "write-tree").stdout.strip()
    # diff from base commit's tree to the staged tree, full and binary-safe
    proc = subprocess.run(["git", "-C", str(wt), "diff", "--cached", "--binary", base_sha],
                          capture_output=True, check=True)
    if return_dropped:
        return proc.stdout, tree_id, dropped
    return proc.stdout, tree_id


def verify_patch(repo, base_sha, patch_bytes, expected_tree):
    """Apply the patch to a fresh worktree at base and confirm the tree matches."""
    wt = add_worktree(repo, base_sha)
    try:
        ap = subprocess.run(["git", "-C", str(wt), "apply", "--index", "--whitespace=nowarn", "-"],
                            input=patch_bytes, capture_output=True)
        if ap.returncode != 0:
            return False, ap.stderr.decode(errors="replace")
        tree = git(wt, "write-tree").stdout.strip()
        return (tree == expected_tree), tree
    finally:
        drop_worktree(repo, wt)


# ---------- db ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, repo TEXT, base TEXT, base_sha TEXT, task TEXT,
  paths TEXT, acceptance TEXT, work_limit INTEGER, status TEXT,
  revisions INTEGER DEFAULT 0, created REAL
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
  started REAL, ended REAL, tree_id TEXT, digest TEXT, verdict TEXT,
  provider_failure INTEGER DEFAULT 0, dropped_files TEXT
);
CREATE TABLE IF NOT EXISTS patches (
  attempt_id TEXT PRIMARY KEY, task_id TEXT, base_sha TEXT,
  tree_id TEXT, digest TEXT, path TEXT
);
"""
# task.status: queued -> running -> (reviewing) -> ready | rejected | escalated
# close moves a task to applied or dropped until requeued.
# attempt.kind: worker | review ; attempt.status: launching | done | ambiguous
# attempt.provider_failure: 1 when the run failed without anything usable (outage breaker)
CLOSABLE_STATUSES = ("queued", "review_pending", "ready", "escalated", "rejected")


def db():
    HOME.mkdir(parents=True, exist_ok=True)
    ATTEMPTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE tasks ADD COLUMN last_feedback TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute("ALTER TABLE attempts ADD COLUMN provider_failure INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute("ALTER TABLE tasks ADD COLUMN writer TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists (NULL or empty = unpinned)
    try:
        conn.execute("ALTER TABLE attempts ADD COLUMN dropped_files TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    return conn


# ---------- receipts ----------
def attempt_dir(attempt_id):
    d = ATTEMPTS_DIR / attempt_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_receipt(attempt_id, name, data):
    (attempt_dir(attempt_id) / name).write_text(json.dumps(data, indent=2))


def has_receipt(attempt_id, name):
    return (attempt_dir(attempt_id) / name).exists()


# ---------- commands ----------
def _exclusion(path):
    try:
        guardrails.assert_allowed(path)
    except Exception as error:
        return f"excluded {os.fspath(path)!r}: {error}"
    return None


def _submission_repo(path):
    repo = str(Path(path).expanduser().resolve())
    reason = _exclusion(repo)
    if reason is not None:
        print(reason, file=sys.stderr)
        raise SystemExit(1)
    return repo


def _escalate_excluded(conn, task_id, repo, paths):
    for path in paths:
        reason = _exclusion(path)
        if reason is not None:
            conn.execute("UPDATE tasks SET status='escalated', last_feedback=? WHERE id=?",
                         (reason, task_id))
            print(f"{task_id}: {reason} -> escalated", file=sys.stderr)
            _lesson(repo, task_id, reason)
            return True
    return False


def cmd_submit(a):
    repo = _submission_repo(a.repo)
    base_sha = rev_parse(repo, a.base)
    payload = json.dumps({"repo": repo, "base_sha": base_sha, "task": a.task,
                          "paths": a.paths or "", "acceptance": a.acceptance or ""},
                         sort_keys=True)
    task_id = a.id or ("t_" + hashlib.sha256(payload.encode()).hexdigest()[:12])
    conn = db()
    row = conn.execute("SELECT id, status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row:
        print(f"{task_id} already exists (status={row['status']}); submit is idempotent")
        return
    conn.execute(
        "INSERT INTO tasks (id,repo,base,base_sha,task,paths,acceptance,work_limit,status,created)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (task_id, repo, a.base, base_sha, a.task, a.paths or "", a.acceptance or "",
         a.work_limit or DEFAULT_WORK_LIMIT, "queued", time.time()))
    print(f"submitted {task_id} base={base_sha[:10]} repo={repo}")


def _batch_task_id(t, repo):
    return t.get("id") or ("t_" + hashlib.sha256((repo + t["task"]).encode()).hexdigest()[:12])


def _batch_writer_pin(t, tid, enabled):
    """The validated writer pin of one batch line, or None when unpinned. A
    missing key, JSON null or "" means unpinned; anything else must be the name
    of an enabled provider (one of worker_pool() at submit time), otherwise the
    whole file is refused."""
    writer = t.get("writer")
    if writer is None or writer == "":
        return None
    if not isinstance(writer, str) or not writer.strip() or writer not in enabled:
        print(f"submit-batch: task {tid} has an invalid writer pin {writer!r}: it must be the "
              f"name of an enabled provider ({', '.join(sorted(enabled))})", file=sys.stderr)
        raise SystemExit(1)
    return writer


def cmd_submit_batch(a):
    repo = _submission_repo(a.repo)
    base_sha = rev_parse(repo, a.base)
    entries = []
    for line in Path(a.file).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        entries.append(json.loads(line))
    # Validate every writer pin before opening the db: one bad pin refuses the
    # whole file, so no task from it is queued.
    enabled = {w["name"] for w in worker_pool()}
    pins = {}
    for t in entries:
        tid = _batch_task_id(t, repo)
        pins[tid] = _batch_writer_pin(t, tid, enabled)
    conn = db()
    n = 0
    for t in entries:
        tid = _batch_task_id(t, repo)
        if conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
            print(f"skip {tid} (exists)")
            continue
        conn.execute(
            "INSERT INTO tasks (id,repo,base,base_sha,task,paths,acceptance,work_limit,status,created,writer)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, repo, a.base, base_sha, t["task"], t.get("paths", ""), t.get("acceptance", ""),
             t.get("work_limit", DEFAULT_WORK_LIMIT), "queued", time.time(), pins[tid]))
        print(f"queued {tid}: {t['task'][:60]}")
        n += 1
    print(f"{n} tasks queued")


_CLAIM_SKIP = threading.local()   # this thread's current drain pass (_Pass)


class _Pass:
    """One drain pass's state, every field guarded by lock. In pool mode every
    thread of the pass shares one _Pass: busy counts the threads processing a
    task, and skip holds the task ids parked as review_pending (no reviewer)
    that no thread of this pass may reclaim."""

    def __init__(self):
        self.lock = threading.RLock()  # reentrant: claim() holds it while _claim reads the skip set
        self.busy = 0
        self.skip = set()

    def claim(self, conn):
        """Claim one task and count this thread as busy in the same critical
        section, so a sibling that finds nothing claimable cannot mistake 'no
        task right now' for 'nobody is processing'. Returns the row or None."""
        with self.lock:
            task = _claim(conn)
            if task is not None:
                self.busy += 1
            return task

    def task_done(self):
        with self.lock:
            self.busy -= 1

    def is_busy(self):
        with self.lock:
            return self.busy > 0

    def skip_ids(self):
        with self.lock:
            return tuple(self.skip)

    def park(self, task_id):
        with self.lock:
            self.skip.add(task_id)

    def park_review_pending(self, conn, task_id):
        """Set a task to review_pending for lack of a reviewer and add it to the
        skip set in one critical section: claim() holds this lock while it reads
        statuses, so no thread of the pass can claim the task in the window
        between the status change and the park."""
        with self.lock:
            conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task_id,))
            self.skip.add(task_id)


def _runnable_writers():
    """The names of the providers that may write right now: in the pool and not
    benched (any limit flag source)."""
    return {w["name"] for w in worker_pool() if not _limited(w["name"])}


def _first_claimable(rows):
    """The first row a worker may run now, or None. A review_pending row is
    always claimable (it only needs a review); a queued row needs no writer pin
    or a runnable writer, so an unrunnable pinned task never uses up a run
    --once ahead of a runnable task."""
    runnable = None
    for row in rows:
        if row["status"] != "queued":
            return row
        writer = row["writer"] if "writer" in row.keys() else None
        if not writer:
            return row
        if runnable is None:
            runnable = _runnable_writers()
        if writer in runnable:
            return row
    return None


def _claim(conn):
    """Atomically move one claimable task to running. Returns the row or None.
    Tasks in this pass's skip set (parked as review_pending for lack of a
    reviewer) are not claimed again within the same pass, and a queued task
    whose writer pin is benched or gone stays queued for a later pass."""
    pas = getattr(_CLAIM_SKIP, "pas", None)
    skip = pas.skip_ids() if pas is not None else ()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        if skip:
            marks = ",".join("?" * len(skip))
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('queued','review_pending') "
                f"AND id NOT IN ({marks}) ORDER BY created",
                tuple(skip),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('queued','review_pending') ORDER BY created"
            ).fetchall()
        row = None if _SHUTDOWN.is_set() else _first_claimable(rows)
        if not row:
            conn.execute("COMMIT;")
            return None
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (row["id"],))
        conn.execute("COMMIT;")
        return row
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def _capacity_short(cap):
    """One line naming what a failed preflight.check_capacity() found short."""
    if cap["disk_free_mb"] < cap["min_disk_mb"]:
        return (f"low disk: {cap['disk_free_mb']} MiB free in {cap['path']}, "
                f"need {cap['min_disk_mb']} MiB")
    return (f"low memory: {cap['mem_available_mb']} MiB available, "
            f"need {cap['min_mem_mb']} MiB")


def _run_attempt(conn, task, kind, cmd, checkout, prompt, provider):
    """Launch an attempt with crash-safe receipts. Return its ID, exit code,
    stdout, stderr (the streams stay separate so the model-mismatch check can
    read the adapter's stderr line apart from its stdout) and whether fleet.py
    itself killed the run at its work limit."""
    _check_shutdown()
    attempt_id = f"{kind}_{uuid.uuid4().hex[:12]}"
    # persist launch INTENT before doing anything external
    conn.execute("INSERT INTO attempts (id,task_id,kind,status,started) VALUES (?,?,?,?,?)",
                 (attempt_id, task["id"], kind, "launching", time.time()))
    write_receipt(attempt_id, "start.json",
                  {"attempt": attempt_id, "task": task["id"], "kind": kind,
                   "cmd": cmd, "checkout": str(checkout), "t": time.time(), "provider": provider})
    pf = Path(checkout) / ".fleet_prompt.txt"
    pf.write_text(prompt)
    timed_out = False
    try:
        code, out, err = _stream_run(
            ["bash", cmd, str(checkout), str(pf)], task["work_limit"],
            _live_path(cmd, task["id"], kind), provider, kind)
        _check_shutdown()
    except subprocess.TimeoutExpired:
        timed_out = True
        code, out, err = 124, "", "timeout"
    finally:
        pf.unlink(missing_ok=True)
    _check_shutdown()
    # The tails are redacted before they are persisted; the returned output
    # below stays raw for usage-limit detection.
    write_receipt(attempt_id, "exit.json",
                  {"attempt": attempt_id, "code": code, "t": time.time(),
                   "stdout_tail": redact.redact(out[-6000:]),
                   "stderr_tail": redact.redact(err[-6000:])})
    conn.execute("UPDATE attempts SET status='done', ended=? WHERE id=?",
                 (time.time(), attempt_id))
    return attempt_id, code, out, err, timed_out


def latest_candidate(conn, task_id):
    """The most recent stored, intact candidate patch for a task, or None."""
    r = conn.execute("SELECT * FROM patches WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                     (task_id,)).fetchone()
    if not r:
        return None
    try:
        pb = Path(r["path"]).read_bytes()
    except FileNotFoundError:
        return None
    if hashlib.sha256(pb).hexdigest() != r["digest"]:
        return None
    return pb, r["tree_id"]


def _candidate_provider(conn, task_id):
    """The 'provider' recorded in start.json of the attempt that produced the
    task's latest stored candidate, or None when it cannot be determined."""
    r = conn.execute("SELECT attempt_id FROM patches WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                     (task_id,)).fetchone()
    if not r:
        return None
    try:
        start = json.loads((ATTEMPTS_DIR / r["attempt_id"] / "start.json").read_text())
    except (OSError, ValueError):
        return None
    return start.get("provider")


# ---------- shared queue rules (runner.py) ----------
def stray_files(added, paths, task_text):
    """Sorted [(path, why)] for the ADDED paths that are stray, why being
    "scratch/build file" or "outside declared paths", judged by the shared
    queue's own rule so fleet and the queue agree. runner is imported lazily:
    fleet.py still imports and runs without runner.py, only this raises."""
    import runner
    return runner.stray_files(list(added), paths or '', task_text or '')


def droppable_scratch_files(added, paths, task_text):
    """Sorted ADDED scratch/build/log paths dropped at capture, by the shared
    queue's rule (runner.droppable_scratch_files), so fleet and the queue
    capture the same cleaned patch."""
    import runner
    return runner.droppable_scratch_files(list(added), paths or '', task_text or '')


def outside_paths(changed, paths):
    """Sorted changed (modified/deleted) paths outside the declared paths, by
    the shared queue's rule (runner.outside_paths); [] when paths is empty."""
    import runner
    return runner.outside_paths(list(changed), paths or '')


def _staged_names(wt, base_sha, diff_filter):
    """Repo-relative names the staged diff against base_sha reports for
    diff_filter ("A" added, "MD" modified/deleted): raw -z names decoded."""
    out = git(wt, "diff", "--cached", "--name-only", "--no-renames",
              f"--diff-filter={diff_filter}", "-z", base_sha, text=False).stdout
    return [os.fsdecode(name) for name in out.split(b"\0") if name]


def _do_review(conn, task, patch_bytes, tree_id, pool, worker_name=None):
    """Pick a reviewer (a drain worker's output may be reviewed by pick(pool),
    self-review allowed; any other worker's output only by
    pick(pool, exclude=[worker]), never by the same provider -- except that a
    pinned task is never reviewed by its writer even when that writer is a
    drain provider: any other enabled, non-limited provider may review it,
    fallback providers included), run it, record usage, and apply the verdict.
    Returns False if no reviewer is available right now (task parked as
    review_pending, candidate kept), or the string "capacity" when disk/memory
    is too short to launch the review."""
    _check_shutdown()
    pin = task["writer"] if "writer" in task.keys() else None
    worker = next((w for w in pool if w["name"] == worker_name), None)
    if pin:
        # The pin comes from tasks.writer, so it also holds on a review_pending
        # re-review where the candidate's provider cannot be determined.
        exclude = [pin] + ([worker_name] if worker_name and worker_name != pin else [])
        rev = _pick_any(pool, exclude)
    elif worker and worker.get("drain"):
        rev = pick(pool)  # a drain provider reviews its own work (cheapest way to drain it)
    else:
        rev = pick(pool, exclude=[worker_name] if worker_name else [])
    if not rev:
        pas = getattr(_CLAIM_SKIP, "pas", None)
        if pas is not None:
            pas.park_review_pending(conn, task["id"])
        else:
            conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: no reviewer available -> review_pending (patch kept)")
        return False
    # Capacity gate: before the review attempt creates its worktree. The task
    # goes back to review_pending (the status it was claimed from), not counted
    # as a revision or rejection, and this thread's pass ends like a benched
    # provider, so burn retries after its cooldown.
    cap = preflight.check_capacity()
    if not cap["ok"]:
        line = _capacity_short(cap)
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {line} -> review not launched, review_pending")
        return "capacity"
    # Sign-in gate: before the task is set to 'reviewing'. A signed-out reviewer
    # is benched (source "signed-out") and the task goes back to review_pending
    # with the candidate kept, revisions unchanged and no lesson, like a
    # review-side usage limit.
    auth = _provider_auth(rev)
    if auth is not None and auth.get("ok") is False:
        _bench_signed_out(rev["name"], auth.get("reason") or "")
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {rev['name']} signed out (review) -> review_pending (patch kept)")
        return True
    conn.execute("UPDATE tasks SET status='reviewing' WHERE id=?", (task["id"],))
    try:
        verdict, rout, rerr, rcode = _review(conn, task, patch_bytes, tree_id, rev["review"], rev["name"])
    except SystemExit:
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (task["id"],))
        raise
    if not verdict.get("acceptance_failed") and verdict.get("review_ran") is not False:
        record_use(rev["name"])  # a gated attempt never launched the reviewer adapter
    v = verdict.get("verdict")
    if v == "limit":
        _set_limited(rev["name"], rout, rerr)
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {rev['name']} usage limit (review) -> review_pending (patch kept)")
    elif v == "mismatch":
        # the reviewer ran the wrong model: the verdict is ignored, the candidate
        # is kept and the task goes back to review_pending
        _bench_mismatch(rev["name"], rout, rerr)
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {rev['name']} wrong model (review) -> review_pending (patch kept)")
    elif v == "provider_failure":
        # the reviewer failed without a parseable verdict: a provider problem, not
        # bad work. The candidate is kept and the task goes back to review_pending
        # (or escalates at the per-task cap); these attempts do not count toward
        # the "review unusable" escalation below.
        n = _provider_failure_count(conn, task["id"])
        if n >= PROVIDER_FAILURE_CAP:
            _escalate_provider_failures(conn, task["id"], rev["name"], rcode)
        else:
            conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {rev['name']} failed (exit {rcode}, no verdict) -> review_pending "
                  f"(provider failure {n}/{PROVIDER_FAILURE_CAP}, patch kept)")
    elif v == "retry":
        n = conn.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=? AND kind='review' "
            "AND COALESCE(provider_failure,0)=0", (task["id"],)).fetchone()["c"]
        if n >= 3:
            reason = f"review unusable {n}x ({rev['name']})"
            conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {reason} -> escalated")
            _lesson(task["repo"], task["id"], reason)
        else:
            conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
            print(f"{task['id']}: review unusable ({rev['name']}) -> re-review (patch kept)")
    elif v == "pass":
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (task["id"],))
        print(f"{task['id']}: PASS (reviewed by {rev['name']}) -> ready")
    elif task["revisions"] >= 1:
        reason = verdict.get("reason", "")
        conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
        print(f"{task['id']}: rejected twice -> escalated. reason: {reason}")
        _lesson(task["repo"], task["id"], reason)
    else:
        reason = verdict.get("reason", "")
        conn.execute("UPDATE tasks SET status='queued', revisions=revisions+1, last_feedback=? WHERE id=?",
                     (reason, task["id"]))
        print(f"{task['id']}: rejected (1st) -> revision. reason: {reason}")
        _lesson(task["repo"], task["id"], reason)
    return True


def process_claimed(task, conn):
    _check_shutdown()
    pool = worker_pool()
    # review-only path: worker already produced a candidate, just re-review it
    if task["status"] == "review_pending":
        cand = latest_candidate(conn, task["id"])
        if not cand:
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            print(f"{task['id']}: no stored candidate -> requeued for worker")
            return
        patch_bytes, tree_id = cand
        print(f"claimed {task['id']} (re-review)")
        # the worker is the provider of the attempt that produced the candidate;
        # if that is missing, any reviewer is allowed
        return _do_review(conn, task, patch_bytes, tree_id, pool,
                          worker_name=_candidate_provider(conn, task["id"]))

    pin = task["writer"] if "writer" in task.keys() else None
    if pin:
        # A pinned task is only ever leased to its writer: resolve the writer
        # directly from the pool, bypassing the drain/fallback tier gating, and
        # never note the pick (a pinned fallback provider must not flip
        # fallback mode). A benched or missing writer leaves the task queued
        # with revisions unchanged; it is never handed to another provider.
        w = next((p for p in pool if p["name"] == pin), None)
        if w is None or _limited(pin):
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            return
    else:
        w = pick(pool)
        if not w:
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            return
        _note_worker_pick(pool, w)
    print(f"claimed {task['id']} -> worker={w['name']}")
    repo, base_sha = task["repo"], task["base_sha"]
    # Capacity gate: before creating the worker's worktree, so a short disk or
    # memory never launches anything. The task goes back to queued (not counted
    # as a revision or rejection) and this thread's pass ends like a benched
    # provider, so burn retries after its cooldown.
    cap = preflight.check_capacity()
    if not cap["ok"]:
        line = _capacity_short(cap)
        conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {line} -> worker not launched, requeued")
        return "capacity"
    # Sign-in gate: before the worker's worktree is created. A signed-out
    # provider is benched (source "signed-out") and the task goes back to
    # queued with revisions unchanged and no lesson, like a usage-limit bench.
    auth = _provider_auth(w)
    if auth is not None and auth.get("ok") is False:
        _bench_signed_out(w["name"], auth.get("reason") or "")
        conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {w['name']} signed out (worker) -> requeued")
        return
    wt = add_worktree(repo, base_sha)
    try:
        if _escalate_excluded(conn, task["id"], repo, (repo, wt)):
            return
        prompt = (f"Task: {task['task']}\n"
                  f"Only edit files under: {task['paths'] or '(repo)'}\n"
                  f"Acceptance: {task['acceptance'] or '(none given)'}\n"
                  "Edit files in this working directory only. Do not commit or push.")
        ctx = _memory_context(repo)
        if ctx:
            prompt = ctx + "\n" + prompt
        fb = task["last_feedback"] if "last_feedback" in task.keys() else None
        if task["revisions"] and fb:
            cand = latest_candidate(conn, task["id"])
            prior = cand[0].decode("utf-8", "replace")[:3000] if cand else ""
            prompt += (f"\n\nThis is a REVISION. A previous attempt was rejected.\n"
                       f"Reviewer feedback: {fb}\n"
                       f"Fix specifically that problem; keep the rest. Previous attempt's diff:\n{prior}")
        att_id, code, wout, werr, timed_out = _run_attempt(conn, task, "worker", w["worker"], wt,
                                                           prompt, w["name"])
        record_use(w["name"])
        if code == MISMATCH_EXIT:
            # the adapter ran Vibe with the wrong model: discard the run entirely
            # (no patch captured, nothing reviewed) and requeue the task
            _bench_mismatch(w["name"], wout, werr)
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {w['name']} wrong model (worker) -> requeued (no patch captured)")
            return
        # A worker's own prose can mention rate limits (issue #24): only the
        # provider's own error lines count, and only a FAILED run can be one.
        if code != 0 and limit_error_lines(wout, werr):
            _set_limited(w["name"], wout, werr)
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {w['name']} usage limit (worker) -> requeued")
            return
        if code == 0:
            _breaker_reset(w["name"])  # a clean exit is a good run for the breaker
        patch_bytes, tree_id, dropped = capture_patch(
            wt, base_sha, task["paths"], task["task"], return_dropped=True)
        conn.execute("UPDATE attempts SET dropped_files=? WHERE id=?",
                     (json.dumps(dropped), att_id))
        if dropped:
            print(f"{task['id']}: dropped at capture: {', '.join(dropped)}")
        # Include both paths of a rename and preserve Git's raw filenames.
        changed = git(wt, "diff", "--cached", "--name-only", "-z", "--no-renames",
                      base_sha, "--", text=False).stdout
        paths = (os.path.join(wt, os.fsdecode(path)) for path in changed.split(b"\0") if path)
        if _escalate_excluded(conn, task["id"], repo, paths):
            return
        if not patch_bytes.strip():
            if code != 0 and not timed_out:
                # nonzero exit, not a usage limit, not a wrong model, not killed at
                # the work limit, and no changes: the provider failed, not the work
                _worker_provider_failure(conn, task, att_id, w["name"], code)
                return
            conn.execute("UPDATE tasks SET status='rejected' WHERE id=?", (task["id"],))
            print(f"{task['id']}: worker produced no changes -> rejected")
            _lesson(repo, task["id"], "worker produced no changes")
            return
        digest = hashlib.sha256(patch_bytes).hexdigest()
        ok, got = verify_patch(repo, base_sha, patch_bytes, tree_id)
        if not ok:
            reason = f"patch does not reproduce its tree ({got})"
            conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {reason} -> escalated")
            _lesson(repo, task["id"], reason)
            return
        patch_path = attempt_dir(att_id) / "candidate.patch"
        patch_path.write_bytes(patch_bytes)
        conn.execute("INSERT OR REPLACE INTO patches VALUES (?,?,?,?,?,?)",
                     (att_id, task["id"], base_sha, tree_id, digest, str(patch_path)))
        conn.execute("UPDATE attempts SET tree_id=?, digest=? WHERE id=?",
                     (tree_id, digest, att_id))
    finally:
        drop_worktree(repo, wt)
    # review as a separate step, by a different provider when possible
    return _do_review(conn, task, patch_bytes, tree_id, pool, worker_name=w["name"])


def _worker_loop(once, pas=None):
    """One consumer: claim and process tasks until the queue is empty or every
    provider is benched on a usage limit. A task parked as review_pending for
    lack of a reviewer is not reclaimed within the same pass, so the pass ends
    when nothing else is claimable. In pool mode (a pass shared by several
    threads) a thread that finds nothing claimable does not exit while a
    sibling thread of the pass is still processing: it waits about a second
    and claims again, so a task queued mid-pass starts before the busy
    thread finishes."""
    conn = db()
    pool = worker_pool()
    shared = pas is not None
    if pas is None:
        pas = _Pass()   # single-threaded modes: this thread's own pass
    _CLAIM_SKIP.pas = pas
    try:
        while not _SHUTDOWN.is_set():
            if all_limited(pool):  # every provider exhausted; let the supervisor wait
                return
            task = pas.claim(conn)
            if not task:
                if once or not shared:
                    return
                # nothing claimable right now; the pass goes on while any
                # thread of it is still processing a task
                if not pas.is_busy():
                    return
                if _SHUTDOWN.wait(1.0):  # ~1s between claims; SIGTERM unwinds promptly
                    return
                continue
            try:
                no_reviewer = process_claimed(task, conn)
            except Exception as e:
                conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
                print(f"{task['id']}: error {redact.redact(str(e))} -> escalated")
                _lesson(task["repo"], task["id"], f"error {e}")
                no_reviewer = False
            finally:
                pas.task_done()
            if no_reviewer is False:
                # parked as review_pending for lack of a reviewer: not claimable again this pass
                pas.park(task["id"])
            if no_reviewer == "capacity":
                # disk or memory short: end this thread's pass the way a benched
                # provider does; burn retries the requeued task after its cooldown
                return
            if once:
                return
    finally:
        _CLAIM_SKIP.pas = None


def _queued_count():
    return db().execute(
        "SELECT COUNT(*) c FROM tasks WHERE status IN ('queued','review_pending','running','reviewing')"
    ).fetchone()["c"]


def drain_pool(pool):
    reconcile(db())  # resolve any crash before starting new work
    pool = max(1, pool or 1)
    if pool == 1:
        _worker_loop(once=False)
        _check_shutdown()
        return
    pas = _Pass()   # one pass shared by every thread, so a task queued mid-pass is picked up
    threads = [threading.Thread(target=_worker_loop, args=(False, pas), daemon=True) for _ in range(pool)]
    for t in threads:
        if _SHUTDOWN.is_set():
            break
        t.start()
    deadline = None
    while any(t.is_alive() for t in threads):
        if _SHUTDOWN.is_set():
            if deadline is None:
                deadline = time.monotonic() + 20
            if time.monotonic() >= deadline:
                break
        time.sleep(0.1)
    _check_shutdown()


def cmd_run(a):
    reconcile(db())
    if not _queued_count():
        print("no queued tasks")
        return
    if a.once:
        _worker_loop(once=True)
        return
    pool = max(1, a.pool or 1)
    print(f"draining queue with {pool} concurrent workers...")
    drain_pool(pool)
    print("pool drained")


def cmd_burn(a):
    """Keep draining the queue, backing off on usage limits and resuming
    after the window resets, until nothing is left queued (or forever)."""
    pool = max(1, a.pool or 1)
    cooldown = a.cooldown or LIMIT_COOLDOWN
    while True:
        # Each pass retries whichever providers are available again.
        drain_pool(pool)
        q = _queued_count()
        if q == 0 and not a.forever:
            print(f"{time.strftime('%H:%M:%S')} burn complete: nothing left queued")
            return
        print(f"{time.strftime('%H:%M:%S')} {q} task(s) still queued (limit/backoff); "
              f"sleeping {cooldown}s then resuming (this is what carries it across the window reset)")
        remaining = cooldown
        deadline = time.monotonic() + remaining
        while remaining > 0.25:
            time.sleep(0.25)
            _check_shutdown()
            remaining = max(0, deadline - time.monotonic())
        time.sleep(remaining)
        _check_shutdown()


def _review(conn, task, patch_bytes, tree_id, review_cmd, provider):
    _check_shutdown()
    attempt_id = f"review_{uuid.uuid4().hex[:12]}"
    conn.execute("INSERT INTO attempts (id,task_id,kind,status,started,tree_id) VALUES (?,?,?,?,?,?)",
                 (attempt_id, task["id"], "review", "launching", time.time(), tree_id))
    # Review the INTEGRATED result: apply the candidate into a fresh worktree so
    # the reviewer can read the whole repo (DESIGN.md, config, etc.) in context.
    wt = add_worktree(task["repo"], task["base_sha"])
    verdict = None
    review_output = ""
    rout = rerr = ""
    rcode = None
    try:
        d = attempt_dir(attempt_id)
        # The reviewer's name goes into start.json only when the reviewer adapter
        # is about to launch. A gated attempt (the candidate patch did not apply,
        # added stray files, or the acceptance command failed or timed out) ends
        # before that, so its start.json keeps "provider": null and no receipt
        # names a reviewer.
        start = {"attempt": attempt_id, "task": task["id"], "t": time.time(),
                 "provider": None, "checkout": str(wt)}
        write_receipt(attempt_id, "start.json", start)
        (d / "candidate.patch").write_bytes(patch_bytes)
        spec = d / "review_input.json"
        spec_data = {"task": task["task"], "acceptance": task["acceptance"],
                     "paths": task["paths"], "base": task["base_sha"]}
        spec.write_text(json.dumps(spec_data))
        ap = subprocess.run(["git", "-C", str(wt), "apply", "--index", "--whitespace=nowarn", "-"],
                            input=patch_bytes, capture_output=True)
        # Files the patch ADDS are judged against the task's declared paths and
        # task text before anything else runs: a stray add rejects the candidate
        # without running acceptance or the reviewer (a gated attempt).
        strays = (stray_files(_staged_names(wt, task["base_sha"], "A"),
                              task["paths"], task["task"])
                  if ap.returncode == 0 else [])
        if ap.returncode != 0:
            verdict = {"verdict": "reject", "review_ran": False,
                       "reason": "candidate patch did not apply for review"}
        elif strays:
            verdict = {"verdict": "reject", "review_ran": False,
                       "stray_files": [path for path, _ in strays],
                       "reason": "Stray files added (remove them): "
                                 + ", ".join(f"{path} ({why})" for path, why in strays)}
        else:
            acceptance = (task["acceptance"] or "").strip()
            if acceptance:
                # Acceptance check: run in the review worktree with the candidate
                # applied, before any reviewer adapter is launched. A failure is a
                # reject verdict, but no review run happened (no ledger/usage record).
                work_limit = task["work_limit"] or DEFAULT_WORK_LIMIT
                timed_out, acode, aout = _run_acceptance(wt, acceptance, work_limit)
                if timed_out:
                    verdict = {"verdict": "reject", "acceptance_failed": True, "review_ran": False,
                               "reason": _failure_reason(f"acceptance timed out after {work_limit}s", aout)}
                elif acode != 0:
                    verdict = {"verdict": "reject", "acceptance_failed": True, "review_ran": False,
                               "reason": _failure_reason(f"acceptance failed (exit {acode})", aout)}
                else:
                    spec_data["acceptance_result"] = {"code": 0,
                                                      "output_tail": redact.redact(aout[-1500:])}
                    spec.write_text(json.dumps(spec_data))
            if verdict is None:
                # Modified or deleted files outside the declared paths are not
                # rejected; the reviewer judges them, so name them in the input.
                outside = outside_paths(_staged_names(wt, task["base_sha"], "MD"), task["paths"])
                if outside:
                    spec_data["modified_outside_paths"] = outside
                    spec_data["task"] += ("\n\nModified outside declared paths "
                                          "(judge whether each change belongs to this task): "
                                          + ", ".join(outside))
                    spec.write_text(json.dumps(spec_data))
                # The reviewer adapter is about to launch: only now does the
                # receipt name its provider (other fields unchanged).
                start["provider"] = provider
                write_receipt(attempt_id, "start.json", start)
                rcode, rout, rerr = _stream_run(
                    ["bash", review_cmd, str(wt), str(spec)], task["work_limit"],
                    _live_path(review_cmd, task["id"], "review"), provider, "review")
                _check_shutdown()
                if rcode == MISMATCH_EXIT:
                    # wrong model: the verdict is ignored upstream, the candidate kept
                    verdict = {"verdict": "mismatch"}
                else:
                    # The verdict is read BEFORE any limit wording: a reviewer
                    # that printed one did its job, whatever it also wrote on
                    # stderr and whatever it exited with (issue #24).
                    raw = rout.strip()
                    verdict = parse_verdict(rout)
                    if verdict is not None:
                        _breaker_reset(provider)  # the provider answered with a verdict
                    elif rcode != 0 and limit_error_lines(rout, rerr):
                        verdict = {"verdict": "limit"}
                    elif rcode != 0:
                        # nonzero exit without a parseable verdict: the reviewer
                        # itself failed, which is a provider problem, not a retry
                        verdict = {"verdict": "provider_failure",
                                   "reason": f"{provider} exit {rcode}: "
                                             f"{_last_stderr_line(rerr)}"}
                        _note_provider_failure(provider)
                    else:
                        verdict = {"verdict": "retry", "reason": f"unparseable review output: {raw[-200:]}"}
    except subprocess.TimeoutExpired:
        verdict = {"verdict": "retry", "reason": "review timeout"}
    finally:
        drop_worktree(task["repo"], wt)
    _check_shutdown()
    # The verdict's reason can quote worker/reviewer output; redact it before it
    # is persisted (exit.json receipt, attempts.verdict) or shown (burn output,
    # last_feedback, lessons via _do_review). The raw streams returned to the
    # caller stay unredacted for usage-limit detection and parse_reset.
    if isinstance(verdict, dict) and verdict.get("reason"):
        verdict["reason"] = redact.redact(verdict["reason"])
    write_receipt(attempt_id, "exit.json", {"attempt": attempt_id, "verdict": verdict, "t": time.time()})
    pf = 1 if isinstance(verdict, dict) and verdict.get("verdict") == "provider_failure" else 0
    conn.execute("UPDATE attempts SET status='done', ended=?, verdict=?, provider_failure=? WHERE id=?",
                 (time.time(), json.dumps(verdict), pf, attempt_id))
    return verdict, rout, rerr, rcode


def reconcile(conn=None):
    """Runs at supervisor start / between burn passes, when no worker is live.
    Retry interrupted work up to the per-task escalation threshold, resuming
    review when an intact candidate is available."""
    conn = conn or db()
    for r in conn.execute(
        "SELECT * FROM attempts WHERE status='launching' AND NOT EXISTS ("
        "SELECT 1 FROM tasks WHERE id=attempts.task_id AND status IN ('applied','dropped'))"
    ).fetchall():
        conn.execute("UPDATE attempts SET status=?, ended=? WHERE id=?",
                     ("done" if has_receipt(r["id"], "exit.json") else "ambiguous",
                      time.time(), r["id"]))
    for t in conn.execute("SELECT * FROM tasks WHERE status IN ('running','reviewing')").fetchall():
        interrupted = conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE task_id=? AND status='ambiguous'",
            (t["id"],),
        ).fetchone()[0]
        if interrupted >= MAX_INTERRUPTED:
            reason = f"interrupted {interrupted} times, escalated by reconcile"
            updated = conn.execute(
                "UPDATE tasks SET status='escalated', last_feedback=? "
                "WHERE id=? AND status IN ('running','reviewing')",
                (reason, t["id"]),
            )
            if updated.rowcount:
                _lesson(t["repo"], t["id"], reason)
            continue
        nxt = "review_pending" if latest_candidate(conn, t["id"]) else "queued"
        conn.execute("UPDATE tasks SET status=? WHERE id=? AND status IN ('running','reviewing')",
                     (nxt, t["id"]))


def cmd_reconcile(a):
    reconcile()
    print("reconcile done")


def cmd_requeue(a):
    conn = db()
    status = a.status or "escalated"
    ids = ([a.id] if a.id else
           [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE status=?", (status,))])
    for tid in ids:
        conn.execute("UPDATE tasks SET status='queued', revisions=0 WHERE id=?", (tid,))
        # ambiguous attempts from before the requeue no longer count toward
        # MAX_INTERRUPTED in reconcile
        conn.execute("UPDATE attempts SET status='ambiguous_cleared' WHERE task_id=? AND status='ambiguous'",
                     (tid,))
        print(f"requeued {tid}")
    print(f"{len(ids)} task(s) requeued")


def cmd_close(a):
    conn = db()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if a.id is not None:
            task = conn.execute("SELECT id, status FROM tasks WHERE id=?", (a.id,)).fetchone()
            if task is None:
                sys.exit(f"no such task {a.id}")
            if task["status"] not in CLOSABLE_STATUSES:
                sys.exit(f"{a.id} is {task['status']} and cannot be closed")
            ids = [a.id]
        else:
            ids = [row["id"] for row in conn.execute(
                "SELECT id FROM tasks WHERE status=? ORDER BY created", (a.status,)
            )]
        conn.executemany("UPDATE tasks SET status=? WHERE id=?", ((a.outcome, tid) for tid in ids))
    for tid in ids:
        print(f"closed {tid} as {a.outcome}")
    print(f"{len(ids)} task(s) closed")


def cmd_status(a):
    conn = db()
    q, params = "SELECT * FROM tasks", ()
    if a.id is not None:
        q += " WHERE id=?"
        params = (a.id,)
    elif not a.include_closed:
        q += " WHERE status IS NOT 'applied' AND status IS NOT 'dropped'"
    rows = conn.execute(q + " ORDER BY created", params).fetchall()
    for t in rows:
        line = (f"{t['id']}  {t['status']:10} rev={t['revisions']} base={t['base_sha'][:10]}"
                f"  {t['task'][:60]}")
        writer = t["writer"] if "writer" in t.keys() else None
        if writer:
            line += f" writer={writer}"
        print(line)
        for at in conn.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY started", (t["id"],)):
            extra = at["verdict"] or at["digest"] or ""
            print(f"    - {at['kind']:6} {at['status']:9} {str(extra)[:70]}")


def cmd_export(a):
    conn = db()
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (a.id,)).fetchone()
    if not t:
        sys.exit(f"no such task {a.id}")
    if t["status"] != "ready":
        sys.exit(f"{a.id} is {t['status']}, only 'ready' tasks export")
    p = conn.execute("SELECT * FROM patches WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (a.id,)).fetchone()
    patch_bytes = Path(p["path"]).read_bytes()
    if hashlib.sha256(patch_bytes).hexdigest() != p["digest"]:
        sys.exit("DIGEST MISMATCH: stored patch changed on disk, refusing to export")
    out = Path(a.out or (HOME / "export" / a.id)).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "change.patch").write_bytes(patch_bytes)   # code: byte for byte, never redacted
    (out / "APPLY.md").write_text(redact.redact(
        f"# Apply {a.id}\n\n"
        f"Reviewed and approved. Base `{p['base_sha']}`, expected tree `{p['tree_id']}`.\n\n"
        f"```\n"
        f"cd {t['repo']}\n"
        f"git switch -c fleet/{a.id} {p['base_sha']}\n"
        f"git apply --index {out / 'change.patch'}\n"
        f"test \"$(git write-tree)\" = \"{p['tree_id']}\" && echo TREE_OK\n"
        f"# run the acceptance check: {t['acceptance'] or '(none)'}\n"
        f"git commit -s -m \"<your message>\"\n"
        f"# then push from your own account\n"
        f"```\n"))
    print(f"exported to {out} (base {p['base_sha'][:10]}, tree {p['tree_id'][:10]})")
    print(f"next: read {out / 'APPLY.md'} and apply it yourself")


_COLORS = {"codex": "36", "vibe": "33", "antigravity": "35"}


def cmd_watch(a):
    """Follow what the workers are doing right now. Tails every live log under
    ~/.fleet/live (or one provider with --only), printing new lines as they land."""
    root = LIVE_DIR / a.only if a.only else LIVE_DIR
    root.mkdir(parents=True, exist_ok=True)
    offsets, last = {}, None
    start = time.time()
    print(f"watching {root} (Ctrl-C to stop)", flush=True)
    while True:
        for f in sorted(root.rglob("*.log"), key=lambda x: x.stat().st_mtime):
            try:
                size = f.stat().st_size
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if f not in offsets:
                # on first sight, replay the tail of logs touched recently, skip old ones
                if mtime < start - a.since:
                    offsets[f] = size
                    continue
                offsets[f] = max(0, size - a.backlog)
            if size <= offsets[f]:
                continue
            with open(f, "r", errors="replace") as fh:
                fh.seek(offsets[f])
                chunk = fh.read()
                offsets[f] = fh.tell()
            provider = f.parent.name
            _, task_id, kind = (f.stem.split(".") + ["", ""])[:3]
            tag = f"[{provider} {kind} {task_id}]"
            if sys.stdout.isatty() and provider in _COLORS:
                tag = f"\033[{_COLORS[provider]}m{tag}\033[0m"
            if last != f:
                print(f"\n{tag}" if a.only else "", flush=True)
                last = f
            for line in chunk.splitlines():
                print(f"  {line}" if a.only else f"{tag} {line}", flush=True)
        time.sleep(1)


# With FLEET_QUEUE_URL set, these commands go to the shared queue through
# fleet_queue_cli.py; the ones that would run work on this machine are refused
# so the same task cannot run twice.
_QUEUE_FORWARD_CMDS = ("submit", "submit-batch", "status", "requeue")
_QUEUE_REFUSED_CMDS = {"burn": "", "run": "", "export": "; use queue_export.py instead"}


def _shared_queue_hook(cmd, argv):
    """When FLEET_QUEUE_URL is set, handle cmd via the shared queue: forward
    queue commands to fleet_queue_cli.main(argv) and refuse burn/run/export.
    Returns an exit status when the hook handled the command, else None."""
    if not os.environ.get("FLEET_QUEUE_URL"):
        return None
    if cmd in _QUEUE_FORWARD_CMDS:
        import fleet_queue_cli  # lazy: fleet.py must import even without it
        return fleet_queue_cli.main(argv)
    if cmd in _QUEUE_REFUSED_CMDS:
        sys.stderr.write(f"fleet.py: {cmd} is disabled while FLEET_QUEUE_URL is set"
                         f"{_QUEUE_REFUSED_CMDS[cmd]}\n")
        return 2
    return None


def main():
    # Before anything else: a dumpable process hands its own environment to
    # every child it spawns, through /proc/<pid>/environ.
    _harden_process_procfs()
    ap = argparse.ArgumentParser(prog="fleet.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit"); s.add_argument("--repo", required=True)
    s.add_argument("--base", default="HEAD"); s.add_argument("--task", required=True)
    s.add_argument("--paths"); s.add_argument("--acceptance")
    s.add_argument("--work-limit", type=int, dest="work_limit"); s.add_argument("--id")
    s.set_defaults(fn=cmd_submit)
    r = sub.add_parser("run"); r.add_argument("--once", action="store_true")
    r.add_argument("--pool", type=int, default=1); r.set_defaults(fn=cmd_run)
    sb = sub.add_parser("submit-batch"); sb.add_argument("--repo", required=True)
    sb.add_argument("--base", default="HEAD"); sb.add_argument("--file", required=True)
    sb.set_defaults(fn=cmd_submit_batch)
    bn = sub.add_parser("burn"); bn.add_argument("--pool", type=int, default=5)
    bn.add_argument("--cooldown", type=int); bn.add_argument("--forever", action="store_true")
    bn.set_defaults(fn=cmd_burn)
    rq = sub.add_parser("requeue"); rq.add_argument("--status", default="escalated")
    rq.add_argument("--id"); rq.set_defaults(fn=cmd_requeue)
    cl = sub.add_parser("close", help="retire tasks from the queue")
    target = cl.add_mutually_exclusive_group(required=True)
    target.add_argument("--id")
    target.add_argument("--status", choices=CLOSABLE_STATUSES)
    cl.add_argument("--as", dest="outcome", choices=("applied", "dropped"), default="dropped")
    cl.set_defaults(fn=cmd_close)
    st = sub.add_parser("status"); st.add_argument("--id")
    st.add_argument("--all", dest="include_closed", action="store_true", help="include closed tasks")
    st.set_defaults(fn=cmd_status)
    e = sub.add_parser("export"); e.add_argument("--id", required=True); e.add_argument("--out")
    e.set_defaults(fn=cmd_export)
    rc = sub.add_parser("reconcile"); rc.set_defaults(fn=cmd_reconcile)
    w = sub.add_parser("watch"); w.add_argument("--only", help="codex | vibe | antigravity")
    w.add_argument("--since", type=int, default=600, help="replay logs touched in the last N seconds")
    w.add_argument("--backlog", type=int, default=4000, help="bytes of each recent log to replay")
    w.set_defaults(fn=cmd_watch)
    a = ap.parse_args()
    hook_status = _shared_queue_hook(a.cmd, sys.argv[1:])
    if hook_status is not None:
        sys.exit(hook_status)
    if a.cmd in ("run", "burn"):
        signal.signal(signal.SIGTERM, _kill_children_and_exit)
        signal.signal(signal.SIGINT, _kill_children_and_exit)
    a.fn(a)
    _check_shutdown()


if __name__ == "__main__":
    main()
