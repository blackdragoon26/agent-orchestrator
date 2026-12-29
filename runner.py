#!/usr/bin/env python3
"""Pull-based fleet runner.

Leases work from queue_server.py and runs the configured worker adapters
locally, one attempt per lease. Threat model: the queue is a remote-execution
channel and may be hostile. The runner trusts no path from the queue (only the
project name is looked up in --projects), enforces this machine's own
exclusions via guardrails.py (so FLEET_EXCLUSIONS overrides them), and never
puts its token on argv, in URLs, or in logs.
"""

import argparse
import base64
import binascii
import concurrent.futures
import ctypes
import fcntl
import hashlib
import json
import os
import platform
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import fleet_ai_config
import guardrails
import preflight
import queue_commits
import redact

RUNNER_DIR = Path(__file__).resolve().parent

_WORKER_ID = re.compile(r"worker_[0-9a-f]{12}")
_REVIEW_ID = re.compile(r"review_[0-9a-f]{12}")
_ATTEMPT_ID = re.compile(r"(?:worker|review)_[0-9a-f]{12}")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PROJECT = re.compile(r"[A-Za-z0-9._-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_MISSING = object()

# Copied verbatim from fleet.py: the wordings that name a real provider limit.
# A bare number (a traceback's "line 429"), a bare "quota", "rate limit" or
# "usage limit" is NOT one: prose mentions those, so each wording needs its
# provider phrase around it.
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
# Copied verbatim from fleet.py: a leading ISO date or log timestamp, which a
# CLI prints in front of its own error prefix -- "2026-01-01T00:00:00Z ERROR
# client: ..." and "[2026-01-01 00:00:00] ERROR: ...".
_LOG_TS_PREFIX = r"(?:\[?\s*\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*\]?\s+)?"
# Copied verbatim from fleet.py: the shapes a provider limit takes on STDOUT --
# the CLI's own error prefix, a bracketed "[API Error: ...]" beside it, and its
# own line-start notice. Anything else on stdout is model prose, which can talk
# about rate limits without ever hitting one (issue #24).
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
# Copied verbatim from fleet.py: the shapes a provider limit takes on STDERR. A
# CLI writes its own errors there, but a worker's traceback, a test failure and
# a grep hit land there too, so a line counts only when it opens with the CLI's
# own error prefix, one of the CLI's own notices, or is a whole line of JSON
# carrying an error. Each prefix needs an explicit colon, a closed bracket or a
# 429, after an optional log timestamp: a bare word followed by prose ("Error
# handling for rate limit exceeded") is not one, and neither is a lowercase
# "errors.py:12: ...".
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

# An adapter that hit the hidden runaway guard (workers/_vibe_loop.py prints
# "stopped at runaway safety guard (<n> new tokens: uncached input + output /
# <seconds>s)", or "stopped after <n> chunks with no progress") stopped without a
# verdict. Not a provider usage limit: the provider is NOT benched for it, and a
# normal multi-chunk completion is not a retry either -- it ends with the last
# chunk's verdict.
_RUNAWAY_GUARD_RE = re.compile(
    r"stopped at runaway safety guard|chunks? with no progress", re.I)
_WORKER_DEADLINE_RE = re.compile(r"stopped:\s*deadline", re.I)

# The hidden runaway guard's wall clock (workers/_vibe_loop.py owns the token
# half): one high ceiling for a whole run, never a small per-review cap.
RUNAWAY_SECONDS = 1800
# The runner's own review watchdog sits this far above the review adapter's own
# limit. _vibe_loop.py hard-kills a chunk at its --time-limit plus a 60 s grace
# and then prints the plain-words guard line, so the margin must be well above
# those 60 s: the adapter always gets to say why it stopped before the runner
# kills the group (a 1800 s review is never killed at 600 s).
REVIEW_WATCHDOG_MARGIN = 120

HTTP_TIMEOUT = 30
# A finished result carries the whole patch, so the queue may spend a long
# time reading it on a slow link before it answers. A short timeout there cuts
# the upload off mid-body and the runner would retry the same upload forever.
UPLOAD_TIMEOUT = 300
# After the adapter's process group is killed (timeout, cancel or a 409
# heartbeat), wait at most this many seconds for its output pipes to reach
# EOF before closing them.
PIPE_GRACE = 10.0

# A finished attempt's result is spooled here (one <attempt_id>.json per
# attempt) when the queue cannot be reached, and delivered on a later tick:
# the worktree is about to go, so this file is the only copy left.
PENDING_RESULTS_DIR = "pending_results"
# A result the queue will not take at all -- another runner took the task over,
# the attempt is unknown or the body is too large -- is moved here instead of
# deleted: it is the only copy of that work, so an operator must still be able
# to find it. An outage never moves a result here: that work is still wanted.
KEPT_RESULTS_DIR = "kept_results"
# How many ticks one spooled result is retried on every tick before the retries
# slow down. Past this many outages the result keeps being retried every
# PENDING_RESULT_SLOW_INTERVAL seconds instead of being given up on: a queue
# that comes back after a long outage still gets the finished work.
PENDING_RESULT_MAX_TRIES = 10
# Once a spooled result has used up its fast retries it is retried this often
# (5 minutes) for as long as the queue stays away. It never leaves the spool,
# so a slow retry still ends in delivery when the queue recovers.
PENDING_RESULT_SLOW_INTERVAL = 300.0
_ATTEMPT_REPORT_RE = re.compile(
    r"/v1/attempts/((?:worker|review)_[0-9a-f]{12})/(result|review|checkpoint|limit)")
# 4xx answers the queue will never change its mind about: the attempt is
# unknown, stale or too large. Everything else (a lost connection, a 5xx) is
# an outage, and the result is kept for the next tick.
_PERMANENT_REJECTS = frozenset({400, 404, 409, 410, 413})
# The most bytes one report body may have before this runner stops putting it
# on the wire: the queue's own MAX_BODY, which is also below its DRAIN_CAP.
# Over MAX_BODY the queue answers 413; past DRAIN_CAP it gives up draining and
# closes with bytes still unread, and post() sees no status at all -- an
# apparent outage that would spool a file nothing can ever deliver.
RESULT_BODY_LIMIT = 32 * 1024 * 1024

_PROJECT_ROLES = ("work", "review")
SYNC_INTERVAL = 60.0
CLONE_TIMEOUT = 600
CLONE_RETRY_INTERVAL = 600.0
FETCH_TIMEOUT = 300
LEGACY_LEASE_DURATION = 600.0
HEALTH_POST_INTERVAL = 60.0

# The prompt one worker attempt receives. The last paragraph is about how the
# worker spends its turns: a long-context model that explores one file per turn,
# re-reads what it already saw or wanders into unrelated files burns the runaway
# guard's budget over a warm prompt cache without ever making an edit, so it is
# told to batch its reads and to start editing as soon as it understands the
# files the task is about.
WORKER_PROMPT = (
    "Task: %(task)s\n"
    "Only edit files under: %(paths)s\n"
    "Acceptance: %(acceptance)s\n"
    "The runner runs the acceptance check after you. Run a test yourself only when the "
    "task tells you to, and then only that one.\n"
    "Edit files in this working directory only. Do not commit or push.\n"
    "Work in few, wide turns: batch related file reads and greps together instead "
    "of one small lookup per turn, and start editing as soon as the relevant files "
    "are understood. Do not re-read files you already inspected, and do not read "
    "files unrelated to the task."
)

REPORT_WORKER_PROMPT = (
    "Task (READ-ONLY REPORT MODE): %(task)s\n"
    "Focus area: %(paths)s\n"
    "Acceptance: %(acceptance)s\n"
    "Do NOT edit, create, or delete files in the repository. Do not commit or push.\n"
    "Investigate and print your clear, complete report on stdout."
)

REPORT_MAX_CHARS = 32000

_ACCEPTANCE_PID1_SHIM = (
    "import os, signal, subprocess, sys\n"
    "def _reset():\n"
    "    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):\n"
    "        signal.signal(s, signal.SIG_DFL)\n"
    "p = subprocess.Popen(['bash', '-c', sys.argv[1]], preexec_fn=_reset)\n"
    "st = None\n"
    "while True:\n"
    "    try:\n"
    "        pid, status = os.waitpid(-1, 0)\n"
    "    except ChildProcessError:\n"
    "        break\n"
    "    if pid == p.pid:\n"
    "        st = status\n"
    "        break\n"
    "if st is None:\n"
    "    raise SystemExit(1)\n"
    "rc = os.waitstatus_to_exitcode(st)\n"
    "raise SystemExit(128 - rc if rc < 0 else rc)\n"
)


def _cap_report_tail(text, limit=REPORT_MAX_CHARS):
    """Tail-cap ``text`` to at most ``limit`` characters."""
    if not text:
        return ""
    if len(text) <= limit:
        return text
    prefix = "[...truncated...]\n"
    if limit <= len(prefix):
        return text[-limit:]
    return prefix + text[-(limit - len(prefix)):]


def _worker_guard_stopped(out_s, err_s):
    """True when a failed worker adapter printed a runaway-guard or deadline stop."""
    combined = (err_s or "") + "\n" + (out_s or "")
    return bool(
        _RUNAWAY_GUARD_RE.search(combined)
        or _WORKER_DEADLINE_RE.search(combined)
    )


def _has_checkpoint(lease):
    """True when a work lease carries checkpoint metadata or content."""
    if not isinstance(lease, dict):
        return False
    count = lease.get("checkpoint_count")
    has_count = isinstance(count, int) and not isinstance(count, bool) and count > 0
    return bool(
        has_count
        or lease.get("checkpoint_patch_b64")
        or (lease.get("checkpoint_report") or "").strip()
        or (lease.get("checkpoint_reason") or "").strip()
    )


def checkpoint_prompt_block(lease, applied=False, base_continued=False):
    """Prompt addendum describing a saved checkpoint for the resumed worker.

    Returns ``""`` when ``lease`` carries no checkpoint.
    """
    if not _has_checkpoint(lease):
        return ""
    reason = str(lease.get("checkpoint_reason") or "").strip()
    count = lease.get("checkpoint_count")
    count_n = count if (isinstance(count, int) and not isinstance(count, bool) and count > 0) else 1
    prev_runner = str(lease.get("checkpoint_runner") or "").strip()
    prev_provider = str(lease.get("checkpoint_provider") or "").strip()
    details = []
    if reason:
        details.append("reason: %s" % reason)
    if prev_runner or prev_provider:
        details.append("prior run: %s" % "/".join(x for x in (prev_runner, prev_provider) if x))
    details.append("checkpoint #%d" % count_n)
    meta = " (" + ", ".join(details) + ")"

    is_report = str(lease.get("mode") or "code") == "report"
    cp_report = str(lease.get("checkpoint_report") or "").strip()

    if is_report:
        if cp_report:
            tail = _cap_report_tail(cp_report, 12000)
            return (
                "CONTINUING FROM SAVED CHECKPOINT%s:\n"
                "An earlier run was interrupted before finishing this report. "
                "The runner will automatically prepend the saved output below to your final stdout.\n"
                "Print ONLY the remaining sections — do NOT repeat what was already printed below.\n\n"
                "--- Saved report output so far ---\n"
                "%s\n"
                "--- End of saved report output ---"
                % (meta, tail)
            )
        return (
            "CONTINUING FROM SAVED CHECKPOINT%s:\n"
            "An earlier run was interrupted before printing any report output.\n"
            "Produce and print the complete report on stdout."
            % meta
        )

    if applied:
        block = (
            "CONTINUING FROM SAVED CHECKPOINT%s:\n"
            "Partial work from the interrupted attempt is already applied in this working directory.\n"
            "Inspect the existing changes (run `git status` and `git diff HEAD`), "
            "do NOT redo work that is already completed, and finish the remaining parts of the task."
            % meta
        )
        if cp_report:
            tail = _cap_report_tail(cp_report, 2000)
            block += "\n\nNotes from prior run:\n%s" % tail
        return block

    if base_continued:
        return (
            "CONTINUING FROM SAVED CHECKPOINT%s:\n"
            "The earlier redo attempt was interrupted before saving any new checkpoint patch.\n"
            "The previously rejected patch is still applied in this working directory "
            "(see `git status` and `git diff HEAD`).\n"
            "Inspect the existing rejected-patch changes in the working tree and apply the requested fixes."
            % meta
        )

    return (
        "WARNING — PREVIOUS ATTEMPT STOPPED WITHOUT SAVED EDITS%s:\n"
        "An earlier attempt was interrupted and no saved file edits could be applied.\n"
        "This working directory is at the base commit with no prior changes.\n"
        "Complete the full task from the beginning."
        % meta
    )


def lease_notes(lease):
    """The notes block a work lease carries, or "" when it carries none."""
    notes = lease.get("notes") if isinstance(lease, dict) else None
    return notes.strip() if isinstance(notes, str) else ""


#: Worker providers that read their prompt file as data rather than as prose,
#: so a notes block is never put in it. The GPU worker has no AI at all: it
#: takes the ``gpu-run:`` command and the ``gpu-image:``/``gpu-repo:``/
#: ``gpu-privileged:`` directives out of the whole prompt file (workers/
#: gpu_run.sh greps it, fleet_gpu_linux.parse_task fills every directive the
#: task omits from a later line), so a note that merely contained a line
#: starting with ``gpu-image:`` would turn a plain gpu-run task into a
#: container job, and ``gpu-privileged:``/``gpu-repo:`` would leak into one.
#: Putting the notes first or last cannot fix that: omission, not order, is
#: what parse_task fills in.
NOTES_FREE_PROVIDERS = frozenset({"gpu"})


def prompt_with_notes(prompt, notes, provider=None):
    """``prompt`` with the fleet notes block in front, or ``prompt`` unchanged.

    The notes are the fleet's global and per-project notes, which the queue
    read on worker1 at lease time and which stay there: they travel in the
    prompt file, never into the worktree. Nothing is added when there are no
    notes, and nothing is added for a provider in ``NOTES_FREE_PROVIDERS``,
    whose worker parses the prompt file instead of reading it.
    """
    if not notes or provider in NOTES_FREE_PROVIDERS:
        return prompt
    return notes + "\n\n" + prompt


def clean_git_env(environ=None):
    """Copy environ with every GIT_* variable removed and GIT_TERMINAL_PROMPT=0."""
    src = os.environ if environ is None else environ
    env = {k: v for k, v in src.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# What an acceptance command may inherit from the runner's own environment. The
# command runs code from an unreviewed candidate patch in the worktree, so it
# gets the standard OS, locale and toolchain variables a test or build needs and
# nothing else: no provider keys, no queue/admin/fleet tokens, no GitHub, AWS or
# SSH credentials, no arbitrary variable set on the runner process.
ACCEPTANCE_ENV_ALLOWED = frozenset({
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "TMP", "TEMP",
    "TERM", "COLORTERM", "NO_COLOR", "FORCE_COLOR", "LANG", "TZ", "PWD",
    "VIRTUAL_ENV", "GOPATH", "GOROOT", "GOMODCACHE", "GOCACHE", "CARGO_HOME",
    "RUSTUP_HOME", "CC", "CXX", "CFLAGS", "CXXFLAGS", "LDFLAGS",
    "PKG_CONFIG_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONDONTWRITEBYTECODE",
    "PYTHONUNBUFFERED", "PYTHONUTF8", "NODE_PATH", "CI", "EDITOR", "VISUAL",
    "HOSTNAME", "SYSTEMROOT", "COMSPEC", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "NUMBER_OF_PROCESSORS",
})
ACCEPTANCE_ENV_ALLOWED_PREFIXES = ("LC_", "XDG_")
# Never passed, even if one of the names above ever matched by accident.
ACCEPTANCE_ENV_DENIED_PREFIXES = ("GIT_", "FLEET_", "ORCH_", "SSH_", "AWS_",
                                  "GH_", "GITHUB_")
ACCEPTANCE_ENV_DENIED_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")


def clean_acceptance_env(environ=None):
    """The environment an acceptance command runs with: only the allowlisted
    standard OS/locale/toolchain variables of ``environ`` (os.environ by
    default), plus GIT_TERMINAL_PROMPT=0 so a git command inside a test can
    never hang waiting for credentials. Every GIT_*, FLEET_*, ORCH_*, SSH_*,
    AWS_*, GH_*, GITHUB_*, *_KEY, *_TOKEN, *_SECRET, *_PASSWORD and any other
    variable — provider keys included — is left behind."""
    src = os.environ if environ is None else environ
    env = {}
    for name, value in src.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        upper = name.upper()
        if upper.startswith(ACCEPTANCE_ENV_DENIED_PREFIXES):
            continue
        if upper.endswith(ACCEPTANCE_ENV_DENIED_SUFFIXES):
            continue
        if upper in ACCEPTANCE_ENV_ALLOWED or upper.startswith(
                ACCEPTANCE_ENV_ALLOWED_PREFIXES):
            env[name] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# An allowlisted environment only keeps the runner's own variables out of the
# acceptance command's environ. The command still runs as the same uid, so
# procfs is a second, wider door: /proc/$PPID/environ (PPID being the runner)
# and /proc/<runner_pid>/environ are readable by any same-uid process while the
# runner is dumpable. PR_SET_DUMPABLE 0 closes it: the runner's environ, mem and
# maps become unreadable to another process. execve resets the flag in the
# child, so the acceptance command itself runs normally and reads its own
# /proc/self/environ as before.
PR_GET_DUMPABLE = 3
PR_SET_DUMPABLE = 4
_libc = None
_libc_loaded = False
_libc_guard = threading.Lock()
_dumpable_guard = threading.Lock()
_dumpable_users = 0        # acceptance runs currently borrowing the flag
_dumpable_previous = None  # value to put back when the last one ends


def _load_libc():
    """This process's own C library for prctl, or None when there is none to
    call: not Linux, no libc handle, no prctl symbol."""
    global _libc, _libc_loaded
    if _libc_loaded:
        return _libc
    with _libc_guard:
        if not _libc_loaded:
            libc = None
            if sys.platform.startswith("linux"):
                try:
                    candidate = ctypes.CDLL(None, use_errno=True)
                    candidate.prctl
                except (AttributeError, OSError):
                    candidate = None
                libc = candidate
            _libc = libc
            _libc_loaded = True
    return _libc


def _prctl(number, value=0):
    """(ok, result) of prctl(number, value, 0, 0, 0). ok is False whenever
    prctl cannot be called here, which is never fatal."""
    libc = _load_libc()
    if libc is None:
        return False, None
    try:
        result = libc.prctl(number, ctypes.c_ulong(value), 0, 0, 0)
    except (TypeError, ValueError, OSError):
        return False, None
    if result < 0:
        return False, None
    return True, result


def _get_dumpable():
    """PR_GET_DUMPABLE of this process, or None when prctl is unavailable."""
    ok, value = _prctl(PR_GET_DUMPABLE)
    return value if ok else None


def _set_dumpable(value):
    """prctl(PR_SET_DUMPABLE, value) for this process. Best effort by design:
    False on any platform or libc without prctl, and never an exception, so
    neither startup nor an acceptance run can be broken by it."""
    ok, _ = _prctl(PR_SET_DUMPABLE, int(value))
    return ok


def _harden_process_procfs():
    """Startup hardening: the long-running runner process is non-dumpable for
    its whole life, so no child it spawns -- an acceptance command included --
    can read its environment through /proc/<runner_pid>/environ. Returns True
    when the process is non-dumpable afterwards."""
    if _get_dumpable() == 0:
        return True
    return _set_dumpable(0)


@contextmanager
def _non_dumpable():
    """Keep this process non-dumpable while an acceptance command runs, and put
    the previous flag back afterwards -- except when the process was already
    non-dumpable for good (_harden_process_procfs in main()), which is never
    undone. Pooled mode runs several acceptance commands at once, so the flag is
    reference counted: only the last run to leave restores it, never a thread
    that finishes while another acceptance command is still running."""
    global _dumpable_users, _dumpable_previous
    with _dumpable_guard:
        if _dumpable_users == 0:
            current = _get_dumpable()
            if current is not None and current != 0 and _set_dumpable(0):
                _dumpable_previous = current
        _dumpable_users += 1
    try:
        yield
    finally:
        with _dumpable_guard:
            _dumpable_users = max(0, _dumpable_users - 1)
            if _dumpable_users == 0 and _dumpable_previous is not None:
                previous, _dumpable_previous = _dumpable_previous, None
                _set_dumpable(previous)


# A non-dumpable parent still leaves every other same-uid process on the host
# readable: /proc/<sibling>/environ of another child the runner spawned, of a
# provider CLI, of anything that happened to be started with a secret in its
# environment. A user+PID namespace closes that door too: the acceptance command
# gets its own PID namespace with a fresh /proc, so no pid outside it -- and so
# no environ outside it -- is visible at all. The answer depends on the host
# (containers often refuse user namespaces), so it is probed once per process; on
# a host without them the non-dumpable flag is the whole defense.
_acceptance_isolation_candidates = (
    ("--kill-child", "--"),
    ("--",),
)
_acceptance_isolation_guard = threading.Lock()
_acceptance_isolation_cache = None  # [] until a probe finds a working prefix


def _acceptance_isolation_prefix():
    """argv prefix that runs an acceptance command in its own PID namespace and
    /proc view, or [] when this host cannot give it one. Probed at most once per
    process, under a lock, so parallel acceptance runs pay for it once."""
    global _acceptance_isolation_cache
    with _acceptance_isolation_guard:
        if _acceptance_isolation_cache is not None:
            return _acceptance_isolation_cache
        prefix = []
        unshare_bin = shutil.which("unshare") if sys.platform.startswith("linux") else None
        if unshare_bin is not None:
            base = [unshare_bin, "--user", "--map-current-user", "--pid", "--fork",
                    "--mount-proc"]
            for tail in _acceptance_isolation_candidates:
                candidate = base + list(tail)
                try:
                    probe = subprocess.run(candidate + ["true"],
                                           stdin=subprocess.DEVNULL,
                                           capture_output=True, timeout=5)
                except (OSError, subprocess.SubprocessError):
                    continue
                if probe.returncode == 0:
                    prefix = candidate
                    break
        _acceptance_isolation_cache = prefix
        return _acceptance_isolation_cache


def is_valid_remote_url(url):
    """True when url is a valid https remote URL: starts with 'https://',
    not starting with '-', no userinfo, no '..', no query/fragment, no
    whitespace or control chars, non-empty host and path."""
    if not isinstance(url, str) or not url or url.startswith("-"):
        return False
    if not url.startswith("https://"):
        return False
    if "?" in url or "#" in url or "\\" in url:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in url):
        return False
    if ".." in url or ".." in urllib.parse.unquote(url):
        return False
    rest = url[len("https://"):]
    slash = rest.find("/")
    if slash <= 0:
        return False
    authority = rest[:slash]
    path = rest[slash + 1:]
    if not authority or "@" in authority or authority.endswith(":") or not path or "//" in rest:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return False
    if (parsed.scheme != "https" or parsed.username is not None
            or parsed.password is not None):
        return False
    if not parsed.hostname or parsed.query or parsed.fragment:
        return False
    return True


def is_valid_remote_prefix(prefix):
    """True when prefix starts with 'https://' and ends with '/', with a
    valid host and no userinfo, '..', query, fragment, or whitespace."""
    if (not isinstance(prefix, str) or not prefix.startswith("https://")
            or not prefix.endswith("/")):
        return False
    if "?" in prefix or "#" in prefix or "\\" in prefix:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in prefix):
        return False
    if ".." in prefix or ".." in urllib.parse.unquote(prefix):
        return False
    rest = prefix[len("https://"):]
    slash = rest.find("/")
    if slash <= 0:
        return False
    authority = rest[:slash]
    if not authority or "@" in authority or authority.endswith(":") or "//" in rest:
        return False
    try:
        parsed = urllib.parse.urlsplit(prefix)
        _ = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment)


def _norm_remote_url(url):
    if not isinstance(url, str):
        return ""
    val = url.strip().rstrip("/")
    if val.endswith(".git"):
        val = val[:-4]
    return val


def _same_remote_url(u1, u2):
    a = _norm_remote_url(u1)
    b = _norm_remote_url(u2)
    return bool(a and b and a == b)


def is_allowed_remote_url(url, prefixes):
    """True when url passes validation and starts with an allowed prefix."""
    if not prefixes or not is_valid_remote_url(url):
        return False
    for prefix in prefixes:
        if (is_valid_remote_prefix(prefix) and url.startswith(prefix)
                and len(url) > len(prefix)):
            return True
    return False


def build_clone_argv(url, dest):
    """Build the exact git clone argv for auto-cloning a remote URL into dest."""
    return [
        "git",
        "-c", "protocol.file.allow=never",
        "-c", "core.hooksPath=/dev/null",
        "clone",
        "--quiet",
        "--no-recurse-submodules",
        "--",
        url,
        str(dest),
    ]


def build_fetch_argv(repo):
    """Build the git fetch argv for fetching origin in repo."""
    return [
        "git", "-C", str(repo),
        "-c", "protocol.file.allow=never",
        "-c", "core.hooksPath=/dev/null",
        "fetch", "--quiet", "origin",
    ]


def _default_clone(url, tmpdir):
    proc = subprocess.run(
        build_clone_argv(url, tmpdir),
        capture_output=True, text=True,
        env=clean_git_env(), timeout=CLONE_TIMEOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError("git clone exited %d" % proc.returncode)


def _default_fetch(repo):
    proc = subprocess.run(
        build_fetch_argv(repo),
        capture_output=True, text=True,
        env=clean_git_env(), timeout=FETCH_TIMEOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError("git fetch exited %d" % proc.returncode)


def _is_unknown_keys_error(body):
    return (isinstance(body, dict) and len(body) == 1
            and "error" in body and type(body["error"]) is str
            and body["error"] == "unknown keys")


def _repo_fingerprint(path):
    """Return a JSON-serializable identity token for a repository directory on
    disk that stays stable across normal git operations (commits, checkouts,
    fetches, worktrees, gc, config edits) but changes if the directory is
    deleted and recreated (git init / git clone) at the same path. Returns
    None when the path does not exist."""
    if not path:
        return None
    try:
        real = os.path.realpath(os.path.expanduser(str(path)))
        rd = os.stat(real)
        git_path = os.path.join(real, ".git")
        if os.path.isdir(git_path):
            gd = os.stat(git_path)
            for rel in ("description", os.path.join("info", "exclude")):
                anchor = os.path.join(git_path, rel)
                try:
                    st = os.stat(anchor)
                    return [
                        "git", int(rd.st_dev), int(rd.st_ino),
                        int(gd.st_dev), int(gd.st_ino),
                        int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns),
                    ]
                except OSError:
                    continue
            return [
                "gitdir", int(rd.st_dev), int(rd.st_ino),
                int(gd.st_dev), int(gd.st_ino),
            ]
        if os.path.isfile(git_path):
            st = os.stat(git_path)
            return [
                "gitfile", int(rd.st_dev), int(rd.st_ino),
                int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns),
            ]
        return ["dir", int(rd.st_dev), int(rd.st_ino)]
    except OSError:
        return None


def _clean_fingerprint(raw):
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], str):
        return None
    out = [raw[0]]
    for item in raw[1:]:
        if isinstance(item, bool) or not isinstance(item, int):
            return None
        out.append(item)
    return out


def _normalize_projects(projects):
    """Normalize a projects mapping into {name: {path, roles, acceptance_prefix}}."""
    normalized = {}
    if not isinstance(projects, dict):
        return normalized
    for name, value in projects.items():
        if isinstance(value, str):
            normalized[name] = {
                "path": value,
                "roles": list(_PROJECT_ROLES),
                "acceptance_prefix": None,
            }
        elif isinstance(value, dict) and isinstance(value.get("path"), str):
            roles = value.get("roles")
            entry = {
                "path": value["path"],
                "roles": list(_PROJECT_ROLES) if roles is None else list(roles),
                "acceptance_prefix": value.get("acceptance_prefix") or None,
            }
            if isinstance(value.get("url"), str):
                entry["url"] = value["url"]
            if isinstance(value.get("instance_id"), str) and value["instance_id"]:
                entry["instance_id"] = value["instance_id"]
            normalized[name] = entry
    return normalized


def _env_int(name, default):
    """int() of an environment variable; an invalid value means the default."""
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _adapter_work_limit(work_limit):
    """Give adapters a 60s margin below work_limit when work_limit > 120."""
    if work_limit > 120:
        return max(60, work_limit - 60)
    return work_limit


def _runaway_seconds():
    """The hidden runaway guard's wall clock in seconds (ORCH_RUNAWAY_SECONDS,
    default 1800); anything that is not a positive integer means the default."""
    value = _env_int("ORCH_RUNAWAY_SECONDS", RUNAWAY_SECONDS)
    return value if value > 0 else RUNAWAY_SECONDS


def _runaway_seconds_set():
    """True when ORCH_RUNAWAY_SECONDS is an explicit positive integer, so a
    lowered guard (an operator's choice, or a test's) is honoured instead of
    being raised back to the lease margin."""
    try:
        return int(os.environ.get("ORCH_RUNAWAY_SECONDS", "")) > 0
    except ValueError:
        return False


def _review_time_limit(work_limit):
    """The wall clock a review adapter is given: the hidden runaway guard,
    never a small cap, and never below the lease's own margin (a task with a
    larger work_limit keeps it). An explicitly set ORCH_RUNAWAY_SECONDS wins as
    is -- a huge work_limit must not override a lowered guard. An explicit
    ORCH_REVIEW_TIMELIMIT or ORCH_VIBE_TIMELIMIT still wins -- the adapter's own
    fallback chain."""
    guard = _runaway_seconds()
    if _runaway_seconds_set():
        return guard
    return max(guard, _adapter_work_limit(work_limit))


def _review_watchdog_limit(work_limit):
    """The runner's own wall clock for the review subprocess: the review
    timelimit plus a clean margin, so the adapter's own hard kill (its
    --time-limit plus _vibe_loop.py's grace) and its plain-words guard line
    always land before the runner kills the group."""
    return _review_time_limit(work_limit) + REVIEW_WATCHDOG_MARGIN


def _runaway_guard_reason(out_s, err_s):
    """The reason line when a review adapter stopped at the hidden runaway
    guard and produced no verdict, else None. The adapter's own one-line
    message is kept, so the next operator sees which guard tripped."""
    for line in (err_s + "\n" + out_s).splitlines():
        if _RUNAWAY_GUARD_RE.search(line):
            return ("runaway_guard: %s, no verdict was produced" % line.strip())
    return None


def _normalize_arch(raw):
    """Normalize a machine architecture name to amd64 or arm64, else None."""
    if not isinstance(raw, str):
        return None
    low = raw.strip().lower()
    if low in ("x86_64", "amd64"):
        return "amd64"
    if low in ("aarch64", "arm64"):
        return "arm64"
    return None


def _parse_csv(raw):
    """Split a comma-separated CLI value into unique non-empty stripped items."""
    if not raw:
        return []
    seen = set()
    out = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _json_limit_error(parsed):
    """Copied verbatim from fleet.py: True when a parsed JSON object carries a
    provider error (top-level or a nested {"event": "result", "result": ...})."""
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
    """Copied verbatim from fleet.py: whether one trimmed stdout line is the
    provider's own limit error rather than model prose that mentions one. Fail
    closed: the CLI's error prefix, a line-start notice the CLI prints, or a
    whole line of JSON carrying an error. A JSON object quoted inside a sentence
    stays prose, so it never counts."""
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
    """Copied verbatim from fleet.py: whether one trimmed stderr line is the
    provider's own limit error rather than a traceback or prose that mentions
    one. Fail closed: the CLI's error prefix, a line-start notice the CLI
    prints, or a whole line of JSON carrying an error. A JSON object quoted
    inside a sentence stays prose, so it never counts."""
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
    """Copied verbatim from fleet.py: the lines that name a real provider limit.
    The stderr lines that are the provider's own error come first (a traceback
    or prose that mentions a limit is not one), then only the stdout lines that
    are the provider's own error notice. Empty when nothing real was printed."""
    lines = [stripped for stripped in
             (line.strip() for line in (err_text or "").splitlines())
             if stripped and _stderr_limit_line(stripped)]
    for line in (out_text or "").splitlines():
        stripped = line.strip()
        if stripped and _stdout_limit_line(stripped):
            lines.append(stripped)
    return lines


def _reset_text(out_text, err_text):
    """Copied verbatim from fleet.py: the text the reset is parsed from, the
    matched provider error lines (stderr first, then stdout) plus the rest of
    stderr. Never the unmatched stdout prose, which is model text and may print
    any clock time."""
    stderr = [line.strip() for line in (err_text or "").splitlines() if line.strip()]
    matched = limit_error_lines(out_text, err_text)
    return "\n".join(matched + [line for line in stderr if line not in matched])


def _parse_reset(text, now=None):
    """fleet.parse_reset on the RAW adapter output, imported lazily inside
    this function and never copied here. fleet.py parses FLEET_COOLDOWN and
    FLEET_MISMATCH_BENCH at import time, so an invalid value makes the import
    itself raise; any failure here means no reset time was printed."""
    try:
        from fleet import parse_reset
        return parse_reset(text, now)
    except Exception:
        return None


parse_reset = _parse_reset


def _mismatch_line(out_s, err_s):
    """The first line containing MODEL MISMATCH from stderr, else from stdout,
    redacted; None when neither prints one."""
    for text in (err_s, out_s):
        if not text:
            continue
        for line in redact.redact(text).splitlines():
            if "MODEL MISMATCH" in line:
                return line.strip()
    return None

# -- the stray-files rule -----------------------------------------------------
# Shared by the review flow: which added files are stray, and which
# modified/deleted files fall outside the lease's declared paths. Pure
# functions, no I/O.

_TASK_WORD_STRIP = "\"'()[]{}<>,;:`"
_JUNK_SUFFIXES = (".orig", ".rej", ".bak", ".swp", ".pyc", "~")
_SCRATCH_SUFFIXES = _JUNK_SUFFIXES + (".log",)


def _path_entries(paths):
    """Split a lease's paths string into entries: commas and whitespace
    separate entries, empty entries are dropped, a leading "./" is removed."""
    entries = []
    for entry in re.split(r"[,\s]+", paths):
        if entry.startswith("./"):
            entry = entry[2:]
        if entry:
            entries.append(entry)
    return entries


def _inside_paths(path, entries):
    """A file is inside an entry if it equals the entry or starts with
    entry.rstrip("/") + "/"."""
    return any(path == entry or path.startswith(entry.rstrip("/") + "/")
               for entry in entries)


def _is_clear_junk(path):
    """True for unmistakable build/editor junk: any path component equals
    "__pycache__", or the file name ends with a bytecode/swap/backup suffix
    (.pyc, .swp, .orig, .rej, .bak, ~)."""
    components = path.split("/")
    if any(component == "__pycache__" for component in components):
        return True
    return components[-1].endswith(_JUNK_SUFFIXES)


def _is_scratch_or_log(path):
    """True for a dotfile, scratch file, or .log file: any path component
    starts with "." or "scratch" (case-sensitive), or the file name ends
    with ".log"."""
    components = path.split("/")
    for component in components:
        if component.startswith(".") or component.startswith("scratch"):
            return True
    return components[-1].endswith(".log")


def _is_scratch_build(path):
    """True for clear junk or a scratch/dot/log file."""
    return _is_clear_junk(path) or _is_scratch_or_log(path)


def _task_named_paths(task):
    """The full paths the task text names exactly: each whitespace-separated
    word of the task, with the punctuation characters stripped from both
    ends and "." from its end, compared to the full path."""
    named = set()
    for word in task.split():
        cleaned = word
        previous = None
        while previous != cleaned:
            previous = cleaned
            cleaned = cleaned.strip(_TASK_WORD_STRIP).rstrip(".")
        if cleaned:
            named.add(cleaned)
    return named


def stray_files(added, paths, task):
    """Sorted list of (path, why) for the ADDED repo-relative paths that are
    stray. why is "scratch/build file" or "outside declared paths".
    - A file the task text names exactly is never stray.
    - Clear junk (__pycache__, .pyc, .swp, .orig, .rej, .bak, ~) is always
      stray, even inside declared paths.
    - Dotfiles, scratch files, and .log files inside declared paths are
      accepted (e.g. .github/workflows/ci.yml, src/.clang-format,
      testdata/sample.log); outside declared paths (or with empty paths) they
      are stray as "scratch/build file".
    - Any other file outside declared paths is stray as "outside declared
      paths" (with empty paths there is no outside check)."""
    entries = _path_entries(paths or "")
    named = _task_named_paths(task or "")
    strays = []
    for path in added:
        if path in named:
            continue
        if _is_clear_junk(path):
            strays.append((path, "scratch/build file"))
        elif entries and _inside_paths(path, entries):
            continue
        elif _is_scratch_or_log(path):
            strays.append((path, "scratch/build file"))
        elif entries:
            strays.append((path, "outside declared paths"))
    return sorted(strays)


def droppable_scratch_files(added, paths, task):
    """Sorted list of the ADDED repo-relative paths a capture drops from the
    patch:
    - Clear junk (__pycache__, .pyc, .swp, .orig, .rej, .bak, ~) anywhere,
      unless the task text names it exactly.
    - Dotfiles, scratch files, and .log files outside the declared paths (or
      anywhere when paths is empty), unless the task text names them.
    Files inside declared paths (e.g. .github/workflows/ci.yml,
    src/.clang-format, testdata/sample.log) are kept unless they are clear
    junk. Real files outside declared paths are never dropped, so stray_files
    still rejects them. Used by the runner's result report and by fleet's
    capture_patch, so both capture the same cleaned index."""
    entries = _path_entries(paths or "")
    named = _task_named_paths(task or "")
    dropped = []
    for path in added:
        if path in named:
            continue
        if _is_clear_junk(path):
            dropped.append(path)
        elif _is_scratch_or_log(path) and not (entries and _inside_paths(path, entries)):
            dropped.append(path)
    return sorted(dropped)


def outside_paths(changed, paths):
    """Sorted list of the given paths (MODIFIED or DELETED files) that are
    outside the lease's declared paths; [] when paths is empty."""
    entries = _path_entries(paths)
    if not entries:
        return []
    return sorted(p for p in changed if not _inside_paths(p, entries))


_RAN_LINE_RE = re.compile(r"^Ran \d+ tests?\b")
_STATUS_LINE_RE = re.compile(r"^(?:FAILED|OK)(?:\s*\(.*\))?$")


def _is_separator_line(line):
    return len(line) >= 20 and all(ch in "=-" for ch in line)


def _is_dash_separator(line):
    return len(line) >= 20 and all(ch == "-" for ch in line)


def _is_warning_line(line):
    return "ResourceWarning" in line or "Enable tracemalloc" in line


def _truncate_block(block, limit):
    if limit <= 0:
        return ""
    if len(block) <= limit:
        return block
    marker = "\n...\n"
    if limit <= len(marker) + 10:
        return block[:limit]
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return block[:head] + marker + block[-tail:]


def acceptance_excerpt(output, limit=1500) -> str:
    """Summarize acceptance output: extract unittest FAIL/ERROR blocks (dropping
    ResourceWarning / Enable tracemalloc lines) plus final Ran and FAILED/OK
    lines, cutting at whole blocks when longer than limit. With no FAIL/ERROR
    block, return the last `limit` chars."""
    if not isinstance(output, str) or not output or limit <= 0:
        return ""

    lines = [line for line in output.splitlines() if not _is_warning_line(line)]

    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.startswith(("FAIL: ", "ERROR: ")):
            i += 1
            continue
        block = [line]
        seen_header_sep = False
        j = i + 1
        while j < n:
            cur = lines[j]
            if cur.startswith(("FAIL: ", "ERROR: ")):
                break
            if _RAN_LINE_RE.match(cur) or _STATUS_LINE_RE.match(cur):
                break
            if _is_separator_line(cur):
                nxt = None
                for k in range(j + 1, n):
                    if lines[k].strip():
                        nxt = lines[k]
                        break
                is_body_next = (
                    nxt is not None
                    and not _is_separator_line(nxt)
                    and not nxt.startswith(("FAIL: ", "ERROR: ", "Ran ", "FAILED", "OK"))
                )
                if (not seen_header_sep and _is_dash_separator(cur) and is_body_next
                        and (len(block) == 1
                             or (len(block) == 2 and nxt.startswith("Traceback ")))):
                    seen_header_sep = True
                    block.append(cur)
                    j += 1
                    continue
                j += 1
                break
            block.append(cur)
            j += 1
        while block and not block[-1].strip():
            block.pop()
        blocks.append("\n".join(block))
        i = j

    if not blocks:
        return output[-limit:]

    last_ran = None
    last_status = None
    for line in lines:
        if line.startswith("Ran "):
            last_ran = line
        elif line.startswith("FAILED") or line.startswith("OK"):
            last_status = line

    tail_lines = []
    if last_ran is not None:
        tail_lines.append(last_ran)
    if last_status is not None:
        tail_lines.append(last_status)

    full = "\n".join(blocks + tail_lines)
    if len(full) <= limit:
        return full

    kept = []
    used = 0
    for block in blocks:
        add = len(block) + (1 if kept else 0)
        if used + add <= limit:
            kept.append(block)
            used += add
        else:
            break

    if not kept:
        head_block = _truncate_block(blocks[0], limit)
        remaining = len(blocks) - 1
        if remaining > 0:
            return head_block + "\n... (%d more failure blocks)" % remaining
        return head_block

    remaining = len(blocks) - len(kept)
    if remaining == 0:
        out = "\n".join(kept)
        for tline in tail_lines:
            if len(out) + 1 + len(tline) <= limit:
                out += "\n" + tline
        return out

    return "\n".join(kept) + "\n... (%d more failure blocks)" % remaining


_PYTEST_FAILURE_RE = re.compile(r"^(?:FAILED|ERROR) (\S+)(?: - (\w+))?")
_NO_COMMAND_RE = re.compile(r"(?:^|\s)([^\s:/]+): command not found$"
                            r"|^\S*sh: (?:line )?\d+: ([^\s:/]+): not found$")
_NO_MODULE_RE = re.compile(r"^ModuleNotFoundError: No module named '([^']+)'")
# "python -m tool" says it another way. Only for tools: any other module may be
# the one the worker had to write.
_NO_TOOL_RE = re.compile(r"^\S+: No module named "
                         r"(pytest|ruff|mypy|flake8|black|pylint|coverage|tox|nox|build)$")


_ERROR_LINE_RE = re.compile(r"([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning)"
                            r"|\w+(?:\.\w+)+)(?::|$)")
#: A check that took longer than this is not repeated: two more hours of
#: building to excuse one failure is a bad trade.
RECHECK_SECONDS = 900


def check_failures(output):
    """What a failed check names as its problem, as a set of tuples: every
    failing test with its kind of error, or, when no test is named, a command
    or python module the machine lacks. Empty when the output names nothing, or
    names a test that does not exist: writing that one was the worker's job."""
    lines = (output or "").splitlines()
    tests, missing = set(), set()
    for index, line in enumerate(lines):
        if line.startswith("ERROR: file or directory not found"):
            return set()
        if line.startswith(("FAIL: ", "ERROR: ")):
            error = ""
            for later in lines[index + 1:]:
                if (later.startswith(("FAIL: ", "ERROR: ", "Stdout:", "Stderr:"))
                        or _RAN_LINE_RE.match(later)):
                    break
                if _ERROR_LINE_RE.match(later):
                    error = later
            if "_FailedTest" in line:
                # A file that cannot be loaded: the same header may hide another
                # reason, so the whole error line counts.
                module = _NO_MODULE_RE.match(error)
                if error.startswith("AttributeError") or (
                        module and module.group(1).split(".")[-1] == line.split()[1]):
                    return set()
                tests.add((line, error))
            else:
                tests.add((line, error.split(":")[0]))
            continue
        match = _PYTEST_FAILURE_RE.match(line)
        if match and ("::" in match.group(1) or ".py" in match.group(1)):
            tests.add(("pytest " + match.group(1), match.group(2) or line))
            continue
        match = (_NO_COMMAND_RE.search(line) or _NO_MODULE_RE.match(line)
                 or _NO_TOOL_RE.match(line))
        if match:
            missing.add(("missing", next(filter(None, match.groups())).split(".")[0]))
    return tests or missing


def failure_words(failures):
    """The names in ``check_failures`` output: test, class, test file, tool. Not
    the folders around them, which name half of a repo."""
    words = set()
    for name, detail in failures:
        if name == "missing":
            words.add(detail)
        elif name.startswith("pytest "):
            path, *parts = name[len("pytest "):].split("::")
            words.add(os.path.splitext(os.path.basename(path))[0])
            words.update(part.split("[")[0] for part in parts)
        else:
            # "FAIL: test_a (pkg.test_mod.Class.test_a)", without the last
            # part before Python 3.11
            match = re.match(r"\w+: (\S+)(?: \(([\w.]+)\))?", name)
            if match is None:
                continue
            parts = (match.group(2) or "").split(".")
            if parts[-1] == match.group(1):
                parts.pop()
            words.add(match.group(1))
            if "_FailedTest" not in parts:
                words.update(parts[-2:])
    return words - {""}


# The Textual TUI: its pilot tests are skipped (not failed) when textual is
# not installed, so a run on such an interpreter exits 0 having tested nothing.
FLEET_TUI_BASENAMES = ("fleet_tui.py", "test_fleet_tui.py")

_NO_TEXTUAL_RE = re.compile(r"textual is not installed", re.IGNORECASE)
_UNITTEST_SKIP_RE = re.compile(r"\bskipped=[1-9]\d*\b")
_PYTEST_SKIP_RE = re.compile(r"\b[1-9]\d*\s+skipped\b")


def touches_fleet_tui(paths, changed, acceptance=""):
    """True when the task works on the Textual TUI: a declared path or a staged
    changed path is fleet_tui.py / test_fleet_tui.py, or the acceptance command
    runs test_fleet_tui. Such a task must not be accepted from a run whose
    Textual pilot tests were all skipped."""
    declared = _path_entries(paths) if isinstance(paths, str) else list(paths or ())
    for name in declared + list(changed or ()):
        parts = str(name).strip().rstrip("/").split("/")
        if parts and parts[-1] in FLEET_TUI_BASENAMES:
            return True
    return "test_fleet_tui" in (acceptance or "")


def textual_env():
    """What an acceptance run that needs Textual gets on top of its environment:
    a missing Textual is fatal, and python3 is the dashboard venv's python when
    this machine has one. Briefs say plain python3, which has no Textual."""
    env = {"FLEET_REQUIRE_TEXTUAL": "1"}
    venv = os.path.expanduser("~/.local/share/fleet-tui-venv/bin")
    if os.access(os.path.join(venv, "python3"), os.X_OK):
        env["PATH"] = venv + os.pathsep + os.environ.get("PATH", os.defpath)
    return env


def acceptance_env(worktree, acceptance, requires_textual):
    """Extra environment for one acceptance run, or None.

    Any check on the fleet's own checkout runs on the dashboard venv's python,
    because the suite imports the TUI tests. Textual stays optional there,
    unless the task is about the TUI. A check that runs pytest keeps its own
    python, because that venv has no pytest, unless it also runs unittest for a
    TUI task."""
    needs = requires_textual or "FLEET_REQUIRE_TEXTUAL=1" in acceptance
    if not needs and not os.path.isfile(os.path.join(worktree, "fleet_tui.py")):
        return None
    env = textual_env()
    if not needs:
        del env["FLEET_REQUIRE_TEXTUAL"]
    if (re.search(r"(?:^|[\s;&|(/])pytest(?![\w.-])", acceptance)
            and not (needs and "-m unittest" in acceptance)):
        env.pop("PATH", None)
    return env or None


def skipped_textual_tests(output):
    """True when combined acceptance output reports skipped tests: textual
    missing by name, a unittest 'OK (skipped=N)' summary, or a pytest
    'N skipped' summary. Only consulted for a fleet_tui task, where any skip
    means the Textual tests (and possibly everything else) never ran."""
    if not isinstance(output, str) or not output:
        return False
    return bool(_NO_TEXTUAL_RE.search(output)
                or _UNITTEST_SKIP_RE.search(output)
                or _PYTEST_SKIP_RE.search(output))


def textual_skip_reason():
    """The reject reason for an acceptance run that skipped the Textual tests
    on a fleet_tui task."""
    return ("acceptance skipped Textual tests on a fleet_tui task, so nothing "
            "was verified: run the tests with ~/.local/share/fleet-tui-venv/bin/python "
            "or another interpreter that has textual installed "
            "(FLEET_REQUIRE_TEXTUAL=1 was set for this acceptance run)")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib's default handler would re-send the
    Authorization header to whatever host the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_LOADAVG_PATH = "/proc/loadavg"
_MEMINFO_PATH = "/proc/meminfo"


def _machine_load():
    """Best-effort machine load for the health payload, for the dashboard bars.

    Reads /proc/loadavg (first field), /proc/meminfo (MemAvailable/MemTotal,
    kB -> MB) and os.cpu_count(). Every field is optional: a missing or
    unparsable source simply omits that key. This must never fail, delay or
    change the heartbeat, so it never raises and never blocks.
    """
    metrics = {}
    try:
        with open(_LOADAVG_PATH, encoding="ascii") as loadavg:
            metrics["load1"] = round(float(loadavg.read().split()[0]), 2)
    except Exception:
        pass
    try:
        with open(_MEMINFO_PATH, encoding="ascii") as meminfo:
            for line in meminfo:
                try:
                    name, _, rest = line.partition(":")
                    if name == "MemAvailable":
                        metrics["mem_available_mb"] = int(rest.split()[0]) // 1024
                    elif name == "MemTotal":
                        metrics["mem_total_mb"] = int(rest.split()[0]) // 1024
                except Exception:
                    continue
    except Exception:
        pass
    try:
        cpu_count = os.cpu_count()
        if cpu_count:
            metrics["cpu_count"] = cpu_count
    except Exception:
        pass
    return metrics


class _CheckStopped(Exception):
    """A check ended because the lease was lost or the task cancelled."""

    def __init__(self, proc, state):
        super().__init__("stopped")
        self.proc = proc
        self.state = state


class _LeaseState:
    """State shared between the heartbeat thread and the main thread while
    one attempt runs, from the moment the lease is taken until it is handed
    back."""

    def __init__(self, shutdown_event=None):
        self.stop = threading.Event()
        self.killed = threading.Event()  # the adapter's process group was killed
        self.kill_at = None              # monotonic time of that kill
        self.stale = False               # a heartbeat answered 409
        self.cancel = False              # a heartbeat answered {"cancel": true}
        self.timed_out = False           # the work_limit deadline killed the group
        self.shutdown_event = shutdown_event
        self.shutdown = False            # runner shutting down (SIGTERM/SIGINT)
        self.proc = None                 # the adapter, from attach() to detach()
        self.detached = False            # waited for and let go of, never signalled
        self._lock = threading.Lock()

    def attach(self, proc):
        """Hand the state the process the heartbeat thread may have to kill.
        A 409 or a cancel that arrived before the process existed kills it
        here, the moment it does."""
        shutting_down = False
        with self._lock:
            self.proc = proc
            self.detached = False
            pending = self.killed.is_set() or self.stale or self.cancel
            if (not pending
                    and self.shutdown_event is not None
                    and self.shutdown_event.is_set()):
                self.shutdown = True
                shutting_down = True
        if pending:
            self.kill()
        elif shutting_down:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass

    def detach(self):
        """Let the adapter go once it has been waited for. Its pid is then
        reaped and may already belong to another process, so a late 409 or
        cancel during the result upload or the worktree cleanup must never
        signal it. Returns the process it held."""
        with self._lock:
            proc, self.proc = self.proc, None
            self.detached = True
        return proc

    def kill(self, proc=None):
        """Kill the adapter's process group once. The adapter runs in its own
        session, so its pgid is its pid. The process is read inside the lock,
        and it is signalled only while it is still running: an exited or
        detached one is never signalled. ``proc`` is used only before
        attach(), for a heartbeat that answered 409 or cancel while the
        adapter did not exist yet."""
        with self._lock:
            target = self.proc
            if target is None:
                if self.detached:
                    return
                target = proc
            if target is None or self.killed.is_set():
                return
            if target.poll() is not None:
                return
            self.kill_at = time.monotonic()
            self.killed.set()
            try:
                os.killpg(target.pid, signal.SIGKILL)
            except OSError:
                pass


def _body_size(payload):
    """The bytes post() puts on the wire for one report body."""
    try:
        return len(json.dumps(payload).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def _error_detail(body):
    """The queue's own words for a refusal, short enough for a log line."""
    if isinstance(body, dict):
        for key in ("error", "reason"):
            detail = body.get(key)
            if isinstance(detail, str) and detail.strip():
                return detail.strip()[:200]
    return "no detail"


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


class Runner:
    def __init__(self, args, *, clock=None, sleep=None, clone_fn=None, fetch_fn=None):
        self.queue = args.queue.rstrip("/")
        self.token = args.token
        self.providers = list(args.providers)
        self._explicit_providers = set(self.providers)
        self.adapters = args.adapters
        self.reviews = args.reviews
        # What this runner can really do: work needs a worker adapter, a review
        # needs a review adapter. Auto-joined enabled providers (like agy and
        # claude when installed and signed in) enter adapters/reviews alongside
        # the explicitly passed --providers list.
        if self.adapters or self.reviews:
            order = list(self.providers)
            for mapping in (self.adapters or {}, self.reviews or {}):
                for name in mapping:
                    if name not in order:
                        order.append(name)
            self.work_providers = [name for name in order
                                   if (self.adapters or {}).get(name) is not None]
            self.review_providers = [name for name in order
                                     if (self.reviews or {}).get(name) is not None]
        else:
            self.work_providers = list(self.providers)
            self.review_providers = list(self.providers)
        self.home = args.home
        self.heartbeat = args.heartbeat
        self.idle = args.idle
        raw_pool = getattr(args, "pool", 1)
        self.pool = max(1, int(1 if raw_pool is None else raw_pool))
        self.arch = getattr(args, "arch", None)
        raw_tags = getattr(args, "tags", None)
        self.tags = list(raw_tags) if raw_tags else []
        raw_opt_in = getattr(args, "opt_in_tags", None)
        self.opt_in_tags = list(raw_opt_in) if raw_opt_in else []
        raw_roles = getattr(args, "roles", None)
        self.roles = list(raw_roles) if raw_roles is not None else None
        raw_auth = getattr(args, "auth_checks", None)
        self.auth_checks = dict(raw_auth) if raw_auth else {}
        self._auth_ttl = 300.0
        self._auth_cache = {}
        self.projects_path = getattr(args, "projects_path", None)
        self.allowed_remotes = getattr(args, "allowed_remotes", None)
        clone_dir = getattr(args, "clone_dir", None) or "~/fleet-projects"
        self.clone_dir = os.path.abspath(os.path.expanduser(str(clone_dir)))
        self._shutdown_event = threading.Event()
        self._shutdown_grace = 3.0
        self.clock = clock or time.monotonic
        self._wall_clock = time.time
        self.sleep = self._sleep if sleep is None else sleep
        self.clone_fn = clone_fn or _default_clone
        self.fetch_fn = fetch_fn or _default_fetch
        self._manual_projects = _normalize_projects(args.projects)
        self._auto_projects = {}
        if not getattr(args, "_defer_auto_load", False):
            auto_loaded = _load_projects(self._auto_projects_path(), missing_ok=True)
            if auto_loaded is not None:
                self._auto_projects = auto_loaded
        self.projects = {**self._auto_projects, **self._manual_projects}
        self._last_sync = None
        # Single-flight guard for the project-sync rebuild (sync_projects):
        # one rebuild in flight at a time, under _rebuild_lock. Ticks that
        # arrive while a rebuild is in flight (or inside SYNC_INTERVAL) are
        # coalesced away and counted in _rebuild_skipped -- never silent --
        # and a tick coalesced mid-flight marks _rebuild_pending so the
        # newest input is applied once the in-flight rebuild ends. The count
        # travels inside the health payload (see _health_payload).
        self._rebuild_lock = threading.Lock()
        self._rebuild_cv = threading.Condition(self._rebuild_lock)
        self._rebuild_in_flight = False
        self._rebuild_pending = False
        self._rebuild_skipped = 0
        self._disallowed_logged = set()
        self._clone_failed_at = {}
        self._legacy_lease_until = None
        self._legacy_lease_level = 2
        self._health_posted_at = 0.0
        # Ticks of the idle loop coalesced away while a health post was in
        # flight (or inside HEALTH_POST_INTERVAL); exposed in the health
        # payload so the coalescing is observable, never silent.
        self._health_skipped = 0
        # Slots in flight after the lease currently being checked; the memory
        # floor scales with it (see _capacity_short).
        self._capacity_slots = 1
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())
        # attempt_id -> (repo, worktree) for worktrees this runner created.
        self._created = {}
        self._active_projects = {}
        self._delivery_persisted = {}
        self._created_lock = threading.Lock()
        self._repo_locks_guard = threading.Lock()
        self._repo_locks = {}
        self._projects_op_lock = threading.RLock()
        self._deleted_project_mtimes, self._applied_deletion_ids, self._hidden_project_paths, self._known_path_seen = self._load_deleted_state()
        self._url_mismatch_logged = set()
        self.projects = self._visible_projects()
        self._known_repo_paths = self._load_known_repo_paths()
        for kname, kpaths in self._known_repo_paths.items():
            seen_map = self._known_path_seen.setdefault(kname, {})
            for kp in (kpaths or ()):
                if kp not in seen_map:
                    seen_map[kp] = {
                        "ts": None,
                        "fp": None,
                        "id": None,
                        "replaced": False,
                    }
        self._remember_project_paths(self.projects)
        self._pending_deletions_hint = False
        self._last_deletions_sync = None
        self._deletion_gen = {}

    # -- HTTP -------------------------------------------------------------

    @staticmethod
    def _parse_json_body(raw):
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    def get(self, path):
        """GET JSON from the queue. Returns (status, parsed body or None).
        status is None when the queue could not be reached at all."""
        req = urllib.request.Request(
            self.queue + path, method="GET",
            headers={"Authorization": "Bearer " + self.token})
        try:
            with self.opener.open(req, timeout=HTTP_TIMEOUT) as resp:
                status = resp.status
                if resp.headers.get("X-Fleet-Pending-Deletions") == "1":
                    self._pending_deletions_hint = True
                raw = resp.read()
        except urllib.error.HTTPError as error:
            raw = b""
            try:
                raw = error.read()
            except Exception:
                pass
            finally:
                try:
                    error.close()
                except Exception:
                    pass
            return error.code, self._parse_json_body(raw)
        except Exception:
            return None, None
        return status, self._parse_json_body(raw)

    def post(self, path, payload):
        """POST JSON to the queue. Returns (status, parsed body or None).
        status is None when the queue could not be reached at all. The token
        goes only into the Authorization header of a request to --queue.

        A finished result or verdict may carry a whole patch, which a slow
        link takes far longer to upload than a lease or a heartbeat: those
        endpoints get UPLOAD_TIMEOUT, everything else HTTP_TIMEOUT."""
        timeout = UPLOAD_TIMEOUT if _ATTEMPT_REPORT_RE.fullmatch(path) else HTTP_TIMEOUT
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.queue + path, data=data, method="POST",
            headers={"Authorization": "Bearer " + self.token,
                     "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                status = resp.status
                if resp.headers.get("X-Fleet-Pending-Deletions") == "1":
                    self._pending_deletions_hint = True
                raw = resp.read()
        except urllib.error.HTTPError as error:
            raw = b""
            try:
                raw = error.read()
            except Exception:
                pass
            finally:
                try:
                    error.close()
                except Exception:
                    pass
            return error.code, self._parse_json_body(raw)
        except Exception:
            return None, None
        return status, self._parse_json_body(raw)

    # -- projects & auto-clone -------------------------------------------

    def _auto_projects_path(self):
        return os.path.join(self.home, "projects.auto.json")

    def _known_repo_paths_file(self):
        return os.path.join(self.home, "repo_paths.json")

    def _deleted_state_file(self):
        return os.path.join(self.home, "deleted_projects.json")

    def _load_deleted_state(self):
        """Load persisted hidden-project state, applied deletion IDs, and
        first-seen path timestamps so deletions survive runner restarts even if
        ``--projects`` is read-only or edited for unrelated projects."""
        path = self._deleted_state_file()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
            return {}, set(), {}, {}
        if not isinstance(doc, dict):
            return {}, set(), {}, {}
        mtimes = {}
        raw_mtimes = doc.get("hidden_mtimes")
        if isinstance(raw_mtimes, dict):
            for name, val in raw_mtimes.items():
                if not isinstance(name, str) or not name:
                    continue
                if val is None:
                    mtimes[name] = None
                elif isinstance(val, list) and len(val) == 2:
                    try:
                        mtimes[name] = (int(val[0]), int(val[1]))
                    except (TypeError, ValueError):
                        pass
        applied_ids = set()
        raw_ids = doc.get("applied_ids")
        if isinstance(raw_ids, list):
            for item in raw_ids:
                if isinstance(item, str) and item:
                    applied_ids.add(item)
        hidden_paths = {}
        raw_hpaths = doc.get("hidden_paths")
        if isinstance(raw_hpaths, dict):
            for name, val in raw_hpaths.items():
                if not isinstance(name, str) or not name:
                    continue
                if isinstance(val, str) and val:
                    hidden_paths[name] = {"path": val, "fp": None, "id": None}
                elif isinstance(val, dict) and isinstance(val.get("path"), str) and val["path"]:
                    hid = val.get("id")
                    hidden_paths[name] = {
                        "path": val["path"],
                        "fp": _clean_fingerprint(val.get("fp")),
                        "id": hid if isinstance(hid, str) and hid else None,
                    }
        path_seen = {}
        raw_seen = doc.get("known_path_seen")
        if isinstance(raw_seen, dict):
            for name, pmap in raw_seen.items():
                if not isinstance(name, str) or not name or not isinstance(pmap, dict):
                    continue
                cleaned = {}
                for p, rec in pmap.items():
                    if not isinstance(p, str) or not p:
                        continue
                    if rec is None:
                        cleaned[p] = {"ts": None, "fp": None, "id": None, "replaced": False}
                    elif isinstance(rec, (int, float)) and not isinstance(rec, bool):
                        cleaned[p] = {"ts": float(rec), "fp": None, "id": None, "replaced": False}
                    elif isinstance(rec, dict):
                        rts = rec.get("ts")
                        if rts is None:
                            ts_val = None
                        elif isinstance(rts, (int, float)) and not isinstance(rts, bool):
                            ts_val = float(rts)
                        else:
                            ts_val = None
                        rid = rec.get("id")
                        cleaned[p] = {
                            "ts": ts_val,
                            "fp": _clean_fingerprint(rec.get("fp")),
                            "id": rid if isinstance(rid, str) and rid else None,
                            "replaced": bool(rec.get("replaced")),
                        }
                if cleaned:
                    path_seen[name] = cleaned
        return mtimes, applied_ids, hidden_paths, path_seen

    def _save_deleted_state(self):
        path = self._deleted_state_file()
        payload = {
            "applied_ids": sorted(self._applied_deletion_ids),
            "hidden_mtimes": {
                k: (list(v) if isinstance(v, tuple) else None)
                for k, v in sorted(self._deleted_project_mtimes.items())
            },
            "hidden_paths": {
                k: (
                    {"path": v, "fp": None, "id": None}
                    if isinstance(v, str)
                    else {
                        "path": v.get("path"),
                        "fp": v.get("fp"),
                        "id": v.get("id"),
                    }
                )
                for k, v in sorted(self._hidden_project_paths.items())
                if (isinstance(v, str) and v)
                or (isinstance(v, dict) and isinstance(v.get("path"), str) and v.get("path"))
            },
            "known_path_seen": {
                k: {
                    p: {
                        "ts": rec.get("ts"),
                        "fp": rec.get("fp"),
                        "id": rec.get("id"),
                        "replaced": bool(rec.get("replaced")),
                    }
                    for p, rec in sorted(pmap.items())
                    if isinstance(rec, dict)
                }
                for k, pmap in sorted(self._known_path_seen.items())
                if pmap
            },
        }
        try:
            os.makedirs(self.home, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".deleted_projects.", suffix=".tmp",
                                            dir=self.home)
            fd_owned = True
            try:
                os.fchmod(fd, 0o600)
                handle = os.fdopen(fd, "w", encoding="utf-8")
                fd_owned = False
                with handle:
                    json.dump(payload, handle, indent=2, sort_keys=True)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, path)
            except Exception:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        except OSError:
            pass

    def _projects_file_mtime_sec(self):
        if not self.projects_path:
            return None
        try:
            return float(os.stat(self.projects_path).st_mtime)
        except OSError:
            return None

    def _remove_manual_projects(self, names):
        """Remove ``names`` from ``self.projects_path`` atomically under an
        advisory file lock without touching any folder on disk. Resolves
        symlinks so a symlinked projects file keeps its link intact.
        Returns ``(removed_names, error_or_None)``."""
        targets = {str(n) for n in (names or ()) if n and n != "agent-orchestrator"}
        if not self.projects_path or not targets:
            return [], None
        raw_path = os.path.abspath(os.path.expanduser(str(self.projects_path)))
        file_path = os.path.realpath(raw_path)
        parent = os.path.dirname(file_path) or "."
        lock_path = os.path.join(parent, ".%s.lock" % os.path.basename(file_path))
        lock_fh = None
        try:
            try:
                lock_fh = open(lock_path, "a+", encoding="utf-8")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                return [], exc
            try:
                mode = os.stat(file_path).st_mode & 0o777
            except FileNotFoundError:
                return [], None
            except OSError as exc:
                return [], exc
            try:
                with open(file_path, "r", encoding="utf-8") as fh:
                    doc = json.load(fh)
            except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError) as exc:
                return [], exc
            if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
                return [], None
            kept = []
            removed = []
            for entry in doc["projects"]:
                ename = entry.get("name") if isinstance(entry, dict) else None
                if isinstance(ename, str) and ename in targets:
                    removed.append(ename)
                else:
                    kept.append(entry)
            if not removed:
                return [], None
            doc["projects"] = kept
            tmp_path = None
            try:
                fd, tmp_path = tempfile.mkstemp(prefix=".projects.", suffix=".tmp", dir=parent)
                fd_owned = True
                try:
                    os.fchmod(fd, mode)
                    handle = os.fdopen(fd, "w", encoding="utf-8")
                    fd_owned = False
                    with handle:
                        json.dump(doc, handle, indent=2)
                        handle.write("\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp_path, file_path)
                except Exception:
                    if fd_owned:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                    raise
            except OSError as exc:
                return [], exc
            return removed, None
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lock_fh.close()
                except OSError:
                    pass

    def _load_known_repo_paths(self):
        """Load persisted project->paths map so worktree cleanup survives
        ``remove_runner_projects()`` and runner restarts."""
        path = self._known_repo_paths_file()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
            return {}
        if not isinstance(doc, dict):
            return {}
        out = {}
        for name, val in doc.items():
            if isinstance(name, str) and isinstance(val, list):
                paths = [str(p) for p in val if isinstance(p, str) and p]
                if paths:
                    out[name] = paths
        return out

    def _save_known_repo_paths(self):
        path = self._known_repo_paths_file()
        try:
            os.makedirs(self.home, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".repo_paths.", suffix=".tmp",
                                            dir=self.home)
            fd_owned = True
            try:
                os.fchmod(fd, 0o600)
                handle = os.fdopen(fd, "w", encoding="utf-8")
                fd_owned = False
                with handle:
                    json.dump(self._known_repo_paths, handle, indent=2, sort_keys=True)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, path)
            except Exception:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        except OSError:
            pass

    def _remember_project_paths(self, projects_map):
        changed = False
        seen_changed = False
        now = float(self._wall_clock())
        for name, info in (projects_map or {}).items():
            ppath = info.get("path") if isinstance(info, dict) else None
            if not isinstance(name, str) or not ppath:
                continue
            abs_p = os.path.abspath(os.path.expanduser(str(ppath)))
            existing = self._known_repo_paths.setdefault(name, [])
            if abs_p not in existing:
                existing.append(abs_p)
                changed = True
            cur_fp = _repo_fingerprint(abs_p)
            cur_id = info.get("instance_id") if isinstance(info, dict) else None
            if not isinstance(cur_id, str) or not cur_id:
                cur_id = None
            seen_map = self._known_path_seen.setdefault(name, {})
            rec = seen_map.get(abs_p)
            if not isinstance(rec, dict):
                seen_map[abs_p] = {
                    "ts": now,
                    "fp": cur_fp,
                    "id": cur_id,
                    "replaced": False,
                }
                seen_changed = True
            else:
                old_fp = rec.get("fp")
                old_id = rec.get("id")
                fp_changed = (
                    old_fp is not None and cur_fp is not None and cur_fp != old_fp
                )
                id_changed = (cur_id is not None and cur_id != old_id)
                if fp_changed or id_changed:
                    seen_map[abs_p] = {
                        "ts": now,
                        "fp": cur_fp,
                        "id": cur_id,
                        "replaced": True,
                    }
                    seen_changed = True
                elif old_fp is None and cur_fp is not None:
                    # Backfill fingerprint for a pre-upgrade entry without
                    # pretending an old path-only timestamp proves identity.
                    rec["fp"] = cur_fp
                    if cur_id is not None:
                        rec["id"] = cur_id
                    if rec.get("ts") is not None:
                        rec["ts"] = None
                    seen_changed = True
        if changed:
            self._save_known_repo_paths()
        if seen_changed:
            self._save_deleted_state()

    def _clear_replaced_flags(self):
        changed = False
        now = float(self._wall_clock())
        for pmap in self._known_path_seen.values():
            if not isinstance(pmap, dict):
                continue
            for rec in pmap.values():
                if not isinstance(rec, dict):
                    continue
                if rec.get("replaced"):
                    rec["replaced"] = False
                    changed = True
                if rec.get("ts") is None and rec.get("fp") is not None:
                    rec["ts"] = now
                    changed = True
        if changed:
            self._save_deleted_state()

    def _projects_file_mtime(self):
        if not self.projects_path:
            return None
        try:
            st = os.stat(self.projects_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _visible_projects(self):
        """Projects currently active for leasing (hides tombstoned names without
        dropping ``_auto_projects`` ownership records before retry succeeds)."""
        merged = {**self._auto_projects, **self._manual_projects}
        return {k: v for k, v in merged.items()
                if k not in self._deleted_project_mtimes}

    def reload_projects(self):
        """Reload --projects (when configured) and HOME/projects.auto.json.
        The --projects file wins on a name clash. If a file becomes unreadable
        or invalid, keep the last good set and log one stderr line."""
        with self._projects_op_lock:
            auto_loaded = _load_projects(self._auto_projects_path(), missing_ok=True)
            if auto_loaded is not None:
                self._auto_projects = auto_loaded
            if self.projects_path is not None:
                mtime = self._projects_file_mtime()
                loaded = _load_projects(self.projects_path)
                if loaded is not None:
                    # If the projects file changed after a deletion (e.g. the
                    # user recreated a local project with the same name), stop
                    # filtering that name out; never unhide an auto-cloned
                    # project whose clone removal failed and is still pending.
                    mtimes_changed = False
                    for dname, old_mtime in list(self._deleted_project_mtimes.items()):
                        if dname in loaded:
                            hidden_rec = self._hidden_project_paths.get(dname)
                            if hidden_rec is not None:
                                cur_path = os.path.realpath(
                                    os.path.expanduser(str(loaded[dname]["path"]))
                                )
                                if isinstance(hidden_rec, dict):
                                    old_path = hidden_rec.get("path")
                                    old_fp = hidden_rec.get("fp")
                                    old_id = hidden_rec.get("id")
                                else:
                                    old_path = hidden_rec
                                    old_fp = None
                                    old_id = None
                                cur_fp = _repo_fingerprint(cur_path)
                                cur_id = loaded[dname].get("instance_id")
                                unhide = (
                                    cur_path != old_path
                                    or (old_fp is not None and cur_fp is not None and cur_fp != old_fp)
                                    or (isinstance(cur_id, str) and cur_id and cur_id != old_id)
                                )
                            else:
                                unhide = mtime is not None and mtime != old_mtime
                        else:
                            unhide = dname not in self._auto_projects
                        if unhide:
                            self._deleted_project_mtimes.pop(dname, None)
                            self._hidden_project_paths.pop(dname, None)
                            mtimes_changed = True
                    if mtimes_changed:
                        self._save_deleted_state()
                    self._manual_projects = loaded
            self.projects = self._visible_projects()
            self._remember_project_paths(self.projects)

    def _is_git_work_tree(self, path):
        if not os.path.isdir(path):
            return False
        try:
            proc = self._git(path, "rev-parse", "--is-inside-work-tree", "--show-toplevel")
        except OSError:
            return False
        if proc.returncode != 0:
            return False
        lines = proc.stdout.splitlines()
        if len(lines) < 2 or lines[0].strip() != "true":
            return False
        return os.path.realpath(lines[1].strip()) == os.path.realpath(path)

    def _lease_projects(self):
        served = {}
        for name, info in self.projects.items():
            if self._is_git_work_tree(info["path"]):
                served[name] = list(info["roles"])
        return served

    def _record_auto_project(self, name, path, url):
        auto_path = self._auto_projects_path()
        entries = None
        if os.path.exists(auto_path):
            try:
                doc = json.loads(Path(auto_path).read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("projects"), list):
                    entries = [e for e in doc["projects"]
                               if isinstance(e, dict) and e.get("name") != name]
            except (OSError, UnicodeDecodeError, ValueError):
                entries = None
        if entries is None:
            entries = []
            for existing_name, existing_info in self._auto_projects.items():
                if existing_name == name:
                    continue
                item = {"name": existing_name, "path": existing_info["path"]}
                if "url" in existing_info:
                    item["url"] = existing_info["url"]
                entries.append(item)
        abs_path = os.path.abspath(path)
        entries.append({"name": name, "path": abs_path, "url": url})
        os.makedirs(self.home, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".projects.auto.", suffix=".tmp",
                                        dir=self.home)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
            fd_owned = False
            with handle:
                json.dump({"projects": entries}, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, auto_path)
        except Exception:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        self._auto_projects[name] = {
            "path": abs_path,
            "roles": list(_PROJECT_ROLES),
            "acceptance_prefix": None,
            "url": url,
        }
        self.projects = self._visible_projects()

    def _save_auto_projects(self):
        """Atomically persist ``self._auto_projects`` to ``projects.auto.json``."""
        auto_path = self._auto_projects_path()
        entries = []
        for existing_name, existing_info in sorted(self._auto_projects.items()):
            item = {"name": existing_name, "path": existing_info["path"]}
            if "url" in existing_info and existing_info["url"] is not None:
                item["url"] = existing_info["url"]
            entries.append(item)
        os.makedirs(self.home, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".projects.auto.", suffix=".tmp",
                                        dir=self.home)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
            fd_owned = False
            with handle:
                json.dump({"projects": entries}, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, auto_path)
        except Exception:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _clone_project(self, name, url, dest, deletion_gen=None):
        # Run the slow network clone OUTSIDE self._projects_op_lock so other
        # pool workers calling reload_projects() on lease never block. Re-acquire
        # self._projects_op_lock only for the brief atomic rename + state update.
        tmpdir = None
        try:
            os.makedirs(self.clone_dir, exist_ok=True)
            tmpdir = tempfile.mkdtemp(prefix=".tmp-%s-" % name, dir=self.clone_dir)
            result = self.clone_fn(url, tmpdir)
            if result is False:
                raise RuntimeError("clone failed")
            with self._projects_op_lock:
                if (deletion_gen is not None
                        and self._deletion_gen.get(name, 0) != deletion_gen):
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    tmpdir = None
                    return
                if name in self._deleted_project_mtimes or name in self.projects:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    tmpdir = None
                    return
                if os.path.lexists(dest):
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    tmpdir = None
                    sys.stderr.write(
                        "runner: clone destination already exists for project %s; skipping\n"
                        % name)
                    return
                os.rename(tmpdir, dest)
                tmpdir = None
                self._clone_failed_at.pop(name, None)
                try:
                    self._record_auto_project(name, dest, url)
                except Exception as error:
                    sys.stderr.write(
                        "runner: failed to update projects.auto.json for %s (%s)\n"
                        % (name, type(error).__name__))
        except Exception as error:
            if tmpdir is not None:
                shutil.rmtree(tmpdir, ignore_errors=True)
            with self._projects_op_lock:
                self._clone_failed_at[name] = self.clock()
            sys.stderr.write("runner: clone failed for project %s (%s)\n"
                             % (name, type(error).__name__))
            return

    def sync_projects(self):
        """Sync projects registered in the queue at most once per 60 s,
        only when --allowed-remotes is configured.

        The sync is a rebuild of the local project clones from the queue's
        project list, and it stays single-flight: while one rebuild is in
        flight (under _rebuild_lock), a tick is coalesced away -- counted in
        self._rebuild_skipped, never dropped silently -- and marked pending,
        so the last input is applied once the in-flight rebuild ends and the
        final local state always matches the newest queue list (no lost
        update). Ticks coalesced by the 60 s interval are counted the same
        way. The counter is exposed in the health payload (see
        _health_payload), the chain the status/metrics views already read
        counters from.
        """
        if self.allowed_remotes is None:
            return
        with self._rebuild_cv:
            now = self.clock()
            interval_ok = (self._last_sync is None
                           or (now - self._last_sync) >= SYNC_INTERVAL)
            if self._rebuild_in_flight:
                # One rebuild in flight at a time: coalesce this tick, count
                # it, and re-apply the newest input when it ends.
                self._rebuild_skipped += 1
                self._rebuild_pending = True
                return
            if not (interval_ok or self._rebuild_pending):
                self._rebuild_skipped += 1
                return
            self._rebuild_in_flight = True
            self._rebuild_pending = False
        try:
            while True:
                self._last_sync = self.clock()
                self._sync_projects_once()
                with self._rebuild_cv:
                    if not self._rebuild_pending:
                        return
                    # A tick was coalesced while the rebuild was in flight:
                    # apply the last input now that the rebuild has ended.
                    self._rebuild_pending = False
        finally:
            with self._rebuild_cv:
                self._rebuild_in_flight = False

    def _is_direct_fleet_child(self, root, path):
        """True only when ``path`` is a real, non-symlink direct child of ``root``."""
        if not root or not path or os.path.islink(path):
            return False
        real_root = os.path.realpath(root)
        parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        if parent != real_root:
            return False
        real_path = os.path.realpath(path)
        return real_path != real_root and real_path.startswith(real_root + os.sep)

    def _gitdir_belongs_to_repo(self, worktree_dir, repo_paths):
        """True only when ``worktree_dir/.git`` points to ``<repo>/.git/worktrees/<...>``."""
        git_ptr = os.path.join(worktree_dir, ".git")
        if not os.path.isfile(git_ptr) or os.path.islink(git_ptr):
            return False
        try:
            with open(git_ptr, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline(2048).strip()
        except OSError:
            return False
        if not first_line.lower().startswith("gitdir:"):
            return False
        raw_target = first_line.split(":", 1)[1].strip()
        if not raw_target:
            return False
        if os.path.isabs(raw_target):
            target_real = os.path.realpath(raw_target)
        else:
            target_real = os.path.realpath(os.path.join(worktree_dir, raw_target))
        for rpath in repo_paths:
            if not rpath:
                continue
            real_repo = os.path.realpath(rpath)
            wt_root = os.path.join(real_repo, ".git", "worktrees")
            if target_real.startswith(wt_root + os.sep):
                return True
        return False

    def _cleanup_work_for_project(self, rname, repo_paths):
        """Remove fleet-owned worktrees and attempt dirs belonging to ``rname``.

        Removes worktrees BEFORE their attempt dirs (which hold ``meta.json``)
        and returns ``(removed_count, errors_list)`` so any ``OSError`` triggers
        an ``error`` ACK and an automatic retry on the next sync.
        """
        removed = 0
        errors = []
        with self._created_lock:
            active_attempts = set(self._created.keys()) | set(self._active_projects.keys())
        # Phase 1 (read-only): find attempt dirs matching this project via meta.json.
        matched_attempts = {}  # entry -> adir
        attempts_dir = os.path.join(self.home, "attempts")
        if os.path.isdir(attempts_dir):
            for entry in list(os.listdir(attempts_dir)):
                if entry in active_attempts:
                    continue
                adir = os.path.join(attempts_dir, entry)
                if not self._is_direct_fleet_child(attempts_dir, adir):
                    continue
                for fname in ("meta.json", "spec.json", "task.json", "review_input.json"):
                    fpath = os.path.join(adir, fname)
                    if os.path.isfile(fpath) and not os.path.islink(fpath):
                        try:
                            with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                                doc = json.load(fh)
                            if isinstance(doc, dict) and doc.get("project") == rname:
                                matched_attempts[entry] = adir
                                break
                        except (OSError, ValueError):
                            pass
        # Phase 2: remove worktrees FIRST so meta.json survives if rmtree fails.
        failed_worktrees = set()
        work_dir = os.path.join(self.home, "work")
        clean_paths = [p for p in (repo_paths or ()) if p]
        if os.path.isdir(work_dir) and (clean_paths or matched_attempts):
            for entry in list(os.listdir(work_dir)):
                if entry in active_attempts:
                    continue
                wt = os.path.join(work_dir, entry)
                if not self._is_direct_fleet_child(work_dir, wt):
                    continue
                if entry in matched_attempts or self._gitdir_belongs_to_repo(wt, clean_paths):
                    try:
                        shutil.rmtree(wt)
                        removed += 1
                    except OSError as exc:
                        failed_worktrees.add(entry)
                        errors.append("worktree %s: %s" % (entry, exc))
        # Phase 3: remove attempt dirs only when their worktree did not fail.
        for entry, adir in matched_attempts.items():
            if entry in failed_worktrees:
                continue
            try:
                shutil.rmtree(adir)
                removed += 1
            except OSError as exc:
                errors.append("attempt %s: %s" % (entry, exc))
        return removed, errors

    def _apply_project_deletions(self, deletions):
        """Apply pending project deletion tombstones and ACK per machine.

        Only deletes clones strictly inside ``self.clone_dir`` and work folders
        strictly inside ``self.home``. Never deletes user-owned folders outside
        ``self.clone_dir``, never follows symlinks, never deletes a folder
        still referenced by another remaining project, and never deletes while
        an active attempt on this runner is using that project.
        """
        tombstoned = set()
        with self._projects_op_lock:
            for item in (deletions or ()):
                if not isinstance(item, dict):
                    continue
                del_id = str(item.get("id") or "")
                project = str(item.get("project") or "")
                raw_names = item.get("repo_names")
                if not del_id or not project or project == "agent-orchestrator":
                    continue
                # If a previous ACK was lost after we already applied this
                # deletion ID, simply re-send the ACK without touching any
                # folders or a newly recreated project with the same name.
                if del_id in self._applied_deletion_ids:
                    self.post(
                        "/v1/projects/deletions/%s/ack" % urllib.parse.quote(del_id, safe=""),
                        {"status": "done", "detail": "already applied"},
                    )
                    continue
                # Use ONLY the explicit unshared repo_names from the queue tombstone
                # (queue_store.delete_project already excludes any shared repo in
                # keep_registered, even if its name equals project).
                if not isinstance(raw_names, list):
                    raw_names = [project]
                target_names = []
                for name in raw_names:
                    if (isinstance(name, str) and _PROJECT.fullmatch(name)
                            and name not in (".", "..", "agent-orchestrator")
                            and name not in target_names):
                        target_names.append(name)
                tombstoned.update(target_names)

                # Never delete a project that has an active attempt in flight on
                # this runner: leave the tombstone pending so the next tick
                # cleans it up as soon as the cancelled attempt exits.
                with self._created_lock:
                    busy_projects = set(self._active_projects.values())
                if any(rname in busy_projects for rname in target_names):
                    continue

                # Compute paths still used by OTHER remaining projects on this runner.
                target_set = set(target_names)
                shared_realpaths = set()
                for pname, info in list(self.projects.items()):
                    if pname in target_set:
                        continue
                    ppath = info.get("path") if isinstance(info, dict) else None
                    if ppath:
                        shared_realpaths.add(os.path.realpath(os.path.expanduser(str(ppath))))

                removed_parts = []
                kept_parts = []
                errors = []
                auto_changed = False
                paths_changed = False
                removed_manual, manual_write_err = self._remove_manual_projects(target_names)
                cur_mtime = self._projects_file_mtime()
                for rname in target_names:
                    self._deletion_gen[rname] = self._deletion_gen.get(rname, 0) + 1
                    clone_path = os.path.join(self.clone_dir, rname)
                    known_paths = [clone_path]
                    for source in (self._auto_projects, self._manual_projects):
                        info = source.get(rname)
                        ppath = info.get("path") if isinstance(info, dict) else None
                        if ppath and ppath not in known_paths:
                            known_paths.append(ppath)
                    for prev_path in self._known_repo_paths.get(rname) or ():
                        if prev_path and prev_path not in known_paths:
                            known_paths.append(prev_path)
                    # Check if ANY known path for rname is shared before cleaning!
                    unshared_paths = [
                        p for p in known_paths
                        if os.path.realpath(os.path.expanduser(str(p))) not in shared_realpaths
                    ]
                    was_auto_cloned = rname in self._auto_projects
                    manual_info = self._manual_projects.get(rname)
                    was_manual = manual_info is not None
                    self._manual_projects.pop(rname, None)
                    if manual_write_err is not None or (was_manual and self.projects_path is None):
                        self._deleted_project_mtimes[rname] = cur_mtime
                        if isinstance(manual_info, dict) and manual_info.get("path"):
                            real_p = os.path.realpath(
                                os.path.expanduser(str(manual_info["path"]))
                            )
                            mid = manual_info.get("instance_id")
                            self._hidden_project_paths[rname] = {
                                "path": real_p,
                                "fp": _repo_fingerprint(real_p),
                                "id": mid if isinstance(mid, str) and mid else None,
                            }
                    else:
                        self._deleted_project_mtimes.pop(rname, None)
                        self._hidden_project_paths.pop(rname, None)
                    self._clone_failed_at.pop(rname, None)
                    self._disallowed_logged.discard(rname)
                    self._url_mismatch_logged.discard(rname)

                    if not unshared_paths:
                        if was_auto_cloned:
                            self._auto_projects.pop(rname, None)
                            auto_changed = True
                        kept_parts.append("%s (shared)" % rname)
                        continue

                    repo_errors = []
                    with self._repo_lock(clone_path):
                        work_removed, work_errors = self._cleanup_work_for_project(
                            rname, unshared_paths
                        )
                        if work_removed:
                            removed_parts.append("%d work dir(s)" % work_removed)
                        if work_errors:
                            repo_errors.extend(work_errors)
                        if os.path.lexists(clone_path):
                            real_clone = os.path.realpath(clone_path)
                            if real_clone in shared_realpaths:
                                kept_parts.append("%s (shared)" % rname)
                            elif (was_auto_cloned
                                  and self._is_direct_fleet_child(self.clone_dir, clone_path)):
                                try:
                                    shutil.rmtree(clone_path)
                                    removed_parts.append("clone %s" % rname)
                                except OSError as exc:
                                    repo_errors.append("%s: %s" % (rname, exc))
                            else:
                                kept_parts.append("%s (not runner-cloned)" % rname)
                    if repo_errors:
                        self._deleted_project_mtimes[rname] = cur_mtime
                        errors.extend(repo_errors)
                    else:
                        if was_auto_cloned:
                            self._auto_projects.pop(rname, None)
                            auto_changed = True
                        if rname in self._known_repo_paths:
                            self._known_repo_paths.pop(rname, None)
                            paths_changed = True
                        self._known_path_seen.pop(rname, None)
                if paths_changed:
                    self._save_known_repo_paths()
                if auto_changed:
                    try:
                        self._save_auto_projects()
                    except Exception as exc:
                        errors.append("auto-projects save: %s" % exc)
                if not errors:
                    self._applied_deletion_ids.add(del_id)
                self._save_deleted_state()
                self.projects = self._visible_projects()
                ack_status = "error" if errors else "done"
                detail_parts = []
                if removed_parts:
                    detail_parts.append("removed " + ", ".join(removed_parts))
                if kept_parts:
                    detail_parts.append("kept " + ", ".join(kept_parts))
                if errors:
                    detail_parts.append("errors: " + "; ".join(errors))
                if not detail_parts and removed_manual:
                    detail_parts.append("removed %s from projects.json" % ", ".join(removed_manual))
                detail = "; ".join(detail_parts) or "nothing to remove (already gone)"
                self.post(
                    "/v1/projects/deletions/%s/ack" % urllib.parse.quote(del_id, safe=""),
                    {"status": ack_status, "detail": detail},
                )
        return tombstoned

    def _prune_completed_deletions(self, completed_deletions, active_registered_names,
                                   initial_file_mtime_sec=None):
        """Remove stale entries from ``self.projects_path`` for deletions that
        were already ACK'd before this runner started persisting manual-file
        removals. Never deletes any folder on disk.

        Uses one pre-sync ``initial_file_mtime_sec`` snapshot and batches all
        stale removals into a single atomic write so pruning one deletion never
        invalidates the mtime check for a second deletion in the same file.
        """
        file_mtime_sec = (
            self._projects_file_mtime_sec()
            if initial_file_mtime_sec is None
            else initial_file_mtime_sec
        )
        stale_all = []
        stale_seen = set()
        auto_hide_all = []
        auto_hide_seen = set()
        ids_to_mark = []
        changed = False
        for item in (completed_deletions or ()):
            if not isinstance(item, dict):
                continue
            del_id = str(item.get("id") or "")
            if not del_id or del_id in self._applied_deletion_ids:
                continue
            try:
                del_created = float(item.get("created") or 0.0)
            except (TypeError, ValueError):
                del_created = 0.0
            raw_names = item.get("repo_names")
            if not isinstance(raw_names, list):
                continue
            target_names = [
                name for name in raw_names
                if (isinstance(name, str) and _PROJECT.fullmatch(name)
                    and name not in (".", "..", "agent-orchestrator")
                    and name not in active_registered_names)
            ]
            stale = [n for n in target_names if n in self._manual_projects]
            manual_kept = set()
            if not stale:
                ids_to_mark.append(del_id)
            else:
                file_is_old = (
                    del_created <= 0.0
                    or file_mtime_sec is None
                    or file_mtime_sec <= del_created + 2.0
                )
                file_predates_deletion = (
                    del_created > 0.0
                    and file_mtime_sec is not None
                    and file_mtime_sec < del_created - 2.0
                )
                for rname in stale:
                    entry_info = self._manual_projects.get(rname)
                    entry_path = (
                        entry_info.get("path") if isinstance(entry_info, dict) else None
                    )
                    abs_p = (
                        os.path.abspath(os.path.expanduser(str(entry_path)))
                        if entry_path else None
                    )
                    cur_id = (
                        entry_info.get("instance_id")
                        if isinstance(entry_info, dict)
                        and isinstance(entry_info.get("instance_id"), str)
                        and entry_info.get("instance_id")
                        else None
                    )
                    cur_fp = _repo_fingerprint(abs_p) if abs_p else None
                    seen_map = self._known_path_seen.get(rname) or {}
                    seen_rec = seen_map.get(abs_p) if abs_p else None
                    was_replaced = False
                    if isinstance(seen_rec, dict):
                        old_fp = seen_rec.get("fp")
                        old_id = seen_rec.get("id")
                        if seen_rec.get("replaced"):
                            was_replaced = True
                        elif old_fp is not None and cur_fp is not None and cur_fp != old_fp:
                            was_replaced = True
                        elif cur_id is not None and cur_id != old_id:
                            was_replaced = True
                    if abs_p and not os.path.exists(abs_p):
                        is_stale = True
                    elif was_replaced and not file_predates_deletion:
                        is_stale = False
                    elif file_is_old:
                        is_stale = True
                    else:
                        is_stale = False
                        if isinstance(seen_rec, dict):
                            old_fp = seen_rec.get("fp")
                            old_id = seen_rec.get("id")
                            seen_ts = seen_rec.get("ts")
                            same_repo = (
                                old_fp is not None
                                and cur_fp is not None
                                and cur_fp == old_fp
                                and old_id == cur_id
                            )
                            if same_repo and seen_ts is not None and seen_ts <= del_created + 2.0:
                                is_stale = True
                    if is_stale:
                        if rname not in stale_seen:
                            stale_seen.add(rname)
                            stale_all.append(rname)
                    else:
                        manual_kept.add(rname)
                        if abs_p and was_replaced:
                            seen_map = self._known_path_seen.setdefault(rname, {})
                            seen_map[abs_p] = {
                                "ts": float(self._wall_clock()),
                                "fp": cur_fp,
                                "id": cur_id,
                                "replaced": True,
                            }
                            changed = True
                if not any(n in self._auto_projects for n in manual_kept):
                    ids_to_mark.append(del_id)
            auto_stale = [
                n for n in target_names
                if n in self._auto_projects and n not in manual_kept
            ]
            for rname in auto_stale:
                if rname not in auto_hide_seen:
                    auto_hide_seen.add(rname)
                    auto_hide_all.append(rname)
        if stale_all:
            stale_hidden = {}
            for rname in stale_all:
                minfo = self._manual_projects.get(rname)
                if isinstance(minfo, dict) and minfo.get("path"):
                    real_p = os.path.realpath(
                        os.path.expanduser(str(minfo["path"]))
                    )
                    mid = minfo.get("instance_id")
                    stale_hidden[rname] = {
                        "path": real_p,
                        "fp": _repo_fingerprint(real_p),
                        "id": mid if isinstance(mid, str) and mid else None,
                    }
            removed_manual, write_err = self._remove_manual_projects(stale_all)
            cur_mtime = self._projects_file_mtime()
            for rname in stale_all:
                self._deletion_gen[rname] = self._deletion_gen.get(rname, 0) + 1
                self._manual_projects.pop(rname, None)
                self._known_path_seen.pop(rname, None)
                if write_err is not None or (rname not in removed_manual and self.projects_path is None):
                    self._deleted_project_mtimes[rname] = cur_mtime
                    if rname in stale_hidden:
                        self._hidden_project_paths[rname] = stale_hidden[rname]
            changed = True
        if auto_hide_all:
            # A dismissed offline machine that later returns still has its old
            # auto-cloned record; hide it without deleting any folder on disk
            # so it never re-advertises the deleted project. Re-registering the
            # project on the queue unhides it automatically.
            cur_mtime = self._projects_file_mtime()
            for rname in auto_hide_all:
                self._deletion_gen[rname] = self._deletion_gen.get(rname, 0) + 1
                if rname not in self._deleted_project_mtimes:
                    self._deleted_project_mtimes[rname] = cur_mtime
                    changed = True
        for del_id in ids_to_mark:
            if del_id not in self._applied_deletion_ids:
                self._applied_deletion_ids.add(del_id)
                changed = True
        if changed:
            self._save_deleted_state()
            self.projects = self._visible_projects()

    def _sync_project_deletions(self):
        """Fetch and apply pending project deletions (and prune already-ACK'd
        entries from ``self.projects_path`` without auto-cloning).
        Returns True when the queue answered 200 (or 404 on an older queue)."""
        status, body = self.get("/v1/projects/deletions")
        if status == 404:
            self._pending_deletions_hint = False
            return True
        if (status != 200 or not isinstance(body, dict)
                or not isinstance(body.get("deletions"), list)):
            return False
        self._pending_deletions_hint = False
        with self._projects_op_lock:
            initial_mtime = self._projects_file_mtime_sec()
            if body["deletions"]:
                self._apply_project_deletions(body["deletions"])
            completed = body.get("deleted_projects")
            if isinstance(completed, list) and completed:
                active_registered = {
                    name for name in (body.get("active_projects") or ())
                    if isinstance(name, str) and name
                }
                self._prune_completed_deletions(
                    completed, active_registered,
                    initial_file_mtime_sec=initial_mtime,
                )
            self._clear_replaced_flags()
        return True

    def _sync_projects_once(self):
        status, body = self.get("/v1/projects")
        if (status != 200 or not isinstance(body, dict)
                or not isinstance(body.get("projects"), list)):
            sys.stderr.write("runner: project sync failed (status %s)\n" % status)
            return
        to_clone = []
        with self._projects_op_lock:
            # Snapshot projects.json mtime before any deletion edits it, so
            # pruning multiple completed deletions in the same sync still sees
            # the original file mtime.
            initial_mtime = self._projects_file_mtime_sec()
            # Always process pending deletions BEFORE auto-cloning so a deleted
            # project is cleaned up and never re-cloned.
            tombstoned = set()
            if isinstance(body.get("deletions"), list) and body["deletions"]:
                tombstoned = self._apply_project_deletions(body["deletions"])
            active_registered = {
                entry.get("name") for entry in body["projects"]
                if isinstance(entry, dict) and isinstance(entry.get("name"), str)
            }
            if isinstance(body.get("deleted_projects"), list) and body["deleted_projects"]:
                self._prune_completed_deletions(
                    body["deleted_projects"], active_registered,
                    initial_file_mtime_sec=initial_mtime,
                )
            self._clear_replaced_flags()

            for entry in body["projects"]:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name")
                url = entry.get("url")
                if (not isinstance(name, str) or not _PROJECT.fullmatch(name)
                        or name in (".", "..")):
                    continue
                if name in tombstoned:
                    continue
                auto_info = self._auto_projects.get(name)
                if auto_info is not None and name not in self._manual_projects:
                    old_url = auto_info.get("url")
                    if not old_url and auto_info.get("path"):
                        try:
                            rproc = self._git(
                                auto_info["path"], "remote", "get-url", "origin"
                            )
                            if rproc.returncode == 0:
                                old_url = rproc.stdout.strip()
                        except OSError:
                            old_url = None
                    if not _same_remote_url(old_url, url):
                        if name not in self._deleted_project_mtimes:
                            self._deleted_project_mtimes[name] = self._projects_file_mtime()
                            self._save_deleted_state()
                            self.projects = self._visible_projects()
                        if name not in self._url_mismatch_logged:
                            self._url_mismatch_logged.add(name)
                            sys.stderr.write(
                                "runner: skipping project %s: auto-clone URL differs from registered URL\n"
                                % name
                            )
                        continue
                if name in self._deleted_project_mtimes:
                    self._deleted_project_mtimes.pop(name, None)
                    self._hidden_project_paths.pop(name, None)
                    self._url_mismatch_logged.discard(name)
                    self._save_deleted_state()
                    self.projects = self._visible_projects()
                if name in self.projects:
                    continue
                if not is_allowed_remote_url(url, self.allowed_remotes):
                    if name not in self._disallowed_logged:
                        self._disallowed_logged.add(name)
                        sys.stderr.write(
                            "runner: skipping disallowed remote for project %s\n" % name)
                    continue
                last_fail = self._clone_failed_at.get(name)
                if (last_fail is not None
                        and (self.clock() - last_fail) < CLONE_RETRY_INTERVAL):
                    continue
                dest = os.path.join(self.clone_dir, name)
                if os.path.lexists(dest):
                    sys.stderr.write(
                        "runner: clone destination already exists for project %s; skipping\n"
                        % name)
                    continue
                to_clone.append((name, url, dest, self._deletion_gen.get(name, 0)))

        for name, url, dest, gen in to_clone:
            self._clone_project(name, url, dest, deletion_gen=gen)

    def _maybe_fetch_origin(self, repo):
        """When --allowed-remotes is configured and repo's origin remote URL
        passes validation and prefix check, run git fetch --quiet origin once.
        Returns True if a fetch was attempted."""
        if not self.allowed_remotes:
            return False
        remote_proc = self._git(repo, "remote", "get-url", "origin")
        if remote_proc.returncode != 0:
            return False
        origin_url = remote_proc.stdout.strip()
        if not is_allowed_remote_url(origin_url, self.allowed_remotes):
            return False
        try:
            self.fetch_fn(repo)
        except Exception as error:
            sys.stderr.write("runner: git fetch failed (%s)\n" % type(error).__name__)
        return True

    def _health_payload(self, ok, **extra):
        # rebuild_skipped rides here by default: the coalesced ticks of the
        # project-sync rebuild must be observable wherever the health payload
        # goes (/v1/runners/health -> the runners row -> fleet runners), so
        # the coalescing is never silent.
        health = {"ok": bool(ok), "rebuild_skipped": self._rebuild_skipped}
        health.update(extra)
        payload = {
            "health": health,
            "tags": list(self.tags),
            "opt_in_tags": list(self.opt_in_tags),
            "providers": self._available_providers(),
            "roles": list(self.roles) if self.roles is not None else list(_PROJECT_ROLES),
        }
        if self.arch is not None:
            payload["arch"] = self.arch
        payload.update(_machine_load())
        return payload

    def _post_health(self):
        """Post the health payload (machine load included) at most once per
        HEALTH_POST_INTERVAL, so an idle runner still feeds the dashboard bars.
        Best effort: a failed post must never disturb the loop.

        The coalescing stays single-flight (one post at a time), but a tick
        that arrives while a post is in flight is no longer dropped silently:
        it is counted in self._health_skipped and the count travels inside the
        health payload -- the runners row the status/metrics views already
        read counters from. The post that does go out is built fresh, so the
        last skipped input (the current machine load) is re-applied, never lost;
        the count is only cleared after a post the queue accepted."""
        now = self.clock()
        if now - self._health_posted_at < HEALTH_POST_INTERVAL:
            self._health_skipped += 1
            return
        self._health_posted_at = now
        payload = self._health_payload(True, skipped_ticks=self._health_skipped)
        status, _body = self.post("/v1/runners/health", payload)
        if status == 200:
            self._health_skipped = 0

    def _lease_health(self):
        health = {"ok": True, "skipped_ticks": self._health_skipped}
        try:
            cap = preflight.check_capacity(self.home)
        except Exception:
            return health
        if isinstance(cap, dict):
            if cap.get("disk_free_mb") is not None:
                health["disk_free_mb"] = cap["disk_free_mb"]
            if cap.get("mem_available_mb") is not None:
                health["mem_available_mb"] = cap["mem_available_mb"]
        return health

    def _available_providers(self, providers=None):
        """``providers`` (work or review capable, default everything this
        runner advertises, review-only providers included) minus any whose auth
        check failed."""
        if providers is None:
            base = list(self.work_providers) + [
                name for name in self.review_providers
                if name not in self.work_providers]
        else:
            base = list(providers)
        if not self.auth_checks:
            return base
        now = self.clock()
        available = []
        for provider in base:
            argv = self.auth_checks.get(provider)
            if not argv:
                available.append(provider)
                continue
            cached = self._auth_cache.get(provider)
            if cached is not None and (now - cached[0]) < self._auth_ttl:
                ok = cached[1]
            else:
                try:
                    result = preflight.check_auth({"auth_check": argv})
                except Exception:
                    result = {"ok": None}
                ok = result.get("ok") if isinstance(result, dict) else True
                self._auth_cache[provider] = (now, ok)
            # Auto-joined providers must positively pass auth_check (actually
            # signed in); explicitly configured --providers keep the soft
            # unknown-timeout tolerance so a slow probe doesn't drop the main
            # provider.
            if provider in self._explicit_providers:
                if ok is not False:
                    available.append(provider)
            elif ok is True:
                available.append(provider)
        return available

    def lease(self):
        """Returns (None, None) when there is no work (204), (lease, None)
        on success, or (None, reason) on any error (3xx, bad status, bad
        JSON, unreachable)."""
        self.reload_projects()
        if self._pending_deletions_hint:
            if self._sync_project_deletions():
                self._last_deletions_sync = self.clock()
        if self.allowed_remotes is not None:
            self.sync_projects()
        else:
            now_sync = self.clock()
            if (self._last_deletions_sync is None
                    or (now_sync - self._last_deletions_sync) >= SYNC_INTERVAL):
                if self._sync_project_deletions():
                    self._last_deletions_sync = now_sync

        active_providers = self._available_providers(self.work_providers)
        review_providers = self._available_providers(self.review_providers)
        if not active_providers and not review_providers:
            self.post("/v1/runners/health", self._health_payload(False, reason="auth failed"))
            return None, None

        now = self.clock()
        was_legacy = self._legacy_lease_until is not None
        probe_full = (not was_legacy) or (now >= self._legacy_lease_until)
        level = 2 if probe_full else self._legacy_lease_level

        lease_projects = self._lease_projects() if level >= 1 else None
        if lease_projects is not None and self.roles is not None:
            allowed_roles = set(self.roles)
            lease_projects = {
                name: [r for r in proj_roles if r in allowed_roles]
                for name, proj_roles in lease_projects.items()
            }
        payload = {"providers": active_providers}
        if level >= 1:
            payload["projects"] = lease_projects
        if level >= 2:
            if review_providers != active_providers:
                # Reviewing can use a provider this machine cannot write with
                # (claude); the queue places reviews from this second list. It
                # is only sent when it differs, so an older queue sees the
                # payload it has always seen.
                payload["review_providers"] = review_providers
            if self.arch is not None:
                payload["arch"] = self.arch
            if self.tags:
                payload["tags"] = list(self.tags)
            if self.opt_in_tags:
                payload["opt_in_tags"] = list(self.opt_in_tags)
            if self.roles is not None:
                payload["roles"] = list(self.roles)
            payload["health"] = self._lease_health()

        status, body = self.post("/v1/lease", payload)
        if self._pending_deletions_hint:
            self._sync_project_deletions()
        if level >= 2 and status == 400 and _is_unknown_keys_error(body):
            if self.opt_in_tags:
                return None, "queue server rejected lease metadata; refusing to lease without opt_in_tags"
            status, body = self.post(
                "/v1/lease",
                {"providers": active_providers, "projects": lease_projects},
            )
            if status == 204 or (status == 200 and isinstance(body, dict)):
                self._legacy_lease_until = self.clock() + LEGACY_LEASE_DURATION
                self._legacy_lease_level = 1
                if not was_legacy:
                    sys.stderr.write(
                        "runner: queue server rejected metadata keys; "
                        "falling back without metadata for %ds\n"
                        % int(LEGACY_LEASE_DURATION))
                if status == 204:
                    return None, None
                return body, None
            if not (status == 400 and _is_unknown_keys_error(body)):
                return None, "lease request failed (status %s)" % status
            level = 1

        if level == 1 and status == 400 and _is_unknown_keys_error(body):
            if self.opt_in_tags:
                return None, "queue server rejected lease metadata; refusing to lease without opt_in_tags"
            status, body = self.post("/v1/lease", {"providers": active_providers})
            if status == 204 or (status == 200 and isinstance(body, dict)):
                self._legacy_lease_until = self.clock() + LEGACY_LEASE_DURATION
                self._legacy_lease_level = 0
                if not was_legacy:
                    sys.stderr.write(
                        "runner: queue server rejected projects key; "
                        "falling back without projects for %ds\n"
                        % int(LEGACY_LEASE_DURATION))
                if status == 204:
                    return None, None
                return body, None
            return None, "lease request failed (status %s)" % status

        if status == 204:
            if probe_full and was_legacy:
                self._legacy_lease_until = None
                self._legacy_lease_level = 2
                sys.stderr.write(
                    "runner: queue server accepted lease metadata; "
                    "resuming full lease payload\n")
            return None, None
        if status == 200 and isinstance(body, dict):
            if probe_full and was_legacy:
                self._legacy_lease_until = None
                self._legacy_lease_level = 2
                sys.stderr.write(
                    "runner: queue server accepted lease metadata; "
                    "resuming full lease payload\n")
            return body, None
        return None, "lease request failed (status %s)" % status

    def _post_report(self, path, payload):
        """(status, parsed body) of one report, retried on transient failures:
        status is None when the queue could not be reached at all. 3 total
        attempts with 2s then 4s backoff; never a retry after 200 or a 4xx."""
        delays = (2, 4)
        status, body = None, None
        for attempt in range(len(delays) + 1):
            status, body = self.post(path, payload)
            if status == 200:
                return status, body
            retryable = status is None or (isinstance(status, int) and 500 <= status < 600)
            if not retryable or attempt >= len(delays):
                return status, body
            self.sleep(delays[attempt])
        return status, body

    def report(self, path, payload):
        """True when the queue answered a report with 200.
        Retries transient network errors (status is None) and 5xx up to 3 total
        attempts with 2s then 4s backoff. Never retries 200 or 4xx (e.g. 409).
        A finished attempt's result or verdict goes through
        _deliver_attempt_report instead: a refusal of one of those is never
        dropped in silence."""
        return self._post_report(path, payload)[0] == 200

    def release_attempt(self, attempt_id):
        """Cleanly release an attempt back to the queue."""
        return self.report("/v1/attempts/%s/release" % attempt_id, {})

    def report_offline(self):
        """Notify the queue that this runner is offline."""
        return self.report(
            "/v1/runners/health",
            self._health_payload(False, state="offline"),
        )

    # -- finished results that must outlive a queue outage --------------------

    def _pending_results_dir(self):
        return os.path.join(self.home, PENDING_RESULTS_DIR)

    def _kept_results_dir(self):
        return os.path.join(self.home, KEPT_RESULTS_DIR)

    def _write_result(self, folder, path, payload, tries, next_retry_at=0.0):
        """Write one finished attempt's endpoint and payload into ``folder``.

        ``next_retry_at`` is the wall-clock time before which a spooled result
        must not be tried again (0.0 for "the next tick"). The file is named
        after the attempt and appears through a temp file and os.replace, so no
        reader ever sees half of it. Returns its path, or None when it could not
        be written (the caller says so on stderr: a result that cannot be kept
        anywhere is the one thing nobody else can reproduce)."""
        match = _ATTEMPT_REPORT_RE.fullmatch(path)
        if match is None:
            return None
        attempt_id = match.group(1)
        target = os.path.join(folder, attempt_id + ".json")
        tmp = os.path.join(folder, ".%s.%d.tmp" % (attempt_id, os.getpid()))
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            os.chmod(folder, 0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = None
                    json.dump({"path": path, "payload": payload,
                               "delivery_tries": int(tries),
                               "next_retry_at": float(next_retry_at)}, handle)
            finally:
                if fd is not None:
                    os.close(fd)
            os.replace(tmp, target)
        except (OSError, TypeError, ValueError) as error:
            sys.stderr.write("runner: cannot spool the result for %s: %s\n"
                             % (attempt_id, error))
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return None
        return target

    def _spool_result(self, path, payload, tries=0, next_retry_at=0.0):
        """Keep one finished result in <home>/pending_results for another tick.

        ``next_retry_at`` in the past (0.0, the default) means the next tick may
        try it; a time in the future holds it back until then."""
        return self._write_result(self._pending_results_dir(), path, payload,
                                  tries, next_retry_at)

    def _keep_spooled_result(self, name, why):
        """Move a spooled result out of pending_results into kept_results.

        A result the queue will not take may never be deleted: the worktree
        it came from is already gone, so this file is the only copy of that
        work left. Moving it keeps it findable and takes it out of the spool,
        where it would otherwise be retried for ever."""
        source = os.path.join(self._pending_results_dir(), name)
        folder = self._kept_results_dir()
        target = os.path.join(folder, name)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            os.chmod(folder, 0o700)
            os.replace(source, target)
            os.chmod(target, 0o600)
        except OSError as error:
            sys.stderr.write("runner: %s; cannot keep %s: %s\n"
                             % (why, source, error))
            return None
        sys.stderr.write("runner: %s; kept at %s\n" % (why, target))
        return target

    def _keep_result(self, path, payload, why):
        """Keep a result the queue refused in <home>/kept_results."""
        kept = self._write_result(self._kept_results_dir(), path, payload, 0)
        sys.stderr.write("runner: %s; result %s\n"
                         % (why,
                            "kept at %s" % kept if kept
                            else "could not be kept and is lost"))
        return kept

    def _keep_oversized_payload(self, path, payload, size):
        """Save an oversized checkpoint/limit payload to a distinct file
        ``<home>/kept_results/<attempt_id>.oversized.json`` so a later 409
        flush of the compact spooled body (which moves to ``<attempt_id>.json``)
        can never overwrite the full work."""
        match = _ATTEMPT_REPORT_RE.fullmatch(path)
        if match is None:
            return None
        attempt_id = match.group(1)
        folder = self._kept_results_dir()
        target = os.path.join(folder, attempt_id + ".oversized.json")
        tmp = os.path.join(folder, ".%s.oversized.%d.tmp" % (attempt_id, os.getpid()))
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            os.chmod(folder, 0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = None
                    json.dump({"path": path, "payload": payload, "size": int(size)}, handle)
            finally:
                if fd is not None:
                    os.close(fd)
            os.replace(tmp, target)
        except (OSError, TypeError, ValueError) as error:
            sys.stderr.write("runner: cannot save oversized payload for %s: %s\n"
                             % (attempt_id, error))
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return None
        return target

    @staticmethod
    def _oversized_checkpoint_body(payload, size, kept_path):
        """Stripped checkpoint/limit payload after saving the full oversized
        payload to ``kept_path``: omits patch_b64/digest/tree_id and notes the
        size and saved path in ``report``."""
        stripped = {
            k: v for k, v in payload.items()
            if k not in ("patch_b64", "digest", "tree_id")
        }
        note = ("checkpoint patch too large to upload (%d bytes exceeded queue limit); "
                "full payload saved at %s" % (size, kept_path))
        existing = str(stripped.get("report") or "").strip()
        if existing:
            combined = existing + "\n" + note
            if len(combined) > REPORT_MAX_CHARS:
                keep = max(0, REPORT_MAX_CHARS - len(note) - 1)
                combined = (existing[-keep:] + "\n" + note) if keep > 0 else note[:REPORT_MAX_CHARS]
            stripped["report"] = combined
        else:
            stripped["report"] = note[:REPORT_MAX_CHARS]
        return stripped

    def _arm_delivery_persisted(self, attempt_id):
        store = getattr(self, "_delivery_persisted", None)
        if store is None:
            return
        lock = getattr(self, "_created_lock", None)
        if lock is not None:
            with lock:
                store[attempt_id] = _MISSING
        else:
            store[attempt_id] = _MISSING

    def _record_delivery_persisted(self, path, persisted):
        store = getattr(self, "_delivery_persisted", None)
        if store is None:
            return
        match = _ATTEMPT_REPORT_RE.fullmatch(path)
        if match is None:
            return
        attempt_id = match.group(1)
        lock = getattr(self, "_created_lock", None)
        if lock is not None:
            with lock:
                if attempt_id in store:
                    store[attempt_id] = bool(persisted)
        else:
            if attempt_id in store:
                store[attempt_id] = bool(persisted)

    def _clear_delivery_persisted(self, attempt_id):
        store = getattr(self, "_delivery_persisted", None)
        if store is None:
            return
        lock = getattr(self, "_created_lock", None)
        if lock is not None:
            with lock:
                store.pop(attempt_id, None)
        else:
            store.pop(attempt_id, None)

    def _consume_delivery_persisted(self, attempt_id, default=False):
        store = getattr(self, "_delivery_persisted", None)
        if store is None:
            return bool(default)
        lock = getattr(self, "_created_lock", None)
        if lock is not None:
            with lock:
                val = store.pop(attempt_id, _MISSING)
        else:
            val = store.pop(attempt_id, _MISSING)
        return bool(default) if val is _MISSING else bool(val)

    def _drop_spooled_result(self, name):
        try:
            os.unlink(os.path.join(self._pending_results_dir(), name))
        except OSError:
            pass

    @staticmethod
    def _oversized_result_body(payload, size):
        """The compact worker result that reports a 413 in place of the patch.

        complete_work reads `refused` and ignores `report` for a code task,
        so the size limit goes in `refused`: that is the text the task's
        last_feedback carries. The empty patch keeps the result valid (no
        tree, no digest to verify)."""
        cancelled = payload.get("cancel_confirmed")
        return {
            "exit_code": 1,
            "patch_b64": "",
            "digest": hashlib.sha256(b"").hexdigest(),
            "tree_id": "",
            "refused": "patch too large to upload (%d bytes exceeded queue limit)"
                       % size,
            "cancel_confirmed": cancelled if isinstance(cancelled, bool) else False,
            "dropped_files": [],
        }

    def _deliver_attempt_report(self, path, payload, spool_on_failure=True):
        """Deliver a finished attempt's result, review verdict, checkpoint, or limit.

        The queue answering 2xx is the only success. A queue that cannot be
        reached, or answers 5xx, is an outage: the exact endpoint and payload
        are spooled under <home>/pending_results and delivered on a later
        poll tick, because the worktree is about to be removed. A 4xx is a
        refusal (another runner took the task over, the attempt is unknown):
        it is logged with its status and the queue's error detail, and the
        finished work is kept under <home>/kept_results -- never dropped, it
        is the only copy left. A 413 on a worker result is answered with the
        compact oversized-patch report, never with silence: the size limit is
        the failure the task has to record. An oversized /checkpoint or /limit
        saves the full payload FIRST to kept_results/<id>.oversized.json and
        only then posts the stripped checkpoint body; if saving fails, nothing
        is posted and the delivery is marked unpersisted so the worktree stays.

        Returns the last HTTP status (None when the queue was unreachable)."""
        is_checkpoint_like = path.endswith(("/checkpoint", "/limit"))
        oversized_saved = False
        size = _body_size(payload)
        if size > RESULT_BODY_LIMIT:
            if path.endswith("/result"):
                sys.stderr.write(
                    "runner: %s is %d bytes, over the queue's %d-byte body limit; "
                    "reporting the size limit instead of the patch\n"
                    % (path, size, RESULT_BODY_LIMIT))
                payload = self._oversized_result_body(payload, size)
            elif is_checkpoint_like:
                kept = self._keep_oversized_payload(path, payload, size)
                if kept is None:
                    self._record_delivery_persisted(path, False)
                    return 413
                oversized_saved = True
                sys.stderr.write(
                    "runner: %s is %d bytes, over the queue's %d-byte body limit; "
                    "full payload saved at %s, posting stripped checkpoint\n"
                    % (path, size, RESULT_BODY_LIMIT, kept))
                payload = self._oversized_checkpoint_body(payload, size, kept)
            else:
                sys.stderr.write(
                    "runner: %s is %d bytes, over the queue's %d-byte body "
                    "limit; dropped, it can never be delivered\n"
                    % (path, size, RESULT_BODY_LIMIT))
                self._record_delivery_persisted(path, False)
                return 413
        status, body = self._post_report(path, payload)
        if status == 413:
            if path.endswith("/result"):
                size = _body_size(payload)
                sys.stderr.write(
                    "runner: %s rejected this result as too large (HTTP 413: %s); "
                    "reporting the size limit instead of the patch\n"
                    % (path, _error_detail(body)))
                payload = self._oversized_result_body(payload, size)
                status, body = self._post_report(path, payload)
            elif is_checkpoint_like and not oversized_saved:
                size = _body_size(payload)
                kept = self._keep_oversized_payload(path, payload, size)
                if kept is None:
                    self._record_delivery_persisted(path, False)
                    return 413
                oversized_saved = True
                sys.stderr.write(
                    "runner: %s rejected this checkpoint as too large (HTTP 413: %s); "
                    "full payload saved at %s, posting stripped checkpoint\n"
                    % (path, _error_detail(body), kept))
                payload = self._oversized_checkpoint_body(payload, size, kept)
                status, body = self._post_report(path, payload)
        if status == 200:
            self._record_delivery_persisted(path, True)
            return status
        if status is None or (isinstance(status, int) and 500 <= status < 600):
            why = "unreachable" if status is None else "status %d" % status
            if spool_on_failure:
                kept = self._spool_result(path, payload)
                sys.stderr.write(
                    "runner: %s failed (%s); result %s\n"
                    % (path, why,
                       "spooled to %s" % kept if kept
                       else "could not be spooled and is lost"))
                self._record_delivery_persisted(path, bool(kept) or oversized_saved)
            else:
                sys.stderr.write("runner: %s still cannot be delivered (%s); "
                                 "kept for the next tick\n" % (path, why))
                self._record_delivery_persisted(path, oversized_saved)
            return status
        why = "%s was rejected%s (HTTP %s: %s)" % (
            path, " for good" if status in _PERMANENT_REJECTS else "",
            status, _error_detail(body))
        if spool_on_failure:
            # The worktree is already gone, so this result is the only copy
            # of the work: keep it for a human instead of dropping it.
            kept = self._keep_result(path, payload, why)
            self._record_delivery_persisted(path, bool(kept) or oversized_saved)
        else:
            sys.stderr.write("runner: %s; it leaves the spool\n" % why)
            self._record_delivery_persisted(path, oversized_saved)
        return status

    def _flush_pending_results(self):
        """Deliver the finished results a queue outage left behind, oldest
        first. Called at the top of every poll tick, before new work is
        leased: a result the queue never took is the one thing this runner
        holds and nobody else can reproduce.

        One result that cannot go out never holds up the rest: a file the
        queue still will not take is kept for the next tick, and the loop
        carries on with the newer ones. A spooled body over the queue's limit
        is compacted (worker result) or dropped with its reason (anything
        else) on the way out, so nothing undeliverable stays in the folder.

        Each tick that still finds the queue away counts one try in the file.
        Up to PENDING_RESULT_MAX_TRIES the retry is on the very next tick; past
        that the file carries a ``next_retry_at`` and is only tried again every
        PENDING_RESULT_SLOW_INTERVAL seconds, so a queue that comes back after
        a long outage still receives the work. A result the queue refuses for
        good (a 4xx) is moved to kept_results instead: it will never go out,
        and it must not sit in the spool blocking the newer ones."""
        folder = self._pending_results_dir()
        try:
            names = [name for name in os.listdir(folder) if name.endswith(".json")]
            names.sort(key=lambda name: (os.stat(os.path.join(folder, name)).st_mtime,
                                         name))
        except OSError:
            return
        for name in names:
            try:
                with open(os.path.join(folder, name), "r", encoding="utf-8") as handle:
                    doc = json.load(handle)
            except (OSError, UnicodeDecodeError, ValueError) as error:
                sys.stderr.write("runner: unreadable pending result %s dropped: %s\n"
                                 % (name, error))
                self._drop_spooled_result(name)
                continue
            path = doc.get("path") if isinstance(doc, dict) else None
            payload = doc.get("payload") if isinstance(doc, dict) else None
            if not isinstance(path, str) or not isinstance(payload, dict):
                sys.stderr.write("runner: malformed pending result %s dropped\n" % name)
                self._drop_spooled_result(name)
                continue
            tries = doc.get("delivery_tries", 0)
            if not isinstance(tries, int) or isinstance(tries, bool) or tries < 0:
                tries = 0
            next_retry_at = doc.get("next_retry_at", 0.0)
            if (isinstance(next_retry_at, bool)
                    or not isinstance(next_retry_at, (int, float))
                    or next_retry_at < 0):
                next_retry_at = 0.0
            now = time.time()
            if next_retry_at > now:
                # A slow retry that is not due yet: leave the file exactly as
                # it is and go on with the newer results behind it.
                continue
            if path.endswith("/checkpoint") and "bench_until" in payload:
                bu = payload.get("bench_until")
                if (bu is None or isinstance(bu, bool)
                        or not isinstance(bu, (int, float))
                        or bu <= now):
                    payload = {k: v for k, v in payload.items()
                               if k != "bench_until"}
            elif path.endswith("/limit"):
                until_val = payload.get("until")
                expired = (
                    until_val is None or isinstance(until_val, bool)
                    or not isinstance(until_val, (int, float))
                    or until_val <= now
                )
                has_checkpoint = bool(
                    payload.get("patch_b64")
                    or str(payload.get("report") or "").strip()
                    or str(payload.get("reason") or "").strip()
                    or payload.get("exit_code") is not None
                    or payload.get("dropped_files") is not None
                )
                if expired and has_checkpoint:
                    path = path[:-len("/limit")] + "/checkpoint"
                    payload = {
                        k: v for k, v in payload.items()
                        if k not in ("until", "bench_until")
                    }
            status = self._deliver_attempt_report(path, payload, spool_on_failure=False)
            if status == 200:
                sys.stderr.write("runner: delivered the pending result %s to %s\n"
                                 % (name, path))
                self._drop_spooled_result(name)
            elif status is None or (isinstance(status, int) and 500 <= status < 600):
                # Still an outage: count this try and keep the result, never in
                # front of the newer ones behind it.
                tries += 1
                why = "unreachable" if status is None else "status %d" % status
                if tries < PENDING_RESULT_MAX_TRIES:
                    self._spool_result(path, payload, tries, 0.0)
                else:
                    retry_at = time.time() + PENDING_RESULT_SLOW_INTERVAL
                    kept = self._spool_result(path, payload, tries, retry_at)
                    sys.stderr.write(
                        "runner: %s still cannot be delivered after %d tries "
                        "(%s); it stays in the spool and delivery continues "
                        "slowly, every %gs%s\n"
                        % (path, tries, why, PENDING_RESULT_SLOW_INTERVAL,
                           "" if kept else ", but it could not be re-spooled "
                           "and is lost"))
            else:
                # The queue refused it and will not change its mind: the work
                # is kept rather than deleted, and never blocks the rest.
                self._keep_spooled_result(
                    name, "%s was refused (HTTP %s)" % (path, status))

    # -- lease validation ---------------------------------------------------

    def _valid_lease(self, lease):
        if not isinstance(lease, dict):
            return False
        kind = lease.get("kind", _MISSING)
        if kind == "worker":
            id_re = _WORKER_ID
        elif kind == "review":
            id_re = _REVIEW_ID
        else:
            return False
        attempt_id = lease.get("attempt_id", _MISSING)
        if not (isinstance(attempt_id, str) and id_re.fullmatch(attempt_id)):
            return False
        task_id = lease.get("task_id", _MISSING)
        if not (isinstance(task_id, str) and _TASK_ID.fullmatch(task_id)):
            return False
        project = lease.get("project", _MISSING)
        if not (isinstance(project, str) and _PROJECT.fullmatch(project)
                and project not in (".", "..")):
            return False
        base_sha = lease.get("base_sha", _MISSING)
        if not (isinstance(base_sha, str) and _SHA.fullmatch(base_sha)):
            return False
        work_limit = lease.get("work_limit", _MISSING)
        if not (isinstance(work_limit, int) and not isinstance(work_limit, bool)
                and 1 <= work_limit <= 86400):
            return False
        provider = lease.get("provider", _MISSING)
        # The provider must be one this runner can really serve for this kind
        # of lease: a review needs a review adapter (claude is a critic only)
        # and work needs a worker adapter, whatever --providers named.
        capable = self.review_providers if kind == "review" else self.work_providers
        if not (isinstance(provider, str) and provider in capable):
            return False
        for key in ("task", "paths", "acceptance"):
            if not isinstance(lease.get(key, _MISSING), str):
                return False
        feedback = lease.get("last_feedback", _MISSING)
        if feedback is not _MISSING and not (feedback is None or isinstance(feedback, str)):
            return False
        if kind == "review":
            # A review lease must also name the exact artifact it reviews: a
            # base64 patch whose sha256 is "digest", and the tree it claims.
            patch_b64 = lease.get("patch_b64", _MISSING)
            digest = lease.get("digest", _MISSING)
            tree_id = lease.get("tree_id", _MISSING)
            if not (isinstance(patch_b64, str) and isinstance(digest, str)
                    and isinstance(tree_id, str)):
                return False
            if not _SHA.fullmatch(tree_id) or not _SHA256_HEX.fullmatch(digest):
                return False
            try:
                patch = base64.b64decode(patch_b64, validate=True)
            except (binascii.Error, ValueError):
                return False
            if base64.b64encode(patch).decode("ascii") != patch_b64:
                return False
            if hashlib.sha256(patch).hexdigest() != digest:
                return False
        return True

    # -- helpers ------------------------------------------------------------

    def _git(self, repo, *args, text=True):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=text, env=env)

    def _heartbeat_loop(self, proc, attempt_id, state):
        # Heartbeat until the adapter has exited (or stop is set). A 409 means
        # the attempt is no longer ours: kill the group, report nothing.
        # {"cancel": true} means kill the group but still report the outcome.
        # The loop also starts before the adapter exists (``proc`` is None
        # while the fetch and the worktree preparation run): the process to
        # kill is then taken from the lease state, which attach() fills in.
        while not state.stop.wait(self.heartbeat):
            live = state.proc if proc is None else proc
            if live is not None and live.poll() is not None:
                return
            status, body = self.post("/v1/attempts/%s/heartbeat" % attempt_id, {})
            if status == 409:
                state.stale = True
                state.kill(live)
            elif status == 200 and isinstance(body, dict) and body.get("cancel") is True:
                state.cancel = True
                state.kill(live)

    @staticmethod
    def _pipe_reader(stream, chunks, stop):
        """Drain one output pipe into chunks from a daemon thread, so adapter
        output can never fill the pipe buffer and block the adapter."""
        def run():
            try:
                fd = stream.fileno()
                while not stop.is_set():
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    chunks.append(data)
            except (OSError, ValueError):
                pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def _sleep(self, seconds):
        self._shutdown_event.wait(seconds)

    @contextmanager
    def _shutdown_signal_handlers(self):
        """Install lock-free SIGTERM/SIGINT handlers on the main thread that
        only set ``self._shutdown_event``, restoring previous handlers on exit.
        Existing non-default handlers (such as a subclass's own stop handler or
        ``SIG_IGN``) are preserved so callers like ``GpuRunner`` keep their
        signal and stop path."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = {}

        def _on_signal(_signum, _frame):
            self._shutdown_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            old = signal.getsignal(sig)
            if old in (signal.SIG_DFL, signal.default_int_handler):
                previous[sig] = old
                signal.signal(sig, _on_signal)
        try:
            yield
        finally:
            for sig, old in previous.items():
                try:
                    signal.signal(sig, old)
                except (OSError, ValueError):
                    pass

    def _new_lease_state(self):
        try:
            return _LeaseState(shutdown_event=self._shutdown_event)
        except TypeError:
            state = _LeaseState()
            state.shutdown_event = self._shutdown_event
            return state

    def _ensure_pgrp_gone_on_shutdown(self, proc):
        """Wait up to ``self._shutdown_grace`` for the adapter's process group
        to exit, then SIGKILL the pgrp directly and wait until it is gone."""
        grace = max(0.0, float(getattr(self, "_shutdown_grace", 3.0)))
        grace_end = time.monotonic() + grace
        gone = False
        while True:
            if proc.poll() is not None:
                rem = max(0.0, grace_end - time.monotonic())
                gone = self._group_gone(proc, timeout=rem)
                break
            rem = grace_end - time.monotonic()
            if rem <= 0:
                proc.poll()
                gone = self._group_gone(proc, timeout=0.0)
                break
            try:
                proc.wait(timeout=min(0.05, rem))
            except subprocess.TimeoutExpired:
                pass
        if not gone:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            self._group_gone(proc, timeout=5.0)

    def _run_adapter(self, proc, work_limit, state):
        """Wait for the adapter and collect its output. Returns
        (out, err, exit_code); the exit code is 124 on a timeout. After the
        process group is killed, at most PIPE_GRACE seconds are spent waiting
        for the output pipes; the reader threads are then stopped and joined
        (bounded wait) BEFORE the pipes are closed, so a reader can never read
        from a closed file descriptor that the OS may already have reused, and
        a grandchild that escaped the group and still holds stdout/stderr
        cannot hang us."""
        out_chunks, err_chunks = [], []
        drain_stop = threading.Event()
        readers = [self._pipe_reader(stream, chunks, drain_stop)
                   for stream, chunks in ((proc.stdout, out_chunks),
                                          (proc.stderr, err_chunks))
                   if stream is not None]
        deadline = time.monotonic() + work_limit
        code = None
        shutdown_handled = False
        while code is None:
            try:
                code = proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if (state.shutdown_event is not None
                        and state.shutdown_event.is_set()
                        and not state.cancel
                        and not state.stale):
                    state.shutdown = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                    self._ensure_pgrp_gone_on_shutdown(proc)
                    code = proc.poll() if proc.poll() is not None else 143
                    shutdown_handled = True
                    break
                if time.monotonic() >= deadline:
                    state.timed_out = True
                    state.kill(proc)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    code = 124
        if (not shutdown_handled
                and not state.cancel
                and not state.stale
                and (state.shutdown
                     or (state.shutdown_event is not None
                         and state.shutdown_event.is_set()
                         and code != 0))):
            state.shutdown = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            self._ensure_pgrp_gone_on_shutdown(proc)
        # The adapter has been waited for: it is reaped, so let the lease state
        # go of it before anything else (the result upload, the worktree
        # cleanup) runs. A late 409 or cancel can then never signal that pid.
        state.detach()
        if state.killed.is_set() and state.kill_at is not None:
            remaining = PIPE_GRACE - (time.monotonic() - state.kill_at)
        else:
            remaining = PIPE_GRACE
        end = time.monotonic() + max(0.0, remaining)
        for reader in readers:
            reader.join(timeout=max(0.0, end - time.monotonic()))
        # Stop the readers and wait for them to leave their read loops before
        # the pipes are closed.
        drain_stop.set()
        for reader in readers:
            reader.join(timeout=5.0)
        out, err = b"".join(out_chunks), b"".join(err_chunks)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        return out, err, code

    @contextmanager
    def _repo_lock(self, repo):
        real_repo = os.path.realpath(str(repo))
        with self._repo_locks_guard:
            lock = self._repo_locks.get(real_repo)
            if lock is None:
                lock = threading.Lock()
                self._repo_locks[real_repo] = lock
        lock.acquire()
        fd = None
        locked = False
        try:
            locks_dir = os.path.join(self.home, "locks")
            os.makedirs(locks_dir, exist_ok=True)
            digest = hashlib.sha256(os.fsencode(real_repo)).hexdigest()[:16]
            lock_path = os.path.join(locks_dir, "%s.lock" % digest)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
            yield
        finally:
            if locked and fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            lock.release()

    @contextmanager
    def _attempt_lock(self, attempt_id):
        """Acquire a non-blocking exclusive OS flock for ``attempt_id``.

        Yields ``True`` when the lock is acquired and ``False`` when another
        live process (or open fd) holds it. The lock file is not unlinked on
        release to avoid inode races between concurrent openers.
        """
        if not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id):
            raise ValueError("invalid attempt_id: %r" % (attempt_id,))
        locks_dir = os.path.join(self.home, "locks")
        os.makedirs(locks_dir, exist_ok=True)
        lock_path = os.path.join(locks_dir, "attempt_%s.lock" % attempt_id)
        fd = None
        locked = False
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                locked = False
            yield locked
        finally:
            if locked and fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _remove_worktree(self, repo, worktree):
        with self._repo_lock(repo):
            try:
                self._git(repo, "worktree", "remove", "--force", worktree)
                self._git(repo, "worktree", "prune")
            except Exception:
                pass
            shutil.rmtree(worktree, ignore_errors=True)

    def _lease_failed(self, lease, error):
        """An unexpected exception while handling one lease: write one line to
        stderr naming the exception type (never the token), report the
        placement failure when the attempt id is well-formed, remove any
        worktree this runner created for it, and return 1."""
        sys.stderr.write("runner: %s\n" % type(error).__name__)
        attempt_id = lease.get("attempt_id") if isinstance(lease, dict) else None
        if isinstance(attempt_id, str) and _ATTEMPT_ID.fullmatch(attempt_id):
            self.report("/v1/attempts/%s/placement" % attempt_id,
                        {"reason": "runner error: %s" % type(error).__name__})
            with self._created_lock:
                entry = self._created.pop(attempt_id, None)
            if entry is not None:
                self._remove_worktree(entry[0], entry[1])
        return 1

    def _report_placement(self, attempt_id, reason):
        ok = self.report("/v1/attempts/%s/placement" % attempt_id, {"reason": reason})
        return 0 if ok else 1

    def _capacity_short(self):
        """preflight.check_capacity on the runner's --home (created when
        missing). Returns the reasons in preflight's wording joined with
        '; ', or None when there is enough disk and memory to take a lease.
        The memory floor is linear in the slots in flight after this lease
        (self._capacity_slots, 1 for a single-slot runner): FLEET_MIN_MEM_MB
        must be available per in-flight slot, so a --pool N runner cannot
        take N leases that each fit alone and then run out of memory. With
        one slot the comparison is exactly the old one."""
        os.makedirs(self.home, exist_ok=True)
        cap = preflight.check_capacity(self.home)
        slots = max(1, int(getattr(self, "_capacity_slots", 1)))
        reasons = []
        if cap["disk_free_mb"] < cap["min_disk_mb"]:
            reasons.append("low disk space in %s (%d MiB free, need %d MiB)"
                           % (cap["path"], cap["disk_free_mb"], cap["min_disk_mb"]))
        memory = cap["mem_available_mb"]
        need = cap["min_mem_mb"] * slots
        if memory is not None and memory < need:
            reasons.append("low memory (%d MiB available, need %d MiB)"
                           % (memory, need))
        return "; ".join(reasons) or None

    def _bench_limit(self, attempt_id, out_s, err_s):
        """A FAILED adapter run whose output names a real provider limit: bench
        the provider until 60 s after the reset it printed (fleet.parse_reset on
        the provider's own error lines), else for FLEET_COOLDOWN seconds."""
        now = time.time()
        reset = _parse_reset(_reset_text(out_s, err_s), now)
        until = reset + 60 if reset is not None else now + _env_int("FLEET_COOLDOWN", 3600)
        ok = self.report("/v1/attempts/%s/limit" % attempt_id, {"until": until})
        return 0 if ok else 1

    def _bench_mismatch(self, attempt_id, provider, out_s, err_s):
        """Exit 86: the run used the wrong model. Its output is discarded; bench
        the provider for FLEET_MISMATCH_BENCH seconds and print the adapter's
        MODEL MISMATCH line (stderr first, redacted)."""
        until = time.time() + _env_int("FLEET_MISMATCH_BENCH", 21600)
        ok = self.report("/v1/attempts/%s/limit" % attempt_id, {"until": until})
        line = _mismatch_line(out_s, err_s) or "MODEL MISMATCH"
        sys.stderr.write("runner: %s wrong model, benched until %s: %s\n"
                         % (provider, time.strftime("%H:%M", time.localtime(until)), line))
        return 0 if ok else 1

    # -- one lease ------------------------------------------------------------

    def handle(self, lease):
        """Handle one lease. Returns the exit code for --once mode."""
        kind = lease.get("kind") if isinstance(lease, dict) else None
        if not self._valid_lease(lease):
            # Run nothing, create nothing outside --home. Report the invalid
            # lease only when the attempt id matches the pattern for its kind.
            attempt_id = lease.get("attempt_id") if isinstance(lease, dict) else None
            pattern = (_WORKER_ID if kind == "worker"
                       else _REVIEW_ID if kind == "review" else None)
            if (pattern is not None and isinstance(attempt_id, str)
                    and pattern.fullmatch(attempt_id)):
                self.report("/v1/attempts/%s/placement" % attempt_id,
                            {"reason": "invalid lease"})
            return 1

        attempt_id = lease["attempt_id"]
        project = lease["project"]
        with self._created_lock:
            self._active_projects[attempt_id] = project
        # The lease is ours from here on: heartbeat from before the git fetch
        # and the worktree preparation, not only from the adapter. A lease that
        # expires during setup is handed to another runner, which then runs the
        # same task a second time (issue #27), and a cancel that arrives during
        # setup is seen before the adapter is launched.
        state = self._new_lease_state()
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(None, attempt_id, state), daemon=True)
        heartbeat.start()
        try:
            return self._handle_active_lease(lease, kind, attempt_id, project, state)
        finally:
            state.stop.set()
            heartbeat.join(timeout=5)
            with self._created_lock:
                self._active_projects.pop(attempt_id, None)

    def _handle_active_lease(self, lease, kind, attempt_id, project, state):
        base_sha = lease["base_sha"]

        # Placement checks, before any worktree exists.
        proj = self.projects.get(project)
        if proj is None:
            return self._report_placement(attempt_id, "unknown project")
        required_role = "work" if kind == "worker" else "review"
        if required_role not in proj["roles"]:
            return self._report_placement(attempt_id, "role not served")
        if self.roles is not None and required_role not in self.roles:
            return self._report_placement(attempt_id, "role not served")
        repo = proj["path"]
        try:
            guardrails.assert_allowed(repo)
        except PermissionError:
            return self._report_placement(attempt_id, "excluded")
        with self._repo_lock(repo):
            def has_base():
                return (self._git(repo, "cat-file", "-e",
                                  "%s^{commit}" % base_sha).returncode == 0
                        # an earlier pack may have left half of it
                        and (lease.get("commits_b64") is None
                             or queue_commits.complete(repo, base_sha)))

            base_ok = has_base() or (self._maybe_fetch_origin(repo) and has_base())
            why = ""
            if not base_ok and lease.get("commits_b64") is not None:
                # The base is on no remote: the submitter sent its commits.
                try:
                    queue_commits.unpack(repo, base_sha, lease["commits_b64"])
                    base_ok = True
                except queue_commits.PackError as error:
                    why = ": %s" % error
        if not base_ok:
            return self._report_placement(attempt_id, "base commit missing" + why)

        worktree = os.path.join(self.home, "work", attempt_id)
        try:
            guardrails.assert_allowed(worktree)
        except PermissionError:
            return self._report_placement(attempt_id, "excluded")

        if kind == "worker" and self.adapters.get(lease["provider"]) is None:
            return self._report_placement(attempt_id, "no worker adapter")
        if kind == "review" and self.reviews.get(lease["provider"]) is None:
            return self._report_placement(attempt_id, "no review adapter")

        attempt_dir = os.path.join(self.home, "attempts", attempt_id)
        os.makedirs(attempt_dir, exist_ok=True)
        try:
            with open(os.path.join(attempt_dir, "meta.json"), "w", encoding="utf-8") as mf:
                json.dump({
                    "project": project,
                    "task_id": lease.get("task_id"),
                    "attempt_id": attempt_id,
                    "kind": kind,
                }, mf)
        except OSError:
            pass

        with self._attempt_lock(attempt_id) as locked:
            if not locked:
                sys.stderr.write(
                    "runner: attempt %s is already locked by another process\n"
                    % attempt_id
                )
                return 1
            if kind == "review":
                return self._handle_review(lease, attempt_id, repo, base_sha,
                                           worktree, attempt_dir, state,
                                           acceptance_prefix=proj["acceptance_prefix"])
            return self._handle_worker(lease, attempt_id, project, repo, base_sha,
                                       worktree, attempt_dir, state)

    def _handle_worker(self, lease, attempt_id, project, repo, base_sha,
                       worktree, attempt_dir, state):
        prompt_path = os.path.join(attempt_dir, "prompt.txt")

        created = False
        can_remove_worktree = False
        try:
            # Only a worktree this runner created in this attempt (the path
            # did not exist before) may ever be removed again.
            mode_str = str(lease.get("mode") or "code")
            with self._repo_lock(repo):
                created = not os.path.lexists(worktree)
                if created:
                    with self._created_lock:
                        self._created[attempt_id] = (repo, worktree)
                    self._write_checkpoint_meta(attempt_dir, {
                        "ready": False,
                        "attempt_id": attempt_id,
                        "task_id": lease["task_id"],
                        "project": project,
                        "repo": repo,
                        "base_sha": base_sha,
                        "mode": mode_str,
                        "paths": lease["paths"],
                        "task": lease["task"],
                        "prior_tree_id": "",
                    })
                proc_git = self._git(repo, "worktree", "add", "--detach", worktree, base_sha)
            if proc_git.returncode != 0:
                rc = self._report_placement(attempt_id, "worktree add failed")
                can_remove_worktree = True
                return rc

            is_report = str(lease.get("mode") or "code") == "report"
            has_rejected_patch = bool(lease.get("patch_b64") or lease.get("patch"))
            is_redo = bool(has_rejected_patch or lease.get("review_feedback"))
            prompt_tmpl = REPORT_WORKER_PROMPT if is_report else WORKER_PROMPT
            prompt = prompt_tmpl % {
                "task": lease["task"], "paths": lease["paths"] or "(repo)",
                "acceptance": lease["acceptance"] or "(none given)"}

            patch_applied = False
            continued = False
            prior_tree_id = ""
            if not is_report:
                if lease.get("checkpoint_patch_b64"):
                    if self._apply_checkpoint(lease, worktree, base_sha, attempt_dir):
                        patch_applied = True
                        prior_tree_id = str(lease.get("checkpoint_tree_id") or "")
                if not patch_applied and is_redo and has_rejected_patch:
                    if self._apply_rejected(lease, worktree, base_sha, attempt_dir):
                        continued = True
                        wt_tree = self._git(worktree, "write-tree")
                        if wt_tree.returncode == 0:
                            prior_tree_id = wt_tree.stdout.strip()

            if is_redo:
                reviewer_feedback = lease.get("review_feedback") or ""
                if not reviewer_feedback:
                    candidate_fb = lease.get("last_feedback") or ""
                    if not candidate_fb.strip().lower().startswith("checkpoint saved"):
                        reviewer_feedback = candidate_fb
                if reviewer_feedback:
                    has_prior = continued or patch_applied
                    prompt += (
                        "\n\nThis is a REVISION. A previous attempt was rejected.\n"
                        + ("Its changes are already applied in this working "
                           "directory (see git diff HEAD).\n" if has_prior else "")
                        + "Reviewer feedback: %s\n"
                          "Fix specifically that problem%s."
                        % (reviewer_feedback, "; keep the rest" if has_prior else "")
                    )

            cp_block = checkpoint_prompt_block(
                lease, applied=patch_applied, base_continued=continued)
            if cp_block:
                prompt += "\n\n" + cp_block

            # The fleet notes of this task's project, read by the queue on
            # worker1 at lease time: every attempt carries them, the first one
            # and every fix round, on whichever AI provider. A provider whose
            # worker parses the prompt file gets none (see
            # NOTES_FREE_PROVIDERS), and a task with no notes is untouched.
            prompt = prompt_with_notes(prompt, lease_notes(lease),
                                       lease.get("provider"))
            with open(prompt_path, "w", encoding="utf-8") as handle:
                handle.write(prompt)

            adapter = self.adapters[lease["provider"]]
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env["ORCH_WORK_LIMIT"] = str(_adapter_work_limit(lease["work_limit"]))
            # The worker role the task was submitted with (provider, model,
            # effort): the adapter runs on that model, or on its own default
            # when the task named none.
            _apply_role_env(env, (lease.get("ai") or {}).get("worker"))
            if state.stale:
                # A 409 heartbeat while the fetch and the setup ran: the attempt
                # is no longer ours, so the adapter is not launched at all and
                # nothing is reported.
                can_remove_worktree = True
                return 0
            if state.cancel:
                # Cancelled while the fetch and the setup ran: the adapter is
                # not launched either, but the outcome is still reported, as
                # for an adapter that was killed. Nothing ran, so the result
                # carries no patch and cancel_confirmed is false: there was no
                # process group to be gone. Reporting now is what records the
                # attempt and the task as cancelled; staying silent would leave
                # the task running until the lease expired, and the expiry
                # would mark the attempt ambiguous instead.
                status = self._deliver_attempt_report(
                    "/v1/attempts/%s/result" % attempt_id,
                    {"exit_code": 0, "patch_b64": "",
                     "digest": hashlib.sha256(b"").hexdigest(), "tree_id": "",
                     "cancel_confirmed": False, "dropped_files": []})
                can_remove_worktree = True
                return 0 if status == 200 else 1
            if self._shutdown_event.is_set():
                status, persisted = self._deliver_empty_checkpoint(
                    attempt_id, reason="runner_shutdown")
                can_remove_worktree = persisted
                return 0 if status == 200 else 1
            if created:
                self._write_checkpoint_meta(attempt_dir, {
                    "ready": True,
                    "attempt_id": attempt_id,
                    "task_id": lease["task_id"],
                    "project": project,
                    "repo": repo,
                    "base_sha": base_sha,
                    "mode": mode_str,
                    "paths": lease["paths"],
                    "task": lease["task"],
                    "prior_tree_id": prior_tree_id,
                })
            with open(os.devnull, "rb") as devnull:
                proc = subprocess.Popen(
                    ["bash", str(adapter), worktree, prompt_path],
                    cwd=worktree, stdin=devnull, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, start_new_session=True)
            state.attach(proc)
            out, err, code = self._run_adapter(proc, lease["work_limit"], state)

            out_s = out.decode("utf-8", "replace")
            err_s = err.decode("utf-8", "replace")
            with open(os.path.join(attempt_dir, "exit.json"), "w",
                      encoding="utf-8") as handle:
                json.dump({"attempt": attempt_id, "exit_code": code,
                           "stdout_tail": redact.redact(out_s[-6000:]),
                           "stderr_tail": redact.redact(err_s[-6000:]),
                           "ended": time.time()}, handle)

            # Cancel FIRST: /checkpoint forces cancel_confirmed=0, so go
            # straight to /result with cancel_confirmed whenever cancelled.
            if state.cancel:
                cancel_confirmed = self._group_gone(proc)
                self._arm_delivery_persisted(attempt_id)
                rc = self._report_result(
                    lease, attempt_id, worktree, base_sha, code,
                    cancel_confirmed=cancel_confirmed,
                    report="" if is_report else None,
                    prior_tree_id=prior_tree_id,
                )
                if self._consume_delivery_persisted(attempt_id, default=(rc == 0)):
                    can_remove_worktree = True
                return rc

            if state.stale:
                # A 409 heartbeat: capture partial work before worktree removal
                # and post to /checkpoint (uncontested resumes, contested -> kept_results).
                rc, persisted = self._deliver_checkpoint(
                    lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                    reason="lease_expired", exit_code=code,
                    prior_tree_id=prior_tree_id, proc=proc,
                )
                if persisted:
                    can_remove_worktree = True
                return rc

            if not state.cancel and (state.shutdown or (self._shutdown_event.is_set() and code != 0)):
                self._ensure_pgrp_gone_on_shutdown(proc)
                rc, persisted = self._deliver_checkpoint(
                    lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                    reason="runner_shutdown", exit_code=code,
                    prior_tree_id=prior_tree_id, proc=proc,
                )
                can_remove_worktree = persisted
                return rc

            if code == 127:
                # The adapter command itself was not found on this runner: a
                # placement failure, never a result or a verdict.
                rc = self._report_placement(
                    attempt_id, "adapter exited 127 (command not found)")
                if rc == 0:
                    can_remove_worktree = True
                return rc

            if code == 86:
                # The run used the wrong model: its output is discarded (no
                # patch is captured or posted) and the provider is benched.
                rc = self._bench_mismatch(attempt_id, lease["provider"], out_s, err_s)
                if rc == 0:
                    can_remove_worktree = True
                return rc

            if code != 0 and limit_error_lines(out_s, err_s):
                now = time.time()
                reset = _parse_reset(_reset_text(out_s, err_s), now)
                until = reset + 60 if reset is not None else now + _env_int("FLEET_COOLDOWN", 3600)
                rc, persisted = self._deliver_checkpoint(
                    lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                    reason="quota_limit", exit_code=code, bench_until=until,
                    prior_tree_id=prior_tree_id, proc=proc,
                )
                if persisted:
                    can_remove_worktree = True
                return rc

            if state.timed_out or code == 124:
                rc, persisted = self._deliver_checkpoint(
                    lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                    reason="timeout", exit_code=124,
                    prior_tree_id=prior_tree_id, proc=proc,
                )
                if persisted:
                    can_remove_worktree = True
                return rc

            if code != 0 and _worker_guard_stopped(out_s, err_s):
                rc, persisted = self._deliver_checkpoint(
                    lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                    reason="runaway_guard", exit_code=code,
                    prior_tree_id=prior_tree_id, proc=proc,
                )
                if persisted:
                    can_remove_worktree = True
                return rc

            cancel_confirmed = False
            report_text = None
            if is_report:
                if code != 0:
                    tail_err = redact.redact((err_s or out_s).strip())
                    report_text = (
                        "report worker exited %d: %s" % (code, tail_err[-400:])
                        if tail_err else "report worker exited %d" % code
                    )
                else:
                    acceptance = str(lease.get("acceptance") or "").strip()
                    if acceptance:
                        acc_proc, acc_state, acc_code, acc_out = self._run_acceptance(
                            attempt_id, worktree, acceptance, lease["work_limit"],
                            extra_env=acceptance_env(worktree, acceptance, False))
                        if acc_state.cancel:
                            cancel_confirmed = self._group_gone(acc_proc)
                            self._arm_delivery_persisted(attempt_id)
                            rc = self._report_result(
                                lease, attempt_id, worktree, base_sha, code,
                                cancel_confirmed=cancel_confirmed, report="",
                                prior_tree_id=prior_tree_id,
                            )
                            if self._consume_delivery_persisted(attempt_id, default=(rc == 0)):
                                can_remove_worktree = True
                            return rc
                        if acc_state.stale:
                            rc, persisted = self._deliver_checkpoint(
                                lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                                reason="lease_expired", exit_code=acc_code,
                                prior_tree_id=prior_tree_id, proc=acc_proc,
                            )
                            if persisted:
                                can_remove_worktree = True
                            return rc
                        if (not acc_state.cancel
                                and (acc_state.shutdown
                                     or (self._shutdown_event.is_set() and acc_code != 0))):
                            self._ensure_pgrp_gone_on_shutdown(acc_proc)
                            rc, persisted = self._deliver_checkpoint(
                                lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                                reason="runner_shutdown", exit_code=acc_code,
                                prior_tree_id=prior_tree_id, proc=acc_proc,
                            )
                            can_remove_worktree = persisted
                            return rc
                        if acc_state.timed_out or acc_code == 124:
                            rc, persisted = self._deliver_checkpoint(
                                lease, attempt_id, worktree, base_sha, out_s, err_s, is_report,
                                reason="acceptance_timeout", exit_code=124,
                                prior_tree_id=prior_tree_id, proc=acc_proc,
                            )
                            if persisted:
                                can_remove_worktree = True
                            return rc
                        if acc_code != 0:
                            code = acc_code
                            excerpt = redact.redact(acceptance_excerpt(acc_out, 400))
                            report_text = (
                                "acceptance failed (exit %d): %s" % (acc_code, excerpt)
                                if excerpt else "acceptance failed (exit %d)" % acc_code
                            )
                    if report_text is None:
                        new_out = out_s.strip()
                        if not new_out:
                            # Never substitute prior checkpoint_report alone:
                            # let empty-report rejection fire in complete_work.
                            report_text = ""
                        else:
                            cleaned = redact.redact(new_out)
                            prior_report = str(lease.get("checkpoint_report") or "").strip()
                            if prior_report and not cleaned.startswith(prior_report):
                                cleaned = prior_report + "\n---\n" + cleaned
                            report_text = _cap_report_tail(cleaned, REPORT_MAX_CHARS)

            self._arm_delivery_persisted(attempt_id)
            if report_text is not None:
                rc = self._report_result(
                    lease, attempt_id, worktree, base_sha, code,
                    cancel_confirmed, report=report_text,
                    prior_tree_id=prior_tree_id,
                )
            else:
                rc = self._report_result(
                    lease, attempt_id, worktree, base_sha, code,
                    cancel_confirmed, prior_tree_id=prior_tree_id,
                )
            if self._consume_delivery_persisted(attempt_id, default=(rc == 0)):
                can_remove_worktree = True
            return rc
        finally:
            self._clear_delivery_persisted(attempt_id)
            if created:
                with self._created_lock:
                    self._created.pop(attempt_id, None)
                if can_remove_worktree:
                    self._remove_worktree(repo, worktree)
            if can_remove_worktree and not os.path.lexists(worktree):
                self._remove_checkpoint_meta(attempt_dir)

    def _apply_checkpoint(self, lease, worktree, base_sha, attempt_dir):
        """Apply a saved checkpoint patch to ``worktree``, verifying its sha256
        digest, guardrail exclusions, and resulting git tree id. Returns True
        on success; on any failure restores the worktree to ``base_sha``."""
        cp_b64 = lease.get("checkpoint_patch_b64") or ""
        cp_digest = lease.get("checkpoint_digest") or ""
        cp_tree = lease.get("checkpoint_tree_id") or ""
        if not (isinstance(cp_b64, str) and cp_b64
                and isinstance(cp_digest, str) and isinstance(cp_tree, str)
                and _SHA.fullmatch(cp_tree)):
            return False
        try:
            patch = base64.b64decode(cp_b64, validate=True)
        except (binascii.Error, TypeError, ValueError):
            return False
        if not patch or hashlib.sha256(patch).hexdigest() != cp_digest:
            return False
        patch_path = os.path.join(attempt_dir, "checkpoint.patch")
        try:
            with open(patch_path, "wb") as handle:
                handle.write(patch)
        except OSError:
            return False
        applied = self._git(worktree, "apply", "--index", "--binary", patch_path)
        tree_ok = False
        if applied.returncode == 0 and self._changed_path_refusal(worktree, base_sha) is None:
            written = self._git(worktree, "write-tree")
            tree_ok = (written.returncode == 0 and written.stdout.strip() == cp_tree)
        if tree_ok:
            return True
        self._git(worktree, "reset", "--hard", base_sha)
        self._git(worktree, "clean", "-ffdx")
        left = self._git(worktree, "status", "--porcelain", "--ignored")
        if left.returncode != 0 or left.stdout.strip():
            raise RuntimeError("worktree not clean after a failed checkpoint patch")
        return False

    def _apply_rejected(self, lease, worktree, base_sha, attempt_dir):
        """Put the rejected patch a redo lease carries into its fresh worktree.
        True when it is in place. A queue that sends no patch, a damaged or
        refused one, or one that does not apply all mean a clean start, as
        before: a redo is never lost over it."""
        raw_b64 = lease.get("patch_b64")
        if isinstance(raw_b64, str) and raw_b64:
            try:
                patch = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, TypeError, ValueError):
                return False
        elif isinstance(lease.get("patch"), (bytes, bytearray)):
            patch = bytes(lease["patch"])
        else:
            return False
        if not patch or hashlib.sha256(patch).hexdigest() != lease.get("digest"):
            return False
        patch_path = os.path.join(attempt_dir, "rejected.patch")
        try:
            with open(patch_path, "wb") as handle:
                handle.write(patch)
        except OSError:
            return False  # nothing has touched the worktree yet
        if (self._git(worktree, "apply", "--index", patch_path).returncode == 0
                and self._changed_path_refusal(worktree, base_sha) is None):
            return True
        # A failed apply can leave files it created but never staged, which a
        # reset does not touch and the result's "git add -A" would pick up.
        self._git(worktree, "reset", "--hard", base_sha)
        self._git(worktree, "clean", "-ffdx")
        left = self._git(worktree, "status", "--porcelain", "--ignored")
        if left.returncode != 0 or left.stdout.strip():
            raise RuntimeError("worktree not clean after a failed patch")
        return False

    @staticmethod
    def _group_gone(proc, timeout=10.0):
        """True when the adapter's process group is gone: os.killpg(pgid, 0)
        raises ProcessLookupError. Polls for at most timeout seconds."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                pass  # e.g. PermissionError: the group still exists
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _changed_path_refusal(self, worktree, base_sha, check=False):
        """The guardrail refusal for the first changed path this machine
        rejects: a path excluded by guardrails, or a symlink resolving
        outside the worktree. Returns the refusal text (it names the path)
        or None. Applied to a worker's own output and, identically, to the
        changed paths of a patch a reviewing runner was handed."""
        diff_proc = self._git(worktree, "diff", "--cached", "--name-only", "-z",
                              "--no-renames", base_sha, text=False)
        if check and diff_proc.returncode != 0:
            raise RuntimeError("git diff --cached --name-only failed (exit %d)" % diff_proc.returncode)
        changed = diff_proc.stdout
        worktree_real = os.path.realpath(worktree)
        for raw in changed.split(b"\0"):
            if not raw:
                continue
            name = os.fsdecode(raw)
            full = os.path.join(worktree, name)
            if guardrails.is_excluded_path(full):
                return "path %s is excluded by this machine's guardrails" % name
            if os.path.islink(full):
                try:
                    target = os.path.realpath(full)
                    outside = os.path.commonpath((target, worktree_real)) != worktree_real
                except (OSError, ValueError):
                    outside = True
                if outside:
                    return "symlink %s resolves outside the worktree" % name
        return None

    def _staged_name_status(self, worktree, base_sha):
        """(added, modified_or_deleted) repo-relative paths from
        'git diff --cached --name-status -z --no-renames <base_sha>' in the
        review worktree: status A files, and M/D/T files."""
        raw = self._git(worktree, "diff", "--cached", "--name-status", "-z",
                        "--no-renames", base_sha, text=False).stdout
        added, changed = [], []
        fields = raw.split(b"\0")
        for i in range(0, len(fields) - 1, 2):
            status = os.fsdecode(fields[i])
            name = os.fsdecode(fields[i + 1])
            if status == "A":
                added.append(name)
            elif status in ("M", "D", "T"):
                changed.append(name)
        return added, changed

    def _drop_scratch_adds(self, worktree, base_sha, paths, task, check=False):
        """Unstage the leftover scratch/build/log files the worker ADDED, so a
        good patch is not rejected for them. Only status A entries are
        candidates: a modification or deletion of a tracked file stays in the
        patch. Returns the dropped paths."""
        diff_proc = self._git(worktree, "diff", "--cached", "--name-only", "-z",
                              "--no-renames", "--diff-filter=A", base_sha,
                              text=False)
        if check and diff_proc.returncode != 0:
            raise RuntimeError("git diff --diff-filter=A failed (exit %d)" % diff_proc.returncode)
        raw = diff_proc.stdout
        added = [os.fsdecode(name) for name in raw.split(b"\0") if name]
        dropped = droppable_scratch_files(added, paths, task)
        if dropped:
            rm_proc = self._git(worktree, "rm", "--cached", "-q", "--", *dropped)
            if check and rm_proc.returncode != 0:
                raise RuntimeError("git rm --cached failed (exit %d)" % rm_proc.returncode)
        return dropped

    def _capture_checkpoint(self, lease, worktree, base_sha, out_s, err_s, is_report,
                            *, prior_tree_id="", proc=None):
        """Capture an interrupted attempt's partial work for /checkpoint.

        - ``report`` mode: no patch; returns ONLY the current run's redacted
          ``out_s.strip()`` capped to ``REPORT_MAX_CHARS`` (never prepends
          prior ``checkpoint_report`` and never copies ``err_s`` into report).
        - ``code`` mode: clears stale ``index.lock`` only after the adapter
          process group is dead, verifies rc==0 on every git step, omits the
          patch on guardrail refusal or unchanged ``prior_tree_id``, and caps
          any output tail to ``REPORT_MAX_CHARS``.
        """
        if is_report:
            out_clean = (out_s or "").strip()
            report = _cap_report_tail(redact.redact(out_clean), REPORT_MAX_CHARS) if out_clean else ""
            return {
                "patch_b64": "",
                "digest": "",
                "tree_id": "",
                "report": report,
                "dropped_files": [],
            }

        pgrp_dead = True if proc is None else self._group_gone(proc)
        lock_proc = self._git(worktree, "rev-parse", "--git-path", "index.lock")
        if lock_proc.returncode != 0:
            raise RuntimeError("git rev-parse --git-path index.lock failed (exit %d)" % lock_proc.returncode)
        raw_lock = lock_proc.stdout.strip()
        if raw_lock and pgrp_dead:
            lock_path = raw_lock if os.path.isabs(raw_lock) else os.path.join(worktree, raw_lock)
            if os.path.exists(lock_path):
                try:
                    os.unlink(lock_path)
                except FileNotFoundError:
                    pass

        add_proc = self._git(worktree, "add", "-A")
        if add_proc.returncode != 0:
            raise RuntimeError("git add -A failed (exit %d)" % add_proc.returncode)
        dropped = self._drop_scratch_adds(
            worktree, base_sha, lease["paths"], lease["task"], check=True)
        diff_proc = self._git(
            worktree, "diff", "--cached", "--binary", "--no-renames",
            base_sha, text=False)
        if diff_proc.returncode != 0:
            raise RuntimeError("git diff --cached failed (exit %d)" % diff_proc.returncode)
        patch = diff_proc.stdout
        tree_proc = self._git(worktree, "write-tree")
        if tree_proc.returncode != 0:
            raise RuntimeError("git write-tree failed (exit %d)" % tree_proc.returncode)
        tree_id = tree_proc.stdout.strip()
        refused = self._changed_path_refusal(worktree, base_sha, check=True)

        if (refused is not None
                or not patch.strip()
                or (prior_tree_id and tree_id == prior_tree_id)):
            patch = b""
            patch_b64 = ""
            digest = ""
            tree_id = ""
        else:
            patch_b64 = base64.b64encode(patch).decode("ascii")
            digest = hashlib.sha256(patch).hexdigest()

        out_clean = (out_s or "").strip()
        report = (_cap_report_tail(redact.redact(out_clean), REPORT_MAX_CHARS)
                  if (patch and out_clean) else "")
        return {
            "patch_b64": patch_b64,
            "digest": digest,
            "tree_id": tree_id,
            "report": report,
            "dropped_files": dropped,
        }

    def _deliver_empty_checkpoint(self, attempt_id, *, reason):
        """Post an empty checkpoint (no patch/report) for ``attempt_id``.
        Returns ``(status, persisted)``."""
        body = {
            "patch_b64": "",
            "digest": "",
            "tree_id": "",
            "report": "",
            "reason": reason,
            "dropped_files": [],
        }
        self._arm_delivery_persisted(attempt_id)
        try:
            status = self._deliver_attempt_report(
                "/v1/attempts/%s/checkpoint" % attempt_id, body)
            persisted = self._consume_delivery_persisted(
                attempt_id, default=(status == 200))
        finally:
            self._clear_delivery_persisted(attempt_id)
        return status, persisted

    @staticmethod
    def _checkpoint_meta_path(attempt_dir):
        return os.path.join(attempt_dir, "checkpoint_meta.json")

    def _write_checkpoint_meta(self, attempt_dir, doc):
        os.makedirs(attempt_dir, exist_ok=True)
        target = self._checkpoint_meta_path(attempt_dir)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".checkpoint_meta.", suffix=".tmp", dir=attempt_dir)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
            fd_owned = False
            with handle:
                json.dump(doc, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        except Exception:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _remove_checkpoint_meta(self, attempt_dir):
        try:
            os.unlink(self._checkpoint_meta_path(attempt_dir))
        except OSError:
            pass

    def _load_checkpoint_meta(self, attempt_dir, entry):
        if not _WORKER_ID.fullmatch(entry):
            return None
        attempts_dir = os.path.join(self.home, "attempts")
        if not self._is_direct_fleet_child(attempts_dir, attempt_dir):
            return None
        meta_path = self._checkpoint_meta_path(attempt_dir)
        if not os.path.isfile(meta_path) or os.path.islink(meta_path):
            return None
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(doc, dict):
            return None
        ready = doc.get("ready")
        if not isinstance(ready, bool):
            return None
        if doc.get("attempt_id") != entry:
            return None
        if ready:
            base_sha = doc.get("base_sha")
            if not (isinstance(base_sha, str) and _SHA.fullmatch(base_sha)):
                return None
            if not isinstance(doc.get("paths"), str) or not isinstance(doc.get("task"), str):
                return None
            mode = doc.get("mode", "code")
            if not isinstance(mode, str):
                return None
            prior = doc.get("prior_tree_id", "")
            if not isinstance(prior, str):
                return None
        return doc

    def _find_orphan_repo(self, entry, cp_meta=None):
        if isinstance(cp_meta, dict):
            repo = cp_meta.get("repo")
            if isinstance(repo, str) and repo and os.path.isdir(repo):
                return repo
            proj = cp_meta.get("project")
            if isinstance(proj, str) and proj in self.projects:
                candidate = self.projects[proj].get("path")
                if candidate and os.path.isdir(candidate):
                    return candidate
        attempts_dir = os.path.join(self.home, "attempts")
        attempt_dir = os.path.join(attempts_dir, entry)
        if self._is_direct_fleet_child(attempts_dir, attempt_dir):
            meta_json = os.path.join(attempt_dir, "meta.json")
            if os.path.isfile(meta_json) and not os.path.islink(meta_json):
                try:
                    with open(meta_json, "r", encoding="utf-8") as handle:
                        doc = json.load(handle)
                    if isinstance(doc, dict):
                        proj = doc.get("project")
                        if isinstance(proj, str) and proj in self.projects:
                            candidate = self.projects[proj].get("path")
                            if candidate and os.path.isdir(candidate):
                                return candidate
                except (OSError, UnicodeDecodeError, ValueError):
                    pass
        return None

    def _remove_orphan_worktree(self, worktree, repo=None):
        if repo and os.path.isdir(repo):
            self._remove_worktree(repo, worktree)
        else:
            shutil.rmtree(worktree, ignore_errors=True)

    def recover_orphaned_worktrees(self):
        """Recover or clean worktrees left in ``<home>/work`` after a crash."""
        work_dir = os.path.join(self.home, "work")
        if not os.path.isdir(work_dir) or os.path.islink(work_dir):
            return
        try:
            entries = sorted(os.listdir(work_dir))
        except OSError as error:
            sys.stderr.write("runner: cannot scan %s for orphaned worktrees: %s\n"
                             % (work_dir, error))
            return
        attempts_dir = os.path.join(self.home, "attempts")
        for entry in entries:
            try:
                if not _ATTEMPT_ID.fullmatch(entry):
                    continue
                with self._created_lock:
                    if entry in self._created:
                        continue
                worktree = os.path.join(work_dir, entry)
                if not self._is_direct_fleet_child(work_dir, worktree):
                    continue
                if not os.path.isdir(worktree):
                    continue
                with self._attempt_lock(entry) as locked:
                    if not locked:
                        continue
                    with self._created_lock:
                        if entry in self._created:
                            continue
                    if (not self._is_direct_fleet_child(work_dir, worktree)
                            or not os.path.isdir(worktree)):
                        continue
                    if entry.startswith("review_"):
                        repo = self._find_orphan_repo(entry)
                        self._remove_orphan_worktree(worktree, repo=repo)
                        continue
                    if not entry.startswith("worker_"):
                        continue
                    attempt_dir = os.path.join(attempts_dir, entry)
                    meta = self._load_checkpoint_meta(attempt_dir, entry)
                    repo = self._find_orphan_repo(entry, meta)
                    if meta is not None and meta["ready"] is True:
                        mode = meta.get("mode") or "code"
                        lease = {
                            "paths": meta["paths"],
                            "task": meta["task"],
                            "mode": mode,
                        }
                        _rc, persisted = self._deliver_checkpoint(
                            lease, entry, worktree, meta["base_sha"],
                            out_s="", err_s="",
                            is_report=(mode == "report"),
                            reason="runner_crash",
                            exit_code=None,
                            prior_tree_id=meta.get("prior_tree_id", ""),
                            proc=None,
                        )
                        if persisted:
                            self._remove_orphan_worktree(worktree, repo=repo)
                            if not os.path.lexists(worktree):
                                self._remove_checkpoint_meta(attempt_dir)
                        else:
                            sys.stderr.write(
                                "runner: crash checkpoint for %s could not be persisted; "
                                "keeping worktree %s intact\n" % (entry, worktree))
                    elif meta is not None and meta["ready"] is False:
                        # Mid-checkout/apply crash — worker never started. Never run
                        # git add -A or post a patch from a half-built worktree.
                        self._deliver_empty_checkpoint(entry, reason="runner_crash")
                        self._remove_orphan_worktree(worktree, repo=repo)
                        if not os.path.lexists(worktree):
                            self._remove_checkpoint_meta(attempt_dir)
                    else:
                        # Missing or corrupt checkpoint_meta.json: remove only when
                        # proven to be a completely clean git worktree.
                        clean = False
                        if os.path.lexists(os.path.join(worktree, ".git")):
                            status_proc = self._git(
                                worktree, "status", "--porcelain", "--ignored")
                            clean = (status_proc.returncode == 0
                                     and not status_proc.stdout.strip())
                        if clean:
                            self._remove_orphan_worktree(worktree, repo=repo)
                            if not os.path.lexists(worktree):
                                self._remove_checkpoint_meta(attempt_dir)
                        else:
                            sys.stderr.write(
                                "runner: orphaned worktree %s has missing/corrupt metadata "
                                "and is not clean; keeping intact\n" % worktree)
            except Exception as error:
                sys.stderr.write("runner: crash recovery failed for %s: %s\n"
                                 % (entry, error))

    def _deliver_checkpoint(self, lease, attempt_id, worktree, base_sha, out_s, err_s,
                            is_report, *, reason, exit_code=None, bench_until=None,
                            prior_tree_id="", proc=None):
        """Capture and post a checkpoint for ``attempt_id``.
        Returns ``(rc, persisted)``."""
        body = self._capture_checkpoint(
            lease, worktree, base_sha, out_s, err_s, is_report,
            prior_tree_id=prior_tree_id, proc=proc,
        )
        body["reason"] = reason
        if exit_code is not None:
            body["exit_code"] = exit_code
        if bench_until is not None:
            body["bench_until"] = bench_until
        self._arm_delivery_persisted(attempt_id)
        try:
            status = self._deliver_attempt_report(
                "/v1/attempts/%s/checkpoint" % attempt_id, body)
            persisted = self._consume_delivery_persisted(attempt_id, default=(status == 200))
        finally:
            self._clear_delivery_persisted(attempt_id)
        return (0 if status == 200 else 1), persisted

    def _report_result(self, lease, attempt_id, worktree, base_sha, code,
                       cancel_confirmed=False, report=None, prior_tree_id=""):
        self._git(worktree, "add", "-A")
        # Clear junk and out-of-paths scratch/log files are dropped from the
        # index before the patch is captured: the tree, the patch and its
        # digest all come from that cleaned index, so verify_patch and the
        # reviewer's apply match byte for byte, and every dropped path is
        # listed in the posted result.
        dropped = self._drop_scratch_adds(worktree, base_sha, lease["paths"], lease["task"])
        patch = self._git(worktree, "diff", "--cached", "--binary", "--no-renames",
                          base_sha, text=False).stdout
        tree_id = self._git(worktree, "write-tree").stdout.strip()
        refused = self._changed_path_refusal(worktree, base_sha)
        if refused is not None:
            body = {"exit_code": code, "patch_b64": "",
                    "digest": hashlib.sha256(b"").hexdigest(), "tree_id": "",
                    "refused": refused, "cancel_confirmed": cancel_confirmed,
                    "dropped_files": dropped}
        elif prior_tree_id and code != 0 and tree_id == prior_tree_id:
            # A failed redo/checkpoint run that never changed the applied prior
            # tree must not resubmit that unchanged prior patch for review.
            body = {"exit_code": code, "patch_b64": "",
                    "digest": hashlib.sha256(b"").hexdigest(), "tree_id": "",
                    "cancel_confirmed": cancel_confirmed,
                    "dropped_files": dropped}
        else:
            body = {"exit_code": code,
                    "patch_b64": base64.b64encode(patch).decode("ascii"),
                    "digest": hashlib.sha256(patch).hexdigest(),
                    "tree_id": tree_id,
                    "cancel_confirmed": cancel_confirmed,
                    "dropped_files": dropped}
        if report is not None:
            body["report"] = report
        status = self._deliver_attempt_report(
            "/v1/attempts/%s/result" % attempt_id, body)
        return 0 if status == 200 else 1

    # -- review leases ---------------------------------------------------------

    def _run_acceptance(self, attempt_id, worktree, acceptance, work_limit,
                        acceptance_prefix=None, extra_env=None):
        """Run the task's acceptance command in the review worktree: 'bash -c
        <acceptance>' (prefixed with shlex.split(acceptance_prefix) when set)
        with cwd=worktree, stdin from /dev/null, a clean allowlisted
        environment (clean_acceptance_env: no GIT_* except
        GIT_TERMINAL_PROMPT=0, no runner secrets or custom variables) with
        extra_env laid over it, its own session, and the whole process group
        killed at work_limit. Like any adapter run, it is covered by the lease:
        heartbeats go out while it runs, a 409 kills the group and posts
        nothing, and {"cancel": true} kills it and the outcome is still posted.
        The shell runs inside a PID namespace of its own when the host allows
        one (_acceptance_isolation_prefix), so /proc holds nothing but that run;
        acceptance_prefix stays outside it, so a host-level wrapper such as
        systemd-run --user or nice still applies. While it runs, this process is
        also non-dumpable, so the command can never read the runner's
        environment back through /proc/$PPID/environ -- which is the whole
        defense on a host without namespaces; execve resets that flag in the
        child, which keeps /proc/self/environ readable for the command itself.
        Returns (proc, state, exit_code, combined_output)."""
        env = clean_acceptance_env()
        if extra_env:
            env.update({k: str(v) for k, v in extra_env.items()})
        isolation = list(_acceptance_isolation_prefix())
        if isolation:
            argv = isolation + [sys.executable, "-I", "-c", _ACCEPTANCE_PID1_SHIM, acceptance]
        else:
            argv = ["bash", "-c", acceptance]
        if acceptance_prefix:
            argv = shlex.split(acceptance_prefix) + argv
        with _non_dumpable():
            with open(os.devnull, "rb") as devnull:
                proc = subprocess.Popen(argv, cwd=worktree,
                                        stdin=devnull, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, env=env,
                                        start_new_session=True)
            state = self._new_lease_state()
            state.attach(proc)
            heartbeat = threading.Thread(
                target=self._heartbeat_loop,
                args=(proc, attempt_id, state), daemon=True)
            heartbeat.start()
            try:
                out, _, code = self._run_adapter(proc, work_limit, state)
            finally:
                state.stop.set()
                heartbeat.join(timeout=5)
        return proc, state, code, out.decode("utf-8", "replace")

    def _set_tree(self, worktree, tree):
        """Put the review worktree on exactly ``tree``. Ignored files go too: a
        leftover of one run must not decide the next one. The index is emptied
        first, so no flag a check set in it can protect a changed file."""
        for folder, names, _ in os.walk(worktree):
            for name in names:
                path = os.path.join(folder, name)
                try:
                    mode = os.lstat(path).st_mode
                    if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
                        # git cannot delete from a folder that is read-only
                        os.chmod(path, stat.S_IMODE(mode) | 0o700)
                except OSError:
                    pass  # git reports what it cannot clean
        return all(self._git(worktree, *args).returncode == 0 for args in (
            ("read-tree", "--empty"), ("clean", "-ffdqx"),
            ("read-tree", "--reset", "-u", tree)))

    def _recheck(self, check, worktree, base_sha, tree_id, lease, code, output):
        """Find out whose fault a failed check is, by running it again on the
        clean candidate and, when it fails again, on the base without the patch.

        Returns ("flaky", output of the run that passed), ("base", None) when
        the same things fail without the patch, or ("patch", None). Anything
        unclear is the patch's fault, so nothing is let through by this."""
        if code != 127:
            if not self._set_tree(worktree, tree_id):
                return "patch", None
            state, code, output = check()
            if state.timed_out:
                return "patch", None
            if code == 0:
                return "flaky", output
        failures = check_failures(output)
        # What the task itself names is the worker's job, red base or not.
        asked = set(re.findall(r"[A-Za-z_][\w-]*",
                               lease["task"] + " " + lease["paths"]))
        if not failures or failure_words(failures) & asked:
            return "patch", None
        if not self._set_tree(worktree, base_sha):
            return "patch", None
        state, code, output = check()
        if code != 0 and not state.timed_out and failures <= check_failures(output):
            return "base", None
        return "patch", None

    @staticmethod
    def _parse_review_output(out_s):
        """Parse the reviewer's ``{"verdict": ..., "reason": ...}`` JSON from the
        review adapter's stdout. Returns (verdict, reason): a top-level dict
        whose 'verdict' is pass/reject/escalate is accepted; anything else is a
        retry with the unparseable tail.

        Every '{' or '[' is a candidate start for ``json.JSONDecoder``.
        ``raw_decode`` is quote-aware, so a '{' or '}' inside the reason -- or
        an unbalanced quote in the chatter before the JSON -- never breaks the
        scan. Only top-level values are inspected: after a successful decode
        the scan resumes past its end, so a ``{"verdict": "pass"}`` nested
        inside an outer object or array can never override it. Conflicting
        top-level verdicts fail closed -- a reject always wins over a pass -- and
        so does every unclear answer: a pass counts only when every top-level
        verdict object is a clean pass, with no duplicated or nested 'verdict'
        key, and nothing but agreement about the verdict outside them. Repeating
        ``{"verdict": "pass"}`` is agreement; a non-pass verdict marker in the
        prose around the JSON is not.
        """
        cleaned = str(out_s or "").strip()
        decoder = json.JSONDecoder(object_pairs_hook=_verdict_pairs_hook)
        found = []
        idx = 0
        while idx < len(cleaned):
            if cleaned[idx] not in "{[":
                idx += 1
                continue
            try:
                obj, end = decoder.raw_decode(cleaned, idx)
            except ValueError:
                idx += 1
                continue
            if isinstance(obj, dict):
                kind = str(obj.get("verdict") or "").strip().lower()
                if kind in ("pass", "reject", "escalate"):
                    found.append((obj, idx, end))
            idx = end if end > idx else idx + 1
        if not found:
            return "retry", "unparseable review output: %s" % out_s[-200:]
        kinds = {str(obj.get("verdict") or "").strip().lower()
                 for obj, _start, _end in found}
        if "pass" in kinds and "reject" in kinds:
            # Fail closed: reporting a retry would let the fallback
            # reviewer turn an explicit reject into a pass.
            rejects = [obj for obj, _start, _end in found
                       if str(obj.get("verdict") or "").strip().lower() == "reject"]
            reject = rejects[-1]
            return ("reject", str(reject.get("reason") or "").strip()
                    or "conflicting verdicts in reviewer output")
        if "pass" in kinds:
            obj = found[-1][0]
            if kinds == {"pass"} and _all_passes_clean(found, cleaned):
                return ("pass", str(obj.get("reason") or ""))
            return "retry", ("ambiguous review output (nested, duplicated or "
                             "conflicting verdicts): %s" % out_s[-200:])
        chosen = found[-1][0]
        return (str(chosen.get("verdict") or "").strip().lower(),
                str(chosen.get("reason") or ""))

    def _handle_review(self, lease, attempt_id, repo, base_sha, worktree,
                       attempt_dir, state, acceptance_prefix=None):
        """Serve one review lease: rebuild the leased candidate in a detached
        worktree at base_sha, run the acceptance check, then the provider's
        review adapter, and POST the verdict to .../review. The worktree is
        always removed; the project's own checkout is never touched. ``state``
        is the attempt's lease state, whose heartbeat already runs: the review
        adapter is attached to it, and the acceptance runs keep their own."""
        patch = base64.b64decode(lease["patch_b64"], validate=True)
        digest = lease["digest"]
        tree_id = lease["tree_id"]
        created = False
        try:
            with self._repo_lock(repo):
                created = not os.path.lexists(worktree)
                if created:
                    with self._created_lock:
                        self._created[attempt_id] = (repo, worktree)
                proc_git = self._git(repo, "worktree", "add", "--detach", worktree, base_sha)
            if proc_git.returncode != 0:
                return self._report_placement(attempt_id, "worktree add failed")

            patch_path = os.path.join(attempt_dir, "candidate.patch")
            with open(patch_path, "wb") as handle:
                handle.write(patch)
            applied = self._git(worktree, "apply", "--index", patch_path)
            tree = None
            if applied.returncode == 0:
                written = self._git(worktree, "write-tree")
                if written.returncode == 0:
                    tree = written.stdout.strip()
            if applied.returncode != 0 or tree != tree_id:
                ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "escalate",
                    "reason": redact.redact("patch does not reproduce its tree"),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False}) == 200
                return 0 if ok else 1

            # A reviewing runner never trusts the patch's paths: before
            # anything runs on this machine, every changed path gets the
            # same guardrail checks a worker's output gets.
            refused = self._changed_path_refusal(worktree, base_sha)
            if refused is not None:
                ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "escalate", "reason": redact.redact(refused),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False}) == 200
                return 0 if ok else 1

            # The stray-files rule, before acceptance and any reviewer: added
            # scratch/build files or files outside the declared paths reject
            # the candidate outright; modified/deleted files outside the
            # declared paths are listed for the reviewer to judge.
            added, modified_or_deleted = self._staged_name_status(worktree, base_sha)
            strays = stray_files(added, lease["paths"], lease["task"])
            if strays:
                ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "reject",
                    "reason": redact.redact(
                        "Stray files added (remove them): "
                        + ", ".join("%s (%s)" % (p, why) for p, why in strays)),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False}) == 200
                return 0 if ok else 1
            outside = outside_paths(modified_or_deleted, lease["paths"])
            task_text = lease["task"]
            if outside:
                task_text += ("\n\nModified outside declared paths (judge whether "
                              "each change belongs to this task): " + ", ".join(outside))

            # A pin mismatch -- the reviewer's arch does not satisfy the task's
            # require_arch, or its tags do not cover require_tags -- makes the
            # local acceptance result meaningless: a correct patch for the pinned
            # arch can fail here, and a pass is no evidence for it.
            pin_mismatch = None
            if lease.get("arch_mismatch"):
                pin_mismatch = "arch_mismatch"
            elif lease.get("tags_mismatch"):
                pin_mismatch = "tags_mismatch"

            # Acceptance runs before any reviewer adapter, in the worktree
            # with the candidate applied. A failure is a reject verdict and
            # the review adapter is NOT run -- unless the reviewer does not
            # satisfy the task's pin: then the failure is inconclusive, its
            # output still goes to the reviewer, and the reviewer decides.
            acceptance_result = None
            acceptance = lease["acceptance"]
            # A task on the Textual TUI is unverifiable on a python without
            # textual: every pilot test is skipped and the run still exits 0.
            # Ask for the skip to be fatal, and treat any skip in the output
            # as a failed acceptance.
            requires_textual = touches_fleet_tui(
                lease["paths"], added + modified_or_deleted, acceptance)
            if self._shutdown_event.is_set() and not state.cancel:
                return 0
            if acceptance.strip():
                extra_env = acceptance_env(worktree, acceptance, requires_textual)
                runs = []

                def check():
                    proc, state, code, output = self._run_acceptance(
                        attempt_id, worktree, acceptance, lease["work_limit"],
                        acceptance_prefix=acceptance_prefix, extra_env=extra_env)
                    if (state.stale or state.cancel or state.shutdown
                            or (self._shutdown_event.is_set() and code != 0)):
                        raise _CheckStopped(proc, state)
                    # The verdict quotes an excerpt; the whole output stays here.
                    runs.append(output)
                    log = os.path.join(attempt_dir, "acceptance-%d.log" % len(runs))
                    with open(log, "w", encoding="utf-8") as handle:
                        handle.write(redact.redact(output))
                    return state, code, output

                verdict = "reject"
                first_failure = None
                try:
                    began = time.monotonic()
                    astate, acode, aout = check()
                    if (acode != 0 and not astate.timed_out and pin_mismatch is None
                            and time.monotonic() - began <= RECHECK_SECONDS):
                        fault, passed = self._recheck(check, worktree, base_sha,
                                                      tree_id, lease, acode, aout)
                        if fault == "flaky":
                            first_failure = (acceptance_excerpt(aout).strip()
                                             or "(no output, exit %d)" % acode)
                            acode, aout = 0, passed
                        elif fault == "base":
                            verdict = "escalate"
                except _CheckStopped as stopped:
                    if stopped.state.stale:
                        # A 409 heartbeat: the attempt is no longer ours, report nothing.
                        return 0
                    if stopped.state.cancel:
                        # Cancelled while acceptance ran: the review adapter is
                        # NOT run; the outcome is posted as a reject.
                        confirmed = self._group_gone(stopped.proc)
                        ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                            "verdict": "reject",
                            "reason": redact.redact("cancelled while acceptance was running"),
                            "tree_id": tree_id, "digest": digest,
                            "cancel_confirmed": confirmed}) == 200
                        return 0 if ok else 1
                    if stopped.state.shutdown or self._shutdown_event.is_set():
                        self._ensure_pgrp_gone_on_shutdown(stopped.proc)
                    return 0
                if astate.timed_out:
                    reason = "acceptance timed out after %ds" % lease["work_limit"]
                elif verdict == "escalate":
                    reason = ("acceptance fails the same way without this patch, so the "
                              "patch was not judged. If it should have fixed this: requeue. "
                              "If the machine lacks something: fix it, then rereview. If the "
                              "base is broken: fix it and submit again on the new commit "
                              "(exit %d): %s"
                              % (acode, acceptance_excerpt(aout)))
                elif acode != 0:
                    reason = "acceptance failed (exit %d): %s" % (acode, acceptance_excerpt(aout))
                elif requires_textual and skipped_textual_tests(aout):
                    # Exit 0 with skips is not a pass here: the Textual tests
                    # this task is about never ran. Checked on the combined
                    # output of the whole (possibly compound) command.
                    reason = textual_skip_reason()
                else:
                    acceptance_result = {"code": 0,
                                         "output_tail": redact.redact(acceptance_excerpt(aout))}
                    if first_failure is not None:
                        acceptance_result["first_failure"] = redact.redact(first_failure)
                if acceptance_result is None and pin_mismatch is None:
                    ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                        "verdict": verdict, "reason": redact.redact(reason),
                        "tree_id": tree_id, "digest": digest,
                        "cancel_confirmed": False}) == 200
                    return 0 if ok else 1
                if acceptance_result is None:
                    # Inconclusive: the local acceptance failure is not an
                    # automatic reject. The output still goes to the reviewer
                    # (in review_input.json below) and the reviewer decides.
                    acceptance_result = {"code": acode, "reason": reason,
                                         "output_tail": redact.redact(acceptance_excerpt(aout))}

            if acceptance.strip() and not self._set_tree(worktree, tree_id):
                # The check may have changed files, and the reviewer judges what
                # it sees: exactly the candidate, or nothing.
                ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "retry",
                    "reason": "the candidate could not be restored after the check",
                    "tree_id": tree_id, "digest": digest, "cancel_confirmed": False}) == 200
                return 0 if ok else 1

            spec = {"task": task_text, "acceptance": lease["acceptance"],
                    "paths": lease["paths"], "base": base_sha,
                    "outside_paths": outside,
                    "changed_files": sorted(added + modified_or_deleted)}
            if acceptance_result is not None:
                spec["acceptance_result"] = acceptance_result
            if pin_mismatch is not None:
                # The acceptance result above was produced on a reviewer that
                # does not satisfy the task's pin, so it is inconclusive for
                # the pin (a pass is not evidence, a failure is not a
                # reject): mark it and let the reviewer decide from the diff.
                spec["acceptance_inconclusive"] = True
                spec["acceptance_inconclusive_reason"] = pin_mismatch
            if lease.get("arch_mismatch"):
                # The reviewer's arch differs from the task's require_arch pin:
                # the acceptance result above was produced on another arch, so
                # the reviewer is told so in review_input.json (the adapters
                # turn it into a prompt line).
                spec["arch_pin"] = {"require_arch": lease.get("require_arch"),
                                    "runner_arch": self.arch}
            if lease.get("tags_mismatch"):
                # Same for the tags pin: the reviewer's tags do not cover the
                # task's require_tags.
                spec["tags_pin"] = {"require_tags": lease.get("require_tags"),
                                    "runner_tags": list(self.tags)}
            spec_path = os.path.join(attempt_dir, "review_input.json")
            with open(spec_path, "w", encoding="utf-8") as handle:
                json.dump(spec, handle)

            adapter = self.reviews[lease["provider"]]
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env["ORCH_WORK_LIMIT"] = str(_adapter_work_limit(lease["work_limit"]))
            # The critic role the task was submitted with: the review adapter
            # runs on that model and effort (or its own defaults).
            _apply_role_env(env, (lease.get("ai") or {}).get("critic"))
            if "ORCH_REVIEW_TIMELIMIT" not in env and "ORCH_VIBE_TIMELIMIT" not in env:
                # The review runs under the same hidden runaway guard as a
                # worker: ORCH_RUNAWAY_SECONDS (default 1800), never clamped
                # down to a 600 s cap. An operator-set ORCH_REVIEW_TIMELIMIT or
                # ORCH_VIBE_TIMELIMIT wins (the adapters' fallback chain).
                env["ORCH_REVIEW_TIMELIMIT"] = str(
                    _review_time_limit(lease["work_limit"]))
            if state.stale:
                # A 409 heartbeat while the setup ran: the attempt is no longer
                # ours, so the reviewer is not launched at all and nothing is
                # reported.
                return 0
            if state.cancel:
                # Cancelled while the setup ran: the reviewer is not launched,
                # and the outcome is posted as a reject, as when a check is
                # cancelled.
                ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "reject",
                    "reason": redact.redact("cancelled before the review ran"),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False}) == 200
                return 0 if ok else 1
            if self._shutdown_event.is_set():
                return 0
            with open(os.devnull, "rb") as devnull:
                proc = subprocess.Popen(
                    ["bash", str(adapter), worktree, spec_path],
                    cwd=worktree, stdin=devnull, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, start_new_session=True)
            state.attach(proc)
            out, err, code = self._run_adapter(
                proc, _review_watchdog_limit(lease["work_limit"]), state)

            out_s = out.decode("utf-8", "replace")
            err_s = err.decode("utf-8", "replace")

            if state.stale:
                # A 409 heartbeat: the attempt is no longer ours, report nothing.
                return 0

            if not state.cancel and (state.shutdown or (self._shutdown_event.is_set() and code != 0)):
                self._ensure_pgrp_gone_on_shutdown(proc)
                return 0

            if code == 127 and not state.cancel:
                # The adapter command itself was not found on this runner: a
                # placement failure, never a result or a verdict.
                return self._report_placement(
                    attempt_id, "adapter exited 127 (command not found)")

            if code == 86 and not state.cancel:
                # The run used the wrong model: its output is discarded (no
                # verdict is posted, even if stdout holds one).
                return self._bench_mismatch(attempt_id, lease["provider"], out_s, err_s)

            # A review that printed a real verdict is never a usage limit, even
            # when the run failed (a timeout kills the group with exit 124 after
            # the verdict was printed) and stderr also names one (issue #24).
            if (not state.cancel and code != 0
                    and limit_error_lines(out_s, err_s)
                    and self._parse_review_output(out_s)[0]
                    not in ("pass", "reject", "escalate")):
                return self._bench_limit(attempt_id, out_s, err_s)

            # On cancel the group was killed, but the outcome is still
            # reported: the queue records the task as cancelled. The verdict
            # is sent with cancel_confirmed true only when the group was
            # verified gone.
            cancel_confirmed = self._group_gone(proc) if state.cancel else False
            if state.timed_out:
                verdict, reason = "retry", "review timeout"
            else:
                verdict, reason = self._parse_review_output(out_s)
                if verdict == "retry" and not state.cancel:
                    # An adapter that stopped at the hidden runaway guard
                    # produced no verdict: name the guard instead of an empty
                    # reason. A normal multi-chunk completion ends with the
                    # last chunk's verdict and is never renamed here.
                    guard_reason = _runaway_guard_reason(out_s, err_s)
                    if guard_reason is not None:
                        reason = guard_reason
            if verdict == "pass" and (acceptance_result or {}).get("first_failure"):
                # A pass after a failed first run says so, wherever it is read.
                failed = sorted(name for name, _ in check_failures(first_failure))
                reason = ("%s (the check failed once and passed when run again: %s)"
                          % (reason, ", ".join(failed)[:300] or "no test named")).strip()
            ok = self._deliver_attempt_report("/v1/attempts/%s/review" % attempt_id, {
                "verdict": verdict, "reason": redact.redact(reason),
                "tree_id": tree_id, "digest": digest,
                "cancel_confirmed": cancel_confirmed}) == 200
            return 0 if ok else 1
        finally:
            if created:
                with self._created_lock:
                    self._created.pop(attempt_id, None)
                self._remove_worktree(repo, worktree)

    # -- main loop ------------------------------------------------------------

    def _run_lease(self, lease):
        try:
            return self.handle(lease)
        except Exception as error:
            return self._lease_failed(lease, error)

    def _run_pool(self, once):
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.pool) as executor:
            in_flight = set()
            while True:
                if self._shutdown_event.is_set():
                    break
                self._flush_pending_results()
                if self._shutdown_event.is_set():
                    break
                fill_error = False
                while len(in_flight) < self.pool and not self._shutdown_event.is_set():
                    self._capacity_slots = len(in_flight) + 1
                    short = self._capacity_short()
                    if short is not None:
                        sys.stderr.write("runner: capacity short: %s\n" % short)
                        self.post("/v1/runners/health", self._health_payload(False, reason=short))
                        fill_error = True
                        break
                    try:
                        lease, error = self.lease()
                    except Exception as exc:
                        lease, error = None, "lease request failed: %s" % type(exc).__name__
                    if error is not None:
                        sys.stderr.write("runner: %s\n" % error)
                        fill_error = True
                        break
                    if lease is None:
                        break
                    in_flight.add(executor.submit(self._run_lease, lease))

                if once:
                    codes = [fut.result() for fut in in_flight]
                    if fill_error:
                        # A slot this one-shot run should have filled could not
                        # be filled; the reason was printed on stderr above.
                        # Exit 1 (the documented --once failure code) so a
                        # cron/one-shot run cannot look successful while
                        # filling nothing.
                        return 1
                    if not in_flight:
                        return 0  # nothing to do
                    return 0 if all(code == 0 for code in codes) else 1

                if self._shutdown_event.is_set():
                    break

                if in_flight:
                    deadline = time.monotonic() + max(0.0, float(self.idle))
                    while in_flight and not self._shutdown_event.is_set():
                        rem = max(0.0, deadline - time.monotonic())
                        done, in_flight = concurrent.futures.wait(
                            in_flight,
                            timeout=min(0.5, rem),
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        if done:
                            for fut in done:
                                fut.result()
                            break
                        if time.monotonic() >= deadline:
                            break
                else:
                    self._post_health()
                    self.sleep(self.idle)

            for fut in in_flight:
                fut.result()
            return 0

    def _run_single(self, once):
        self._capacity_slots = 1
        while True:
            if self._shutdown_event.is_set():
                return 0
            # Before leasing new work: deliver what an outage left behind.
            self._flush_pending_results()
            if self._shutdown_event.is_set():
                return 0
            short = self._capacity_short()
            if short is not None:
                # Not enough disk or memory on this runner: request no lease.
                sys.stderr.write("runner: capacity short: %s\n" % short)
                self.post("/v1/runners/health", self._health_payload(False, reason=short))
                if once:
                    return 1
                self.sleep(self.idle)
                continue
            lease, error = self.lease()
            if error is not None:
                sys.stderr.write("runner: %s\n" % error)
                code = 1
                if once:
                    return code
                self.sleep(self.idle)
                continue
            if lease is None:
                code = 0  # no work
                if once:
                    return code
                self._post_health()
                self.sleep(self.idle)
                continue
            try:
                code = self.handle(lease)
            except Exception as error:
                code = self._lease_failed(lease, error)
                if once:
                    return code
                if self._shutdown_event.is_set():
                    return 0
                self.sleep(self.idle)
                continue
            if once:
                return code
            if self._shutdown_event.is_set():
                return 0

    def run(self, once):
        try:
            self.recover_orphaned_worktrees()
        except Exception as error:
            sys.stderr.write("runner: orphaned worktree recovery failed: %s\n" % error)
        with self._shutdown_signal_handlers():
            if self.pool > 1:
                code = self._run_pool(once)
            else:
                code = self._run_single(once)
        if self._shutdown_event.is_set():
            try:
                self.report_offline()
            except Exception:
                pass
        return code


def _load_token(path):
    """Refuse a token file that group or others can touch, before any HTTP."""
    try:
        mode = os.stat(path).st_mode
    except OSError as error:
        sys.stderr.write("runner: cannot stat token file: %s\n" % error.strerror)
        return None
    if mode & 0o077:
        sys.stderr.write("runner: token file must not be readable or writable "
                         "by group or others\n")
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, UnicodeDecodeError) as error:
        sys.stderr.write("runner: cannot read token file: %s\n" % error)
        return None


def _apply_role_env(env, role):
    """Put one role's model and effort on an adapter's environment.

    ORCH_MODEL / ORCH_EFFORT are what every adapter reads (vibe: --model and
    --thinking, agy: --model and --effort, claude: --model and --effort), so a
    task pinned to DeepSeek or to a Claude critic runs on exactly that, through
    the same plan, with no extra key. A role with no model leaves the adapter's
    own default in place.

    A model the catalog records a context window for also puts
    ORCH_CONTEXT_TOKENS on the environment: workers/_vibe_loop.py scales the
    runaway guard's default token budget with it, so a long-context model gets a
    budget that matches its window instead of one flat number. A model the
    catalog does not know simply leaves the helper on its own safe default.
    """
    if not isinstance(role, dict):
        return env
    model = role.get("model")
    if isinstance(model, str) and model.strip():
        env["ORCH_MODEL"] = model.strip()
        window = fleet_ai_config.context_window(
            fleet_ai_config.load_catalog(), role.get("provider"), model.strip())
        if window > 0:
            env["ORCH_CONTEXT_TOKENS"] = str(window)
    effort = role.get("effort")
    if isinstance(effort, str) and effort.strip():
        env["ORCH_EFFORT"] = effort.strip()
    return env


def _load_adapters(providers, roles=("work", "review")):
    """Map each provider to its worker and review adapter paths; a relative
    path resolves against runner.py's folder. A missing worker entry -> None
    (caller exits 2). When "work" is not in roles, a provider with worker=None
    (or omitted) is allowed if a valid "review" string is present (setting
    adapters[provider] = None). A provider without a "review" entry gets None:
    the runner reports placement "no review adapter" if a review lease names it."""
    env = os.environ.get("FLEET_CONFIG")
    path = Path(env) if env else RUNNER_DIR / "config" / "workers.json"
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        sys.stderr.write("runner: cannot load workers registry %s: %s\n" % (path, error))
        return None
    entries = {}
    for worker in (doc.get("workers") if isinstance(doc, dict) else None) or []:
        if isinstance(worker, dict) and isinstance(worker.get("name"), str):
            entries[worker["name"]] = worker
    needs_work = "work" in roles
    adapters = {}
    reviews = {}
    # Any enabled provider in config/workers.json whose CLI binary is installed
    # on this machine joins automatically (its auth_check gates whether it is
    # advertised or leased, so only signed-in providers are actually offered).
    wanted = list(providers)
    for name, entry in entries.items():
        if name in wanted or not isinstance(entry, dict):
            continue
        if entry.get("enabled") is False:
            continue
        binary = entry.get("bin")
        if not (isinstance(binary, str) and binary):
            continue
        if shutil.which(binary) is None:
            continue
        raw_w = entry.get("worker")
        raw_r = entry.get("review")
        can_w = needs_work and isinstance(raw_w, str) and bool(raw_w)
        can_r = ("review" in roles) and isinstance(raw_r, str) and bool(raw_r)
        if not (can_w or can_r):
            continue
        wanted.append(name)
    for provider in wanted:
        entry = entries.get(provider)
        if entry is None:
            sys.stderr.write("runner: provider %r has no entry in the workers "
                             "registry\n" % provider)
            return None
        raw_worker = entry.get("worker")
        raw_review = entry.get("review")
        has_worker = isinstance(raw_worker, str) and bool(raw_worker)
        has_review = isinstance(raw_review, str) and bool(raw_review)
        review_only = [role for role in (entry.get("roles") or [])] == ["review"]
        if needs_work and not has_worker and not review_only:
            sys.stderr.write("runner: provider %r has no worker adapter in "
                             "the workers registry\n" % provider)
            return None
        if needs_work and (has_worker or review_only):
            if has_worker:
                adapter = Path(raw_worker)
                if not adapter.is_absolute():
                    adapter = RUNNER_DIR / adapter
                adapters[provider] = adapter
            else:
                # A review-only provider registered by name in --providers is
                # still never a writer, whatever the machine has installed.
                adapters[provider] = None
                if not has_review:
                    sys.stderr.write("runner: provider %r has no valid worker or "
                                     "review adapter in the workers registry\n"
                                     % provider)
                    return None
        else:
            if has_worker:
                adapter = Path(raw_worker)
                if not adapter.is_absolute():
                    adapter = RUNNER_DIR / adapter
                adapters[provider] = adapter
            elif raw_worker is None and has_review:
                adapters[provider] = None
            else:
                sys.stderr.write("runner: provider %r has no valid worker or "
                                 "review adapter in the workers registry\n" % provider)
                return None
        if has_review:
            review = Path(raw_review)
            if not review.is_absolute():
                review = RUNNER_DIR / review
            reviews[provider] = review
        else:
            reviews[provider] = None
    return adapters, reviews


def _load_auth_checks(providers):
    """Map each provider that declares a valid 'auth_check' argv list in
    workers.json to that list. Missing or unreadable config returns {}."""
    env = os.environ.get("FLEET_CONFIG")
    path = Path(env) if env else RUNNER_DIR / "config" / "workers.json"
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = {}
    for worker in (doc.get("workers") if isinstance(doc, dict) else None) or []:
        if isinstance(worker, dict) and isinstance(worker.get("name"), str):
            entries[worker["name"]] = worker
    checks = {}
    for provider in providers:
        entry = entries.get(provider)
        if not isinstance(entry, dict):
            continue
        argv = entry.get("auth_check")
        if (isinstance(argv, list) and argv
                and all(isinstance(part, str) and part for part in argv)):
            checks[provider] = list(argv)
    return checks


def _parse_project_entry(entry, base_dir, source, warn=True):
    if not isinstance(entry, dict):
        if warn:
            sys.stderr.write("runner: ignoring invalid project entry in %s\n" % source)
        return None
    name = entry.get("name")
    raw_path = entry.get("path")
    if (not isinstance(name, str) or not _PROJECT.fullmatch(name)
            or name in (".", "..")
            or not isinstance(raw_path, str) or not raw_path.strip()):
        if warn:
            sys.stderr.write("runner: ignoring invalid project entry in %s\n" % source)
        return None
    if "roles" in entry:
        raw_roles = entry["roles"]
        if not isinstance(raw_roles, list):
            if warn:
                sys.stderr.write("runner: ignoring project %s in %s: invalid roles\n"
                                 % (name, source))
            return None
        roles = []
        seen = set()
        for role in raw_roles:
            if not isinstance(role, str) or role not in _PROJECT_ROLES or role in seen:
                if warn:
                    sys.stderr.write("runner: ignoring project %s in %s: invalid roles\n"
                                     % (name, source))
                return None
            seen.add(role)
            roles.append(role)
    else:
        roles = list(_PROJECT_ROLES)
    if "acceptance_prefix" in entry:
        prefix = entry["acceptance_prefix"]
        if not isinstance(prefix, str):
            if warn:
                sys.stderr.write(
                    "runner: ignoring project %s in %s: invalid acceptance_prefix\n"
                    % (name, source))
            return None
        try:
            shlex.split(prefix)
        except ValueError:
            if warn:
                sys.stderr.write(
                    "runner: ignoring project %s in %s: invalid acceptance_prefix\n"
                    % (name, source))
            return None
    else:
        prefix = None
    expanded = os.path.expanduser(raw_path)
    if not os.path.isabs(expanded):
        expanded = os.path.join(base_dir, expanded)
    info = {
        "path": os.path.abspath(expanded),
        "roles": roles,
        "acceptance_prefix": prefix or None,
    }
    if isinstance(entry.get("url"), str):
        info["url"] = entry["url"]
    if isinstance(entry.get("instance_id"), str) and entry["instance_id"]:
        info["instance_id"] = entry["instance_id"]
    return name, info


def _load_projects(path, missing_ok=False, warn_entries=True):
    # Relative project paths resolve against the folder of the projects file,
    # not the current directory; "~" still expands. Absolute paths are stored.
    file_path = os.path.abspath(os.path.expanduser(str(path)))
    if missing_ok and not os.path.exists(file_path):
        return {}
    try:
        doc = json.loads(Path(file_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        sys.stderr.write("runner: cannot load projects file %s: %s\n" % (path, error))
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
        sys.stderr.write("runner: invalid projects file %s\n" % path)
        return None
    base_dir = os.path.dirname(file_path)
    projects = {}
    for project in doc["projects"]:
        parsed = _parse_project_entry(project, base_dir, path, warn=warn_entries)
        if parsed is not None:
            name, info = parsed
            projects[name] = info
    return projects


def _load_allowed_remotes(path):
    file_path = os.path.abspath(os.path.expanduser(str(path)))
    try:
        doc = json.loads(Path(file_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        sys.stderr.write("runner: cannot load allowed-remotes file %s: %s\n" % (path, error))
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("prefixes"), list):
        sys.stderr.write("runner: invalid allowed-remotes file %s\n" % path)
        return None
    prefixes = []
    for prefix in doc["prefixes"]:
        if not is_valid_remote_prefix(prefix):
            sys.stderr.write("runner: invalid remote prefix in %s\n" % path)
            return None
        prefixes.append(prefix)
    return tuple(prefixes)


def main(argv=None):
    # Before anything else: a dumpable runner hands its own environment to
    # every acceptance command it spawns, through /proc/<runner_pid>/environ.
    # The daemon is non-dumpable for its whole life (see _non_dumpable for the
    # per-acceptance case when the flag was not hardened at startup).
    _harden_process_procfs()
    parser = argparse.ArgumentParser(description="Pull-based fleet runner")
    parser.add_argument("--queue", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--providers", required=True)
    parser.add_argument("--projects", required=True)
    parser.add_argument("--home", required=True)
    parser.add_argument("--allowed-remotes", default=None)
    parser.add_argument("--clone-dir", default="~/fleet-projects")
    parser.add_argument("--arch", default=None)
    parser.add_argument("--tags", default="")
    parser.add_argument("--opt-in-tags", default="")
    parser.add_argument("--roles", default="work,review")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--heartbeat", type=float, default=30)
    parser.add_argument("--idle", type=float, default=30)
    parser.add_argument("--pool", type=int, default=1)
    args = parser.parse_args(argv)

    if args.pool < 1:
        sys.stderr.write("runner: --pool must be at least 1\n")
        return 2

    token = _load_token(args.token_file)
    if token is None:
        return 2
    providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    if not providers:
        sys.stderr.write("runner: --providers must name at least one provider\n")
        return 2
    roles = _parse_csv(args.roles)
    if not roles or any(role not in _PROJECT_ROLES for role in roles):
        sys.stderr.write("runner: --roles must be a non-empty subset of work,review\n")
        return 2
    if args.arch is None:
        arch = _normalize_arch(platform.machine())
    elif not args.arch.strip():
        arch = None
    else:
        arch = _normalize_arch(args.arch)
        if arch is None:
            sys.stderr.write("runner: --arch must be amd64 or arm64\n")
            return 2
    tags = _parse_csv(args.tags)
    opt_in_tags = _parse_csv(args.opt_in_tags)
    adapters = _load_adapters(providers, roles=roles)
    if adapters is None:
        return 2
    args.adapters, args.reviews = adapters
    args.auth_checks = _load_auth_checks(
        sorted(set(providers)
               | {name for name, path in adapters[0].items() if path is not None}
               | {name for name, path in adapters[1].items() if path is not None}))
    projects_path = args.projects
    projects = _load_projects(projects_path, warn_entries=False)
    if projects is None:
        return 2
    allowed_remotes = None
    if args.allowed_remotes is not None:
        allowed_remotes = _load_allowed_remotes(args.allowed_remotes)
        if allowed_remotes is None:
            return 2

    args.token = token
    args.providers = providers
    args.arch = arch
    args.tags = tags
    args.opt_in_tags = opt_in_tags
    args.roles = roles
    args.projects_path = projects_path
    args.projects = projects
    args._defer_auto_load = True
    args.allowed_remotes = allowed_remotes
    args.home = args.home
    os.makedirs(os.path.join(args.home, "work"), exist_ok=True)
    os.makedirs(os.path.join(args.home, "attempts"), exist_ok=True)

    runner = Runner(args)
    try:
        return runner.run(args.once)
    except KeyboardInterrupt:
        if not runner._shutdown_event.is_set():
            runner.report_offline()
        return 0


if __name__ == "__main__":
    sys.exit(main())
