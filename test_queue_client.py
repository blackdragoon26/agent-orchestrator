"""Behavioral tests for queue_client.py against a real queue_server.py started
on 127.0.0.1 in a temp dir (the pattern from test_queue_server.py), a temp git
repo and a temp projects file.
Run from the repo root: python3 -m unittest -q test_queue_client
"""
import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.getcwd())

from queue_client import QueueClient, QueueError, task_from_fleet


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True).stdout


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("repo\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return git(path, "rev-parse", "HEAD").decode().strip()


class Server:
    """queue_server.py on 127.0.0.1 with --port 0, as in test_queue_server.py."""

    def __init__(self, tmp, tokens_doc):
        self.tmp = Path(tmp)
        self.tokens = self.tmp / "tokens.json"
        self.tokens.write_text(json.dumps(tokens_doc))
        os.chmod(self.tokens, 0o600)
        self.out = self.tmp / "server.out"
        self.err = self.tmp / "server.err"
        argv = [sys.executable, str(ROOT / "queue_server.py"), "--host", "127.0.0.1",
                "--port", "0", "--home", str(self.tmp / "home"), "--tokens", str(self.tokens)]
        self.proc = subprocess.Popen(argv, stdout=self.out.open("w"), stderr=self.err.open("w"),
                                     stdin=subprocess.DEVNULL, env=clean_env())
        self.base = None

    def wait_listening(self):
        deadline = time.time() + 15
        while time.time() < deadline:
            m = re.search(r"listening on (http://127\.0\.0\.1:\d+)", self.out.read_text())
            if m:
                self.base = m.group(1)
                return
            if self.proc.poll() is not None:
                raise AssertionError("server exited: " + self.err.read_text())
            time.sleep(0.05)
        raise AssertionError("server never printed its address")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


class QueueClientTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "sandbox"
        self.head = make_repo(self.repo)
        self.projects = self.tmp / "projects.json"
        self.projects.write_text(json.dumps(
            {"projects": [{"name": "sandbox", "path": str(self.repo)}]}))

        self.SUB = "tok-sub-" + secrets.token_hex(16)
        self.ACT = "tok-act-" + secrets.token_hex(16)
        self.VM = "tok-vm-" + secrets.token_hex(16)
        doc = {"submit": [h(self.SUB)], "actions": [h(self.ACT)], "runners": {"vm": h(self.VM)}}
        self.srv = Server(self.tmp, doc)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()
        self.url = self.srv.base

        self.token_file = self.tmp / "submit.token"
        self.token_file.write_text(self.SUB + "\n")
        os.chmod(self.token_file, 0o600)
        self.client = QueueClient(self.url, str(self.token_file))

    def fleet_task(self, task_id, **extra):
        line = {"task": "task for " + str(task_id)}
        if task_id is not None:
            line["id"] = task_id
        line.update(extra)
        return task_from_fleet(line, str(self.repo), str(self.projects))

    # -- task_from_fleet ---------------------------------------------------

    def test_task_from_fleet_maps_project_base_and_copies_fields(self):
        line = {"id": "t1", "task": "do it", "paths": "docs,README.md",
                "acceptance": "test -f docs", "priority": 5, "work_limit": 600}
        # a raw jsonl line works
        task = task_from_fleet(json.dumps(line), str(self.repo), str(self.projects))
        self.assertEqual(task, {"project": "sandbox", "base_sha": self.head, "task": "do it",
                                "id": "t1", "paths": "docs,README.md",
                                "acceptance": "test -f docs", "priority": 5,
                                "work_limit": 600})
        # a parsed object works too, and absent fields are simply not copied
        task2 = task_from_fleet({"task": "only task"}, str(self.repo), str(self.projects))
        self.assertEqual(task2, {"project": "sandbox", "base_sha": self.head,
                                 "task": "only task"})

    def test_task_from_fleet_expands_tilde_in_projects_file(self):
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.tmp)

        def restore_home():
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
        self.addCleanup(restore_home)
        projects = self.tmp / "projects-tilde.json"
        projects.write_text(json.dumps({"projects": [{"name": "sandbox", "path": "~/sandbox"}]}))
        task = task_from_fleet({"id": "x", "task": "t"}, str(self.repo), str(projects))
        self.assertEqual(task["project"], "sandbox")
        self.assertEqual(task["base_sha"], self.head)

    def test_unknown_repo_is_refused(self):
        other = self.tmp / "other-repo"
        make_repo(other)  # a real repo, so only the projects match can refuse it
        with self.assertRaises(ValueError) as cm:
            task_from_fleet({"id": "x", "task": "t"}, str(other), str(self.projects))
        self.assertIn("unknown repo", str(cm.exception))
        with self.assertRaises(ValueError):
            task_from_fleet({"id": "x", "task": "t"}, str(self.tmp), str(self.projects))

    def test_task_from_fleet_copies_the_short_name_or_its_title(self):
        task = task_from_fleet({"task": "t", "short_name": "panel-wrap"},
                               str(self.repo), str(self.projects))
        self.assertEqual(task["short_name"], "panel-wrap")
        # ``title`` is the other spelling of the same field
        task = task_from_fleet({"task": "t", "title": "panel-wrap"},
                               str(self.repo), str(self.projects))
        self.assertEqual(task["short_name"], "panel-wrap")
        # nothing invented when neither names one
        self.assertNotIn("short_name",
                         task_from_fleet({"task": "t"}, str(self.repo),
                                         str(self.projects)))

    # -- submit / status ----------------------------------------------------

    def test_submit_takes_a_short_name_of_its_own(self):
        task = self.fleet_task("t1")
        self.assertEqual(self.client.submit(task, short_name=" panel  wrap "),
                         "t1")
        self.assertEqual(self.client.status("t1")["short_name"], "panel wrap")
        # the dict is copied, never mutated in place
        self.assertNotIn("short_name", task)

    def test_submit_then_status_shows_queued_with_base_sha(self):
        task = self.fleet_task("t1", paths="docs", acceptance="true", priority=3)
        self.assertEqual(self.client.submit(task), "t1")
        doc = self.client.status("t1")
        self.assertEqual(doc["id"], "t1")
        self.assertEqual(doc["status"], "queued")
        self.assertEqual(doc["base_sha"], self.head)
        self.assertEqual(doc["project"], "sandbox")
        self.assertEqual(doc["priority"], 3)
        listing = self.client.status()
        self.assertEqual([t["id"] for t in listing], ["t1"])
        self.assertEqual(listing[0]["attempts"], [])

    def test_submit_batch_stops_at_first_error_and_names_the_task(self):
        tasks = [self.fleet_task("a"), self.fleet_task("b"), self.fleet_task("b")]
        with self.assertRaises(QueueError) as cm:
            self.client.submit_batch(tasks)
        self.assertIn("'b'", str(cm.exception))
        self.assertEqual(sorted(t["id"] for t in self.client.status()), ["a", "b"])

        bad = self.fleet_task("c")
        bad["base_sha"] = "not-a-sha"
        with self.assertRaises(QueueError) as cm:
            self.client.submit_batch([self.fleet_task("d"), bad])
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("c:", str(cm.exception))
        self.assertEqual([t["id"] for t in self.client.status()], ["a", "b", "d"])

    def test_requeue_and_cancel_via_actions(self):
        self.client.submit(self.fleet_task("rc"))
        self.assertEqual(self.client.status("rc")["status"], "queued")
        with self.assertRaises(QueueError) as cm:
            self.client.requeue("rc")  # a queued task cannot be requeued
        self.assertEqual(cm.exception.status, 400)
        self.client.cancel("rc")
        doc = self.client.status("rc")
        self.assertEqual(doc["status"], "cancelled")
        self.assertTrue(doc["cancel_confirmed"])
        self.client.requeue("rc")
        self.assertEqual(self.client.status("rc")["status"], "queued")
        with self.assertRaises(QueueError) as cm:
            self.client.cancel("nope")
        self.assertEqual(cm.exception.status, 404)

    # -- token handling -----------------------------------------------------

    def test_wrong_token_is_401_and_the_message_has_no_token(self):
        wrong = "wrong-" + secrets.token_hex(16)
        bad_file = self.tmp / "bad.token"
        bad_file.write_text(wrong + "\n")
        os.chmod(bad_file, 0o600)
        client = QueueClient(self.url, str(bad_file))
        with self.assertRaises(QueueError) as cm:
            client.status()
        self.assertEqual(cm.exception.status, 401)
        text = str(cm.exception) + " " + cm.exception.message
        self.assertNotIn(wrong, text)
        self.assertNotIn(self.SUB, text)

    def test_token_file_mode_0644_is_refused(self):
        os.chmod(self.token_file, 0o644)
        with self.assertRaises(ValueError) as cm:
            QueueClient(self.url, str(self.token_file))
        self.assertIn("group or others", str(cm.exception))

    def test_token_travels_only_as_bearer_header(self):
        seen = []

        class Spy(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        spy = ThreadingHTTPServer(("127.0.0.1", 0), Spy)
        threading.Thread(target=spy.serve_forever, daemon=True).start()
        self.addCleanup(spy.server_close)
        self.addCleanup(spy.shutdown)
        client = QueueClient("http://127.0.0.1:%d" % spy.server_port, str(self.token_file))
        self.assertEqual(client.status(), [])
        self.assertEqual(len(seen), 1)
        path, headers = seen[0]
        self.assertNotIn(self.SUB, path)
        self.assertEqual(headers.get("Authorization"), "Bearer " + self.SUB)
        for name, value in headers.items():
            if name.lower() != "authorization":
                self.assertNotIn(self.SUB, str(value))

    # -- benches ------------------------------------------------------------

    def test_benches_reads_the_queues_active_benches(self):
        state = {"status": 200, "body": {"benches": {"claude": 1234.5}}}

        class Benched(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps(state["body"]).encode()
                self.send_response(state["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        stub = ThreadingHTTPServer(("127.0.0.1", 0), Benched)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        client = QueueClient("http://127.0.0.1:%d" % stub.server_port,
                             str(self.token_file))
        self.assertEqual(client.benches(), {"claude": 1234.5})
        # an older queue server has no such route: no bench is claimed
        state.update(status=404, body={"error": "not found"})
        self.assertEqual(client.benches(), {})
        # a server that answers without the key says nothing either way
        state.update(status=200, body={"ok": True})
        self.assertEqual(client.benches(), {})
        # any other answer is still an error, never a silent "nothing benched"
        state.update(status=500, body={"error": "boom"})
        with self.assertRaises(QueueError) as cm:
            client.benches()
        self.assertEqual(cm.exception.status, 500)

    # -- transport rules ----------------------------------------------------

    def test_redirect_is_never_followed(self):
        seen = []

        class Thief(BaseHTTPRequestHandler):
            def log_message(self, *a):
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
            def log_message(self, *a):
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

        client = QueueClient("http://127.0.0.1:%d" % redirector.server_port,
                             str(self.token_file))
        with self.assertRaises(QueueError) as cm:
            client.status()
        self.assertEqual(cm.exception.status, 302)
        self.assertEqual(seen, [])  # the bearer token never reached the other host

    def test_proxy_variables_are_ignored(self):
        saved = {name: os.environ.get(name) for name in ("http_proxy", "HTTP_PROXY")}
        os.environ["http_proxy"] = "http://127.0.0.1:1"
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"

        def restore_proxies():
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore_proxies)
        client = QueueClient(self.url, str(self.token_file))
        self.assertEqual(client.submit(self.fleet_task("px")), "px")
        self.assertEqual(client.status("px")["status"], "queued")

    def test_every_request_has_a_timeout(self):
        class Slow(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                time.sleep(10)
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=slow.serve_forever, daemon=True).start()
        self.addCleanup(slow.server_close)
        self.addCleanup(slow.shutdown)
        client = QueueClient("http://127.0.0.1:%d" % slow.server_port,
                             str(self.token_file), timeout=0.5)
        start = time.monotonic()
        with self.assertRaises(QueueError) as cm:
            client.status()
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(cm.exception.status, 0)


if __name__ == "__main__":
    unittest.main()


class _FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _ScriptedOpener:
    """An opener that raises the scripted errors in order, then answers."""

    def __init__(self, errors, status=200, body=b"[]"):
        self.errors = list(errors)
        self.status = status
        self.body = body
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return _FakeResponse(self.status, self.body)


class ResetRetryTest(unittest.TestCase):
    """A reset on a read-only request is retried; nothing else ever is."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.token = "tok-" + secrets.token_hex(8)
        self.token_file = self.tmp / "submit.token"
        self.token_file.write_text(self.token + "\n")
        os.chmod(self.token_file, 0o600)

    def client(self, errors, status=200, body=b"[]"):
        client = QueueClient("http://queue.invalid:8787", str(self.token_file))
        opener = _ScriptedOpener(errors, status, body)
        client._opener = opener
        return client, opener

    def reset(self):
        return ConnectionResetError(104, "Connection reset by peer")

    def test_get_is_retried_after_a_connection_reset(self):
        client, opener = self.client([self.reset()])
        self.assertEqual(client.status(), [])
        self.assertEqual(opener.calls, 2)

    def test_get_is_retried_after_a_remote_disconnect(self):
        client, opener = self.client(
            [http.client.RemoteDisconnected("Remote end closed connection without response")])
        self.assertEqual(client.status(), [])
        self.assertEqual(opener.calls, 2)

    def test_get_is_retried_when_urllib_wraps_the_reset(self):
        client, opener = self.client([urllib.error.URLError(self.reset())])
        self.assertEqual(client.status(), [])
        self.assertEqual(opener.calls, 2)

    def test_get_succeeds_on_the_last_allowed_attempt(self):
        client, opener = self.client([self.reset(), self.reset()])
        self.assertEqual(client.status(), [])
        self.assertEqual(opener.calls, 3)

    def test_get_fails_cleanly_after_exhausting_the_retries(self):
        client, opener = self.client([self.reset(), self.reset(), self.reset()])
        with self.assertRaises(QueueError) as cm:
            client.status()
        self.assertEqual(cm.exception.status, 0)
        self.assertEqual(opener.calls, 3)
        text = str(cm.exception) + " " + cm.exception.message
        self.assertIn("cannot reach the queue at http://queue.invalid:8787", text)
        self.assertNotIn(self.token, text)
        self.assertNotIn("<redacted>", text)

    def test_post_is_never_retried(self):
        client, opener = self.client([self.reset()])
        task = {"project": "p", "base_sha": "a" * 40, "task": "t"}
        with self.assertRaises(QueueError) as cm:
            client.submit(task)
        self.assertEqual(cm.exception.status, 0)
        self.assertEqual(opener.calls, 1)
        self.assertNotIn(self.token, str(cm.exception))

    def test_a_non_reset_transport_error_is_not_retried(self):
        client, opener = self.client(
            [urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))])
        with self.assertRaises(QueueError) as cm:
            client.status()
        self.assertEqual(cm.exception.status, 0)
        self.assertEqual(opener.calls, 1)

    def test_an_http_error_answer_is_never_retried(self):
        client, opener = self.client([], status=500, body=b'{"error": "nope"}')
        with self.assertRaises(QueueError) as cm:
            client.status()
        self.assertEqual((cm.exception.status, cm.exception.message), (500, "nope"))
        self.assertEqual(opener.calls, 1)
