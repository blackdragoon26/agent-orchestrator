"""Offline integration tests for the fleet CLI."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

import fleet_testenv


ROOT = Path(__file__).resolve().parent


class FleetTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory(prefix="fleet-test-", dir=ROOT)
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIT_") and key != "BASH_ENV"
        }
        self.env.update(
            FLEET_HOME=str(self.home),
            ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"),
            ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
            TMPDIR=str(self.root),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Fleet Test",
            GIT_AUTHOR_EMAIL="fleet@example.invalid",
            GIT_COMMITTER_NAME="Fleet Test",
            GIT_COMMITTER_EMAIL="fleet@example.invalid",
        )
        self.env = fleet_testenv.guard(self.root, self.env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.root), "a real model CLI was invoked"))
        self.run_command("git", "init", "--quiet", "--template=", str(self.repo))
        (self.repo / "base.txt").write_text("base content\n", encoding="utf-8")
        self.git("add", "base.txt")
        self.git("commit", "--quiet", "--signoff", "-m", "test: seed repository")
        self.base_sha = self.git("rev-parse", "HEAD").strip()

    def run_command(self, *args):
        result = subprocess.run(
            args, cwd=self.root, env=self.env, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(
            result.returncode, 0, f"{args!r}\n{result.stdout}{result.stderr}"
        )
        return result.stdout

    def git(self, *args, repo=None):
        return self.run_command("git", "-C", str(repo or self.repo), *args)

    def fleet(self, *args):
        return self.run_command(sys.executable, str(ROOT / "fleet.py"), *args)

    def submit(self, task_id):
        self.fleet(
            "submit", "--repo", str(self.repo), "--base", self.base_sha,
            "--task", "Make a stub edit", "--work-limit", "10", "--id", task_id,
        )

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn:
            return conn.execute(sql, parameters).fetchall()

    def test_submit_is_idempotent(self):
        self.submit("duplicate")
        self.submit("duplicate")

        self.assertEqual(
            self.query("SELECT id, status FROM tasks"), [("duplicate", "queued")]
        )

    def test_run_once_exports_patch_that_reproduces_stored_tree(self):
        task_id = "stub-edit"
        self.submit(task_id)
        run_output = self.fleet("run", "--once")
        self.assertEqual(
            self.query("SELECT id, status FROM tasks"), [(task_id, "ready")], run_output
        )
        self.assertCountEqual(
            self.query("SELECT kind, status FROM attempts WHERE task_id = ?", (task_id,)),
            [("worker", "done"), ("review", "done")],
        )
        patches = self.query(
            "SELECT base_sha, tree_id FROM patches WHERE task_id = ?", (task_id,)
        )
        self.assertEqual(len(patches), 1)
        base_sha, tree_id = patches[0]
        self.assertEqual(base_sha, self.base_sha)

        export_dir = self.root / "export"
        self.fleet("export", "--id", task_id, "--out", str(export_dir))
        replay = self.root / "replay"
        self.git("worktree", "add", "--detach", str(replay), base_sha)
        self.git("apply", "--index", str(export_dir / "change.patch"), repo=replay)
        actual_tree = self.git("write-tree", repo=replay).strip()
        self.assertEqual(actual_tree, tree_id)
        self.assertEqual(
            (replay / "FLEET_STUB.txt").read_text(encoding="utf-8"), "stub worker edit\n"
        )

    def seed_launch(self, task_id, attempt_id, kind, task_status):
        self.submit(task_id)
        started = time.time()
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn, conn:
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (task_status, task_id))
            conn.execute(
                "INSERT INTO attempts (id, task_id, kind, status, started) VALUES (?, ?, ?, ?, ?)",
                (attempt_id, task_id, kind, "launching", started),
            )
        attempt_dir = self.home / "attempts" / attempt_id
        attempt_dir.mkdir()
        (attempt_dir / "start.json").write_text(
            json.dumps({
                "attempt": attempt_id,
                "task": task_id,
                "kind": kind,
                "t": started,
            }),
            encoding="utf-8",
        )
        return attempt_dir

    def test_reconcile_requeues_one_interrupted_worker(self):
        task_id = "interrupted"
        attempt_id = "worker_interrupted"
        attempt_dir = self.seed_launch(task_id, attempt_id, "worker", "running")

        self.fleet("reconcile")

        self.assertEqual(self.query("SELECT id, status FROM tasks"), [(task_id, "queued")])
        self.assertEqual(
            self.query("SELECT id, status FROM attempts"), [(attempt_id, "ambiguous")]
        )
        self.assertFalse((attempt_dir / "exit.json").exists())

    def test_reconcile_escalates_two_interruptions_without_relaunching(self):
        task_id = "interrupted"
        review_id = "review_interrupted"
        attempt_dir = self.seed_launch(task_id, review_id, "review", "reviewing")
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn, conn:
            conn.execute(
                "INSERT INTO attempts (id, task_id, kind, status, started, ended) "
                "VALUES (?, ?, 'worker', 'ambiguous', ?, ?)",
                ("worker_interrupted", task_id, time.time() - 2, time.time() - 1),
            )

        self.fleet("reconcile")

        self.assertEqual(
            self.query("SELECT id, status, last_feedback FROM tasks"),
            [(task_id, "escalated", "interrupted 2 times, escalated by reconcile")],
        )
        attempts = [("worker_interrupted", "ambiguous"), (review_id, "ambiguous")]
        attempt_query = "SELECT id, status FROM attempts WHERE task_id = ?"
        self.assertCountEqual(self.query(attempt_query, (task_id,)), attempts)
        output = self.fleet("run", "--once")
        self.assertCountEqual(self.query(attempt_query, (task_id,)), attempts, output)
        self.assertFalse((attempt_dir / "exit.json").exists())

    def test_reconcile_resumes_review_with_stored_candidate(self):
        task_id = "interrupted"
        review_id = "review_interrupted"
        attempt_dir = self.seed_launch(task_id, review_id, "review", "reviewing")
        worker_id = "worker_candidate"
        worker_dir = self.home / "attempts" / worker_id
        worker_dir.mkdir()
        patch_path = worker_dir / "candidate.patch"
        (self.repo / "base.txt").write_text("candidate content\n", encoding="utf-8")
        self.git("add", "base.txt")
        tree_id = self.git("write-tree").strip()
        patch = self.git("diff", "--cached").encode("utf-8")
        patch_path.write_bytes(patch)
        digest = hashlib.sha256(patch).hexdigest()
        candidate = (worker_id, task_id, self.base_sha, tree_id, digest, str(patch_path))
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn, conn:
            conn.execute(
                "INSERT INTO attempts (id, task_id, kind, status) VALUES (?, ?, 'worker', 'done')",
                (worker_id, task_id),
            )
            conn.execute("INSERT INTO patches VALUES (?, ?, ?, ?, ?, ?)", candidate)

        self.fleet("reconcile")

        self.assertEqual(
            self.query("SELECT id, status FROM tasks"), [(task_id, "review_pending")]
        )
        self.assertCountEqual(
            self.query("SELECT id, status FROM attempts"),
            [(worker_id, "done"), (review_id, "ambiguous")],
        )
        self.assertEqual(self.query("SELECT * FROM patches"), [candidate])
        self.assertEqual(patch_path.read_bytes(), patch)
        self.assertFalse((attempt_dir / "exit.json").exists())


if __name__ == "__main__":
    unittest.main()
