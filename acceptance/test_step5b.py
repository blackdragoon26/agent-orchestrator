"""Behavioral acceptance test for step 5b: project memory in worker prompts, lessons on
reject/escalate, the acceptance check run before review, requeue resetting the
interrupted count, and usage-limit hits recorded in the budget ledger.
Run from the repo root: python3 -m unittest -v test_step5b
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


class Step5bTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="s5b-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        self.mem = self.t / "mem"
        (self.t / "wt").mkdir()
        self.adapters = self.t / "adapters"
        self.adapters.mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [str(self.t / "forbidden")], "processes": [], "placeholders": []}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        self.env.update(
            FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), FLEET_MEMORY_DIR=str(self.mem),
            TMPDIR=str(self.t / "wt"),
            ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"),
            ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
        )
        self.env = fleet_testenv.guard(self.t, self.env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    # ---------- helpers ----------
    def fleet(self, *args, env=None):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t,
                              env=env or self.env, capture_output=True, text=True, timeout=120)

    def submit(self, tid, acceptance=None, work_limit="60", env=None):
        args = ["submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "stub edit",
                "--work-limit", work_limit, "--id", tid]
        if acceptance:
            args += ["--acceptance", acceptance]
        r = self.fleet(*args, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def adapter(self, name, body):
        p = self.adapters / name
        p.write_text("#!/usr/bin/env bash\nset -u\n" + body + "\n")
        return str(p)

    def reviewer(self, verdict, marker=None):
        touch = f'touch "{marker}"; ' if marker else ""
        return self.adapter("r.sh", f"{touch}cat <<'EOF'\n{json.dumps(verdict)}\nEOF")

    def db(self, sql, args=()):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c, c:
            return c.execute(sql, args).fetchall()

    def task(self, tid):
        return self.db("SELECT status, revisions, last_feedback FROM tasks WHERE id=?", (tid,))[0]

    def budget_rows(self, sql):
        db = self.home / "budget.db"
        if not db.exists():
            return []
        with closing(sqlite3.connect(db)) as c:
            return c.execute(sql).fetchall()

    def lessons(self):
        f = self.mem / "repo" / "lessons.md"
        return [l for l in f.read_text().splitlines() if l.strip()] if f.exists() else []

    # ---------- memory ----------
    def test_worker_prompt_starts_with_project_memory(self):
        (self.mem / "repo").mkdir(parents=True)
        (self.mem / "repo" / "brief.md").write_text("## Goals\nBRIEF-MARKER-5B\n")
        seen_w, seen_r = self.t / "prompt_seen", self.t / "review_seen"
        env = {**self.env,
               "ORCH_WORKER_CMD": self.adapter("w.sh", f'cp "$2" "{seen_w}"; echo x > "$1/f"'),
               "ORCH_REVIEW_CMD": self.adapter("rv.sh", f'cp "$2" "{seen_r}"; echo \'{{"verdict":"pass"}}\'')}
        self.submit("m", env=env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.task("m")[0], "ready")
        prompt = seen_w.read_text()
        self.assertIn("BRIEF-MARKER-5B", prompt)
        self.assertIn("Task:", prompt)
        self.assertLess(prompt.index("BRIEF-MARKER-5B"), prompt.index("Task:"))
        self.assertNotIn("BRIEF-MARKER-5B", seen_r.read_text())

    def test_broken_memory_never_blocks_a_task(self):
        outside = self.t / "outside"
        outside.mkdir()
        self.mem.mkdir()
        (self.mem / "repo").symlink_to(outside, target_is_directory=True)
        self.submit("b")
        self.fleet("run", "--once")
        self.assertEqual(self.task("b")[0], "ready")
        self.assertEqual(list(outside.iterdir()), [])

    def test_lessons_on_reject_and_escalate(self):
        env = {**self.env, "ORCH_REVIEW_CMD": self.reviewer({"verdict": "reject", "reason": "R-MARK-5B"})}
        self.submit("rj", env=env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.task("rj")[:2], ("queued", 1))
        self.assertEqual(len(self.lessons()), 1)
        self.assertIn("rj", self.lessons()[0])
        self.assertIn("R-MARK-5B", self.lessons()[0])
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.task("rj")[0], "escalated")
        self.assertEqual(len(self.lessons()), 2)
        self.assertIn("rj", self.lessons()[1])

    def test_lesson_on_reconcile_escalation(self):
        self.submit("ri")
        self.interrupt("ri", 2)
        self.fleet("reconcile")
        self.assertEqual(self.task("ri")[0], "escalated")
        self.assertTrue(any("ri" in l for l in self.lessons()), self.lessons())

    # ---------- acceptance check ----------
    def test_failing_acceptance_rejects_without_review(self):
        marker = self.t / "review_ran"
        env = {**self.env, "ORCH_REVIEW_CMD": self.reviewer({"verdict": "pass"}, marker)}
        self.submit("af", acceptance="echo ACC-OUT-5B; test -f MUST_EXIST", env=env)
        self.fleet("run", "--once", env=env)
        status, revisions, feedback = self.task("af")
        self.assertEqual((status, revisions), ("queued", 1))
        self.assertIn("acceptance", feedback.lower())
        self.assertIn("ACC-OUT-5B", feedback)
        self.assertFalse(marker.exists(), "reviewer ran although acceptance failed")
        self.assertEqual(self.budget_rows("SELECT worker, kind FROM usage WHERE kind='review'"), [])
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.task("af")[0], "escalated")
        self.assertFalse(marker.exists())

    def test_acceptance_runs_on_the_candidate_then_review(self):
        self.submit("ap", acceptance='test -f FLEET_STUB.txt && test "$(git rev-parse --show-toplevel)" = "$PWD"')
        self.fleet("run", "--once")
        self.assertEqual(self.task("ap")[0], "ready")
        (aid,) = self.db("SELECT id FROM attempts WHERE kind='review'")[0]
        spec = json.loads((self.home / "attempts" / aid / "review_input.json").read_text())
        self.assertEqual(spec["acceptance_result"]["code"], 0)

    def test_acceptance_timeout_rejects(self):
        self.submit("at", acceptance="sleep 30", work_limit="3")
        start = time.time()
        self.fleet("run", "--once")
        self.assertLess(time.time() - start, 25)
        status, revisions, feedback = self.task("at")
        self.assertEqual((status, revisions), ("queued", 1))
        self.assertIn("acceptance", feedback.lower())

    # ---------- requeue resets interrupted count ----------
    def interrupt(self, tid, n):
        now = time.time()
        for i in range(n):
            self.db("INSERT INTO attempts (id,task_id,kind,status,started) VALUES (?,?,?,?,?)",
                    (f"worker_{tid}_{now}_{i}", tid, "worker", "launching", now))
        self.db("UPDATE tasks SET status='running' WHERE id=?", (tid,))

    def test_requeue_resets_interrupted_count(self):
        self.submit("rq")
        self.interrupt("rq", 2)
        self.fleet("reconcile")
        self.assertEqual(self.task("rq")[0], "escalated")
        r = self.fleet("requeue", "--id", "rq")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.task("rq")[0], "queued")
        self.interrupt("rq", 1)
        self.fleet("reconcile")
        self.assertEqual(self.task("rq")[0], "queued")
        self.interrupt("rq", 1)
        self.fleet("reconcile")
        self.assertEqual(self.task("rq")[0], "escalated")

    # ---------- usage limits recorded ----------
    def test_limit_hit_recorded_in_ledger(self):
        env = {**self.env, "ORCH_WORKER_CMD": str(ROOT / "workers" / "stub_limit.sh")}
        self.submit("lim", env=env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.task("lim")[0], "queued")
        self.assertEqual(self.budget_rows("SELECT worker FROM limits"), [("single",)])


if __name__ == "__main__":
    unittest.main()
