"""Exercise Fleet's SQLite claims with two workers and local stub adapters."""

import importlib.util
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fleet_testenv


ROOT = Path(__file__).resolve().parent


class FleetConcurrencyTest(unittest.TestCase):
    def test_two_workers_claim_each_task_once(self):
        task_ids = [f"task-{index}" for index in range(8)]
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".fleet-test-") as temp_dir:
            sandbox = Path(temp_dir)
            repo = sandbox / "repo"
            guarded = fleet_testenv.guard(sandbox)
            with patch.dict(os.environ, {
                "FLEET_CONFIG": guarded["FLEET_CONFIG"],
                "FLEET_MEMORY_DIR": guarded["FLEET_MEMORY_DIR"],
                "PATH": guarded["PATH"],
                "FLEET_HOME": str(sandbox / "state"),
                "ORCH_WORKER_CMD": str(ROOT / "workers" / "stub_worker.sh"),
                "ORCH_REVIEW_CMD": str(ROOT / "workers" / "stub_review.sh"),
                "GIT_ALLOW_PROTOCOL": "file",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            }), patch.object(tempfile, "tempdir", temp_dir):
                subprocess.run(
                    ["git", "clone", "--quiet", "--local", "--no-hardlinks",
                     "--no-checkout", "--template=", str(ROOT), str(repo)],
                    check=True,
                )
                spec = importlib.util.spec_from_file_location("fleet", ROOT / "fleet.py")
                fleet = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(fleet)

                first_claims = threading.Barrier(2, timeout=15)
                worker = threading.local()
                claim_lock = threading.Lock()
                claimed_ids = []
                claim = fleet._claim
                connect = fleet.db

                def open_db():
                    return worker.connections.enter_context(closing(connect()))

                def drain_queue():
                    with ExitStack() as connections:
                        worker.connections = connections
                        fleet._worker_loop(once=False)

                def record_claim(conn):
                    first = not getattr(worker, "has_claimed", False)
                    if first:
                        first_claims.wait()
                    task = claim(conn)
                    if first:
                        # Give each worker a chance to claim before either drains the queue.
                        self.assertIsNotNone(task)
                        worker.has_claimed = True
                        first_claims.wait()
                    if task is not None:
                        with claim_lock:
                            claimed_ids.append(task["id"])
                    return task

                with patch.multiple(fleet, _claim=record_claim, db=open_db), ExitStack() as connections:
                    # Close each SQLite connection in the thread that opened it.
                    worker.connections = connections
                    for task_id in task_ids:
                        fleet.cmd_submit(SimpleNamespace(
                            repo=str(repo), base="HEAD", task=f"Run stub for {task_id}",
                            paths=None, acceptance=None, work_limit=10, id=task_id,
                        ))

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        workers = [pool.submit(drain_queue) for _ in range(2)]
                        for future in workers:
                            future.result()

                    self.assertCountEqual(claimed_ids, task_ids)
                    statuses = dict(fleet.db().execute("SELECT id, status FROM tasks"))
                    self.assertEqual(statuses, dict.fromkeys(task_ids, "ready"))
                self.assertFalse(fleet_testenv.real_cli_called(sandbox), "a real model CLI was invoked")


if __name__ == "__main__":
    unittest.main()
