import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

import queue_backup
from queue_store import QueueStore


SHA = "a" * 40


class TestQueueBackup(unittest.TestCase):
    def test_online_backup_of_live_wal_db_opens_and_reads_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "queue.db")
            dest = os.path.join(tmp, "backups")
            store = QueueStore(db_path)
            t1 = store.submit("demo", SHA, "first task", paths="a.py")
            t2 = store.submit("demo", SHA, "report task", mode="report",
                              require_machine="vivobook")

            # Hold an active read/write connection open to the live WAL DB while
            # taking the online backup.
            with closing(sqlite3.connect(db_path)) as live_conn:
                live_conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
                result = queue_backup.backup_queue(db_path, dest, keep=7, now=1700000000)

            self.assertEqual(result["tasks"], 2)
            self.assertEqual(result["kept"], 1)
            backup_path = result["path"]
            self.assertTrue(os.path.isfile(backup_path))
            self.assertEqual(os.stat(backup_path).st_mode & 0o077, 0)
            self.assertEqual(os.stat(dest).st_mode & 0o077, 0)

            # Verify the backup can really be opened both raw and via QueueStore.
            self.assertEqual(queue_backup.verify_backup(backup_path), 2)
            restored = QueueStore(backup_path)
            ids = {task["id"] for task in restored.list_tasks()}
            self.assertEqual(ids, {t1, t2})
            self.assertEqual(restored.get_task(t2)["mode"], "report")
            self.assertEqual(restored.get_task(t2)["require_machine"], "vivobook")

    def test_keeps_only_last_seven_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "queue.db")
            dest = os.path.join(tmp, "backups")
            store = QueueStore(db_path)
            store.submit("demo", SHA, "task")

            created = []
            for idx in range(10):
                res = queue_backup.backup_queue(
                    db_path, dest, keep=7, now=1700000000 + idx * 86400
                )
                created.append(res["path"])

            remaining = queue_backup.list_backups(dest)
            self.assertEqual(len(remaining), 7)
            self.assertEqual(remaining, created[-7:])
            for old in created[:3]:
                self.assertFalse(os.path.exists(old))

    def test_refuses_destination_inside_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "queue.db")
            store = QueueStore(db_path)
            store.submit("demo", SHA, "task")
            repo = os.path.join(tmp, "myrepo")
            os.makedirs(os.path.join(repo, ".git"))
            dest = os.path.join(repo, "backups")
            with self.assertRaises(ValueError):
                queue_backup.backup_queue(db_path, dest)
            self.assertFalse(os.path.exists(dest))

    def test_verify_backup_rejects_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.db")
            with open(bad, "wb") as handle:
                handle.write(b"not a sqlite database")
            with self.assertRaises((sqlite3.DatabaseError, RuntimeError)):
                queue_backup.verify_backup(bad)

    def test_cli_main_succeeds_and_prints_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "queue.db")
            dest = os.path.join(tmp, "backups")
            store = QueueStore(db_path)
            store.submit("demo", SHA, "task")
            rc = queue_backup.main(["--db", db_path, "--dest", dest, "--keep", "7"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(queue_backup.list_backups(dest)), 1)


if __name__ == "__main__":
    unittest.main()
