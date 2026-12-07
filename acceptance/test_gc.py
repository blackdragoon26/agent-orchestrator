"""Behavioral acceptance test for gc.py hardening: escalated tasks keep their
newest patch, and stale fleet worktrees are pruned.
Run from the repo root: python3 -m unittest -v test_gc
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(os.getcwd())
DAY = 86400.0
CLEAN = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
CLEAN.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
              "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def age(path, seconds_ago):
    t = time.time() - seconds_ago
    for p in [path, *path.iterdir()]:
        os.utime(p, (t, t), follow_symlinks=False)


class GcTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(os.path.realpath(tmp.name))
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "f").write_text("x\n")
        self.git("add", "f")
        self.git("commit", "-q", "-m", "c")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.env = {**CLEAN, "FLEET_HOME": str(self.home)}
        for tid in ("ready", "esc", "rej", "live"):
            subprocess.run([sys.executable, str(ROOT / "fleet.py"), "submit", "--repo", str(self.repo),
                            "--base", self.base, "--task", "x", "--work-limit", "10", "--id", tid],
                           env=self.env, check=True, capture_output=True)
        self.status = {"ready": "ready", "esc": "escalated", "rej": "rejected", "live": "running"}
        old = time.time() - 30 * DAY
        with closing(sqlite3.connect(self.home / "fleet.db")) as c, c:
            for tid, st in self.status.items():
                c.execute("UPDATE tasks SET status=? WHERE id=?", (st, tid))
                for n, rank in (("old", 0), ("new", 1)):
                    aid = f"worker_{tid}_{n}"
                    d = self.home / "attempts" / aid
                    d.mkdir(parents=True)
                    (d / "candidate.patch").write_text(f"patch {aid}\n")
                    c.execute("INSERT INTO attempts (id,task_id,kind,status,started,ended) VALUES (?,?,?,?,?,?)",
                              (aid, tid, "worker", "done", old + rank, old + rank + 1))
                    c.execute("INSERT INTO patches (attempt_id,task_id,base_sha,tree_id,digest,path) "
                              "VALUES (?,?,?,?,?,?)", (aid, tid, self.base, "t", "d", str(d / "candidate.patch")))
                    age(d, 30 * DAY)
            lid = "worker_live_launching"
            d = self.home / "attempts" / lid
            d.mkdir()
            (d / "start.json").write_text("{}")
            c.execute("INSERT INTO attempts (id,task_id,kind,status,started) VALUES (?,?,?,?,?)",
                      (lid, "rej", "worker", "launching", old))
            age(d, 30 * DAY)

    def git(self, *a, cwd=None):
        return subprocess.run(["git", *a], cwd=cwd or self.repo, env=CLEAN, check=True,
                              capture_output=True, text=True).stdout

    def gc(self, *a):
        r = subprocess.run([sys.executable, str(ROOT / "gc.py"), *a, "--home", str(self.home)],
                           cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertIn(r.returncode, (0,), r.stdout + r.stderr)
        return r.stdout

    def left(self):
        return set(os.listdir(self.home / "attempts"))

    def test_dry_run_deletes_nothing(self):
        before = self.left()
        self.gc("1")
        self.assertEqual(self.left(), before)

    def test_apply_keeps_the_right_dirs(self):
        self.gc("1", "--apply")
        left = self.left()
        self.assertIn("worker_ready_new", left)          # export source
        self.assertNotIn("worker_ready_old", left)
        self.assertIn("worker_esc_new", left)            # escalated keeps newest patch
        self.assertNotIn("worker_esc_old", left)
        self.assertNotIn("worker_rej_old", left)
        self.assertNotIn("worker_rej_new", left)
        self.assertIn("worker_live_old", left)           # unfinished task
        self.assertIn("worker_live_new", left)
        self.assertIn("worker_live_launching", left)     # launching attempt

    def worktree(self, name, days_old):
        p = self.t / name
        self.git("worktree", "add", "-q", "--detach", str(p), self.base)
        age(p, days_old * DAY)
        return p

    def listed(self):
        return {Path(line.split(" ", 1)[1]).name
                for line in self.git("worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")}

    def test_stale_fleet_worktrees_pruned(self):
        stale = self.worktree("fleet-wt-stale", 30)
        fresh = self.worktree("fleet-wt-fresh", 0)
        other = self.worktree("mine-old", 30)
        out = self.gc("1", "--worktrees")
        self.assertIn("fleet-wt-stale", out)
        self.assertTrue(stale.exists())                  # dry run by default
        self.gc("1", "--worktrees", "--apply")
        self.assertFalse(stale.exists())
        self.assertNotIn("fleet-wt-stale", self.listed())
        self.assertTrue(fresh.exists())
        self.assertIn("fleet-wt-fresh", self.listed())
        self.assertTrue(other.exists())                  # not a fleet worktree
        self.assertIn("mine-old", self.listed())
        self.assertTrue((self.repo / "f").exists())      # main worktree untouched

    def test_worktrees_flag_leaves_attempts_alone(self):
        before = self.left()
        self.gc("1", "--worktrees", "--apply")
        self.assertEqual(self.left(), before)


if __name__ == "__main__":
    unittest.main()
