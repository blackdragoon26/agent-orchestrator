import hashlib
import os
import tempfile
import unittest

import queue_snapshot
from queue_store import QueueStore

SHA = "a" * 40
TREE = "b" * 40
PATCH = b"diff --git a/x b/x\n"


class TestQueueSnapshotGraph(unittest.TestCase):
    def test_snapshot_includes_runner_arch_online_providers_and_task_writer_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [2000.0]
            store = QueueStore(os.path.join(tmp, "queue.db"), clock=lambda: now[0])
            store.report_health(
                "worker1", {"ok": True}, arch="arm64", providers=["vibe"], roles=["work", "review"]
            )
            store.report_health(
                "vivobook", {"ok": True}, arch="amd64", providers=["antigravity"], roles=["work", "review"]
            )
            store.submit(
                "agent-orchestrator", SHA, "Secret task text never leaked",
                task_id="t1", short_name="agent-orchestrator: graph check",
                ai={"worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
                    "critic": {"provider": "antigravity", "model": "Gemini Neon (High)", "effort": "high"}},
            )
            w = store.lease_work("worker1", ["vibe"], arch="arm64")
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH, tree_id=TREE)
            rev = store.lease_review("vivobook", ["antigravity"], arch="amd64")
            self.assertIsNotNone(rev)

            snap = queue_snapshot.snapshot(tmp, name="shared", cockpit_home=tmp)
            fleet = snap["fleets"][0]
            self.assertTrue(fleet["available"])

            runners = {r["runner"]: r for r in fleet["runners"]}
            self.assertEqual(runners["worker1"]["arch"], "arm64")
            self.assertEqual(runners["worker1"]["providers"], ["vibe"])
            self.assertEqual(runners["vivobook"]["arch"], "amd64")
            self.assertEqual(runners["vivobook"]["kind"], "review")
            self.assertEqual(runners["vivobook"]["provider"], "antigravity")
            self.assertEqual(runners["vivobook"]["task_id"], "t1")
            self.assertEqual(runners["vivobook"]["active_attempts"][0]["model"], "Gemini Neon (High)")

            tasks = {t["id"]: t for t in fleet["tasks"]}
            t1 = tasks["t1"]
            self.assertEqual(t1["project"], "agent-orchestrator")
            self.assertEqual(t1["short_name"], "agent-orchestrator: graph check")
            self.assertEqual(t1["worker_runner"], "worker1")
            self.assertEqual(t1["worker_provider"], "vibe")
            self.assertEqual(t1["reviewer_runner"], "vivobook")
            self.assertEqual(t1["reviewer_provider"], "antigravity")
            # Security invariant: task text never leaks into dashboard snapshot
            self.assertEqual(t1["summary"], "")
            self.assertNotIn("Secret task text", str(snap))


if __name__ == "__main__":
    unittest.main()
