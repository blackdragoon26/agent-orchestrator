"""Subprocess wrapper around the Antigravity CLI (``agy``) for the cockpit
server: the Neon boss's chat session, with the same session/streaming contract
as the Vibe runner (:class:`fleet_cockpit_vibe.VibeRunner`).

Verified against ``agy --output-format stream-json`` on vivobook (agy 1.5.31):
one JSON object per line, in three shapes --

    {"event": "init", "conversation_id": "<uuid>", "init": {"model": ..., ...}}
    {"event": "step_update", "step_update": {"conversation_id": "<uuid>",
        "step_index": 1, "state": "ACTIVE"|"DONE", "step_type": "agent_response",
        "text_delta": "ok", "usage": {...}}}
    {"event": "result", "result": {"conversation_id": "<uuid>",
        "status": "SUCCESS", "response": "ok\\n", "num_turns": 1, "usage": {...}}}

The conversation id is snake_case, and resuming with ``--conversation <id>``
keeps the same id while ``step_index`` carries on where it left off. ``agy`` has
no ``--max-turns``/``--max-tokens``: its only limit is ``--print-timeout``,
which is why the caller's one hidden runaway guard (tokens and wall clock) is
what bounds a message, and why a stopped chunk can always be continued.

There is no ``--session-id`` either, so the cockpit's own session id (a uuid4
the store mints per conversation) is mapped onto the agy conversation id in a
0600 file under the cockpit home: a server restart can still resume the same
agy conversation.

Threat model as in the Vibe runner: the prompt is user input, so the argv is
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

from fleet_ai_config import atomic_write_text
from fleet_cockpit_vibe import (
    KILL_GRACE,
    ProviderUnavailableError,
    TurnResult,
    _kill_process_group,
    looks_provider_unavailable,
    tail,
)

# The provider's name in the settings catalog and in every runner's payload:
# "agy" is only the CLI's own name (fleet_ai_config canonicalizes it to this).
PROVIDER = "antigravity"
DEFAULT_EFFORT = "high"
#: How much longer than the guard ``--print-timeout`` is asked for, so the
#: CLI's own unpausable wall clock cannot kill a run that is sitting on a
#: plain-words y/n card: the card stays answerable for an hour (see
#: ``fleet_cockpit_admin.DEFAULT_CONFIRM_TTL``) and the CLI must outlive it.
DEFAULT_CONFIRM_ALLOWANCE = 3900.0
SESSIONS_NAME = "agy_sessions.json"
MAX_SESSIONS = 200
# Step types that are the agent's own loop (a model call or a tool effect). The
# user's own message and system notices are not steps.
NON_STEP_TYPES = frozenset({"user_input", "system_message", "system"})
TOOL_STEP_MARKERS = ("tool", "command", "mcp", "browser", "subagent", "search")
PREVIEW_CHARS = 4000
# Result statuses that mean "the run stopped on a limit, the message may be
# continued silently" -- the same names the chat engine continues past.
CHUNK_STATUS_WORDS = ("turn_limit", "token_limit", "max_turns", "max_output",
                      "length", "deadline", "budget")


def _clean_usage(usage):
    """{input_tokens, output_tokens, total_tokens} from an agy usage block, or
    None when it does not carry the trio."""
    if not isinstance(usage, dict):
        return None
    clean = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        clean[key] = int(value)
    return clean


def stop_reason_for(status):
    """The engine's stop reason for one agy result status (None = finished).

    The first four names are the chat engine's own chunk-stop reasons, so a
    status that maps onto one of them is continued silently; anything else ends
    the message with a plain-words note.
    """
    if not isinstance(status, str) or not status.strip():
        return None
    text = status.strip().lower()
    if text in ("success", "ok", "completed", "done", "finished"):
        return None
    if "token" in text and "limit" in text:
        return "token_limit"
    if "turn" in text and "limit" in text:
        return "turn_limit"
    if "deadline" in text or "budget" in text:
        return "deadline"
    if "timeout" in text or "time out" in text:
        return "timeout"
    if "cancel" in text or "interrupt" in text or "abort" in text:
        return "interrupted"
    if "limit" in text or "length" in text or "max_" in text:
        # Any other exhaustion (steps, output size): one more chunk carries the
        # message on, exactly as a vibe turn_limit does.
        return "turn_limit"
    return text


def is_tool_step(step_type):
    """True when one agy step is a tool effect rather than a model reply."""
    text = str(step_type or "").lower()
    if text in ("agent_response", "response", "message", "answer"):
        return False
    return any(marker in text for marker in TOOL_STEP_MARKERS)


def _agy_step_entry(payload, tool):
    """Build a TurnBoard-compatible streamed entry from one agy ``step_update``.

    Extracts any tool name, shell command, summary, path or description the CLI
    attached so the live chat strip and Agents box can show what the chat is
    really doing (and on which machine) instead of bare ``thinking (step N)``.
    """
    entry = {"type": "effect" if tool else "message", "role": "assistant"}
    if not isinstance(payload, dict):
        return entry
    step_type = payload.get("step_type")
    if tool and isinstance(step_type, str) and step_type.strip():
        entry["step_type"] = step_type.strip()
    sources = [payload]
    for nested_key in ("tool_call", "function_call", "action", "tool",
                       "run_command", "command_status", "arguments", "args",
                       "input", "params", "metadata"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            sources.append(nested)
            for inner_key in ("arguments", "args", "input", "params"):
                inner = nested.get(inner_key)
                if isinstance(inner, dict):
                    sources.append(inner)
    for src in sources:
        if "tool" not in entry:
            for key in ("tool_name", "tool", "name", "function"):
                val = src.get(key)
                if isinstance(val, str) and val.strip():
                    entry["tool"] = val.strip()
                    break
        if "command" not in entry:
            for key in ("command", "cmd", "command_line", "CommandLine"):
                val = src.get(key)
                if isinstance(val, str) and val.strip():
                    entry["command"] = val.strip()
                    break
        if "summary" not in entry:
            for key in ("tool_summary", "toolSummary", "summary", "description", "title"):
                val = src.get(key)
                if isinstance(val, str) and val.strip():
                    entry["summary"] = val.strip()
                    break
        if "path" not in entry:
            for key in ("path", "file_path", "Path", "target_file", "TargetFile"):
                val = src.get(key)
                if isinstance(val, str) and val.strip():
                    entry["path"] = val.strip()
                    break
    if entry.get("command") or entry.get("tool") or entry.get("summary") or entry.get("path"):
        if tool or entry.get("command") or entry.get("tool"):
            entry["type"] = "effect"
    return entry


class AgySessions:
    """The cockpit session id -> agy conversation id map, in a 0600 JSON file.

    ``agy`` has no way to resume by an id of our choosing, so the cockpit's own
    session id (which the store mints and rolls) is the stable key and the agy
    conversation id is the value. The file is small, rewritten atomically, and
    capped: the oldest entry is dropped first, so a long-lived cockpit cannot
    grow it without bound.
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
        """The agy conversation id for one cockpit session, or None."""
        with self._lock:
            return self._sessions.get(str(session_id))

    def set(self, session_id, conversation_id):
        """Record (or refresh) one mapping and rewrite the file atomically."""
        key, value = str(session_id), str(conversation_id)
        if not value:
            return
        with self._lock:
            self._sessions[key] = value
            while len(self._sessions) > self.max_entries:
                self._sessions.pop(next(iter(self._sessions)))
            self._write_locked()

    def forget(self, session_id):
        """Drop one mapping (a session the provider no longer knows)."""
        with self._lock:
            if self._sessions.pop(str(session_id), None) is not None:
                self._write_locked()

    def _write_locked(self):
        if not self.path:
            return
        # The temp file is 0600 from the moment it exists and is replaced into
        # place inside a 0700 parent: no umask race, and a write that fails
        # part way leaves no temp file behind.
        atomic_write_text(self.path,
                          json.dumps({"sessions": self._sessions},
                                     sort_keys=True))


class _AgyStreamReader(threading.Thread):
    """Read one agy pipe line by line, counting steps as they arrive.

    Every new step the agent's own loop takes bumps ``steps`` and is handed to
    ``on_step(step, entry)``; the last ``PREVIEW_CHARS`` characters printed are
    kept as an error tail. Fields are read under a lock: a leaked descendant can
    hold the pipe open long after the turn ended, so another thread may look
    here while this one is still writing. ``stop_callbacks()`` ends the callback
    stream -- a lingering reader must never report into a later turn.
    """

    def __init__(self, stream, on_step=None, parse=True):
        super().__init__(daemon=True)
        self.stream = stream
        self.on_step = on_step
        self.parse = parse
        self.steps = 0
        self.conversation_id = None
        self.status = None
        self.response = None
        self.usage = None
        self.finished = threading.Event()
        self._lock = threading.Lock()
        self._live = threading.Event()
        self._live.set()
        self._preview = ""
        self._seen_steps = set()
        self._step_details = {}
        self._pieces = []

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
        """The run's assistant text: the result's response, else the streamed
        agent_response deltas joined ("" when it produced none)."""
        with self._lock:
            if isinstance(self.response, str):
                return self.response
            return "".join(self._pieces)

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
        event = doc.get("event")
        if event == "init":
            conversation = doc.get("conversation_id")
            if isinstance(conversation, str) and conversation:
                self.conversation_id = conversation
            return []
        if event == "step_update":
            payload = doc.get("step_update")
            if not isinstance(payload, dict):
                return []
            conversation = payload.get("conversation_id")
            if isinstance(conversation, str) and conversation:
                self.conversation_id = conversation
            usage = _clean_usage(payload.get("usage"))
            if usage is not None:
                self.usage = usage
            step_type = payload.get("step_type")
            text = payload.get("text_delta")
            if isinstance(text, str) and text and not is_tool_step(step_type):
                self._pieces.append(text)
            index = payload.get("step_index")
            if (isinstance(index, int) and not isinstance(index, bool)
                    and str(step_type or "").lower() not in NON_STEP_TYPES):
                tool = is_tool_step(step_type)
                entry = _agy_step_entry(payload, tool)
                sig = (entry.get("type"), entry.get("tool"),
                       entry.get("command"), entry.get("summary"),
                       entry.get("path"))
                if index not in self._seen_steps:
                    self._seen_steps.add(index)
                    self._step_details[index] = sig
                    self.steps += 1
                    return [(self.steps, entry)]
                if sig != self._step_details.get(index) and (
                        entry.get("command") or entry.get("summary")
                        or entry.get("tool") or entry.get("path")):
                    self._step_details[index] = sig
                    return [(self.steps, entry)]
            return []
        if event == "result":
            payload = doc.get("result")
            if not isinstance(payload, dict):
                return []
            conversation = payload.get("conversation_id")
            if isinstance(conversation, str) and conversation:
                self.conversation_id = conversation
            if isinstance(payload.get("status"), str):
                self.status = payload["status"]
            if isinstance(payload.get("response"), str):
                self.response = payload["response"]
            usage = _clean_usage(payload.get("usage"))
            if usage is not None:
                self.usage = usage
            return []
        return []

    def _consume(self, line):
        try:
            doc = json.loads(line)
        except ValueError:
            return
        if not isinstance(doc, dict):
            return
        with self._lock:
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


class AgyRunner:
    """One ``agy --print`` invocation per turn, on a conversation the cockpit
    keeps across turns.

    ``create()`` starts a new agy conversation and records the id it answers
    with; ``resume()`` continues it with ``--conversation``. ``model`` and
    ``effort`` are the resolved boss role's: ``--effort`` is only ever passed to
    a model whose catalog entry says the CLI takes one (the Gemini names already
    carry their effort), and a model without one is never handed the flag.
    ``budget`` is what the caller's hidden guard has left: ``time_limit``
    becomes agy's own ``--print-timeout`` -- with ``confirm_allowance`` added
    whenever ``waiting`` says a confirmation card can appear, because that
    deadline cannot be paused -- and ``turn_timeout`` our hard kill, which
    ``waiting`` pauses for as long as a card is pending.
    """

    provider = PROVIDER

    def __init__(self, cmd, model, effort=DEFAULT_EFFORT, turn_timeout=300.0,
                 supports_effort=False, sessions=None, environ=None,
                 confirm_allowance=DEFAULT_CONFIRM_ALLOWANCE):
        self.cmd = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if not self.cmd:
            raise ValueError("empty agy command")
        self.model = str(model)
        self.effort = str(effort or DEFAULT_EFFORT)
        self.supports_effort = bool(supports_effort)
        self.turn_timeout = float(turn_timeout)
        if self.turn_timeout <= 0:
            raise ValueError("turn timeout must be positive")
        self.sessions = sessions if sessions is not None else AgySessions()
        self._environ = os.environ if environ is None else environ
        allowance = float(confirm_allowance)
        if allowance < 0:
            raise ValueError("confirm allowance must not be negative")
        self.confirm_allowance = allowance

    # -- argv ---------------------------------------------------------------

    @staticmethod
    def _print_timeout(value):
        """agy's own ``--print-timeout`` in whole seconds: the CLI takes whole
        seconds, so a sub-second budget still means one second -- never ``0s``,
        never a negative deadline.

        The flag runs on agy's wall clock and cannot be paused after the child
        starts, so it only ever carries the guard's remaining agent time plus
        the confirm allowance (see :meth:`_deadline`): a run that sits on a
        plain-words y/n is bounded by the pause-aware hard kill in ``_wait``,
        never by this deadline.
        """
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return None
        return max(1, int(value))

    def _deadline(self, time_limit, waiting=None):
        """The ``--print-timeout`` of one run, in whole seconds.

        The CLI's own deadline cannot be paused after the child has started, so
        a run that may sit on a plain-words y/n card is handed the guard's
        remaining time *plus* the allowance the card's own wait needs
        (``confirm_allowance``, the server's confirm ttl). Our pause-aware hard
        kill in :meth:`_wait` stays the real limit: the allowance only stops
        agy from killing a turn the human is still answering.
        """
        if waiting is None:
            return self._print_timeout(time_limit)
        if isinstance(time_limit, bool) or not isinstance(time_limit, (int, float)):
            return None
        if time_limit <= 0:
            return None
        return self._print_timeout(float(time_limit) + self.confirm_allowance)

    def build_create_argv(self, prompt, time_limit=None, waiting=None):
        """The argv of a new conversation: no --conversation, no --effort on a
        model that does not take one."""
        argv = self.cmd + [
            "--dangerously-skip-permissions",
            "--model", self.model,
            "--output-format", "stream-json",
        ]
        if self.supports_effort:
            argv += ["--effort", self.effort]
        seconds = self._deadline(time_limit, waiting)
        if seconds is not None:
            argv += ["--print-timeout", "%ds" % seconds]
        return argv + ["--print=" + str(prompt)]

    def build_resume_argv(self, prompt, conversation_id, time_limit=None,
                          waiting=None):
        """The argv that continues one existing agy conversation."""
        argv = self.cmd + [
            "--dangerously-skip-permissions",
            "--conversation", str(conversation_id),
            "--model", self.model,
            "--output-format", "stream-json",
        ]
        if self.supports_effort:
            argv += ["--effort", self.effort]
        seconds = self._deadline(time_limit, waiting)
        if seconds is not None:
            argv += ["--print-timeout", "%ds" % seconds]
        return argv + ["--print=" + str(prompt)]

    # -- the turn -----------------------------------------------------------

    def _env(self):
        return dict(self._environ)

    @staticmethod
    def _timeout(value, fallback):
        """One positive wall-clock timeout: never longer than the runner's."""
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return float(fallback)
        return max(0.01, min(float(value), float(fallback)))

    def _wait(self, proc, timeout, waiting=None, stop=None):
        """Wait for ``proc`` for at most ``timeout`` of the agent's own time.

        A run blocked on a pending confirmation keeps running while the human
        thinks: every poll that finds ``waiting()`` true pushes the deadline out
        by the time that poll just spent. ``stop`` is the human's stop request:
        when it answers true the run is killed at once. Returns True when the
        run has to be killed.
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
        """Start a new agy conversation for this cockpit session and run it."""
        budget = budget or {}
        argv = self.build_create_argv(prompt, time_limit=budget.get("time_limit"),
                                      waiting=budget.get("waiting"))
        result = self._run(argv, workdir, output_dir, on_step,
                           turn_timeout=budget.get("turn_timeout"),
                           waiting=budget.get("waiting"),
                           stop=budget.get("stop"))
        if result.conversation_id:
            self.sessions.set(session_id, result.conversation_id)
        return result

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        """Continue this cockpit session's agy conversation.

        An unknown session (a fresh cockpit home, or a conversation that never
        got an answer) cannot be continued by id: that is the provider being
        unavailable for this turn, so the caller falls back and says so in plain
        words instead of silently starting a different conversation.
        """
        conversation_id = self.sessions.get(session_id)
        if not conversation_id:
            raise ProviderUnavailableError(
                PROVIDER, "no agy conversation is recorded for this session")
        budget = budget or {}
        argv = self.build_resume_argv(prompt, conversation_id,
                                      time_limit=budget.get("time_limit"),
                                      waiting=budget.get("waiting"))
        result = self._run(argv, workdir, output_dir, on_step,
                           turn_timeout=budget.get("turn_timeout"),
                           waiting=budget.get("waiting"),
                           stop=budget.get("stop"))
        if result.conversation_id and result.conversation_id != conversation_id:
            self.sessions.set(session_id, result.conversation_id)
        return result

    def _run(self, argv, workdir, output_dir, on_step=None, turn_timeout=None,
             waiting=None, stop=None):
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
                PROVIDER, "the agy CLI is not installed",
                raw=str(error)) from None
        except OSError as error:
            raise ProviderUnavailableError(
                PROVIDER, "the agy CLI could not be started: %s"
                % (error.strerror or error), raw=str(error)) from None
        out_reader = _AgyStreamReader(proc.stdout, on_step, parse=True)
        err_reader = _AgyStreamReader(proc.stderr, None, parse=False)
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
            # The human stopped this turn: what it answered before the kill is
            # still theirs, and the stop reason says why it ended.
            return self._result(out_reader, stop_reason="stopped")
        if timed_out:
            return self._result(out_reader, stop_reason="timeout")
        stderr = err_reader.preview()
        if proc.returncode != 0:
            unavailable = looks_provider_unavailable(stderr) or looks_provider_unavailable(
                out_reader.preview()) or looks_provider_unavailable(str(out_reader.status))
            if unavailable:
                raise ProviderUnavailableError(
                    PROVIDER, "agy is unavailable (signed out or out of quota)",
                    raw=tail(stderr) or tail(out_reader.preview())) from None
            raise ProviderUnavailableError(
                PROVIDER, "agy exited with status %d" % proc.returncode,
                raw=tail(stderr) or tail(out_reader.preview())) from None
        status_text = out_reader.status or ""
        if looks_provider_unavailable(status_text):
            # 429 / RESOURCE_EXHAUSTED / signed out arrive as a result status,
            # not as a failing exit code.
            raise ProviderUnavailableError(
                PROVIDER, "agy is unavailable (signed out or out of quota)",
                raw=tail(status_text)) from None
        status_reason = stop_reason_for(status_text)
        if status_reason is None and not out_reader.reply():
            # Whatever the run said on stderr, an exit-0 run that answered
            # nothing did not serve this turn: the tail is for the log only.
            raise ProviderUnavailableError(
                PROVIDER, "agy produced no answer",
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
        result.conversation_id = reader.conversation_id
        # agy counts from the start of the conversation, not per run.
        result.running_total = True
        return result
