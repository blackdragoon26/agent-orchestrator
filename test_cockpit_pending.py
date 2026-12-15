"""Unit tests for fleet_cockpit_pending.PendingStore — the prepare/confirm
store behind the cockpit's task-action handshake. Pure stdlib, no server, no
network, no sleeps: time is an injected fake clock. Run from the repo root:
python3 -m unittest -q test_cockpit_pending
"""
import os
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(os.getcwd())
sys.path.insert(0, str(ROOT))

from fleet_cockpit_pending import DEFAULT_CAP, DEFAULT_TTL, PendingStore, is_pending_id


class FakeClock:
    """Injectable clock: starts at 1000.0, advance() moves it forward."""

    def __init__(self, start=1000.0):
        self.value = float(start)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


class PendingStoreTest(unittest.TestCase):
    def test_prepare_returns_a_64_hex_id_and_the_ttl(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        pending, expires_in = store.prepare("task-1", "cancel", None)
        self.assertTrue(is_pending_id(pending))
        self.assertEqual(len(pending), 64)
        self.assertEqual(expires_in, 120)
        self.assertEqual(len(store), 1)

    def test_take_returns_the_entry_once_and_consumes_it(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        pending, _ = store.prepare("task-1", "cancel", None)
        entry = store.take(pending, "task-1")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["task_id"], "task-1")
        self.assertEqual(entry["action"], "cancel")
        self.assertIsNone(entry["note"])
        # single use: a replay gets None and nothing else changes
        self.assertIsNone(store.take(pending, "task-1"))
        self.assertEqual(len(store), 0)

    def test_take_binds_task_action_and_note(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        note = "please\n  retry with more memory"
        pending, _ = store.prepare("task-1", "note-requeue", note)
        # a different task id: None, and the right pair still works after
        self.assertIsNone(store.take(pending, "task-2"))
        self.assertIsNotNone(store.take(pending, "task-1", action="note-requeue",
                                       note=note))
        # wrong action / wrong note also miss without consuming
        pending, _ = store.prepare("task-1", "note-requeue", note)
        self.assertIsNone(store.take(pending, "task-1", action="cancel"))
        self.assertIsNone(store.take(pending, "task-1", note="swapped note"))
        self.assertIsNotNone(store.take(pending, "task-1", action="note-requeue",
                                       note=note))
        # the note is stored verbatim (whitespace is not collapsed here)
        pending, _ = store.prepare("task-1", "note-requeue", note)
        entry = store.take(pending, "task-1")
        self.assertEqual(entry["note"], note)

    def test_unknown_and_malformed_pending_ids(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        store.prepare("task-1", "cancel", None)
        self.assertIsNone(store.take("0" * 64, "task-1"))
        self.assertIsNone(store.take("not-hex", "task-1"))
        self.assertIsNone(store.take(None, "task-1"))
        self.assertIsNone(store.take("A" * 64, "task-1"))  # uppercase is not a token id
        self.assertIsNone(store.take("", "task-1"))
        self.assertEqual(len(store), 1)  # nothing was consumed

    def test_expiry_is_lazy_on_use_and_pruned_on_prepare(self):
        clock = FakeClock()
        store = PendingStore(ttl=10.0, clock=clock)
        pending, _ = store.prepare("task-1", "cancel", None)
        clock.advance(11.0)
        # lazy: still counted until something uses or prepares
        self.assertEqual(len(store), 1)
        self.assertIsNone(store.take(pending, "task-1"))  # expired on use
        self.assertEqual(len(store), 0)  # take pruned it
        # pruned on prepare as well
        pending_a, _ = store.prepare("task-a", "cancel", None)
        clock.advance(11.0)
        self.assertEqual(len(store), 1)
        store.prepare("task-b", "requeue", None)
        self.assertEqual(len(store), 1)  # task-a was pruned by the prepare
        self.assertIsNone(store.take(pending_a, "task-a"))
        # just inside the TTL it still works
        clock2 = FakeClock()
        store2 = PendingStore(ttl=10.0, clock=clock2)
        pending, _ = store2.prepare("t", "cancel", None)
        clock2.advance(9.999)
        self.assertIsNotNone(store2.take(pending, "t"))

    def test_one_live_pending_per_task_and_action(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        first, _ = store.prepare("task-1", "cancel", None)
        second, _ = store.prepare("task-1", "cancel", None)
        self.assertNotEqual(first, second)
        self.assertEqual(len(store), 1)
        # the replaced one is dead, the new one works
        self.assertIsNone(store.take(first, "task-1"))
        self.assertIsNotNone(store.take(second, "task-1"))
        # a different action for the same task is a separate entry
        store = PendingStore(ttl=120.0, clock=FakeClock())
        a, _ = store.prepare("task-1", "cancel", None)
        b, _ = store.prepare("task-1", "requeue", None)
        self.assertEqual(len(store), 2)
        self.assertIsNotNone(store.take(a, "task-1"))
        self.assertIsNotNone(store.take(b, "task-1"))

    def test_cap_evicts_the_oldest(self):
        store = PendingStore(ttl=120.0, cap=3, clock=FakeClock())
        ids = [store.prepare("task-%d" % i, "cancel", None)[0] for i in range(4)]
        self.assertEqual(len(store), 3)
        self.assertIsNone(store.take(ids[0], "task-0"))  # evicted
        for i in (1, 2, 3):
            self.assertIsNotNone(store.take(ids[i], "task-%d" % i))

    def test_abort_removes_only_a_matching_entry(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        pending, _ = store.prepare("task-1", "cancel", None)
        self.assertFalse(store.abort("0" * 64, "task-1"))
        self.assertFalse(store.abort(pending, "task-2"))  # wrong task: kept
        self.assertEqual(len(store), 1)
        self.assertTrue(store.abort(pending, "task-1"))
        self.assertEqual(len(store), 0)
        self.assertFalse(store.abort(pending, "task-1"))  # used: False

    def test_the_same_store_binds_machine_pause_resume(self):
        """Step 3 reuses this store for machine actions: the first key is the
        runner name, bound with the action exactly like (task_id, action)."""
        store = PendingStore(ttl=120.0, clock=FakeClock())
        pending, expires_in = store.prepare("vivobook", "pause", None)
        self.assertTrue(is_pending_id(pending))
        self.assertEqual(expires_in, 120)
        # bound to runner + action: another runner's confirm misses and
        # does not consume the entry
        self.assertIsNone(store.take(pending, "worker1"))
        self.assertIsNotNone(store.take(pending, "vivobook"))
        self.assertIsNone(store.take(pending, "vivobook"))  # single use
        # a pause pending cannot confirm as a resume: the pair (runner,
        # action) is one entry, and a resume is a separate prepare
        p_pause, _ = store.prepare("vivobook", "pause", None)
        p_resume, _ = store.prepare("vivobook", "resume", None)
        self.assertNotEqual(p_pause, p_resume)
        self.assertEqual(len(store), 2)  # one live pending per (runner, action)
        entry = store.take(p_resume, "vivobook", action="resume")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["action"], "resume")
        # a pause-shaped take of the resume id misses without consuming
        p_resume2, _ = store.prepare("vivobook", "resume", None)
        self.assertIsNone(store.take(p_resume2, "vivobook", action="pause"))
        self.assertIsNotNone(store.take(p_resume2, "vivobook"))
        self.assertIsNotNone(store.take(p_pause, "vivobook", action="pause"))
        # abort binds the runner too
        pending, _ = store.prepare("mac", "pause", None)
        self.assertFalse(store.abort(pending, "vivobook"))
        self.assertTrue(store.abort(pending, "mac"))

    def test_kind_keeps_task_and_machine_pendings_apart_in_one_store(self):
        """Entries are keyed by (kind, id, action): a machine pending and a
        task pending with the same id/action are different slots, and a take
        or abort of one kind can never consume the other kind's entry."""
        store = PendingStore(ttl=120.0, clock=FakeClock())
        # machine pending for runner "vivobook"
        mpending, _ = store.prepare("vivobook", "pause", None, kind="machine")
        # a task-kind take with the same id misses and does not consume
        self.assertIsNone(store.take(mpending, "vivobook", kind="task"))
        self.assertIsNone(store.take(mpending, "vivobook", kind="task",
                                     action="pause"))
        self.assertFalse(store.abort(mpending, "vivobook", kind="task"))
        self.assertEqual(len(store), 1)
        # the machine pending still works afterwards
        entry = store.take(mpending, "vivobook", kind="machine", action="pause")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["kind"], "machine")
        self.assertEqual(entry["task_id"], "vivobook")
        self.assertIsNone(store.take(mpending, "vivobook", kind="machine"))
        # mirror: task pending for task id "vivobook"
        tpending, _ = store.prepare("vivobook", "cancel", None, kind="task")
        self.assertIsNone(store.take(tpending, "vivobook", kind="machine"))
        self.assertFalse(store.abort(tpending, "vivobook", kind="machine"))
        self.assertEqual(len(store), 1)
        entry = store.take(tpending, "vivobook", kind="task")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["kind"], "task")
        # the same (id, action) under both kinds are two separate entries,
        # and a new prepare of one kind does not replace the other's
        a, _ = store.prepare("vivobook", "pause", None, kind="task")
        b, _ = store.prepare("vivobook", "pause", None, kind="machine")
        self.assertEqual(len(store), 2)
        self.assertIsNotNone(store.take(a, "vivobook", kind="task",
                                         action="pause"))
        self.assertIsNotNone(store.take(b, "vivobook", kind="machine",
                                         action="pause"))
        # an unknown kind is rejected on prepare and never matches a live
        # pending: the mismatch is checked on a still-live entry, so the
        # kind branch is really reached (a consumed pending returns None
        # before any kind comparison)
        with self.assertRaises(ValueError):
            store.prepare("x", "cancel", None, kind="widget")
        live, _ = store.prepare("task-9", "cancel", None, kind="task")
        self.assertIsNone(store.take(live, "task-9", kind="widget"))
        self.assertFalse(store.abort(live, "task-9", kind="widget"))
        self.assertEqual(len(store), 1)  # neither call consumed it
        self.assertIsNotNone(store.take(live, "task-9", kind="task"))

    def test_constructor_validation(self):
        with self.assertRaises(ValueError):
            PendingStore(ttl=0)
        with self.assertRaises(ValueError):
            PendingStore(ttl=-1.0)
        with self.assertRaises(ValueError):
            PendingStore(cap=0)
        store = PendingStore()
        self.assertEqual(store._ttl, DEFAULT_TTL)
        self.assertEqual(store._cap, DEFAULT_CAP)

    def test_threaded_prepare_and_take_never_lose_or_duplicate_an_id(self):
        store = PendingStore(ttl=120.0, clock=FakeClock())
        seen = []
        seen_lock = threading.Lock()

        def worker(index):
            for i in range(50):
                pending, _ = store.prepare("task-%d" % index, "cancel", None)
                with seen_lock:
                    seen.append(pending)
                # sometimes confirm it, sometimes abort it
                if i % 2 == 0:
                    store.take(pending, "task-%d" % index)
                else:
                    store.abort(pending, "task-%d" % index)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # every issued id is unique and well-formed
        self.assertEqual(len(seen), len(set(seen)))
        for pending in seen:
            self.assertTrue(is_pending_id(pending))
        # the store never grew past the cap
        self.assertLessEqual(len(store), DEFAULT_CAP)


if __name__ == "__main__":
    unittest.main()
