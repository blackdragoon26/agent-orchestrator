#!/usr/bin/env python3
"""Tests for server-side queued messages, finish-old-job-first continuation,
waiting-for-worker-task handling, and TUI server-backed queue sync."""

import asyncio
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib import error as urlerror
from urllib import request as urlrequest

import cockpit_server
import fleet_cockpit_chat
import fleet_cockpit_client
import fleet_cockpit_store
import fleet_cockpit_vibe
import fleet_tui_model

#: The dashboard needs ``textual`` (and ``rich``) to be importable. Everything
#: here except the chat-screen test is server-side, so a bare checkout without
#: the TUI packages still imports this module and runs the rest; the acceptance
#: run installs Textual and demands it (``FLEET_REQUIRE_TEXTUAL=1``).
try:
    import fleet_tui
except ImportError:  # pragma: no cover - the acceptance run has textual
    fleet_tui = None

from test_fleet_tui import (
    HAVE_TEXTUAL,
    _FakeClient,
    _FakeCockpit,
    _chat_lines,
    _cockpit_conversation,
    _until,
    _widget_plain,
)

#: Both have to hold: ``test_fleet_tui`` knows whether the real package is
#: installed (it stands a stub one in for a bare checkout), and this module's
#: own import above must have worked for the chat-screen test to mean anything.
HAVE_TEXTUAL = bool(HAVE_TEXTUAL) and fleet_tui is not None

#: Set by the acceptance runner: a missing Textual must then fail loudly
#: instead of skipping the chat-screen test.
REQUIRE_TEXTUAL = str(os.environ.get("FLEET_REQUIRE_TEXTUAL", "")).strip().casefold() in (
    "1", "true", "yes")


def _init_git_repo(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    })
    subprocess.run(["git", "init", "-q"], cwd=path, env=env, check=True)
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, env=env, check=True)
    return path


class _ScriptedVibe:
    """Thread-safe scripted Vibe runner for chat engine & server tests."""

    def __init__(self, handler, model="fake-model"):
        self.handler = handler
        self.model = model
        self.provider = "vibe"
        self.turn_timeout = 30.0
        self.calls = []
        self._lock = threading.Lock()

    def _run(self, kind, session_id, repo, prompt, output_dir, on_step=None, budget=None):
        with self._lock:
            idx = len(self.calls)
            self.calls.append((kind, session_id, str(prompt)))
        return self.handler(idx, kind, session_id, repo, prompt, output_dir,
                            on_step=on_step, budget=budget)

    def create(self, session_id, repo, prompt, output_dir, on_step=None, budget=None):
        return self._run("create", session_id, repo, prompt, output_dir,
                         on_step=on_step, budget=budget)

    def resume(self, session_id, repo, prompt, output_dir, on_step=None, budget=None):
        return self._run("resume", session_id, repo, prompt, output_dir,
                         on_step=on_step, budget=budget)


class _FakeQueueActions:
    """In-memory queue actions double for worker task status transitions."""

    def __init__(self):
        self._lock = threading.Lock()
        self.tasks = {}

    def put_task(self, task_id, status="queued", project="alpha",
                 source_conversation="", title=""):
        with self._lock:
            self.tasks[task_id] = {
                "id": task_id,
                "status": status,
                "project": project,
                "source_conversation": source_conversation,
                "title": title or task_id,
                "created": time.time(),
            }

    def set_status(self, task_id, status):
        with self._lock:
            self.tasks[task_id]["status"] = status

    def task(self, task_id, timeout=None):
        with self._lock:
            doc = self.tasks.get(task_id)
            if doc is None:
                raise cockpit_server.QueueRejected(404, "not found")
            return dict(doc)

    def list_tasks(self):
        with self._lock:
            return [dict(doc) for doc in self.tasks.values()]


class TestStoreMessageQueue(unittest.TestCase):
    """Persistent worker1 message queue and job state in CockpitStore."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.now = [1000.0]
        self.store = fleet_cockpit_store.CockpitStore(
            self.tmp / "home", clock=lambda: self.now[0])
        self.store.add_project("alpha", str(self.tmp / "repo"), None, "local")
        self.conv = self.store.create_conversation("alpha", "sid-1")
        self.cid = self.conv["id"]

    def test_fifo_persistence_edit_lease_and_cleanup(self):
        first, q = self.store.enqueue_message(self.cid, "second job")
        second, q = self.store.enqueue_message(self.cid, "third job")
        self.assertEqual([it["text"] for it in q], ["second job", "third job"])

        # Persists cleanly across store reopen with 0600 permissions.
        qfile = Path(self.store.message_queues_path)
        self.assertTrue(qfile.exists())
        self.assertEqual(stat.S_IMODE(qfile.stat().st_mode), 0o600)
        reopened = fleet_cockpit_store.CockpitStore(
            self.tmp / "home", clock=lambda: self.now[0])
        self.assertEqual([it["text"] for it in reopened.list_queued_messages(self.cid)],
                         ["second job", "third job"])

        # Edit pause blocks pop_next_queued_message until saved or lease expires.
        item, q, found = self.store.edit_queued_message(
            self.cid, first["id"], editing=True, lease_seconds=60.0)
        self.assertTrue(found)
        self.assertTrue(item["editing"])
        self.assertIsNone(self.store.pop_next_queued_message(self.cid))

        # Saving edited text clears the pause and allows pop.
        item, q, found = self.store.edit_queued_message(
            self.cid, first["id"], text="second job, updated")
        self.assertTrue(found)
        self.assertFalse(item["editing"])
        popped = self.store.pop_next_queued_message(self.cid)
        self.assertEqual(popped["text"], "second job, updated")

        # Edit lease expiry unblocks a stuck edit if the laptop vanished.
        self.store.edit_queued_message(self.cid, second["id"], editing=True,
                                       lease_seconds=30.0)
        self.assertIsNone(self.store.pop_next_queued_message(self.cid))
        self.now[0] += 35.0
        popped2 = self.store.pop_next_queued_message(self.cid)
        self.assertEqual(popped2["text"], "third job")

        # Delete conversation cleans up queue and job state.
        self.store.enqueue_message(self.cid, "leftover")
        self.store.update_job_state(self.cid, needs_continue=True, resume_at=2500.0)
        self.assertEqual(self.store.get_job_state(self.cid)["resume_at"], 2500.0)
        self.assertIn(self.cid, self.store.conversations_with_pending_work())
        # reset_job_state clears resume_at back to 0.0.
        reset = self.store.reset_job_state(self.cid)
        self.assertEqual(reset["resume_at"], 0.0)
        self.store.update_job_state(self.cid, needs_continue=True)
        self.store.delete_conversation(self.cid)
        self.assertEqual(self.store.list_queued_messages(self.cid), [])
        self.assertFalse(self.store.get_job_state(self.cid)["needs_continue"])
        self.assertEqual(self.store.get_job_state(self.cid)["resume_at"], 0.0)


class TestWorkerWaitingNotStuck(unittest.TestCase):
    """ChatEngine must never treat waiting for a worker task as stuck."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = _init_git_repo(self.tmp / "repo")
        self.store = fleet_cockpit_store.CockpitStore(self.tmp / "home")
        self.store.add_project("alpha", str(self.repo), None, "local")
        self.conv = self.store.create_conversation("alpha", "sid-1")
        self.cid = self.conv["id"]

    def test_empty_chunk_and_wall_clock_do_not_trip_while_worker_running(self):
        now = [100.0]
        waiting = [True]

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx < 3:
                # Simulate time passing while waiting on a long worker task.
                now[0] += 1000.0
                return fleet_cockpit_vibe.TurnResult(
                    reply="", stopped=True,
                    usage={"input_tokens": 10, "output_tokens": 5},
                    stop_reason="turn_limit", steps=0)
            if idx == 3:
                # Worker task just finished: post-wait chunk-limited step must
                # NOT trip runaway_seconds because waited time was subtracted!
                waiting[0] = False
                now[0] += 5.0
                return fleet_cockpit_vibe.TurnResult(
                    reply="checking worker output", stopped=True,
                    usage={"input_tokens": 20, "output_tokens": 10},
                    stop_reason="turn_limit", steps=1)
            return fleet_cockpit_vibe.TurnResult(
                reply="worker finished and verified", stopped=False,
                usage={"input_tokens": 20, "output_tokens": 10},
                stop_reason="", steps=1)

        vibe = _ScriptedVibe(handler)
        engine = fleet_cockpit_chat.ChatEngine(
            store=self.store, vibe=vibe, turns_dir=self.tmp / "turns",
            config=fleet_cockpit_chat.ChatConfig(
                runaway_seconds=60.0, empty_continue_cap=2),
            clock=lambda: now[0],
            worker_waiting=lambda cid: waiting[0],
        )
        run = engine.run(self.cid, "submit and wait")
        self.assertFalse(run.message["stopped"])
        self.assertEqual(run.stop_kind, "")
        self.assertIn("worker finished and verified", run.message["text"])
        self.assertEqual(len(vibe.calls), 5)


class TestServerSideQueueDispatch(unittest.TestCase):
    """End-to-end server-side queue behavior on worker1."""

    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_dir.name)
        self.repo = _init_git_repo(self.tmp / "repo")
        self.store = fleet_cockpit_store.CockpitStore(self.tmp / "home")
        self.store.add_project("alpha", str(self.repo), None, "local")
        self.conv = self.store.create_conversation("alpha", "sid-1")
        self.cid = self.conv["id"]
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
        self._tmp_dir.cleanup()

    @staticmethod
    def _wait(predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            val = predicate()
            if val:
                return val
            time.sleep(0.02)
        return False

    def _make_state(self, vibe, queue_actions=None, code_reviewer=None,
                    chat_config=None, clock=None, quota_cooldown=None):
        state = cockpit_server.CockpitState(
            store=self.store,
            vibe=vibe,
            projects_root=str(self.tmp),
            turns_dir=str(self.tmp / "turns"),
            queue_actions=queue_actions,
            chat_config=chat_config or fleet_cockpit_chat.ChatConfig(),
            code_reviewer=code_reviewer,
            clock=clock,
            quota_cooldown=quota_cooldown,
        )
        self._states.append(state)
        return state

    def test_queued_messages_run_on_worker1_with_no_client_connected(self):
        gate = threading.Event()
        received = []

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            received.append(prompt)
            if idx == 0:
                gate.wait(timeout=5.0)
            return fleet_cockpit_vibe.TurnResult(
                reply="done %d" % idx, stopped=False, usage=None, stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler))
        cockpit_server.start_async_turn(state, self.cid, "job 1")
        self.store.enqueue_message(self.cid, "job 2")
        self.store.enqueue_message(self.cid, "job 3")
        # Release job 1 with no TUI polling at all.
        gate.set()
        self.assertTrue(self._wait(lambda: len(received) == 3))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        self.assertEqual(self.store.list_queued_messages(self.cid), [])
        msgs = self.store.read_messages(self.cid)
        user_msgs = [m["text"] for m in msgs if m["role"] == "user"]
        self.assertEqual(user_msgs, ["job 1", "job 2", "job 3"])

    def test_limit_stop_continues_old_job_before_next_queued_message(self):
        gate = threading.Event()

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
                # Hit empty_continue_cap=1 -> limit stop!
                return fleet_cockpit_vibe.TurnResult(
                    reply="", stopped=True, usage=None, stop_reason="turn_limit", steps=0)
            if idx == 1:
                # Auto-continue of job 1 finishes cleanly.
                return fleet_cockpit_vibe.TurnResult(
                    reply="finished job 1", stopped=False, usage=None, stop_reason="", steps=1)
            return fleet_cockpit_vibe.TurnResult(
                reply="finished job 2", stopped=False, usage=None, stop_reason="", steps=1)

        state = self._make_state(
            _ScriptedVibe(handler),
            chat_config=fleet_cockpit_chat.ChatConfig(empty_continue_cap=1),
        )
        cockpit_server.start_async_turn(state, self.cid, "job 1")
        self.store.enqueue_message(self.cid, "job 2")
        gate.set()

        self.assertTrue(self._wait(
            lambda: len([m for m in self.store.read_messages(self.cid)
                         if m["role"] == "assistant"]) == 3))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        user_msgs = [m["text"] for m in self.store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertEqual(len(user_msgs), 3)
        self.assertEqual(user_msgs[0], "job 1")
        self.assertTrue(user_msgs[1].startswith("[auto]"), user_msgs)
        self.assertIn("Continue", user_msgs[1])
        self.assertEqual(user_msgs[2], "job 2")

    def test_review_failure_continues_old_job_before_next_queued_message(self):
        gate = threading.Event()
        review_calls = []

        def fake_reviewer(repo, before_head, writer_role, project, extra_writers=None):
            review_calls.append(len(review_calls) + 1)
            if len(review_calls) <= 2:
                # Initial review + built-in fix round both fail -> turn ends with review_failed.
                return {"verdict": "reject", "reason": "missing edge case",
                        "reviewer": "claude/opus"}
            return {"verdict": "pass", "reason": "ok", "reviewer": "claude/opus"}

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
                (Path(repo) / "app.py").write_text("x = 2\n", encoding="utf-8")
                return fleet_cockpit_vibe.TurnResult(
                    reply="edited app.py", stopped=False, usage=None, stop_reason="", steps=1)
            if idx == 1:
                # Built-in fix round inside turn 1
                (Path(repo) / "app.py").write_text("x = 3\n", encoding="utf-8")
                return fleet_cockpit_vibe.TurnResult(
                    reply="tried fix 1", stopped=False, usage=None, stop_reason="", steps=1)
            if idx == 2:
                # Auto-continue turn fixes review issue and passes review!
                (Path(repo) / "app.py").write_text("x = 4\n", encoding="utf-8")
                return fleet_cockpit_vibe.TurnResult(
                    reply="fixed review issue", stopped=False, usage=None, stop_reason="", steps=1)
            return fleet_cockpit_vibe.TurnResult(
                reply="did job 2", stopped=False, usage=None, stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler),
                                 code_reviewer=fake_reviewer)
        cockpit_server.start_async_turn(state, self.cid, "job 1 edit")
        self.store.enqueue_message(self.cid, "job 2 next")
        gate.set()

        self.assertTrue(self._wait(
            lambda: len([m for m in self.store.read_messages(self.cid)
                         if m["role"] == "assistant"]) == 3))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        user_msgs = [m["text"] for m in self.store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertEqual(user_msgs[0], "job 1 edit")
        self.assertIn("Code review did not pass", user_msgs[1])
        self.assertEqual(user_msgs[2], "job 2 next")

    def test_waiting_for_worker_task_holds_queue_and_is_not_stuck(self):
        queue_actions = _FakeQueueActions()
        gate = threading.Event()
        spool = Path(self.store.home) / cockpit_server.SUBMIT_SPOOL_NAME

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
                queue_actions.put_task("t_worker1", status="running",
                                       project="alpha",
                                       source_conversation=self.cid,
                                       title="alpha: long build")
                cockpit_server.append_submit_spool_line(str(spool), sid, "t_worker1")
                return fleet_cockpit_vibe.TurnResult(
                    reply="queued worker task", stopped=False, usage=None, stop_reason="", steps=1)
            return fleet_cockpit_vibe.TurnResult(
                reply="handled %s" % prompt[:20], stopped=False,
                usage=None, stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler),
                                 queue_actions=queue_actions)
        state.boss_auto.interval = 60.0
        # Seed boss_auto so transitions after seed fire cleanly.
        state.boss_auto.tick()

        cockpit_server.start_async_turn(state, self.cid, "job 1 with worker")
        self.store.enqueue_message(self.cid, "job 2 queued")
        gate.set()

        # Wait for turn 1 to finish.
        self.assertTrue(self._wait(
            lambda: len([m for m in self.store.read_messages(self.cid)
                         if m["role"] == "assistant"]) == 1))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))

        # Repeated dispatcher ticks while worker is running must wait calmly,
        # never count as stuck, and never dispatch job 2!
        for _ in range(5):
            self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                             "waiting_tasks")
        job_st = self.store.get_job_state(self.cid)
        self.assertEqual(job_st["continue_attempts"], 0)
        self.assertFalse(job_st["stuck_paused"])
        self.assertEqual([it["text"] for it in self.store.list_queued_messages(self.cid)],
                         ["job 2 queued"])

        # Worker finishes -> moves to ready. Queue STILL holds job 2 until
        # BossAutoWatcher wakes the chat to handle ready!
        queue_actions.set_status("t_worker1", "ready")
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                         "waiting_tasks")
        self.assertEqual(len(self.store.list_queued_messages(self.cid)), 1)

        # BossAutoWatcher ticks -> wakes conversation automatically ->
        # once auto wake turn completes, worker1 dispatches job 2 automatically!
        self.assertEqual(state.boss_auto.tick(), "t_worker1")
        self.assertTrue(self._wait(
            lambda: len([m for m in self.store.read_messages(self.cid)
                         if m["role"] == "assistant"]) == 3))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        user_msgs = [m["text"] for m in self.store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertEqual(user_msgs[0], "job 1 with worker")
        self.assertIn("alpha: long build is ready", user_msgs[1])
        self.assertEqual(user_msgs[2], "job 2 queued")
        self.assertEqual(self.store.list_queued_messages(self.cid), [])

    def test_review_pending_task_holds_the_queue_and_never_counts_as_stuck(self):
        """A task waiting for code review is still in flight for this job.

        worker1's queue status for a task that finished its work and waits for
        review is ``review_pending`` (there is no ``awaiting_review``): the next
        queued message must wait for it instead of running over the unreviewed
        work, and the wait must never be taken for a stuck job.
        """
        queue_actions = _FakeQueueActions()
        gate = threading.Event()
        spool = Path(self.store.home) / cockpit_server.SUBMIT_SPOOL_NAME

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
                queue_actions.put_task("t_review1", status="review_pending",
                                       project="alpha",
                                       source_conversation=self.cid,
                                       title="alpha: build")
                cockpit_server.append_submit_spool_line(str(spool), sid, "t_review1")
                return fleet_cockpit_vibe.TurnResult(
                    reply="queued worker task", stopped=False, usage=None,
                    stop_reason="", steps=1)
            return fleet_cockpit_vibe.TurnResult(
                reply="handled %s" % prompt[:20], stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler),
                                 queue_actions=queue_actions)
        state.boss_auto.interval = 60.0
        state.boss_auto.tick()

        cockpit_server.start_async_turn(state, self.cid, "job 1 for review")
        self.store.enqueue_message(self.cid, "job 2 queued")
        gate.set()

        # Wait for turn 1 to finish, leaving its task waiting for review.
        self.assertTrue(self._wait(
            lambda: len([m for m in self.store.read_messages(self.cid)
                         if m["role"] == "assistant"]) == 1))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        self.assertEqual(state.queue_dispatcher.job_status_view(
                             self.cid)["waiting_tasks"],
                         ["t_review1"])
        task_state = cockpit_server.conversation_worker_task_state(state, self.cid)
        self.assertEqual(task_state["in_flight"], ["t_review1"])
        self.assertEqual(task_state["unhandled_actionable"], [])

        # Repeated dispatcher ticks hold job 2 back, calmly.
        for _ in range(5):
            self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                             "waiting_tasks")
        self.assertEqual(
            [it["text"] for it in self.store.list_queued_messages(self.cid)],
            ["job 2 queued"])
        job_st = self.store.get_job_state(self.cid)
        self.assertFalse(job_st["stuck_paused"])
        self.assertEqual(job_st["continue_attempts"], 0)
        self.assertEqual(state.boss_auto.tick(), None)
        self.assertEqual(len(self.store.list_queued_messages(self.cid)), 1)
        self.assertNotIn("job 2 queued",
                         [m["text"] for m in self.store.read_messages(self.cid)])

    def test_http_queue_endpoints_and_client_round_trip(self):
        gate = threading.Event()

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
            return fleet_cockpit_vibe.TurnResult(
                reply="ok %d" % idx, stopped=False, usage=None, stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler))
        token_file = self.tmp / "token"
        token_file.write_text("secret-token\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
        import hashlib
        digest = hashlib.sha256(b"secret-token").hexdigest()
        tokens_json = self.tmp / "tokens.json"
        tokens_json.write_text(json.dumps({"chat": [digest], "actions": []}),
                               encoding="utf-8")
        os.chmod(tokens_json, 0o600)
        token_entries = cockpit_server.load_tokens(str(tokens_json))
        srv = cockpit_server.CockpitHTTPServer(
            ("127.0.0.1", 0), cockpit_server.Handler, state,
            token_entries, client_timeout=10.0, request_deadline=30.0)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        client = fleet_cockpit_client.CockpitClient(
            "http://127.0.0.1:%d" % srv.server_address[1], str(token_file))
        # Start turn 1 so chat is busy.
        client.send_message(self.cid, "turn 1", async_=True)
        r1 = client.enqueue_message(self.cid, "queued A", client_id="cid-a")
        # Retrying the same client_id after a timeout is idempotent (no duplicate).
        r1_dup = client.enqueue_message(self.cid, "queued A", client_id="cid-a")
        self.assertEqual(r1_dup["item"]["id"], r1["item"]["id"])
        self.assertEqual(len(r1_dup["queued_messages"]), 1)
        r2 = client.enqueue_message(self.cid, "queued B", client_id="cid-b")
        self.assertEqual([it["text"] for it in r2["queued_messages"]],
                         ["queued A", "queued B"])

        # GET conversation returns queued_messages + job_state.
        conv_doc = client.get_conversation(self.cid)
        self.assertEqual([it["text"] for it in conv_doc["queued_messages"]],
                         ["queued A", "queued B"])
        self.assertTrue(conv_doc["job_state"]["busy"])

        # Pause item A for editing, then let turn 1 finish -> item A stays held!
        aid = r1["item"]["id"]
        bid = r2["item"]["id"]
        client.edit_queued_message(self.cid, aid, editing=True)
        gate.set()
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        time.sleep(0.1)
        self.assertEqual(len(client.get_conversation(self.cid)["queued_messages"]), 2)

        # Cancel item B while A is being edited.
        c_res = client.cancel_queued_message(self.cid, bid)
        self.assertEqual([it["id"] for it in c_res["queued_messages"]], [aid])

        # Save item A with edited text -> worker1 immediately dispatches it!
        client.edit_queued_message(self.cid, aid, text="queued A edited", editing=False)
        self.assertTrue(self._wait(
            lambda: len(client.get_conversation(self.cid)["messages"]) == 4))
        user_msgs = [m["text"] for m in client.get_conversation(self.cid)["messages"]
                     if m["role"] == "user"]
        self.assertEqual(user_msgs, ["turn 1", "queued A edited"])

    def test_repeated_limit_failure_pauses_instead_of_firing_next_queued(self):
        gate = threading.Event()

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
            return fleet_cockpit_vibe.TurnResult(
                reply="", stopped=True, usage=None, stop_reason="turn_limit", steps=0)

        state = self._make_state(
            _ScriptedVibe(handler),
            chat_config=fleet_cockpit_chat.ChatConfig(empty_continue_cap=1),
        )
        state.queue_dispatcher.max_auto_continues = 2
        cockpit_server.start_async_turn(state, self.cid, "broken job 1")
        self.store.enqueue_message(self.cid, "job 2 must wait")
        gate.set()

        self.assertTrue(self._wait(
            lambda: self.store.get_job_state(self.cid)["stuck_paused"]))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        # Job 2 is STILL queued and never ran over the unfinished job.
        self.assertEqual([it["text"] for it in self.store.list_queued_messages(self.cid)],
                         ["job 2 must wait"])
        user_msgs = [m["text"] for m in self.store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertEqual(len(user_msgs), 3)  # initial + 2 auto-continues
        self.assertNotIn("job 2 must wait", user_msgs)

    def test_auto_wake_hitting_limit_continues_and_does_not_deadlock(self):
        queue_actions = _FakeQueueActions()
        gate = threading.Event()
        spool = Path(self.store.home) / cockpit_server.SUBMIT_SPOOL_NAME

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
                queue_actions.put_task("t_w2", status="running", project="alpha",
                                       source_conversation=self.cid, title="alpha: build")
                cockpit_server.append_submit_spool_line(str(spool), sid, "t_w2")
                return fleet_cockpit_vibe.TurnResult(
                    reply="submitted t_w2", stopped=False, usage=None,
                    stop_reason="", steps=1)
            if idx == 1:
                # Auto-wake turn hits a limit -> must auto-continue, never deadlock!
                return fleet_cockpit_vibe.TurnResult(
                    reply="", stopped=True, usage=None,
                    stop_reason="turn_limit", steps=0)
            return fleet_cockpit_vibe.TurnResult(
                reply="done %d" % idx, stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(
            _ScriptedVibe(handler),
            queue_actions=queue_actions,
            chat_config=fleet_cockpit_chat.ChatConfig(empty_continue_cap=1),
        )
        state.boss_auto.interval = 60.0
        state.boss_auto.tick()
        cockpit_server.start_async_turn(state, self.cid, "job 1")
        self.store.enqueue_message(self.cid, "job 2")
        gate.set()
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))

        queue_actions.set_status("t_w2", "ready")
        self.assertEqual(state.boss_auto.tick(), "t_w2")
        # Auto-wake hits limit -> immediately auto-continues -> finishes -> dispatches job 2!
        self.assertTrue(self._wait(
            lambda: len([m for m in self.store.read_messages(self.cid)
                         if m["role"] == "assistant"]) == 4))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        user_msgs = [m["text"] for m in self.store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertEqual(user_msgs[0], "job 1")
        self.assertIn("alpha: build is ready", user_msgs[1])
        self.assertIn("Continue", user_msgs[2])
        self.assertEqual(user_msgs[3], "job 2")
        self.assertEqual(self.store.list_queued_messages(self.cid), [])

    def test_failed_turn_pauses_queue_instead_of_burning_through_messages(self):
        gate = threading.Event()

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                gate.wait(timeout=5.0)
            raise fleet_cockpit_vibe.VibeFailure("vibe output unreadable")

        state = self._make_state(_ScriptedVibe(handler))
        cockpit_server.start_async_turn(state, self.cid, "job 1")
        self.store.enqueue_message(self.cid, "job 2")
        self.store.enqueue_message(self.cid, "job 3")
        gate.set()

        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        self.assertTrue(self._wait(
            lambda: self.store.get_job_state(self.cid)["stuck_paused"]))
        # Periodic ticks must NOT burn through job 2 or job 3 after a failure.
        self.assertEqual(state.queue_dispatcher.tick(), [])
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "paused")
        self.assertEqual([it["text"] for it in self.store.list_queued_messages(self.cid)],
                         ["job 2", "job 3"])

    def test_repeated_quota_hits_never_stuck_and_avoid_transcript_spam(self):
        now = [1714521600.0]
        calls = [0]

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            calls[0] += 1
            # Hits 1..4 fail with quota; hit 5 succeeds; hit 6 fails with quota again.
            if calls[0] <= 4 or calls[0] == 6:
                raise fleet_cockpit_vibe.ProviderUnavailableError(
                    "vibe", "quota exhausted", raw="resets in 5m")
            return fleet_cockpit_vibe.TurnResult(
                reply="clean reply %d" % calls[0], stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler), clock=lambda: now[0])
        cockpit_server.start_async_turn(state, self.cid, "job 1")
        self.store.enqueue_message(self.cid, "job 2")
        state.join_turns(timeout=5.0)

        # Hit 1..4: repeated quota hits past max_auto_continues (3)!
        for expected_call in range(1, 5):
            self.assertEqual(calls[0], expected_call)
            job = self.store.get_job_state(self.cid)
            self.assertFalse(job["stuck_paused"])
            self.assertEqual(job["continue_attempts"], 0)
            self.assertTrue(job["needs_continue"])
            self.assertEqual(job["continue_reason"], "quota")
            self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                             "waiting_reset")
            # Queued job 2 stays untouched during quota waits.
            self.assertEqual([it["text"] for it in self.store.list_queued_messages(self.cid)],
                             ["job 2"])
            # Advance past resume_at and let dispatcher resume.
            now[0] = job["resume_at"] + 1.0
            if expected_call < 4:
                self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                                 "continued")
                state.join_turns(timeout=5.0)

        # Across all 4 quota hits: pause note posted ONCE, failure note ONCE,
        # and no duplicate [auto] continue user rows!
        msgs_before_clean = self.store.read_messages(self.cid)
        pause_notes = [m for m in msgs_before_clean if m["role"] == "system"]
        fail_notes = [m for m in msgs_before_clean
                      if m["role"] == "assistant" and m.get("stopped")]
        auto_users = [m for m in msgs_before_clean
                      if m["role"] == "user" and m["text"].startswith("[auto]")]
        self.assertEqual(len(pause_notes), 1)
        self.assertEqual(len(fail_notes), 1)
        self.assertEqual(len(auto_users), 1)

        # Hit 5 succeeds cleanly (clearing resume_at=0.0), then dispatches job 2
        # which hits quota (hit 6) -> posts a FRESH pause note!
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "continued")
        state.join_turns(timeout=5.0)
        self.assertEqual(calls[0], 6)
        msgs_after = self.store.read_messages(self.cid)
        self.assertEqual(len([m for m in msgs_after if m["role"] == "system"]), 2)
        self.assertEqual(len([m for m in msgs_after
                              if m["role"] == "assistant" and m.get("stopped")]), 2)
        self.assertEqual(self.store.list_queued_messages(self.cid), [])

    def test_ctrl_x_stop_racing_provider_unavailable_stays_stopped(self):
        started = threading.Event()
        release = threading.Event()

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            started.set()
            release.wait(timeout=5.0)
            raise fleet_cockpit_vibe.ProviderUnavailableError(
                "vibe", "quota exceeded", raw="resets in 30m")

        state = self._make_state(_ScriptedVibe(handler))
        cockpit_server.start_async_turn(state, self.cid, "stop me")
        self.assertTrue(started.wait(timeout=5.0))
        # Human presses ctrl+x right before ProviderUnavailableError surfaces.
        self.assertTrue(state.request_stop(self.cid))
        release.set()
        state.join_turns(timeout=5.0)

        job = self.store.get_job_state(self.cid)
        self.assertEqual(job["resume_at"], 0.0)
        self.assertFalse(job["needs_continue"])
        self.assertFalse(job["stuck_paused"])
        msgs = self.store.read_messages(self.cid)
        assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
        self.assertEqual(len(assistant_msgs), 1)
        self.assertIs(assistant_msgs[0]["stopped"], True)
        self.assertEqual([m for m in msgs if m["role"] == "system"], [])

    def test_user_stop_during_review_failure_does_not_auto_continue(self):
        state = self._make_state(_ScriptedVibe(lambda *a, **kw: None))
        fake_run = fleet_cockpit_chat.TurnRun(
            {"role": "assistant", "text": "stopped", "stopped": True},
            ["sid-1"], 1, 1, 0,
            stop_kind="user_stop", review_failed=True,
            review_detail="rejected during stop",
        )
        cockpit_server._record_turn_job_outcome(
            state, self.cid, fake_run, failed=False, stopped=True)
        st = self.store.get_job_state(self.cid)
        self.assertFalse(st["needs_continue"])
        self.assertFalse(st["review_failed"])

    def test_muted_or_capped_auto_boss_pauses_instead_of_deadlocking_queue(self):
        queue_actions = _FakeQueueActions()
        queue_actions.put_task("t_cap1", status="ready", project="alpha",
                               source_conversation=self.cid, title="alpha: build")
        state = self._make_state(_ScriptedVibe(lambda *a, **kw: None),
                                 queue_actions=queue_actions)
        self.store.record_task(self.cid, "t_cap1")
        self.store.record_job_task(self.cid, "t_cap1")
        self.store.enqueue_message(self.cid, "next job")
        # Mute auto-boss so it will never wake for t_cap1.
        state.boss_auto.interval = 60.0
        state.boss_auto.set_quiet(True)
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "paused")
        view = state.queue_dispatcher.job_status_view(self.cid)
        self.assertTrue(view["stuck_paused"])
        self.assertFalse(view["busy"])  # user can step in immediately!
        self.assertEqual([it["text"] for it in self.store.list_queued_messages(self.cid)],
                         ["next job"])

    def test_a_spent_daily_cap_pauses_until_midnight_preserves_continue_and_resumes_next_day(self):
        now = [1714564800.0]  # 2024-05-01 midday
        queue_actions = _FakeQueueActions()
        queue_actions.put_task("t_cap2", status="ready", project="alpha",
                               source_conversation=self.cid, title="alpha: build")
        received = []

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            received.append(prompt)
            return fleet_cockpit_vibe.TurnResult(
                reply="done %d" % idx, stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler),
                                 queue_actions=queue_actions,
                                 clock=lambda: now[0])
        self.store.record_task(self.cid, "t_cap2")
        self.store.record_job_task(self.cid, "t_cap2")
        self.store.update_job_state(self.cid, needs_continue=True,
                                    continue_reason="quota")
        self.store.enqueue_message(self.cid, "next job")
        watcher = state.boss_auto
        watcher.interval = 60.0
        watcher.daily_cap = 1
        watcher.set_quiet(False)
        watcher.store.update_boss_auto(day=watcher._today(), daily_count=1)
        self.assertTrue(watcher.enabled())

        expected_midnight = cockpit_server._next_local_midnight(now[0])
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                         "waiting_reset")
        job = self.store.get_job_state(self.cid)
        self.assertFalse(job["stuck_paused"])
        self.assertAlmostEqual(job["resume_at"], expected_midnight, delta=1.0)
        # Preserves pre-existing needs_continue / continue_reason!
        self.assertTrue(job["needs_continue"])
        self.assertEqual(job["continue_reason"], "quota")
        view = state.queue_dispatcher.job_status_view(self.cid)
        self.assertFalse(view["stuck_paused"])
        self.assertFalse(view["busy"])  # the user can step in immediately
        self.assertAlmostEqual(view["resume_at"], expected_midnight, delta=1.0)
        self.assertEqual([it["text"] for it in self.store.list_queued_messages(self.cid)],
                         ["next job"])
        # Note posted ONCE even across repeated ticks before midnight.
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                         "waiting_reset")
        notes = [m["text"] for m in self.store.read_messages(self.cid)
                 if m["role"] == "system"]
        self.assertEqual(len(notes), 1)
        self.assertIn(cockpit_server.BOSS_AUTO_CAP_PAUSE_REASON, notes[0])

        # Advance past midnight -> auto-wake runs next day, then parked continue
        # resumes, then queued "next job" runs automatically!
        now[0] = expected_midnight + 1.0
        state.queue_dispatcher.auto_nudge_boss = True
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                         "waiting_tasks")
        state.join_turns(timeout=5.0)
        self.assertEqual(len(received), 3)
        self.assertIn("alpha: build is ready", received[0])
        self.assertEqual(received[1], cockpit_server.QUOTA_CONTINUE_PROMPT)
        self.assertEqual(received[2], "next job")
        self.assertEqual(self.store.list_queued_messages(self.cid), [])
        self.assertEqual(self.store.get_job_state(self.cid)["resume_at"], 0.0)

    def test_human_queue_message_during_quota_and_daily_cap_pause_starts_immediately(self):
        now = [1714564800.0]
        queue_actions = _FakeQueueActions()
        received = []

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            received.append(prompt)
            return fleet_cockpit_vibe.TurnResult(
                reply="handled %s" % prompt, stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler),
                                 queue_actions=queue_actions,
                                 clock=lambda: now[0])
        token_file = self.tmp / "token-stepin"
        token_file.write_text("secret-stepin\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
        import hashlib
        digest = hashlib.sha256(b"secret-stepin").hexdigest()
        tokens_json = self.tmp / "tokens-stepin.json"
        tokens_json.write_text(json.dumps({"chat": [digest], "actions": []}),
                               encoding="utf-8")
        os.chmod(tokens_json, 0o600)
        srv = cockpit_server.CockpitHTTPServer(
            ("127.0.0.1", 0), cockpit_server.Handler, state,
            cockpit_server.load_tokens(str(tokens_json)),
            client_timeout=10.0, request_deadline=30.0)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(srv_thread.join, 5.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        client = fleet_cockpit_client.CockpitClient(
            "http://127.0.0.1:%d" % srv.server_address[1], str(token_file))

        # Case 1: Human posts via /queue during a quota pause.
        self.store.update_job_state(
            self.cid,
            resume_at=now[0] + 1800.0,
            needs_continue=True,
            continue_reason="quota",
        )
        res1 = client.enqueue_message(self.cid, "human override quota")
        self.assertTrue(res1["started"])
        self.assertIsNotNone(res1["turn"])
        state.join_turns(timeout=5.0)
        self.assertEqual(self.store.get_job_state(self.cid)["resume_at"], 0.0)
        self.assertIn("human override quota", received[-1])
        self.assertEqual(self.store.list_queued_messages(self.cid), [])

        # Case 2: Human posts via /queue during a daily-cap pause WITH an
        # unhandled ready worker task and spent daily cap!
        queue_actions.put_task("t_cap_step", status="ready", project="alpha",
                               source_conversation=self.cid, title="alpha: ready")
        self.store.record_task(self.cid, "t_cap_step")
        self.store.record_job_task(self.cid, "t_cap_step")
        watcher = state.boss_auto
        watcher.interval = 60.0
        watcher.daily_cap = 1
        watcher.set_quiet(False)
        watcher.store.update_boss_auto(day=watcher._today(), daily_count=1)
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                         "waiting_reset")
        notes_before = len([m for m in self.store.read_messages(self.cid)
                            if m["role"] == "system"])
        self.assertGreater(self.store.get_job_state(self.cid)["resume_at"], now[0])

        res2 = client.enqueue_message(self.cid, "human override daily cap")
        self.assertTrue(res2["started"])
        self.assertIsNotNone(res2["turn"])
        state.join_turns(timeout=5.0)
        # Cleared resume_at, ran immediately, did NOT re-pause or duplicate note!
        job2 = self.store.get_job_state(self.cid)
        self.assertEqual(job2["resume_at"], 0.0)
        self.assertFalse(job2["stuck_paused"])
        self.assertIn("human override daily cap", received[-1])
        notes_after = len([m for m in self.store.read_messages(self.cid)
                           if m["role"] == "system"])
        self.assertEqual(notes_after, notes_before)

    def test_disabled_auto_boss_pauses_instead_of_deadlocking_queue(self):
        queue_actions = _FakeQueueActions()
        queue_actions.put_task("t_off1", status="ready", project="alpha",
                               source_conversation=self.cid, title="alpha: build")
        state = self._make_state(_ScriptedVibe(lambda *a, **kw: None),
                                 queue_actions=queue_actions)
        # boss_auto.interval defaults to 0.0 (disabled).
        self.assertFalse(state.boss_auto.enabled())
        self.store.record_task(self.cid, "t_off1")
        self.store.record_job_task(self.cid, "t_off1")
        self.store.enqueue_message(self.cid, "next job")
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "paused")
        view = state.queue_dispatcher.job_status_view(self.cid)
        self.assertTrue(view["stuck_paused"])
        self.assertFalse(view["busy"])

    def test_restart_mid_turn_continues_interrupted_job_before_next_queued(self):
        received = []

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            received.append(prompt)
            return fleet_cockpit_vibe.TurnResult(
                reply="finished %d" % idx, stopped=False, usage=None,
                stop_reason="", steps=1)

        # Simulate a server restart mid-turn: turn_in_progress=True is persisted
        # on disk, active_turns is empty, and job 2 is waiting in the queue.
        self.store.update_job_state(self.cid, turn_in_progress=True)
        self.store.enqueue_message(self.cid, "job 2 after restart")
        restarted_store = fleet_cockpit_store.CockpitStore(self.tmp / "home")
        state = cockpit_server.CockpitState(
            store=restarted_store,
            vibe=_ScriptedVibe(handler),
            projects_root=str(self.tmp),
            turns_dir=str(self.tmp / "turns"),
            chat_config=fleet_cockpit_chat.ChatConfig(),
        )
        self._states.append(state)
        # First dispatch continues the interrupted job instead of popping job 2!
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "continued")
        self.assertTrue(self._wait(lambda: len(received) == 2))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        user_msgs = [m["text"] for m in restarted_store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertIn("interrupted by a server restart", user_msgs[0])
        self.assertEqual(user_msgs[1], "job 2 after restart")
        self.assertEqual(restarted_store.list_queued_messages(self.cid), [])

    def test_a_waiting_activation_never_holds_queued_messages_back(self):
        marker = {"sha": "c7dfa7312b9e", "state": "waiting",
                  "updated": time.time(), "waiting_for": ["worker1"]}
        swap_started = threading.Event()

        def handler(idx, kind, sid, repo, prompt, out, on_step=None, budget=None):
            if idx == 0:
                # The swap begins while this very turn is still running, so the
                # turn's own post-turn dispatch (which runs after the turn is
                # marked finished, and only then reads the activation marker)
                # can never race the enqueue and swallow the held message.
                marker["state"] = "in-flight"
                self.store.enqueue_message(self.cid, "held while swapping")
                swap_started.set()
            return fleet_cockpit_vibe.TurnResult(
                reply="ran the queued job", stopped=False, usage=None,
                stop_reason="", steps=1)

        state = self._make_state(_ScriptedVibe(handler))

        def preflight():
            raise cockpit_server.AdminError(502, "the queue is not configured")

        state.admin_executor = SimpleNamespace(
            activation_marker=lambda: dict(marker),
            ops=SimpleNamespace(preflight=preflight))
        # a merely waiting marker names the runner it waits for, and is not
        # an update in progress
        view = state.queue_dispatcher.job_status_view(self.cid)
        self.assertEqual(view["activation_waiting_for"], ["worker1"])
        self.assertFalse(view["updating"])
        # it holds no queued message back: the chat runs it at once
        self.store.enqueue_message(self.cid, "run after the update")
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid),
                         "dispatched")
        self.assertTrue(swap_started.wait(timeout=5.0))
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        self.assertIn("run after the update",
                      [m["text"] for m in self.store.read_messages(self.cid)])
        # an in-flight activation still holds them, calmly
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "busy")
        self.assertEqual([item["text"] for item in
                          self.store.list_queued_messages(self.cid)],
                         ["held while swapping"])
        # and so does the drain
        marker["state"] = "applied"
        state.set_activation_draining(True, sha=marker["sha"])
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "busy")
        self.assertEqual(state.queue_dispatcher.job_status_view(
            self.cid)["activation_waiting_for"], [])

    def test_step_in_message_preserves_in_flight_tracked_worker_tasks(self):
        queue_actions = _FakeQueueActions()
        queue_actions.put_task("t_live1", status="running", project="alpha",
                               source_conversation=self.cid, title="alpha: live")
        state = self._make_state(
            _ScriptedVibe(lambda *a, **kw: fleet_cockpit_vibe.TurnResult(
                reply="stepped in", stopped=False, usage=None, stop_reason="", steps=1)),
            queue_actions=queue_actions,
        )
        self.store.record_task(self.cid, "t_live1")
        self.store.record_job_task(self.cid, "t_live1")
        self.store.update_job_state(self.cid, stuck_paused=True, stuck_reason="outage")
        cockpit_server.start_async_turn(state, self.cid, "user step-in")
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        # t_live1 is still tracked because it was in-flight when user stepped in!
        self.assertIn("t_live1", self.store.get_job_state(self.cid)["tracked_tasks"])
        self.assertTrue(cockpit_server.conversation_has_active_worker_tasks(state, self.cid))

        # Step-in during a transient queue outage fails safe and keeps all tracked tasks!
        orig_task = queue_actions.task
        def unreachable_task(tid, timeout=None):
            raise cockpit_server.QueueUnreachable("queue down")
        queue_actions.task = unreachable_task
        try:
            cockpit_server.start_async_turn(state, self.cid, "step-in during outage")
            self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        finally:
            queue_actions.task = orig_task
        self.assertIn("t_live1", self.store.get_job_state(self.cid)["tracked_tasks"])

    def test_already_seen_auto_boss_task_does_not_deadlock_queue(self):
        queue_actions = _FakeQueueActions()
        queue_actions.put_task("t_seen1", status="ready", project="alpha",
                               source_conversation=self.cid, title="alpha: build")
        state = self._make_state(
            _ScriptedVibe(lambda *a, **kw: fleet_cockpit_vibe.TurnResult(
                reply="ran next", stopped=False, usage=None, stop_reason="", steps=1)),
            queue_actions=queue_actions,
        )
        # Seed boss_auto while t_seen1 is already ready -> watcher recorded seen[t_seen1]=ready.
        state.boss_auto.tick()
        self.store.record_task(self.cid, "t_seen1")
        self.store.record_job_task(self.cid, "t_seen1")
        self.store.enqueue_message(self.cid, "next job after seen")
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "dispatched")
        self.assertTrue(self._wait(lambda: state.active_turns.get(self.cid) is None))
        user_msgs = [m["text"] for m in self.store.read_messages(self.cid)
                     if m["role"] == "user"]
        self.assertEqual(user_msgs, ["next job after seen"])
        # Settled tracked_tasks are pruned so idle conversations drop off ticks.
        self.assertEqual(self.store.get_job_state(self.cid)["tracked_tasks"], [])
        self.assertNotIn(self.cid, self.store.conversations_with_pending_work())


class _ServerQueueCockpit(_FakeCockpit):
    """Fake cockpit exposing worker1's server-side /queue endpoints."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.server_queues = {}
        self.job_states = {}
        self._seq = 0

    def get_conversation(self, conversation_id):
        doc = super().get_conversation(conversation_id)
        cid = str(conversation_id)
        doc["queued_messages"] = [dict(it) for it in self.server_queues.get(cid, [])]
        doc["job_state"] = dict(self.job_states.get(cid, {
            "waiting_tasks": [], "needs_continue": False,
            "continue_reason": "", "stuck_paused": False,
            "stuck_reason": "", "busy": bool(doc.get("turn")),
        }))
        return doc

    def enqueue_message(self, conversation_id, text, front=False):
        self.calls.append(("enqueue_message", (str(conversation_id), text, bool(front))))
        cid = str(conversation_id)
        self._seq += 1
        item = {"id": "mq_%d" % self._seq, "text": str(text),
                "created_at": self.now, "editing": False}
        q = self.server_queues.setdefault(cid, [])
        if front:
            q.insert(0, item)
        else:
            q.append(item)
        return {"item": dict(item), "queued_messages": [dict(x) for x in q],
                "started": False, "turn": None}

    def edit_queued_message(self, conversation_id, item_id, text=None, editing=None):
        self.calls.append(("edit_queued_message",
                           (str(conversation_id), item_id, text, editing)))
        cid = str(conversation_id)
        q = self.server_queues.setdefault(cid, [])
        for idx, it in enumerate(q):
            if it["id"] == item_id:
                if text is not None:
                    if not str(text).strip():
                        q.pop(idx)
                        return {"item": None, "queued_messages": [dict(x) for x in q]}
                    it["text"] = str(text).strip()
                    it["editing"] = False
                if editing is not None:
                    it["editing"] = bool(editing)
                return {"item": dict(it), "queued_messages": [dict(x) for x in q]}
        raise fleet_cockpit_client.CockpitError(404, "queued message not found")

    def cancel_queued_message(self, conversation_id, item_id):
        self.calls.append(("cancel_queued_message", (str(conversation_id), item_id)))
        cid = str(conversation_id)
        q = self.server_queues.setdefault(cid, [])
        for idx, it in enumerate(q):
            if it["id"] == item_id:
                removed = q.pop(idx)
                return {"removed": dict(removed), "queued_messages": [dict(x) for x in q]}
        raise fleet_cockpit_client.CockpitError(404, "queued message not found")


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestTuiServerBackedQueue(unittest.TestCase):
    """TUI ChatScreen renders, edits, cancels, and never double-dispatches worker1's queue."""

    NOW = 2000.0

    def test_tui_shows_edits_and_cancels_server_queue_without_local_dispatch(self):
        async def _run():
            cockpit = _ServerQueueCockpit(now=self.NOW)
            conv = _cockpit_conversation("c1", "alpha", "chat c1", 30.0)
            cockpit.add_conversation(conv, messages=[])
            # Pre-seed worker1's queue as if queued from another session / before Mac slept.
            cockpit.server_queues["c1"] = [
                {"id": "mq_pre1", "text": "from worker1", "created_at": self.NOW, "editing": False},
            ]
            cockpit.job_states["c1"] = {
                "waiting_tasks": ["t_build1"], "needs_continue": False,
                "continue_reason": "", "stuck_paused": False,
                "stuck_reason": "", "busy": True,
            }
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: self.NOW,
                cockpit_client=cockpit,
            )
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(
                    conversation=conv, vibe_home="/tmp",
                    agent_clock=lambda: self.NOW, queues=app._chat_queues)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                # Pre-existing worker1 queued item is visible immediately!
                self.assertTrue(await _until(
                    pilot, lambda: len(screen._queue) == 1
                    and screen._queue[0]["text"] == "from worker1"))
                heading = _widget_plain(
                    screen.query_one("#chat-queue .chat-queued-heading"))
                self.assertIn("waiting for worker task", heading)
                # TUI must NOT call send_message locally for worker1's queue!
                await pilot.pause(0.15)
                self.assertEqual(cockpit.calls_of("send_message"), [])

                # Typing a new message while waiting for worker task queues on worker1.
                await screen._send("second on worker1")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("enqueue_message")) == 1))
                self.assertEqual(len(screen._queue), 2)

                # Edit first message -> sends editing=True and renews lease periodically.
                screen._edit_lease_interval = 0.05
                await pilot.press("ctrl+o")
                self.assertTrue(await _until(
                    pilot, lambda: sum(
                        1 for c in cockpit.calls_of("edit_queued_message")
                        if c[1][3] is True) >= 2))
                # If saving hits a 5xx error, editor & edited text stay open for retry.
                orig_edit = cockpit.edit_queued_message
                def fail_save(cid, item_id, text=None, editing=None):
                    if text is not None:
                        raise fleet_cockpit_client.CockpitError(500, "temporary error")
                    return orig_edit(cid, item_id, text=text, editing=editing)
                cockpit.edit_queued_message = fail_save
                try:
                    screen.query_one("#chat-input").text = "from worker1 edited"
                    await pilot.press("enter")
                    self.assertTrue(await _until(
                        pilot, lambda: "temporary error" in screen._chat_status_text))
                    self.assertEqual(screen._queue_edit_id, "mq_pre1")
                    self.assertEqual(screen.query_one("#chat-input").text, "from worker1 edited")
                    self.assertIsNotNone(screen._edit_lease_timer)
                finally:
                    cockpit.edit_queued_message = orig_edit
                # Retrying Enter once server recovers saves and closes editor cleanly.
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: cockpit.server_queues["c1"][0]["text"] == "from worker1 edited"
                    and screen._queue_edit_id is None))
                self.assertIsNone(screen._edit_lease_timer)

                # Cancel second message -> calls cancel_queued_message on worker1.
                buttons = list(screen.query("#chat-queue .chat-queued-cancel"))
                await pilot.click(buttons[1])
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("cancel_queued_message")) == 1))
                self.assertEqual(len(cockpit.server_queues["c1"]), 1)

                # Non-disconnect error during reconnect flush restores text instead of dropping.
                def fail_enqueue(*args, **kwargs):
                    raise fleet_cockpit_client.CockpitError(400, "message queue is full")
                orig_enqueue = cockpit.enqueue_message
                cockpit.enqueue_message = fail_enqueue
                try:
                    screen._queue.append({"id": "local_9", "text": "keep my message", "front": False, "editing": False})
                    await screen._flush_pending_server_enqueues()
                finally:
                    cockpit.enqueue_message = orig_enqueue
                self.assertEqual(screen.query_one("#chat-input").text, "keep my message")
                self.assertIn("could not queue message", screen._chat_status_text)

                # When the user already has a draft in the input box, a refused flush
                # keeps the item in self._queue instead of dropping it.
                screen.query_one("#chat-input").text = "existing draft"
                cockpit.enqueue_message = fail_enqueue
                try:
                    screen._queue.append({"id": "local_9b", "text": "do not drop me", "front": False, "editing": False})
                    await screen._flush_pending_server_enqueues()
                finally:
                    cockpit.enqueue_message = orig_enqueue
                self.assertEqual(screen.query_one("#chat-input").text, "existing draft")
                self.assertTrue(any(it.get("text") == "do not drop me" for it in screen._queue))
                screen._queue[:] = [it for it in screen._queue if it.get("id") != "local_9b"]
                screen.query_one("#chat-input").text = ""

                # Offline-buffered local_ item stays in app-owned queue across edit & reconnect,
                # sends the edited text, and attaches the immediately started turn.
                cockpit.server_queues["c1"] = []
                cockpit.job_states["c1"] = {
                    "waiting_tasks": [], "needs_continue": False,
                    "continue_reason": "", "stuck_paused": False,
                    "stuck_reason": "", "busy": False,
                }
                def start_on_enqueue(cid, text, front=False):
                    cockpit.calls.append(("enqueue_message", (str(cid), text, bool(front))))
                    cockpit.turns[str(cid)] = {
                        "gate": threading.Event(), "step": 1, "text": text,
                        "started_at": self.NOW,
                    }
                    cockpit.messages[str(cid)].append({"role": "user", "text": text, "ts": self.NOW})
                    return {"item": {"id": "mq_live", "text": text, "editing": False},
                            "queued_messages": [], "started": True,
                            "turn": cockpit.turn_view(str(cid))}
                cockpit.enqueue_message = start_on_enqueue
                try:
                    screen._stop_polling()
                    self.assertTrue(await _until(pilot, lambda: not screen._polling))
                    screen._buffer_server_enqueue("offline draft", front=True)
                    local_id = screen._local_pending_items()[0]["id"]
                    screen._begin_queue_edit(local_id)
                    screen._save_queue_edit("sent after reconnect edited")
                    # Still persisted in app-owned app._chat_queues["c1"]!
                    self.assertTrue(any(it.get("text") == "sent after reconnect edited"
                                        for it in app._chat_queues["c1"]))
                    await screen._reconnect_once()
                finally:
                    cockpit.enqueue_message = orig_enqueue
                self.assertTrue(screen._turn_running())
                self.assertIsNotNone(screen._poll_timer)
                self.assertTrue(await _until(
                    pilot, lambda: any("sent after reconnect edited" in line
                                       for line in _chat_lines(app))))

        asyncio.run(_run())


class TextualRequirementTest(unittest.TestCase):
    """With ``FLEET_REQUIRE_TEXTUAL=1`` a missing Textual must fail, not skip."""

    def test_textual_is_available_when_the_run_demands_it(self):
        if not REQUIRE_TEXTUAL:
            return
        self.assertTrue(
            HAVE_TEXTUAL,
            "the run requires Textual (FLEET_REQUIRE_TEXTUAL=%r) but the "
            "package is missing: run the suite with "
            "$HOME/.local/share/fleet-tui-venv/bin/python"
            % os.environ.get("FLEET_REQUIRE_TEXTUAL"))


if __name__ == "__main__":
    unittest.main()
