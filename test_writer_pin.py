"""Acceptance tests for the per-task writer pin in fleet.py.

A task in a submit-batch file may carry "writer": the name of a provider in
the workers config. An unknown writer refuses the whole file, the pin is
stored in a tasks.writer column (added on open to an existing fleet.db), a
pinned task is only ever leased to its writer, the reviewer of a pinned task
is never that writer, requeue keeps the pin, and status prints writer=<name>
on the line of a pinned task. Every test drives the real fleet.py CLI in a
temporary FLEET_HOME with three fake providers, so no real model CLI can run.
Run from the repo root: python3 -m unittest -v test_writer_pin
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

ROOT = Path(__file__).resolve().parent

# The schema of a fleet.db created before the writer pin existed: the writer
# column is missing and db() must add it on open.
PRE_PIN_SCHEMA = """
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, repo TEXT, base TEXT, base_sha TEXT, task TEXT,
  paths TEXT, acceptance TEXT, work_limit INTEGER, status TEXT,
  revisions INTEGER DEFAULT 0, created REAL, last_feedback TEXT
);
CREATE TABLE attempts (
  id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
  started REAL, ended REAL, tree_id TEXT, digest TEXT, verdict TEXT,
  provider_failure INTEGER DEFAULT 0
);
CREATE TABLE patches (
  attempt_id TEXT PRIMARY KEY, task_id TEXT, base_sha TEXT,
  tree_id TEXT, digest TEXT, path TEXT
);
"""

# alpha is the drain provider, so it is the first pick for unpinned tasks;
# a pin to beta is therefore observable (a lease that ignored the pin would
# land on alpha instead).
PROVIDERS = ("alpha", "beta", "gamma")


class WriterPinTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="writer-pin-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        (self.t / "wt").mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("GIT_", "FLEET_", "ORCH_")) and key != "BASH_ENV"}
        env.update(
            FLEET_HOME=str(self.home),
            FLEET_EXCLUSIONS=str(excl),
            FLEET_MEMORY_DIR=str(self.t / "memory"),
            TMPDIR=str(self.t / "wt"),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Writer Pin Test",
            GIT_AUTHOR_EMAIL="writerpin@example.invalid",
            GIT_COMMITTER_NAME="Writer Pin Test",
            GIT_COMMITTER_EMAIL="writerpin@example.invalid",
        )
        self.env = fleet_testenv.guard(self.t, env, workers=self.make_providers())
        self.addCleanup(lambda: self.assertFalse(
            fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q", "--template="], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    # -- fake providers ---------------------------------------------------------
    def make_providers(self):
        """One worker/review adapter pair per provider; each run appends its
        kind and name to adapter-runs and the worker makes a one-line edit."""
        workers = []
        for name in PROVIDERS:
            worker = self.t / f"{name}_worker.sh"
            review = self.t / f"{name}_review.sh"
            worker.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "worker {name}" >> "{self.t}/adapter-runs"\n'
                f'echo "{name} edit" >> "$1/app.txt"\n'
                "exit 0\n")
            review.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "review {name}" >> "{self.t}/adapter-runs"\n'
                f'if [ -f "{self.t}/reject.flag" ]; then\n'
                "  echo '{\"verdict\":\"reject\",\"reason\":\"not good enough\"}'\n"
                "else\n"
                "  echo '{\"verdict\":\"pass\"}'\n"
                "fi\n")
            worker.chmod(0o755)
            review.chmod(0o755)
            workers.append({"name": name, "enabled": True, "drain": name == "alpha",
                            "weight": 1.0, "worker": str(worker), "review": str(review)})
        return workers

    # -- fleet CLI ----------------------------------------------------------------
    def fleet(self, *args, timeout=60):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args],
                              cwd=self.t, env=self.env, capture_output=True, text=True,
                              timeout=timeout)

    def batch(self, entries):
        path = self.t / "batch.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return self.fleet("submit-batch", "--repo", str(self.repo), "--base", "HEAD",
                          "--file", str(path))

    def submit_batch(self, entries):
        r = self.batch(entries)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    # -- db helpers ------------------------------------------------------------
    def query(self, sql, params=()):
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn:
            return conn.execute(sql, params).fetchall()

    def queued_ids(self):
        """Task ids in fleet.db, [] when the database or its tasks table was
        never created (a correct submit-batch may refuse the file before
        opening the db at all)."""
        db_path = self.home / "fleet.db"
        if not db_path.exists():
            return []
        with closing(sqlite3.connect(db_path)) as conn:
            try:
                return [row[0] for row in conn.execute("SELECT id FROM tasks")]
            except sqlite3.OperationalError:
                return []

    def writer_of(self, task_id):
        return self.query("SELECT writer FROM tasks WHERE id=?", (task_id,))[0][0]

    def status_of(self, task_id):
        return self.query("SELECT status FROM tasks WHERE id=?", (task_id,))[0][0]

    def attempt_providers(self, task_id, kind):
        """The providers recorded in the start.json receipt of each attempt
        of the given kind for the task, in order."""
        providers = []
        for (attempt_id,) in self.query(
                "SELECT id FROM attempts WHERE task_id=? AND kind=? ORDER BY started",
                (task_id, kind)):
            receipt = self.home / "attempts" / attempt_id / "start.json"
            providers.append(json.loads(receipt.read_text())["provider"]
                             if receipt.exists() else None)
        return providers

    # -- the spec, point by point ----------------------------------------------
    def test_batch_writer_field_is_stored_and_missing_or_empty_means_unpinned(self):
        self.submit_batch([
            {"id": "pinned", "task": "pinned edit", "writer": "beta"},
            {"id": "no-writer", "task": "plain edit"},
            {"id": "empty-writer", "task": "empty pin", "writer": ""},
        ])
        self.assertEqual(self.writer_of("pinned"), "beta")
        for task_id in ("no-writer", "empty-writer"):
            self.assertIn(self.writer_of(task_id), (None, ""), task_id)

    def test_unpinned_task_is_picked_exactly_as_today(self):
        self.submit_batch([{"id": "plain", "task": "plain edit"}])
        self.assertIn(self.writer_of("plain"), (None, ""))
        r = self.fleet("run", "--once")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.attempt_providers("plain", "worker"), ["alpha"],
                         r.stdout + r.stderr)
        self.assertEqual(self.status_of("plain"), "ready")

    def test_unknown_writer_refuses_the_whole_file(self):
        r = self.batch([
            {"id": "good", "task": "fine edit", "writer": "beta"},
            {"id": "bad", "task": "bad edit", "writer": "ghost"},
        ])
        self.assertNotEqual(r.returncode, 0, "submit-batch accepted an unknown writer")
        out = r.stdout + r.stderr
        self.assertIn("bad", out, "the error must name the task id")
        self.assertIn("ghost", out, "the error must name the writer")
        self.assertEqual(self.queued_ids(), [], "a refused file must queue nothing")

    def test_existing_db_without_writer_column_still_opens_and_gains_the_column(self):
        self.home.mkdir(parents=True)
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn, conn:
            conn.executescript(PRE_PIN_SCHEMA)
            conn.execute(
                "INSERT INTO tasks (id,repo,base,base_sha,task,paths,acceptance,"
                "work_limit,status,revisions,created,last_feedback) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("legacy", str(self.repo), "HEAD", "0" * 40, "old task", "", "", 60,
                 "queued", 0, time.time(), None))
        r = self.fleet("status", "--id", "legacy")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("legacy", r.stdout)
        columns = [row[1] for row in self.query("PRAGMA table_info(tasks)")]
        self.assertIn("writer", columns, "db() must add the writer column on open")
        self.assertIsNone(self.writer_of("legacy"))
        self.submit_batch([{"id": "pinned", "task": "pinned edit", "writer": "beta"}])
        self.assertEqual(self.writer_of("pinned"), "beta")
        self.assertIsNone(self.writer_of("legacy"))

    def test_pinned_task_is_leased_only_to_its_writer(self):
        self.submit_batch([{"id": "pin", "task": "pinned edit", "writer": "beta"}])
        r = self.fleet("run", "--once")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.attempt_providers("pin", "worker"), ["beta"],
                         r.stdout + r.stderr)
        self.assertEqual(self.status_of("pin"), "ready")

    def test_pinned_task_stays_queued_when_its_writer_is_benched(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "limit.beta.flag").write_text(
            json.dumps({"until": time.time() + 3600, "source": "cooldown"}))
        self.submit_batch([
            {"id": "pinned", "task": "pinned edit", "writer": "beta"},
            {"id": "plain", "task": "plain edit"},
        ])
        r = self.fleet("run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status_of("pinned"), "queued", r.stdout + r.stderr)
        self.assertEqual(self.attempt_providers("pinned", "worker"), [],
                         "the pinned task must not be handed to any other provider")
        self.assertEqual(self.status_of("plain"), "ready", "other tasks keep being picked")
        self.assertEqual(self.attempt_providers("plain", "worker"), ["alpha"])

    def test_pinned_task_stays_queued_when_its_writer_is_missing_from_the_pool(self):
        self.submit_batch([
            {"id": "pinned", "task": "pinned edit", "writer": "beta"},
            {"id": "plain", "task": "plain edit"},
        ])
        cfg = Path(self.env["FLEET_CONFIG"])
        workers = json.loads(cfg.read_text())["workers"]
        cfg.write_text(json.dumps({"workers": [w for w in workers if w["name"] != "beta"]}))
        r = self.fleet("run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status_of("pinned"), "queued", r.stdout + r.stderr)
        self.assertEqual(self.attempt_providers("pinned", "worker"), [])
        self.assertEqual(self.status_of("plain"), "ready")
        self.assertEqual(self.attempt_providers("plain", "worker"), ["alpha"])

    def test_reviewer_of_a_pinned_task_is_never_its_writer(self):
        # alpha is the drain provider, and a drain provider may review its own
        # work today, so only the pin can keep the reviewer off the writer
        self.submit_batch([{"id": "pin", "task": "pinned edit", "writer": "alpha"}])
        r = self.fleet("run", "--once")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.attempt_providers("pin", "worker"), ["alpha"],
                         r.stdout + r.stderr)
        reviewers = self.attempt_providers("pin", "review")
        self.assertEqual(len(reviewers), 1, r.stdout + r.stderr)
        self.assertNotEqual(reviewers[0], "alpha",
                            "the writer reviewed its own pinned task")
        self.assertIn(reviewers[0], PROVIDERS)

    def test_requeue_keeps_the_pin(self):
        self.submit_batch([{"id": "pin", "task": "pinned edit", "writer": "beta"}])
        with closing(sqlite3.connect(self.home / "fleet.db")) as conn, conn:
            conn.execute("UPDATE tasks SET status='rejected' WHERE id='pin'")
        r = self.fleet("requeue", "--id", "pin", "--status", "rejected")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status_of("pin"), "queued")
        self.assertEqual(self.writer_of("pin"), "beta", "requeue must keep the pin")
        r = self.fleet("run", "--once")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # beta is not the first provider of the pool, so this lease only lands
        # on beta if it honors the pin
        self.assertEqual(self.attempt_providers("pin", "worker"), ["beta"],
                         r.stdout + r.stderr)

    def test_rejected_revision_of_a_pinned_task_is_written_by_the_same_writer(self):
        self.submit_batch([{"id": "pin", "task": "pinned edit", "writer": "beta"}])
        (self.t / "reject.flag").write_text("1\n")
        r = self.fleet("run", "--once")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status_of("pin"), "queued", r.stdout + r.stderr)
        self.assertEqual(self.query("SELECT revisions FROM tasks WHERE id='pin'"), [(1,)])
        self.assertEqual(self.attempt_providers("pin", "worker"), ["beta"],
                         r.stdout + r.stderr)
        (self.t / "reject.flag").unlink()
        r = self.fleet("run", "--once")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.attempt_providers("pin", "worker"), ["beta", "beta"],
                         r.stdout + r.stderr)
        self.assertEqual(self.status_of("pin"), "ready")

    def test_status_shows_writer_on_pinned_tasks_only(self):
        self.submit_batch([
            {"id": "pin", "task": "pinned edit", "writer": "beta"},
            {"id": "plain", "task": "plain edit"},
        ])
        r = self.fleet("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = {line.split()[0]: line for line in r.stdout.splitlines()
                 if line and not line.startswith(" ")}
        self.assertIn("writer=beta", lines["pin"])
        self.assertNotIn("writer=", lines["plain"])


if __name__ == "__main__":
    unittest.main()
