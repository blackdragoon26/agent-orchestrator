"""Subprocess wrapper around the Vibe CLI for the cockpit server.

Threat model: the prompt we hand to vibe is user input from the TUI, so the
argv is always a list (never a shell string), the process runs in its own
session with stdin closed, and on our side a timeout kills the whole process
group. stdout/stderr are captured as text but never logged whole — only short
tails, and never a token. Stdlib only.
"""

import json
import os
import shlex
import signal
import subprocess

TAIL_CHARS = 400
KILL_GRACE = 5.0
STOPPED_EXIT_CODES = (3,)
STOPPED_SIGNALS = (signal.SIGTERM, signal.SIGINT)


class VibeFailure(Exception):
    """The turn failed before producing a usable reply. `message` is sent to
    the HTTP client as the 500 body; `raw` (a stdout/stderr tail) is for the
    server log only and is never returned to the client."""

    def __init__(self, message, raw=None):
        super().__init__(message)
        self.message = " ".join(str(message).split())
        self.raw = raw


class TurnResult:
    """One finished vibe turn: reply text, whether it was stopped, and the
    usage dict from export.json (None when absent)."""

    def __init__(self, reply, stopped, usage):
        self.reply = reply
        self.stopped = stopped
        self.usage = usage


def tail(text, limit=TAIL_CHARS):
    """The last `limit` characters of text, for logs and error messages."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def last_stderr_line(stderr):
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def parse_reply(stdout_text):
    """Extract the assistant reply from vibe's headless --output json: a JSON
    array of conversation entries; the reply is the joined text of the last
    entry with type == "message" and role == "assistant". Raises ValueError
    when the output is not such an array or has no assistant message."""
    try:
        doc = json.loads(stdout_text)
    except ValueError as error:
        raise ValueError("stdout is not JSON: %s" % error)
    if not isinstance(doc, list):
        raise ValueError("stdout is not a JSON array")
    reply = None
    for entry in doc:
        if (isinstance(entry, dict) and entry.get("type") == "message"
                and entry.get("role") == "assistant"):
            parts = []
            content = entry.get("content")
            if isinstance(content, list):
                for part in content:
                    if (isinstance(part, dict) and part.get("type") == "text"
                            and isinstance(part.get("text"), str)):
                        parts.append(part["text"])
            reply = "".join(parts)
    if reply is None:
        raise ValueError("no assistant message entry in the output")
    return reply


def read_usage(output_dir):
    """usage from <output_dir>/export.json as {input_tokens, output_tokens,
    total_tokens}, or None when the file is missing or has no usage."""
    try:
        with open(os.path.join(str(output_dir), "export.json"), "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    usage = doc.get("usage") if isinstance(doc, dict) else None
    if not isinstance(usage, dict):
        return None
    result = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        result[key] = int(value)
    return result


def _kill_process_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


class VibeRunner:
    """One vibe CLI invocation per turn. `cmd` is the argv prefix (--vibe-cmd);
    create() starts a session pinned to a workdir and model, resume() reuses
    the session and must not carry --workdir/--model again."""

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
            "--output", "json",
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
            "--output", "json",
            "--output-dir", str(output_dir),
            "--max-turns", str(self.max_turns),
            "--max-tokens", str(self.max_tokens),
            "--time-limit", str(self.time_limit),
        ]

    def _env(self):
        env = dict(self._environ)
        env["VIBE_HOME"] = self.vibe_home
        return env

    def create(self, session_id, workdir, prompt, output_dir):
        """Start a new session in workdir and run the prompt."""
        return self._run(self.build_create_argv(session_id, workdir, prompt, output_dir),
                         workdir, output_dir)

    def resume(self, session_id, workdir, prompt, output_dir):
        """Continue the session; workdir is only the process cwd (the session
        already remembers its own)."""
        return self._run(self.build_resume_argv(session_id, prompt, output_dir),
                         workdir, output_dir)

    def _run(self, argv, workdir, output_dir):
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
        try:
            stdout, stderr = proc.communicate(timeout=self.turn_timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            try:
                stdout, stderr = proc.communicate(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                # A descendant that left the process group still holds the
                # pipes: stop waiting on it, drop the pipes and answer the
                # turn as stopped rather than wedging this conversation.
                for stream in (proc.stdout, proc.stderr):
                    try:
                        stream.close()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=KILL_GRACE)
                except subprocess.TimeoutExpired:
                    pass
                stdout, stderr = "", ""
            return TurnResult("stopped: timeout", True, read_usage(output_dir))
        return self._finish(proc.returncode, stdout, stderr, output_dir)

    def _finish(self, returncode, stdout, stderr, output_dir):
        stopped_codes = STOPPED_EXIT_CODES + tuple(-s for s in STOPPED_SIGNALS)
        if returncode in stopped_codes:
            reason = last_stderr_line(stderr)
            if reason.casefold().startswith("stopped:"):
                reason = reason.split(":", 1)[1].strip()
            return TurnResult("stopped: " + reason if reason else "stopped",
                              True, read_usage(output_dir))
        if stdout and stdout.strip():
            try:
                reply = parse_reply(stdout)
            except ValueError:
                raise VibeFailure("vibe output unreadable",
                                  raw=tail(stdout) + "\n" + tail(stderr)) from None
            # A "Tool call denied:" line in stderr is not an error: the reply
            # is kept as-is.
            return TurnResult(reply, False, read_usage(output_dir))
        if returncode == 0:
            raise VibeFailure("vibe output unreadable", raw=tail(stderr))
        detail = tail(stderr) or ("vibe exited with status %d" % returncode)
        raise VibeFailure(detail, raw=tail(stderr))
