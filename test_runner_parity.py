"""Behavioral acceptance test: runner.py parity with fleet.py.
Run from the repo root: python3 -m unittest -v test_runner_parity

1. A usage limit benches the provider until 60 s after the reset the CLI
   printed (fleet.parse_reset), else for FLEET_COOLDOWN seconds.
2. Text the runner sends to the queue (verdict reasons) or writes to its
   exit.json receipts is redacted; patches never are.
3. Disk and memory are checked before every lease; when short, nothing is leased.
4. Adapter exit 86 (wrong model) discards the run and benches the provider for
   FLEET_MISMATCH_BENCH seconds (default 21600).
"""
import glob
import json
import os
import sqlite3
import subprocess
import time
import unittest
from contextlib import closing
from pathlib import Path

import test_runner as tr

TOKEN = "gh" + "p_" + "Q7" * 18  # built at runtime: no full token shape in the source
MARK = "[REDACTED:github-token]"


class Parity(tr.WithQueue):
    def setUp(self):
        super().setUp()
        self.rmark = self.tmp / "review-ran"
        self.review = self.tmp / "review.sh"
        self.set_review('echo \'{"verdict":"pass","reason":"fine"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
            {"name": "vibe", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
        ]}))
        self.env["FLEET_MISMATCH_BENCH"] = "900"

    def set_review(self, body):
        self.review.write_text("#!/usr/bin/env bash\nset -u\n"
                               f'echo "$1" >> "{self.rmark}"\n' + body + "\n")
        self.review.chmod(0o755)

    def bench_until(self, provider):
        with closing(sqlite3.connect(str(self.qhome / "queue.db"))) as db:
            row = db.execute("SELECT bench_until FROM provider_benches WHERE provider = ?",
                             (provider,)).fetchone()
        return row[0] if row else None

    def assertBench(self, provider, expected, t0, t1, slack=5):
        got = self.bench_until(provider)
        self.assertIsNotNone(got, f"{provider} was not benched")
        lo, hi = t0 + expected - slack, t1 + expected + slack
        self.assertTrue(lo <= got <= hi,
                        f"{provider} benched until now+{got - t1:.0f}s, expected about now+{expected}s")

    def candidate(self, acceptance="true"):
        self.submit(acceptance=acceptance)
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def review_once(self, providers="vibe"):
        # the review must be leased by a runner that did not write the patch (runner `vm`)
        r = self.run_once(self.url, providers=providers, token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r, self.store().get_task("x")

    def work_once(self):
        self.submit()
        t0 = time.time()
        r = self.run_once(self.url)
        t1 = time.time()
        self.assertEqual(r.returncode, 0, r.stderr)
        return r, t0, t1


class ResetBenchTest(Parity):
    def test_relative_reset_hours(self):
        self.set_adapter('echo "You\'ve hit your usage limit. Try again in 3 hours." >&2\nexit 1')
        _, t0, t1 = self.work_once()
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["attempts"][0]["status"]), ("queued", "limited"))
        self.assertBench("codex", 3 * 3600 + 60, t0, t1)

    def test_weekly_reset_in_days(self):
        self.set_adapter('echo "You have hit your weekly limit. Your limit resets in 2 days 4 hours." >&2\nexit 1')
        _, t0, t1 = self.work_once()
        self.assertBench("codex", 2 * 86400 + 4 * 3600 + 60, t0, t1)

    def test_clock_time_reset(self):
        target = time.time() + 2 * 3600 + 5 * 60
        clock = time.strftime("%H:%M", time.localtime(target))
        self.set_adapter(f'echo "usage limit reached. Try again at {clock}." >&2\nexit 1')
        _, t0, t1 = self.work_once()
        lt = time.localtime(target)
        expected_epoch = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, 0, 0, 0, -1)) + 60
        got = self.bench_until("codex")
        self.assertIsNotNone(got)
        self.assertLess(abs(got - expected_epoch), 120,
                        f"benched until {time.ctime(got)}, expected about {time.ctime(expected_epoch)}")

    def test_no_printed_reset_uses_cooldown(self):
        self.set_adapter('echo "rate limit exceeded" >&2\nexit 1')
        _, t0, t1 = self.work_once()
        self.assertBench("codex", 600, t0, t1)  # FLEET_COOLDOWN=600 in the test env

    def test_success_output_mentioning_limits_is_not_a_limit(self):
        self.set_adapter('echo "usage limit reached. Try again in 3 hours."\ntouch EDITED.txt')
        self.work_once()
        self.assertIsNone(self.bench_until("codex"))
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def test_review_limit_with_reset(self):
        self.candidate()
        self.set_review('echo "usage limit reached, try again in 90 minutes" >&2\nexit 1')
        t0 = time.time()
        _, t = self.review_once()
        t1 = time.time()
        self.assertEqual((t["status"], t["attempts"][-1]["status"]), ("review_pending", "limited"))
        self.assertBench("vibe", 90 * 60 + 60, t0, t1)


class RedactionTest(Parity):
    def test_worker_exit_receipt_is_redacted(self):
        self.set_adapter(f'echo "out token={TOKEN}"\necho "err {TOKEN}" >&2\nexit 5')
        self.work_once()
        receipts = glob.glob(str(self.home / "attempts" / "*" / "exit.json"))
        self.assertEqual(len(receipts), 1, receipts)
        text = Path(receipts[0]).read_text()
        self.assertNotIn(TOKEN, text)
        data = json.loads(text)
        self.assertIn(MARK, data["stderr_tail"])
        self.assertEqual(data["exit_code"], 5)

    def test_patch_is_never_redacted(self):
        self.set_adapter(f'printf "key {TOKEN}\\n" > EDITED.txt')
        self.work_once()
        patch = self.store().get_patch("x")
        self.assertIn(TOKEN.encode(), patch)
        self.assertNotIn(MARK.encode(), patch)

    def test_reviewer_reason_is_redacted(self):
        self.candidate()
        self.set_review(f'echo \'{{"verdict":"reject","reason":"found {TOKEN} in file"}}\'')
        _, t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("queued", 1))
        self.assertNotIn(TOKEN, t["last_feedback"])
        self.assertIn(MARK, t["last_feedback"])
        self.assertIn("found", t["last_feedback"])

    def test_acceptance_output_is_redacted(self):
        self.candidate(acceptance=f'echo "leaked {TOKEN}"; exit 3')
        _, t = self.review_once()
        self.assertIn("acceptance failed", t["last_feedback"])
        self.assertNotIn(TOKEN, t["last_feedback"])
        self.assertIn(MARK, t["last_feedback"])

    def test_unparseable_review_tail_is_redacted(self):
        self.candidate()
        self.set_review(f'echo "garbage {TOKEN}"')
        _, t = self.review_once()
        verdict = t["attempts"][-1]["verdict"]
        self.assertEqual(verdict["verdict"], "retry")
        self.assertNotIn(TOKEN, json.dumps(verdict))
        self.assertIn(MARK, verdict["reason"])

    def test_passing_acceptance_tail_is_redacted_for_the_reviewer(self):
        spec_copy = self.tmp / "spec-copy.json"
        self.candidate(acceptance=f'echo "ok {TOKEN}"')
        self.set_review(f'cp "$2" "{spec_copy}"\necho \'{{"verdict":"pass"}}\'')
        _, t = self.review_once()
        self.assertEqual(t["status"], "ready")
        spec = json.loads(spec_copy.read_text())
        self.assertNotIn(TOKEN, spec["acceptance_result"]["output_tail"])
        self.assertIn(MARK, spec["acceptance_result"]["output_tail"])


class CapacityTest(Parity):
    def test_low_disk_leases_nothing(self):
        self.env["FLEET_MIN_DISK_MB"] = str(10 ** 12)
        self.submit()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("low disk space", r.stderr)
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["attempts"]), ("queued", []))
        self.assertEqual(self.adapter_runs(), [])

    def test_low_memory_leases_nothing(self):
        self.env["FLEET_MIN_MEM_MB"] = str(10 ** 12)
        self.submit()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("low memory", r.stderr)
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["attempts"]), ("queued", []))
        self.assertEqual(self.adapter_runs(), [])

    def test_low_capacity_blocks_reviews_too(self):
        self.candidate()
        self.env["FLEET_MIN_DISK_MB"] = str(10 ** 12)
        r = self.run_once(self.url, providers="vibe", token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 1)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "review_pending")
        self.assertEqual([a["kind"] for a in t["attempts"]], ["worker"])
        self.assertFalse(self.rmark.exists())

    def test_forever_mode_waits_instead_of_exiting(self):
        self.env["FLEET_MIN_DISK_MB"] = str(10 ** 12)
        self.submit()
        proc = subprocess.Popen(self.runner_argv(self.url, extra=["--idle", "0.2"]), env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL)
        try:
            time.sleep(3)
            self.assertIsNone(proc.poll(), "runner exited while capacity was short")
            t = self.store().get_task("x")
            self.assertEqual((t["status"], t["attempts"]), ("queued", []))
        finally:
            proc.terminate()
            proc.wait(10)
        self.assertEqual(self.adapter_runs(), [])

    def test_enough_capacity_runs_normally(self):
        self.env["FLEET_MIN_DISK_MB"] = "1"
        self.env["FLEET_MIN_MEM_MB"] = "1"
        self.work_once()
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")


class WrongModelTest(Parity):
    LINE = "MODEL MISMATCH: requested big-model, session s1 ran small-model"

    def test_worker_exit_86_discards_and_benches(self):
        self.set_adapter(f'touch EDITED.txt\necho "{self.LINE}" >&2\nexit 86')
        r, t0, t1 = self.work_once()
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["revisions"]), ("queued", 0))
        self.assertEqual(t["attempts"][0]["status"], "limited")
        self.assertFalse(self.store().get_patch("x"))
        self.assertBench("codex", 900, t0, t1)
        self.assertIn(self.LINE, r.stderr)

    def test_default_mismatch_bench_is_six_hours(self):
        del self.env["FLEET_MISMATCH_BENCH"]
        self.set_adapter(f'echo "{self.LINE}" >&2\nexit 86')
        _, t0, t1 = self.work_once()
        self.assertBench("codex", 21600, t0, t1)

    def test_mismatch_line_is_redacted(self):
        self.set_adapter(f'echo "MODEL MISMATCH: requested x, session {TOKEN} ran y" >&2\nexit 86')
        r, _, _ = self.work_once()
        self.assertIn("MODEL MISMATCH", r.stderr)
        self.assertNotIn(TOKEN, r.stdout + r.stderr)

    def test_mismatch_wins_over_limit_text(self):
        self.set_adapter(f'echo "usage limit reached, try again in 3 hours" >&2\necho "{self.LINE}" >&2\nexit 86')
        _, t0, t1 = self.work_once()
        self.assertBench("codex", 900, t0, t1)

    def test_review_exit_86_ignores_the_verdict(self):
        self.candidate()
        self.set_review(f'echo \'{{"verdict":"pass"}}\'\necho "{self.LINE}" >&2\nexit 86')
        t0 = time.time()
        r, t = self.review_once()
        t1 = time.time()
        self.assertEqual(t["status"], "review_pending")
        self.assertEqual(t["revisions"], 0)
        self.assertEqual(t["attempts"][-1]["status"], "limited")
        self.assertBench("vibe", 900, t0, t1)
        self.assertIn(self.LINE, r.stderr)


if __name__ == "__main__":
    unittest.main()
