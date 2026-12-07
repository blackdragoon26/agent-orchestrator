"""Behavioral acceptance test for step 5a: guardrails, provider receipts, budget
recording and clean SIGTERM shutdown wired into fleet.py.
Run from the repo root: python3 -m unittest -v test_step5a
"""
import json
import os
import signal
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


def wait_for(pred, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


class Step5aTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="s5a-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        self.wtmp = self.t / "wt"
        self.wtmp.mkdir()
        self.adapters = self.t / "adapters"
        self.adapters.mkdir()
        self.forbidden = self.t / "forbidden"
        (self.forbidden / "secret").mkdir(parents=True)
        self.excl = self.t / "exclusions.json"
        self.set_exclusions([str(self.forbidden)])
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        self.env.update(
            FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(self.excl),
            FLEET_MEMORY_DIR=str(self.t / "mem"), TMPDIR=str(self.wtmp),
            ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"),
            ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
        )
        self.env = fleet_testenv.guard(self.t, self.env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.init_repo(self.repo)

    # ---------- helpers ----------
    def set_exclusions(self, paths):
        self.excl.write_text(json.dumps({"paths": paths, "processes": [], "placeholders": []}))

    def init_repo(self, path):
        path.mkdir(parents=True)
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=path, env=self.env, check=True, capture_output=True)

    def fleet(self, *args, env=None):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t,
                              env=env or self.env, capture_output=True, text=True, timeout=120)

    def submit(self, tid, repo=None, env=None):
        return self.fleet("submit", "--repo", str(repo or self.repo), "--base", "HEAD",
                          "--task", "stub edit", "--work-limit", "60", "--id", tid, env=env)

    def adapter(self, name, body):
        p = self.adapters / name
        p.write_text("#!/usr/bin/env bash\nset -u\n" + body + "\n")
        return str(p)

    def query(self, sql, args=()):
        db = self.home / "fleet.db"
        if not db.exists():
            return []
        with closing(sqlite3.connect(db)) as c:
            return c.execute(sql, args).fetchall()

    def task(self, tid):
        rows = self.query("SELECT status, last_feedback FROM tasks WHERE id=?", (tid,))
        return rows[0] if rows else None

    def receipt(self, kind, name="start.json"):
        rows = self.query("SELECT id FROM attempts WHERE kind=? ORDER BY started", (kind,))
        self.assertTrue(rows, f"no {kind} attempt")
        return json.loads((self.home / "attempts" / rows[-1][0] / name).read_text())

    def usage(self):
        db = self.home / "budget.db"
        if not db.exists():
            return []
        with closing(sqlite3.connect(db)) as c:
            return sorted(c.execute("SELECT worker, kind FROM usage").fetchall())

    def listed_worktrees(self):
        out = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=self.repo, env=self.env,
                             capture_output=True, text=True, check=True).stdout
        return {l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("worktree ")}

    # ---------- guardrails ----------
    def test_submit_refuses_excluded_repo(self):
        bad = self.forbidden / "repo"
        self.init_repo(bad)
        r = self.submit("bad", repo=bad)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("exclu", (r.stdout + r.stderr).lower())
        self.assertIsNone(self.task("bad"))
        batch = self.t / "batch.jsonl"
        batch.write_text(json.dumps({"id": "bad2", "task": "x"}) + "\n")
        r = self.fleet("submit-batch", "--repo", str(bad), "--file", str(batch))
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIsNone(self.task("bad2"))

    def test_submit_fails_closed_without_exclusions(self):
        env = {**self.env, "FLEET_EXCLUSIONS": str(self.t / "missing.json")}
        r = self.submit("x", env=env)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIsNone(self.task("x"))

    def test_launch_refused_when_repo_or_worktree_excluded(self):
        marker = self.t / "worker_ran"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter("w.sh", f'touch "{marker}"; echo x > "$1/f"')}
        for i, newly_excluded in enumerate((self.wtmp, self.repo)):
            with self.subTest(excluded=newly_excluded.name):
                tid = f"t{i}"
                self.set_exclusions([str(self.forbidden)])
                self.assertEqual(self.submit(tid, env=env).returncode, 0)
                self.set_exclusions([str(self.forbidden), str(newly_excluded)])
                self.fleet("run", "--once", env=env)
                self.assertFalse(marker.exists(), "worker launched in an excluded location")
                status, feedback = self.task(tid)
                self.assertEqual(status, "escalated")
                self.assertIn("exclu", (feedback or "").lower())
                self.assertEqual(self.query("SELECT COUNT(*) FROM attempts WHERE task_id=?", (tid,))[0][0], 0)
                self.assertEqual([p for p in self.wtmp.iterdir() if p.name.startswith("fleet-wt-")], [])

    def test_patch_path_into_excluded_tree_blocked(self):
        marker = self.t / "review_ran"
        env = {**self.env,
               "ORCH_WORKER_CMD": self.adapter("w.sh", f'echo ok > "$1/fine.txt"; ln -s "{self.forbidden / "secret"}" "$1/evil"'),
               "ORCH_REVIEW_CMD": self.adapter("r.sh", f'touch "{marker}"; echo \'{{"verdict":"pass"}}\'')}
        self.assertEqual(self.submit("p", env=env).returncode, 0)
        self.fleet("run", "--once", env=env)
        status, feedback = self.task("p")
        self.assertEqual(status, "escalated")
        self.assertIn("evil", feedback or "")
        self.assertFalse(marker.exists(), "excluded patch was sent to review")
        self.assertEqual(self.query("SELECT COUNT(*) FROM attempts WHERE kind='review'")[0][0], 0)

    # ---------- receipts and budget ----------
    def test_receipts_and_budget_after_pass(self):
        self.assertEqual(self.submit("ok").returncode, 0)
        r = self.fleet("run", "--once")
        self.assertEqual(self.task("ok")[0], "ready", r.stdout + r.stderr)
        w = self.receipt("worker")
        rv = self.receipt("review")
        self.assertEqual(w["provider"], "single")
        self.assertEqual(rv["provider"], "single")
        self.assertTrue(rv.get("checkout"))
        self.assertNotEqual(rv["checkout"], w["checkout"])
        self.assertEqual(self.usage(), [("single", "review"), ("single", "worker")])

    def test_budget_recorded_on_limit(self):
        env = {**self.env, "ORCH_WORKER_CMD": str(ROOT / "workers" / "stub_limit.sh")}
        self.assertEqual(self.submit("lim", env=env).returncode, 0)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.task("lim")[0], "queued")
        self.assertEqual(self.usage(), [("single", "worker")])

    # ---------- SIGTERM ----------
    def start_and_term(self, tids, extra):
        started = self.t / "started"
        started.mkdir()
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "slow.sh", f'touch "{started}/$(basename "$1")"; echo x > "$1/f"; sleep 60')}
        for tid in tids:
            self.assertEqual(self.submit(tid, env=env).returncode, 0)
        p = subprocess.Popen([sys.executable, str(ROOT / "fleet.py"), "run", *extra], cwd=self.t, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.assertTrue(wait_for(lambda: len(list(started.iterdir())) == len(tids)), "workers never started")
        checkouts = [json.loads((self.home / "attempts" / a / "start.json").read_text())["checkout"]
                     for (a,) in self.query("SELECT id FROM attempts WHERE kind='worker'")]
        self.assertEqual(len(checkouts), len(tids))
        for c in checkouts:
            self.assertTrue(Path(c).exists())
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=30)
        for c in checkouts:
            self.assertFalse(Path(c).exists(), f"worktree {c} leaked")
            self.assertNotIn(c, self.listed_worktrees())
        for (a,) in self.query("SELECT id FROM attempts WHERE kind='worker'"):
            self.assertFalse((self.home / "attempts" / a / "exit.json").exists(),
                             "an interrupted attempt must not look finished")
        self.fleet("reconcile")
        for tid in tids:
            self.assertEqual(self.task(tid)[0], "queued")

    def test_sigterm_drops_worktree(self):
        self.start_and_term(["s1"], ["--once"])

    def test_sigterm_drops_worktrees_in_pool_mode(self):
        self.start_and_term(["s1", "s2"], ["--pool", "2"])


if __name__ == "__main__":
    unittest.main()
