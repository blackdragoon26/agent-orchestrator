"""Tests for the `watch` and `export` subcommands and the client config file
of fleet_queue_cli.py, and for the polling loop in queue_watch.py (driven
with fakes, so nothing really sleeps). The queue is a local http.server on
127.0.0.1 port 0; every CLI run is a subprocess with HOME pointed at a temp
dir, so the real home directory is never touched.
Run from the repo root: python3 -m unittest -q test_queue_watch
"""
import base64
import datetime
import hashlib
import inspect
import io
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
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.getcwd())

import fleet_queue_cli
import queue_watch
from queue_client import QueueError


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True).stdout


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("repo\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return git(path, "rev-parse", "HEAD").decode().strip()


class FakeClock:
    """Injectable clock: each call returns the local time `step` seconds
    after the previous call (step 0 -> always the same time)."""

    START = 1700000000.0

    def __init__(self, step=0.0):
        self.t = self.START
        self.step = step

    def __call__(self):
        t = self.t
        self.t += self.step
        return datetime.datetime.fromtimestamp(t)

    def stamp(self):
        return datetime.datetime.fromtimestamp(self.START).strftime("%H:%M:%S")


class FakeQueue:
    """A local http.server on 127.0.0.1 port 0 speaking the few queue
    endpoints the CLI uses. Every request must carry "Authorization:
    Bearer <token>" and is recorded in .requests."""

    def __init__(self, token, echo_error=False):
        self.token = token
        self.echo_error = echo_error
        self.statuses = {}     # id -> list of status docs (GET /v1/tasks/<id> pops)
        self.export_docs = {}  # id -> (http code, doc) for GET /v1/tasks/<id>/export
        self.requests = []
        self.actions = []
        queue = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, doc):
                body = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self):
                queue.requests.append(urllib.parse.urlparse(self.path).path)
                return self.headers.get("Authorization") == "Bearer " + queue.token

            def do_GET(self):
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                path = urllib.parse.urlparse(self.path).path
                if path == "/v1/tasks":
                    self._send(200, [queue.peek(t) for t in queue.statuses])
                    return
                m = re.match(r"^/v1/tasks/([^/]+)$", path)
                if m:
                    tid = urllib.parse.unquote(m.group(1))
                    if queue.echo_error:
                        self._send(500, {"error": "boom " + queue.token})
                        return
                    doc = queue.pop_status(tid)
                    if doc is None:
                        self._send(404, {"error": "unknown task"})
                    else:
                        self._send(200, doc)
                    return
                m = re.match(r"^/v1/tasks/([^/]+)/export$", path)
                if m:
                    tid = urllib.parse.unquote(m.group(1))
                    entry = queue.export_docs.get(tid)
                    if entry is None:
                        self._send(404, {"error": "no export for task"})
                    else:
                        self._send(entry[0], entry[1])
                    return
                self._send(404, {"error": "no such path"})

            def do_POST(self):
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                path = urllib.parse.urlparse(self.path).path
                if path == "/v1/tasks":
                    doc = json.loads(raw.decode("utf-8") or "{}")
                    tid = doc.get("id") or ("auto%d" % (len(queue.statuses) + 1))
                    queue.statuses.setdefault(tid, [{"id": tid, "status": "queued",
                                                     "project": doc.get("project", "sandbox")}])
                    self._send(200, {"id": tid})
                    return
                if path == "/v1/actions":
                    queue.actions.append(json.loads(raw.decode("utf-8")))
                    self._send(200, {"ok": True})
                    return
                self._send(404, {"error": "no such path"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def pop_status(self, tid):
        seq = self.statuses.get(tid)
        if not seq:
            return None
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    def peek(self, tid):
        seq = self.statuses.get(tid)
        return seq[-1] if seq else None

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


def cli_env(home, **extra):
    """A subprocess environment with HOME at the temp dir and no FLEET_*
    variables except the ones passed in `extra`."""
    env = clean_env()
    env["HOME"] = str(home)
    for key in ("FLEET_QUEUE_URL", "FLEET_QUEUE_TOKEN", "FLEET_QUEUE_PROJECTS",
                "FLEET_CLIENT_CONFIG"):
        env.pop(key, None)
    for key, value in extra.items():
        if value is not None:
            env[key] = str(value)
    return env


def run_cli(args, env):
    return subprocess.run([sys.executable, str(ROOT / "fleet_queue_cli.py"), *args],
                          capture_output=True, text=True, timeout=60, env=env,
                          stdin=subprocess.DEVNULL)


class FleetQueueWatchTest(unittest.TestCase):
    def setUp(self):
        self._saved_env = os.environ.copy()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        # a temporary git repo plus a real binary patch that reproduces a tree
        self.repo = self.tmp / "sandbox"
        self.base = make_repo(self.repo)
        work = self.tmp / "work"
        git(self.tmp, "clone", "-q", str(self.repo), str(work))
        (work / "README.md").write_text("sandbox\nchanged\n")
        (work / "new.bin").write_bytes(bytes(range(256)))
        git(work, "add", "-A")
        self.patch = git(work, "diff", "--cached", "--binary", self.base)
        self.tree = git(work, "write-tree").decode().strip()
        self.projects = self.tmp / "projects.json"
        self.projects.write_text(json.dumps(
            {"projects": [{"name": "sandbox", "path": str(self.repo)}]}))
        self.TOKEN = "tok-LEAK-" + secrets.token_hex(16)
        self.token_file = self.home / "submit.token"
        self.token_file.write_text(self.TOKEN + "\n")
        os.chmod(self.token_file, 0o600)
        self.queue = FakeQueue(self.TOKEN)
        self.addCleanup(self.queue.stop)
        self.jsonl = self.tmp / "tasks.jsonl"
        self.jsonl.write_text(json.dumps({"id": "bat1", "task": "batch task"}) + "\n")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)

    # helpers ---------------------------------------------------------------

    def write_config(self, path, doc, mode=0o600):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc))
        os.chmod(path, mode)
        return path

    def std_config(self, name="client.json"):
        return self.write_config(self.tmp / name,
                                 {"url": self.queue.url,
                                  "token_file": str(self.token_file),
                                  "projects_file": str(self.projects)})

    def config_env(self, cfg=None, **extra):
        return cli_env(self.home, FLEET_CLIENT_CONFIG=str(cfg or self.std_config()), **extra)

    def export_doc(self, task_id, tree=None):
        return (200, {
            "task_id": task_id, "project": "sandbox",
            "base_sha": self.base, "tree_id": tree or self.tree,
            "digest": hashlib.sha256(self.patch).hexdigest(),
            "patch_b64": base64.b64encode(self.patch).decode("ascii"),
            "verdict": {"verdict": "pass", "reason": "looks good"},
            "worker_provider": "codex", "reviewer_provider": "vibe",
            "self_review": False,
        })

    # 1 -- config file: path, keys, precedence -------------------------------

    def test_1_config_file_path_keys_and_precedence(self):
        cfg = self.write_config(self.tmp / "cfg.json", {
            "url": self.queue.url,
            "token_file": "~/submit.token",  # "~" expands against HOME
            "projects_file": str(self.projects),
            "some_future_key": {"ignored": True},
        })
        self.queue.statuses["c1"] = [{"id": "c1", "status": "queued", "project": "sandbox"}]
        r = run_cli(["status", "--id", "c1"],
                    cli_env(self.home, FLEET_CLIENT_CONFIG=str(cfg)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("c1 queued", r.stdout)
        # an env var beats the config file
        r = run_cli(["status", "--id", "c1"],
                    cli_env(self.home, FLEET_CLIENT_CONFIG=str(cfg),
                            FLEET_QUEUE_URL="http://127.0.0.1:1"))
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(self.TOKEN, r.stdout + r.stderr)
        # no url anywhere: one line naming the env var and the config file
        nourl = self.write_config(self.tmp / "nourl.json", {"token_file": "~/submit.token"})
        r = run_cli(["status"], cli_env(self.home, FLEET_CLIENT_CONFIG=str(nourl)))
        self.assertEqual(r.returncode, 1)
        err = r.stderr.strip()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("FLEET_QUEUE_URL", err)
        self.assertIn(str(nourl), err)
        # the default config path is ~/.fleet-client/config.json under HOME
        default_cfg = self.write_config(self.home / ".fleet-client" / "config.json",
                                        {"url": self.queue.url,
                                         "token_file": str(self.token_file),
                                         "projects_file": str(self.projects)})
        r = run_cli(["status", "--id", "c1"], cli_env(self.home))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("c1 queued", r.stdout)

    # 2 -- config file rejections ---------------------------------------------

    def test_2_bad_config_exits_1_with_one_line_naming_the_file(self):
        bad = []
        p = self.tmp / "loose.json"
        p.write_text(json.dumps({"url": self.queue.url}))
        os.chmod(p, 0o644)  # group/other access
        bad.append(p)
        p = self.tmp / "notjson.json"
        p.write_text("{oops")
        os.chmod(p, 0o600)
        bad.append(p)
        p = self.tmp / "empty.json"
        p.write_text("")
        os.chmod(p, 0o600)
        bad.append(p)
        p = self.tmp / "array.json"
        p.write_text("[1, 2]")
        os.chmod(p, 0o600)
        bad.append(p)
        p = self.tmp / "nonstring.json"
        p.write_text(json.dumps({"url": self.queue.url, "token_file": 7}))
        os.chmod(p, 0o600)
        bad.append(p)
        for path in bad:
            r = run_cli(["status"], cli_env(self.home, FLEET_CLIENT_CONFIG=str(path)))
            self.assertEqual(r.returncode, 1, str(path))
            err = r.stderr.strip()
            self.assertEqual(len(err.splitlines()), 1, err)
            self.assertIn(str(path), err)
            self.assertNotIn("Traceback", r.stderr)
        # a missing config file is fine
        self.queue.statuses["c1"] = [{"id": "c1", "status": "queued", "project": "sandbox"}]
        r = run_cli(["status", "--id", "c1"],
                    cli_env(self.home, FLEET_CLIENT_CONFIG=str(self.tmp / "absent.json"),
                            FLEET_QUEUE_URL=self.queue.url,
                            FLEET_QUEUE_TOKEN=str(self.token_file)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # 3 -- existing subcommands use the config values --------------------------

    def test_3_existing_subcommands_use_config_values(self):
        cfg = self.std_config()
        env = cli_env(self.home, FLEET_CLIENT_CONFIG=str(cfg))
        r = run_cli(["submit", "--repo", str(self.repo), "--task", "do it", "--id", "s1"], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("submitted s1", r.stdout)
        r = run_cli(["submit-batch", "--repo", str(self.repo), "--file", str(self.jsonl)], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 tasks queued", r.stdout)
        r = run_cli(["status", "--id", "s1"], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("s1 queued", r.stdout)
        r = run_cli(["cancel", "--id", "s1"], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cancelled s1", r.stdout)
        self.assertEqual(self.queue.actions[-1], {"action": "cancel", "task_id": "s1"})
        r = run_cli(["requeue", "--id", "s1"], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("requeued s1", r.stdout)
        # with the env vars set, behavior is unchanged (env wins over config)
        r = run_cli(["status", "--id", "s1"],
                    cli_env(self.home, FLEET_CLIENT_CONFIG=str(cfg),
                            FLEET_QUEUE_URL=self.queue.url,
                            FLEET_QUEUE_TOKEN=str(self.token_file),
                            FLEET_QUEUE_PROJECTS=str(self.projects)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("s1", r.stdout)

    # 4 -- watch output ---------------------------------------------------------

    def test_4_watch_prints_first_poll_and_changes_only(self):
        docs = [{"id": "w", "status": s} for s in ("queued", "queued", "running", "ready")]
        polls = []

        def get_status(tid):
            polls.append(tid)
            return docs.pop(0) if len(docs) > 1 else docs[0]

        sleeps = []
        out = io.StringIO()
        clock = FakeClock()
        with redirect_stderr(io.StringIO()):
            code = queue_watch.watch(get_status, "w", 7, 0, out, sleeps.append, clock)
        self.assertEqual(code, 0)
        stamp = clock.stamp()
        self.assertEqual(out.getvalue().splitlines(),
                         ["%s w queued" % stamp, "%s w running" % stamp, "%s w ready" % stamp])
        self.assertEqual(sleeps, [7, 7, 7])
        self.assertEqual(polls, ["w"] * 4)
        # CLI: a task that is ready on the first poll -> one line, exit 0
        self.queue.statuses["w1"] = [{"id": "w1", "status": "ready", "project": "sandbox"}]
        r = run_cli(["watch", "--id", "w1"], self.config_env())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        self.assertRegex(r.stdout.strip(), r"^\d{2}:\d{2}:\d{2} w1 ready$")
        # flag defaults: interval 20 (minimum 1), timeout 0 = never
        ns = fleet_queue_cli.build_parser().parse_args(["watch", "--id", "x"])
        self.assertEqual(ns.interval, 20)
        self.assertEqual(ns.timeout, 0)
        r = run_cli(["watch", "--id", "w1", "--interval", "0"], self.config_env())
        self.assertNotEqual(r.returncode, 0)
        r = run_cli(["watch", "--id", "w1", "--interval", "0.5"], self.config_env())
        self.assertNotEqual(r.returncode, 0)

    # 5 -- watch exit codes -------------------------------------------------------

    def test_5_watch_exit_codes(self):
        def drive(seq, timeout=0, step=0.0):
            items = list(seq)

            def get_status(tid):
                item = items.pop(0) if len(items) > 1 else items[0]
                if isinstance(item, BaseException):
                    raise item
                return item

            out, err = io.StringIO(), io.StringIO()
            with redirect_stderr(err):
                code = queue_watch.watch(get_status, "t", 1, timeout, out,
                                         lambda seconds: None, FakeClock(step))
            return code, out.getvalue(), err.getvalue()

        code, out, _ = drive([{"status": "ready"}])
        self.assertEqual(code, 0)
        for status in ("escalated", "rejected", "cancelled"):
            code, out, _ = drive([{"status": status}])
            self.assertEqual(code, 2)
            self.assertEqual(len(out.splitlines()), 1)
            self.assertTrue(out.splitlines()[0].endswith(" t " + status), out)
        # unknown task: 404 ends the loop at once with exit 1
        calls = []

        def get404(tid):
            calls.append(tid)
            raise QueueError(404, "unknown task")

        with redirect_stderr(io.StringIO()):
            code = queue_watch.watch(get404, "t", 1, 0, io.StringIO(),
                                     lambda seconds: None, FakeClock())
        self.assertEqual(code, 1)
        self.assertEqual(calls, ["t"])
        # timeout: exit 3 and one "timeout" line after the first status line
        code, out, _ = drive([{"status": "queued"}] * 50, timeout=10, step=3.0)
        self.assertEqual(code, 3)
        self.assertEqual(out.splitlines()[-1], "timeout")
        self.assertEqual(len(out.splitlines()), 2)
        # CLI: unknown task exits 1 immediately, printing nothing
        r = run_cli(["watch", "--id", "ghost"], self.config_env())
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")

    # 6 -- watch transient failures ----------------------------------------------

    def test_6_transient_failures_stderr_lines_and_reset(self):
        def drive(seq):
            items = list(seq)

            def get_status(tid):
                item = items.pop(0) if len(items) > 1 else items[0]
                if isinstance(item, BaseException):
                    raise item
                return item

            out, err = io.StringIO(), io.StringIO()
            sleeps = []
            with redirect_stderr(err):
                code = queue_watch.watch(get_status, "t", 5, 0, out, sleeps.append, FakeClock())
            return code, out.getvalue(), err.getvalue(), sleeps

        # 5 consecutive failures -> exit 1, one stderr line each, no status output
        seq = [QueueError(500, "server boom"), OSError("connection reset"),
               QueueError(0, "no answer"), QueueError(502, "bad gateway"),
               QueueError(503, "unavailable"), {"status": "ready"}]
        code, out, err, sleeps = drive(seq)
        self.assertEqual(code, 1)
        self.assertEqual(len(err.splitlines()), 5)
        self.assertEqual(out, "")
        self.assertEqual(len(sleeps), 4)
        self.assertNotIn(self.TOKEN, err)
        # a success resets the count: 4 failures, success, 4 failures, ready
        seq = ([QueueError(500, "x")] * 4 + [{"status": "queued"}]
               + [QueueError(500, "x")] * 4 + [{"status": "ready"}])
        code, out, err, sleeps = drive(seq)
        self.assertEqual(code, 0)
        self.assertEqual(len(err.splitlines()), 8)
        self.assertEqual(len(out.splitlines()), 2)  # queued, then ready
        self.assertEqual(len(sleeps), 9)

    # 7 -- queue_watch module contract ---------------------------------------------

    def test_7_watch_signature_and_injectable_fakes(self):
        params = list(inspect.signature(queue_watch.watch).parameters)
        self.assertEqual(params,
                         ["get_status", "task_id", "interval", "timeout", "out", "sleep", "clock"])
        sleeps = []
        out = io.StringIO()
        before = time.monotonic()
        code = queue_watch.watch(lambda tid: {"status": "ready"}, "k", 30, 0,
                                 out, sleeps.append, FakeClock())
        elapsed = time.monotonic() - before
        self.assertIsInstance(code, int)
        self.assertEqual(code, 0)
        self.assertEqual(sleeps, [])  # terminal on the first poll: never sleeps
        self.assertLess(elapsed, 1)   # the fake sleep: no real waiting
        self.assertRegex(out.getvalue().strip(), r"^\d{2}:\d{2}:\d{2} k ready$")

    # 8 -- export ------------------------------------------------------------------

    def test_8_export_runs_queue_export_with_resolved_config(self):
        self.queue.statuses["e1"] = [{"id": "e1", "status": "ready", "project": "sandbox"}]
        self.queue.export_docs["e1"] = self.export_doc("e1")
        env = self.config_env()
        out_dir = self.tmp / "out8"
        r = run_cli(["export", "--id", "e1", "--out", str(out_dir)], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(p.name for p in out_dir.iterdir()), ["APPLY.md", "change.patch"])
        self.assertEqual((out_dir / "change.patch").read_bytes(), self.patch)
        self.assertIn("/v1/tasks/e1", self.queue.requests)        # status call for the project
        self.assertIn("/v1/tasks/e1/export", self.queue.requests)  # queue_export's fetch
        # default --out is ~/fleet-out/ID
        r = run_cli(["export", "--id", "e1"], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.home / "fleet-out" / "e1" / "change.patch").exists())
        # queue_export's own exit code is returned (404 on export -> 1, nothing written)
        self.queue.statuses["e2"] = [{"id": "e2", "status": "queued", "project": "sandbox"}]
        self.queue.export_docs["e2"] = (404, {"error": "no export"})
        out2 = self.tmp / "out8b"
        r = run_cli(["export", "--id", "e2", "--out", str(out2)], env)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(out2.exists())

    # 9 -- export --repo default ------------------------------------------------------

    def test_9_export_repo_defaults_to_projects_entry_of_task_project(self):
        env = self.config_env()
        # project "sandbox" has a projects entry, so the tree IS checked: a
        # wrong tree_id makes queue_export fail (exit 1, nothing written)
        self.queue.statuses["r1"] = [{"id": "r1", "status": "ready", "project": "sandbox"}]
        self.queue.export_docs["r1"] = self.export_doc("r1", tree="f" * 40)
        out = self.tmp / "o9a"
        r = run_cli(["export", "--id", "r1", "--out", str(out)], env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(out.exists())
        # an explicit --repo wins over the projects file (same failing check)
        r = run_cli(["export", "--id", "r1", "--repo", str(self.repo), "--out", str(out)], env)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(out.exists())
        # project "ghost" has no entry: export runs without --repo and says so
        self.queue.statuses["r2"] = [{"id": "r2", "status": "ready", "project": "ghost"}]
        self.queue.export_docs["r2"] = self.export_doc("r2")
        out2 = self.tmp / "o9b"
        r = run_cli(["export", "--id", "r2", "--out", str(out2)], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no local repo for project ghost: tree not checked", r.stdout.splitlines())
        self.assertTrue((out2 / "change.patch").exists())

    # 10 -- export --out guard ---------------------------------------------------------

    def test_10_export_refuses_nonempty_out_without_contacting_queue(self):
        self.queue.statuses["g1"] = [{"id": "g1", "status": "ready", "project": "sandbox"}]
        self.queue.export_docs["g1"] = self.export_doc("g1")
        env = self.config_env()
        full = self.tmp / "full"
        full.mkdir()
        (full / "keep.txt").write_text("keep")
        before = list(self.queue.requests)
        r = run_cli(["export", "--id", "g1", "--out", str(full)], env)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertEqual(sorted(p.name for p in full.iterdir()), ["keep.txt"])
        self.assertEqual(self.queue.requests, before)  # the queue was not contacted
        # an existing regular file is refused too
        afile = self.tmp / "afile"
        afile.write_text("x")
        r = run_cli(["export", "--id", "g1", "--out", str(afile)], env)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(afile.read_text(), "x")
        # an existing empty directory is fine
        empty = self.tmp / "empty"
        empty.mkdir()
        r = run_cli(["export", "--id", "g1", "--out", str(empty)], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((empty / "change.patch").exists())

    # 11 -- the token never leaks --------------------------------------------------------

    def test_11_token_never_in_stdout_stderr_or_exceptions(self):
        env = self.config_env()
        self.queue.statuses["w1"] = [{"id": "w1", "status": "ready", "project": "sandbox"}]
        self.queue.export_docs["w1"] = self.export_doc("w1")
        runs = [
            (["submit", "--repo", str(self.repo), "--task", "leak check", "--id", "sub1"], 0),
            (["submit-batch", "--repo", str(self.repo), "--file", str(self.jsonl)], 0),
            (["status", "--id", "w1"], 0),
            (["status", "--id", "ghost"], 1),  # 404 error line
            (["cancel", "--id", "w1"], 0),
            (["requeue", "--id", "w1"], 0),
            (["watch", "--id", "w1"], 0),
            (["watch", "--id", "ghost"], 1),
            (["export", "--id", "w1", "--out", str(self.tmp / "o11")], 0),
        ]
        for args, expected in runs:
            r = run_cli(args, env)
            self.assertEqual(r.returncode, expected, args[0] + ": " + r.stdout + r.stderr)
            self.assertNotIn(self.TOKEN, r.stdout, args[0])
            self.assertNotIn(self.TOKEN, r.stderr, args[0])
        # the token really was sent (the fake queue demands it), and a 500
        # whose error body echoes it still never reaches stderr in-process
        echo = FakeQueue(self.TOKEN, echo_error=True)
        self.addCleanup(echo.stop)
        os.environ["HOME"] = str(self.home)
        os.environ["FLEET_QUEUE_URL"] = echo.url
        os.environ["FLEET_QUEUE_TOKEN"] = str(self.token_file)
        os.environ["FLEET_QUEUE_PROJECTS"] = str(self.projects)
        os.environ.pop("FLEET_CLIENT_CONFIG", None)
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            code = fleet_queue_cli.main(["status", "--id", "x"])
        self.assertEqual(code, 1)
        self.assertNotIn(self.TOKEN, buf_out.getvalue())
        self.assertNotIn(self.TOKEN, buf_err.getvalue())
        self.assertIn("<redacted>", buf_err.getvalue())


if __name__ == "__main__":
    unittest.main()
