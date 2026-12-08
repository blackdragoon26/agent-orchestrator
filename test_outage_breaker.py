"""Behavioral acceptance test: fleet.py treats a provider that fails without output as a provider
problem, not as bad work, and benches a provider that keeps failing (an outage breaker).

A "provider failure" is a worker or review adapter run that exited nonzero and is not a usage limit,
not a wrong-model run (exit 86) and not a run fleet.py killed at its work limit, and that left nothing
usable: a worker with no changes, a review with no parseable verdict.
Run from the repo root: python3 -m unittest -v test_outage_breaker
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())


class Breaker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="breaker-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        self.home, self.repo = t / "home", t / "repo"
        (t / "wt").mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "FLEET_", "ORCH_")) and k != "BASH_ENV"}
        self.env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                        FLEET_MEMORY_DIR=str(t / "memory"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)
        self.runs = t / "adapter-runs"
        self.set_worker("ok")
        self.set_review("pass")

    # -- adapters -------------------------------------------------------------
    def script(self, name, body):
        p = self.t / name
        p.write_text("#!/usr/bin/env bash\n" + f'echo {name} >> "{self.runs}"\n' + body)
        return p

    def set_worker(self, mode):
        body = {
            "ok": 'echo edit >> "$1/app.txt"\necho done\n',
            "fail": 'echo "upstream connect error or disconnect/reset before headers" >&2\nexit 1\n',
            "fail_with_changes": 'echo edit >> "$1/app.txt"\necho "crashed late" >&2\nexit 1\n',
            "empty_ok": 'echo "nothing to do"\n',
            "limit": 'echo "You have hit your usage limit." >&2\nexit 1\n',
            "slow": 'sleep 30\n',
        }[mode]
        self.worker = self.script("worker.sh", body)

    def set_review(self, mode):
        body = {
            "pass": "echo '{\"verdict\":\"pass\"}'\n",
            "fail": 'echo "503 Service Unavailable" >&2\nexit 1\n',
            "garbage_ok": 'echo "I think it is fine"\n',
        }[mode]
        self.review = self.script("review.sh", body)

    # -- fleet ----------------------------------------------------------------
    def fleet(self, *args, **extra_env):
        env = fleet_testenv.guard(self.t, dict(self.env, ORCH_WORKER_CMD=str(self.worker),
                                               ORCH_REVIEW_CMD=str(self.review), **extra_env))
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=env,
                              capture_output=True, text=True, timeout=120)

    def submit(self, tid, work_limit=60):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", f"edit for {tid}",
                       "--id", tid, "--work-limit", str(work_limit))
        self.assertEqual(r.returncode, 0, r.stderr)

    def once(self, **extra_env):
        r = self.fleet("run", "--once", **extra_env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t)))
        return r.stdout + r.stderr

    def close(self, tid):
        r = self.fleet("close", "--id", tid, "--as", "dropped")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def task(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status, revisions FROM tasks WHERE id=?", (tid,)).fetchone()

    def review_verdicts(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            rows = c.execute("SELECT verdict FROM attempts WHERE task_id=? AND kind='review' ORDER BY started",
                             (tid,)).fetchall()
        return [json.loads(v) if v else None for (v,) in rows]

    def flag(self):
        p = self.home / "limit.single.flag"
        return json.loads(p.read_text()) if p.exists() else None

    def breaker_count(self):
        p = self.home / "breaker.json"
        return json.loads(p.read_text()).get("single", 0) if p.exists() else 0

    def adapter_runs(self):
        return self.runs.read_text().split() if self.runs.exists() else []

    def lessons(self):
        return "".join(p.read_text() for p in (self.t / "memory").rglob("lessons.md"))

    def fail_once_on_new_task(self, tid, **env):
        self.submit(tid)
        out = self.once(**env)
        self.assertEqual(self.task(tid), ("queued", 0), out)
        self.close(tid)
        return out


class WorkerFailureTest(Breaker):
    def test_failure_without_changes_requeues_without_a_revision(self):
        self.set_worker("fail")
        self.submit("a")
        out = self.once()
        self.assertEqual(self.task("a"), ("queued", 0), out)
        self.assertEqual(self.review_verdicts("a"), [])
        self.assertNotIn("a:", self.lessons())
        self.assertEqual(self.breaker_count(), 1)
        self.assertIsNone(self.flag())

    def test_third_failure_of_one_task_escalates(self):
        self.set_worker("fail")
        self.submit("a")
        for _ in range(2):
            out = self.once(FLEET_BREAKER_THRESHOLD="99")
            self.assertEqual(self.task("a"), ("queued", 0), out)
        out = self.once(FLEET_BREAKER_THRESHOLD="99")
        self.assertEqual(self.task("a"), ("escalated", 0), out)
        self.assertIn("provider failed 3 times", out)
        self.assertNotIn("upstream connect error", self.lessons())

    def test_failure_with_changes_is_reviewed_as_today(self):
        self.set_worker("fail_with_changes")
        self.submit("a")
        out = self.once()
        self.assertEqual(self.task("a")[0], "ready", out)
        self.assertEqual(len(self.review_verdicts("a")), 1)
        self.assertEqual(self.breaker_count(), 0)

    def test_success_without_changes_is_still_rejected(self):
        self.set_worker("empty_ok")
        self.submit("a")
        out = self.once()
        self.assertEqual(self.task("a")[0], "rejected", out)
        self.assertEqual(self.breaker_count(), 0)

    def test_timeout_is_not_a_provider_failure(self):
        self.set_worker("slow")
        self.submit("a", work_limit=2)
        out = self.once()
        self.assertEqual(self.task("a")[0], "rejected", out)
        self.assertEqual(self.breaker_count(), 0)
        self.assertIsNone(self.flag())

    def test_usage_limit_is_not_counted(self):
        self.set_worker("fail")
        self.fail_once_on_new_task("a")
        self.set_worker("limit")
        self.submit("b")
        out = self.once()
        self.assertEqual(self.task("b"), ("queued", 0), out)
        self.assertEqual(self.flag()["source"], "cooldown")
        self.assertEqual(self.breaker_count(), 1)


class BreakerTripTest(Breaker):
    def test_three_failures_in_a_row_bench_the_provider(self):
        self.set_worker("fail")
        t0 = time.time()
        self.fail_once_on_new_task("a", FLEET_OUTAGE_BENCH="900")
        self.fail_once_on_new_task("b", FLEET_OUTAGE_BENCH="900")
        self.assertIsNone(self.flag())
        out = self.fail_once_on_new_task("c", FLEET_OUTAGE_BENCH="900")
        t1 = time.time()
        flag = self.flag()
        self.assertIsNotNone(flag, out)
        self.assertEqual(flag["source"], "outage")
        self.assertTrue(t0 + 900 - 5 <= flag["until"] <= t1 + 900 + 5, flag)
        self.assertIn("outage", out)
        self.assertEqual(self.breaker_count(), 0, "the count restarts after a trip")
        runs_before = len(self.adapter_runs())
        self.submit("d")
        self.once()
        self.assertEqual(len(self.adapter_runs()), runs_before, "a benched provider was launched")
        self.assertEqual(self.task("d"), ("queued", 0))

    def test_default_outage_bench_is_thirty_minutes(self):
        self.set_worker("fail")
        t0 = time.time()
        for tid in "abc":
            self.fail_once_on_new_task(tid)
        t1 = time.time()
        flag = self.flag()
        self.assertEqual(flag["source"], "outage")
        self.assertTrue(t0 + 1800 - 5 <= flag["until"] <= t1 + 1800 + 5, flag)

    def test_threshold_is_configurable(self):
        self.set_worker("fail")
        for tid in "ab":
            self.fail_once_on_new_task(tid, FLEET_BREAKER_THRESHOLD="2")
        self.assertEqual(self.flag()["source"], "outage")

    def test_a_good_run_resets_the_count(self):
        self.set_worker("fail")
        self.fail_once_on_new_task("a")
        self.fail_once_on_new_task("b")
        self.assertEqual(self.breaker_count(), 2)
        self.set_worker("ok")
        self.submit("c")
        out = self.once()
        self.assertEqual(self.task("c")[0], "ready", out)
        self.assertEqual(self.breaker_count(), 0)
        self.set_worker("fail")
        self.fail_once_on_new_task("d")
        self.assertIsNone(self.flag())
        self.assertEqual(self.breaker_count(), 1)

    def test_outage_is_not_a_usage_limit_in_the_ledger(self):
        self.set_worker("fail")
        for tid in "abc":
            self.fail_once_on_new_task(tid)
        self.assertEqual(self.flag()["source"], "outage")
        db = self.home / "budget.db"
        if db.exists():
            with closing(sqlite3.connect(db)) as c:
                n = c.execute("SELECT COUNT(*) FROM limits").fetchone()[0]
            self.assertEqual(n, 0)


class ReviewFailureTest(Breaker):
    def test_review_failure_keeps_the_candidate(self):
        self.set_review("fail")
        self.submit("a")
        out = self.once()
        self.assertEqual(self.task("a"), ("review_pending", 0), out)
        verdicts = self.review_verdicts("a")
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["verdict"], "provider_failure")
        self.assertEqual(self.breaker_count(), 1)

    def test_three_review_failures_escalate_as_provider_failures(self):
        self.set_review("fail")
        self.submit("a")
        outs = [self.once(FLEET_BREAKER_THRESHOLD="99") for _ in range(3)]
        self.assertEqual(self.task("a")[0], "escalated", outs)
        self.assertIn("provider failed 3 times", outs[2])
        self.assertNotIn("review unusable", outs[2])

    def test_unparseable_review_with_exit_0_is_still_a_retry(self):
        self.set_review("garbage_ok")
        self.submit("a")
        out = self.once()
        self.assertEqual(self.task("a"), ("review_pending", 0), out)
        self.assertEqual(self.review_verdicts("a")[0]["verdict"], "retry")
        self.assertEqual(self.breaker_count(), 0)

    def test_parseable_review_resets_the_count(self):
        self.set_worker("fail")
        self.fail_once_on_new_task("a")
        self.assertEqual(self.breaker_count(), 1)
        self.set_worker("fail_with_changes")  # not a provider failure, not a reset
        self.set_review("pass")
        self.submit("b")
        out = self.once()
        self.assertEqual(self.task("b")[0], "ready", out)
        self.assertEqual(self.breaker_count(), 0)


if __name__ == "__main__":
    unittest.main()
