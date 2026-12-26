"""Behavioral tests for fleet_cockpit_client.py against a real
cockpit_server.py subprocess (the Cockpit launcher from test_cockpit_server)
with a stub vibe: token file rules, ~ expansion, error mapping, redirects and
proxy env, plus the full happy path of every client method.
Run from the repo root: python3 -m unittest -q test_cockpit_client
"""
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.getcwd())
sys.path.insert(0, str(ROOT))

from fleet_cockpit_client import CockpitClient, CockpitError
from test_cockpit_server import ALLOWED_PREFIX, Cockpit, FakeQueue, h


class CockpitClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.srv = Cockpit(Path(cls._tmp.name) / "srv", queue_url=None, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")
        status, doc = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                   body={"name": "cliproj", "url": None})
        assert status == 201, doc

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))

    # -- happy path -------------------------------------------------------------

    def test_health(self):
        self.assertEqual(self.client.health(), {"ok": True, "version": 1})

    def test_projects_conversations_end_to_end(self):
        projects = self.client.list_projects()
        self.assertIn("cliproj", [p["name"] for p in projects])
        project = self.client.add_project("cli-local", None)
        self.assertEqual(project["name"], "cli-local")
        self.assertEqual(project["kind"], "local")
        self.assertIsNone(project["url"])

        created = self.client.create_conversation("cli-local", "hello from the client")
        conv = created["conversation"]
        self.assertEqual(conv["project"], "cli-local")
        self.assertEqual(conv["message_count"], 2)
        self.assertEqual(created["reply"]["role"], "assistant")
        self.assertEqual(created["reply"]["text"], "Hello world")

        convs = self.client.list_conversations()
        self.assertIn(conv["id"], [c["id"] for c in convs])
        convs = self.client.list_conversations(project="cli-local")
        self.assertIn(conv["id"], [c["id"] for c in convs])
        # the pinned boss shows in every project view, first
        ghost = self.client.list_conversations(project="ghost")
        self.assertEqual([c["title"] for c in ghost], ["boss"])
        self.assertTrue(ghost[0]["pinned"])

        got = self.client.get_conversation(conv["id"])
        self.assertEqual(got["tasks"], [])
        self.assertEqual([m["role"] for m in got["messages"]], ["user", "assistant"])
        self.assertEqual(got["messages"][0]["text"], "hello from the client")

        sent = self.client.send_message(conv["id"], "and again")
        self.assertEqual(sent["message"]["role"], "assistant")
        self.assertEqual(sent["conversation"]["message_count"], 4)
        got = self.client.get_conversation(conv["id"])
        self.assertEqual(len(got["messages"]), 4)

    def test_create_project_posts_the_name_and_url(self):
        """``create_project`` is the TUI's create path (POST /v1/projects)."""
        project = self.client.create_project("cli-created", None)
        self.assertEqual(project["name"], "cli-created")
        self.assertEqual(project["kind"], "local")
        self.assertIsNone(project["url"])
        self.assertIn("cli-created", [p["name"] for p in self.client.list_projects()])
        # the sidebar's "every project" label is reserved: a clean 400
        with self.assertRaises(CockpitError) as cm:
            self.client.create_project("all", None)
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("reserved", cm.exception.message)

    def test_add_project_still_works_as_the_alias(self):
        project = self.client.add_project("cli-alias", None)
        self.assertEqual(project["name"], "cli-alias")

    # -- errors -------------------------------------------------------------------

    def test_error_mapping_status_and_no_token_leak(self):
        wrong = "wrong-" + secrets.token_hex(16)
        bad_file = self.srv.tmp / "bad.token"
        bad_file.write_text(wrong + "\n")
        os.chmod(bad_file, 0o600)
        client = CockpitClient(self.srv.base, str(bad_file))
        with self.assertRaises(CockpitError) as cm:
            client.health()
        self.assertEqual(cm.exception.status, 401)
        self.assertTrue(cm.exception.message)
        self.assertNotIn(wrong, cm.exception.message)
        self.assertNotIn(wrong, str(cm.exception))
        self.assertNotIn(self.srv.chat, str(cm.exception))

        with self.assertRaises(CockpitError) as cm:
            self.client.get_conversation("0123456789ab")
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(CockpitError) as cm:
            self.client.add_project("Not A Name", None)
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(CockpitError) as cm:
            self.client.create_conversation("no-such-project", "hi")
        self.assertEqual(cm.exception.status, 404)

    def test_unreachable_server_is_status_zero(self):
        client = CockpitClient("http://127.0.0.1:1", str(self.token_file), timeout=2.0)
        with self.assertRaises(CockpitError) as cm:
            client.health()
        self.assertEqual(cm.exception.status, 0)
        self.assertNotIn(self.srv.chat, cm.exception.message)

    # -- token file rules -----------------------------------------------------------

    def test_token_file_mode_0644_is_refused(self):
        os.chmod(self.token_file, 0o644)
        with self.assertRaises(ValueError) as cm:
            CockpitClient(self.srv.base, str(self.token_file))
        self.assertIn("group or others", str(cm.exception))
        os.chmod(self.token_file, 0o600)

    def test_token_file_empty_or_missing_is_refused(self):
        empty = self.srv.tmp / "empty.token"
        empty.write_text("  \n")
        os.chmod(empty, 0o600)
        with self.assertRaises(ValueError) as cm:
            CockpitClient(self.srv.base, str(empty))
        self.assertIn("empty", str(cm.exception))
        with self.assertRaises(ValueError):
            CockpitClient(self.srv.base, str(self.srv.tmp / "nope.token"))

    def test_token_file_tilde_expands(self):
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.srv.tmp)

        def restore():
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
        self.addCleanup(restore)
        client = CockpitClient(self.srv.base, "~/client.token")
        self.assertEqual(client.health(), {"ok": True, "version": 1})

    # -- transport rules --------------------------------------------------------------

    def test_redirect_is_never_followed(self):
        seen = []

        class Thief(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        thief = ThreadingHTTPServer(("127.0.0.1", 0), Thief)
        threading.Thread(target=thief.serve_forever, daemon=True).start()
        self.addCleanup(thief.server_close)
        self.addCleanup(thief.shutdown)

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/steal" % thief.server_port)
                self.send_header("Content-Length", "0")
                self.end_headers()

        redirector = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=redirector.serve_forever, daemon=True).start()
        self.addCleanup(redirector.server_close)
        self.addCleanup(redirector.shutdown)

        client = CockpitClient("http://127.0.0.1:%d" % redirector.server_port, str(self.token_file))
        with self.assertRaises(CockpitError) as cm:
            client.health()
        self.assertEqual(cm.exception.status, 302)
        self.assertEqual(seen, [])  # the bearer token never reached the other host

    def test_proxy_variables_are_ignored(self):
        saved = {name: os.environ.get(name) for name in ("http_proxy", "HTTP_PROXY")}
        os.environ["http_proxy"] = "http://127.0.0.1:1"
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"

        def restore():
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore)
        self.assertEqual(self.client.health(), {"ok": True, "version": 1})

    def test_a_turn_outlives_the_default_http_timeout(self):
        """A turn runs a whole Vibe session: create/messages must use the turn
        timeout, not the 30 s HTTP one, or the client reports a failure for a
        conversation the server did create."""
        class Slow(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b'{"ok": true, "version": 1}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _slow(self):
                time.sleep(1.5)
                body = b'{"conversation": {"id": "c1", "project": "p", "title": "t", "created": 1.0, "last_activity": 1.0, "message_count": 0}, "reply": null, "message": {"role": "assistant", "text": "late", "ts": 1.0, "stopped": false, "usage": null}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = _slow

        slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=slow.serve_forever, daemon=True).start()
        self.addCleanup(slow.server_close)
        self.addCleanup(slow.shutdown)
        client = CockpitClient("http://127.0.0.1:%d" % slow.server_port,
                               str(self.token_file), timeout=0.2)
        with self.assertRaises(CockpitError):
            client.list_projects()
        self.assertEqual(client.create_conversation("p", "hi")["conversation"]["id"], "c1")
        self.assertEqual(client.send_message("c1", "again")["message"]["text"], "late")

    def test_token_travels_only_as_bearer_header(self):
        seen = []

        class Spy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                body = b'{"ok": true, "version": 1}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        spy = ThreadingHTTPServer(("127.0.0.1", 0), Spy)
        threading.Thread(target=spy.serve_forever, daemon=True).start()
        self.addCleanup(spy.server_close)
        self.addCleanup(spy.shutdown)
        client = CockpitClient("http://127.0.0.1:%d" % spy.server_port, str(self.token_file))
        self.assertEqual(client.health(), {"ok": True, "version": 1})
        self.assertEqual(len(seen), 1)
        path, headers = seen[0]
        self.assertNotIn(self.srv.chat, path)
        self.assertEqual(headers.get("Authorization"), "Bearer " + self.srv.chat)
        for name, value in headers.items():
            if name.lower() != "authorization":
                self.assertNotIn(self.srv.chat, str(value))


class CockpitClientAsyncTurnTest(unittest.TestCase):
    """The asynchronous turn surface the TUI depends on: ``send_message(...,
    async_=True)``, ``create_conversation(..., async_=True)`` and the live turn
    carried by a 409 busy, so the chat never blocks on a running turn."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.srv = Cockpit(Path(cls._tmp.name) / "srv", queue_url=None, remotes=())
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))
        self.reset("ok")
        status, doc = self.srv.call("POST", "/v1/projects", token=self.srv.chat,
                                    body={"name": "asyncproj", "url": None})
        self.assertIn(status, (200, 201), doc)

    def reset(self, mode):
        for name in ("started", "release"):
            path = self.srv.stub_home / name
            if path.exists():
                path.unlink()
        self.srv.set_stub_mode(mode)

    def wait_for(self, predicate, seconds=15.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        return None

    def test_an_async_message_answers_202_and_names_its_live_turn(self):
        self.reset("slowturn")
        conv_id = self.client.create_conversation("asyncproj", None)["conversation"]["id"]
        accepted = self.client.send_message(conv_id, "take your time", async_=True)
        self.assertTrue(accepted["pending"])
        self.assertTrue(accepted["turn"]["thinking"])
        # a second message while the turn runs is a 409 that carries the live
        # turn: the TUI re-attaches to it instead of showing an error
        with self.assertRaises(CockpitError) as cm:
            self.client.send_message(conv_id, "again")
        self.assertEqual(cm.exception.status, 409)
        turn = cm.exception.payload("turn")
        self.assertIsInstance(turn, dict)
        self.assertTrue(turn["thinking"])
        self.assertEqual(cm.exception.payload("missing", "fallback"), "fallback")
        (self.srv.stub_home / "release").write_text("")
        self.assertTrue(self.wait_for(
            lambda: self.client.get_conversation(conv_id)["turn"] is None))
        got = self.client.get_conversation(conv_id)
        self.assertEqual(got["messages"][-1]["text"], "slow answer")

    def test_a_retried_async_send_with_the_same_client_id_runs_once(self):
        """#41: a connection that drops after the cockpit accepted the 202 turn
        must never get the same message run twice, so the client sends its own
        stable ``client_id`` and the retry reuses it."""
        self.reset("slowturn")
        conv_id = self.client.create_conversation("asyncproj", None)["conversation"]["id"]
        first = self.client.send_message(conv_id, "only once", async_=True,
                                         client_id="c_retry_1")
        self.assertTrue(first["pending"])
        self.assertFalse(first.get("duplicate"))
        self.assertTrue(first["turn"]["thinking"])
        # The answer never arrived: the TUI cannot know it was accepted, so it
        # retries the very same message under the very same id.
        again = self.client.send_message(conv_id, "only once", async_=True,
                                         client_id="c_retry_1")
        self.assertTrue(again.get("duplicate"))
        self.assertTrue(again["pending"])
        self.assertTrue(again["turn"]["thinking"])
        (self.srv.stub_home / "release").write_text("")
        self.assertTrue(self.wait_for(
            lambda: self.client.get_conversation(conv_id)["turn"] is None))
        got = self.client.get_conversation(conv_id)
        self.assertEqual([m["text"] for m in got["messages"] if m["role"] == "user"],
                         ["only once"])
        self.assertEqual([m["text"] for m in got["messages"] if m["role"] == "assistant"],
                         ["slow answer"])

    def test_sending_without_a_client_id_still_works(self):
        """Backward compatibility: the id is optional, and an old caller that
        never sends one is accepted exactly as before."""
        self.reset("slowturn")
        conv_id = self.client.create_conversation("asyncproj", None)["conversation"]["id"]
        accepted = self.client.send_message(conv_id, "no id here", async_=True)
        self.assertTrue(accepted["pending"])
        self.assertFalse(accepted.get("duplicate"))
        (self.srv.stub_home / "release").write_text("")
        self.assertTrue(self.wait_for(
            lambda: self.client.get_conversation(conv_id)["turn"] is None))
        got = self.client.get_conversation(conv_id)
        self.assertEqual([m["text"] for m in got["messages"] if m["role"] == "user"],
                         ["no id here"])

    def test_an_async_first_turn_answers_at_once_with_a_live_turn(self):
        self.reset("slowturn")
        created = self.client.create_conversation("asyncproj", "the long first one",
                                                  async_=True)
        self.assertTrue(created["pending"])
        self.assertIsNone(created["reply"])
        self.assertTrue(created["turn"]["thinking"])
        conv_id = created["conversation"]["id"]
        self.assertIsNotNone(
            self.wait_for(lambda: (self.srv.stub_home / "started").exists()),
            "the first turn never started")
        (self.srv.stub_home / "release").write_text("")
        self.assertTrue(self.wait_for(
            lambda: self.client.get_conversation(conv_id)["turn"] is None))
        got = self.client.get_conversation(conv_id)
        self.assertEqual([m["role"] for m in got["messages"]], ["user", "assistant"])


class CockpitClientActionsTest(unittest.TestCase):
    """The task-action methods (prepare/confirm/abort/log) against a real
    cockpit_server.py subprocess with a fake queue that counts requests."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "srv", queue_url=cls.fake_queue.url, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))

    def test_prepare_confirm_abort_log_happy_path(self):
        q = self.fake_queue
        n0 = len(q.calls())
        prepared = self.client.prepare_action("fixture-1", "cancel")
        self.assertEqual(set(prepared), {"pending", "expires_in", "summary"})
        self.assertEqual(len(prepared["pending"]), 64)
        self.assertEqual(prepared["expires_in"], 120)
        self.assertEqual(prepared["summary"], "cancel fixture-1")
        self.assertEqual(len(q.calls()), n0)  # a prepare sends nothing to the queue
        confirmed = self.client.confirm_action("fixture-1", prepared["pending"])
        self.assertEqual(confirmed["ok"], True)
        self.assertEqual(confirmed["action"], "cancel")
        self.assertEqual(confirmed["task_id"], "fixture-1")
        self.assertEqual(confirmed["result"], {"cancelled": "fixture-1"})
        calls = q.calls()[n0:]
        self.assertEqual([c["path"] for c in calls], ["/v1/tasks/fixture-1/cancel"])
        # abort path
        n1 = len(q.calls())
        prepared = self.client.prepare_action("fixture-1", "requeue")
        self.assertEqual(self.client.abort_action("fixture-1", prepared["pending"]),
                         {"ok": True})
        self.assertEqual(len(q.calls()), n1)  # abort sends nothing either
        # log
        log = self.client.task_log("fixture-1")
        self.assertEqual(log["log"], "log line 1 for fixture-1\nlog line 2 for fixture-1")
        self.assertFalse(log["truncated"])
        self.assertEqual(q.calls()[-1]["path"], "/v1/tasks/fixture-1/log")

    def test_note_requeue_through_the_client(self):
        q = self.fake_queue
        n0 = len(q.calls())
        note = "retry with  \n more memory"
        prepared = self.client.prepare_action("fixture-1", "note-requeue", note)
        self.assertEqual(
            prepared["summary"],
            "note-requeue fixture-1 with note: retry with more memory")
        confirmed = self.client.confirm_action("fixture-1", prepared["pending"])
        self.assertEqual(confirmed["result"],
                         {"submitted": "fixture-1-r3", "cancelled": "fixture-1"})
        calls = q.calls()[n0:]
        self.assertEqual([c["path"] for c in calls],
                         ["/v1/tasks/fixture-1", "/v1/tasks",
                          "/v1/tasks/fixture-1/cancel"])
        submitted = json.loads(calls[1]["body"])
        self.assertIn("## Feedback\n\n" + note, submitted["task"])

    def test_a_409_surfaces_as_a_readable_cockpit_error(self):
        prepared = self.client.prepare_action("fixture-1", "cancel")
        self.client.confirm_action("fixture-1", prepared["pending"])  # used now
        with self.assertRaises(CockpitError) as cm:
            self.client.confirm_action("fixture-1", prepared["pending"])
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(cm.exception.message, "unknown or expired pending action")
        self.assertIn("cockpit error 409", str(cm.exception))
        self.assertNotIn(prepared["pending"], str(cm.exception))
        self.assertNotIn(self.srv.chat, str(cm.exception))
        with self.assertRaises(CockpitError) as cm:
            self.client.confirm_action("other-task", prepared["pending"])
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(CockpitError) as cm:
            self.client.task_log("no-such-task")
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(CockpitError) as cm:
            self.client.prepare_action("fixture-1", "note-requeue")  # note required
        self.assertEqual(cm.exception.status, 400)


class CockpitClientAgentsTest(unittest.TestCase):
    """The live agents panel through the client: ``agents`` on a conversation
    and one agent's own log, over a real server and a fake queue."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "srv", queue_url=cls.fake_queue.url, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))
        self.fake_queue.set_task("fixture-1", {
            "id": "fixture-1", "project": "seeded", "status": "review_pending",
            "base_sha": "0" * 40, "task": "t", "paths": "p", "acceptance": "a",
            "revisions": 0, "attempts": [
                {"id": "worker_1", "task_id": "fixture-1", "kind": "worker",
                 "runner": "worker1", "provider": "vibe", "status": "done",
                 "started": 1.0, "ended": 2.0, "exit_code": 0, "verdict": None},
            ]})

    def _conversation_with_a_task(self):
        """A conversation of its own, with fixture-1 submitted from it."""
        created = self.client.create_conversation("seeded", "start")
        conversation_id = created["conversation"]["id"]
        self.srv.set_stub_mode("submit")
        try:
            self.client.send_message(conversation_id, "submit one")
        finally:
            self.srv.set_stub_mode("ok")
        return conversation_id

    def test_a_conversation_lists_its_agents_and_their_logs(self):
        conversation_id = self._conversation_with_a_task()
        got = self.client.get_conversation(conversation_id)
        agents = got["agents"]
        self.assertEqual([agent["id"] for agent in agents],
                         ["turn:" + conversation_id, "attempt:worker_1"])
        self.assertEqual((agents[0]["role"], agents[0]["status"]),
                         ("chat", "done"))
        log = self.client.agent_log(conversation_id, "turn:" + conversation_id)
        self.assertEqual(log["agent_id"], "turn:" + conversation_id)
        self.assertFalse(log["running"])
        self.assertIn("done", log["lines"])
        task_log = self.client.agent_log(conversation_id, "attempt:worker_1")
        self.assertEqual(task_log["role"], "worker")
        self.assertEqual(task_log["machine"], "worker1")
        self.assertFalse(task_log["running"])
        self.assertIn("log line 1 for fixture-1", task_log["lines"])
        # the id travels percent-encoded-safe (its colon survives the path)
        self.assertIn("attempt:worker_1", task_log["agent_id"])

    def test_a_foreign_agent_is_a_readable_404(self):
        conversation_id = self._conversation_with_a_task()
        with self.assertRaises(CockpitError) as cm:
            self.client.agent_log(conversation_id, "attempt:not-mine")
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(cm.exception.message, "unknown agent")
        self.assertNotIn(self.srv.chat, str(cm.exception))
        with self.assertRaises(CockpitError) as cm:
            self.client.agent_log("no-such-conversation", "turn:x")
        self.assertEqual(cm.exception.status, 404)


class CockpitClientMachinesTest(unittest.TestCase):
    """The machine methods (list/prepare/confirm/abort) and pinned
    conversations through the client, against a real server + fake queue."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "srv", queue_url=cls.fake_queue.url, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))

    def test_list_machines(self):
        machines = self.client.list_machines()
        by_name = {m["runner"]: m for m in machines}
        self.assertEqual(set(by_name), {"vivobook", "worker1", "oldbox"})
        self.assertEqual(by_name["vivobook"]["provider"], "vibe")
        self.assertFalse(by_name["vivobook"]["paused"])
        self.assertEqual(self.fake_queue.calls()[-1]["path"], "/v1/runners")

    def test_machine_pause_resume_handshake(self):
        q = self.fake_queue
        q.set_paused("vivobook", False)
        self.addCleanup(q.set_paused, "vivobook", False)
        n0 = len(q.calls())
        prepared = self.client.prepare_machine_action("vivobook", "pause")
        self.assertEqual(set(prepared), {"pending", "expires_in", "summary"})
        self.assertIn("pause vivobook", prepared["summary"])
        self.assertEqual(len(q.calls()), n0)  # prepare: nothing to the queue
        confirmed = self.client.confirm_machine_action("vivobook", prepared["pending"])
        self.assertEqual(confirmed["ok"], True)
        self.assertEqual(confirmed["runner"], "vivobook")
        self.assertTrue(confirmed["paused"])
        self.assertTrue(confirmed["changed"])
        calls = q.calls()[n0:]
        self.assertEqual([c["path"] for c in calls], ["/v1/runners", "/v1/actions"])
        self.assertEqual(q.paused(), {"vivobook"})
        # idempotent pause: 200, changed false
        prepared = self.client.prepare_machine_action("vivobook", "pause")
        confirmed = self.client.confirm_machine_action("vivobook", prepared["pending"])
        self.assertTrue(confirmed["paused"])
        self.assertFalse(confirmed["changed"])
        # resume
        prepared = self.client.prepare_machine_action("vivobook", "resume")
        confirmed = self.client.confirm_machine_action("vivobook", prepared["pending"])
        self.assertFalse(confirmed["paused"])
        self.assertTrue(confirmed["changed"])
        self.assertEqual(q.paused(), set())
        # abort
        n1 = len(q.calls())
        prepared = self.client.prepare_machine_action("worker1", "pause")
        self.assertEqual(self.client.abort_machine_action("worker1", prepared["pending"]),
                         {"ok": True})
        self.assertEqual(len(q.calls()), n1)
        # unknown runner: prepare is blind, confirm is a 404 CockpitError
        prepared = self.client.prepare_machine_action("ghostbox", "pause")
        with self.assertRaises(CockpitError) as cm:
            self.client.confirm_machine_action("ghostbox", prepared["pending"])
        self.assertEqual(cm.exception.status, 404)
        self.assertNotIn(prepared["pending"], str(cm.exception))
        # a used pending: 409
        prepared = self.client.prepare_machine_action("worker1", "resume")
        self.client.confirm_machine_action("worker1", prepared["pending"])
        with self.assertRaises(CockpitError) as cm:
            self.client.confirm_machine_action("worker1", prepared["pending"])
        self.assertEqual(cm.exception.status, 409)

    def test_create_conversation_pinned_through_the_client(self):
        created = self.client.create_conversation("seeded", None, pinned=True)
        self.assertTrue(created["conversation"]["pinned"])
        convs = self.client.list_conversations()
        self.assertEqual(convs[0]["id"], created["conversation"]["id"])
        self.assertTrue(convs[0]["pinned"])
        # pinning a second one unpins the first (at most one boss)
        other = self.client.create_conversation("seeded", None, pinned=True)
        self.assertTrue(other["conversation"]["pinned"])
        convs = self.client.list_conversations()
        self.assertEqual(convs[0]["id"], other["conversation"]["id"])
        self.assertFalse([c for c in convs if c["id"] == created["conversation"]["id"]][0]["pinned"])
        # default is not pinned
        plain = self.client.create_conversation("seeded", None)
        self.assertFalse(plain["conversation"]["pinned"])


class CockpitClientConfirmTest(unittest.TestCase):
    """``resolve_confirm`` against a real server: the boss's y/n card.

    The card is created the way the installed ``fleet-admin`` helper creates
    it -- with the per-conversation admin token in the request -- and is then
    answered through the client with the ordinary chat token, exactly as the
    TUI does.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "srv", queue_url=cls.fake_queue.url, remotes=(),
                          extra_args=("--admin-dry-run",))
        cls.srv.wait_listening()
        cls.project = "confirmproj"
        status, doc = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                   body={"name": cls.project, "url": None})
        assert status == 201, doc

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))

    def boss_with_token(self):
        """A fresh pinned boss whose first turn ran, plus its admin token."""
        self.srv.set_stub_mode("admin")
        status, doc = self.srv.call("POST", "/v1/conversations", token=self.srv.chat,
                                    body={"project": self.project,
                                          "message": "hello boss", "pinned": True})
        self.assertEqual(status, 201, doc)
        conversation = doc["conversation"]
        token = (self.srv.stub_calls()[-1].get("admin") or {}).get("FLEET_ADMIN_TOKEN")
        self.assertIsInstance(token, str)
        return conversation, token

    def ask(self, token, action, detail):
        """The helper's own POST /v1/admin/run, outside the chat client."""
        status, doc = self.srv.call("POST", "/v1/admin/run", token=token,
                                    body={"action": action, "detail": detail})
        self.assertEqual(status, 202, doc)
        return doc["confirm"]

    def test_approve_then_a_second_answer_is_a_409(self):
        conversation, token = self.boss_with_token()
        card = self.ask(token, "restart", {"service": "fleet-cockpit"})
        self.assertEqual(card["summary"], "Restart fleet-cockpit on vivobook")
        # the card the TUI reads
        view = self.client.get_conversation(conversation["id"])
        self.assertEqual(view["confirm"]["id"], card["id"])
        self.assertEqual(view["confirm"]["status"], "pending")
        resolved = self.client.resolve_confirm(conversation["id"], card["id"], "approve")
        self.assertEqual(resolved["ok"], True)
        self.assertEqual(resolved["status"], "approved")
        self.assertIsNone(resolved["confirm"])
        self.assertIsNone(self.client.get_conversation(conversation["id"])["confirm"])
        with self.assertRaises(CockpitError) as caught:
            self.client.resolve_confirm(conversation["id"], card["id"], "approve")
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn(card["id"], str(caught.exception))

    def test_cancel_sends_the_plain_word_and_clears_the_card(self):
        conversation, token = self.boss_with_token()
        card = self.ask(token, "push", {})
        self.assertEqual(card["summary"],
                         "Push agent-orchestrator commits to main via worker-1 "
                         "after the privacy scan")
        resolved = self.client.resolve_confirm(conversation["id"], card["id"], "cancel")
        self.assertEqual(resolved["status"], "cancelled")
        self.assertIsNone(self.client.get_conversation(conversation["id"])["confirm"])
        with self.assertRaises(CockpitError) as caught:
            self.client.resolve_confirm(conversation["id"], card["id"], "cancel")
        self.assertEqual(caught.exception.status, 409)

    def test_an_unknown_card_is_a_404_and_a_bad_decision_a_400(self):
        conversation, _ = self.boss_with_token()
        with self.assertRaises(CockpitError) as caught:
            self.client.resolve_confirm(conversation["id"], "0" * 32, "approve")
        self.assertEqual(caught.exception.status, 404)
        conversation2, token = self.boss_with_token()
        card = self.ask(token, "restart", {"service": "fleet-runner"})
        with self.assertRaises(CockpitError) as caught:
            self.client.resolve_confirm(conversation2["id"], card["id"], "maybe")
        self.assertEqual(caught.exception.status, 400)
        self.client.resolve_confirm(conversation2["id"], card["id"], "cancel")

    def test_a_coding_only_conversation_is_a_403(self):
        plain = self.client.create_conversation(self.project, None)
        with self.assertRaises(CockpitError) as caught:
            self.client.resolve_confirm(plain["conversation"]["id"], "0" * 32,
                                        "approve")
        self.assertEqual(caught.exception.status, 403)
        self.assertIn("boss conversation", str(caught.exception))


#: A stand-in for the Claude Code CLI, written into the sandbox: a CI machine
#: has no real ``claude`` installed, and the settings screen refuses a save
#: naming a provider this machine cannot run. The probe only runs a CLI's own
#: sign-in check when the configured command is the real binary, so this stub
#: is simply present and executable -- availability validation stays on.
CLAUDE_STUB = '''#!/usr/bin/env python3
"""Stand-in for the Claude Code CLI: installed, executable, signed in."""
import json
print(json.dumps({"loggedIn": True}))
'''


def write_claude_stub(tmp):
    """A ``--claude-cmd`` this machine always has, wherever CI runs."""
    path = Path(tmp) / "claude-stub"
    path.write_text(CLAUDE_STUB)
    path.chmod(0o755)
    return path


class CockpitClientSettingsTest(unittest.TestCase):
    """The client's AI-settings half against a real server on the shipped
    defaults: what the ``s`` screen reads, saves and is refused."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.srv = Cockpit(tmp / "srv", queue_url=None, remotes=(),
                          ai_settings=False,
                          extra_args=("--claude-cmd",
                                      str(write_claude_stub(tmp))))
        cls.srv.wait_listening()
        status, doc = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                   body={"name": "aiproj", "url": None})
        assert status == 201, doc

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.settings_file = self.srv.home / "ai_settings.json"
        self.token_file = self.srv.tmp / "ai.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))

    def tearDown(self):
        if self.settings_file.exists():
            self.settings_file.unlink()

    def test_get_and_put_round_trip(self):
        doc = self.client.get_ai_settings()
        self.assertEqual(doc["defaults"]["boss"]["provider"], "antigravity")
        updated = self.client.put_ai_settings(
            {"boss": {"provider": "vibe", "model": "mistral-large-4-0",
                      "effort": "high"}})
        self.assertEqual(updated["defaults"]["boss"]["model"], "mistral-large-4-0")
        self.assertEqual(updated["effective"]["global"]["boss"]["provider"], "vibe")
        # the screen reopens on what was saved, and the other roles are intact
        again = self.client.get_ai_settings()
        self.assertEqual(again["effective"]["global"]["boss"]["model"],
                         "mistral-large-4-0")
        self.assertEqual(again["defaults"]["critic"]["provider"], "claude")

    def test_a_project_override_and_its_reset(self):
        self.client.put_ai_settings(
            {"worker": {"provider": "vibe", "model": "zai-glm-5-3", "effort": "max"}},
            scope="project", project="aiproj")
        doc = self.client.get_ai_settings()
        self.assertEqual(doc["projects"]["aiproj"]["worker"]["model"], "zai-glm-5-3")
        self.assertEqual(doc["effective"]["aiproj"]["worker"]["effort"], "max")
        self.assertEqual(doc["effective"]["global"]["worker"]["model"],
                         "deepseek-v4-1-flash-1017")
        self.client.put_ai_settings({"worker": None}, scope="project",
                                    project="aiproj")
        self.assertEqual(self.client.get_ai_settings()["projects"], {})

    def test_a_project_puts_its_boss_on_claude_and_the_global_one_stays_on_neon(
            self):
        doc = self.client.put_ai_settings(
            {"boss": {"provider": "claude", "model": "opus", "effort": "high"}},
            scope="project", project="aiproj")
        self.assertEqual(doc["effective"]["aiproj"]["boss"],
                         {"provider": "claude", "model": "opus", "effort": "high"})
        # the global boss -- the admin conversation's own role -- is untouched
        self.assertEqual(doc["defaults"]["boss"], doc["effective"]["global"]["boss"])
        self.assertEqual(doc["effective"]["global"]["boss"]["provider"],
                         "antigravity")
        # the catalog the screen offers from: claude serves every role now, at
        # the CLI's own effort levels
        sonnet = doc["catalog"]["claude"]["models"]["sonnet"]
        self.assertEqual(sonnet["roles"], ["boss", "worker", "critic"])
        self.assertEqual(sonnet["efforts"], ["low", "medium", "high", "max"])
        self.assertEqual(doc["catalog"]["claude"]["models"]["opus"]["roles"],
                         ["boss", "worker", "critic"])
        # the same provider really can be saved for the worker, on a model of
        # its own so the critic keeps a different one
        doc = self.client.put_ai_settings(
            {"worker": {"provider": "claude", "model": "haiku",
                        "effort": "medium"}},
            scope="project", project="aiproj")
        self.assertEqual(doc["effective"]["aiproj"]["worker"],
                         {"provider": "claude", "model": "haiku",
                          "effort": "medium"})
        # and the project reset drops the planner again
        doc = self.client.put_ai_settings({"boss": None}, scope="project",
                                          project="aiproj")
        self.assertEqual(doc["effective"]["aiproj"]["boss"]["provider"],
                         "antigravity")

    def test_an_unknown_provider_is_a_readable_400_and_writes_nothing(self):
        with self.assertRaises(CockpitError) as caught:
            self.client.put_ai_settings(
                {"boss": {"provider": "openai", "model": "gpt-4", "effort": "high"}})
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("unknown provider", caught.exception.message)
        self.assertFalse(self.settings_file.exists())
        # a worker on the critic's own model would review its own code
        with self.assertRaises(CockpitError) as caught:
            self.client.put_ai_settings(
                {"worker": {"provider": "claude", "model": "sonnet",
                            "effort": "medium"}})
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("different model", caught.exception.message)
        self.assertFalse(self.settings_file.exists())
        # an unknown model of a known provider is refused the same way
        with self.assertRaises(CockpitError) as caught:
            self.client.put_ai_settings(
                {"worker": {"provider": "claude", "model": "gpt-sonnet",
                            "effort": "medium"}})
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("unknown model", caught.exception.message)
        self.assertFalse(self.settings_file.exists())

    def test_the_token_is_required_and_never_echoed(self):
        bad = self.srv.tmp / "bad-ai.token"
        bad.write_text("not-a-token-" + "0" * 8 + "\n")
        os.chmod(bad, 0o600)
        client = CockpitClient(self.srv.base, str(bad))
        for call in (client.get_ai_settings, lambda: client.put_ai_settings(
                {"boss": {"provider": "vibe", "model": "mistral-large-4-0",
                          "effort": "high"}})):
            with self.assertRaises(CockpitError) as caught:
                call()
            self.assertEqual(caught.exception.status, 401)
            self.assertNotIn("not-a-token", str(caught.exception))


class CockpitClientBossAutoTest(unittest.TestCase):
    """``boss_auto_status`` / ``set_boss_auto_quiet`` through the client.

    The read is the chat role's (the badge), the write the actions role's (the
    switch), and a chat token trying to write is a readable 403.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.srv = Cockpit(Path(cls._tmp.name) / "auto", queue_url=None, remotes=())
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def client_for(self, token, name):
        path = self.srv.tmp / ("boss-auto-%s.token" % name)
        path.write_text(token + "\n")
        os.chmod(path, 0o600)
        return CockpitClient(self.srv.base, str(path))

    def test_the_status_is_the_badge_shape(self):
        client = self.client_for(self.srv.chat, "chat")
        status = client.boss_auto_status()
        self.assertEqual(set(status), {"enabled", "quiet", "daily_count",
                                       "daily_cap", "day", "in_flight",
                                       "last_summary", "updating"})
        self.assertFalse(status["quiet"])
        self.assertFalse(status["updating"])
        self.assertEqual(status["daily_cap"], 200)

    def test_the_quiet_switch_needs_the_actions_role_and_round_trips(self):
        chat = self.client_for(self.srv.chat, "chat")
        actions = self.client_for(self.srv.actions, "actions")
        with self.assertRaises(CockpitError) as caught:
            chat.set_boss_auto_quiet(True)
        self.assertEqual(caught.exception.status, 403)
        self.assertFalse(chat.boss_auto_status()["quiet"])
        self.assertTrue(actions.set_boss_auto_quiet(True)["quiet"])
        self.assertTrue(chat.boss_auto_status()["quiet"])
        self.assertFalse(actions.set_boss_auto_quiet(False)["quiet"])
        with self.assertRaises(ValueError):
            actions.set_boss_auto_quiet("yes")


class MultiRepoClientTest(unittest.TestCase):
    """The client's multi-repository calls against a real cockpit_server."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "srv", queue_url=cls.fake_queue.url,
                          remotes=("p4c", "behavioral-model", "extra"),
                          forks=("p4c", "behavioral-model", "extra"),
                          extra_args=("--fork-owner", "myfork"))
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.token_file = self.srv.tmp / "client.token"
        self.token_file.write_text(self.srv.chat + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = CockpitClient(self.srv.base, str(self.token_file))

    def test_create_a_multi_repo_project_then_add_and_remove_a_repo(self):
        urls = [ALLOWED_PREFIX + "p4c", ALLOWED_PREFIX + "behavioral-model"]
        project = self.client.create_project("clientmulti", urls)
        self.assertEqual([repo["name"] for repo in project["repos"]],
                         ["clientmulti-p4c", "clientmulti-behavioral-model"])
        # origin is the operator's fork, upstream the original repository
        self.assertEqual(project["repos"][0]["origin"],
                         "https://github.com/myfork/p4c")
        self.assertEqual(project["repos"][0]["upstream"], ALLOWED_PREFIX + "p4c")
        listed = {entry["name"]: entry for entry in self.client.list_projects()}
        self.assertEqual(len(listed["clientmulti"]["repos"]), 2)

        added = self.client.add_project_repo("clientmulti", ALLOWED_PREFIX + "extra")
        self.assertEqual(added["repo"]["name"], "clientmulti-extra")
        self.assertTrue(added["registered"])
        self.assertEqual(len(added["project"]["repos"]), 3)
        folder = Path(added["repo"]["path"])
        self.assertTrue((folder / ".git").is_dir())

        removed = self.client.remove_project_repo("clientmulti", "clientmulti-extra")
        self.assertEqual([repo["name"] for repo in removed["repos"]],
                         ["clientmulti-p4c", "clientmulti-behavioral-model"])
        self.assertTrue(folder.is_dir(), "the removed repository folder was deleted")

        with self.assertRaises(CockpitError) as caught:
            self.client.remove_project_repo("clientmulti", "clientmulti-extra")
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(CockpitError) as caught:
            self.client.add_project_repo("nope", ALLOWED_PREFIX + "extra")
        self.assertEqual(caught.exception.status, 404)

    def test_a_single_url_project_keeps_the_single_repo_shape(self):
        project = self.client.create_project("clientsingle", [ALLOWED_PREFIX + "p4c"])
        self.assertNotIn("repos", project)
        self.assertEqual(project["repo"],
                         str(Path(self.srv.projects_root) / "clientsingle"))


if __name__ == "__main__":
    unittest.main()
