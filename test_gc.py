"""Behavioral acceptance test for gc.py hardening: escalated tasks keep their
newest patch, and stale worktrees THIS fleet created (per its own receipts) are pruned.
Run from the repo root: python3 -m unittest -v test_gc
"""
import json
import os
import shlex
import shutil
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
        self.env = fleet_testenv.guard(self.t, {**CLEAN, "FLEET_HOME": str(self.home)})
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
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

    def worktree(self, name, days_old, owned=True):
        """A linked worktree; owned ones have a receipt in this fleet naming it as checkout."""
        p = self.t / name
        self.git("worktree", "add", "-q", "--detach", str(p), self.base)
        age(p, days_old * DAY)
        if owned:
            aid = f"worker_wt_{name.replace('-', '_')}"
            d = self.home / "attempts" / aid
            d.mkdir(parents=True)
            (d / "start.json").write_text(json.dumps(
                {"attempt": aid, "task": "rej", "kind": "worker", "checkout": str(p)}))
            (d / "exit.json").write_text(json.dumps({"attempt": aid, "code": 0}))
            old = time.time() - 30 * DAY
            with closing(sqlite3.connect(self.home / "fleet.db")) as c, c:
                c.execute("INSERT INTO attempts (id,task_id,kind,status,started,ended) VALUES (?,?,?,?,?,?)",
                          (aid, "rej", "worker", "done", old, old + 1))
            age(d, 30 * DAY)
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

    def test_foreign_fleet_worktree_never_touched(self):
        # Another fleet sharing this repo's .git makes fleet-wt-* worktrees this fleet has no receipt for.
        foreign = self.worktree("fleet-wt-foreign", 30, owned=False)
        out = self.gc("1", "--worktrees", "--apply")
        self.assertTrue(foreign.exists(), out)
        self.assertIn("fleet-wt-foreign", self.listed())

    def test_task_repo_given_as_subdirectory(self):
        sub = self.repo / "sub"
        sub.mkdir()
        with closing(sqlite3.connect(self.home / "fleet.db")) as c, c:
            c.execute("UPDATE tasks SET repo=?", (str(sub),))
        stale = self.worktree("fleet-wt-subrepo", 30)
        self.gc("1", "--worktrees", "--apply")
        self.assertFalse(stale.exists())
        self.assertNotIn("fleet-wt-subrepo", self.listed())

    def test_receipt_kept_while_its_worktree_exists(self):
        wt = self.worktree("fleet-wt-held", 30)
        self.gc("1", "--apply")                          # attempt mode only
        self.assertIn("worker_wt_fleet_wt_held", self.left())
        self.assertTrue(wt.exists())
        self.gc("1", "--worktrees", "--apply")           # worktree goes
        self.assertFalse(wt.exists())
        self.gc("1", "--apply")                          # now its receipt can go
        self.assertNotIn("worker_wt_fleet_wt_held", self.left())

    def test_worktrees_flag_leaves_attempts_alone(self):
        before = self.left()
        self.gc("1", "--worktrees", "--apply")
        self.assertEqual(self.left(), before)

    def test_worktrees_pruned_without_git_z_flag(self):
        # Simulate Git < 2.36, where `git worktree list --porcelain -z` exits 129.
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        oldgit = self.t / "oldgit"
        oldgit.mkdir()
        rejected = self.t / "z-rejected"
        shim = oldgit / "git"
        shim.write_text(
            "#!/bin/sh\n"
            'seen_wt=0; seen_list=0; seen_z=0\n'
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            '    worktree) seen_wt=1 ;;\n'
            '    list) seen_list=1 ;;\n'
            '    -z) seen_z=1 ;;\n'
            '  esac\n'
            'done\n'
            'if [ "$seen_wt" = 1 ] && [ "$seen_list" = 1 ] && [ "$seen_z" = 1 ]; then\n'
            f'  : >> {shlex.quote(str(rejected))}\n'
            "  echo \"error: unknown switch 'z'\" >&2\n"
            '  exit 129\n'
            'fi\n'
            f'exec {shlex.quote(real_git)} "$@"\n'
        )
        shim.chmod(0o755)
        stale = self.worktree("fleet-wt-stale-oldgit", 30)
        fresh = self.worktree("fleet-wt-fresh-oldgit", 0)
        other = self.worktree("mine-oldgit", 30)
        env = {**self.env, "PATH": f"{oldgit}{os.pathsep}{self.env.get('PATH', '')}"}
        r = subprocess.run([sys.executable, str(ROOT / "gc.py"), "1", "--worktrees", "--home", str(self.home)],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(rejected.exists(), "git -z fallback was not exercised")
        self.assertIn("fleet-wt-stale-oldgit", r.stdout)
        self.assertTrue(stale.exists())
        r = subprocess.run([sys.executable, str(ROOT / "gc.py"), "1", "--worktrees", "--apply", "--home", str(self.home)],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(stale.exists())
        self.assertNotIn("fleet-wt-stale-oldgit", self.listed())
        self.assertTrue(fresh.exists())
        self.assertIn("fleet-wt-fresh-oldgit", self.listed())
        self.assertTrue(other.exists())
        self.assertIn("mine-oldgit", self.listed())


if __name__ == "__main__":
    unittest.main()
