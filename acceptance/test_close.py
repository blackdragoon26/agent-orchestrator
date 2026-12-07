"""Behavioral acceptance test: `fleet.py close` retires tasks as applied or dropped.
Run from the repo root: python3 -m unittest -v test_close
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())


class CloseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="close-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        (self.t / "wt").mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        self.marker = self.t / "worker_runs"
        w = self.t / "w.sh"
        w.write_text(f'#!/usr/bin/env bash\necho run >> "{self.marker}"\necho x > "$1/f"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), FLEET_MEMORY_DIR=str(self.t / "mem"),
                   TMPDIR=str(self.t / "wt"), ORCH_WORKER_CMD=str(w),
                   ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(self.t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)
        for tid, st in (("r1", "ready"), ("r2", "ready"), ("q1", "queued"), ("e1", "escalated"),
                        ("run1", "running"), ("rv1", "reviewing"), ("rp1", "review_pending")):
            r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", f"task {tid}",
                           "--work-limit", "60", "--id", tid)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.db("UPDATE tasks SET status=? WHERE id=?", (st, tid))

    def fleet(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=self.env,
                              capture_output=True, text=True, timeout=120)

    def db(self, sql, args=()):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c, c:
            return c.execute(sql, args).fetchall()

    def status(self, tid):
        return self.db("SELECT status FROM tasks WHERE id=?", (tid,))[0][0]

    def listed(self, *args):
        out = self.fleet("status", *args).stdout
        return {l.split()[0] for l in out.splitlines() if l.strip() and not l.startswith(" ")}

    def test_close_defaults_to_dropped(self):
        r = self.fleet("close", "--id", "r1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.status("r1"), "dropped")

    def test_close_as_applied(self):
        r = self.fleet("close", "--id", "r1", "--as", "applied")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.status("r1"), "applied")

    def test_closable_states(self):
        for tid in ("q1", "e1", "rp1"):
            with self.subTest(tid=tid):
                self.assertEqual(self.fleet("close", "--id", tid).returncode, 0)
                self.assertEqual(self.status(tid), "dropped")

    def test_live_tasks_refused(self):
        for tid, st in (("run1", "running"), ("rv1", "reviewing")):
            with self.subTest(tid=tid):
                r = self.fleet("close", "--id", tid)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(self.status(tid), st)

    def test_unknown_id_and_bad_as(self):
        self.assertNotEqual(self.fleet("close", "--id", "nope").returncode, 0)
        self.assertNotEqual(self.fleet("close", "--id", "r1", "--as", "done").returncode, 0)
        self.assertEqual(self.status("r1"), "ready")
        self.assertNotEqual(self.fleet("close").returncode, 0)          # needs --id or --status

    def test_bulk_by_status(self):
        r = self.fleet("close", "--status", "ready", "--as", "applied")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.status("r1"), self.status("r2")), ("applied", "applied"))
        self.assertEqual(self.status("q1"), "queued")
        self.assertEqual(self.status("e1"), "escalated")

    def test_bulk_refuses_live_statuses(self):
        self.assertNotEqual(self.fleet("close", "--status", "running").returncode, 0)
        self.assertEqual(self.status("run1"), "running")

    def test_closed_tasks_hidden_from_status_unless_all(self):
        self.fleet("close", "--id", "r1")
        self.fleet("close", "--id", "r2", "--as", "applied")
        shown = self.listed()
        self.assertNotIn("r1", shown)
        self.assertNotIn("r2", shown)
        self.assertIn("q1", shown)
        everything = self.listed("--all")
        self.assertTrue({"r1", "r2", "q1"} <= everything, everything)

    def test_closed_task_never_claimed(self):
        self.db("UPDATE tasks SET status='escalated' WHERE status IN ('running','reviewing','review_pending')")
        self.fleet("close", "--id", "q1")
        self.fleet("run", "--once")
        self.assertFalse(self.marker.exists(), "a closed task was run")
        self.assertEqual(self.status("q1"), "dropped")

    def test_requeue_reopens(self):
        self.fleet("close", "--id", "e1")
        r = self.fleet("requeue", "--id", "e1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.status("e1"), "queued")

    def test_export_refuses_dropped(self):
        self.fleet("close", "--id", "r1")
        self.assertNotEqual(self.fleet("export", "--id", "r1").returncode, 0)

    def test_burn_does_not_count_closed_as_pending(self):
        self.db("UPDATE tasks SET status='dropped' WHERE status != 'ready'")
        r = subprocess.run([sys.executable, str(ROOT / "fleet.py"), "burn", "--pool", "1", "--cooldown", "1"],
                           cwd=self.t, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing left queued", r.stdout)


if __name__ == "__main__":
    unittest.main()
