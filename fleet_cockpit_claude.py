"""Subprocess wrapper around the real Claude Code CLI (``claude``) for the
cockpit server: the planner's chat session, with the same
session/streaming contract as :class:`fleet_cockpit_agy.AgyRunner` and
:class:`fleet_cockpit_vibe.VibeRunner`.

This is Claude Code itself, not Claude through Antigravity: the child runs with
the operator's own Anthropic login (whatever the server's environment already
carries -- nothing here ever invents or forwards an API key), and it is started
headless with ``-p/--print``, one JSON object on stdout:

    {"type": "result", "subtype": "success", "is_error": false,
     "result": "<the answer>", "session_id": "<uuid>", "num_turns": 2,
     "usage": {"input_tokens": 12, "cache_read_input_tokens": 800,
               "output_tokens": 96}}

A ``stream-json`` shaped run (one event per line: ``system`` init, ``assistant``
messages, then the same ``result``) is understood by the same reader, so the
output format can be widened later without touching the parser.

Claude in the cockpit is a PLANNER: every turn is started with
``--permission-mode plan`` and a strictly read-only tool set
(``Read``/``Glob``/``Grep`` allowed, ``Edit``/``Write``/``NotebookEdit``/
``Bash`` denied), the child's environment never carries the cockpit's
``FLEET_ADMIN_*``/``FLEET_SUBMIT_*`` wiring, and ``fleet-submit`` and the
admin helper are dropped from its ``PATH``. A project conversation talks
design through with Claude and nothing else; the admin boss stays on Neon.

Resuming uses the id the CLI was started with (``--session-id`` on create,
``--resume`` after), so the cockpit's own session id maps onto a Claude session
id in a 0600 file under the cockpit home. A recorded session the CLI no longer
knows is forgotten and the turn rolls over to a fresh session instead of
failing it.

Threat model as in the other runners: the prompt is user input, so the argv is
always a list, the child gets its own session, stdin is closed, and a timeout
kills the whole process group. stdout/stderr are never logged whole -- only
short tails, and never a token. Stdlib only.
"""

import json
import os
import shlex
import subprocess
import threading
import time
from uuid import uuid4

from fleet_ai_config import atomic_write_text
from fleet_cockpit_vibe import (
    KILL_GRACE,
    ProviderUnavailableError,
    TurnResult,
    _kill_process_group,
    looks_provider_unavailable,
    tail,
)

# The provider's name in the settings catalog and in every runner's payload.
PROVIDER = "claude"
DEFAULT_MODEL = "sonnet"
DEFAULT_EFFORT = "medium"
SESSIONS_NAME = "claude_sessions.json"
MAX_SESSIONS = 200
PREVIEW_CHARS = 4000

#: The only tools a cockpit conversation may use: reading and searching. The
#: planner talks designs through; it never touches the working tree.
READ_ONLY_TOOLS = ("Read", "Glob", "Grep")
#: Everything that could write, run or escalate is named explicitly, so a CLI
#: that unions its allow-list with a profile default still denies them.
DENIED_TOOLS = ("Edit", "Write", "NotebookEdit", "Bash")
#: What the planner is told, as a system prompt: the read-only framing that
#: replaces the coding/queue-submission preamble of a writing conversation.
READ_ONLY_PREAMBLE = (
    "You are in a read-only planning conversation with the project's engineer. "
    "You may read and search the repository (Read, Glob, Grep) and you should "
    "think the design through with them. You cannot edit files, run commands, "
    "queue tasks or push anything, and nothing you propose is applied by you. "
    "Answer with the plan, the trade-offs and the questions worth settling "
    "before any code is written. "
    "Reply in plain words, at most 8 short lines: what happened, what it means, "
    "and what you need from the user. No file links or function names unless asked."
)
#: Environment the planner never sees: the cockpit's admin and submit wiring
#: (tokens, urls, spool paths) belong to the boss conversation only.
STRIPPED_ENV_PREFIXES = ("FLEET_ADMIN_", "FLEET_SUBMIT_")
#: What the CLI says when the recorded session id is no longer known: the
#: cockpit drops the mapping and rolls the conversation onto a fresh session.
STALE_SESSION_PHRASES = ("no conversation found", "session not found",
                         "unknown session", "could not find session",
                         "no session found", "invalid session")
# Result subtypes that mean "the run stopped on a limit, the message may be
# continued silently" -- the same names the chat engine continues past.
CHUNK_STATUS_WORDS = ("max_turns", "turn_limit", "token_limit", "max_tokens",
                      "output_limit", "length", "deadline", "budget")


def _count(usage, *keys):
    """The first of ``keys`` the usage states as a non-negative count, else None."""
    for key in keys:
        value = usage.get(key) if isinstance(usage, dict) else None
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return max(0, int(value))
    return None


def _clean_usage(usage):
    """The cockpit's standard usage dict from one Claude usage block, or None.

    Claude states its prompt count WITHOUT the cache reads (``input_tokens`` is
    fresh input; ``cache_read_input_tokens`` sits beside it), which is exactly
    the shape :func:`fleet_cockpit_vibe.new_tokens` charges as prompt + output
    when a separate cache figure is present: a long re-read prompt is reported,
    never charged twice against the runaway guard. ``total_tokens`` is the sum
    the strip shows.
    """
    if not isinstance(usage, dict):
        return None
    fresh = _count(usage, "input_tokens")
    output = _count(usage, "output_tokens")
    if fresh is None and output is None:
        return None
    clean = {"input_tokens": fresh or 0, "output_tokens": output or 0}
    cached = _count(usage, "cache_read_input_tokens", "cache_read_tokens")
    if cached is not None:
        clean["cache_read_input_tokens"] = cached
    written = _count(usage, "cache_creation_input_tokens",
                     "cache_creation_tokens")
    if written is not None:
        clean["cache_creation_input_tokens"] = written
    clean["total_tokens"] = (clean["input_tokens"] + clean["output_tokens"]
                             + clean.get("cache_read_input_tokens", 0)
                             + clean.get("cache_creation_input_tokens", 0))
    return clean


def stop_reason_for(status):
    """The engine's stop reason for one Claude result subtype (None = finished).

    ``success`` is a finished turn; ``error_max_turns`` and the other limit
    subtypes are a chunk boundary the engine continues past; anything else is
    returned as it came so the caller can decide (and never as a token).
    """
    text = str(status or "").strip().lower()
    if not text:
        return None
    if text in ("success", "ok", "done", "completed"):
        return None
    if "max_turns" in text or "max turns" in text:
        return "turn_limit"
    if "token" in text:
        return "token_limit"
    if any(word in text for word in CHUNK_STATUS_WORDS):
        return "turn_limit"
    if "timeout" in text or "time out" in text:
        return "timeout"
    if "cancel" in text or "interrupt" in text or "abort" in text:
        return "interrupted"
    return text


def looks_stale_session(text):
    """True when ``text`` says the CLI no longer knows the recorded session."""
    haystack = (text or "").lower()
    if not haystack:
        return False
    return any(phrase in haystack for phrase in STALE_SESSION_PHRASES)


def is_tool_step(step_type):
    """True when one streamed event is a tool effect rather than a reply."""
    text = str(step_type or "").lower()
    if text in ("assistant", "message", "text", "response", "answer"):
        return False
    return any(marker in text for marker in ("tool", "command", "mcp", "search"))


class StaleClaudeSession(ProviderUnavailableError):
    """The recorded Claude session is gone: the CLI answered "no conversation
    found". It is a provider-unavailable error (so a caller that cannot roll
    over still falls back exactly like an agy or vibe outage), and the runner
    itself rolls the conversation onto a fresh session when it can."""


class ClaudeSessions:
    """The cockpit session id -> Claude session id map, in a 0600 JSON file.

    ``claude`` is started with ``--session-id`` of our choosing and continued
    with ``--resume``, so the cockpit's own session id (which the store mints
    and rolls) stays the stable key. The file is small, rewritten atomically,
    and capped: the oldest entry is dropped first.
    """

    def __init__(self, path=None, max_entries=MAX_SESSIONS):
        self.path = None if path is None else str(path)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._sessions = {}
        if self.path:
            self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, UnicodeDecodeError, ValueError):
            return
        sessions = doc.get("sessions") if isinstance(doc, dict) else None
        if isinstance(sessions, dict):
            self._sessions = {str(key): str(value) for key, value in sessions.items()
                              if isinstance(key, str) and isinstance(value, str)
                              and value}

    def get(self, session_id):
        """The Claude session id for one cockpit session, or None."""
        with self._lock:
            return self._sessions.get(str(session_id))

    def set(self, session_id, claude_session_id):
        """Record (or refresh) one mapping and rewrite the file atomically."""
        key, value = str(session_id), str(claude_session_id)
        if not value:
            return
        with self._lock:
            self._sessions[key] = value
            while len(self._sessions) > self.max_entries:
                self._sessions.pop(next(iter(self._sessions)))
            self._write_locked()

    def forget(self, session_id):
        """Drop one mapping (a session the CLI no longer knows)."""
        with self._lock:
            if self._sessions.pop(str(session_id), None) is not None:
                self._write_locked()

    def _write_locked(self):
        if not self.path:
            return
        atomic_write_text(self.path,
                          json.dumps({"sessions": self._sessions},
                                     sort_keys=True))


class _ClaudeStreamReader(threading.Thread):
    """Read one Claude pipe line by line, counting steps as they arrive.

    Every assistant event the run streams is one step of the agent's loop and
    is handed to ``on_step(step, entry)``; a tool event is one effect. The last
    ``PREVIEW_CHARS`` characters printed are kept as an error tail. Fields are
    read under a lock: a leaked descendant can hold the pipe open long after
    the turn ended, so another thread may look here while this one is still
    writing. ``stop_callbacks()`` ends the callback stream -- a lingering
    reader must never report into a later turn.
    """

    def __init__(self, stream, on_step=None, parse=True):
        super().__init__(daemon=True)
        self.stream = stream
        self.on_step = on_step
        self.parse = parse
        self.steps = 0
        self.session_id = None
        self.status = None
        self.is_error = False
        self.response = None
        self.usage = None
        self.finished = threading.Event()
        self._lock = threading.Lock()
        self._live = threading.Event()
        self._live.set()
        self._preview = ""
        self._pieces = []
        self._plain = []
        self._saw_json = False

    def _remember(self, line):
        entry = line + "\n"
        with self._lock:
            text = self._preview + entry
            if len(text) > PREVIEW_CHARS:
                text = text[-PREVIEW_CHARS:]
            self._preview = text

    def preview(self):
        """The last ``PREVIEW_CHARS`` characters the pipe produced."""
        with self._lock:
            return self._preview.rstrip("\n")

    def stop_callbacks(self):
        """No more ``on_step`` calls: this reader's turn is finished."""
        self._live.clear()

    def step_count(self):
        with self._lock:
            return int(self.steps)

    def reply(self):
        """The run's assistant text: the result's answer, else the streamed
        text blocks joined, else the plain-text lines it printed ("") ."""
        with self._lock:
            if isinstance(self.response, str):
                return self.response
            if self._pieces:
                return "".join(self._pieces)
            if self._saw_json:
                return ""
            return "\n".join(self._plain).strip()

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

    def _absorb(self, doc):
        """Take one parsed event (called under the lock); returns the steps it
        completed, as ``(step_number, is_tool)``, for the caller's callbacks."""
        kind = doc.get("type")
        session = doc.get("session_id")
        if isinstance(session, str) and session:
            self.session_id = session
        if kind in ("system", "init"):
            return []
        if kind == "assistant":
            calls = []
            message = doc.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            tool_entry = None
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if (block.get("type") == "text"
                            and isinstance(block.get("text"), str)):
                        self._pieces.append(block["text"])
                    elif block.get("type") == "tool_use":
                        tool_entry = {"type": "effect", "role": "assistant"}
                        name = block.get("name")
                        if isinstance(name, str) and name.strip():
                            tool_entry["tool"] = name.strip()
                        inp = block.get("input")
                        if isinstance(inp, dict):
                            for key in ("command", "cmd"):
                                if isinstance(inp.get(key), str) and inp[key].strip():
                                    tool_entry["command"] = inp[key].strip()
                                    break
                            for key in ("description", "summary"):
                                if isinstance(inp.get(key), str) and inp[key].strip():
                                    tool_entry["summary"] = inp[key].strip()
                                    break
                            for key in ("file_path", "path", "pattern"):
                                if isinstance(inp.get(key), str) and inp[key].strip():
                                    tool_entry["path"] = inp[key].strip()
                                    break
            self.steps += 1
            entry = tool_entry if tool_entry is not None else {
                "type": "message", "role": "assistant"}
            calls.append((self.steps, entry))
            return calls
        if kind == "result":
            if isinstance(doc.get("subtype"), str):
                self.status = doc["subtype"]
            elif isinstance(doc.get("status"), str):
                self.status = doc["status"]
            self.is_error = bool(doc.get("is_error"))
            answer = doc.get("result")
            if isinstance(answer, str):
                self.response = answer
            usage = _clean_usage(doc.get("usage"))
            if usage is not None:
                self.usage = usage
            turns = doc.get("num_turns")
            if (isinstance(turns, int) and not isinstance(turns, bool)
                    and turns > self.steps):
                # A run that reports its turn count ran at least that many
                # steps, even when the events themselves were not streamed.
                self.steps = turns
            return []
        return []

    def _consume(self, line):
        try:
            doc = json.loads(line)
        except ValueError:
            with self._lock:
                self._plain.append(line)
            return
        if not isinstance(doc, dict):
            with self._lock:
                self._plain.append(line)
            return
        with self._lock:
            self._saw_json = True
            calls = self._absorb(doc)
        if self.on_step is None:
            return
        for step, entry in calls:
            # Outside the lock, and never after the turn it belongs to ended.
            if not self._live.is_set():
                return
            try:
                self.on_step(step, entry)
            except Exception:
                pass


class ClaudeRunner:
    """One headless ``claude -p`` invocation per turn, on a session the cockpit
    keeps across turns, strictly read-only.

    ``create()`` starts a new Claude session with an id this runner picks and
    records it; ``resume()`` continues it with ``--resume``, and a session the
    CLI no longer knows is forgotten and rolled over to a fresh one.
    ``model``/``effort`` are the resolved role's; ``--effort`` is only passed
    when the catalog says the CLI takes one for that model. ``strip_dirs`` are
    the directories (``fleet-submit``'s and the admin helper's) that must never
    appear on the child's ``PATH``.
    """

    provider = PROVIDER
    #: Default is full chat capability (same powers/guards as agy and vibe via
    #: SessionEnvMixin); pass ``read_only=True`` to restrict to read-only plan mode.
    read_only = False

    def __init__(self, cmd, model=DEFAULT_MODEL, effort=DEFAULT_EFFORT,
                 turn_timeout=300.0, supports_effort=True, sessions=None,
                 environ=None, strip_dirs=None,
                 preamble="", read_only=False):
        self.cmd = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if not self.cmd:
            raise ValueError("empty claude command")
        self.model = str(model or DEFAULT_MODEL)
        self.effort = str(effort or DEFAULT_EFFORT)
        self.supports_effort = bool(supports_effort)
        self.turn_timeout = float(turn_timeout)
        if self.turn_timeout <= 0:
            raise ValueError("turn timeout must be positive")
        self.sessions = sessions if sessions is not None else ClaudeSessions()
        self._environ = os.environ if environ is None else environ
        self.read_only = bool(read_only)
        self.strip_dirs = [str(item) for item in (strip_dirs or ()) if item]
        if preamble is None:
            self.preamble = READ_ONLY_PREAMBLE if self.read_only else ""
        else:
            self.preamble = str(preamble)

    # -- argv ---------------------------------------------------------------

    def _read_only_args(self):
        """The planner's own flags: plan mode plus a read-only tool set."""
        return [
            "--permission-mode", "plan",
            "--permission-prompts", "none",
            "--allowedTools", *READ_ONLY_TOOLS,
            "--disallowedTools", *DENIED_TOOLS,
        ]

    def _agent_args(self):
        """Full headless agent flags: same non-interactive permissions as agy/vibe."""
        return [
            "--permission-mode", "bypassPermissions",
            "--permission-prompts", "none",
        ]

    def _common_args(self):
        argv = self.cmd + ["--output-format", "json", "--model", self.model]
        if self.supports_effort:
            argv += ["--effort", self.effort]
        argv += self._read_only_args() if self.read_only else self._agent_args()
        if self.preamble:
            argv += ["--append-system-prompt", self.preamble]
        return argv

    def build_create_argv(self, prompt, session_id=None, time_limit=None,
                          waiting=None):
        """The argv of a new session: our own ``--session-id``, no ``--resume``."""
        argv = self._common_args()
        session_id = str(session_id or "") or str(uuid4())
        argv += ["--session-id", session_id]
        return argv + ["-p", str(prompt)]

    def build_resume_argv(self, prompt, claude_session_id, time_limit=None,
                          waiting=None):
        """The argv that continues one existing Claude session."""
        argv = self._common_args()
        argv += ["--resume", str(claude_session_id)]
        return argv + ["-p", str(prompt)]

    # -- the turn -----------------------------------------------------------

    def _env(self):
        """The child's environment.

        In read-only mode, strips admin/submit wiring and helper PATH entries.
        In normal boss/project mode, passes the base environment through so
        SessionEnvMixin controls submit_env and boss-only admin_env identically
        to agy and vibe.
        """
        if not self.read_only:
            return dict(self._environ)
        env = {}
        for key, value in self._environ.items():
            if key.startswith(STRIPPED_ENV_PREFIXES):
                continue
            env[key] = value
        path = env.get("PATH")
        if path and self.strip_dirs:
            dropped = set()
            for item in self.strip_dirs:
                dropped.add(os.path.abspath(os.path.expanduser(item)))
                dropped.add(os.path.realpath(os.path.expanduser(item)))
            kept = []
            for entry in path.split(os.pathsep):
                if not entry:
                    continue
                expanded = os.path.expanduser(entry)
                if (os.path.abspath(expanded) in dropped
                        or os.path.realpath(expanded) in dropped):
                    continue
                kept.append(entry)
            env["PATH"] = os.pathsep.join(kept)
        return env

    @staticmethod
    def _timeout(value, fallback):
        """One positive wall-clock timeout: never longer than the runner's."""
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return float(fallback)
        return max(0.01, min(float(value), float(fallback)))

    def _wait(self, proc, timeout, waiting=None, stop=None):
        """Wait for ``proc`` for at most ``timeout`` of the agent's own time.

        ``stop`` is the human's stop request: when it answers true the run is
        killed at once. ``waiting`` is accepted for the runner interface's
        sake (a plain-words confirmation card pauses the clock elsewhere); a
        read-only planner never asks one. Returns True when the run has to be
        killed.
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

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        """Start a new Claude session for this cockpit session and run it."""
        budget = budget or {}
        claude_session_id = str(uuid4())
        argv = self.build_create_argv(prompt, claude_session_id,
                                      time_limit=budget.get("time_limit"),
                                      waiting=budget.get("waiting"))
        result = self._run(argv, workdir, output_dir, on_step,
                           turn_timeout=budget.get("turn_timeout"),
                           waiting=budget.get("waiting"),
                           stop=budget.get("stop"), session_id=session_id)
        # The id the CLI was *started* with is what a later --resume needs; a
        # run that names its own (the same id) wins, one that names none cannot
        # lose the mapping.
        self.sessions.set(session_id, result.session_id or claude_session_id)
        return result

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        """Continue this cockpit session's Claude session.

        An unknown session (a fresh cockpit home, or a conversation that never
        got an answer) cannot be continued by id: that is the provider being
        unavailable for this turn. A session the CLI has forgotten is dropped
        and the same prompt is rolled over to a fresh session, so a stale id
        costs the conversation nothing but the context it no longer had.
        """
        claude_session_id = self.sessions.get(session_id)
        if not claude_session_id:
            raise ProviderUnavailableError(
                PROVIDER, "no claude session is recorded for this session")
        budget = budget or {}
        argv = self.build_resume_argv(prompt, claude_session_id,
                                      time_limit=budget.get("time_limit"),
                                      waiting=budget.get("waiting"))
        try:
            result = self._run(argv, workdir, output_dir, on_step,
                               turn_timeout=budget.get("turn_timeout"),
                               waiting=budget.get("waiting"),
                               stop=budget.get("stop"), session_id=session_id)
        except StaleClaudeSession:
            # The CLI no longer knows that session: the conversation carries on
            # from the prompt it already has, on a session this runner minted.
            return self.create(session_id, workdir, prompt, output_dir,
                               on_step, budget)
        if result.session_id and result.session_id != claude_session_id:
            self.sessions.set(session_id, result.session_id)
        return result

    def _run(self, argv, workdir, output_dir, on_step=None, turn_timeout=None,
             waiting=None, stop=None, session_id=None):
        os.makedirs(os.path.dirname(str(output_dir)), mode=0o700, exist_ok=True)
        os.chmod(os.path.dirname(str(output_dir)), 0o700)
        os.makedirs(output_dir, mode=0o700, exist_ok=True)
        os.chmod(output_dir, 0o700)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(workdir),
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except FileNotFoundError as error:
            raise ProviderUnavailableError(
                PROVIDER, "the claude CLI is not installed",
                raw=str(error)) from None
        except OSError as error:
            raise ProviderUnavailableError(
                PROVIDER, "the claude CLI could not be started: %s"
                % (error.strerror or error), raw=str(error)) from None
        out_reader = _ClaudeStreamReader(proc.stdout, on_step, parse=True)
        err_reader = _ClaudeStreamReader(proc.stderr, None, parse=False)
        out_reader.start()
        err_reader.start()
        timed_out = self._wait(proc, self._timeout(turn_timeout, self.turn_timeout),
                               waiting=waiting, stop=stop)
        stopped = bool(stop is not None and stop())
        if timed_out:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                pass
        deadline = time.monotonic() + KILL_GRACE
        for thread in (out_reader, err_reader):
            thread.join(max(0.0, deadline - time.monotonic()))
        # The turn is over for this reader: a leaked descendant still draining
        # its pipe must not report steps into whatever runs next.
        out_reader.stop_callbacks()
        if stopped:
            return self._result(out_reader, stop_reason="stopped")
        if timed_out:
            return self._result(out_reader, stop_reason="timeout")
        stderr = err_reader.preview()
        combined = stderr or out_reader.preview()
        if proc.returncode != 0:
            if looks_stale_session(combined) or looks_stale_session(
                    str(out_reader.status)):
                if session_id is not None:
                    self.sessions.forget(session_id)
                raise StaleClaudeSession(
                    PROVIDER, "claude no longer knows this session",
                    raw=tail(combined)) from None
            unavailable = (looks_provider_unavailable(combined)
                           or looks_provider_unavailable(str(out_reader.status)))
            if unavailable:
                raise ProviderUnavailableError(
                    PROVIDER, "claude is unavailable (signed out or out of quota)",
                    raw=tail(combined)) from None
            raise ProviderUnavailableError(
                PROVIDER, "claude exited with status %d" % proc.returncode,
                raw=tail(combined)) from None
        status_text = out_reader.status or ""
        if out_reader.is_error:
            # The CLI answered with a failure result on a zero exit. A quota or
            # a sign-out reads as unavailable -- that is what lets the chat
            # fall back -- and any other subtype keeps its own name as the
            # reason instead of pretending the turn was served.
            # Only the CLI's own words count here -- the subtype and the
            # result's message, never the prompt, which is the human's text.
            if (looks_provider_unavailable(status_text)
                    or looks_provider_unavailable(out_reader.reply())):
                raise ProviderUnavailableError(
                    PROVIDER, "claude is unavailable (signed out or out of quota)",
                    raw=tail(out_reader.preview())) from None
            raise ProviderUnavailableError(
                PROVIDER, "claude reported an error (%s)"
                % (status_text or "unknown"), raw=tail(out_reader.preview())) from None
        if looks_provider_unavailable(status_text):
            # 429 / signed out can also arrive as a plain status line.
            raise ProviderUnavailableError(
                PROVIDER, "claude is unavailable (signed out or out of quota)",
                raw=tail(status_text) or tail(out_reader.preview())) from None
        status_reason = stop_reason_for(status_text)
        if status_reason is None and not out_reader.reply():
            raise ProviderUnavailableError(
                PROVIDER, "claude produced no answer",
                raw=tail(stderr) or tail(out_reader.preview())) from None
        return self._result(out_reader, stop_reason=status_reason)

    @staticmethod
    def _result(reader, stop_reason=None):
        """One TurnResult from what the stream said (never a token)."""
        usage = reader.usage
        steps = reader.step_count()
        reply = reader.reply() or ""
        result = TurnResult(reply, stop_reason is not None, usage,
                            stop_reason=stop_reason, steps=steps)
        result.session_id = reader.session_id
        return result
