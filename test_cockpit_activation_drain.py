"""The activation drain: a fleet update never cuts a live chat off.

Three places have to agree for that to be true, so all three are tested here:
the in-process wait before anything is paused or swapped, the detached helper's
own wait before it restarts the cockpit under the turn that asked for the
activation, and the note the restarted cockpit leaves in every chat the drain
refused. Every poll and timeout is a fraction of a second: what is asserted is
the order and the outcome, never a real service or a real socket.
"""

import ast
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
from pathlib import Path

import cockpit_server
import fleet_cockpit_admin as admin
from fleet_cockpit_admin import ConfirmBoard
from fleet_cockpit_chat import TurnBoard
from fleet_cockpit_store import CockpitStore

SHA = "c7dfa7312b9e4f6a8d5c3b1e0f9a8b7c6d5e4f3a"
SHORT = SHA[:7]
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


if __name__ == "__main__":
    unittest.main()
