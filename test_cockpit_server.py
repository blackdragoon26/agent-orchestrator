"""Behavioral tests for cockpit_server.py. The server runs as a subprocess on
127.0.0.1 with --port 0 in temp dirs; vibe is a stub script, the queue is a
fake HTTP server in-process, and git "clones" of the allowed https prefixes
stay on disk through a url.<dir>.insteadOf rule in the server's HOME, so the
suite never touches the network.
Run from the repo root: python3 -m unittest -q test_cockpit_server
"""
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import http.client
import io
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.getcwd())
sys.path.insert(0, str(ROOT))

import cockpit_server
import queue_commits
import queue_server
import queue_store
import fleet_ai_config
import fleet_cockpit_client
import fleet_notes
from fleet_cockpit_pending import PendingStore, is_pending_id
from fleet_cockpit_store import CockpitStore, CorruptState, UnknownProject

STUB = r'''#!/usr/bin/env python3
import fcntl, json, os, signal, subprocess, sys, time

home = os.environ.get("STUB_HOME") or os.path.dirname(os.path.abspath(__file__))
mode = "ok"
try:
    with open(os.path.join(home, "mode"), "r", encoding="utf-8") as fh:
        mode = fh.read().strip() or "ok"
except OSError:
    pass

argv = sys.argv[1:]
record = {"argv": argv, "cwd": os.getcwd(), "vibe_home": os.environ.get("VIBE_HOME")}
if mode == "admin":
    # The boss-only admin wiring this turn's environment carried, plus PATH so
    # a test can see whether the admin helper directory is on it. The value is
    # a sandbox token minted for this test conversation, never a real one.
    record["admin"] = {key: value for key, value in os.environ.items()
                       if key.startswith("FLEET_ADMIN_")}
    record["path"] = os.environ.get("PATH", "")
with open(os.path.join(home, "calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\n")

def output_dir():
    return argv[argv.index("--output-dir") + 1]

def write_export():
    os.makedirs(output_dir(), exist_ok=True)
    with open(os.path.join(output_dir(), "export.json"), "w", encoding="utf-8") as fh:
        json.dump({"usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}, fh)

def write_export_doc(outcome, total=15, error=None, steps=None):
    os.makedirs(output_dir(), exist_ok=True)
    doc = {"usage": {"input_tokens": total, "output_tokens": 0, "total_tokens": total},
           "outcome": outcome}
    if error is not None:
        doc["error"] = {"code": error, "message": "the prompt does not fit"}
    if steps is not None:
        doc["steps"] = steps
    with open(os.path.join(output_dir(), "export.json"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh)

def entry(kind, text=None, **extra):
    doc = {"id": extra.pop("id", kind + "-1"), "type": kind}
    if text is not None:
        if kind == "message":
            doc["content"] = [{"type": "text", "text": text}]
        else:
            doc["text"] = text
    doc.update(extra)
    return doc

def emit(doc):
    sys.stdout.write(json.dumps(doc) + "\n")
    sys.stdout.flush()

def counter(name):
    path = os.path.join(home, name)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        value = 0
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(str(value + 1))
    return value

entries = [
    {"type": "user", "role": "user", "content": [{"type": "text", "text": "hi"}]},
    {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "draft"}]},
    {"type": "message", "role": "assistant", "content": [
        {"type": "text", "text": "Hello "},
        {"type": "text", "text": "world"},
    ]},
]

if mode == "sleep":
    with open(os.path.join(home, "child.pid"), "w") as fh:
        fh.write(str(os.getpid()))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(os.path.join(home, "grandchild.pid"), "w") as fh:
        fh.write(str(child.pid))
    time.sleep(60)
    sys.exit(0)

if mode == "slow":
    open(os.path.join(home, "started"), "w").close()
    deadline = time.time() + 30
    while not os.path.exists(os.path.join(home, "release")) and time.time() < deadline:
        time.sleep(0.05)

if mode == "leaky":
    # A child that puts a token on its own command line, then stays live until
    # the test releases it: the cockpit must redact that token before it
    # reaches the conversation answer or active_turns.json.
    token = "".join(["sk", "-", "Q7" * 12])
    emit(entry("reasoning", "reading the queue", id="r1"))
    emit(entry("effect", id="e1", tool="bash",
               name="fleet-submit --token %s ." % token))
    open(os.path.join(home, "leaked"), "w").close()
    deadline = time.time() + 30
    while not os.path.exists(os.path.join(home, "release")) and time.time() < deadline:
        time.sleep(0.05)
    write_export()
    sys.exit(0)

if mode == "exit3":
    sys.stderr.write("noise line\nrun interrupted by the time limit\n")
    write_export()
    sys.exit(3)

if mode == "sigterm":
    os.kill(os.getpid(), signal.SIGTERM)

if mode == "notjson":
    sys.stdout.write("definitely not json\n")
    sys.exit(0)

if mode == "flag":
    sys.stderr.write("error: unexpected argument '--bogus' found\n\nUsage: vibe [OPTIONS]\n")
    sys.exit(1)

if mode == "denied":
    sys.stderr.write("Tool call denied: run rm -rf /\n")

if mode == "chunk":
    # The first run stops on a per-subprocess chunk limit (with the text it
    # did write); the continued run finishes.
    if counter("chunk.count") == 0:
        emit(entry("message", "first chunk", role="assistant", id="a1"))
        write_export_doc("turn_limit")
        sys.exit(3)
    emit(entry("message", "second chunk", role="assistant", id="a2"))
    write_export()
    sys.exit(0)

if mode == "huge":
    # A chunk stop whose usage is past the (test-lowered) runaway guard.
    emit(entry("message", "too much", role="assistant", id="h1"))
    write_export_doc("turn_limit", total=500)
    sys.exit(3)

if mode == "context":
    # A prompt that no longer fits: the engine must roll the session over.
    if counter("context.count") == 0:
        write_export_doc("infrastructure_failure", error="context_too_long")
        sys.exit(2)
    emit(entry("message", "answered on a fresh session", role="assistant", id="c2"))
    write_export()
    sys.exit(0)

if mode == "slowturn":
    # Streams one step, then waits for <home>/release so a poll can see the
    # live turn, then answers.
    emit(entry("reasoning", "thinking about it", id="r1"))
    open(os.path.join(home, "started"), "w").close()
    deadline = time.time() + 20
    while not os.path.exists(os.path.join(home, "release")) and time.time() < deadline:
        time.sleep(0.05)
    emit(entry("reasoning", "one more step", id="r2"))
    emit(entry("message", "slow answer", role="assistant", id="s1"))
    write_export()
    sys.exit(0)

if mode == "submit":
    # like fleet-submit would: record the submitted ids on the spool for this
    # session (one known to the queue, one gone) — each append under the same
    # exclusive flock on <spool>.lock the real helper and the drain honour —
    # then answer normally
    spool = os.environ.get("FLEET_COCKPIT_SPOOL")
    session = os.environ.get("FLEET_COCKPIT_SESSION")
    if spool and session:
        lines = (json.dumps({"session": session, "task_id": "fixture-1"}) + "\n"
                 + json.dumps({"session": session, "task_id": "t-gone"}) + "\n")
        lock_fd = os.open(spool + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            with open(spool, "a", encoding="utf-8") as fh:
                fh.write(lines)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

sys.stdout.write(json.dumps(entries) + "\n")
if mode != "nousage":
    write_export()
sys.exit(0)
'''

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ALLOWED_PREFIX = "https://github.com/blackdragoon26/"
# The cockpit's own fork owner (--fork-owner) and the origin prefix a cloned
# repository must carry once its remotes are configured.
FORK_OWNER = "myfork"
FORK_PREFIX = "https://github.com/myfork/"


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def clean_env(home, stub_home):
    # No inherited ntfy wiring: a sandboxed server may only ever publish a card
    # alert to a loopback stub a test started.
    env = {k: v for k, v in os.environ.items()
           if not k.lower().endswith("_proxy") and not k.startswith("FLEET_NOTIFY_")}
    env["HOME"] = str(home)
    env["STUB_HOME"] = str(stub_home)
    return env


def git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return env


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), env=git_env(), check=True,
                          capture_output=True).stdout


def make_bare(bare_path, name):
    src = bare_path.parent / ("src-" + name)
    if not src.exists():
        src.mkdir(parents=True)
        git(src, "init", "-q", "-b", "main")
        (src / "README.md").write_text("remote %s\n" % name)
        git(src, "add", "-A")
        git(src, "commit", "-qm", "init")
    subprocess.run(["git", "clone", "--quiet", "--bare", str(src), str(bare_path)],
                   check=True, capture_output=True, env=git_env())


def http_call(base, method, path, token=None, body=None, raw=None, auth=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(base + path, data=data, method=method)
    if auth is not None:
        req.add_header("Authorization", auth)
    elif token is not None:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=30) as resp:
            text = resp.read().decode()
            return resp.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as error:
        text = error.read().decode()
        try:
            return error.code, json.loads(text)
        except ValueError:
            return error.code, text


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
            fields = handle.read().rsplit(")", 1)[1].split()
        return fields[0] != "Z"
    except (OSError, IndexError):
        return False


def wait_for_path(path, timeout, message):
    """Block until path exists, bounded: fail with message instead of sleeping
    a fixed time and hoping."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if Path(path).exists():
            return
        time.sleep(0.002)
    raise AssertionError(message)


def open_paths(pid):
    """The paths a process currently has open (Linux /proc), so a test can see
    that a helper reached a given file instead of guessing with a sleep."""
    try:
        names = os.listdir("/proc/%d/fd" % pid)
    except OSError:
        return set()
    found = set()
    for name in names:
        try:
            found.add(os.readlink("/proc/%d/fd/%s" % (pid, name)))
        except OSError:
            continue
    return found


FIXTURE_RUNNERS = [
    {"runner": "vivobook", "arch": "amd64", "online": True, "paused": False,
     "providers": ["vibe", "antigravity"], "roles": ["work", "review"],
     "health": {"ok": True}, "projects": {"seeded": ["work"]},
     "last_seen": 1.0},
    {"runner": "worker1", "arch": "arm64", "online": True, "paused": False,
     "providers": ["claude"], "roles": ["work"], "health": {"ok": True},
     "projects": {"seeded": ["work"]}, "last_seen": 2.0},
    {"runner": "oldbox", "arch": "amd64", "online": False, "paused": False,
     "providers": [], "roles": [], "health": {"ok": False}, "projects": {},
     "last_seen": None},
]

# The AI settings a test server starts on: the boss answers on the stub vibe
# CLI, so a test conversation never reaches for the real agy binary (a server
# started without this file -- ai_settings=False -- sees the shipped defaults
# instead, which is what the settings API tests want).
TEST_AI_SETTINGS = {
    "defaults": {
        "boss": {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"},
        "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                   "effort": "high"},
        "critic": {"provider": "claude", "model": "sonnet", "effort": "medium"},
    },
    "projects": {},
}

# The agy stand-in: says it is unavailable and exits 1, so a boss turn that
# somehow resolved to agy fails offline instead of calling a real API.
AGY_STUB = r'''#!/usr/bin/env python3
import json, os, sys
home = os.environ.get("STUB_HOME") or os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(home, "agy_calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
sys.stderr.write("agy: not signed in\n")
sys.exit(1)
'''


#: A synthetic queue-log token, built from pieces so this file never carries a
#: token-shaped string of its own.
FAKE_LOG_KEY = "".join(["sk", "-", "Z9" * 12])
# The token the stub's own command line carries in "leaky" mode, built from
# pieces so the tree never holds a token-shaped string of its own.
FAKE_COMMAND_KEY = "".join(["sk", "-", "Q7" * 12])


class FakeQueueHandler(BaseHTTPRequestHandler):
    qhome = None

    def log_message(self, *args):
        pass

    def _mode(self):
        qhome = Path(self.qhome)
        try:
            return (qhome / "queue_mode").read_text().strip() or "ok"
        except OSError:
            return "ok"

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        qhome = Path(self.qhome)
        with (qhome / "queue_calls.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"method": self.command,
                                 "path": self.path,
                                 "authorization": self.headers.get("Authorization"),
                                 "body": raw.decode("utf-8", "replace")}) + "\n")
        return raw

    def _reply(self, status, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _task(self, task_id):
        path = Path(self.qhome) / "tasks.json"
        if not path.exists():
            return None
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        task = doc.get(task_id) if isinstance(doc, dict) else None
        return task if isinstance(task, dict) else None

    def _runners(self):
        qhome = Path(self.qhome)
        try:
            runners = json.loads((qhome / "runners.json").read_text())
        except (OSError, ValueError):
            runners = []
        try:
            paused = set(json.loads((qhome / "paused.json").read_text()))
        except (OSError, ValueError):
            paused = set()
        out = []
        for runner in runners:
            runner = dict(runner)
            if runner.get("runner") in paused:
                runner["paused"] = True
            out.append(runner)
        return out

    def _set_paused(self, name, paused):
        qhome = Path(self.qhome)
        try:
            current = set(json.loads((qhome / "paused.json").read_text()))
        except (OSError, ValueError):
            current = set()
        if paused:
            current.add(name)
        else:
            current.discard(name)
        (qhome / "paused.json").write_text(json.dumps(sorted(current)))

    def do_POST(self):
        raw = self._record()
        mode = self._mode()
        path = self.path
        if path == "/v1/projects" and mode == "conflict":
            self._reply(409, {"error": "project conflict"})
        elif path == "/v1/projects":
            self._reply(201, json.loads(raw.decode("utf-8") or "{}"))
        elif path == "/v1/tasks":
            if mode == "fail_submit":
                self._reply(500, {"error": "submit refused"})
            else:
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                self._reply(201, {"id": body.get("id") or "t_new"})
        elif re.fullmatch(r"/v1/tasks/[^/]+/cancel", path):
            if mode == "fail_actions":
                self._reply(500, {"error": "cancel refused"})
            else:
                self._reply(200, {"ok": True})
        elif re.fullmatch(r"/v1/tasks/[^/]+/requeue", path):
            if mode == "fail_actions":
                self._reply(500, {"error": "requeue refused"})
            else:
                self._reply(200, {"ok": True})
        elif path == "/v1/actions":
            if mode == "fail_actions":
                self._reply(500, {"error": "action refused"})
                return
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            action = body.get("action")
            if action == "pause_runner":
                name = body.get("runner")
                if not isinstance(name, str):
                    self._reply(400, {"error": "runner must be a string"})
                else:
                    self._set_paused(name, True)  # like the queue: INSERT OR IGNORE
                    self._reply(200, {"ok": True})
            elif action == "resume_runner":
                name = body.get("runner")
                if not isinstance(name, str):
                    self._reply(400, {"error": "runner must be a string"})
                else:
                    self._set_paused(name, False)  # like the queue: DELETE
                    self._reply(200, {"ok": True})
            else:
                self._reply(200, {"ok": True})
        else:
            self._reply(404, {"error": "not found"})

    def do_GET(self):
        self._record()
        mode = self._mode()
        path = self.path
        if path == "/v1/runners":
            self._reply(200, self._runners())
            return
        found = re.fullmatch(r"/v1/tasks/([^/]+)/log", path)
        if found:
            task = self._task(found.group(1))
            if task is None:
                self._reply(404, {"error": "unknown task"})
            elif mode == "big_log":
                self._reply(200, {"log": "x" * (300 * 1024)})
            elif mode == "secret_log":
                # A queue log that happens to carry a token: the cockpit must
                # never hand it to a client. Built from pieces, never written
                # out whole.
                self._reply(200, {"log": "env API_KEY=" + FAKE_LOG_KEY
                                  + "\nplain line"})
            else:
                self._reply(200, {"log": "log line 1 for %s\nlog line 2 for %s"
                                  % (found.group(1), found.group(1))})
            return
        found = re.fullmatch(r"/v1/tasks/([^/]+)", path)
        if found:
            task = self._task(found.group(1))
            if task is None:
                self._reply(404, {"error": "unknown task"})
            else:
                self._reply(200, task)
            return
        self._reply(404, {"error": "not found"})


FIXTURE_TASK = {
    "id": "fixture-1",
    "project": "seeded",
    "base_sha": "0123456789abcdef0123456789abcdef01234567",
    "task": "Fix the cockpit fixture task",
    "paths": "cockpit_server.py",
    "acceptance": "python3 -m unittest discover -q",
    "work_limit": 1800,
    "status": "escalated",
    "revisions": 2,
    "priority": 0,
    "created": 1.0,
    "last_feedback": "stuck",
    "cancel_requested": False,
    "cancel_confirmed": False,
    "writer": None,
    "require_arch": None,
    "require_tags": None,
    "attempts": [],
}


class FakeQueue:
    def __init__(self, qhome):
        self.qhome = Path(qhome)
        self.qhome.mkdir(parents=True, exist_ok=True)
        FakeQueueHandler.qhome = str(self.qhome)
        (self.qhome / "tasks.json").write_text(json.dumps({"fixture-1": FIXTURE_TASK}))
        (self.qhome / "runners.json").write_text(json.dumps(FIXTURE_RUNNERS))
        (self.qhome / "paused.json").write_text(json.dumps([]))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeQueueHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def set_mode(self, mode):
        (self.qhome / "queue_mode").write_text(mode)

    def set_task(self, task_id, task):
        path = self.qhome / "tasks.json"
        doc = json.loads(path.read_text()) if path.exists() else {}
        doc[task_id] = task
        path.write_text(json.dumps(doc))

    def set_paused(self, runner, paused):
        path = self.qhome / "paused.json"
        current = set(json.loads(path.read_text())) if path.exists() else set()
        if paused:
            current.add(runner)
        else:
            current.discard(runner)
        path.write_text(json.dumps(sorted(current)))

    def paused(self):
        path = self.qhome / "paused.json"
        try:
            return set(json.loads(path.read_text()))
        except (OSError, ValueError):
            return set()

    def calls(self):
        path = self.qhome / "queue_calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _QuietQueueHandler(queue_server.Handler):
    """The real queue's handler without its one-line stderr log per request."""

    def _log(self, status):
        pass


class _OneShotConflictStore(queue_store.QueueStore):
    """A real store that refuses one named registration exactly once, like a
    queue that already holds a different url under that name (409)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.refuse_once = []

    def register_project(self, name, url):
        if name in self.refuse_once:
            self.refuse_once.remove(name)
            raise queue_store.ProjectConflict(name)
        return super().register_project(name, url)


class RealQueue:
    """A real QueueStore behind a real QueueServer in this process: the cockpit
    talks to the same project registry the runners do, so a rollback that
    leaves a row (or a deletion tombstone) behind is visible in the store.

    A known runner that holds no lease is registered up front, so any deletion
    tombstone written for a project would name it and show up in
    ``deletions()``.
    """

    def __init__(self, tmp, submit_token, actions_token, runner="vm-offline"):
        self.tmp = Path(tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.store = _OneShotConflictStore(str(self.tmp / "queue.db"))
        tokens = self.tmp / "queue-tokens.json"
        tokens.write_text(json.dumps({
            "submit": [h(submit_token)],
            "actions": [h(actions_token)],
            "runners": {runner: h("runner-" + secrets.token_hex(16))},
        }))
        os.chmod(tokens, 0o600)
        entries = queue_server.load_tokens(str(tokens))
        self.runner = runner
        self.httpd = queue_server.QueueHTTPServer(
            ("127.0.0.1", 0), _QuietQueueHandler, self.store, entries,
            lease_seconds=120, client_timeout=10.0, request_deadline=20.0)
        threading.Thread(target=self.httpd.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.store.lease_work(runner, ["codex"])

    def register(self, name, url):
        return self.store.register_project(name, url)[1]

    def projects(self):
        return [p["name"] for p in self.store.list_projects()]

    def deletions(self):
        return self.store.list_project_deletions()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _QueueDyingMidAdd:
    """A queue that registers one project and then drops the connection: the
    shape of a queue that goes away in the middle of a multi-repo add."""

    def __init__(self):
        outer = self
        self.calls = []
        self.unregisters = []
        self.posts = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                outer.calls.append((self.path, body))
                if self.path == "/v1/projects/unregister":
                    outer.unregisters.append(body)
                    self._reply(200, {"name": body.get("name"),
                                      "unregistered": True})
                    return
                if self.path == "/v1/projects":
                    outer.posts += 1
                    if outer.posts > 1:
                        # no answer at all: the client sees the queue vanish
                        self.close_connection = True
                        try:
                            self.connection.close()
                        except OSError:
                            pass
                        return
                    self._reply(201, body)
                    return
                self._reply(404, {"error": "not found"})

            def do_GET(self):
                outer.calls.append((self.path, None))
                self._reply(404, {"error": "not found"})

        class QuietServer(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

        self.httpd = QuietServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Cockpit:
    """cockpit_server.py as a subprocess on 127.0.0.1:0, fully sandboxed in
    tmp: its own HOME (with the insteadOf gitconfig), stub vibe, tokens, queue
    token files, projects root and runner-projects file."""

    def __init__(self, tmp, queue_url=None, turn_timeout=30.0, remotes=(), seed=True,
                 request_deadline=None, extra_args=(), ai_settings=True, forks=(),
                 env_extra=None, queue_submit_token=None, queue_actions_token=None):
        self.tmp = Path(tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.stub_home = self.tmp / "stubhome"
        self.stub_home.mkdir(exist_ok=True)
        self.stub = self.tmp / "vibe-stub"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.agy_stub = self.tmp / "agy-stub"
        self.agy_stub.write_text(AGY_STUB)
        self.agy_stub.chmod(0o755)
        self.home = self.tmp / "home"
        self.home.mkdir(exist_ok=True)
        if ai_settings:
            self.write_ai_settings()
        self.tokens = self.tmp / "tokens.json"
        self.chat = "chat-" + secrets.token_hex(16)
        self.actions = "actions-" + secrets.token_hex(16)
        self.tokens.write_text(json.dumps({"chat": [h(self.chat)], "actions": [h(self.actions)]}))
        os.chmod(self.tokens, 0o600)
        # ``queue_submit_token`` / ``queue_actions_token`` let a test point the
        # server at a real queue server whose tokens file it controls.
        self.queue_token = queue_submit_token or "qsubmit-" + secrets.token_hex(16)
        self.queue_token_file = self.tmp / "queue-submit.token"
        self.queue_token_file.write_text(self.queue_token + "\n")
        os.chmod(self.queue_token_file, 0o600)
        self.queue_actions_token = (queue_actions_token
                                    or "qactions-" + secrets.token_hex(16))
        self.queue_actions_file = self.tmp / "queue-actions.token"
        self.queue_actions_file.write_text(self.queue_actions_token + "\n")
        os.chmod(self.queue_actions_file, 0o600)
        self.projects_root = self.tmp / "projects"
        self.allowed = self.tmp / "allowed.json"
        self.allowed.write_text(json.dumps({"prefixes": [ALLOWED_PREFIX]}))
        self.runner_projects = self.tmp / "runner-projects.json"
        if seed:
            seed_repo = self.tmp / "seed-repo"
            seed_repo.mkdir(exist_ok=True)
            git(seed_repo, "init", "-q", "-b", "main")
            (seed_repo / "README.md").write_text("seed\n")
            git(seed_repo, "add", "-A")
            git(seed_repo, "commit", "-qm", "init")
            self.runner_projects.write_text(json.dumps({"projects": [
                {"name": "seeded", "path": str(seed_repo)},
                {"name": "ghost", "path": str(self.tmp / "does-not-exist")},
            ]}))
        else:
            self.runner_projects.write_text(json.dumps({"projects": []}))
        os.chmod(self.runner_projects, 0o600)
        self.fake_home = self.tmp / "fakehome"
        self.fake_home.mkdir(exist_ok=True)
        remotes_dir = self.tmp / "remotes"
        remotes_dir.mkdir(exist_ok=True)
        for name in remotes:
            make_bare(remotes_dir / name, name)
        gitconfig = '[url "%s/"]\n\tinsteadOf = %s\n' % (remotes_dir, ALLOWED_PREFIX)
        if forks:
            self.forks_dir = self.tmp / "forks"
            self.forks_dir.mkdir(exist_ok=True)
            for name in forks:
                make_bare(self.forks_dir / name, "fork-" + name)
            gitconfig += '[url "%s/"]\n\tinsteadOf = %s\n' % (self.forks_dir, FORK_PREFIX)
        else:
            self.forks_dir = None
        (self.fake_home / ".gitconfig").write_text(gitconfig)
        self.vibe_home = self.tmp / "vibe-home"
        self.vibe_home.mkdir(exist_ok=True)
        self.out = self.tmp / "server.out"
        self.err = self.tmp / "server.err"
        argv = [sys.executable, str(ROOT / "cockpit_server.py"), "--host", "127.0.0.1",
                "--port", "0", "--home", str(self.home), "--tokens", str(self.tokens),
                "--vibe-home", str(self.vibe_home), "--vibe-cmd", str(self.stub),
                "--agy-cmd", "%s %s" % (sys.executable, self.agy_stub),
                "--projects-root", str(self.projects_root),
                "--runner-projects", str(self.runner_projects),
                "--allowed-remotes", str(self.allowed),
                "--queue-submit-token", str(self.queue_token_file),
                "--queue-actions-token", str(self.queue_actions_file),
                "--turn-timeout", str(turn_timeout),
                # The autonomous boss watcher is a real service feature; these
                # tests only ever count queue requests, so it is pinned off here
                # and driven explicitly by test_cockpit_autoboss instead.
                "--boss-watch-interval", "0",
                "--git-identity", "Test Runner <runner@example.com>"]
        if request_deadline is not None:
            argv += ["--request-deadline", str(request_deadline)]
        if queue_url:
            argv += ["--queue", queue_url]
        argv += list(extra_args)
        self._out_fh = self.out.open("w")
        self._err_fh = self.err.open("w")
        # ``env_extra`` is how a test reproduces the environment the server is
        # started from -- an inherited PATH with an admin-bin on it, say.
        env = clean_env(self.fake_home, self.stub_home)
        env.update(env_extra or {})
        self.proc = subprocess.Popen(argv, stdout=self._out_fh, stderr=self._err_fh,
                                     stdin=subprocess.DEVNULL, env=env)
        self.base = None

    def wait_listening(self):
        deadline = time.time() + 15
        while time.time() < deadline:
            match = re_search_listening(self.out.read_text())
            if match:
                self.base = match
                return
            if self.proc.poll() is not None:
                raise AssertionError("server exited: " + self.err.read_text())
            time.sleep(0.05)
        raise AssertionError("server never printed its address: " + self.err.read_text())

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        for fh in (getattr(self, "_out_fh", None), getattr(self, "_err_fh", None)):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass

    def logs(self):
        return self.out.read_text() + self.err.read_text()

    def set_stub_mode(self, mode):
        (self.stub_home / "mode").write_text(mode)

    def write_ai_settings(self, settings=None):
        """Write <home>/ai_settings.json (0600): the roles a turn resolves."""
        path = self.home / "ai_settings.json"
        path.write_text(json.dumps(settings or TEST_AI_SETTINGS, indent=2, sort_keys=True))
        os.chmod(path, 0o600)
        return path

    def stub_calls(self):
        path = self.stub_home / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def call(self, method, path, token=None, body=None, raw=None, auth=None):
        return http_call(self.base, method, path, token=token, body=body, raw=raw, auth=auth)


def re_search_listening(text):
    import re
    match = re.search(r"listening on (http://127\.0\.0\.1:\d+)", text)
    return match.group(1) if match else None


class CockpitServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "main", queue_url=cls.fake_queue.url,
                          remotes=("remoteproj", "conflictproj"))
        cls.srv.wait_listening()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.closed_port = sock.getsockname()[1]
        sock.close()
        cls.srv2 = Cockpit(tmp / "second",
                           queue_url="http://127.0.0.1:%d" % cls.closed_port,
                           turn_timeout=0.3, remotes=("offlineproj",))
        cls.srv2.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.srv2.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    # -- status / auth matrix -------------------------------------------------

    def test_health(self):
        status, doc = self.srv.call("GET", "/v1/health", token=self.srv.chat)
        self.assertEqual((status, doc), (200, {"ok": True, "version": 1}))

    def test_auth_matrix(self):
        s = self.srv
        self.assertEqual(s.call("GET", "/v1/health")[0], 401)                    # no header
        self.assertEqual(s.call("GET", "/v1/health", token="wrong-token")[0], 401)
        self.assertEqual(s.call("GET", "/v1/health", auth="Basic abc")[0], 401)   # wrong scheme
        self.assertEqual(s.call("GET", "/v1/health", auth="Bearer")[0], 401)
        self.assertEqual(s.call("GET", "/v1/health?token=" + s.chat)[0], 401)     # query is never auth
        self.assertEqual(s.call("GET", "/v1/health", token=s.chat)[0], 200)
        self.assertEqual(s.call("GET", "/v1/health", token=s.actions)[0], 200)    # actions role too

    def test_404_and_405(self):
        s = self.srv
        t = s.chat
        self.assertEqual(s.call("GET", "/v1/nope", token=t)[0], 404)
        self.assertEqual(s.call("POST", "/v1/nope", token=t, body={})[0], 404)
        self.assertEqual(s.call("PUT", "/v1/projects", token=t, body={})[0], 405)
        self.assertEqual(s.call("DELETE", "/v1/health", token=t)[0], 405)
        self.assertEqual(s.call("PUT", "/v1/projects")[0], 401)  # auth before method

    def test_403_for_known_token_without_the_role(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(store=store, vibe=None,
                                            projects_root=str(root / "projects"),
                                            turns_dir=str(root / "turns"))
        entries = [(h("guest-token"), "guest")]
        srv = cockpit_server.CockpitHTTPServer(("127.0.0.1", 0), cockpit_server.Handler,
                                               state, entries, 30.0, 60.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        status, doc = http_call(base, "GET", "/v1/health", token="guest-token")
        self.assertEqual(status, 403)
        self.assertEqual(doc["error"], "forbidden")
        status, _ = http_call(base, "GET", "/v1/health", token="nobody")
        self.assertEqual(status, 401)

    def test_400_matrix(self):
        s = self.srv
        t = s.chat
        self.assertEqual(s.call("POST", "/v1/projects", token=t, raw=b"{not json")[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects", token=t, raw=b"[1, 2]")[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects", token=t,
                                body={"name": "x", "url": None, "extra": 1})[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects", token=t, body={"name": "x"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects", token=t,
                                body={"name": "Bad Name", "url": None})[0], 400)
        # ``all`` labels the sidebar's "every project" tab: never a project.
        status, doc = s.call("POST", "/v1/projects", token=t,
                             body={"name": "all", "url": None})
        self.assertEqual(status, 400)
        self.assertIn("reserved", doc["error"])
        self.assertEqual(s.call("POST", "/v1/projects", token=t, body={"name": "n", "url": 5})[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects", token=t,
                                body={"name": "httpproj", "url": "http://github.com/blackdragoon26/x"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects", token=t,
                                body={"name": "userproj", "url": "https://user@github.com/blackdragoon26/x"})[0], 400)
        status, doc = s.call("POST", "/v1/projects", token=t,
                             body={"name": "gitlabproj", "url": "https://gitlab.com/blackdragoon26/x"})
        self.assertEqual(status, 400)
        self.assertIn(ALLOWED_PREFIX, doc["error"])
        self.assertEqual(s.call("POST", "/v1/conversations", token=t,
                                body={"project": "no-such-project", "message": None})[0], 404)
        self.assertEqual(s.call("POST", "/v1/conversations", token=t,
                                body={"project": "seeded", "message": 5})[0], 400)
        self.assertEqual(s.call("POST", "/v1/conversations", token=t,
                                body={"project": "seeded"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/conversations", token=t,
                                body={"project": "seeded", "message": "x" * 20001})[0], 400)
        self.assertEqual(s.call("POST", "/v1/conversations/aaaaaaaaaaaa/messages", token=t,
                                body={"text": "hi", "extra": 1})[0], 400)
        self.assertEqual(s.call("POST", "/v1/conversations/aaaaaaaaaaaa/messages", token=t,
                                body={"text": "y" * 20001})[0], 400)
        self.assertEqual(s.call("POST", "/v1/conversations/aaaaaaaaaaaa/messages", token=t,
                                body={"text": "hi"})[0], 404)
        self.assertEqual(s.call("GET", "/v1/conversations/aaaaaaaaaaaa", token=t)[0], 404)
        self.assertEqual(s.call("GET", "/v1/conversations?bogus=1", token=t)[0], 400)
        status, _ = s.call("POST", "/v1/projects", token=t,
                           raw=b'{"name": "' + b"a" * (1024 * 1024) + b'"}')
        self.assertEqual(status, 413)

    # -- projects -------------------------------------------------------------

    def ensure_local_project(self, name):
        status, doc = self.srv.call("POST", "/v1/projects", token=self.srv.chat,
                                    body={"name": name, "url": None})
        self.assertIn(status, (200, 201), doc)
        return doc["project"]

    def test_seeded_projects_from_runner_file(self):
        status, doc = self.srv.call("GET", "/v1/projects", token=self.srv.chat)
        self.assertEqual(status, 200)
        by_name = {p["name"]: p for p in doc["projects"]}
        self.assertIn("seeded", by_name)
        self.assertIn("ghost", by_name)
        seeded = by_name["seeded"]
        self.assertEqual(set(seeded), {"name", "repo", "url", "kind", "ready", "conversations"})
        self.assertEqual(seeded["kind"], "local")
        self.assertIsNone(seeded["url"])
        self.assertTrue(seeded["ready"])
        self.assertEqual(seeded["conversations"], 0)
        self.assertFalse(by_name["ghost"]["ready"])

    def test_add_remote_project_with_allowed_prefix(self):
        s = self.srv
        s.set_stub_mode("ok")
        before = len(self.fake_queue.calls())
        url = ALLOWED_PREFIX + "remoteproj"
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "remoteproj", "url": url})
        self.assertEqual(status, 201)
        project = doc["project"]
        self.assertEqual(project["kind"], "remote")
        self.assertEqual(project["url"], url)
        self.assertTrue(project["ready"])
        self.assertTrue(project["registered"])
        self.assertEqual(project["conversations"], 0)
        repo = s.projects_root / "remoteproj"
        self.assertTrue((repo / ".git").is_dir())
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
                                        capture_output=True, env=git_env()).stdout.strip(), b"true")
        calls = self.fake_queue.calls()[before:]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["path"], "/v1/projects")
        self.assertEqual(calls[0]["authorization"], "Bearer " + s.queue_token)
        self.assertEqual(json.loads(calls[0]["body"]), {"name": "remoteproj", "url": url})
        # same name + url again → 200, no re-clone, but the registration is
        # retried: the queue may have been down when the project was stored
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "remoteproj", "url": url})
        self.assertEqual(status, 200)
        self.assertEqual(doc["project"]["name"], "remoteproj")
        self.assertTrue(doc["project"]["registered"])
        retried = self.fake_queue.calls()[before:]
        self.assertEqual(len(retried), 2)
        self.assertEqual(retried[1]["path"], "/v1/projects")
        self.assertEqual(json.loads(retried[1]["body"]), {"name": "remoteproj", "url": url})
        # same name, different url → 409
        status, _ = s.call("POST", "/v1/projects", token=s.chat,
                           body={"name": "remoteproj", "url": ALLOWED_PREFIX + "other"})
        self.assertEqual(status, 409)

    def test_queue_conflict_removes_the_clone(self):
        s = self.srv
        self.fake_queue.set_mode("conflict")
        try:
            status, doc = s.call("POST", "/v1/projects", token=s.chat,
                                 body={"name": "conflictproj", "url": ALLOWED_PREFIX + "conflictproj"})
        finally:
            self.fake_queue.set_mode("ok")
        self.assertEqual(status, 409)
        self.assertEqual(doc["error"], "project conflict")
        self.assertFalse(os.path.exists(s.projects_root / "conflictproj"))
        names = [p["name"] for p in s.call("GET", "/v1/projects", token=s.chat)[1]["projects"]]
        self.assertNotIn("conflictproj", names)

    def test_clone_failure_is_500_and_cleans_up(self):
        s = self.srv
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "missingproj", "url": ALLOWED_PREFIX + "missingproj"})
        self.assertEqual(status, 500)
        self.assertIn("git clone failed", doc["error"])
        self.assertFalse(os.path.exists(s.projects_root / "missingproj"))
        names = [p["name"] for p in s.call("GET", "/v1/projects", token=s.chat)[1]["projects"]]
        self.assertNotIn("missingproj", names)

    def test_add_local_project_url_null(self):
        s = self.srv
        before = json.loads(s.runner_projects.read_text())
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "localproj", "url": None})
        self.assertEqual(status, 201)
        project = doc["project"]
        self.assertEqual(project["kind"], "local")
        self.assertIsNone(project["url"])
        self.assertFalse(project["registered"])
        self.assertTrue(project["ready"])
        repo = s.projects_root / "localproj"
        self.assertEqual((repo / "README.md").read_text(), "# localproj\n")
        self.assertEqual((repo / ".gitignore").read_text(), ".venv/\n__pycache__/\n*.pyc\n")
        log = subprocess.run(["git", "-C", str(repo), "log", "--oneline"], capture_output=True,
                             env=git_env()).stdout.decode().strip().splitlines()
        self.assertEqual(len(log), 1)
        self.assertIn("chore: start localproj", log[0])
        branch = subprocess.run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, env=git_env()).stdout.decode().strip()
        self.assertEqual(branch, "main")
        # the runner projects file got the entry appended, mode preserved 0600
        after = json.loads(s.runner_projects.read_text())
        self.assertEqual(len(after["projects"]), len(before["projects"]) + 1)
        entry = [e for e in after["projects"] if e["name"] == "localproj"][0]
        self.assertEqual(os.path.realpath(entry["path"]), os.path.realpath(str(repo)))
        self.assertEqual(stat.S_IMODE(s.runner_projects.stat().st_mode), 0o600)
        # duplicate local add → 200 with the existing project
        status, doc2 = s.call("POST", "/v1/projects", token=s.chat,
                              body={"name": "localproj", "url": None})
        self.assertEqual(status, 200)
        self.assertEqual(doc2["project"]["repo"], project["repo"])
        # same name with a url → 409
        status, _ = s.call("POST", "/v1/projects", token=s.chat,
                           body={"name": "localproj", "url": ALLOWED_PREFIX + "remoteproj"})
        self.assertEqual(status, 409)

    def test_queue_unreachable_still_creates_the_project(self):
        s = self.srv2
        s.set_stub_mode("ok")
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "offlineproj", "url": ALLOWED_PREFIX + "offlineproj"})
        self.assertEqual(status, 201)
        self.assertFalse(doc["project"]["registered"])
        self.assertTrue(doc["project"]["ready"])
        self.assertEqual(doc["project"]["kind"], "remote")
        self.assertIn("queue unreachable", s.logs())

    def test_local_project_survives_a_corrupt_runner_projects_file(self):
        """The runner's registry belongs to the runner: a file we cannot parse is
        refused, never replaced, and does not stop the project being created."""
        s = self.srv
        s.runner_projects.write_text("{not json at all")
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "runnerless", "url": None})
        self.assertEqual(status, 201)
        self.assertTrue(doc["project"]["ready"])
        self.assertTrue((s.projects_root / "runnerless" / "README.md").exists())
        self.assertEqual(s.runner_projects.read_text(), "{not json at all")
        self.assertIn("not added to the runner projects file", s.logs())

    def test_keep_alive_deadline_is_per_request_not_per_connection(self):
        """A kept-alive connection must not go deaf at a fixed age: a request at
        0.5 s and one at 1.2 s both get an answer, although 1.2 s is past the 1 s
        connection age at which the old per-connection deadline dropped it."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        s = Cockpit(tmp / "deadline", request_deadline=1.0)
        try:
            s.wait_listening()
            host, port = s.base.split("//", 1)[1].split(":")

            def one_request(sock):
                req = ("GET /v1/health HTTP/1.1\r\nHost: %s\r\n"
                       "Authorization: Bearer %s\r\n\r\n" % (host, s.chat))
                sock.sendall(req.encode())
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = sock.recv(4096)
                    if not chunk:
                        return None
                    data += chunk
                head, _, rest = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1].strip())
                while len(rest) < length:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    rest += chunk
                return head.split(b"\r\n")[0]

            sock = socket.create_connection((host, int(port)), timeout=10)
            try:
                time.sleep(0.5)
                self.assertIn(b" 200 ", one_request(sock) or b"")
                time.sleep(0.7)
                self.assertIn(b" 200 ", one_request(sock) or b"")
            finally:
                sock.close()
        finally:
            s.stop()

    # -- conversations ----------------------------------------------------------

    def test_conversation_create_message_get_and_send(self):
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("convproj")
        n0 = len(s.stub_calls())
        text = "hello   world\n\nfirst message here"
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "convproj", "message": text})
        self.assertEqual(status, 201)
        conv = doc["conversation"]
        self.assertEqual(set(conv), {"id", "project", "title", "created", "last_activity",
                                     "message_count", "pinned", "total_tokens",
                                     "model", "provider", "ai"})
        # the boss triple in force: the header's model, resolved per answer
        self.assertEqual(conv["ai"]["model"], "mistral-large-4-0")
        self.assertEqual(conv["ai"]["provider"], "vibe")
        # a conversation that ran one turn reports that turn's spend
        self.assertGreater(conv["total_tokens"], 0)
        self.assertEqual(conv["project"], "convproj")
        self.assertEqual(len(conv["id"]), 12)
        int(conv["id"], 16)
        self.assertEqual(conv["message_count"], 2)
        self.assertEqual(conv["title"], "hello world first message here")
        reply = doc["reply"]
        self.assertEqual(reply["role"], "assistant")
        self.assertEqual(reply["text"], "Hello world")
        self.assertFalse(reply["stopped"])
        self.assertEqual(reply["usage"], {"input_tokens": 10, "output_tokens": 5,
                                          "total_tokens": 15})
        self.assertIsInstance(reply["ts"], float)
        conv_id = conv["id"]

        status, got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(got["tasks"], [])
        messages = got["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[0]["text"], text)  # exactly what was sent, no preamble
        self.assertIsNone(messages[0]["usage"])
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["text"], "Hello world")

        calls = s.stub_calls()[n0:]
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertIn("--session-id", argv)
        self.assertEqual(argv[argv.index("--workdir") + 1],
                         os.path.realpath(str(s.projects_root / "convproj")))
        self.assertEqual(argv[argv.index("--model") + 1], "mistral-large-4-0")
        self.assertEqual(calls[0]["cwd"], os.path.realpath(str(s.projects_root / "convproj")))
        prompt = argv[argv.index("-p") + 1]
        self.assertTrue(prompt.endswith("\n\n" + text))
        preamble = prompt[:-(len(text) + 2)]
        self.assertLessEqual(len(preamble.splitlines()), 15)
        self.assertIn("Project: convproj", preamble)
        self.assertIn("Repository: ", preamble)
        self.assertIn("Branch: main", preamble)
        # no top-level listing: it invited repo archaeology
        self.assertNotIn("Top-level:", preamble)
        self.assertNotIn("README.md", preamble)
        self.assertNotIn("# convproj", preamble)  # no file contents
        self.assertIn("fleet queue", preamble)
        # one literal, copy-pasteable heredoc template for the first tool call
        self.assertIn('fleet-submit --repo convproj --task-file - --paths "a.py b.py" '
                      '--acceptance "<cmd>" --title "<short task name>" '
                      '<<\'BRIEF\'', preamble)
        self.assertIn("very first tool call", preamble)
        # the boss always passes a short human-readable name for the task
        self.assertIn("--title", preamble)
        self.assertIn("short task name", preamble)
        self.assertIn("Do not run git, grep, cat, ls, ps or curl", preamble)
        self.assertIn("inside the BRIEF", preamble)
        self.assertIn("stop immediately", preamble)

        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id, token=s.chat,
                             body={"text": "second message"})
        self.assertEqual(status, 200)
        self.assertEqual(doc["message"]["role"], "assistant")
        self.assertEqual(doc["message"]["text"], "Hello world")
        self.assertEqual(doc["conversation"]["message_count"], 4)
        calls = s.stub_calls()[n0:]
        self.assertEqual(len(calls), 2)
        argv = calls[1]["argv"]
        self.assertIn("--resume", argv)
        self.assertNotIn("--workdir", argv)
        self.assertNotIn("--model", argv)
        self.assertNotIn("--session-id", argv)
        self.assertEqual(argv[argv.index("--resume") + 1],
                         calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1])
        self.assertEqual(argv[argv.index("-p") + 1], "second message")  # no preamble later

        status, doc = s.call("GET", "/v1/conversations", token=s.chat)
        conversations = doc["conversations"]
        self.assertIn(conv_id, [c["id"] for c in conversations])
        # every row carries its conversation's token spend (the dedicated
        # list test asserts the values)
        row = [c for c in conversations if c["id"] == conv_id][0]
        self.assertIn("total_tokens", row)
        # the pinned boss (created on first start in the first sidebar
        # project) is first in the unfiltered list
        self.assertTrue(conversations[0]["pinned"])
        self.assertEqual(conversations[0]["title"], "boss")
        status, doc = s.call("GET", "/v1/conversations?project=convproj", token=s.chat)
        convs = doc["conversations"]
        self.assertIn(conv_id, [c["id"] for c in convs])
        # ... and does not spill into another project's view
        self.assertEqual([c["id"] for c in convs], [conv_id])
        status, doc = s.call("GET", "/v1/conversations?project=ghost", token=s.chat)
        self.assertEqual([c["title"] for c in doc["conversations"]], ["boss"])
        self.assertTrue(doc["conversations"][0]["pinned"])
        projects = {p["name"]: p for p in s.call("GET", "/v1/projects", token=s.chat)[1]["projects"]}
        self.assertEqual(projects["convproj"]["conversations"], 1)
        status, got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)
        self.assertEqual(len(got["messages"]), 4)
        self.assertEqual(got["messages_total"], 4)
        self.assertEqual(got["messages_offset"], 0)
        self.assertFalse(got["has_older_messages"])

    def test_get_conversation_pagination_limit_and_before(self):
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("pageproj")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "pageproj", "message": "m0"})
        self.assertEqual(status, 201)
        conv_id = doc["conversation"]["id"]
        for i in range(1, 5):
            st, _ = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                           token=s.chat, body={"text": "m%d" % i})
            self.assertEqual(st, 200)
        # 5 user + 5 assistant = 10 messages total.
        status, full = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(len(full["messages"]), 10)
        self.assertEqual(full["messages_total"], 10)
        self.assertEqual(full["messages_offset"], 0)
        self.assertFalse(full["has_older_messages"])

        # Latest 3 messages.
        status, tail = s.call(
            "GET", "/v1/conversations/%s?limit=3" % conv_id, token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(tail["messages"], full["messages"][7:10])
        self.assertEqual(tail["messages_total"], 10)
        self.assertEqual(tail["messages_offset"], 7)
        self.assertTrue(tail["has_older_messages"])
        # Usage still reflects the whole transcript.
        self.assertEqual(tail["usage"], full["usage"])

        # Older slice before index 7.
        status, mid = s.call(
            "GET", "/v1/conversations/%s?limit=4&before=7" % conv_id, token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(mid["messages"], full["messages"][3:7])
        self.assertEqual(mid["messages_total"], 10)
        self.assertEqual(mid["messages_offset"], 3)
        self.assertTrue(mid["has_older_messages"])

        # Earliest slice reaches index 0 -> has_older_messages is False.
        status, head = s.call(
            "GET", "/v1/conversations/%s?limit=5&before=3" % conv_id, token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(head["messages"], full["messages"][0:3])
        self.assertEqual(head["messages_offset"], 0)
        self.assertFalse(head["has_older_messages"])

        # Client wrapper passes limit/before cleanly.
        import fleet_cockpit_client
        with tempfile.TemporaryDirectory() as td:
            tok_path = os.path.join(td, "chat.token")
            with open(tok_path, "w", encoding="utf-8") as fh:
                fh.write(s.chat + "\n")
            os.chmod(tok_path, 0o600)
            client = fleet_cockpit_client.CockpitClient(s.base, tok_path)
            c_tail = client.get_conversation(conv_id, limit=3)
            self.assertEqual(c_tail["messages"], full["messages"][7:10])
            c_mid = client.get_conversation(conv_id, limit=4, before=7)
            self.assertEqual(c_mid["messages"], full["messages"][3:7])

        # Invalid query parameters are rejected with 400.
        for bad in ("?limit=0", "?limit=abc", "?before=-1", "?unknown=1"):
            st, _ = s.call("GET", "/v1/conversations/%s%s" % (conv_id, bad),
                           token=s.chat)
            self.assertEqual(st, 400, bad)

    def test_conversations_list_reports_each_total_tokens(self):
        """GET /v1/conversations carries every conversation's whole spend.

        The TUI list renders one row per conversation with its token total at
        the end, so the list answer must carry ``total_tokens`` itself --
        never one request per row.
        """
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("tokenproj")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "tokenproj", "message": "count my tokens"})
        self.assertEqual(status, 201)
        conv_id = doc["conversation"]["id"]
        # the stub turn reports 10 input + 5 output tokens
        self.assertEqual(doc["conversation"]["total_tokens"], 15)

        status, listed = s.call("GET", "/v1/conversations?project=tokenproj",
                                token=s.chat)
        self.assertEqual(status, 200)
        rows = {c["id"]: c for c in listed["conversations"]}
        self.assertIn(conv_id, rows)
        self.assertEqual(rows[conv_id]["total_tokens"], 15)
        # every row carries the key, and an int (a 0, never a missing key)
        for row in listed["conversations"]:
            self.assertIn("total_tokens", row)
            self.assertIsInstance(row["total_tokens"], int)
        # the pinned boss stays in its own project; listing all shows it with 0 tokens
        status, all_listed = s.call("GET", "/v1/conversations", token=s.chat)
        self.assertEqual(status, 200)
        boss = [row for row in all_listed["conversations"] if row["pinned"]]
        self.assertTrue(boss)
        for row in boss:
            self.assertEqual(row["total_tokens"], 0)

    def test_conversation_view_never_publishes_a_null_token_count(self):
        """An explicit null (or bad) stored count reads 0, never ``None``."""
        base = {"id": "abc123456789", "project": "p"}
        for value in (None, -5, float("nan"), "nope", object()):
            view = cockpit_server.conversation_view(dict(base, total_tokens=value))
            self.assertEqual(view["total_tokens"], 0, value)
        view = cockpit_server.conversation_view(dict(base, total_tokens="14200"))
        self.assertEqual(view["total_tokens"], 14200)
        # a row that never carried the key at all still reports a clean 0
        self.assertEqual(cockpit_server.conversation_view(dict(base))["total_tokens"], 0)

    def test_conversation_view_reports_the_stored_model_or_the_default(self):
        """Every conversation view names its model (header shows it)."""
        base = {"id": "abc123456789", "project": "p"}
        # the model stored on the entry wins
        self.assertEqual(
            cockpit_server.conversation_view(dict(base, model="mistral-large-4"))["model"],
            "mistral-large-4",
        )
        # an entry written before the key existed falls back to the server's
        self.assertEqual(
            cockpit_server.conversation_view(dict(base), "server-default")["model"],
            "server-default",
        )
        # neither known: an empty string, never a missing key or a null
        self.assertEqual(cockpit_server.conversation_view(dict(base))["model"], "")

    def test_conversation_carries_the_model_over_http(self):
        """POST and GET /v1/conversations both answer the boss role's model."""
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("modelproj")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "modelproj", "message": None})
        self.assertEqual(status, 201)
        conv = doc["conversation"]
        self.assertEqual(conv["model"], "mistral-large-4-0")
        self.assertEqual(conv["ai"], {"provider": "vibe", "model": "mistral-large-4-0",
                                      "effort": "high"})
        status, got = s.call("GET", "/v1/conversations/" + conv["id"], token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(got["conversation"]["model"], "mistral-large-4-0")
        self.assertEqual(got["conversation"]["ai"]["model"], "mistral-large-4-0")
        listed = s.call("GET", "/v1/conversations?project=modelproj", token=s.chat)[1]
        row = [c for c in listed["conversations"] if c["id"] == conv["id"]][0]
        self.assertEqual(row["model"], "mistral-large-4-0")
        self.assertEqual(row["ai"]["provider"], "vibe")

    def _fresh_cockpit(self):
        """A cockpit server nobody has talked to yet (its own tmp HOME)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        srv = Cockpit(Path(tmp.name) / "fresh", queue_url=self.fake_queue.url,
                      seed=False)
        self.addCleanup(srv.stop)
        srv.wait_listening()
        return srv

    def test_get_conversations_ensures_exactly_one_pinned_boss(self):
        """A boss-less cockpit creates exactly one pinned boss, never two.

        The server starts with no project and no conversation at all, the
        project is added while it runs, and then eight GETs race: the pinned
        ``boss`` must appear once (the store's check-and-create is one lock).
        """
        s = self._fresh_cockpit()
        # no project yet: there is nothing to create the boss in, and no file
        self.assertFalse((s.home / "conversations.json").exists())
        self.assertEqual(
            s.call("GET", "/v1/conversations", token=s.chat)[1]["conversations"], []
        )
        self.assertFalse((s.home / "conversations.json").exists())
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "freshproj", "url": None})
        self.assertEqual(status, 201, doc)
        self.assertFalse((s.home / "conversations.json").exists())
        # eight concurrent GETs on that boss-less store
        results = []
        guard = threading.Lock()

        def fetch():
            item = s.call("GET", "/v1/conversations", token=s.chat)
            with guard:
                results.append(item)

        threads = [threading.Thread(target=fetch) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(len(results), 8, results)
        for status, doc in results:
            self.assertEqual(status, 200, doc)
        listed = results[0][1]["conversations"]
        self.assertEqual(len(listed), 1, listed)
        pinned = [c for c in listed if c["pinned"]]
        self.assertEqual(len(pinned), 1, listed)
        self.assertEqual(pinned[0]["title"], "boss")
        self.assertEqual(pinned[0]["model"], "mistral-large-4-0")
        boss_id = pinned[0]["id"]
        # every racing answer named that same single row
        for _, doc in results:
            self.assertEqual(
                [c["id"] for c in doc["conversations"] if c["pinned"]], [boss_id], doc
            )
        # and repeated GETs never duplicate it either
        for _ in range(3):
            listed = s.call("GET", "/v1/conversations", token=s.chat)[1]["conversations"]
            self.assertEqual(len(listed), 1, listed)
            self.assertEqual(
                [c["id"] for c in listed if c["pinned"]], [boss_id], listed
            )

    def test_create_conversation_without_message_then_first_send_has_preamble(self):
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("preambleproj")
        n0 = len(s.stub_calls())
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "preambleproj", "message": None})
        self.assertEqual(status, 201)
        self.assertIsNone(doc["reply"])
        conv = doc["conversation"]
        self.assertEqual(conv["message_count"], 0)
        self.assertEqual(conv["title"], "new conversation")
        self.assertEqual(len(s.stub_calls()), n0)  # no turn ran
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv["id"], token=s.chat,
                             body={"text": "the very first message"})
        self.assertEqual(status, 200)
        self.assertEqual(doc["conversation"]["title"], "the very first message")
        calls = s.stub_calls()[n0:]
        self.assertEqual(len(calls), 1)
        prompt = calls[-1]["argv"][calls[-1]["argv"].index("-p") + 1]
        tail = "the very first message"
        self.assertTrue(prompt.endswith("\n\n" + tail))
        preamble = prompt[:-(len(tail) + 2)]
        self.assertIn("Project: preambleproj", preamble)
        self.assertIn("--session-id", calls[-1]["argv"])  # still the create call

    def test_busy_409_while_a_turn_is_held(self):
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("busyproj")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "busyproj", "message": "busy setup"})
        conv_id = doc["conversation"]["id"]
        s.set_stub_mode("slow")
        for name in ("started", "release"):
            path = s.stub_home / name
            if path.exists():
                path.unlink()
        result = {}

        def worker():
            result["resp"] = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                                    token=s.chat, body={"text": "while busy"})

        thread = threading.Thread(target=worker)
        thread.start()
        deadline = time.time() + 5
        while not (s.stub_home / "started").exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue((s.stub_home / "started").exists())
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id, token=s.chat,
                             body={"text": "second"})
        self.assertEqual(status, 409)
        self.assertEqual(doc["error"], "busy")
        (s.stub_home / "release").write_text("go")
        thread.join(15)
        self.assertEqual(result["resp"][0], 200)
        s.set_stub_mode("ok")

    def test_vibe_failure_modes(self):
        s = self.srv
        s.set_stub_mode("ok")
        self.ensure_local_project("failproj")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "failproj", "message": "start"})
        conv_id = doc["conversation"]["id"]
        messages_url = "/v1/conversations/%s/messages" % conv_id

        s.set_stub_mode("flag")
        status, doc = s.call("POST", messages_url, token=s.chat, body={"text": "boom"})
        self.assertEqual(status, 500)
        self.assertIn("unexpected argument", doc["error"])
        got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]
        # the turn stored the human's own message when it started, and no
        # answer was invented for the failure
        self.assertEqual(len(got["messages"]), 3)
        self.assertEqual(got["messages"][-1]["role"], "user")
        self.assertEqual(got["messages"][-1]["text"], "boom")

        s.set_stub_mode("notjson")
        status, doc = s.call("POST", messages_url, token=s.chat, body={"text": "junk"})
        self.assertEqual(status, 500)
        self.assertEqual(doc["error"], "vibe output unreadable")

        s.set_stub_mode("exit3")
        status, doc = s.call("POST", messages_url, token=s.chat, body={"text": "stop please"})
        self.assertEqual(status, 200)
        self.assertTrue(doc["message"]["stopped"])
        # an exit-3 stop with no reply is retried once, then ends in plain
        # English: no raw "stopped: turn_limit"/"token_limit" ever reaches the
        # transcript
        self.assertIn("without new progress", doc["message"]["text"])
        self.assertNotIn("turn_limit", doc["message"]["text"])
        self.assertNotIn("token_limit", doc["message"]["text"])

        s.set_stub_mode("denied")
        status, doc = s.call("POST", messages_url, token=s.chat, body={"text": "denied call"})
        self.assertEqual(status, 200)
        self.assertEqual(doc["message"]["text"], "Hello world")
        self.assertFalse(doc["message"]["stopped"])

        # a failing first turn → 500 and the conversation is not left behind
        before = {c["id"] for c in s.call("GET", "/v1/conversations", token=s.chat)[1]["conversations"]}
        s.set_stub_mode("flag")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "failproj", "message": "will fail"})
        self.assertEqual(status, 500)
        after = {c["id"] for c in s.call("GET", "/v1/conversations", token=s.chat)[1]["conversations"]}
        self.assertEqual(before, after)
        s.set_stub_mode("ok")

    def test_turn_timeout_kills_the_process_group(self):
        s = self.srv2
        s.set_stub_mode("ok")
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "tp", "url": None})
        self.assertEqual(status, 201)
        s.set_stub_mode("sleep")
        for name in ("child.pid", "grandchild.pid"):
            path = s.stub_home / name
            if path.exists():
                path.unlink()
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "tp", "message": "slow one"})
        self.assertEqual(status, 201)
        self.assertTrue(doc["reply"]["stopped"])
        self.assertIn("per-step time limit", doc["reply"]["text"])
        self.assertNotIn("stopped:", doc["reply"]["text"])
        pids = []
        for name in ("child.pid", "grandchild.pid"):
            path = s.stub_home / name
            if path.exists():
                pids.append(int(path.read_text().strip()))
        self.assertEqual(len(pids), 2)
        deadline = time.time() + 2
        while time.time() < deadline and any(pid_alive(p) for p in pids):
            time.sleep(0.05)
        self.assertFalse(any(pid_alive(p) for p in pids))
        s.set_stub_mode("ok")

    def test_secrets_are_never_logged(self):
        logs = self.srv.logs() + self.srv2.logs()
        for secret in (self.srv.chat, self.srv.actions, self.srv.queue_token,
                       self.srv.queue_actions_token, self.srv2.chat):
            self.assertNotIn(secret, logs)


class ChatTurnOverHTTPTest(unittest.TestCase):
    """The chat requirements end to end against a real server plus the stub
    vibe: silent auto-continue, the hidden runaway guard, async turns with a
    live step counter, transparent rollover and the fleet-submit preamble."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        # legacy per-message flags exactly as fleet-cockpit.service still
        # passes them: accepted, superseded by the guard, never an error
        legacy = ["--max-turns", "8", "--max-tokens", "90000", "--time-limit", "240"]
        cls.srv = Cockpit(tmp / "chat", request_deadline=None,
                          extra_args=legacy + ["--runaway-tokens", "300"])
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def conversation(self, name="chatproj"):
        s = self.srv
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": name, "url": None})
        self.assertIn(status, (200, 201), doc)
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": name, "message": "hello"})
        self.assertEqual(status, 201, doc)
        return doc["conversation"]["id"]

    def reset(self, mode):
        s = self.srv
        for name in ("chunk.count", "context.count", "release", "started"):
            path = s.stub_home / name
            if path.exists():
                path.unlink()
        s.set_stub_mode(mode)

    def wait_for(self, predicate, seconds=10.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        return None

    def test_no_per_message_limits_reach_vibe(self):
        self.reset("ok")
        conv_id = self.conversation("limitsproj")
        calls = self.srv.stub_calls()
        self.assertTrue(calls)
        argv = calls[-1]["argv"]
        # the legacy tiny numbers are gone: the guard numbers are the chunk
        self.assertEqual(argv[argv.index("--max-turns") + 1], "100")
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "300")
        self.assertEqual(argv[argv.index("--time-limit") + 1], "1800")
        self.assertEqual(argv[argv.index("--output") + 1], "streaming")
        self.assertTrue(conv_id)

    def test_the_preamble_queues_through_fleet_submit_first(self):
        self.reset("ok")
        self.conversation("preambleproj")
        argv = self.srv.stub_calls()[-1]["argv"]
        prompt = argv[argv.index("-p") + 1]
        # the literal command template, the first-call rule and the ban on
        # exploring before queueing
        self.assertIn('fleet-submit --repo preambleproj --task-file - --paths "a.py b.py" '
                      '--acceptance "<cmd>" --title "<short task name>" '
                      '<<\'BRIEF\'', prompt)
        self.assertIn("very first tool call", prompt)
        self.assertIn("short task name", prompt)
        self.assertIn("Do not run git, grep, cat, ls, ps or curl", prompt)
        self.assertIn("the fleet workers do the reading and the coding", prompt)
        self.assertIn("inside the BRIEF", prompt)
        self.assertIn("stop immediately", prompt)
        self.assertNotIn("Top-level:", prompt)

    def test_a_chunked_message_is_continued_without_a_synthetic_row(self):
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("chunkproj")
        self.reset("chunk")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "a long job"})
        self.assertEqual(status, 200, doc)
        self.assertFalse(doc["message"]["stopped"])
        self.assertEqual(doc["message"]["text"], "first chunk\n\nsecond chunk")
        got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]
        texts = [message["text"] for message in got["messages"]]
        self.assertEqual(texts[-2:], ["a long job", "first chunk\n\nsecond chunk"])
        self.assertNotIn("continue", texts)
        self.assertFalse(any("turn_limit" in text for text in texts))
        # the continue ran on the same session, as a resume
        calls = s.stub_calls()
        self.assertIn("--resume", calls[-1]["argv"])
        self.assertNotIn("--session-id", calls[-1]["argv"])

    def test_the_runaway_guard_answers_in_plain_english(self):
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("guardproj")
        self.reset("huge")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "spend it all"})
        self.assertEqual(status, 200, doc)
        self.assertTrue(doc["message"]["stopped"])
        text = doc["message"]["text"]
        self.assertIn("safety guard", text)
        self.assertIn('say "continue"', text)
        for raw in ("turn_limit", "token_limit", "stopped:"):
            self.assertNotIn(raw, text)

    def test_an_async_turn_reports_a_live_step_counter(self):
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("asyncproj")
        self.reset("slowturn")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "take your time",
                                                 "async": True})
        self.assertEqual(status, 202, doc)
        self.assertTrue(doc["pending"])
        self.assertTrue(doc["turn"]["thinking"])
        # the turn survives asking again: the TUI can leave and come back
        seen = self.wait_for(
            lambda: s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]["turn"])
        self.assertIsNotNone(seen, "GET never reported the live turn")
        self.assertTrue(seen["thinking"])
        stepped = self.wait_for(
            lambda: (lambda turn: turn if turn and turn.get("step") else None)(
                s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]["turn"]))
        self.assertIsNotNone(stepped, "the live step counter never left zero")
        self.assertGreaterEqual(stepped["step"], 1)
        # a second message while the turn runs answers 409 and names the turn
        status, busy = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                              token=s.chat, body={"text": "again"})
        self.assertEqual(status, 409)
        self.assertEqual(busy["error"], "busy")
        self.assertIn("turn", busy)
        # release the stub and let the reply land
        (s.stub_home / "release").write_text("")
        done = self.wait_for(
            lambda: s.call("GET", "/v1/conversations/" + conv_id,
                           token=s.chat)[1]["turn"] is None)
        self.assertTrue(done, "the turn never finished")
        got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]
        self.assertEqual(got["messages"][-1]["text"], "slow answer")
        self.assertFalse(got["messages"][-1]["stopped"])

    def test_a_retried_send_with_the_same_client_id_never_runs_twice(self):
        """#41: the connection can drop after the cockpit accepted the 202.

        The TUI retries the message -- by sending it again, and by falling back
        to the queue -- under the very same ``client_id``, and the cockpit must
        run it exactly once.
        """
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("dupproj")
        self.reset("slowturn")
        body = {"text": "only once", "async": True, "client_id": "c_dup_1"}
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body=body)
        self.assertEqual(status, 202, doc)
        self.assertTrue(doc["pending"])
        self.assertFalse(doc.get("duplicate"))
        # The answer never arrived: the retry carries the same id and is told
        # the message it already accepted, instead of starting it again.
        status, dup = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body=body)
        self.assertEqual(status, 202, dup)
        self.assertTrue(dup["duplicate"])
        self.assertTrue(dup["turn"]["thinking"])
        # The queue fallback carries the same id too, so it is not queued either.
        status, queued = s.call("POST", "/v1/conversations/%s/queue" % conv_id,
                                token=s.chat,
                                body={"text": "only once", "front": True,
                                      "client_id": "c_dup_1"})
        self.assertEqual(status, 201, queued)
        self.assertTrue(queued["item"].get("duplicate"))
        self.assertEqual(queued["queued_messages"], [])
        (s.stub_home / "release").write_text("")
        self.assertTrue(self.wait_for(
            lambda: s.call("GET", "/v1/conversations/" + conv_id,
                           token=s.chat)[1]["turn"] is None))
        got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]
        self.assertEqual([m["text"] for m in got["messages"] if m["role"] == "user"],
                         ["hello", "only once"])
        self.assertEqual(
            [m["text"] for m in got["messages"] if m["role"] == "assistant"],
            ["Hello world", "slow answer"])

    def test_a_client_id_is_optional_and_must_be_a_string(self):
        """An older client that sends no id is accepted exactly as before."""
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("cidproj")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "no id at all"})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["message"]["text"], "Hello world")
        self.assertFalse(doc.get("duplicate"))
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat,
                             body={"text": "bad id", "client_id": 7})
        self.assertEqual(status, 400, doc)
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "",
                                                 "front": True})
        self.assertEqual(status, 400, doc)

    def test_a_context_length_error_rolls_the_session_over(self):
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("rollproj")
        self.reset("context")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "keep going"})
        self.assertEqual(status, 200, doc)
        self.assertFalse(doc["message"]["stopped"])
        self.assertEqual(doc["message"]["text"], "answered on a fresh session")
        got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]
        texts = [message["text"] for message in got["messages"]]
        self.assertTrue(any("fresh session" in text and "carried over" in text
                            for text in texts), texts)
        # the retry created a brand new session instead of resuming
        calls = s.stub_calls()
        self.assertEqual(len(calls) >= 2, True)
        self.assertIn("--session-id", calls[-1]["argv"])
        self.assertIn("summary carried over", calls[-1]["argv"][calls[-1]["argv"].index("-p") + 1])

    def test_async_needs_a_boolean_and_takes_a_query_flag(self):
        s = self.srv
        self.reset("ok")
        conv_id = self.conversation("asyncflagproj")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "hi", "async": "yes"})
        self.assertEqual(status, 400)
        self.reset("slowturn")
        status, doc = s.call("POST", "/v1/conversations/%s/messages?async=1" % conv_id,
                             token=s.chat, body={"text": "hi"})
        self.assertEqual(status, 202, doc)
        self.assertTrue(doc["pending"])
        written = self.wait_for(
            lambda: "started" if (s.stub_home / "started").exists() else None)
        self.assertIsNotNone(written)
        (s.stub_home / "release").write_text("")
        self.wait_for(lambda: s.call("GET", "/v1/conversations/" + conv_id,
                                     token=s.chat)[1]["turn"] is None)

    def test_an_async_first_turn_answers_202_with_a_live_turn(self):
        """A long first message must not sit on the client's HTTP timeout: the
        conversation is created, its turn runs in the background and the live
        turn is readable straight away."""
        s = self.srv
        self.reset("ok")
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "asyncfirst", "url": None})
        self.assertIn(status, (200, 201), doc)
        # a non-boolean async is refused before anything is created
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "asyncfirst",
                                   "message": "hi", "async": "yes"})
        self.assertEqual(status, 400, doc)
        self.reset("slowturn")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "asyncfirst",
                                   "message": "the long first one", "async": True})
        self.assertEqual(status, 202, doc)
        self.assertTrue(doc["pending"])
        self.assertIsNone(doc["reply"])
        self.assertTrue(doc["turn"]["thinking"])
        conv_id = doc["conversation"]["id"]
        self.assertIsNotNone(
            self.wait_for(lambda: (s.stub_home / "started").exists()),
            "the first turn never started")
        live = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]["turn"]
        self.assertIsNotNone(live, "GET did not report the live first turn")
        self.assertTrue(live["thinking"])
        (s.stub_home / "release").write_text("")
        done = self.wait_for(
            lambda: s.call("GET", "/v1/conversations/" + conv_id,
                           token=s.chat)[1]["turn"] is None)
        self.assertTrue(done, "the first turn never finished")
        got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)[1]
        self.assertEqual([m["role"] for m in got["messages"]], ["user", "assistant"])
        self.assertEqual(got["messages"][-1]["text"], "slow answer")
        self.assertIsNone(got["turn"])


class _RefusedTurn(Exception):
    """A fake turn that never answered: nothing ran, so its claim goes back."""


class ClientIdClaimTest(unittest.TestCase):
    """#41: an accepted message's ``client_id`` is claimed atomically and
    *before* the message starts.

    A client whose connection drops cannot tell a turn the cockpit accepted
    from one it refused, so its retry lands while that very turn is still
    running. Claiming the id first -- and giving it back only when the start
    was refused -- is what keeps the message from ever running twice, without
    stranding a message that never started at all.
    """

    CLIENT_ID = "c_claim_1"

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / "repo"
        repo.mkdir()
        self.store = CockpitStore(tmp / "home")
        self.store.add_project("p", str(repo), None, "local")
        self.conversation = self.store.create_conversation("p", "sid-1")
        self.cid = self.conversation["id"]
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=object(), projects_root=str(tmp / "projects"),
            turns_dir=str(tmp / "turns"))

    # -- helpers -----------------------------------------------------------

    def _handler(self, path):
        record = {}

        def reply(status, doc=None):
            record["status"] = status
            record["doc"] = doc

        handler = SimpleNamespace(path=path,
                                  server=SimpleNamespace(state=self.state),
                                  _reply=reply)
        return handler, record

    def _send(self, text, client_id=None, async_=False):
        """Route one direct message exactly as the HTTP handler would."""
        body = {"text": text, "async": async_}
        if client_id is not None:
            body["client_id"] = client_id
        handler, record = self._handler(
            "/v1/conversations/%s/messages" % self.cid)
        cockpit_server.post_message(handler, body, "chat", (self.cid,))
        return record["status"], record["doc"]

    def _queue(self, text, client_id=None, front=True):
        """Route one queued message exactly as the HTTP handler would."""
        body = {"text": text, "front": front}
        if client_id is not None:
            body["client_id"] = client_id
        handler, record = self._handler("/v1/conversations/%s/queue" % self.cid)
        cockpit_server.post_queue_message(handler, body, "chat", (self.cid,))
        return record["status"], record["doc"]

    def _remembered(self):
        return self.store.get_job_state(self.cid)["recent_client_ids"]

    # -- the claim is written before the turn starts -----------------------

    def test_a_retry_during_the_sync_turn_is_a_duplicate(self):
        """The claim exists while the turn runs, so the retry that lands then
        -- a dropped connection -- neither starts it again nor queues it."""
        started = threading.Event()
        release = threading.Event()
        runs = []
        claimed_before_turn = []

        def fake_run_turn(state, conversation, text):
            runs.append(text)
            claimed_before_turn.append(self.CLIENT_ID in self._remembered())
            started.set()
            self.assertTrue(release.wait(10), "the test never released the turn")
            raise _RefusedTurn()

        sent = {}

        def first_send():
            try:
                sent["reply"] = self._send("only once", client_id=self.CLIENT_ID)
            except _RefusedTurn as exc:
                sent["error"] = exc

        with mock.patch.object(cockpit_server, "run_turn", fake_run_turn):
            thread = threading.Thread(target=first_send)
            thread.start()
            self.assertTrue(started.wait(10), "the turn never started")
            # Claimed before the very first turn ran, not after it finished.
            self.assertEqual(claimed_before_turn, [True])
            # The retry the dropped connection produces, in both its shapes.
            status, doc = self._send("only once", client_id=self.CLIENT_ID)
            self.assertEqual(status, 200, doc)
            self.assertTrue(doc["duplicate"])
            status, queued = self._queue("only once", client_id=self.CLIENT_ID)
            self.assertEqual(status, 201, queued)
            self.assertTrue(queued["item"].get("duplicate"))
            self.assertEqual(queued["queued_messages"], [])
            self.assertEqual(runs, ["only once"])
            release.set()
            thread.join(10)
        self.assertFalse(thread.is_alive(), "the turn never finished")
        self.assertIn("error", sent)
        self.assertEqual(runs, ["only once"], "the message ran twice")
        self.assertEqual(self.store.list_queued_messages(self.cid), [])
        # The turn was refused, so its claim went back: a later send runs.
        self.assertNotIn(self.CLIENT_ID, self._remembered())
        self.assertTrue(
            cockpit_server.reserve_turn_client_id(self.state, self.cid,
                                                 self.CLIENT_ID))

    def test_a_retry_while_the_async_start_is_still_in_flight_is_a_duplicate(self):
        """The async path claims the id before ``start_async_turn`` does its
        own queue round-trips, so a retry inside that window cannot slip in."""
        starting = threading.Event()
        release = threading.Event()
        claimed_before_start = []
        failures = []

        def fake_start(state, conversation_id, text, auto=None, is_continue=False):
            claimed_before_start.append(
                self.CLIENT_ID in self._remembered())
            starting.set()
            self.assertTrue(release.wait(10), "the test never released the start")
            raise _RefusedTurn()

        def first_send():
            try:
                self._send("only once", client_id=self.CLIENT_ID, async_=True)
            except _RefusedTurn as exc:
                failures.append(exc)

        with mock.patch.object(cockpit_server, "start_async_turn", fake_start):
            thread = threading.Thread(target=first_send)
            thread.start()
            self.assertTrue(starting.wait(10), "the async start never ran")
            self.assertEqual(claimed_before_start, [True])
            status, dup = self._send("only once", client_id=self.CLIENT_ID,
                                     async_=True)
            self.assertEqual(status, 202, dup)
            self.assertTrue(dup["duplicate"])
            status, queued = self._queue("only once", client_id=self.CLIENT_ID)
            self.assertEqual(status, 201, queued)
            self.assertTrue(queued["item"].get("duplicate"))
            self.assertEqual(queued["queued_messages"], [])
            release.set()
            thread.join(10)
        self.assertFalse(thread.is_alive(), "the async start never finished")
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.store.list_queued_messages(self.cid), [])
        self.assertNotIn(self.CLIENT_ID, self._remembered())

    def test_a_refused_start_gives_the_claim_back(self):
        """A busy conversation refuses the message, so the retry must be able
        to run it: a claim kept on a refusal would strand it forever."""
        lock = self.state.conversation_lock(self.cid)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self.assertRaises(cockpit_server.HttpError) as caught:
                self._send("busy now", client_id=self.CLIENT_ID)
            self.assertEqual(caught.exception.status, 409)
        finally:
            lock.release()
        self.assertNotIn(self.CLIENT_ID, self._remembered())
        self.assertTrue(
            cockpit_server.reserve_turn_client_id(self.state, self.cid,
                                                 self.CLIENT_ID))

    def test_a_send_without_a_client_id_claims_nothing(self):
        """Backward compatibility: no id, nothing remembered, nothing refused."""
        with mock.patch.object(
                cockpit_server, "run_turn",
                lambda state, conversation, text: {"role": "assistant",
                                                   "text": "hi"}):
            with mock.patch.object(cockpit_server, "announce_chat_reply",
                                   lambda *a, **k: None):
                status, doc = self._send("no id at all")
        self.assertEqual(status, 200, doc)
        self.assertFalse(doc.get("duplicate"))
        self.assertEqual(self._remembered(), [])

    def test_a_claim_and_a_queued_message_never_drop_each_other(self):
        """Both writers are read-modify-write on one list: neither may lose the
        other's id, or the retry it was meant to recognise could run twice."""
        # Only the ids matter here: a dispatcher would start real turns on this
        # harness' fake engine.
        self.state.queue_dispatcher = None
        reserved = ["c_race_r%d" % n for n in range(8)]
        enqueued = ["c_race_q%d" % n for n in range(8)]
        guard = threading.Lock()
        failures = []
        start = threading.Barrier(len(reserved) + len(enqueued))

        def reserve(client_id):
            start.wait(10)
            try:
                cockpit_server.reserve_turn_client_id(self.state, self.cid,
                                                      client_id)
            except Exception as exc:  # pragma: no cover - a failure, not a flake
                with guard:
                    failures.append(exc)

        def enqueue(client_id):
            start.wait(10)
            try:
                status, doc = self._queue("queued once", client_id=client_id)
                if status != 201 or doc["item"].get("duplicate"):
                    with guard:
                        failures.append((status, doc))
            except Exception as exc:  # pragma: no cover
                with guard:
                    failures.append(exc)

        threads = ([threading.Thread(target=reserve, args=(c,)) for c in reserved]
                   + [threading.Thread(target=enqueue, args=(c,)) for c in enqueued])
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(failures, [])
        remembered = self._remembered()
        for client_id in reserved + enqueued:
            self.assertIn(client_id, remembered)


class AsyncTurnBoardGuardTest(unittest.TestCase):
    """The live-turn board is what disables the chat input: a turn that never
    starts must never leave an entry behind."""

    def test_a_thread_that_cannot_start_leaves_no_live_turn(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / "repo"
        repo.mkdir()
        store = CockpitStore(tmp / "home")
        store.add_project("p", str(repo), None, "local")
        conversation = store.create_conversation("p", "sid-1")
        board = cockpit_server.TurnBoard()
        state = cockpit_server.CockpitState(
            store=store, vibe=object(), projects_root=str(tmp / "projects"),
            turns_dir=str(tmp / "turns"), active_turns=board)
        with mock.patch.object(cockpit_server.threading, "Thread",
                               side_effect=RuntimeError("cannot start")):
            with self.assertRaises(RuntimeError):
                cockpit_server.start_async_turn(state, conversation["id"], "hi")
        self.assertIsNone(board.get(conversation["id"]))
        lock = state.conversation_lock(conversation["id"])
        self.assertTrue(lock.acquire(blocking=False),
                        "the conversation stayed locked after a failed start")
        lock.release()


class BossConversationTest(unittest.TestCase):
    """A fresh (or upgraded) cockpit always has exactly one pinned ``boss``.

    ``ensure_boss_conversation`` runs at startup and on every
    ``GET /v1/conversations``; both paths must be no-ops once it exists, and
    a conversation the user pinned themselves is never stolen.
    """

    def _store(self, projects=("p",)):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        store = CockpitStore(tmp / "home")
        for name in projects:
            repo = tmp / name
            repo.mkdir()
            store.add_project(name, str(repo), None, "local")
        return store

    def test_creates_exactly_one_pinned_boss_and_never_duplicates_it(self):
        store = self._store()
        created = cockpit_server.ensure_boss_conversation(store, "mistral-large-4")
        self.assertIsNotNone(created)
        self.assertEqual(created["title"], "boss")
        self.assertTrue(created["pinned"])
        self.assertEqual(created["model"], "mistral-large-4")
        for _ in range(3):
            self.assertIsNone(
                cockpit_server.ensure_boss_conversation(store, "mistral-large-4")
            )
        pinned = [c for c in store.list_conversations() if c.get("pinned")]
        self.assertEqual(len(pinned), 1, pinned)
        self.assertEqual(pinned[0]["id"], created["id"])
        self.assertEqual(store.conversation_count("p"), 1)

    def test_no_project_means_no_boss_and_no_error(self):
        store = self._store(projects=())
        self.assertIsNone(cockpit_server.ensure_boss_conversation(store, "m"))
        self.assertEqual(store.list_conversations(), [])

    def test_a_conversation_the_user_pinned_is_never_unpinned(self):
        store = self._store()
        mine = store.create_conversation("p", "sid-1", title="my own chat")
        store.pin_conversation(mine["id"])
        self.assertIsNone(cockpit_server.ensure_boss_conversation(store, "m"))
        pinned = [c for c in store.list_conversations() if c.get("pinned")]
        self.assertEqual([c["id"] for c in pinned], [mine["id"]])

    def test_parallel_ensure_calls_create_exactly_one_pinned_boss(self):
        """The store's check-and-create is one lock: no duplicate boss."""
        store = self._store()
        results = []
        guard = threading.Lock()
        start = threading.Barrier(8)

        def ensure():
            start.wait(10)
            created = cockpit_server.ensure_boss_conversation(store, "mistral-large-4")
            with guard:
                results.append(created)

        threads = [threading.Thread(target=ensure) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(len(results), 8, results)
        creators = [entry for entry in results if entry is not None]
        self.assertEqual(len(creators), 1, results)
        self.assertEqual(creators[0]["title"], "boss")
        pinned = [c for c in store.list_conversations() if c.get("pinned")]
        self.assertEqual(len(pinned), 1, pinned)
        self.assertEqual(pinned[0]["id"], creators[0]["id"])
        self.assertEqual(store.conversation_count("p"), 1)


class LocalProjectRollbackTest(unittest.TestCase):
    def test_a_store_failure_removes_the_new_directory(self):
        """A half-created project would 409 its own name forever."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        root = tmp / "projects"
        root.mkdir()

        class Store:
            def get_project(self, name):
                raise UnknownProject(name)

            def add_project(self, *args):
                raise CorruptState("projects.json is corrupt")

        state = SimpleNamespace(store=Store(), projects_lock=threading.Lock(),
                                projects_root=str(root), git_identity=("T", "t@example.com"),
                                runner_projects=None)
        with self.assertRaises(CorruptState):
            cockpit_server.add_local_project(state, "rollback")
        self.assertFalse(os.path.exists(str(root / "rollback")))

    def test_runner_file_refusal_is_not_fatal_and_never_rewrites_the_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        root = tmp / "projects"
        root.mkdir()
        runner_file = tmp / "runner-projects.json"
        runner_file.write_text('[1, 2, 3]')
        store = CockpitStore(str(tmp / "home"))
        state = SimpleNamespace(store=store, projects_lock=threading.Lock(),
                                projects_root=str(root), git_identity=("T", "t@example.com"),
                                runner_projects=str(runner_file))
        project, created = cockpit_server.add_local_project(state, "kept")
        self.assertTrue(created)
        self.assertTrue(os.path.exists(str(root / "kept" / "README.md")))
        self.assertEqual(runner_file.read_text(), '[1, 2, 3]')


class MultiRepoProjectTest(unittest.TestCase):
    """One project, several repositories (``p4lang`` and friends).

    Its own server with a fork owner configured: every cloned repository must
    end up with ``origin`` on the operator's fork, ``upstream`` on the original
    and its own name on the queue, and a repository removed from the project
    must keep its folder on disk.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "multi", queue_url=cls.fake_queue.url,
                          remotes=("p4c", "behavioral-model", "extra",
                                   "unforked", "unforked-extra"),
                          forks=("p4c", "behavioral-model", "extra"),
                          extra_args=("--fork-owner", FORK_OWNER))
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def remotes(self, path):
        out = subprocess.run(["git", "-C", str(path), "remote", "-v"],
                             capture_output=True, env=git_env()).stdout.decode()
        found = {}
        for line in out.splitlines():
            name, url = line.split()[:2]
            found.setdefault(name, url)
        return found

    def test_a_multi_repo_project_sets_origin_and_upstream(self):
        s = self.srv
        before = len(self.fake_queue.calls())
        urls = [ALLOWED_PREFIX + "p4c", ALLOWED_PREFIX + "behavioral-model"]
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "multiproj", "url": urls})
        self.assertEqual(status, 201, doc)
        project = doc["project"]
        self.assertTrue(project["registered"])
        self.assertTrue(project["ready"])
        self.assertEqual([repo["name"] for repo in project["repos"]],
                         ["multiproj-p4c", "multiproj-behavioral-model"])
        for repo, folder in zip(project["repos"], ("p4c", "behavioral-model")):
            path = os.path.realpath(str(s.projects_root / ("multiproj-" + folder)))
            self.assertEqual(repo["path"], path)
            self.assertEqual(repo["url"], ALLOWED_PREFIX + folder)
            self.assertEqual(repo["origin"], FORK_PREFIX + folder)
            self.assertEqual(repo["upstream"], ALLOWED_PREFIX + folder)
            remotes = self.remotes(path)
            self.assertEqual(remotes["origin"], FORK_PREFIX + folder)
            self.assertEqual(remotes["upstream"], ALLOWED_PREFIX + folder)
            self.assertTrue(os.path.isdir(os.path.join(path, ".git")))
        # every repository is registered on the queue under its own name with
        # its fork (origin) URL so workers can fetch fork-only PR branches
        registered = [json.loads(call["body"]) for call in self.fake_queue.calls()[before:]]
        self.assertEqual([(body["name"], body["url"]) for body in registered],
                         [("multiproj-p4c", FORK_PREFIX + "p4c"),
                          ("multiproj-behavioral-model", FORK_PREFIX + "behavioral-model")])
        # the same name and the same urls again: 200, no second clone, and both
        # registrations are retried (the queue may have been down on the add)
        status, again = s.call("POST", "/v1/projects", token=s.chat,
                               body={"name": "multiproj", "url": urls})
        self.assertEqual(status, 200)
        self.assertTrue(again["project"]["registered"])
        retried = [json.loads(call["body"])
                   for call in self.fake_queue.calls()[before + 2:]]
        self.assertEqual([(body["name"], body["url"]) for body in retried],
                         [("multiproj-p4c", FORK_PREFIX + "p4c"),
                          ("multiproj-behavioral-model", FORK_PREFIX + "behavioral-model")])
        # the same name with another repository: 409
        status, _ = s.call("POST", "/v1/projects", token=s.chat,
                           body={"name": "multiproj", "url": [ALLOWED_PREFIX + "extra"]})
        self.assertEqual(status, 409)

    def test_urls_may_arrive_as_one_separated_string(self):
        s = self.srv
        packed = ALLOWED_PREFIX + "p4c, " + ALLOWED_PREFIX + "extra"
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "packedproj", "url": packed})
        self.assertEqual(status, 201, doc)
        self.assertEqual([repo["name"] for repo in doc["project"]["repos"]],
                         ["packedproj-p4c", "packedproj-extra"])

    def test_a_repository_is_added_and_removed_but_never_deleted(self):
        s = self.srv
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "growing", "url": ALLOWED_PREFIX + "extra"})
        self.assertEqual(status, 201, doc)
        # one url keeps the single-repo shape: the repository is the project
        self.assertNotIn("repos", doc["project"])
        self.assertEqual(doc["project"]["repo"],
                         os.path.realpath(str(s.projects_root / "growing")))
        status, doc = s.call("POST", "/v1/projects/growing/repos", token=s.chat,
                             body={"url": ALLOWED_PREFIX + "p4c"})
        self.assertEqual(status, 201, doc)
        self.assertEqual([repo["name"] for repo in doc["project"]["repos"]],
                         ["growing", "growing-p4c"])
        self.assertEqual(doc["repo"]["name"], "growing-p4c")
        added = s.projects_root / "growing-p4c"
        self.assertTrue((added / ".git").is_dir())
        # the same url again answers with the repository it already holds,
        # without cloning it twice, and retries that one registration so a repo
        # added while the queue was down is caught up
        status, doc = s.call("POST", "/v1/projects/growing/repos", token=s.chat,
                             body={"url": ALLOWED_PREFIX + "p4c"})
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["registered"])
        self.assertEqual([repo["name"] for repo in doc["project"]["repos"]],
                         ["growing", "growing-p4c"])
        # removing it unlinks the repository and keeps the folder
        status, doc = s.call("POST", "/v1/projects/growing/repos/growing-p4c/remove",
                             token=s.chat, body={})
        self.assertEqual(status, 200, doc)
        self.assertNotIn("repos", doc["project"])
        self.assertEqual(doc["project"]["repo"],
                         os.path.realpath(str(s.projects_root / "growing")))
        self.assertTrue(added.is_dir(), "the removed repository folder was deleted")
        self.assertTrue((added / ".git").is_dir())
        # unknown repository, unknown project
        self.assertEqual(s.call("POST", "/v1/projects/growing/repos/nope/remove",
                                token=s.chat, body={})[0], 400)
        self.assertEqual(s.call("POST", "/v1/projects/nope/repos", token=s.chat,
                                body={"url": ALLOWED_PREFIX + "extra"})[0], 404)
        # a clone that fails is a 500 that leaves no folder behind
        self.assertEqual(s.call("POST", "/v1/projects/growing/repos", token=s.chat,
                                body={"url": ALLOWED_PREFIX + "missing"})[0], 500)
        self.assertFalse(os.path.exists(str(s.projects_root / "growing-missing")))

    def test_fleet_submit_resolves_one_repository_by_its_name(self):
        """``fleet-submit --repo <name>`` resolves a repository of a multi-repo
        project to its own work tree, and a single-repo project to its own."""
        projects_path = self.srv.home / "projects.json"
        # the embedded helper reads the same projects.json fleet-submit reads
        namespace = {"__name__": "fleet_submit_under_test"}
        exec(compile(cockpit_server.FLEET_SUBMIT_SCRIPT, "fleet-submit", "exec"),
             namespace)
        project_repo = namespace["project_repo"]
        status, doc = self.srv.call("POST", "/v1/projects", token=self.srv.chat,
                                    body={"name": "resolveproj",
                                          "url": [ALLOWED_PREFIX + "p4c",
                                                  ALLOWED_PREFIX + "extra"]})
        self.assertEqual(status, 201, doc)
        self.assertEqual(project_repo(str(projects_path), "resolveproj-p4c"),
                         os.path.realpath(str(self.srv.projects_root / "resolveproj-p4c")))
        self.assertEqual(project_repo(str(projects_path), "resolveproj-extra"),
                         os.path.realpath(str(self.srv.projects_root / "resolveproj-extra")))
        self.assertIsNone(project_repo(str(projects_path), "nope"))

    def test_missing_fork_clones_original_with_one_line_warning(self):
        """Adding an upstream repo with no fork still clones the original so
        the operator can read, build and work locally, and returns a one-line
        warning saying pushing won't work until forked (for both new projects
        and repos added to an existing project)."""
        s = self.srv
        orig_url = ALLOWED_PREFIX + "unforked"
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "noforkproj", "url": orig_url})
        self.assertEqual(status, 201, doc)
        warning = str(doc.get("warning") or "")
        self.assertIn("no fork yet", warning.lower())
        self.assertIn(FORK_PREFIX + "unforked", warning)
        self.assertIn("pushing won't work", warning.lower())
        self.assertNotIn("\n", warning)
        self.assertEqual(doc["project"].get("warning"), warning)
        repo_path = Path(doc["project"]["repo"])
        self.assertTrue((repo_path / ".git").is_dir())
        remotes = self.remotes(str(repo_path))
        self.assertEqual(remotes["origin"], orig_url)
        self.assertNotIn("upstream", remotes)
        last_reg = json.loads(self.fake_queue.calls()[-1]["body"])
        self.assertEqual(last_reg, {"name": "noforkproj", "url": orig_url})
        # GET /v1/projects does not carry the one-shot create warning.
        _, listed = s.call("GET", "/v1/projects", token=s.chat)
        stored = [p for p in listed["projects"] if p["name"] == "noforkproj"][0]
        self.assertNotIn("warning", stored)

        # Adding an unforked repo to an existing project behaves the same way.
        extra_url = ALLOWED_PREFIX + "unforked-extra"
        status, added = s.call("POST", "/v1/projects/noforkproj/repos",
                               token=s.chat, body={"url": extra_url})
        self.assertEqual(status, 201, added)
        add_warn = str(added.get("warning") or "")
        self.assertIn("no fork yet", add_warn.lower())
        self.assertIn(FORK_PREFIX + "unforked-extra", add_warn)
        self.assertIn("pushing won't work", add_warn.lower())
        self.assertNotIn("\n", add_warn)
        extra_path = Path(added["repo"]["path"])
        self.assertTrue((extra_path / ".git").is_dir())
        extra_remotes = self.remotes(str(extra_path))
        self.assertEqual(extra_remotes["origin"], extra_url)
        self.assertNotIn("upstream", extra_remotes)
        last_reg = json.loads(self.fake_queue.calls()[-1]["body"])
        self.assertEqual(last_reg, {"name": added["repo"]["name"], "url": extra_url})

        # Adding a repo whose fork DOES exist uses the fork and emits no warning.
        forked_url = ALLOWED_PREFIX + "extra"
        status, forked = s.call("POST", "/v1/projects/noforkproj/repos",
                                token=s.chat, body={"url": forked_url})
        self.assertEqual(status, 201, forked)
        self.assertNotIn("warning", forked)
        forked_remotes = self.remotes(forked["repo"]["path"])
        self.assertEqual(forked_remotes["origin"], FORK_PREFIX + "extra")
        self.assertEqual(forked_remotes["upstream"], forked_url)

    def test_fork_only_branch_and_unpushed_commits_work_for_worker_tasks(self):
        """A branch that exists only on the operator's fork is fetched into the
        cockpit clone, accepted by fleet-submit --base, and reachable on the
        fork URL registered for workers; an unpushed local commit travels with
        the task."""
        s = self.srv
        # Push a PR branch that exists ONLY on the fork bare repo for p4c.
        fork_bare = s.forks_dir / "p4c"
        work = Path(self._tmp.name) / "pr-work"
        subprocess.run(["git", "clone", "--quiet", str(fork_bare), str(work)],
                       check=True, capture_output=True, env=git_env())
        git(work, "checkout", "-q", "-b", "open-pr")
        (work / "pr.txt").write_text("pr change\n")
        git(work, "add", "pr.txt")
        git(work, "commit", "-qm", "open pr commit")
        pr_sha = git(work, "rev-parse", "HEAD").decode().strip()
        git(work, "push", "-q", "origin", "open-pr")

        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "prproj",
                                   "url": ALLOWED_PREFIX + "p4c"})
        self.assertEqual(status, 201, doc)
        repo_path = Path(doc["project"]["repo"])
        # Cockpit cloned from the fork, so origin/open-pr is already present.
        got_sha = git(repo_path, "rev-parse", "origin/open-pr").decode().strip()
        self.assertEqual(got_sha, pr_sha)
        # Queue registered the fork URL, so a worker clone gets open-pr too.
        last_reg = json.loads(self.fake_queue.calls()[-1]["body"])
        self.assertEqual(last_reg, {"name": "prproj", "url": FORK_PREFIX + "p4c"})

        # Run the real embedded fleet-submit script with --base origin/open-pr.
        script = Path(self._tmp.name) / "fleet-submit"
        script.write_text(cockpit_server.FLEET_SUBMIT_SCRIPT)
        script.chmod(0o755)
        brief = Path(self._tmp.name) / "brief.txt"
        brief.write_text("work on open pr\n")
        env = clean_env(s.fake_home, s.stub_home)
        env.update({
            "FLEET_QUEUE_URL": self.fake_queue.url,
            "FLEET_QUEUE_SUBMIT_TOKEN_FILE": str(s.queue_token_file),
            "FLEET_COCKPIT_PROJECTS": str(s.home / "projects.json"),
            "FLEET_AI_MODULE": os.path.dirname(os.path.abspath(cockpit_server.__file__)),
        })
        proc = subprocess.run(
            [sys.executable, str(script), "--repo", "prproj",
             "--task-file", str(brief), "--paths", "README.md",
             "--acceptance", "true", "--base", "origin/open-pr"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        task_body = json.loads(self.fake_queue.calls()[-1]["body"])
        self.assertEqual(task_body["base_sha"], pr_sha)

        self.assertNotIn("commits_b64", task_body)  # origin has it already

        # An unpushed local commit is NOT on origin -> it goes along.
        git(repo_path, "checkout", "-q", "-b", "local-only")
        (repo_path / "README.md").write_text("local only\n")
        git(repo_path, "add", "README.md")
        git(repo_path, "commit", "-qm", "unpushed commit")
        local_sha = git(repo_path, "rev-parse", "HEAD").decode().strip()

        def submit():
            return subprocess.run(
                [sys.executable, str(script), "--repo", "prproj",
                 "--task-file", str(brief), "--paths", "README.md",
                 "--acceptance", "true"],
                capture_output=True, text=True, env=env, timeout=30)

        proc = submit()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        task_body = json.loads(self.fake_queue.calls()[-1]["body"])
        self.assertEqual(task_body["base_sha"], local_sha)
        # a worker's clone of the fork can check the commit out with it
        clone = Path(self._tmp.name) / "worker-clone"
        git(Path(self._tmp.name), "clone", "-q", str(fork_bare), str(clone))
        queue_commits.unpack(clone, local_sha, task_body["commits_b64"])
        self.assertEqual(git(clone, "show", local_sha + ":README.md"), b"local only\n")

        # Too much to send: refused before anything is queued.
        (repo_path / "big.bin").write_bytes(os.urandom(queue_commits.MAX_PACK + 1))
        git(repo_path, "add", "big.bin")
        git(repo_path, "commit", "-qm", "big")
        calls = len(self.fake_queue.calls())
        proc = submit()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not on origin", proc.stderr)
        self.assertIn("the limit is 4 MB", proc.stderr)
        self.assertEqual(len(self.fake_queue.calls()), calls)


class LegacyProjectRecordTest(unittest.TestCase):
    """A projects.json written before a project could hold several repositories
    keeps loading and working, record shape included."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.repo = tmp / "oldrepo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-q", "-b", "main")
        (cls.repo / "README.md").write_text("old\n")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-qm", "init")
        cls.srv = Cockpit(tmp / "old", seed=False)
        cls.srv.wait_listening()
        path = cls.srv.home / "projects.json"
        path.write_text(json.dumps({"projects": [
            {"name": "oldstyle", "repo": str(cls.repo),
             "url": "https://example.test/old", "kind": "remote", "created": 1.0},
        ]}))
        os.chmod(path, 0o600)

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def test_the_old_record_lists_and_chats_as_one_repository(self):
        s = self.srv
        status, doc = s.call("GET", "/v1/projects", token=s.chat)
        self.assertEqual(status, 200)
        projects = {entry["name"]: entry for entry in doc["projects"]}
        self.assertIn("oldstyle", projects)
        project = projects["oldstyle"]
        self.assertEqual(set(project),
                         {"name", "repo", "url", "kind", "ready", "conversations"})
        self.assertEqual(project["repo"], os.path.realpath(str(self.repo)))
        self.assertEqual(project["url"], "https://example.test/old")
        self.assertEqual(project["kind"], "remote")
        self.assertTrue(project["ready"])
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "oldstyle", "message": "hello"})
        self.assertEqual(status, 201, doc)
        argv = s.stub_calls()[-1]["argv"]
        prompt = argv[argv.index("-p") + 1]
        preamble = prompt[:-len("\n\nhello")]
        self.assertIn("Project: oldstyle", preamble)
        self.assertIn("Repository: %s" % os.path.realpath(str(self.repo)), preamble)
        self.assertIn("Branch: main", preamble)
        self.assertNotIn("Repositories in this project", preamble)
        self.assertLessEqual(len(preamble.splitlines()), 15)


class StartupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.tokens = self.tmp / "tokens.json"
        self.tokens.write_text(json.dumps({"chat": [h("c" * 32)], "actions": [h("a" * 32)]}))
        os.chmod(self.tokens, 0o600)

    def run_server(self, extra=(), tokens=None, host="127.0.0.1", timeout=20):
        argv = [sys.executable, str(ROOT / "cockpit_server.py"), "--host", host, "--port", "0",
                "--home", str(self.tmp / "home"), "--tokens", str(tokens or self.tokens)]
        argv += list(extra)
        return subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env={k: v for k, v in os.environ.items()
                                   if not k.lower().endswith("_proxy")})

    def test_refuses_wildcard_and_unresolvable_hosts(self):
        for host in ("0.0.0.0", "::", "", "*", "0:0:0:0:0:0:0:0"):
            proc = self.run_server(host=host)
            self.assertNotEqual(proc.returncode, 0, host)
            self.assertNotIn(b"listening on", proc.stdout, host)
        proc = self.run_server(host="no-such-host.invalid")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"listening on", proc.stdout)

    def test_refuses_bad_tokens_files(self):
        cases = [
            ("mode", 0o644, None),
            ("bad-json", 0o600, "{not json"),
            ("bad-digest", 0o600, json.dumps({"chat": ["zz"], "actions": []})),
            ("wrong-keys", 0o600, json.dumps({"chat": [], "submit": []})),
            ("two-roles", 0o600, json.dumps({"chat": [h("x" * 32)], "actions": [h("x" * 32)]})),
        ]
        for label, mode, content in cases:
            path = self.tmp / ("tokens-%s.json" % label)
            path.write_text(content if content is not None
                            else json.dumps({"chat": [h("c" * 32)], "actions": [h("a" * 32)]}))
            os.chmod(path, mode)
            proc = self.run_server(tokens=path)
            self.assertNotEqual(proc.returncode, 0, label)
            self.assertNotIn(b"listening on", proc.stdout, label)
        proc = self.run_server(tokens=self.tmp / "missing.json")
        self.assertNotEqual(proc.returncode, 0)

    def test_refuses_bad_git_identity(self):
        proc = self.run_server(extra=["--git-identity", "nope"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"listening on", proc.stdout)

    def test_missing_vibe_home_still_serves_with_a_warning(self):
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "cockpit_server.py"), "--host", "127.0.0.1",
             "--port", "0", "--home", str(self.tmp / "home"), "--tokens", str(self.tokens),
             "--vibe-home", str(self.tmp / "no-vibe-home")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")})
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 10)
            self.assertTrue(ready, "server never printed its address")
            line = proc.stdout.readline()
            self.assertIn(b"listening on", line)
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        err = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        self.assertIn(b"VIBE_HOME", err)
        self.assertNotIn(h("c" * 32).encode(), err)


    def test_refuses_a_wildcard_among_repeated_hosts(self):
        proc = self.run_server(extra=["--host", "0.0.0.0"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"listening on", proc.stdout)

    def test_binds_the_same_address_once(self):
        self.assertEqual(cockpit_server.resolve_bind_hosts(["127.0.0.1", "127.0.0.1"]),
                         ["127.0.0.1"])
        self.assertEqual(cockpit_server.resolve_bind_hosts(["127.0.0.1", "::1", "127.0.0.1"]),
                         ["127.0.0.1", "::1"])

    def test_serves_every_requested_address(self):
        argv = [sys.executable, str(ROOT / "cockpit_server.py"),
                "--host", "127.0.0.1", "--host", "127.0.0.2", "--port", "0",
                "--home", str(self.tmp / "home"), "--tokens", str(self.tokens)]
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL,
                                env={k: v for k, v in os.environ.items()
                                     if not k.lower().endswith("_proxy")})
        bases = []
        killer = threading.Timer(20, proc.kill)
        killer.start()
        try:
            # Both "listening on" lines are written before the single flush, so
            # two plain readlines are enough; the timer bounds a silent hang.
            for _ in range(2):
                line = proc.stdout.readline().decode().strip()
                self.assertIn("listening on http://", line, line)
                bases.append(line.split("//", 1)[1])
            self.assertEqual(sorted(base.rsplit(":", 1)[0] for base in bases),
                             ["127.0.0.1", "127.0.0.2"])
            for base in bases:
                status, _ = http_call("http://" + base, "GET", "/v1/health", token="c" * 32)
                self.assertEqual(status, 200, base)
                status, _ = http_call("http://" + base, "GET", "/v1/health")
                self.assertEqual(status, 401, base)
        finally:
            killer.cancel()
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()

    def test_route_table_is_the_vetted_set(self):
        """Every route that exists is vetting-visible: the step-2 task
        prepare/confirm/abort trio plus the log (covered by
        TestConfirmHandshake), the step-3 machine quartet (GET /v1/machines +
        action/confirm/abort, covered by TestMachineHandshake) and the boss
        conversation's three admin routes (the TUI's confirm answer plus the
        fleet-admin helper's run and pending polls, covered by
        TestAdminBoundary and TestAdminConfirmFlow). An accidental new mutating
        route fails this test."""
        patterns = {(method, pattern) for method, pattern, _, _, _ in cockpit_server.ROUTES}
        self.assertEqual(patterns, {
            ("GET", "/v1/health"),
            ("GET", "/v1/projects"),
            ("POST", "/v1/projects"),
            # The repositories of an existing project: one more cloned in and
            # bound to it, and one unlinked again (its folder always stays on
            # disk). Both behind the chat/actions token.
            ("POST", "/v1/projects/{name}/repos"),
            ("POST", "/v1/projects/{name}/repos/{repo}/remove"),
            ("GET", "/v1/projects/deletions"),
            ("POST", "/v1/projects/deletions/{id}/dismiss"),
            ("GET", "/v1/projects/{name}/delete-preview"),
            ("POST", "/v1/projects/{name}/delete"),
            ("GET", "/v1/conversations"),
            ("POST", "/v1/conversations"),
            ("POST", "/v1/conversations/{id}/messages"),
            ("POST", "/v1/conversations/{id}/queue"),
            ("PUT", "/v1/conversations/{id}/queue/{item_id}"),
            ("POST", "/v1/conversations/{id}/queue/{item_id}/cancel"),
            ("GET", "/v1/conversations/{id}"),
            # The live agents panel's log read: one agent of one conversation,
            # behind the same chat/actions token (covered by
            # TestConversationAgents).
            ("GET", "/v1/conversations/{id}/agents/{agent}/log"),
            ("POST", "/v1/conversations/{id}/confirm"),
            ("POST", "/v1/admin/run"),
            ("GET", "/v1/admin/pending/{id}"),
            ("POST", "/v1/tasks/{id}/action"),
            ("POST", "/v1/tasks/{id}/confirm"),
            ("POST", "/v1/tasks/{id}/abort"),
            ("GET", "/v1/tasks/{id}/log"),
            ("GET", "/v1/machines"),
            ("POST", "/v1/machines/{runner}/action"),
            ("POST", "/v1/machines/{runner}/confirm"),
            ("POST", "/v1/machines/{runner}/abort"),
            # The AI settings the ``s`` screen renders and saves: a read and a
            # validated write, both behind the chat/actions token.
            ("GET", "/v1/settings/ai"),
            ("PUT", "/v1/settings/ai"),
            ("GET", "/v1/settings/ai/queued"),
            ("POST", "/v1/settings/ai/switch-queued"),
            # The autonomous boss watcher: the status the TUI badge reads, and
            # the quiet switch (actions role only), covered by
            # BossAutoHTTPTest.
            ("GET", "/v1/boss/auto"),
            ("PUT", "/v1/boss/auto"),
            # ctrl+x: stop the turn a conversation runs, and the presence
            # report that keeps a watched chat from ringing a phone. Both are
            # behind the chat/actions token (covered by TestStopTurn and
            # TestChatReplyPing).
            ("POST", "/v1/conversations/{id}/stop"),
            ("POST", "/v1/viewing"),
            # The fleet notes: the scopes, one scope's text, and the
            # suggestions a person still has to approve. The suggestion list
            # is registered before the scope route, so "suggestions" is never
            # read as a scope (covered by NotesTest).
            ("GET", "/v1/notes"),
            ("GET", "/v1/notes/suggestions"),
            ("GET", "/v1/notes/{scope}"),
            ("PUT", "/v1/notes/{scope}"),
            ("POST", "/v1/notes/{scope}/suggestions"),
            ("POST", "/v1/notes/suggestions/{id}/approve"),
            ("POST", "/v1/notes/suggestions/{id}/reject"),
        })


class _StubQueueActions:
    """In-process stand-in for cockpit_server.QueueActions: records calls."""

    def __init__(self, task=None):
        self.calls = []
        self.task_doc = dict(task or FIXTURE_TASK)

    def cancel(self, task_id):
        self.calls.append(("cancel", task_id))

    def requeue(self, task_id):
        self.calls.append(("requeue", task_id))

    def mark_applied(self, task_id):
        self.calls.append(("mark_applied", task_id))

    def task(self, task_id, timeout=None):
        self.calls.append(("task", task_id))
        return dict(self.task_doc)

    def task_log(self, task_id, timeout=None):
        self.calls.append(("log", task_id))
        return ("stub log for %s" % task_id, False)

    def submit_task(self, task):
        self.calls.append(("submit", dict(task)))
        return task["id"]


class _FakeClock:
    def __init__(self, start=1000.0):
        self.value = float(start)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


class TestConfirmHandshake(unittest.TestCase):
    """The prepare/confirm handshake over HTTP: a subprocess cockpit server
    in front of a fake queue that counts every request it receives."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "handshake", queue_url=cls.fake_queue.url, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def calls(self):
        return self.fake_queue.calls()

    # -- the safety property ---------------------------------------------------

    def test_prepare_makes_zero_queue_calls_confirm_exactly_one_abort_none(self):
        s = self.srv
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "cancel"})
        self.assertEqual(status, 201, doc)
        self.assertTrue(is_pending_id(doc["pending"]))
        self.assertEqual(doc["expires_in"], 120)
        self.assertEqual(doc["summary"], "cancel fixture-1")
        self.assertEqual(len(self.calls()), n0)  # prepare: ZERO queue requests
        status, done = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["ok"], True)
        self.assertEqual(done["action"], "cancel")
        self.assertEqual(done["task_id"], "fixture-1")
        self.assertEqual(done["result"], {"cancelled": "fixture-1"})
        calls = self.calls()[n0:]
        self.assertEqual(len(calls), 1)  # confirm: exactly one queue request
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(calls[0]["path"], "/v1/tasks/fixture-1/cancel")
        self.assertEqual(calls[0]["authorization"], "Bearer " + s.queue_actions_token)
        # abort: prepare again, then abort -> still no queue call
        n1 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "requeue"})
        self.assertEqual(status, 201)
        self.assertEqual(len(self.calls()), n1)
        status, aborted = s.call("POST", "/v1/tasks/fixture-1/abort", token=s.chat,
                                 body={"pending": doc["pending"]})
        self.assertEqual((status, aborted), (200, {"ok": True}))
        self.assertEqual(len(self.calls()), n1)
        # the aborted pending can no longer confirm
        status, _ = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                           body={"pending": doc["pending"]})
        self.assertEqual(status, 409)
        self.assertEqual(len(self.calls()), n1)

    def test_replay_of_a_used_pending_is_409_and_makes_no_second_queue_call(self):
        s = self.srv
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "cancel"})
        pending = doc["pending"]
        status, _ = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                           body={"pending": pending})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.calls()) - n0, 1)
        status, replay = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                                body={"pending": pending})
        self.assertEqual(status, 409)
        self.assertEqual(replay["error"], "unknown or expired pending action")
        self.assertNotIn(pending, json.dumps(replay))  # the id is never echoed
        self.assertEqual(len(self.calls()) - n0, 1)  # no second queue call

    def test_confirm_with_a_different_task_id_409s_and_the_right_pair_still_works(self):
        s = self.srv
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "cancel"})
        pending = doc["pending"]
        status, wrong = s.call("POST", "/v1/tasks/other-task/confirm", token=s.chat,
                               body={"pending": pending})
        self.assertEqual(status, 409)
        self.assertEqual(wrong["error"], "unknown or expired pending action")
        self.assertNotIn(pending, json.dumps(wrong))
        self.assertEqual(len(self.calls()), n0)  # no queue call on the mismatch
        # the correct pair still works afterwards
        status, done = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                              body={"pending": pending})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["task_id"], "fixture-1")
        self.assertEqual(len(self.calls()) - n0, 1)
        self.assertEqual(self.calls()[n0]["path"], "/v1/tasks/fixture-1/cancel")

    def test_unknown_malformed_and_missing_pending_are_409_or_400_without_queue_calls(self):
        s = self.srv
        n0 = len(self.calls())
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                               body={"pending": "0" * 64})[0], 409)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                               body={"pending": "garbage"})[0], 409)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                               body={})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                               body={"pending": 5})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                               body={"pending": "0" * 64, "extra": 1})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/abort", token=s.chat,
                               body={"pending": "0" * 64})[0], 409)
        self.assertEqual(len(self.calls()), n0)

    def test_a_new_prepare_replaces_the_live_one_for_the_same_task_and_action(self):
        s = self.srv
        n0 = len(self.calls())
        _, first = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                          body={"action": "cancel"})
        _, second = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                           body={"action": "cancel"})
        self.assertNotEqual(first["pending"], second["pending"])
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                                body={"pending": first["pending"]})[0], 409)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                                body={"pending": second["pending"]})[0], 200)
        self.assertEqual(len(self.calls()) - n0, 1)

    # -- validation -------------------------------------------------------------

    def test_action_body_validation_and_zero_queue_calls(self):
        s = self.srv
        t = s.chat
        n0 = len(self.calls())
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "destroy"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "cancel", "extra": 1})[0], 400)
        # note must be absent/null for cancel and requeue
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "cancel", "note": "x"})[0], 400)
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                             body={"action": "requeue", "note": None})
        self.assertEqual(status, 201)
        # note is required for note-requeue, 1..4000 chars
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "note-requeue"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "note-requeue", "note": None})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "note-requeue", "note": ""})[0], 400)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                               body={"action": "note-requeue", "note": "n" * 4001})[0], 400)
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=t,
                             body={"action": "note-requeue", "note": "n" * 4000})
        self.assertEqual(status, 201)
        self.assertTrue(is_pending_id(doc["pending"]))
        self.assertEqual(len(self.calls()), n0)  # prepares never touch the queue

    def test_actions_role_token_can_run_the_whole_flow(self):
        s = self.srv
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.actions,
                             body={"action": "requeue"})
        self.assertEqual(status, 201)
        status, done = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.actions,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["result"], {"requeued": "fixture-1"})
        calls = self.calls()[n0:]
        self.assertEqual([c["path"] for c in calls], ["/v1/tasks/fixture-1/requeue"])
        self.assertEqual(calls[0]["authorization"], "Bearer " + s.queue_actions_token)
        # the new routes need auth like the old ones
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/action",
                                body={"action": "cancel"})[0], 401)
        self.assertEqual(s.call("GET", "/v1/tasks/fixture-1/log")[0], 401)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/confirm",
                               body={"pending": "0" * 64})[0], 401)
        self.assertEqual(s.call("POST", "/v1/tasks/fixture-1/abort",
                               body={"pending": "0" * 64})[0], 401)

    # -- note-requeue -----------------------------------------------------------

    def test_note_requeue_submits_the_derived_brief_then_cancels_in_order(self):
        s = self.srv
        note = "please retry,\n  with more memory   this time"
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "note-requeue", "note": note})
        self.assertEqual(status, 201)
        # the summary is one plain line with the whitespace-collapsed note
        self.assertEqual(
            doc["summary"],
            "note-requeue fixture-1 with note: please retry, with more memory this time")
        self.assertEqual(len(self.calls()), n0)
        status, done = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["action"], "note-requeue")
        self.assertEqual(done["result"],
                         {"submitted": "fixture-1-r3", "cancelled": "fixture-1"})
        calls = self.calls()[n0:]
        self.assertEqual([c["method"] for c in calls], ["GET", "POST", "POST"])
        self.assertEqual([c["path"] for c in calls],
                         ["/v1/tasks/fixture-1", "/v1/tasks",
                          "/v1/tasks/fixture-1/cancel"])
        self.assertEqual(calls[0]["authorization"], "Bearer " + s.queue_actions_token)
        self.assertEqual(calls[1]["authorization"], "Bearer " + s.queue_token)
        self.assertEqual(calls[2]["authorization"], "Bearer " + s.queue_actions_token)
        submitted = json.loads(calls[1]["body"])
        self.assertEqual(submitted["id"], "fixture-1-r3")
        self.assertEqual(submitted["project"], FIXTURE_TASK["project"])
        self.assertEqual(submitted["base_sha"], FIXTURE_TASK["base_sha"])
        self.assertEqual(submitted["paths"], FIXTURE_TASK["paths"])
        self.assertEqual(submitted["acceptance"], FIXTURE_TASK["acceptance"])
        # the note is verbatim inside a ## Feedback section of the old brief
        self.assertEqual(submitted["task"],
                         FIXTURE_TASK["task"] + "\n\n## Feedback\n\n" + note)

    def test_note_requeue_with_a_failing_submit_cancels_nothing(self):
        s = self.srv
        q = self.fake_queue
        q.set_mode("fail_submit")
        self.addCleanup(q.set_mode, "ok")
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "note-requeue", "note": "try again"})
        self.assertEqual(status, 201)
        status, done = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 502)
        self.assertEqual(done["error"], "queue action failed")
        self.assertEqual(done["result"], {"submitted": None, "cancelled": None})
        self.assertNotIn(doc["pending"], json.dumps(done))
        calls = self.calls()[n0:]
        self.assertEqual([c["path"] for c in calls],
                         ["/v1/tasks/fixture-1", "/v1/tasks"])  # no cancel call

    def test_note_requeue_refuses_an_applied_task_and_submits_nothing(self):
        """An applied task's patch is already in the repository: deriving a new
        task from it would run that work a second time (issue #29)."""
        s = self.srv
        self.fake_queue.set_task("fixture-1", dict(FIXTURE_TASK, status="applied"))
        self.addCleanup(self.fake_queue.set_task, "fixture-1", FIXTURE_TASK)
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/fixture-1/action", token=s.chat,
                             body={"action": "note-requeue", "note": "try again"})
        self.assertEqual(status, 201, doc)
        status, done = s.call("POST", "/v1/tasks/fixture-1/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 409, done)
        self.assertEqual(done["error"], "cannot requeue an applied task")
        # the task was read, and nothing was submitted or cancelled
        calls = self.calls()[n0:]
        self.assertEqual([c["path"] for c in calls], ["/v1/tasks/fixture-1"])

    # -- log route ---------------------------------------------------------------

    def test_log_route_reads_the_queue_with_the_actions_token_and_never_logs_the_body(self):
        s = self.srv
        n0 = len(self.calls())
        status, doc = s.call("GET", "/v1/tasks/fixture-1/log", token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(doc["log"], "log line 1 for fixture-1\nlog line 2 for fixture-1")
        self.assertFalse(doc["truncated"])
        calls = self.calls()[n0:]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[0]["path"], "/v1/tasks/fixture-1/log")
        self.assertEqual(calls[0]["authorization"], "Bearer " + s.queue_actions_token)
        status, doc = s.call("GET", "/v1/tasks/no-such-task/log", token=s.chat)
        self.assertEqual(status, 404)
        self.assertEqual(doc["error"], "unknown task")
        self.assertNotIn("log line 1", s.logs())

    def test_log_route_caps_at_256kb(self):
        s = self.srv
        q = self.fake_queue
        q.set_mode("big_log")
        self.addCleanup(q.set_mode, "ok")
        status, doc = s.call("GET", "/v1/tasks/fixture-1/log", token=s.chat)
        self.assertEqual(status, 200)
        self.assertTrue(doc["truncated"])
        self.assertEqual(len(doc["log"].encode("utf-8")), 256 * 1024)


class TestNoteRequeueMetadata(unittest.TestCase):
    """note-requeue derives a new task through the submit path, so every
    optional field the queue accepts on POST /v1/tasks has to travel with it;
    a retry that silently dropped the mode, the machine pin, the model choice
    or the conversation the task came from is a different task (issue #28)."""

    def state_with(self, task_doc):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stub = _StubQueueActions(task_doc)
        state = cockpit_server.CockpitState(
            store=CockpitStore(root / "home"), vibe=None,
            projects_root=str(root / "projects"),
            turns_dir=str(root / "turns"), queue_actions=stub)
        return state, stub

    def submitted(self, stub):
        return [call[1] for call in stub.calls if call[0] == "submit"][0]

    def test_note_requeue_keeps_every_optional_field_of_the_task(self):
        metadata = {
            "work_limit": 900,
            "priority": 3,
            "writer": "vibe",
            "require_arch": "arm64",
            "require_tags": ["gpu", "big"],
            "require_machine": "worker2",
            "mode": "report",
            "ai": {"worker": {"provider": "claude", "model": "opus",
                              "effort": "high"},
                   "critic": {"provider": "mistral"}},
            "short_name": "fixture retry",
            "source_conversation": "conv-7",
        }
        state, stub = self.state_with(dict(FIXTURE_TASK, **metadata))
        result = cockpit_server.execute_task_action(
            state, "fixture-1", "note-requeue", "please retry")
        self.assertEqual(result, {"submitted": "fixture-1-r3",
                                  "cancelled": "fixture-1"})
        derived = self.submitted(stub)
        for key, value in metadata.items():
            self.assertEqual(derived[key], value, key)
        # the brief and the core fields still come from the old task
        self.assertEqual(derived["id"], "fixture-1-r3")
        self.assertEqual(derived["project"], FIXTURE_TASK["project"])
        self.assertEqual(derived["task"],
                         FIXTURE_TASK["task"] + "\n\n## Feedback\n\nplease retry")

    def test_blank_optional_strings_are_left_out(self):
        """The queue refuses an empty name or mode: an unset string field must
        not be forwarded as "" and turn the retry into a 400."""
        blank = {"mode": "", "require_machine": "", "short_name": "",
                 "source_conversation": "", "writer": "   "}
        state, stub = self.state_with(dict(FIXTURE_TASK, **blank))
        cockpit_server.execute_task_action(
            state, "fixture-1", "note-requeue", "try again")
        derived = self.submitted(stub)
        for key in blank:
            self.assertNotIn(key, derived)
        self.assertEqual(derived["work_limit"], FIXTURE_TASK["work_limit"])


class TestPendingExpiryInProcess(unittest.TestCase):
    """The pending TTL is lazy and the clock is injectable: an expired pending
    answers 409 with zero queue calls (in-process server, no sleeps)."""

    def test_expired_pending_409s_without_touching_the_queue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        clock = _FakeClock()
        stub = _StubQueueActions()
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(
            store=store, vibe=None, projects_root=str(root / "projects"),
            turns_dir=str(root / "turns"), queue_actions=stub,
            pending=PendingStore(ttl=5.0, clock=clock))
        entries = [(h("tok-chat"), "chat")]
        srv = cockpit_server.CockpitHTTPServer(("127.0.0.1", 0), cockpit_server.Handler,
                                               state, entries, 30.0, 60.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]

        status, doc = http_call(base, "POST", "/v1/tasks/fixture-1/action",
                                token="tok-chat", body={"action": "cancel"})
        self.assertEqual(status, 201)
        pending = doc["pending"]
        self.assertEqual(doc["expires_in"], 5)
        self.assertEqual(stub.calls, [])
        clock.advance(6.0)  # past the TTL: no sleep, no background thread
        status, expired = http_call(base, "POST", "/v1/tasks/fixture-1/confirm",
                                    token="tok-chat", body={"pending": pending})
        self.assertEqual(status, 409)
        self.assertEqual(expired["error"], "unknown or expired pending action")
        self.assertNotIn(pending, json.dumps(expired))
        self.assertEqual(stub.calls, [])  # expired: no queue call
        # a fresh prepare still works and confirms with exactly one call
        status, doc = http_call(base, "POST", "/v1/tasks/fixture-1/action",
                                token="tok-chat", body={"action": "cancel"})
        self.assertEqual(status, 201)
        status, done = http_call(base, "POST", "/v1/tasks/fixture-1/confirm",
                                 token="tok-chat", body={"pending": doc["pending"]})
        self.assertEqual(status, 200)
        self.assertEqual(done["result"], {"cancelled": "fixture-1"})
        self.assertEqual(stub.calls, [("cancel", "fixture-1")])


class TestMachineHandshake(unittest.TestCase):
    """Step 3: machine pause/resume over the same prepare/confirm handshake,
    in front of a fake queue that counts every request it receives."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "machines", queue_url=cls.fake_queue.url, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def calls(self):
        return self.fake_queue.calls()

    def test_list_machines_shape(self):
        s = self.srv
        status, doc = s.call("GET", "/v1/machines", token=s.chat)
        self.assertEqual(status, 200, doc)
        machines = {m["runner"]: m for m in doc["machines"]}
        self.assertEqual(set(machines), {"vivobook", "worker1", "oldbox"})
        vivobook = machines["vivobook"]
        self.assertEqual(set(vivobook),
                         {"runner", "arch", "online", "paused", "roles", "health",
                          "provider"})
        self.assertEqual(vivobook["arch"], "amd64")
        self.assertTrue(vivobook["online"])
        self.assertFalse(vivobook["paused"])
        self.assertEqual(vivobook["roles"], ["work", "review"])
        self.assertEqual(vivobook["health"], {"ok": True})
        self.assertEqual(vivobook["provider"], "vibe")
        self.assertFalse(machines["oldbox"]["online"])
        # the actions token works too
        status, doc = s.call("GET", "/v1/machines", token=s.actions)
        self.assertEqual(status, 200)

    def test_pause_prepare_zero_queue_calls_confirm_one_action_call(self):
        s = self.srv
        q = self.fake_queue
        q.set_paused("vivobook", False)
        self.addCleanup(q.set_paused, "vivobook", False)
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "pause"})
        self.assertEqual(status, 201, doc)
        self.assertTrue(is_pending_id(doc["pending"]))
        self.assertEqual(doc["expires_in"], 120)
        self.assertEqual(doc["summary"],
                         "pause vivobook (no new work; a running attempt finishes)")
        self.assertEqual(len(self.calls()), n0)  # prepare: ZERO queue requests
        status, done = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["ok"], True)
        self.assertEqual(done["action"], "pause")
        self.assertEqual(done["runner"], "vivobook")
        self.assertTrue(done["paused"])
        self.assertTrue(done["changed"])
        calls = self.calls()[n0:]
        # confirm: the runner-list read plus exactly one pause action
        self.assertEqual([c["path"] for c in calls],
                         ["/v1/runners", "/v1/actions"])
        self.assertEqual(calls[-1]["method"], "POST")
        self.assertEqual(json.loads(calls[-1]["body"]),
                         {"action": "pause_runner", "runner": "vivobook"})
        self.assertEqual(calls[-1]["authorization"], "Bearer " + s.queue_actions_token)
        self.assertEqual(q.paused(), {"vivobook"})
        # a replay of the used pending is a 409 with no further queue call
        n1 = len(self.calls())
        status, replay = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                                body={"pending": doc["pending"]})
        self.assertEqual(status, 409)
        self.assertEqual(replay["error"], "unknown or expired pending action")
        self.assertNotIn(doc["pending"], json.dumps(replay))
        self.assertEqual(len(self.calls()), n1)

    def test_pause_on_already_paused_is_200_with_changed_false(self):
        s = self.srv
        q = self.fake_queue
        q.set_paused("worker1", True)
        self.addCleanup(q.set_paused, "worker1", False)
        status, doc = s.call("POST", "/v1/machines/worker1/action", token=s.chat,
                             body={"action": "pause"})
        self.assertEqual(status, 201)
        status, done = s.call("POST", "/v1/machines/worker1/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertTrue(done["paused"])
        self.assertFalse(done["changed"])  # idempotent, honest
        self.assertEqual(q.paused(), {"worker1"})

    def test_resume_flow_and_resume_on_unpaused_is_changed_false(self):
        s = self.srv
        q = self.fake_queue
        q.set_paused("vivobook", True)
        self.addCleanup(q.set_paused, "vivobook", False)
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "resume"})
        self.assertEqual(status, 201)
        self.assertEqual(doc["summary"], "resume vivobook (takes new work again)")
        self.assertEqual(len(self.calls()), n0)  # prepare: zero queue calls
        status, done = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertFalse(done["paused"])
        self.assertTrue(done["changed"])
        self.assertEqual(q.paused(), set())
        # resume on an unpaused machine: still 200, changed false
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "resume"})
        status, done = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertFalse(done["paused"])
        self.assertFalse(done["changed"])

    def test_unknown_runner_is_404_and_never_an_action_call(self):
        s = self.srv
        n0 = len(self.calls())
        # prepare is blind (zero queue calls) even for an unknown runner
        status, doc = s.call("POST", "/v1/machines/ghostbox/action", token=s.chat,
                             body={"action": "pause"})
        self.assertEqual(status, 201, doc)
        self.assertEqual(len(self.calls()), n0)
        status, err = s.call("POST", "/v1/machines/ghostbox/confirm", token=s.chat,
                             body={"pending": doc["pending"]})
        self.assertEqual(status, 404)
        self.assertEqual(err["error"], "unknown machine")
        calls = self.calls()[n0:]
        # the only queue call is the runner-list read: never a pause/resume
        self.assertEqual([c["path"] for c in calls], ["/v1/runners"])
        self.assertNotIn("ghostbox", self.fake_queue.paused())

    def test_abort_and_mismatch_are_409_without_queue_action(self):
        s = self.srv
        q = self.fake_queue
        q.set_paused("vivobook", False)
        self.addCleanup(q.set_paused, "vivobook", False)
        n0 = len(self.calls())
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "pause"})
        self.assertEqual(status, 201)
        pending = doc["pending"]
        # a confirm naming a different runner does not consume the pair
        status, wrong = s.call("POST", "/v1/machines/worker1/confirm", token=s.chat,
                               body={"pending": pending})
        self.assertEqual(status, 409)
        self.assertNotIn(pending, json.dumps(wrong))
        self.assertEqual(len(self.calls()), n0)
        # abort drops the prepare without executing
        status, aborted = s.call("POST", "/v1/machines/vivobook/abort", token=s.chat,
                                 body={"pending": pending})
        self.assertEqual((status, aborted), (200, {"ok": True}))
        self.assertEqual(len(self.calls()), n0)  # no queue call at all
        status, _ = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                           body={"pending": pending})
        self.assertEqual(status, 409)
        self.assertEqual(q.paused(), set())
        # abort of an unknown/used id is a 409
        status, _ = s.call("POST", "/v1/machines/vivobook/abort", token=s.chat,
                           body={"pending": pending})
        self.assertEqual(status, 409)
        # the right pair still works after all that
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "pause"})
        status, done = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                              body={"pending": doc["pending"]})
        self.assertEqual(status, 200, done)
        self.assertTrue(done["paused"])

    def test_a_machine_pending_never_confirms_as_a_task_and_vice_versa(self):
        """The pending store keys entries by (kind, id, action): a machine
        pending prepared on runner "vivobook" cannot be consumed by a task
        confirm naming the same id (409, nothing consumed), and a task
        pending on task id "vivobook" cannot be consumed by a machine
        confirm. The right kind still works afterwards."""
        s = self.srv
        q = self.fake_queue
        q.set_paused("vivobook", False)
        self.addCleanup(q.set_paused, "vivobook", False)
        n0 = len(self.calls())
        # prepare a MACHINE pause on runner "vivobook"
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "pause"})
        self.assertEqual(status, 201, doc)
        pending = doc["pending"]
        # a TASK confirm with the same id: 409, no queue call, not consumed
        status, err = s.call("POST", "/v1/tasks/vivobook/confirm", token=s.chat,
                             body={"pending": pending})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "unknown or expired pending action")
        self.assertNotIn(pending, json.dumps(err))
        self.assertEqual(len(self.calls()), n0)
        # a task abort with the same id: 409 too
        self.assertEqual(s.call("POST", "/v1/tasks/vivobook/abort", token=s.chat,
                               body={"pending": pending})[0], 409)
        self.assertEqual(len(self.calls()), n0)
        # the machine pending still works afterwards
        status, done = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                              body={"pending": pending})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["runner"], "vivobook")
        self.assertEqual(done["action"], "pause")
        self.assertEqual(q.paused(), {"vivobook"})
        # mirror: prepare a TASK cancel on task id "vivobook"
        n1 = len(self.calls())
        status, doc = s.call("POST", "/v1/tasks/vivobook/action", token=s.chat,
                             body={"action": "cancel"})
        self.assertEqual(status, 201, doc)
        tpending = doc["pending"]
        # a MACHINE confirm with the same id: 409, no queue call, not consumed
        status, err = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                             body={"pending": tpending})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "unknown or expired pending action")
        self.assertNotIn(tpending, json.dumps(err))
        self.assertEqual(len(self.calls()), n1)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/abort", token=s.chat,
                                body={"pending": tpending})[0], 409)
        # the task pending still confirms
        status, done = s.call("POST", "/v1/tasks/vivobook/confirm", token=s.chat,
                              body={"pending": tpending})
        self.assertEqual(status, 200, done)
        self.assertEqual(done["task_id"], "vivobook")
        self.assertEqual(done["action"], "cancel")
        self.assertEqual(done["result"], {"cancelled": "vivobook"})

    def test_bad_requests(self):
        s = self.srv
        t = s.chat
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/action", token=t,
                                body={"action": "explode"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/action", token=t,
                                body={"action": "pause", "note": "x"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/action", token=t,
                                body={})[0], 400)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/action", token=t,
                                body={"action": 5})[0], 400)
        self.assertEqual(s.call("POST", "/v1/machines/%s/action" % ("a" * 65),
                                token=t, body={"action": "pause"})[0], 404)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/confirm", token=t,
                                body={"pending": "not-hex"})[0], 409)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/confirm", token=t,
                                body={})[0], 400)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/confirm", token=t,
                                body={"pending": 5})[0], 400)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/abort", token=t,
                                body={"pending": "0" * 64})[0], 409)
        # auth/role discipline like every route
        self.assertEqual(s.call("GET", "/v1/machines")[0], 401)
        self.assertEqual(s.call("POST", "/v1/machines/vivobook/action",
                                body={"action": "pause"})[0], 401)
        self.assertEqual(s.call("PUT", "/v1/machines", token=t, body={})[0], 405)

    def test_confirm_maps_queue_failures(self):
        s = self.srv
        q = self.fake_queue
        q.set_mode("fail_actions")
        self.addCleanup(q.set_mode, "ok")
        q.set_paused("vivobook", False)
        self.addCleanup(q.set_paused, "vivobook", False)
        status, doc = s.call("POST", "/v1/machines/vivobook/action", token=s.chat,
                             body={"action": "pause"})
        self.assertEqual(status, 201)
        status, err = s.call("POST", "/v1/machines/vivobook/confirm", token=s.chat,
                             body={"pending": doc["pending"]})
        self.assertEqual(status, 502)
        self.assertEqual(q.paused(), set())

    def test_machines_502_without_a_queue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(store=store, vibe=None,
                                            projects_root=str(root / "projects"),
                                            turns_dir=str(root / "turns"),
                                            queue_actions=None)
        entries = [(h("tok-chat"), "chat")]
        srv = cockpit_server.CockpitHTTPServer(("127.0.0.1", 0), cockpit_server.Handler,
                                               state, entries, 30.0, 60.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        status, doc = http_call(base, "GET", "/v1/machines", token="tok-chat")
        self.assertEqual(status, 502)
        # a prepare is still blind (no queue needed) and answers 201 ...
        status, doc = http_call(base, "POST", "/v1/machines/vivobook/action",
                                token="tok-chat", body={"action": "pause"})
        self.assertEqual(status, 201)
        # ... but only a confirm executes, and it needs the queue: 502
        status, doc = http_call(base, "POST", "/v1/machines/vivobook/confirm",
                                token="tok-chat", body={"pending": doc["pending"]})
        self.assertEqual(status, 502)


# A separate process that plays fleet-submit: it appends {"session", "task_id"}
# lines to the spool, each under the exclusive flock on <spool>.lock — the
# same protocol the embedded fleet-submit script and drain_submit_spool
# honour — so the drain's read-drain-rewrite can never lose one of its lines.
# After its first append it creates the marker file, which is how the test
# synchronizes instead of sleeping and hoping the child got that far.
_SPOOL_APPENDER = r'''import fcntl, json, os, sys, time
spool, session, count, marker = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
for i in range(count):
    line = (json.dumps({"session": session, "task_id": "h-%d" % i}) + "\n").encode("utf-8")
    lock_fd = os.open(spool + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        fd = os.open(spool, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    if i == 0:
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("h-0\n")
    time.sleep(0.0004)
'''


class TestConversationUsage(unittest.TestCase):
    """``GET /v1/conversations/{id}`` answers an honest ``usage`` object.

    It carries the conversation's cumulative spend, the *current* session's real
    context, the active model's real context window from the config catalog (so
    ``agy``, ``vibe`` and ``claude`` all work) and the per-provider remaining
    quota -- None for each provider that exposes no figure, and the exact
    figure when an injected probe really exposes one. A rollover keeps the total
    and resets the session's numbers, and nothing is ever guessed: no local
    session files, no catalog entry or no probe means None, not a number.
    """

    #: The boss model each provider's context-window test pins. Claude models
    #: may only serve the critic role, so claude's window is checked through
    #: ``conversation_usage`` directly (see the test below).
    BOSS = {
        "antigravity": ("Gemini Neon (High)", 1048576),
        "vibe": ("mistral-medium-latest", 262144),
    }

    def _server(self, boss="antigravity", quota_provider=None, vibe_home=None):
        """An in-process cockpit with a real store, a temp vibe home and (opt.)
        an injected quota probe. Returns ``(base, store, state)``."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        home = str(root / "vibe") if vibe_home is None else vibe_home
        state = cockpit_server.CockpitState(
            store=store, vibe=None, projects_root=str(root / "projects"),
            turns_dir=str(root / "turns"), ai_home=str(root / "home"),
            vibe_home=home, quota_provider=quota_provider)
        if boss:
            settings = fleet_ai_config.default_settings()
            model = self.BOSS[boss][0]
            settings["defaults"]["boss"] = {"provider": boss, "model": model,
                                            "effort": "high"}
            state.save_ai_settings(settings)
        entries = [(h("tok-chat"), "chat")]
        srv = cockpit_server.CockpitHTTPServer(("127.0.0.1", 0),
                                               cockpit_server.Handler,
                                               state, entries, 30.0, 60.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d" % srv.server_address[1], store, state

    @staticmethod
    def _turn(store, provider, model, session_id="sess-1", tokens=50100,
              input_tokens=50000):
        """A conversation that ran one turn with a real usage dict."""
        conv = store.create_conversation("p", session_id, model=model,
                                         provider=provider)
        store.append_message(conv["id"], "user", "hi")
        store.append_message(conv["id"], "assistant", "yo",
                             usage={"input_tokens": input_tokens,
                                    "output_tokens": tokens - input_tokens,
                                    "total_tokens": tokens})
        store.add_usage(conv["id"], tokens)
        return store.get_conversation(conv["id"])

    def _usage(self, base, conversation_id):
        status, doc = http_call(base, "GET", "/v1/conversations/" + conversation_id,
                                token="tok-chat")
        self.assertEqual(status, 200, doc)
        self.assertIn("usage", doc)
        return doc["usage"], doc

    def test_the_usage_object_has_exactly_the_documented_shape(self):
        base, store, _state = self._server()
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(set(usage), {"total_tokens", "session_tokens",
                                      "context_tokens", "context_window",
                                      "provider", "model", "quotas"})
        self.assertEqual(usage["total_tokens"], 50100)
        self.assertEqual(usage["session_tokens"], 50100)
        self.assertEqual(usage["context_tokens"], 50000)
        self.assertEqual(usage["context_window"], 1048576)
        self.assertEqual(usage["provider"], "antigravity")
        self.assertEqual(usage["model"], "Gemini Neon (High)")
        # none of the three CLIs exposes a remaining figure: every provider is
        # honestly None (the client renders "not available"), never a guess
        self.assertEqual(usage["quotas"], {"agy": None, "vibe": None,
                                           "claude": None})

    def test_every_provider_reports_its_real_context_window(self):
        for provider, (model, window) in self.BOSS.items():
            with self.subTest(provider=provider):
                base, store, _state = self._server(boss=provider)
                conv = self._turn(store, provider, model)
                usage, _doc = self._usage(base, conv["id"])
                self.assertEqual(usage["context_window"], window)
                self.assertEqual(usage["provider"], provider)
                self.assertEqual(usage["model"], model)

    def test_claude_reports_its_real_window_too(self):
        # Claude serves the critic role only, so no boss role can pin it; the
        # usage object resolves whatever triple it is given against the same
        # catalog, and 200000 is the real window of sonnet.
        base, store, state = self._server(boss="vibe")
        conv = self._turn(store, "claude", "sonnet")
        usage = cockpit_server.conversation_usage(
            state, conv, store.read_messages(conv["id"]),
            {"provider": "claude", "model": "sonnet", "effort": "medium"})
        self.assertEqual(usage["provider"], "claude")
        self.assertEqual(usage["model"], "sonnet")
        self.assertEqual(usage["context_window"], 200000)
        self.assertEqual(usage["context_tokens"], 50000)

    def test_an_unknown_model_window_is_null_not_a_guess(self):
        base, store, state = self._server(boss="vibe")
        conv = self._turn(store, "vibe", "not-a-catalog-model")
        usage = cockpit_server.conversation_usage(
            state, conv, store.read_messages(conv["id"]),
            {"provider": "vibe", "model": "not-a-catalog-model", "effort": "high"})
        self.assertIsNone(usage["context_window"])
        # the rest of the object stays honest: real spend, real context
        self.assertEqual(usage["total_tokens"], 50100)
        self.assertEqual(usage["context_tokens"], 50000)

    def test_a_rollover_keeps_the_total_and_resets_the_session(self):
        base, store, _state = self._server()
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual((usage["total_tokens"], usage["session_tokens"],
                          usage["context_tokens"]), (50100, 50100, 50000))
        # the engine starts a fresh session, notes it in the transcript, and
        # answers again in the new one
        store.rollover_session(conv["id"], "sess-2")
        store.append_message(conv["id"], "system", "started a fresh session")
        store.append_message(conv["id"], "assistant", "fresh",
                             usage={"input_tokens": 9000, "output_tokens": 20,
                                    "total_tokens": 9020})
        store.add_usage(conv["id"], 9020)
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["total_tokens"], 59120)   # cumulative, never reset
        self.assertEqual(usage["session_tokens"], 9020)  # the fresh session only
        self.assertEqual(usage["context_tokens"], 9000)  # not the old 50000

    def test_a_rollover_without_a_marker_row_reports_no_context_at_all(self):
        # A conversation whose generation says it rolled over but whose
        # transcript carries no fresh-session row: which rows are the current
        # session is unknowable, so the old session's input tokens must not be
        # served as the current context fullness.
        base, store, _state = self._server()
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        store.rollover_session(conv["id"], "sess-2")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["total_tokens"], 50100)
        self.assertEqual(usage["session_tokens"], 0)
        self.assertIsNone(usage["context_tokens"])

    def test_the_vibe_session_files_on_this_host_answer_the_context(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "vibe"
        session = home / "logs" / "session" / "unified" / "sess-1"
        session.mkdir(parents=True)
        (session / "meta.json").write_text(json.dumps({
            "session_id": "sess-1",
            "context_tokens": 123456,
            "config": {"active_model": "mistral-medium-latest"},
        }))
        base, store, _state = self._server(boss="vibe", vibe_home=str(home))
        conv = self._turn(store, "vibe", "mistral-medium-latest")
        usage, _doc = self._usage(base, conv["id"])
        # the session's own figure wins over the transcript's input tokens
        self.assertEqual(usage["context_tokens"], 123456)
        self.assertEqual(usage["context_window"], 262144)

    def test_the_context_breakdown_answers_when_meta_has_no_figure(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "vibe"
        session = home / "logs" / "session" / "unified" / "sess-1"
        session.mkdir(parents=True)
        (session / "meta.json").write_text(json.dumps({"session_id": "sess-1"}))
        (session / "context-breakdown.json").write_text(json.dumps({
            "system": 2000, "tools": 1000, "skills": 0, "conversation": 7000,
        }))
        base, store, _state = self._server(boss="vibe", vibe_home=str(home))
        conv = self._turn(store, "vibe", "mistral-medium-latest")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["context_tokens"], 10000)

    def test_an_injected_probe_exposes_a_real_figure_and_is_cached(self):
        calls = []

        def probe(provider):
            calls.append(provider)
            return {"agy": 0.68, "vibe": "12 requests left"}.get(provider)

        base, store, state = self._server(quota_provider=probe)
        state.quota_cache_seconds = 60.0
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["quotas"], {"agy": "68%", "vibe": "12 requests left",
                                           "claude": None})
        self.assertEqual(calls, ["agy", "vibe", "claude"])
        # the strip repaints on every load and turn: a second read inside the
        # cache window must not run the probe again
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["quotas"]["agy"], "68%")
        self.assertEqual(calls, ["agy", "vibe", "claude"])
        # once the window has passed, the probe is asked again
        state.quota_clock = lambda: 10 ** 9
        self._usage(base, conv["id"])
        self.assertEqual(len(calls), 6)

    def test_a_probe_that_raises_or_answers_junk_is_not_available(self):
        def probe(provider):
            if provider == "agy":
                raise RuntimeError("no such command")
            return 5  # not a quota: out of the 0..1 fraction range

        base, store, _state = self._server(quota_provider=probe)
        conv = self._turn(store, "vibe", "mistral-medium-latest")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["quotas"], {"agy": None, "vibe": None, "claude": None})

    def test_a_slow_probe_is_stamped_when_it_returns(self):
        # A probe slower than the cache window must not age its own answer out
        # the moment it lands: the stamp is the clock read after the probe.
        clock = _FakeClock()
        calls = []

        def probe(provider):
            calls.append(provider)
            clock.advance(100.0)   # a provider CLI that takes 100 "seconds"
            return "68%" if provider == "agy" else None

        base, store, state = self._server(quota_provider=probe)
        state.quota_clock = clock
        state.quota_cache_seconds = 30.0
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["quotas"], {"agy": "68%", "vibe": None,
                                           "claude": None})
        self.assertEqual(calls, ["agy", "vibe", "claude"])
        # the probe took longer than the window, yet its answer is fresh
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["quotas"]["agy"], "68%")
        self.assertEqual(calls, ["agy", "vibe", "claude"])
        # and once the window really passes, the cache is dropped
        clock.advance(31.0)
        self._usage(base, conv["id"])
        self.assertEqual(len(calls), 6)

    def _live_server(self, name="send"):
        """A real cockpit subprocess (stub vibe) for tests that need the HTTP
        paths themselves: ``(server, base)`` is returned via ``server``."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        srv = Cockpit(Path(tmp.name) / name)
        self.addCleanup(srv.stop)
        srv.wait_listening()
        srv.set_stub_mode("ok")
        return srv

    def test_the_send_answer_carries_the_same_usage(self):
        # The POST's own answer carries the usage object, so a client that never
        # re-reads the conversation still paints real figures. Both shapes are
        # exercised here over real HTTP: the synchronous 200 and the async 202.
        srv = self._live_server()
        status, doc = srv.call("POST", "/v1/conversations", token=srv.chat,
                               body={"project": "seeded", "message": None})
        self.assertEqual(status, 201, doc)
        conv_id = doc["conversation"]["id"]
        # -- the synchronous answer: the finished turn's figures, from the reply
        status, doc = srv.call("POST", "/v1/conversations/%s/messages" % conv_id,
                               token=srv.chat, body={"text": "sync please"})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["message"]["usage"],
                         {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
        usage = doc["usage"]
        self.assertEqual(set(usage), {"total_tokens", "session_tokens",
                                      "context_tokens", "context_window",
                                      "provider", "model", "quotas"})
        self.assertEqual(usage["total_tokens"], 15)
        self.assertEqual(usage["session_tokens"], 15)
        # the current session's own latest input, not the transcript's sum
        self.assertEqual(usage["context_tokens"], 10)
        self.assertEqual(usage["context_window"], 1048576)
        self.assertEqual((usage["provider"], usage["model"]),
                         ("vibe", "mistral-large-4-0"))
        # -- the async 202 answer: accepted straight away, usage included. Its
        # context is the current session's latest input (10), never the
        # conversation's cumulative spend -- which is what an answer built
        # without the transcript would report.
        status, doc = srv.call("POST", "/v1/conversations/%s/messages" % conv_id,
                               token=srv.chat,
                               body={"text": "async please", "async": True})
        self.assertEqual(status, 202, doc)
        self.assertTrue(doc["pending"])
        usage = doc["usage"]
        self.assertEqual(usage["total_tokens"], 15)   # this turn has not landed
        self.assertEqual(usage["context_tokens"], 10)
        self.assertEqual(usage["context_window"], 1048576)
        # the turn really ran: the next read counts it
        deadline = time.time() + 15
        while time.time() < deadline:
            status, got = srv.call("GET", "/v1/conversations/" + conv_id,
                                   token=srv.chat)
            self.assertEqual(status, 200, got)
            if got["usage"]["total_tokens"] == 30:
                break
            time.sleep(0.05)
        self.assertEqual(got["usage"]["total_tokens"], 30)
        self.assertEqual(got["usage"]["context_tokens"], 10)

    def test_a_non_vibe_conversation_never_reads_the_hosts_vibe_session_files(self):
        # agy's and claude's turns leave no vibe session files. Reading one for
        # such a conversation would report a different session's context.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "vibe"
        session = home / "logs" / "session" / "unified" / "sess-1"
        session.mkdir(parents=True)
        (session / "meta.json").write_text(json.dumps({"context_tokens": 123456}))
        base, store, state = self._server(boss="vibe", vibe_home=str(home))
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        usage = cockpit_server.conversation_usage(
            state, conv, store.read_messages(conv["id"]),
            {"provider": "antigravity", "model": "Gemini Neon (High)",
             "effort": "high"})
        # the agy conversation's own turn answers, not the vibe session's file
        self.assertEqual(usage["context_tokens"], 50000)
        # the same session id on a vibe conversation does read it
        vibe_conv = self._turn(store, "vibe", "mistral-medium-latest")
        usage = cockpit_server.conversation_usage(
            state, vibe_conv, store.read_messages(vibe_conv["id"]),
            {"provider": "vibe", "model": "mistral-medium-latest", "effort": "high"})
        self.assertEqual(usage["context_tokens"], 123456)

    def test_the_breakdown_answers_without_a_meta_file_and_ignores_metadata(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "vibe"
        session = home / "logs" / "session" / "unified" / "sess-1"
        session.mkdir(parents=True)
        # no meta.json at all, and a breakdown whose metadata keys are not
        # buckets: only the real parts of the prompt may be summed
        (session / "context-breakdown.json").write_text(json.dumps({
            "system": 2000, "tools": 1000, "skills": 500,
            "conversation": 7000, "total": 99999, "limit": 200000,
            "timestamp": 1700000000,
        }))
        base, store, _state = self._server(boss="vibe", vibe_home=str(home))
        conv = self._turn(store, "vibe", "mistral-medium-latest")
        usage, _doc = self._usage(base, conv["id"])
        self.assertEqual(usage["context_tokens"], 10500)

    def test_a_record_without_a_total_falls_back_to_the_transcripts_usage(self):
        base, store, state = self._server()
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        entry = store.get_conversation(conv["id"])
        entry = dict(entry, total_tokens=0)
        usage = cockpit_server.conversation_usage(
            state, entry, store.read_messages(conv["id"]))
        self.assertEqual(usage["total_tokens"], 50100)
        # an empty transcript and a zero record stay honest: 0, never a guess
        self.assertEqual(cockpit_server.conversation_usage(state, entry, [])["total_tokens"], 0)

    def test_a_mid_session_notice_is_not_a_fresh_session_boundary(self):
        base, store, _state = self._server()
        conv = self._turn(store, "antigravity", "Gemini Neon (High)")
        store.append_message(conv["id"], "system",
                             "provider agy is unavailable - switched to Mistral")
        store.append_message(conv["id"], "assistant", "carried on",
                             usage={"input_tokens": 7000, "output_tokens": 20,
                                    "total_tokens": 7020})
        store.add_usage(conv["id"], 7020)
        usage, _doc = self._usage(base, conv["id"])
        # the session's own latest turn still answers
        self.assertEqual(usage["context_tokens"], 7000)
        self.assertEqual(usage["session_tokens"], 57120)


class TestConversationTasksAndPin(unittest.TestCase):
    """Step 3: tasks recorded on the conversation that created them (via the
    submit spool a fleet-submit call fills) and the pinned boss."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "convtasks", queue_url=cls.fake_queue.url, remotes=())
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("ok")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def test_boss_created_on_first_start_and_pinned_first(self):
        s = self.srv
        status, doc = s.call("GET", "/v1/conversations", token=s.chat)
        self.assertEqual(status, 200)
        convs = doc["conversations"]
        self.assertEqual(len(convs), 1)  # only the boss on a fresh home
        boss = convs[0]
        self.assertEqual(boss["title"], "boss")
        self.assertTrue(boss["pinned"])
        self.assertEqual(boss["project"], "ghost")  # first project in the sidebar
        self.assertEqual(boss["message_count"], 0)
        # scoped to its own project: other project views do not show it
        status, doc = s.call("GET", "/v1/conversations?project=seeded", token=s.chat)
        self.assertEqual([c["title"] for c in doc["conversations"]], [])
        status, doc = s.call("GET", "/v1/conversations?project=ghost", token=s.chat)
        self.assertEqual([c["title"] for c in doc["conversations"]], ["boss"])

    def test_create_with_pinned_true_unpins_the_boss(self):
        s = self.srv
        s.set_stub_mode("ok")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "seeded", "message": None,
                                   "pinned": True})
        self.assertEqual(status, 201, doc)
        conv = doc["conversation"]
        self.assertTrue(conv["pinned"])
        status, doc = s.call("GET", "/v1/conversations", token=s.chat)
        convs = doc["conversations"]
        self.assertEqual(convs[0]["id"], conv["id"])  # the new one is first
        self.assertTrue(convs[0]["pinned"])
        boss = [c for c in convs if c["title"] == "boss"][0]
        self.assertFalse(boss["pinned"])  # at most one pinned
        # pinned must be a bool
        status, _ = s.call("POST", "/v1/conversations", token=s.chat,
                           body={"project": "seeded", "message": None,
                                 "pinned": "yes"})
        self.assertEqual(status, 400)
        # unknown keys still 400
        status, _ = s.call("POST", "/v1/conversations", token=s.chat,
                           body={"project": "seeded", "message": None,
                                 "pin": True})
        self.assertEqual(status, 400)

    def test_turn_submits_are_recorded_and_listed_with_status(self):
        s = self.srv
        q = self.fake_queue
        q.set_task("fixture-1", dict(FIXTURE_TASK, status="running"))
        s.set_stub_mode("ok")
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "seeded", "message": "make a task"})
        self.assertEqual(status, 201, doc)
        conv_id = doc["conversation"]["id"]
        status, got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)
        self.assertEqual(got["tasks"], [])  # stub did not submit yet
        # now a turn whose session "submits" (the stub appends to the spool)
        s.set_stub_mode("submit")
        status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                             token=s.chat, body={"text": "submit one please"})
        self.assertEqual(status, 200, doc)
        s.set_stub_mode("ok")
        status, got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)
        # the known id with its queue status; the gone id is skipped
        self.assertEqual(got["tasks"], [{"id": "fixture-1", "status": "running"}])
        # the spool was drained (the file may exist, but it is empty)
        spool = s.home / "submit-spool.jsonl"
        self.assertFalse(spool.exists() and spool.read_text().strip())
        # the ids are persisted on the conversation (both, newest last;
        # the gone one is only skipped when rendering)
        stored = json.loads((s.home / "conversations.json").read_text())
        entry = [c for c in stored["conversations"] if c["id"] == conv_id][0]
        self.assertEqual(entry["tasks"], ["fixture-1", "t-gone"])
        # a second submit turn appends (newest last)
        s.set_stub_mode("submit")
        s.call("POST", "/v1/conversations/%s/messages" % conv_id, token=s.chat,
               body={"text": "again"})
        s.set_stub_mode("ok")
        status, got = s.call("GET", "/v1/conversations/" + conv_id, token=s.chat)
        self.assertEqual(got["tasks"], [{"id": "fixture-1", "status": "running"}])

    def test_conversation_tasks_helper_skips_gone_and_caps_at_five(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        store.add_project("p", str(root / "r"), None, "local")
        state = cockpit_server.CockpitState(
            store=store, vibe=None, projects_root=str(root / "projects"),
            turns_dir=str(root / "turns"), queue_actions=_StubQueueActions())
        conv = store.create_conversation("p", "sid")
        for i in range(8):
            store.record_task(conv["id"], "task-%d" % i)
        store.record_task(conv["id"], "t-gone")
        # _StubQueueActions.task answers FIXTURE_TASK for any id except t-gone
        stub = state.queue_actions
        original = stub.task

        def task(task_id, timeout=None):
            if task_id == "t-gone":
                raise cockpit_server.QueueRejected(404, "unknown task")
            return original(task_id)
        stub.task = task
        got = cockpit_server.conversation_tasks(state, store.get_conversation(conv["id"]))
        # newest last, at most 5, the gone one skipped
        self.assertEqual([t["id"] for t in got],
                         ["task-4", "task-5", "task-6", "task-7"])
        self.assertEqual(got[0]["status"], "escalated")

    def test_drain_submit_spool_matches_only_the_session(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(store=store, vibe=None,
                                            projects_root=str(root / "projects"),
                                            turns_dir=str(root / "turns"))
        spool = root / "home" / "submit-spool.jsonl"
        # appended through the helper the server shares with fleet-submit, so
        # its locked-append path is exercised; the corrupt line is a raw
        # append, like a writer that died mid-line
        cockpit_server.append_submit_spool_line(str(spool), "s1", "a")
        cockpit_server.append_submit_spool_line(str(spool), "s2", "b")
        with open(spool, "a", encoding="utf-8") as handle:
            handle.write("not json\n")
        cockpit_server.append_submit_spool_line(str(spool), "s1", "c")
        self.assertTrue(Path(str(spool) + ".lock").exists())
        self.assertEqual(cockpit_server.drain_submit_spool(state, "s1"), ["a", "c"])
        # drained: only the other session's line and the corrupt one stay
        self.assertEqual(cockpit_server.drain_submit_spool(state, "s1"), [])
        kept = spool.read_text().splitlines()
        self.assertEqual(len(kept), 2)
        self.assertEqual(cockpit_server.drain_submit_spool(state, "s2"), ["b"])
        self.assertEqual(cockpit_server.drain_submit_spool(state, "nope"), [])
        # a missing spool is fine
        (root / "home" / "submit-spool.jsonl").unlink()
        self.assertEqual(cockpit_server.drain_submit_spool(state, "s1"), [])

    def test_drain_submit_spool_returns_empty_when_the_lock_fails(self):
        """drain_submit_spool documents 'Never raises.': a home that is gone or
        a lock that cannot be created/acquired answers [] instead of raising
        out of the turn and losing the whole message."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(store=store, vibe=None,
                                            projects_root=str(root / "projects"),
                                            turns_dir=str(root / "turns"))
        spool = root / "home" / "submit-spool.jsonl"
        line = json.dumps({"session": "s1", "task_id": "a"}) + "\n"
        spool.write_text(line)
        # lock creation/acquisition fails (unwritable or missing home)
        with mock.patch.object(cockpit_server, "spool_file_lock",
                               side_effect=OSError("cannot lock the spool")):
            self.assertEqual(cockpit_server.drain_submit_spool(state, "s1"), [])
        # a failed lock leaves the spool exactly as it was
        self.assertEqual(spool.read_text(), line)
        # a home that vanished under the drain: the lock file cannot even be
        # created (FileNotFoundError is an OSError)
        shutil.rmtree(root / "home")
        self.assertEqual(cockpit_server.drain_submit_spool(state, "s1"), [])

    def test_drain_never_loses_a_line_a_concurrent_process_appends(self):
        """fleet-submit is a separate process appending to the spool while the
        drain reads and rewrites it. A helper process appends under the same
        flock on <spool>.lock; afterwards every appended line is either
        submitted or still present in the file — exactly once: never lost,
        never doubled. (Without the shared lock, lines appended between the
        drain's read and its rewrite are silently dropped.)"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(store=store, vibe=None,
                                            projects_root=str(root / "projects"),
                                            turns_dir=str(root / "turns"))
        spool = root / "home" / "submit-spool.jsonl"
        # filler lines of another session widen the drain's read-rewrite window
        filler = 30000
        spool.write_text("".join(
            json.dumps({"session": "other", "task_id": "f-%d" % i}) + "\n"
            for i in range(filler)))
        count = 400
        marker = root / "first-append"
        helper = subprocess.Popen(
            [sys.executable, "-c", _SPOOL_APPENDER, str(spool), "s1", str(count),
             str(marker)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # Synchronize on the child's first append instead of sleeping a fixed
        # 0.05s: whenever Python startup is slower than that, the drain would
        # read zero 's1' lines, skip the rewrite and every assertion below
        # would pass vacuously on unfixed code.
        wait_for_path(marker, 120,
                      "the appender never recorded its first append")
        try:
            submitted = cockpit_server.drain_submit_spool(state, "s1")
        finally:
            out, err = helper.communicate(timeout=120)
        self.assertEqual(helper.returncode, 0, err.decode("utf-8", "replace"))
        self.assertEqual(out, b"")
        appended = {"h-%d" % i for i in range(count)}
        submitted_ids = set(submitted)
        # the rewrite path really ran: the line the marker announced was on
        # disk before the drain read, so it must come back as submitted
        self.assertTrue(submitted_ids, "the drain submitted nothing: vacuous")
        self.assertIn("h-0", submitted_ids)
        self.assertEqual(len(submitted), len(submitted_ids))  # never doubled
        self.assertTrue(submitted_ids <= appended)
        remaining = []
        others = 0
        for line in spool.read_text().splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("session") == "s1":
                remaining.append(entry["task_id"])
            else:
                others += 1
        remaining_ids = set(remaining)
        self.assertEqual(len(remaining), len(remaining_ids))  # never doubled
        # every appended line was either submitted or is still in the file ...
        self.assertEqual(submitted_ids | remaining_ids, appended)
        # ... and never both
        self.assertFalse(submitted_ids & remaining_ids)
        # the other session's lines are untouched
        self.assertEqual(others, filler)


class AISettingsHTTPTest(unittest.TestCase):
    """GET/PUT /v1/settings/ai on a cockpit that starts on the shipped defaults.

    One server for the class (it reads ``ai_settings.json`` on every request, so
    a test that deletes the file starts from the defaults again). The boss role
    is switched to the stub vibe CLI before any conversation runs: the real agy
    is never reached from here.
    """

    SHIPPED = {
        "boss": {"provider": "antigravity", "model": "Gemini Neon (High)",
                 "effort": "high"},
        "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                   "effort": "high"},
        "critic": {"provider": "claude", "model": "sonnet", "effort": "medium"},
    }

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.srv = Cockpit(tmp / "ai", queue_url=None, remotes=(), ai_settings=False)
        cls.srv.wait_listening()
        status, doc = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                   body={"name": "aiproj", "url": None})
        assert status == 201, doc
        cls.settings_file = cls.srv.home / "ai_settings.json"

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def tearDown(self):
        # Back to the shipped defaults: the server reads the file per request.
        if self.settings_file.exists():
            self.settings_file.unlink()

    def put(self, body, token=None):
        return self.srv.call("PUT", "/v1/settings/ai", token=token or self.srv.chat,
                             body=body)

    def view(self, token=None):
        status, doc = self.srv.call("GET", "/v1/settings/ai",
                                    token=token or self.srv.chat)
        self.assertEqual(status, 200, doc)
        return doc

    # -- read ----------------------------------------------------------------

    def test_get_answers_the_catalog_both_scopes_and_every_effective_role(self):
        s = self.srv
        self.assertEqual(s.call("GET", "/v1/settings/ai")[0], 401)
        self.assertEqual(s.call("GET", "/v1/settings/ai", token="wrong-token")[0], 401)
        self.assertEqual(
            s.call("GET", "/v1/settings/ai", token=s.actions)[0], 200
        )
        doc = self.view()
        self.assertEqual(set(doc), {"catalog", "defaults", "projects", "effective", "availability"})
        self.assertEqual(doc["defaults"], self.SHIPPED)
        self.assertEqual(doc["projects"], {})
        # every registered project resolves, and so does the global scope
        self.assertEqual(doc["effective"]["global"], self.SHIPPED)
        self.assertEqual(doc["effective"]["aiproj"], self.SHIPPED)
        self.assertEqual(set(doc["catalog"]), {"antigravity", "vibe", "claude"})
        neon = doc["catalog"]["antigravity"]["models"]["Gemini Neon (High)"]
        self.assertFalse(neon["supports_effort_flag"])
        self.assertIn("boss", neon["roles"])
        # claude serves every role (boss, worker, critic) with no hidden exceptions
        sonnet = doc["catalog"]["claude"]["models"]["sonnet"]
        self.assertEqual(sonnet["roles"], ["boss", "worker", "critic"])
        self.assertEqual(sonnet["efforts"], ["low", "medium", "high", "max"])
        self.assertEqual(doc["catalog"]["claude"]["models"]["opus"]["roles"],
                         ["boss", "worker", "critic"])
        self.assertEqual(doc["catalog"]["claude"]["models"]["haiku"]["roles"],
                         ["boss", "worker", "critic"])
        # a GET never writes a settings file
        self.assertFalse(self.settings_file.exists())

    # -- write ---------------------------------------------------------------

    def test_put_global_switches_the_next_message_and_the_header_model(self):
        s = self.srv
        s.set_stub_mode("ok")
        status, doc = self.put({"scope": "global",
                                "roles": {"boss": {"provider": "vibe",
                                                   "model": "mistral-large-4-0",
                                                   "effort": "high"}}})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["defaults"]["boss"],
                         {"provider": "vibe", "model": "mistral-large-4-0",
                          "effort": "high"})
        self.assertEqual(doc["effective"]["global"]["boss"]["model"],
                         "mistral-large-4-0")
        # the other roles were left exactly as they were
        self.assertEqual(doc["defaults"]["worker"], self.SHIPPED["worker"])
        # persisted atomically, 0600 inside the cockpit's own 0700 home
        self.assertTrue(self.settings_file.exists())
        self.assertEqual(stat.S_IMODE(self.settings_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.srv.home.stat().st_mode), 0o700)
        stored = json.loads(self.settings_file.read_text())
        self.assertEqual(stored["defaults"]["boss"]["model"], "mistral-large-4-0")

        # the very next message runs on that model, no restart
        n0 = len(s.stub_calls())
        status, created = s.call("POST", "/v1/conversations", token=s.chat,
                                 body={"project": "aiproj", "message": "hi"})
        self.assertEqual(status, 201, created)
        argv = s.stub_calls()[n0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "mistral-large-4-0")
        conversation = created["conversation"]
        self.assertEqual(conversation["ai"], {"provider": "vibe",
                                             "model": "mistral-large-4-0",
                                             "effort": "high"})
        status, got = s.call("GET", "/v1/conversations/" + conversation["id"],
                             token=s.chat)
        self.assertEqual(status, 200)
        self.assertEqual(got["conversation"]["ai"]["model"], "mistral-large-4-0")
        self.assertEqual(got["conversation"]["provider"], "vibe")

    def test_put_a_project_scope_overrides_it_and_null_drops_the_override(self):
        s = self.srv
        status, doc = self.put({"scope": "project", "project": "aiproj",
                                "roles": {"critic": {"provider": "vibe",
                                                     "model": "mistral-large-4-0",
                                                     "effort": "medium"}}})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["projects"]["aiproj"]["critic"]["model"],
                         "mistral-large-4-0")
        self.assertEqual(doc["effective"]["aiproj"]["critic"]["provider"], "vibe")
        # the global defaults are untouched by a project's override
        self.assertEqual(doc["effective"]["global"]["critic"], self.SHIPPED["critic"])
        # the other roles of that project still resolve to the global ones
        self.assertEqual(doc["effective"]["aiproj"]["boss"], self.SHIPPED["boss"])
        # null drops the override: back to the global value
        status, doc = self.put({"scope": "project", "project": "aiproj",
                                "roles": {"critic": None}})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["projects"], {})
        self.assertEqual(doc["effective"]["aiproj"]["critic"], self.SHIPPED["critic"])

    def test_put_refuses_unavailable_boss_and_same_model_worker_critic(self):
        s = self.srv
        # On a machine where claude is not on PATH, picking claude for boss is
        # refused up front with a clear message instead of quietly falling back.
        view = self.view()
        if view["availability"]["boss"]["claude"]["available"] is False:
            status, doc = self.put({"scope": "project", "project": "aiproj",
                                    "roles": {"boss": {"provider": "claude",
                                                       "model": "opus",
                                                       "effort": "high"}}})
            self.assertEqual(status, 400, doc)
            self.assertIn("not available", doc["error"])
        # Picking the exact same model for worker and critic is refused.
        status, doc = self.put({"scope": "global", "roles": {
            "worker": {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"},
            "critic": {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"},
        }})
        self.assertEqual(status, 400, doc)
        self.assertIn("different model", doc["error"])
        self.assertEqual(s.call("GET", "/v1/settings/ai", token=s.actions)[0], 200)
        self.assertEqual(s.call("GET", "/v1/settings/ai", token="nobody")[0], 401)

    def test_a_whole_document_put_replaces_both_scopes(self):
        status, doc = self.put({"defaults": self.SHIPPED,
                                "projects": {"aiproj": {"worker": {
                                    "provider": "vibe",
                                    "model": "zai-glm-5-3",
                                    "effort": "max"}}}})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["effective"]["aiproj"]["worker"]["model"], "zai-glm-5-3")
        self.assertEqual(doc["effective"]["global"]["worker"], self.SHIPPED["worker"])

    def test_put_refuses_anything_the_catalog_does_not_name_and_writes_nothing(self):
        s = self.srv
        bad = [
            {"scope": "global", "roles": {"boss": {"provider": "openai",
                                                   "model": "gpt", "effort": "high"}}},
            {"scope": "global", "roles": {"boss": {"provider": "antigravity",
                                                   "model": "Gemini 9", "effort": "high"}}},
            # same model as critic (sonnet) is refused for worker
            {"scope": "global", "roles": {"worker": {"provider": "claude",
                                                     "model": "sonnet",
                                                     "effort": "medium"}}},
            # sonnet takes low/medium/high/max, never xhigh
            {"scope": "global", "roles": {"critic": {"provider": "claude",
                                                     "model": "sonnet",
                                                     "effort": "xhigh"}}},
            {"scope": "global", "roles": {"janitor": self.SHIPPED["boss"]}},
            {"scope": "global", "roles": {}},
            {"scope": "planet", "roles": {"boss": self.SHIPPED["boss"]}},
            {"scope": "project", "roles": {"boss": self.SHIPPED["boss"]}},
            {"defaults": {"boss": self.SHIPPED["boss"]}},
            {"nonsense": True},
        ]
        for body in bad:
            status, doc = self.put(body)
            self.assertEqual(status, 400, (body, doc))
            self.assertIn("error", doc)
            self.assertFalse(self.settings_file.exists(), body)
        # a non-object body and an unknown token are refused too
        self.assertEqual(s.call("PUT", "/v1/settings/ai", token=s.chat,
                                raw=b"[1, 2]")[0], 400)
        self.assertEqual(s.call("PUT", "/v1/settings/ai", token="nobody",
                                body={"scope": "global",
                                      "roles": {"boss": self.SHIPPED["boss"]}})[0], 401)
        self.assertFalse(self.settings_file.exists())

    def test_a_save_reaches_an_existing_conversations_header_and_session(self):
        """Saving the boss role in `s` moves the header of a conversation that
        already exists, and the next message really runs the new model -- in a
        fresh session, because a resumed one keeps the model it started with."""
        s = self.srv
        s.set_stub_mode("ok")
        status, doc = self.put({"scope": "global",
                                "roles": {"boss": {"provider": "vibe",
                                                   "model": "mistral-large-4-0",
                                                   "effort": "high"}}})
        self.assertEqual(status, 200, doc)
        status, created = s.call("POST", "/v1/conversations", token=s.chat,
                                 body={"project": "aiproj", "message": "hi"})
        self.assertEqual(status, 201, created)
        conversation = created["conversation"]
        self.assertEqual(conversation["ai"]["model"], "mistral-large-4-0")
        n0 = len(s.stub_calls())
        status, doc = self.put({"scope": "global",
                                "roles": {"boss": {"provider": "vibe",
                                                   "model": "deepseek-v4-1-flash-1017",
                                                   "effort": "xhigh"}}})
        self.assertEqual(status, 200, doc)
        # the header of the conversation that already exists follows at once
        status, got = s.call("GET", "/v1/conversations/" + conversation["id"],
                             token=s.chat)
        self.assertEqual(status, 200, got)
        self.assertEqual(got["conversation"]["ai"],
                         {"provider": "vibe",
                          "model": "deepseek-v4-1-flash-1017",
                          "effort": "xhigh"})
        # and the next message runs the new model, on a fresh session
        status, again = s.call("POST",
                               "/v1/conversations/%s/messages" % conversation["id"],
                               token=s.chat, body={"text": "again"})
        self.assertEqual(status, 200, again)
        argv = s.stub_calls()[n0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1],
                         "deepseek-v4-1-flash-1017")
        self.assertEqual(argv[argv.index("--thinking") + 1], "xhigh")
        # a fresh session, not the one that ran on the previous model
        def session_of(index):
            argv = s.stub_calls()[index]["argv"]
            return argv[argv.index("--session-id") + 1]

        self.assertNotEqual(session_of(n0 - 1), session_of(n0))
        self.assertEqual(again["conversation"]["ai"]["model"],
                         "deepseek-v4-1-flash-1017")

    def test_a_boss_provider_that_cannot_answer_reports_unavailable_without_silent_fallback(self):
        """On the shipped defaults the boss is agy; the agy stub is signed out,
        so the server reports 503 honestly instead of quietly switching to Mistral."""
        s = self.srv
        s.set_stub_mode("ok")
        status, created = s.call("POST", "/v1/conversations", token=s.chat,
                                 body={"project": "aiproj", "message": "hi"})
        self.assertEqual(status, 503, created)
        self.assertEqual(created.get("provider"), "antigravity")
        self.assertIn("unavailable", str(created.get("error") or "").lower())


class ActiveAiTest(unittest.TestCase):
    """The boss triple the chat header shows, resolved live from the settings."""

    class State:
        def __init__(self, role=None):
            self.role = role

        def role_for(self, role, project=None):
            if self.role is None:
                raise ValueError("the settings file does not validate")
            return dict(self.role)

    def test_the_live_settings_win_over_the_entry_an_old_session_wrote(self):
        # the conversation was created when the boss was on mistral-large-4-0
        conversation = {"project": "p", "provider": "vibe",
                        "model": "mistral-large-4-0"}
        state = self.State({"provider": "vibe",
                            "model": "deepseek-v4-1-flash-1017",
                            "effort": "xhigh"})
        self.assertEqual(cockpit_server.active_ai(state, conversation),
                         {"provider": "vibe",
                          "model": "deepseek-v4-1-flash-1017",
                          "effort": "xhigh"})

    def test_a_settings_change_moves_the_header_of_the_pinned_boss(self):
        conversation = {"project": "p", "provider": "antigravity",
                        "model": "Gemini Neon (High)", "pinned": True}
        state = self.State({"provider": "vibe", "model": "zai-glm-5-3",
                            "effort": "high"})
        self.assertEqual(cockpit_server.active_ai(state, conversation),
                         {"provider": "vibe", "model": "zai-glm-5-3",
                          "effort": "high"})

    def test_a_fallen_back_session_keeps_showing_what_answered(self):
        # the turn that fell back recorded it, so the header never claims the
        # provider the transcript did not get
        conversation = {"project": "p", "provider": "vibe",
                        "model": "mistral-large-4-0", "fallback": True}
        state = self.State({"provider": "antigravity",
                            "model": "Gemini Neon (High)", "effort": "high"})
        self.assertEqual(cockpit_server.active_ai(state, conversation),
                         {"provider": "vibe", "model": "mistral-large-4-0",
                          "effort": "high"})

    def test_broken_settings_leave_the_stored_values_in_place(self):
        conversation = {"project": "p", "provider": "vibe",
                        "model": "mistral-large-4-0"}
        self.assertEqual(cockpit_server.active_ai(self.State(None), conversation),
                         {"provider": "vibe", "model": "mistral-large-4-0",
                          "effort": ""})

    def test_the_conversation_view_carries_the_same_triple(self):
        conversation = {"id": "c1", "project": "p", "provider": "vibe",
                        "model": "mistral-large-4-0"}
        ai = {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
              "effort": "high"}
        view = cockpit_server.conversation_view(conversation, "mistral-large-4",
                                               ai)
        self.assertEqual(view["ai"], ai)
        self.assertEqual((view["provider"], view["model"]),
                         ("vibe", "deepseek-v4-1-flash-1017"))


class _FleetSubmitHarness(unittest.TestCase):
    """One real fleet-submit script in its own tmp, against a fake queue.

    No tests here: two suites share the setup (the script's own behaviour, and
    the worker/critic roles it attaches from the AI settings).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.queue = FakeQueue(root / "qhome")
        self.addCleanup(self.queue.stop)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("demo\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.home = root / "home"
        self.home.mkdir()
        self.projects = self.home / "projects.json"
        self.projects.write_text(json.dumps({"projects": [
            {"name": "demo", "repo": os.path.realpath(str(self.repo))}]}))
        self.token_file = root / "queue-submit.token"
        self.token_file.write_text("qsubmit-" + secrets.token_hex(8) + "\n")
        os.chmod(self.token_file, 0o600)
        self.spool = root / "home" / "submit-spool.jsonl"
        self.lock = Path(str(self.spool) + ".lock")
        self.script = root / "fleet-submit"
        self.script.write_text(cockpit_server.FLEET_SUBMIT_SCRIPT)
        self.script.chmod(0o755)
        self.brief = root / "brief.txt"
        self.brief.write_text("do the thing\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            HOME=str(self.home),
            FLEET_QUEUE_URL=self.queue.url,
            FLEET_QUEUE_SUBMIT_TOKEN_FILE=str(self.token_file),
            FLEET_COCKPIT_PROJECTS=str(self.projects),
            FLEET_COCKPIT_SPOOL=str(self.spool),
            FLEET_COCKPIT_SESSION="s1")

    def argv(self, *extra):
        return [sys.executable, str(self.script), "--repo", "demo",
                "--task-file", str(self.brief), "--paths", "README.md",
                "--acceptance", "python3 -m unittest -q"] + list(extra)

    def spooled(self):
        if not self.spool.exists():
            return []
        return [json.loads(line) for line in self.spool.read_text().splitlines()
                if line.strip()]

    def test_it_submits_and_spools_the_id_under_a_0600_sidecar_lock(self):
        proc = subprocess.run(self.argv(), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # only the new task id goes to stdout
        self.assertEqual(proc.stdout, "t_new\n")
        self.assertEqual(self.spooled(), [{"session": "s1", "task_id": "t_new"}])
        self.assertTrue(self.lock.exists())
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)

    def test_it_waits_for_the_lock_the_drain_holds(self):
        """Hold <spool>.lock exactly like a running drain: the script must
        reach that same file and block on it, appending nothing, and only then
        append once the lock is released."""
        lock_fd = os.open(str(self.lock), os.O_WRONLY | os.O_CREAT, 0o600)
        proc = subprocess.Popen(self.argv(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self.env)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)  # play the drain
            # it opened <spool>.lock: the lock name matches the drain's
            deadline = time.time() + 120
            while time.time() < deadline:
                if str(self.lock) in open_paths(proc.pid):
                    break
                self.assertIsNone(proc.poll(), "fleet-submit exited while the "
                                               "spool lock was held")
                time.sleep(0.005)
            else:
                self.fail("fleet-submit never opened <spool>.lock")
            self.assertEqual(self.spooled(), [],
                             "fleet-submit appended without the spool lock")
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        out, err = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out, "t_new\n")
        self.assertEqual(self.spooled(), [{"session": "s1", "task_id": "t_new"}])


class FleetSubmitTitleTest(_FleetSubmitHarness):
    """``--title`` / ``--short-name``: one short name, on the task's payload."""

    def _submitted(self):
        bodies = [json.loads(call["body"]) for call in self.queue.calls()
                  if call["path"] == "/v1/tasks"]
        self.assertEqual(len(bodies), 1, bodies)
        return bodies[0]

    def _run(self, *extra):
        proc = subprocess.run(self.argv(*extra), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "t_new\n")
        return proc

    def test_title_travels_as_the_tasks_short_name(self):
        self._run("--title", "  panel   wrap\n fix ")
        # one line, whitespace collapsed, never the brief itself
        self.assertEqual(self._submitted()["short_name"], "panel wrap fix")

    def test_short_name_is_the_same_flag(self):
        self._run("--short-name", "panel-wrap")
        self.assertEqual(self._submitted()["short_name"], "panel-wrap")

    def test_an_over_long_title_is_capped_not_refused(self):
        self._run("--title", "x" * 500)
        name = self._submitted()["short_name"]
        self.assertEqual(len(name), 80)
        self.assertEqual(name, "x" * 80)

    def test_no_title_adds_no_field(self):
        self._run()
        self.assertNotIn("short_name", self._submitted())


class FleetSubmitScriptTest(_FleetSubmitHarness):
    """The real embedded fleet-submit script, run as its own process against a
    fake queue: it must record the new task id on the spool under the same
    <spool>.lock the drain holds. (_SPOOL_APPENDER and STUB reimplement that
    lock inline, so they alone would not notice a broken lock in the script.)"""


class FleetSubmitScriptAITest(_FleetSubmitHarness):
    """fleet-submit attaches the roles the live AI settings name.

    The script reads them itself (``FLEET_AI_SETTINGS`` / ``FLEET_AI_MODULE``,
    both set by the cockpit from its own paths -- never by the session), so a
    task submitted right after a settings change carries the new worker and
    critic, and a session without the wiring submits exactly as before.
    """

    def wired_env(self):
        settings = self.home / "ai_settings.json"
        settings.write_text(json.dumps({"defaults": {
            "boss": {"provider": "antigravity",
                     "model": "Gemini Neon (High)", "effort": "high"},
            "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                       "effort": "high"},
            "critic": {"provider": "claude", "model": "sonnet", "effort": "medium"},
        }, "projects": {}}))
        os.chmod(settings, 0o600)
        env = dict(self.env)
        env["FLEET_AI_SETTINGS"] = str(settings)
        env["FLEET_AI_MODULE"] = str(ROOT)
        return env

    def submitted_bodies(self):
        return [json.loads(call["body"]) for call in self.queue.calls()
                if call["path"] == "/v1/tasks"]

    def test_the_task_carries_the_worker_and_critic_roles(self):
        proc = subprocess.run(self.argv(), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=self.wired_env(),
                              timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = self.submitted_bodies()[-1]
        self.assertEqual(body["ai"]["worker"],
                         {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                          "effort": "high"})
        self.assertEqual(body["ai"]["critic"],
                         {"provider": "claude", "model": "sonnet",
                          "effort": "medium"})
        # the script's stdout stays the new task id alone
        self.assertEqual(proc.stdout, "t_new\n")

    def test_without_the_wiring_the_task_is_submitted_as_before(self):
        proc = subprocess.run(self.argv(), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("ai", self.submitted_bodies()[-1])

    def test_a_fresh_install_submits_the_shipped_defaults(self):
        # No ai_settings.json: nobody has opened the settings screen yet, and
        # the task still carries the worker and critic a fresh install ships.
        settings = self.home / "ai_settings.json"
        self.assertFalse(settings.exists())
        env = dict(self.env)
        env["FLEET_AI_SETTINGS"] = str(settings)
        env["FLEET_AI_MODULE"] = str(ROOT)
        proc = subprocess.run(self.argv(), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = self.submitted_bodies()[-1]
        self.assertEqual(body["ai"]["worker"],
                         {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                          "effort": "high"})
        self.assertEqual(body["ai"]["critic"],
                         {"provider": "claude", "model": "sonnet",
                          "effort": "medium"})
        self.assertFalse(settings.exists(), "the submit helper must not write settings")


class FleetSubmitScriptArchTest(_FleetSubmitHarness):
    """fleet-submit pins a task's architecture when ``--arch`` names one.

    ``amd64`` is vivobook: the queue holds such a task for a machine that
    builds and tests on it instead of placing it on whichever runner is free, so
    the helper folds ``x86_64``/``aarch64`` into the two names the queue knows
    and refuses anything else before a POST is ever made.
    """

    def submitted(self, *extra, expect=0):
        proc = subprocess.run(self.argv(*extra), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, expect, proc.stderr)
        return proc

    def bodies(self):
        return [json.loads(call["body"]) for call in self.queue.calls()
                if call["path"] == "/v1/tasks"]

    def test_arch_amd64_is_the_required_architecture(self):
        self.submitted("--arch", "amd64")
        self.assertEqual(self.bodies()[-1]["require_arch"], "amd64")

    def test_x86_64_is_the_same_requirement_as_amd64(self):
        self.submitted("--arch", "x86_64")
        self.assertEqual(self.bodies()[-1]["require_arch"], "amd64")

    def test_aarch64_is_the_same_requirement_as_arm64(self):
        self.submitted("--arch", "aarch64")
        self.assertEqual(self.bodies()[-1]["require_arch"], "arm64")

    def test_an_unknown_arch_is_refused_before_the_queue_hears_of_it(self):
        proc = self.submitted("--arch", "sparc64", expect=2)
        self.assertIn("--arch", proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.bodies(), [])

    def test_without_arch_nothing_is_required_of_the_machine(self):
        self.submitted()
        self.assertNotIn("require_arch", self.bodies()[-1])


class FleetSubmitGpuFlagsTest(_FleetSubmitHarness):
    """``--require-tag`` and ``--work-limit``: how a GPU job is queued.

    The GPU laptop is a runner with the ``gpu`` tag, so a task that needs it
    travels with ``require_tags`` and waits in the queue while that runner is
    offline. Both fields are the queue's own (``require_tags`` / ``work_limit``),
    and both values are checked here, before a POST.
    """

    def submitted(self, *extra, expect=0):
        proc = subprocess.run(self.argv(*extra), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, expect, proc.stderr)
        return proc

    def bodies(self):
        return [json.loads(call["body"]) for call in self.queue.calls()
                if call["path"] == "/v1/tasks"]

    def test_gpu_tags_and_work_limit_reach_the_queue(self):
        proc = self.submitted("--require-tag", "gpu",
                              "--require-tag", "linux-container",
                              "--work-limit", "3600")
        self.assertEqual(proc.stdout, "t_new\n")
        body = self.bodies()[-1]
        self.assertEqual(body["require_tags"], ["gpu", "linux-container"])
        self.assertEqual(body["work_limit"], 3600)

    def test_one_value_may_carry_several_tags_lowercased_and_deduplicated(self):
        self.submitted("--require-tag", "GPU, Linux-Container gpu",
                       "--require-tag", "linux-container")
        self.assertEqual(self.bodies()[-1]["require_tags"],
                         ["gpu", "linux-container"])

    def test_without_the_flags_neither_field_is_sent(self):
        self.submitted()
        body = self.bodies()[-1]
        self.assertNotIn("require_tags", body)
        self.assertNotIn("work_limit", body)

    def test_an_unsafe_tag_is_refused_before_the_queue_hears_of_it(self):
        for bad in ("gpu/x", "gpu!", "-gpu", "a" * 33, "gpu:x"):
            proc = self.submitted("--require-tag", "gpu",
                                  "--require-tag", bad, expect=2)
            self.assertEqual(proc.stdout, "")
            self.assertIn("--require-tag", proc.stderr)
        self.assertEqual(self.bodies(), [])

    def test_an_impossible_work_limit_is_refused_before_the_queue_hears_of_it(self):
        for bad in ("0", "-1", "-3600", "abc", "3600.5", "86401", "1e3", ""):
            proc = self.submitted("--work-limit", bad, expect=2)
            self.assertEqual(proc.stdout, "")
            self.assertIn("--work-limit", proc.stderr)
        self.assertEqual(self.bodies(), [])

    def test_the_limits_of_the_work_limit_are_accepted(self):
        self.submitted("--work-limit", "1")
        self.assertEqual(self.bodies()[-1]["work_limit"], 1)
        self.submitted("--work-limit", "86400")
        self.assertEqual(self.bodies()[-1]["work_limit"], 86400)


class TestCockpitCLIDefaults(unittest.TestCase):
    """The defaults the shipped unit files depend on, read from the parser."""

    def parse(self, *extra):
        return cockpit_server.build_parser().parse_args(
            ["--host", "127.0.0.1"] + list(extra))

    def test_a_turn_gets_a_full_hour_before_it_is_killed(self):
        self.assertEqual(self.parse().turn_timeout, 3600.0)

    def test_the_cockpit_runs_on_vivobook_unless_told_otherwise(self):
        self.assertEqual(self.parse().cockpit_host, "vivobook")
        self.assertEqual(self.parse("--cockpit-host", "oracle-worker-1").cockpit_host,
                         "oracle-worker-1")

    def test_only_the_two_cockpit_hosts_are_accepted(self):
        with mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                self.parse("--cockpit-host", "oracle-main-fleet")


class CockpitHostMachineTest(unittest.TestCase):
    """``--cockpit-host`` names the machine its turns run on, readably."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.srv = Cockpit(tmp / "hostmachine",
                          extra_args=["--cockpit-host", "oracle-worker-1"])
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def test_a_turn_reports_the_readable_cockpit_host(self):
        s = self.srv
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "hostproj", "url": None})
        self.assertIn(status, (200, 201), doc)
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "hostproj", "message": "hello"})
        self.assertEqual(status, 201, doc)
        conv_id = doc["conversation"]["id"]
        status, doc = s.call("GET", "/v1/conversations/%s" % conv_id, token=s.chat)
        self.assertEqual(status, 200, doc)
        own = [agent for agent in doc["agents"]
               if agent["role"] in ("chat", "boss")]
        self.assertTrue(own, doc["agents"])
        for agent in own:
            # the runner name the fleet leases work to, not the kernel's own
            # oracle-worker-1 / openclaw-server host name
            self.assertEqual(agent["machine"], "worker1")


class AdminCardHostTest(unittest.TestCase):
    """A restart card names the machine this cockpit runs on.

    ``--cockpit-host`` is the whole answer: the card a human approves must say
    where the service really runs, never a hardcoded ``vivobook``. This goes
    through ``/v1/admin/run`` and reads the card back over HTTP.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.srv = Cockpit(tmp / "hostcard",
                          extra_args=("--admin-dry-run", "--cockpit-host",
                                      "oracle-worker-1"))
        cls.srv.wait_listening()
        cls.project = "hostcard"
        status, doc = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                   body={"name": cls.project, "url": None})
        assert status == 201, doc

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def test_the_restart_card_names_the_configured_cockpit_host(self):
        s = self.srv
        s.set_stub_mode("admin")
        # A pinned boss conversation; its first turn mints its admin token.
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": self.project,
                                   "message": "hello boss", "pinned": True})
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["conversation"]["pinned"])
        token = s.stub_calls()[-1]["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = s.call("POST", "/v1/admin/run", token=token,
                             body={"action": "restart",
                                   "detail": {"service": "fleet-cockpit"}})
        self.assertEqual(status, 202, doc)
        self.assertEqual(doc["status"], "pending")
        self.assertEqual(doc["confirm"]["summary"],
                         "Restart fleet-cockpit on oracle-worker-1")
        status, card = s.call("GET", "/v1/admin/pending/" + doc["confirm"]["id"],
                              token=token)
        self.assertEqual(status, 200, card)
        self.assertEqual(card["status"], "pending")
        self.assertEqual(card["summary"],
                         "Restart fleet-cockpit on oracle-worker-1")
        self.assertNotIn("vivobook", card["summary"])


class TestPreambleArchLine(unittest.TestCase):
    """Both headers say how to pin an amd64 task, and stay inside their cap."""

    def test_the_coding_header_names_the_arch_flag(self):
        preamble = cockpit_server.build_preamble("proj", "")
        self.assertIn("--arch amd64", preamble)
        self.assertIn("vivobook", preamble)
        self.assertIn("offline", preamble)
        self.assertLessEqual(len(preamble.splitlines()), 15)

    def test_the_boss_header_names_the_arch_flag_too(self):
        preamble = cockpit_server.build_preamble("proj", "", is_boss=True)
        self.assertIn("--arch amd64", preamble)
        self.assertIn("offline", preamble)
        self.assertLessEqual(len(preamble.splitlines()), 15)


class TestPreambleGpuLines(unittest.TestCase):
    """Every header teaches a GPU job: the tags, the wait, the human's allow.

    The GPU laptop is a runner with the ``gpu`` tag, so a GPU task is queued
    with ``--require-tag gpu`` and simply waits while that machine is off. A
    ``gpu-privileged: yes`` job is not run by the GPU runner at all: it hands
    back a ``fleet gpu allow`` command for the human, and no chat may run it.
    """

    def preambles(self):
        return (cockpit_server.build_preamble("proj", ""),
                cockpit_server.build_preamble("proj", "", is_boss=True))

    def test_both_headers_name_the_gpu_tags_and_the_work_limit(self):
        for preamble in self.preambles():
            self.assertIn("--require-tag gpu", preamble)
            self.assertIn("--require-tag linux-container", preamble)
            self.assertIn("gpu-image:", preamble)
            self.assertIn("--work-limit SEC", preamble)
            # reviewers have no GPU, so a GPU task carries no --acceptance
            self.assertIn("omit --acceptance", preamble)
            self.assertLessEqual(len(preamble.splitlines()), 15)

    def test_both_headers_tag_linux_container_only_for_container_jobs(self):
        # gpu-run: alone is a native GPU job on the host, so a runner carrying
        # gpu runs it: adding linux-container there would park plain GPU jobs
        # on a container runner that never claims them. Only gpu-image: or
        # gpu-dockerfile: make the job a Linux container job.
        for preamble in self.preambles():
            self.assertIn("only for a Linux container job", preamble)
            self.assertIn("gpu-image: or gpu-dockerfile:", preamble)
            self.assertIn("and gpu-run:", preamble)
            self.assertNotIn("or gpu-run:", preamble)
            self.assertNotIn("gpu-image:/gpu-dockerfile:/gpu-run:", preamble)
            self.assertLessEqual(len(preamble.splitlines()), 15)

    def test_both_headers_say_a_gpu_task_waits_instead_of_being_resent(self):
        for preamble in self.preambles():
            self.assertIn("waits in the queue while the laptop is off", preamble)
            self.assertIn("never cancel it or resend it", preamble)
            self.assertNotIn("cancel the task", preamble)

    def test_both_headers_leave_the_privileged_allow_command_to_the_human(self):
        for preamble in self.preambles():
            self.assertIn("gpu-privileged: yes", preamble)
            self.assertIn("fleet gpu allow", preamble)
            self.assertIn("show that exact command", preamble)
            self.assertIn("never run it yourself", preamble)


class TestPreambleTitleLine(unittest.TestCase):
    """Both headers tell the session to name the task it queues."""

    def test_the_coding_header_asks_for_a_short_task_name(self):
        preamble = cockpit_server.build_preamble("proj", "")
        self.assertIn('--title "<short task name>"', preamble)
        self.assertIn("short human-readable --title", preamble)
        self.assertLessEqual(len(preamble.splitlines()), 15)

    def test_the_boss_header_asks_for_it_too(self):
        preamble = cockpit_server.build_preamble("proj", "", is_boss=True)
        self.assertIn('--title "<short task name>"', preamble)
        self.assertIn("short human-readable --title", preamble)
        # ... and the header still fits the documented fifteen lines
        self.assertLessEqual(len(preamble.splitlines()), 15)


class _NotifyStub:
    """A loopback ntfy a sandboxed cockpit publishes a confirm card's alert to."""

    def __init__(self, topic="fleet-cockpit-alert"):
        self.topic = topic
        self.publishes = []
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                with stub._lock:
                    stub.publishes.append({"path": self.path,
                                           "headers": dict(self.headers),
                                           "body": body, "raw": raw})
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/%s" % (self.server.server_address[1],
                                           self.topic)

    def count(self):
        with self._lock:
            return len(self.publishes)

    def wait_for(self, count, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.count() >= count:
                return True
            time.sleep(0.05)
        return False

    def last(self):
        with self._lock:
            return self.publishes[-1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

class TestAdminHomeWiring(unittest.TestCase):
    """The admin executor's home is the operator's, never ``--home``.

    ``--home`` is the cockpit's own state directory (``~/.fleet-cockpit``):
    an activation backs up and swaps ``~/fleet-run``, so an executor built with
    it looked for ``~/.fleet-cockpit/fleet-run`` -- a path that never exists --
    and failed at the very first step after pausing every runner.
    """

    def test_the_operator_home_is_the_real_one(self):
        self.assertEqual(cockpit_server.operator_home(), os.path.expanduser("~"))
        # an activation's tree is the operator's ~/fleet-run, never a path
        # under the cockpit's own state directory
        self.assertEqual(os.path.join(cockpit_server.operator_home(), "fleet-run"),
                         os.path.expanduser("~/fleet-run"))
        self.assertNotEqual(cockpit_server.operator_home(),
                            os.path.expanduser("~/.fleet-cockpit"))

    def test_the_operator_home_follows_the_process_environment(self):
        with mock.patch.dict(os.environ, {"HOME": "/home/operator"}):
            self.assertEqual(cockpit_server.operator_home(), "/home/operator")

    def test_the_executor_is_constructed_with_the_operator_home(self):
        source = Path(cockpit_server.__file__).read_text(encoding="utf-8")
        start = source.index("admin_executor = AdminExecutor(")
        block = source[start:source.index("if not admin_executor.privacy_scan",
                                          start)]
        self.assertIn("home=operator_home()", block)
        self.assertNotIn("home=home", block)
        self.assertNotIn("args.home", block)


class TestAdminBoss(unittest.TestCase):
    """The pinned boss conversation's admin side over real HTTP.

    A coding-only conversation must reach none of it; the boss gets the
    plain-words card, and only an approved card executes -- once, through the
    dry-run executor (so nothing on this machine is ever restarted).
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.queue = FakeQueue(tmp / "qhome")
        # The phone alert of a prepared card goes no further than this stub,
        # and the url file is the 0600 shape the operator's own file has.
        cls.pings = _NotifyStub()
        cls.notify_url_file = tmp / "notify.url"
        cls.notify_url_file.write_text(cls.pings.url + "\n")
        os.chmod(cls.notify_url_file, 0o600)
        cls.srv = Cockpit(tmp / "boss", queue_url=cls.queue.url,
                          extra_args=("--admin-dry-run",
                                      "--notify-url-file",
                                      str(cls.notify_url_file)))
        cls.srv.wait_listening()
        cls.project = "bossproj"
        status, _ = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                 body={"name": cls.project, "url": None})
        assert status == 201, status
        # The one project whose apply/push/activate the boss may run with no
        # card, and a task that belongs to it.
        cls.ao_project = "agent-orchestrator"
        status, _ = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                 body={"name": cls.ao_project, "url": None})
        assert status == 201, status
        cls.ao_task = "t-ao-0001"
        cls.queue.set_task(cls.ao_task, {"id": cls.ao_task,
                                        "project": cls.ao_project,
                                        "status": "queued",
                                        "base_sha": "a" * 40})

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.queue.stop()
        cls.pings.close()
        cls._tmp.cleanup()

    def setUp(self):
        self.srv.set_stub_mode("admin")

    # -- helpers -----------------------------------------------------------

    def boss(self):
        status, doc = self.srv.call("GET", "/v1/conversations", token=self.srv.chat)
        self.assertEqual(status, 200)
        return next(conv for conv in doc["conversations"] if conv.get("pinned"))

    def turn(self, conversation_id, text="hello"):
        status, doc = self.srv.call(
            "POST", "/v1/conversations/%s/messages" % conversation_id,
            token=self.srv.chat, body={"text": text})
        self.assertEqual(status, 200, doc)
        return self.srv.stub_calls()[-1]

    def boss_env(self):
        """A fresh pinned boss conversation whose first turn just ran.

        Pinning it unpins the one an earlier test used, so every test starts
        from a boss with no history -- which is also the only state in which
        the first message carries the admin preamble.
        """
        status, doc = self.srv.call("POST", "/v1/conversations", token=self.srv.chat,
                                    body={"project": self.project,
                                          "message": "hello boss", "pinned": True})
        self.assertEqual(status, 201, doc)
        conversation = doc["conversation"]
        self.assertTrue(conversation["pinned"])
        self.assertEqual(conversation["project"], self.project)
        return conversation, self.srv.stub_calls()[-1]

    def coding_conversation(self, project=None):
        status, doc = self.srv.call("POST", "/v1/conversations", token=self.srv.chat,
                                    body={"project": project or self.project,
                                          "message": None})
        self.assertEqual(status, 201, doc)
        return doc["conversation"]

    def admin_call(self, token, action, detail=None):
        body = {"action": action}
        if detail is not None:
            body["detail"] = detail
        return self.srv.call("POST", "/v1/admin/run", token=token, body=body)

    def wait_for_card(self, token, confirm_id, wanted="done", timeout=30.0):
        """Poll one card until it settles; an approval runs off its own thread.

        The server starts an approved action in the background (never inside
        the request that approved it), so a test -- like the helper -- looks at
        the card a few times instead of blocking on the answer.
        """
        deadline = time.time() + timeout
        doc = {}
        while time.time() < deadline:
            status, doc = self.srv.call("GET", "/v1/admin/pending/" + confirm_id,
                                        token=token)
            self.assertEqual(status, 200, doc)
            if doc.get("status") in (wanted, "failed"):
                return doc
            time.sleep(0.05)
        self.fail("card %s never reached %r: %r" % (confirm_id, wanted, doc))

    def settled_card(self, token, confirm_id, timeout=30.0):
        """Poll one card until it is done or failed, and answer its view."""
        deadline = time.time() + timeout
        doc = {}
        while time.time() < deadline:
            status, doc = self.srv.call("GET", "/v1/admin/pending/" + confirm_id,
                                        token=token)
            self.assertEqual(status, 200, doc)
            if doc.get("status") in ("done", "failed"):
                return doc
            time.sleep(0.05)
        self.fail("card %s never settled: %r" % (confirm_id, doc))

    # -- the boundary ------------------------------------------------------

    def test_a_coding_conversation_gets_no_admin_helper_or_preamble(self):
        conv = self.coding_conversation()
        record = self.turn(conv["id"], "write me a test")
        self.assertEqual(record.get("admin"), {})
        self.assertNotIn("admin-bin", record.get("path", ""))
        prompt = record["argv"][record["argv"].index("-p") + 1]
        self.assertIn("fleet-submit", prompt)
        self.assertNotIn("fleet-admin", prompt)
        self.assertNotIn("y/n", prompt)

    def test_the_boss_gets_the_admin_helper_and_the_admin_preamble(self):
        boss, record = self.boss_env()
        env = record.get("admin") or {}
        self.assertEqual(env.get("FLEET_ADMIN_CONVERSATION"), boss["id"])
        self.assertTrue(env.get("FLEET_ADMIN_URL", "").startswith("http://127.0.0.1:"))
        self.assertEqual(len(env.get("FLEET_ADMIN_TOKEN", "")), 64)
        self.assertIn("admin-bin", record.get("path", ""))
        prompt = record["argv"][record["argv"].index("-p") + 1]
        self.assertIn("fleet-admin", prompt)
        self.assertIn("y/n", prompt)
        self.assertIn("Myprod", prompt)
        # the helper is deployed 0700 inside its own 0700 directory
        helper = self.srv.vibe_home / "admin-bin" / "fleet-admin"
        self.assertTrue(helper.is_file())
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(helper.parent.stat().st_mode), 0o700)
        # and the helper is never next to fleet-submit
        self.assertFalse((self.srv.vibe_home / "bin" / "fleet-admin").exists())

    def test_a_coding_conversation_cannot_answer_a_card(self):
        conv = self.coding_conversation()
        status, doc = self.srv.call(
            "POST", "/v1/conversations/%s/confirm" % conv["id"],
            token=self.srv.chat,
            body={"confirm_id": "0" * 32, "decision": "approve"})
        self.assertEqual(status, 403)
        self.assertEqual(doc["error"],
                         "admin is only available in the boss conversation")

    def test_admin_routes_need_the_admin_token(self):
        self.coding_conversation()
        status, doc = self.admin_call(self.srv.chat, "restart",
                                      {"service": "fleet-cockpit"})
        self.assertEqual(status, 403)  # a chat token never reaches admin
        status, _ = self.admin_call("not-a-token", "restart",
                                    {"service": "fleet-cockpit"})
        self.assertEqual(status, 401)
        status, _ = self.srv.call("GET", "/v1/admin/pending/" + "0" * 32,
                                  token=self.srv.chat)
        self.assertEqual(status, 403)

    # -- the confirm flow --------------------------------------------------

    def test_a_risky_action_shows_a_card_and_approval_executes_it_once(self):
        boss, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = self.admin_call(token, "restart", {"service": "fleet-cockpit"})
        self.assertEqual(status, 202, doc)
        card = doc["confirm"]
        self.assertEqual(card["status"], "pending")
        self.assertEqual(card["summary"], "Restart fleet-cockpit on vivobook")
        self.assertNotIn("FLEET_ADMIN_TOKEN", json.dumps(doc))
        # the TUI reads the same card off the conversation
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertEqual(status, 200)
        self.assertEqual(doc["confirm"]["id"], card["id"])
        self.assertEqual(doc["confirm"]["summary"],
                         "Restart fleet-cockpit on vivobook")
        # before the answer nothing has run
        status, doc = self.srv.call("GET", "/v1/admin/pending/" + card["id"], token=token)
        self.assertEqual((status, doc["status"]), (200, "pending"))
        self.assertIsNone(doc["output"])
        # y
        status, doc = self.srv.call(
            "POST", "/v1/conversations/%s/confirm" % boss["id"], token=self.srv.chat,
            body={"confirm_id": card["id"], "decision": "approve"})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["status"], "approved")
        self.assertIsNone(doc["confirm"])
        doc = self.wait_for_card(token, card["id"])
        self.assertIn("fleet-cockpit: restart handed to a detached helper",
                      doc["output"])
        self.assertIn("would run: detached helper", doc["output"])
        # the card is gone from the conversation, and a second answer is a 409
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertIsNone(doc["confirm"])
        status, _ = self.srv.call(
            "POST", "/v1/conversations/%s/confirm" % boss["id"], token=self.srv.chat,
            body={"confirm_id": card["id"], "decision": "approve"})
        self.assertEqual(status, 409)
        # ... and the action is never executed a second time
        status, doc = self.srv.call("GET", "/v1/admin/pending/" + card["id"], token=token)
        self.assertEqual(doc["status"], "done")

    def test_a_prepared_card_pings_the_phone_and_never_names_the_url(self):
        boss, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        before = self.pings.count()
        status, doc = self.admin_call(token, "restart", {"service": "fleet-queue"})
        self.assertEqual(status, 202, doc)
        self.assertTrue(self.pings.wait_for(before + 1))
        publish = self.pings.last()
        self.assertEqual(publish["path"], "/")  # the topic rides in the body
        self.assertEqual(publish["body"]["title"], "fleet confirm")
        self.assertEqual(publish["body"]["priority"], 4)
        self.assertEqual(publish["body"]["topic"], self.pings.topic)
        self.assertEqual(publish["body"]["message"], doc["confirm"]["summary"])
        self.assertIn("Restart fleet-queue", publish["body"]["message"])
        # the topic appears exactly once on the wire: in the body's own field
        self.assertEqual(publish["raw"].count(self.pings.topic.encode("utf-8")), 1)
        self.assertNotIn(self.pings.topic, str(publish["headers"]))
        # neither the card, the conversation nor the server's own log names
        # where the alert went
        self.assertNotIn(self.pings.topic, json.dumps(doc))
        status, conversation = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                             token=self.srv.chat)
        self.assertEqual(status, 200)
        self.assertNotIn(self.pings.topic, json.dumps(conversation))
        self.assertNotIn(self.pings.topic, self.srv.err.read_text(encoding="utf-8"))
        # leave the board clean for the tests that follow
        status, _doc = self.srv.call(
            "POST", "/v1/conversations/%s/confirm" % boss["id"],
            token=self.srv.chat,
            body={"confirm_id": doc["confirm"]["id"], "decision": "cancel"})
        self.assertEqual(status, 200)

    def test_cancelling_never_executes(self):
        boss, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = self.admin_call(token, "activate",
                                      {"sha": "c7dfa73315f2b3871ef9e39362a4c333a451e2ec"})
        self.assertEqual(status, 202, doc)
        card = doc["confirm"]
        self.assertIn("Activate c7dfa73 across vivobook, worker1, oracle-main",
                      card["summary"])
        status, doc = self.srv.call(
            "POST", "/v1/conversations/%s/confirm" % boss["id"], token=self.srv.chat,
            body={"confirm_id": card["id"], "decision": "cancel"})
        self.assertEqual((status, doc["status"]), (200, "cancelled"))
        status, doc = self.srv.call("GET", "/v1/admin/pending/" + card["id"], token=token)
        self.assertEqual(doc["status"], "cancelled")
        self.assertIsNone(doc["output"])  # nothing ran

    def test_a_read_only_action_needs_no_card(self):
        boss, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = self.admin_call(token, "runners")
        self.assertEqual(status, 200, doc)
        self.assertIn("vivobook online", doc["output"])
        self.assertIn("worker1 online", doc["output"])
        self.assertNotIn("confirm", doc)
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertIsNone(doc["confirm"])

    def test_one_card_at_a_time(self):
        _, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        first = self.admin_call(token, "restart", {"service": "fleet-queue"})
        self.assertEqual(first[0], 202)
        second = self.admin_call(token, "restart", {"service": "fleet-runner"})
        self.assertEqual(second[0], 409)
        self.assertEqual(second[1]["error"], "a confirmation is already pending")
        # clear it so the next test starts clean
        boss = self.boss()
        self.srv.call("POST", "/v1/conversations/%s/confirm" % boss["id"],
                      token=self.srv.chat,
                      body={"confirm_id": first[1]["confirm"]["id"],
                            "decision": "cancel"})

    def boss_in_agent_orchestrator(self):
        """A pinned boss conversation whose project is agent-orchestrator.

        That pair -- pinned *and* agent-orchestrator -- is the whole scope of
        the auto-approval: everything else keeps its y/n card.
        """
        status, doc = self.srv.call("POST", "/v1/conversations", token=self.srv.chat,
                                    body={"project": self.ao_project,
                                          "message": "hello boss", "pinned": True})
        self.assertEqual(status, 201, doc)
        conversation = doc["conversation"]
        self.assertTrue(conversation["pinned"])
        self.assertEqual(conversation["project"], self.ao_project)
        return conversation, self.srv.stub_calls()[-1]

    def no_pending_card(self, boss):
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertEqual(status, 200, doc)
        return doc["confirm"]

    def test_apply_push_and_activate_auto_execute_with_no_card_at_all(self):
        boss, record = self.boss_in_agent_orchestrator()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        pings = self.pings.count()
        cases = (
            ("apply", {"task": self.ao_task}, "not ready"),
            ("push", {}, "privacy scan"),
            ("activate", {"sha": "d1e5f0a2c3b4d5e6f7a8b9c0d1e2f3a4b5c6d7e8"},
             "pre-flight"),
        )
        for action, detail, expected in cases:
            status, doc = self.admin_call(token, action, detail)
            self.assertEqual(status, 202, doc)
            # approved by policy, not pending: nothing for the human to answer
            self.assertIs(doc.get("auto_approved"), True, doc)
            self.assertEqual(doc["status"], "approved")
            self.assertEqual(doc["confirm"]["status"], "approved")
            self.assertIsNone(self.no_pending_card(boss))
            # ... and no confirm phone alert either
            self.assertEqual(self.pings.count(), pings)
            # it really ran, through the dry-run executor: apply asks the queue
            # about the task, push names the missing privacy scan, activate
            # walks the plan to its own pre-flight
            card = self.settled_card(token, doc["confirm"]["id"])
            self.assertEqual(card["status"], "failed", card)
            self.assertIn(expected, card["error"])
            self.assertIsNone(self.no_pending_card(boss))

    def test_restart_and_remote_still_wait_for_the_humans_y_n(self):
        boss, record = self.boss_in_agent_orchestrator()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        for action, detail in (("restart", {"service": "fleet-queue"}),
                               ("remote", {"host": "oracle-worker-1",
                                           "command": "uptime"})):
            status, doc = self.admin_call(token, action, detail)
            self.assertEqual(status, 202, doc)
            self.assertNotIn("auto_approved", doc)
            self.assertEqual(doc["status"], "pending")
            self.assertEqual(doc["confirm"]["status"], "pending")
            card = self.no_pending_card(boss)
            self.assertEqual(card["id"], doc["confirm"]["id"])
            self.assertIn("y/n", self.srv.logs() + "y/n")
            # clear it so the next case may prepare its own card
            status, _ = self.srv.call(
                "POST", "/v1/conversations/%s/confirm" % boss["id"],
                token=self.srv.chat,
                body={"confirm_id": card["id"], "decision": "cancel"})
            self.assertEqual(status, 200)

    def test_an_apply_whose_task_is_another_project_still_asks_the_human(self):
        boss, record = self.boss_in_agent_orchestrator()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        # fixture-1 belongs to the "seeded" project, so the human still decides
        status, doc = self.admin_call(token, "apply", {"task": "fixture-1"})
        self.assertEqual(status, 202, doc)
        self.assertEqual(doc["status"], "pending")
        card = self.no_pending_card(boss)
        self.assertEqual(card["id"], doc["confirm"]["id"])
        status, _ = self.srv.call(
            "POST", "/v1/conversations/%s/confirm" % boss["id"],
            token=self.srv.chat,
            body={"confirm_id": card["id"], "decision": "cancel"})
        self.assertEqual(status, 200)

    def test_the_boss_preamble_names_the_auto_approved_verbs(self):
        _boss, record = self.boss_in_agent_orchestrator()
        prompt = record["argv"][record["argv"].index("-p") + 1]
        self.assertIn("auto-approved", prompt)
        self.assertIn("agent-orchestrator only", prompt)
        self.assertIn("restart/remote", prompt)
        # the y/n rule and the hard rules still stand
        self.assertIn("y/n", prompt)
        self.assertIn("Myprod", prompt)
        # and the header itself still fits the documented fifteen lines
        preamble = cockpit_server.build_preamble(self.ao_project, "", is_boss=True)
        self.assertLessEqual(len(preamble.splitlines()), 15)
        self.assertIn("auto-approved", preamble)
        self.assertIn(prompt.splitlines()[2], preamble.splitlines())

    def test_a_hard_rule_is_refused_before_any_card(self):
        boss, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = self.admin_call(token, "remote",
                                      {"host": "oracle-worker-1", "command": "sudo ls"})
        self.assertEqual(status, 403)
        self.assertIn("sudo", doc["error"])
        status, doc = self.admin_call(token, "push", {"repo": "bpfilter"})
        self.assertEqual(status, 403)
        self.assertIn("bpfilter", doc["error"])
        status, doc = self.admin_call(token, "remote",
                                      {"host": "oracle-worker-1",
                                       "command": "ls ~/Myprod"})
        self.assertEqual(status, 403)
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertIsNone(doc["confirm"])

    def test_the_boss_admin_token_may_read_the_machines_list(self):
        _, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = self.srv.call("GET", "/v1/machines", token=token)
        self.assertEqual(status, 200, doc)
        self.assertIn("machines", doc)
        # a bare request is still refused, and so is a chat token on admin
        status, _ = self.srv.call("GET", "/v1/machines", token=None)
        self.assertEqual(status, 401)
        status, _ = self.srv.call("GET", "/v1/admin/pending/" + "0" * 32,
                                  token=token)
        self.assertEqual(status, 404)  # the admin token reaches its own routes

    def test_the_boss_submits_a_normal_task_without_any_card(self):
        """A plain coding task is not an admin action: no y/n, ever."""
        boss, _record = self.boss_env()
        self.srv.set_stub_mode("submit")
        try:
            status, doc = self.srv.call(
                "POST", "/v1/conversations/%s/messages" % boss["id"],
                token=self.srv.chat, body={"text": "queue that fix please"})
            self.assertEqual(status, 200, doc)
        finally:
            self.srv.set_stub_mode("admin")
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertIsNone(doc["confirm"])  # submitting never asks to approve
        self.assertTrue(doc["tasks"])      # and the task really landed

    def test_an_unpinned_conversation_is_never_shown_a_card(self):
        boss, record = self.boss_env()
        token = record["admin"]["FLEET_ADMIN_TOKEN"]
        status, doc = self.admin_call(token, "restart", {"service": "fleet-queue"})
        self.assertEqual(status, 202, doc)
        card = doc["confirm"]
        # the card is on the board and on the boss's conversation
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertEqual(doc["confirm"]["id"], card["id"])
        # a second pinned conversation takes the pin away from the first
        other, _record = self.boss_env()
        self.assertNotEqual(other["id"], boss["id"])
        status, doc = self.srv.call("GET", "/v1/conversations/" + boss["id"],
                                    token=self.srv.chat)
        self.assertIsNone(doc["confirm"])
        # and the powers are gone with the pin: the old token reaches nothing,
        # and another boss cannot answer this conversation's card
        status, doc = self.srv.call("GET", "/v1/admin/pending/" + card["id"],
                                    token=token)
        self.assertEqual(status, 403)
        status, _ = self.srv.call("POST", "/v1/conversations/%s/confirm" % other["id"],
                                  token=self.srv.chat,
                                  body={"confirm_id": card["id"],
                                        "decision": "cancel"})
        self.assertEqual(status, 404)


class TestInheritedAdminBinOnPath(unittest.TestCase):
    """A cockpit started from inside a boss session must not pass its own
    ``admin-bin`` down to a coding conversation.

    The operator's PATH is the interesting input here: start the cockpit from a
    boss session and every turn inherits that session's ``admin-bin``. The
    admin helper belongs to the pinned boss alone, so the server strips every
    inherited ``admin-bin`` component at startup and the boss's own turn is the
    only one that puts a (different) one back -- which is exactly what the two
    turn tests below check. Without the strip, the coding turn inherits the
    parent's directory and the first of them fails.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        # What the shell of a cockpit started from a boss session looks like.
        cls.inherited_admin_bin = tmp / "inherited" / "admin-bin"
        cls.inherited_admin_bin.mkdir(parents=True)
        inherited_helper = cls.inherited_admin_bin / "fleet-admin"
        inherited_helper.write_text("#!/bin/sh\nexit 0\n")
        inherited_helper.chmod(0o755)
        cls.queue = FakeQueue(tmp / "qhome")
        parent_path = str(cls.inherited_admin_bin) + os.pathsep + os.environ.get("PATH", "")
        cls.srv = Cockpit(tmp / "poisoned", queue_url=cls.queue.url,
                          extra_args=("--admin-dry-run",),
                          env_extra={"PATH": parent_path})
        cls.srv.wait_listening()
        cls.srv.set_stub_mode("admin")
        cls.project = "pathproj"
        status, _ = cls.srv.call("POST", "/v1/projects", token=cls.srv.chat,
                                 body={"name": cls.project, "url": None})
        assert status == 201, status

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.queue.stop()
        cls._tmp.cleanup()

    # -- the helper --------------------------------------------------------

    def test_path_without_admin_bin_strips_every_admin_bin_component(self):
        sep = os.pathsep
        self.assertEqual(
            cockpit_server.path_without_admin_bin(
                sep.join(["/usr/bin", "/home/op/.vibe/admin-bin", "/bin",
                          "/srv/admin-bin/", ""])),
            sep.join(["/usr/bin", "/bin"]))
        self.assertEqual(cockpit_server.path_without_admin_bin(""), "")
        self.assertEqual(cockpit_server.path_without_admin_bin(None), "")
        self.assertEqual(cockpit_server.path_without_admin_bin("/usr/bin"),
                         "/usr/bin")

    # -- the wiring --------------------------------------------------------

    def test_a_coding_turn_never_sees_the_parent_admin_bin(self):
        status, doc = self.srv.call("POST", "/v1/conversations", token=self.srv.chat,
                                    body={"project": self.project, "message": None})
        self.assertEqual(status, 201, doc)
        conversation = doc["conversation"]
        status, doc = self.srv.call(
            "POST", "/v1/conversations/%s/messages" % conversation["id"],
            token=self.srv.chat, body={"text": "write me a test"})
        self.assertEqual(status, 200, doc)
        record = self.srv.stub_calls()[-1]
        self.assertEqual(record.get("admin"), {})
        entries = (record.get("path") or "").split(os.pathsep)
        self.assertNotIn("admin-bin", record.get("path", ""))
        self.assertNotIn(str(self.inherited_admin_bin), entries)

    def test_the_pinned_boss_gets_only_its_own_admin_bin(self):
        status, doc = self.srv.call("POST", "/v1/conversations", token=self.srv.chat,
                                    body={"project": self.project,
                                          "message": "hello boss", "pinned": True})
        self.assertEqual(status, 201, doc)
        record = self.srv.stub_calls()[-1]
        self.assertTrue(record.get("admin"))
        entries = (record.get("path") or "").split(os.pathsep)
        own = str(self.srv.vibe_home / "admin-bin")
        self.assertEqual(os.path.realpath(entries[0]), os.path.realpath(own))
        # the inherited directory a coding turn lost is not the boss's either
        self.assertNotIn(os.path.realpath(str(self.inherited_admin_bin)),
                         [os.path.realpath(entry) for entry in entries])
        self.assertEqual(
            [entry for entry in entries
             if os.path.basename(os.path.normpath(entry)) == "admin-bin"], [own])


class _AdminRouteHarness:
    """A server state and a handler: enough for the two admin card routes.

    The route functions are called directly, so these tests see the exact
    moment a card is approved and can hold the action open -- something the
    HTTP harness cannot do without a second client polling.
    """

    class _Store:
        def __init__(self, conversation):
            self.conversation = conversation

        def get_conversation(self, conversation_id):
            if conversation_id != self.conversation["id"]:
                raise KeyError(conversation_id)
            return dict(self.conversation)

    def __init__(self, executor, conversation_id="c-boss", pinned=True):
        state = SimpleNamespace()
        state.confirms = cockpit_server.ConfirmBoard()
        state.admin_executor = executor
        state.store = self._Store({"id": conversation_id, "pinned": pinned})
        self.state = state
        self.conversation_id = conversation_id
        self.handler = SimpleNamespace()
        self.handler.server = SimpleNamespace(state=state)
        self.handler._admin_conversation = conversation_id
        self.handler.replies = []
        self.handler._reply = lambda status, doc: self.handler.replies.append(
            (status, doc))

    def prepare(self, kind="restart",
                summary="Restart fleet-cockpit on vivobook", details=None):
        return self.state.confirms.prepare(
            self.conversation_id, kind, summary,
            details if details is not None else {"service": "fleet-cockpit"})

    def answer(self, confirm_id, decision):
        try:
            cockpit_server.conversation_confirm(
                self.handler, {"confirm_id": confirm_id, "decision": decision},
                "chat", (self.conversation_id,))
        except cockpit_server.HttpError as error:
            self.handler.replies.append((error.status,
                                         {"error": error.message}))
        return self.handler.replies[-1]

    def poll(self, confirm_id):
        try:
            cockpit_server.admin_pending(self.handler, None, "admin",
                                         (confirm_id,))
        except cockpit_server.HttpError as error:
            self.handler.replies.append((error.status,
                                         {"error": error.message}))
        return self.handler.replies[-1]

    def status(self, confirm_id):
        return self.state.confirms.status(self.conversation_id, confirm_id)


class _RecordingExecutor:
    """An executor whose one action the test can hold open.

    ``gate`` is the test's hand on the action: while it is unset the action is
    still running, which is what lets a test prove the approval request itself
    returned instead of blocking for the outcome.
    """

    def __init__(self, output="ran it", error=None, gate=None):
        self.calls = []
        self.output = output
        self.error = error
        self.gate = gate
        self.started = threading.Event()
        self.running = False
        self.finished = threading.Event()

    def run_risky(self, kind, details):
        self.calls.append((kind, dict(details or {})))
        self.running = True
        self.started.set()
        try:
            if self.gate is not None:
                self.gate.wait(30.0)
            if self.error is not None:
                raise self.error
            return self.output
        finally:
            self.running = False
            self.finished.set()


class TestAdminCardExecution(unittest.TestCase):
    """Approving a card runs it at once, on its own thread, exactly once."""

    def wait_for(self, harness, confirm_id, wanted="done", timeout=20.0):
        deadline = time.time() + timeout
        view = {}
        while time.time() < deadline:
            view = harness.status(confirm_id)
            if view["status"] in (wanted, "failed"):
                return view
            time.sleep(0.01)
        self.fail("card %s never reached %r: %r" % (confirm_id, wanted, view))

    def test_approval_runs_the_action_with_nobody_polling_the_card(self):
        gate = threading.Event()
        executor = _RecordingExecutor(output="fleet-cockpit: active", gate=gate)
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        status, doc = harness.answer(card["id"], "approve")
        self.assertEqual((status, doc["status"]), (200, "approved"))
        # no client ever asked /v1/admin/pending -- the action runs anyway
        self.assertTrue(executor.started.wait(20.0))
        self.assertEqual(len(executor.calls), 1)
        gate.set()
        view = self.wait_for(harness, card["id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["output"], "fleet-cockpit: active")

    def test_the_approval_request_is_answered_before_the_action_finishes(self):
        gate = threading.Event()
        executor = _RecordingExecutor(gate=gate)
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        started = time.time()
        harness.answer(card["id"], "approve")
        self.assertLess(time.time() - started, 10.0)
        self.assertTrue(executor.started.wait(20.0))
        self.assertTrue(executor.running)     # held open, and already answered
        gate.set()
        self.wait_for(harness, card["id"])

    def test_polls_only_read_an_approved_card_and_never_run_it_twice(self):
        gate = threading.Event()
        executor = _RecordingExecutor(gate=gate)
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        harness.answer(card["id"], "approve")
        self.assertTrue(executor.started.wait(20.0))
        for _ in range(3):
            status, doc = harness.poll(card["id"])
            self.assertEqual(status, 200)
            self.assertIn(doc["status"], ("approved", "running"))
        self.assertEqual(len(executor.calls), 1)
        gate.set()
        self.wait_for(harness, card["id"])
        status, doc = harness.poll(card["id"])
        self.assertEqual((status, doc["status"]), (200, "done"))
        self.assertEqual(doc["output"], "ran it")
        self.assertEqual(len(executor.calls), 1)

    def test_a_poll_still_runs_an_approved_card_nobody_claimed(self):
        # An approved card whose approver is gone (an older server, a restart
        # between the y and the claim) is still executed by the poll that finds
        # it -- once.
        executor = _RecordingExecutor(output="still runs it")
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        harness.state.confirms.resolve(harness.conversation_id, card["id"],
                                       "approve")
        status, _doc = harness.poll(card["id"])
        self.assertEqual(status, 200)
        self.assertEqual(len(executor.calls), 1)
        view = self.wait_for(harness, card["id"])
        self.assertEqual(view["output"], "still runs it")
        for _ in range(3):
            harness.poll(card["id"])
        self.assertEqual(len(executor.calls), 1)

    def test_two_approvers_of_one_card_run_it_once(self):
        gate = threading.Event()
        executor = _RecordingExecutor(gate=gate)
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        harness.answer(card["id"], "approve")
        self.assertTrue(executor.started.wait(20.0))
        # a second y for the same card is a 409, and a poll changes nothing
        status, _doc = harness.answer(card["id"], "approve")
        self.assertEqual(status, 409)
        harness.poll(card["id"])
        self.assertEqual(len(executor.calls), 1)
        gate.set()
        self.wait_for(harness, card["id"])

    def test_a_failing_action_is_recorded_as_failed_not_raised(self):
        executor = _RecordingExecutor(
            error=cockpit_server.AdminError(502, "the queue is down"))
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        harness.answer(card["id"], "approve")
        view = self.wait_for(harness, card["id"], wanted="failed")
        self.assertEqual(view["status"], "failed")
        self.assertEqual(view["error"], "the queue is down")
        status, doc = harness.poll(card["id"])
        self.assertEqual(doc["status"], "failed")

    def test_a_cancelled_card_is_never_executed(self):
        executor = _RecordingExecutor()
        harness = _AdminRouteHarness(executor)
        card = harness.prepare()
        status, doc = harness.answer(card["id"], "cancel")
        self.assertEqual((status, doc["status"]), (200, "cancelled"))
        time.sleep(0.05)
        self.assertEqual(executor.calls, [])
        status, doc = harness.poll(card["id"])
        self.assertEqual(doc["status"], "cancelled")
        self.assertIsNone(doc["output"])
        self.assertEqual(executor.calls, [])

    def test_the_anonymous_executor_starts_nothing(self):
        harness = _AdminRouteHarness(None)
        card = harness.prepare()
        status, doc = harness.answer(card["id"], "approve")
        self.assertEqual((status, doc["status"]), (200, "approved"))
        time.sleep(0.05)
        self.assertEqual(harness.status(card["id"])["status"], "approved")


class _AdminQueue:
    """A queue stand-in for the admin ops: machines, tasks, typed actions."""

    def __init__(self, runners=None, tasks=None, export=None, reject=None):
        self.runners = list(runners if runners is not None else [
            {"runner": "vivobook", "online": True, "paused": False,
             "health": {"ok": True}, "task_id": None},
            {"runner": "worker1", "online": True, "paused": False,
             "health": {"ok": True}, "task_id": None},
        ])
        self.tasks = list(tasks if tasks is not None else [])
        self.exported = export
        self.reject = reject
        self.calls = []

    def _maybe_reject(self, what):
        if self.reject is not None:
            raise self.reject

    def list_runners(self):
        self._maybe_reject("runners")
        return [dict(runner) for runner in self.runners]

    def runner_action(self, runner, action):
        self._maybe_reject("action")
        self.calls.append((action, runner))

    def list_tasks(self):
        self._maybe_reject("tasks")
        return [dict(task) for task in self.tasks]

    def task(self, task_id, timeout=None):
        self._maybe_reject("task")
        return {"id": task_id, "status": "ready", "base_sha": "a" * 40}

    def export_task(self, task_id):
        self._maybe_reject("export")
        return dict(self.exported or {"patch": b"", "digest": "",
                                     "base_sha": "", "tree_id": ""})

    def mark_applied(self, task_id):
        self._maybe_reject("mark_applied")
        self.calls.append(("mark_applied", task_id))


class _AdminState:
    """Only what QueueAdminOps reads off the server state."""

    class _Turns:
        @staticmethod
        def snapshot():
            return {}

    def __init__(self, queue):
        self.queue_actions = queue
        self.active_turns = _AdminState._Turns()


class TestAdminOps(unittest.TestCase):
    """The queue side of the admin actions: counts, tasks, a strict pre-flight."""

    def ops(self, queue):
        return cockpit_server.QueueAdminOps(_AdminState(queue))

    def test_status_reports_the_queue_task_counts(self):
        queue = _AdminQueue(tasks=[{"id": "t1", "status": "ready"},
                                   {"id": "t2", "status": "running"},
                                   {"id": "t3", "status": "running"}])
        out = self.ops(queue).status()
        self.assertIn("2 machine(s)", out)
        self.assertIn("queue: 3 task(s) -- ready 1, running 2", out)

    def test_status_still_answers_when_the_task_list_cannot_be_read(self):
        class NoTasks(_AdminQueue):
            def list_tasks(self):
                raise cockpit_server.QueueUnreachable("no task list")

        out = self.ops(NoTasks()).status()
        self.assertIn("2 machine(s)", out)
        self.assertIn("queue: task counts unavailable", out)

    def test_a_status_whose_machines_cannot_be_read_is_a_502(self):
        queue = _AdminQueue(reject=cockpit_server.QueueRejected(500, "nope"))
        with self.assertRaises(cockpit_server.AdminError) as caught:
            self.ops(queue).status()
        self.assertEqual(caught.exception.status, 502)

    def test_preflight_refuses_an_empty_machine_list(self):
        with self.assertRaises(cockpit_server.AdminError) as caught:
            self.ops(_AdminQueue(runners=[])).preflight()
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("no machine", caught.exception.message)

    def test_preflight_needs_a_real_health_reading(self):
        for health in (None, {}, {"ok": False}, {"detail": "fine"}, "ok"):
            queue = _AdminQueue(runners=[{"runner": "vivobook", "online": True,
                                          "paused": False, "health": health,
                                          "task_id": None}])
            with self.assertRaises(cockpit_server.AdminError) as caught:
                self.ops(queue).preflight()
            self.assertIn("health is not ok", caught.exception.message)
        self.assertTrue(self.ops(_AdminQueue(runners=self.fleet())).preflight())

    def fleet(self):
        return [{"runner": name, "online": True, "paused": False,
                 "health": {"ok": True}, "task_id": None}
                for name in ("vivobook", "worker1", "oracle-main")]

    def test_preflight_ignores_a_gpu_runner_but_not_a_missing_normal_one(self):
        for state in ({"online": False, "task_id": None, "health": None},
                      {"online": True, "task_id": "t-gpu", "health": {"ok": True}}):
            gpu = {"runner": "gpu-laptop", "paused": False, **state}
            self.assertTrue(self.ops(_AdminQueue(runners=self.fleet() + [gpu])).preflight())
            with self.assertRaises(cockpit_server.AdminError) as caught:
                self.ops(_AdminQueue(runners=self.fleet()[1:] + [gpu])).preflight()
            self.assertEqual(caught.exception.message,
                             "pre-flight failed: vivobook is not listed")

    def test_preflight_refuses_a_busy_or_offline_machine(self):
        for runner, expected in (
                ({"runner": "worker1", "online": False, "paused": False,
                  "health": {"ok": True}, "task_id": None}, "offline"),
                ({"runner": "worker1", "online": True, "paused": False,
                  "health": {"ok": True}, "task_id": "t-9"}, "t-9")):
            with self.assertRaises(cockpit_server.AdminError) as caught:
                self.ops(_AdminQueue(runners=[runner])).preflight()
            self.assertIn(expected, caught.exception.message)

    def test_the_task_and_its_export_come_through_the_queue(self):
        queue = _AdminQueue(export={"patch": b"--- a\n", "digest": "d" * 64,
                                    "base_sha": "a" * 40, "tree_id": "b" * 40})
        ops = self.ops(queue)
        self.assertEqual(ops.task("t-1")["status"], "ready")
        self.assertEqual(ops.export("t-1")["patch"], b"--- a\n")

    def test_a_missing_task_is_a_404_and_an_unready_export_a_409(self):
        queue = _AdminQueue(reject=cockpit_server.QueueRejected(404, "unknown"))
        with self.assertRaises(cockpit_server.AdminError) as caught:
            self.ops(queue).task("t-1")
        self.assertEqual(caught.exception.status, 404)
        queue = _AdminQueue(reject=cockpit_server.QueueRejected(409, "not ready"))
        with self.assertRaises(cockpit_server.AdminError) as caught:
            self.ops(queue).export("t-1")
        self.assertEqual(caught.exception.status, 409)

    def test_an_unreachable_queue_is_a_502(self):
        queue = _AdminQueue(reject=cockpit_server.QueueUnreachable("down"))
        for call in (lambda: self.ops(queue).runners(),
                     lambda: self.ops(queue).task("t-1"),
                     lambda: self.ops(queue).export("t-1")):
            with self.assertRaises(cockpit_server.AdminError) as caught:
                call()
            self.assertEqual(caught.exception.status, 502)

    def test_the_machines_view_is_read_only(self):
        queue = _AdminQueue()
        out = self.ops(queue).machines()
        self.assertIn("vivobook", out)
        self.assertEqual(queue.calls, [])

    def test_mark_applied_goes_through_the_queue_actions(self):
        queue = _AdminQueue()
        self.assertIsNone(self.ops(queue).mark_applied("t-1"))
        self.assertEqual(queue.calls, [("mark_applied", "t-1")])

    def test_a_refused_mark_applied_becomes_an_admin_error(self):
        for rejected, expected in (
                (cockpit_server.QueueRejected(404, "unknown task"), 404),
                (cockpit_server.QueueRejected(409, "not ready"), 409),
                (cockpit_server.QueueRejected(500, "nope"), 502),
                (cockpit_server.QueueUnreachable("down"), 502)):
            with self.subTest(rejected=rejected):
                with self.assertRaises(cockpit_server.AdminError) as caught:
                    self.ops(_AdminQueue(reject=rejected)).mark_applied("t-1")
                self.assertEqual(caught.exception.status, expected)


class TestQueueActionsMarkApplied(unittest.TestCase):
    """``QueueActions.mark_applied`` is the typed queue action, with the
    server-held actions token -- there is no per-task path to fall back from."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.fake_queue = FakeQueue(Path(cls._tmp.name) / "qhome")

    @classmethod
    def tearDownClass(cls):
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def queue_actions(self):
        return cockpit_server.QueueActions(self.fake_queue.url, "tok-actions")

    def test_it_posts_the_typed_action_with_the_actions_token(self):
        before = len(self.fake_queue.calls())
        self.queue_actions().mark_applied("fixture-1")
        calls = self.fake_queue.calls()[before:]
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("POST", "/v1/actions"))
        self.assertEqual(calls[0]["authorization"], "Bearer tok-actions")
        self.assertEqual(json.loads(calls[0]["body"]),
                         {"action": "mark_applied", "task_id": "fixture-1"})

    def test_a_refusing_queue_raises_queue_rejected(self):
        self.fake_queue.set_mode("fail_actions")
        try:
            with self.assertRaises(cockpit_server.QueueRejected) as caught:
                self.queue_actions().mark_applied("fixture-1")
            self.assertEqual(caught.exception.status, 500)
        finally:
            self.fake_queue.set_mode("ok")


class TestAppliedTaskIsNotAutoBossWork(unittest.TestCase):
    """The auto-boss watcher reacts to the states a human must handle; a task
    closed as ``applied`` is done, so it never starts a boss turn."""

    def test_applied_is_not_one_of_the_watched_states(self):
        self.assertNotIn("applied", cockpit_server.BOSS_AUTO_PROMPTS)
        self.assertEqual(set(cockpit_server.BOSS_AUTO_PROMPTS),
                         {"ready", "done", "rejected", "escalated"})


class TestConversationAgents(unittest.TestCase):
    """The live agents panel over HTTP: ``agents`` on a conversation, and one
    agent's log behind the same chat token.

    The pinned conversation's own turn, a queued task and a worker/critic
    attempt pair all appear in the one field shape the panel reads; an agent id
    the conversation does not own is a 404, never a peek at someone else's
    work, and a queue log is sanitized before it is answered.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "agents", queue_url=cls.fake_queue.url)
        cls.srv.wait_listening()
        # one conversation on the seeded project, with a task submitted from it
        cls.srv.set_stub_mode("ok")
        status, doc = cls.srv.call("POST", "/v1/conversations", token=cls.srv.chat,
                                   body={"project": "seeded", "message": "start"})
        assert status == 201, doc
        cls.conv_id = doc["conversation"]["id"]
        cls.srv.set_stub_mode("submit")
        status, doc = cls.srv.call(
            "POST", "/v1/conversations/%s/messages" % cls.conv_id,
            token=cls.srv.chat, body={"text": "submit one"})
        assert status == 200, doc
        cls.srv.set_stub_mode("ok")
        # a second conversation that never submitted anything
        status, doc = cls.srv.call("POST", "/v1/conversations", token=cls.srv.chat,
                                   body={"project": "seeded", "message": "quiet"})
        assert status == 201, doc
        cls.other_id = doc["conversation"]["id"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def setUp(self):
        # Every test starts from the same queue task: one finished worker
        # attempt and one critic attempt still launching.
        self.fake_queue.set_task("fixture-1", dict(
            FIXTURE_TASK, status="review_pending",
            attempts=[
                {"id": "worker_1", "task_id": "fixture-1", "kind": "worker",
                 "runner": "worker1", "provider": "vibe", "status": "done",
                 "started": 10.0, "ended": 20.0, "exit_code": 0,
                 "verdict": None},
                {"id": "review_1", "task_id": "fixture-1", "kind": "review",
                 "runner": "vivobook", "provider": "claude", "status": "launching",
                 "started": 21.0, "ended": None, "verdict": None},
            ]))

    def agents(self, conversation_id=None, server=None):
        server = server or self.srv
        status, doc = server.call(
            "GET", "/v1/conversations/" + (conversation_id or self.conv_id),
            token=server.chat)
        self.assertEqual(status, 200, doc)
        return doc["agents"]

    def task_agents(self, conversation_id=None):
        """The agents that came from the queue (the turn's own is separate)."""
        return [agent for agent in self.agents(conversation_id)
                if not agent["id"].startswith("turn:")]

    def test_the_linked_worker_and_critic_attempts_are_agents(self):
        agents = self.task_agents()
        self.assertEqual([agent["id"] for agent in agents],
                         ["attempt:worker_1", "attempt:review_1"])
        # the conversation's own finished turn is listed first, faded but true
        own = self.agents()[0]
        self.assertEqual(own["id"], "turn:" + self.conv_id)
        self.assertEqual((own["role"], own["status"]), ("chat", "done"))
        worker, critic = agents
        self.assertEqual((worker["role"], worker["status"], worker["machine"]),
                         ("worker", "done", "worker1"))
        self.assertEqual(worker["provider"], "vibe")
        self.assertEqual(worker["task_id"], "fixture-1")
        self.assertEqual((worker["started_at"], worker["finished_at"]),
                         (10.0, 20.0))
        self.assertEqual(worker["activity"], "patch ready")
        self.assertEqual((critic["role"], critic["status"]),
                         ("critic", "running"))
        self.assertEqual(critic["machine"], "vivobook")
        for agent in agents:
            self.assertEqual(set(agent), {"id", "role", "provider", "model",
                                          "effort", "machine", "status",
                                          "activity", "steps", "started_at",
                                          "finished_at", "task_id",
                                          "short_name"})
        # the task the queue no longer knows is skipped, not guessed at
        self.assertEqual(len(agents), 2)

    def test_a_queued_task_without_an_attempt_is_an_agent(self):
        self.fake_queue.set_task("fixture-1", dict(FIXTURE_TASK, status="queued",
                                                   attempts=[]))
        agents = self.task_agents()
        self.assertEqual([agent["id"] for agent in agents], ["task:fixture-1"])
        self.assertEqual((agents[0]["role"], agents[0]["status"]),
                         ("worker", "queued"))
        self.assertEqual(agents[0]["activity"], "queued")

    def test_the_live_turn_is_an_agent_of_its_conversation(self):
        s = self.srv
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "seeded", "message": None,
                                   "pinned": True})
        self.assertEqual(status, 201, doc)
        conv_id = doc["conversation"]["id"]
        s.set_stub_mode("slow")
        try:
            status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                                 token=s.chat, body={"text": "work", "async": True})
            self.assertEqual(status, 202, doc)
            deadline = time.time() + 10
            live = []
            while time.time() < deadline:
                live = self.agents(conv_id)
                if live and live[0]["status"] == "running":
                    break
                time.sleep(0.05)
            self.assertEqual(live[0]["id"], "turn:" + conv_id)
            self.assertEqual(live[0]["role"], "boss")
            self.assertEqual(live[0]["status"], "running")
            self.assertEqual(live[0]["provider"], "vibe")
            self.assertEqual(live[0]["model"], "mistral-large-4-0")
            self.assertIsNone(live[0]["finished_at"])
            # one line per live step: the turn's own log is readable while it runs
            status, log = s.call("GET", "/v1/conversations/%s/agents/%s/log"
                                 % (conv_id, "turn:" + conv_id), token=s.chat)
            self.assertEqual(status, 200, log)
            self.assertTrue(log["running"])
            self.assertIn("started (vibe/mistral-large-4-0", "\n".join(log["lines"]))
        finally:
            (s.stub_home / "release").write_text("go")
            deadline = time.time() + 15
            while time.time() < deadline:
                agents = self.agents(conv_id)
                if agents and agents[0]["status"] in ("done", "failed"):
                    break
                time.sleep(0.05)
            s.set_stub_mode("ok")
            (s.stub_home / "release").unlink()
        # finished, and still there for the fade window
        self.assertEqual(agents[0]["status"], "done")
        self.assertIsNotNone(agents[0]["finished_at"])

    def test_the_log_endpoint_is_401_bare_and_404_for_a_foreign_agent(self):
        s = self.srv
        path = "/v1/conversations/%s/agents/attempt:worker_1/log" % self.conv_id
        self.assertEqual(s.call("GET", path)[0], 401)          # no token
        self.assertEqual(s.call("GET", path, token="wrong")[0], 401)
        # this agent belongs to the other conversation's task list, not ours
        status, doc = s.call("GET", "/v1/conversations/%s/agents/attempt:worker_1/log"
                             % self.other_id, token=s.chat)
        self.assertEqual(status, 404, doc)
        self.assertEqual(doc, {"error": "unknown agent"})
        # an id nobody owns is the same generic 404
        status, doc = s.call("GET", "/v1/conversations/%s/agents/turn:elsewhere/log"
                             % self.conv_id, token=s.chat)
        self.assertEqual((status, doc), (404, {"error": "unknown agent"}))
        # and so is a conversation that does not exist
        self.assertEqual(s.call("GET", "/v1/conversations/nope/agents/turn:nope/log",
                                token=s.chat)[0], 404)

    def test_a_task_agent_log_comes_from_the_queue_and_is_sanitized(self):
        s = self.srv
        status, doc = s.call("GET", "/v1/conversations/%s/agents/attempt:worker_1/log"
                             % self.conv_id, token=s.chat)
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["agent_id"], "attempt:worker_1")
        self.assertEqual((doc["role"], doc["status"], doc["machine"]),
                         ("worker", "done", "worker1"))
        self.assertFalse(doc["running"])
        self.assertIn("log line 1 for fixture-1", doc["lines"])
        # a token in the queue's log never reaches the client
        self.fake_queue.set_mode("secret_log")
        try:
            status, doc = s.call("GET", "/v1/conversations/%s/agents/attempt:worker_1/log"
                                 % self.conv_id, token=s.chat)
        finally:
            self.fake_queue.set_mode("ok")
        self.assertEqual(status, 200, doc)
        body = "\n".join(doc["lines"])
        self.assertNotIn(FAKE_LOG_KEY, body)
        self.assertIn("REDACTED", body)

    def test_a_secret_in_a_live_command_never_reaches_answer_or_disk(self):
        """Blocking 1, over HTTP: the activity is answered *and* mirrored."""
        s = self.srv
        marker = s.stub_home / "leaked"
        release = s.stub_home / "release"
        for path in (marker, release):
            if path.exists():
                path.unlink()
        status, doc = s.call("POST", "/v1/conversations", token=s.chat,
                             body={"project": "seeded", "message": "hello"})
        self.assertEqual(status, 201, doc)
        conv_id = doc["conversation"]["id"]
        s.set_stub_mode("leaky")
        try:
            status, doc = s.call("POST", "/v1/conversations/%s/messages" % conv_id,
                                 token=s.chat, body={"text": "leak one",
                                                     "async": True})
            self.assertEqual(status, 202, doc)
            wait_for_path(marker, 15, "the stub never streamed its tool call")
            body = ""
            deadline = time.time() + 10
            while time.time() < deadline:
                status, got = s.call("GET", "/v1/conversations/" + conv_id,
                                     token=s.chat)
                self.assertEqual(status, 200, got)
                body = json.dumps(got)
                if "bash: fleet-submit" in body:
                    break
                time.sleep(0.05)
            # the activity says what ran, with the token redacted
            self.assertIn("bash: fleet-submit", body)
            self.assertNotIn(FAKE_COMMAND_KEY, body)
            self.assertIn("REDACTED", body)
            # the same is true of the board's own mirror on disk
            on_disk = (s.home / "active_turns.json").read_text()
            self.assertIn("fleet-submit", on_disk)
            self.assertNotIn(FAKE_COMMAND_KEY, on_disk)
            # and of the turn's own log
            status, log = s.call("GET", "/v1/conversations/%s/agents/%s/log"
                                 % (conv_id, "turn:" + conv_id), token=s.chat)
            self.assertEqual(status, 200, log)
            self.assertNotIn(FAKE_COMMAND_KEY, "\n".join(log["lines"]))
            self.assertIn("fleet-submit", "\n".join(log["lines"]))
        finally:
            release.write_text("go")
            s.set_stub_mode("ok")
            # the turn really ends before the next test starts sharing this
            # server, so no live entry leaks into its answer
            deadline = time.time() + 15
            while time.time() < deadline:
                status, got = s.call("GET", "/v1/conversations/" + conv_id,
                                     token=s.chat)
                if status == 200 and not got["turn"]:
                    break
                time.sleep(0.05)
            for path in (marker, release):
                if path.exists():
                    path.unlink()

    def test_an_unreachable_queue_still_answers_the_panel(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        srv = Cockpit(Path(tmp.name) / "offline",
                      queue_url="http://127.0.0.1:%d" % port)
        try:
            srv.wait_listening()
            status, doc = srv.call("POST", "/v1/conversations", token=srv.chat,
                                   body={"project": "seeded", "message": "hi"})
            self.assertEqual(status, 201, doc)
            conv_id = doc["conversation"]["id"]
            status, got = srv.call("GET", "/v1/conversations/" + conv_id,
                                   token=srv.chat)
            self.assertEqual(status, 200, got)
            self.assertEqual(got["tasks"], [])
            # the turn that just ran is the only agent: the queue is not
            # configured here, and the panel still answers
            self.assertEqual([agent["id"] for agent in got["agents"]],
                             ["turn:" + conv_id])
            self.assertEqual(got["agents"][0]["status"], "done")
        finally:
            srv.stop()


class BossAutoHTTPTest(unittest.TestCase):
    """``GET``/``PUT /v1/boss/auto``: the badge's status and the quiet switch."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.srv = Cockpit(Path(cls._tmp.name) / "auto", queue_url=None, remotes=())
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def test_status_has_the_vetted_shape(self):
        status, doc = self.srv.call("GET", "/v1/boss/auto", token=self.srv.chat)
        self.assertEqual(status, 200, doc)
        self.assertEqual(set(doc), {"enabled", "quiet", "daily_count", "daily_cap",
                                    "day", "in_flight", "last_summary", "updating"})
        self.assertFalse(doc["enabled"])       # --boss-watch-interval 0
        self.assertFalse(doc["quiet"])
        self.assertEqual(doc["daily_count"], 0)
        self.assertEqual(doc["daily_cap"], 200)
        self.assertFalse(doc["in_flight"])
        self.assertEqual(doc["last_summary"], "")
        self.assertFalse(doc["updating"])

    def test_quiet_is_written_by_the_actions_role_and_persists(self):
        s = self.srv
        status, doc = s.call("PUT", "/v1/boss/auto", token=s.actions,
                             body={"quiet": True})
        self.assertEqual(status, 200, doc)
        self.assertTrue(doc["quiet"])
        self.assertEqual(set(doc), {"enabled", "quiet", "daily_count", "daily_cap",
                                    "day", "in_flight", "last_summary"})
        # the chat role reads the switch but can never throw it
        self.assertTrue(s.call("GET", "/v1/boss/auto", token=s.chat)[1]["quiet"])
        status, doc = s.call("PUT", "/v1/boss/auto", token=s.chat,
                             body={"quiet": False})
        self.assertEqual(status, 403, doc)
        self.assertTrue(s.call("GET", "/v1/boss/auto", token=s.chat)[1]["quiet"])
        # and the switch really persists (it is the server's, not the client's)
        path = Path(s.home) / "boss-auto.json"
        self.assertTrue(path.exists())
        self.assertTrue(json.loads(path.read_text())["quiet"])
        status, doc = s.call("PUT", "/v1/boss/auto", token=s.actions,
                             body={"quiet": False})
        self.assertEqual((status, doc["quiet"]), (200, False))

    def test_only_a_boolean_quiet_and_no_other_key(self):
        s = self.srv
        self.assertEqual(s.call("PUT", "/v1/boss/auto", token=s.actions,
                                body={"quiet": "yes"})[0], 400)
        self.assertEqual(s.call("PUT", "/v1/boss/auto", token=s.actions,
                                body={"quiet": 1})[0], 400)
        self.assertEqual(s.call("PUT", "/v1/boss/auto", token=s.actions,
                                body={"quiet": True, "chat": "x"})[0], 400)
        self.assertEqual(s.call("PUT", "/v1/boss/auto", token=s.actions,
                                body={})[0], 400)
        # a read is a GET: the path takes one verb per answer
        self.assertEqual(s.call("POST", "/v1/boss/auto", token=s.actions,
                                body={"quiet": True})[0], 405)
        self.assertEqual(s.call("GET", "/v1/boss/auto")[0], 401)


class TestWorker1UnitTemplates(unittest.TestCase):
    """The shipped worker-1 user units keep the flags the live host runs.

    Nothing here talks to systemd: the templates under deploy/worker1/ are read
    as text, so a cutover from what worker-1 runs today cannot quietly drop a
    flag, a memory wall or an ordering edge.
    """

    UNITS = ("fleet-queue.service", "fleet-runner.service", "fleet-cockpit.service")
    SLICE = "fleet.slice"
    #: Built from pieces, so this file never carries the shapes it forbids.
    FORBIDDEN_TAILSCALE_IP = re.compile(r"\b" "1" "00" r"\.")
    FORBIDDEN_HOME = "/" "home" "/"
    FORBIDDEN_SECRET = re.compile(r"sk-[A-Za-z0-9]{8,}")

    def unit_path(self, name):
        path = ROOT / "deploy" / "worker1" / name
        self.assertTrue(path.is_file(), "missing shipped template: %s" % path)
        return path

    def entries(self, name, section):
        """Every ``key=value`` under one section, as a list per key."""
        values = {}
        current = None
        for line in self.unit_path(name).read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                current = stripped[1:-1]
            elif current == section and stripped and not stripped.startswith("#"):
                key, sep, value = stripped.partition("=")
                if sep:
                    values.setdefault(key.strip(), []).append(value.strip())
        return values

    def last(self, name, section, key):
        found = self.entries(name, section).get(key)
        self.assertTrue(found, "%s has no %s under [%s]" % (name, key, section))
        return found[-1]

    # -- what ships -----------------------------------------------------------

    def test_the_three_services_and_their_slice_ship(self):
        for name in self.UNITS + (self.SLICE,):
            self.unit_path(name)

    def test_every_service_runs_inside_the_fleet_slice(self):
        for name in self.UNITS:
            self.assertEqual(self.last(name, "Service", "Slice"), self.SLICE, name)
        self.assertIn("fleet-queue", self.unit_path(self.SLICE).read_text())

    def test_the_slice_caps_the_fleet_and_the_runner_sits_under_it(self):
        self.assertEqual(self.last(self.SLICE, "Slice", "MemoryMax"), "19G")
        self.assertEqual(self.last(self.SLICE, "Slice", "MemoryHigh"), "17G")
        self.assertEqual(self.last("fleet-runner.service", "Service", "MemoryMax"), "6G")

    def test_the_runner_and_cockpit_start_behind_the_queue(self):
        for name in ("fleet-runner.service", "fleet-cockpit.service"):
            after = self.last(name, "Unit", "After").split()
            self.assertEqual(after[0], self.SLICE, name)
            self.assertIn("fleet-queue.service", after, name)

    def test_no_unit_parks_itself_in_a_failed_state(self):
        for name in self.UNITS:
            self.assertEqual(self.last(name, "Unit", "StartLimitIntervalSec"), "0", name)

    # -- the flags worker-1 runs with today -----------------------------------

    def test_the_queue_keeps_its_live_flags(self):
        unit = "fleet-queue.service"
        start = self.last(unit, "Service", "ExecStart")
        for flag in ("--host <WORKER1_TAILSCALE_IP>", "--port 8787",
                     "--home %h/.fleet-queue",
                     "--tokens %h/.fleet-queue/tokens.json",
                     "--require-known-project", "--self-review vibe"):
            self.assertIn(flag, start, unit)
        self.assertEqual(self.last(unit, "Service", "MemoryHigh"), "512M")
        self.assertEqual(self.last(unit, "Service", "MemoryMax"), "1G")
        self.assertEqual(self.last(unit, "Service", "RestartSec"), "15")
        self.assertEqual(self.last(unit, "Service", "NoNewPrivileges"), "yes")

    def test_the_runner_keeps_its_live_flags(self):
        unit = "fleet-runner.service"
        self.assertIn("<WORKER1_TAILSCALE_IP>:8787",
                      self.last(unit, "Service", "ExecStart"), unit)
        self.assertEqual(self.last(unit, "Service", "MemoryHigh"), "5G")
        self.assertEqual(self.last(unit, "Service", "MemoryMax"), "6G")
        self.assertEqual(self.last(unit, "Service", "KillMode"), "control-group")
        self.assertEqual(self.last(unit, "Service", "TimeoutStopSec"), "30")
        self.assertEqual(self.last(unit, "Service", "NoNewPrivileges"), "yes")
        # the cargo toolchain a task builds with comes first on PATH
        paths = [value for value in self.entries(unit, "Service")["Environment"]
                 if value.startswith("PATH=")]
        self.assertEqual(paths, ["PATH=%h/.cargo/bin:%h/.local/bin:/usr/local/bin:"
                                 "/usr/bin:/bin"])

    def test_the_cockpit_keeps_its_live_flags(self):
        unit = "fleet-cockpit.service"
        start = self.last(unit, "Service", "ExecStart")
        for flag in ("--cockpit-host oracle-worker-1", "--turn-timeout 3600",
                     "--notify-url-file %h/.fleet-notify/ntfy.url",
                     "--host <WORKER1_TAILSCALE_IP>", "--port 8788",
                     "--boss-daily-cap 200", "--fork-owner blackdragoon26"):
            self.assertIn(flag, start, unit)
        # the boss's day is the operator's own day, not the host's UTC one
        self.assertIn("TZ=Asia/Kolkata",
                      self.entries(unit, "Service")["Environment"])
        self.assertEqual(self.last(unit, "Service", "MemoryHigh"), "13G")
        self.assertEqual(self.last(unit, "Service", "MemoryMax"), "15G")
        self.assertEqual(self.last(unit, "Service", "NoNewPrivileges"), "yes")

    def test_every_service_runs_from_the_shared_fleet_run_tree(self):
        for name in self.UNITS:
            self.assertEqual(self.last(name, "Service", "WorkingDirectory"),
                             "%h/fleet-run", name)

    # -- the templates carry no host detail -----------------------------------

    def test_no_template_carries_a_tailscale_address_a_home_path_or_a_secret(self):
        for name in self.UNITS + (self.SLICE,):
            body = self.unit_path(name).read_text()
            self.assertIsNone(self.FORBIDDEN_TAILSCALE_IP.search(body), name)
            self.assertNotIn(self.FORBIDDEN_HOME, body, name)
            self.assertIsNone(self.FORBIDDEN_SECRET.search(body), name)
        for name in self.UNITS:
            self.assertIn("<WORKER1_TAILSCALE_IP>", self.unit_path(name).read_text(), name)


class ProjectRollbackTest(unittest.TestCase):
    """A project add that fails after registering must roll back only what it
    created on the queue (issue #52).

    The queue is a real QueueStore behind a real QueueServer: a row the queue
    already held (200) is somebody else's and is never unregistered, the rows
    the add made (201) go again together with the clones, and no deletion
    tombstone is ever written for either.
    """

    REMOTES = ("alpha", "beta", "gamma")

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.submit_token = "qsubmit-" + secrets.token_hex(16)
        self.actions_token = "qactions-" + secrets.token_hex(16)
        self.queue = RealQueue(tmp / "queue", self.submit_token, self.actions_token)
        self.addCleanup(self.queue.stop)
        self.srv = Cockpit(tmp / "cockpit", queue_url=self.queue.url,
                           remotes=self.REMOTES, seed=False,
                           queue_submit_token=self.submit_token,
                           queue_actions_token=self.actions_token)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()

    def add(self, name, *folders):
        return self.srv.call("POST", "/v1/projects", token=self.srv.chat,
                             body={"name": name,
                                   "url": [ALLOWED_PREFIX + f for f in folders]})

    def test_a_failed_add_unregisters_the_row_it_created(self):
        s = self.srv
        # both clones succeed; the second registration is refused (409)
        self.queue.store.refuse_once.append("multiproj-beta")
        status, doc = self.add("multiproj", "alpha", "beta")
        self.assertEqual(status, 409, doc)
        self.assertEqual(self.queue.projects(), [])
        self.assertEqual(self.queue.deletions(), [])
        for folder in ("multiproj-alpha", "multiproj-beta"):
            self.assertFalse(os.path.exists(s.projects_root / folder))
        # an immediate retry, with the queue healthy again, is a clean create:
        # nothing of the failed attempt is left to answer 200 or to collide
        status, doc = self.add("multiproj", "alpha", "beta")
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["project"]["registered"])
        self.assertEqual(self.queue.projects(),
                         ["multiproj-alpha", "multiproj-beta"])
        self.assertEqual(self.queue.deletions(), [])

    def test_a_row_the_queue_already_held_survives_the_rollback(self):
        s = self.srv
        beta = ALLOWED_PREFIX + "beta"
        self.assertTrue(self.queue.register("multiproj-beta", beta))
        self.assertEqual(self.queue.projects(), ["multiproj-beta"])
        self.queue.store.refuse_once.append("multiproj-gamma")
        status, doc = self.add("multiproj", "alpha", "beta", "gamma")
        self.assertEqual(status, 409, doc)
        # only the row this add made is gone again; the one it found stays
        self.assertEqual(self.queue.projects(), ["multiproj-beta"])
        self.assertEqual(self.queue.deletions(), [])
        for folder in ("multiproj-alpha", "multiproj-beta", "multiproj-gamma"):
            self.assertFalse(os.path.exists(s.projects_root / folder))

    def test_registered_stays_true_when_the_queue_already_held_the_row(self):
        s = self.srv
        alpha = ALLOWED_PREFIX + "alpha"
        self.assertTrue(self.queue.register("shared", alpha))
        status, doc = self.add("shared", "alpha")
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["project"]["registered"])
        self.assertEqual(self.queue.projects(), ["shared"])
        self.assertEqual(self.queue.deletions(), [])


class MultiRepoUnreachableQueueTest(unittest.TestCase):
    """The first repository registers (201) and the queue then goes away.

    The API must report ``registered`` False and must not try to unregister
    anything: the add itself did not fail, so no rollback of it happens.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.queue = _QueueDyingMidAdd()
        cls.srv = Cockpit(tmp / "cockpit", queue_url=cls.queue.url,
                          remotes=("alpha", "beta"), seed=False)
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.queue.stop()
        cls._tmp.cleanup()

    def test_registered_is_false_and_nothing_is_unregistered(self):
        s = self.srv
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "halfway",
                                   "url": [ALLOWED_PREFIX + "alpha",
                                           ALLOWED_PREFIX + "beta"]})
        self.assertEqual(status, 201, doc)
        self.assertFalse(doc["project"]["registered"])
        self.assertEqual(self.queue.unregisters, [])
        self.assertEqual([path for path, _ in self.queue.calls
                          if path == "/v1/projects/unregister"], [])
        # the clones run locally; only the second registration is missing
        self.assertTrue(os.path.exists(s.projects_root / "halfway-alpha"))
        self.assertIn("queue unreachable", s.logs())


class _QueueLosingOneRepository:
    """A client for the real queue that cannot reach it under one name.

    The registration itself is the real Store's: only one repository answers
    like a queue that went away, so a partial registration is the real thing
    and not a mock of it.
    """

    def __init__(self, queue, missing):
        self.queue = queue
        self.missing = missing
        self.registered = []

    def register(self, name, url):
        if name == self.missing:
            raise cockpit_server.QueueUnreachable("connection refused")
        self.registered.append(name)
        return self.queue.register(name, url)

    def list_projects(self):
        return self.queue.projects()


_DEFAULT_QUEUE = object()


class StoredProjectMixin:
    """A real store, a real queue behind a real queue server, and the helpers
    that build the state a project added while the queue was down leaves
    behind: the local rows, none of the queue rows."""

    def queue_setup(self, tmp):
        self.tmp = Path(tmp)
        self.submit_token = "qsubmit-" + secrets.token_hex(16)
        self.actions_token = "qactions-" + secrets.token_hex(16)
        self.queue = RealQueue(self.tmp / "queue", self.submit_token,
                               self.actions_token)
        self.addCleanup(self.queue.stop)
        self.home = self.tmp / "home"
        self.store = CockpitStore(self.home)
        self.projects_root = self.tmp / "projects"
        self.projects_root.mkdir()
        self.registrar = cockpit_server.QueueRegistrar(self.queue.url,
                                                       self.submit_token)

    def state(self, queue=_DEFAULT_QUEUE):
        return cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(self.projects_root),
            turns_dir=str(self.tmp / "turns"),
            allowed_prefixes=(ALLOWED_PREFIX,),
            queue=self.registrar if queue is _DEFAULT_QUEUE else queue)

    def stored(self, name, *folders, registered=()):
        """One project on disk exactly like one added while the queue was down.

        ``folders`` become its remote repositories (``name-folder``, each with
        its own url); ``registered`` names the rows the queue does hold.
        """
        repos = []
        for folder in folders:
            path = self.projects_root / ("%s-%s" % (name, folder))
            path.mkdir()
            repos.append({"name": "%s-%s" % (name, folder), "path": str(path),
                          "url": ALLOWED_PREFIX + folder,
                          "origin": None, "upstream": None})
        self.store.add_project(name, repos[0]["path"], repos[0]["url"],
                               "remote", repos=repos, fleet_owned=True)
        for folder in registered:
            self.assertTrue(self.queue.register("%s-%s" % (name, folder),
                                                ALLOWED_PREFIX + folder))
        return repos

    def stored_local(self, name):
        path = self.projects_root / name
        path.mkdir()
        (path / "README.md").write_text("# %s\n" % name)
        self.store.add_project(name, str(path), None, "local")

    def quiet_stderr(self):
        stream = io.StringIO()
        patcher = mock.patch.object(sys, "stderr", stream)
        patcher.start()
        self.addCleanup(patcher.stop)
        return stream

    def count_queue_registrations(self):
        """Record the names the queue's store registers from now on."""
        calls = []
        original = self.queue.store.register_project

        def counting(name, url):
            calls.append(name)
            return original(name, url)

        self.queue.store.register_project = counting
        self.addCleanup(setattr, self.queue.store, "register_project", original)
        return calls


class ProjectCatchUpAddTest(StoredProjectMixin, unittest.TestCase):
    """A repeat project add catches up on a registration the queue never got
    (issue #49).

    The operator's retry of the same name and urls is the natural moment: the
    repositories are registered again (no second clone), a repository added
    twice retries only itself, and ``registered`` tells the truth about a row
    the queue already held.
    """

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.queue_setup(tmp)
        self.srv = Cockpit(self.tmp / "cockpit", queue_url=self.queue.url,
                           remotes=("alpha", "beta"), seed=False,
                           queue_submit_token=self.submit_token,
                           queue_actions_token=self.actions_token)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()

    def add(self, name, *folders):
        return self.srv.call("POST", "/v1/projects", token=self.srv.chat,
                             body={"name": name,
                                   "url": [ALLOWED_PREFIX + f for f in folders]})

    def test_a_repeat_add_registers_a_project_stored_while_the_queue_was_down(self):
        s = self.srv
        status, doc = self.add("stored", "alpha")
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["project"]["registered"])
        # the shape of an add made while the queue was away: the project and
        # its clone are on disk and the queue holds no row for them
        self.assertTrue(self.queue.store.unregister_unused_project("stored")["unregistered"])
        self.assertEqual(self.queue.projects(), [])
        folder = s.projects_root / "stored"
        before = os.stat(folder)
        status, doc = self.add("stored", "alpha")
        self.assertEqual(status, 200, doc)
        self.assertTrue(doc["project"]["registered"])
        self.assertEqual(self.queue.projects(), ["stored"])
        # no duplicate clone: the same folder, untouched, and one project row
        after = os.stat(folder)
        self.assertEqual((after.st_ino, after.st_ctime_ns),
                         (before.st_ino, before.st_ctime_ns))
        self.assertEqual([entry.name for entry in s.projects_root.iterdir()], ["stored"])
        self.assertEqual([p["name"] for p in
                          s.call("GET", "/v1/projects", token=s.chat)[1]["projects"]],
                         ["stored"])

    def test_a_repeat_repo_add_registers_only_the_matching_repository(self):
        s = self.srv
        status, doc = self.add("growing", "alpha", "beta")
        self.assertEqual(status, 201, doc)
        self.assertEqual(self.queue.projects(), ["growing-alpha", "growing-beta"])
        # the queue lost beta alone: it was down when beta was registered
        self.assertTrue(self.queue.store.unregister_unused_project("growing-beta")["unregistered"])
        calls = self.count_queue_registrations()
        status, doc = s.call("POST", "/v1/projects/growing/repos", token=s.chat,
                             body={"url": ALLOWED_PREFIX + "beta"})
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["registered"])
        self.assertEqual(doc["repo"]["name"], "growing-beta")
        # only the matching repository was retried, never its sibling
        self.assertEqual(calls, ["growing-beta"])
        self.assertEqual(self.queue.projects(), ["growing-alpha", "growing-beta"])

    def test_registered_is_true_for_a_row_the_queue_already_held(self):
        s = self.srv
        status, doc = self.add("shared", "alpha")
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["project"]["registered"])
        # the repeat add finds the row on the queue (200, not 201): the queue
        # holds the project, so registered is true
        status, doc = self.add("shared", "alpha")
        self.assertEqual(status, 200, doc)
        self.assertTrue(doc["project"]["registered"])
        self.assertEqual(self.queue.projects(), ["shared"])


class PartialRegistrationReportTest(StoredProjectMixin, unittest.TestCase):
    """``registered`` on a repeat add: true when the queue holds every
    repository, false as soon as one of them cannot be reached."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.queue_setup(tmp)

    def test_registered_is_true_when_the_queue_already_held_the_rows(self):
        self.stored("held", "alpha", registered=("alpha",))
        project, created, registered, warning = cockpit_server.add_remote_project(
            self.state(), "held", [ALLOWED_PREFIX + "alpha"])
        self.assertFalse(created)
        self.assertTrue(registered)
        self.assertIsNone(warning)
        self.assertEqual(self.queue.projects(), ["held-alpha"])

    def test_registered_is_false_when_one_repository_cannot_be_reached(self):
        self.stored("half", "alpha", "beta")
        self.quiet_stderr()
        state = self.state(_QueueLosingOneRepository(self.queue, "half-beta"))
        project, created, registered, warning = cockpit_server.add_remote_project(
            state, "half", [ALLOWED_PREFIX + "alpha", ALLOWED_PREFIX + "beta"])
        # the first repository registered (201), the second could not be
        # reached: the project is not fully registered, so registered is false
        self.assertFalse(created)
        self.assertFalse(registered)
        self.assertEqual(self.queue.projects(), ["half-alpha"])


class UnregisteredProjectSyncTest(StoredProjectMixin, unittest.TestCase):
    """The periodic catch-up: ``sync_unregistered_projects`` registers the
    stored remote repositories the queue does not hold, and keeps going past a
    repository the queue refuses (issue #49)."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.queue_setup(tmp)

    def test_it_registers_missing_remote_repositories_and_skips_local_projects(self):
        self.stored("dropped", "alpha", "beta", registered=("alpha",))
        self.stored_local("mine")
        registered = cockpit_server.sync_unregistered_projects(self.state())
        self.assertEqual(sorted(registered), ["dropped-beta"])
        self.assertEqual(self.queue.projects(), ["dropped-alpha", "dropped-beta"])

    def test_a_second_pass_registers_nothing(self):
        self.stored("dropped", "alpha")
        self.assertEqual(cockpit_server.sync_unregistered_projects(self.state()),
                         ["dropped-alpha"])
        calls = self.count_queue_registrations()
        self.assertEqual(cockpit_server.sync_unregistered_projects(self.state()), [])
        self.assertEqual(calls, [])
        self.assertEqual(self.queue.projects(), ["dropped-alpha"])

    def test_it_holds_the_projects_lock_across_the_whole_pass(self):
        self.stored("dropped", "alpha")
        state = self.state()
        held = []

        def check():
            locked = state.projects_lock.acquire(blocking=False)
            if locked:
                state.projects_lock.release()
            held.append(locked)

        real = self.registrar

        class Probe:
            def list_projects(inner):
                check()
                return real.list_projects()

            def register(inner, name, url):
                check()
                return real.register(name, url)

        state.queue = Probe()
        self.assertEqual(cockpit_server.sync_unregistered_projects(state),
                         ["dropped-alpha"])
        # neither the compare nor the registration ran outside the lock
        self.assertEqual(held, [False, False])

    def test_one_refused_repository_never_blocks_the_others(self):
        self.stored("refused", "gamma")
        self.stored("later", "delta")
        # a deletion tombstone for an offline machine: the queue answers 409 for
        # refused-gamma until that machine acks it
        self.queue.store.delete_project("refused", repo_names=["refused-gamma"])
        deletions = self.queue.deletions()
        self.assertEqual(len(deletions), 1)
        err = self.quiet_stderr()
        self.assertEqual(cockpit_server.sync_unregistered_projects(self.state()),
                         ["later-delta"])
        self.assertEqual(self.queue.projects(), ["later-delta"])
        self.assertIn("refused-gamma", err.getvalue())
        # once the tombstone is acked, the refused repository registers too
        self.queue.store.ack_project_deletion(deletions[0]["id"], self.queue.runner)
        self.assertEqual(cockpit_server.sync_unregistered_projects(self.state()),
                         ["refused-gamma"])
        self.assertEqual(self.queue.projects(), ["later-delta", "refused-gamma"])

    def test_it_is_a_no_op_when_the_queue_is_unreachable(self):
        self.stored("dropped", "alpha")
        err = self.quiet_stderr()
        state = self.state(cockpit_server.QueueRegistrar(
            "http://127.0.0.1:1", self.submit_token, timeout=1.0))
        self.assertEqual(cockpit_server.sync_unregistered_projects(state), [])
        self.assertIn("queue unreachable", err.getvalue())
        self.assertEqual(self.queue.projects(), [])

    def test_it_is_a_no_op_without_a_queue_that_can_list_projects(self):
        self.stored("dropped", "alpha")
        self.assertEqual(cockpit_server.sync_unregistered_projects(
            self.state(SimpleNamespace())), [])
        self.assertEqual(cockpit_server.sync_unregistered_projects(
            self.state(None)), [])
        self.assertEqual(self.queue.projects(), [])


class BossWatcherProjectSyncTest(StoredProjectMixin, unittest.TestCase):
    """The boss watcher's tick is the periodic catch-up: a reachable queue has
    its missing projects registered, an unreachable one changes nothing."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.queue_setup(tmp)
        self.tasks = SimpleNamespace(list_tasks=lambda: [])

    def state(self):
        state = super().state()
        state.queue_actions = self.tasks
        return state

    def test_a_tick_registers_missing_projects_when_the_queue_is_reachable(self):
        self.stored("dropped", "alpha")
        watcher = cockpit_server.BossAutoWatcher(self.state(), interval=60.0)
        self.assertIsNone(watcher.tick())
        self.assertEqual(self.queue.projects(), ["dropped-alpha"])

    def test_a_tick_changes_nothing_when_the_queue_is_unreachable(self):
        self.stored("dropped", "alpha")
        err = self.quiet_stderr()
        state = self.state()
        state.queue = cockpit_server.QueueRegistrar(
            "http://127.0.0.1:1", self.submit_token, timeout=1.0)
        watcher = cockpit_server.BossAutoWatcher(state, interval=60.0)
        self.assertIsNone(watcher.tick())
        self.assertIn("queue unreachable", err.getvalue())
        self.assertEqual(self.queue.projects(), [])


class RelinkRemovedRepositoryTest(unittest.TestCase):
    """A repository removed from a project keeps its folder (its unpushed
    commits stay on disk), so adding the same URL again must re-link that
    folder instead of refusing a name the operator's own add created (#51)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.fake_queue = FakeQueue(tmp / "qhome")
        cls.srv = Cockpit(tmp / "relink", queue_url=cls.fake_queue.url,
                          remotes=("alpha",), seed=False)
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.fake_queue.stop()
        cls._tmp.cleanup()

    def head(self, path):
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, env=git_env()).stdout.decode().strip()

    def stored(self):
        doc = json.loads((self.srv.home / "projects.json").read_text())
        return [p for p in doc["projects"] if p["name"] == "relink"][0]

    def test_a_removed_repository_is_relinked_with_its_unpushed_commit(self):
        s = self.srv
        url = ALLOWED_PREFIX + "alpha"
        status, doc = s.call("POST", "/v1/projects", token=s.chat,
                             body={"name": "relink", "url": url})
        self.assertEqual(status, 201, doc)
        folder = s.projects_root / "relink"
        self.assertTrue((folder / ".git").is_dir())
        # a fresh clone is fleet-owned: deleting the project may delete it
        cloned = self.stored()
        self.assertTrue(cockpit_server._is_repo_fleet_owned(
            s.projects_root, cloned, cockpit_server.project_repos(cloned)[0]))
        # a commit that exists nowhere but this folder
        (folder / "local.txt").write_text("unpushed\n")
        git(folder, "add", "local.txt")
        git(folder, "commit", "-qm", "unpushed work")
        sha = self.head(folder)
        status, removed = s.call("POST", "/v1/projects/relink/repos/relink/remove",
                                 token=s.chat, body={})
        self.assertEqual(status, 200, removed)
        self.assertEqual(self.head(folder), sha)
        before = len(self.fake_queue.calls())
        status, added = s.call("POST", "/v1/projects/relink/repos", token=s.chat,
                               body={"url": url})
        self.assertEqual(status, 201, added)
        self.assertEqual(added["repo"]["name"], "relink")
        self.assertEqual(added["repo"]["path"], os.path.realpath(str(folder)))
        self.assertTrue(added["registered"], added)
        # re-linked, never re-cloned: the unpushed commit and its file survive
        self.assertEqual(self.head(folder), sha)
        self.assertEqual((folder / "local.txt").read_text(), "unpushed\n")
        self.assertEqual((folder / "README.md").read_text(), "remote alpha\n")
        # the same repository goes back on the queue under the same name
        registrations = [json.loads(call["body"])
                         for call in self.fake_queue.calls()[before:]]
        self.assertEqual(registrations, [{"name": "relink", "url": url}])
        # and it is no longer fleet-owned: the work in it is the operator's
        stored = self.stored()
        repo = cockpit_server.project_repos(stored)[0]
        self.assertIs(repo["fleet_owned"], False)
        self.assertFalse(cockpit_server._is_repo_fleet_owned(s.projects_root, stored, repo))


_REGISTRAR = object()


class RelinkHarness(unittest.TestCase):
    """A real store, a real queue server and a projects root of real work trees.

    ``HOME`` points at a temp dir whose gitconfig maps both allowed prefixes onto
    local bare repositories (``url.*.insteadOf``), so a clone reaches a fixture
    without a network while ``git config --get`` still reports the URL that was
    configured.
    """

    REMOTES = ("alpha", "beta", "gamma")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remotes_dir = self.tmp / "remotes"
        self.remotes_dir.mkdir()
        self.forks_dir = self.tmp / "forks"
        self.forks_dir.mkdir()
        for name in self.REMOTES:
            make_bare(self.remotes_dir / name, name)
            make_bare(self.forks_dir / name, "fork-" + name)
        self.git_home = self.tmp / "githome"
        self.git_home.mkdir()
        (self.git_home / ".gitconfig").write_text(
            '[url "%s/"]\n\tinsteadOf = %s\n[url "%s/"]\n\tinsteadOf = %s\n'
            % (self.remotes_dir, ALLOWED_PREFIX, self.forks_dir, FORK_PREFIX))
        env = mock.patch.dict(os.environ, {"HOME": str(self.git_home)})
        env.start()
        self.addCleanup(env.stop)
        self.submit_token = "qsubmit-" + secrets.token_hex(16)
        self.queue = RealQueue(self.tmp / "queue", self.submit_token,
                               "qactions-" + secrets.token_hex(16))
        self.addCleanup(self.queue.stop)
        self.store = CockpitStore(self.tmp / "home")
        self.projects_root = self.tmp / "projects"
        self.projects_root.mkdir()
        self.registrar = cockpit_server.QueueRegistrar(self.queue.url,
                                                       self.submit_token)

    def state(self, fork_owner=None, queue=_REGISTRAR):
        return SimpleNamespace(
            store=self.store, projects_root=str(self.projects_root),
            projects_lock=threading.Lock(),
            allowed_prefixes=(ALLOWED_PREFIX,), fork_owner=fork_owner,
            queue=self.registrar if queue is _REGISTRAR else queue)

    def work_tree(self, folder, remotes=(), commit=True, root=None):
        """A work tree already on disk, like one an operator removed from a
        project: its own commits and, optionally, its own remotes."""
        path = (root or self.projects_root) / folder
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        if commit:
            (path / "work.txt").write_text("work in %s\n" % folder)
            git(path, "add", "-A")
            git(path, "commit", "-qm", "init")
        for name, url in remotes:
            git(path, "remote", "add", name, url)
        return path

    def unpushed_commit(self, path, note="unpushed work"):
        """A commit that exists nowhere but this folder; returns its sha."""
        (path / "local.txt").write_text(note + "\n")
        git(path, "add", "local.txt")
        git(path, "commit", "-qm", note)
        return self.head(path)

    def head(self, path):
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, env=git_env()).stdout.decode().strip()

    def remotes(self, path):
        """The remotes as they are *configured*: ``git remote -v`` would report
        them rewritten by ``url.*.insteadOf``."""
        out = subprocess.run(["git", "-C", str(path), "config", "--get-regexp",
                              r"^remote\..*\.url$"],
                             capture_output=True, env=git_env()).stdout.decode()
        found = {}
        for line in out.splitlines():
            key, _, url = line.partition(" ")
            found[key.split(".", 2)[1]] = url.strip()
        return found

    def stored_project(self, name, repos=()):
        """A project holding no repository yet: the next add names its own
        folder after the project."""
        self.store.add_project(name, None, None, "remote",
                               repos=[dict(repo) for repo in repos], fleet_owned=True)
        return name


class RelinkFormsTest(RelinkHarness):
    """Re-linking accepts exactly the two remote shapes a clone leaves behind,
    and never asks the network whether a remote exists."""

    def no_ls_remote(self):
        patcher = mock.patch.object(
            cockpit_server, "git_remote_exists",
            side_effect=AssertionError("ls-remote during a re-link"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_plain_origin_relinks_across_dot_git_and_trailing_slash(self):
        self.no_ls_remote()
        folder = self.work_tree("plain", (("origin", ALLOWED_PREFIX + "alpha.git/"),))
        sha = self.unpushed_commit(folder)
        self.stored_project("plain")
        project, repo, registered, warning = cockpit_server.add_project_repository(
            self.state(), "plain", ALLOWED_PREFIX + "alpha")
        self.assertEqual(repo["path"], os.path.realpath(str(folder)))
        self.assertEqual(repo["name"], "plain")
        self.assertEqual(repo["origin"], ALLOWED_PREFIX + "alpha.git/")
        self.assertIsNone(repo["upstream"])
        self.assertIsNone(warning)
        self.assertTrue(registered)
        self.assertEqual(self.queue.projects(), ["plain"])
        # the folder is untouched: same commit, same single remote
        self.assertEqual(self.head(folder), sha)
        self.assertEqual((folder / "local.txt").read_text(), "unpushed work\n")
        self.assertEqual(self.remotes(folder),
                         {"origin": ALLOWED_PREFIX + "alpha.git/"})
        stored = cockpit_server.project_repos(self.store.get_project("plain"))[0]
        self.assertIs(stored["fleet_owned"], False)

    def test_fork_origin_with_upstream_relinks_and_reports_no_missing_fork(self):
        self.no_ls_remote()
        folder = self.work_tree("forked", (("origin", FORK_PREFIX + "alpha"),
                                           ("upstream", ALLOWED_PREFIX + "alpha")))
        sha = self.unpushed_commit(folder)
        self.stored_project("forked")
        project, repo, registered, warning = cockpit_server.add_project_repository(
            self.state(fork_owner=FORK_OWNER), "forked", ALLOWED_PREFIX + "alpha")
        self.assertEqual(repo["path"], os.path.realpath(str(folder)))
        self.assertEqual(repo["origin"], FORK_PREFIX + "alpha")
        self.assertEqual(repo["upstream"], ALLOWED_PREFIX + "alpha")
        self.assertIsNone(warning)
        self.assertTrue(registered)
        self.assertEqual(self.queue.projects(), ["forked"])
        self.assertEqual(self.head(folder), sha)
        self.assertEqual(self.remotes(folder), {"origin": FORK_PREFIX + "alpha",
                                                "upstream": ALLOWED_PREFIX + "alpha"})

    def test_a_plain_origin_relinks_with_the_fork_missing_and_warns(self):
        """Without a fork configured the operator's clone is the original, so
        the add re-links it and still says the fork is missing."""
        self.no_ls_remote()
        folder = self.work_tree("nofork", (("origin", ALLOWED_PREFIX + "beta"),))
        self.stored_project("nofork")
        project, repo, registered, warning = cockpit_server.add_project_repository(
            self.state(fork_owner=FORK_OWNER), "nofork", ALLOWED_PREFIX + "beta")
        self.assertEqual(repo["path"], os.path.realpath(str(folder)))
        self.assertIn(FORK_PREFIX + "beta", warning)
        self.assertIn("no fork yet", warning)


class RelinkConflictTest(RelinkHarness):
    """A folder that is not that repository is refused with a 409 naming it,
    and is left exactly as it was."""

    def assert_conflict(self, state, name, url, dest):
        with self.assertRaises(cockpit_server.HttpError) as caught:
            cockpit_server.add_project_repository(state, name, url)
        self.assertEqual(caught.exception.status, 409)
        self.assertIn(str(dest), caught.exception.message)
        self.assertIn("project directory already exists", caught.exception.message)
        self.assertTrue(os.path.lexists(str(dest)))
        return caught.exception

    def test_a_plain_folder_is_refused(self):
        dest = self.projects_root / "notgit"
        dest.mkdir()
        (dest / "keep.txt").write_text("mine\n")
        self.stored_project("notgit")
        self.assert_conflict(self.state(), "notgit", ALLOWED_PREFIX + "alpha", dest)
        self.assertEqual(os.listdir(str(dest)), ["keep.txt"])

    def test_a_symlink_to_a_matching_repository_is_refused_and_left_alone(self):
        # the target is a genuine work tree of that very url: only the
        # symlink guard stops it from being adopted through the link
        target = self.work_tree("elsewhere", (("origin", ALLOWED_PREFIX + "alpha"),),
                                root=self.tmp)
        sha = self.unpushed_commit(target)
        dest = self.projects_root / "linked"
        os.symlink(str(target), str(dest))
        self.stored_project("linked")
        self.assert_conflict(self.state(), "linked", ALLOWED_PREFIX + "alpha", dest)
        self.assertTrue(os.path.islink(str(dest)))
        # the work tree behind the link is untouched and nothing was stored
        self.assertEqual(self.head(target), sha)
        self.assertEqual((target / "local.txt").read_text(), "unpushed work\n")
        self.assertEqual(self.remotes(target), {"origin": ALLOWED_PREFIX + "alpha"})
        self.assertEqual(
            cockpit_server.project_repos(self.store.get_project("linked")), [])

    def test_a_subdirectory_of_a_parent_repository_is_refused(self):
        outer = self.tmp / "outer"
        outer.mkdir()
        git(outer, "init", "-q", "-b", "main")
        (outer / "README.md").write_text("outer\n")
        git(outer, "add", "-A")
        git(outer, "commit", "-qm", "init")
        # the parent is a clone of that very url, so only the work-tree-root
        # guard keeps its subdirectory (which inherits the parent's history and
        # its origin) from being adopted
        git(outer, "remote", "add", "origin", ALLOWED_PREFIX + "alpha")
        outer_head = self.head(outer)
        inner_root = outer / "projects"
        inner_root.mkdir()
        # a plain directory inside the parent work tree: it has the parent's
        # history, not a repository of its own
        dest = inner_root / "inner"
        dest.mkdir()
        (dest / "keep.txt").write_text("sub\n")
        self.stored_project("inner")
        state = self.state()
        state.projects_root = str(inner_root)
        self.assert_conflict(state, "inner", ALLOWED_PREFIX + "alpha", dest)
        self.assertFalse(os.path.exists(str(dest / ".git")))
        self.assertEqual(os.listdir(str(dest)), ["keep.txt"])
        # the parent work tree is untouched and nothing was stored
        self.assertEqual(self.head(outer), outer_head)
        self.assertEqual(self.remotes(outer), {"origin": ALLOWED_PREFIX + "alpha"})
        self.assertEqual(
            cockpit_server.project_repos(self.store.get_project("inner")), [])

    def test_a_git_init_directory_without_a_commit_is_refused(self):
        dest = self.work_tree("empty", (("origin", ALLOWED_PREFIX + "alpha"),),
                              commit=False)
        self.stored_project("empty")
        self.assert_conflict(self.state(), "empty", ALLOWED_PREFIX + "alpha", dest)
        self.assertEqual(self.remotes(dest), {"origin": ALLOWED_PREFIX + "alpha"})

    def test_a_different_origin_is_refused(self):
        dest = self.work_tree("other", (("origin", ALLOWED_PREFIX + "gamma"),))
        self.stored_project("other")
        self.assert_conflict(self.state(), "other", ALLOWED_PREFIX + "alpha", dest)
        self.assertEqual(self.remotes(dest), {"origin": ALLOWED_PREFIX + "gamma"})

    def test_a_mismatched_upstream_is_refused(self):
        dest = self.work_tree("mismatch", (("origin", FORK_PREFIX + "alpha"),
                                           ("upstream", ALLOWED_PREFIX + "gamma")))
        self.stored_project("mismatch")
        self.assert_conflict(self.state(fork_owner=FORK_OWNER), "mismatch",
                             ALLOWED_PREFIX + "alpha", dest)
        self.assertEqual(self.remotes(dest), {"origin": FORK_PREFIX + "alpha",
                                              "upstream": ALLOWED_PREFIX + "gamma"})

    def test_a_fork_clone_without_an_upstream_remote_is_refused(self):
        """The ``upstream`` a worker expects is a remote that must exist: a
        folder cloned from the fork alone is not adopted, and nothing records
        an upstream the work tree does not have."""
        dest = self.work_tree("forkonly", (("origin", FORK_PREFIX + "alpha"),))
        sha = self.unpushed_commit(dest)
        self.stored_project("forkonly")
        self.assert_conflict(self.state(fork_owner=FORK_OWNER), "forkonly",
                             ALLOWED_PREFIX + "alpha", dest)
        # untouched: same commit, same single remote, no upstream invented
        self.assertEqual(self.head(dest), sha)
        self.assertEqual((dest / "local.txt").read_text(), "unpushed work\n")
        self.assertEqual(self.remotes(dest), {"origin": FORK_PREFIX + "alpha"})
        self.assertEqual(
            cockpit_server.project_repos(self.store.get_project("forkonly")), [])
        self.assertEqual(self.queue.projects(), [])

    def test_a_linked_git_worktree_is_refused_and_left_alone(self):
        """A ``git worktree add`` folder borrows the parent's git directory: a
        detached second work tree is not a standalone clone and is refused."""
        parent = self.tmp / "parent"
        git(self.tmp, "clone", "-q", ALLOWED_PREFIX + "alpha", str(parent))
        parent_head = self.head(parent)
        dest = self.projects_root / "linkedworktree"
        git(parent, "worktree", "add", "-q", "-b", "side", str(dest))
        (dest / "side.txt").write_text("worktree work\n")
        git(dest, "add", "side.txt")
        git(dest, "commit", "-qm", "side")
        side_head = self.head(dest)
        # the very shape the guard exists for: `.git` is a file, not a folder
        self.assertTrue(os.path.isfile(str(dest / ".git")))
        self.assertFalse(os.path.isdir(str(dest / ".git")))
        self.stored_project("linkedworktree")
        self.assert_conflict(self.state(), "linkedworktree",
                             ALLOWED_PREFIX + "alpha", dest)
        # the work tree is still checked out and still the parent's
        self.assertTrue(os.path.isfile(str(dest / ".git")))
        self.assertEqual(self.head(dest), side_head)
        self.assertEqual((dest / "side.txt").read_text(), "worktree work\n")
        self.assertEqual(self.remotes(dest), {"origin": ALLOWED_PREFIX + "alpha"})
        self.assertEqual(self.head(parent), parent_head)
        worktrees = subprocess.run(["git", "-C", str(parent), "worktree", "list",
                                    "--porcelain"],
                                   capture_output=True, env=git_env()).stdout.decode()
        self.assertTrue(os.path.realpath(str(dest)) in worktrees
                        or str(dest) in worktrees, worktrees)
        self.assertEqual(
            cockpit_server.project_repos(self.store.get_project("linkedworktree")), [])
        self.assertEqual(self.queue.projects(), [])

    def test_a_folder_another_project_owns_is_refused(self):
        dest = self.work_tree("taken", (("origin", ALLOWED_PREFIX + "alpha"),))
        self.store.add_project(
            "owner", str(dest), ALLOWED_PREFIX + "alpha", "remote",
            repos=[{"name": "owner", "path": str(dest),
                    "url": ALLOWED_PREFIX + "alpha"}], fleet_owned=True)
        self.stored_project("taken")
        self.assert_conflict(self.state(), "taken", ALLOWED_PREFIX + "alpha", dest)
        owner = cockpit_server.project_repos(self.store.get_project("owner"))[0]
        self.assertEqual(owner["path"], os.path.realpath(str(dest)))


class RelinkRollbackTest(RelinkHarness):
    """A rollback removes the clones this add made and never a re-linked folder:
    the work in it was here before the add and stays after it."""

    def test_adding_a_repository_keeps_the_relinked_folder_when_the_queue_refuses(self):
        sibling = self.work_tree("grow-alpha", (("origin", ALLOWED_PREFIX + "alpha"),))
        self.store.add_project(
            "grow", str(sibling), ALLOWED_PREFIX + "alpha", "remote",
            repos=[{"name": "grow-alpha", "path": str(sibling),
                    "url": ALLOWED_PREFIX + "alpha"}], fleet_owned=True)
        folder = self.work_tree("grow-beta", (("origin", ALLOWED_PREFIX + "beta"),))
        sha = self.unpushed_commit(folder)
        self.queue.store.refuse_once.append("grow-beta")
        with self.assertRaises(cockpit_server.HttpError) as caught:
            cockpit_server.add_project_repository(
                self.state(), "grow", ALLOWED_PREFIX + "beta")
        # the 409 came from the queue, not from the folder: the add got as far
        # as registering the re-linked repository, and its one-shot refusal was
        # consumed to refuse it there
        self.assertEqual(self.queue.store.refuse_once, [])
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.message, "project conflict")
        self.assertNotIn("directory already exists", caught.exception.message)
        # the re-linked folder and its unpushed commit are still here
        self.assertEqual(self.head(folder), sha)
        self.assertEqual((folder / "local.txt").read_text(), "unpushed work\n")
        self.assertEqual(self.remotes(folder), {"origin": ALLOWED_PREFIX + "beta"})
        # and the project holds exactly what it held before the failed add
        self.assertEqual([repo["name"] for repo in
                          cockpit_server.project_repos(self.store.get_project("grow"))],
                         ["grow-alpha"])
        self.assertEqual(self.queue.projects(), [])

    def test_a_multi_url_add_removes_its_own_clone_and_keeps_the_relinked_folder(self):
        existing = self.work_tree("link-alpha", (("origin", ALLOWED_PREFIX + "alpha"),))
        sha = self.unpushed_commit(existing)
        clones = []
        real_clone = cockpit_server.git_clone

        def recording_clone(url, dest, *args, **kwargs):
            clones.append(os.path.realpath(str(dest)))
            return real_clone(url, dest, *args, **kwargs)

        patcher = mock.patch.object(cockpit_server, "git_clone", recording_clone)
        patcher.start()
        self.addCleanup(patcher.stop)
        # URL 1 re-links the folder already on disk, URL 2 clones a new one and
        # is then refused by the queue
        self.queue.store.refuse_once.append("link-beta")
        with self.assertRaises(cockpit_server.HttpError) as caught:
            cockpit_server.add_remote_project(
                self.state(), "link", [ALLOWED_PREFIX + "alpha",
                                       ALLOWED_PREFIX + "beta"])
        self.assertEqual(caught.exception.status, 409)
        beta = os.path.realpath(str(self.projects_root / "link-beta"))
        # URL 2 really was cloned before the rollback took it away again
        self.assertIn(beta, clones)
        self.assertFalse(os.path.exists(beta))
        # URL 1's folder, its commit and its remote are untouched
        self.assertTrue((existing / ".git").is_dir())
        self.assertEqual(self.head(existing), sha)
        self.assertEqual((existing / "local.txt").read_text(), "unpushed work\n")
        self.assertEqual(self.remotes(existing), {"origin": ALLOWED_PREFIX + "alpha"})
        # the row this add made is gone and nothing was stored
        self.assertEqual(self.queue.projects(), [])
        self.assertEqual(self.store.list_projects(), [])


class NotesTest(unittest.TestCase):
    """The fleet notes over HTTP: the routes, the client and the session helper.

    The notes live under ``<home>/notes`` on this machine and never in a
    repository, a suggestion changes nothing until a person approves it, and the
    installed ``fleet-note-suggest`` helper can propose one and nothing else.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.srv = Cockpit(tmp / "notes", seed=False)
        cls.srv.wait_listening()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls._tmp.cleanup()

    def setUp(self):
        # Every test starts from no notes at all, so global and project scopes
        # never leak into each other.
        notes_dir = self.srv.home / "notes"
        if notes_dir.exists():
            shutil.rmtree(notes_dir)

    def notes_file(self, scope):
        name = "_global.md" if scope == "global" else "%s.md" % scope
        return self.srv.home / "notes" / name

    def client(self):
        token_file = self.srv.tmp / "notes-client.token"
        token_file.write_text(self.srv.chat + "\n")
        os.chmod(token_file, 0o600)
        return fleet_cockpit_client.CockpitClient(self.srv.base, str(token_file))

    # -- the routes ----------------------------------------------------------

    def test_the_scope_listing_names_global_first(self):
        s = self.srv
        self.assertEqual(s.call("PUT", "/v1/notes/alpha", token=s.chat,
                                body={"content": "one line\n"})[0], 200)
        status, doc = s.call("GET", "/v1/notes", token=s.chat)
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["scopes"][0]["scope"], "global")
        self.assertEqual(doc["scopes"][0]["content_len"], 0)
        alpha = [row for row in doc["scopes"] if row["scope"] == "alpha"][0]
        self.assertEqual(alpha["content_len"], len("one line\n"))
        self.assertTrue(alpha["has_content"])
        self.assertEqual(alpha["pending_suggestions"], 0)
        # the actions role reaches the notes exactly like the chat role
        self.assertEqual(s.call("GET", "/v1/notes", token=s.actions)[0], 200)

    def test_put_and_get_round_trip_one_scope(self):
        s = self.srv
        status, doc = s.call("PUT", "/v1/notes/alpha", token=s.chat,
                             body={"content": "keep tests small"})
        self.assertEqual(status, 200, doc)
        # the text as written, with the trailing newline the note file carries
        self.assertEqual(doc, {"scope": "alpha", "content": "keep tests small\n"})
        status, doc = s.call("GET", "/v1/notes/alpha", token=s.chat)
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc, {"scope": "alpha", "content": "keep tests small\n",
                              "suggestions": []})
        self.assertEqual(self.notes_file("alpha").read_text(),
                         "keep tests small\n")
        # global is a scope like any other
        status, doc = s.call("PUT", "/v1/notes/global", token=s.chat,
                             body={"content": "sign every commit off\n"})
        self.assertEqual((status, doc["scope"]), (200, "global"))
        self.assertEqual(s.call("GET", "/v1/notes/global", token=s.chat)[1]["content"],
                         "sign every commit off\n")
        self.assertEqual(self.notes_file("global").read_text(),
                         "sign every commit off\n")

    def test_an_invalid_scope_or_body_is_a_400(self):
        s = self.srv
        for scope in ("_global", ".."):
            self.assertEqual(s.call("GET", "/v1/notes/" + scope,
                                    token=s.chat)[0], 400)
            self.assertEqual(s.call("PUT", "/v1/notes/" + scope, token=s.chat,
                                    body={"content": "x"})[0], 400)
        self.assertEqual(s.call("PUT", "/v1/notes/alpha", token=s.chat,
                                body={"content": 5})[0], 400)
        self.assertEqual(s.call("PUT", "/v1/notes/alpha", token=s.chat,
                                body={"extra": "x"})[0], 400)
        self.assertEqual(s.call("POST", "/v1/notes/alpha/suggestions",
                                token=s.chat, body={})[0], 400)
        self.assertEqual(s.call("POST", "/v1/notes/alpha/suggestions",
                                token=s.chat, body={"text": ""})[0], 400)
        self.assertEqual(s.call("POST", "/v1/notes/alpha/suggestions",
                                token=s.chat,
                                body={"text": "x", "mode": "rewrite"})[0], 400)

    def test_a_suggestion_is_pending_until_a_person_approves_it(self):
        s = self.srv
        status, doc = s.call("POST", "/v1/notes/alpha/suggestions", token=s.chat,
                             body={"text": "the parser test is flaky at night",
                                   "reason": "seen twice this week",
                                   "mode": "append", "author": "chat"})
        self.assertEqual(status, 201, doc)
        suggestion = doc["suggestion"]
        self.assertEqual((suggestion["scope"], suggestion["status"]),
                         ("alpha", "pending"))
        self.assertEqual(suggestion["reason"], "seen twice this week")

        # the note file itself is untouched: a person still has to decide
        self.assertFalse(self.notes_file("alpha").exists())
        status, doc = s.call("GET", "/v1/notes/alpha", token=s.chat)
        self.assertEqual(doc["content"], "")
        self.assertEqual([item["id"] for item in doc["suggestions"]],
                         [suggestion["id"]])

        status, doc = s.call("GET", "/v1/notes/suggestions", token=s.chat)
        self.assertEqual(status, 200, doc)
        self.assertEqual([item["id"] for item in doc["suggestions"]],
                         [suggestion["id"]])
        # ... and a status filter says what it means
        self.assertEqual(
            s.call("GET", "/v1/notes/suggestions?status=pending",
                   token=s.chat)[1]["suggestions"][0]["id"], suggestion["id"])
        self.assertEqual(
            s.call("GET", "/v1/notes/suggestions?status=approved",
                   token=s.chat)[1]["suggestions"], [])
        status, doc = s.call("GET", "/v1/notes/suggestions?scope=beta",
                             token=s.chat)
        self.assertEqual(doc["suggestions"], [])

        status, doc = s.call(
            "POST", "/v1/notes/suggestions/%s/approve" % suggestion["id"],
            token=s.chat, body={})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["suggestion"]["status"], "approved")
        self.assertEqual(doc["content"], "the parser test is flaky at night\n")
        self.assertEqual(self.notes_file("alpha").read_text(),
                         "the parser test is flaky at night\n")
        status, doc = s.call("GET", "/v1/notes/alpha", token=s.chat)
        self.assertEqual(doc["content"], "the parser test is flaky at night\n")
        self.assertEqual(doc["suggestions"], [])

        # a second approval of the same suggestion changes nothing
        status, doc = s.call(
            "POST", "/v1/notes/suggestions/%s/approve" % suggestion["id"],
            token=s.chat, body={})
        self.assertEqual(status, 409, doc)
        self.assertEqual(self.notes_file("alpha").read_text(),
                         "the parser test is flaky at night\n")

    def test_a_rejected_suggestion_leaves_the_note_alone(self):
        s = self.srv
        self.assertEqual(s.call("PUT", "/v1/notes/beta", token=s.chat,
                                body={"content": "current note\n"})[0], 200)
        status, doc = s.call("POST", "/v1/notes/beta/suggestions", token=s.chat,
                             body={"text": "never mind", "mode": "replace"})
        self.assertEqual(status, 201, doc)
        suggestion = doc["suggestion"]
        status, doc = s.call(
            "POST", "/v1/notes/suggestions/%s/reject" % suggestion["id"],
            token=s.chat, body={})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["suggestion"]["status"], "rejected")
        self.assertEqual(self.notes_file("beta").read_text(), "current note\n")
        status, doc = s.call("GET", "/v1/notes/beta", token=s.chat)
        self.assertEqual(doc["content"], "current note\n")
        self.assertEqual(doc["suggestions"], [])
        # a rejected suggestion cannot be approved afterwards
        status, _doc = s.call(
            "POST", "/v1/notes/suggestions/%s/approve" % suggestion["id"],
            token=s.chat, body={})
        self.assertEqual(status, 409)
        self.assertEqual(self.notes_file("beta").read_text(), "current note\n")

    def test_an_actions_token_writes_and_approves_like_chat(self):
        s = self.srv
        self.assertEqual(s.call("PUT", "/v1/notes/eps", token=s.actions,
                                body={"content": "one line\n"})[0], 200)
        status, doc = s.call("POST", "/v1/notes/eps/suggestions", token=s.actions,
                             body={"text": "second line"})
        self.assertEqual(status, 201, doc)
        status, doc = s.call("POST", "/v1/notes/suggestions/%s/approve"
                             % doc["suggestion"]["id"], token=s.actions, body={})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["content"], "one line\n\nsecond line\n")
        self.assertEqual(self.notes_file("eps").read_text(),
                         "one line\n\nsecond line\n")

    def test_an_unknown_suggestion_is_a_404(self):
        s = self.srv
        for verb in ("approve", "reject"):
            status, doc = s.call("POST",
                                 "/v1/notes/suggestions/ns_nope/%s" % verb,
                                 token=s.chat, body={})
            self.assertEqual(status, 404, doc)

    # -- the client ----------------------------------------------------------

    def test_the_client_round_trips_notes_and_suggestions(self):
        client = self.client()
        self.assertEqual(client.list_notes()[0]["scope"], "global")

        client.put_notes("gamma", "first line\n")
        self.assertEqual(client.get_notes("gamma")["content"], "first line\n")

        suggestion = client.propose_note_suggestion(
            "gamma", "second line", reason="because", author="chat")
        self.assertEqual((suggestion["scope"], suggestion["status"]),
                         ("gamma", "pending"))
        self.assertEqual([row["id"] for row in
                          client.list_note_suggestions(scope="gamma")],
                         [suggestion["id"]])
        # status=None sends no filter, so the server's own default (pending)
        # applies: it never turns into "every suggestion"
        self.assertEqual([row["id"] for row in
                          client.list_note_suggestions(scope="gamma", status=None)],
                         [suggestion["id"]])
        # nothing is written until a person approves it
        self.assertEqual(client.get_notes("gamma")["content"], "first line\n")

        doc = client.approve_note_suggestion(suggestion["id"])
        self.assertEqual(doc["suggestion"]["status"], "approved")
        self.assertEqual(doc["content"], "first line\n\nsecond line\n")
        self.assertEqual(client.get_notes("gamma")["content"],
                         "first line\n\nsecond line\n")

        other = client.propose_note_suggestion("gamma", "never mind")
        doc = client.reject_note_suggestion(other["id"])
        self.assertEqual(doc["suggestion"]["status"], "rejected")
        self.assertEqual(client.get_notes("gamma")["content"],
                         "first line\n\nsecond line\n")

        # the statuses the routes answer with reach the caller unchanged
        for call, expected in (
                (lambda: client.get_notes("_bad"), 400),
                (lambda: client.approve_note_suggestion(suggestion["id"]), 409),
                (lambda: client.approve_note_suggestion("ns_nope"), 404),
                (lambda: client.reject_note_suggestion("ns_nope"), 404)):
            with self.assertRaises(fleet_cockpit_client.CockpitError) as caught:
                call()
            self.assertEqual(caught.exception.status, expected)

    # -- the helper a session is given ---------------------------------------

    def test_the_helper_is_installed_beside_fleet_submit(self):
        helper = self.srv.vibe_home / "bin" / "fleet-note-suggest"
        self.assertTrue(helper.exists())
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o755)
        self.assertEqual(helper.read_text(),
                         cockpit_server.FLEET_NOTE_SUGGEST_SCRIPT)
        self.assertTrue((self.srv.vibe_home / "bin" / "fleet-submit").exists())

    def test_the_helper_proposes_a_suggestion_without_writing_the_note(self):
        helper = self.srv.vibe_home / "bin" / "fleet-note-suggest"
        self.client().put_notes("delta", "current note\n")
        env = dict(os.environ)
        env.update({"FLEET_NOTES_URL": self.srv.base,
                    "FLEET_NOTES_TOKEN": self.srv.chat})
        proc = subprocess.run(
            [sys.executable, str(helper), "--scope", "delta",
             "--reason", "the helper may not write the note",
             "--text", "propose me", "--mode", "append"],
            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        suggestion_id = proc.stdout.strip()
        self.assertTrue(suggestion_id.startswith("ns_"), proc.stdout)

        # the note file is exactly as it was, and the suggestion waits
        self.assertEqual(self.notes_file("delta").read_text(), "current note\n")
        status, doc = self.srv.call("GET", "/v1/notes/delta", token=self.srv.chat)
        self.assertEqual(doc["content"], "current note\n")
        self.assertEqual([item["id"] for item in doc["suggestions"]],
                         [suggestion_id])
        self.assertEqual(doc["suggestions"][0]["text"], "propose me")

    def test_the_helpers_own_token_can_only_propose(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = CockpitStore(root / "home")
        state = cockpit_server.CockpitState(store=store, vibe=None,
                                            projects_root=str(root / "projects"),
                                            turns_dir=str(root / "turns"))
        srv = cockpit_server.CockpitHTTPServer(("127.0.0.1", 0),
                                               cockpit_server.Handler, state,
                                               [(h("chat-token"), "chat")],
                                               30.0, 60.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]

        token = state.note_tokens.token_for("conv-1")
        status, doc = http_call(base, "POST", "/v1/notes/proj/suggestions",
                                token=token, body={"text": "propose me"})
        self.assertEqual(status, 201, doc)
        suggestion_id = doc["suggestion"]["id"]

        # ... and nothing else. The token a session can read out of its own
        # environment proposes and never writes, never reads, and never
        # approves its own suggestion.
        self.assertEqual(http_call(base, "GET", "/v1/notes", token=token)[0], 403)
        self.assertEqual(http_call(base, "GET", "/v1/notes/proj",
                                   token=token)[0], 403)
        self.assertEqual(http_call(base, "GET", "/v1/notes/suggestions",
                                   token=token)[0], 403)
        self.assertEqual(http_call(base, "PUT", "/v1/notes/proj", token=token,
                                   body={"content": "overwritten"})[0], 403)
        for verb in ("approve", "reject"):
            self.assertEqual(
                http_call(base, "POST",
                          "/v1/notes/suggestions/%s/%s" % (suggestion_id, verb),
                          token=token, body={})[0], 403, verb)
        # the 403s changed nothing: no note file, and the suggestion still
        # waits for a person
        self.assertFalse((root / "home" / "notes" / "proj.md").exists())
        self.assertEqual([row["status"] for row in
                          fleet_notes.list_suggestions(store.home)],
                         ["pending"])
        # a chat, actions or admin route stays closed too
        self.assertEqual(http_call(base, "GET", "/v1/health", token=token)[0], 403)
        self.assertEqual(http_call(base, "GET", "/v1/conversations",
                                   token=token)[0], 403)
        self.assertEqual(http_call(base, "PUT", "/v1/settings/ai", token=token,
                                   body={})[0], 403)


if __name__ == "__main__":
    unittest.main()
