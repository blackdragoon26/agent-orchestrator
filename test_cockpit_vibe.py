"""Behavioral tests for fleet_cockpit_vibe.py: the create/resume argv, reply
extraction, usage from export.json, stopped turns, timeouts that kill the
process group, and failure mapping. The vibe CLI is replaced by a stub script
written into a tempfile.mkdtemp(); no network, no real vibe, no real VIBE_HOME.
Run from the repo root: python3 -m unittest -q test_cockpit_vibe
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fleet_cockpit_chat import ChatConfig, ChatEngine, TurnBoard
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import (
    CHUNK_STOP_REASONS,
    ConfirmWaits,
    PREVIEW_CHARS,
    ProviderUnavailableError,
    TurnResult,
    VibeFailure,
    VibeRunner,
    _StreamReader,
    last_stderr_line,
    looks_provider_unavailable,
    parse_entries,
    parse_reply,
    read_export,
    read_usage,
    tail,
)

STUB = r'''#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time

home = os.environ.get("STUB_HOME") or os.path.dirname(os.path.abspath(__file__))
mode = "ok"
try:
    with open(os.path.join(home, "mode"), "r", encoding="utf-8") as fh:
        mode = fh.read().strip() or "ok"
except OSError:
    pass

argv = sys.argv[1:]
record = {"argv": argv, "cwd": os.getcwd(), "vibe_home": os.environ.get("VIBE_HOME")}
with open(os.path.join(home, "calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\n")

def output_dir():
    return argv[argv.index("--output-dir") + 1]

def write_export():
    os.makedirs(output_dir(), exist_ok=True)
    with open(os.path.join(output_dir(), "export.json"), "w", encoding="utf-8") as fh:
        json.dump({"usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}, fh)

def write_export_outcome(outcome, error=None):
    os.makedirs(output_dir(), exist_ok=True)
    doc = {"usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
           "outcome": outcome, "steps": 4}
    if error is not None:
        doc["error"] = {"code": error, "message": "the prompt does not fit"}
    with open(os.path.join(output_dir(), "export.json"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh)

def write_lines(lines):
    for line in lines:
        sys.stdout.write(json.dumps(line) + "\n")
        sys.stdout.flush()

entries = [
    {"type": "user", "role": "user", "content": [{"type": "text", "text": "hi"}]},
    {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "draft"}]},
    {"type": "tool", "role": "assistant", "content": [{"type": "tool_use", "name": "bash"}]},
    {"type": "message", "role": "assistant", "content": [
        {"type": "text", "text": "Hello "},
        {"type": "text", "text": "world"},
        {"type": "tool_use", "name": "bash", "input": {}},
    ]},
]

if mode == "sleep":
    with open(os.path.join(home, "child.pid"), "w") as fh:
        fh.write(str(os.getpid()))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(os.path.join(home, "grandchild.pid"), "w") as fh:
        fh.write(str(child.pid))
    time.sleep(60)
    sys.exit(0)

if mode == "escaped":
    # A descendant in its OWN session keeps our stdout pipe open after killpg;
    # the wrapper must stop waiting instead of hanging on communicate().
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                             start_new_session=True)
    with open(os.path.join(home, "escaped.pid"), "w") as fh:
        fh.write(str(child.pid))
    time.sleep(20)
    sys.exit(0)

if mode == "exit3":
    sys.stderr.write("noise line\nrun interrupted by the time limit\n")
    write_export()
    sys.exit(3)

if mode == "sigterm":
    os.kill(os.getpid(), signal.SIGTERM)

if mode == "notjson":
    sys.stdout.write("definitely not json\n")
    sys.exit(0)

if mode == "flag":
    sys.stderr.write("error: unexpected argument '--bogus' found\n\nUsage: vibe [OPTIONS]\n")
    sys.exit(1)

if mode == "quota":
    sys.stderr.write("Error: 429 RESOURCE_EXHAUSTED: quota exceeded for this plan\n")
    sys.exit(1)

if mode == "signedout":
    sys.stderr.write("Error: not signed in, please log in with `vibe auth`\n")
    sys.exit(1)

if mode == "denied":
    sys.stderr.write("Tool call denied: run rm -rf /\n")

if mode == "stream":
    # --output streaming: one JSON entry per line, a repeated id updated in
    # place, the reply in the last assistant message.
    write_lines([
        {"id": "u1", "type": "message", "role": "user",
         "content": [{"type": "text", "text": "hi"}]},
        {"id": "r1", "type": "reasoning", "text": "first thought"},
        {"id": "f1", "type": "effect", "title": "file_system.bash",
         "detail": {"kind": "shell"}, "state": {"status": "completed"}},
        {"id": "r1", "type": "reasoning", "text": "the same entry, updated"},
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "streamed "},
                     {"type": "text", "text": "reply"}]},
    ])
    write_export()
    sys.exit(0)

if mode == "chunk":
    # A per-subprocess chunk limit, a real stop reason, and the tail of the
    # answer the run did write.
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "partial answer"}]},
    ])
    write_export_outcome("turn_limit")
    sys.exit(3)

if mode == "context":
    write_export_outcome("infrastructure_failure", error="context_too_long")
    sys.exit(2)

if mode == "steps":
    # Nothing that counts as a step is streamed (a user message is not a
    # step): only the export's own step count knows how much work happened.
    write_lines([{"id": "u1", "type": "message", "role": "user",
                  "content": [{"type": "text", "text": "hi"}]}])
    write_export_outcome("finished")
    sys.exit(0)

if mode == "zerochunk":
    # Exit 0 with a chunk stop: vibe hit its own per-run limit and still
    # exited cleanly, which must still count as "stopped, continue me".
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "first part"}]},
    ])
    write_export_outcome("turn_limit")
    sys.exit(0)

if mode == "zerochunkcontext":
    # Exit 0 that recorded a chunk stop AND the structured overflow code: the
    # export's error.code is authoritative, so this is a rollover, never an
    # ordinary chunk stop the caller would try to continue.
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "partial answer"}]},
    ])
    write_export_outcome("turn_limit", error="context_too_long")
    sys.exit(0)

if mode == "zerochunkquota":
    # Exit 0 with a chunk stop that answered nothing (only the user echo) and
    # a quota line on stderr: no chunk of it becomes an answer, so the turn
    # belongs to the fallback provider.
    write_lines([{"id": "u1", "type": "message", "role": "user",
                  "content": [{"type": "text", "text": "hi"}]}])
    sys.stderr.write("Error: 429 RESOURCE_EXHAUSTED: quota exceeded for this plan\n")
    write_export_outcome("turn_limit")
    sys.exit(0)

if mode == "zerochunkemptycontext":
    # Same shape, but the prompt no longer fits the window: a rollover instead
    # of an ordinary chunk stop that answered nothing.
    write_lines([{"id": "u1", "type": "message", "role": "user",
                  "content": [{"type": "text", "text": "hi"}]}])
    sys.stderr.write("error: the prompt is too long for this model\n")
    write_export_outcome("turn_limit")
    sys.exit(0)

if mode == "contextstderr":
    # The provider reports the overflow on stderr instead of in export.json.
    sys.stderr.write("error: the prompt is too long for this model\n")
    sys.exit(1)

if mode == "cleancontextstderr":
    # A full reply on a clean exit, with stderr mentioning the context window
    # anyway (issue #43): the answer must be served, not rolled over.
    sys.stderr.write("warning: the context window is 200000 tokens\n")
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "Hello world"}]},
    ])
    write_export()
    sys.exit(0)

if mode == "cleanpermissionstderr":
    # A full reply on a clean exit, with a tool refusal on stderr (issue #44):
    # a refused tool is not a provider outage.
    sys.stderr.write("Error: permission denied reading /etc/shadow\n")
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "Hello world"}]},
    ])
    write_export()
    sys.exit(0)

if mode == "indexed":
    # A failed run whose log line carries the digits of HTTP 429 inside a
    # bigger number (issue #44): that is not rate limiting.
    sys.stderr.write("indexed 1429 files in 0.2s\nindex failed: disk full\n")
    sys.exit(1)

if mode == "echoquota":
    # Exit 0 that streamed only the user echo (vibe always prints it) and
    # said on stderr that the quota is gone: nothing was answered, so the turn
    # belongs to the fallback provider, not to a silent empty answer.
    write_lines([{"id": "u1", "type": "message", "role": "user",
                  "content": [{"type": "text", "text": "hi"}]}])
    sys.stderr.write("Error: 429 quota exceeded for this plan\\n")
    write_export()
    sys.exit(0)

if mode == "echocontext":
    # Same shape, but the prompt no longer fits the window: the caller rolls
    # over to a fresh session instead of storing an empty answer.
    write_lines([{"id": "u1", "type": "message", "role": "user",
                  "content": [{"type": "text", "text": "hi"}]}])
    sys.stderr.write("error: the prompt is too long for this model\\n")
    write_export()
    sys.exit(0)

if mode == "contextcodeclean":
    # A structured overflow code in the export outranks whatever text the run
    # streamed before it.
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "partial answer"}]},
    ])
    write_export_outcome("infrastructure_failure", error="context_too_long")
    sys.exit(0)

if mode == "slowbrief":
    # Answers quickly, then keeps working a little past our hard kill: a turn
    # blocked on the human's y/n must survive exactly this.
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "answered while waiting"}]},
    ])
    time.sleep(2.5)
    write_export()
    sys.exit(0)

if mode == "slowstream":
    # Answers part of the turn, then hangs: our hard kill must keep the text.
    write_lines([
        {"id": "a1", "type": "message", "role": "assistant",
         "content": [{"type": "text", "text": "partial answer"}]},
    ])
    time.sleep(30)
    sys.exit(0)

if mode == "badbytes":
    # A tool that prints binary or Latin-1 bytes must not kill the turn.
    sys.stdout.buffer.write(b"\x81\x8d\n")
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"binary \x81\x8d output\n")
    sys.stderr.buffer.flush()

sys.stdout.write(json.dumps(entries) + "\n")
if mode != "nousage":
    write_export()
sys.exit(0)
'''


def pid_alive(pid):
    """True when pid exists and is not a zombie."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
            fields = handle.read().rsplit(")", 1)[1].split()
        return fields[0] != "Z"
    except (OSError, IndexError):
        return False


def wait_dead(pids, seconds=2.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not any(pid_alive(pid) for pid in pids):
            return True
        time.sleep(0.05)
    return False


class VibeRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub_home = self.tmp / "stubhome"
        self.stub_home.mkdir()
        self.stub = self.tmp / "vibe-stub"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.workdir = self.tmp / "repo"
        self.workdir.mkdir()
        (self.workdir / "src").mkdir()
        (self.workdir / "README.md").write_text("x\n")
        self.vibe_home = self.tmp / "vibe-home"
        self.vibe_home.mkdir()
        self.out = self.tmp / "out"
        self.env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        self.env["STUB_HOME"] = str(self.stub_home)
        self.runner = VibeRunner([str(self.stub)], self.vibe_home, "test-model",
                                 6, 60000, 180, 5.0, environ=self.env)

    def set_mode(self, mode):
        (self.stub_home / "mode").write_text(mode)

    def calls(self):
        path = self.stub_home / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_cmd_string_is_split_into_argv_prefix(self):
        runner = VibeRunner("vibe --yolo", self.vibe_home, "m", 1, 1, 1, 1.0)
        self.assertEqual(runner.cmd, ["vibe", "--yolo"])
        with self.assertRaises(ValueError):
            VibeRunner("", self.vibe_home, "m", 1, 1, 1, 1.0)
        with self.assertRaises(ValueError):
            VibeRunner(["vibe"], self.vibe_home, "m", 1, 1, 1, 0.0)

    def test_create_argv(self):
        argv = self.runner.build_create_argv("sid-1", str(self.workdir), "do it", str(self.out))
        self.assertEqual(argv[0], str(self.stub))
        self.assertEqual(argv[argv.index("-p") + 1], "do it")
        self.assertEqual(argv[argv.index("--session-id") + 1], "sid-1")
        self.assertEqual(argv[argv.index("--workdir") + 1], str(self.workdir))
        self.assertEqual(argv[argv.index("--model") + 1], "test-model")
        self.assertEqual(argv[argv.index("--output") + 1], "streaming")
        self.assertEqual(argv[argv.index("--output-dir") + 1], str(self.out))
        self.assertEqual(argv[argv.index("--max-turns") + 1], "6")
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "60000")
        self.assertEqual(argv[argv.index("--time-limit") + 1], "180")
        self.assertIn("--auto-approve", argv)

    def test_resume_argv_carries_no_workdir_or_model(self):
        argv = self.runner.build_resume_argv("sid-1", "again", str(self.out))
        self.assertEqual(argv[argv.index("--resume") + 1], "sid-1")
        self.assertEqual(argv[argv.index("-p") + 1], "again")
        self.assertNotIn("--workdir", argv)
        self.assertNotIn("--model", argv)
        self.assertNotIn("--session-id", argv)
        self.assertNotIn("--auto-approve", argv)
        for flag in ("--output", "--output-dir", "--max-turns", "--max-tokens", "--time-limit"):
            self.assertIn(flag, argv)

    def test_create_runs_stub_and_extracts_reply(self):
        self.set_mode("ok")
        result = self.runner.create("sid-1", str(self.workdir), "do it", str(self.out))
        self.assertEqual(result.reply, "Hello world")
        self.assertFalse(result.stopped)
        self.assertEqual(result.usage, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["cwd"], str(self.workdir))
        self.assertEqual(calls[0]["vibe_home"], str(self.vibe_home))
        argv = calls[0]["argv"]
        self.assertEqual(argv[argv.index("--session-id") + 1], "sid-1")
        self.assertEqual(argv[argv.index("--workdir") + 1], str(self.workdir))
        self.assertEqual(argv[argv.index("--model") + 1], "test-model")
        # output dir was created privately
        import stat
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        self.assertTrue((self.out / "export.json").exists())

    def test_resume_runs_with_same_cwd_and_resume_flag(self):
        self.set_mode("ok")
        self.runner.create("sid-9", str(self.workdir), "first", str(self.out / "1"))
        result = self.runner.resume("sid-9", str(self.workdir), "second", str(self.out / "2"))
        self.assertEqual(result.reply, "Hello world")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        argv = calls[1]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], "sid-9")
        self.assertNotIn("--workdir", argv)
        self.assertNotIn("--model", argv)
        self.assertEqual(calls[1]["cwd"], str(self.workdir))

    def test_exit3_is_a_stopped_turn_with_no_reply_text(self):
        """The runner reports the facts (stopped, why); the plain-English
        sentence is the chat engine's job, so no raw limit wording is stored
        by the wrapper."""
        self.set_mode("exit3")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.stopped)
        self.assertEqual(result.reply, "")
        self.assertEqual(result.stop_reason, "limit")
        self.assertEqual(result.usage, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})

    def test_sigterm_is_a_stopped_turn(self):
        self.set_mode("sigterm")
        result = self.runner.resume("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.stopped)
        self.assertEqual(result.reply, "")
        self.assertEqual(result.stop_reason, "interrupted")

    def test_timeout_kills_the_whole_process_group(self):
        self.set_mode("sleep")
        runner = VibeRunner([str(self.stub)], self.vibe_home, "test-model", 6, 60000, 180,
                            0.2, environ=self.env)
        result = runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "timeout")
        self.assertEqual(result.reply, "")
        pids = []
        for name in ("child.pid", "grandchild.pid"):
            path = self.stub_home / name
            if path.exists():
                pids.append(int(path.read_text().strip()))
        self.assertEqual(len(pids), 2)
        self.assertTrue(wait_dead(pids), "the stub and its child must be dead after the timeout")

    def test_timeout_stays_bounded_when_a_descendant_holds_the_pipes(self):
        self.set_mode("escaped")
        runner = VibeRunner([str(self.stub)], self.vibe_home, "test-model", 6, 60000, 180,
                            0.3, environ=self.env)
        started = time.time()
        result = runner.create("sid", str(self.workdir), "go", str(self.out))
        elapsed = time.time() - started
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "timeout")
        # KILL_GRACE plus scheduling slack; a wrapper that waits on the escaped
        # child would block for the stub's own 20 s sleep here.
        self.assertLess(elapsed, 10.0)
        pid_path = self.stub_home / "escaped.pid"
        if pid_path.exists():
            pid = int(pid_path.read_text().strip())
            os.kill(pid, signal.SIGKILL)
            wait_dead([pid])

    def test_non_json_stdout_is_unreadable(self):
        self.set_mode("notjson")
        with self.assertRaises(VibeFailure) as cm:
            self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(str(cm.exception), "vibe output unreadable")
        self.assertTrue(cm.exception.raw)

    def test_flag_error_raises_with_stderr_tail(self):
        self.set_mode("flag")
        with self.assertRaises(VibeFailure) as cm:
            self.runner.resume("sid", str(self.workdir), "go", str(self.out))
        self.assertIn("unexpected argument '--bogus'", str(cm.exception))
        self.assertIn("Usage: vibe", str(cm.exception))

    def test_denied_tool_call_keeps_the_reply(self):
        self.set_mode("denied")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(result.reply, "Hello world")
        self.assertFalse(result.stopped)

    def test_a_permission_denied_line_cannot_overwrite_a_clean_reply(self):
        """Issue #44: a delivered reply is not thrown away as a provider
        outage because the child mentioned permission denied on stderr."""
        self.set_mode("cleanpermissionstderr")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(result.reply, "Hello world")
        self.assertFalse(result.stopped)
        self.assertIsNone(result.stop_reason)

    def test_usage_is_none_without_export(self):
        self.set_mode("nousage")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertIsNone(result.usage)

    def test_invalid_utf8_bytes_are_replaced(self):
        """A tool that prints binary or Latin-1 bytes must not kill the turn."""
        self.set_mode("badbytes")
        # Run the stub through this interpreter so the test works off POSIX too.
        runner = VibeRunner([sys.executable, str(self.stub)], self.vibe_home,
                            "test-model", 6, 60000, 180, 5.0, environ=self.env)
        result = runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(result.reply, "Hello world")
        self.assertFalse(result.stopped)

    def test_streaming_stdout_is_parsed_live_with_a_step_per_entry(self):
        """--output streaming: one JSON entry per line; the step callback sees
        each new step as it arrives and a repeated id is not counted twice."""
        self.set_mode("stream")
        seen = []

        def on_step(step, entry):
            seen.append((step, entry.get("type")))

        result = self.runner.create("sid", str(self.workdir), "go", str(self.out),
                                    on_step=on_step)
        self.assertEqual(result.reply, "streamed reply")
        self.assertFalse(result.stopped)
        # reasoning (r1, updated once), effect (f1), assistant message (a1)
        self.assertEqual(result.steps, 3)
        self.assertEqual([step for step, _ in seen], [1, 2, 3])
        self.assertEqual([kind for _, kind in seen],
                         ["reasoning", "effect", "message"])

    def test_a_chunk_limit_stop_keeps_the_partial_reply_and_its_reason(self):
        self.set_mode("chunk")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.stopped)
        self.assertEqual(result.reply, "partial answer")
        self.assertEqual(result.stop_reason, "turn_limit")
        self.assertIn(result.stop_reason, CHUNK_STOP_REASONS)

    def test_a_context_too_long_error_is_flagged_for_rollover(self):
        self.set_mode("context")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.context_too_long)
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "context_too_long")
        # the export's own step count wins when the run streamed nothing
        self.assertEqual(result.steps, 4)

    def test_export_steps_are_used_when_the_run_streamed_nothing(self):
        """The run streams no step entry at all: the export's count is the
        only step evidence there is."""
        self.set_mode("steps")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertFalse(result.stopped)
        self.assertEqual(result.reply, "")
        self.assertEqual(result.steps, 4)

    def test_exit_0_with_a_chunk_stop_outcome_is_a_stopped_turn(self):
        """Exit 0 is not "finished" when the export names a chunk stop: the
        caller must auto-continue exactly as it does for exit 3."""
        self.set_mode("zerochunk")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "turn_limit")
        self.assertIn(result.stop_reason, CHUNK_STOP_REASONS)
        self.assertEqual(result.reply, "first part")
        self.assertFalse(result.context_too_long)

    def test_a_stale_export_never_leaks_into_the_next_run(self):
        """Two runs sharing an output directory: the one that writes nothing
        must not be credited with the previous run's usage."""
        self.set_mode("ok")
        first = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(first.usage["total_tokens"], 15)
        self.assertTrue((self.out / "export.json").exists())
        self.set_mode("nousage")
        second = self.runner.resume("sid", str(self.workdir), "again", str(self.out))
        self.assertIsNone(second.usage)
        self.assertFalse((self.out / "export.json").exists())

    def test_a_context_phrase_on_stderr_is_flagged_for_rollover(self):
        """Not every provider uses the structured error.code."""
        self.set_mode("contextstderr")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.context_too_long)
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "context_too_long")

    def test_a_context_phrase_on_stderr_cannot_overwrite_a_clean_reply(self):
        """Issue #43: exit 0 with a parsed answer is served, whatever the child
        put on stderr, so the chat does not open a fresh session and resend."""
        self.set_mode("cleancontextstderr")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(result.reply, "Hello world")
        self.assertFalse(result.stopped)
        self.assertFalse(result.context_too_long)
        self.assertIsNone(result.stop_reason)

    def test_an_overflow_echoing_only_the_user_message_still_rolls_over(self):
        """Vibe echoes the user's message before answering, so a streamed entry
        is no proof of an answer: exit 0 that answered nothing and reported the
        overflow must roll over, never store a silent empty reply."""
        self.set_mode("echocontext")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(result.reply, "")
        self.assertTrue(result.stopped)
        self.assertTrue(result.context_too_long)
        self.assertEqual(result.stop_reason, "context_too_long")

    def test_a_structured_overflow_code_outranks_a_streamed_reply(self):
        """The export's error.code is structured evidence, not stderr grepping:
        it stays authoritative even when the run also streamed text."""
        self.set_mode("contextcodeclean")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.context_too_long)
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "context_too_long")

    def test_a_structured_overflow_code_outranks_a_chunk_stop(self):
        """The export's error.code stays authoritative next to a chunk-stop
        outcome: an overflow cannot be continued in this session, so it rolls
        over instead of being read as an ordinary chunk stop."""
        self.set_mode("zerochunkcontext")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.context_too_long)
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "context_too_long")
        self.assertEqual(result.reply, "partial answer")

    def test_a_chunk_stop_without_a_reply_rolls_over_on_an_overflow_line(self):
        """Exit 0 with a chunk stop that answered nothing and an overflow on
        stderr: the prompt no longer fits, so the caller opens a fresh session
        rather than continuing an empty answer."""
        self.set_mode("zerochunkemptycontext")
        result = self.runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertEqual(result.reply, "")
        self.assertTrue(result.stopped)
        self.assertTrue(result.context_too_long)
        self.assertEqual(result.stop_reason, "context_too_long")

    def test_a_timeout_keeps_the_partial_reply(self):
        self.set_mode("slowstream")
        runner = VibeRunner([str(self.stub)], self.vibe_home, "test-model", 6, 60000, 180,
                            0.4, environ=self.env)
        result = runner.create("sid", str(self.workdir), "go", str(self.out))
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "timeout")
        self.assertEqual(result.reply, "partial answer")
        self.assertGreaterEqual(result.steps, 1)

    def test_a_budget_overrides_the_chunk_limits_for_one_run(self):
        argv = self.runner.build_create_argv("sid", str(self.workdir), "go",
                                             str(self.out), max_tokens=12,
                                             time_limit=34)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "12")
        self.assertEqual(argv[argv.index("--time-limit") + 1], "34")
        # a nonsense budget falls back to the runner's own numbers
        argv = self.runner.build_create_argv("sid", str(self.workdir), "go",
                                             str(self.out), max_tokens=0,
                                             time_limit=None)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "60000")
        self.assertEqual(argv[argv.index("--time-limit") + 1], "180")
        self.set_mode("ok")
        self.runner.create("sid", str(self.workdir), "go", str(self.out),
                           budget={"max_tokens": 5, "time_limit": 6,
                                   "turn_timeout": 2.0})
        called = self.calls()[-1]["argv"]
        self.assertEqual(called[called.index("--max-tokens") + 1], "5")
        self.assertEqual(called[called.index("--time-limit") + 1], "6")

    def test_the_preview_keeps_a_rolling_tail(self):
        """The tail of long output is what an error message needs, not the
        first few lines of it."""
        reader = _StreamReader(None, None, parse=False)
        for number in range(300):
            reader._remember("line %d %s" % (number, "x" * 80))
        preview = reader.preview()
        self.assertLessEqual(len(preview), PREVIEW_CHARS)
        self.assertTrue(preview.endswith("x" * 80), preview[-40:])
        self.assertIn("line 299", preview)
        self.assertNotIn("line 0 ", preview)

    def test_step_callbacks_stop_once_the_turn_is_over(self):
        """A leaked descendant can keep reading after the run answered; it must
        not report steps into whatever runs next."""
        reader = _StreamReader(None, None)
        seen = []
        reader.on_step = lambda step, entry: seen.append(step)
        reader._consume(json.dumps({"id": "r1", "type": "reasoning"}))
        self.assertEqual(seen, [1])
        reader.stop_callbacks()
        reader._consume(json.dumps({"id": "r2", "type": "reasoning"}))
        self.assertEqual(seen, [1])
        self.assertEqual(reader.step_count(), 2)

    def test_read_export_reports_outcome_and_error_code(self):
        (self.out).mkdir(parents=True, exist_ok=True)
        with open(self.out / "export.json", "w", encoding="utf-8") as handle:
            json.dump({"usage": {"input_tokens": 1, "output_tokens": 2,
                                 "total_tokens": 3},
                       "outcome": "turn_limit", "steps": 7,
                       "error": {"code": "context_too_long", "message": "too long"}},
                      handle)
        info = read_export(self.out)
        self.assertEqual(info["outcome"], "turn_limit")
        self.assertEqual(info["error_code"], "context_too_long")
        self.assertEqual(info["error_message"], "too long")
        self.assertEqual(info["steps"], 7)
        self.assertEqual(info["usage"], {"input_tokens": 1, "output_tokens": 2,
                                         "total_tokens": 3})
        self.assertEqual(read_export(self.tmp / "missing"), {})

    def test_parse_entries_units(self):
        # one JSON array (--output json) still parses
        self.assertEqual(len(parse_entries(json.dumps([{"id": "a"}, {"id": "b"}])), ), 2)
        # streaming lines, with a repeated id replaced in place
        text = "\n".join([json.dumps({"id": "a", "n": 1}),
                           json.dumps({"id": "b", "n": 2}),
                           json.dumps({"id": "a", "n": 3})])
        entries = parse_entries(text)
        self.assertEqual([entry["id"] for entry in entries], ["a", "b"])
        self.assertEqual(entries[0]["n"], 3)
        with self.assertRaises(ValueError):
            parse_entries("")
        with self.assertRaises(ValueError):
            parse_entries("not json at all")

    def test_parse_reply_units(self):
        doc = [
            {"type": "user", "role": "user", "content": [{"type": "text", "text": "q"}]},
            {"type": "message", "role": "assistant",
             "content": [{"type": "text", "text": "first"}, {"type": "text", "text": " part"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "last wins"}]},
        ]
        self.assertEqual(parse_reply(json.dumps(doc)), "last wins")
        self.assertEqual(parse_reply(json.dumps([
            {"type": "message", "role": "assistant", "content": [{"type": "tool_use", "name": "x"}]},
        ])), "")
        with self.assertRaises(ValueError):
            parse_reply("not json")
        with self.assertRaises(ValueError):
            parse_reply(json.dumps({"not": "a list"}))
        with self.assertRaises(ValueError):
            parse_reply(json.dumps([{"type": "user", "role": "user", "content": []}]))

    def test_read_usage_units(self):
        self.assertIsNone(read_usage(self.tmp / "missing"))
        (self.out).mkdir(parents=True, exist_ok=True)
        with open(self.out / "export.json", "w", encoding="utf-8") as handle:
            json.dump({"usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}}, handle)
        self.assertEqual(read_usage(self.out), {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3})
        with open(self.out / "export.json", "w", encoding="utf-8") as handle:
            handle.write("{corrupt")
        self.assertIsNone(read_usage(self.out))
        with open(self.out / "export.json", "w", encoding="utf-8") as handle:
            json.dump({"usage": {"input_tokens": 1}}, handle)
        self.assertIsNone(read_usage(self.out))
        with open(self.out / "export.json", "w", encoding="utf-8") as handle:
            json.dump({"no_usage": True}, handle)
        self.assertIsNone(read_usage(self.out))

    def test_tail_and_last_stderr_line(self):
        self.assertEqual(tail("abc"), "abc")
        self.assertEqual(tail("x" * 500, 10), "x" * 10)
        self.assertEqual(tail(""), "")
        self.assertEqual(last_stderr_line("a\n\nb \n"), "b")
        self.assertEqual(last_stderr_line(""), "")


class ConfirmWaitClockTest(unittest.TestCase):
    """The shared clock that says a conversation is waiting on its human."""

    def setUp(self):
        self.now = 100.0
        self.waits = ConfirmWaits(clock=lambda: self.now)

    def test_a_wait_is_open_until_it_is_answered(self):
        self.assertFalse(self.waits.waiting("c1"))
        self.waits.begin("c1")
        self.assertTrue(self.waits.waiting("c1"))
        self.now += 300.0
        self.assertEqual(self.waits.paused("c1"), 300.0)
        self.waits.end("c1")
        self.assertFalse(self.waits.waiting("c1"))
        # the time it banked stays banked, and no more is counted
        self.assertEqual(self.waits.paused("c1"), 300.0)
        self.now += 60.0
        self.assertEqual(self.waits.paused("c1"), 300.0)
        self.assertEqual(self.waits.paused("c2"), 0.0)

    def test_begin_twice_is_one_wait_and_forget_clears_it(self):
        self.waits.begin("c1")
        self.now += 10.0
        self.waits.begin("c1")  # a second card in the same conversation
        self.now += 10.0
        self.assertEqual(self.waits.paused("c1"), 20.0)
        self.waits.end("c1")
        self.assertEqual(self.waits.paused("c1"), 20.0)
        self.waits.begin("c1")
        self.waits.forget("c1")
        self.assertEqual(self.waits.paused("c1"), 0.0)
        self.assertFalse(self.waits.waiting("c1"))


class ConfirmWaitKillTest(VibeRunnerTest):
    """A run blocked on a pending y/n is never hard-killed for the wait."""

    def test_a_waiting_turn_outlives_the_hard_kill(self):
        self.set_mode("slowbrief")
        started = time.monotonic()
        result = self.runner.create("sid-wait", str(self.workdir), "do it",
                                    str(self.out / "wait"),
                                    budget={"turn_timeout": 1.0,
                                            "waiting": lambda: True})
        elapsed = time.monotonic() - started
        self.assertEqual(result.stop_reason, None)
        self.assertEqual(result.reply, "answered while waiting")
        self.assertGreater(elapsed, 2.0)

    def test_the_same_run_is_killed_when_nobody_is_waiting(self):
        self.set_mode("slowbrief")
        result = self.runner.create("sid-kill", str(self.workdir), "do it",
                                    str(self.out / "kill"),
                                    budget={"turn_timeout": 0.5})
        self.assertEqual(result.stop_reason, "timeout")
        self.assertTrue(result.stopped)


if __name__ == "__main__":
    unittest.main()


class VibeOutageTest(VibeRunnerTest):
    """A provider that cannot serve the turn at all raises the one error the
    chat engine answers with Mistral: missing CLI, signed out, 429, quota."""

    def test_a_missing_cli_is_a_provider_outage(self):
        runner = VibeRunner([str(self.tmp / "nowhere" / "vibe")], self.vibe_home,
                            "deepseek-v4-1-flash-1017", 6, 60000, 180, 5.0,
                            environ=self.env)
        with self.assertRaises(ProviderUnavailableError) as caught:
            runner.create("sid-1", str(self.workdir), "hi", str(self.out))
        self.assertEqual(caught.exception.provider, "vibe")
        self.assertIn("not installed", caught.exception.message)

    def test_a_quota_error_is_a_provider_outage(self):
        self.set_mode("quota")
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner.create("sid-1", str(self.workdir), "hi", str(self.out))
        self.assertEqual(caught.exception.provider, "vibe")
        self.assertIn("quota", caught.exception.message)
        # the raw status line stays in the server log, never in the message
        self.assertNotIn("429", caught.exception.message)

    def test_a_broken_turn_is_also_a_provider_outage(self):
        # VibeFailure IS the provider-outage error, which is what makes the
        # engine fall back instead of reporting a failed turn.
        self.assertTrue(issubclass(VibeFailure, ProviderUnavailableError))
        self.set_mode("flag")
        with self.assertRaises(ProviderUnavailableError):
            self.runner.create("sid-1", str(self.workdir), "hi", str(self.out))

    def test_a_signed_out_error_is_a_provider_outage(self):
        self.set_mode("signedout")
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner.create("sid-1", str(self.workdir), "hi", str(self.out))
        self.assertEqual(caught.exception.provider, "vibe")
        self.assertIn("unavailable", caught.exception.message)

    def test_a_quota_error_echoing_only_the_user_message_is_an_outage(self):
        """Exit 0 with only the user echo answered nothing: a quota line on
        stderr is a provider outage, not a clean empty reply."""
        self.set_mode("echoquota")
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner.create("sid-1", str(self.workdir), "hi", str(self.out))
        self.assertEqual(caught.exception.provider, "vibe")

    def test_a_chunk_stop_without_a_reply_is_an_outage_on_a_quota_line(self):
        """Exit 0 with a chunk-stop outcome but nothing answered and a quota
        line on stderr: no chunk of this turns it into an answer, so the turn
        goes to the fallback provider instead of continuing here."""
        self.set_mode("zerochunkquota")
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner.create("sid-1", str(self.workdir), "hi", str(self.out))
        self.assertEqual(caught.exception.provider, "vibe")

    def test_digits_inside_a_number_are_not_a_rate_limit(self):
        """Issue #44: "indexed 1429 files" is not HTTP 429, so a failed run
        keeps its own meaning instead of being read as an outage."""
        self.set_mode("indexed")
        with self.assertRaises(VibeFailure) as caught:
            self.runner.create("sid-1", str(self.workdir), "hi", str(self.out))
        self.assertIn("exited with status 1", str(caught.exception))
        self.assertIn("index failed", str(caught.exception))
        self.assertNotIn("unavailable", str(caught.exception))


class VibeFallbackTest(VibeRunnerTest):
    """The engine's automatic Mistral fallback fires on a real VibeRunner."""

    class Fallback:
        """A runner that always answers (the fallback provider)."""

        model = "mistral-large-4-0"

        def __init__(self):
            self.calls = []

        def _answer(self, kind, session_id, workdir, prompt, output_dir,
                    on_step=None, budget=None):
            self.calls.append({"kind": kind, "session": session_id})
            return TurnResult("Hello world", False,
                              {"input_tokens": 1, "output_tokens": 1,
                               "total_tokens": 2})

        def create(self, session_id, workdir, prompt, output_dir, on_step=None,
                   budget=None):
            return self._answer("create", session_id, workdir, prompt,
                                output_dir, on_step, budget)

        def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
                   budget=None):
            return self._answer("resume", session_id, workdir, prompt,
                                output_dir, on_step, budget)

    def test_a_quota_error_is_answered_by_the_fallback_provider(self):
        self.set_mode("quota")
        store = CockpitStore(self.tmp / "cockpit")
        store.add_project("proj", str(self.workdir), None, "local")
        conversation = store.create_conversation(
            "proj", "session-1", model="deepseek-v4-1-flash-1017",
            provider="vibe")
        fallback = self.Fallback()
        engine = ChatEngine(
            store=store, vibe=self.runner, turns_dir=str(self.tmp / "turns"),
            preamble=None, config=ChatConfig(), board=TurnBoard(),
            resolve=lambda project: {"provider": "vibe",
                                     "model": "deepseek-v4-1-flash-1017",
                                     "effort": "high"},
            runner_factory=lambda role: (self.runner
                                         if role["model"] != "mistral-large-4-0"
                                         else fallback),
            fallback={"provider": "vibe", "model": "mistral-large-4-0",
                      "effort": "high"})
        run = engine.run(conversation["id"], "hi")
        self.assertEqual(run.message["text"], "Hello world")
        self.assertEqual(len(fallback.calls), 1)
        roles = [message["role"] for message in
                 store.read_messages(conversation["id"])]
        self.assertEqual(roles, ["user", "system", "assistant"])
        self.assertIn("Mistral",
                      store.read_messages(conversation["id"])[1]["text"])
        stored = store.get_conversation(conversation["id"])
        self.assertEqual((stored["provider"], stored["model"]),
                         ("vibe", "mistral-large-4-0"))
        self.assertIs(stored["fallback"], True)


class StderrStatusPatternTest(unittest.TestCase):
    """Issue #44: an HTTP status code is matched as a status code, never as
    the same digits buried inside a bigger number."""

    def test_a_standalone_429_is_still_a_quota_signal(self):
        for text in ("Error: 429 RESOURCE_EXHAUSTED: quota exceeded",
                     "HTTP 429 Too Many Requests", "status 429",
                     "upstream answered 429 and gave up"):
            self.assertTrue(looks_provider_unavailable(text), text)

    def test_429_inside_a_bigger_number_is_not_a_status_code(self):
        for text in ("indexed 1429 files in 0.2s", "wrote 4290 lines",
                     "scanned 1429.5 ms of it"):
            self.assertFalse(looks_provider_unavailable(text), text)

    def test_quota_and_auth_phrases_still_count(self):
        for text in ("quota exceeded", "RESOURCE_EXHAUSTED", "please log in",
                     "Error: permission denied"):
            self.assertTrue(looks_provider_unavailable(text), text)

    def test_real_provider_quota_messages_are_detected(self):
        messages = (
            # Mistral Vibe
            "Error: Your plan's monthly included Vibe usage is used up \u00b7 "
            "resets 2027-01-01 00:00 UTC. Enable pay-as-you-go to keep going.",
            # Google Antigravity / Gemini (agy)
            "agy: 429 RESOURCE_EXHAUSTED: quota exhausted",
            "Error: RESOURCE_EXHAUSTED: You have exhausted your capacity on this model. "
            "Your quota will reset after 2h15m.",
            "You have exhausted your capacity on this model.",
            "Error: Model quota limit reached. Quota will reset after 3h 20m.",
            "RESOURCE_EXHAUSTED: Quota exceeded for model Gemini Neon (High). "
            "Resets at 2026-12-29T12:00:00Z",
            "agy: error: model quota exhausted, resets in 45m",
            '{"event": "result", "result": {"status": "RESOURCE_EXHAUSTED", '
            '"error": "quota exhausted"}}',
            # Claude
            "You've hit your limit \u00b7 resets 7pm (Asia/Calcutta)",
            "You've hit your 5-hour limit \u00b7 resets 9:30pm (UTC)",
            "claude: 429 RESOURCE_EXHAUSTED: usage limit reached",
            "Error: You have reached your weekly limit. Resets Jan 2 at 10:00 AM UTC",
            "Your limit will reset at 3pm",
        )
        for text in messages:
            with self.subTest(text=text):
                self.assertTrue(looks_provider_unavailable(text), text)

    def test_non_quota_messages_and_bare_limit_are_not_detected(self):
        for text in ("indexed 1429 files",
                     "vibe output unreadable",
                     "vibe exited with status 1",
                     "limit",
                     "run interrupted by the time limit"):
            with self.subTest(text=text):
                self.assertFalse(looks_provider_unavailable(text), text)
