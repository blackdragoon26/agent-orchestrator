import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import runner
from queue_store import QueueStore

SHA = "a" * 40


def _make_pool_runner(tmp, pool=2):
    work = Path(tmp) / "work"
    attempts = Path(tmp) / "attempts"
    work.mkdir(exist_ok=True)
    attempts.mkdir(exist_ok=True)
    args = SimpleNamespace(
        queue="http://127.0.0.1:8787",
        token="tok",
        providers=["vibe"],
        projects_path=str(Path(tmp) / "projects.json"),
        projects={"demo": {"path": tmp, "roles": ["work", "review"], "acceptance_prefix": None}},
        _defer_auto_load=True,
        allowed_remotes=None,
        clone_dir=str(Path(tmp) / "clones"),
        home=tmp,
        heartbeat=15,
        idle=0.02,
        pool=pool,
        adapters={"vibe": Path(tmp) / "vibe.sh"},
        reviews={"vibe": Path(tmp) / "vibe_review.sh"},
        arch="arm64",
        tags=[],
        opt_in_tags=[],
        roles=["work", "review"],
        auth_checks={},
    )
    r = runner.Runner(args)
    r.sleep = lambda _s: time.sleep(0.01)
    return r


class TestRunnerPoolMulti(unittest.TestCase):
    def test_pool_2_executes_two_leases_concurrently_and_caps_active_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            leases = [
                {"attempt_id": "worker_111111111111", "task_id": "t1", "kind": "worker"},
                {"attempt_id": "worker_222222222222", "task_id": "t2", "kind": "worker"},
            ]
            lease_lock = threading.Lock()
            def fake_lease():
                with lease_lock:
                    if leases:
                        return leases.pop(0), None
                return None, None
            r.lease = fake_lease
            r._capacity_short = lambda: None

            barrier = threading.Barrier(2, timeout=5.0)
            active = 0
            peak = 0
            done = []
            state_lock = threading.Lock()

            def fake_handle(lease):
                nonlocal active, peak
                with state_lock:
                    active += 1
                    peak = max(peak, active)
                # Both leases MUST be in-flight at the same time to pass the barrier!
                barrier.wait()
                with state_lock:
                    active -= 1
                    done.append(lease["task_id"])
                return 0

            r.handle = fake_handle
            rc = r.run(once=True)
            self.assertEqual(rc, 0)
            self.assertEqual(peak, 2)
            self.assertEqual(set(done), {"t1", "t2"})

    def test_repo_lock_serializes_concurrent_repo_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            inside = 0
            overlap = False
            guard = threading.Lock()

            def worker_fn():
                nonlocal inside, overlap
                with r._repo_lock(repo):
                    with guard:
                        inside += 1
                        if inside > 1:
                            overlap = True
                    time.sleep(0.05)
                    with guard:
                        inside -= 1

            threads = [threading.Thread(target=worker_fn) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertFalse(overlap, "concurrent _repo_lock holders overlapped")

    def test_list_runners_exposes_all_active_attempts_for_multi_slot_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(os.path.join(tmp, "queue.db"))
            store.submit("demo", SHA, "task 1", task_id="t1")
            store.submit("demo", SHA, "task 2", task_id="t2")
            l1 = store.lease_work("worker1", ["vibe"])
            l2 = store.lease_work("worker1", ["vibe"])
            self.assertIsNotNone(l1)
            self.assertIsNotNone(l2)
            runners = {entry["runner"]: entry for entry in store.list_runners()}
            w = runners["worker1"]
            self.assertIn("active_attempts", w)
            ids = {a["task_id"] for a in w["active_attempts"]}
            self.assertEqual(ids, {"t1", "t2"})
            # Backwards compatibility: attempt_id and task_id still populated
            self.assertIsNotNone(w["attempt_id"])
            self.assertIsNotNone(w["task_id"])


if __name__ == "__main__":
    unittest.main()
