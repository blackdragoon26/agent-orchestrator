"""Tests for workers/_vibe_loop.py, the chunk driver both Vibe adapters run
under: one hidden runaway guard, silent auto-continue past a chunk limit, a
bounded no-progress cap and one plain-words stop line.

Run from the repo root: python3 -m unittest -q test_vibe_loop
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
HELPER = ROOT / "workers" / "_vibe_loop.py"

# Stand-in for the vibe CLI: records its argv, writes one export.json into
# --output-dir (unless the run is the final, finished chunk), prints one line
# and exits as told.
STUB = r'''#!/usr/bin/env python3
import json
import os
import sys
import time

with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\n")
with open(os.environ["FAKE_LOG"], encoding="utf-8") as handle:
    calls = sum(1 for _ in handle)
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
output_dir = sys.argv[sys.argv.index("--output-dir") + 1]
os.makedirs(output_dir, mode=0o700, exist_ok=True)
final = int(os.environ.get("FAKE_STOP_AFTER", "0"))
final = bool(final) and calls >= final
tokens = int(os.environ.get("FAKE_TOKENS", "1000"))
outcome = os.environ.get("FAKE_OUTCOME", "token_limit")
if not final and outcome != "none":
    path = os.path.join(output_dir, "export.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"outcome": outcome,
                   "usage": {"input_tokens": tokens, "output_tokens": 0,
                             "total_tokens": tokens}}, handle)
    os.chmod(path, 0o600)
print("chunk %d" % calls)
if final:
    print('{"verdict":"pass"}')
    sys.exit(0)
sys.exit(int(os.environ.get("FAKE_EXIT", "3")))
'''


def load_helper():
    spec = importlib.util.spec_from_file_location("vibe_loop_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GuardNumbersTest(unittest.TestCase):
    def setUp(self):
        self.loop = load_helper()
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ORCH_RUNAWAY_TOKENS", None)
        os.environ.pop("ORCH_RUNAWAY_SECONDS", None)

    def test_defaults_are_two_million_tokens_and_thirty_minutes(self):
        self.assertEqual(self.loop.guard_tokens(), 2000000)
        self.assertEqual(self.loop.guard_seconds(), 1800)
        self.assertEqual(self.loop.guard_reason(2000000, 1800),
                         "stopped at runaway safety guard (2000000 tokens / 1800s)")

    def test_env_overrides_and_invalid_values(self):
        os.environ["ORCH_RUNAWAY_TOKENS"] = "5000"
        os.environ["ORCH_RUNAWAY_SECONDS"] = "42"
        self.assertEqual((self.loop.guard_tokens(), self.loop.guard_seconds()), (5000, 42))
        for bad in ("0", "-5", "lots", "", "1.5"):
            os.environ["ORCH_RUNAWAY_TOKENS"] = bad
            os.environ["ORCH_RUNAWAY_SECONDS"] = bad
            with self.subTest(bad=bad):
                self.assertEqual((self.loop.guard_tokens(), self.loop.guard_seconds()),
                                 (2000000, 1800))

    def test_guard_subcommand_prints_the_numbers(self):
        proc = subprocess.run([sys.executable, str(HELPER), "guard"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "2000000 1800")
        proc = subprocess.run([sys.executable, str(HELPER), "guard"],
                              capture_output=True, text=True, timeout=60,
                              env={**os.environ, "ORCH_RUNAWAY_TOKENS": "700",
                                   "ORCH_RUNAWAY_SECONDS": "9"})
        self.assertEqual(proc.stdout.strip(), "700 9")


class ExportAndDecisionTest(unittest.TestCase):
    def setUp(self):
        self.loop = load_helper()
        tmp = tempfile.TemporaryDirectory(prefix="vibe-loop-unit-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write_export(self, doc):
        path = self.dir / "export.json"
        if isinstance(doc, str):
            path.write_text(doc, encoding="utf-8")
        else:
            path.write_text(json.dumps(doc), encoding="utf-8")

    def test_read_export_tolerates_missing_and_broken_files(self):
        self.assertEqual(self.loop.read_export(str(self.dir)),
                         {"outcome": None, "tokens": 0})
        self.write_export("{not json")
        self.assertEqual(self.loop.read_export(str(self.dir)),
                         {"outcome": None, "tokens": 0})
        self.write_export({"outcome": 5, "usage": "x"})
        self.assertEqual(self.loop.read_export(str(self.dir)),
                         {"outcome": None, "tokens": 0})

    def test_read_export_reads_the_outcome_and_the_tokens(self):
        self.write_export({"outcome": "token_limit",
                           "usage": {"input_tokens": 10, "output_tokens": 5,
                                     "total_tokens": 15}})
        self.assertEqual(self.loop.read_export(str(self.dir)),
                         {"outcome": "token_limit", "tokens": 15})
        # no total_tokens: input + output
        self.write_export({"usage": {"input_tokens": 7, "output_tokens": 3}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 10)
        # booleans and strings are not token counts
        self.write_export({"usage": {"total_tokens": True}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 0)
        self.write_export({"usage": {"input_tokens": "9", "output_tokens": 1}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 0)

    def test_chunk_stop_reasons(self):
        self.assertTrue(self.loop.chunk_stopped(3, None))       # vibe's time limit
        for outcome in ("turn_limit", "token_limit", "length", "deadline"):
            self.assertTrue(self.loop.chunk_stopped(0, outcome), outcome)
        self.assertFalse(self.loop.chunk_stopped(0, None))
        self.assertFalse(self.loop.chunk_stopped(0, "completed"))
        self.assertFalse(self.loop.chunk_stopped(1, None))

    def decide(self, **over):
        kwargs = {"exit_code": 3, "outcome": None, "chunk_tokens": 1000,
                  "used_tokens": 0, "elapsed": 10, "max_tokens": 2000000,
                  "max_seconds": 1800, "no_progress": 0}
        kwargs.update(over)
        return self.loop.decide(
            kwargs["exit_code"], kwargs["outcome"], kwargs["chunk_tokens"],
            kwargs["used_tokens"], kwargs["elapsed"], kwargs["max_tokens"],
            kwargs["max_seconds"], kwargs["no_progress"])

    def test_decide_continues_under_the_guard(self):
        action, used, no_progress, reason = self.decide()
        self.assertEqual((action, used, no_progress, reason), ("continue", 1000, 0, None))
        # a chunk that finished the work ends the loop with its own exit code
        action, used, no_progress, reason = self.decide(exit_code=0, outcome=None)
        self.assertEqual((action, used, no_progress, reason), ("done", 1000, 0, None))

    def test_decide_stops_on_the_token_and_second_guards(self):
        action, used, _, reason = self.decide(chunk_tokens=1000, used_tokens=1999000)
        self.assertEqual((action, used), ("stop", 2000000))
        self.assertEqual(reason, "stopped at runaway safety guard (2000000 tokens / 1800s)")
        action, _, _, reason = self.decide(elapsed=1800)
        self.assertEqual(action, "stop")
        self.assertIn("1800s", reason)

    def test_decide_bounds_consecutive_empty_chunks(self):
        action, used, no_progress, reason = self.decide(chunk_tokens=0)
        self.assertEqual((action, used, no_progress), ("continue", 0, 1))
        action, used, no_progress, reason = self.decide(chunk_tokens=0, no_progress=2)
        self.assertEqual(action, "stop")
        self.assertEqual(reason, "stopped after 3 chunks with no progress")
        # one chunk that spends something resets the counter
        action, _, no_progress, _ = self.decide(chunk_tokens=10, no_progress=2)
        self.assertEqual((action, no_progress), ("continue", 0))

    def test_build_argv_creates_then_resumes_the_same_session(self):
        args = self.loop.parse_args(
            ["--vibe", "vibe", "--workdir", "/wt", "--prompt-file", "/p.txt",
             "--model", "m", "--max-price", "0.5", "--trust", "--auto-approve"])
        create = self.loop.build_argv(args, False, "sid", "/out1", 2000000, 1800)
        self.assertEqual(create[:3], ["vibe", "--prompt-file", "/p.txt"])
        for flag, value in (("--session-id", "sid"), ("--workdir", "/wt"),
                            ("--model", "m"), ("--max-price", "0.5"),
                            ("--thinking", "high"), ("--output", "text"),
                            ("--output-dir", "/out1"), ("--max-tokens", "2000000"),
                            ("--time-limit", "1800")):
            self.assertEqual(create[create.index(flag) + 1], value, flag)
        self.assertIn("--trust", create)
        self.assertIn("--auto-approve", create)
        self.assertNotIn("--max-turns", create)
        resume = self.loop.build_argv(args, True, "sid", "/out2", 1500, 900)
        self.assertEqual(resume[:4], ["vibe", "-p", "continue", "--resume"])
        self.assertEqual(resume[resume.index("--resume") + 1], "sid")
        for gone in ("--workdir", "--session-id", "--model", "--max-price",
                     "--trust", "--auto-approve"):
            self.assertNotIn(gone, resume, gone)
        self.assertEqual(resume[resume.index("--max-tokens") + 1], "1500")
        self.assertEqual(resume[resume.index("--time-limit") + 1], "900")


class LoopRunTest(unittest.TestCase):
    """The loop as the adapters run it: a real subprocess per chunk."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vibe-loop-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        bin_dir = self.t / "bin"
        bin_dir.mkdir()
        self.vibe = bin_dir / "vibe"
        self.vibe.write_text(STUB, encoding="utf-8")
        self.vibe.chmod(0o755)
        self.workdir = self.t / "wt"
        self.workdir.mkdir()
        self.prompt = self.t / "prompt.txt"
        self.prompt.write_text("Do the work.\n", encoding="utf-8")
        self.log = self.t / "calls.jsonl"

    def run_loop(self, *extra, env=None):
        argv = [sys.executable, str(HELPER), "--vibe", str(self.vibe),
                "--workdir", str(self.workdir), "--prompt-file", str(self.prompt),
                *extra]
        full = {**os.environ, "FAKE_LOG": str(self.log)}
        full.update(env or {})
        return subprocess.run(argv, capture_output=True, text=True, timeout=180,
                              env=full)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_exit_three_chunks_continue_silently_under_one_session(self):
        proc = self.run_loop(env={"FAKE_STOP_AFTER": "3"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 3)
        first, second, third = calls
        session = first[first.index("--session-id") + 1]
        self.assertEqual(first[first.index("--workdir") + 1], str(self.workdir))
        self.assertEqual(first[first.index("--output-dir") + 1] !=
                         second[second.index("--output-dir") + 1], True)
        for call in (second, third):
            self.assertEqual(call[call.index("--resume") + 1], session)
            self.assertEqual(call[call.index("-p") + 1], "continue")
            self.assertNotIn("--session-id", call)
        # remaining budgets shrink chunk by chunk, never a tiny token cap
        self.assertEqual([c[c.index("--max-tokens") + 1] for c in calls],
                         ["2000000", "1999000", "1998000"])
        self.assertEqual([c[c.index("--time-limit") + 1] for c in calls],
                         ["1800", "1800", "1800"])
        # the chunk outputs are forwarded, the last verdict included
        self.assertIn("chunk 1", proc.stdout)
        self.assertIn('{"verdict":"pass"}', proc.stdout)
        self.assertEqual(proc.stderr, "")
        # nothing was written into the checkout
        self.assertEqual(sorted(p.name for p in self.workdir.iterdir()), [])

    def test_guard_stops_with_one_plain_words_line(self):
        proc = self.run_loop("--guard-tokens", "2000",
                             env={"FAKE_TOKENS": "1000"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr,
                         "stopped at runaway safety guard (2000 tokens / 1800s)\n")
        self.assertNotIn("token cap", proc.stderr)
        self.assertEqual(len(self.calls()), 2)

    def test_elapsed_guard_stops_the_loop(self):
        proc = self.run_loop("--guard-seconds", "1", env={"FAKE_EXIT": "3",
                                                          "FAKE_OUTCOME": "none",
                                                          "FAKE_SLEEP": "1.1"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stopped at runaway safety guard", proc.stderr)
        self.assertIn("/ 1s)", proc.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_no_progress_chunks_are_bounded(self):
        proc = self.run_loop(env={"FAKE_OUTCOME": "none", "FAKE_EXIT": "3"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr, "stopped after 3 chunks with no progress\n")
        self.assertEqual(len(self.calls()), 3)

    def test_a_finished_chunk_ends_the_loop_without_a_continue(self):
        proc = self.run_loop(env={"FAKE_STOP_AFTER": "1"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn('{"verdict":"pass"}', proc.stdout)
        self.assertNotIn("--resume", self.calls()[0])

    def test_a_zero_exit_token_limit_outcome_is_continued(self):
        proc = self.run_loop(env={"FAKE_EXIT": "0", "FAKE_OUTCOME": "token_limit",
                                  "FAKE_STOP_AFTER": "2"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("--resume", self.calls()[1])


if __name__ == "__main__":
    unittest.main()
