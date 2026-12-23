"""A task can start from commits nobody pushed: they travel with the task.

Real pieces end to end: the fleet command submits from a developer checkout, a
real queue stores the task, and a runner whose clone only knows origin does the
work. A second clone, which never saw the commits either, does the review."""
import base64
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

import queue_commits
import test_runner
from test_runner import ROOT, git


class UnpushedTaskTest(test_runner.WithQueue):
    set_review = test_runner.ReviewRunnerTest.set_review
    review_once = test_runner.ReviewRunnerTest.review_once

    def setUp(self):
        super().setUp()
        self.rmark = self.tmp / "review-ran"
        self.review = self.tmp / "review.sh"
        self.set_review('echo \'{"verdict":"pass","reason":"fine"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": name, "enabled": True, "worker": str(self.adapter),
             "review": str(self.review)} for name in ("codex", "vibe")]}))
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.repo), str(self.origin))
        self.dev = self.clone("dev")
        self.runner_a, self.runner_b = self.clone("a"), self.clone("b")
        # what task 1 left behind: applied and committed here, never pushed
        (self.dev / "task1.txt").write_text("first\n")
        (self.dev / "README.md").write_text("sandbox, edited by task 1\n")
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-qm", "task 1")
        self.tip = git(self.dev, "rev-parse", "HEAD")
        self.token_path = self.tmp / "submit.token"
        self.token_path.write_text(self.SUB)
        os.chmod(self.token_path, 0o600)

    def clone(self, name):
        git(self.tmp, "clone", "-q", str(self.origin), str(self.tmp / name))
        return self.tmp / name

    def serve_from(self, clone):
        (self.tmp / "projects.json").write_text(json.dumps(
            {"projects": [{"name": "sandbox", "path": str(clone)}]}))

    def cli(self, *args):
        self.serve_from(self.dev)
        env = dict(self.env, FLEET_QUEUE_URL=self.url,
                   FLEET_QUEUE_TOKEN=str(self.token_path),
                   FLEET_QUEUE_PROJECTS=str(self.tmp / "projects.json"))
        r = subprocess.run([sys.executable, str(ROOT / "fleet_queue_cli.py"), *args],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def submit_from_dev(self, *extra):
        return self.cli("submit", "--repo", str(self.dev), "--id", "x",
                        "--task", "build on task 1", *extra)

    def placement_reason(self, task_id):
        with contextlib.closing(sqlite3.connect(self.qhome / "queue.db")) as db:
            return db.execute("SELECT reason FROM placement_failures WHERE task_id = ?",
                              (task_id,)).fetchone()[0]

    def work(self, task_id="x"):
        self.serve_from(self.runner_a)
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.store().get_task(task_id)

    def test_a_task_builds_on_a_commit_nobody_pushed(self):
        self.set_adapter("cat task1.txt > task2.txt")
        self.submit_from_dev("--acceptance", "grep -q first task2.txt")
        self.assertEqual(self.work()["status"], "review_pending")
        self.serve_from(self.runner_b)
        self.assertEqual(self.review_once()["status"], "ready")
        # nothing was published and no clone gained a branch
        for repo in (self.origin, self.runner_a, self.runner_b):
            self.assertNotIn(self.tip, git(repo, "for-each-ref"))

    def test_a_batch_carries_them_too(self):
        batch = self.tmp / "batch.jsonl"
        batch.write_text(json.dumps({"id": "x", "task": "one"}) + "\n")
        self.cli("submit-batch", "--repo", str(self.dev), "--file", str(batch))
        self.assertEqual(self.work()["status"], "review_pending")

    def test_a_task_made_from_another_one_has_them_too(self):
        # "requeue with a note" builds a new task from what the queue shows,
        # which is without the commits, and cancels the old one
        self.submit_from_dev()
        self.submit("y", base=self.tip)
        with contextlib.closing(sqlite3.connect(self.qhome / "queue.db")) as db:
            db.execute("UPDATE tasks SET status = 'cancelled' WHERE id = 'x'")
            db.commit()
            # and they are stored once, not once per task
            self.assertEqual(db.execute("SELECT COUNT(*) FROM base_commits").fetchone()[0], 1)
        self.assertEqual(self.work("y")["status"], "review_pending")

    def test_the_task_list_never_shows_them(self):
        self.submit_from_dev()
        for path in ("/v1/tasks", "/v1/tasks/x"):
            code, doc = self.call("GET", path, self.SUB)
            self.assertEqual(code, 200)
            self.assertNotIn("commits", json.dumps(doc))

    def test_a_pushed_base_sends_nothing(self):
        r = self.submit_from_dev("--base", self.base)
        self.assertEqual(r.stderr, "")
        code, lease = self.call("POST", "/v1/lease", self.token, {"providers": ["codex"]})
        self.assertEqual(code, 200)
        self.assertNotIn("commits_b64", lease)

    def test_a_branch_somebody_rewrote_does_not_count_as_pushed(self):
        git(self.dev, "push", "-q", "origin", "HEAD:feat")
        other = self.clone("other")
        git(other, "checkout", "-q", "-b", "feat", "origin/main")
        (other / "else.txt").write_text("another version\n")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "another version")
        git(other, "push", "-qf", "origin", "feat")
        self.submit_from_dev()
        self.assertEqual(self.work()["status"], "review_pending")

    def test_an_origin_that_does_not_answer_or_has_odd_names_is_no_problem(self):
        # written straight into the file: not every disk takes this as a file name
        with open(self.origin / "packed-refs", "ab") as handle:
            handle.write(self.base.encode() + b" refs/heads/zz-caf\xe9\n")
        self.assertIsNone(queue_commits.unpushed(self.dev, self.base))
        self.origin.rename(self.tmp / "gone.git")
        self.assertIsNone(queue_commits.unpushed(self.dev, self.base))
        self.assertTrue(queue_commits.unpushed(self.dev, self.tip))

    def test_the_queue_refuses_what_is_not_a_pack(self):
        for bad in ("???", 7, "", base64.b64encode(b"hello").decode()):
            code, _ = self.call("POST", "/v1/tasks", self.SUB, {
                "project": "sandbox", "base_sha": self.tip, "task": "t",
                "commits_b64": bad})
            self.assertEqual(code, 400, bad)

    def test_a_broken_pack_is_a_placement_failure(self):
        self.submit(base=self.tip,
                    commits_b64=base64.b64encode(b"PACK broken").decode())
        task = self.work()
        self.assertEqual(task["status"], "queued")
        self.assertEqual([a["status"] for a in task["attempts"]], ["placement_failed"])
        self.assertEqual(self.adapter_runs(), [])

    def test_a_clone_behind_the_senders_origin_is_a_placement_failure(self):
        # The pack leaves out what the sender's origin has. A clone that lacks
        # that part and cannot fetch must not work on half a commit.
        seed = self.clone("seed")
        (seed / "later.txt").write_text("later\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "later")
        git(seed, "push", "-q", "origin", "main")
        git(self.dev, "fetch", "-q", "origin")
        git(self.dev, "rebase", "-q", "origin/main")
        self.submit_from_dev()
        self.cli("submit", "--repo", str(self.dev), "--id", "y", "--task", "again")
        # The half that arrived with x must not pass for the commit with y:
        # then nothing would fetch the rest.
        for task_id in ("x", "y"):
            task = self.work(task_id)
            self.assertEqual([a["status"] for a in task["attempts"]],
                             ["placement_failed"])
            self.assertIn("incomplete", self.placement_reason(task_id))
        self.assertEqual(self.adapter_runs(), [])
        git(self.runner_a, "fetch", "-q", "origin")
        self.cli("submit", "--repo", str(self.dev), "--id", "z", "--task", "again")
        self.assertEqual(self.work("z")["status"], "review_pending")

    def test_a_branch_deleted_on_origin_does_not_count_as_pushed(self):
        # task 1 was pushed as a branch, merged and deleted: this checkout still
        # has origin/feat, a clone made later does not have its commits
        git(self.dev, "push", "-q", "origin", "HEAD:feat")
        git(self.origin, "branch", "-D", "feat")
        self.set_adapter("cat task1.txt > task2.txt")
        for task_id in ("x", "y"):
            self.cli("submit", "--repo", str(self.dev), "--id", task_id, "--task", "t")
            self.assertEqual(self.work(task_id)["status"], "review_pending", task_id)
            (self.dev / "more.txt").write_text("on top, after %s\n" % task_id)
            git(self.dev, "add", "-A")
            git(self.dev, "commit", "-qm", "more")


if __name__ == "__main__":
    unittest.main()
