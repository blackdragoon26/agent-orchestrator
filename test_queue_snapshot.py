"""Behavioral acceptance test: queue_snapshot.py builds a read-only dashboard snapshot.
Run from the repo root: python3 -m unittest -v test_queue_snapshot
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from queue_store import QueueStore

ROOT = Path(os.getcwd())
SHA = "a" * 40
SECRET = "SECRET-TASK-TEXT-7f3a"


def digest_files(home):
    """The main db must be byte-identical. SQLite may leave an empty -wal and a -shm
    behind after a read-only open of a WAL database; that is allowed, data is not."""
    home = Path(home)
    wal = home / "queue.db-wal"
    return {"queue.db": hashlib.sha256((home / "queue.db").read_bytes()).hexdigest(),
            "wal_bytes": wal.stat().st_size if wal.exists() else 0}


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cockpit_home = self.tmp / "cockpit"
        self.cockpit_home.mkdir()

    def run_snapshot(self, *extra):
        env = dict(os.environ)
        env["FLEET_COCKPIT_HOME"] = str(self.cockpit_home)
        r = subprocess.run([sys.executable, str(ROOT / "queue_snapshot.py"), "--home", str(self.home), *extra],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout, json.loads(r.stdout)

    def populate(self):
        s = QueueStore(str(self.home / "queue.db"))
        for i in range(3):
            s.submit(project="sandbox", base_sha=SHA, task=f"{SECRET} number {i}", task_id=f"t{i}",
                     acceptance=f"echo {SECRET}", short_name=f"sandbox: job {i}",
                     ai={"worker": {"provider": "codex", "model": "gpt-5.4", "effort": "high"}})
            time.sleep(0.01)
        a = s.lease_work("vm", ["codex"])
        s.cancel("t2")
        s.pause_runner("mac")
        b = s.lease_work("vivo", ["codex"])
        s.report_limit(b["attempt_id"], "vivo", until=time.time() + 600)
        return a

    def test_shape_counts_and_no_task_text(self):
        a = self.populate()
        before = digest_files(self.home)
        raw, doc = self.run_snapshot("--name", "shared")
        self.assertEqual(digest_files(self.home), before)  # strictly read-only
        self.assertNotIn(SECRET, raw)
        self.assertEqual(doc["kind"], "agent-fleets")
        self.assertIsInstance(doc["hostname"], str)
        self.assertIsInstance(doc["generated_at"], float)
        self.assertIn("ai", doc)
        self.assertEqual(set(doc["ai"]), {"catalog", "defaults", "projects", "chat"})
        self.assertEqual(doc["ai"]["chat"]["role"], "boss")
        self.assertEqual(doc["ai"]["chat"]["active"], [])
        [fleet] = doc["fleets"]
        self.assertEqual((fleet["name"], fleet["available"], fleet["total_tasks"]), ("shared", True, 3))
        self.assertEqual(fleet["counts"], {"running": 1, "queued": 1, "cancelled": 1})
        self.assertEqual([t["id"] for t in fleet["tasks"]], ["t2", "t1", "t0"])  # newest first
        for idx, t in zip((2, 1, 0), fleet["tasks"]):
            self.assertEqual(set(t), {"id", "status", "revisions", "created", "last_activity", "summary",
                                      "self_reviewed", "project", "short_name", "worker_runner", "worker_provider",
                                      "reviewer_runner", "reviewer_provider"})
            self.assertEqual(t["short_name"], f"sandbox: job {idx}")
            self.assertIsNone(t["self_reviewed"])  # nothing reviewed yet
            self.assertEqual(t["summary"], "")
            self.assertGreaterEqual(t["last_activity"], t["created"])
        self.assertEqual(fleet["live"], [])
        runners = {r["runner"]: r for r in fleet["runners"]}
        self.assertEqual(sorted(runners), ["mac", "vivo", "vm"])
        self.assertEqual((runners["vm"]["attempt_id"], runners["vm"]["task_id"]), (a["attempt_id"], "t0"))
        self.assertEqual(runners["vm"]["active_attempts"][0]["model"], "gpt-5.4")
        self.assertTrue(runners["mac"]["paused"])
        self.assertEqual([b["provider"] for b in fleet["benches"]], ["codex"])

    def test_self_review_is_visible(self):
        s = QueueStore(str(self.home / "queue.db"), self_review=("vibe",))
        digest = hashlib.sha256(b"diff\n").hexdigest()
        for task_id, worker in (("self", "vibe"), ("cross", "codex")):
            s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id=task_id,
                     short_name=f"sandbox: {task_id}")
            w = s.lease_work("vm", [worker])
            s.complete_work(w["attempt_id"], "vm", 0, b"diff\n", "b" * 40)
            r = s.lease_review("vivo", ["vibe"])
            self.assertEqual(r["task_id"], task_id)
            s.complete_review(r["attempt_id"], "vivo", "pass", "", "b" * 40, digest)
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="none",
                 short_name="sandbox: none")
        raw, doc = self.run_snapshot()
        self.assertNotIn(SECRET, raw)
        flags = {t["id"]: t["self_reviewed"] for t in doc["fleets"][0]["tasks"]}
        self.assertEqual(flags, {"self": True, "cross": False, "none": None})

    def test_max_tasks(self):
        self.populate()
        _, doc = self.run_snapshot("--max-tasks", "1")
        fleet = doc["fleets"][0]
        self.assertEqual(([t["id"] for t in fleet["tasks"]], fleet["total_tasks"]), (["t2"], 3))
        self.assertEqual(fleet["name"], "shared")  # default name

    def test_missing_db_is_unavailable_and_not_created(self):
        _, doc = self.run_snapshot()
        fleet = doc["fleets"][0]
        self.assertEqual((fleet["available"], fleet["total_tasks"], fleet["tasks"]), (False, 0, []))
        self.assertIn("error", fleet)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_runners_carry_machine_load(self):
        s = QueueStore(str(self.home / "queue.db"))
        s.report_health("vm", {"ok": True}, mem_available_mb=512, mem_total_mb=4096,
                        load1=0.25, cpu_count=8)
        s.pause_runner("mac")  # never reported anything
        raw, doc = self.run_snapshot()
        json.loads(raw)  # still valid JSON
        runners = {r["runner"]: r for r in doc["fleets"][0]["runners"]}
        self.assertEqual(sorted(runners), ["mac", "vm"])
        self.assertEqual(
            (runners["vm"]["mem_available_mb"], runners["vm"]["mem_total_mb"],
             runners["vm"]["load1"], runners["vm"]["cpu_count"]),
            (512, 4096, 0.25, 8),
        )
        # a runner that never sent them: keys present, null values, valid JSON
        self.assertEqual(
            (runners["mac"]["mem_available_mb"], runners["mac"]["mem_total_mb"],
             runners["mac"]["load1"], runners["mac"]["cpu_count"]),
            (None, None, None, None),
        )

    def test_an_expired_lease_is_not_shown_as_running(self):
        """A runner that died leaves a task reading as running until a write
        path sweeps the expired lease. The snapshot cannot sweep (it opens
        queue.db read-only), so it reports what the sweep would have written
        (issue #34)."""
        s = QueueStore(str(self.home / "queue.db"))
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="dead",
                 short_name="sandbox: dead")
        self.assertIsNotNone(s.lease_work("vm", ["codex"]))
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="cancelling",
                 short_name="sandbox: cancelling")
        self.assertIsNotNone(s.lease_work("vm", ["codex"]))
        s.cancel("cancelling")               # running + cancel_requested
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="reviewed",
                 short_name="sandbox: reviewed")
        worked = s.lease_work("vm", ["codex"])
        s.complete_work(worked["attempt_id"], "vm", 0, b"diff\n", "b" * 40)
        self.assertIsNotNone(s.lease_review("vivo", ["vibe"]))  # task: reviewing
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="stuck",
                 short_name="sandbox: stuck")
        self.assertIsNotNone(s.lease_work("vm", ["codex"]))
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="live",
                 short_name="sandbox: live")
        self.assertIsNotNone(s.lease_work("vm", ["codex"]))

        # Let those leases run out without any write path reclaiming them.
        db = sqlite3.connect(str(self.home / "queue.db"))
        db.execute("UPDATE attempts SET lease_expires = ? WHERE task_id != 'live'",
                   (time.time() - 60,))
        db.execute("UPDATE tasks SET interruptions = 1 WHERE id = 'stuck'")
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()

        before = digest_files(self.home)
        raw, doc = self.run_snapshot()
        self.assertEqual(digest_files(self.home), before)  # still strictly read-only
        self.assertNotIn(SECRET, raw)
        fleet = doc["fleets"][0]
        self.assertEqual({t["id"]: t["status"] for t in fleet["tasks"]},
                         {"dead": "queued", "cancelling": "cancelled",
                          "reviewed": "review_pending", "stuck": "escalated",
                          "live": "running"})
        self.assertEqual(fleet["counts"],
                         {"queued": 1, "cancelled": 1, "review_pending": 1,
                          "escalated": 1, "running": 1})

    def test_the_snapshot_reports_what_expire_leases_would_write(self):
        """The snapshot must not invent its own retry limit: it applies the
        threshold ``queue_store.expire_leases`` applies, so a task with one
        interruption and a dead lease is escalated by both (issue #34)."""
        s = QueueStore(str(self.home / "queue.db"))
        for task_id in ("fresh", "once", "twice", "cancelling", "reviewed"):
            s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id=task_id,
                     short_name=f"sandbox: {task_id}")
            worked = s.lease_work("vm", ["codex"])
            self.assertIsNotNone(worked)
            if task_id == "reviewed":
                s.complete_work(worked["attempt_id"], "vm", 0, b"diff\n", "b" * 40)
                self.assertIsNotNone(s.lease_review("vivo", ["vibe"]))
        s.cancel("cancelling")               # running + cancel_requested

        # Every runner died: their leases run out with no writer to sweep them.
        db = sqlite3.connect(str(self.home / "queue.db"))
        db.execute("UPDATE attempts SET lease_expires = ?", (time.time() - 60,))
        db.execute("UPDATE tasks SET interruptions = 1 WHERE id = 'once'")
        db.execute("UPDATE tasks SET interruptions = 2 WHERE id = 'twice'")
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()

        raw, doc = self.run_snapshot()
        self.assertNotIn(SECRET, raw)
        shown = {t["id"]: t["status"] for t in doc["fleets"][0]["tasks"]}
        self.assertEqual(shown, {"fresh": "queued", "once": "escalated",
                                 "twice": "escalated", "cancelling": "cancelled",
                                 "reviewed": "review_pending"})
        # The queue's own sweep now writes the statuses the snapshot predicted.
        s.expire_leases()
        self.assertEqual(shown,
                         {task_id: s.get_task(task_id)["status"] for task_id in shown})

    def test_a_legacy_schema_without_lease_columns_keeps_the_status_it_has(self):
        import queue_snapshot
        db = sqlite3.connect(str(self.home / "queue.db"))
        db.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY NOT NULL, project TEXT NOT NULL,"
            " base_sha TEXT NOT NULL, task TEXT NOT NULL, paths TEXT NOT NULL,"
            " acceptance TEXT NOT NULL, work_limit INTEGER NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'queued', revisions INTEGER NOT NULL DEFAULT 0,"
            " priority BLOB NOT NULL, created REAL NOT NULL)"
        )
        db.execute(
            "CREATE TABLE attempts (id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL,"
            " kind TEXT NOT NULL, runner TEXT NOT NULL, provider TEXT NOT NULL,"
            " status TEXT NOT NULL, started REAL NOT NULL, ended REAL,"
            " verdict TEXT, self_review INTEGER)"
        )
        db.execute(
            "INSERT INTO tasks (id, project, base_sha, task, paths, acceptance,"
            " work_limit, status, priority, created)"
            " VALUES ('t_legacy', 'sandbox', ?, 'body', '', '', 1800, 'running', X'00', 10.0)",
            (SHA,),
        )
        db.execute(
            "INSERT INTO attempts (id, task_id, kind, runner, provider, status, started)"
            " VALUES ('a1', 't_legacy', 'worker', 'vm', 'codex', 'launching', 11.0)"
        )
        db.commit()
        db.close()
        doc = queue_snapshot.snapshot(str(self.home), cockpit_home=str(self.cockpit_home))
        [task] = doc["fleets"][0]["tasks"]
        # nothing proves the lease dead: the stored status stands
        self.assertEqual(task["status"], "running")
        self.assertEqual(doc["fleets"][0]["counts"], {"running": 1})

    def test_old_db_without_metric_columns_still_snapshots(self):
        # A queue.db from before the machine-load columns existed.
        db = sqlite3.connect(str(self.home / "queue.db"))
        db.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY NOT NULL, project TEXT NOT NULL,"
            " base_sha TEXT NOT NULL, task TEXT NOT NULL, paths TEXT NOT NULL,"
            " acceptance TEXT NOT NULL, work_limit INTEGER NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'queued', revisions INTEGER NOT NULL DEFAULT 0,"
            " priority BLOB NOT NULL, created REAL NOT NULL,"
            " last_feedback TEXT NOT NULL DEFAULT '', cancel_requested INTEGER NOT NULL DEFAULT 0,"
            " interruptions INTEGER NOT NULL DEFAULT 0, cancel_confirmed INTEGER NOT NULL DEFAULT 0,"
            " writer TEXT, require_arch TEXT, require_tags TEXT)"
        )
        db.execute("CREATE TABLE runners (runner TEXT PRIMARY KEY NOT NULL, last_seen REAL)")
        db.execute("INSERT INTO runners (runner, last_seen) VALUES ('vm', 1.0)")
        db.commit()
        db.close()
        raw, doc = self.run_snapshot()
        json.loads(raw)
        [vm] = doc["fleets"][0]["runners"]
        self.assertEqual(vm["runner"], "vm")
        self.assertEqual(
            (vm["mem_available_mb"], vm["mem_total_mb"], vm["load1"], vm["cpu_count"]),
            (None, None, None, None),
        )

    def test_ai_block_chat_turns_and_model_fallback_on_legacy_attempts(self):
        import queue_snapshot
        s = QueueStore(str(self.home / "queue.db"))
        s.submit(
            project="sandbox", base_sha=SHA, task="secret body text",
            task_id="t_ai", short_name="sandbox: fix parser",
            ai={
                "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
                "critic": {"provider": "claude", "model": "opus", "effort": "high"},
            },
        )
        w = s.lease_work("worker1", ["vibe"])
        s.complete_work(w["attempt_id"], "worker1", 0, b"diff\n", "b" * 40)
        rev = s.lease_review("vivobook", ["claude"])
        self.assertIsNotNone(rev)

        # Write fresh ai_settings.json + active_turns.json (one live, one dead PID, one finished)
        (self.cockpit_home / "ai_settings.json").write_text(json.dumps({
            "defaults": {
                "boss": {"provider": "antigravity", "model": "Gemini Neon (High)", "effort": "high"},
                "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
                "critic": {"provider": "claude", "model": "opus", "effort": "high"},
            },
            "projects": {
                "sandbox": {
                    "worker": {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"},
                },
            },
        }))
        chat_secret = "SUPER-PRIVATE-CHAT-TEXT-999"
        (self.cockpit_home / "active_turns.json").write_text(json.dumps({
            "turns": {
                "live1": {
                    "thinking": True, "finished_at": None, "pid": os.getpid(),
                    "started_at": time.time() - 5, "updated": time.time(),
                    "provider": "agy", "model": "Gemini Neon (High)",
                    "short_name": chat_secret, "activity": chat_secret,
                },
                "dead1": {
                    "thinking": True, "finished_at": None, "pid": 999999999,
                    "started_at": time.time() - 5, "updated": time.time(),
                    "provider": "vibe", "model": "mistral-large-4-0",
                },
                "done1": {
                    "thinking": False, "finished_at": time.time(), "pid": os.getpid(),
                    "started_at": time.time() - 10, "updated": time.time(),
                    "provider": "claude", "model": "opus",
                },
            }
        }))
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        for name in ("agy", "vibe"):
            p = fake_bin / name
            p.write_text("#!/bin/sh\nexit 0\n")
            os.chmod(p, 0o755)

        doc = queue_snapshot.snapshot(
            str(self.home), cockpit_home=str(self.cockpit_home),
            chat_runner="oracle-worker-1", search_path=str(fake_bin),
        )
        raw = json.dumps(doc)
        self.assertNotIn(chat_secret, raw)
        self.assertNotIn("secret body text", raw)
        self.assertEqual(doc["ai"]["chat"], {
            "role": "boss",
            "runner": "worker1",
            "providers": ["antigravity", "vibe"],
            "active": [{"provider": "antigravity", "model": "Gemini Neon (High)"}],
        })
        self.assertEqual(doc["ai"]["defaults"]["critic"]["model"], "opus")
        self.assertEqual(doc["ai"]["projects"]["sandbox"]["worker"]["model"], "mistral-large-4-0")
        runners = {r["runner"]: r for r in doc["fleets"][0]["runners"]}
        self.assertEqual(runners["vivobook"]["active_attempts"][0]["model"], "opus")
        self.assertEqual(doc["fleets"][0]["tasks"][0]["short_name"], "sandbox: fix parser")

        # Update ai_settings.json on disk and confirm next snapshot reads fresh.
        (self.cockpit_home / "ai_settings.json").write_text(json.dumps({
            "defaults": {
                "boss": {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"},
                "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
                "critic": {"provider": "claude", "model": "sonnet", "effort": "high"},
            },
            "projects": {},
        }))
        doc2 = queue_snapshot.snapshot(
            str(self.home), cockpit_home=str(self.cockpit_home),
            chat_runner="oracle-worker-1", search_path=str(fake_bin),
        )
        self.assertEqual(doc2["ai"]["defaults"]["boss"]["provider"], "vibe")
        self.assertEqual(doc2["ai"]["defaults"]["critic"]["model"], "sonnet")
        self.assertEqual(doc2["ai"]["projects"], {})

    def test_short_name_redacts_tokens_and_legacy_attempts_fall_back_to_task_ai(self):
        import queue_snapshot
        db = sqlite3.connect(str(self.home / "queue.db"))
        db.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY NOT NULL, project TEXT NOT NULL,"
            " base_sha TEXT NOT NULL, task TEXT NOT NULL, paths TEXT NOT NULL,"
            " acceptance TEXT NOT NULL, work_limit INTEGER NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'running', revisions INTEGER NOT NULL DEFAULT 0,"
            " priority BLOB NOT NULL, created REAL NOT NULL,"
            " last_feedback TEXT NOT NULL DEFAULT '', cancel_requested INTEGER NOT NULL DEFAULT 0,"
            " interruptions INTEGER NOT NULL DEFAULT 0, cancel_confirmed INTEGER NOT NULL DEFAULT 0,"
            " ai TEXT, short_name TEXT)"
        )
        db.execute(
            "CREATE TABLE attempts (id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL,"
            " kind TEXT NOT NULL, runner TEXT NOT NULL, provider TEXT NOT NULL,"
            " status TEXT NOT NULL, started REAL NOT NULL, ended REAL,"
            " lease_expires REAL NOT NULL, verdict TEXT, self_review INTEGER)"
        )
        db.execute("CREATE TABLE runners (runner TEXT PRIMARY KEY NOT NULL, last_seen REAL)")
        task_ai = json.dumps({
            "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
        })
        secret_tok = "tok_super_secret_1234567890"
        db.execute(
            "INSERT INTO tasks (id, project, base_sha, task, paths, acceptance, work_limit,"
            " status, priority, created, ai, short_name)"
            " VALUES ('t_old', 'sandbox', ?, 'body', '', '', 1800, 'running', X'00', 10.0, ?, ?)",
            (SHA, task_ai, f"fix auth Bearer {secret_tok}"),
        )
        db.execute(
            "INSERT INTO attempts (id, task_id, kind, runner, provider, status, started, lease_expires)"
            " VALUES ('worker_1', 't_old', 'worker', 'worker1', 'vibe', 'launching', 11.0, 9999.0)"
        )
        db.execute("INSERT INTO runners (runner, last_seen) VALUES ('worker1', ?)", (time.time(),))
        db.commit()
        db.close()

        doc = queue_snapshot.snapshot(str(self.home), cockpit_home=str(self.cockpit_home))
        raw = json.dumps(doc)
        self.assertNotIn(secret_tok, raw)
        self.assertIn("[REDACTED:bearer-token]", doc["fleets"][0]["tasks"][0]["short_name"])
        runners = {r["runner"]: r for r in doc["fleets"][0]["runners"]}
        self.assertEqual(
            runners["worker1"]["active_attempts"][0]["model"],
            "deepseek-v4-1-flash-1017",
        )


if __name__ == "__main__":
    unittest.main()
