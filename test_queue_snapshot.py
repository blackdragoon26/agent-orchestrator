"""Behavioral acceptance test: queue_snapshot.py builds a read-only dashboard snapshot.
Run from the repo root: python3 -m unittest -v test_queue_snapshot
"""
import hashlib
import json
import os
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
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()

    def run_snapshot(self, *extra):
        r = subprocess.run([sys.executable, str(ROOT / "queue_snapshot.py"), "--home", str(self.home), *extra],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout, json.loads(r.stdout)

    def populate(self):
        s = QueueStore(str(self.home / "queue.db"))
        for i in range(3):
            s.submit(project="sandbox", base_sha=SHA, task=f"{SECRET} number {i}", task_id=f"t{i}",
                     acceptance=f"echo {SECRET}")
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
        [fleet] = doc["fleets"]
        self.assertEqual((fleet["name"], fleet["available"], fleet["total_tasks"]), ("shared", True, 3))
        self.assertEqual(fleet["counts"], {"running": 1, "queued": 1, "cancelled": 1})
        self.assertEqual([t["id"] for t in fleet["tasks"]], ["t2", "t1", "t0"])  # newest first
        for t in fleet["tasks"]:
            self.assertEqual(set(t), {"id", "status", "revisions", "created", "last_activity", "summary",
                                      "self_reviewed", "project", "worker_runner", "worker_provider",
                                      "reviewer_runner", "reviewer_provider"})
            self.assertIsNone(t["self_reviewed"])  # nothing reviewed yet
            self.assertEqual(t["summary"], "")
            self.assertGreaterEqual(t["last_activity"], t["created"])
        self.assertEqual(fleet["live"], [])
        runners = {r["runner"]: r for r in fleet["runners"]}
        self.assertEqual(sorted(runners), ["mac", "vivo", "vm"])
        self.assertEqual((runners["vm"]["attempt_id"], runners["vm"]["task_id"]), (a["attempt_id"], "t0"))
        self.assertTrue(runners["mac"]["paused"])
        self.assertEqual([b["provider"] for b in fleet["benches"]], ["codex"])

    def test_self_review_is_visible(self):
        s = QueueStore(str(self.home / "queue.db"), self_review=("vibe",))
        digest = hashlib.sha256(b"diff\n").hexdigest()
        for task_id, worker in (("self", "vibe"), ("cross", "codex")):
            s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id=task_id)
            w = s.lease_work("vm", [worker])
            s.complete_work(w["attempt_id"], "vm", 0, b"diff\n", "b" * 40)
            r = s.lease_review("vivo", ["vibe"])
            self.assertEqual(r["task_id"], task_id)
            s.complete_review(r["attempt_id"], "vivo", "pass", "", "b" * 40, digest)
        s.submit(project="sandbox", base_sha=SHA, task=SECRET, task_id="none")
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


if __name__ == "__main__":
    unittest.main()
