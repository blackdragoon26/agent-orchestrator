"""Tests for workers/_vibe_loop.py, the chunk driver both Vibe adapters run
under: one hidden runaway guard counting NEW tokens only (uncached input plus
output, never a cached prompt read), a default budget that scales with the
model's context window, silent auto-continue past a chunk limit, a bounded
no-progress cap and one plain-words stop line.

Run from the repo root: python3 -m unittest -q test_vibe_loop
"""
import contextlib
import importlib.util
import io
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import fleet_ai_config
import fleet_cockpit_vibe

ROOT = Path(__file__).resolve().parent
HELPER = ROOT / "workers" / "_vibe_loop.py"

# Stand-in for the vibe CLI: records its argv, writes one export.json into
# --output-dir (unless the run is the final, finished chunk), prints one line
# and exits as told. FAKE_CACHED makes it report a prompt-cache figure beside the
# prompt count, the way a warm cache does after a few tool turns.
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
    usage = {"input_tokens": tokens, "output_tokens": 0, "total_tokens": tokens}
    cached = os.environ.get("FAKE_CACHED")
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": int(cached)}
    path = os.path.join(output_dir, "export.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"outcome": outcome, "cost_usd": float(os.environ.get("FAKE_COST", "0")),
                   "usage": usage}, handle)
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
        os.environ.pop("ORCH_CONTEXT_TOKENS", None)

    def test_defaults_are_two_million_tokens_and_thirty_minutes(self):
        # No model context named: the floor of the scale, which is the old flat
        # budget, and the guard line says what it counts.
        self.assertEqual(self.loop.guard_tokens(), 2000000)
        self.assertEqual(self.loop.guard_seconds(), 1800)
        self.assertEqual(self.loop.guard_settings(), (2000000, None))
        self.assertEqual(self.loop.guard_reason(2000000, 1800),
                         "stopped at runaway safety guard (2000000 new tokens: "
                         "uncached input + output / 1800s)")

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

    def test_the_default_budget_scales_with_the_model_context_window(self):
        # 4 x the window, clamped to [2000000, 16000000]
        cases = {
            "1048576": 4194304,   # the shipped long-context models
            "262144": 2000000,    # 4 x 262144 is under the floor
            "131072": 2000000,    # the safe default context, same floor
            "200000": 2000000,
            "8000000": 16000000,  # above the ceiling: capped
        }
        for window, expected in cases.items():
            os.environ["ORCH_CONTEXT_TOKENS"] = window
            with self.subTest(window=window):
                self.assertEqual(self.loop.guard_tokens(), expected)
                self.assertEqual(self.loop.guard_settings(),
                                 (expected, int(window)))
        # an unusable window means the safe default, never an unbounded budget
        for bad in ("0", "-1", "lots", ""):
            os.environ["ORCH_CONTEXT_TOKENS"] = bad
            with self.subTest(bad=bad):
                self.assertEqual(self.loop.guard_settings(), (2000000, None))

    def test_an_explicit_override_wins_over_the_scaled_default(self):
        os.environ["ORCH_CONTEXT_TOKENS"] = "1048576"
        os.environ["ORCH_RUNAWAY_TOKENS"] = "700"
        self.assertEqual(self.loop.guard_settings(), (700, None))
        # and the guard line then does not claim a scaling that did not happen
        self.assertEqual(self.loop.guard_reason(700, 60),
                         "stopped at runaway safety guard (700 new tokens: "
                         "uncached input + output / 60s)")

    def test_the_scaled_default_and_fleet_ai_config_agree(self):
        """The helper runs under `python3 -I` and carries its own copy of the
        scale; the cockpit's copy must be the same four numbers."""
        self.assertEqual(self.loop.RUNAWAY_TOKEN_MULTIPLIER,
                         fleet_ai_config.RUNAWAY_TOKEN_MULTIPLIER)
        self.assertEqual(self.loop.RUNAWAY_TOKEN_FLOOR,
                         fleet_ai_config.RUNAWAY_TOKEN_FLOOR)
        self.assertEqual(self.loop.RUNAWAY_TOKEN_CEILING,
                         fleet_ai_config.RUNAWAY_TOKEN_CEILING)
        self.assertEqual(self.loop.DEFAULT_CONTEXT_TOKENS,
                         fleet_ai_config.DEFAULT_CONTEXT_WINDOW)
        for window in (None, 0, -5, 4096, 131072, 200000, 262144, 1048576,
                       2000000, 8000000, 100000000):
            with self.subTest(window=window):
                self.assertEqual(self.loop.runaway_budget(window),
                                 fleet_ai_config.runaway_token_budget(window))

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
        # the adapters ask the helper, so a named model context reaches them
        proc = subprocess.run([sys.executable, str(HELPER), "guard"],
                              capture_output=True, text=True, timeout=60,
                              env={**os.environ, "ORCH_CONTEXT_TOKENS": "1048576"})
        self.assertEqual(proc.stdout.strip(), "4194304 1800")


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
        missing = {"outcome": None, "tokens": 0, "cached": 0, "total": 0,
                   "cost": 0.0}
        self.assertEqual(self.loop.read_export(str(self.dir)), missing)
        self.write_export("{not json")
        self.assertEqual(self.loop.read_export(str(self.dir)), missing)
        self.write_export({"outcome": 5, "usage": "x"})
        self.assertEqual(self.loop.read_export(str(self.dir)), missing)

    def test_read_export_reads_the_outcome_the_tokens_and_the_cost(self):
        self.write_export({"outcome": "token_limit", "cost_usd": 0.0125,
                           "usage": {"input_tokens": 10, "output_tokens": 5,
                                     "total_tokens": 15}})
        self.assertEqual(self.loop.read_export(str(self.dir)),
                         {"outcome": "token_limit", "tokens": 15, "cached": 0,
                          "total": 15, "cost": 0.0125})
        # no total_tokens: input + output
        self.write_export({"usage": {"input_tokens": 7, "output_tokens": 3}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 10)
        # booleans and strings are not token counts
        self.write_export({"usage": {"total_tokens": True}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 0)
        self.write_export({"usage": {"input_tokens": "9", "output_tokens": 1}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 0)
        # a chunk hard-killed before the completion count: keep the input half
        self.write_export({"usage": {"input_tokens": 900}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 900)
        self.write_export({"usage": {"output_tokens": None, "input_tokens": 42}})
        self.assertEqual(self.loop.read_export(str(self.dir))["tokens"], 42)
        # a cost of the wrong type or a negative one is never counted
        for bad in (True, "1.5", None, -2):
            self.write_export({"cost_usd": bad})
            self.assertEqual(self.loop.read_export(str(self.dir))["cost"], 0.0, bad)

    def test_read_export_reports_the_cache_apart_from_the_charged_tokens(self):
        """A warm prompt cache is reported (for the operator) and never charged:
        the chunk's tokens are the uncached input plus the output."""
        self.write_export({"outcome": "turn_limit",
                           "usage": {"input_tokens": 200000, "output_tokens": 400,
                                     "total_tokens": 200400,
                                     "prompt_tokens_details": {"cached_tokens": 195000}}})
        info = self.loop.read_export(str(self.dir))
        self.assertEqual(info["tokens"], 5400)     # 5000 uncached + 400 output
        self.assertEqual(info["cached"], 195000)
        self.assertEqual(info["total"], 200400)
        # a cache figure the provider states as a separate counter (Anthropic's
        # shape) is not part of the prompt count, so nothing is subtracted twice
        self.write_export({"usage": {"input_tokens": 100, "output_tokens": 20,
                                     "cache_read_input_tokens": 195000}})
        info = self.loop.read_export(str(self.dir))
        self.assertEqual((info["tokens"], info["cached"]), (120, 195000))

    def test_new_tokens_understands_both_provider_shapes(self):
        cases = [
            # (usage, expected new tokens, expected cached or None)
            ({"total_tokens": 1000}, 1000, None),
            ({"input_tokens": 900}, 900, None),
            ({"input_tokens": 10, "output_tokens": 5}, 15, None),
            # OpenAI/Mistral shape: the prompt count includes the cached part
            ({"prompt_tokens": 1000, "completion_tokens": 50,
              "prompt_tokens_details": {"cached_tokens": 900}}, 150, 900),
            ({"input_tokens": 1000, "output_tokens": 50,
              "input_tokens_details": {"cached_tokens": 900}}, 150, 900),
            ({"prompt_tokens": 1000, "completion_tokens": 50,
              "cached_tokens": 900}, 150, 900),
            ({"input_tokens": 1000, "output_tokens": 50,
              "cached_input_tokens": 900}, 150, 900),
            # Anthropic shape: input_tokens is already the uncached part
            ({"input_tokens": 100, "output_tokens": 20,
              "cache_read_input_tokens": 195000}, 120, 195000),
            ({"output_tokens": 20, "total_tokens": 195120,
              "cache_read_input_tokens": 195000}, 120, 195000),
            # a provider whose two figures do not agree never goes negative
            ({"input_tokens": 100, "output_tokens": 20, "cached_tokens": 5000}, 20, 5000),
            # nothing at all, and figures that are not counts
            ({}, 0, None),
            ({"total_tokens": True}, 0, None),
            ({"input_tokens": "9", "output_tokens": 1}, 0, None),
        ]
        for usage, expected, cached in cases:
            with self.subTest(usage=usage):
                self.assertEqual(self.loop.new_tokens(usage), expected)
                self.assertEqual(self.loop.cached_tokens(usage), cached)

    def test_the_worker_and_cockpit_count_new_tokens_the_same_way(self):
        """workers/_vibe_loop.py and fleet_cockpit_vibe.py each carry the rule
        (the helper runs isolated and cannot import the cockpit's copy), so they
        must never drift."""
        cases = [
            {"total_tokens": 1000},
            {"input_tokens": 900},
            {"output_tokens": None, "input_tokens": 42},
            {"input_tokens": "9", "output_tokens": 1},
            {"total_tokens": True},
            {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            {"prompt_tokens": 1000, "completion_tokens": 50,
             "prompt_tokens_details": {"cached_tokens": 900}},
            {"input_tokens": 1000, "output_tokens": 50,
             "input_tokens_details": {"cached_tokens": 900}},
            {"prompt_tokens": 1000, "completion_tokens": 50, "cached_tokens": 900},
            {"input_tokens": 1000, "output_tokens": 50, "cached_input_tokens": 900},
            {"input_tokens": 100, "output_tokens": 20,
             "cache_read_input_tokens": 195000},
            {"output_tokens": 20, "total_tokens": 195120,
             "cache_read_input_tokens": 195000},
            {"input_tokens": 100, "output_tokens": 20, "cached_tokens": 5000},
            {"cache_read_input_tokens": 300, "output_tokens": 7},
            {},
        ]
        for usage in cases:
            with self.subTest(usage=usage):
                self.assertEqual(self.loop.new_tokens(usage),
                                 fleet_cockpit_vibe.new_tokens(usage))
                self.assertEqual(self.loop.cached_tokens(usage),
                                 fleet_cockpit_vibe.cached_usage(usage))

    def test_chunk_stop_reasons(self):
        self.assertTrue(self.loop.chunk_stopped(3, None))       # vibe's time limit
        for outcome in ("turn_limit", "token_limit", "length", "deadline"):
            self.assertTrue(self.loop.chunk_stopped(0, outcome), outcome)
        self.assertFalse(self.loop.chunk_stopped(0, None))
        self.assertFalse(self.loop.chunk_stopped(0, "completed"))
        self.assertFalse(self.loop.chunk_stopped(1, None))
        # the operator's spend cap is not a limit to buy more chunks with
        self.assertNotIn("price_limit", self.loop.CHUNK_STOP_REASONS)
        self.assertFalse(self.loop.chunk_stopped(0, "price_limit"))

    def test_a_price_limit_stop_never_auto_continues(self):
        # under --max-price, a chunk that stopped at the cap ends the run
        action, used, _, reason = self.decide(outcome="price_limit", price_cap=0.5)
        self.assertEqual(action, "stop")
        self.assertEqual(used, 1000)
        self.assertEqual(reason, "stopped at the price cap (--max-price 0.5)")
        # exit 3 alone would be a continue-able limit: the price cap still wins
        action, _, _, reason = self.decide(exit_code=3, outcome="price_limit",
                                           price_cap=0.5)
        self.assertEqual((action, reason),
                         ("stop", "stopped at the price cap (--max-price 0.5)"))
        # with no cap set there is nothing to bypass: a spent chunk continues
        action, _, _, _ = self.decide(exit_code=3, outcome=None)
        self.assertEqual(action, "continue")

    def decide(self, **over):
        kwargs = {"exit_code": 3, "outcome": None, "chunk_tokens": 1000,
                  "used_tokens": 0, "elapsed": 10, "max_tokens": 2000000,
                  "max_seconds": 1800, "no_progress": 0, "price_cap": None,
                  "context_window_tokens": None}
        kwargs.update(over)
        return self.loop.decide(
            kwargs["exit_code"], kwargs["outcome"], kwargs["chunk_tokens"],
            kwargs["used_tokens"], kwargs["elapsed"], kwargs["max_tokens"],
            kwargs["max_seconds"], kwargs["no_progress"],
            price_cap=kwargs["price_cap"],
            context_window_tokens=kwargs["context_window_tokens"])

    def test_decide_continues_under_the_guard(self):
        action, used, no_progress, reason = self.decide()
        self.assertEqual((action, used, no_progress, reason), ("continue", 1000, 0, None))
        # a chunk that finished the work ends the loop with its own exit code
        action, used, no_progress, reason = self.decide(exit_code=0, outcome=None)
        self.assertEqual((action, used, no_progress, reason), ("done", 1000, 0, None))

    def test_decide_stops_on_the_token_and_second_guards(self):
        action, used, _, reason = self.decide(chunk_tokens=1000, used_tokens=1999000)
        self.assertEqual((action, used), ("stop", 2000000))
        self.assertEqual(reason, "stopped at runaway safety guard (2000000 new "
                                 "tokens: uncached input + output / 1800s)")
        action, _, _, reason = self.decide(elapsed=1800)
        self.assertEqual(action, "stop")
        self.assertIn("1800s", reason)
        # a budget that was scaled from a named model context says so
        _, _, _, reason = self.decide(chunk_tokens=4194304, max_tokens=4194304,
                                     context_window_tokens=1048576)
        self.assertEqual(reason, "stopped at runaway safety guard (4194304 new "
                                 "tokens: uncached input + output; scaled from a "
                                 "1048576-token context / 1800s)")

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
        resume = self.loop.build_argv(args, True, "sid", "/out2", 1500, 900, "0.2")
        self.assertEqual(resume[:4], ["vibe", "-p", "continue", "--resume"])
        self.assertEqual(resume[resume.index("--resume") + 1], "sid")
        # the CLI takes --workdir/--model/--thinking for new sessions only,
        # while --auto-approve and --trust apply to a resumed session and
        # --max-price is the run's cumulative cap: those three go on both
        for gone in ("--workdir", "--session-id", "--model", "--thinking"):
            self.assertNotIn(gone, resume, gone)
        self.assertIn("--trust", resume)
        self.assertIn("--auto-approve", resume)
        self.assertEqual(resume[resume.index("--max-price") + 1], "0.2")
        self.assertEqual(resume[resume.index("--max-tokens") + 1], "1500")
        self.assertEqual(resume[resume.index("--time-limit") + 1], "900")
        # no cap requested: no --max-price on either chunk
        bare = self.loop.parse_args(["--vibe", "vibe", "--workdir", "/wt",
                                     "--prompt", "do it"])
        for argv in (self.loop.build_argv(bare, False, "sid", "/o", 10, 20),
                     self.loop.build_argv(bare, True, "sid", "/o", 10, 20)):
            self.assertNotIn("--max-price", argv)
        # the money amount stays a plain decimal
        self.assertEqual(self.loop.format_price(0.5), "0.5")
        self.assertEqual(self.loop.format_price(0.020000), "0.02")
        self.assertEqual(self.loop.format_price(0.0), "0")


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
        # never inherit the operator's own guard: every number below is the
        # helper's default or one this test sets on purpose
        full = {key: value for key, value in os.environ.items()
                if not key.startswith("ORCH_")}
        full["FAKE_LOG"] = str(self.log)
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
        # a slow machine may cross a whole second between two spawns: the
        # budget only ever shrinks by a tick, never by a chunk
        for value in [c[c.index("--time-limit") + 1] for c in calls]:
            self.assertGreaterEqual(int(value), 1795)
            self.assertLessEqual(int(value), 1800)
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
                         "stopped at runaway safety guard (2000 new tokens: "
                         "uncached input + output / 1800s)\n")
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

    def test_heavy_cached_prompt_tokens_never_trip_the_guard(self):
        """The whole point of counting new tokens: eleven chunks that each
        re-send a 200k prompt over a warm cache spend 2.2M prompt tokens (over
        the old flat 2M guard) but only 55k new ones, so the run keeps going."""
        proc = self.run_loop(env={"FAKE_TOKENS": "200000", "FAKE_CACHED": "195000",
                                  "FAKE_STOP_AFTER": "11"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.calls()), 11)
        self.assertIn('{"verdict":"pass"}', proc.stdout)
        # not one guard line: nothing was charged for the cached reads
        self.assertEqual(proc.stderr, "")

    def test_the_same_volume_of_uncached_tokens_does_trip_the_guard(self):
        # the same eleven chunks, with nothing cached: 2.2M new tokens is past
        # the 2M budget after the eleventh chunk
        proc = self.run_loop(env={"FAKE_TOKENS": "200000",
                                  "FAKE_STOP_AFTER": "11"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr,
                         "stopped at runaway safety guard (2000000 new tokens: "
                         "uncached input + output / 1800s)\n")
        self.assertEqual(len(self.calls()), 10)

    def test_a_guard_stop_reports_the_cached_tokens_it_did_not_charge(self):
        proc = self.run_loop("--guard-tokens", "5000",
                             env={"FAKE_TOKENS": "200000", "FAKE_CACHED": "195000"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr.splitlines(), [
            "stopped at runaway safety guard (5000 new tokens: uncached input + "
            "output / 1800s)",
            "195000 cached prompt tokens were read and not counted"])

    def test_the_guard_scales_with_the_model_context_and_says_so(self):
        # 4 x a 1M window: a 3M-new-token run continues where the flat 2M guard
        # would have killed it, and the stop line names the scaling
        env = {"ORCH_CONTEXT_TOKENS": "1048576", "FAKE_TOKENS": "1000000"}
        proc = self.run_loop(env=env)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr,
                         "stopped at runaway safety guard (4194304 new tokens: "
                         "uncached input + output; scaled from a 1048576-token "
                         "context / 1800s)\n")
        # five chunks of 1M new tokens = 5M > 4.19M, but each chunk's own budget
        # is what is left: the last one is under it, so the loop stops
        self.assertEqual([c[c.index("--max-tokens") + 1] for c in self.calls()],
                         ["4194304", "3194304", "2194304", "1194304", "194304"])
        # an explicit ORCH_RUNAWAY_TOKENS still wins over the scaling
        proc = self.run_loop(env={**env, "ORCH_RUNAWAY_TOKENS": "2000",
                                  "FAKE_TOKENS": "1000"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr,
                         "stopped at runaway safety guard (2000 new tokens: "
                         "uncached input + output / 1800s)\n")

    def test_an_explicit_guard_flag_wins_over_the_scaled_default(self):
        proc = self.run_loop("--guard-tokens", "2000",
                             env={"ORCH_CONTEXT_TOKENS": "1048576",
                                  "FAKE_TOKENS": "1000"})
        self.assertEqual(proc.returncode, 1)
        # the operator's own number was spent, so no scaling is claimed
        self.assertEqual(proc.stderr,
                         "stopped at runaway safety guard (2000 new tokens: "
                         "uncached input + output / 1800s)\n")
        self.assertEqual(self.calls()[0][self.calls()[0].index("--max-tokens") + 1],
                         "2000")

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

    def test_the_price_cap_ends_the_run_after_one_chunk(self):
        proc = self.run_loop("--max-price", "0.5",
                             env={"FAKE_OUTCOME": "price_limit", "FAKE_EXIT": "3"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr,
                         "stopped at the price cap (--max-price 0.5)\n")
        self.assertEqual(len(self.calls()), 1)

    def test_a_spent_price_cap_stops_before_the_next_chunk(self):
        # the cap was spent by chunk 1: no second chunk is started without it
        proc = self.run_loop("--max-price", "0.5",
                             env={"FAKE_OUTCOME": "turn_limit", "FAKE_EXIT": "0",
                                  "FAKE_TOKENS": "1000", "FAKE_COST": "0.5"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr,
                         "stopped at the price cap (--max-price 0.5)\n")
        self.assertEqual(len(self.calls()), 1)


# Stand-in for a `vibe` that is still working: it reports its pid and one line,
# then sleeps far longer than the test waits.
SLEEPER = r'''#!/usr/bin/env python3
import os
import sys
import time

with open(os.environ["FAKE_PID"], "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
sys.stdout.write("chunk started\n")
sys.stdout.flush()
time.sleep(float(os.environ.get("FAKE_SLEEP", "120")))
'''


class StreamingAndSignalTest(unittest.TestCase):
    """The loop inherits stdout/stderr and installs SIGTERM/SIGINT handlers: a
    chunk's output is visible while the run is still going, and a killed loop
    takes its chunk down with it instead of orphaning `vibe`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vibe-loop-signal-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        bin_dir = self.t / "bin"
        bin_dir.mkdir()
        self.vibe = bin_dir / "vibe"
        self.vibe.write_text(SLEEPER, encoding="utf-8")
        self.vibe.chmod(0o755)
        self.workdir = self.t / "wt"
        self.workdir.mkdir()
        self.prompt = self.t / "prompt.txt"
        self.prompt.write_text("Do the work.\n", encoding="utf-8")
        self.pidfile = self.t / "child.pid"
        self.chunk_root = self.t / "chunks"
        self.chunk_root.mkdir()

    def _wait_until(self, predicate, timeout=60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def _chunk_dirs(self):
        return [p for p in self.chunk_root.iterdir() if p.name.startswith("vibe-chunks-")]

    def _child_gone(self, pid, timeout=10.0):
        def gone():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                return True
            return False
        return self._wait_until(gone, timeout)

    def test_output_streams_while_the_chunk_runs_and_a_signal_kills_it(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum):
                if self.pidfile.exists():
                    self.pidfile.unlink()
                proc = subprocess.Popen(
                    [sys.executable, str(HELPER), "--vibe", str(self.vibe),
                     "--workdir", str(self.workdir), "--prompt-file", str(self.prompt)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env={**os.environ, "FAKE_PID": str(self.pidfile),
                         "FAKE_SLEEP": "120", "TMPDIR": str(self.chunk_root)})
                try:
                    # the chunk's own line arrives while the run is still going:
                    # the loop inherits stdout instead of buffering a whole chunk
                    ready, _, _ = select.select([proc.stdout], [], [], 60)
                    self.assertTrue(ready, "no output while the chunk was running")
                    self.assertEqual(proc.stdout.readline(), "chunk started\n")
                    self.assertIsNone(proc.poll())
                    self.assertTrue(self._wait_until(self.pidfile.exists))
                    child = int(self.pidfile.read_text())
                    self.assertTrue(self._chunk_dirs(), "no vibe-chunks-* directory")
                    proc.send_signal(signum)
                    self.assertEqual(proc.wait(timeout=60), 128 + signum)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)
                    proc.stdout.close()
                stderr = proc.stderr.read()
                proc.stderr.close()
                self.assertNotIn("Traceback", stderr)
                self.assertTrue(self._child_gone(child), "the chunk survived the signal")
                # the temp chunk directory is gone with the loop
                self.assertEqual(self._chunk_dirs(), [])


class HardKillTest(unittest.TestCase):
    """A chunk that outlives its own --time-limit is killed as a group and the
    plain-words guard line is printed, so the runner can name the stop."""

    def setUp(self):
        # the helper reads the guard from this process's environment: the
        # operator's own numbers must not leak into the expectation below
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ORCH_RUNAWAY_TOKENS", None)
        os.environ.pop("ORCH_CONTEXT_TOKENS", None)
        tmp = tempfile.TemporaryDirectory(prefix="vibe-loop-hardkill-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.stub = self.t / "vibe"
        self.stub.write_text("#!/usr/bin/env python3\n"
                             "import time\ntime.sleep(30)\n", encoding="utf-8")
        self.stub.chmod(0o755)
        self.workdir = self.t / "wt"
        self.workdir.mkdir()
        self.prompt = self.t / "prompt.txt"
        self.prompt.write_text("Do the work.\n", encoding="utf-8")

    def test_run_chunk_kills_a_chunk_that_outlives_its_limit(self):
        loop = load_helper()
        with mock.patch.object(loop, "HARD_KILL_GRACE", 0.2), \
                mock.patch.object(loop, "KILL_GRACE", 0.5):
            code = loop.run_chunk([str(self.stub)], str(self.workdir), 0)
        self.assertEqual(code, loop.HARD_KILL_EXIT)

    def test_the_hard_kill_prints_the_plain_words_guard_line(self):
        loop = load_helper()
        stderr = io.StringIO()
        args = loop.parse_args(["--vibe", str(self.stub), "--workdir",
                                str(self.workdir), "--prompt-file", str(self.prompt),
                                "--guard-seconds", "1"])
        with mock.patch.object(loop, "HARD_KILL_GRACE", 0.2), \
                mock.patch.object(loop, "KILL_GRACE", 0.5), \
                mock.patch.object(loop, "install_signal_handlers", lambda: None), \
                contextlib.redirect_stderr(stderr):
            code = loop.run(args)
        self.assertEqual(code, loop.HARD_KILL_EXIT)
        self.assertEqual(stderr.getvalue(),
                         "stopped at runaway safety guard (2000000 new tokens: "
                         "uncached input + output / 1s)\n")


if __name__ == "__main__":
    unittest.main()
