"""Behavioral acceptance test: queue_store.QueueStore, the shared queue's state.
Run from the repo root: python3 -m unittest -v test_queue_store
"""
import base64
import hashlib
import json
import multiprocessing
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import queue_store
from queue_store import QueueStore, StaleAttempt, UnknownTask

SHA = "a" * 40
TREE = "b" * 40


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _race_lease(path, barrier, out):
    store = QueueStore(path)
    barrier.wait()
    got = store.lease_work("r%d" % os.getpid(), ["codex"])
    out.put(got["task_id"] if got else None)


def _drain(path, barrier, out):
    store = QueueStore(path)
    barrier.wait()
    while True:
        got = store.lease_work("r%d" % os.getpid(), ["codex"])
        if not got:
            break
        out.put(got["task_id"])
        store.complete_work(got["attempt_id"], "r%d" % os.getpid(), 0, b"diff\n", TREE)
    out.put("DONE")


class QueueStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "queue.db")
        self.clock = Clock()
        self.s = QueueStore(self.path, clock=self.clock)

    def submit(self, **kw):
        args = dict(project="sandbox", base_sha=SHA, task="do it")
        args.update(kw)
        return self.s.submit(**args)

    # ---- submit ----
    def test_submit_validates_and_is_idempotent(self):
        for bad in ("", ".", "..", "a/b", "../x", "/abs", "a b", "x\0y"):
            with self.assertRaises(ValueError, msg=bad):
                self.submit(project=bad)
        for bad in ("abc", "A" * 40, "a" * 39, "g" * 40):
            with self.assertRaises(ValueError, msg=bad):
                self.submit(base_sha=bad)
        with self.assertRaises(ValueError):
            self.submit(task="")
        with self.assertRaises(ValueError):
            self.submit(work_limit=0)
        with self.assertRaises(ValueError):
            self.submit(task_id="../x")
        tid = self.submit()
        self.assertRegex(tid, r"^t_[0-9a-f]{12}$")
        self.assertEqual(self.submit(task_id="one", task="first"), "one")
        self.assertEqual(self.submit(task_id="one", task="changed"), "one")
        t = self.s.get_task("one")
        self.assertEqual(t["task"], "first")
        self.assertEqual(t["status"], "queued")
        with self.assertRaises(UnknownTask):
            self.s.get_task("nope")

    # ---- leasing ----
    def test_lease_order_and_fields(self):
        self.submit(task_id="old")
        self.clock.t += 1
        self.submit(task_id="new")
        self.clock.t += 1
        self.submit(task_id="urgent", priority=5)
        order = []
        for _ in range(3):
            got = self.s.lease_work("vivobook", ["codex"])
            order.append(got["task_id"])
        self.assertEqual(order, ["urgent", "old", "new"])
        self.assertIsNone(self.s.lease_work("vivobook", ["codex"]))
        t = self.s.get_task("old")
        self.assertEqual(t["status"], "running")
        att = t["attempts"][0]
        self.assertEqual(att["runner"], "vivobook")
        self.assertEqual(att["provider"], "codex")
        self.assertEqual(att["status"], "launching")
        self.assertRegex(att["id"], r"^worker_[0-9a-f]{12}$")

    def test_lease_returns_task_fields(self):
        self.submit(task_id="x", paths="a.py", acceptance="true", work_limit=60)
        got = self.s.lease_work("vm", ["codex"], lease_seconds=30)
        for key, value in (("task_id", "x"), ("kind", "worker"), ("provider", "codex"),
                           ("project", "sandbox"), ("base_sha", SHA), ("task", "do it"),
                           ("paths", "a.py"), ("acceptance", "true"), ("work_limit", 60)):
            self.assertEqual(got[key], value, key)
        self.assertEqual(got["lease_expires"], self.clock.t + 30)

    def test_race_exactly_one_winner(self):
        self.submit(task_id="only")
        ctx = multiprocessing.get_context("fork")
        barrier, out = ctx.Barrier(8), ctx.Queue()
        procs = [ctx.Process(target=_race_lease, args=(self.path, barrier, out)) for _ in range(8)]
        for p in procs:
            p.start()
        results = [out.get(timeout=60) for _ in procs]
        for p in procs:
            p.join(60)
        self.assertEqual(sorted(r for r in results if r), ["only"])

    def test_race_each_task_leased_once(self):
        for i in range(12):
            self.submit(task_id="t%02d" % i)
        ctx = multiprocessing.get_context("fork")
        barrier, out = ctx.Barrier(6), ctx.Queue()
        procs = [ctx.Process(target=_drain, args=(self.path, barrier, out)) for _ in range(6)]
        for p in procs:
            p.start()
        seen, done = [], 0
        while done < 6:
            item = out.get(timeout=120)
            if item == "DONE":
                done += 1
            else:
                seen.append(item)
        for p in procs:
            p.join(60)
        self.assertEqual(sorted(seen), ["t%02d" % i for i in range(12)])

    # ---- leases, expiry, stale results ----
    def test_expiry_requeues_then_escalates(self):
        self.submit(task_id="x")
        a1 = self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.clock.t += 11
        self.assertEqual(self.s.expire_leases(), ["x"])
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["attempts"][0]["status"], "ambiguous")
        a2 = self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.assertEqual(a2["task_id"], "x")
        self.assertNotEqual(a2["attempt_id"], a1["attempt_id"])
        self.clock.t += 11
        self.assertIsNone(self.s.lease_work("vm", ["codex"]))  # lease_work expires first
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertIn("ambiguous", t["last_feedback"])

    def test_stale_and_foreign_results_rejected(self):
        self.submit(task_id="x")
        a = self.s.lease_work("vm", ["codex"], lease_seconds=10)
        with self.assertRaises(StaleAttempt):
            self.s.complete_work(a["attempt_id"], "vivobook", 0, b"diff\n", TREE)
        with self.assertRaises(StaleAttempt):
            self.s.heartbeat(a["attempt_id"], "vivobook")
        with self.assertRaises(StaleAttempt):
            self.s.complete_work("worker_000000000000", "vm", 0, b"diff\n", TREE)
        self.clock.t += 11
        with self.assertRaises(StaleAttempt):  # a lapsed lease is never renewed
            self.s.heartbeat(a["attempt_id"], "vm")
        with self.assertRaises(StaleAttempt):  # nor taken over by another runner
            self.s.complete_work(a["attempt_id"], "vivobook", 0, b"diff\n", TREE)
        self.s.expire_leases()
        with self.assertRaises(StaleAttempt):
            self.s.heartbeat(a["attempt_id"], "vm")
        self.assertEqual(self.s.get_task("x")["status"], "queued")
        self.assertIsNone(self.s.get_patch("x"))
        # The holder's own late result is a different matter: issue #25 keeps
        # it while nobody started the task again (LateResultTest below).

    def test_heartbeat_extends_lease(self):
        self.submit(task_id="x")
        a = self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.clock.t += 8
        self.assertEqual(self.s.heartbeat(a["attempt_id"], "vm", lease_seconds=10), {"cancel": False})
        self.clock.t += 7
        self.assertEqual(self.s.expire_leases(), [])
        self.assertEqual(self.s.get_task("x")["status"], "running")

    # ---- results ----
    def test_complete_with_patch(self):
        self.submit(task_id="x")
        a = self.s.lease_work("vm", ["codex"])
        with self.assertRaises(ValueError):
            self.s.complete_work(a["attempt_id"], "vm", 0, b"diff\n", "not-a-tree")
        self.assertEqual(self.s.get_task("x")["status"], "running")
        status = self.s.complete_work(a["attempt_id"], "vm", 0, b"diff --git a b\n", TREE)
        self.assertEqual(status, "review_pending")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "review_pending")
        att = t["attempts"][0]
        self.assertEqual(att["status"], "done")
        self.assertEqual(att["exit_code"], 0)
        self.assertEqual(att["tree_id"], TREE)
        self.assertEqual(att["digest"], hashlib.sha256(b"diff --git a b\n").hexdigest())
        self.assertEqual(self.s.get_patch("x"), b"diff --git a b\n")
        with self.assertRaises(StaleAttempt):  # a result is accepted once
            self.s.complete_work(a["attempt_id"], "vm", 0, b"other\n", TREE)
        self.assertIsNone(self.s.lease_work("vm", ["codex"]))  # review is not leased as work

    def test_empty_patch_rejected_and_refusal_escalates(self):
        self.submit(task_id="empty")
        a = self.s.lease_work("vm", ["codex"])
        self.assertEqual(self.s.complete_work(a["attempt_id"], "vm", 0, b"  \n"), "rejected")
        self.submit(task_id="bad")
        a = self.s.lease_work("vm", ["codex"])
        st = self.s.complete_work(a["attempt_id"], "vm", 0, b"diff\n", TREE,
                                  refused="patch touches excluded path /etc/passwd")
        self.assertEqual(st, "escalated")
        t = self.s.get_task("bad")
        self.assertIn("excluded path", t["last_feedback"])
        self.assertIsNone(self.s.get_patch("bad"))

    # ---- benches are global per provider ----
    def test_limit_benches_provider_for_every_runner(self):
        self.submit(task_id="x")
        a = self.s.lease_work("vivobook", ["codex", "vibe"])
        self.s.report_limit(a["attempt_id"], "vivobook", until=self.clock.t + 100)
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["attempts"][0]["status"], "limited")
        self.assertTrue(self.s.benched("codex"))
        self.assertIsNone(self.s.lease_work("vm", ["codex"]))
        b = self.s.lease_work("vm", ["codex", "vibe"])
        self.assertEqual(b["provider"], "vibe")
        self.s.report_limit(b["attempt_id"], "vm", until=self.clock.t + 50)
        self.clock.t += 101
        self.assertFalse(self.s.benched("codex"))
        c = self.s.lease_work("vm", ["codex", "vibe"])
        self.assertEqual(c["provider"], "codex")
        self.assertEqual(self.s.get_task("x")["status"], "running")  # limits never escalate

    def test_active_benches_lists_only_the_benches_still_in_force(self):
        self.assertEqual(self.s.active_benches(), {})
        self.submit(task_id="x")
        a = self.s.lease_work("vivobook", ["codex"])
        self.assertEqual(a["provider"], "codex")
        codex_until = self.clock.t + 100
        self.s.report_limit(a["attempt_id"], "vivobook", until=codex_until)
        b = self.s.lease_work("worker1", ["claude"])
        self.assertEqual(b["provider"], "claude")
        claude_until = self.clock.t + 3600
        self.s.report_limit(b["attempt_id"], "worker1", until=claude_until)
        self.assertEqual(self.s.active_benches(),
                         {"claude": claude_until, "codex": codex_until})
        # the earliest reset passes: that bench is over, the other still runs
        self.clock.t = codex_until + 1
        self.assertEqual(self.s.active_benches(), {"claude": claude_until})
        # and once every reset time has passed, nothing is benched
        self.clock.t = claude_until + 1
        self.assertEqual(self.s.active_benches(), {})
        self.assertFalse(self.s.benched("claude"))

    # ---- placement failures ----
    def test_placement_failure_skips_runner_and_is_not_counted(self):
        self.submit(task_id="x")
        for _ in range(3):
            a = self.s.lease_work("vivobook", ["codex"])
            if a is None:
                break
            self.s.report_placement_failure(a["attempt_id"], "vivobook", "base commit missing")
        self.assertIsNone(self.s.lease_work("vivobook", ["codex"]))
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual([x["status"] for x in t["attempts"]], ["placement_failed"])
        other = self.s.lease_work("vm", ["codex"])
        self.assertEqual(other["task_id"], "x")

    # ---- typed actions ----
    def test_pause_and_resume_runner_persist(self):
        self.submit(task_id="x")
        self.s.pause_runner("vivobook")
        again = QueueStore(self.path, clock=self.clock)
        self.assertIsNone(again.lease_work("vivobook", ["codex"]))
        again.resume_runner("vivobook")
        self.assertEqual(self.s.lease_work("vivobook", ["codex"])["task_id"], "x")

    def test_cancel(self):
        self.submit(task_id="q")
        self.s.cancel("q")
        self.assertEqual(self.s.get_task("q")["status"], "cancelled")
        self.assertIsNone(self.s.lease_work("vm", ["codex"]))
        self.submit(task_id="r")
        a = self.s.lease_work("vm", ["codex"])
        self.s.cancel("r")
        self.assertEqual(self.s.get_task("r")["status"], "running")
        self.assertEqual(self.s.heartbeat(a["attempt_id"], "vm"), {"cancel": True})
        self.assertEqual(self.s.complete_work(a["attempt_id"], "vm", 137, b"diff\n", TREE), "cancelled")
        self.assertEqual(self.s.get_task("r")["status"], "cancelled")
        self.submit(task_id="e")
        a = self.s.lease_work("vm", ["codex"], lease_seconds=5)
        self.s.cancel("e")
        self.clock.t += 6
        self.s.expire_leases()
        self.assertEqual(self.s.get_task("e")["status"], "cancelled")
        with self.assertRaises(UnknownTask):
            self.s.cancel("nope")

    def test_requeue_and_priority(self):
        self.submit(task_id="x")
        for _ in range(2):
            self.s.lease_work("vm", ["codex"], lease_seconds=1)
            self.clock.t += 2
            self.s.expire_leases()
        self.assertEqual(self.s.get_task("x")["status"], "escalated")
        self.s.requeue("x")
        self.assertEqual(self.s.get_task("x")["status"], "queued")
        a = self.s.lease_work("vm", ["codex"], lease_seconds=1)
        self.assertEqual(a["task_id"], "x")
        with self.assertRaises(ValueError):
            self.s.requeue("x")  # running
        self.clock.t += 2
        self.s.expire_leases()  # first interruption since the requeue
        self.assertEqual(self.s.get_task("x")["status"], "queued")
        self.s.set_priority("x", 9)
        self.assertEqual(self.s.get_task("x")["priority"], 9)
        with self.assertRaises(ValueError):
            self.s.set_priority("x", "high")
        with self.assertRaises(UnknownTask):
            self.s.requeue("nope")

    def test_update_queued_ai_rejects_role_with_no_provider(self):
        old_ai = {"worker": {"provider": "vibe", "model": "mistral-large-4-0"}}
        self.submit(task_id="q", ai=old_ai)
        with self.assertRaises(ValueError) as raised:
            self.s.update_queued_ai("sandbox", {"worker": {}})
        self.assertIn("provider", str(raised.exception))
        self.assertEqual(self.s.get_task("q")["ai"], old_ai)

    def test_no_import_of_fleet(self):
        src = Path(queue_store.__file__).read_text()
        self.assertNotRegex(src, r"(?m)^\s*(import|from)\s+fleet\b")


PATCH = b"diff --git a/x b/x\n"
DIGEST = hashlib.sha256(PATCH).hexdigest()


class ReviewStoreTest(unittest.TestCase):
    """Task 4: review leases, the cross-model rule, verdicts bound to the artifact, export."""

    def make(self, self_review=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.path = str(Path(tmp.name) / "queue.db")
        return QueueStore(self.path, clock=self.clock, self_review=self_review)

    def candidate(self, s, task_id="x", worker="codex", runner="vm"):
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id=task_id, acceptance="true")
        a = s.lease_work(runner, [worker])
        self.assertEqual(a["task_id"], task_id)
        self.assertEqual(s.complete_work(a["attempt_id"], runner, 0, PATCH, TREE), "review_pending")
        return a

    def test_cross_model_rule(self):
        s = self.make()
        self.candidate(s)
        self.assertIsNone(s.lease_review("vivo", ["codex"]))  # same provider, no self-review
        self.assertIsNone(s.lease_work("vm", ["codex"]))     # review_pending is never work
        r = s.lease_review("vivo", ["codex", "vibe"])
        self.assertEqual((r["kind"], r["provider"], r["task_id"]), ("review", "vibe", "x"))
        self.assertRegex(r["attempt_id"], r"^review_[0-9a-f]{12}$")
        self.assertEqual((r["patch"], r["digest"], r["tree_id"]), (PATCH, DIGEST, TREE))
        self.assertEqual((r["worker_provider"], r["base_sha"], r["acceptance"]), ("codex", SHA, "true"))
        self.assertEqual(s.get_task("x")["status"], "reviewing")
        self.assertIsNone(s.lease_review("other", ["vibe"]))  # already leased

    def test_self_review_only_when_configured(self):
        s = self.make(self_review=("vibe",))
        self.candidate(s, worker="vibe")
        self.assertEqual(s.lease_review("vivo", ["vibe"])["provider"], "vibe")
        s2 = self.make()
        self.candidate(s2, worker="vibe")
        self.assertIsNone(s2.lease_review("vivo", ["vibe"]))

    def test_skips_candidates_this_runner_may_not_review(self):
        s = self.make()
        self.candidate(s, task_id="a", worker="vibe")
        self.clock.t += 1
        self.candidate(s, task_id="b", worker="codex")
        self.assertEqual(s.lease_review("vivo", ["vibe"])["task_id"], "b")

    def test_lease_review_fails_closed_when_patch_writer_is_unknown(self):
        # A patch whose attempt_id has no matching attempt row leaves the
        # LEFT JOIN's worker_runner NULL. The self-review rule cannot be
        # checked against an unknown writer, so no runner gets the lease.
        s = self.make()
        self.candidate(s, task_id="ghost", worker="codex", runner="vm")
        # a second, newer patch for the same task pointing at a missing attempt
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute(
                "INSERT INTO patches (attempt_id, task_id, base_sha, tree_id, digest, patch) "
                "VALUES ('worker_ffffffffffff', 'ghost', ?, ?, ?, ?)",
                (SHA, "c" * 40, hashlib.sha256(PATCH).hexdigest(), PATCH),
            )
            conn.commit()
        # the runner named in the task's attempt history gets no review lease
        self.assertIsNone(s.lease_review("vm", ["codex", "vibe"]))
        # nor does anyone else: an unknown writer cannot be excluded
        self.assertIsNone(s.lease_review("vivo", ["codex", "vibe"]))
        # a normal task, whose patch's attempt row exists, still leases
        s2 = self.make()
        self.candidate(s2, task_id="normal", worker="codex", runner="mac")
        r = s2.lease_review("vivo", ["vibe"])
        self.assertEqual(r["task_id"], "normal")

    def test_pass_makes_ready_and_export_binds_verdict(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        with self.assertRaises(ValueError):
            s.export("x")  # not ready yet
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "pass", "looks right", TREE, DIGEST), "ready")
        e = s.export("x")
        self.assertEqual((e["task_id"], e["project"], e["base_sha"]), ("x", "sandbox", SHA))
        self.assertEqual((e["patch"], e["digest"], e["tree_id"]), (PATCH, DIGEST, TREE))
        self.assertEqual(e["verdict"], {"verdict": "pass", "reason": "looks right"})
        self.assertEqual((e["worker_provider"], e["reviewer_provider"]), ("codex", "vibe"))
        att = s.get_task("x")["attempts"][-1]
        self.assertEqual((att["kind"], att["status"], att["verdict"]),
                         ("review", "done", {"verdict": "pass", "reason": "looks right"}))
        with self.assertRaises(UnknownTask):
            s.export("nope")

    def test_verdict_must_name_the_reviewed_artifact(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        with self.assertRaises(ValueError):
            s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE, "0" * 64)
        with self.assertRaises(ValueError):
            s.complete_review(r["attempt_id"], "vivo", "pass", "", "c" * 40, DIGEST)
        with self.assertRaises(ValueError):
            s.complete_review(r["attempt_id"], "vivo", "maybe", "", TREE, DIGEST)
        self.assertEqual(s.get_task("x")["status"], "reviewing")

    def test_a_patch_nobody_rejected_is_not_carried(self):
        s = self.make()
        self.candidate(s)
        s.cancel("x")
        s.requeue("x")
        w = s.lease_work("vm", ["codex"])
        self.assertEqual(w["revisions"], 0)
        self.assertNotIn("patch", w)

    def ready(self, s, task_id="x"):
        """A task whose reviewed patch was accepted: status ``ready``."""
        self.candidate(s, task_id=task_id)
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual(
            s.complete_review(r["attempt_id"], "vivo", "pass", "looks right", TREE, DIGEST),
            "ready",
        )

    def test_mark_applied_closes_a_ready_task_and_is_idempotent(self):
        s = self.make()
        self.ready(s)
        s.mark_applied("x")
        task = s.get_task("x")
        self.assertEqual(task["status"], "applied")
        self.assertEqual((task["cancel_requested"], task["cancel_confirmed"]), (False, True))
        # nothing works on an applied task
        self.assertIsNone(s.lease_work("vm", ["codex"]))
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        # ... and a second, later notify (the cockpit, then queue_apply) is a no-op
        s.mark_applied("x")
        self.assertEqual(s.get_task("x")["status"], "applied")
        # an applied task is final: neither requeue nor rereview accepts it
        with self.assertRaises(ValueError):
            s.requeue("x")
        with self.assertRaises(ValueError):
            s.rereview("x")
        self.assertEqual(s.get_task("x")["status"], "applied")
        with self.assertRaises(UnknownTask):
            s.mark_applied("nope")

    def test_cancel_refuses_an_applied_task(self):
        # An applied task is final: cancel must refuse it exactly as requeue
        # does. Otherwise cancel -> cancelled -> requeue would run the applied
        # work a second time (#29).
        s = self.make()
        self.ready(s)
        s.mark_applied("x")
        with self.assertRaises(ValueError) as caught:
            s.cancel("x")
        self.assertIn("applied", str(caught.exception))
        task = s.get_task("x")
        self.assertEqual((task["status"], task["cancel_requested"], task["cancel_confirmed"]),
                         ("applied", False, True))
        # and the applied task is still not requeueable afterwards
        with self.assertRaises(ValueError):
            s.requeue("x")
        self.assertEqual(s.get_task("x")["status"], "applied")

    def test_mark_applied_clears_a_pending_cancel_request(self):
        s = self.make()
        self.ready(s)
        # a ready task with a leftover cancel request still closes cleanly
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE tasks SET cancel_requested = 1 WHERE id = 'x'")
            conn.commit()
        s.mark_applied("x")
        task = s.get_task("x")
        self.assertEqual((task["status"], task["cancel_requested"], task["cancel_confirmed"]),
                         ("applied", False, True))

    def test_mark_applied_refuses_every_other_status(self):
        # queued
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="q")
        with self.assertRaises(ValueError) as caught:
            s.mark_applied("q")
        self.assertEqual(str(caught.exception), "cannot mark a queued task as applied")

        # running
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="run")
        self.assertEqual(s.lease_work("vm", ["codex"])["task_id"], "run")
        with self.assertRaises(ValueError) as caught:
            s.mark_applied("run")
        self.assertIn("running", str(caught.exception))

        # cancelled
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="c")
        s.cancel("c")
        with self.assertRaises(ValueError) as caught:
            s.mark_applied("c")
        self.assertIn("cancelled", str(caught.exception))

        # escalated
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="e")
        for _ in range(2):
            s.lease_work("vm", ["codex"], lease_seconds=1)
            self.clock.t += 2
            s.expire_leases()
        self.assertEqual(s.get_task("e")["status"], "escalated")
        with self.assertRaises(ValueError) as caught:
            s.mark_applied("e")
        self.assertIn("escalated", str(caught.exception))

        # review_pending: the review has not passed yet
        s = self.make()
        self.candidate(s, task_id="pend")
        with self.assertRaises(ValueError):
            s.mark_applied("pend")

    def rejected_once(self, s):
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "reject", "off by one", TREE, DIGEST)

    def test_an_explicit_requeue_after_a_reject_starts_clean(self):
        s = self.make()
        self.rejected_once(s)
        w = s.lease_work("vm", ["codex"])
        self.assertEqual(w["patch"], PATCH)
        # the redo's own patch is never reviewed: cancelled, then requeued
        s.complete_work(w["attempt_id"], "vm", 0, b"diff --git a/y b/y\n", "d" * 40)
        s.cancel("x")
        s.requeue("x")
        w = s.lease_work("vm", ["codex"])
        self.assertNotIn("patch", w)
        self.assertNotIn("digest", w)
        self.assertEqual(w["revisions"], 1)  # the reject still counts
        with closing(sqlite3.connect(self.path)) as db:  # and nothing is deleted
            self.assertEqual(db.execute("SELECT COUNT(*) FROM patches").fetchone()[0], 2)

    def test_an_interrupted_redo_still_gets_the_rejected_patch(self):
        s = self.make()
        self.rejected_once(s)
        w = s.lease_work("vm", ["codex"])
        s.report_limit(w["attempt_id"], "vm", self.clock.t + 60)  # back to queued
        self.assertEqual(s.lease_work("vm", ["vibe"])["patch"], PATCH)

    def test_reject_revision_then_escalate(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "reject", "off by one", TREE, DIGEST), "queued")
        t = s.get_task("x")
        self.assertEqual((t["revisions"], t["last_feedback"]), (1, "off by one"))
        w = s.lease_work("vm", ["codex"])
        self.assertEqual((w["revisions"], w["last_feedback"]), (1, "off by one"))
        # the redo is handed the patch that was rejected, not a blank start
        self.assertEqual((w["patch"], w["digest"]), (r["patch"], r["digest"]))
        patch2 = b"diff --git a/y b/y\n"
        s.complete_work(w["attempt_id"], "vm", 0, patch2, "d" * 40)
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual((r["patch"], r["tree_id"]), (patch2, "d" * 40))
        st = s.complete_review(r["attempt_id"], "vivo", "reject", "still wrong",
                               "d" * 40, hashlib.sha256(patch2).hexdigest())
        self.assertEqual(st, "escalated")
        self.assertEqual(s.get_task("x")["last_feedback"], "still wrong")

    def test_escalate_and_retry_verdicts(self):
        s = self.make()
        self.candidate(s, task_id="e")
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "escalate", "tree mismatch", TREE, DIGEST),
                         "escalated")
        self.candidate(s, task_id="r")
        for n in range(3):
            r = s.lease_review("vivo", ["vibe"])
            st = s.complete_review(r["attempt_id"], "vivo", "retry", "unparseable", TREE, DIGEST)
            self.assertEqual(st, "review_pending" if n < 2 else "escalated")
        self.assertEqual(s.get_task("r")["revisions"], 0)

    def test_kind_mismatch_is_stale(self):
        s = self.make()
        w = self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        with self.assertRaises(StaleAttempt):
            s.complete_work(r["attempt_id"], "vivo", 0, PATCH, TREE)
        s.submit(project="sandbox", base_sha=SHA, task="t", task_id="y")
        w2 = s.lease_work("vm", ["codex"])
        with self.assertRaises(StaleAttempt):
            s.complete_review(w2["attempt_id"], "vm", "pass", "", TREE, DIGEST)

    def test_review_expiry_keeps_candidate(self):
        s = self.make()
        self.candidate(s)
        s.lease_review("vivo", ["vibe"], lease_seconds=5)
        self.clock.t += 6
        self.assertEqual(s.expire_leases(), ["x"])
        t = s.get_task("x")
        self.assertEqual(t["status"], "review_pending")
        self.assertEqual(t["attempts"][-1]["status"], "ambiguous")
        s.lease_review("vivo", ["vibe"], lease_seconds=5)
        self.clock.t += 6
        s.expire_leases()
        self.assertEqual(s.get_task("x")["status"], "escalated")

    def test_review_limit_and_placement(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe", "gemini"])
        s.report_limit(r["attempt_id"], "vivo", until=self.clock.t + 100)
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertTrue(s.benched("vibe"))
        r = s.lease_review("vivo", ["vibe", "gemini"])
        self.assertEqual(r["provider"], "gemini")
        s.report_placement_failure(r["attempt_id"], "vivo", "base commit missing")
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertIsNone(s.lease_review("vivo", ["gemini"]))
        self.assertEqual(s.lease_review("mac", ["gemini"])["task_id"], "x")

    def test_cancel_while_reviewing(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        s.cancel("x")
        self.assertEqual(s.get_task("x")["status"], "reviewing")
        self.assertEqual(s.heartbeat(r["attempt_id"], "vivo"), {"cancel": True})
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE, DIGEST), "cancelled")
        with self.assertRaises(ValueError):
            s.export("x")


class RereviewStoreTest(unittest.TestCase):
    """Review-only requeue: a stored patch is reviewed again, the worker is
    never asked to write the change a second time."""

    def make(self, self_review=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.path = str(Path(tmp.name) / "queue.db")
        return QueueStore(self.path, clock=self.clock, self_review=self_review)

    def candidate(self, s, task_id="x"):
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id=task_id,
                 acceptance="true")
        a = s.lease_work("vm", ["codex"])
        self.assertEqual(a["task_id"], task_id)
        self.assertEqual(s.complete_work(a["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        return a

    def escalated(self, s, task_id="x"):
        """A task whose stored patch exists and whose reviews went unusable
        three times: escalated with no worker work left to do."""
        self.candidate(s, task_id)
        for _ in range(3):
            r = s.lease_review("vivo", ["vibe"])
            s.complete_review(r["attempt_id"], "vivo", "retry", "unparseable",
                              TREE, DIGEST)
        self.assertEqual(s.get_task(task_id)["status"], "escalated")
        return task_id

    def test_rereview_from_escalated_reviews_the_existing_patch(self):
        s = self.make()
        self.escalated(s)
        before = s.get_task("x")
        s.rereview("x")
        task = s.get_task("x")
        self.assertEqual(task["status"], "review_pending")
        self.assertEqual(task["review_retries"], 0)
        self.assertEqual(task["last_feedback"], "")
        # the patch is untouched and every prior attempt stays for audit
        self.assertEqual(s.get_patch("x"), PATCH)
        self.assertEqual(len(task["attempts"]), len(before["attempts"]))
        # the next lease is a REVIEW of that patch, never a worker rewrite
        self.assertIsNone(s.lease_work("vm", ["codex"]))
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual((r["kind"], r["patch"], r["tree_id"]), ("review", PATCH, TREE))
        self.assertEqual(r["revisions"], 0)
        self.assertEqual(s.get_task("x")["status"], "reviewing")
        # and the re-review can pass the same artifact
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE,
                                           DIGEST), "ready")
        self.assertEqual(s.export("x")["patch"], PATCH)

    def test_rereview_from_rejected_and_ready(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "reject", "nope",
                                           TREE, DIGEST), "queued")
        # the revision produced nothing, so the task is rejected while the
        # first patch is still stored: re-reviewing it is exactly the point
        w = s.lease_work("vm", ["codex"])
        self.assertEqual(s.complete_work(w["attempt_id"], "vm", 0, b"", ""), "rejected")
        self.assertEqual(s.get_patch("x"), PATCH)
        s.rereview("x")
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE,
                                           DIGEST), "ready")
        s.rereview("x")
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertEqual(s.get_patch("x"), PATCH)

    def test_rereview_rejects_invalid_states_and_missing_patch(self):
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="queued one", task_id="q")
        with self.assertRaises(ValueError):        # queued: a worker still owes the patch
            s.rereview("q")
        # rejected without any stored patch (the worker produced nothing)
        w = s.lease_work("vm", ["codex"])
        self.assertEqual(s.complete_work(w["attempt_id"], "vm", 0, b"", ""), "rejected")
        with self.assertRaises(ValueError):
            s.rereview("q")
        # running / reviewing / cancelled are refused too
        self.candidate(s, "x")
        r = s.lease_review("vivo", ["vibe"])
        with self.assertRaises(ValueError):
            s.rereview("x")                        # reviewing
        s.cancel("x")
        s.complete_review(r["attempt_id"], "vivo", "escalate", "stop", TREE, DIGEST)
        self.assertEqual(s.get_task("x")["status"], "cancelled")
        with self.assertRaises(ValueError):
            s.rereview("x")                        # cancelled
        with self.assertRaises(UnknownTask):
            s.rereview("nope")

    def test_review_retries_counts_consecutive_retries_and_resets(self):
        s = self.make()
        self.candidate(s)
        for n in range(3):
            r = s.lease_review("vivo", ["vibe"])
            st = s.complete_review(r["attempt_id"], "vivo", "retry", "unparseable",
                                   TREE, DIGEST)
            self.assertEqual(st, "review_pending" if n < 2 else "escalated")
            self.assertEqual(s.get_task("x")["review_retries"], n + 1)
        self.assertEqual(s.get_task("x")["last_feedback"], "review unusable 3x (vibe)")
        # a pass resets the counter
        s.rereview("x")
        self.assertEqual(s.get_task("x")["review_retries"], 0)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "retry", "unparseable", TREE, DIGEST)
        self.assertEqual(s.get_task("x")["review_retries"], 1)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE, DIGEST)
        self.assertEqual(s.get_task("x")["review_retries"], 0)

    def test_requeue_resets_the_review_retry_count(self):
        s = self.make()
        self.escalated(s)
        self.assertEqual(s.get_task("x")["review_retries"], 3)
        s.requeue("x")
        task = s.get_task("x")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["review_retries"], 0)
        # the fresh worker run gets its own three reviews
        w = s.lease_work("vm", ["codex"])
        self.assertEqual(s.complete_work(w["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        for n in range(3):
            r = s.lease_review("vivo", ["vibe"])
            st = s.complete_review(r["attempt_id"], "vivo", "retry", "unparseable",
                                   TREE, DIGEST)
            self.assertEqual(st, "review_pending" if n < 2 else "escalated")
            self.assertEqual(s.get_task("x")["review_retries"], n + 1)

    def test_a_new_worker_patch_resets_the_retry_count(self):
        s = self.make()
        self.candidate(s)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "retry", "unparseable", TREE, DIGEST)
        self.assertEqual(s.get_task("x")["review_retries"], 1)
        r = s.lease_review("vivo", ["vibe"])
        self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "reject", "redo it",
                                           TREE, DIGEST), "queued")
        self.assertEqual(s.get_task("x")["review_retries"], 0)
        w = s.lease_work("vm", ["codex"])
        patch2 = b"diff --git a/y b/y\n"
        s.complete_work(w["attempt_id"], "vm", 0, patch2, "d" * 40)
        self.assertEqual(s.get_task("x")["review_retries"], 0)
        self.assertEqual(s.get_patch("x"), patch2)


class ReviewArchPinTest(unittest.TestCase):
    """The writer's require_arch / require_tags pin where a task may be WRITTEN,
    never who may review it: a review lease is granted across arches and the
    mismatch is recorded on the attempt and in the lease instead."""

    def make(self, self_review=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.path = str(Path(tmp.name) / "queue.db")
        return QueueStore(self.path, clock=self.clock, self_review=self_review)

    def pinned_candidate(self, s, task_id="x", pin="amd64", tags=None,
                         worker="codex", writer_runner="vm", writer_arch="amd64"):
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id=task_id,
                 acceptance="true", require_arch=pin, require_tags=tags)
        a = s.lease_work(writer_runner, [worker], arch=writer_arch,
                         tags=(tags or None))
        self.assertEqual(a["task_id"], task_id)
        self.assertEqual(s.complete_work(a["attempt_id"], writer_runner, 0, PATCH, TREE),
                         "review_pending")
        return a

    def test_review_leases_a_task_pinned_to_a_different_arch(self):
        s = self.make()
        self.pinned_candidate(s, pin="amd64", writer_arch="amd64")
        # the work lease is still arch-bound: only a matching arch may write it
        self.assertIsNone(s.lease_work("other", ["codex"], arch="arm64"))
        r = s.lease_review("vivo", ["vibe"], arch="arm64")
        self.assertIsNotNone(r)  # the regression: this used to be None
        self.assertEqual(r["task_id"], "x")
        self.assertEqual((r["arch_mismatch"], r["require_arch"]), (True, "amd64"))
        att = s.get_task("x")["attempts"][-1]
        self.assertEqual((att["kind"], att["arch_mismatch"], att["require_arch"]),
                         ("review", True, "amd64"))

    def test_reviewer_without_arch_also_reviews_a_pinned_task(self):
        s = self.make()
        self.pinned_candidate(s, pin="amd64")
        r = s.lease_review("vivo", ["vibe"])  # no arch reported at all
        self.assertIsNotNone(r)
        self.assertEqual((r["arch_mismatch"], r["require_arch"]), (True, "amd64"))

    def test_matching_arch_records_no_mismatch(self):
        s = self.make()
        self.pinned_candidate(s, pin="amd64")
        r = s.lease_review("vivo", ["vibe"], arch="amd64")
        self.assertIsNotNone(r)
        self.assertEqual((r["arch_mismatch"], r["require_arch"]), (False, None))
        att = s.get_task("x")["attempts"][-1]
        self.assertEqual((att["arch_mismatch"], att["require_arch"]), (False, None))
        # worker attempts never carry the review-only columns
        watt = s.get_task("x")["attempts"][0]
        self.assertEqual((watt["kind"], watt["arch_mismatch"], watt["require_arch"]),
                         ("worker", None, None))

    def test_require_tags_pin_does_not_block_a_review(self):
        s = self.make()
        self.pinned_candidate(s, pin="amd64", tags=["venv"])
        # a reviewer without the "venv" tag could never have written this task,
        # but can review it
        r = s.lease_review("vivo", ["vibe"], arch="arm64", tags=[])
        self.assertIsNotNone(r)
        self.assertEqual(r["arch_mismatch"], True)

    def test_existing_rules_still_hold_for_a_pinned_task(self):
        s = self.make()
        self.pinned_candidate(s, pin="amd64", writer_runner="vm", worker="codex")
        # never the runner that wrote the latest patch
        self.assertIsNone(s.lease_review("vm", ["vibe"], arch="arm64"))
        # provider equals the worker's provider and self-review is off
        self.assertIsNone(s.lease_review("sameprov", ["codex"], arch="arm64"))
        # paused runner
        s.pause_runner("paused")
        self.assertIsNone(s.lease_review("paused", ["vibe"], arch="arm64"))
        # runner roles without review
        self.assertIsNone(s.lease_review("norole", ["vibe"], arch="arm64", roles=["work"]))
        # project roles that exclude review
        self.assertIsNone(s.lease_review("noproject", ["vibe"], arch="arm64",
                                          projects={"sandbox": ["work"]}))
        # unhealthy runner
        self.assertIsNone(s.lease_review("sick", ["vibe"], arch="arm64",
                                         health={"ok": False}))
        # benched provider: the next provider in the list is used instead
        r = s.lease_review("mac", ["vibe", "gemini"], arch="arm64")
        self.assertEqual(r["provider"], "vibe")
        s.report_limit(r["attempt_id"], "mac", until=self.clock.t + 100)
        r = s.lease_review("mac", ["vibe", "gemini"], arch="arm64")
        self.assertEqual(r["provider"], "gemini")
        # and with self-review on, the same provider may review (on another arch)
        s2 = self.make(self_review=("codex",))
        self.pinned_candidate(s2, task_id="y", pin="amd64", worker="codex")
        r2 = s2.lease_review("vivo", ["codex"], arch="arm64")
        self.assertIsNotNone(r2)
        self.assertEqual((r2["self_review"], r2["arch_mismatch"], r2["require_arch"]),
                         (True, True, "amd64"))


class SelfReviewRecordTest(unittest.TestCase):
    """Task 4a2: every verdict records whether it was a self-review."""

    def flow(self, worker, reviewer, self_review=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "queue.db")
        s = QueueStore(path, clock=Clock(), self_review=self_review)
        s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        w = s.lease_work("vm", [worker])
        s.complete_work(w["attempt_id"], "vm", 0, PATCH, TREE)
        r = s.lease_review("vivo", [reviewer])
        s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE, DIGEST)
        return s, r, path

    def test_self_review_recorded(self):
        s, r, path = self.flow("vibe", "vibe", self_review=("vibe",))
        self.assertIs(r["self_review"], True)
        atts = s.get_task("x")["attempts"]
        self.assertEqual([a["self_review"] for a in atts], [None, True])
        self.assertIs(s.export("x")["self_review"], True)
        with closing(sqlite3.connect(path)) as db:  # the snapshot reads this column directly
            self.assertEqual(db.execute("SELECT self_review FROM attempts WHERE kind='review'").fetchall(), [(1,)])

    def test_cross_model_recorded(self):
        s, r, path = self.flow("codex", "vibe")
        self.assertIs(r["self_review"], False)
        self.assertEqual([a["self_review"] for a in s.get_task("x")["attempts"]], [None, False])
        self.assertIs(s.export("x")["self_review"], False)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT self_review FROM attempts WHERE kind='review'").fetchall(), [(0,)])


class ExportBindingTest(unittest.TestCase):
    """Task 4a2: export never hands out a patch the passing verdict was not about."""

    def test_export_refuses_when_reviewed_patch_is_gone(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "queue.db")
        s = QueueStore(path, clock=Clock())
        s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        w = s.lease_work("vm", ["codex"])
        s.complete_work(w["attempt_id"], "vm", 0, PATCH, TREE)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "reject", "no", TREE, DIGEST)
        patch2 = b"diff --git a/second b/second\n"
        w = s.lease_work("vm", ["codex"])
        s.complete_work(w["attempt_id"], "vm", 0, patch2, "d" * 40)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "pass", "", "d" * 40, hashlib.sha256(patch2).hexdigest())
        self.assertEqual(s.export("x")["patch"], patch2)
        with closing(sqlite3.connect(path)) as db, db:  # the reviewed artifact disappears
            db.execute("UPDATE patches SET digest = ? WHERE tree_id = ?", ("0" * 64, "d" * 40))
        with self.assertRaises(ValueError):
            s.export("x")  # must not fall back to the rejected first patch


class LegacySelfReviewTest(unittest.TestCase):
    """Task 5a: a review row with no recorded self_review flag never reads as cross-model."""

    def test_null_flag_exports_none(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "queue.db")
        s = QueueStore(path, clock=Clock())
        s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        w = s.lease_work("vm", ["codex"])
        s.complete_work(w["attempt_id"], "vm", 0, PATCH, TREE)
        r = s.lease_review("vivo", ["vibe"])
        s.complete_review(r["attempt_id"], "vivo", "pass", "", TREE, DIGEST)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE attempts SET self_review = NULL")
        self.assertIsNone(s.export("x")["self_review"])
        self.assertIsNone(s.get_task("x")["attempts"][1]["self_review"])


class CancelConfirmRunnersTest(unittest.TestCase):
    """Task 5a: cancellation is confirmed only by the runner; runners are visible."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=self.clock)

    def test_confirmed_cancel(self):
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        a = self.s.lease_work("vm", ["codex"])
        self.s.cancel("x")
        self.assertEqual(self.s.complete_work(a["attempt_id"], "vm", 137, b"", cancel_confirmed=True), "cancelled")
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["cancel_confirmed"], t["attempts"][0]["status"]),
                         ("cancelled", True, "cancelled"))

    def test_unconfirmed_cancel(self):
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        a = self.s.lease_work("vm", ["codex"])
        self.s.cancel("x")
        self.s.complete_work(a["attempt_id"], "vm", 137, b"")
        self.assertEqual(self.s.get_task("x")["cancel_confirmed"], False)
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="y")
        self.s.lease_work("vm", ["codex"], lease_seconds=5)
        self.s.cancel("y")
        self.clock.t += 6
        self.s.expire_leases()
        t = self.s.get_task("y")
        self.assertEqual((t["status"], t["cancel_confirmed"]), ("cancelled", False))
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="z")
        self.s.cancel("z")  # nothing was running: nothing to confirm
        self.assertEqual(self.s.get_task("z")["cancel_confirmed"], True)

    def test_list_runners(self):
        self.assertEqual(self.s.list_runners(), [])
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        a = self.s.lease_work("vm", ["codex"])
        self.clock.t += 5
        self.assertIsNone(self.s.lease_work("vivo", ["codex"]))
        self.clock.t += 5
        self.s.heartbeat(a["attempt_id"], "vm")
        self.s.pause_runner("mac")
        runners = {r["runner"]: r for r in self.s.list_runners()}
        self.assertEqual(sorted(runners), ["mac", "vivo", "vm"])
        self.assertEqual((runners["vm"]["last_seen"], runners["vm"]["attempt_id"], runners["vm"]["task_id"],
                          runners["vm"]["paused"]), (self.clock.t, a["attempt_id"], "x", False))
        self.assertEqual((runners["vivo"]["last_seen"], runners["vivo"]["attempt_id"]), (self.clock.t - 5, None))
        self.assertEqual((runners["mac"]["last_seen"], runners["mac"]["paused"]), (None, True))


class StaleConfirmationTest(unittest.TestCase):
    """Task 5a3: cancel_confirmed is never carried over from an earlier cancellation."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=self.clock)
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        self.s.cancel("x")  # idle cancel: confirmed
        self.assertIs(self.s.get_task("x")["cancel_confirmed"], True)
        self.s.requeue("x")

    def test_requeue_clears_confirmation(self):
        self.assertIs(self.s.get_task("x")["cancel_confirmed"], False)

    def test_expiry_after_requeue_is_unconfirmed(self):
        self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.s.cancel("x")
        self.clock.t += 100
        self.s.expire_leases()
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["cancel_confirmed"]), ("cancelled", False))

    def test_limit_and_placement_after_requeue_are_unconfirmed(self):
        for report in (lambda a: self.s.report_limit(a, "vm", self.clock.t + 50),
                       lambda a: self.s.report_placement_failure(a, "vm", "gone")):
            a = self.s.lease_work("vm", ["codex"])
            self.s.cancel("x")
            report(a["attempt_id"])
            t = self.s.get_task("x")
            self.assertEqual((t["status"], t["cancel_confirmed"]), ("cancelled", False))
            self.s.resume_runner("vm")
            self.s.requeue("x")
            self.clock.t += 100  # past any bench

    def test_stale_heartbeat_still_marks_runner_seen(self):
        a = self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.clock.t += 100
        self.s.expire_leases()
        self.clock.t += 5
        with self.assertRaises(StaleAttempt):
            self.s.heartbeat(a["attempt_id"], "vm")
        seen = {r["runner"]: r["last_seen"] for r in self.s.list_runners()}
        self.assertEqual(seen["vm"], self.clock.t)


class BusyRunnerLivenessTest(unittest.TestCase):
    """A runner busy at full capacity heartbeats but has nothing to poll for.

    Liveness used to move only on a poll, so after the 90 s online window a
    busy runner aged out and its pinned task read "waiting for <runner>
    (unhealthy)" (#33). An attempt heartbeat now keeps the runner fresh -- and
    never launders an explicit ``ok=False`` report into a clean bill of health.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "queue.db")
        self.clock = Clock()
        self.s = QueueStore(self.path, clock=self.clock)

    def busy(self):
        """One leased task -- the attempt the busy runner heartbeats -- and a
        second task pinned to that same runner, so its waiting reason shows
        what the queue thinks of the runner's health."""
        self.s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="busy")
        a = self.s.lease_work("vm", ["codex"], lease_seconds=120, arch="amd64",
                              health={"ok": True})
        self.assertEqual(a["task_id"], "busy")
        self.s.submit(project="sandbox", base_sha=SHA, task="wait", task_id="pinned",
                      require_machine="vm")
        self.assertEqual(self.s.get_task("pinned")["waiting_reason"], "")
        return a

    def beat(self, a, seconds, step=30):
        """Heartbeat the attempt for `seconds` of clock time, never polling."""
        for _ in range(int(seconds // step)):
            self.clock.t += step
            self.assertEqual(self.s.heartbeat(a["attempt_id"], "vm", lease_seconds=120),
                             {"cancel": False})

    def test_heartbeats_keep_a_busy_runner_healthy(self):
        a = self.busy()
        self.beat(a, 2 * queue_store._ONLINE_WINDOW + 30)   # no lease_work at all
        self.assertEqual(self.s.get_task("pinned")["waiting_reason"], "")
        [runner] = self.s.list_runners()
        self.assertEqual((runner["runner"], runner["last_seen"], runner["health"]),
                         ("vm", self.clock.t, {"ok": True}))

    def test_heartbeats_never_launder_an_unhealthy_report(self):
        a = self.busy()
        self.s.report_health("vm", {"ok": False})           # the runner says it is sick
        self.assertEqual(self.s.get_task("pinned")["waiting_reason"],
                         "waiting for vm (unhealthy)")
        self.beat(a, 2 * queue_store._ONLINE_WINDOW + 30)
        # alive, but still unhealthy: a heartbeat is not a health report
        [runner] = self.s.list_runners()
        self.assertEqual((runner["last_seen"], runner["health"]), (self.clock.t, {"ok": False}))
        self.assertEqual(self.s.get_task("pinned")["waiting_reason"],
                         "waiting for vm (unhealthy)")


class RunnerHealthMetricsTest(unittest.TestCase):
    """Machine load in report_health/list_runners and the additive migration."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "queue.db")
        self.clock = Clock()
        self.s = QueueStore(self.path, clock=self.clock)

    def test_report_health_stores_machine_load(self):
        self.s.report_health("vm", {"ok": True}, arch="amd64",
                             mem_available_mb=1024, mem_total_mb=8192,
                             load1=1.5, cpu_count=8)
        [r] = self.s.list_runners()
        self.assertEqual(r["runner"], "vm")
        self.assertEqual((r["mem_available_mb"], r["mem_total_mb"], r["load1"], r["cpu_count"]),
                         (1024, 8192, 1.5, 8))

    def test_report_health_without_machine_load_omits_the_keys(self):
        self.s.report_health("vm", {"ok": True})
        [r] = self.s.list_runners()
        for key in ("mem_available_mb", "mem_total_mb", "load1", "cpu_count"):
            self.assertIsNone(r.get(key))  # omitted or null
            self.assertNotIn(key, r)

    def test_report_health_accepts_null_machine_load(self):
        self.s.report_health("vm", {"ok": True}, mem_available_mb=None, load1=None)
        [r] = self.s.list_runners()
        self.assertIsNone(r.get("mem_available_mb"))
        self.assertIsNone(r.get("load1"))

    def test_machine_load_survives_a_later_lease(self):
        self.s.report_health("vm", {"ok": True}, mem_available_mb=10, mem_total_mb=20,
                             load1=0.5, cpu_count=4)
        self.s.submit(project="sandbox", base_sha=SHA, task="t", task_id="x")
        self.s.lease_work("vm", ["codex"])
        [r] = self.s.list_runners()
        self.assertEqual((r["mem_available_mb"], r["mem_total_mb"], r["load1"], r["cpu_count"]),
                         (10, 20, 0.5, 4))

    def test_report_health_rejects_wrong_types(self):
        for kwargs in ({"mem_available_mb": "lots"}, {"mem_available_mb": 1.5},
                       {"mem_total_mb": True}, {"load1": "high"}, {"cpu_count": 2.5},
                       {"cpu_count": "8"}):
            with self.subTest(**kwargs):
                with self.assertRaises(ValueError):
                    self.s.report_health("vm", {"ok": True}, **kwargs)

    def test_old_database_gains_columns_without_losing_rows(self):
        # A queue.db from before the machine-load columns existed.
        old_path = str(Path(self.path).parent / "old-queue.db")
        with closing(sqlite3.connect(old_path)) as db:
            db.execute(
                "CREATE TABLE runners ("
                "runner TEXT PRIMARY KEY NOT NULL, last_seen REAL, projects TEXT,"
                " arch TEXT, tags TEXT, opt_in_tags TEXT, providers TEXT, roles TEXT,"
                " health TEXT, health_ts REAL)"
            )
            db.execute("INSERT INTO runners (runner, last_seen, arch, health) "
                       "VALUES ('vm', 123.0, 'amd64', ?)", (json.dumps({"ok": True}),))
            db.commit()
        s = QueueStore(old_path, clock=self.clock)  # migration runs here
        with closing(sqlite3.connect(old_path)) as db:
            cols = {row[1] for row in db.execute("PRAGMA table_info(runners)")}
        self.assertTrue({"mem_available_mb", "mem_total_mb", "load1", "cpu_count"} <= cols)
        [r] = s.list_runners()  # the pre-existing row survived
        self.assertEqual((r["runner"], r["last_seen"], r["arch"], r["health"]),
                         ("vm", 123.0, "amd64", {"ok": True}))
        for key in ("mem_available_mb", "mem_total_mb", "load1", "cpu_count"):
            self.assertIsNone(r.get(key))  # never sent: omitted or null
        s.report_health("vm", {"ok": True}, load1=2.25, cpu_count=4,
                        mem_available_mb=100, mem_total_mb=200)
        [r] = s.list_runners()
        self.assertEqual((r["mem_available_mb"], r["mem_total_mb"], r["load1"], r["cpu_count"]),
                         (100, 200, 2.25, 4))
        self.assertEqual(r["last_seen"], self.clock.t)


class TasksTableMigrationTest(unittest.TestCase):
    """A queue.db written before the newer task columns existed gains them on
    open, keeps its rows, and is usable straight away: review_retries is the
    newest column (NOT NULL DEFAULT 0), so an old escalated row must not fail
    the ALTER or a following requeue."""

    def test_pre_column_tasks_table_gains_review_retries(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "queue.db")
        tasks_ddl = [part for part in queue_store._SCHEMA.split(";")
                     if "CREATE TABLE IF NOT EXISTS tasks" in part][0]
        body = tasks_ddl[tasks_ddl.index("(") + 1:tasks_ddl.rindex(")")]
        columns = [line.strip().rstrip(",") for line in body.splitlines() if line.strip()]
        old_columns = ("review_retries", "writer", "require_arch", "require_tags",
                       "cancel_confirmed")
        kept = [column for column in columns
                if not column.startswith(old_columns)]
        self.assertEqual(len(kept), len(columns) - len(old_columns))
        old_ddl = ("CREATE TABLE IF NOT EXISTS tasks (\n    "
                   + ",\n    ".join(kept) + "\n)")
        self.assertNotIn("review_retries", old_ddl)
        with closing(sqlite3.connect(path)) as db:
            db.execute(old_ddl)
            db.execute(
                "INSERT INTO tasks (id, project, base_sha, task, paths, acceptance,"
                " work_limit, status, priority, created)"
                " VALUES ('x', 'sandbox', ?, 'do it', 'a.py', 'true', 1800,"
                " 'escalated', ?, 1.0)",
                (SHA, queue_store._encode_priority(0)))
            db.commit()
        clock = Clock()
        s = QueueStore(path, clock=clock)          # the migration runs here
        with closing(sqlite3.connect(path)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
        self.assertTrue({"review_retries", "writer", "require_arch",
                         "require_tags", "cancel_confirmed"} <= columns)
        task = s.get_task("x")                     # the row survived
        self.assertEqual((task["id"], task["status"], task["task"]),
                         ("x", "escalated", "do it"))
        self.assertEqual(task["review_retries"], 0)
        self.assertIsNone(task["writer"])
        # the migrated column is live: requeue resets it and the task re-queues
        s.set_priority("x", 0)
        s.requeue("x")
        task = s.get_task("x")
        self.assertEqual((task["status"], task["review_retries"]), ("queued", 0))
        a = s.lease_work("vm", ["codex"])
        self.assertEqual(a["task_id"], "x")


class ExpiredRedoTest(unittest.TestCase):
    """A run that dies goes back to a worker, also when an older patch exists."""

    TREE = "b" * 40
    OLD = b"diff --git a/x b/x\n1\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = 1_000_000.0
        self.s = QueueStore(os.path.join(tmp.name, "q.db"), clock=lambda: self.now)
        self.s.submit(project="p", base_sha="a" * 40, task="t", task_id="x")
        work = self.s.lease_work("vm", ["codex"])
        self.s.complete_work(work["attempt_id"], "vm", 0, self.OLD, self.TREE)

    def review(self, verdict):
        lease = self.s.lease_review("vivo", ["vibe"])
        self.s.complete_review(lease["attempt_id"], "vivo", verdict, "broken", self.TREE,
                               hashlib.sha256(self.OLD).hexdigest())

    def expire(self):
        self.now += 121
        self.assertEqual(self.s.expire_leases(), ["x"])
        return self.s.get_task("x")["status"]

    def test_an_expired_redo_runs_again_with_the_rejected_patch(self):
        self.review("reject")
        self.s.lease_work("vm", ["codex"])
        self.assertEqual(self.expire(), "queued")
        again = self.s.lease_work("vm", ["codex"])
        self.assertEqual((again["patch"], again["last_feedback"]), (self.OLD, "broken"))

    def test_an_expired_requeued_run_never_revives_the_old_patch(self):
        self.review("escalate")
        self.s.requeue("x")
        self.s.lease_work("vm", ["codex"])
        self.assertEqual(self.expire(), "queued")

    def test_an_expired_review_is_still_reviewed_again(self):
        self.s.lease_review("vivo", ["vibe"])
        self.assertEqual(self.expire(), "review_pending")


if __name__ == "__main__":
    unittest.main()


class ShortTaskNameTest(unittest.TestCase):
    """The short human-readable task name: stored, capped and echoed back.

    The boss sets it when it queues the work (``fleet-submit --title``) and
    every screen names the task by it, so both task payloads have to carry it
    -- including the ones a database created before the column existed
    answers.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "queue.db")
        self.store = QueueStore(self.path, clock=Clock())

    def submit(self, **kw):
        args = dict(project="sandbox", base_sha=SHA, task="do it")
        args.update(kw)
        return self.store.submit(**args)

    def test_it_round_trips_into_both_payloads(self):
        tid = self.submit(short_name="panel-wrap")
        self.assertEqual(self.store.get_task(tid)["short_name"], "panel-wrap")
        listed = [task for task in self.store.list_tasks() if task["id"] == tid]
        self.assertEqual(listed[0]["short_name"], "panel-wrap")

    def test_a_task_without_one_carries_an_empty_field(self):
        # Omitting short_name now auto-derives a readable "<project>: <summary>" name.
        derived = self.store.get_task(self.submit())["short_name"]
        self.assertTrue(derived.startswith("sandbox:"), derived)

    def test_it_is_one_sanitized_capped_line(self):
        tid = self.submit(short_name="  panel \n wrap\t fix  ")
        self.assertEqual(self.store.get_task(tid)["short_name"],
                         "panel wrap fix")
        capped = self.store.get_task(self.submit(short_name="x" * 500))
        self.assertEqual(len(capped["short_name"]), queue_store.SHORT_NAME_CHARS)
        # whitespace falls back to a derived human name
        blank = self.store.get_task(self.submit(short_name="   \n  "))
        self.assertTrue(blank["short_name"].startswith("sandbox:"), blank["short_name"])

    def test_a_non_string_name_is_refused(self):
        for bad in (1, True, ["x"], {"a": 1}, 1.5):
            with self.assertRaises(ValueError, msg=bad):
                self.submit(short_name=bad)

    def test_a_pre_column_database_gains_the_column_and_keeps_working(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "old.db")
        tasks_ddl = [part for part in queue_store._SCHEMA.split(";")
                     if "CREATE TABLE IF NOT EXISTS tasks" in part][0]
        body = tasks_ddl[tasks_ddl.index("(") + 1:tasks_ddl.rindex(")")]
        columns = [line.strip().rstrip(",") for line in body.splitlines()
                   if line.strip()]
        kept = [column for column in columns
                if not column.startswith("short_name")]
        self.assertEqual(len(kept), len(columns) - 1)
        old_ddl = ("CREATE TABLE IF NOT EXISTS tasks (\n    "
                   + ",\n    ".join(kept) + "\n)")
        self.assertNotIn("short_name", old_ddl)
        with closing(sqlite3.connect(path)) as db:
            db.execute(old_ddl)
            db.execute(
                "INSERT INTO tasks (id, project, base_sha, task, paths, acceptance,"
                " work_limit, status, priority, created)"
                " VALUES ('x', 'sandbox', ?, 'do it', 'a.py', 'true', 1800,"
                " 'queued', ?, 1.0)",
                (SHA, queue_store._encode_priority(0)))
            db.commit()
        store = QueueStore(path, clock=Clock())      # the ALTER runs here
        with closing(sqlite3.connect(path)) as db:
            added = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
        self.assertIn("short_name", added)
        self.assertEqual(store.get_task("x")["short_name"], "")
        tid = store.submit("sandbox", SHA, "do it", short_name="panel-wrap")
        self.assertEqual(store.get_task(tid)["short_name"], "panel-wrap")
        # an old row still leases, and the new one really carries its name
        self.assertEqual(store.lease_work("vm", ["codex"])["task_id"], "x")
        self.assertEqual(store.get_task(tid)["status"], "queued")


class AiRoutingTest(unittest.TestCase):
    """Task 4c: a task's worker/critic role decides where it runs, and a
    provider that cannot serve it is replaced by Mistral with a plain note."""

    def make(self, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.path = str(Path(tmp.name) / "queue.db")
        return QueueStore(self.path, clock=self.clock, **kw)

    def submit(self, s, **kw):
        args = dict(project="sandbox", base_sha=SHA, task="do it",
                    acceptance="true")
        args.update(kw)
        return s.submit(**args)

    def bench(self, s, provider):
        """Bench one provider the way a real out-of-quota run does: a task is
        leased on it, then its attempt reports the limit."""
        s.submit(project="sandbox", base_sha=SHA, task="victim",
                 task_id="victim", acceptance="true")
        lease = s.lease_work("victim-runner", [provider])
        self.assertEqual(lease["provider"], provider)
        s.report_limit(lease["attempt_id"], "victim-runner",
                       self.clock.t + 3600)
        # the victim task itself is done with: it must not be leased again
        s.cancel("victim")

    def ai(self, worker=None, critic=None):
        roles = {}
        if worker:
            roles["worker"] = {"provider": worker, "model": worker + "-model",
                               "effort": "high"}
        if critic:
            roles["critic"] = {"provider": critic, "model": critic + "-model",
                               "effort": "medium"}
        return roles

    def test_the_worker_pin_decides_the_provider_and_reaches_the_lease(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="vibe", critic="claude"))
        lease = s.lease_work("vm", ["codex", "vibe"])
        self.assertEqual(lease["provider"], "vibe")
        self.assertEqual(lease["ai"]["worker"],
                         {"provider": "vibe", "model": "vibe-model",
                          "effort": "high"})
        self.assertEqual(lease["ai"]["critic"]["provider"], "claude")
        self.assertEqual(lease["fallback_note"], "")
        task = s.get_task("x")
        self.assertEqual(task["ai"]["worker"]["model"], "vibe-model")
        self.assertEqual(task["fallback_note"], "")

    def test_another_online_runner_that_has_the_pin_keeps_the_task(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="antigravity"))
        # a runner that does not advertise it reports itself, then leaves it
        self.assertIsNone(s.lease_work("vm", ["codex"]))
        # a runner that does (and is online) may take it
        lease = s.lease_work("gpu", ["antigravity"])
        self.assertEqual(lease["provider"], "antigravity")

    def test_a_benched_provider_does_not_quietly_fall_back_to_mistral(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="antigravity", critic="claude"))
        self.bench(s, "antigravity")
        self.assertIsNone(s.lease_work("vm", ["vibe", "antigravity"]))
        self.assertEqual(s.get_task("x")["status"], "queued")
        self.assertEqual(s.get_task("x")["fallback_note"], "")

    def test_without_the_pinned_provider_the_task_waits(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="antigravity"))
        self.bench(s, "antigravity")
        self.assertIsNone(s.lease_work("vm", ["codex"]))
        self.assertEqual(s.get_task("x")["status"], "queued")

    def test_a_placement_failed_runner_does_not_cause_silent_fallback(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="antigravity"))
        gpu = s.lease_work("gpu", ["antigravity"])
        self.assertEqual(gpu["provider"], "antigravity")
        s.report_placement_failure(gpu["attempt_id"], "gpu", "base commit missing")
        # Another runner with only vibe never quietly steals an antigravity task.
        self.assertIsNone(s.lease_work("vm", ["vibe"]))
        # Another runner that DOES have antigravity takes it cleanly.
        lease = s.lease_work("worker1", ["antigravity"])
        self.assertIsNotNone(lease)
        self.assertEqual(lease["provider"], "antigravity")

    def test_a_runner_lacking_pinned_worker_never_steals_it(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="claude"))
        self.assertIsNone(s.lease_work("vivo", ["vibe"], advertise=["vibe"]))
        lease = s.lease_work("worker1", ["claude"])
        self.assertIsNotNone(lease)
        self.assertEqual(lease["provider"], "claude")

    def test_a_review_only_runner_does_not_cause_silent_worker_fallback(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="antigravity"))
        s.report_health("edge", {"ok": True}, providers=["antigravity"],
                        roles=["review"])
        self.assertIsNone(s.lease_work("vm", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "queued")

    def test_the_critic_pin_decides_the_reviewer(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="codex", critic="claude"))
        work = s.lease_work("vm", ["codex"])
        s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE)
        review = s.lease_review("vivo", ["vibe", "claude"])
        self.assertEqual(review["provider"], "claude")
        self.assertEqual(review["ai"]["critic"],
                         {"provider": "claude", "model": "claude-model",
                          "effort": "medium"})
        self.assertEqual(review["fallback_note"], "")

    def test_a_critic_pin_this_runner_lacks_never_quietly_falls_back_to_mistral(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="codex", critic="claude"))
        work = s.lease_work("vm", ["codex"])
        s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE)
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertEqual(s.get_task("x")["fallback_note"], "")

    def test_a_critic_pin_served_by_another_online_runner_is_left_alone(self):
        s = self.make()
        self.submit(s, task_id="x", ai=self.ai(worker="codex", critic="claude"))
        work = s.lease_work("vm", ["codex"])
        s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE)
        # "vivo" is online and advertises claude, so this runner does not steal
        s.report_health("vivo", {"ok": True}, providers=["vibe", "claude"])
        self.assertIsNone(s.lease_review("other", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")

    def test_a_task_without_an_attachment_leases_exactly_as_before(self):
        s = self.make()
        self.submit(s, task_id="x")
        lease = s.lease_work("vm", ["codex", "vibe"])
        self.assertEqual(lease["provider"], "codex")
        self.assertEqual(lease["ai"], {"worker": {}, "critic": {}})
        self.assertEqual(lease["fallback_note"], "")
        self.assertIsNone(s.get_task("x")["ai"])

    def test_a_malformed_attachment_is_refused(self):
        s = self.make()
        for bad in ({"worker": "vibe"}, {"boss": {"provider": "vibe"}},
                    {"worker": {"provider": ""}},
                    {"worker": {"provider": "vibe", "extra": 1}},
                    {"worker": {"provider": "vibe", "model": ""}},
                    ["worker"]):
            with self.assertRaises(ValueError, msg=bad):
                self.submit(s, ai=bad)


class DefaultCriticFallbackTest(unittest.TestCase):
    """The review lease on the shipped defaults.

    worker=vibe/deepseek-v4-1-flash-1017 writes the patch and
    critic=claude/sonnet reviews it. When Claude is offline, benched or out of
    quota, the review must run on Mistral (vibe/mistral-large-4-0) with a
    plain-words note -- never sit in review_pending for ever and never be handed
    to an unrelated provider whose adapter would get another provider's model.
    """

    WORKER = {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
              "effort": "high"}
    CRITIC = {"provider": "claude", "model": "sonnet", "effort": "medium"}

    def make(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.path = str(Path(tmp.name) / "queue.db")
        return QueueStore(self.path, clock=self.clock)

    def candidate(self, s, ai):
        """A task written on vibe, waiting for its review."""
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true", ai=ai)
        work = s.lease_work("vm", ["vibe"])
        self.assertEqual(work["provider"], "vibe")
        self.assertEqual(s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        return work

    def test_pinned_claude_critic_never_quietly_falls_back_to_mistral(self):
        s = self.make()
        self.candidate(s, {"worker": dict(self.WORKER), "critic": dict(self.CRITIC)})
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertEqual(s.get_task("x")["fallback_note"], "")

    def test_benched_claude_critic_waits_without_quietly_falling_back(self):
        s = self.make()
        self.candidate(s, {"worker": dict(self.WORKER), "critic": dict(self.CRITIC)})
        s.submit(project="sandbox", base_sha=SHA, task="victim", task_id="victim",
                 acceptance="true")
        victim = s.lease_work("vm", ["claude"])
        s.report_limit(victim["attempt_id"], "vm", self.clock.t + 3600)
        s.cancel("victim")
        self.assertIsNone(s.lease_review("vivo", ["vibe", "claude"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")

    def test_placement_failed_claude_runner_never_falls_back_to_vibe(self):
        s = self.make()
        self.candidate(s, {"worker": dict(self.WORKER), "critic": dict(self.CRITIC)})
        s.report_health("claude-box", {"ok": True}, providers=["claude"])
        first = s.lease_review("claude-box", ["claude"])
        self.assertEqual(first["provider"], "claude")
        s.report_placement_failure(first["attempt_id"], "claude-box",
                                   "claude is not signed in")
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        # Another runner with claude takes the review cleanly.
        review = s.lease_review("worker1", ["claude"])
        self.assertIsNotNone(review)
        self.assertEqual(review["provider"], "claude")

    def test_a_work_only_runner_never_causes_silent_critic_fallback(self):
        s = self.make()
        self.candidate(s, {"worker": dict(self.WORKER), "critic": dict(self.CRITIC)})
        s.report_health("worker-box", {"ok": True}, providers=["claude"],
                        roles=["work"])
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")

    def test_a_second_vibe_model_reviews_a_vibe_patch(self):
        # worker and critic both on vibe, on different models: allowed!
        s = self.make()
        self.candidate(s, {"worker": dict(self.WORKER),
                           "critic": {"provider": "vibe",
                                      "model": "mistral-large-4-0",
                                      "effort": "medium"}})
        review = s.lease_review("vivo", ["vibe"])
        self.assertIsNotNone(review)
        self.assertEqual(review["provider"], "vibe")
        self.assertEqual(review["fallback_note"], "")
        self.assertEqual(review["ai"]["critic"],
                         {"provider": "vibe", "model": "mistral-large-4-0",
                          "effort": "medium"})

    def test_an_unrelated_provider_never_reviews_a_pinned_critic(self):
        s = self.make()
        self.candidate(s, {"worker": dict(self.WORKER), "critic": dict(self.CRITIC)})
        self.assertIsNone(s.lease_review("other", ["codex"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        self.assertEqual(s.get_task("x")["fallback_note"], "")

    def test_the_same_model_never_reviews_its_own_patch(self):
        # Even if a task somehow pinned critic to the exact same model that
        # wrote the patch, the reviewer must still be a different model.
        s = self.make()
        same = {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"}
        self.candidate(s, {"worker": dict(same), "critic": dict(same)})
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")


class ProviderAliasTest(unittest.TestCase):
    """A task pinned to ``agy`` matches the runner advertising ``antigravity``."""

    def make(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        return QueueStore(str(Path(tmp.name) / "queue.db"), clock=self.clock)

    def test_an_agy_pin_leases_on_the_antigravity_runner(self):
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true",
                 ai={"worker": {"provider": "agy", "model": "Gemini Neon (High)",
                                "effort": "high"}})
        lease = s.lease_work("gpu", ["antigravity"])
        self.assertIsNotNone(lease, "an agy pin never matched an antigravity runner")
        self.assertEqual(lease["provider"], "antigravity")
        self.assertEqual(lease["ai"]["worker"]["provider"], "antigravity")
        self.assertEqual(lease["ai"]["worker"]["model"], "Gemini Neon (High)")
        self.assertEqual(lease["fallback_note"], "")

    def test_an_agy_pin_is_stored_in_the_canonical_form(self):
        s = self.make()
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true",
                 ai={"critic": {"provider": "agy", "model": "Gemini Neon (High)"}})
        self.assertEqual(s.get_task("x")["ai"]["critic"]["provider"], "antigravity")


class LeaseAdvertisementTest(unittest.TestCase):
    """An idle work poll must not erase a review-only provider."""

    def make(self, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.path = str(Path(tmp.name) / "queue.db")
        return QueueStore(self.path, clock=self.clock, **kw)

    def claude_candidate(self, s):
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true",
                 ai={"worker": {"provider": "codex", "model": "gpt"},
                     "critic": {"provider": "claude", "model": "sonnet"}})
        work = s.lease_work("vm", ["codex"])
        s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE)

    def test_an_idle_work_poll_keeps_the_review_only_provider(self):
        s = self.make()
        self.claude_candidate(s)
        # vivobook idles on work: no work is pending, and the only providers it
        # advertises are vibe (work) and claude (review only).
        for _ in range(3):
            self.assertIsNone(s.lease_work("vivo", ["vibe"],
                                           advertise=["vibe", "claude"]))
        # It is still the online reviewer of claude, so nobody else steals it.
        self.assertIsNone(s.lease_review("other", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        # and it takes the review itself.
        self.assertEqual(s.lease_review("vivo", ["claude"])["provider"], "claude")

    def test_a_work_only_poll_without_advertise_never_causes_silent_fallback(self):
        s = self.make()
        self.claude_candidate(s)
        self.assertIsNone(s.lease_work("vivo", ["vibe"]))
        self.assertIsNone(s.lease_review("other", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")

    def test_a_paused_runner_does_not_cause_silent_fallback(self):
        s = self.make()
        self.claude_candidate(s)
        s.report_health("paused-one", {"ok": True}, providers=["claude"])
        s.pause_runner("paused-one")
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")

    def test_an_unhealthy_runner_does_not_cause_silent_fallback(self):
        s = self.make()
        self.claude_candidate(s)
        s.report_health("sick-one", {"ok": False}, providers=["claude"])
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        self.assertEqual(s.get_task("x")["status"], "review_pending")

    def test_a_healthy_online_runner_keeps_its_pinned_review(self):
        s = self.make()
        self.claude_candidate(s)
        s.report_health("claude-box", {"ok": True}, providers=["claude"])
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))


class FallbackNoteTest(unittest.TestCase):
    """Pinned providers wait rather than silently falling back."""

    def test_pinned_worker_and_critic_wait_for_matching_runners(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock()
        s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=clock)
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true",
                 ai={"worker": {"provider": "antigravity",
                                "model": "Gemini Neon (High)"},
                     "critic": {"provider": "claude", "model": "sonnet"}})
        self.assertIsNone(s.lease_work("vm", ["vibe"]))
        work = s.lease_work("vm", ["antigravity"])
        self.assertEqual(work["provider"], "antigravity")
        self.assertEqual(work["fallback_note"], "")
        s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE)
        self.assertIsNone(s.lease_review("vivo", ["vibe"]))
        review = s.lease_review("vivo", ["claude"])
        self.assertEqual(review["provider"], "claude")
        self.assertEqual(review["fallback_note"], "")
        self.assertEqual(s.get_task("x")["fallback_note"], "")

    def test_pinned_critic_model_reviews_when_worker_model_was_unpinned(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock()
        s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=clock)
        # No worker model pinned, critic pinned to a specific model on vibe.
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true",
                 ai={"critic": {"provider": "vibe", "model": "mistral-large-4-0"}})
        work = s.lease_work("vm", ["vibe"])
        self.assertEqual(work["provider"], "vibe")
        s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE)
        review = s.lease_review("vivo", ["vibe"])
        self.assertIsNotNone(review)
        self.assertEqual(review["provider"], "vibe")
        self.assertEqual(review["ai"]["critic"]["model"], "mistral-large-4-0")

    def test_sole_critic_runner_leaves_work_for_other_worker_and_surfaces_blocked(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock()
        s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=clock)
        s.report_health("worker1", {"ok": True}, providers=["vibe", "claude"], roles=["work", "review"])
        s.report_health("oracle-main", {"ok": True}, providers=["vibe"], roles=["work", "review"])
        s.submit(project="sandbox", base_sha=SHA, task="do it", task_id="x",
                 acceptance="true",
                 ai={"worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017"},
                     "critic": {"provider": "claude", "model": "opus"}})
        # worker1 is the ONLY runner with claude, and oracle-main can write vibe:
        # worker1 must leave the work for oracle-main so worker1 can review it!
        self.assertIsNone(s.lease_work("worker1", ["vibe", "claude"]))
        work = s.lease_work("oracle-main", ["vibe"])
        self.assertIsNotNone(work)
        self.assertEqual(work["provider"], "vibe")
        s.complete_work(work["attempt_id"], "oracle-main", 0, PATCH, TREE)
        review = s.lease_review("worker1", ["vibe", "claude"])
        self.assertIsNotNone(review)
        self.assertEqual(review["provider"], "claude")

        # If a review_pending task has NO other online runner with its pinned
        # critic, waiting_reason surfaces it clearly as blocked.
        s.submit(project="sandbox", base_sha=SHA, task="only one", task_id="y",
                 acceptance="true",
                 ai={"worker": {"provider": "claude", "model": "sonnet"},
                     "critic": {"provider": "claude", "model": "opus"}})
        w2 = s.lease_work("worker1", ["vibe", "claude"])
        self.assertIsNotNone(w2)
        s.complete_work(w2["attempt_id"], "worker1", 0, PATCH, TREE)
        task_y = s.get_task("y")
        self.assertEqual(task_y["status"], "review_pending")
        self.assertIn("blocked:", task_y["waiting_reason"])
        self.assertIn("claude", task_y["waiting_reason"])


class DeadRunnerOnReadTest(unittest.TestCase):
    """A runner that dies is noticed without another runner polling.

    Nothing swept expired leases except a lease call, so a task whose runner
    vanished used to read ``running`` (or ``reviewing``) for ever, and its
    runner to look busy for ever (#34). And a task the owner had already
    cancelled escalated instead of cancelling when its second runner died too
    (#35).
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.path = str(self.home / "queue.db")
        self.clock = Clock()
        self.s = QueueStore(self.path, clock=self.clock)

    def submit(self, **kw):
        args = dict(project="sandbox", base_sha=SHA, task="do it")
        args.update(kw)
        return self.s.submit(**args)

    def reopened(self):
        """A fresh store on the same database: no in-process state can help."""
        return QueueStore(self.path, clock=self.clock)

    def die(self, lease_seconds=10):
        """Lease the one task, then let the wall clock run past its lease."""
        self.s.lease_work("vm", ["codex"], lease_seconds=lease_seconds)
        self.clock.t += lease_seconds + 1

    def test_35_a_cancelled_task_whose_second_runner_dies_stays_cancelled(self):
        self.submit(task_id="x")
        self.die()
        self.assertEqual(self.s.expire_leases(), ["x"])          # first dead runner
        self.assertEqual(self.s.get_task("x")["status"], "queued")
        again = self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.assertEqual(again["task_id"], "x")
        self.s.cancel("x")                                       # owner gives up
        self.assertEqual(self.s.get_task("x")["status"], "running")
        self.clock.t += 11
        self.assertEqual(self.s.expire_leases(), ["x"])          # second dead runner
        task = self.s.get_task("x")
        self.assertEqual(task["status"], "cancelled")
        # the runner never confirmed it, so the cancel is not confirmed either
        self.assertIs(task["cancel_confirmed"], False)

    def test_34_get_task_reclaims_a_lease_its_runner_never_renewed(self):
        self.submit(task_id="x")
        self.die()
        task = self.reopened().get_task("x")
        self.assertEqual(task["status"], "queued")
        self.assertEqual([a["status"] for a in task["attempts"]], ["ambiguous"])

    def test_34_list_tasks_reclaims_a_lease_its_runner_never_renewed(self):
        self.submit(task_id="y")
        self.die()
        statuses = {task["id"]: task["status"] for task in self.reopened().list_tasks()}
        self.assertEqual(statuses, {"y": "queued"})

    def test_34_a_cancelled_task_is_reclaimed_as_cancelled(self):
        self.submit(task_id="c")
        self.die()
        self.s.cancel("c")
        statuses = {task["id"]: task["status"] for task in self.reopened().list_tasks()}
        self.assertEqual(statuses, {"c": "cancelled"})

    def test_34_a_second_dead_runner_still_escalates_on_read(self):
        self.submit(task_id="e")
        self.die()
        self.reopened().list_tasks()                             # first interruption
        self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.clock.t += 11
        self.assertEqual(self.reopened().get_task("e")["status"], "escalated")

    def test_34_list_runners_stops_calling_the_dead_lease_active(self):
        self.submit(task_id="r")
        self.die()
        # `fleet runners` and the cockpit build their runner list from here: a
        # lease that ran out must not be shown as a runner still at work.
        [runner] = self.reopened().list_runners()
        self.assertEqual(runner["runner"], "vm")
        self.assertIsNone(runner["task_id"])
        self.assertIsNone(runner["attempt_id"])
        self.assertEqual(runner["active_attempts"], [])
        # The reclaim itself happened, not just the filter.
        self.assertEqual(self.s.get_task("r")["status"], "queued")
        self.assertEqual([a["status"] for a in self.s.get_task("r")["attempts"]],
                         ["ambiguous"])

    def test_34_a_live_lease_is_still_reported_as_active(self):
        self.submit(task_id="live")
        self.s.lease_work("vm", ["codex"], lease_seconds=10)
        self.clock.t += 5
        [runner] = self.reopened().list_runners()
        self.assertEqual(runner["task_id"], "live")
        self.assertEqual([a["task_id"] for a in runner["active_attempts"]], ["live"])


class WaitingReasonTest(unittest.TestCase):
    """What the queue says about a task no runner can take (#23, #37).

    One classifier per status decides the waiting reason, so the reason can
    never disagree with the lease that would hand the task over. A task every
    eligible runner failed to place used to read as free to run for ever: one
    placement failure per runner left it queued with an empty reason.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=self.clock)

    def runner(self, name, providers, arch=None, tags=None, opt_in_tags=None,
               roles=None, projects=None):
        """Register one online, healthy runner and what it advertises."""
        if projects is None:
            self.s.report_health(name, {"ok": True}, arch=arch, tags=tags,
                                 opt_in_tags=opt_in_tags, providers=providers,
                                 roles=roles)
        else:
            # Reporting projects takes a lease call: it records the provider
            # list as well, and the runner then serves only these projects.
            self.s.lease_work(name, providers, arch=arch, tags=tags,
                              opt_in_tags=opt_in_tags, roles=roles,
                              projects=projects, health={"ok": True})

    def submit(self, **kw):
        args = dict(project="sandbox", base_sha=SHA, task="do it")
        args.update(kw)
        return self.s.submit(**args)

    def reason(self, task_id="x"):
        return self.s.get_task(task_id)["waiting_reason"]

    def pair_pins(self, **kw):
        """A task that wants vibe to write it and claude to review it."""
        return self.submit(
            task_id="x", acceptance="true", require_arch="arm64",
            ai={"worker": {"provider": "vibe", "model": "mistral-large-4-0"},
                "critic": {"provider": "claude", "model": "opus"}}, **kw)

    # ---- placement failures, and the requeue that clears them ----
    def test_a_task_only_a_barred_runner_could_write_says_so_and_requeues(self):
        # A is the only claude runner, so it must stay free to review; B is the
        # arm64 writer that failed to place the task; C is amd64 and can never
        # take it. Nothing is ready, so the reason must never be blank.
        self.runner("A", ["vibe", "claude"], arch="arm64")
        self.runner("B", ["vibe"], arch="arm64")
        self.runner("C", ["vibe"], arch="amd64")
        self.pair_pins()
        self.assertEqual(self.reason(), "")                    # B can take it
        self.assertIsNone(self.s.lease_work("A", ["vibe", "claude"]))
        work = self.s.lease_work("B", ["vibe"])
        self.assertEqual(work["task_id"], "x")
        self.s.report_placement_failure(work["attempt_id"], "B", "base commit missing")
        task = self.s.get_task("x")
        self.assertEqual(task["status"], "queued")
        self.assertIn("blocked:", task["waiting_reason"])
        self.assertIn("placement", task["waiting_reason"])
        self.assertIn("placement", self.s.list_tasks()[0]["waiting_reason"])
        self.s.requeue("x")                                    # the way out (#23)
        self.assertEqual(self.reason(), "")
        self.assertEqual(self.s.lease_work("B", ["vibe"])["task_id"], "x")

    def test_a_sole_critic_that_also_failed_placement_keeps_waiting(self):
        # A is the only claude runner AND it already failed to place the task.
        # Clearing that failure would not help -- A stays reserved -- so the
        # reason names the reservation and requeue refuses.
        self.runner("A", ["vibe", "claude"], arch="arm64")
        self.pair_pins()
        work = self.s.lease_work("A", ["vibe", "claude"])      # nobody else online
        self.assertEqual(work["task_id"], "x")
        self.s.report_placement_failure(work["attempt_id"], "A", "base commit missing")
        self.runner("C", ["vibe"], arch="amd64")               # a second writer appears
        task = self.s.get_task("x")
        self.assertEqual(task["status"], "queued")
        self.assertIn("sole critic", task["waiting_reason"])
        with self.assertRaises(ValueError):
            self.s.requeue("x")
        self.assertEqual(self.s.get_task("x")["status"], "queued")

    def test_a_writer_that_cannot_review_is_no_reserved_sole_critic(self):
        # A is the only claude runner and it already failed to place the task.
        # R and B are arm64 vibe-only writers: neither can review with claude,
        # so reserving them as "the sole critic" would leave nobody able to
        # lease the task (#23). The old lease gave it to R or B.
        self.runner("A", ["vibe", "claude"], arch="arm64")
        self.pair_pins()
        work = self.s.lease_work("A", ["vibe", "claude"])       # nobody else online
        self.assertEqual(work["task_id"], "x")
        self.s.report_placement_failure(work["attempt_id"], "A", "base commit missing")
        self.runner("R", ["vibe"], arch="arm64")
        self.runner("B", ["vibe"], arch="arm64")
        task = self.s.get_task("x")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["waiting_reason"], "")            # R and B can take it
        leased = self.s.lease_work("R", ["vibe"])
        self.assertEqual((leased["task_id"], leased["provider"]), ("x", "vibe"))

    def test_a_placement_blocked_task_with_pinned_roles_is_never_blank(self):
        self.runner("vm", ["codex", "vibe"], arch="arm64")
        self.submit(task_id="x", acceptance="true",
                    ai={"worker": {"provider": "codex", "model": "gpt-5"},
                        "critic": {"provider": "vibe", "model": "mistral-large-4-0"}})
        work = self.s.lease_work("vm", ["codex", "vibe"])
        self.assertEqual(work["provider"], "codex")
        self.s.report_placement_failure(work["attempt_id"], "vm", "dirty tree")
        task = self.s.get_task("x")
        self.assertEqual((task["status"], task["ai"]["worker"]["provider"]),
                         ("queued", "codex"))
        self.assertIn("blocked:", task["waiting_reason"])
        self.assertIn("placement", task["waiting_reason"])
        self.s.requeue("x")
        self.assertEqual(self.reason(), "")

    def test_requeue_still_refuses_a_task_that_is_under_way(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.submit(task_id="x")
        self.s.lease_work("vm", ["codex"])
        with self.assertRaises(ValueError):
            self.s.requeue("x")

    # ---- pins are reported before the provider ----
    def test_a_paused_machine_is_named_before_the_pinned_provider(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.runner("spare", ["codex"], arch="amd64")          # hides a provider miss
        self.submit(task_id="x", require_machine="vm",
                    ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        self.assertEqual(self.reason(), "")
        self.s.pause_runner("vm")
        self.assertEqual(self.reason(), "waiting for vm (paused)")
        self.s.resume_runner("vm")
        self.s.report_health("vm", {"ok": False})
        self.assertEqual(self.reason(), "waiting for vm (unhealthy)")
        self.s.report_health("vm", {"ok": True})
        self.assertEqual(self.reason(), "")

    def test_a_machine_pinned_to_another_arch_says_what_it_needs(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.submit(task_id="x", require_machine="vm", require_arch="arm64",
                    ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        reason = self.reason()
        self.assertIn("vm", reason)
        self.assertIn("arm64", reason)
        self.assertIsNone(self.s.lease_work("vm", ["codex"]))

    def test_a_machine_serving_another_project_names_the_provider(self):
        self.runner("vm", ["codex"], arch="amd64",
                    projects={"other": ["work", "review"]})
        self.submit(task_id="x", require_machine="vm",
                    ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        self.assertEqual(self.reason(), "waiting for codex worker (offline)")

    def test_arch_and_tags_pins_must_be_met_by_one_runner(self):
        self.runner("arm-box", ["vibe"], arch="arm64")
        self.runner("gpu-box", ["vibe"], arch="amd64", tags=["gpu"])
        self.submit(task_id="x", require_arch="arm64", require_tags=["gpu"],
                    ai={"worker": {"provider": "vibe", "model": "mistral-large-4-0"}})
        # each runner satisfies one pin and neither satisfies both
        self.assertIsNone(self.s.lease_work("arm-box", ["vibe"]))
        self.assertEqual(self.reason(), "waiting for arm64 (offline)")

    def test_an_arm64_runner_on_another_project_is_not_called_offline(self):
        other = {"other": ["work", "review"]}
        self.runner("arm-box", ["vibe"], arch="arm64", projects=other)
        self.submit(task_id="x", require_arch="arm64")
        self.assertEqual(self.reason(), "")
        self.assertIsNone(self.s.lease_work("arm-box", ["vibe"], projects=other))

    # ---- provider readiness ----
    def test_a_tagged_runner_never_hides_a_provider_miss(self):
        self.runner("gpu-box", ["codex"], arch="amd64", opt_in_tags=["gpu"])
        self.submit(task_id="x", ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        self.assertEqual(self.reason(), "waiting for codex worker (offline)")

    def test_a_runner_that_advertises_nothing_is_not_ready(self):
        # an empty list is a runner that advertised nothing: unlike a runner
        # that never advertised anything, it cannot be assumed to serve it
        self.runner("empty", [], arch="amd64")
        self.submit(task_id="x", ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        self.assertEqual(self.reason(), "waiting for codex worker (offline)")

    def test_a_runner_that_never_advertised_stays_compatible(self):
        # a runner seen by report_health alone advertised no providers at all:
        # nothing says it cannot run the pinned one
        self.runner("vm", None, arch="amd64")
        self.submit(task_id="x", ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        self.assertEqual(self.reason(), "")

    def test_a_runner_whose_only_provider_is_benched_is_not_ready(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.submit(task_id="x", ai={"worker": {"provider": "codex", "model": "gpt-5"}})
        work = self.s.lease_work("vm", ["codex"])
        self.s.report_limit(work["attempt_id"], "vm", self.clock.t + 100)
        self.assertEqual(self.s.get_task("x")["status"], "queued")
        self.assertEqual(self.reason(), "waiting for codex worker (benched)")


class ReviewWaitingReasonTest(unittest.TestCase):
    """The same classifier, for a patch waiting on its review.

    A review every eligible reviewer failed to place says so -- even with the
    critic pinned -- and requeue clears the failures instead of stalling.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.s = QueueStore(str(Path(tmp.name) / "queue.db"), clock=self.clock)

    def runner(self, name, providers, arch=None, **kw):
        self.s.report_health(name, {"ok": True}, arch=arch, providers=providers, **kw)

    def candidate(self, ai, task_id="x"):
        """One task written on vm, now waiting for its review."""
        self.s.submit(project="sandbox", base_sha=SHA, task="do it",
                      task_id=task_id, acceptance="true", ai=ai)
        work = self.s.lease_work("vm", ["codex"])
        self.assertIsNotNone(work)
        self.assertEqual(self.s.complete_work(work["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        return work

    def reason(self, task_id="x"):
        return self.s.get_task(task_id)["waiting_reason"]

    def test_a_review_every_reviewer_failed_to_place_is_blocked_and_requeues(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.runner("other", ["vibe"], arch="amd64")
        self.candidate({"worker": {"provider": "codex", "model": "gpt-5"}})
        self.assertEqual(self.reason(), "")
        review = self.s.lease_review("other", ["vibe"])
        self.assertEqual(review["task_id"], "x")
        self.s.report_placement_failure(review["attempt_id"], "other", "base commit missing")
        task = self.s.get_task("x")
        self.assertEqual(task["status"], "review_pending")
        self.assertIn("blocked:", task["waiting_reason"])
        self.assertIn("placement", task["waiting_reason"])
        self.s.requeue("x")                      # allowed: clearing is the fix
        self.assertEqual(self.s.get_task("x")["status"], "review_pending")
        self.assertEqual(self.reason(), "")
        self.assertEqual(self.s.lease_review("other", ["vibe"])["task_id"], "x")

    def test_a_pinned_critic_that_failed_placement_is_still_reported_blocked(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.runner("claude-box", ["claude"], arch="amd64")
        self.candidate({"worker": {"provider": "codex", "model": "gpt-5"},
                        "critic": {"provider": "claude", "model": "opus"}})
        review = self.s.lease_review("claude-box", ["claude"])
        self.assertEqual(review["task_id"], "x")
        self.s.report_placement_failure(review["attempt_id"], "claude-box", "gone")
        task = self.s.get_task("x")
        self.assertIn("blocked:", task["waiting_reason"])   # never "" behind a pin
        self.assertIn("placement", task["waiting_reason"])
        self.s.requeue("x")
        self.assertEqual(self.reason(), "")
        self.assertEqual(self.s.lease_review("claude-box", ["claude"])["task_id"], "x")

    def test_an_unknown_patch_model_keeps_the_critic_leasable(self):
        # the worker attempt carries no model: the pinned critic still decides,
        # and a same-provider reviewer is allowed because nothing says the
        # models match
        self.runner("vm", ["codex"], arch="amd64")
        self.runner("twin", ["codex"], arch="amd64")
        self.candidate({"worker": {"provider": "codex"},
                        "critic": {"provider": "codex", "model": "gpt-5"}})
        self.assertIsNone(self.s.get_task("x")["attempts"][0]["model"])
        self.assertEqual(self.reason(), "")
        review = self.s.lease_review("twin", ["codex"])
        self.assertIsNotNone(review)
        self.assertEqual(review["provider"], "codex")

    def test_a_reviewer_that_advertises_nothing_is_not_ready(self):
        self.runner("vm", ["codex"], arch="amd64")
        self.runner("empty", [], arch="amd64")
        empty = self.s.list_runners()
        self.assertEqual([r["providers"] for r in empty if r["runner"] == "empty"], [[]])
        self.candidate({"worker": {"provider": "codex", "model": "gpt-5"},
                        "critic": {"provider": "vibe", "model": "mistral-large-4-0"}})
        self.assertIn("blocked:", self.reason())
        self.assertIn("vibe", self.reason())


class LateResultTest(unittest.TestCase):
    """Issue #25: work that finishes after its lease lapsed is still kept.

    An outage longer than the lease used to throw the finished patch away and
    bill the task an interruption. When no later attempt holds the task, the
    result is the truth about the task and is accepted; the interruption the
    sweep billed is given back.
    """

    def setUp(self):
        self.fresh()

    def fresh(self):
        """A store of its own, so one subTest's leftovers never lease again."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "queue.db")
        self.clock = Clock()
        self.s = QueueStore(self.path, clock=self.clock)
        return self.s

    def submit(self, task_id="x"):
        self.s.submit(project="sandbox", base_sha=SHA, task="do it", task_id=task_id,
                      acceptance="true")

    def work(self, runner="vm", provider="codex", lease_seconds=10, task_id="x"):
        got = self.s.lease_work(runner, [provider], lease_seconds=lease_seconds)
        self.assertIsNotNone(got, "no work was leased")
        self.assertEqual(got["task_id"], task_id)
        return got

    def candidate(self, task_id="x", worker="codex", runner="vm"):
        """A task whose worker patch is waiting to be reviewed."""
        self.submit(task_id=task_id)
        w = self.work(runner, worker, task_id=task_id)
        self.assertEqual(self.s.complete_work(w["attempt_id"], runner, 0, PATCH, TREE),
                         "review_pending")
        return w

    def interruptions(self, task_id="x"):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute("SELECT interruptions FROM tasks WHERE id = ?",
                                (task_id,)).fetchone()[0]

    def set_status(self, status, task_id="x"):
        """Move a task on behind the queue's back, as a later lifecycle step would."""
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
            conn.commit()

    # ---- accepted while nobody started the task again ----
    def test_a_worker_result_after_the_sweep_is_accepted(self):
        self.submit()
        a = self.work()
        self.clock.t += 11
        self.assertEqual(self.s.expire_leases(), ["x"])
        self.assertEqual(self.s.get_task("x")["status"], "queued")
        self.assertEqual(self.interruptions(), 1)
        self.assertEqual(self.s.complete_work(a["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        task = self.s.get_task("x")
        self.assertEqual((task["status"], task["last_feedback"]), ("review_pending", ""))
        self.assertEqual(task["attempts"][0]["status"], "done")
        self.assertEqual(self.interruptions(), 0)  # the false alarm is given back
        self.assertEqual(self.s.get_patch("x"), PATCH)

    def test_a_worker_result_after_an_escalating_sweep_is_accepted(self):
        self.submit()
        self.work()
        self.clock.t += 11
        self.s.expire_leases()
        second = self.work()
        self.clock.t += 11
        self.assertEqual(self.s.expire_leases(), ["x"])
        self.assertEqual(self.s.get_task("x")["status"], "escalated")
        self.assertEqual(self.interruptions(), 2)
        self.assertEqual(self.s.complete_work(second["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        task = self.s.get_task("x")
        self.assertEqual((task["status"], task["last_feedback"]), ("review_pending", ""))
        self.assertEqual(self.interruptions(), 1)
        self.assertEqual(self.s.get_patch("x"), PATCH)

    def test_a_worker_result_before_the_sweep_is_accepted(self):
        self.submit()
        a = self.work()
        self.clock.t += 11  # lapsed in wall time, expire_leases never ran
        self.assertEqual(self.s.complete_work(a["attempt_id"], "vm", 0, PATCH, TREE),
                         "review_pending")
        self.assertEqual(self.s.get_task("x")["status"], "review_pending")
        self.assertEqual(self.interruptions(), 0)  # nothing was billed
        self.assertEqual(self.s.get_patch("x"), PATCH)

    def test_a_review_verdict_after_the_sweep_is_accepted(self):
        self.candidate()
        r = self.s.lease_review("vivo", ["vibe"], lease_seconds=10)
        self.clock.t += 11
        self.assertEqual(self.s.expire_leases(), ["x"])
        self.assertEqual(self.s.get_task("x")["status"], "review_pending")
        self.assertEqual(self.interruptions(), 1)
        self.assertEqual(self.s.complete_review(r["attempt_id"], "vivo", "pass", "fine",
                                                TREE, DIGEST), "ready")
        task = self.s.get_task("x")
        self.assertEqual((task["status"], task["last_feedback"]), ("ready", ""))
        self.assertEqual(self.interruptions(), 0)
        self.assertEqual(self.s.export("x")["verdict"],
                         {"verdict": "pass", "reason": "fine"})

    # ---- still stale once somebody else started the task again ----
    def test_a_worker_result_is_stale_once_another_runner_started_again(self):
        self.submit()
        a = self.work()
        self.clock.t += 11
        self.s.expire_leases()
        self.work("vivobook")  # a newer attempt really does hold the task
        with self.assertRaises(StaleAttempt):
            self.s.complete_work(a["attempt_id"], "vm", 0, PATCH, TREE)
        self.assertIsNone(self.s.get_patch("x"))
        self.assertEqual([att["status"] for att in self.s.get_task("x")["attempts"]],
                         ["ambiguous", "launching"])

    def test_a_review_verdict_is_stale_once_another_reviewer_started_again(self):
        self.candidate()
        r = self.s.lease_review("vivo", ["vibe"], lease_seconds=10)
        self.clock.t += 11
        self.s.expire_leases()
        again = self.s.lease_review("mac", ["vibe"], lease_seconds=10)
        self.assertNotEqual(again["attempt_id"], r["attempt_id"])
        with self.assertRaises(StaleAttempt):
            self.s.complete_review(r["attempt_id"], "vivo", "pass", "fine", TREE, DIGEST)
        self.assertEqual(self.s.get_task("x")["status"], "reviewing")

    # ---- never on a task that moved on ----
    def test_a_late_worker_result_never_lands_on_a_finished_task(self):
        for status in ("applied", "done", "ready"):
            with self.subTest(status=status):
                self.fresh()
                self.submit(task_id=status)
                a = self.work(task_id=status)
                self.clock.t += 11
                self.s.expire_leases()
                self.set_status(status, status)
                with self.assertRaises(StaleAttempt):
                    self.s.complete_work(a["attempt_id"], "vm", 0, PATCH, TREE)
                self.assertEqual(self.s.get_task(status)["status"], status)
                self.assertIsNone(self.s.get_patch(status))

    def test_a_late_review_verdict_never_lands_on_a_finished_task(self):
        for status in ("queued", "running", "ready", "rejected"):
            with self.subTest(status=status):
                self.fresh()
                self.candidate(task_id=status)
                r = self.s.lease_review("vivo", ["vibe"], lease_seconds=10)
                self.assertEqual(r["task_id"], status)
                self.clock.t += 11
                self.s.expire_leases()
                self.set_status(status, status)
                with self.assertRaises(StaleAttempt):
                    self.s.complete_review(r["attempt_id"], "vivo", "pass", "fine",
                                           TREE, DIGEST)
                self.assertEqual(self.s.get_task(status)["status"], status)


class CheckpointStoreTest(unittest.TestCase):
    """Durable worker checkpoints: an unfinished run keeps its work, and that
    work never reaches review as if it were finished."""

    PATCH = b"diff --git a/x b/x\n+half the work\n"
    DIGEST = hashlib.sha256(PATCH).hexdigest()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "queue.db")
        self.clock = Clock()
        self.s = QueueStore(self.path, clock=self.clock)

    def submit(self, task_id="x", **extra):
        return self.s.submit(project="sandbox", base_sha=SHA, task="do it",
                             task_id=task_id, acceptance="true", **extra)

    def work(self, runner="vm", provider="codex", lease_seconds=120):
        got = self.s.lease_work(runner, [provider], lease_seconds=lease_seconds)
        self.assertIsNotNone(got, "no work was leased")
        self.assertEqual(got["task_id"], "x")
        return got

    def interruptions(self, task_id="x"):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute("SELECT interruptions FROM tasks WHERE id = ?",
                                (task_id,)).fetchone()[0]

    def stored(self, task_id="x"):
        """The raw checkpoint columns of a task, as SQLite holds them."""
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(
                "SELECT checkpoint_patch, checkpoint_tree_id, checkpoint_digest,"
                " checkpoint_report, checkpoint_reason, checkpoint_attempt,"
                " checkpoint_runner, checkpoint_provider, checkpoint_count,"
                " checkpoint_updated, checkpoint_returned FROM tasks WHERE id = ?",
                (task_id,)).fetchone()

    # ---- the checkpoint itself ----
    def test_checkpoint_keeps_work_and_returns_the_task_to_the_queue(self):
        self.submit()
        a = self.work()
        result = self.s.checkpoint_work(a["attempt_id"], "vm", patch=self.PATCH,
                                        digest=self.DIGEST, tree_id=TREE,
                                        report="half the work", reason="timeout",
                                        exit_code=124, dropped_files=["debug.log"])
        self.assertEqual((result["status"], result["checkpoint_count"]), ("queued", 1))
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")            # never review, never done
        self.assertEqual(t["revisions"], 0)                # a checkpoint is no reject
        self.assertTrue(t["has_checkpoint"])
        self.assertEqual((t["checkpoint_count"], t["checkpoint_reason"],
                          t["checkpoint_runner"], t["checkpoint_provider"]),
                         (1, "timeout", "vm", "codex"))
        self.assertEqual(t["checkpoint_updated"], self.clock.t)
        self.assertIn("checkpoint saved (timeout)", t["last_feedback"])
        self.assertNotIn("checkpoint_patch", t)            # never the raw bytes
        att = t["attempts"][0]
        self.assertEqual((att["status"], att["exit_code"]), ("checkpointed", 124))
        self.assertEqual(att["dropped_files"], ["debug.log"])
        self.assertIsNone(self.s.get_patch("x"))           # nothing to review
        row = self.stored()
        self.assertEqual((row["checkpoint_patch"], row["checkpoint_tree_id"],
                          row["checkpoint_digest"]), (self.PATCH, TREE, self.DIGEST))
        self.assertEqual(row["checkpoint_attempt"], a["attempt_id"])

    def test_a_second_empty_checkpoint_keeps_the_stored_patch(self):
        self.submit()
        first = self.work()
        self.s.checkpoint_work(first["attempt_id"], "vm", patch=self.PATCH,
                               digest=self.DIGEST, tree_id=TREE, report="first part",
                               reason="limit")
        second = self.work()
        self.s.checkpoint_work(second["attempt_id"], "vm", report="second part",
                               reason="timeout")
        row = self.stored()
        self.assertEqual((row["checkpoint_patch"], row["checkpoint_tree_id"],
                          row["checkpoint_digest"]), (self.PATCH, TREE, self.DIGEST))
        self.assertEqual(row["checkpoint_report"], "first part\n---\nsecond part")
        self.assertEqual(row["checkpoint_count"], 2)
        self.assertEqual(row["checkpoint_attempt"], second["attempt_id"])

    def test_a_repeated_report_is_not_duplicated(self):
        self.submit()
        first = self.work()
        self.s.checkpoint_work(first["attempt_id"], "vm", report="same words")
        second = self.work()
        self.s.checkpoint_work(second["attempt_id"], "vm", report="same words")
        self.assertEqual(self.stored()["checkpoint_report"], "same words")

    def test_checkpoint_validates_what_it_is_given(self):
        self.submit()
        a = self.work()
        aid = a["attempt_id"]
        for bad in (dict(patch=self.PATCH),                       # no digest
                    dict(patch=self.PATCH, digest="0" * 64, tree_id=TREE),  # wrong digest
                    dict(digest=42),                              # not a string
                    dict(patch=self.PATCH, digest=self.DIGEST),   # no tree id
                    dict(patch=self.PATCH, digest=self.DIGEST, tree_id="nope"),
                    dict(patch="not bytes"),                      # not bytes
                    dict(report=42),                              # not a string
                    dict(reason=None),
                    dict(exit_code="124"),
                    dict(exit_code=True),
                    dict(dropped_files="debug.log"),
                    dict(dropped_files=[1]),
                    dict(bench_until=0),
                    dict(bench_until=-5),
                    dict(bench_until=self.clock.t),
                    dict(bench_until=self.clock.t - 1),
                    dict(bench_until=float("nan")),
                    dict(bench_until=float("inf")),
                    dict(bench_until=10 ** 400)):                 # huge int, no 500
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.s.checkpoint_work(aid, "vm", **bad)
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "running")
        self.assertFalse(t["has_checkpoint"])

    def test_a_checkpoint_benches_the_provider_and_says_so(self):
        self.submit()
        a = self.work()
        result = self.s.checkpoint_work(a["attempt_id"], "vm", report="up to here",
                                        reason="usage limit",
                                        bench_until=self.clock.t + 600)
        self.assertEqual((result["status"], result["attempt_status"]),
                         ("queued", "limited"))
        self.assertTrue(self.s.benched("codex"))
        self.assertEqual(self.s.active_benches(), {"codex": self.clock.t + 600})
        self.assertEqual(self.s.get_task("x")["attempts"][0]["status"], "limited")
        self.assertIsNone(self.s.lease_work("vivo", ["codex"]))   # benched: no work
        self.assertEqual(self.s.get_task("x")["status"], "queued")

    def test_a_bench_is_never_shortened(self):
        self.submit()
        a = self.work()
        self.s.checkpoint_work(a["attempt_id"], "vm", reason="limit",
                               bench_until=self.clock.t + 600)
        b = self.work(runner="vivo", provider="vibe")
        self.s.checkpoint_work(b["attempt_id"], "vivo", reason="limit",
                               bench_until=self.clock.t + 60)
        self.assertEqual(self.s.active_benches(), {"codex": self.clock.t + 600,
                                                   "vibe": self.clock.t + 60})

    def test_a_cancelled_task_stays_cancelled(self):
        self.submit()
        a = self.work()
        self.s.cancel("x")
        result = self.s.checkpoint_work(a["attempt_id"], "vm", report="half done")
        self.assertEqual(result["status"], "cancelled")
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["cancel_confirmed"]), ("cancelled", False))
        self.assertTrue(t["has_checkpoint"])               # the work is still kept
        self.assertNotIn("checkpoint saved", t["last_feedback"])

    # ---- the next run gets the checkpoint ----
    def test_the_next_run_on_another_runner_and_provider_gets_the_checkpoint(self):
        self.submit()
        a = self.work(runner="vm", provider="codex")
        self.s.checkpoint_work(a["attempt_id"], "vm", patch=self.PATCH,
                               digest=self.DIGEST, tree_id=TREE,
                               report="half the work", reason="timeout", exit_code=124)
        got = self.work(runner="vivo", provider="claude")
        self.assertEqual(got["provider"], "claude")
        self.assertEqual(got["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode("ascii"))
        self.assertEqual(got["checkpoint_tree_id"], TREE)
        self.assertEqual(got["checkpoint_digest"], self.DIGEST)
        self.assertEqual(got["checkpoint_report"], "half the work")
        self.assertEqual(got["checkpoint_reason"], "timeout")
        self.assertEqual(got["checkpoint_count"], 1)
        self.assertEqual((got["checkpoint_runner"], got["checkpoint_provider"]),
                         ("vm", "codex"))

    def test_a_fresh_task_leases_an_empty_checkpoint(self):
        self.submit()
        got = self.work()
        self.assertEqual(got["checkpoint_patch_b64"], "")
        self.assertEqual((got["checkpoint_count"], got["checkpoint_reason"]), (0, ""))

    # ---- /limit carries a checkpoint too ----
    def test_report_limit_with_a_partial_result_keeps_it(self):
        self.submit()
        a = self.work()
        result = self.s.report_limit(a["attempt_id"], "vm", self.clock.t + 600,
                                     patch=self.PATCH, digest=self.DIGEST,
                                     tree_id=TREE, report="half the work",
                                     reason="usage limit")
        self.assertEqual((result["status"], result["attempt_status"]),
                         ("queued", "limited"))
        self.assertTrue(self.s.benched("codex"))
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertTrue(t["has_checkpoint"])
        row = self.stored()
        self.assertEqual(row["checkpoint_report"], "half the work")
        self.assertEqual(row["checkpoint_patch"], self.PATCH)

    def test_report_limit_without_a_result_is_unchanged(self):
        self.submit()
        a = self.work()
        self.assertIsNone(self.s.report_limit(a["attempt_id"], "vm", self.clock.t + 600))
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["attempts"][0]["status"]), ("queued", "limited"))
        self.assertFalse(t["has_checkpoint"])
        self.assertTrue(self.s.benched("codex"))

    def test_report_limit_refuses_a_deadline_that_is_not_in_the_future(self):
        self.submit()
        a = self.work()
        before = self.s.get_task("x")["attempts"][0]["status"]
        for bad in (0, -5, 0.0, -0.5, self.clock.t, self.clock.t - 1,
                    float("nan"), float("inf"), 10 ** 400):
            with self.subTest(until=bad):
                with self.assertRaises(ValueError):
                    self.s.report_limit(a["attempt_id"], "vm", bad)
                with self.assertRaises(ValueError):
                    self.s.report_limit(a["attempt_id"], "vm", bad, report="half way")
        # Nothing was benched, limited or checkpointed by the refusals.
        self.assertEqual(self.s.active_benches(), {})
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["attempts"][0]["status"]), ("running", before))
        self.assertFalse(t["has_checkpoint"])

    # ---- unfinished work never goes to review ----
    def test_a_timeout_in_code_mode_saves_a_checkpoint(self):
        self.submit()
        a = self.work()
        status = self.s.complete_work(a["attempt_id"], "vm", 124, self.PATCH, TREE,
                                      report="half the work")
        self.assertEqual(status, "queued")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["revisions"], 0)
        self.assertTrue(t["has_checkpoint"])
        self.assertEqual(t["checkpoint_reason"], "timeout")
        self.assertEqual(self.stored()["checkpoint_patch"], self.PATCH)
        self.assertIsNone(self.s.get_patch("x"))       # not a reviewable artifact

    def test_an_incomplete_result_in_report_mode_saves_a_checkpoint(self):
        self.submit(mode="report")
        a = self.work()
        status = self.s.complete_work(a["attempt_id"], "vm", 0, b"", "",
                                      report="what I found so far", incomplete=True,
                                      incomplete_reason="adapter credits ran out")
        self.assertEqual(status, "queued")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["report"], "")               # nothing is published as done
        self.assertTrue(t["has_checkpoint"])
        self.assertEqual(t["checkpoint_reason"], "adapter credits ran out")
        self.assertEqual(self.stored()["checkpoint_report"], "what I found so far")

    def test_a_report_mode_timeout_still_queues(self):
        self.submit(mode="report")
        a = self.work()
        self.assertEqual(self.s.complete_work(a["attempt_id"], "vm", 124, b"", "",
                                              report="partial"), "queued")
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["checkpoint_count"]), ("queued", 1))

    def test_refused_always_wins_over_timeout_and_incomplete(self):
        self.submit()
        a = self.work()
        status = self.s.complete_work(a["attempt_id"], "vm", 124, self.PATCH, TREE,
                                      refused="patch touches a path the queue refuses",
                                      incomplete=True)
        self.assertEqual(status, "escalated")
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["revisions"]), ("escalated", 0))
        self.assertEqual(t["last_feedback"], "patch touches a path the queue refuses")
        self.assertFalse(t["has_checkpoint"])
        self.assertIsNone(self.s.get_patch("x"))
        self.assertIsNone(self.stored()["checkpoint_patch"])

    def test_refused_with_exit_code_124_and_no_incomplete_flag_escalates_without_checkpoint(self):
        self.submit()
        a = self.work()
        status = self.s.complete_work(a["attempt_id"], "vm", 124, b"", "",
                                      refused="patch touches excluded path /etc/passwd")
        self.assertEqual(status, "escalated")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertEqual(t["last_feedback"], "patch touches excluded path /etc/passwd")
        self.assertFalse(t["has_checkpoint"])
        self.assertIsNone(self.stored()["checkpoint_patch"])

    def test_incomplete_patch_without_refusal_needs_a_usable_tree_id(self):
        self.submit()
        a = self.work()
        with self.assertRaises(ValueError):
            self.s.complete_work(a["attempt_id"], "vm", 124, self.PATCH, "nope",
                                 incomplete=True)
        self.assertFalse(self.s.get_task("x")["has_checkpoint"])

    def test_a_clean_result_clears_the_checkpoint(self):
        self.submit()
        a = self.work()
        self.s.checkpoint_work(a["attempt_id"], "vm", patch=self.PATCH,
                               digest=self.DIGEST, tree_id=TREE, report="first part",
                               reason="timeout")
        self.assertEqual(self.stored()["checkpoint_returned"], 1)
        b = self.work()
        status = self.s.complete_work(b["attempt_id"], "vm", 0, self.PATCH, TREE)
        self.assertEqual(status, "review_pending")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "review_pending")
        self.assertFalse(t["has_checkpoint"])
        self.assertEqual(t["checkpoint_count"], 0)
        row = self.stored()
        self.assertEqual((row["checkpoint_patch"], row["checkpoint_report"],
                          row["checkpoint_reason"], row["checkpoint_count"],
                          row["checkpoint_updated"], row["checkpoint_runner"],
                          row["checkpoint_returned"]),
                         (None, "", "", 0, None, "", 0))

    def test_a_clean_report_clears_the_checkpoint(self):
        self.submit(mode="report")
        a = self.work()
        self.s.checkpoint_work(a["attempt_id"], "vm", report="draft", reason="timeout")
        b = self.work()
        self.assertEqual(self.s.complete_work(b["attempt_id"], "vm", 0, b"", "",
                                              report="the whole report"), "done")
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["report"]), ("done", "the whole report"))
        self.assertFalse(t["has_checkpoint"])

    # ---- late, after the lease lapsed ----
    def test_a_late_uncontested_checkpoint_is_accepted_and_refunds_the_interruption(self):
        self.submit()
        a = self.work(lease_seconds=10)
        self.clock.t += 11
        self.assertEqual(self.s.expire_leases(), ["x"])
        self.assertEqual(self.interruptions(), 1)
        result = self.s.checkpoint_work(a["attempt_id"], "vm", report="still here",
                                        reason="outage")
        self.assertEqual(result["status"], "queued")
        t = self.s.get_task("x")
        self.assertEqual((t["status"], t["has_checkpoint"]), ("queued", True))
        self.assertEqual(self.interruptions(), 0)      # the false alarm is given back
        self.assertIn("checkpoint saved", t["last_feedback"])

    def test_a_late_checkpoint_of_a_task_somebody_else_took_is_stale(self):
        self.submit()
        a = self.work(lease_seconds=10)
        self.clock.t += 11
        self.s.expire_leases()
        self.work(runner="vivo", provider="claude")    # a newer attempt holds it now
        with self.assertRaises(StaleAttempt):
            self.s.checkpoint_work(a["attempt_id"], "vm", report="too late")
        self.assertFalse(self.s.get_task("x")["has_checkpoint"])

    def test_a_checkpoint_from_another_runner_is_stale(self):
        self.submit()
        a = self.work()
        with self.assertRaises(StaleAttempt):
            self.s.checkpoint_work(a["attempt_id"], "vivo", report="not mine")
        self.assertFalse(self.s.get_task("x")["has_checkpoint"])

    # ---- no-counter escalation for stalled / repeating non-infra stops ----
    def test_first_timeout_with_progress_queues_second_escalates_keeping_work(self):
        patch2 = b"diff --git a/x b/x\n+three quarters of the work\n"
        digest2 = hashlib.sha256(patch2).hexdigest()
        tree2 = "c" * 40
        self.submit()
        a = self.work()
        st1 = self.s.complete_work(a["attempt_id"], "vm", 124, self.PATCH, TREE,
                                   report="first chunk")
        self.assertEqual(st1, "queued")
        self.assertEqual(self.stored()["checkpoint_returned"], 1)
        b = self.work()
        st2 = self.s.complete_work(b["attempt_id"], "vm", 124, patch2, tree2,
                                   report="second chunk")
        self.assertEqual(st2, "escalated")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertEqual(
            t["last_feedback"],
            "came back again without finishing — boss decides: continue, change, or stop",
        )
        row = self.stored()
        self.assertEqual((row["checkpoint_patch"], row["checkpoint_tree_id"],
                          row["checkpoint_digest"]), (patch2, tree2, digest2))
        self.assertEqual(row["checkpoint_report"], "first chunk\n---\nsecond chunk")
        self.assertEqual((row["checkpoint_count"], row["checkpoint_returned"]), (2, 1))

    def test_immediate_timeout_with_no_progress_escalates_and_stays_returned_after_requeue(self):
        self.submit()
        a = self.work()
        st1 = self.s.complete_work(a["attempt_id"], "vm", 124, b"", "")
        self.assertEqual(st1, "escalated")
        t = self.s.get_task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertEqual(
            t["last_feedback"],
            "added nothing new to saved work — boss decides: continue, change, or stop",
        )
        self.assertEqual(self.stored()["checkpoint_returned"], 1)
        # Boss requeues: checkpoint_returned stays 1 so another non-infra stop
        # escalates straight back to the boss even if it made progress.
        self.s.requeue("x")
        self.assertEqual(self.stored()["checkpoint_returned"], 1)
        b = self.work()
        st2 = self.s.complete_work(b["attempt_id"], "vm", 124, self.PATCH, TREE,
                                   report="some progress now")
        self.assertEqual(st2, "escalated")
        t = self.s.get_task("x")
        self.assertEqual(
            t["last_feedback"],
            "came back again without finishing — boss decides: continue, change, or stop",
        )
        row = self.stored()
        self.assertEqual(row["checkpoint_patch"], self.PATCH)
        self.assertEqual(row["checkpoint_report"], "some progress now")
        self.assertEqual(row["checkpoint_returned"], 1)

    def test_complete_work_incomplete_cannot_claim_infra_reason(self):
        self.submit()
        a = self.work()
        st = self.s.complete_work(a["attempt_id"], "vm", 0, b"", "",
                                  incomplete=True, incomplete_reason="quota_limit")
        self.assertEqual(st, "escalated")
        self.assertEqual(self.stored()["checkpoint_returned"], 1)

    def test_infra_stops_stay_queued_without_progress_and_never_set_returned(self):
        self.submit()
        for reason in ("quota_limit", "runner_shutdown", "lease_expired", "runner_crash"):
            with self.subTest(reason=reason):
                a = self.work()
                res = self.s.checkpoint_work(a["attempt_id"], "vm", reason=reason)
                self.assertEqual(res["status"], "queued")
                self.assertEqual(self.s.get_task("x")["status"], "queued")
                self.assertEqual(self.stored()["checkpoint_returned"], 0)
        # bench_until alone (even with a non-infra reason string) is infra too.
        a = self.work()
        res = self.s.checkpoint_work(a["attempt_id"], "vm", reason="timeout",
                                     bench_until=self.clock.t + 60)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(self.stored()["checkpoint_returned"], 0)

    def test_redo_checkpoint_preserves_review_feedback_and_requeue_clears_it(self):
        self.submit()
        a = self.work(runner="vm", provider="codex")
        self.assertEqual(
            self.s.complete_work(a["attempt_id"], "vm", 0, PATCH, TREE),
            "review_pending",
        )
        r = self.s.lease_review("vivo", ["vibe"])
        self.assertEqual(
            self.s.complete_review(r["attempt_id"], "vivo", "reject",
                                   "off by one in loop", TREE, DIGEST),
            "queued",
        )
        # First revision lease carries the reviewer feedback and rejected patch.
        w1 = self.work(runner="vm", provider="codex")
        self.assertEqual(w1["review_feedback"], "off by one in loop")
        self.assertEqual(w1["patch"], PATCH)
        # Revision run checkpoints on quota/timeout with newer partial work;
        # tasks.last_feedback becomes "checkpoint saved (...)".
        newer_patch = b"diff --git a/x b/x\n+fixing off by one\n"
        newer_digest = hashlib.sha256(newer_patch).hexdigest()
        newer_tree = "c" * 40
        res = self.s.checkpoint_work(
            w1["attempt_id"], "vm",
            patch=newer_patch, digest=newer_digest, tree_id=newer_tree,
            report="started fixing loop", reason="quota_limit",
            bench_until=self.clock.t + 60,
        )
        self.assertEqual(res["status"], "queued")
        self.assertIn("checkpoint saved", self.s.get_task("x")["last_feedback"])
        # Next lease still gets real reviewer feedback AND newer checkpoint patch.
        w2 = self.work(runner="vivo", provider="claude")
        self.assertEqual(w2["review_feedback"], "off by one in loop")
        self.assertEqual(w2["checkpoint_patch_b64"],
                         base64.b64encode(newer_patch).decode("ascii"))
        self.assertEqual(w2["patch"], PATCH)
        # Timeout with no new progress escalates; boss requeues (redo=0, revisions=1).
        self.assertEqual(
            self.s.complete_work(w2["attempt_id"], "vivo", 124, b"", ""),
            "escalated",
        )
        self.s.requeue("x")
        w3 = self.work(runner="vivo", provider="claude")
        self.assertEqual(w3["revisions"], 1)
        self.assertEqual(w3["review_feedback"], "")
        self.assertNotIn("patch", w3)
        self.assertNotIn("digest", w3)
        self.assertEqual(w3["checkpoint_patch_b64"],
                         base64.b64encode(newer_patch).decode("ascii"))

    def test_migration_adds_checkpoint_returned_column(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        legacy_path = str(Path(tmp.name) / "legacy.db")
        with closing(sqlite3.connect(legacy_path)) as conn:
            conn.execute(
                "CREATE TABLE tasks ("
                "id TEXT PRIMARY KEY NOT NULL, project TEXT NOT NULL,"
                " base_sha TEXT NOT NULL, task TEXT NOT NULL,"
                " paths TEXT NOT NULL, acceptance TEXT NOT NULL,"
                " work_limit INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued',"
                " revisions INTEGER NOT NULL DEFAULT 0, priority BLOB NOT NULL,"
                " created REAL NOT NULL, last_feedback TEXT NOT NULL DEFAULT '',"
                " cancel_requested INTEGER NOT NULL DEFAULT 0,"
                " interruptions INTEGER NOT NULL DEFAULT 0)"
            )
            conn.commit()
        migrated = QueueStore(legacy_path, clock=self.clock)
        with closing(sqlite3.connect(legacy_path)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        self.assertIn("checkpoint_returned", cols)
        migrated.submit(project="sandbox", base_sha=SHA, task="ok", task_id="m1")
        w = migrated.lease_work("vm", ["codex"])
        self.assertEqual(w["review_feedback"], "")
