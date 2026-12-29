"""The cockpit's chat turn engine: one user message, one vibe session, no
per-message limits the user can see.

A message is *not* one vibe subprocess. The subprocess runs with chunk limits
(the server's runaway numbers), and when it stops on a chunk boundary
(``turn_limit``/``token_limit``/``length``/``deadline``) while the message is
still inside the single hidden runaway guard, the engine resumes the session
with ``continue`` and appends the new text — no synthetic user row, no limit
wording in the transcript.

Two things are transparent to the user:

* the runaway guard (a token budget and 1800 s of wall clock per message) — the
  token half counts NEW tokens only: output plus input that was NOT served from
  the provider's prompt cache, so a long message over a warm prompt cache is
  never killed for reading. Without an operator pin (--runaway-tokens) the
  budget scales with the answering model's context window
  (fleet_ai_config.runaway_token_budget). When it trips, the message ends with a
  plain-English note instead of a raw ``stopped: token_limit``;
* session rollover — when the current vibe session's spend crosses the
  rollover threshold (or vibe answers a prompt-too-long error), the engine
  starts a fresh session with a bounded summary of the conversation carried
  over and a ``role="system"`` marker in the transcript.

Live step tracking lives in :class:`TurnBoard`, mirrored to
``active_turns.json`` so a TUI that leaves and re-enters (or a restarted
server) still shows ``thinking... (step N)``.

Stdlib only.
"""

import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

from fleet_ai_config import (admin_boss_role, canonical_provider,
                            context_window, fallback_note,
                            is_read_only_planner, load_catalog,
                            rollover_token_budget, runaway_tokens_for)
from fleet_cockpit_store import (atomic_write_bytes, counter, project_repos,
                                user_turn_count)
from fleet_cockpit_vibe import (CHUNK_STOP_REASONS, ConfirmWaits,
                                ProviderUnavailableError, cached_usage,
                                looks_provider_unavailable, new_tokens)
from redact import redact, sanitize_line, sanitize_lines

# The one hidden per-message guard. The token half counts NEW tokens only
# (output plus uncached input), so it is far above any useful message, and the
# default scales with the answering model's context window (see
# fleet_ai_config.runaway_token_budget, whose floor is the old flat budget). The
# wall clock is far above any useful message and low enough that a stuck loop
# cannot spend the machine's whole budget.
DEFAULT_RUNAWAY_SECONDS = 1800.0
# How many consecutive chunk stops that produced nothing may be continued
# before the engine gives up (a broken subprocess must not loop forever).
DEFAULT_EMPTY_CONTINUE_CAP = 2
# Absolute backstop on the number of subprocess runs inside one message.
DEFAULT_MAX_ITERATIONS = 400
# How many transparent session rollovers one message may make.
DEFAULT_MAX_ROLLOVERS = 3
# Retries of one agy attempt before the turn is handed to the fallback: two
# retries are three attempts, and the delay between them is short enough that a
# blip is invisible and long enough that a provider still shutting down is not
# hammered.
DEFAULT_AGY_RETRIES = 2
DEFAULT_AGY_RETRY_DELAY = 2.0
# The providers an error is retried on: the ones whose CLI talks to a network
# the cockpit does not control (a DNS hiccup or a reset connection is worth
# another try), never the in-process Vibe runner whose failures are final.
RETRYABLE_PROVIDERS = ("antigravity", "agy")
# What a retryable failure says: a network error that left the request unserved,
# or a model the provider could not name or list. Everything else is a refusal
# (signed out, out of quota, no CLI) that repeating only makes the human wait
# for, so those are matched first and returned False.
TRANSIENT_PROVIDER_MARKERS = (
    "network", "connection", "timed out", "timeout", "dns",
    "name or service not known", "temporary failure in name resolution",
    "could not resolve", "econnreset", "econnrefused", "etimedout", "eai_again",
    "socket", "tls", "ssl", "broken pipe", "502", "503", "504", "bad gateway",
    "service unavailable", "gateway timeout", "fetch failed", "unreachable",
    "unexpected eof",
)
MODEL_LIST_MARKERS = (
    "unknown model", "model not found", "invalid model", "no such model",
    "model list", "models list", "failed to fetch model", "could not find model",
)
PERMANENT_PROVIDER_MARKERS = (
    "signed out", "out of quota", "not installed", "could not be started",
    "no agy conversation is recorded",
)
# A turn entry older than this on server load is an orphan (the process that
# owned it is gone), so it is dropped instead of shown as live forever.
DEFAULT_STALE_TURN_SECONDS = 7200.0
# Live agents: how many sanitized log lines one turn keeps (and one subagent
# keeps of its own), how long a finished turn stays readable so a screen can
# fade it out instead of blinking it away, and how many finished turns are
# held at all.
AGENT_LOG_LINES = 200
AGENT_LOG_CHARS = 400
RECENT_AGENT_SECONDS = 30.0
RECENT_AGENTS_MAX = 20
# How many subagents one turn lists: a runaway loop that spawns hundreds must
# not grow the board without bound.
SUBAGENTS_MAX = 8
# The id prefix of the agent that is the conversation's own chat/boss turn.
TURN_AGENT_PREFIX = "turn:"
# A subagent is recognized by the tool it was invoked through -- by that tool's
# own name, never by a word that merely appears in a command or a path (this is
# a task-queue cockpit, so '/v1/tasks/1', 'test_tasks.py' and 'fleet-tasks' are
# ordinary arguments of ordinary tools).
SUBAGENT_TOOL_NAMES = frozenset({
    "subagent", "subagents", "sub_agent", "sub-agent", "invoke_subagent",
    "invoke_subagents", "task_agent", "agent_delegate", "delegate_agent",
    "spawn_agent", "spawn_subagent",
})
# A tool whose own name carries an explicit subagent marker ('task:subagent',
# 'agents.invoke_subagent') is one, without having to be listed above.
SUBAGENT_TOOL_MARKERS = ("subagent", "sub_agent", "sub-agent")
# Tool names that mean "a shell command is running", rendered as ``bash: ...``.
SHELL_TOOLS = ("bash", "sh", "shell", "terminal", "exec", "run", "command")
# What the panel is told an agent is doing, and what a subagent's label may say:
# both are sanitized before they are stored, so these are the only caps they
# need.
ACTIVITY_CHARS = 80
SUBAGENT_LABEL_CHARS = 40
# The keys a streamed entry may carry a short human-readable snippet in (a
# model's reasoning, a tool's own output), so the live log says something real.
SNIPPET_KEYS = ("text", "reasoning", "output", "result", "stdout", "preview",
                "summary")
SNIPPET_CHARS = 160
# How much of a provider's own failure output reaches the server log: a tail,
# sanitized and redacted, never a whole stderr dump and never a token.
PROVIDER_ERROR_TAIL_CHARS = 300
SUMMARY_MESSAGES = 8
SUMMARY_CHARS = 2000
SUMMARY_MESSAGE_CHARS = 600
#: ... and the human's own last messages go in whole, up to this much text: a
#: list of jobs cut in the middle is work nobody does.
OWN_MESSAGES = 5
OWN_MESSAGES_BYTES = 30000
CONTINUE_PROMPT = "continue"
ACTIVE_TURNS_NAME = "active_turns.json"
ROLLOVER_MARKER = ("started a fresh session - the earlier conversation was "
                   "summarized and carried over")
SWITCH_MARKER = ("started a fresh session on the newly selected provider, model "
                 "or effort - the earlier conversation was summarized and "
                 "carried over")
GUARD_NOTE = ("I stopped this message at the safety guard after about %(tokens)s "
              "tokens and %(minutes)d minutes so one message cannot run away "
              "with the plan's budget. The limit is %(limit)s new tokens "
              "(uncached input plus output, so a prompt-cache hit is never "
              "charged). Nothing is lost: say \"continue\" and I will pick the "
              "work back up.")
NO_PROGRESS_NOTE = ("I stopped retrying this message: the agent ended %(count)d "
                    "times in a row without new progress. Say \"continue\" if "
                    "you want me to try again.")
STEP_TIMEOUT_NOTE = ("This step ran past the per-step time limit and had to be "
                     "stopped. Nothing is lost: say \"continue\" and I will pick "
                     "the work back up.")
STOPPED_NOTE = ("The agent stopped before finishing (%(reason)s). Say "
                "\"continue\" and I will pick the work back up.")
FAILED_NOTE = "I could not finish that turn: %(reason)s"


class ChatError(Exception):
    """A turn that cannot start: an HTTP status plus a safe one-line message
    (the server maps it onto its own HttpError)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)
        self.message = " ".join(str(message).split())


class ChatConfig:
    """Every knob the engine honours. All values are per server, not per user
    message, and all are configurable so tests can drive them.

    ``runaway_tokens`` is the NEW-token budget of one message: None means "scale
    it with the context window of the model that answers" (see
    :meth:`guard_tokens`), and a positive number is the operator's own choice
    (--runaway-tokens), which wins outright.
    """

    def __init__(self, runaway_tokens=None,
                 runaway_seconds=DEFAULT_RUNAWAY_SECONDS,
                 rollover_tokens=None,
                 empty_continue_cap=DEFAULT_EMPTY_CONTINUE_CAP,
                 max_iterations=DEFAULT_MAX_ITERATIONS,
                 max_rollovers=DEFAULT_MAX_ROLLOVERS,
                 summary_messages=SUMMARY_MESSAGES,
                 summary_chars=SUMMARY_CHARS,
                 agy_retries=DEFAULT_AGY_RETRIES,
                 agy_retry_delay=DEFAULT_AGY_RETRY_DELAY):
        self.runaway_tokens = None if runaway_tokens is None else int(runaway_tokens)
        self.runaway_seconds = float(runaway_seconds)
        # None: scaled from the answering model's window (see rollover_at).
        self.rollover_tokens = None if rollover_tokens is None else int(rollover_tokens)
        self.empty_continue_cap = int(empty_continue_cap)
        self.max_iterations = int(max_iterations)
        self.max_rollovers = int(max_rollovers)
        self.summary_messages = int(summary_messages)
        self.summary_chars = int(summary_chars)
        self.agy_retries = int(agy_retries)
        self.agy_retry_delay = float(agy_retry_delay)
        if self.runaway_tokens is not None and self.runaway_tokens < 1:
            raise ValueError("runaway tokens must be positive")
        if self.runaway_seconds <= 0:
            raise ValueError("runaway seconds must be positive")
        if self.rollover_tokens is not None and self.rollover_tokens < 1:
            raise ValueError("rollover tokens must be positive")
        if self.empty_continue_cap < 1:
            raise ValueError("the empty continue cap must be positive")
        if self.max_iterations < 1:
            raise ValueError("max iterations must be positive")
        if self.max_rollovers < 0:
            raise ValueError("max rollovers must not be negative")
        if self.summary_messages < 1 or self.summary_chars < 1:
            raise ValueError("the summary bounds must be positive")
        if self.agy_retries < 0:
            raise ValueError("agy retries must not be negative")
        if self.agy_retry_delay < 0:
            raise ValueError("the agy retry delay must not be negative")

    def guard_tokens(self, role=None):
        """The message's new-token budget.

        An explicit operator number (--runaway-tokens, or ChatConfig's own value)
        always wins; otherwise the default scales with the context window of the
        model that ``role`` names, and an unknown model (or no role at all) gets
        the floor of that scale.
        """
        if self.runaway_tokens is not None:
            return self.runaway_tokens
        return runaway_tokens_for(role)

    def rollover_at(self, role=None):
        """The session spend at which a fresh session starts: the operator's
        --rollover-tokens when given, else scaled from ``role``'s model."""
        if self.rollover_tokens is not None:
            return self.rollover_tokens
        return rollover_token_budget(role)


def is_transient_provider_error(error):
    """True when ``error`` is worth retrying on the same session and prompt.

    Only two families are transient: a network error (the request never reached
    the provider, so the same prompt may simply be sent again) and an
    unknown-model / model-list error (the model list could not be read or the
    model name was not found, which the next attempt may still resolve).

    Every permanent refusal -- signed out, out of quota, the CLI not installed,
    one that could not be started, a session agy has no record of -- is answered
    False: retrying it would only make the human wait for the same answer, so
    the turn fails over to the fallback on its very first attempt.
    """
    text = " ".join(str(part or "") for part in
                    (getattr(error, "message", ""), getattr(error, "raw", "")))
    text = text.lower()
    if not text:
        return False
    for phrase in PERMANENT_PROVIDER_MARKERS:
        if phrase in text:
            return False
    if looks_provider_unavailable(text):
        return False
    for phrase in TRANSIENT_PROVIDER_MARKERS + MODEL_LIST_MARKERS:
        if phrase in text:
            return True
    return False


def build_summary(messages, max_messages=SUMMARY_MESSAGES, max_chars=SUMMARY_CHARS,
                  per_message=SUMMARY_MESSAGE_CHARS):
    """A bounded, plain-text summary of a transcript: the last
    ``max_messages`` user/assistant rows, whitespace-collapsed, each cut to
    ``per_message`` chars, the whole kept under ``max_chars`` from the end (the
    most recent context is the part a fresh session needs)."""
    lines = []
    usable = [message for message in (messages or [])
              if isinstance(message, dict)
              and message.get("role") in ("user", "assistant")]
    for message in usable[-max_messages:]:
        role = message.get("role")
        text = " ".join(str(message.get("text") or "").split())
        if not text:
            continue
        who = "User" if role == "user" else "Assistant"
        lines.append("%s: %s" % (who, text[:per_message]))
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def own_messages(messages, count=OWN_MESSAGES, max_bytes=OWN_MESSAGES_BYTES):
    """The human's last ``count`` messages, oldest first and whole. The
    cockpit's own ``[auto]`` rows are not theirs. Together they stay under
    ``max_bytes`` (the whole prompt is one command argument, and Linux limits
    those in bytes): the oldest ones go first, and only a newest one that is
    over the limit by itself is cut, and says so."""
    kept = []
    for message in reversed(messages or []):
        if not isinstance(message, dict) or message.get("role") not in ("user", "you"):
            continue
        text = str(message.get("text") or "").strip()
        if not text or text.startswith("[auto]"):
            continue
        data = text.encode("utf-8", "replace")
        if not kept and len(data) > max_bytes:
            return [data[:max_bytes].decode("utf-8", "ignore")
                    + "\n[cut here, the rest is in the whole conversation]"]
        max_bytes -= len(data)
        if len(kept) == count or max_bytes < 0:
            break
        kept.append(text)
    return kept[::-1]


def phase_of(entry):
    """The engine phase one streamed entry belongs to, for the live line."""
    kind = entry.get("type") if isinstance(entry, dict) else None
    if kind == "effect" or kind == "callback":
        return "tool"
    return "model"


#: Machine names as a human reads them: the kernel's own host name is not the
#: name the fleet calls the box. ``socket.gethostname()`` answers
#: ``openclaw-server`` on worker1 (and ``oracle-worker-1`` is the same machine
#: seen from the main one), so both fold onto the one name the queue leases
#: work to. A custom runner name is never invented or rewritten: it is not in
#: this map, so it passes through unchanged.
MACHINE_NAMES = {
    "openclaw-server": "worker1",
    "oracle-worker-1": "worker1",
    "oracle-main-fleet": "oracle-main",
    "vivobook": "vivobook",
}


def readable_machine(name):
    """The readable name of a machine: ``openclaw-server`` -> ``worker1``."""
    text = " ".join(str(name or "").split())
    if not text:
        return ""
    return MACHINE_NAMES.get(text.casefold(), text)


def local_machine(preferred=None):
    """The name this process runs under, as the agents panel shows it.

    The cockpit's own host when it was started with one (``--cockpit-host``),
    else the runner's own name when the server was started as one (the same
    name the queue leases work to), else the host name -- normalized to the
    readable name, so ``openclaw-server`` never reaches the panel. Never a
    token, never a url.
    """
    preferred = readable_machine(preferred)
    if preferred:
        return preferred
    for key in ("FLEET_RUNNER", "FLEET_RUNNER_NAME", "HOSTNAME"):
        value = os.environ.get(key)
        if value and value.strip():
            return readable_machine(value)
    try:
        return readable_machine(socket.gethostname()) or "local"
    except OSError:
        return "local"


def turn_agent_id(conversation_id):
    """The agent id of a conversation's own chat/boss turn."""
    return TURN_AGENT_PREFIX + str(conversation_id)


def subagent_agent_id(conversation_id, number):
    """The agent id of the ``number``-th subagent of one turn."""
    return "%s:s%d" % (turn_agent_id(conversation_id), int(number))


def _entry_text(entry, keys):
    """The first non-empty string of ``entry`` among ``keys``, cleaned."""
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _tool_parts(entry):
    """(tool, detail) of one effect/callback entry: the tool that ran and what
    it ran on (a shell command, a path, a subagent's own prompt)."""
    tool = _entry_text(entry, ("tool", "tool_name", "step_type"))
    detail = _entry_text(entry, ("command", "cmd", "summary", "path",
                                 "name", "callback"))
    return tool, detail


_REMOTE_HOST_RE = re.compile(
    r"\bfleet-admin\s+remote\b.*?--host(?:=|\s+)([A-Za-z0-9._-]+)"
)
_SSH_ARG_OPTS = frozenset({
    "-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L",
    "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
})
_KNOWN_FLEET_HOSTS = {
    "vivobook": "vivobook",
    "worker1": "worker1",
    "worker-1": "worker1",
    "oracle-worker-1": "worker1",
    "openclaw-server": "worker1",
    "oracle-main": "oracle-main",
    "oracle-main-fleet": "oracle-main",
}


def _parse_ssh_command(command):
    """If ``command`` starts with ``ssh``, return ``(host, remote_cmd)``, else ``(None, command)``."""
    text = " ".join(str(command or "").split())
    if not text:
        return None, ""
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if not tokens:
        return None, text
    head = os.path.basename(tokens[0])
    if head != "ssh":
        return None, text
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in _SSH_ARG_OPTS:
            idx += 2
            continue
        if tok.startswith("-") and len(tok) > 1:
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return None, text
    dest = tokens[idx]
    host = dest.rpartition("@")[2].strip().rstrip(":")
    rest = " ".join(tokens[idx + 1:]).strip()
    return (host or None), (rest or text)


def detect_command_machine(command, default_machine=""):
    """Infer which fleet machine a command actually runs on (e.g. ``ssh -t vivobook``)."""
    text = str(command or "").strip()
    if text:
        match = _REMOTE_HOST_RE.search(text)
        if match:
            raw_host = match.group(1).strip().rstrip(":")
            mapped = _KNOWN_FLEET_HOSTS.get(raw_host.lower())
            if mapped:
                return mapped
            readable = readable_machine(raw_host)
            if readable:
                return readable
        ssh_host, _rest = _parse_ssh_command(text)
        if ssh_host:
            mapped = _KNOWN_FLEET_HOSTS.get(ssh_host.lower())
            if mapped:
                return mapped
            readable = readable_machine(ssh_host)
            if readable:
                return readable
    return readable_machine(default_machine)


def _strip_ssh_prefix(command):
    """Return the remote command after ``ssh [opts] [user@]host`` when present."""
    _host, rest = _parse_ssh_command(command)
    return rest


def _build_target_hint(command):
    """Short project/target hint from a build command, or ''."""
    for token in ("p4c", "bmv2", "behavioral-model", "bpfilter", "agent-orchestrator"):
        if token in command.lower():
            return token
    match = re.search(r"--target\s+([A-Za-z0-9._-]+)", command)
    if match:
        return match.group(1)
    return ""


def describe_command_plain(command):
    """Translate a shell command into plain human words (sanitized)."""
    inner = _strip_ssh_prefix(command)
    low = inner.lower()
    # Check test runners BEFORE build commands so ``make test`` / ``make check``
    # report "running tests" rather than "running build".
    if any(tok in low for tok in ("pytest", "unittest", "ctest", "cargo test",
                                   "go test", "make check", "make test")):
        return "running tests"
    if any(tok in low for tok in ("cmake --build", "ninja", "make ", "make\t",
                                   "cargo build", "go build", "meson compile",
                                   "npm run build", "mvn ", "gradle ")):
        target = _build_target_hint(inner)
        return sanitize_line(("building %s" % target) if target else "running build",
                             ACTIVITY_CHARS)
    if low == "make":
        return "running build"
    if "fleet-submit" in low:
        return "queueing a task"
    if "fleet-admin" in low:
        if "activate" in low:
            return "activating update"
        if "push" in low:
            return "pushing update"
        if "apply" in low:
            return "applying patch"
        if "logs" in low:
            return "reading logs"
        return "checking fleet"
    if re.search(r"\bgit\s+(status|diff|log|show)\b", low):
        return "checking git"
    if re.search(r"\bgit\s+(commit|push|fetch|pull|rebase|checkout)\b", low):
        return "updating git"
    if re.search(r"\b(grep|rg|find)\b", low):
        return "searching files"
    if re.search(r"\b(cat|head|tail|sed|less)\b", low):
        return "reading files"
    if re.search(r"\b(sleep|watch)\b", low):
        return "waiting on command"
    return sanitize_line("running %s" % inner, ACTIVITY_CHARS)


def describe_activity_plain(entry, default_machine=""):
    """(plain_words_activity, target_machine) for one streamed entry."""
    machine = readable_machine(default_machine)
    if not isinstance(entry, dict):
        return "thinking", machine
    if str(entry.get("type") or "") not in ("effect", "callback"):
        return "thinking", machine
    command = _entry_text(entry, ("command", "cmd"))
    if command:
        target = detect_command_machine(command, default_machine=machine)
        return describe_command_plain(command), (target or machine)
    summary = _entry_text(entry, ("summary", "description"))
    if summary:
        target = detect_command_machine(summary, default_machine=machine)
        return sanitize_line(summary, ACTIVITY_CHARS), (target or machine)
    tool = _entry_text(entry, ("tool", "tool_name", "step_type"))
    path = _entry_text(entry, ("path", "file_path"))
    low_tool = tool.lower()
    base = os.path.basename(path.rstrip("/")) if path else ""
    if any(k in low_tool for k in ("read", "view")):
        text = ("reading %s" % base) if base else "reading files"
        return sanitize_line(text, ACTIVITY_CHARS), machine
    if any(k in low_tool for k in ("edit", "write", "replace")):
        text = ("editing %s" % base) if base else "editing files"
        return sanitize_line(text, ACTIVITY_CHARS), machine
    if any(k in low_tool for k in ("grep", "glob", "search", "find")):
        return "searching files", machine
    if any(k in low_tool for k in ("command", "bash", "shell", "exec", "run")):
        return "running command", machine
    if base:
        return sanitize_line("working on %s" % base, ACTIVITY_CHARS), machine
    if tool:
        return sanitize_line(tool.replace("_", " "), ACTIVITY_CHARS), machine
    return "running tool", machine


def _entry_parts(entry, default_machine=""):
    """(activity, subagent label, plain_activity, target_machine) of one entry."""
    if not isinstance(entry, dict):
        return "thinking", None, "thinking", readable_machine(default_machine)
    plain, machine = describe_activity_plain(entry, default_machine=default_machine)
    return activity_of(entry), subagent_label(entry), plain, machine


def _entry_snippet(entry):
    """A short sanitized snippet of one entry's reasoning or tool output.

    A live log line that only says ``[step 4] thinking`` tells the human
    nothing; the first few words of what the agent actually wrote (or of what
    its tool printed) is what makes the modal worth opening.
    """
    if not isinstance(entry, dict):
        return ""
    text = _entry_text(entry, SNIPPET_KEYS)
    if not text:
        return ""
    return sanitize_line(text, SNIPPET_CHARS)


def activity_of(entry):
    """What one streamed entry says the agent is doing, in a few words.

    A reasoning entry is ``thinking``; a tool effect or a callback says the
    tool and what it ran on (``bash: fleet-submit``, ``tool: cockpit_server.py``)
    so the panel reports something real instead of a spinner. An entry with no
    tool at all is just ``tool``. The answer is sanitized here, at the point the
    command is read: a token a child put on its own command line never becomes
    the activity the HTTP answer and ``active_turns.json`` carry.
    """
    if not isinstance(entry, dict):
        return "thinking"
    if str(entry.get("type") or "") not in ("effect", "callback"):
        return "thinking"
    tool, detail = _tool_parts(entry)
    name = detail or tool
    if not name:
        return "tool"
    head = (tool or name).split(" ", 1)[0].strip(":").lower()
    prefix = "bash" if head in SHELL_TOOLS else "tool"
    if name == tool and not detail and prefix == "bash":
        return "bash"
    # A named tool is worth naming even when the entry says nothing else.
    return sanitize_line("%s: %s" % (prefix, name), ACTIVITY_CHARS)


def _is_subagent_tool(tool):
    """True when this *tool name* is a subagent's, never when a command is."""
    name = str(tool or "").strip().lower()
    if not name:
        return False
    if name in SUBAGENT_TOOL_NAMES:
        return True
    return any(marker in name for marker in SUBAGENT_TOOL_MARKERS)


def subagent_label(entry):
    """The label of the subagent one streamed entry invokes, or None.

    Only the tool the entry ran counts: a tool whose own name is a subagent's
    (``subagent``, ``invoke_subagent``, ``task_agent``, ...), an entry whose
    ``type`` is ``subagent``, or one that says so with ``subagent: true``. An
    ordinary tool whose command happens to mention a task -- ``bash: curl
    /v1/tasks/1``, ``read test_tasks.py`` -- invokes no agent and gets no row.
    The label is what that agent was asked to do, sanitized, so two different
    subagents stay apart instead of sharing one line.
    """
    if not isinstance(entry, dict):
        return None
    kind = str(entry.get("type") or "")
    if kind not in ("effect", "callback", "subagent"):
        return None
    tool, detail = _tool_parts(entry)
    if not (kind == "subagent" or entry.get("subagent") is True
            or _is_subagent_tool(tool)):
        return None
    label = detail or tool or _entry_snippet(entry)
    if not label:
        return None
    return sanitize_line(label, SUBAGENT_LABEL_CHARS)


def agent_view(entry):
    """The HTTP shape of one agent (no log lines), or None.

    Every agent -- the conversation's own turn, one of its subagents, a queued
    task, a worker or a critic attempt -- answers these fields, so a client
    never has to know which kind it is looking at.
    """
    if not isinstance(entry, dict):
        return None
    view = {
        "id": str(entry.get("id") or ""),
        "role": str(entry.get("role") or "chat"),
        "provider": str(entry.get("provider") or ""),
        "model": str(entry.get("model") or ""),
        "effort": str(entry.get("effort") or ""),
        "machine": readable_machine(entry.get("machine")),
        "status": str(entry.get("status") or "running"),
        "activity": str(entry.get("activity") or ""),
        "steps": _agent_steps(entry.get("steps")),
        "started_at": _agent_time(entry.get("started_at")),
        "finished_at": _agent_time(entry.get("finished_at")),
        "task_id": entry.get("task_id") or None,
        # The short human-readable name the boss gave the task this agent is
        # working on: a chat/boss turn has none, a worker or critic carries the
        # one the queue recorded.
        "short_name": " ".join(str(entry.get("short_name")
                                     or entry.get("title") or "").split()),
    }
    return view


def _agent_steps(value):
    """A step count as a non-negative int, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, int(value))


def _agent_time(value):
    """A timestamp as a float, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _identity_text(entry):
    """``provider/model/effort @ machine`` for one turn entry, blanks dropped."""
    triple = "/".join(part for part in (str(entry.get("provider") or ""),
                                        str(entry.get("model") or ""),
                                        str(entry.get("effort") or "")) if part)
    machine = str(entry.get("machine") or "")
    if triple and machine:
        return "%s @ %s" % (triple, machine)
    return triple or machine or "an unknown provider"


def _identity_field(role, runner, key):
    """One identity field of the turn: the resolved role, else the runner's."""
    if isinstance(role, dict) and role.get(key):
        return str(role[key])
    value = getattr(runner, key, None)
    return "" if value is None else str(value)


def _turn_agent(entry):
    """The agent entry of a conversation's own turn (the board's own fields)."""
    return {
        "id": entry.get("id"),
        "role": entry.get("role"),
        "provider": entry.get("provider"),
        "model": entry.get("model"),
        "effort": entry.get("effort"),
        "machine": entry.get("activity_machine") or entry.get("machine"),
        "status": entry.get("status"),
        "activity": entry.get("activity"),
        "steps": entry.get("step"),
        "started_at": entry.get("started_at"),
        "finished_at": entry.get("finished_at"),
        "task_id": None,
        "short_name": entry.get("short_name") or "",
    }


def _mirror_entry(entry):
    """One turn entry as the on-disk mirror keeps it: without the log rings."""
    copied = {key: value for key, value in entry.items() if key != "log"}
    copied["subagents"] = [
        {key: value for key, value in sub.items() if key != "log"}
        for sub in entry.get("subagents") or [] if isinstance(sub, dict)
    ]
    return copied


def pid_alive(pid):
    """True when ``pid`` names a process that still exists (ours or another
    user's: a permission error means it is alive)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def turn_view(entry):
    """A copy of one active-turn entry, or None (what the HTTP API returns)."""
    if not isinstance(entry, dict):
        return None
    view = {"thinking": bool(entry.get("thinking")),
            "step": int(entry.get("step") or 0),
            "started_at": entry.get("started_at"),
            "updated": entry.get("updated")}
    phase = entry.get("phase")
    if phase:
        view["phase"] = str(phase)
    activity = entry.get("activity_plain") or entry.get("activity")
    if activity:
        view["activity"] = str(activity)
    machine = readable_machine(entry.get("activity_machine") or entry.get("machine"))
    if machine:
        view["machine"] = machine
    since = entry.get("activity_since")
    if since is None:
        since = entry.get("started_at")
    if since is not None:
        view["activity_since"] = since
    return view


class TurnBoard:
    """Live turns, one entry per conversation id:
    ``{"thinking": True, "step": N, "started_at": ts, "updated": ts,
    "phase": "model"|"tool", "pid": owner}`` plus the agent fields the live
    agents panel reads: ``role``, ``provider``, ``model``, ``effort``,
    ``machine``, ``status``, ``activity``, ``finished_at``, the ``subagents``
    the turn spawned and a bounded, sanitized ``log`` ring.

    Every change mirrors the whole board to ``active_turns.json`` (0600,
    atomic replace) so a TUI that leaves the screen and comes back still reads
    an honest live state. An entry is only ever *live* while the server
    process that wrote it runs, so:

    * on load, an entry whose owner pid is gone (or that carries no owner at
      all) is dropped — a crashed server left those, they can never finish;
    * every read drops an entry older than ``stale_after`` too, so a wedged
      turn cannot make the screen say ``thinking...`` for two hours.

    A finished turn moves to a small recent ring instead of vanishing, so a
    screen can fade it out over ``recent_seconds`` and still read its log for
    that long. The ring is memory only: a restart starts from a clean board.
    """

    def __init__(self, path=None, clock=time.time,
                 stale_after=DEFAULT_STALE_TURN_SECONDS,
                 recent_seconds=RECENT_AGENT_SECONDS, machine=None):
        self._lock = threading.Lock()
        self._turns = {}
        self._recent = {}
        self._clock = clock
        self._stale_after = float(stale_after)
        self._recent_seconds = float(recent_seconds)
        self._pid = os.getpid()
        self.path = None if path is None else str(path)
        # The machine every turn of this board runs on, as the panel shows it:
        # the cockpit's own ``--cockpit-host`` when it was started with one,
        # normalized so the kernel's host name never leaks into the panel.
        self.machine = local_machine(machine)
        if self.path:
            self._load()

    # -- reading ----------------------------------------------------------

    def get(self, conversation_id):
        key = str(conversation_id)
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return None
            if self._expired_locked(entry, self._clock()):
                self._turns.pop(key, None)
                self._mirror_locked()
                return None
            return dict(entry)

    def __getitem__(self, conversation_id):
        entry = self.get(conversation_id)
        if entry is None:
            raise KeyError(conversation_id)
        return entry

    def __contains__(self, conversation_id):
        return self.get(conversation_id) is not None

    def snapshot(self):
        """{conversation_id: entry} for every live turn."""
        with self._lock:
            self._expire_locked(self._clock())
            return {key: dict(value) for key, value in self._turns.items()}

    def view(self, conversation_id):
        """The HTTP shape of one turn, or None when the conversation is idle."""
        return turn_view(self.get(conversation_id))

    def agents(self, conversation_id):
        """Every agent of one conversation: its own turn agent, then the
        subagents it spawned, each in the HTTP shape of :func:`agent_view`.

        A turn that finished within ``recent_seconds`` is still listed, with
        its ``finished_at`` set, so the panel can fade it out instead of
        blinking it away; past that window it is gone.
        """
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            self._expire_locked(now)
            self._prune_recent_locked(now)
            entry = self._turns.get(key)
            if entry is None:
                retained = self._recent.get(key)
                entry = retained.get("entry") if retained else None
            if not isinstance(entry, dict):
                return []
            return [view for view in (
                agent_view(_turn_agent(entry)),
                *[agent_view(sub) for sub in entry.get("subagents") or []],
            ) if view is not None]

    def agent(self, conversation_id, agent_id):
        """One agent of one conversation, or None when it is not theirs."""
        wanted = str(agent_id)
        for view in self.agents(conversation_id):
            if view["id"] == wanted:
                return view
        return None

    def agent_log(self, conversation_id, agent_id):
        """The bounded, sanitized log lines of one agent ([] when unknown).

        The turn's own log is the stream it produced; a subagent has its own
        lines, so two agents of the same turn never read alike.
        """
        key = str(conversation_id)
        wanted = str(agent_id)
        now = self._clock()
        with self._lock:
            self._expire_locked(now)
            self._prune_recent_locked(now)
            entry = self._turns.get(key)
            if entry is None:
                retained = self._recent.get(key)
                entry = retained.get("entry") if retained else None
            if not isinstance(entry, dict):
                return []
            if wanted == turn_agent_id(key):
                return list(entry.get("log") or [])
            for sub in entry.get("subagents") or []:
                if isinstance(sub, dict) and str(sub.get("id")) == wanted:
                    return list(sub.get("log") or [])
            return []

    # -- writing ----------------------------------------------------------

    def start(self, conversation_id, phase="model", role=None, provider=None,
              model=None, effort=None, machine=None, short_name=None):
        """Mark a turn live at step 0, with the identity that runs it."""
        now = self._clock()
        key = str(conversation_id)
        host = readable_machine(machine) or self.machine
        name = " ".join(str(short_name or "").split())[:80]
        with self._lock:
            # A conversation that starts again is live again: a stale finished
            # entry for the same id must not shadow it.
            self._recent.pop(key, None)
            entry = {
                "thinking": True, "step": 0, "started_at": now, "updated": now,
                "phase": phase or "model", "pid": self._pid,
                "id": turn_agent_id(key),
                "role": str(role or "chat"),
                "provider": str(provider or ""),
                "model": str(model or ""),
                "effort": str(effort or ""),
                # The board's own machine when the caller names none: the
                # cockpit's host, normalized, never the kernel's host name.
                "machine": host,
                "activity_machine": host,
                "activity_since": now,
                "activity_plain": "thinking",
                "short_name": name,
                "status": "running",
                "activity": "thinking",
                "finished_at": None,
                "subagents": [],
                "log": [],
            }
            self._turns[key] = entry
            self._log_locked(entry, "started (%s)" % _identity_text(entry))
            self._mirror_locked()

    def advance(self, conversation_id, step, phase=None, activity=None):
        """Move the live step counter forward (never backwards)."""
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return
            self._advance_locked(entry, step, phase, activity, now)
            self._mirror_locked()

    def note_entry(self, conversation_id, entry):
        """Learn one streamed entry of the running turn.

        The agent's activity becomes what the entry says it is doing, any
        subagent the entry invokes gets (or continues) its own agent line, and
        one bounded, sanitized log line records it. An entry that arrives after
        the turn finished is ignored: it cannot belong to it. The activity is
        sanitized before it is stored, so a command carrying a token never
        reaches the HTTP answer or the on-disk mirror through this field.
        """
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            turn = self._turns.get(key)
            if turn is None:
                return
            activity, label, plain, machine = _entry_parts(
                entry, default_machine=turn.get("machine") or self.machine)
            self._note_locked(key, turn, entry, activity, label, now,
                              plain=plain, machine=machine)
            self._mirror_locked()

    def note_step(self, conversation_id, step, entry=None, phase=None):
        """One streamed step of a running turn: its counter *and* what the entry
        says, under one lock and one atomic mirror write.

        The engine sees both halves of a step at once, so writing them apart
        would rewrite ``active_turns.json`` twice per step for no reason.
        """
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            turn = self._turns.get(key)
            if turn is None:
                return
            activity, label, plain, machine = _entry_parts(
                entry, default_machine=turn.get("machine") or self.machine)
            self._advance_locked(turn, step, phase, None, now)
            self._note_locked(key, turn, entry, activity, label, now,
                              plain=plain, machine=machine)
            self._mirror_locked()

    def set_activity(self, conversation_id, activity):
        """Say what the turn is doing right now (``waiting for confirm``)."""
        key = str(conversation_id)
        text = sanitize_line(activity, ACTIVITY_CHARS)
        if not text:
            return
        now = self._clock()
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return
            if entry.get("activity_plain") != text:
                entry["activity_since"] = now
            entry["activity"] = text
            entry["activity_plain"] = text
            entry["updated"] = now
            self._mirror_locked()

    def update_identity(self, conversation_id, provider=None, model=None,
                        effort=None):
        """Correct who is answering: a fallback switched provider mid-turn.

        An effort that is not supplied is cleared when the provider or model
        changes: the old effort belonged to the provider that is no longer
        answering, and showing it would be a lie.
        """
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return
            changed = False
            for name, value in (("provider", provider), ("model", model),
                                ("effort", effort)):
                if value is None:
                    continue
                entry[name] = str(value)
                changed = True
            if not changed:
                return
            if effort is None:
                entry["effort"] = ""
            entry["updated"] = now
            self._log_locked(entry, "now running on %s" % _identity_text(entry))
            self._mirror_locked()

    def add_log(self, conversation_id, line, agent_id=None):
        """Append one line to the turn's (or one subagent's) bounded log.

        The log ring is memory only -- the on-disk mirror never carries it --
        so appending a line does not rewrite that file.
        """
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return
            target = entry
            if agent_id is not None and str(agent_id) != turn_agent_id(key):
                for sub in entry.get("subagents") or []:
                    if isinstance(sub, dict) and str(sub.get("id")) == str(agent_id):
                        target = sub
                        break
                else:
                    return
            self._log_locked(target, line)
            entry["updated"] = now

    def finish(self, conversation_id, status="done"):
        """End the turn: it becomes idle, and its agent entry (with its
        subagents and their logs) moves to the recent ring for the fade."""
        now = self._clock()
        key = str(conversation_id)
        with self._lock:
            entry = self._turns.pop(key, None)
            if entry is None:
                return
            outcome = ("failed" if str(status) == "failed"
                       else "stopped" if str(status) == "stopped" else "done")
            entry["thinking"] = False
            entry["status"] = outcome
            entry["activity"] = outcome
            entry["updated"] = now
            entry["finished_at"] = now
            for sub in entry.get("subagents") or []:
                if not isinstance(sub, dict):
                    continue
                sub["status"] = outcome
                sub["finished_at"] = now
            self._log_locked(entry, outcome)
            self._recent[key] = {"entry": entry,
                                 "expires_at": now + self._recent_seconds}
            self._prune_recent_locked(now)
            self._mirror_locked()

    # -- the recent ring ---------------------------------------------------

    def _prune_recent_locked(self, now):
        """Drop finished turns past their life and the oldest beyond the cap."""
        for key in [key for key, held in self._recent.items()
                    if now >= held.get("expires_at", 0.0)]:
            self._recent.pop(key, None)
        while len(self._recent) > RECENT_AGENTS_MAX:
            oldest = min(self._recent,
                         key=lambda key: _agent_time(
                             (self._recent[key].get("entry") or {}).get("finished_at")) or 0.0)
            self._recent.pop(oldest, None)

    def _bump_subagent_locked(self, key, turn, label, activity, now):
        """Give a subagent its own agent entry, or move the one it already has."""
        subs = turn.setdefault("subagents", [])
        marker = "subagent: %s" % label
        for sub in subs:
            if isinstance(sub, dict) and sub.get("activity") == marker:
                sub["steps"] = int(sub.get("steps") or 0) + 1
                sub["updated"] = now
                self._log_locked(sub, "[step %d] %s"
                                 % (int(turn.get("step") or 0), activity))
                return
        if len(subs) >= SUBAGENTS_MAX:
            return
        sub = {
            "id": subagent_agent_id(key, len(subs) + 1),
            "role": "subagent",
            "provider": str(turn.get("provider") or ""),
            "model": str(turn.get("model") or ""),
            "effort": str(turn.get("effort") or ""),
            "machine": str(turn.get("activity_machine") or turn.get("machine") or ""),
            "status": "running",
            "activity": marker,
            "short_name": label,
            "steps": 1,
            "started_at": now,
            "updated": now,
            "finished_at": None,
            "log": [],
        }
        subs.append(sub)
        self._log_locked(sub, "started (%s)" % label)

    @staticmethod
    def _advance_locked(entry, step, phase, activity, now):
        """The counter half of one step (caller holds the lock)."""
        entry["step"] = max(int(entry.get("step") or 0), int(step))
        entry["thinking"] = True
        entry["updated"] = now
        if phase:
            entry["phase"] = str(phase)
        if activity:
            clean = sanitize_line(activity, ACTIVITY_CHARS)
            if clean:
                entry["activity"] = clean

    def _note_locked(self, key, turn, entry, activity, label, now,
                     plain=None, machine=None):
        """The activity half of one step (caller holds the lock).

        The activity is already sanitized (``activity_of`` does that), and it
        is sanitized once more here: this is the field the HTTP answer and the
        mirror both read, so it is the one that must never carry a secret.
        """
        clean_activity = sanitize_line(activity, ACTIVITY_CHARS) or "thinking"
        clean_plain = sanitize_line(plain or clean_activity, ACTIVITY_CHARS) or "thinking"
        clean_machine = readable_machine(machine) or str(turn.get("machine") or "")
        if (clean_plain != turn.get("activity_plain")
                or clean_machine != turn.get("activity_machine")):
            turn["activity_since"] = now
        turn["activity"] = clean_activity
        turn["activity_plain"] = clean_plain
        turn["activity_machine"] = clean_machine
        turn["updated"] = now
        if label:
            self._bump_subagent_locked(key, turn, label, turn["activity"], now)
        snippet = _entry_snippet(entry)
        line = "[step %d] %s" % (int(turn.get("step") or 0), turn["activity"])
        self._log_locked(turn, "%s: %s" % (line, snippet) if snippet else line)

    @staticmethod
    def _log_locked(entry, line):
        """Append one sanitized line to an entry's ring (bounded, no secrets)."""
        clean = sanitize_line(line, AGENT_LOG_CHARS)
        if not clean:
            return
        ring = entry.setdefault("log", [])
        ring.append(clean)
        if len(ring) > AGENT_LOG_LINES:
            del ring[:len(ring) - AGENT_LOG_LINES]

    # -- persistence ------------------------------------------------------

    def _expired_locked(self, entry, now):
        """True when one entry is past its life: its turn cannot still run."""
        updated = entry.get("updated")
        if isinstance(updated, bool) or not isinstance(updated, (int, float)):
            return True
        return now - float(updated) > self._stale_after

    def _expire_locked(self, now):
        """Drop every entry past ``stale_after``; True when one was dropped."""
        stale = [key for key, entry in self._turns.items()
                 if self._expired_locked(entry, now)]
        for key in stale:
            self._turns.pop(key, None)
        if stale:
            self._mirror_locked()
        return bool(stale)

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, UnicodeDecodeError, ValueError):
            return
        turns = doc.get("turns") if isinstance(doc, dict) else None
        if not isinstance(turns, dict):
            return
        now = self._clock()
        kept = {}
        for key, entry in turns.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            updated = entry.get("updated")
            if isinstance(updated, bool) or not isinstance(updated, (int, float)):
                continue
            if now - float(updated) > self._stale_after:
                # Orphaned: whatever owned this turn is gone.
                continue
            owner = entry.get("pid")
            if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
                # No owner recorded (an older server): nothing can finish it.
                continue
            if owner != self._pid and not pid_alive(owner):
                # The server process that owned this turn is dead, so its
                # worker thread died with it: the turn can never finish.
                continue
            started = entry.get("started_at")
            if isinstance(started, bool) or not isinstance(started, (int, float)):
                started = updated
            step = entry.get("step")
            if isinstance(step, bool) or not isinstance(step, (int, float)):
                step = 0
            phase = entry.get("phase")
            kept[key] = {
                "thinking": True, "step": int(step),
                "started_at": float(started), "updated": float(updated),
                "phase": str(phase) if phase else "model",
                "pid": int(owner),
                # The agent fields survive a restart so the panel shows the
                # same identity it showed before; the log ring and the
                # subagents are live state only and start empty again.
                "id": turn_agent_id(key),
                "role": str(entry.get("role") or "chat"),
                "provider": str(entry.get("provider") or ""),
                "model": str(entry.get("model") or ""),
                "effort": str(entry.get("effort") or ""),
                "machine": str(entry.get("machine") or ""),
                "activity_machine": str(entry.get("activity_machine") or entry.get("machine") or ""),
                "activity_since": _agent_time(entry.get("activity_since")) or float(started),
                "activity_plain": str(entry.get("activity_plain") or entry.get("activity") or "thinking"),
                "short_name": str(entry.get("short_name") or ""),
                "status": "running",
                "activity": str(entry.get("activity") or "thinking"),
                "finished_at": None,
                "subagents": [],
                "log": [],
            }
        with self._lock:
            self._turns.update(kept)
            # Rewrite without the dropped entries: a stale line must not
            # survive a restart just because nobody finished it.
            if len(kept) != len(turns):
                self._mirror_locked()

    def _mirror_locked(self):
        if not self.path:
            return
        # The mirror is the live board, never the logs: a line ring is a screen
        # convenience, and a growing file on every step would be a poor trade.
        payload = {"turns": {key: _mirror_entry(value)
                             for key, value in self._turns.items()}}
        try:
            atomic_write_bytes(self.path, json.dumps(payload).encode("utf-8"))
        except OSError:
            # The board is a convenience mirror; an unwritable home must not
            # break the turn that is running.
            pass


class TurnRun:
    """What one finished user message produced: the stored assistant message,
    the session ids it used, and the session rollovers it made."""

    def __init__(self, message, session_ids, sessions_used, iterations, rollovers,
                 stop_kind="", review_failed=False, review_detail="",
                 limit_reason=""):
        self.message = message
        self.session_ids = list(session_ids)
        self.sessions_used = int(sessions_used)
        self.iterations = int(iterations)
        self.rollovers = int(rollovers)
        self.stop_kind = str(stop_kind or "")
        self.review_failed = bool(review_failed)
        self.review_detail = str(review_detail or "")
        self.limit_reason = str(limit_reason or "")


def multi_repos(project):
    """The repository list of a multi-repo project, or None.

    None for a single-repo project (and for a record written before a project
    could hold several), so the header of such a project is built exactly as it
    always was: one repository and its branch.
    """
    repos = project_repos(project)
    return repos if len(repos) > 1 else None


#: Default diff char budget when a reviewer model's context window is unknown.
CHAT_REVIEW_DIFF_CHARS = 400000
#: Conservative chars-per-token budget factor (~2 chars/token leaves 35-45% of
#: the model's context window for instructions, thinking, and the reply).
CHAT_REVIEW_CHARS_PER_TOKEN = 2
#: Minimum and maximum per-request diff character budgets for stdin/file CLIs.
CHAT_REVIEW_MIN_CHARS = 128000
CHAT_REVIEW_MAX_CHARS = 1500000
#: Per-request diff cap for ``agy -p`` (prompt passed as one argv string, so it
#: must stay safely below Linux's 128 KiB MAX_ARG_STRLEN).
AGY_REVIEW_MAX_CHARS = 100000
#: Wall-clock timeout (seconds) for an automated cross-model code review call.
CHAT_REVIEW_TIMEOUT = 600
#: Context-length error markers that trigger automatic file-chunked review.
_CONTEXT_LIMIT_MARKERS = (
    "prompt is too long",
    "context length exceeded",
    "maximum context length",
    "too many tokens",
    "exceeds the context window",
    "context window",
    "input is too long",
    "request too large",
)
#: Providers supported for automated tool-free/read-only code review.
_REVIEW_PROVIDERS = ("claude", "vibe", "antigravity")


def _untracked_files(repo):
    """Return sorted relative paths of untracked non-symlink files inside ``repo``."""
    real_repo = os.path.realpath(repo)
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if proc.returncode != 0:
        return None, None
    raw = proc.stdout or b""
    untracked = []
    idx = 0
    parts = raw.split(b"\x00")
    while idx < len(parts):
        item = parts[idx]
        idx += 1
        if len(item) < 4:
            continue
        code = item[:2]
        path_bytes = item[3:]
        if code.startswith((b"R", b"C")) or code.endswith((b"R", b"C")):
            # Renames/copies emit an extra NUL-terminated source path.
            idx += 1
        if code == b"??":
            rel = path_bytes.decode("utf-8", "replace")
            full = os.path.join(repo, rel)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            real_full = os.path.realpath(full)
            if not (real_full == real_repo or real_full.startswith(real_repo + os.sep)):
                continue
            untracked.append(rel)
    return raw, sorted(untracked)


#: A full 40-character commit/tree sha.
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _git_stdout(repo, args, timeout=15):
    """Stripped stdout of one git argv in ``repo``; ``""`` when it fails."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo] + list(args),
            capture_output=True, text=True, errors="replace",
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def remote_commit_shas(repo):
    """Every commit a remote tracking ref of ``repo`` points at, deduplicated.

    ONLY ``refs/remotes/*`` is read: local branches (``refs/heads/*``) are
    never consulted, so a local branch can never hide unpushed local commits
    from a review. A symbolic ref that no longer resolves and a ref that does
    not point at a commit are both skipped.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "for-each-ref",
             "--format=%(objecttype) %(objectname)", "refs/remotes/"],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    # A dangling ``refs/remotes/<remote>/HEAD`` makes ``for-each-ref`` exit
    # non-zero, but the refs it could read are still listed: use them rather
    # than losing the base because of one broken symbolic ref.
    shas = []
    seen = set()
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] != "commit":
            continue
        sha = parts[1].strip().lower()
        if _SHA_RE.match(sha) and sha not in seen:
            seen.add(sha)
            shas.append(sha)
    return shas


#: The remotes whose default branch may serve as an automatic review base.
#: A fork's ``origin`` is the user's own fork and ``upstream`` the project it
#: forked, so one of the two always holds the integration branch.
_INTEGRATION_REMOTES = ("origin", "upstream")

#: The branch names tried, in order, for an integration remote's default.
_INTEGRATION_BRANCHES = ("main", "master")


def integration_remote_commit_shas(repo):
    """The commits of the trusted INTEGRATION branches of ``repo``, in order.

    Only ``origin`` and ``upstream`` are read, and only each one's ``main``,
    ``master`` or -- when neither exists -- the branch its
    ``refs/remotes/<remote>/HEAD`` points at. A pushed feature branch
    (``origin/feature``, ``origin/x``) is never an automatic review base: it
    would hide every commit behind it from the reviewer, and an unknown remote
    is not trusted either. Deduplicated, order preserved.
    """
    shas = []
    seen = set()
    for remote in _INTEGRATION_REMOTES:
        found = []
        for branch in _INTEGRATION_BRANCHES:
            out = _git_stdout(repo, [
                "rev-parse", "--verify", "--quiet",
                "refs/remotes/%s/%s^{commit}" % (remote, branch),
            ]).lower()
            if _SHA_RE.match(out):
                found.append(out)
        if not found:
            # No main and no master: the remote's own default branch, whatever
            # it is called, is its integration branch.
            target = _git_stdout(repo, [
                "symbolic-ref", "--quiet", "refs/remotes/%s/HEAD" % remote,
            ])
            if target.startswith("refs/remotes/%s/" % remote):
                out = _git_stdout(repo, [
                    "rev-parse", "--verify", "--quiet", "%s^{commit}" % target,
                ]).lower()
                if _SHA_RE.match(out):
                    found.append(out)
        for sha in found:
            if sha not in seen:
                seen.add(sha)
                shas.append(sha)
    return shas


def _is_ancestor_commit(repo, ancestor, descendant):
    """Whether ``ancestor`` is an ancestor of (or equal to) ``descendant``."""
    if not _SHA_RE.match(str(ancestor or "")) or not _SHA_RE.match(str(descendant or "")):
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _commit_distance(repo, base, tip):
    """How many commits sit in ``base..tip``; ``None`` when git cannot say."""
    out = _git_stdout(repo, ["rev-list", "--count", "%s..%s" % (base, tip)])
    try:
        return int(out)
    except (TypeError, ValueError):
        return None


def resolve_commit_review_base(repo, full_sha, explicit_base=None):
    """The ref a review of ``full_sha`` should be diffed against.

    ``explicit_base`` is resolved with ``^{commit}`` exactly as a caller that
    names a base always did. Otherwise the base is the CLOSEST integration
    remote branch ancestor of ``full_sha``: in a fork, ``origin/main`` is the
    user's own fork (often hundreds of commits behind ``upstream/main``), so a
    merge-base with ``origin/main`` alone would pull other people's upstream
    commits into the review. Only ``origin`` and ``upstream`` default branches
    count: a pushed feature branch would hide the commits behind it.
    ``full_sha`` itself is never returned -- a commit that is already pushed is
    reviewed against its own parent.

    Returns ``""`` when nothing resolves.
    """
    if explicit_base:
        out = _git_stdout(repo, ["rev-parse", "%s^{commit}" % explicit_base]).lower()
        return out if _SHA_RE.match(out) else ""
    target = str(full_sha or "").strip().lower()
    best = ""
    best_distance = None
    for rsha in integration_remote_commit_shas(repo):
        mb = _git_stdout(repo, ["merge-base", rsha, target]).lower()
        if not _SHA_RE.match(mb):
            continue
        if mb == target:
            # Already contained in an integration ref: return "" so callers fall
            # back to full_sha^ rather than diffing against another, staler ref.
            return ""
        distance = _commit_distance(repo, mb, target)
        if distance is None:
            continue
        if best_distance is None or distance < best_distance:
            best, best_distance = mb, distance
    return best


def _pre_turn_remote_shas(before_baseline):
    """The remote tracking commits a turn's baseline recorded BEFORE it ran.

    Only such a commit may become a turn's review base: a commit created and
    pushed (or written to ``refs/remotes/*``) DURING the turn is the job's own
    work, and using it as the base would hide it from the reviewer. An empty
    list fails closed: the base then stays on the turn's own baseline.
    """
    if not isinstance(before_baseline, dict):
        return []
    shas = []
    seen = set()
    for raw in before_baseline.get("remote_shas") or ():
        sha = str(raw or "").strip().lower()
        if _SHA_RE.match(sha) and sha not in seen:
            seen.add(sha)
            shas.append(sha)
    return shas


def _effective_turn_review_base(repo, before_baseline):
    """The ref one chat turn's own work should be diffed against.

    Starts from the turn's own baseline. When the workspace was checked out or
    fast-forwarded onto a NEWER remote commit during the turn, the base moves
    to the closest remote commit between the baseline and ``HEAD``, so the
    diff holds only the job's own work instead of every remote commit that
    arrived with the checkout. A clean move of ``HEAD`` onto a remote commit
    leaves the job's edits (uncommitted or untracked) to be diffed against
    that commit. Local branches are never used as a base.

    Only the remote commits the baseline recorded BEFORE the turn started are
    candidates: a commit this turn pushed, or wrote to ``refs/remotes/*``,
    must never become its own review base.
    """
    if isinstance(before_baseline, dict):
        before_head = str(before_baseline.get("head") or "").strip().lower()
        before_ref = str(before_baseline.get("base_ref") or before_head).strip().lower()
    else:
        before_head = str(before_baseline or "").strip().lower()
        before_ref = before_head
    if not before_head or not before_ref:
        return before_ref or before_head or "HEAD"
    cur_head = _git_stdout(repo, ["rev-parse", "HEAD"]).lower()
    if not _SHA_RE.match(cur_head) or cur_head == before_head:
        return before_ref
    remotes = _pre_turn_remote_shas(before_baseline)
    if not remotes:
        return before_ref
    if cur_head in set(remotes):
        # A clean ``pull --ff-only`` or ``checkout upstream/main``: nothing of
        # the job's own is committed, so its edits are what sits on top.
        return cur_head
    before_is_ancestor = _is_ancestor_commit(repo, before_head, cur_head)
    best = ""
    best_distance = None
    for rsha in remotes:
        if not _is_ancestor_commit(repo, rsha, cur_head):
            continue
        if before_is_ancestor and not _is_ancestor_commit(repo, before_head, rsha):
            # Not between the baseline and HEAD, so not what this turn added.
            continue
        if rsha == before_head:
            continue
        distance = _commit_distance(repo, rsha, cur_head)
        if distance is None:
            continue
        if best_distance is None or distance < best_distance:
            best, best_distance = rsha, distance
    return best or before_ref


def _remote_only_head_move(repo, before_baseline):
    """Whether this turn's only change is ``HEAD`` moving onto a remote commit.

    A clean ``git pull --ff-only origin/main`` or ``git checkout upstream/main``
    is not code the job wrote. With no working-tree edit against ``HEAD`` and
    no new or modified untracked file since the baseline, there is nothing of
    the job's own to review.

    ``HEAD`` counts as a remote commit only when the pre-turn baseline already
    listed it: a commit the turn created and then pushed satisfies the clean
    tree test too, and must still be reviewed.
    """
    if isinstance(before_baseline, dict):
        before_head = str(before_baseline.get("head") or "").strip().lower()
        prior_untracked = dict(before_baseline.get("untracked_hashes") or {})
    else:
        before_head = str(before_baseline or "").strip().lower()
        prior_untracked = {}
    if not _SHA_RE.match(before_head):
        return False
    cur_head = _git_stdout(repo, ["rev-parse", "HEAD"]).lower()
    if not _SHA_RE.match(cur_head) or cur_head == before_head:
        return False
    if cur_head not in set(_pre_turn_remote_shas(before_baseline)):
        return False
    try:
        diff_proc = subprocess.run(
            ["git", "-C", repo, "diff", "--quiet", cur_head],
            capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if diff_proc.returncode != 0:
        # Differences (1) or a git failure (>1): review rather than skip.
        return False
    status_raw, untracked = _untracked_files(repo)
    if status_raw is None:
        return False
    for rel in untracked:
        try:
            with open(os.path.join(repo, rel), "rb") as fh:
                file_hash = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            return False
        if prior_untracked.get(rel) != file_hash:
            return False
    return True


def repo_code_signature(repo):
    """Snapshot a git repo's HEAD, pre-existing tracked baseline, untracked
    file hashes, and the remote tracking commits it holds right now.

    ``remote_shas`` is deliberately kept OUT of ``sig``: a no-op ``git fetch``
    that leaves HEAD and the working tree alone is not a code change. It is
    recorded so a later turn can tell a remote commit that already existed
    from one the turn itself pushed.
    """
    if not repo or not os.path.isdir(repo):
        return None
    try:
        head_proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "HEAD"],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
        if head_proc.returncode != 0:
            return None
        head = head_proc.stdout.strip()
        diff_proc = subprocess.run(
            ["git", "-C", repo, "diff", "HEAD"],
            capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
        )
        if diff_proc.returncode != 0:
            return None
        # Capture pre-existing dirty tracked state as a dangling commit object
        # (never modifies working tree or stash list) so earlier uncommitted
        # work is not reviewed as the chat's own edits.
        stash_proc = subprocess.run(
            ["git", "-C", repo, "stash", "create"],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
        base_ref = (stash_proc.stdout.strip()
                    if stash_proc.returncode == 0 and stash_proc.stdout.strip()
                    else head)
    except (OSError, subprocess.SubprocessError):
        return None
    status_raw, untracked = _untracked_files(repo)
    if status_raw is None:
        return None
    # Taken BEFORE the turn can push or move refs/remotes/*: this is the only
    # set of remote commits a later review may use as a base.
    remote_shas = list(remote_commit_shas(repo))
    hasher = hashlib.sha256()
    hasher.update(head.encode("utf-8", "replace"))
    hasher.update(b"\x00")
    hasher.update(status_raw)
    hasher.update(b"\x00")
    hasher.update(diff_proc.stdout or b"")
    untracked_hashes = {}
    for rel in untracked:
        full = os.path.join(repo, rel)
        # The whole file, in bounded chunks: an edit anywhere in it -- past any
        # prefix, at any size -- has to change the signature, or the review gate
        # would miss it.
        file_hasher = hashlib.sha256()
        size = 0
        try:
            with open(full, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    file_hasher.update(chunk)
        except OSError:
            return None
        file_hash = file_hasher.hexdigest()
        untracked_hashes[rel] = file_hash
        hasher.update(b"\x00U:")
        hasher.update(rel.encode("utf-8", "replace"))
        hasher.update(b"\x00")
        hasher.update(str(size).encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(file_hash.encode("utf-8"))
    if not status_raw:
        tree_sha = ""
        try:
            tp = subprocess.run(
                ["git", "-C", repo, "rev-parse", "HEAD^{tree}"],
                capture_output=True, text=True, errors="replace",
                timeout=15, stdin=subprocess.DEVNULL,
            )
            if tp.returncode == 0:
                tree_sha = tp.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        _h, tree_sha, _c = repo_head_and_tree(repo)
    return {
        "head": head,
        "base_ref": base_ref,
        "tree": tree_sha,
        "sig": hasher.hexdigest(),
        "untracked_hashes": untracked_hashes,
        "remote_shas": remote_shas,
    }


def _extract_diff_path(header_line):
    """Extract the destination path from a ``diff --git a/... b/...`` header."""
    text = str(header_line or "").strip()
    if not text.startswith("diff --git "):
        return "unknown"
    rest = text[len("diff --git "):]
    idx = rest.find(" b/")
    if idx != -1:
        return rest[idx + 3:].strip().strip('"')
    parts = rest.split()
    if len(parts) >= 2:
        p = parts[-1].strip('"')
        return p[2:] if p.startswith("b/") else p
    return "unknown"


def _split_unified_diff_by_file(diff_text):
    """Split ``git diff`` output into ``[(rel_path, section_text), ...]``.

    In unified git diff format, content lines always begin with ``' '``,
    ``'+'``, ``'-'``, ``'\\\\'``, or ``'@@'``; only true file headers begin at
    column 0 with ``diff --git ``.
    """
    if not diff_text:
        return []
    sections = []
    cur_lines = []
    cur_path = None
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur_lines:
                sections.append((cur_path or "unknown", "".join(cur_lines)))
            cur_lines = [line]
            cur_path = _extract_diff_path(line)
        else:
            if cur_lines or line.strip():
                cur_lines.append(line)
    if cur_lines:
        sections.append((cur_path or "unknown", "".join(cur_lines)))
    return sections


def repo_head_and_tree(repo):
    """Return ``(head_sha, tree_sha, is_clean)`` for ``repo``.

    When the working tree is clean, ``tree_sha`` is ``HEAD^{tree}``. When
    there are uncommitted edits or untracked files, computes the exact git tree
    SHA that ``git add -A && git commit`` would produce using a temporary
    ``GIT_INDEX_FILE`` so the repository's real index is never modified.
    Returns ``("", "", False)`` on git failure.
    """
    if not repo or not os.path.isdir(repo):
        return "", "", False
    try:
        head_proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "HEAD^{commit}", "HEAD^{tree}"],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
        if head_proc.returncode != 0:
            return "", "", False
        lines = [l.strip() for l in head_proc.stdout.splitlines() if l.strip()]
        if len(lines) < 2:
            return "", "", False
        head_sha, head_tree = lines[0], lines[1]
        status_proc = subprocess.run(
            ["git", "-C", repo, "status", "--porcelain=v1", "--untracked-files=all"],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
        if status_proc.returncode != 0:
            return "", "", False
        if not status_proc.stdout.strip():
            return head_sha, head_tree, True
        import tempfile as _tf
        with _tf.TemporaryDirectory(prefix="fleet-tree-") as tmpdir:
            tmp_index = os.path.join(tmpdir, "index")
            env = dict(os.environ)
            env["GIT_INDEX_FILE"] = tmp_index
            read_p = subprocess.run(
                ["git", "-C", repo, "read-tree", "HEAD"],
                capture_output=True, text=True, errors="replace",
                env=env, timeout=15, stdin=subprocess.DEVNULL,
            )
            if read_p.returncode != 0:
                return "", "", False
            add_p = subprocess.run(
                ["git", "-C", repo, "add", "-A"],
                capture_output=True, text=True, errors="replace",
                env=env, timeout=20, stdin=subprocess.DEVNULL,
            )
            if add_p.returncode != 0:
                return "", "", False
            write_p = subprocess.run(
                ["git", "-C", repo, "write-tree"],
                capture_output=True, text=True, errors="replace",
                env=env, timeout=15, stdin=subprocess.DEVNULL,
            )
            if write_p.returncode != 0:
                return "", "", False
            return head_sha, write_p.stdout.strip(), False
    except (OSError, subprocess.SubprocessError):
        return "", "", False


def repo_diff_files_for_review(repo, before_baseline, end_ref=None):
    """Collect redacted per-file diffs ``[(rel_path, diff_text), ...]`` with no
    truncation.

    When ``end_ref`` is given, diffs the committed range ``<ref>..<end_ref>``
    only (never untracked files). Otherwise diffs working tree since
    ``before_baseline`` plus newly added/modified untracked files.
    Returns ``(file_entries, error)``.
    """
    if isinstance(before_baseline, dict):
        ref = before_baseline.get("base_ref") or before_baseline.get("head") or "HEAD"
        prior_untracked = dict(before_baseline.get("untracked_hashes") or {})
    else:
        ref = str(before_baseline or "HEAD")
        prior_untracked = {}
    if end_ref is None:
        # A turn that checked out or fast-forwarded onto a newer remote commit
        # is diffed against that commit, not against the stale baseline.
        ref = _effective_turn_review_base(repo, before_baseline) or ref
    diff_args = (["git", "-C", repo, "diff", "%s..%s" % (ref, end_ref)]
                 if end_ref else ["git", "-C", repo, "diff", ref])
    try:
        diff_proc = subprocess.run(
            diff_args,
            capture_output=True, text=True, errors="replace",
            timeout=30, stdin=subprocess.DEVNULL,
        )
        if diff_proc.returncode != 0:
            return [], "git diff failed"
    except (OSError, subprocess.SubprocessError) as exc:
        return [], "git diff error (%s)" % type(exc).__name__
    entries = []
    if diff_proc.stdout.strip():
        for rel, section in _split_unified_diff_by_file(diff_proc.stdout):
            entries.append((rel, redact(section)))
    if end_ref is None:
        status_raw, untracked = _untracked_files(repo)
        if status_raw is None:
            return [], "git status failed"
        for rel in untracked:
            full = os.path.join(repo, rel)
            try:
                with open(full, "rb") as fh:
                    raw_bytes = fh.read()
            except OSError:
                return [], "unreadable new file %s" % rel
            file_hash = hashlib.sha256(raw_bytes).hexdigest()
            if rel in prior_untracked and prior_untracked[rel] == file_hash:
                # Pre-existing untracked file untouched by this chat turn.
                continue
            body = raw_bytes.decode("utf-8", "replace")
            entries.append((rel, redact("=== NEW FILE: %s ===\n%s" % (rel, body))))
    return entries, ""


def repo_diff_for_review(repo, before_baseline, max_chars=CHAT_REVIEW_DIFF_CHARS,
                         end_ref=None):
    """Collect redacted git diff + newly added/modified untracked files since ``before_baseline``.

    Returns ``(diff_text, truncated, error)``. Never silently succeeds on git
    failure.
    """
    entries, err = repo_diff_files_for_review(repo, before_baseline, end_ref=end_ref)
    if err:
        return "", False, err
    combined = "\n".join(text for _rel, text in entries)
    truncated = False
    if max_chars is not None and len(combined) > max_chars:
        truncated = True
        combined = combined[:max_chars] + "\n[...diff truncated...]"
    return combined, truncated, ""


def _model_family(provider, model):
    """Normalize model aliases across providers so ``antigravity/sonnet`` matches ``claude/sonnet``."""
    mod = str(model or "").strip().lower()
    for fam in ("opus", "sonnet", "haiku", "mistral", "deepseek", "gemini", "codex", "gpt", "glm"):
        if fam in mod:
            return fam
    for gem_alias in ("neon", "carbon", "hydrogen"):
        if gem_alias in mod:
            return "gemini"
    prov = canonical_provider(str(provider or "").strip().lower())
    return "%s/%s" % (prov, mod) if mod else prov


def review_diff_budget(reviewer, catalog=None):
    """Return the realistic diff character budget for ``reviewer`` derived from
    the model's real ``context_window`` in ``fleet_ai_config``."""
    prov = canonical_provider(str((reviewer or {}).get("provider") or "").strip().lower())
    model = str((reviewer or {}).get("model") or "").strip()
    cat = catalog if catalog is not None else load_catalog()
    ctx = context_window(cat, prov, model)
    budget = int(ctx * CHAT_REVIEW_CHARS_PER_TOKEN)
    budget = max(CHAT_REVIEW_MIN_CHARS, min(CHAT_REVIEW_MAX_CHARS, budget))
    if prov == "antigravity":
        budget = min(budget, AGY_REVIEW_MAX_CHARS)
    return budget


def pick_reviewers(writer_role, critic_role=None, catalog=None, extra_writers=None):
    """Return an ordered fallback list of read-only/tool-free reviewers from
    different model families than ``writer_role`` and any ``extra_writers``
    (never a writer's own model family).

    Starts with the configured ``critic_role`` (if runnable and a different
    family), then Claude (sonnet, opus), then Mistral/Vibe (mistral-large-4-0,
    deepseek-v4-1-flash-1017, zai-glm-5-3), then Antigravity (Gemini Neon).
    """
    excluded_fams = set()
    excluded_pairs = set()

    def _add_writer(w):
        if isinstance(w, dict):
            wp = canonical_provider(str(w.get("provider") or "").strip().lower())
            wm = str(w.get("model") or "").strip()
        elif isinstance(w, str) and w.strip():
            txt = w.strip()
            if "/" in txt:
                wp_raw, wm = txt.split("/", 1)
                wp = canonical_provider(wp_raw.strip().lower())
                wm = wm.strip()
            else:
                wp, wm = "", txt
        else:
            return
        fam = _model_family(wp, wm)
        if fam:
            excluded_fams.add(fam)
        if wp and wm:
            excluded_pairs.add((wp, wm.lower()))

    _add_writer(writer_role)
    for ew in (extra_writers or ()):
        _add_writer(ew)

    raw_candidates = []
    if isinstance(critic_role, dict) and critic_role.get("provider"):
        c_prov = canonical_provider(str(critic_role.get("provider") or "").strip().lower())
        c_model = str(critic_role.get("model") or "").strip()
        if c_prov in _REVIEW_PROVIDERS and c_model:
            raw_candidates.append({"provider": c_prov, "model": c_model})
    raw_candidates.extend([
        {"provider": "claude", "model": "sonnet"},
        {"provider": "claude", "model": "opus"},
        {"provider": "vibe", "model": "mistral-large-4-0"},
        {"provider": "vibe", "model": "deepseek-v4-1-flash-1017"},
        {"provider": "vibe", "model": "zai-glm-5-3"},
        {"provider": "antigravity", "model": "Gemini Neon (High)"},
    ])
    chosen = []
    seen = set()
    for cand in raw_candidates:
        prov = canonical_provider(cand["provider"])
        mod = cand["model"]
        key = (prov, mod.lower())
        if key in seen:
            continue
        if _model_family(prov, mod) in excluded_fams:
            continue
        if key in excluded_pairs:
            continue
        seen.add(key)
        chosen.append({"provider": prov, "model": mod})
    return chosen


def pick_other_reviewer(writer_role, critic_role=None, catalog=None):
    """Choose the primary strictly read-only, tool-free reviewer from a
    different model family than ``writer_role``."""
    reviewers = pick_reviewers(writer_role, critic_role, catalog=catalog)
    if reviewers:
        return reviewers[0]
    return {"provider": "claude", "model": "opus"}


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


def _parse_review_verdict_full(text):
    """Strictly parse ``{"verdict": "pass"|"reject", "reason": "...", ...}``.

    Returns ``(verdict, reason, summary)``. Strips markdown code fences and
    uses ``raw_decode`` so braces inside strings never break parsing. Never
    guesses ``pass`` from prose.

    Only top-level JSON values are inspected: after a successful decode the scan
    resumes past its end, so a ``{"verdict": "pass"}`` nested inside an outer
    object or array can never override it. Conflicting top-level verdicts fail
    closed -- a reject always wins over a pass -- and so does every unclear
    answer: a pass counts only when every top-level verdict object is a clean
    pass, with no duplicated or nested 'verdict' key, and nothing but agreement
    about the verdict outside them. Repeating ``{"verdict": "pass"}`` is
    agreement; a non-pass verdict marker in the prose around the JSON is not.
    """
    raw = str(text or "").strip()
    if not raw:
        return "error", "reviewer returned empty output", ""
    cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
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
            if kind in ("pass", "reject"):
                found.append((obj, idx, end))
        idx = end if end > idx else idx + 1
    if not found:
        return "error", "reviewer did not return a valid verdict JSON", ""
    kinds = {str(obj.get("verdict") or "").strip().lower()
             for obj, _start, _end in found}
    if len(kinds) > 1:
        # A reject always wins: reporting "error" would make the fallback
        # reviewer try again and an explicit reject could still become a pass.
        rejects = [obj for obj, _start, _end in found
                   if str(obj.get("verdict") or "").strip().lower() == "reject"]
        reject = rejects[-1]
        return (
            "reject",
            str(reject.get("reason") or "").strip()
            or "conflicting verdicts in reviewer output",
            str(reject.get("summary") or "").strip(),
        )
    if kinds == {"pass"}:
        obj = found[-1][0]
        if not _all_passes_clean(found, cleaned):
            return ("error",
                    "ambiguous reviewer verdict output (nested, duplicated or "
                    "conflicting verdicts)", "")
        return (
            "pass",
            str(obj.get("reason") or "").strip(),
            str(obj.get("summary") or "").strip(),
        )
    chosen = found[-1][0]
    return (
        str(chosen["verdict"]).strip().lower(),
        str(chosen.get("reason") or "").strip(),
        str(chosen.get("summary") or "").strip(),
    )


def _parse_review_verdict(text):
    """Strictly parse ``{"verdict": "pass"|"reject", "reason": "..."}`` from output."""
    verdict, reason, _summary = _parse_review_verdict_full(text)
    return verdict, reason


def _looks_context_too_long(text):
    low = str(text or "").lower()
    return any(marker in low for marker in _CONTEXT_LIMIT_MARKERS)


def _split_oversized_file_diff(rel_path, text, chunk_budget):
    """Split a single file diff that exceeds ``chunk_budget`` along hunk
    (``@@ ``) or line boundaries without dropping any lines."""
    if len(text) <= chunk_budget:
        return [(rel_path, text)]
    lines = text.splitlines(keepends=True)
    header_lines = []
    hunks = []
    cur_hunk = []
    in_hunk = False
    for line in lines:
        if line.startswith("@@ "):
            if in_hunk and cur_hunk:
                hunks.append("".join(cur_hunk))
            cur_hunk = [line]
            in_hunk = True
        elif in_hunk:
            cur_hunk.append(line)
        else:
            header_lines.append(line)
    if cur_hunk:
        hunks.append("".join(cur_hunk))
    header = "".join(header_lines)
    if not hunks:
        # New file or headerless diff: split by lines.
        body_pieces = []
        buf = []
        buf_len = 0
        limit = max(2000, chunk_budget - 200)
        for line in lines:
            if buf and buf_len + len(line) > limit:
                body_pieces.append("".join(buf))
                buf = [line]
                buf_len = len(line)
            else:
                buf.append(line)
                buf_len += len(line)
        if buf:
            body_pieces.append("".join(buf))
        total = len(body_pieces)
        return [
            ("%s (part %d/%d)" % (rel_path, i + 1, total),
             "=== %s (part %d/%d) ===\n%s" % (rel_path, i + 1, total, piece))
            for i, piece in enumerate(body_pieces)
        ]
    # Pack hunks with header prefix; split any single huge hunk by lines.
    raw_parts = []
    limit = max(2000, chunk_budget - len(header) - 200)
    cur = []
    cur_len = 0
    for hunk in hunks:
        if len(hunk) > limit:
            if cur:
                raw_parts.append("".join(cur))
                cur, cur_len = [], 0
            lbuf = []
            llen = 0
            for ln in hunk.splitlines(keepends=True):
                if lbuf and llen + len(ln) > limit:
                    raw_parts.append("".join(lbuf))
                    lbuf, llen = [ln], len(ln)
                else:
                    lbuf.append(ln)
                    llen += len(ln)
            if lbuf:
                raw_parts.append("".join(lbuf))
        elif cur and cur_len + len(hunk) > limit:
            raw_parts.append("".join(cur))
            cur, cur_len = [hunk], len(hunk)
        else:
            cur.append(hunk)
            cur_len += len(hunk)
    if cur:
        raw_parts.append("".join(cur))
    total = len(raw_parts)
    return [
        ("%s (part %d/%d)" % (rel_path, i + 1, total),
         "%s[part %d/%d of %s]\n%s" % (header, i + 1, total, rel_path, part))
        for i, part in enumerate(raw_parts)
    ]


def _pack_diff_chunks(file_entries, chunk_budget):
    """Greedily pack ``[(rel_path, diff_text), ...]`` into file-grouped chunks
    each within ``chunk_budget`` characters."""
    expanded = []
    for rel, text in file_entries:
        if len(text) > chunk_budget:
            expanded.extend(_split_oversized_file_diff(rel, text, chunk_budget))
        else:
            expanded.append((rel, text))
    chunks = []
    cur_files = []
    cur_parts = []
    cur_len = 0
    for rel, text in expanded:
        add_len = len(text) + (1 if cur_parts else 0)
        if cur_parts and cur_len + add_len > chunk_budget:
            chunks.append({"files": cur_files, "text": "\n".join(cur_parts)})
            cur_files = [rel]
            cur_parts = [text]
            cur_len = len(text)
        else:
            cur_files.append(rel)
            cur_parts.append(text)
            cur_len += add_len
    if cur_parts:
        chunks.append({"files": cur_files, "text": "\n".join(cur_parts)})
    return chunks


def _invoke_reviewer(reviewer, prompt, run_cmd=None, timeout=CHAT_REVIEW_TIMEOUT):
    """Run one read-only/tool-free reviewer invocation in an isolated empty cwd.

    Returns ``(verdict, reason, summary, context_too_long)``.
    """
    prov = canonical_provider(str(reviewer.get("provider") or "").strip().lower())
    model = str(reviewer.get("model") or "").strip()
    runner = run_cmd or subprocess.run
    import tempfile as _tf
    try:
        with _tf.TemporaryDirectory(prefix="fleet-review-") as empty_dir:
            if prov == "claude":
                argv = [
                    "claude", "-p",
                    "--model", model or "sonnet",
                    "--output-format", "text",
                    "--no-session-persistence",
                    "--tools", "",
                    "--strict-mcp-config",
                    "--mcp-config", '{"mcpServers":{}}',
                ]
                proc = runner(argv, input=prompt, capture_output=True, text=True,
                              cwd=empty_dir, timeout=timeout)
            elif prov == "vibe":
                prompt_path = os.path.join(empty_dir, "review_prompt.txt")
                with open(prompt_path, "w", encoding="utf-8") as fh:
                    fh.write(prompt)
                os.chmod(prompt_path, 0o600)
                argv = [
                    "vibe",
                    "--workdir", empty_dir,
                    "--prompt-file", prompt_path,
                    "--output", "text",
                    "--model", model or "mistral-large-4-0",
                    "--max-turns", "1",
                    "--disabled-tools", "*",
                    "--time-limit", str(max(1, int(timeout))),
                ]
                proc = runner(argv, capture_output=True, text=True,
                              cwd=empty_dir, timeout=timeout + 15)
            elif prov == "antigravity":
                argv = [
                    "agy",
                    "--mode", "plan",
                    "--output-format", "text",
                    "--print-timeout", "%ds" % max(1, int(timeout)),
                    "--model", model or "Gemini Neon (High)",
                    "-p", prompt,
                ]
                proc = runner(argv, capture_output=True, text=True,
                              cwd=empty_dir, timeout=timeout + 15)
            else:
                return "error", "unsupported reviewer provider %s" % prov, "", False
    except Exception as exc:
        return "error", "reviewer unavailable (%s)" % type(exc).__name__, "", False
    if getattr(proc, "returncode", 1) != 0:
        raw_err = (getattr(proc, "stderr", "") or "") + "\n" + (getattr(proc, "stdout", "") or "")
        err = sanitize_line(raw_err, 200)
        return "error", err or "reviewer exited non-zero", "", _looks_context_too_long(raw_err)
    stdout = getattr(proc, "stdout", "") or ""
    verdict, reason, summary = _parse_review_verdict_full(stdout)
    if verdict == "error":
        return "error", reason, "", _looks_context_too_long(stdout)
    return verdict, reason, summary, False


def _review_files_with_reviewer(file_entries, reviewer, catalog=None,
                                run_cmd=None, timeout=CHAT_REVIEW_TIMEOUT,
                                max_chars=None, scope_label="git diff"):
    """Review ``file_entries`` with one reviewer: whole diff in one go first;
    only if it truly exceeds the reviewer's context budget (or hits a context
    limit error), split by files and finish with one cross-part integration
    review."""
    label = "/".join(p for p in (reviewer.get("provider"), reviewer.get("model")) if p)
    budget = (int(max_chars) if max_chars is not None
              else review_diff_budget(reviewer, catalog=catalog))
    whole_diff = "\n".join(text for _rel, text in file_entries)

    if len(whole_diff) <= budget:
        prompt = (
            "Review this %s for bugs, regressions, edge cases, or security issues. "
            "Reply ONLY with a single JSON object: "
            '{"verdict": "pass", "reason": ""} or '
            '{"verdict": "reject", "reason": "<short concrete reason>"}.\n\n'
            % scope_label
            + whole_diff
        )
        verdict, reason, _summary, ctx_err = _invoke_reviewer(
            reviewer, prompt, run_cmd=run_cmd, timeout=timeout,
        )
        if not ctx_err:
            return {"verdict": verdict, "reason": reason, "reviewer": label,
                    "chunks": 1, "integrated": False}
        # Model rejected prompt as too long despite budget estimate: shrink
        # budget and fall through to file-chunked review.
        budget = max(16000, min(budget // 2, len(whole_diff) // 2))

    chunk_budget = max(8000, budget - min(16000, budget // 5))
    chunks = _pack_diff_chunks(file_entries, chunk_budget)
    if len(chunks) == 1 and len(whole_diff) > chunk_budget:
        chunks = _pack_diff_chunks(file_entries, max(4000, chunk_budget // 2))
    manifest_lines = ["  - %s (%d chars)" % (rel, len(txt)) for rel, txt in file_entries]
    manifest = "\n".join(manifest_lines)
    summaries = []
    total = len(chunks)
    for idx, chunk in enumerate(chunks, 1):
        chunk_files = ", ".join(chunk["files"])
        chunk_prompt = (
            "You are reviewing chunk %d of %d of a large %s that was split by files.\n"
            "All changed files in the full change:\n%s\n\n"
            "This chunk covers: %s\n"
            "Review this chunk thoroughly for bugs, regressions, edge cases, or security issues, "
            "and also summarize the key interfaces/behavior changed so a final integration pass "
            "can verify how all chunks fit together.\n"
            "Reply ONLY with a single JSON object: "
            '{"verdict": "pass", "reason": "", "summary": "<2-3 sentence summary>"} or '
            '{"verdict": "reject", "reason": "<short concrete reason>", "summary": ""}.\n\n'
            % (idx, total, scope_label, manifest, chunk_files)
            + chunk["text"]
        )
        verdict, reason, summary, _ctx_err = _invoke_reviewer(
            reviewer, chunk_prompt, run_cmd=run_cmd, timeout=timeout,
        )
        if verdict == "reject":
            return {
                "verdict": "reject",
                "reason": "[chunk %d/%d: %s] %s" % (idx, total, chunk_files, reason),
                "reviewer": label,
                "chunks": total,
                "integrated": False,
            }
        if verdict != "pass":
            return {
                "verdict": "error",
                "reason": "[chunk %d/%d] %s" % (idx, total, reason),
                "reviewer": label,
                "chunks": total,
                "integrated": False,
            }
        summaries.append("Chunk %d/%d (%s): %s" % (
            idx, total, chunk_files, summary or "passed without notes",
        ))

    integration_prompt = (
        "All %d file chunks of this %s passed individual review.\n"
        "All changed files:\n%s\n\n"
        "Chunk summaries:\n%s\n\n"
        "Now perform one final integration review of how all parts work together "
        "across files: check callers vs callees, shared state/schema consistency, "
        "missing wiring, edge cases across module boundaries, and security invariants.\n"
        "Reply ONLY with a single JSON object: "
        '{"verdict": "pass", "reason": ""} or '
        '{"verdict": "reject", "reason": "<short concrete cross-file issue>"}.\n'
        % (total, scope_label, manifest, "\n".join(summaries))
    )
    verdict, reason, _summary, _ctx_err = _invoke_reviewer(
        reviewer, integration_prompt, run_cmd=run_cmd, timeout=timeout,
    )
    if verdict == "reject":
        return {
            "verdict": "reject",
            "reason": "[integration] %s" % reason,
            "reviewer": label,
            "chunks": total,
            "integrated": True,
        }
    if verdict != "pass":
        return {
            "verdict": "error",
            "reason": "[integration] %s" % reason,
            "reviewer": label,
            "chunks": total,
            "integrated": True,
        }
    return {
        "verdict": "pass",
        "reason": "",
        "reviewer": label,
        "chunks": total,
        "integrated": True,
    }


def _review_files_with_fallback(file_entries, writer_role, critic_role=None,
                                catalog=None, run_cmd=None,
                                timeout=CHAT_REVIEW_TIMEOUT, max_chars=None,
                                scope_label="git diff", extra_writers=None):
    """Try reviewers from ``pick_reviewers`` in order. Falls back to the next
    non-writer model family ONLY when a reviewer errors (e.g. out of quota,
    rate-limited, CLI unavailable), NEVER on an explicit ``reject`` verdict."""
    reviewers = pick_reviewers(writer_role, critic_role, catalog=catalog,
                               extra_writers=extra_writers)
    if not reviewers:
        return {"verdict": "error", "reason": "no alternate reviewer model available",
                "reviewer": "another model", "chunks": 0, "integrated": False}
    errors = []
    for reviewer in reviewers:
        res = _review_files_with_reviewer(
            file_entries, reviewer, catalog=catalog, run_cmd=run_cmd,
            timeout=timeout, max_chars=max_chars, scope_label=scope_label,
        )
        if res.get("verdict") in ("pass", "reject"):
            return res
        errors.append("%s: %s" % (res.get("reviewer") or "reviewer",
                                  res.get("reason") or "error"))
    return {
        "verdict": "error",
        "reason": "; ".join(errors[-3:]) or "all reviewers unavailable",
        "reviewer": reviewers[0]["provider"] + "/" + reviewers[0]["model"],
        "chunks": 0,
        "integrated": False,
    }


def cross_model_review_diff(repo, before_baseline, writer_role, critic_role=None,
                            run_cmd=None, timeout=CHAT_REVIEW_TIMEOUT,
                            catalog=None, max_chars=None, extra_writers=None):
    """Run another model (strictly read-only/tool-free, isolated cwd) to review
    a chat's diff, sending the whole change in one go whenever it fits the
    reviewer's context window, splitting by files + integration pass only when
    it truly doesn't fit, and falling back to another non-writer model if the
    primary reviewer is unavailable or out of limit."""
    file_entries, diff_err = repo_diff_files_for_review(repo, before_baseline)
    primary = pick_other_reviewer(writer_role, critic_role, catalog=catalog)
    label = "/".join(p for p in (primary.get("provider"), primary.get("model")) if p)
    if diff_err:
        return {"verdict": "error", "reason": diff_err, "reviewer": label}
    if not file_entries:
        return {"verdict": "error", "reason": "changes could not be diffed for review",
                "reviewer": label}
    return _review_files_with_fallback(
        file_entries, writer_role=writer_role, critic_role=critic_role,
        catalog=catalog, run_cmd=run_cmd, timeout=timeout, max_chars=max_chars,
        scope_label="git diff written directly by a chat agent",
        extra_writers=extra_writers,
    )


def cross_model_review_commit(repo, sha="HEAD", base=None, writer_role=None,
                              critic_role=None, catalog=None, run_cmd=None,
                              timeout=CHAT_REVIEW_TIMEOUT, max_chars=None,
                              extra_writers=None):
    """Review a committed git range ``<base>..<sha>`` using another model
    family than ``writer_role``, returning exact ``commit`` and ``tree`` SHAs."""
    try:
        rev_proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "%s^{commit}" % sha, "%s^{tree}" % sha],
            capture_output=True, text=True, errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
        if rev_proc.returncode != 0:
            return {"verdict": "error", "reason": "cannot resolve commit %s" % sha,
                    "reviewer": "another model"}
        lines = [l.strip() for l in rev_proc.stdout.splitlines() if l.strip()]
        if len(lines) < 2:
            return {"verdict": "error", "reason": "cannot resolve commit/tree for %s" % sha,
                    "reviewer": "another model"}
        full_sha, tree_sha = lines[0], lines[1]
        if base:
            base_sha = resolve_commit_review_base(repo, full_sha, explicit_base=base)
            if not base_sha:
                return {"verdict": "error", "reason": "cannot resolve base %s" % base,
                        "reviewer": "another model"}
        else:
            # Unpushed commits: diff from the closest remote tracking ref
            # ancestor (in a fork that is upstream/main, never the stale
            # origin/main). Already-pushed commit: diff its first parent.
            base_sha = resolve_commit_review_base(repo, full_sha)
            if not base_sha:
                parent_proc = subprocess.run(
                    ["git", "-C", repo, "rev-parse", "%s^" % full_sha],
                    capture_output=True, text=True, errors="replace",
                    timeout=15, stdin=subprocess.DEVNULL,
                )
                if parent_proc.returncode == 0 and parent_proc.stdout.strip():
                    base_sha = parent_proc.stdout.strip()
                else:
                    # Root commit: diff against empty tree.
                    base_sha = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    except (OSError, subprocess.SubprocessError) as exc:
        return {"verdict": "error", "reason": "git error (%s)" % type(exc).__name__,
                "reviewer": "another model"}

    file_entries, diff_err = repo_diff_files_for_review(repo, base_sha, end_ref=full_sha)
    if diff_err:
        return {"verdict": "error", "reason": diff_err, "reviewer": "another model",
                "commit": full_sha, "tree": tree_sha, "base": base_sha}
    if not file_entries:
        return {"verdict": "error", "reason": "empty diff for %s..%s" % (base_sha[:7], full_sha[:7]),
                "reviewer": "another model",
                "commit": full_sha, "tree": tree_sha, "base": base_sha}
    res = _review_files_with_fallback(
        file_entries, writer_role=writer_role, critic_role=critic_role,
        catalog=catalog, run_cmd=run_cmd, timeout=timeout, max_chars=max_chars,
        scope_label="git commit diff (%s..%s)" % (base_sha[:7], full_sha[:7]),
        extra_writers=extra_writers,
    )
    res["commit"] = full_sha
    res["tree"] = tree_sha
    res["base"] = base_sha
    return res


class ChatEngine:
    """Runs one user message end to end on top of a VibeRunner.

    ``preamble(project_name, repo, is_boss=False)`` builds the context header
    injected into the first message of a conversation and into the first
    message of every rolled-over session; ``is_boss`` is True only for the one
    pinned conversation, which alone gets the admin instructions (and alone
    has the ``fleet-admin`` helper on its PATH). ``board`` is the live step
    registry the HTTP side reads.

    ``plan_preamble(project_name, repo)`` is the header a read-only planner
    conversation gets (a project whose boss role is Claude): the same project
    context without the queue-submission instructions. The pinned admin boss
    never gets it -- ``admin_boss_role`` keeps that conversation on Neon.

    ``notes_provider(project_name)`` answers the fleet notes block the header
    carries (``""`` when there are none): the notes live on worker1 and may
    change between two messages, so every header -- the first turn's, a
    rollover's and a provider switch's -- reads them again.

    Swappable AI: ``resolve(project_name)`` answers the ``boss`` role's
    ``{"provider", "model", "effort"}`` for this message and
    ``runner_factory(role)`` builds the runner that serves it, so a settings
    change takes effect on the very next message with no restart.
    ``fallback`` is the role to answer with when the resolved provider cannot
    serve the turn at all (missing CLI, signed out, 429, out of quota): the
    message is re-run on it from a carried-over summary and a plain-words note
    in the transcript says so. With neither argument the engine keeps its
    single-runner behaviour exactly.
    """

    def __init__(self, store, vibe, turns_dir, preamble=None, config=None,
                 board=None, clock=time.time, waits=None, resolve=None,
                 runner_factory=None, fallback=None, plan_preamble=None,
                 sleep=None, code_reviewer=None, review_store=None,
                 worker_waiting=None, notes_provider=None):
        self.store = store
        self.vibe = vibe
        self.turns_dir = str(turns_dir)
        self.preamble = (preamble if preamble is not None
                         else (lambda name, repo, is_boss=False: ""))
        # The read-only planner's header (``plan_preamble(project, repo)``): a
        # project conversation whose boss role is a planner gets this framing
        # instead of the coding/queue-submission one, which tells an agent to
        # call fleet-submit -- a helper a read-only planner does not have.
        self.plan_preamble = plan_preamble
        # Optional ``notes_provider(project_name) -> str``: the fleet notes
        # block the header carries. It is called on every header -- the first
        # message, a rollover and a provider switch -- so a note edited between
        # two messages reaches the next fresh session.
        self.notes_provider = notes_provider
        self.config = config if config is not None else ChatConfig()
        self.board = board if board is not None else TurnBoard()
        self._clock = clock
        self.resolve = resolve
        self.runner_factory = runner_factory
        self.fallback = dict(fallback) if fallback else None
        # The shared confirm-wait clock: time a message spends waiting on the
        # human's y/n is the human thinking, so the hidden guard does not count
        # it (and neither does the runner's hard kill -- see confirm_budget).
        self.waits = waits if waits is not None else ConfirmWaits(clock=clock)
        # Optional callback ``worker_waiting(conversation_id) -> bool``: True
        # while this conversation has active worker tasks in flight on the
        # queue. Waiting for a worker task must not count as being stuck.
        self.worker_waiting = worker_waiting
        # The backoff between two attempts at a provider that failed
        # transiently: injectable so a test never sleeps for real.
        self._sleep = time.sleep if sleep is None else sleep
        # Optional cross-model reviewer for code edited directly by a chat.
        self.code_reviewer = code_reviewer
        # Optional persistent review ledger shared with AdminExecutor so push
        # and activate verify that exact reviewed code trees passed review.
        self.review_store = review_store
        # Per-conversation unreviewed baseline kept across turns until passed
        # or reverted: {conversation_id: {repo_path: {"head": ..., "sig": ...}}}.
        self._pending_reviews = {}
        # Accumulated writer labels per unreviewed repo across turns so a boss
        # switch after an errored/stopped review never lets an earlier writer
        # approve its own code: {conversation_id: {repo_path: [writer_label, ...]}}.
        self._pending_review_writers = {}

    # -- which provider answers this message -------------------------------

    def _header(self, project_name, repo, is_boss=False, role=None, repos=None):
        """The context header a conversation starts (or rolls) its session with.

        A project conversation whose boss role is a read-only planner gets the
        planner framing: it may read the repository and talk the design through,
        and it is never told to submit queued work it cannot submit. The pinned
        admin boss never reaches that branch -- ``admin_boss_role`` keeps it on
        a provider that can act.

        ``repos`` is the project's repository list and is passed on only when
        the project holds more than one (see :func:`multi_repos`), so a
        single-repo project keeps the exact header -- and the exact
        ``preamble(project, repo, is_boss=...)`` call -- it has always had.

        The fleet notes (``notes_provider``) are appended last, one paragraph
        after the header, and are read from disk on every call: a note written
        between two messages reaches the next fresh session.
        """
        if (not is_boss and self.plan_preamble is not None and role
                and is_read_only_planner(role.get("provider"))):
            if repos:
                header = self.plan_preamble(project_name, repo, repos=repos)
            else:
                header = self.plan_preamble(project_name, repo)
        elif repos:
            header = self.preamble(project_name, repo, is_boss=is_boss, repos=repos)
        else:
            header = self.preamble(project_name, repo, is_boss=is_boss)
        return self._with_notes(project_name, header)

    def _with_notes(self, project_name, header):
        """``header`` with the project's fleet notes appended, or header alone."""
        notes = self._notes_block(project_name)
        if not notes:
            return header
        if not header:
            return notes
        return "%s\n\n%s" % (header, notes)

    def _notes_block(self, project_name):
        """The fleet notes block for one project, or ``""``.

        The notes live on worker1, outside any repository, so this is a read
        from disk on every call. A provider that raises -- a half-written note
        file, an unreadable notes directory -- reads as no notes at all: a
        broken notes lookup must never kill a chat.
        """
        if self.notes_provider is None:
            return ""
        try:
            notes = self.notes_provider(project_name)
        except Exception:
            return ""
        if not isinstance(notes, str):
            return ""
        return notes.strip()

    def role_for(self, project_name):
        """The boss role for this project, or None when the server handed the
        engine no resolver (the single-runner behaviour)."""
        if self.resolve is None:
            return None
        try:
            role = self.resolve(project_name)
        except Exception:
            # Settings that no longer validate must not break the chat: the
            # engine keeps the runner it was built with.
            return None
        if not isinstance(role, dict) or not role.get("provider"):
            return None
        return role

    def runner_for(self, role):
        """The runner that serves one role (the built-in one when there is no
        factory, or when no role was resolved)."""
        if role is None or self.runner_factory is None:
            return self.vibe
        return self.runner_factory(role)

    @staticmethod
    def _session_matches(conversation, role):
        """True when the session on file belongs to exactly the (provider,
        model, effort) triple ``role`` names, so it may be resumed.

        A conversation that predates swappable AI recorded no provider at all:
        its session belongs to nobody this engine can resume (agy's resume, for
        one, raises "no agy conversation is recorded for this session" without
        ever spawning its CLI), so a missing provider is a mismatch exactly as
        a changed one is.
        """
        session_triple = (str(conversation.get("provider") or ""),
                          str(conversation.get("model") or ""),
                          str(conversation.get("effort") or ""))
        wanted_triple = (str(role.get("provider") or ""),
                         str(role.get("model") or ""),
                         str(role.get("effort") or ""))
        return bool(session_triple[0]) and session_triple == wanted_triple

    @staticmethod
    def _is_duplicate_auto_retry(store, conversation_id, text):
        """True when ``text`` is an ``[auto]`` retry identical to an unresolved
        trailing ``[auto]`` user row (e.g. retrying after a quota pause)."""
        if not isinstance(text, str) or not text.startswith("[auto]"):
            return False
        try:
            messages = store.read_messages(conversation_id)
        except Exception:
            return False
        if not messages:
            return False
        last = messages[-1]
        if (isinstance(last, dict) and last.get("role") == "user"
                and last.get("text") == text):
            return True
        resume_at = 0.0
        if hasattr(store, "get_job_state"):
            try:
                resume_at = float(
                    (store.get_job_state(conversation_id) or {}).get("resume_at")
                    or 0.0)
            except Exception:
                resume_at = 0.0
        if resume_at <= 0.0:
            return False
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "user":
                return msg.get("text") == text
            if role == "assistant" and not msg.get("stopped"):
                return False
        return False

    # -- the public entry point -------------------------------------------

    def run(self, conversation_id, text, stop=None, finish_board=True):
        """Run one user message. Returns a TurnRun; raises ChatError when the
        project repo is not available and VibeFailure when the very first
        subprocess run fails before producing anything.

        A review-fix round that cannot start raises the provider's own error
        too, but only after the answer the first round already gave -- and the
        usage it spent -- is stored: a fix round that never began cannot take a
        reply that did land with it. That reply is stored behind the same "Not
        done yet" notice every other unpassed review writes, carrying the
        reviewer's reason and the round that never began, so the transcript
        never ends in a "done" the review refused.

        The user's own message is stored the moment the turn starts, before any
        subprocess runs: it is what the human said, so it stays in the
        transcript through a failure, a stop, a repaint and a session rollover.
        ``stop`` is the caller's stop request (a ``threading.Event``, or any
        object with ``is_set()``): it ends the turn between steps and kills the
        run it is waiting on.

        Everything this message produced -- the assistant reply, the usage
        counters, the session the conversation now points at -- is in the store
        BEFORE the turn leaves the board, so a reader that sees no live turn
        always sees the final transcript. ``finish_board=False`` is for a
        caller that still has its own writes to make after the engine returns
        (the server's asynchronous turn, which records the tasks the session
        submitted and, on failure, the note that answers it): that caller ends
        the turn itself, in its own ``finally:``, once nothing is left to
        store."""
        conversation = self.store.get_conversation(conversation_id)
        project = self.store.get_project(conversation["project"])
        repo = project.get("repo")
        if not repo or not os.path.isdir(repo):
            raise ChatError(409, "project repository is not available locally")
        cfg = self.config
        started = self._clock()
        user_turns = user_turn_count(conversation)
        first = user_turns == 0
        is_boss = bool(conversation.get("pinned"))
        role = self.role_for(project["name"])
        if is_boss and role is not None:
            # The pinned admin boss keeps its Neon role whatever a project
            # override says the boss runs on: a read-only planner there would be
            # a boss with no admin powers at all.
            role = admin_boss_role(role)
        runner = self.runner_for(role)
        header = (self._header(project["name"], repo, is_boss, role,
                               multi_repos(project))
                  if first else "")
        prompt = (header + "\n\n" + text) if header else text
        output_dir = os.path.join(self.turns_dir, conversation_id, str(user_turns + 1))
        # A session that belongs to another provider, model or effort -- or to
        # none at all -- is carried over to a fresh one before this message is
        # answered: that rollover happens when the turn starts, so its notice
        # is stored ahead of the user row it explains, not after it.
        # Skip the notice while retrying a quota-paused turn (or before any
        # session has ever answered) so repeated retries never spam the chat.
        if role and not first and not self._session_matches(conversation, role):
            resume_at = 0.0
            if hasattr(self.store, "get_job_state"):
                try:
                    resume_at = float(
                        (self.store.get_job_state(conversation_id) or {}).get("resume_at")
                        or 0.0)
                except Exception:
                    resume_at = 0.0
            if resume_at <= 0.0:
                self.store.append_message(conversation_id, "system", SWITCH_MARKER)
        # Persist the message BEFORE the first subprocess run: the transcript
        # must show what the human sent even while the boss is still working,
        # and even if the turn fails, is stopped, or rolls the session over.
        # On an [auto] retry (e.g. after a quota pause), avoid appending a
        # duplicate identical trailing [auto] user row.
        if not self._is_duplicate_auto_retry(self.store, conversation_id, text):
            self.store.append_message(conversation_id, "user", text)
        # The live agents panel reads this identity: who is working on this
        # conversation, on what, and where. The runner answers for a server
        # whose settings name no role. The machine is the board's own (the
        # cockpit's ``--cockpit-host``, normalized), so every turn of this
        # server says the same readable name.
        conv_title = " ".join(str(conversation.get("title") or "").split())
        if not conv_title or conv_title.lower() == "new conversation":
            conv_title = "boss" if is_boss else "chat"
        proj_prefix = "%s: " % project["name"]
        turn_name = (conv_title if conv_title.casefold().startswith(proj_prefix.casefold())
                     else "%s%s" % (proj_prefix, conv_title))
        self.board.start(
            conversation_id,
            role="boss" if is_boss else "chat",
            provider=_identity_field(role, runner, "provider"),
            model=_identity_field(role, runner, "model"),
            effort=_identity_field(role, runner, "effort"),
            short_name=turn_name,
        )
        failed = True
        reply = ""
        tracked_repos = []
        if self.code_reviewer is not None:
            for entry in project_repos(project) or [{"path": repo}]:
                rpath = entry.get("path") if isinstance(entry, dict) else None
                if rpath and os.path.isdir(rpath) and rpath not in tracked_repos:
                    tracked_repos.append(rpath)
            if repo not in tracked_repos:
                tracked_repos.insert(0, repo)
        before_by_repo = {}
        if self.code_reviewer is not None:
            prior = self._pending_reviews.get(conversation_id) or {}
            for rpath in tracked_repos:
                if rpath in prior:
                    before_by_repo[rpath] = prior[rpath]
                else:
                    snap = repo_code_signature(rpath)
                    if snap is not None:
                        before_by_repo[rpath] = snap
            if before_by_repo:
                # Save baseline BEFORE driving so a mid-edit crash/exception
                # cannot lose track of unreviewed changes on the next turn.
                self._pending_reviews[conversation_id] = dict(before_by_repo)
        try:
            # ``text`` travels separately from ``prompt``: a rollover rebuilds
            # one clean prompt from the raw message, so the preamble and the
            # summary are never wrapped around an already-wrapped prompt.
            run = self._drive(conversation, project, repo, prompt, text,
                              output_dir, started, create=first, is_boss=is_boss,
                              role=role, runner=runner, stop=stop)
            reply = run.reply
            if self.code_reviewer is not None and before_by_repo:
                reply, run = self._enforce_chat_code_review(
                    conversation_id, conversation, project, repo, before_by_repo,
                    output_dir, started, is_boss, role, runner, stop, reply, run,
                )
            if run.rollovers and not reply.strip():
                # A rollover whose fresh session answered nothing would leave
                # its marker row as the transcript's last word: the message that
                # started the fresh session must still be answered, so a plain
                # note stands in for the answer nobody got.
                reply = FAILED_NOTE % {
                    "reason": "the fresh session produced no answer"}
            # The user row is already in the transcript (written at turn start);
            # a multi-chunk message is still exactly one user row, and the
            # answer follows it.
            message = self._store_answer(conversation_id, reply, run)
            failed = False
        finally:
            # A turn that raised ends failed, one that answered ends done: the
            # panel says which, and both stay readable for the fade window.
            # Every write above already landed, so no reader can catch the board
            # without the transcript it announces.
            if finish_board:
                self.board.finish(conversation_id,
                                  status="failed" if failed else "done")
        return TurnRun(message, run.session_ids, run.sessions_used,
                       run.iterations, run.rollovers,
                       stop_kind=run.stop_kind,
                       review_failed=run.review_failed,
                       review_detail=run.review_detail,
                       limit_reason=run.limit_reason)

    def _store_answer(self, conversation_id, reply, run):
        """Store what one message produced: its note, answer and accounting.

        One place so that the two callers -- the normal end of :meth:`run` and
        a review-fix round that could not start, which has to keep the answer
        the first round already gave -- write the same rows and counters, once
        each, never twice.
        """
        if run.note:
            # A fallback or a provider switch is the user's business: one
            # plain system row, before the answer it explains, never inside
            # it.
            self.store.append_message(conversation_id, "system", run.note)
        message, _entry = self.store.append_message(
            conversation_id, "assistant", reply, stopped=run.stopped,
            usage=run.usage)
        if run.tokens:
            # session_tokens takes only the part of the spend that belongs to
            # the session still current at the end of the message: a rollover
            # must never charge the fresh session with the old one's spend.
            self.store.add_usage(conversation_id, run.tokens,
                                 session_tokens=run.session_spend)
        if run.role:
            # Which provider, model and effort the conversation's session
            # really runs on now: the header and GET
            # /v1/conversations/{id} read this, so a fallback is visible
            # instead of guessed at, and the next message knows whether the
            # stored session still matches the resolved triple.
            self.store.set_session_provider(conversation_id,
                                            run.role["provider"],
                                            model=run.role.get("model"),
                                            effort=run.role.get("effort"),
                                            fallback=run.fallback)
        return message

    @staticmethod
    def _merge_runs(first_run, second_run):
        """Merge session/token/iteration accounting across an initial run + fix round."""
        merged_sessions = list(first_run.session_ids)
        for sid in second_run.session_ids:
            if sid not in merged_sessions:
                merged_sessions.append(sid)
        first_run.session_ids = merged_sessions
        first_run.sessions_used = len(merged_sessions)
        first_run.iterations += second_run.iterations
        first_run.rollovers += second_run.rollovers
        first_run.tokens += second_run.tokens
        first_run.session_spend = second_run.session_spend
        if second_run.usage:
            first_run.usage = second_run.usage
        if second_run.role:
            first_run.role = second_run.role
        first_run.stopped = bool(first_run.stopped or second_run.stopped)
        if second_run.stop_kind:
            first_run.stop_kind = second_run.stop_kind
        if second_run.limit_reason:
            first_run.limit_reason = second_run.limit_reason
        return first_run

    def _changed_repos(self, before_by_repo):
        """Return ``[(repo_path, before_snap, error)]`` for repos that changed or failed.

        A repository whose only change is ``HEAD`` landing on a remote commit
        (a clean fast-forward or checkout with nothing of the job's own on top)
        did not gain local code edits this turn, so it is not reviewed.
        """
        changed = []
        for rpath, before_snap in before_by_repo.items():
            after_snap = repo_code_signature(rpath)
            if after_snap is None:
                changed.append((rpath, before_snap, "could not verify git state"))
            elif after_snap["sig"] != before_snap["sig"]:
                if _remote_only_head_move(rpath, before_snap):
                    continue
                changed.append((rpath, before_snap, ""))
        return changed

    def _enforce_chat_code_review(self, conversation_id, conversation, project,
                                  repo, before_by_repo, output_dir, started,
                                  is_boss, role, runner, stop, reply, run):
        """Require another model to review code written directly by a chat.

        Checks every repository of the project (and remembers any unreviewed
        baseline across turns until it passes or is reverted). On rejection,
        gives the chat one fix round and re-reviews the final tree. Never lets
        the chat report done unless every modified repository passed review.
        """
        changed = self._changed_repos(before_by_repo)
        if not changed:
            self._pending_reviews.pop(conversation_id, None)
            self._pending_review_writers.pop(conversation_id, None)
            return reply, run

        writer = run.role or role or {
            "provider": getattr(runner, "provider", ""),
            "model": getattr(runner, "model", ""),
        }
        writer_label = "/".join(
            p for p in (str((writer or {}).get("provider") or "").strip(),
                        str((writer or {}).get("model") or "").strip()) if p
        )
        conv_writers = self._pending_review_writers.setdefault(conversation_id, {})

        def _record_turn_writers(target_list, turn_writer_label):
            for rpath, bsnap, err in target_list:
                if err:
                    continue
                wlist = conv_writers.setdefault(rpath, [])
                # If the turn started on an already-dirty working tree (e.g.
                # Turn 1 passed review uncommitted and then the boss switched
                # models for Turn 2), inherit every writer recorded for that
                # pre-turn tree so no earlier writer can later approve itself.
                if self.review_store is not None and isinstance(bsnap, dict):
                    pre_tree = str(bsnap.get("tree") or "").strip().lower()
                    bhead = str(bsnap.get("head") or "")
                    bref = str(bsnap.get("base_ref") or bhead)
                    was_dirty = (bref != bhead) or bool(bsnap.get("untracked_hashes"))
                    if was_dirty and pre_tree:
                        try:
                            for prev_w in self.review_store.writers_for([pre_tree]):
                                if prev_w and prev_w not in wlist:
                                    wlist.append(prev_w)
                        except Exception:
                            pass
                if turn_writer_label and turn_writer_label not in wlist:
                    wlist.append(turn_writer_label)
                if self.review_store is not None and wlist:
                    cur_head, cur_tree, cur_clean = repo_head_and_tree(rpath)
                    if cur_tree:
                        for wlbl in wlist:
                            try:
                                self.review_store.record_writer(
                                    tree=cur_tree, writer=wlbl,
                                    commit=cur_head if cur_clean else "",
                                )
                            except Exception:
                                pass

        _record_turn_writers(changed, writer_label)

        if run.stopped:
            # Stopped mid-edit: remember baseline & writers so the next turn
            # cannot claim done or let this writer review its own edits.
            self._pending_reviews[conversation_id] = {
                rp: snap for rp, snap, _err in changed
            }
            if run.stop_kind != "user_stop":
                run.review_failed = True
                run.review_detail = "code changes were not reviewed before the turn stopped"
            notice = "Not done yet — code changes were not reviewed before the turn stopped."
            self.store.append_message(conversation_id, "system", notice)
            reply = (notice + "\n\n" + reply.strip()) if reply.strip() else notice
            return reply, run

        def review_all(target_list):
            results = []
            for rpath, bsnap, err in target_list:
                if err:
                    results.append((rpath, bsnap, {
                        "verdict": "error", "reason": err, "reviewer": "another model"
                    }, ("", "", False)))
                else:
                    # Snapshot exact tree BEFORE review so edits made during
                    # the review (up to 600s) can never be blessed as passed.
                    pre_snap = repo_head_and_tree(rpath)
                    extra_w = list(conv_writers.get(rpath) or ())
                    res = self._run_review_once(
                        conversation_id, rpath, bsnap, writer, project["name"],
                        extra_writers=extra_w,
                    )
                    if str(res.get("verdict") or "").lower() == "pass":
                        post_snap = repo_head_and_tree(rpath)
                        if not pre_snap[1] or post_snap[1] != pre_snap[1]:
                            res = {
                                "verdict": "error",
                                "reason": "repository changed while code review was running",
                                "reviewer": res.get("reviewer") or "another model",
                            }
                    results.append((rpath, bsnap, res, pre_snap))
            return results

        results = review_all(changed)
        rejected = [item for item in results
                    if item[2].get("verdict") == "reject" and not item[2].get("skip_fix")]
        if rejected and not (stop and stop.is_set()):
            reasons = "; ".join(
                "%s (%s)" % (r.get("reason") or "changes need fixes",
                             r.get("reviewer") or "another model")
                for _rp, _bs, r, _ts in rejected
            )
            fix_prompt = (
                "Code review rejected your changes: %s\n"
                "Fix the issue(s) and re-check the tests." % reasons
            )
            fix_conv = self.store.get_conversation(conversation_id)
            fix_dir = os.path.join(output_dir, "review-fix")
            try:
                fix_run = self._drive(
                    fix_conv, project, repo, fix_prompt, fix_prompt, fix_dir,
                    started, create=False, is_boss=is_boss, role=role,
                    runner=runner, stop=stop,
                )
            except Exception:
                # The fix round could not start at all. The answer the first
                # round gave is real work and real spend, so it is stored here,
                # with its usage, before the failure leaves the turn. But the
                # review did not pass, so the transcript must not end in the
                # "done" the model wrote: the same notice every other unpassed
                # exit writes goes in front of it, with the reviewer's own
                # reason and the round that never began. The unreviewed
                # baseline stays on file, so a later turn still cannot claim
                # done.
                details = "; ".join(
                    "%s: %s" % (r.get("reviewer") or "another model",
                                r.get("reason") or "changes need fixes")
                    for _rp, _bs, r, _ts in rejected
                )
                notice = ("Not done yet — code review did not pass (%s) and "
                          "the fix round could not start." % details)
                reply = (notice + "\n\n" + reply.strip()) if reply.strip() else notice
                try:
                    # A store that fails on the notice must never hide the
                    # provider's own failure, nor stop the answer below from
                    # being saved: the notice is already folded into it.
                    self.store.append_message(conversation_id, "system", notice)
                except Exception:
                    pass
                try:
                    self._store_answer(conversation_id, reply, run)
                except Exception:
                    # A store that also fails must never hide the provider's
                    # own failure: that is the error the human has to see.
                    pass
                raise
            if fix_run.reply.strip():
                reply = fix_run.reply
            run = self._merge_runs(run, fix_run)
            changed_after = self._changed_repos(before_by_repo)
            if not changed_after:
                # Reverted all edits back to baseline -> nothing unreviewed left.
                self._pending_reviews.pop(conversation_id, None)
                self._pending_review_writers.pop(conversation_id, None)
                return reply, run
            fix_writer = fix_run.role or writer
            fix_writer_label = "/".join(
                p for p in (str((fix_writer or {}).get("provider") or "").strip(),
                            str((fix_writer or {}).get("model") or "").strip()) if p
            )
            _record_turn_writers(changed_after, fix_writer_label)
            if run.stopped:
                self._pending_reviews[conversation_id] = {
                    rp: snap for rp, snap, _err in changed_after
                }
                if run.stop_kind != "user_stop":
                    run.review_failed = True
                    run.review_detail = "code changes still need review"
                notice = "Not done yet — code changes still need review."
                self.store.append_message(conversation_id, "system", notice)
                reply = (notice + "\n\n" + reply.strip()) if reply.strip() else notice
                return reply, run
            results = review_all(changed_after)

        unpassed = [item for item in results if str(item[2].get("verdict") or "").lower() != "pass"]
        if not unpassed:
            self._pending_reviews.pop(conversation_id, None)
            all_conv_writers = self._pending_review_writers.pop(conversation_id, {})
            if self.review_store is not None:
                for rpath, bsnap, r, pre_snap in results:
                    head_sha, tree_sha, is_clean = pre_snap
                    # Never record a push/activate receipt if pre-existing
                    # uncommitted edits or untracked files were excluded from
                    # the reviewed diff (otherwise unreviewed code would be
                    # blessed as part of tree_sha).
                    if isinstance(bsnap, dict):
                        base_head = str(bsnap.get("head") or "")
                        base_ref = str(bsnap.get("base_ref") or base_head)
                        had_preexisting = (
                            (base_ref != base_head)
                            or bool(bsnap.get("untracked_hashes"))
                        )
                    else:
                        base_head = str(bsnap or "")
                        had_preexisting = False
                    # The receipt's base is the base the diff was really taken
                    # against: a turn that moved onto a newer remote commit
                    # passed review of its own edits against that commit, not
                    # against the stale pre-turn baseline.
                    review_base = _effective_turn_review_base(rpath, bsnap) or base_head
                    repo_writers = list(all_conv_writers.get(rpath) or ())
                    if writer_label and writer_label not in repo_writers:
                        repo_writers.append(writer_label)
                    if tree_sha and base_head and not had_preexisting:
                        try:
                            self.review_store.record_pass(
                                tree=tree_sha,
                                commit=head_sha if is_clean else "",
                                base=review_base,
                                repo=os.path.basename(os.path.realpath(rpath)),
                                reviewer=str(r.get("reviewer") or "another model"),
                                writers=repo_writers,
                                source="chat:%s" % conversation_id,
                                chunks=int(r.get("chunks") or 1),
                            )
                        except Exception:
                            pass
            reviewers = sorted({str(r.get("reviewer") or "another model") for _rp, _bs, r, _ts in results})
            badge = "Reviewed by %s: passed." % ", ".join(reviewers)
            run.review_failed = False
            run.review_detail = ""
            reply = (reply.rstrip() + "\n\n" + badge) if reply.strip() else badge
            return reply, run

        # Keep the unreviewed baseline (and accumulated writers) so a follow-up
        # turn cannot claim done or let any prior writer approve its own code.
        self._pending_reviews[conversation_id] = {
            rp: bsnap for rp, bsnap, _r, _ts in unpassed
        }
        details = "; ".join(
            "%s: %s" % (r.get("reviewer") or "another model",
                        r.get("reason") or "did not pass")
            for _rp, _bs, r, _ts in unpassed
        )
        run.review_failed = True
        run.review_detail = details
        if run.stop_kind != "user_stop":
            run.stop_kind = "review_failed"
        notice = "Not done yet — code review did not pass (%s)." % details
        self.store.append_message(conversation_id, "system", notice)
        reply = (notice + "\n\n" + reply.strip()) if reply.strip() else notice
        return reply, run

    def _run_review_once(self, conversation_id, repo, before_baseline, writer, project_name,
                         extra_writers=None):
        self.board.set_activity(conversation_id, "reviewing code changes")
        try:
            kwargs = {
                "repo": repo,
                "before_head": before_baseline,
                "writer_role": writer,
                "project": project_name,
            }
            if extra_writers:
                try:
                    result = self.code_reviewer(**kwargs, extra_writers=extra_writers)
                except TypeError:
                    result = self.code_reviewer(**kwargs)
            else:
                result = self.code_reviewer(**kwargs)
            if isinstance(result, dict):
                return result
            return {"verdict": "error", "reason": "malformed review response",
                    "reviewer": "another model"}
        except Exception as exc:
            return {"verdict": "error", "reason": type(exc).__name__,
                    "reviewer": "another model"}

    # -- the loop ---------------------------------------------------------

    def _drive(self, conversation, project, repo, prompt, raw_text, output_dir,
               started, create, is_boss=False, role=None, runner=None,
               stop=None):
        """Run one user message over as many subprocess runs as it needs.

        ``prompt`` is what the next run receives; ``raw_text`` is the user's
        message exactly as typed, kept apart so a rollover can always rebuild
        one clean prompt (preamble + summary + message) instead of stacking a
        second preamble on top of an already-wrapped one.

        ``role``/``runner`` are the provider that should answer this message.
        A role whose provider differs from the one the stored session belongs to
        starts a fresh session on the new provider (the old session is carried
        over as a summary -- the same machinery as a rollover), and a provider
        that cannot serve the turn at all is replaced by ``self.fallback``. A
        provider that fails *transiently* -- a network error or an unknown model
        -- is retried on the very same session and prompt first, at most
        ``cfg.agy_retries`` times with ``cfg.agy_retry_delay`` between them (see
        :func:`is_transient_provider_error`); a permanent refusal falls over at
        once.
        """
        cfg = self.config
        runner = self.vibe if runner is None else runner
        conversation_id = conversation["id"]
        session_id = conversation["session_id"]
        # session_tokens is the current session's spend from earlier messages;
        # session_spend is what this session spent inside this message (it
        # restarts at zero on every rollover so a rollover never re-triggers).
        session_tokens = counter(conversation, "session_tokens")
        session_spend = 0
        session_ids = [session_id]
        pieces = []
        tokens = 0
        usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        steps_done = 0
        iterations = 0
        empty_runs = 0
        rollovers = 0
        worker_paused = 0.0
        # A rollover's fresh session id lives here until its first subprocess
        # run answers: only then does the store point at it, so a rollover
        # that fails leaves no permanent session swap and no marker row. (A
        # switch's notice is already in the transcript, ahead of the user row:
        # it is decided when the turn starts, see run().)
        pending_session = None
        # Why that fresh session exists ("rollover", "switch", "fallback"):
        # each one leaves a different plain-words row in the transcript.
        pending_reason = None
        active_role = dict(role) if role else None
        transcript_note = None
        fallback_used = False
        prior_provider_errors = []
        # How many times this message's provider has already been retried on its
        # own session: a transient network or unknown-model failure is worth a
        # second and third attempt before the turn is handed to the fallback.
        attempts = 0
        if role and not create and not self._session_matches(conversation, role):
            # The session on file belongs to another provider, on another model
            # of the same provider (vibe switched from mistral-large-4-0 to
            # deepseek-v4-1-flash-1017) or on another effort, all of which a
            # resumed session would keep: a new session carries the conversation
            # on from a summary instead.
            create = True
            session_tokens = 0
            pending_session = str(uuid4())
            pending_reason = "switch"
            prompt = self._rollover_prompt(conversation_id, project, repo,
                                           raw_text, pieces,
                                           is_boss=is_boss)
        def finish(*args, **kwargs):
            """_result tagged with this message's provider, note and fallback."""
            kwargs.setdefault("role", active_role)
            kwargs.setdefault("transcript_note", transcript_note)
            kwargs.setdefault("fallback", fallback_used)
            return self._result(*args, **kwargs)

        while True:
            # The message's new-token budget: the operator's number when one was
            # configured, else the default scaled from the context window of the
            # model answering now (a fallback or a switch changes it too).
            guard_tokens = cfg.guard_tokens(active_role)
            if stop is not None and stop.is_set():
                # The human stopped this turn: end it here, keeping whatever
                # the boss had already said.
                return finish(pieces, usage, tokens, session_ids, stopped=True,
                              iterations=iterations, rollovers=rollovers,
                              session_spend=session_spend,
                              stop_kind="user_stop",
                              note=STOPPED_NOTE % {"reason": "stopped by you"})
            if iterations >= cfg.max_iterations:
                return finish(
                    pieces, usage, tokens, session_ids, stopped=True,
                    iterations=iterations, rollovers=rollovers,
                    session_spend=session_spend,
                    stop_kind="limit", limit_reason="max_iterations",
                    note=self._guard_note(tokens, started, conversation_id,
                                          guard_tokens))
            # A session at or past the rollover threshold is replaced before
            # the next subprocess run: the user never restarts anything.
            if (rollovers < cfg.max_rollovers
                    and session_tokens + session_spend
                    >= cfg.rollover_at(active_role)):
                session_tokens = 0
                session_spend = 0
                rollovers += 1
                create = True
                pending_session = str(uuid4())
                pending_reason = "rollover"
                prompt = self._rollover_prompt(conversation_id, project, repo,
                                               raw_text, pieces,
                                               is_boss=is_boss,
                                               answering=active_role)
            iterations += 1
            # Every subprocess run gets its own directory: a run that times out
            # (or dies before writing) can never leave an export.json behind
            # for the next run to read as its own.
            run_dir = os.path.join(output_dir, str(iterations))
            state = {"steps": 0}

            def on_step(step, entry=None, _state=state, _base=steps_done):
                _state["steps"] = max(_state["steps"], int(step))
                # The counter and what the entry says the agent is doing (and
                # which subagent it invoked) reach the panel live, in one
                # atomic write instead of one per change.
                self.board.note_step(conversation_id, _base + int(step), entry,
                                     phase=phase_of(entry))

            # Only the budget the message has left reaches the subprocess, so
            # a multi-chunk message cannot outspend the guard.
            budget = self._budget(tokens, started, conversation_id, guard_tokens,
                                  worker_paused=worker_paused)
            # The turn's own identity travels with the run: the admin wiring
            # must follow the conversation through a rollover, before the store
            # has been told about the fresh session.
            budget["conversation"] = conversation_id
            budget["boss"] = bool(is_boss)
            # A stop request reaches the run that is waiting on a subprocess,
            # so ctrl+x ends the turn in seconds instead of at the next step.
            budget["stop"] = None if stop is None else stop.is_set
            run_started = self._clock()
            waiting_before = self._worker_waiting(conversation_id)
            try:
                if create:
                    result = runner.create(
                        session_id if pending_session is None else pending_session,
                        repo, prompt, run_dir, on_step=on_step, budget=budget)
                    if pending_session is not None:
                        # The fresh session really answered: now, and only now,
                        # the conversation points at it and the transcript
                        # carries the marker row (a switch's own row was stored
                        # before the message, a fallback's when the message is
                        # stored).
                        self.store.rollover_session(conversation_id, pending_session)
                        if pending_reason == "rollover":
                            self.store.append_message(conversation_id, "system",
                                                      ROLLOVER_MARKER)
                        session_id = pending_session
                        session_ids.append(pending_session)
                        pending_session = None
                        pending_reason = None
                else:
                    result = runner.resume(session_id, repo, prompt, run_dir,
                                           on_step=on_step, budget=budget)
            except ProviderUnavailableError as error:
                # Every failed attempt reaches the operator's log, retried or
                # not: a blip that healed on its own is exactly what an operator
                # wants to be able to read afterwards.
                self._log_provider_error(conversation_id, error)
                if stop is not None and stop.is_set():
                    # User stop ALWAYS wins over retries and fallbacks.
                    return finish(
                        pieces, usage, tokens, session_ids, stopped=True,
                        iterations=iterations, rollovers=rollovers,
                        session_spend=session_spend,
                        stop_kind="user_stop",
                        note=STOPPED_NOTE % {"reason": "stopped by you"})
                if (not fallback_used
                        and attempts < cfg.agy_retries
                        and str(error.provider or "") in RETRYABLE_PROVIDERS
                        and is_transient_provider_error(error)):
                    # A network blip or an unknown model is worth another try on
                    # the very same session and prompt: nothing has been said
                    # yet, so the same message simply runs again.
                    attempts += 1
                    if stop is None or not stop.is_set():
                        self._sleep(cfg.agy_retry_delay)
                    if stop is not None and stop.is_set():
                        # The human stopped the turn during the backoff: end it
                        # as stopped, never retried behind their back and never
                        # switched to another provider.
                        return finish(
                            pieces, usage, tokens, session_ids, stopped=True,
                            iterations=iterations, rollovers=rollovers,
                            session_spend=session_spend,
                            stop_kind="user_stop",
                            note=STOPPED_NOTE % {"reason": "stopped by you"})
                    continue
                # The resolved provider cannot serve this turn at all: keep the
                # same message going on the fallback, from a carried-over
                # summary, and say so in plain words once -- with what really
                # went wrong, not a generic quota line.
                if fallback_used or self.fallback is None:
                    if prior_provider_errors:
                        error.prior_errors = list(prior_provider_errors)
                    raise
                prior_provider_errors.append(error)
                fallback_used = True
                attempts = 0
                active_role = dict(self.fallback)
                runner = self.runner_for(active_role)
                transcript_note = fallback_note("boss", error.provider,
                                                active_role["model"],
                                                reason=error.message)
                # The panel must not keep naming the provider that refused the
                # turn: from here on the fallback one is answering.
                self.board.update_identity(
                    conversation_id,
                    provider=active_role.get("provider"),
                    model=active_role.get("model"),
                    effort=active_role.get("effort"))
                session_tokens = 0
                session_spend = 0
                create = True
                pending_session = str(uuid4())
                pending_reason = "fallback"
                prompt = self._rollover_prompt(conversation_id, project, repo,
                                               raw_text, pieces,
                                               is_boss=is_boss,
                                               answering=active_role)
                continue
            create = False
            if waiting_before or self._worker_waiting(conversation_id):
                # Subtract time spent waiting on an active worker task from the
                # runaway wall clock so post-wait steps never trip the guard.
                worker_paused += max(0.0, self._clock() - run_started)
            # A run that streamed nothing may still have made steps (a
            # non-streaming tool-only chunk): the export counts those.
            iteration_steps = max(state["steps"], int(result.steps or 0))
            result_usage = result.usage or {}
            # The guard counts NEW tokens only: output plus the input that was
            # not served from the prompt cache. A cached prompt read is re-sent
            # on every tool turn of a long message, so charging it would end a
            # healthy message that had barely started.
            spent = new_tokens(result_usage)
            if getattr(result, "running_total", False):
                # This provider reports what the session used since it began,
                # and that much is already on its account.
                spent = max(0, spent - session_tokens - session_spend)
            tokens += spent
            session_spend += spent
            # The stored totals stay honest: the prompt/completion figures the
            # provider reported (cached reads included, so nothing is hidden)
            # and the cache read itself, which is reported but never charged.
            for key in ("input_tokens", "output_tokens", "total_tokens"):
                value = result_usage.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    usage[key] += int(value)
            cached = cached_usage(result_usage)
            if cached:
                usage["cached_tokens"] = usage.get("cached_tokens", 0) + int(cached)
            if result.reply:
                pieces.append(result.reply)
            progressed = bool(result.reply) or iteration_steps > 0
            steps_done += max(iteration_steps, 1)
            self.board.advance(conversation_id, steps_done)
            if stop is not None and stop.is_set():
                # Stopped while this run was in flight: its own tokens and
                # reply are already counted above, and the message ends here
                # rather than continuing on a fresh chunk.
                return finish(pieces, usage, tokens, session_ids, stopped=True,
                              iterations=iterations, rollovers=rollovers,
                              session_spend=session_spend,
                              stop_kind="user_stop",
                              note=STOPPED_NOTE % {"reason": "stopped by you"})
            if not result.stopped:
                return finish(pieces, usage, tokens, session_ids,
                                    iterations=iterations, rollovers=rollovers,
                                    session_spend=session_spend)
            if result.context_too_long:
                if rollovers < cfg.max_rollovers:
                    # The prompt no longer fits: a fresh session with the
                    # summary carries the same message on, seamlessly.
                    session_tokens = 0
                    session_spend = 0
                    rollovers += 1
                    create = True
                    pending_session = str(uuid4())
                    pending_reason = "rollover"
                    prompt = self._rollover_prompt(conversation_id, project,
                                                   repo, raw_text, pieces,
                                                   is_boss=is_boss,
                                                   answering=active_role)
                    continue
                return finish(
                    pieces, usage, tokens, session_ids, stopped=True,
                    iterations=iterations, rollovers=rollovers,
                    session_spend=session_spend,
                    stop_kind="limit", limit_reason="context_window",
                    note=STOPPED_NOTE % {"reason": "the conversation outgrew the "
                                                   "model's context window"})
            trip = self._trip(tokens, started, conversation_id, guard_tokens,
                              worker_paused=worker_paused)
            if trip is not None:
                return finish(pieces, usage, tokens, session_ids,
                                    stopped=True, iterations=iterations,
                                    rollovers=rollovers,
                                    session_spend=session_spend,
                                    stop_kind="limit", limit_reason="guard",
                                    note=trip)
            if result.stop_reason in CHUNK_STOP_REASONS:
                if not progressed:
                    empty_runs += 1
                    empty_cap = (max(cfg.empty_continue_cap, 6)
                                 if self._worker_waiting(conversation_id)
                                 else cfg.empty_continue_cap)
                    if empty_runs >= empty_cap:
                        return finish(
                            pieces, usage, tokens, session_ids, stopped=True,
                            iterations=iterations, rollovers=rollovers,
                            session_spend=session_spend,
                            stop_kind="limit", limit_reason="no_progress",
                            note=NO_PROGRESS_NOTE % {"count": empty_runs})
                else:
                    empty_runs = 0
                # Under the guard: continue the same message silently, with no
                # synthetic user row and no limit wording anywhere.
                prompt = CONTINUE_PROMPT
                continue
            if result.stop_reason == "timeout":
                # Our own hard kill. A run that was making progress may be
                # continued; while waiting on a worker task, allow a bounded
                # retry window so a hung provider cannot loop forever.
                if progressed:
                    empty_runs = 0
                    prompt = CONTINUE_PROMPT
                    continue
                if self._worker_waiting(conversation_id):
                    empty_runs += 1
                    if empty_runs < max(cfg.empty_continue_cap, 6):
                        prompt = CONTINUE_PROMPT
                        continue
                return finish(pieces, usage, tokens, session_ids,
                                    stopped=True, iterations=iterations,
                                    rollovers=rollovers,
                                    session_spend=session_spend,
                                    stop_kind="limit", limit_reason="timeout",
                                    note=STEP_TIMEOUT_NOTE)
            return finish(
                pieces, usage, tokens, session_ids, stopped=True,
                iterations=iterations, rollovers=rollovers,
                session_spend=session_spend,
                stop_kind="limit",
                limit_reason=str(result.stop_reason or "stopped"),
                note=STOPPED_NOTE % {"reason": result.stop_reason or "stopped"})

    # -- pieces of the loop -----------------------------------------------

    def _log_provider_error(self, conversation_id, error):
        """Journal the real reason a provider refused a turn, to stderr.

        The transcript's fallback note is one calm line for the user; the
        server log is where the operator reads what actually happened -- the
        provider's own message and a short tail of its raw output, both
        sanitized, so a token that a failing CLI printed on its stderr never
        reaches the log.
        """
        parts = ["chat %s: provider %s unavailable: %s"
                 % (str(conversation_id),
                    sanitize_line(error.provider, ACTIVITY_CHARS),
                    sanitize_line(error.message))]
        raw = sanitize_line(error.raw, PROVIDER_ERROR_TAIL_CHARS)
        if raw:
            parts.append("(%s)" % raw)
        sys.stderr.write(" ".join(parts) + "\n")
        sys.stderr.flush()

    def _rollover_prompt(self, conversation_id, project, repo, raw_text, pieces,
                         is_boss=False, answering=None):
        """The one prompt a fresh session receives: preamble + the carried-over
        summary (including the partial pieces of this turn so far) + the raw
        user message. Never a bare ``continue``, never a wrapped prompt."""
        cfg = self.config
        history = list(self.store.read_messages(conversation_id))
        # The message being answered is already in the transcript (it is stored
        # the moment the turn starts), and it is appended verbatim below: the
        # summary must not repeat it, or a rollover would send it twice. A
        # fresh-session marker written by an earlier rollover of this same
        # message goes too: it describes the session, not the conversation.
        while history:
            role = str(history[-1].get("role") or "")
            text = str(history[-1].get("text") or "")
            if role in ("user", "you") and text == str(raw_text or ""):
                history.pop()
                continue
            if role == "system":
                history.pop()
                continue
            break
        partial = "\n\n".join(piece for piece in pieces if piece)
        if partial:
            history.append({"role": "assistant", "text": partial})
        summary = build_summary(history, cfg.summary_messages, cfg.summary_chars)
        # The rebuilt header is the first message's header: a project that
        # holds several repositories keeps being told all of them, not just the
        # one this turn runs in.
        header = self._header(project["name"], repo, is_boss, answering,
                              multi_repos(project))
        parts = []
        if header:
            parts.append(header)
        if summary:
            parts.append("Earlier in this conversation (summary carried over):\n"
                         + summary)
        own = own_messages(history)
        if own:
            parts.append("The user's own last messages, in full, oldest first:")
            parts.extend(own)
        if history:
            parts.append("The whole conversation is in %s (one JSON row per message). "
                         "Look there before you ask about something said earlier. "
                         "The user's new message follows."
                         % self.store.transcript_path(conversation_id))
        if raw_text:
            parts.append(raw_text)
        return "\n\n".join(parts)

    def _worker_waiting(self, conversation_id):
        """True while ``conversation_id`` has active worker tasks on the queue."""
        if not conversation_id or not callable(self.worker_waiting):
            return False
        try:
            return bool(self.worker_waiting(conversation_id))
        except Exception:
            return False

    def _elapsed(self, started, conversation_id=None, worker_paused=0.0):
        """Seconds this message has really been running.

        Time spent waiting on the boss's plain-words y/n card or on an active
        worker task is taken back out of the clock the guard measures, so a
        long confirmation or build can never eat the message's budget or make
        it look like a runaway after the wait ends.
        """
        paused = max(0.0, float(worker_paused or 0.0))
        if conversation_id is not None:
            paused += self.waits.paused(conversation_id)
        return max(0.0, self._clock() - started - paused)

    def _budget(self, tokens, started, conversation_id=None, guard_tokens=None,
                worker_paused=0.0):
        """The budget the next subprocess may still use: what is left of the
        hidden runaway guard in NEW tokens (uncached input + output) and seconds,
        and a hard per-run timeout that cannot outlive it."""
        cfg = self.config
        elapsed = self._elapsed(started, conversation_id,
                                worker_paused=worker_paused)
        limit = cfg.guard_tokens() if guard_tokens is None else int(guard_tokens)
        remaining_tokens = max(1, int(limit) - int(tokens))
        remaining_seconds = max(1, int(round(cfg.runaway_seconds - elapsed)))
        timeout = float(remaining_seconds)
        runner_timeout = getattr(self.vibe, "turn_timeout", None)
        if (isinstance(runner_timeout, (int, float))
                and not isinstance(runner_timeout, bool) and runner_timeout > 0):
            timeout = min(timeout, float(runner_timeout))
        budget = {"max_tokens": remaining_tokens, "time_limit": remaining_seconds,
                  "turn_timeout": max(1.0, timeout)}
        if conversation_id is not None:
            # The runner asks this every poll: while a card is pending, the
            # human is thinking and the hard kill must not fire.
            budget["waiting"] = (lambda key=conversation_id:
                                 self.waits.waiting(key))
        return budget

    def _trip(self, tokens, started, conversation_id=None, guard_tokens=None,
              worker_paused=0.0):
        """The plain-English note when the single hidden guard has tripped, or
        None while the message may still continue."""
        if tokens >= (self.config.guard_tokens() if guard_tokens is None
                      else int(guard_tokens)):
            return self._guard_note(tokens, started, conversation_id,
                                    guard_tokens, worker_paused=worker_paused)
        elapsed = self._elapsed(started, conversation_id,
                                worker_paused=worker_paused)
        # Bound total wall clock (excluding human confirm waits) even when
        # waiting on a worker task, so a hung turn can never run unboundedly.
        confirm_paused = (self.waits.paused(conversation_id)
                          if conversation_id is not None else 0.0)
        raw_elapsed = max(0.0, self._clock() - started - confirm_paused)
        hard_wall_limit = max(self.config.runaway_seconds, 14400.0)
        if raw_elapsed >= hard_wall_limit:
            return self._guard_note(tokens, started, conversation_id,
                                    guard_tokens, worker_paused=0.0)
        if elapsed >= self.config.runaway_seconds:
            return self._guard_note(tokens, started, conversation_id,
                                    guard_tokens, worker_paused=worker_paused)
        return None

    def _guard_note(self, tokens, started, conversation_id=None,
                    guard_tokens=None, worker_paused=0.0):
        elapsed = self._elapsed(started, conversation_id,
                                worker_paused=worker_paused)
        minutes = max(1, int(round(elapsed / 60.0)))
        limit = self.config.guard_tokens() if guard_tokens is None else guard_tokens
        return GUARD_NOTE % {"tokens": "{:,}".format(int(tokens)),
                             "limit": "{:,}".format(int(limit)),
                             "minutes": minutes}

    def _result(self, pieces, usage, tokens, session_ids, stopped=False,
                iterations=1, rollovers=0, note=None, session_spend=0,
                role=None, transcript_note=None, fallback=False,
                stop_kind="", review_failed=False, review_detail="",
                limit_reason=""):
        reply = "\n\n".join(piece for piece in pieces if piece)
        if note:
            reply = (reply + "\n\n" + note) if reply else note
        return _Progress(reply=reply, stopped=bool(stopped),
                         usage=(dict(usage) if tokens else None), tokens=tokens,
                         session_ids=session_ids, iterations=iterations,
                         rollovers=rollovers, sessions_used=len(session_ids),
                         session_spend=session_spend, role=role,
                         note=transcript_note, fallback=fallback,
                         stop_kind=stop_kind, review_failed=review_failed,
                         review_detail=review_detail,
                         limit_reason=limit_reason)


class _Progress:
    """The engine's internal result of one message (see TurnRun).

    ``note`` is the one plain-words row the transcript gets before the answer
    (a fallback, never a limit), ``role`` the provider/model that actually
    answered -- the fallback's when the resolved one could not -- and
    ``fallback`` says whether that role is the fallback one.
    """

    def __init__(self, reply, stopped, usage, tokens, session_ids, iterations,
                 rollovers, sessions_used, session_spend=0, role=None, note=None,
                 fallback=False, stop_kind="", review_failed=False,
                 review_detail="", limit_reason=""):
        self.reply = reply
        self.stopped = stopped
        self.usage = usage
        self.tokens = tokens
        self.session_ids = session_ids
        self.iterations = iterations
        self.rollovers = rollovers
        self.sessions_used = sessions_used
        # The part of ``tokens`` the session current at the end of the message
        # spent: what its session_tokens counter may take.
        self.session_spend = int(session_spend)
        self.role = role
        self.note = note
        self.fallback = bool(fallback)
        self.stop_kind = str(stop_kind or "")
        self.review_failed = bool(review_failed)
        self.review_detail = str(review_detail or "")
        self.limit_reason = str(limit_reason or "")
