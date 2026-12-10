import hashlib
import os
import tempfile
import unittest

from queue_store import QueueStore

SHA = "a" * 40
TREE1 = "b" * 40
TREE2 = "c" * 40
PATCH1 = b"diff --git a/x b/x\n+one\n"
PATCH2 = b"diff --git a/x b/x\n+two\n"


def _digest(patch):
    return hashlib.sha256(patch).hexdigest()


class TestReviewerIsNeverTheWritingRunner(unittest.TestCase):
    def _store(self, tmp, **kw):
        return QueueStore(os.path.join(tmp, "queue.db"), **kw)

    def test_same_provider_review_on_but_writer_runner_cannot_review_own_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, self_review=("vibe",))
            store.submit("demo", SHA, "task", task_id="t1")
            w = store.lease_work("worker1", ["vibe"])
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            self.assertIsNone(store.lease_review("worker1", ["vibe"]))
            self.assertEqual(store.get_task("t1")["status"], "review_pending")
            rev = store.lease_review("vivobook", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], "t1")
            self.assertEqual(rev["provider"], "vibe")

    def test_writer_runner_cannot_review_even_with_a_different_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.submit("demo", SHA, "task", task_id="t1")
            w = store.lease_work("worker1", ["antigravity"])
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            self.assertIsNone(store.lease_review("worker1", ["vibe"]))
            rev = store.lease_review("oracle-main", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], "t1")

    def test_writer_runner_skips_own_task_but_still_reviews_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, self_review=("vibe",))
            store.submit("demo", SHA, "first", task_id="t1")
            store.submit("demo", SHA, "second", task_id="t2")
            w1 = store.lease_work("worker1", ["vibe"])
            store.complete_work(w1["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            w2 = store.lease_work("vivobook", ["vibe"])
            store.complete_work(w2["attempt_id"], "vivobook", 0, patch=PATCH2, tree_id=TREE2)
            rev = store.lease_review("worker1", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], w2["task_id"])
            self.assertNotEqual(rev["task_id"], w1["task_id"])

    def test_rule_follows_the_latest_patch_author_after_a_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, self_review=("vibe",))
            store.submit("demo", SHA, "task", task_id="t1")
            w = store.lease_work("worker1", ["vibe"])
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            r = store.lease_review("vivobook", ["vibe"])
            store.complete_review(r["attempt_id"], "vivobook", "reject", "needs work", TREE1, _digest(PATCH1))
            self.assertEqual(store.get_task("t1")["status"], "queued")
            w2 = store.lease_work("vivobook", ["vibe"])
            self.assertIsNotNone(w2)
            store.complete_work(w2["attempt_id"], "vivobook", 0, patch=PATCH2, tree_id=TREE2)
            self.assertIsNone(store.lease_review("vivobook", ["vibe"]))
            rev = store.lease_review("worker1", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], "t1")


if __name__ == "__main__":
    unittest.main()
