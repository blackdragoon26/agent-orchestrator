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
"""

import json
import os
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
PREVIEW_CHARS = 4000


class VibeFailure(Exception):
    """The turn failed before producing a usable reply. `message` is sent to
    the HTTP client as the 500 body; `raw` (a stdout/stderr tail) is for the
    server log only and is never returned to the client."""

    def __init__(self, message, raw=None):
        super().__init__(message)
        self.message = " ".join(str(message).split())
        self.raw = raw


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
    {input_tokens, output_tokens, total_tokens} trio."""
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


def read_usage(output_dir):
    """usage from <output_dir>/export.json as {input_tokens, output_tokens,
    total_tokens}, or None when the file is missing or has no usage."""
    return read_export(output_dir).get("usage")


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
    never breaks the read). Everything the child printed is kept as a bounded
    preview for error tails.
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
        self._preview = []
        self._preview_chars = 0

    def _remember(self, line):
        if self._preview_chars >= PREVIEW_CHARS:
            return
        self._preview.append(line)
        self._preview_chars += len(line) + 1

    def preview(self):
        return "\n".join(self._preview)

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
            if self.on_step is not None:
                try:
                    self.on_step(self.steps, entry)
                except Exception:
                    pass

    def reply(self):
        return reply_from_entries(self.entries)


class VibeRunner:
    """One vibe CLI invocation per turn. `cmd` is the argv prefix (--vibe-cmd);
    create() starts a session pinned to a workdir and model, resume() reuses
    the session and must not carry --workdir/--model again.

    ``--max-turns``/``--max-tokens``/``--time-limit`` are the per-subprocess
    chunk limits: the server passes its runaway-guard numbers here, so vibe
    never stops a message on its own tiny defaults and the caller's loop sees a
    chunk boundary it may continue past."""

    def __init__(self, cmd, vibe_home, model, max_turns, max_tokens, time_limit,
                 turn_timeout, environ=None):
        self.cmd = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if not self.cmd:
            raise ValueError("empty vibe command")
        self.vibe_home = os.path.abspath(os.path.expanduser(str(vibe_home)))
        self.model = str(model)
        self.max_turns = int(max_turns)
        self.max_tokens = int(max_tokens)
        self.time_limit = int(time_limit)
        self.turn_timeout = float(turn_timeout)
        if self.turn_timeout <= 0:
            raise ValueError("turn timeout must be positive")
        self._environ = os.environ if environ is None else environ

    def build_create_argv(self, session_id, workdir, prompt, output_dir):
        return self.cmd + [
            "-p", prompt,
            "--session-id", str(session_id),
            "--workdir", os.path.abspath(str(workdir)),
            "--model", self.model,
            "--output", "streaming",
            "--output-dir", str(output_dir),
            "--max-turns", str(self.max_turns),
            "--max-tokens", str(self.max_tokens),
            "--time-limit", str(self.time_limit),
            "--auto-approve",
        ]

    def build_resume_argv(self, session_id, prompt, output_dir):
        # --workdir and --model are decided by the create call; vibe refuses
        # or ignores them on resume, so they are not passed again.
        return self.cmd + [
            "-p", prompt,
            "--resume", str(session_id),
            "--output", "streaming",
            "--output-dir", str(output_dir),
            "--max-turns", str(self.max_turns),
            "--max-tokens", str(self.max_tokens),
            "--time-limit", str(self.time_limit),
        ]

    def _env(self):
        env = dict(self._environ)
        env["VIBE_HOME"] = self.vibe_home
        return env

    def create(self, session_id, workdir, prompt, output_dir, on_step=None):
        """Start a new session in workdir and run the prompt."""
        return self._run(self.build_create_argv(session_id, workdir, prompt, output_dir),
                         workdir, output_dir, on_step)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None):
        """Continue the session; workdir is only the process cwd (the session
        already remembers its own)."""
        return self._run(self.build_resume_argv(session_id, prompt, output_dir),
                         workdir, output_dir, on_step)

    def _run(self, argv, workdir, output_dir, on_step=None):
        os.makedirs(os.path.dirname(str(output_dir)), mode=0o700, exist_ok=True)
        os.chmod(os.path.dirname(str(output_dir)), 0o700)
        os.makedirs(output_dir, mode=0o700, exist_ok=True)
        os.chmod(output_dir, 0o700)
        proc = subprocess.Popen(
            argv,
            cwd=str(workdir),
            env=self._env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        out_reader = _StreamReader(proc.stdout, on_step, parse=True)
        err_reader = _StreamReader(proc.stderr, None, parse=False)
        out_reader.start()
        err_reader.start()
        timed_out = False
        try:
            proc.wait(timeout=self.turn_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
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
        # A reader still waiting on a descriptor a descendant kept open is left
        # to its own daemon thread: it closes its pipe when that write end
        # finally goes away. Joining (or closing from here) would trade the
        # hang for a deadlock, and the turn must answer now.
        if timed_out:
            return TurnResult("", True, read_usage(output_dir), stop_reason="timeout",
                              steps=out_reader.steps)
        return self._finish(proc.returncode, out_reader, err_reader.preview(),
                            output_dir)

    def _finish(self, returncode, out_reader, stderr, output_dir):
        info = read_export(output_dir)
        stopped_codes = STOPPED_EXIT_CODES + tuple(-s for s in STOPPED_SIGNALS)
        context_too_long = info.get("error_code") == CONTEXT_ERROR_CODE
        steps = max(out_reader.steps, info.get("steps") or 0)
        reply = out_reader.reply() or ""
        if context_too_long:
            # The prompt no longer fits the model window: a stop the caller
            # answers with a fresh session, whatever exit code vibe chose.
            return TurnResult(reply, True, info.get("usage"),
                              stop_reason="context_too_long",
                              context_too_long=True, steps=steps)
        if returncode in stopped_codes:
            reason = info.get("outcome")
            if not reason:
                reason = ("limit" if returncode in STOPPED_EXIT_CODES
                          else "interrupted")
            return TurnResult(reply, True, info.get("usage"), stop_reason=reason,
                              context_too_long=context_too_long, steps=steps)
        if returncode == 0:
            # Any parsed entry means the run spoke our format; a turn whose
            # assistant entry carries no text is an empty reply, not a
            # failure. A "Tool call denied:" line in stderr is not an error
            # either: the reply is kept as-is.
            if out_reader.entries:
                return TurnResult(reply, False, info.get("usage"),
                                  context_too_long=context_too_long, steps=steps)
            raise VibeFailure("vibe output unreadable",
                              raw=tail(out_reader.preview()) + "\n" + tail(stderr))
        detail = tail(stderr) or ("vibe exited with status %d" % returncode)
        raise VibeFailure(detail, raw=tail(stderr))
