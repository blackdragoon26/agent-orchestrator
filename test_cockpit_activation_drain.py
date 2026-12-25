"""The activation drain: a fleet update never cuts a live chat off.

Three places have to agree for that to be true, so all three are tested here:
the in-process wait before anything is paused or swapped, the detached helper's
own wait before it restarts the cockpit under the turn that asked for the
activation, and the note the restarted cockpit leaves in every chat the drain
refused. Every poll and timeout is a fraction of a second: what is asserted is
the order and the outcome, never a real service or a real socket.
"""

import ast
import base64
import contextlib
import io
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import cockpit_server
import fleet_cockpit_admin as admin
from fleet_cockpit_admin import ConfirmBoard
from fleet_cockpit_chat import TurnBoard
from fleet_cockpit_store import CockpitStore

SHA = "c7dfa7312b9e4f6a8d5c3b1e0f9a8b7c6d5e4f3a"
SHORT = SHA[:7]
#: The commit the vivobook tree runs before the activation swaps it, and the
#: one a failed health check has to put back.
PREV = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"
PREV_SHORT = PREV[:7]
#: The tree ``SHA`` names, whenever a fake runner is asked to resolve it.
TREE = "9f9e9d9c9b9a99887766554433221100ffeeddcc"
CHAT = "conv-chat-0001"
OTHER = "conv-chat-0002"
BOSS = "conv-boss-0000"


def turn(conversation_id, role="chat", pinned=False, project="alpha",
         title="fix the parser"):
    """One live turn the way ``AdminOps.live_turns`` reports it."""
    return {"conversation_id": conversation_id, "pinned": pinned,
            "project": project, "title": title, "started_at": 1000.0,
            "activity": "reading fleet_cockpit_admin.py", "role": role}


def boss_turn():
    return turn(BOSS, role="boss", pinned=True, title="boss")


def helper_payload(script):
    """The payload a generated helper decodes, read back from its own source."""
    for node in ast.parse(script).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", "") == "PAYLOAD"):
            return json.loads(ast.literal_eval(node.value.args[0]))
    raise AssertionError("the deferred helper assigns no PAYLOAD")


class FakeRunner:
    """Records every argv an activation runs inline."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        # A short sha is resolved once, up front, exactly as git would answer:
        # the activation must record and verify the whole commit id.
        if "rev-parse" in argv:
            lines = []
            for arg in argv:
                arg = str(arg)
                if arg.endswith("^{commit}"):
                    lines.append(SHA)
                elif arg.endswith("^{tree}"):
                    lines.append(TREE)
            if lines:
                return admin.CommandResult(0, "\n".join(lines) + "\n")
        return admin.CommandResult(0, "ok")

    def argv(self):
        return [" ".join(call) for call in self.calls]


class FakeSpawn:
    """Records the detached helper instead of starting one."""

    def __init__(self):
        self.scripts = []

    def __call__(self, script, name):
        self.scripts.append(script)
        return admin.CommandResult(0, "detached %s" % name)


class DrainOps(admin.AdminOps):
    """A queue stand-in whose live turns a test scripts, snapshot by snapshot.

    The last snapshot repeats, so a test that only names one state gets that
    state for every poll.
    """

    def __init__(self, snapshots=()):
        self.calls = []
        self.snapshots = [list(step) for step in snapshots]
        self.draining = None
        self.sha = ""
        self.waiters = []

    def runners(self):
        self.calls.append(("runners",))
        return "vivobook online health=ok task=idle"

    def machines(self):
        self.calls.append(("machines",))
        return "vivobook amd64 online provider=vibe health=ok paused=no"

    def preflight(self):
        self.calls.append(("preflight",))
        return True

    def pause(self, runner):
        self.calls.append(("pause", runner))

    def resume(self, runner):
        self.calls.append(("resume", runner))

    def live_turns(self):
        self.calls.append(("live_turns",))
        if not self.snapshots:
            return []
        if len(self.snapshots) > 1:
            return list(self.snapshots.pop(0))
        return list(self.snapshots[0])

    def set_activation_draining(self, draining, sha=""):
        self.calls.append(("draining", draining))
        self.draining = bool(draining)
        if self.draining:
            self.sha = str(sha or "")
            return []
        cleared = list(self.waiters)
        self.waiters = []
        return cleared

    def activation_waiters(self):
        return list(self.waiters)


def temp_home():
    path = tempfile.mkdtemp(prefix="drain-home-")
    return path


class InProcessDrainTest(unittest.TestCase):
    """Phase 0: wait for the live chats before a runner is even paused."""

    def setUp(self):
        self.home = temp_home()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.board = os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                                  "active_turns.json")
        self.notices = os.path.join(self.home, "activation_notices.json")

    def executor(self, ops, run=None, spawn=None, board=True):
        worker = admin.AdminExecutor(ops=ops, run=run if run is not None else FakeRunner(),
                                     spawn=spawn if spawn is not None else FakeSpawn(),
                                     home=self.home, repo_root="/repos")
        worker.drain_poll = 0.01
        worker.drain_timeout = 5.0
        worker.helper_drain_timeout = 1.0
        if board:
            worker.configure_drain(active_turns_path=self.board,
                                   notices_path=self.notices,
                                   cockpit_pid=os.getpid())
        return worker

    def test_the_boss_turn_is_ignored_and_another_chat_is_waited_for(self):
        # First poll: the boss turn asking for the activation and one chat
        # mid-answer. Then the chat finishes and only the boss turn is left.
        ops = DrainOps([[boss_turn(), turn(CHAT)], [boss_turn()]])
        ops.waiters = [OTHER]
        run, spawn = FakeRunner(), FakeSpawn()
        out = self.executor(ops, run, spawn).run_risky("activate", {"sha": SHA})

        # The drain is switched on before anything at all is paused, and the
        # boss turn never delays the activation.
        self.assertEqual(ops.calls[0], ("draining", True))
        self.assertEqual(ops.sha, SHA)
        self.assertIn("waited 1 live chat(s) to finish first: %s" % CHAT, out)
        self.assertIn(("pause", "vivobook"), ops.calls)
        self.assertTrue([line for line in run.argv() if "checkout" in line])

        # The detached helper is told about the chat that was busy AND about
        # the one the drain refused, each once, in that order.
        payload = helper_payload(spawn.scripts[0])
        self.assertEqual([step["do"] for step in payload["steps"]][:2],
                         ["wait_idle", "restart"])
        wait = payload["steps"][0]
        self.assertEqual(wait["waiting_conversations"], [CHAT, OTHER])
        self.assertEqual(wait["sha"], SHORT)
        self.assertEqual(wait["active_turns_path"], self.board)
        self.assertEqual(wait["notices_path"], self.notices)
        self.assertEqual(wait["cockpit_pid"], os.getpid())
        self.assertEqual(wait["timeout"], 1.0)
        self.assertEqual(wait["poll"], 0.01)

    def test_a_busy_chat_times_out_naming_it_and_changes_nothing(self):
        ops = DrainOps([[boss_turn(), turn(CHAT)]])
        run, spawn = FakeRunner(), FakeSpawn()
        worker = self.executor(ops, run, spawn)
        worker.drain_timeout = 0.05

        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA})
        error = caught.exception
        self.assertEqual(error.status, 409)
        for expected in ("alpha", "fix the parser", CHAT, "nothing was paused"):
            self.assertIn(expected, error.message)
        # Nothing was paused, nothing swapped, nothing restarted, no chat
        # killed: only the drain was ever touched.
        self.assertEqual([call for call in ops.calls
                          if call[0] in ("pause", "resume", "preflight")], [])
        self.assertEqual(run.calls, [])
        self.assertEqual(spawn.scripts, [])
        # The drain is off again and the marker is gone, so a retry is free.
        self.assertEqual(ops.calls[-1], ("draining", False))
        self.assertFalse(ops.draining)
        self.assertEqual(worker.activation_marker(), {})

        # Once the chat is idle, the very same activation succeeds.
        ops.snapshots = [[boss_turn()]]
        out = worker.run_risky("activate", {"sha": SHA})
        # The drain stays on through the restart, so no turn sneaks in behind
        # the wait and gets killed by the helper.
        self.assertTrue(ops.draining)
        self.assertTrue([line for line in run.argv() if "checkout" in line])
        self.assertEqual(len(spawn.scripts), 1)
        # Nobody was busy this time, so there was nothing to wait for.
        self.assertNotIn("waited", out)

    def test_an_activation_without_a_turn_board_is_unchanged(self):
        # No board configured: no wait step, and the tail is exactly the tail.
        ops = DrainOps()
        spawn = FakeSpawn()
        self.executor(ops, FakeRunner(), spawn, board=False).run_risky(
            "activate", {"sha": SHA})
        payload = helper_payload(spawn.scripts[0])
        self.assertEqual([step["do"] for step in payload["steps"]],
                         ["restart", "wait_active", "machines", "resume",
                          "resume", "resume", "runners"])
        self.assertEqual([call for call in ops.calls if call[0] != "live_turns"],
                         [("draining", True), ("preflight",), ("runners",),
                          ("pause", "vivobook"), ("pause", "worker1"),
                          ("pause", "oracle-main")])


class TurnGuardTest(unittest.TestCase):
    """``start_async_turn`` refuses a chat turn while the drain is on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = CockpitStore(root / "home")
        projects = root / "projects"
        projects.mkdir()
        repo = projects / "alpha"
        repo.mkdir()
        (repo / "README.md").write_text("alpha\n")
        self.store.add_project("alpha", str(repo), None, "local")
        # The boss conversation's project has no checkout here, so its own turn
        # stops at that check instead of starting a real one -- but only after
        # it has passed the drain, which is what this file is about.
        self.store.add_project("beta", str(projects / "beta"), None, "local")
        self.chat = self.store.create_conversation("alpha", "sid-chat",
                                                   title="fix the parser")
        self.boss = self.store.create_conversation("beta", "sid-boss",
                                                   pinned=True, title="boss")
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(projects),
            turns_dir=str(root / "turns"), active_turns=TurnBoard(),
            confirms=ConfirmBoard())

    def test_a_draining_drain_answers_503_and_remembers_the_chat(self):
        self.state.set_activation_draining(True, sha=SHA)
        with self.assertRaises(cockpit_server.HttpError) as caught:
            cockpit_server.start_async_turn(self.state, self.chat["id"], "hello")
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.message,
                         cockpit_server.ACTIVATION_DRAINING_MESSAGE)
        self.assertIn("fleet update in progress", caught.exception.message)
        self.assertEqual(self.state.activation_waiters(), [self.chat["id"]])
        # Nothing ran, so nothing is live on the board either.
        self.assertEqual(self.state.active_turns.snapshot(), {})

    def test_the_boss_conversation_is_never_refused_by_the_drain(self):
        self.state.set_activation_draining(True, sha=SHA)
        with self.assertRaises(cockpit_server.HttpError) as caught:
            cockpit_server.start_async_turn(self.state, self.boss["id"], "activate")
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("repository is not available", caught.exception.message)
        self.assertEqual(self.state.activation_waiters(), [])

    def test_turning_the_drain_off_hands_the_waiters_back_exactly_once(self):
        self.state.set_activation_draining(True, sha=SHA)
        self.state.note_activation_waiter(self.chat["id"])
        self.state.note_activation_waiter(self.chat["id"])
        self.assertTrue(self.state.activation_draining())
        self.assertEqual(self.state.activation_waiters(), [self.chat["id"]])
        self.assertEqual(self.state.set_activation_draining(False), [self.chat["id"]])
        self.assertFalse(self.state.activation_draining())
        self.assertEqual(self.state.activation_waiters(), [])
        self.assertEqual(self.state.set_activation_draining(False), [])

    def test_the_real_ops_names_every_live_turn_for_the_drain(self):
        ops = cockpit_server.QueueAdminOps(self.state)
        self.assertEqual(ops.live_turns(), [])
        self.state.active_turns.start(self.chat["id"], role="chat",
                                      provider="vibe", model="m")
        self.state.active_turns.start(self.boss["id"], role="boss",
                                      provider="vibe", model="m")
        turns = {entry["conversation_id"]: entry for entry in ops.live_turns()}
        self.assertEqual(sorted(turns), sorted([self.chat["id"], self.boss["id"]]))
        self.assertEqual(turns[self.chat["id"]]["project"], "alpha")
        self.assertEqual(turns[self.chat["id"]]["title"], "fix the parser")
        self.assertEqual(turns[self.chat["id"]]["role"], "chat")
        self.assertFalse(turns[self.chat["id"]]["pinned"])
        self.assertTrue(turns[self.boss["id"]]["pinned"])
        self.assertIn("started_at", turns[self.chat["id"]])
        self.assertIn("activity", turns[self.chat["id"]])
        # The ops side is only a view: the state owns the drain itself.
        self.assertEqual(ops.set_activation_draining(True, sha=SHA), [])
        self.assertTrue(self.state.activation_draining())
        self.state.note_activation_waiter(self.chat["id"])
        self.assertEqual(ops.activation_waiters(), [self.chat["id"]])
        self.assertEqual(ops.set_activation_draining(False), [self.chat["id"]])


class BusyPreflightOps(DrainOps):
    """A queue whose pre-flight says a runner is still running a task."""

    def __init__(self, busy=True):
        super().__init__()
        self.busy = bool(busy)

    def preflight(self):
        self.calls.append(("preflight",))
        if self.busy:
            raise admin.AdminError(409, "pre-flight failed: vivobook still has "
                                        "task t-busy")
        return True


class BusyRunnerPreflightTest(unittest.TestCase):
    """Phase 0 refused because a runner is busy: the commit only waits.

    Nothing was paused and nothing swapped, so the activation is not a failure
    to forget: its marker says ``waiting``, the same sha may be tried again at
    once, and the drain still ends so no live chat is blocked behind it.
    """

    def setUp(self):
        self.home = temp_home()
        self.addCleanup(shutil.rmtree, self.home, True)

    def executor(self, ops, spawn=None):
        worker = admin.AdminExecutor(
            ops=ops, run=FakeRunner(),
            spawn=spawn if spawn is not None else FakeSpawn(),
            home=self.home, repo_root="/repos")
        worker.drain_poll = 0.01
        worker.drain_timeout = 5.0
        worker.helper_drain_timeout = 1.0
        worker.configure_drain(
            active_turns_path=os.path.join(self.home,
                                           admin.ACTIVATION_STATE_DIR,
                                           "active_turns.json"),
            notices_path=os.path.join(self.home, "activation_notices.json"),
            cockpit_pid=os.getpid())
        return worker

    def test_a_busy_runner_leaves_the_commit_waiting_and_retryable(self):
        ops, spawn = BusyPreflightOps(), FakeSpawn()
        worker = self.executor(ops, spawn)
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("still has task t-busy", caught.exception.message)
        # nothing was paused, nothing swapped and no helper was handed anything
        self.assertEqual([call for call in ops.calls
                          if call[0] in ("pause", "resume")], [])
        self.assertEqual(spawn.scripts, [])
        # the drain ends anyway: an activation that is waiting blocks no chat
        self.assertEqual(ops.calls[-1], ("draining", False))
        self.assertFalse(ops.draining)
        marker = worker.activation_marker()
        self.assertEqual((marker["sha"], marker["state"]), (SHA, "waiting"))
        # the very same sha is accepted again once that runner is free
        ops.busy = False
        out = worker.run_risky("activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        self.assertEqual(len(spawn.scripts), 1)
        self.assertEqual(worker.activation_marker()["state"], "applied")

    def test_a_short_sha_may_retry_the_waiting_activation_too(self):
        ops = BusyPreflightOps()
        worker = self.executor(ops)
        with self.assertRaises(admin.AdminError):
            worker.run_risky("activate", {"sha": SHA})
        ops.busy = False
        out = worker.run_risky("activate", {"sha": SHORT})
        self.assertIn("handed to a detached helper", out)

    def test_an_in_flight_marker_still_refuses_the_duplicate(self):
        self.executor(DrainOps()).record_activation(SHA, "in-flight")
        ops, spawn = DrainOps(), FakeSpawn()
        with self.assertRaises(admin.AdminError) as caught:
            self.executor(ops, spawn).run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already in flight", caught.exception.message)
        self.assertEqual(ops.calls, [])
        self.assertEqual(spawn.scripts, [])

    def test_an_applied_marker_still_refuses_the_duplicate(self):
        self.executor(DrainOps()).record_activation(SHA, "applied")
        ops, spawn = DrainOps(), FakeSpawn()
        with self.assertRaises(admin.AdminError) as caught:
            self.executor(ops, spawn).run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already applied", caught.exception.message)
        self.assertEqual(spawn.scripts, [])


class QueueStub:
    """The one queue call the auto boss makes: the task list."""

    def __init__(self, tasks=()):
        self.tasks = [dict(entry) for entry in tasks]

    def list_tasks(self):
        return [dict(entry) for entry in self.tasks]

    def set_status(self, task_id, status):
        for entry in self.tasks:
            if entry.get("id") == task_id:
                entry["status"] = status
                return


class AutoBossActivationTest(unittest.TestCase):
    """The auto boss stands down for exactly as long as an activation waits."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.admin_home = str(root / "admin-home")
        self.store = CockpitStore(root / "home")
        projects = root / "projects"
        projects.mkdir()
        repo = projects / "alpha"
        repo.mkdir()
        (repo / "README.md").write_text("alpha\n")
        self.store.add_project("alpha", str(repo), None, "local")
        self.boss = self.store.create_conversation("alpha", "sid-boss",
                                                   pinned=True, title="boss")
        self.queue = QueueStub([{"id": "t_a", "project": "alpha", "task": "do t_a",
                                 "status": "queued", "created": 1.0}])
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(projects),
            turns_dir=str(root / "turns"), queue_actions=self.queue,
            active_turns=TurnBoard(), confirms=ConfirmBoard())
        self.worker = admin.AdminExecutor(
            ops=BusyPreflightOps(), run=FakeRunner(), spawn=FakeSpawn(),
            home=self.admin_home, repo_root="/repos")
        self.worker.drain_poll = 0.01
        self.worker.drain_timeout = 5.0
        self.worker.helper_drain_timeout = 1.0
        self.worker.configure_drain(
            active_turns_path=os.path.join(self.admin_home, "active_turns.json"),
            notices_path=os.path.join(self.admin_home, "activation_notices.json"),
            cockpit_pid=os.getpid())
        self.state.admin_executor = self.worker
        self.started = []
        self.watcher = cockpit_server.BossAutoWatcher(
            self.state, interval=60.0, clock=lambda: 1714521600.0,
            day=lambda: "2024-05-01", dispatch=self._dispatch)
        self.watcher.tick()                       # seed the queue as it is
        self.queue.set_status("t_a", "ready")     # one transition to handle

    def _dispatch(self, conversation, task_id, status, text):
        self.started.append(task_id)
        return True

    def test_a_busy_preflight_keeps_the_auto_boss_quiet_until_the_retry(self):
        with self.assertRaises(admin.AdminError):
            self.worker.run_risky("activate", {"sha": SHA})
        # the commit is waiting for that runner, so no new work is queued
        self.assertTrue(cockpit_server.activation_waiting(self.state))
        self.assertIsNone(self.watcher.tick())
        self.assertIsNone(self.watcher.tick())
        self.assertEqual(self.started, [])
        self.assertEqual(self.store.boss_auto_state()["seen"]["t_a"], "queued")
        # the runner is free and the same sha is activated: work resumes
        self.worker.ops.busy = False
        self.worker.run_risky("activate", {"sha": SHA})
        self.assertFalse(cockpit_server.activation_waiting(self.state))
        self.assertEqual(self.watcher.tick(), "t_a")
        self.assertEqual(self.started, ["t_a"])

    def test_a_draining_state_keeps_the_auto_boss_quiet_too(self):
        self.state.set_activation_draining(True, sha=SHA)
        self.assertIsNone(self.watcher.tick())
        self.assertEqual(self.started, [])
        self.assertEqual(self.store.boss_auto_state()["seen"]["t_a"], "queued")
        self.state.set_activation_draining(False)
        self.assertEqual(self.watcher.tick(), "t_a")


class HelperWaitIdleTest(unittest.TestCase):
    """The detached helper waits for the very last turn, then restarts."""

    RUNNERS = ("vivobook", "worker1", "oracle-main")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="drain-helper-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.board = os.path.join(self.dir, "active_turns.json")
        self.notices = os.path.join(self.dir, "activation_notices.json")
        self.token = os.path.join(self.dir, "tokens.json")
        with open(self.token, "w", encoding="utf-8") as handle:
            handle.write("queue-token\n")
        os.chmod(self.token, 0o600)

    def write_board(self, *conversations, pid=None):
        owner = os.getpid() if pid is None else pid
        now = time.time()
        document = {"turns": {conversation_id: {
            "thinking": True, "step": 1, "started_at": now, "updated": now,
            "phase": "model", "pid": owner, "role": "chat"}
            for conversation_id in conversations}}
        with open(self.board, "w", encoding="utf-8") as handle:
            json.dump(document, handle)

    def steps(self, timeout=5.0, poll=0.01, waiting=(CHAT,)):
        steps = [{"do": "wait_idle", "active_turns_path": self.board,
                  "cockpit_pid": os.getpid(), "timeout": timeout, "poll": poll,
                  "notices_path": self.notices, "sha": SHORT,
                  "waiting_conversations": list(waiting)},
                 {"do": "restart", "service": "fleet-cockpit"},
                 {"do": "wait_active", "service": "fleet-cockpit"},
                 {"do": "machines", "url": "http://127.0.0.1:9/v1/machines"}]
        for runner in self.RUNNERS:
            steps.append({"do": "resume", "runner": runner,
                          "url": "http://127.0.0.1:9/",
                          "token_file": self.token})
        steps.append({"do": "runners", "url": "http://127.0.0.1:9/",
                      "token_file": self.token})
        return steps

    def program(self, steps):
        """Exec the generated helper with its outside calls recorded."""
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(admin.deferred_script(steps, delay=0), "deferred", "exec"),
             namespace)
        namespace["RESUME_BACKOFF"] = 0.0
        namespace["POLL"] = 0.0
        self.restarted = []
        self.posted = []
        proc = admin.CommandResult(0, "active")

        def fake_systemctl(*args):
            if args and args[0] == "restart":
                self.restarted.append(args[1])
            return proc

        healthy = json.dumps([
            {"runner": runner, "online": True, "paused": False,
             "health": {"ok": True}, "task_id": None}
            for runner in self.RUNNERS]).encode("utf-8")

        def fake_get(url, token="", timeout=15):
            if "/v1/runners" in url:
                return 200, healthy
            return 401, b""

        def fake_post(url, token, body, timeout=30):
            self.posted.append(body.get("runner") if isinstance(body, dict) else body)
            return 200, b""

        namespace["systemctl"] = fake_systemctl
        namespace["get"] = fake_get
        namespace["post"] = fake_post
        out = io.StringIO()

        def run():
            with contextlib.redirect_stdout(out):
                return namespace["main"]()
        return run, out

    def test_it_waits_for_the_board_to_drain_then_restarts_and_leaves_a_note(self):
        self.write_board(CHAT, OTHER)
        run, out = self.program(self.steps())
        result = {}

        def drive():
            result["code"] = run()

        thread = threading.Thread(target=drive)
        thread.start()
        # The last live turn finishes while the helper is polling.
        time.sleep(0.15)
        self.write_board()
        thread.join(20)
        self.assertFalse(thread.is_alive(), "the helper never finished")

        self.assertEqual(result["code"], 0)
        self.assertEqual(self.restarted, ["fleet-cockpit"])
        self.assertIn("no live turn left", out.getvalue())
        self.assertEqual(self.posted, list(self.RUNNERS))
        # The note is there, private to its owner, and names the waits.
        self.assertTrue(os.path.exists(self.notices))
        self.assertEqual(stat.S_IMODE(os.stat(self.notices).st_mode), 0o600)
        with open(self.notices, encoding="utf-8") as handle:
            body = json.load(handle)
        self.assertEqual(body["sha"], SHORT)
        self.assertEqual(body["conversations"], [CHAT])
        self.assertIn("created", body)

    def test_a_timeout_restarts_nothing_writes_no_note_and_still_resumes(self):
        self.write_board(CHAT)
        run, out = self.program(self.steps(timeout=0.05, poll=0.01))
        code = run()

        self.assertEqual(code, 1)
        self.assertEqual(self.restarted, [])                     # nothing killed
        self.assertFalse(os.path.exists(self.notices))           # no false note
        self.assertIn(CHAT, out.getvalue())                      # the busy id
        self.assertIn("the cockpit is not restarted", out.getvalue())
        self.assertIn("step restart skipped", out.getvalue())
        self.assertIn("step wait_active skipped", out.getvalue())
        self.assertIn("step machines skipped", out.getvalue())
        # The fleet is never stranded paused, whatever the wait did.
        self.assertEqual(self.posted, list(self.RUNNERS))
        self.assertIn("resumes: vivobook, worker1, oracle-main", out.getvalue())

    def test_a_turn_left_by_a_dead_cockpit_is_not_live(self):
        # The board is only live while the process that wrote it is: an entry
        # from a crashed server can never finish, so it must not block this one.
        self.write_board(CHAT, pid=os.getpid() + 100000)
        run, out = self.program(self.steps(timeout=0.05, poll=0.01))
        self.assertEqual(run(), 0)
        self.assertEqual(self.restarted, ["fleet-cockpit"])
        self.assertTrue(os.path.exists(self.notices))

    def test_a_missing_or_corrupt_board_is_no_live_turn(self):
        for content in (None, "{not json"):
            with open(self.board, "w", encoding="utf-8") as handle:
                handle.write(content if content is not None else "")
            if content is None:
                os.unlink(self.board)
            run, out = self.program(self.steps(timeout=0.05, poll=0.01))
            self.assertEqual(run(), 0, out.getvalue())
            self.assertEqual(self.restarted, ["fleet-cockpit"])
            if os.path.exists(self.notices):
                os.unlink(self.notices)


class _AlertStub:
    """A loopback ntfy that records the one rollback alert it is sent."""

    def __init__(self, redirect_to=None):
        self.alerts = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                stub.alerts.append({"body": body,
                                    "authorization": self.headers.get("Authorization"),
                                    "path": self.path})
                if redirect_to:
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/fleet-topic" % self.server.server_address[1]

    def wait_for(self, count=1, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(self.alerts) >= count:
                return True
            time.sleep(0.01)
        return False

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TreeRunner(FakeRunner):
    """A command runner whose vivobook tree is a real checkout on ``PREV``."""

    def __init__(self, head=PREV):
        super().__init__()
        self.head = str(head)

    def __call__(self, argv, timeout=None):
        if list(argv)[-1:] == ["HEAD"] and "rev-parse" in argv:
            self.calls.append(list(argv))
            if not self.head:
                return admin.CommandResult(128, "", "not a git repository")
            return admin.CommandResult(0, self.head + "\n")
        return super().__call__(argv, timeout)


class ActivationRollbackPlanTest(unittest.TestCase):
    """The failed-health-check plan the activation hands its helper."""

    def setUp(self):
        self.home = temp_home()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.notices = os.path.join(self.home, "activation_notices.json")

    def executor(self, run, spawn):
        worker = admin.AdminExecutor(ops=DrainOps(), run=run, spawn=spawn,
                                     home=self.home, repo_root="/repos")
        worker.drain_poll = 0.01
        worker.configure_drain(notices_path=self.notices)
        worker.boss_conversation = BOSS
        return worker

    def test_the_helper_is_handed_the_commit_that_ran_before(self):
        run, spawn = TreeRunner(), FakeSpawn()
        self.executor(run, spawn).run_risky("activate", {"sha": SHA})
        plan = helper_payload(spawn.scripts[0])["rollback"]
        self.assertEqual(plan["activation_sha"], SHA)
        self.assertEqual(plan["rollback_sha"], PREV)
        self.assertEqual(plan["rollback_tree"],
                         os.path.join(self.home, "fleet-run"))
        self.assertEqual(plan["rollback_hosts"],
                         ["oracle-worker-1", "oracle-main-fleet"])
        self.assertEqual(plan["activation_state_path"],
                         os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                                      admin.ACTIVATION_STATE_FILE))
        self.assertEqual(plan["notices_path"], self.notices)
        self.assertEqual(plan["boss_conversation"], BOSS)
        # paths only: the alert's url and token stay in their own 0600 files
        self.assertTrue(plan["notify_url_file"].endswith(".fleet-notify.url"))
        self.assertTrue(plan["notify_token_file"].endswith(".fleet-notify.token"))
        self.assertNotIn("http", json.dumps(plan))

    def test_the_head_is_read_before_the_tree_is_swapped(self):
        run, spawn = TreeRunner(), FakeSpawn()
        self.executor(run, spawn).run_risky("activate", {"sha": SHA})
        argv = run.argv()
        probe = next(index for index, line in enumerate(argv)
                     if line.endswith("rev-parse HEAD"))
        first_swap = next(index for index, line in enumerate(argv)
                          if "--detach %s" % SHA in line)
        self.assertLess(probe, first_swap)

    def test_a_tree_with_no_readable_head_hands_over_no_rollback(self):
        run, spawn = TreeRunner(head=""), FakeSpawn()
        self.executor(run, spawn).run_risky("activate", {"sha": SHA})
        payload = helper_payload(spawn.scripts[0])
        self.assertNotIn("rollback", payload)
        self.assertEqual([step["do"] for step in payload["steps"]][:3],
                         ["restart", "wait_active", "machines"])

    def test_a_cockpit_on_worker1_rolls_its_other_hosts_back_only(self):
        spawn = FakeSpawn()
        worker = admin.AdminExecutor(ops=DrainOps(), run=TreeRunner(),
                                     spawn=spawn, home=self.home,
                                     repo_root="/repos",
                                     local_host="oracle-worker-1")
        worker.configure_drain(notices_path=self.notices)
        worker.run_risky("activate", {"sha": SHA})
        plan = helper_payload(spawn.scripts[0])["rollback"]
        self.assertEqual(plan["local_host"], "oracle-worker-1")
        # worker-1's own tree, queue and runner are the helper's local work
        self.assertEqual(plan["rollback_hosts"],
                         ["vivobook", "oracle-main-fleet"])
        self.assertEqual(plan["rollback_tree"],
                         os.path.join(self.home, "fleet-run"))


class ActivationFollowupTest(unittest.TestCase):
    """The optional post-activation prompt, as the helper is handed it.

    It rides in the ``wait_idle`` step -- the note that step writes is the only
    place a *successful* activation leaves it -- so a rollback, which writes its
    own note, can never carry one.
    """

    def setUp(self):
        self.home = temp_home()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.board = os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                                  "active_turns.json")
        self.notices = os.path.join(self.home, "activation_notices.json")

    def executor(self, run, spawn):
        worker = admin.AdminExecutor(ops=DrainOps(), run=run, spawn=spawn,
                                     home=self.home, repo_root="/repos")
        worker.drain_poll = 0.01
        worker.configure_drain(active_turns_path=self.board,
                               notices_path=self.notices,
                               cockpit_pid=os.getpid())
        return worker

    def idle(self, spawn):
        payload = helper_payload(spawn.scripts[0])
        return next(step for step in payload["steps"]
                    if step["do"] == "wait_idle")

    def test_the_wait_idle_step_carries_the_followup(self):
        spawn = FakeSpawn()
        self.executor(TreeRunner(), spawn).run_risky(
            "activate", {"sha": SHA, "followup": "run the acceptance check"})
        self.assertEqual(self.idle(spawn)["followup"], "run the acceptance check")

    def test_without_a_followup_the_step_carries_an_empty_one(self):
        spawn = FakeSpawn()
        self.executor(TreeRunner(), spawn).run_risky("activate", {"sha": SHA})
        self.assertEqual(self.idle(spawn)["followup"], "")


class HalfwayFailureTest(unittest.TestCase):
    """An activation that stops halfway never leaves the fleet silent: the
    chats work again and the phone says so."""

    def setUp(self):
        self.home = temp_home()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.phone = _AlertStub()
        self.addCleanup(self.phone.close)
        path = os.path.join(self.home, "notify.url")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.phone.url.replace("http://", "http://me:pw@") + "\n")
        os.chmod(path, 0o600)
        self.url_file = path

    def activate(self, fails, spawn=None):
        """Run one activation in which the first command ``fails`` names fails."""
        lines = []

        def run(argv, timeout=None):
            line = " ".join(argv)
            lines.append(line)
            if fails(line):
                return admin.CommandResult(255, "", "No route to host")
            if "rev-parse" in line:
                return admin.CommandResult(0, PREV + "\n")
            return admin.CommandResult(0, "active")

        ops = DrainOps()
        worker = admin.AdminExecutor(ops=ops, run=run, spawn=spawn or FakeSpawn(),
                                     home=self.home, repo_root="/repos",
                                     notify_url_file=self.url_file,
                                     local_host="oracle-worker-1")
        worker.drain_poll = 0.01
        worker.configure_drain(notices_path=os.path.join(self.home, "n.json"))
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA})
        return ops, caught.exception.message, lines

    def resumed(self, ops):
        return [call[1] for call in ops.calls if call[0] == "resume"]

    def assert_alerted(self, *words):
        self.assertTrue(self.phone.wait_for(1), "no alert was sent")
        alert = self.phone.alerts[0]
        for word in (SHA[:7],) + words:
            self.assertIn(word, alert["body"]["message"])
        self.assertTrue(alert["authorization"].startswith("Basic "))

    def test_a_swap_that_fails_reopens_the_chats_and_alerts(self):
        ops, message, _ = self.activate(
            lambda line: "oracle-main" in line and "checkout" in line)
        self.assertIs(ops.draining, False)
        # half the trees are swapped: a resumed runner would run a mix
        self.assertEqual(self.resumed(ops), [])
        self.assertIn("paused", message)
        self.assert_alerted("paused", "oracle-main", "No route to host")

    def test_a_runner_restart_that_fails_reopens_the_chats_and_alerts(self):
        ops, _, _ = self.activate(
            lambda line: "vivobook" in line and "restart" in line)
        self.assertIs(ops.draining, False)
        self.assert_alerted("paused")

    def test_a_machine_off_at_the_fetch_leaves_nothing_swapped(self):
        # every host fetches before the first tree moves, so the fleet can
        # simply go back to work
        ops, message, lines = self.activate(
            lambda line: "oracle-main" in line and "fetch" in line)
        self.assertFalse([line for line in lines if "checkout" in line])
        self.assertIs(ops.draining, False)
        self.assertEqual(self.resumed(ops), ["vivobook", "worker1", "oracle-main"])
        self.assertIn("resumed", message)
        self.assert_alerted("nothing was swapped")

    def test_a_commit_that_is_not_on_origin_leaves_nothing_swapped(self):
        # the fetch works, but the commit did not come with it
        ops, _, lines = self.activate(lambda line: "checkout" in line
                                      or "cat-file" in line)
        self.assertFalse([line for line in lines if "checkout" in line])
        self.assertEqual(self.resumed(ops), ["vivobook", "worker1", "oracle-main"])
        self.assert_alerted("nothing was swapped")

    def test_a_helper_that_never_starts_reopens_the_chats_and_alerts(self):
        ops, _, _ = self.activate(
            lambda line: False,
            spawn=lambda script, name: admin.CommandResult(1, "", "no helper"))
        self.assertIs(ops.draining, False)
        self.assert_alerted("paused")

    def test_a_full_disk_reopens_the_chats_and_alerts(self):
        def full(script, name):
            raise OSError(28, "No space left on device")
        ops, message, _ = self.activate(lambda line: False, spawn=full)
        self.assertIs(ops.draining, False)
        self.assertIn("No space left", message)
        # the commit is recorded as applied, and that holds no wake-up back
        self.assertNotIn("wake-ups", message)
        self.assert_alerted("paused", "No space left")

    def test_an_unexpected_error_in_a_step_takes_the_same_way_out(self):
        def broken(line):
            if "checkout" in line:
                raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad byte")
        ops, message, _ = self.activate(broken)
        self.assertIs(ops.draining, False)
        self.assertIn("wake-ups", message)
        self.assert_alerted("paused", "UnicodeDecodeError")

    def test_the_alert_names_a_runner_that_stays_paused(self):
        def resume(ops, runner, real=DrainOps.resume):
            real(ops, runner)
            if runner == "worker1":
                raise admin.AdminError(502, "queue is away")
        with mock.patch.object(DrainOps, "resume", resume):
            self.activate(lambda line: "oracle-main" in line and "fetch" in line)
        self.assert_alerted("nothing was swapped", "still paused: worker1", "oracle-main")

    def test_a_missing_url_file_is_a_failure_without_an_alert(self):
        os.unlink(self.url_file)
        ops, message, _ = self.activate(lambda line: "checkout" in line)
        self.assertIs(ops.draining, False)
        self.assertIn("No route to host", message)


class HelperRollbackTest(unittest.TestCase):
    """A cockpit that never comes back healthy is rolled back and explained.

    The helper is exec'd as a module: its ``systemctl``, ``wait_active``,
    ``get``, ``post``, ``run`` (every git/ssh argv) and its clock are replaced
    by recorders, so what is asserted is the order -- roll back, restart the
    cockpit, tell the boss, and only then resume everyone -- never a real host.
    """

    RUNNERS = ("vivobook", "worker1", "oracle-main")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rollback-helper-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.board = os.path.join(self.dir, "active_turns.json")
        self.notices = os.path.join(self.dir, "activation_notices.json")
        self.marker = os.path.join(self.dir, "activation.json")
        self.tree = os.path.join(self.dir, "fleet-run")
        self.url_file = os.path.join(self.dir, "notify.url")
        self.token_file = os.path.join(self.dir, "notify.token")
        self.queue_token = os.path.join(self.dir, "tokens.json")
        with open(self.queue_token, "w", encoding="utf-8") as handle:
            handle.write("queue-token\n")
        os.chmod(self.queue_token, 0o600)

    # -- the helper ---------------------------------------------------------

    def plan(self, **overrides):
        plan = {"activation_sha": SHA, "rollback_sha": PREV,
                "rollback_tree": self.tree,
                "rollback_hosts": list(admin.ROLLBACK_HOSTS),
                "activation_state_path": self.marker,
                "notices_path": self.notices,
                "boss_conversation": BOSS,
                "notify_url_file": self.url_file,
                "notify_token_file": ""}
        plan.update(overrides)
        return plan

    def steps(self, idle=None):
        steps = []
        if idle is not None:
            steps.append(dict(idle))
        steps.append({"do": "restart", "service": "fleet-cockpit"})
        steps.append({"do": "wait_active", "service": "fleet-cockpit"})
        steps.append({"do": "machines", "url": "http://127.0.0.1:9/v1/machines"})
        for runner in self.RUNNERS:
            steps.append({"do": "resume", "runner": runner,
                          "url": "http://127.0.0.1:9/",
                          "token_file": self.queue_token})
        steps.append({"do": "runners", "url": "http://127.0.0.1:9/",
                      "token_file": self.queue_token})
        return steps

    def program(self, rollback=None, wait_active_fails=False, machines_status=401,
                idle=None, activation=None):
        script = admin.deferred_script(
            self.steps(idle), delay=0,
            rollback=self.plan() if rollback is None else rollback,
            activation=activation)
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        namespace["RESUME_BACKOFF"] = 0.0
        namespace["POLL"] = 0.0
        # One ordered trace of everything that touched the outside world.
        self.events = []
        attempts = {"n": 0}

        def fake_systemctl(*args):
            if args and args[0] == "restart":
                self.events.append(("restart", args[1]))
            return admin.CommandResult(0, "active")

        def fake_wait_active(service, seconds=90):
            attempts["n"] += 1
            if wait_active_fails and attempts["n"] == 1:
                raise SystemExit("%s did not come back active" % service)
            self.events.append(("wait_active", service))
            return "active"

        def fake_run(argv, timeout=120):
            self.events.append(("run", " ".join(argv)))
            return 0, ""

        healthy = json.dumps([
            {"runner": runner, "online": True, "paused": False,
             "health": {"ok": True}, "task_id": None}
            for runner in self.RUNNERS]).encode("utf-8")

        def fake_get(url, token="", timeout=15):
            if "/v1/runners" in url:
                self.events.append(("runners",))
                return 200, healthy
            self.events.append(("machines",))
            return machines_status, b""

        def fake_post(url, token, body, timeout=30):
            self.events.append(("resume", body.get("runner")))
            return 200, b""

        class FakeTime:
            @staticmethod
            def sleep(_seconds):
                return None

            @staticmethod
            def time():
                return time.time()

        namespace["systemctl"] = fake_systemctl
        namespace["wait_active"] = fake_wait_active
        namespace["run"] = fake_run
        namespace["get"] = fake_get
        namespace["post"] = fake_post
        namespace["time"] = FakeTime
        out = io.StringIO()

        def run():
            with contextlib.redirect_stdout(out):
                return namespace["main"]()
        return run, out

    # -- reading the trace --------------------------------------------------

    def kinds(self, kind):
        return [event for event in self.events if event[0] == kind]

    def marker_doc(self):
        with open(self.marker, encoding="utf-8") as handle:
            return json.load(handle)

    def notice_doc(self):
        with open(self.notices, encoding="utf-8") as handle:
            return json.load(handle)

    # -- the rollback -------------------------------------------------------

    def test_a_cockpit_that_never_comes_back_is_rolled_back(self):
        run, out = self.program(wait_active_fails=True)
        code = run()
        self.assertEqual(code, 1)
        # the vivobook tree goes back to the commit that ran before, and both
        # remote trees follow it, each with its own runner restarted
        self.assertIn(("run", "git -C %s checkout -q --detach %s"
                       % (self.tree, PREV)), self.events)
        rolled = [line for kind, line in self.kinds("run") if line.startswith("ssh")]
        self.assertTrue([line for line in rolled
                         if line.startswith("ssh oracle-worker-1 "
                                            "git -C ~/fleet-run checkout")])
        self.assertTrue([line for line in rolled
                         if line.startswith("ssh fleet@oracle-main-fleet "
                                            "git -C ~/fleet-run checkout")])
        self.assertTrue([line for line in rolled
                         if "restart fleet-queue.service" in line])
        self.assertTrue([line for line in rolled
                         if "restart fleet-runner.service" in line])
        # the cockpit is restarted again, on the good build, and waited for
        self.assertEqual(self.kinds("restart"),
                         [("restart", "fleet-cockpit"), ("restart", "fleet-cockpit")])
        self.assertTrue(self.kinds("wait_active"))
        # the marker stops claiming the failed commit is applied
        marker = self.marker_doc()
        self.assertEqual(marker["sha"], SHA)
        self.assertEqual(marker["state"], "rolled-back")
        self.assertEqual(marker["rollback_sha"], PREV)
        self.assertEqual(stat.S_IMODE(os.stat(self.marker).st_mode), 0o600)
        # the boss conversation is owed a note that says what happened
        notice = self.notice_doc()
        self.assertIn(SHORT, notice["message"])
        self.assertIn(PREV_SHORT, notice["message"])
        self.assertIn("rolled back", notice["message"])
        self.assertIn("health check", notice["message"])
        self.assertEqual(notice["conversations"], [BOSS])
        self.assertEqual(stat.S_IMODE(os.stat(self.notices).st_mode), 0o600)
        # the rollback happens before anybody is resumed, and everyone is
        self.assertIn("rolled back", out.getvalue())
        resumes = [index for index, event in enumerate(self.events)
                   if event[0] == "resume"]
        rollback_at = next(index for index, event in enumerate(self.events)
                           if event[0] == "run"
                           and event[1].startswith("git -C %s checkout" % self.tree))
        self.assertLess(rollback_at, min(resumes))
        self.assertEqual(self.kinds("resume"),
                         [("resume", runner) for runner in self.RUNNERS])

    def test_a_machines_api_that_fails_after_the_restart_rolls_back_too(self):
        run, out = self.program(machines_status=200)  # 200, not the 401 it needs
        self.assertEqual(run(), 1)
        self.assertIn(("run", "git -C %s checkout -q --detach %s"
                       % (self.tree, PREV)), self.events)
        self.assertEqual(self.marker_doc()["state"], "rolled-back")
        self.assertIn("machines", self.notice_doc()["message"])
        self.assertEqual(self.kinds("resume"),
                         [("resume", runner) for runner in self.RUNNERS])

    def test_a_drain_that_runs_out_rolls_nothing_back(self):
        # Nothing was restarted, so nothing is rolled back -- and no false note
        # claims otherwise.
        now = time.time()
        with open(self.board, "w", encoding="utf-8") as handle:
            json.dump({"turns": {CHAT: {"thinking": True, "started_at": now,
                                        "updated": now, "pid": os.getpid()}}},
                      handle)
        idle = {"do": "wait_idle", "active_turns_path": self.board,
                "cockpit_pid": os.getpid(), "timeout": 0.05, "poll": 0.01,
                "notices_path": self.notices, "sha": SHORT,
                "waiting_conversations": [CHAT]}
        run, out = self.program(idle=idle)
        self.assertEqual(run(), 1)
        self.assertEqual(self.kinds("restart"), [])
        self.assertFalse([event for event in self.events
                          if event[0] == "run"])
        self.assertFalse(os.path.exists(self.notices))
        self.assertIn("the cockpit is not restarted", out.getvalue())
        # The activation is not left claiming it is applied: it is recorded as
        # abandoned, remembering the commit it would go back to, so the cockpit
        # that is still running stops draining and the commit may be retried.
        marker = self.marker_doc()
        self.assertEqual((marker["sha"], marker["state"]), (SHA, "abandoned"))
        self.assertEqual(marker["prev_sha"], PREV)
        self.assertEqual(stat.S_IMODE(os.stat(self.marker).st_mode), 0o600)
        # ... and the fleet is still never left paused
        self.assertEqual(self.kinds("resume"),
                         [("resume", runner) for runner in self.RUNNERS])

    def test_a_drain_that_runs_out_records_it_with_no_rollback_plan(self):
        # The trees are already on the target, so there is nothing to roll
        # back to: the abandoned marker travels on its own activation data and
        # is still written -- otherwise the cockpit would drain for good.
        now = time.time()
        with open(self.board, "w", encoding="utf-8") as handle:
            json.dump({"turns": {CHAT: {"thinking": True, "started_at": now,
                                        "updated": now, "pid": os.getpid()}}},
                      handle)
        idle = {"do": "wait_idle", "active_turns_path": self.board,
                "cockpit_pid": os.getpid(), "timeout": 0.05, "poll": 0.01,
                "notices_path": self.notices, "sha": SHORT,
                "waiting_conversations": [CHAT]}
        run, out = self.program(idle=idle, rollback={},
                                activation={"sha": SHA, "prev_sha": PREV,
                                            "state_path": self.marker})
        self.assertEqual(run(), 1)
        self.assertEqual(self.kinds("restart"), [])
        marker = self.marker_doc()
        self.assertEqual((marker["sha"], marker["state"]), (SHA, "abandoned"))
        self.assertEqual(marker["prev_sha"], PREV)
        self.assertEqual(stat.S_IMODE(os.stat(self.marker).st_mode), 0o600)
        self.assertFalse(os.path.exists(self.notices))
        self.assertEqual(self.kinds("resume"),
                         [("resume", runner) for runner in self.RUNNERS])

    def test_a_healthy_tail_rolls_nothing_back(self):
        run, out = self.program()
        self.assertEqual(run(), 0)
        self.assertFalse([event for event in self.events if event[0] == "run"])
        self.assertFalse(os.path.exists(self.marker))
        self.assertFalse(os.path.exists(self.notices))
        self.assertIn("done: every runner resumed", out.getvalue())

    # -- the phone ----------------------------------------------------------

    def test_a_login_in_the_rollback_alert_url_goes_into_a_header(self):
        stub = _AlertStub()
        self.addCleanup(stub.close)
        with open(self.url_file, "w", encoding="utf-8") as handle:
            handle.write(stub.url.replace("http://", "http://me:p%40w@") + "\n")
        run, out = self.program(wait_active_fails=True)
        run()
        self.assertTrue(stub.alerts, out.getvalue())
        self.assertEqual(stub.alerts[0]["authorization"],
                         "Basic " + base64.b64encode(b"me:p@w").decode())

    def test_the_rollback_alert_never_follows_a_redirect(self):
        other = _AlertStub()
        self.addCleanup(other.close)
        stub = _AlertStub(redirect_to=other.url)
        self.addCleanup(stub.close)
        with open(self.url_file, "w", encoding="utf-8") as handle:
            handle.write(stub.url.replace("http://", "http://me:secret@") + "\n")
        run, out = self.program(wait_active_fails=True)
        run()
        self.assertEqual(len(stub.alerts), 1, out.getvalue())
        self.assertEqual(other.alerts, [])
        self.assertIn("the phone did not answer", out.getvalue())

    def test_the_rollback_alerts_the_phone_from_its_own_0600_files(self):
        stub = _AlertStub()
        self.addCleanup(stub.close)
        with open(self.url_file, "w", encoding="utf-8") as handle:
            handle.write(stub.url + "\n")
        os.chmod(self.url_file, 0o600)
        with open(self.token_file, "w", encoding="utf-8") as handle:
            handle.write("ntfy-" + "t" * 20 + "\n")
        os.chmod(self.token_file, 0o600)
        run, out = self.program(wait_active_fails=True,
                                rollback=self.plan(notify_token_file=self.token_file))
        self.assertEqual(run(), 1)
        self.assertTrue(stub.wait_for(1), out.getvalue())
        alert = stub.alerts[0]
        self.assertEqual(alert["path"], "/")
        self.assertEqual(alert["body"]["topic"], "fleet-topic")
        self.assertEqual(alert["body"]["title"], "fleet rollback")
        self.assertEqual(alert["authorization"],
                         "Bearer ntfy-" + "t" * 20)
        # the message names the failure and the commit that is running again
        self.assertIn(SHORT, alert["body"]["message"])
        self.assertIn(PREV_SHORT, alert["body"]["message"])
        self.assertIn("rolled back", alert["body"]["message"])
        # neither the alert nor anything the helper wrote names the url's topic
        self.assertNotIn("fleet-topic", out.getvalue())
        self.assertNotIn("ntfy-" + "t" * 20, out.getvalue())
        self.assertNotIn("fleet-topic", self.notice_doc()["message"])

    def test_a_missing_url_file_is_a_rollback_with_no_alert(self):
        run, out = self.program(wait_active_fails=True)
        self.assertEqual(run(), 1)
        self.assertIn("notify url file", out.getvalue())
        self.assertEqual(self.marker_doc()["state"], "rolled-back")

    # -- a cockpit that runs on worker-1 -------------------------------------

    def worker1_plan(self, **overrides):
        return self.plan(local_host="oracle-worker-1",
                         rollback_hosts=["vivobook", "oracle-main-fleet"],
                         **overrides)

    def test_the_cockpit_hosts_own_queue_and_runner_come_back_here(self):
        run, out = self.program(wait_active_fails=True,
                                rollback=self.worker1_plan())
        self.assertEqual(run(), 1)
        restarts = [event[1] for event in self.kinds("restart")]
        # the cockpit first (its own step), then this host's queue, runner and
        # active companion services, queue first, then the cockpit again on the
        # good build
        self.assertEqual(restarts[-5:], ["fleet-queue", "fleet-runner",
                                         "fleet-notify", "fleet-report",
                                         "fleet-cockpit"])
        # nothing is dialled at the cockpit's own host, and vivobook still is
        rolled = [line for kind, line in self.kinds("run") if line.startswith("ssh")]
        self.assertFalse([line for line in rolled if "oracle-worker-1" in line])
        self.assertTrue([line for line in rolled
                         if line.startswith("ssh vivobook git -C ~/fleet-run "
                                            "checkout")])
        self.assertIn("restarted fleet-queue here", out.getvalue())

    def test_the_other_rollback_still_restarts_the_remote_queue(self):
        run, out = self.program(wait_active_fails=True)
        self.assertEqual(run(), 1)
        restarts = [event[1] for event in self.kinds("restart")]
        self.assertNotIn("fleet-queue", restarts)
        rolled = [line for kind, line in self.kinds("run") if line.startswith("ssh")]
        self.assertTrue([line for line in rolled
                         if line.startswith("ssh oracle-worker-1 systemctl --user "
                                            "restart fleet-queue.service")])

    # -- the post-activation follow-up ---------------------------------------

    def followup_idle(self, prompt="run the acceptance check"):
        return {"do": "wait_idle", "active_turns_path": self.board,
                "cockpit_pid": os.getpid(), "timeout": 5.0, "poll": 0.01,
                "notices_path": self.notices, "sha": SHORT,
                "waiting_conversations": [], "followup": prompt}

    def test_a_successful_activation_leaves_the_followup_for_the_cockpit(self):
        run, out = self.program(idle=self.followup_idle())
        self.assertEqual(run(), 0)
        notice = self.notice_doc()
        self.assertEqual(notice["followup"], "run the acceptance check")
        self.assertNotIn("message", notice)
        self.assertEqual(stat.S_IMODE(os.stat(self.notices).st_mode), 0o600)

    def test_a_rollback_never_leaves_the_followup(self):
        run, out = self.program(idle=self.followup_idle(),
                                wait_active_fails=True)
        self.assertEqual(run(), 1)
        notice = self.notice_doc()
        self.assertIn("rolled back", notice["message"])
        self.assertNotIn("followup", notice)


class ActivationNoticesTest(unittest.TestCase):
    """The restarted cockpit tells each waiting chat once and forgets it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = CockpitStore(root / "home")
        projects = root / "projects"
        projects.mkdir()
        repo = projects / "alpha"
        repo.mkdir()
        (repo / "README.md").write_text("alpha\n")
        self.store.add_project("alpha", str(repo), None, "local")
        self.first = self.store.create_conversation("alpha", "sid-one")
        self.second = self.store.create_conversation("alpha", "sid-two")
        self.path = str(root / "activation_notices.json")

    def write(self, document, path=None):
        target = path or self.path
        with open(target, "w", encoding="utf-8") as handle:
            if isinstance(document, str):
                handle.write(document)
            else:
                json.dump(document, handle)
        return target

    def notes(self, conversation_id):
        return [message for message in self.store.read_messages(conversation_id)
                if message["role"] == "system"]

    def test_each_waiting_chat_is_told_once_and_the_file_is_removed(self):
        self.write({"sha": SHORT, "created": 1.0,
                    "conversations": [self.first["id"], self.second["id"],
                                      self.first["id"]]})
        delivered = cockpit_server.deliver_activation_notices(self.store, self.path)
        self.assertEqual(delivered, 2)
        self.assertFalse(os.path.exists(self.path))
        for conversation_id in (self.first["id"], self.second["id"]):
            notes = self.notes(conversation_id)
            self.assertEqual(len(notes), 1, conversation_id)
            self.assertEqual(notes[0]["text"],
                             "Fleet updated to %s and the cockpit restarted." % SHORT)
        # Idempotent: the file is gone, so a later restart repeats nothing.
        self.assertEqual(cockpit_server.deliver_activation_notices(self.store,
                                                                   self.path), 0)
        self.assertEqual(len(self.notes(self.first["id"])), 1)

    def test_no_sha_means_the_plain_note(self):
        self.write({"sha": "", "conversations": [self.first["id"]]})
        self.assertEqual(cockpit_server.deliver_activation_notices(self.store,
                                                                   self.path), 1)
        self.assertEqual(self.notes(self.first["id"])[0]["text"],
                         "Fleet updated and the cockpit restarted.")

    def test_a_deleted_chat_does_not_stop_the_others(self):
        self.write({"sha": SHORT,
                    "conversations": ["conv-gone-0000", self.second["id"]]})
        self.assertEqual(cockpit_server.deliver_activation_notices(self.store,
                                                                   self.path), 1)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(len(self.notes(self.second["id"])), 1)

    def test_a_missing_corrupt_or_shapeless_file_never_fails_startup(self):
        missing = os.path.join(os.path.dirname(self.path), "not-there.json")
        self.assertEqual(cockpit_server.deliver_activation_notices(self.store,
                                                                   missing), 0)
        for document in ("{not json", "[1, 2, 3]", "", '{"sha": 1}'):
            target = self.write(document)
            self.assertEqual(cockpit_server.deliver_activation_notices(
                self.store, target), 0, document)
            self.assertFalse(os.path.exists(target), document)
        self.assertEqual(cockpit_server.deliver_activation_notices(self.store, ""), 0)
        self.assertEqual(self.notes(self.first["id"]), [])

    # -- the rollback's own note -------------------------------------------

    def boss(self):
        return self.store.create_conversation("alpha", "sid-boss", pinned=True,
                                              title="boss")

    def test_a_rollback_message_reaches_the_pinned_boss_conversation(self):
        boss = self.boss()
        message = ("Activation of %s failed its health check (wait_active: "
                   "fleet-cockpit did not come back active) and was rolled back "
                   "to %s. The fleet is running %s again."
                   % (SHORT, PREV_SHORT, PREV_SHORT))
        self.write({"sha": SHORT, "conversations": [], "message": message})
        self.assertEqual(cockpit_server.deliver_activation_notices(
            self.store, self.path), 1)
        self.assertFalse(os.path.exists(self.path))
        notes = self.notes(boss["id"])
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["text"], message)
        self.assertIn("rolled back", notes[0]["text"])
        # the plain upgrade note is not invented for anybody else
        self.assertEqual(self.notes(self.first["id"]), [])

    def test_a_rollback_message_naming_the_boss_is_told_to_it_once(self):
        boss = self.boss()
        self.write({"sha": SHORT, "conversations": [boss["id"]],
                    "message": "Activation of %s failed and was rolled back to "
                               "%s." % (SHORT, PREV_SHORT)})
        self.assertEqual(cockpit_server.deliver_activation_notices(
            self.store, self.path), 1)
        self.assertEqual(len(self.notes(boss["id"])), 1)

    def test_a_plain_note_is_never_sent_to_the_boss_just_because_it_exists(self):
        boss = self.boss()
        self.write({"sha": SHORT, "conversations": [self.first["id"]]})
        self.assertEqual(cockpit_server.deliver_activation_notices(
            self.store, self.path), 1)
        self.assertEqual(len(self.notes(self.first["id"])), 1)
        self.assertEqual(self.notes(boss["id"]), [])

    # -- the post-activation follow-up ---------------------------------------

    def start(self, document):
        """Deliver one notice file, then start whatever follow-up it left."""
        self.write(document)
        notices = {}
        cockpit_server.deliver_activation_notices(self.store, self.path, notices)
        calls = []
        started = cockpit_server.start_activation_followup(
            SimpleNamespace(store=self.store), notices,
            start=lambda state, conversation_id, prompt: calls.append(
                (conversation_id, prompt)))
        return calls, started

    def test_a_successful_activation_starts_one_turn_in_the_boss_chat(self):
        boss = self.boss()
        calls, started = self.start({"sha": SHORT, "conversations": [],
                                     "followup": "run the acceptance check"})
        self.assertEqual(calls, [(boss["id"],
                                  "run the acceptance check")])
        self.assertEqual(started, boss["id"])
        # exactly once: the note is gone, so the next startup starts nothing
        calls, started = self.start({"sha": SHORT, "conversations": []})
        self.assertEqual((calls, started), ([], ""))

    def test_a_rollback_never_starts_the_followup(self):
        boss = self.boss()
        calls, started = self.start({
            "sha": SHORT, "conversations": [],
            "message": "Activation of %s failed and was rolled back to %s."
                       % (SHORT, PREV_SHORT),
            "followup": "run the acceptance check"})
        self.assertIn("rolled back", self.notes(boss["id"])[0]["text"])
        self.assertEqual((calls, started), ([], ""))

    def test_no_pinned_boss_conversation_starts_nothing(self):
        calls, started = self.start({"sha": SHORT, "conversations": [],
                                     "followup": "run the acceptance check"})
        self.assertEqual((calls, started), ([], ""))

    def test_a_busy_boss_chat_never_fails_startup(self):
        boss = self.boss()
        self.write({"sha": SHORT, "conversations": [],
                    "followup": "run the acceptance check"})
        notices = {}
        cockpit_server.deliver_activation_notices(self.store, self.path, notices)

        def busy(state, conversation_id, prompt):
            raise cockpit_server.HttpError(409, "busy")

        self.assertEqual(cockpit_server.start_activation_followup(
            SimpleNamespace(store=self.store), notices, start=busy), "")
        self.assertEqual(self.notes(boss["id"]), [])


class TestFleetUpdatingSignals(unittest.TestCase):
    """Server signals ``updating`` during activation drain and dispatches once after."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        projects = root / "projects"
        (projects / "alpha").mkdir(parents=True)
        self.store = CockpitStore(str(root / "cockpit"))
        self.store.add_project("alpha", str(projects / "alpha"), None, "local")
        self.chat = self.store.create_conversation("alpha", "sid-chat",
                                                   title="other chat")
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(projects),
            turns_dir=str(root / "turns"), active_turns=TurnBoard(),
            confirms=ConfirmBoard())

    def tearDown(self):
        self._tmp.cleanup()

    def test_fleet_updating_follows_drain_and_in_flight_marker_only(self):
        self.assertFalse(cockpit_server.fleet_updating(self.state))
        self.state.set_activation_draining(True, sha=SHA)
        self.assertTrue(cockpit_server.fleet_updating(self.state))
        self.state.set_activation_draining(False)
        self.assertFalse(cockpit_server.fleet_updating(self.state))

        marker = {"state": "in-flight", "updated": time.time()}
        self.state.admin_executor = SimpleNamespace(
            activation_marker=lambda: dict(marker))
        self.assertTrue(cockpit_server.fleet_updating(self.state))
        marker["state"] = "waiting"
        self.assertFalse(cockpit_server.fleet_updating(self.state))
        marker["state"] = "applied"
        self.assertFalse(cockpit_server.fleet_updating(self.state))

    def test_draining_503_carries_updating_payload(self):
        self.state.set_activation_draining(True, sha=SHA)
        with self.assertRaises(cockpit_server.HttpError) as caught:
            cockpit_server.start_async_turn(self.state, self.chat["id"], "hello")
        self.assertEqual(caught.exception.status, 503)
        self.assertTrue(caught.exception.payload.get("updating"))

    def test_job_status_view_reports_updating_and_dispatches_queued_once_after(self):
        cid = self.chat["id"]
        self.state.set_activation_draining(True, sha=SHA)
        view = self.state.queue_dispatcher.job_status_view(cid)
        self.assertTrue(view["updating"])

        # Enqueue while updating: held back during drain.
        self.store.enqueue_message(cid, "run after update", client_id="c_u1")
        started = []
        orig_start = cockpit_server.start_async_turn

        def fake_start(state, conv_id, text, auto=None, is_continue=False):
            started.append((conv_id, text))
            state.active_turns.start(conv_id, role="chat", provider="vibe", model="m")

        cockpit_server.start_async_turn = fake_start
        try:
            self.assertEqual(self.state.queue_dispatcher.maybe_dispatch(cid), "busy")
            self.assertEqual(started, [])
            self.assertEqual(len(self.store.list_queued_messages(cid)), 1)

            # Update finishes (drain off): queued message dispatches exactly once.
            self.state.set_activation_draining(False)
            self.assertFalse(self.state.queue_dispatcher.job_status_view(cid)["updating"])
            self.assertEqual(self.state.queue_dispatcher.maybe_dispatch(cid), "dispatched")
            self.assertEqual(started, [(cid, "run after update")])
            self.assertEqual(self.store.list_queued_messages(cid), [])
            # Duplicate client_id after dispatch never re-enqueues or re-sends.
            item, queued = self.store.enqueue_message(
                cid, "run after update", client_id="c_u1")
            self.assertTrue(item.get("duplicate"))
            self.assertEqual(queued, [])
            self.state.active_turns.finish(cid)
            self.assertEqual(self.state.queue_dispatcher.maybe_dispatch(cid), "idle")
            self.assertEqual(len(started), 1)
        finally:
            cockpit_server.start_async_turn = orig_start


class BusyWorkerOps(DrainOps):
    """A queue whose pre-flight names one runner that is still busy."""

    def __init__(self, busy="worker1"):
        super().__init__()
        self.busy = str(busy or "")

    def preflight(self):
        self.calls.append(("preflight",))
        if self.busy:
            raise admin.AdminError(409, "pre-flight failed: %s still has task "
                                        "t-busy" % self.busy)
        return True


class WaitingActivationTest(unittest.TestCase):
    """An activation that only waits for a busy runner: named, retried, never
    in the way of a queued chat message.

    Its marker says ``waiting`` (nothing was swapped, the same sha may be tried
    again), it names the runner it waits for and the followup it owes, it goes
    stale like every other marker, and the server retries it by itself the
    moment that runner is free.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        projects = root / "projects"
        (projects / "alpha").mkdir(parents=True)
        self.home = str(root / "admin-home")
        self.store = CockpitStore(str(root / "cockpit"))
        self.store.add_project("alpha", str(projects / "alpha"), None, "local")
        self.chat = self.store.create_conversation("alpha", "sid-chat",
                                                   title="other chat")
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(projects),
            turns_dir=str(root / "turns"), active_turns=TurnBoard(),
            confirms=ConfirmBoard())

    def executor(self, ops, spawn=None):
        worker = admin.AdminExecutor(
            ops=ops, run=FakeRunner(),
            spawn=spawn if spawn is not None else FakeSpawn(),
            home=self.home, repo_root="/repos")
        worker.drain_poll = 0.01
        worker.drain_timeout = 5.0
        worker.helper_drain_timeout = 1.0
        worker.configure_drain(
            active_turns_path=os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                                           "active_turns.json"),
            notices_path=os.path.join(self.home, "activation_notices.json"),
            cockpit_pid=os.getpid())
        self.state.admin_executor = worker
        return worker

    def marker_path(self):
        return os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                            admin.ACTIVATION_STATE_FILE)

    def write_marker(self, **fields):
        os.makedirs(os.path.dirname(self.marker_path()), exist_ok=True)
        with open(self.marker_path(), "w", encoding="utf-8") as handle:
            json.dump(fields, handle)

    def test_a_busy_runner_is_named_and_its_followup_kept(self):
        ops, spawn = BusyWorkerOps(), FakeSpawn()
        worker = self.executor(ops, spawn)
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA,
                                          "followup": "run the acceptance check"})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(spawn.scripts, [])
        marker = worker.activation_marker()
        self.assertEqual(marker["state"], "waiting")
        self.assertEqual(marker["waiting_for"], ["worker1"])
        self.assertEqual(marker["followup"], "run the acceptance check")

    def test_activation_waiting_for_names_the_runner_and_goes_stale(self):
        worker = self.executor(BusyWorkerOps())
        worker.record_activation(SHA, "waiting",
                                 waiting_for=["worker1", "worker1"],
                                 followup="run the acceptance check")
        self.assertEqual(cockpit_server.activation_waiting_for(self.state),
                         ["worker1"])
        view = self.state.queue_dispatcher.job_status_view(self.chat["id"])
        self.assertEqual(view["activation_waiting_for"], ["worker1"])
        # a merely waiting marker is not an update in progress
        self.assertFalse(view["updating"])
        # an applied marker names nobody
        worker.record_activation(SHA, "applied")
        self.assertEqual(cockpit_server.activation_waiting_for(self.state), [])
        # and one older than the stale window names nobody either
        self.write_marker(sha=SHA, state="waiting", waiting_for=["worker1"],
                          updated=time.time()
                          - cockpit_server.ACTIVATION_STALE_AFTER - 5)
        self.assertEqual(cockpit_server.activation_waiting_for(self.state), [])

    def test_the_waiting_activation_is_retried_once_the_runner_is_free(self):
        ops, spawn = BusyWorkerOps(), FakeSpawn()
        worker = self.executor(ops, spawn)
        with self.assertRaises(admin.AdminError):
            worker.run_risky("activate", {"sha": SHA,
                                          "followup": "run the acceptance check"})
        # the runner is still busy: the retry stands down and starts nothing
        self.assertFalse(cockpit_server.maybe_retry_waiting_activation(
            self.state, async_run=False))
        self.assertEqual(spawn.scripts, [])
        self.assertEqual(worker.activation_marker()["state"], "waiting")
        # the runner is free: the very same sha and followup are activated
        ops.busy = ""
        self.assertTrue(cockpit_server.maybe_retry_waiting_activation(
            self.state, async_run=False))
        self.assertEqual(len(spawn.scripts), 1)
        marker = worker.activation_marker()
        self.assertEqual((marker["sha"], marker["state"]), (SHA, "applied"))
        waits = [step for step in helper_payload(spawn.scripts[0])["steps"]
                 if step.get("do") == "wait_idle"]
        self.assertEqual(waits[0]["followup"], "run the acceptance check")
        # nothing is left waiting once it landed
        self.assertFalse(cockpit_server.maybe_retry_waiting_activation(
            self.state, async_run=False))
        self.assertEqual(len(spawn.scripts), 1)

    def test_the_dispatcher_tick_retries_the_waiting_activation_by_itself(self):
        ops, spawn = BusyWorkerOps(), FakeSpawn()
        worker = self.executor(ops, spawn)
        with self.assertRaises(admin.AdminError):
            worker.run_risky("activate", {"sha": SHA})
        ops.busy = ""
        # a tick with nothing queued anywhere still retries the activation
        self.assertEqual(self.state.queue_dispatcher.tick(), [])
        deadline = time.time() + 5.0
        while time.time() < deadline and not spawn.scripts:
            time.sleep(0.01)
        self.assertEqual(len(spawn.scripts), 1)
        self.assertEqual(worker.activation_marker()["state"], "applied")

    def test_a_stale_waiting_marker_is_forgotten_not_retried(self):
        ops, spawn = BusyWorkerOps(busy=""), FakeSpawn()
        worker = self.executor(ops, spawn)
        self.write_marker(sha=SHA, state="waiting", waiting_for=["worker1"],
                          updated=time.time()
                          - cockpit_server.ACTIVATION_STALE_AFTER - 5)
        self.assertFalse(cockpit_server.maybe_retry_waiting_activation(
            self.state, async_run=False))
        self.assertEqual(worker.activation_marker(), {})
        self.assertEqual(spawn.scripts, [])

    def test_a_drain_in_progress_holds_the_retry_back(self):
        ops, spawn = BusyWorkerOps(busy=""), FakeSpawn()
        worker = self.executor(ops, spawn)
        worker.record_activation(SHA, "waiting", waiting_for=["worker1"])
        self.state.set_activation_draining(True, sha=SHA)
        self.assertFalse(cockpit_server.maybe_retry_waiting_activation(
            self.state, async_run=False))
        self.assertEqual(spawn.scripts, [])
        self.state.set_activation_draining(False)
        self.assertTrue(cockpit_server.maybe_retry_waiting_activation(
            self.state, async_run=False))
        self.assertEqual(len(spawn.scripts), 1)


class AbandonedActivationTest(unittest.TestCase):
    """A helper whose wait for a live chat runs out abandons the activation.

    The cockpit is then not restarted while the trees are already swapped, so
    the marker is the only way out: it says ``abandoned`` and keeps the commit
    that ran before the *first* swap. The cockpit that is still running -- the
    one ``_activate`` armed the drain watch on -- stops draining, and the very
    same commit may be tried again with a rollback plan that still names that
    original commit rather than the target itself.
    """

    def setUp(self):
        self.home = temp_home()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.board = os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                                  "active_turns.json")
        self.notices = os.path.join(self.home, "activation_notices.json")

    # -- helpers -----------------------------------------------------------

    def marker_path(self):
        return os.path.join(self.home, admin.ACTIVATION_STATE_DIR,
                            admin.ACTIVATION_STATE_FILE)

    def marker(self):
        with open(self.marker_path(), encoding="utf-8") as handle:
            return json.load(handle)

    def executor(self, ops, run=None, spawn=None):
        worker = admin.AdminExecutor(
            ops=ops, run=run if run is not None else FakeRunner(),
            spawn=spawn if spawn is not None else FakeSpawn(),
            home=self.home, repo_root="/repos")
        worker.drain_poll = 0.01
        worker.drain_timeout = 5.0
        worker.helper_drain_timeout = 0.05
        worker.configure_drain(active_turns_path=self.board,
                               notices_path=self.notices,
                               cockpit_pid=os.getpid())
        return worker

    def busy_board(self, conversation_id=CHAT):
        """The board the helper reads: that chat is still answering, right now."""
        os.makedirs(os.path.dirname(self.board), exist_ok=True)
        now = time.time()
        with open(self.board, "w", encoding="utf-8") as handle:
            json.dump({"turns": {conversation_id: {
                "thinking": True, "started_at": now, "updated": now,
                "pid": os.getpid()}}}, handle)

    def run_helper(self, script):
        """Run the generated helper for real; the outside world is stubbed."""
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        namespace["RESUME_BACKOFF"] = 0.0
        namespace["POLL"] = 0.0
        namespace["systemctl"] = lambda *args: admin.CommandResult(0, "active")
        namespace["run"] = lambda argv, timeout=120: (0, "")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = namespace["main"]()
        return code, out.getvalue()

    def wait_for_drain(self, ops, draining=False, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if ops.draining is draining:
                return True
            time.sleep(0.01)
        return False

    # -- the tests ---------------------------------------------------------

    def test_a_wait_that_runs_out_lifts_the_drain_and_allows_the_retry(self):
        # The tree is already on the target, so the rollback plan is empty: the
        # abandoned marker has to travel on its own activation data.
        ops, spawn = DrainOps(), FakeSpawn()
        worker = self.executor(ops, TreeRunner(head=SHA), spawn)
        worker.run_risky("activate", {"sha": SHA})
        payload = helper_payload(spawn.scripts[0])
        self.assertNotIn("rollback", payload)
        self.assertEqual(payload["activation"]["sha"], SHA)
        self.assertTrue(ops.draining)
        # ``_activate`` armed the watcher itself: no test starts one.
        self.assertIsNotNone(worker._drain_watch)
        # The boss turn the activation answered outlasts the helper's wait.
        self.busy_board()
        code, out = self.run_helper(spawn.scripts[0])
        self.assertEqual(code, 1)
        self.assertIn("the cockpit is not restarted", out)
        marker = self.marker()
        self.assertEqual((marker["sha"], marker["state"]), (SHA, "abandoned"))
        self.assertEqual(stat.S_IMODE(os.stat(self.marker_path()).st_mode), 0o600)
        # The cockpit that is still running stops draining mode by itself.
        self.assertTrue(self.wait_for_drain(ops))
        # ... and the very same commit is not refused as "already applied".
        os.unlink(self.board)
        out = worker.run_risky("activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        self.assertEqual(len(spawn.scripts), 2)

    def test_a_timed_out_retry_still_rolls_back_to_the_original_commit(self):
        # First attempt: swapped to the target, then abandoned by the helper.
        ops, spawn = DrainOps(), FakeSpawn()
        worker = self.executor(ops, TreeRunner(), spawn)   # the tree is on PREV
        worker.run_risky("activate", {"sha": SHA})
        self.busy_board()
        self.run_helper(spawn.scripts[0])
        marker = self.marker()
        self.assertEqual((marker["state"], marker["prev_sha"]),
                         ("abandoned", PREV))
        self.assertTrue(self.wait_for_drain(ops))
        os.unlink(self.board)
        # The fleet-run tree is on the target now: its head is no rollback.
        target = TreeRunner(head=SHA)

        # A retry that finds a runner busy: nothing swapped, only waiting --
        # and it still remembers the commit the first swap replaced.
        busy = self.executor(BusyPreflightOps(), target, spawn)
        with self.assertRaises(admin.AdminError) as caught:
            busy.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        marker = self.marker()
        self.assertEqual((marker["state"], marker["prev_sha"]),
                         ("waiting", PREV))

        # A retry whose own in-process drain runs out: same answer, same memory.
        drained = self.executor(DrainOps([[boss_turn(), turn(CHAT)]]),
                                target, spawn)
        drained.drain_timeout = 0.05
        with self.assertRaises(admin.AdminError) as caught:
            drained.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        marker = self.marker()
        self.assertEqual((marker["state"], marker["prev_sha"]),
                         ("abandoned", PREV))

        # The next retry succeeds and hands the helper a real rollback plan:
        # the commit that ran before the first swap, never the target itself.
        out = self.executor(DrainOps(), target, spawn).run_risky(
            "activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        plan = helper_payload(spawn.scripts[-1])["rollback"]
        self.assertEqual(plan["activation_sha"], SHA)
        self.assertEqual(plan["rollback_sha"], PREV)

    def test_a_stale_waiting_marker_keeps_the_commit_to_roll_back_to(self):
        # First attempt: swapped to the target, then abandoned by the helper.
        ops, spawn = DrainOps(), FakeSpawn()
        worker = self.executor(ops, TreeRunner(), spawn)   # the tree is on PREV
        worker.run_risky("activate", {"sha": SHA})
        self.busy_board()
        self.run_helper(spawn.scripts[0])
        self.assertEqual(self.marker()["state"], "abandoned")
        self.assertTrue(self.wait_for_drain(ops))
        os.unlink(self.board)
        target = TreeRunner(head=SHA)

        # The retry finds a runner busy: nothing swapped, only waiting -- and
        # it still remembers the commit the first swap replaced.
        busy = self.executor(BusyPreflightOps(), target, spawn)
        with self.assertRaises(admin.AdminError) as caught:
            busy.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.marker()["state"], "waiting")

        # That runner stays busy past the stale window, and the tick that drops
        # the marker must not drop the commit with it: the tree is already on
        # the target, so forgetting it would leave no rollback at all.
        busy.record_activation(SHA, "waiting", waiting_for=["worker1"],
                               updated=time.time()
                               - cockpit_server.ACTIVATION_STALE_AFTER - 5)
        self.assertEqual(self.marker()["prev_sha"], PREV)
        self.assertFalse(cockpit_server.maybe_retry_waiting_activation(
            SimpleNamespace(admin_executor=busy), async_run=False))
        marker = self.marker()
        self.assertEqual((marker["state"], marker["prev_sha"]),
                         ("abandoned", PREV))
        self.assertEqual(len(spawn.scripts), 1)

        # The retry after it still hands the helper the original rollback plan.
        out = self.executor(DrainOps(), target, spawn).run_risky(
            "activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        plan = helper_payload(spawn.scripts[-1])["rollback"]
        self.assertEqual(plan["activation_sha"], SHA)
        self.assertEqual(plan["rollback_sha"], PREV)


if __name__ == "__main__":
    unittest.main()
