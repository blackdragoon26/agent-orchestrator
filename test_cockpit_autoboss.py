"""Behavioral tests for the autonomous boss watcher (BossAutoWatcher in
cockpit_server.py) and the state it persists through fleet_cockpit_store.py.

Everything runs in temp dirs against a stand-in queue: no network, no vibe, no
threads. ``tick()`` is driven directly, which is exactly how the server's own
polling loop drives it.

The rules under test are the ones that make an autonomous boss safe:
  * one turn at a time, and only while the pinned boss conversation is idle,
  * nothing at all while a fleet activation is waiting for its moment (the
    drain, a ``waiting``/``in-flight`` marker or an ``activate`` card), with
    every transition left pending for the tick after it landed,
  * one task per tick, oldest first, with the rest of a burst left pending,
  * quiet mode starts nothing and marks nothing handled,
  * a daily cap with a single warning per day,
  * and one persisted one-line summary per auto turn, whether or not ntfy
    exists or works.

Run from the repo root: python3 -m unittest -q test_cockpit_autoboss
"""
import threading
import time
import unittest
from pathlib import Path
import tempfile

import cockpit_server
import fleet_cockpit_chat
import fleet_cockpit_store
import fleet_cockpit_vibe
from fleet_cockpit_admin import ACTIVATION_STALE_AFTER, ConfirmBoard
from fleet_cockpit_chat import TurnBoard
from fleet_cockpit_store import CockpitStore


READY = "ready"
REJECTED = "rejected"
ESCALATED = "escalated"


def task(task_id, status, created=1.0):
    """One queue task, as GET /v1/tasks would report it."""
    return {"id": task_id, "project": "alpha", "task": "do %s" % task_id,
            "status": status, "created": created, "priority": 0}


class FakeQueue:
    """Stand-in for ``cockpit_server.QueueActions``: a task list that counts."""

    def __init__(self, tasks=()):
        self.tasks = [dict(entry) for entry in tasks]
        self.fail = False
        self.calls = 0

    def list_tasks(self):
        self.calls += 1
        if self.fail:
            raise cockpit_server.QueueRejected(0, "queue unreachable")
        return [dict(entry) for entry in self.tasks]

    def set_tasks(self, tasks):
        self.tasks = [dict(entry) for entry in tasks]

    def set_status(self, task_id, status):
        for entry in self.tasks:
            if entry.get("id") == task_id:
                entry["status"] = status
                return
        raise AssertionError("no such task: %s" % task_id)


class MarkerExecutor:
    """The one thing the auto boss asks an admin executor: its marker."""

    def __init__(self, state="", sha="a" * 40, updated=None):
        self.marker = {}
        self.set(state, sha=sha, updated=updated)

    def set(self, state, sha="a" * 40, updated=None):
        """Record one marker, or none at all for an empty ``state``."""
        self.marker = ({} if not state else
                       {"sha": sha, "short": sha[:7], "state": state,
                        "updated": time.time() if updated is None else updated})
        return dict(self.marker)

    def activation_marker(self):
        return dict(self.marker)


class WatcherHarness:
    """A real store + real CockpitState, a fake queue, and a driven watcher."""

    def __init__(self, tasks=(), cap=10, quiet=False, day="2024-05-01",
                 finish_turns=True):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = CockpitStore(self.root / "home")
        projects_root = self.root / "projects"
        projects_root.mkdir()
        repo = projects_root / "alpha"
        repo.mkdir()
        (repo / "README.md").write_text("alpha\n")
        self.store.add_project("alpha", str(repo), None, "local")
        # The pinned ★ boss conversation every auto turn must land in.
        self.boss = self.store.create_conversation("alpha", "sid-boss", pinned=True,
                                                   title="boss")
        self.queue = FakeQueue(tasks)
        self.day = day
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(projects_root),
            turns_dir=str(self.root / "turns"), queue_actions=self.queue,
            active_turns=TurnBoard(), confirms=ConfirmBoard())
        self.notifications = []
        self.state.chat_notify = self.notifications.append
        self.started = []
        self.finish_turns = finish_turns
        self.watcher = cockpit_server.BossAutoWatcher(
            self.state, interval=60.0, daily_cap=cap,
            clock=lambda: 1714521600.0, day=lambda: self.day,
            dispatch=self._dispatch)
        self.state.boss_auto = self.watcher
        if quiet:
            self.watcher.set_quiet(True)

    def _dispatch(self, conversation, task_id, status, text):
        """Record the auto turn, and finish it at once unless told not to."""
        self.started.append({"conversation": conversation.get("id"),
                             "task_id": task_id, "status": status, "text": text})
        if self.finish_turns:
            self.watcher.finish_turn(
                {"conversation": conversation.get("id"), "task_id": task_id,
                 "status": status},
                {"role": "assistant", "text": "handled %s" % task_id})
        return True

    def finish_last(self, text="handled it"):
        entry = self.started[-1]
        return self.watcher.finish_turn(
            {"conversation": entry["conversation"], "task_id": entry["task_id"],
             "status": entry["status"]},
            {"role": "assistant", "text": text})

    def seen(self):
        return self.store.boss_auto_state()["seen"]

    def ticks(self, count):
        return [self.watcher.tick() for _ in range(count)]

    def cleanup(self):
        self.tmp.cleanup()


class WatcherTest(unittest.TestCase):
    def harness(self, **kwargs):
        harness = WatcherHarness(**kwargs)
        self.addCleanup(harness.cleanup)
        return harness

    # -- seeding ------------------------------------------------------------

    def test_first_start_seeds_from_the_queue_and_never_fires(self):
        harness = self.harness(tasks=[task("t_ready", READY, 1.0),
                                      task("t_rejected", REJECTED, 2.0),
                                      task("t_escalated", ESCALATED, 3.0)])
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.started, [])
        seen = harness.seen()
        self.assertEqual(seen["t_ready"], READY)
        self.assertEqual(seen["t_rejected"], REJECTED)
        self.assertEqual(seen["t_escalated"], ESCALATED)
        # nothing is dispatched on the ticks that follow either
        self.assertEqual(harness.ticks(3), [None, None, None])
        self.assertEqual(harness.started, [])

    def test_an_unreachable_queue_never_seeds_and_never_fires(self):
        harness = self.harness(tasks=[task("t_ready", READY, 1.0)])
        harness.queue.fail = True
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.started, [])
        self.assertIsNone(harness.store.load_boss_auto())
        # the queue answers again: the pre-existing ready task is seeded, not run
        harness.queue.fail = False
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.started, [])
        self.assertEqual(harness.seen()["t_ready"], READY)

    # -- transitions and prompts --------------------------------------------

    def test_each_state_starts_one_turn_naming_its_task_and_state(self):
        harness = self.harness(tasks=[task("t_seed", READY, 1.0)])
        harness.watcher.tick()  # seed
        harness.queue.set_tasks([task("t_ready", READY, 2.0),
                                 task("t_rejected", REJECTED, 3.0),
                                 task("t_escalated", ESCALATED, 4.0)])
        self.assertEqual(harness.ticks(3), ["t_ready", "t_rejected", "t_escalated"])
        prompts = [(entry["task_id"], entry["status"], entry["text"])
                   for entry in harness.started]
        self.assertEqual(prompts[0], (
            "t_ready", READY,
            "[auto] t_ready is ready, handle it (verify, apply/test/push/activate; "
            "apply, push and activate are auto-approved for agent-orchestrator "
            "only, everything else still waits for a y/n card)."))
        self.assertEqual(prompts[1], (
            "t_rejected", REJECTED,
            "[auto] t_rejected is rejected, investigate why it failed and requeue "
            "a fixed task if appropriate."))
        self.assertEqual(prompts[2], (
            "t_escalated", ESCALATED,
            "[auto] t_escalated is escalated, investigate why it escalated and "
            "handle or requeue if appropriate."))
        # every auto turn lands in the pinned ★ conversation, never elsewhere
        self.assertEqual({entry["conversation"] for entry in harness.started},
                         {harness.boss["id"]})

    def test_a_transition_is_never_dispatched_twice(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0)])
        harness.watcher.tick()  # seed
        harness.queue.set_status("t_a", READY)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertIsNone(harness.watcher.tick())
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual([entry["task_id"] for entry in harness.started], ["t_a"])
        # a task that moves on again is a new transition, not a repeat
        harness.queue.set_status("t_a", REJECTED)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertEqual([entry["status"] for entry in harness.started],
                         [READY, REJECTED])

    def test_a_new_task_appearing_ready_fires_without_a_seeding_tick(self):
        harness = self.harness(tasks=[task("t_seed", READY, 1.0)])
        harness.watcher.tick()  # seed
        harness.queue.set_tasks([task("t_seed", READY, 1.0),
                                 task("t_new", READY, 2.0)])
        self.assertEqual(harness.watcher.tick(), "t_new")

    # -- quiet mode ---------------------------------------------------------

    def test_quiet_starts_nothing_and_leaves_the_transition_pending(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0)], quiet=True)
        harness.watcher.tick()  # seed (quiet)
        harness.queue.set_status("t_a", READY)
        self.assertIsNone(harness.watcher.tick())
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.started, [])
        # not marked as handled: the task is still an unhandled transition
        self.assertEqual(harness.seen().get("t_a"), "queued")
        # turning quiet off releases exactly that waiting task
        harness.watcher.set_quiet(False)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertEqual(harness.seen()["t_a"], READY)

    def test_quiet_survives_a_restart(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0)])
        harness.watcher.set_quiet(True)
        restarted = cockpit_server.BossAutoWatcher(
            harness.state, interval=60.0, clock=lambda: 1714521600.0,
            day=lambda: harness.day)
        self.assertTrue(restarted.status()["quiet"])
        self.assertFalse(restarted.set_quiet(False)["quiet"])

    # -- the seen cap -------------------------------------------------------

    def cap_seen(self, value):
        """Shrink the cap on remembered tasks (the store holds the one the
        trim reads), so a handful of tasks proves what 2000 would."""
        original = fleet_cockpit_store.BOSS_AUTO_SEEN_MAX
        fleet_cockpit_store.BOSS_AUTO_SEEN_MAX = value
        self.addCleanup(setattr, fleet_cockpit_store, "BOSS_AUTO_SEEN_MAX", original)

    def test_the_seen_cap_never_forgets_a_handled_task_the_queue_still_holds(self):
        """A queue larger than the cap must not turn an old handled task into a
        new transition on every tick (issue #32): the oldest entries here are
        the actionable ones, and they stay remembered."""
        self.cap_seen(5)
        tasks = [task("t_old_ready", READY, 1.0),
                 task("t_old_escalated", ESCALATED, 2.0)]
        tasks += [task("t_q%d" % number, "queued", 10.0 + number)
                  for number in range(8)]
        harness = self.harness(tasks=tasks, cap=20)
        self.assertIsNone(harness.watcher.tick())  # seed: a deploy never fires
        self.assertEqual(harness.started, [])
        seen = harness.seen()
        # the two actionable entries survive even though they are the oldest
        self.assertEqual(seen["t_old_ready"], READY)
        self.assertEqual(seen["t_old_escalated"], ESCALATED)
        # and the cap is still met, by forgetting the oldest passive entries
        self.assertEqual(len(seen), 5)
        self.assertNotIn("t_q0", seen)
        self.assertIn("t_q7", seen)
        # the same queue read again and again starts nothing at all
        self.assertEqual(harness.ticks(6), [None] * 6)
        self.assertEqual(harness.started, [])
        self.assertEqual(len(harness.seen()), 5)

    def test_the_cap_keeps_every_handled_task_while_the_queue_still_lists_it(self):
        """With more actionable tasks than the cap there is nothing safe to
        forget: the map stays above the cap rather than re-handling them."""
        self.cap_seen(3)
        tasks = [task("t_%d" % number, READY, float(number + 1))
                 for number in range(6)]
        harness = self.harness(tasks=tasks, cap=20)
        self.assertIsNone(harness.watcher.tick())  # seed
        self.assertEqual(sorted(harness.seen()),
                         ["t_%d" % number for number in range(6)])
        self.assertEqual(harness.ticks(5), [None] * 5)
        self.assertEqual(harness.started, [])

    def test_a_handled_task_the_queue_dropped_is_forgotten_first(self):
        """A task the queue no longer lists frees its slot before any entry
        whose task is still there."""
        self.cap_seen(2)
        harness = self.harness(tasks=[task("t_gone", READY, 1.0),
                                      task("t_here", READY, 2.0)], cap=20)
        harness.watcher.tick()  # seed both
        harness.queue.set_tasks([task("t_here", READY, 2.0),
                                 task("t_new", "queued", 3.0)])
        self.assertIsNone(harness.watcher.tick())
        seen = harness.seen()
        self.assertNotIn("t_gone", seen)
        self.assertEqual((seen["t_here"], seen["t_new"]), (READY, "queued"))

    def test_the_protected_states_are_the_ones_the_watcher_reacts_to(self):
        """The store protects every state that starts a turn, no more and no
        less: a state the watcher prompts for but the trim treats as passive is
        evicted past the cap and then re-handled on every tick."""
        self.assertEqual(fleet_cockpit_store.BOSS_AUTO_ACTIONABLE_STATUSES,
                         frozenset(cockpit_server.BOSS_AUTO_PROMPTS))

    def test_a_handled_done_report_is_not_forgotten_or_handled_again(self):
        """``done`` starts a report turn, so it is actionable too: past the cap
        a handled report still in the queue must not be evicted and reported
        again and again (issue #32)."""
        self.cap_seen(4)
        tasks = [task("t_report", READY, 1.0)]
        tasks += [task("t_q%d" % number, "queued", 10.0 + number)
                  for number in range(6)]
        harness = self.harness(tasks=tasks, cap=20)
        self.assertIsNone(harness.watcher.tick())  # seed
        harness.queue.set_status("t_report", "done")
        self.assertEqual(harness.watcher.tick(), "t_report")
        self.assertEqual(harness.started[-1]["status"], "done")
        seen = harness.seen()
        self.assertEqual((seen["t_report"], len(seen)), ("done", 4))
        # the handled report stays remembered while the queue still lists it
        self.assertEqual(harness.ticks(6), [None] * 6)
        self.assertEqual(len(harness.started), 1)
        self.assertEqual(harness.seen()["t_report"], "done")

    # -- the daily cap ------------------------------------------------------

    def test_the_daily_cap_refuses_further_turns_and_warns_once(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0),
                                      task("t_b", "queued", 2.0),
                                      task("t_c", "queued", 3.0)], cap=1)
        harness.watcher.tick()  # seed
        for task_id in ("t_a", "t_b", "t_c"):
            harness.queue.set_status(task_id, READY)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertIsNone(harness.watcher.tick())
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual([entry["task_id"] for entry in harness.started], ["t_a"])
        # at most one phone warning about the cap, and only for that day
        cap_notes = [payload for payload in harness.notifications
                     if "daily cap" in payload.get("summary", "")]
        self.assertEqual(len(cap_notes), 1)
        self.assertEqual(harness.store.boss_auto_state()["cap_notified_day"],
                         harness.day)
        # the refused tasks were never marked handled
        self.assertEqual(harness.seen()["t_b"], "queued")
        self.assertEqual(harness.seen()["t_c"], "queued")

    def test_a_new_day_resets_the_count(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0),
                                      task("t_b", "queued", 2.0)], cap=1)
        harness.watcher.tick()  # seed
        harness.queue.set_status("t_a", READY)
        harness.queue.set_status("t_b", READY)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertIsNone(harness.watcher.tick())
        harness.day = "2024-05-02"
        self.assertEqual(harness.watcher.tick(), "t_b")
        status = harness.watcher.status()
        self.assertEqual((status["day"], status["daily_count"]), ("2024-05-02", 1))

    def test_the_default_cap_is_two_hundred_turns_a_day(self):
        # One number, in the module, on the watcher and behind the flag: 200
        # auto turns a day before the watcher stands down until tomorrow.
        self.assertEqual(cockpit_server.BOSS_AUTO_DEFAULT_CAP, 200)
        self.assertEqual(cockpit_server.build_parser().parse_args(
            ["--host", "127.0.0.1"]).boss_daily_cap,
                         cockpit_server.BOSS_AUTO_DEFAULT_CAP)
        harness = self.harness(tasks=[])
        watcher = cockpit_server.BossAutoWatcher(harness.state, interval=60.0)
        self.assertEqual(watcher.status()["daily_cap"], 200)

    def test_a_spent_cap_is_visible_in_the_status_the_badge_reads(self):
        # What ``GET /v1/boss/auto`` sends: today's turns and the cap, so a
        # client reads the stand-down straight off ``count >= cap``.
        harness = self.harness(tasks=[task("t_a", "queued", 1.0),
                                      task("t_b", "queued", 2.0),
                                      task("t_c", "queued", 3.0)], cap=2)
        harness.watcher.tick()  # seed
        for task_id in ("t_a", "t_b", "t_c"):
            harness.queue.set_status(task_id, READY)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertEqual(harness.watcher.tick(), "t_b")
        status = harness.watcher.status()
        self.assertEqual((status["daily_count"], status["daily_cap"]), (2, 2))
        # t_c is still waiting to be woken: the cap is what holds it back
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.watcher.status()["daily_count"], 2)
        self.assertEqual(harness.seen()["t_c"], "queued")

    # -- the status the badge reads -----------------------------------------

    def test_status_reports_the_vetted_shape(self):
        harness = self.harness(tasks=[task("t_a", READY, 1.0)], cap=4)
        harness.watcher.tick()
        status = harness.watcher.status()
        self.assertEqual(set(status), {"enabled", "quiet", "daily_count",
                                       "daily_cap", "day", "in_flight",
                                       "last_summary"})
        self.assertTrue(status["enabled"])
        self.assertFalse(status["quiet"])
        self.assertEqual((status["daily_count"], status["daily_cap"]), (0, 4))
        self.assertEqual(status["day"], harness.day)
        self.assertFalse(status["in_flight"])
        self.assertEqual(status["last_summary"], "")

    def test_a_watcher_with_no_interval_is_never_enabled(self):
        harness = self.harness(tasks=[])
        harness.watcher.interval = 0.0
        self.assertFalse(harness.watcher.enabled())
        self.assertIsNone(harness.watcher.start())
        harness.watcher.stop()

    def test_set_quiet_refuses_a_non_boolean(self):
        harness = self.harness(tasks=[])
        with self.assertRaises(ValueError):
            harness.watcher.set_quiet("yes")


class ConcurrencyTest(unittest.TestCase):
    """One turn at a time: the boss conversation is never handed two."""

    def harness(self, **kwargs):
        harness = WatcherHarness(**kwargs)
        self.addCleanup(harness.cleanup)
        return harness

    def test_one_at_a_time_even_across_a_burst_of_transitions(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0),
                                      task("t_b", "queued", 2.0),
                                      task("t_c", "queued", 3.0)],
                               finish_turns=False)
        harness.watcher.tick()  # seed
        for task_id in ("t_a", "t_b", "t_c"):
            harness.queue.set_status(task_id, READY)
        # the first tick starts one turn and stays in flight
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertTrue(harness.watcher.status()["in_flight"])
        # every tick while that turn runs dispatches nothing at all
        self.assertEqual(harness.ticks(4), [None, None, None, None])
        self.assertEqual([entry["task_id"] for entry in harness.started], ["t_a"])
        # ... and marks nothing handled, so the burst is still waiting
        seen = harness.seen()
        self.assertEqual(seen["t_a"], READY)
        self.assertEqual(seen["t_b"], "queued")
        self.assertEqual(seen["t_c"], "queued")
        # the turn finishes: the next tick takes exactly one more
        harness.finish_last()
        self.assertFalse(harness.watcher.status()["in_flight"])
        self.assertEqual(harness.watcher.tick(), "t_b")
        self.assertEqual(harness.watcher.tick(), None)
        harness.finish_last()
        self.assertEqual(harness.watcher.tick(), "t_c")
        self.assertEqual([entry["task_id"] for entry in harness.started],
                         ["t_a", "t_b", "t_c"])

    def test_one_task_per_tick_in_oldest_first_order(self):
        tasks = [task("t_%d" % number, "queued", float(number)) for number in range(5)]
        harness = self.harness(tasks=list(reversed(tasks)))
        harness.watcher.tick()  # seed
        for entry in tasks:
            harness.queue.set_status(entry["id"], READY)
        # a burst of five ready tasks: one per tick, oldest first
        self.assertEqual(harness.ticks(5), ["t_0", "t_1", "t_2", "t_3", "t_4"])
        self.assertEqual([entry["task_id"] for entry in harness.started],
                         ["t_0", "t_1", "t_2", "t_3", "t_4"])

    def test_the_leftovers_of_a_burst_are_never_marked_handled(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0),
                                      task("t_b", "queued", 2.0),
                                      task("t_c", "queued", 3.0)])
        harness.watcher.tick()  # seed
        for task_id in ("t_a", "t_b", "t_c"):
            harness.queue.set_status(task_id, READY)
        self.assertEqual(harness.watcher.tick(), "t_a")
        seen = harness.seen()
        self.assertEqual(seen["t_a"], READY)
        self.assertEqual((seen["t_b"], seen["t_c"]), ("queued", "queued"))
        # an unrelated quiet period does not lose them either
        harness.watcher.set_quiet(True)
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.seen()["t_b"], "queued")
        harness.watcher.set_quiet(False)
        self.assertEqual(harness.ticks(2), ["t_b", "t_c"])

    def test_a_live_human_turn_skips_the_tick_and_leaves_the_task_pending(self):
        harness = self.harness()
        harness.queue.set_tasks([task("t_a", "queued", 1.0)])
        harness.watcher.tick()  # seed
        harness.queue.set_status("t_a", READY)
        harness.state.active_turns.start(harness.boss["id"], role="boss")
        try:
            self.assertIsNone(harness.watcher.tick())
            self.assertIsNone(harness.watcher.tick())
            self.assertEqual(harness.started, [])
            self.assertEqual(harness.seen()["t_a"], "queued")
        finally:
            harness.state.active_turns.finish(harness.boss["id"])
        # the human's turn is over: the waiting task runs now
        self.assertEqual(harness.watcher.tick(), "t_a")

    def test_a_pending_confirmation_card_skips_the_tick(self):
        harness = self.harness()
        harness.queue.set_tasks([task("t_a", "queued", 1.0)])
        harness.watcher.tick()  # seed
        harness.queue.set_status("t_a", READY)
        card = harness.state.confirms.prepare(harness.boss["id"], "task",
                                              "apply t_a")
        self.assertIsNone(harness.watcher.tick())
        self.assertEqual(harness.started, [])
        self.assertEqual(harness.seen()["t_a"], "queued")
        harness.state.confirms.resolve(harness.boss["id"], card["id"], "cancel")
        self.assertEqual(harness.watcher.tick(), "t_a")

    def test_a_locked_boss_conversation_is_not_overtaken(self):
        harness = self.harness()
        lock = harness.state.conversation_lock(harness.boss["id"])
        self.assertTrue(lock.acquire(blocking=False))
        try:
            # the real dispatch path answers "busy" instead of starting a turn
            self.assertFalse(cockpit_server.start_boss_auto_turn(
                harness.state, harness.boss, "t_a", READY, "text"))
        finally:
            lock.release()


class ActivationAwarenessTest(unittest.TestCase):
    """A waiting fleet activation keeps the auto boss quiet.

    A turn started now would be restarted away by the activation (or would queue
    work behind its tree swap), so the tick starts nothing *and marks nothing
    handled*: every transition is still there for the tick that follows the
    activation.
    """

    def harness(self, **kwargs):
        harness = WatcherHarness(**kwargs)
        self.addCleanup(harness.cleanup)
        return harness

    def waiting_harness(self):
        """One seeded queue with exactly one unhandled ready transition."""
        harness = self.harness(tasks=[task("t_a", "queued", 1.0)])
        harness.watcher.tick()                   # seed
        harness.queue.set_status("t_a", READY)   # now one transition to handle
        return harness

    def assert_stands_down(self, harness):
        self.assertEqual(harness.ticks(3), [None, None, None])
        self.assertEqual(harness.started, [])
        # not one task was marked handled while the activation waits
        self.assertEqual(harness.seen()["t_a"], "queued")
        self.assertTrue(cockpit_server.activation_waiting(harness.state))

    def test_a_draining_activation_stands_the_auto_boss_down(self):
        harness = self.waiting_harness()
        harness.state.set_activation_draining(True, sha="a" * 40)
        self.assert_stands_down(harness)
        # the cockpit the activation restarted has no drain any more
        harness.state.set_activation_draining(False)
        self.assertEqual(harness.watcher.tick(), "t_a")
        self.assertEqual([entry["task_id"] for entry in harness.started], ["t_a"])

    def test_a_waiting_activation_marker_stands_the_auto_boss_down(self):
        harness = self.waiting_harness()
        executor = MarkerExecutor("waiting")
        harness.state.admin_executor = executor
        self.assert_stands_down(harness)
        # the same sha was activated after all: the waiting task runs now
        executor.set("applied")
        self.assertFalse(cockpit_server.activation_waiting(harness.state))
        self.assertEqual(harness.watcher.tick(), "t_a")

    def test_an_in_flight_activation_marker_stands_the_auto_boss_down(self):
        harness = self.waiting_harness()
        executor = MarkerExecutor("in-flight")
        harness.state.admin_executor = executor
        self.assert_stands_down(harness)
        # forgotten (the activation failed before it swapped a tree): free again
        executor.set("")
        self.assertEqual(harness.watcher.tick(), "t_a")

    def test_a_stale_in_flight_marker_never_blocks_the_auto_boss(self):
        harness = self.waiting_harness()
        harness.state.admin_executor = MarkerExecutor(
            "in-flight", updated=time.time() - ACTIVATION_STALE_AFTER - 1.0)
        self.assertFalse(cockpit_server.activation_waiting(harness.state))
        self.assertEqual(harness.watcher.tick(), "t_a")

    def test_a_pending_activate_card_stands_the_auto_boss_down(self):
        harness = self.waiting_harness()
        card = harness.state.confirms.prepare(harness.boss["id"], "activate",
                                              "activate %s" % ("a" * 7))
        self.assert_stands_down(harness)
        harness.state.confirms.resolve(harness.boss["id"], card["id"], "cancel")
        self.assertEqual(harness.watcher.tick(), "t_a")

    def test_a_card_of_another_kind_is_not_an_activation(self):
        harness = self.waiting_harness()
        harness.state.confirms.prepare(harness.boss["id"], "task", "apply t_a")
        # a task card blocks that conversation's own turn (see ConcurrencyTest),
        # but it is not what makes the state read as "an activation waits"
        self.assertFalse(cockpit_server.activation_waiting(harness.state))

    def test_the_direct_start_is_refused_too(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0)])
        harness.state.admin_executor = MarkerExecutor("waiting")
        # the conversation's lock is free: the refusal is the activation's
        self.assertFalse(cockpit_server.start_boss_auto_turn(
            harness.state, harness.boss, "t_a", READY, "text"))
        self.assertEqual(harness.started, [])


class PhoneSummaryTest(unittest.TestCase):
    """One concise line per auto turn, persisted whether or not ntfy works."""

    def harness(self, **kwargs):
        harness = WatcherHarness(**kwargs)
        self.addCleanup(harness.cleanup)
        return harness

    def _auto(self, task_id="t_a", status=READY, conversation="c-1"):
        return {"conversation": conversation, "task_id": task_id, "status": status}

    def test_the_summary_is_persisted_even_with_no_ntfy_configured(self):
        harness = self.harness()
        harness.state.chat_notify = None
        summary = harness.watcher.finish_turn(self._auto(), {
            "role": "assistant",
            "text": "applied the patch\nand pushed the branch"})
        self.assertIn("t_a", summary)
        self.assertIn("ready", summary)
        self.assertIn("applied the patch", summary)
        self.assertNotIn("\n", summary)
        stored = harness.store.boss_auto_state()["last_summary"]
        self.assertEqual(stored, summary)

    def test_the_summary_is_persisted_even_when_ntfy_raises(self):
        harness = self.harness()

        def broken(payload):
            raise RuntimeError("ntfy is down")

        harness.state.chat_notify = broken
        summary = harness.watcher.finish_turn(self._auto(), {
            "role": "assistant", "text": "requeued a fixed task"})
        self.assertIn("requeued a fixed task", summary)
        self.assertEqual(harness.store.boss_auto_state()["last_summary"], summary)
        self.assertFalse(harness.watcher.status()["in_flight"])

    def test_one_alert_per_finished_turn(self):
        harness = self.harness(tasks=[task("t_a", "queued", 1.0)])
        harness.watcher.tick()  # seed
        harness.queue.set_status("t_a", READY)
        self.assertEqual(harness.watcher.tick(), "t_a")
        auto_alerts = [payload for payload in harness.notifications
                       if payload.get("kind") == "boss auto"]
        self.assertEqual(len(auto_alerts), 1)
        self.assertIn("t_a", auto_alerts[0]["summary"])
        self.assertEqual(auto_alerts[0]["conversation"], harness.boss["id"])
        # the tick that started the turn never writes the summary away again
        self.assertIn("handled t_a",
                      harness.store.boss_auto_state()["last_summary"])

    def test_a_stopped_turn_still_leaves_a_summary(self):
        harness = self.harness()
        summary = harness.watcher.finish_turn(self._auto(status=ESCALATED), None,
                                             stopped=True)
        self.assertIn("stopped", summary)
        self.assertEqual(harness.store.boss_auto_state()["last_summary"], summary)

    def test_a_turn_with_no_reply_still_leaves_a_summary(self):
        harness = self.harness()
        summary = harness.watcher.finish_turn(self._auto(status=REJECTED), None)
        self.assertIn("no reply", summary)
        self.assertEqual(harness.store.boss_auto_state()["last_summary"], summary)

    def test_the_thread_is_stopped_cleanly_and_is_never_started_when_disabled(self):
        harness = self.harness()
        harness.watcher.interval = 0.0
        self.assertIsNone(harness.watcher.start())
        harness.watcher.interval = 60.0
        thread = harness.watcher.start()
        self.assertIsNotNone(thread)
        self.assertTrue(thread.is_alive())
        self.assertIs(harness.watcher.start(), thread)  # idempotent
        harness.watcher.stop(timeout=10)
        self.assertFalse(thread.is_alive())
        harness.watcher.stop()  # idempotent


class ThreadingGuardTest(unittest.TestCase):
    """The in-flight guard holds even when two ticks race."""

    def test_two_racing_ticks_start_exactly_one_turn(self):
        harness = WatcherHarness(tasks=[task("t_a", "queued", 1.0),
                                        task("t_b", "queued", 2.0)],
                                 finish_turns=False)
        self.addCleanup(harness.cleanup)
        harness.watcher.tick()  # seed
        harness.queue.set_status("t_a", READY)
        harness.queue.set_status("t_b", READY)
        results = []
        guard = threading.Lock()

        def run():
            value = harness.watcher.tick()
            with guard:
                results.append(value)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual([value for value in results if value], ["t_a"])
        self.assertEqual([entry["task_id"] for entry in harness.started], ["t_a"])
        harness.finish_last()
        self.assertEqual(harness.watcher.tick(), "t_b")


class _AutoScriptedVibe:
    """Thread-safe scripted runner for real _async_turn + BossAutoWatcher tests."""

    provider = "vibe"
    model = "mistral-large-4-0"
    effort = "high"

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self._lock = threading.Lock()

    def _run(self, kind, session_id, workdir, prompt, output_dir,
             on_step=None, budget=None):
        with self._lock:
            idx = len(self.calls)
            self.calls.append((kind, session_id, str(prompt)))
        return self.handler(idx, kind, session_id, workdir, prompt, output_dir,
                            on_step=on_step, budget=budget)

    def create(self, session_id, workdir, prompt, output_dir,
               on_step=None, budget=None):
        return self._run("create", session_id, workdir, prompt, output_dir,
                         on_step=on_step, budget=budget)

    def resume(self, session_id, workdir, prompt, output_dir,
               on_step=None, budget=None):
        return self._run("resume", session_id, workdir, prompt, output_dir,
                         on_step=on_step, budget=budget)


class _TaskDetailQueue(FakeQueue):
    """FakeQueue that also supports ``task(task_id)`` for dispatcher probes."""

    def task(self, task_id, timeout=None):
        for entry in self.tasks:
            if entry.get("id") == task_id:
                return dict(entry)
        raise cockpit_server.QueueRejected(404, "not found")


class AutoWakeQuotaResumeTest(unittest.TestCase):
    """Real _async_turn + BossAutoWatcher.tick() quota pause & resume."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autoboss-quota-")
        self.root = Path(self._tmp.name)
        self.now = [1714521600.0]
        self.store = CockpitStore(self.root / "home", clock=lambda: self.now[0])
        projects_root = self.root / "projects"
        projects_root.mkdir()
        self.repo = projects_root / "alpha"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("alpha\n", encoding="utf-8")
        self.store.add_project("alpha", str(self.repo), None, "local")
        self.boss = self.store.create_conversation(
            "alpha", "sid-boss", pinned=True, title="boss")
        self.cid = self.boss["id"]
        self._states = []

    def tearDown(self):
        for state in reversed(self._states):
            try:
                state.queue_dispatcher.stop(timeout=5.0)
            except Exception:
                pass
            try:
                state.boss_auto.stop(timeout=5.0)
            except Exception:
                pass
            try:
                state.join_turns(timeout=5.0)
            except Exception:
                pass
        self._tmp.cleanup()

    def _make_state(self, vibe, queue):
        state = cockpit_server.CockpitState(
            store=self.store,
            vibe=vibe,
            projects_root=str(self.root / "projects"),
            turns_dir=str(self.root / "turns"),
            queue_actions=queue,
            active_turns=TurnBoard(clock=lambda: self.now[0]),
            confirms=ConfirmBoard(),
            clock=lambda: self.now[0],
            quota_cooldown=1800.0,
        )
        state.boss_auto.interval = 60.0
        self._states.append(state)
        return state

    def test_auto_wake_quota_reverts_seen_and_count_dedupes_prompt_and_resumes_cleanly(self):
        queue = _TaskDetailQueue([task("t_auto1", "queued", 1.0)])
        notifications = []
        attempts = [0]

        def handler(idx, kind, sid, workdir, prompt, out, on_step=None, budget=None):
            attempts[0] += 1
            if attempts[0] <= 2:
                raise fleet_cockpit_vibe.ProviderUnavailableError(
                    "vibe", "quota exceeded", raw="resets in 10m")
            return fleet_cockpit_vibe.TurnResult(
                reply="handled t_auto1 cleanly", stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_AutoScriptedVibe(handler), queue)
        state.chat_notify = notifications.append
        self.store.record_task(self.cid, "t_auto1")
        self.store.record_job_task(self.cid, "t_auto1")

        # Seed while queued, then transition to ready.
        self.assertIsNone(state.boss_auto.tick())
        queue.set_status("t_auto1", READY)

        # Attempt 1: auto-wake starts via real _async_turn and hits quota!
        self.assertEqual(state.boss_auto.tick(), "t_auto1")
        state.join_turns(timeout=5.0)

        # seen reverted, daily_count decremented back to 0, no failure phone alert,
        # not marked handled, needs_continue NOT set!
        auto_doc = self.store.boss_auto_state()
        self.assertNotIn("t_auto1", auto_doc["seen"])
        self.assertEqual(auto_doc["daily_count"], 0)
        self.assertFalse(state.boss_auto.status()["in_flight"])
        self.assertEqual(notifications, [])
        job = self.store.get_job_state(self.cid)
        self.assertFalse(job["stuck_paused"])
        self.assertFalse(job["needs_continue"])
        self.assertEqual(job["handled_task_states"], {})
        expected_resume = self.now[0] + 600.0 + 60.0
        self.assertAlmostEqual(job["resume_at"], expected_resume, delta=1.0)

        # Before resume_at: watcher._busy blocks and tick() does nothing.
        self.assertTrue(state.boss_auto._busy(self.boss))
        self.assertIsNone(state.boss_auto.tick())
        self.assertEqual(attempts[0], 1)

        # Advance past resume_at -> Attempt 2 hits quota again (already_waiting=True).
        self.now[0] = expected_resume + 1.0
        self.assertFalse(state.boss_auto._busy(self.boss))
        self.assertEqual(state.boss_auto.tick(), "t_auto1")
        state.join_turns(timeout=5.0)
        self.assertEqual(attempts[0], 2)
        self.assertEqual(self.store.boss_auto_state()["daily_count"], 0)
        self.assertNotIn("t_auto1", self.store.boss_auto_state()["seen"])
        # No duplicate pause note, no repeat failure spam, no duplicate [auto] user row!
        msgs_mid = self.store.read_messages(self.cid)
        self.assertEqual(len([m for m in msgs_mid if m["role"] == "user"]), 1)
        self.assertEqual(len([m for m in msgs_mid if m["role"] == "system"]), 1)
        self.assertEqual(len([m for m in msgs_mid if m["role"] == "assistant"]), 1)

        # Advance past new resume_at -> Attempt 3 succeeds cleanly!
        second_resume = self.store.get_job_state(self.cid)["resume_at"]
        self.now[0] = second_resume + 1.0
        self.assertEqual(state.boss_auto.tick(), "t_auto1")
        state.join_turns(timeout=5.0)
        self.assertEqual(attempts[0], 3)

        # Clean completion: resume_at cleared, settled tracked task pruned,
        # daily_count=1, ONE [auto] user row total, and ZERO spurious extra
        # continue turns!
        job_after = self.store.get_job_state(self.cid)
        self.assertEqual(job_after["resume_at"], 0.0)
        self.assertFalse(job_after["needs_continue"])
        self.assertEqual(job_after["tracked_tasks"], [])
        self.assertEqual(job_after["handled_task_states"], {})
        self.assertNotIn(self.cid, self.store.conversations_with_pending_work())
        self.assertEqual(self.store.boss_auto_state()["daily_count"], 1)
        self.assertEqual(self.store.boss_auto_state()["seen"].get("t_auto1"), READY)
        msgs_final = self.store.read_messages(self.cid)
        user_rows = [m["text"] for m in msgs_final if m["role"] == "user"]
        self.assertEqual(len(user_rows), 1)
        self.assertTrue(user_rows[0].startswith("[auto]"))
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "idle")
        self.assertEqual(attempts[0], 3)

    def test_parked_user_turn_with_in_flight_worker_runs_autowake_then_resumes_user_turn(self):
        queue = _TaskDetailQueue([task("t_work1", "running", 1.0)])
        seen_prompts = []

        def handler(idx, kind, sid, workdir, prompt, out, on_step=None, budget=None):
            seen_prompts.append(prompt)
            if idx == 0:
                raise fleet_cockpit_vibe.ProviderUnavailableError(
                    "vibe", "quota hit", raw="resets in 5m")
            return fleet_cockpit_vibe.TurnResult(
                reply="ok %d" % idx, stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_AutoScriptedVibe(handler), queue)
        # Seed watcher while t_work1 is running, and track t_work1 on the boss job.
        self.assertIsNone(state.boss_auto.tick())
        self.store.record_task(self.cid, "t_work1")
        self.store.record_job_task(self.cid, "t_work1")

        # User turn runs while t_work1 is in flight and hits quota -> parked!
        cockpit_server.start_async_turn(state, self.cid, "follow up while worker runs")
        state.join_turns(timeout=5.0)
        job = self.store.get_job_state(self.cid)
        self.assertTrue(job["needs_continue"])
        self.assertEqual(job["continue_reason"], "quota")
        self.assertEqual(job["pending_user_text"], "follow up while worker runs")
        self.assertIn("t_work1", job["tracked_tasks"])
        resume_at = job["resume_at"]
        self.assertGreater(resume_at, self.now[0])

        # Worker task finishes -> becomes ready while still before resume_at.
        queue.set_status("t_work1", READY)
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "waiting_reset")
        self.assertIsNone(state.boss_auto.tick())

        # Advance past resume_at:
        # 1) Dispatcher waits for auto-wake (does not steal needs_continue yet).
        self.now[0] = resume_at + 1.0
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "waiting_tasks")
        # 2) BossAutoWatcher._busy does NOT deadlock on expired needs_continue!
        self.assertFalse(state.boss_auto._busy(self.boss))
        # 3) Auto-wake runs, finishes cleanly (preserving needs_continue=True),
        #    and post-turn dispatch IMMEDIATELY resumes the parked user turn!
        self.assertEqual(state.boss_auto.tick(), "t_work1")
        state.join_turns(timeout=5.0)

        self.assertEqual(len(seen_prompts), 3)
        self.assertIn("follow up while worker runs", seen_prompts[0])
        self.assertIn("t_work1 is ready", seen_prompts[1])
        self.assertIn(cockpit_server.QUOTA_CONTINUE_PROMPT, seen_prompts[2])
        self.assertIn("follow up while worker runs", seen_prompts[2])
        job_done = self.store.get_job_state(self.cid)
        self.assertEqual(job_done["resume_at"], 0.0)
        self.assertFalse(job_done["needs_continue"])
        self.assertEqual(job_done["pending_user_text"], "")
        self.assertFalse(job_done["stuck_paused"])

    def test_parked_user_turn_survives_autowake_hitting_limit(self):
        queue = _TaskDetailQueue([task("t_lim1", "running", 1.0)])
        seen_prompts = []

        def handler(idx, kind, sid, workdir, prompt, out, on_step=None, budget=None):
            seen_prompts.append(prompt)
            if idx == 0:
                raise fleet_cockpit_vibe.ProviderUnavailableError(
                    "vibe", "quota hit", raw="resets in 5m")
            if idx == 1:
                return fleet_cockpit_vibe.TurnResult(
                    reply="partial auto-wake", stopped=True, usage=None,
                    stop_reason="max_tokens", steps=1)
            return fleet_cockpit_vibe.TurnResult(
                reply="ok %d" % idx, stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_AutoScriptedVibe(handler), queue)
        self.assertIsNone(state.boss_auto.tick())
        self.store.record_task(self.cid, "t_lim1")
        self.store.record_job_task(self.cid, "t_lim1")

        cockpit_server.start_async_turn(state, self.cid, "parked across limit")
        state.join_turns(timeout=5.0)
        job = self.store.get_job_state(self.cid)
        self.assertEqual(job["pending_user_text"], "parked across limit")
        resume_at = job["resume_at"]

        queue.set_status("t_lim1", READY)
        self.now[0] = resume_at + 1.0
        self.assertEqual(state.boss_auto.tick(), "t_lim1")
        state.join_turns(timeout=5.0)

        self.assertEqual(len(seen_prompts), 4)
        self.assertIn("parked across limit", seen_prompts[0])
        self.assertIn("t_lim1 is ready", seen_prompts[1])
        self.assertIn("max_tokens", seen_prompts[2])
        self.assertIn(cockpit_server.QUOTA_CONTINUE_PROMPT, seen_prompts[3])
        self.assertIn("parked across limit", seen_prompts[3])
        job_done = self.store.get_job_state(self.cid)
        self.assertEqual(job_done["resume_at"], 0.0)
        self.assertFalse(job_done["needs_continue"])
        self.assertEqual(job_done["pending_user_text"], "")
        self.assertFalse(job_done["stuck_paused"])

    def test_parked_user_turn_survives_autowake_vibe_failure_and_review_failed(self):
        queue = _TaskDetailQueue([task("t_err1", "running", 1.0)])
        seen_prompts = []

        def handler(idx, kind, sid, workdir, prompt, out, on_step=None, budget=None):
            seen_prompts.append(prompt)
            if idx == 0:
                raise fleet_cockpit_vibe.ProviderUnavailableError(
                    "vibe", "quota hit", raw="resets in 5m")
            if idx == 1:
                raise fleet_cockpit_vibe.VibeFailure("unexpected tool error")
            if idx == 3:
                raise fleet_cockpit_vibe.ProviderUnavailableError(
                    "vibe", "quota hit again", raw="resets in 5m")
            return fleet_cockpit_vibe.TurnResult(
                reply="ok %d" % idx, stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_AutoScriptedVibe(handler), queue)
        self.assertIsNone(state.boss_auto.tick())
        self.store.record_task(self.cid, "t_err1")
        self.store.record_job_task(self.cid, "t_err1")

        # Part 1: Auto-wake raises non-quota VibeFailure -> parked user turn
        # stays intact and queue is NOT frozen with stuck_paused.
        cockpit_server.start_async_turn(state, self.cid, "parked across error")
        state.join_turns(timeout=5.0)
        resume_at = self.store.get_job_state(self.cid)["resume_at"]
        queue.set_status("t_err1", READY)
        self.now[0] = resume_at + 1.0
        self.assertEqual(state.boss_auto.tick(), "t_err1")
        state.join_turns(timeout=5.0)

        job_mid = self.store.get_job_state(self.cid)
        self.assertFalse(job_mid["stuck_paused"])
        self.assertTrue(job_mid["needs_continue"])
        self.assertEqual(job_mid["continue_reason"], "quota")
        self.assertEqual(job_mid["pending_user_text"], "parked across error")

        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "continued")
        state.join_turns(timeout=5.0)
        self.assertIn(cockpit_server.QUOTA_CONTINUE_PROMPT, seen_prompts[2])
        self.assertIn("parked across error", seen_prompts[2])
        self.assertEqual(self.store.get_job_state(self.cid)["pending_user_text"], "")

        # Part 2: Auto-wake hits review_failed -> review-fix runs, then parked
        # user turn replays immediately.
        queue.set_tasks([task("t_err1", READY, 1.0), task("t_rev1", "running", 2.0)])
        self.assertIsNone(state.boss_auto.tick())
        self.store.record_task(self.cid, "t_rev1")
        self.store.record_job_task(self.cid, "t_rev1")

        cockpit_server.start_async_turn(state, self.cid, "parked across review")
        state.join_turns(timeout=5.0)
        resume_at_2 = self.store.get_job_state(self.cid)["resume_at"]
        self.assertEqual(self.store.get_job_state(self.cid)["pending_user_text"],
                         "parked across review")

        orig_run_turn_full = cockpit_server.run_turn_full

        def wrapped_run_turn_full(st, conv, txt, stop=None, finish_board=True):
            res = orig_run_turn_full(st, conv, txt, stop=stop,
                                     finish_board=finish_board)
            if "t_rev1 is ready" in txt:
                res.review_failed = True
                res.review_detail = "missing edge case"
            return res

        cockpit_server.run_turn_full = wrapped_run_turn_full
        self.addCleanup(setattr, cockpit_server, "run_turn_full", orig_run_turn_full)

        queue.set_status("t_rev1", READY)
        self.now[0] = resume_at_2 + 1.0
        self.assertEqual(state.boss_auto.tick(), "t_rev1")
        state.join_turns(timeout=5.0)

        # idx 3: user turn (quota), idx 4: auto-wake (review_failed),
        # idx 5: review-fix continue, idx 6: parked user text replay
        self.assertEqual(len(seen_prompts), 7)
        self.assertIn("parked across review", seen_prompts[3])
        self.assertIn("t_rev1 is ready", seen_prompts[4])
        self.assertIn("missing edge case", seen_prompts[5])
        self.assertIn(cockpit_server.QUOTA_CONTINUE_PROMPT, seen_prompts[6])
        self.assertIn("parked across review", seen_prompts[6])
        job_end = self.store.get_job_state(self.cid)
        self.assertFalse(job_end["needs_continue"])
        self.assertFalse(job_end["review_failed"])
        self.assertEqual(job_end["pending_user_text"], "")
        self.assertFalse(job_end["stuck_paused"])

    def test_finish_boss_auto_turn_runs_after_active_turns_finish_and_unlock(self):
        queue = _TaskDetailQueue([task("t_fin1", "queued", 1.0)])

        def handler(idx, kind, sid, workdir, prompt, out, on_step=None, budget=None):
            return fleet_cockpit_vibe.TurnResult(
                reply="done fin1", stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_AutoScriptedVibe(handler), queue)
        self.assertIsNone(state.boss_auto.tick())
        queue.set_status("t_fin1", READY)

        observed = {}
        orig_finish = cockpit_server.finish_boss_auto_turn

        def spy_finish(st, auto, message, stopped=False, requeue=False):
            observed["active_turn"] = st.active_turns.get(self.cid)
            lock = st.conversation_lock(self.cid)
            acquired = lock.acquire(blocking=False)
            observed["lock_unlocked"] = acquired
            if acquired:
                lock.release()
            return orig_finish(st, auto, message, stopped=stopped, requeue=requeue)

        orig_dispatch = state.queue_dispatcher.maybe_dispatch

        def spy_dispatch(cid):
            observed["in_flight_at_dispatch"] = state.boss_auto.status()["in_flight"]
            return orig_dispatch(cid)

        cockpit_server.finish_boss_auto_turn = spy_finish
        self.addCleanup(setattr, cockpit_server, "finish_boss_auto_turn", orig_finish)
        state.queue_dispatcher.maybe_dispatch = spy_dispatch

        self.assertEqual(state.boss_auto.tick(), "t_fin1")
        state.join_turns(timeout=5.0)

        self.assertIn("active_turn", observed)
        self.assertIsNone(observed["active_turn"])
        self.assertTrue(observed["lock_unlocked"])
        self.assertIs(observed.get("in_flight_at_dispatch"), False)


if __name__ == "__main__":
    unittest.main()
