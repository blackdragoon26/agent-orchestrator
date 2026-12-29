"""Behavioral acceptance test: runner.py, the pull-based fleet runner.
Run from the repo root: python3 -m unittest -v test_runner
"""
import base64
import builtins
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fleet_gpu_linux
import fleet_notes
import fleet_testenv
import runner
from queue_store import QueueStore

ROOT = Path(os.getcwd())
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie is dead for our purposes
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


class Base(unittest.TestCase):
    LEASE = 60

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.home = self.tmp / "runner-home"
        self.mark = self.tmp / "adapter-ran"
        # the sandbox project
        self.repo = self.tmp / "sandbox"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("sandbox\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.base = git(self.repo, "rev-parse", "HEAD")
        # a project inside an excluded tree
        self.forbidden = self.tmp / "forbidden"
        secret = self.forbidden / "secret"
        secret.mkdir(parents=True)
        git(secret, "init", "-q", "-b", "main")
        (secret / "a.txt").write_text("x\n")
        git(secret, "add", "-A")
        git(secret, "commit", "-qm", "init")
        self.secret_base = git(secret, "rev-parse", "HEAD")
        (self.tmp / "excl.json").write_text(json.dumps({"paths": [str(self.forbidden)], "processes": []}))
        (self.tmp / "projects.json").write_text(json.dumps({"projects": [
            {"name": "sandbox", "path": str(self.repo)},
            {"name": "secret", "path": str(secret)},
        ]}))
        self.adapter = self.tmp / "adapter.sh"
        self.set_adapter("touch EDITED.txt")
        self.env = fleet_testenv.guard(self.tmp, workers=[
            {"name": "codex", "enabled": True, "drain": True, "worker": str(self.adapter)},
            {"name": "vibe", "enabled": True, "fallback": True, "worker": str(self.adapter)},
        ])
        self.env["FLEET_EXCLUSIONS"] = str(self.tmp / "excl.json")
        self.env["FLEET_COOLDOWN"] = "600"
        for k in list(self.env):
            if k.lower().endswith("_proxy"):
                del self.env[k]
        self.token = "tok-vm-" + secrets.token_hex(16)
        self.token_file = self.tmp / "runner.token"
        self.token_file.write_text(self.token + "\n")
        os.chmod(self.token_file, 0o600)

    def set_adapter(self, body):
        self.adapter.write_text(
            "#!/usr/bin/env bash\nset -u\n"
            f'echo "$1" >> "{self.mark}"\ncd "$1"\n' + body + "\n")
        self.adapter.chmod(0o755)

    def runner_argv(self, url, providers="codex", extra=(), token_file=None):
        return [sys.executable, str(ROOT / "runner.py"), "--queue", url,
                "--token-file", str(token_file or self.token_file), "--providers", providers,
                "--projects", str(self.tmp / "projects.json"), "--home", str(self.home), *extra]

    def run_once(self, url, providers="codex", extra=(), timeout=120, token_file=None):
        return subprocess.run(self.runner_argv(url, providers, ["--once", *extra], token_file=token_file),
                              env=self.env, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)

    def adapter_runs(self):
        return self.mark.read_text().split() if self.mark.exists() else []


class WithQueue(Base):
    """The runner against a real queue_server subprocess.

    A subclass that sets ``SERVER_ARGS`` in its own setUp (before calling
    super()) passes those extra flags to that server.
    """

    SERVER_ARGS = ()

    def setUp(self):
        super().setUp()
        self.SUB = "tok-sub-" + secrets.token_hex(16)
        self.OTHER = "tok-vivo-" + secrets.token_hex(16)
        self.REVIEWER = "tok-mac-" + secrets.token_hex(16)
        self.reviewer_token_file = self.tmp / "reviewer.token"
        self.reviewer_token_file.write_text(self.REVIEWER + "\n")
        os.chmod(self.reviewer_token_file, 0o600)
        qtmp = self.tmp / "queue"
        qtmp.mkdir()
        tokens = qtmp / "tokens.json"
        tokens.write_text(json.dumps({"submit": [h(self.SUB)], "actions": [],
                                      "runners": {"vm": h(self.token), "vivobook": h(self.OTHER),
                                                  "mac": h(self.REVIEWER)}}))
        os.chmod(tokens, 0o600)
        out = qtmp / "out"
        self.qhome = qtmp / "home"
        self.server = subprocess.Popen(
            [sys.executable, str(ROOT / "queue_server.py"), "--host", "127.0.0.1", "--port", "0",
             "--home", str(self.qhome), "--tokens", str(tokens), "--lease-seconds", str(self.LEASE),
             *self.SERVER_ARGS],
            stdout=out.open("w"), stderr=(qtmp / "err").open("w"), stdin=subprocess.DEVNULL, env=self.env)
        self.addCleanup(self._stop)
        deadline = time.time() + 15
        while time.time() < deadline:
            m = re.search(r"listening on (http://127\.0\.0\.1:\d+)", out.read_text())
            if m:
                self.url = m.group(1)
                break
            time.sleep(0.05)
        else:
            self.fail("queue server did not start")

    def _stop(self):
        self.server.terminate()
        self.server.wait(10)

    def call(self, method, path, token, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with _OPENER.open(req, timeout=30) as r:
                text = r.read().decode()
                return r.status, (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            return e.code, None

    def submit(self, task_id="x", project="sandbox", base=None, **extra):
        body = {"id": task_id, "project": project, "base_sha": base or self.base, "task": "make the edit"}
        body.update(extra)
        code, _ = self.call("POST", "/v1/tasks", self.SUB, body)
        self.assertEqual(code, 201)

    def store(self):
        return QueueStore(str(self.qhome / "queue.db"))


class HappyPathTest(WithQueue):
    def test_patch_reaches_queue_and_reproduces_tree(self):
        self.set_adapter('cp "$2" PROMPT.txt\ngit rev-parse HEAD > BASE.txt\nprintf "new\\n" >> README.md')
        (self.repo / "later.txt").write_text("after base\n")  # the runner must use base_sha, not HEAD
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "later")
        self.submit(paths="README.md", acceptance="true")
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        task = self.store().get_task("x")
        self.assertEqual(task["status"], "review_pending")
        att = task["attempts"][0]
        self.assertEqual((att["runner"], att["exit_code"]), ("vm", 0))
        patch = self.store().get_patch("x")
        self.assertEqual(hashlib.sha256(patch).hexdigest(), att["digest"])
        check = self.tmp / "check"
        git(self.tmp, "clone", "-q", str(self.repo), str(check))
        git(check, "checkout", "-q", "--detach", self.base)
        (self.tmp / "p.patch").write_bytes(patch)
        git(check, "apply", "--index", str(self.tmp / "p.patch"))
        self.assertEqual(git(check, "write-tree"), att["tree_id"])
        self.assertEqual((check / "BASE.txt").read_text().strip(), self.base)
        self.assertFalse((check / "later.txt").exists())
        self.assertIn("make the edit", (check / "PROMPT.txt").read_text())
        ran = self.adapter_runs()
        self.assertEqual(len(ran), 1)
        self.assertTrue(ran[0].startswith(str(self.home / "work") + os.sep), ran[0])
        self.assertFalse(Path(ran[0]).exists())  # worktree removed
        self.assertNotIn(ran[0], git(self.repo, "worktree", "list"))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(self.run_once(self.url).returncode, 0)  # no work: exit 0

    def test_empty_queue(self):
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.adapter_runs(), [])


class OversizedResultTest(WithQueue):
    """A patch over the queue's body limit must reach a human with the real
    reason, not as "worker produced no changes" (issue #26)."""

    def test_a_patch_over_the_queue_limit_is_recorded_as_a_size_limit(self):
        # 25 MiB of random bytes: git's binary patch is ~32 MiB and the base64
        # result body ~45 MiB, over MAX_BODY but under DRAIN_CAP, so the queue
        # would answer a plain 413 on the post.
        self.set_adapter("head -c %d /dev/urandom > big.bin" % (25 * 1024 * 1024))
        self.submit(paths="big.bin")
        r = self.run_once(self.url, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("over the queue's", r.stderr)
        self.assertIn("body limit", r.stderr)
        task = self.store().get_task("x")
        self.assertEqual(task["status"], "escalated")
        self.assertIn("patch too large to upload", task["last_feedback"])
        self.assertRegex(task["last_feedback"],
                         r"\(\d+ bytes exceeded queue limit\)")
        self.assertNotIn("worker produced no changes", task["last_feedback"])
        self.assertIsNone(self.store().get_patch("x"))

    def test_a_patch_past_the_queue_drain_cap_is_recorded_as_a_size_limit(self):
        # 45 MiB of random bytes: git's binary patch is ~58 MiB and the base64
        # result body ~81 MiB, past DRAIN_CAP. The queue stops draining there,
        # answers 413 and closes with bytes still unread, so the runner would
        # normally see a reset (no status at all) and spool a file nothing can
        # ever deliver. The size has to be caught before the post.
        self.set_adapter("head -c %d /dev/urandom > big.bin" % (45 * 1024 * 1024))
        self.submit(paths="big.bin")
        r = self.run_once(self.url, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("over the queue's", r.stderr)
        self.assertIn("body limit", r.stderr)
        self.assertNotIn("spooled", r.stderr)
        task = self.store().get_task("x")
        self.assertEqual(task["status"], "escalated")
        self.assertIn("patch too large to upload", task["last_feedback"])
        self.assertRegex(task["last_feedback"],
                         r"\(\d+ bytes exceeded queue limit\)")
        self.assertNotIn("worker produced no changes", task["last_feedback"])
        self.assertIsNone(self.store().get_patch("x"))
        spool = self.home / "pending_results"
        self.assertEqual(sorted(spool.glob("*.json")) if spool.exists() else [], [])


class PendingResultFlushTest(WithQueue):
    """A spooled result the queue can never take must not poison the spool: it
    goes out as the compact size-limit report, and the newer results behind it
    are delivered in the same tick."""

    def make_runner(self):
        args = SimpleNamespace(
            queue=self.url, token=self.token, providers=["codex"], home=str(self.home),
            heartbeat=30.0, idle=30.0, pool=1, arch=None, tags=[], opt_in_tags=[],
            roles=None, auth_checks={},
            projects={"sandbox": {"path": str(self.repo), "roles": ["work", "review"],
                                  "acceptance_prefix": None}},
            projects_path=None, allowed_remotes=None,
            clone_dir=str(self.home / "clones"), _defer_auto_load=True,
            adapters={}, reviews={})
        r = runner.Runner(args)
        r.sleep = lambda _s: None
        return r

    def lease_two(self):
        leases = {}
        for _ in range(2):
            code, lease = self.call("POST", "/v1/lease", self.token,
                                    {"providers": ["codex"]})
            self.assertEqual(code, 200, lease)
            leases[lease["task_id"]] = lease["attempt_id"]
        return leases

    def test_a_spooled_result_past_the_body_limit_does_not_block_the_rest(self):
        self.submit(paths="README.md")
        self.submit("y", mode="report", paths="README.md")
        leases = self.lease_two()
        folder = self.home / "pending_results"
        folder.mkdir(parents=True)
        # Task x: a body past the queue's limit, exactly the spool file an
        # older runner left behind and can never deliver as it stands.
        huge = folder / (leases["x"] + ".json")
        huge.write_text(json.dumps({
            "path": "/v1/attempts/%s/result" % leases["x"],
            "payload": {"exit_code": 0, "patch_b64": "A" * (40 * 1024 * 1024),
                        "digest": hashlib.sha256(b"").hexdigest(), "tree_id": "",
                        "cancel_confirmed": False, "dropped_files": []}}))
        # Task y: a good, small result. It is newer, so it comes second and
        # must not wait behind the one that cannot be delivered.
        small = folder / (leases["y"] + ".json")
        small.write_text(json.dumps({
            "path": "/v1/attempts/%s/result" % leases["y"],
            "payload": {"exit_code": 0, "patch_b64": "",
                        "digest": hashlib.sha256(b"").hexdigest(), "tree_id": "",
                        "cancel_confirmed": False, "dropped_files": [],
                        "report": "wrote the report"}}))
        now = time.time()
        os.utime(huge, (now - 10, now - 10))
        err = io.StringIO()
        with redirect_stderr(err):
            self.make_runner()._flush_pending_results()
        log = err.getvalue()
        self.assertIn("over the queue's", log)
        self.assertEqual(sorted(p.name for p in folder.glob("*.json")), [])
        self.assertIn("delivered the pending result %s" % small.name, log)
        big_task = self.store().get_task("x")
        self.assertEqual(big_task["status"], "escalated")
        self.assertIn("patch too large to upload", big_task["last_feedback"])
        self.assertRegex(big_task["last_feedback"],
                         r"\(\d+ bytes exceeded queue limit\)")
        self.assertNotIn("worker produced no changes", big_task["last_feedback"])
        self.assertIsNone(self.store().get_patch("x"))
        self.assertEqual(self.store().get_task("y")["status"], "done")


class PlacementTest(WithQueue):
    def check_placement(self, task_id):
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.store().get_task(task_id)
        self.assertEqual(t["status"], "queued")
        self.assertEqual([a["status"] for a in t["attempts"]], ["placement_failed"])
        self.assertEqual(self.adapter_runs(), [])

    def test_missing_base(self):
        self.submit(base="c" * 40)
        self.check_placement("x")

    def test_unknown_project(self):
        self.submit(project="ghost")
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["attempts"], [])
        self.assertEqual(self.adapter_runs(), [])
        runners = {entry["runner"]: entry for entry in self.store().list_runners()}
        self.assertEqual(runners["vm"]["projects"], {
            "sandbox": ["work", "review"],
            "secret": ["work", "review"],
        })

    def test_excluded_project(self):
        self.submit(project="secret", base=self.secret_base)
        self.check_placement("x")
        self.assertEqual(git(self.forbidden / "secret", "worktree", "list").count("\n"), 0)


class RefusalTest(WithQueue):
    def test_symlink_into_excluded_tree_is_refused(self):
        (self.forbidden / "creds").write_text("secret\n")
        self.set_adapter(f'ln -s "{self.forbidden / "creds"}" leak')
        self.submit()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertIn("leak", t["last_feedback"])
        self.assertIsNone(self.store().get_patch("x"))

    def test_timeout_kills_process_group(self):
        pidfile = self.tmp / "child.pid"
        self.set_adapter(f'sleep 60 & echo $! > "{pidfile}"\nwait')
        self.submit(work_limit=2)
        start = time.time()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.time() - start, 30)
        t = self.store().get_task("x")
        self.assertEqual(t["attempts"][0]["exit_code"], 124)
        self.assertEqual((t["status"], t["has_checkpoint"]), ("escalated", True))
        time.sleep(0.5)
        self.assertFalse(pid_alive(int(pidfile.read_text())))

    def test_usage_limit_benches_provider(self):
        self.set_adapter('echo "You have hit your usage limit." >&2\nexit 1')
        self.submit()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["attempts"][0]["status"], "limited")
        self.assertTrue(self.store().benched("codex"))


class CrashTest(WithQueue):
    LEASE = 2

    def test_killed_runner_lease_expires(self):
        pidfile = self.tmp / "adapter.pid"
        self.set_adapter(f'echo $$ > "{pidfile}"\nsleep 30')
        self.submit()
        runner = subprocess.Popen(self.runner_argv(self.url, extra=["--once", "--heartbeat", "1"]),
                                  env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while not pidfile.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(pidfile.exists())
        time.sleep(3)  # heartbeats keep the lease alive past its 2 s
        self.assertEqual(self.store().get_task("x")["status"], "running")
        runner.kill()
        runner.wait()
        adapter_pid = int(pidfile.read_text())
        self.addCleanup(lambda: pid_alive(adapter_pid) and os.killpg(adapter_pid, signal.SIGKILL))
        time.sleep(3)
        code, lease = self.call("POST", "/v1/lease", self.OTHER, {"providers": ["codex"]})
        self.assertEqual(code, 200)
        self.assertEqual(lease["task_id"], "x")
        statuses = [a["status"] for a in self.store().get_task("x")["attempts"]]
        self.assertEqual(statuses, ["ambiguous", "launching"])


class FakeQueue:
    """A hostile queue: serves one crafted lease and records every request."""

    def __init__(self, lease):
        self.leases = list(lease) if isinstance(lease, list) else ([] if lease is None else [lease])
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                fake.requests.append((self.path, body))
                if self.path == "/v1/lease":
                    if not fake.leases:
                        self.send_response(204)
                        self.end_headers()
                        return
                    data = json.dumps(fake.leases.pop(0)).encode()
                elif self.path.endswith("/result"):
                    data = b'{"status": "review_pending"}'
                else:
                    data = b'{"cancel": false}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class HostileQueueTest(Base):
    def lease(self, **over):
        lease = {"attempt_id": "worker_" + "1" * 12, "task_id": "x", "kind": "worker",
                 "provider": "codex", "project": "sandbox", "base_sha": self.base,
                 "task": "make the edit", "paths": "", "acceptance": "", "work_limit": 60,
                 "revisions": 0, "last_feedback": None, "lease_expires": time.time() + 60}
        lease.update(over)
        return lease

    def serve(self, lease):
        q = FakeQueue(lease)
        self.addCleanup(q.close)
        return q

    def before_after(self):
        return sorted(str(p) for p in self.tmp.rglob("*") if self.home not in p.parents and p != self.home
                      and p != self.mark)

    def test_ignores_paths_from_queue(self):
        q = self.serve(self.lease(repo=str(self.forbidden / "secret"), path=str(self.forbidden),
                                  worktree=str(self.tmp / "evil"), cwd="/", home=str(self.forbidden)))
        r = self.run_once(q.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        ran = self.adapter_runs()
        self.assertEqual(len(ran), 1)
        self.assertTrue(ran[0].startswith(str(self.home / "work") + os.sep), ran[0])
        self.assertFalse((self.tmp / "evil").exists())
        self.assertEqual(git(self.forbidden / "secret", "worktree", "list").count("\n"), 0)
        results = [p for p, _ in q.requests if p.endswith("/result")]
        self.assertEqual(results, ["/v1/attempts/worker_111111111111/result"])
        sent = json.loads(dict(q.requests)[results[0]])
        self.assertTrue(sent["patch_b64"])

    def test_rejects_malformed_leases(self):
        for over in ({"attempt_id": "../../escape"}, {"attempt_id": "worker_1/../../x"},
                     {"project": "../sandbox"}, {"project": "/etc"}, {"provider": "evil"},
                     {"base_sha": "HEAD"}, {"work_limit": "60; rm -rf ~"}, {"task_id": "../x"}):
            with self.subTest(over=over):
                before = self.before_after()
                q = self.serve(self.lease(**over))
                r = self.run_once(q.url, providers="codex,vibe")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(self.adapter_runs(), [])
                self.assertEqual(self.before_after(), before)
                for path, _ in q.requests:
                    self.assertNotIn("..", path)
                    self.assertNotIn("/result", path)

    def test_never_follows_redirects(self):
        seen = []

        class Thief(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(204)
                self.end_headers()
            do_POST = do_GET

        thief = ThreadingHTTPServer(("127.0.0.1", 0), Thief)
        threading.Thread(target=thief.serve_forever, daemon=True).start()
        self.addCleanup(thief.server_close)
        self.addCleanup(thief.shutdown)
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                class Redirect(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def do_POST(self):
                        self.rfile.read(int(self.headers.get("Content-Length") or 0))
                        self.send_response(code)
                        self.send_header("Location", "http://127.0.0.1:%d/v1/lease" % thief.server_port)
                        self.send_header("Content-Length", "0")
                        self.end_headers()

                q = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
                threading.Thread(target=q.serve_forever, daemon=True).start()
                try:
                    r = self.run_once("http://127.0.0.1:%d" % q.server_port)
                finally:
                    q.shutdown()
                    q.server_close()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(seen, [])
                self.assertEqual(self.adapter_runs(), [])

    def test_token_file_must_be_private(self):
        os.chmod(self.token_file, 0o644)
        q = self.serve(self.lease())
        r = self.run_once(q.url)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(q.requests, [])
        self.assertNotIn(self.token, r.stdout + r.stderr)

    def test_token_sent_as_bearer_only(self):
        seen = []
        q = self.serve(None)
        orig = q.httpd.RequestHandlerClass.do_POST

        def spy(handler):
            seen.append((handler.path, handler.headers.get("Authorization")))
            orig(handler)
        q.httpd.RequestHandlerClass.do_POST = spy
        r = self.run_once(q.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(seen, [("/v1/lease", "Bearer " + self.token)])
        self.assertNotIn(self.token, r.stdout + r.stderr)


class HardeningTest(WithQueue):
    def test_try_again_phrase_is_a_limit(self):
        self.set_adapter('echo "Rate exceeded. Please try again in 5 minutes." >&2\nexit 1')
        self.submit()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["attempts"][0]["status"]), ("queued", "limited"))

    def test_cancel_reports_a_result(self):
        pidfile = self.tmp / "adapter.pid"
        self.set_adapter(f'echo $$ > "{pidfile}"\nsleep 30')
        self.submit()
        runner = subprocess.Popen(self.runner_argv(self.url, extra=["--once", "--heartbeat", "0.5"]),
                                  env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: runner.poll() is None and runner.kill())
        deadline = time.time() + 30
        while not pidfile.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(pidfile.exists())
        code, _ = self.call("POST", "/v1/actions", self.SUB, {"action": "cancel", "task_id": "x"})
        self.assertEqual(code, 200)
        self.assertEqual(runner.wait(timeout=20), 0)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "cancelled")
        self.assertEqual([a["status"] for a in t["attempts"]], ["cancelled"])
        time.sleep(0.5)
        self.assertFalse(pid_alive(int(pidfile.read_text())))

    def test_timeout_does_not_hang_on_escaped_child(self):
        escaped = self.tmp / "escaped.pid"
        self.set_adapter(f'setsid sleep 60 &\necho $! > "{escaped}"\nsleep 60')
        self.addCleanup(lambda: escaped.exists() and pid_alive(int(escaped.read_text()))
                        and os.kill(int(escaped.read_text()), signal.SIGKILL))
        self.submit(work_limit=2)
        start = time.time()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.time() - start, 30)
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["has_checkpoint"], t["attempts"][0]["exit_code"]),
                         ("escalated", True, 124))

    def test_relative_project_path_resolves_against_projects_file(self):
        (self.tmp / "projects.json").write_text(json.dumps({"projects": [
            {"name": "sandbox", "path": "sandbox"}]}))
        self.submit()
        r = self.run_once(self.url)  # runner cwd is the repo root, not the projects file's folder
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")


class HostileHardeningTest(Base):
    lease = HostileQueueTest.lease
    serve = HostileQueueTest.serve
    A = "worker_" + "a" * 12
    B = "worker_" + "b" * 12

    def test_forever_mode_survives_a_failing_lease(self):
        (self.home / "attempts").mkdir(parents=True)
        (self.home / "attempts" / self.A).write_text("not a directory\n")
        q = self.serve([self.lease(attempt_id=self.A), self.lease(attempt_id=self.B)])
        runner = subprocess.Popen(self.runner_argv(q.url, extra=["--idle", "0.2", "--heartbeat", "5"]),
                                  env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: runner.poll() is None and runner.kill())
        deadline = time.time() + 60
        while time.time() < deadline:
            if any(p == f"/v1/attempts/{self.B}/result" for p, _ in q.requests):
                break
            if runner.poll() is not None:
                break
            time.sleep(0.1)
        self.assertIsNone(runner.poll(), "runner died on the first lease")
        runner.kill()
        out, err = runner.communicate()
        sent = dict(q.requests)
        self.assertIn(f"/v1/attempts/{self.B}/result", sent)
        self.assertIn(f"/v1/attempts/{self.A}/placement", sent)
        self.assertIn("runner error", json.loads(sent[f"/v1/attempts/{self.A}/placement"])["reason"])
        self.assertNotIn(self.token, (out + err).decode("utf-8", "replace"))
        self.assertFalse((self.home / "work" / self.A).exists())

    def test_worktree_add_failure_is_labelled_and_existing_dir_kept(self):
        keep = self.home / "work" / self.A / "keep.txt"
        keep.parent.mkdir(parents=True)
        keep.write_text("mine\n")
        q = self.serve(self.lease(attempt_id=self.A))
        r = self.run_once(q.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.adapter_runs(), [])
        body = json.loads(dict(q.requests)[f"/v1/attempts/{self.A}/placement"])
        self.assertEqual(body, {"reason": "worktree add failed"})
        self.assertEqual(keep.read_text(), "mine\n")


class FlakyQueue:
    """A queue that can be taken away: while ``down`` is set, every result
    post is answered 503, which is what a queue out of service (or half of
    one) looks like to a runner. Leases and heartbeats still work."""

    def __init__(self, lease):
        self.leases = list(lease) if isinstance(lease, list) else ([] if lease is None else [lease])
        self.requests = []
        self.delivered = []
        self.down = True
        # While set, a result post without `refused` is answered 413: the queue
        # (or a proxy in front of it) refuses bodies the runner thought fine.
        self.too_large = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                fake.requests.append((self.path, body))
                if self.path == "/v1/lease":
                    if not fake.leases:
                        self.send_response(204)
                        self.end_headers()
                        return
                    data = json.dumps(fake.leases.pop(0)).encode()
                    self.send_response(200)
                elif self.path.endswith("/result") and fake.down:
                    data = b'{"error": "queue is down"}'
                    self.send_response(503)
                elif (self.path.endswith("/result") and fake.too_large
                      and b'"refused"' not in body):
                    data = b'{"error": "payload too large"}'
                    self.send_response(413)
                elif self.path.endswith("/result"):
                    fake.delivered.append((self.path, json.loads(body)))
                    data = b'{"status": "review_pending"}'
                    self.send_response(200)
                else:
                    data = b'{"cancel": false}'
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class LateTooLargeTest(Base):
    """A 413 the runner did not foresee -- a queue (or a proxy in front of it)
    with a lower body limit than this runner assumes -- still goes out as the
    compact size-limit report, never as silence and never to the spool."""

    def make_runner(self, url):
        self.home.mkdir(parents=True, exist_ok=True)
        args = SimpleNamespace(
            queue=url, token="tok-vm-" + "0" * 8, providers=["codex"],
            home=str(self.home), heartbeat=30.0, idle=30.0, pool=1, arch=None,
            tags=[], opt_in_tags=[], roles=None, auth_checks={}, projects={},
            projects_path=None, allowed_remotes=None,
            clone_dir=str(self.home / "clones"), _defer_auto_load=True,
            adapters={}, reviews={})
        r = runner.Runner(args)
        r.sleep = lambda _s: None
        return r

    def test_a_413_on_the_post_is_reported_as_the_size_limit(self):
        q = FlakyQueue(None)
        self.addCleanup(q.close)
        q.down = False
        q.too_large = True
        r = self.make_runner(q.url)
        attempt = "worker_" + "d" * 12
        path = "/v1/attempts/%s/result" % attempt
        err = io.StringIO()
        with redirect_stderr(err):
            status = r._deliver_attempt_report(path, {
                "exit_code": 0, "patch_b64": "AAAA",
                "digest": hashlib.sha256(b"\x00\x00\x00").hexdigest(),
                "tree_id": "", "cancel_confirmed": False, "dropped_files": []})
        log = err.getvalue()
        self.assertEqual(status, 200, log)
        self.assertIn("HTTP 413", log)
        self.assertEqual([posted for posted, _body in q.delivered], [path])
        self.assertIn("patch too large to upload",
                      q.delivered[0][1]["refused"])
        spool = self.home / "pending_results"
        self.assertEqual(sorted(spool.glob("*.json")) if spool.exists() else [], [])


class PendingResultTest(Base):
    """A finished result outlives the queue being away for a few seconds."""
    lease = HostileQueueTest.lease
    A = "worker_" + "c" * 12

    def wait_for(self, predicate, timeout=90):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def test_a_finished_result_is_spooled_and_delivered_on_a_later_tick(self):
        self.set_adapter("printf 'new\\n' >> README.md")
        q = FlakyQueue(self.lease(attempt_id=self.A))
        self.addCleanup(q.close)
        proc = subprocess.Popen(
            self.runner_argv(q.url, extra=["--idle", "0.2", "--heartbeat", "5"]),
            env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        spool = self.home / "pending_results" / (self.A + ".json")
        self.assertTrue(self.wait_for(spool.exists),
                        "the finished result was never spooled to disk")
        self.assertEqual(self.adapter_runs(), [str(self.home / "work" / self.A)])
        # The cleanup that removes the worktree must not take the spool with it.
        self.assertTrue(self.wait_for(lambda: not (self.home / "work" / self.A).exists()))
        self.assertTrue(spool.exists(), "the spool was lost with the worktree")
        self.assertEqual(oct(spool.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(spool.stat().st_mode & 0o777), "0o600")
        doc = json.loads(spool.read_text())
        self.assertEqual(doc["path"], "/v1/attempts/%s/result" % self.A)
        self.assertTrue(doc["payload"]["patch_b64"])
        self.assertEqual(q.delivered, [])
        # The queue comes back: a later tick delivers the exact same payload.
        q.down = False
        self.assertTrue(self.wait_for(lambda: q.delivered),
                        "the spooled result was never delivered")
        sent = [("/v1/attempts/%s/result" % self.A, doc["payload"])]
        self.assertEqual(q.delivered, sent)
        self.assertTrue(self.wait_for(lambda: not spool.exists()),
                        "the delivered result was not removed from the spool")
        proc.kill()
        _out, err = proc.communicate()
        self.assertIn("spooled", err.decode("utf-8", "replace"))
        self.assertIn("delivered the pending result", err.decode("utf-8", "replace"))


class WithReviewer(WithQueue):
    def setUp(self):
        super().setUp()
        self.rmark = self.tmp / "review-ran"
        self.review = self.tmp / "review.sh"
        self.set_review('echo \'{"verdict":"pass","reason":"fine"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
            {"name": "vibe", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
        ]}))

    def set_review(self, body):
        self.review.write_text("#!/usr/bin/env bash\nset -u\n"
                               f'echo "$1" >> "{self.rmark}"\ncp "$2" "{self.tmp / "review_input.json"}"\n'
                               + body + "\n")
        self.review.chmod(0o755)

    def candidate(self, acceptance="test -f EDITED.txt && echo ACC-RAN"):
        self.submit(acceptance=acceptance)
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def review_once(self, providers="vibe"):
        r = self.run_once(self.url, providers=providers, token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.store().get_task("x")


class ReviewRunnerTest(WithReviewer):
    """Task 4b: the runner serves review leases."""

    def test_pass_reviews_the_integrated_result(self):
        self.set_review('if test -f "$1/EDITED.txt"; then echo \'{"verdict":"pass","reason":"applied"}\'; '
                        'else echo \'{"verdict":"reject","reason":"not applied"}\'; fi')
        self.candidate()
        t = self.review_once()
        self.assertEqual(t["status"], "ready")
        self.assertEqual(t["attempts"][-1]["verdict"], {"verdict": "pass", "reason": "applied"})
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertEqual((spec["task"], spec["base"]), ("make the edit", self.base))
        self.assertEqual(spec["changed_files"], ["EDITED.txt"])
        self.assertEqual(spec["acceptance_result"]["code"], 0)
        self.assertIn("ACC-RAN", spec["acceptance_result"]["output_tail"])
        wt = self.rmark.read_text().split()[0]
        self.assertTrue(wt.startswith(str(self.home / "work") + os.sep), wt)
        self.assertFalse(Path(wt).exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_acceptance_failure_rejects_without_reviewer(self):
        self.candidate(acceptance="echo NOPE; exit 3")
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("queued", 1))
        self.assertIn("acceptance failed", t["last_feedback"])
        self.assertIn("NOPE", t["last_feedback"])
        self.assertFalse(self.rmark.exists())

    def test_unparseable_review_is_retry(self):
        self.set_review("echo garbage")
        self.candidate()
        t = self.review_once()
        self.assertEqual(t["status"], "review_pending")
        self.assertEqual(t["attempts"][-1]["verdict"]["verdict"], "retry")

    def test_reject_requeues_with_feedback(self):
        self.set_review('echo \'{"verdict":"reject","reason":"nope"}\'')
        self.candidate()
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"], t["last_feedback"]), ("queued", 1, "nope"))

    def reject_first_attempt(self):
        self.set_adapter("echo one > FIRST.txt; echo two > SECOND.txt; echo more >> README.md")
        self.set_review('echo \'{"verdict":"reject","reason":"fix FIRST"}\'')
        self.candidate(acceptance="")
        self.assertEqual(self.review_once()["status"], "queued")

    def redo(self):
        """Run the second worker attempt; returns the prompt it was given."""
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")
        prompts = sorted((self.home / "attempts").glob("worker_*/prompt.txt"),
                         key=lambda p: p.stat().st_mtime_ns)
        self.assertEqual(len(prompts), 2)
        return prompts[-1].read_text()

    def latest_patch(self):
        with closing(sqlite3.connect(str(self.qhome / "queue.db"))) as db:
            return bytes(db.execute("SELECT patch FROM patches ORDER BY rowid DESC "
                                    "LIMIT 1").fetchone()[0]).decode()

    def test_a_redo_continues_from_the_rejected_patch(self):
        self.reject_first_attempt()
        # the second attempt only fixes one file; the rest must still be there
        self.set_adapter("test -f SECOND.txt && echo fixed > FIRST.txt")
        prompt = self.redo()
        self.assertIn("fix FIRST", prompt)
        self.assertIn("already applied", prompt)
        patch = self.latest_patch()
        self.assertIn("+fixed", patch)
        self.assertNotIn("+one", patch)
        self.assertIn("+two", patch)   # kept from the rejected attempt
        self.assertIn("+more", patch)  # and so is its edit to a tracked file
        self.set_review('echo \'{"verdict":"pass","reason":"ok"}\'')
        self.assertEqual(self.review_once()["status"], "ready")

    def test_a_redo_can_remove_a_file_the_rejected_patch_added(self):
        self.reject_first_attempt()
        self.set_adapter("rm FIRST.txt")
        self.redo()
        self.assertNotIn("FIRST.txt", self.latest_patch())

    def test_a_redo_starts_clean_when_the_rejected_patch_is_unusable(self):
        self.reject_first_attempt()
        bad = b"diff --git a/nope b/nope\n--- a/nope\n+++ b/nope\n@@ -1 +1 @@\n-x\n+y\n"
        with closing(sqlite3.connect(str(self.qhome / "queue.db"))) as db, db:
            db.execute("UPDATE patches SET patch = ?, digest = ?",
                       (bad, hashlib.sha256(bad).hexdigest()))
        self.set_adapter("test ! -e SECOND.txt && echo fresh > THIRD.txt")
        prompt = self.redo()
        self.assertIn("fix FIRST", prompt)
        self.assertNotIn("already applied", prompt)
        self.assertIn("+fresh", self.latest_patch())

    def test_tree_mismatch_escalates_without_reviewer(self):
        self.candidate()
        with closing(sqlite3.connect(str(self.qhome / "queue.db"))) as db, db:
            db.execute("UPDATE patches SET tree_id = ?", ("e" * 40,))
        t = self.review_once()
        self.assertEqual(t["status"], "escalated")
        self.assertIn("tree", t["last_feedback"])
        self.assertFalse(self.rmark.exists())

    def test_no_self_review(self):
        self.candidate()
        t = self.review_once(providers="codex")
        self.assertEqual(t["status"], "review_pending")
        self.assertFalse(self.rmark.exists())

    def test_review_usage_limit(self):
        self.set_review('echo "usage limit reached" >&2\nexit 1')
        self.candidate()
        t = self.review_once()
        self.assertEqual((t["status"], t["attempts"][-1]["status"]), ("review_pending", "limited"))
        self.assertTrue(self.store().benched("vibe"))

    def test_runaway_guard_stop_is_recorded_as_a_guard_reason(self):
        # the adapter prints the one plain-words guard line and exits nonzero
        # without a verdict
        self.set_review('echo "stopped at runaway safety guard (2000000 tokens / 1800s)" '
                        '>&2\nexit 1')
        self.candidate()
        t = self.review_once()
        self.assertEqual(t["status"], "review_pending")
        v = t["attempts"][-1]["verdict"]
        self.assertEqual(v["verdict"], "retry")
        self.assertEqual(
            v["reason"],
            "runaway_guard: stopped at runaway safety guard (2000000 tokens / 1800s), "
            "no verdict was produced")
        self.assertFalse(self.store().benched("vibe"))  # our guard, not a usage limit

    def test_a_multi_chunk_completion_is_not_a_retry(self):
        # a chunk that stopped mid-run was continued, so chunk-stop text is in
        # the output; the verdict of the last chunk still decides
        self.set_review('echo "Stopped: token_limit"\necho \'{"verdict":"pass"}\'')
        self.candidate()
        t = self.review_once()
        self.assertEqual(t["status"], "ready")
        self.assertEqual(t["attempts"][-1]["verdict"]["verdict"], "pass")

    def test_arch_mismatch_writes_arch_pin_into_review_input(self):
        self.submit(require_arch="amd64")
        r = self.run_once(self.url, providers="codex", extra=["--arch", "amd64"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")
        r = self.run_once(self.url, providers="vibe", extra=["--arch", "arm64"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "ready")
        att = t["attempts"][-1]
        self.assertEqual((att["kind"], att["arch_mismatch"], att["require_arch"]),
                         ("review", True, "amd64"))
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertEqual(spec["arch_pin"], {"require_arch": "amd64", "runner_arch": "arm64"})

    def test_matching_arch_leaves_arch_pin_out_of_review_input(self):
        self.submit(require_arch="amd64")
        r = self.run_once(self.url, providers="codex", extra=["--arch", "amd64"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_once(self.url, providers="vibe", extra=["--arch", "amd64"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "ready")
        self.assertEqual((t["attempts"][-1]["arch_mismatch"], t["attempts"][-1]["require_arch"]),
                         (False, None))
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertNotIn("arch_pin", spec)

    def test_arch_mismatch_failing_acceptance_is_inconclusive_not_an_auto_reject(self):
        # P1-a: the reviewer's arch does not satisfy the task's require_arch, so
        # the local acceptance failure must not reject the task by itself: the
        # output still goes to the reviewer, the attempt/verdict is marked
        # acceptance_inconclusive (arch_mismatch), and the reviewer decides.
        self.submit(require_arch="amd64", acceptance="echo NOPE; exit 3")
        r = self.run_once(self.url, providers="codex", extra=["--arch", "amd64"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")
        r = self.run_once(self.url, providers="vibe", extra=["--arch", "arm64"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        # the reviewer ran and decided: no automatic reject happened
        self.assertTrue(self.rmark.exists())
        self.assertEqual(t["status"], "ready")
        self.assertNotIn("acceptance failed", t["last_feedback"])
        att = t["attempts"][-1]
        self.assertEqual((att["kind"], att["arch_mismatch"], att["tags_mismatch"]),
                         ("review", True, False))
        self.assertEqual(att["verdict"]["verdict"], "pass")
        self.assertIs(att["verdict"]["acceptance_inconclusive"], True)
        self.assertEqual(att["verdict"]["acceptance_inconclusive_reason"], "arch_mismatch")
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertIs(spec["acceptance_inconclusive"], True)
        self.assertEqual(spec["acceptance_inconclusive_reason"], "arch_mismatch")
        self.assertEqual(spec["acceptance_result"]["code"], 3)
        self.assertIn("acceptance failed", spec["acceptance_result"]["reason"])
        self.assertIn("NOPE", spec["acceptance_result"]["output_tail"])
        self.assertEqual(spec["arch_pin"], {"require_arch": "amd64", "runner_arch": "arm64"})

    def test_matching_arch_still_auto_rejects_a_failing_acceptance(self):
        # P1-a counterpart: a reviewer that satisfies the pin keeps today's
        # behaviour exactly - the acceptance failure is a reject and the
        # reviewer adapter never runs.
        self.submit(require_arch="amd64", acceptance="echo NOPE; exit 3")
        r = self.run_once(self.url, providers="codex", extra=["--arch", "amd64"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_once(self.url, providers="vibe", extra=["--arch", "amd64"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["revisions"]), ("queued", 1))
        self.assertIn("acceptance failed", t["last_feedback"])
        self.assertIn("NOPE", t["last_feedback"])
        self.assertFalse(self.rmark.exists())
        self.assertFalse((self.tmp / "review_input.json").exists())
        att = t["attempts"][-1]
        self.assertEqual((att["arch_mismatch"], att["require_arch"]), (False, None))
        self.assertNotIn("acceptance_inconclusive", att["verdict"])

    def test_tags_mismatch_failing_acceptance_is_inconclusive_not_an_auto_reject(self):
        # P1-a, tags flavour: the reviewer's tags do not cover the task's
        # require_tags, so the local acceptance failure is inconclusive too.
        self.submit(require_tags=["venv"], acceptance="echo NOPE; exit 3")
        r = self.run_once(self.url, providers="codex", extra=["--tags", "venv"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")
        r = self.run_once(self.url, providers="vibe", extra=["--tags", "gpu"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertTrue(self.rmark.exists())
        self.assertEqual(t["status"], "ready")
        self.assertNotIn("acceptance failed", t["last_feedback"])
        att = t["attempts"][-1]
        self.assertEqual((att["arch_mismatch"], att["tags_mismatch"]), (False, True))
        self.assertEqual(att["verdict"]["verdict"], "pass")
        self.assertEqual(att["verdict"]["acceptance_inconclusive_reason"], "tags_mismatch")
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertEqual(spec["acceptance_inconclusive_reason"], "tags_mismatch")
        self.assertEqual(spec["tags_pin"],
                         {"require_tags": ["venv"], "runner_tags": ["gpu"]})
        self.assertEqual(spec["acceptance_result"]["code"], 3)
        self.assertIn("NOPE", spec["acceptance_result"]["output_tail"])

    def test_arch_mismatch_reviewer_escalating_ends_up_escalated_for_a_human(self):
        # P1-a: if the reviewer also cannot decide from the diff, the task ends
        # up escalated for a human - never silently rejected.
        self.submit(require_arch="amd64", acceptance="echo NOPE; exit 3")
        r = self.run_once(self.url, providers="codex", extra=["--arch", "amd64"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.set_review('echo \'{"verdict":"escalate","reason":"cannot judge from arm64"}\'')
        r = self.run_once(self.url, providers="vibe", extra=["--arch", "arm64"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "escalated")
        self.assertIn("cannot judge from arm64", t["last_feedback"])
        att = t["attempts"][-1]
        self.assertEqual(att["verdict"]["verdict"], "escalate")
        self.assertEqual(att["verdict"]["acceptance_inconclusive_reason"], "arch_mismatch")


class RecheckFailedAcceptanceTest(WithReviewer):
    """A failed check costs the worker its redo only when the patch is what
    fails it: not a flaky test, a missing tool or a base that is already red."""

    SUITE = "%s -m unittest -q test_old" % shlex.quote(sys.executable)

    def commit_test(self, body):
        (self.repo / "test_old.py").write_text(
            "import os, unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        "
            + body + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "test")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def assert_rejected(self, task, text):
        self.assertEqual((task["status"], task["revisions"]), ("queued", 1))
        self.assertIn(text, task["last_feedback"])
        self.assertFalse(self.rmark.exists())

    def assert_not_judged(self, task, text):
        """Handed to a human with the patch kept, no redo used, never approved."""
        self.assertEqual((task["status"], task["revisions"]), ("escalated", 0))
        self.assertIn("without this patch", task["last_feedback"])
        self.assertIn(text, task["last_feedback"])
        self.assertFalse(self.rmark.exists())
        self.store().rereview("x")
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def test_flaky_check_goes_to_the_reviewer_who_is_told(self):
        once = self.tmp / "ran-once"
        self.commit_test("p = %r; seen = os.path.exists(p); open(p, 'w').close(); "
                         "self.assertTrue(seen)" % str(once))
        self.candidate(acceptance=self.SUITE)
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("ready", 0))
        self.assertIn("test_it", t["attempts"][-1]["verdict"]["reason"])
        result = json.loads((self.tmp / "review_input.json").read_text())["acceptance_result"]
        self.assertEqual(result["code"], 0)
        self.assertIn("test_it", result["first_failure"])

    def test_test_that_already_fails_on_the_base_is_not_the_patchs_fault(self):
        self.commit_test("self.fail('red before')")
        self.candidate(acceptance=self.SUITE)
        self.assert_not_judged(self.review_once(), "test_it")

    def test_missing_command_is_not_the_patchs_fault(self):
        self.candidate(acceptance="no-such-tool-here --all")
        self.assert_not_judged(self.review_once(), "no-such-tool-here: command not found")

    def test_rereview_passes_once_the_machine_has_the_tool(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        self.env["PATH"] = "%s:%s" % (bin_dir, self.env.get("PATH", os.environ["PATH"]))
        self.candidate(acceptance="late-tool")
        self.assert_not_judged(self.review_once(), "late-tool: command not found")
        (bin_dir / "late-tool").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "late-tool").chmod(0o755)
        self.assertEqual(self.review_once()["status"], "ready")

    def test_other_words_for_a_missing_tool(self):
        self.assertTrue(runner.check_failures("/usr/bin/python3: No module named pytest"))
        self.assertEqual(runner.check_failures("bash: line 1: ruff: command not found"),
                         runner.check_failures("sh: 1: ruff: not found"))
        # but a module only this repo can have is the worker's to write
        self.assertFalse(runner.check_failures("/usr/bin/python3: No module named widget"))

    def test_a_shared_folder_name_does_not_blame_the_patch(self):
        (self.repo / "backend").mkdir()
        (self.repo / "backend" / "__init__.py").write_text("")
        (self.repo / "backend" / "test_old.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_it(self): self.fail('red before')\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "test")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.submit(paths="EDITED.txt backend/new.py", task="add unit tests for the backend",
                    acceptance="%s -m unittest -q backend.test_old" % shlex.quote(sys.executable))
        self.assertEqual(self.run_once(self.url).returncode, 0)
        self.assert_not_judged(self.review_once(), "test_it")

    def test_the_names_of_a_failure(self):
        def words(line):
            return runner.failure_words({(line, "AssertionError")})
        self.assertEqual(words("FAIL: test_a (pkg.sub.test_m.Case.test_a)"),
                         {"test_a", "test_m", "Case"})
        self.assertEqual(words("FAIL: test_a (pkg.sub.test_m.Case)"),
                         {"test_a", "test_m", "Case"})
        self.assertEqual(words("ERROR: test_m (unittest.loader._FailedTest.test_m)"), {"test_m"})
        self.assertEqual(words("pytest tests/unit/test_m.py::Case::test_a[1-x]"),
                         {"test_a", "test_m", "Case"})

    def test_missing_module_is_not_the_patchs_fault(self):
        self.commit_test("import no_such_module_here")
        self.candidate(acceptance="%s -c 'import no_such_module_here'"
                                  % shlex.quote(sys.executable))
        self.assert_not_judged(self.review_once(), "no_such_module_here")

    def test_a_test_the_patch_breaks_is_still_rejected(self):
        self.commit_test("self.assertFalse(os.path.exists('EDITED.txt'))")
        self.candidate(acceptance=self.SUITE)
        self.assert_rejected(self.review_once(), "test_it")

    def test_a_broken_test_the_patch_adds_is_still_rejected(self):
        # The module is missing on the base, so it "fails" there as well, but
        # for another reason.
        self.set_adapter("touch EDITED.txt; echo 'import nowhere_at_all' > test_new.py")
        self.submit(acceptance="%s -m unittest -q test_new" % shlex.quote(sys.executable))
        self.assertEqual(self.run_once(self.url).returncode, 0)
        self.assert_rejected(self.review_once(), "nowhere_at_all")

    def test_a_file_the_worker_forgot_is_still_rejected(self):
        self.submit(paths="EDITED.txt test_new.py",
                    acceptance="%s -m unittest -q test_new" % shlex.quote(sys.executable))
        self.assertEqual(self.run_once(self.url).returncode, 0)
        self.assert_rejected(self.review_once(), "test_new")

    def test_a_failing_test_named_in_the_task_is_the_workers_job(self):
        self.commit_test("self.fail('red before')")
        self.submit(task="make test_it pass", acceptance=self.SUITE)
        self.assertEqual(self.run_once(self.url).returncode, 0)
        self.assert_rejected(self.review_once(), "test_it")

    def test_a_silent_check_that_fails_on_both_is_still_rejected(self):
        self.candidate(acceptance="test -f NEVER.txt")
        self.assert_rejected(self.review_once(), "acceptance failed (exit 1)")

    def test_a_test_file_nobody_wrote_is_the_workers_job(self):
        # neither the task nor the paths say its name, only the check does
        self.assertEqual(runner.check_failures(
            "ERROR: file or directory not found: test_parser.py\n"), set())
        self.candidate(acceptance="%s -m unittest -q test_parser" % shlex.quote(sys.executable))
        self.assert_rejected(self.review_once(), "test_parser")

    def test_a_second_broken_test_beside_a_red_one_is_still_rejected(self):
        self.commit_test("self.fail('red before')\n    def test_two(self):\n"
                         "        self.assertFalse(os.path.exists('EDITED.txt'))")
        self.candidate(acceptance=self.SUITE)
        self.assert_rejected(self.review_once(), "test_two")

    def test_another_error_in_the_same_test_is_another_reason(self):
        def failed(error, *more):
            return runner.check_failures("\n".join(
                ("FAIL: test_a (m.T)", "-" * 70, "Traceback (most recent call last):",
                 '  File "m.py", line 1, in test_a', error) + more + ("", "Ran 1 test in 0s")))
        self.assertNotEqual(failed("AssertionError: 1 != 2", "", "Stdout:", "hello"),
                            failed("TypeError: boom", "", "Stdout:", "hello"))
        self.assertEqual(failed("AssertionError: 1 != 2"), failed("AssertionError: 1 != 3"))

    def test_a_slow_check_is_not_repeated(self):
        count = self.tmp / "count"
        self.candidate(acceptance='echo x >> "%s"; exit 1' % count)
        wrapper = self.tmp / "slow.py"
        wrapper.write_text("import sys, runner\nrunner.RECHECK_SECONDS = -1\n"
                           "sys.exit(runner.main())\n")
        argv = self.runner_argv(self.url, "vibe", ["--once"],
                                token_file=self.reviewer_token_file)
        argv[1] = str(wrapper)
        r = subprocess.run(argv, env=dict(self.env, PYTHONPATH=str(ROOT)), timeout=60,
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_rejected(self.store().get_task("x"), "acceptance failed")
        self.assertEqual(count.read_text().count("x"), 1)

    def record_tree(self):
        """The reviewer notes what it sees besides the patch."""
        seen = self.tmp / "seen"
        self.set_review('git -C "$1" status --porcelain --ignored | grep -v EDITED.txt > "%s"\n'
                        'echo \'{"verdict":"pass","reason":"fine"}\'' % seen)
        return seen

    def test_the_reviewer_sees_the_candidate_and_not_what_the_check_did_to_it(self):
        flaky = self.tmp / "flaky"
        for first in ("", 'test -f "%s" || { touch "%s"; exit 1; }; ' % (flaky, flaky)):
            with self.subTest(first=first):
                seen = self.record_tree()
                task_id = "y" if first else "x"
                self.submit(task_id, acceptance=first + "echo hacked >> README.md; "
                                                        "echo junk > junk.py")
                self.assertEqual(self.run_once(self.url).returncode, 0)
                self.review_once()
                task = self.store().get_task(task_id)
                self.assertEqual(task["status"], "ready", task)
                self.assertEqual(seen.read_text(), "")
        # a first failure without a word is still reported as one
        self.assertIn("failed once", task["attempts"][-1]["verdict"]["reason"])
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertIn("no output, exit 1", spec["acceptance_result"]["first_failure"])
        logs = list((self.home / "attempts").glob("review_*/acceptance-2.log"))
        self.assertEqual(len(logs), 1)

    def test_a_check_cannot_hide_a_change_or_block_the_restore(self):
        for task_id, check in (
                ("x", "git update-index --skip-worktree README.md; echo hacked >> README.md"),
                ("y", "mkdir -p mod/x; touch mod/x/f; chmod 555 mod/x")):
            seen = self.tmp / "seen"
            self.set_review('cat "$1/README.md" > "%s"; ls "$1" >> "%s"\n'
                            'echo \'{"verdict":"pass","reason":"fine"}\'' % (seen, seen))
            self.submit(task_id, acceptance=check)
            self.assertEqual(self.run_once(self.url).returncode, 0)
            self.review_once()
            self.assertEqual(self.store().get_task(task_id)["status"], "ready", check)
            self.assertNotIn("hacked", seen.read_text())
            self.assertNotIn("mod", seen.read_text().split())

    def test_a_tree_that_cannot_be_restored_is_never_reviewed(self):
        self.candidate(acceptance='touch "$(git rev-parse --git-dir)/index.lock"')
        self.assertEqual(self.review_once()["status"], "review_pending")
        self.assertFalse(self.rmark.exists())

    def test_an_ignored_leftover_does_not_turn_a_failure_into_a_pass(self):
        (self.repo / ".gitignore").write_text("*.cache\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.candidate(acceptance="test -f x.cache && exit 0; touch x.cache; exit 1")
        self.assert_rejected(self.review_once(), "acceptance failed (exit 1)")

    def test_a_check_on_the_wrong_machine_is_not_repeated(self):
        # its failure is inconclusive already, and the reviewer is told so
        count = self.tmp / "count"
        self.submit(require_arch="amd64", acceptance='echo x >> "%s"; exit 1' % count)
        self.run_once(self.url, extra=["--arch", "amd64"])
        self.run_once(self.url, providers="vibe", extra=["--arch", "arm64"],
                      token_file=self.reviewer_token_file)
        self.assertEqual(self.store().get_task("x")["status"], "ready")
        self.assertEqual(count.read_text().count("x"), 1)

    def test_a_base_run_that_times_out_is_a_reject(self):
        self.submit(work_limit=3, acceptance="echo 'late-tool: command not found'; "
                                             "test -f EDITED.txt || sleep 30; exit 1")
        self.assertEqual(self.run_once(self.url).returncode, 0)
        self.assert_rejected(self.review_once(), "acceptance failed (exit 1)")

    def test_the_kept_output_is_redacted(self):
        secret = "gh" + "p_" + "K8" * 18
        self.candidate(acceptance="echo %s; exit 1" % secret)
        self.review_once()
        logs = list((self.home / "attempts").glob("review_*/acceptance-*.log"))
        self.assertEqual(len(logs), 2)
        for log in logs:
            self.assertNotIn(secret, log.read_text())

    def test_a_second_run_that_times_out_is_rejected(self):
        ran = self.tmp / "ran-once"
        self.submit(work_limit=2, acceptance='test -f "%s" && sleep 30; touch "%s"; exit 1'
                                             % (ran, ran))
        self.assertEqual(self.run_once(self.url).returncode, 0)
        self.assert_rejected(self.review_once(), "acceptance failed (exit 1)")

    def test_the_second_run_starts_from_the_clean_candidate(self):
        # The first run leaves files behind and edits a tracked one: neither
        # may turn a real failure into a pass.
        self.candidate(acceptance="test -f left.txt && exit 0; grep -q changed README.md && exit 0; "
                                  "touch left.txt; echo changed > README.md; exit 1")
        self.assert_rejected(self.review_once(), "acceptance failed (exit 1)")


class FleetTuiAcceptanceGuardTest(WithQueue):
    """A fleet_tui task is never accepted by a run that skipped the Textual
    tests: exit 0 with 'OK (skipped=N)' is not evidence, the reviewer gets no
    say, and the task is rejected with a reason naming the TUI venv."""
    set_review = ReviewRunnerTest.set_review
    review_once = ReviewRunnerTest.review_once

    def setUp(self):
        WithQueue.setUp(self)
        self.rmark = self.tmp / "review-ran"
        self.review = self.tmp / "review.sh"
        self.set_review('echo \'{"verdict":"pass","reason":"fine"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
            {"name": "vibe", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
        ]}))
        self.envlog = self.tmp / "acceptance-env.txt"
        # The runner sets FLEET_REQUIRE_TEXTUAL itself, for a fleet_tui task and
        # for nothing else. A value inherited from the shell running this suite
        # would leak into every acceptance subprocess, so these tests start
        # without it and each one observes only what the runner sets.
        self.env.pop("FLEET_REQUIRE_TEXTUAL", None)

    def tui_candidate(self, acceptance, paths="fleet_tui.py"):
        self.submit(paths=paths, acceptance=acceptance)
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def assert_rejected_for_skips(self):
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("queued", 1))
        self.assertIn("skipped Textual tests", t["last_feedback"])
        self.assertIn("fleet-tui-venv", t["last_feedback"])
        self.assertFalse(self.rmark.exists())  # the reviewer never ran
        self.assertFalse((self.tmp / "review_input.json").exists())

    def test_unittest_skip_summary_rejects_a_fleet_tui_task(self):
        # the declared path is fleet_tui.py: the exit code is 0, but every
        # Textual pilot test was skipped, so acceptance is not a pass
        self.set_adapter("touch fleet_tui.py")
        self.tui_candidate('printf "Ran 219 tests in 0.03s\\n\\nOK (skipped=189)\\n"')
        self.assert_rejected_for_skips()

    def test_missing_textual_skip_rejects_a_test_fleet_tui_task(self):
        # the acceptance command runs test_fleet_tui (no fleet_tui path is
        # declared) and reports the skip by name
        self.set_adapter("touch work.txt")
        self.tui_candidate('echo "python3 -m unittest test_fleet_tui"; '
                           'echo "skipped textual is not installed"; '
                           'echo "Ran 1 test in 0.00s"; echo; echo OK',
                           paths="work.txt")
        self.assert_rejected_for_skips()

    def test_compound_acceptance_fails_on_any_skip(self):
        # several unittest invocations under one command: a skip anywhere in
        # the combined output still fails acceptance
        self.set_adapter("touch fleet_tui.py")
        self.tui_candidate('printf "Ran 3 tests in 0.01s\\n\\nOK\\n"\n'
                           'printf "Ran 219 tests in 0.03s\\n\\nOK (skipped=189)\\n"')
        self.assert_rejected_for_skips()

    def test_acceptance_gets_fleet_require_textual_and_passes_without_skips(self):
        self.set_adapter("touch fleet_tui.py")
        self.tui_candidate('echo "${FLEET_REQUIRE_TEXTUAL:-unset}" > "%s"\n'
                           'printf "Ran 219 tests in 1.2s\\n\\nOK\\n"' % self.envlog)
        t = self.review_once()
        self.assertEqual(self.envlog.read_text().strip(), "1")
        self.assertEqual(t["status"], "ready", t)
        self.assertTrue(self.rmark.exists())
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertEqual(spec["acceptance_result"]["code"], 0)

    def fake_textual_venv(self):
        """A dashboard venv under a throwaway HOME, whose python3 says so."""
        self.env["HOME"] = str(self.tmp / "home")
        venv = Path(self.env["HOME"]) / ".local/share/fleet-tui-venv/bin"
        venv.mkdir(parents=True)
        for name in ("python", "python3"):
            (venv / name).write_text("#!/bin/sh\necho textual-venv\n")
            (venv / name).chmod(0o755)

    def test_a_tui_acceptance_runs_python3_from_the_textual_venv(self):
        # the brief says plain python3, which has no textual on a runner
        self.fake_textual_venv()
        self.set_adapter("touch fleet_tui.py")
        self.tui_candidate('python3 -m unittest test_fleet_tui > "%s"' % self.envlog)
        t = self.review_once()
        self.assertEqual(self.envlog.read_text().strip(), "textual-venv")
        self.assertEqual(t["status"], "ready", t)

    def test_a_brief_that_demands_textual_gets_the_venv_too(self):
        # no fleet_tui path anywhere: the command itself asks for textual
        self.fake_textual_venv()
        self.set_adapter("touch work.txt")
        # and a full-suite run may still skip tests that are not about textual
        self.tui_candidate('FLEET_REQUIRE_TEXTUAL=1 python3 -m unittest test_other '
                           '> "%s"; echo "OK (skipped=2)"' % self.envlog,
                           paths="work.txt")
        self.assertEqual(self.review_once()["status"], "ready")
        self.assertEqual(self.envlog.read_text().strip(), "textual-venv")

    def fleet_checkout(self):
        """The task repo is a checkout of the fleet: it has fleet_tui.py."""
        (self.repo / "fleet_tui.py").write_text("")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "tui")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def test_any_check_on_the_fleets_own_repo_gets_the_venv(self):
        # a full-suite run imports the TUI tests whatever the task touches
        self.fake_textual_venv()
        self.fleet_checkout()
        self.set_adapter("touch work.txt")
        self.tui_candidate('python3 -m unittest > "%s"; '
                           'echo "${FLEET_REQUIRE_TEXTUAL:-unset}" >> "%s"; '
                           'echo "OK (skipped=2)"' % (self.envlog, self.envlog),
                           paths="work.txt")
        self.assertEqual(self.review_once()["status"], "ready")
        self.assertEqual(self.envlog.read_text().split(), ["textual-venv", "unset"])

    def test_a_pytest_check_keeps_the_python_that_has_pytest(self):
        self.fake_textual_venv()
        self.fleet_checkout()
        self.set_adapter("touch work.txt")
        self.tui_candidate('python3 -c "print(1)" > "%s"  # pytest' % self.envlog,
                           paths="work.txt")
        self.assertEqual(self.review_once()["status"], "ready")
        self.assertEqual(self.envlog.read_text().strip(), "1")

    def test_a_pytest_check_on_a_tui_task_keeps_it_too(self):
        self.fake_textual_venv()
        self.set_adapter("touch fleet_tui.py")
        self.tui_candidate('python3 -c "print(1)" > "%s"; '
                           'echo "$FLEET_REQUIRE_TEXTUAL" >> "%s"  # pytest'
                           % (self.envlog, self.envlog))
        self.assertEqual(self.review_once()["status"], "ready")
        self.assertEqual(self.envlog.read_text().split(), ["1", "1"])

    def test_the_word_pytest_alone_does_not_take_the_venv_away(self):
        self.fake_textual_venv()
        with mock.patch.dict(os.environ, {"HOME": self.env["HOME"]}):
            for check, venv in (
                    ("python3 -m unittest test_fleet_tui && pytest -q test_x.py", True),
                    ("python3 -m unittest test_a.T.test_pytest_summary", True),
                    ("python3 check.py --name test_pytest_summary", True),
                    ("python3 -m pytest -q", False), ("cd x; pytest", False)):
                env = runner.acceptance_env(str(self.tmp), check, True)
                self.assertEqual("PATH" in env, venv, check)
                self.assertEqual(env["FLEET_REQUIRE_TEXTUAL"], "1")
            # not a TUI task: the pytest half decides
            (self.tmp / "fleet_tui.py").write_text("")
            self.assertIsNone(runner.acceptance_env(
                str(self.tmp), "python3 -m unittest test_a && python3 -m pytest -q", False))
            self.assertIn("PATH", runner.acceptance_env(
                str(self.tmp), "python3 -m unittest test_a", False))

    def test_the_check_of_a_report_task_gets_the_venv_too(self):
        self.fake_textual_venv()
        self.fleet_checkout()
        self.set_adapter("echo all fine")
        self.submit(mode="report", acceptance='python3 -m unittest > "%s"' % self.envlog)
        self.assertEqual(self.run_once(self.url, providers="codex").returncode, 0)
        self.assertEqual(self.store().get_task("x")["status"], "done")
        self.assertEqual(self.envlog.read_text().strip(), "textual-venv")

    def test_an_unrelated_acceptance_keeps_its_own_python(self):
        self.fake_textual_venv()
        self.set_adapter("touch work.txt")
        self.tui_candidate('python3 -c "print(1)" > "%s"' % self.envlog,
                           paths="work.txt")
        self.assertEqual(self.review_once()["status"], "ready")
        self.assertEqual(self.envlog.read_text().strip(), "1")

    def test_unrelated_task_keeps_legitimate_skips(self):
        # not a fleet_tui task: skips stay normal and no textual demand is set
        self.submit(acceptance='echo "${FLEET_REQUIRE_TEXTUAL:-unset}" > "%s"\n'
                               'printf "Ran 5 tests in 0.01s\\n\\nOK (skipped=2)\\n"'
                    % self.envlog)
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")
        t = self.review_once()
        self.assertEqual(self.envlog.read_text().strip(), "unset")
        self.assertEqual(t["status"], "ready", t)
        self.assertTrue(self.rmark.exists())

    def test_changed_path_outside_declared_paths_is_guarded_too(self):
        # only the staged diff touches the TUI test file, not the declared
        # paths: still detected, still guarded
        (self.repo / "test_fleet_tui.py").write_text("def test_pilot():\n    pass\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "tui tests")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.set_adapter('printf "# edited\\n" >> test_fleet_tui.py\ntouch work.txt')
        self.tui_candidate('printf "Ran 219 tests in 0.03s\\n\\nOK (skipped=189)\\n"',
                           paths="work.txt")
        self.assert_rejected_for_skips()


class HostileReviewLeaseTest(Base):
    lease = HostileQueueTest.lease
    serve = HostileQueueTest.serve

    def review_lease(self, **over):
        patch = b"diff --git a/z b/z\n"
        lease = self.lease(attempt_id="review_" + "2" * 12, kind="review",
                           patch_b64=base64.b64encode(patch).decode(),
                           digest=hashlib.sha256(patch).hexdigest(), tree_id="f" * 40,
                           worker_provider="vibe")
        lease.update(over)
        return lease

    def test_rejects_malformed_review_leases(self):
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True, "worker": str(self.adapter), "review": str(self.adapter)}]}))
        for over in ({"digest": "0" * 64}, {"patch_b64": "%%%"}, {"tree_id": "HEAD"},
                     {"attempt_id": "worker_" + "2" * 12}, {"kind": "shell"}):
            with self.subTest(over=over):
                q = self.serve(self.review_lease(**over))
                r = self.run_once(q.url)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(self.adapter_runs(), [])
                for path, _ in q.requests:
                    self.assertFalse(path.endswith("/review") or path.endswith("/result"), path)


class CancelConfirmRunnerTest(WithQueue):
    """Task 5a: the runner confirms cancellation only after the process group is gone."""

    def test_cancel_is_confirmed(self):
        pidfile = self.tmp / "adapter.pid"
        self.set_adapter(f'echo $$ > "{pidfile}"\nsleep 30 & sleep 30')
        self.submit()
        runner = subprocess.Popen(self.runner_argv(self.url, extra=["--once", "--heartbeat", "0.5"]),
                                  env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: runner.poll() is None and runner.kill())
        deadline = time.time() + 30
        while not pidfile.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.call("POST", "/v1/actions", self.SUB, {"action": "cancel", "task_id": "x"})
        self.assertEqual(runner.wait(timeout=20), 0)
        t = self.store().get_task("x")
        self.assertEqual((t["status"], t["cancel_confirmed"], t["attempts"][0]["status"]),
                         ("cancelled", True, "cancelled"))
        self.assertFalse(pid_alive(int(pidfile.read_text())))


class ReviewAcceptanceLeaseTest(WithQueue):
    """Task 5a: the review lease stays alive, and cancel works, while acceptance runs."""
    set_review = ReviewRunnerTest.set_review
    review_once = ReviewRunnerTest.review_once

    def setUp(self):
        WithQueue.setUp(self)
        self.rmark = self.tmp / "review-ran"
        self.review = self.tmp / "review.sh"
        self.set_review('echo \'{"verdict":"pass","reason":"fine"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
            {"name": "vibe", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
        ]}))
    LEASE = 3

    def slow_candidate(self, acceptance):
        self.submit(acceptance=acceptance)
        r = self.run_once(self.url, providers="codex", extra=["--heartbeat", "0.5"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def test_long_acceptance_keeps_the_lease(self):
        self.slow_candidate(acceptance="sleep 7 && test -f EDITED.txt")
        r = self.run_once(self.url, providers="vibe", extra=["--heartbeat", "0.5"],
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "ready", t)
        self.assertEqual([a["status"] for a in t["attempts"]], ["done", "done"])
        self.assertTrue(self.rmark.exists())

    def test_cancel_during_acceptance(self):
        # Inside a PID namespace the acceptance shell is pid 1, so a pidfile
        # would prove nothing about the host. Liveness is a flock instead: the
        # acceptance command holds LOCK_EX on it -- and so does a background
        # child it leaves behind -- and the lock is only free once the whole
        # process group is dead.
        lock = self.tmp / "acceptance.lock"
        ready = self.tmp / "acceptance.ready"
        holder = self.tmp / "hold-lock.py"
        holder.write_text(
            "import fcntl, pathlib, subprocess, sys\n"
            "fd = open(sys.argv[1], 'w')\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "# pass_fds keeps the locked descriptor open in the child: it would be\n"
            "# closed on exec otherwise, and the lock has to outlive the acceptance\n"
            "# command itself for the check to cover the whole process group.\n"
            "child = subprocess.Popen(['sleep', '30'], pass_fds=(fd.fileno(),))\n"
            "pathlib.Path(sys.argv[2]).write_text('ready')\n"
            "child.wait()\n")
        self.slow_candidate(acceptance=f'{sys.executable} "{holder}" "{lock}" "{ready}"')
        runner = subprocess.Popen(self.runner_argv(self.url, "vibe", ["--once", "--heartbeat", "0.5"],
                                                   token_file=self.reviewer_token_file),
                                  env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: runner.poll() is None and runner.kill())
        deadline = time.time() + 30
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(ready.exists(), "the acceptance command never started")
        fd = os.open(lock, os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError, msg="the lock was not held"):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.call("POST", "/v1/actions", self.SUB, {"action": "cancel", "task_id": "x"})
            self.assertEqual(runner.wait(timeout=20), 0)
            t = self.store().get_task("x")
            self.assertEqual(t["status"], "cancelled")
            self.assertFalse(self.rmark.exists())  # the reviewer never ran
            # Both the acceptance command and its background child are gone.
            deadline = time.time() + 10
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() > deadline:
                        self.fail("the lock is still held: a process survived the cancel")
                    time.sleep(0.1)
        finally:
            os.close(fd)


class ReviewExclusionTest(WithQueue):
    """Task 5a: a reviewing runner enforces its own exclusions on the patch it is handed."""
    set_review = ReviewRunnerTest.set_review
    review_once = ReviewRunnerTest.review_once

    def setUp(self):
        WithQueue.setUp(self)
        self.rmark = self.tmp / "review-ran"
        self.review = self.tmp / "review.sh"
        self.set_review('echo \'{"verdict":"pass","reason":"fine"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
            {"name": "vibe", "enabled": True, "worker": str(self.adapter), "review": str(self.review)},
        ]}))

    def test_review_refuses_symlink_into_excluded_tree(self):
        (self.forbidden / "creds").write_text("secret\n")
        acc_mark = self.tmp / "acceptance-ran"
        work = self.tmp / "elsewhere"  # a worker machine with no exclusions produced this
        git(self.tmp, "clone", "-q", str(self.repo), str(work))
        os.symlink(self.forbidden / "creds", work / "leak")
        git(work, "add", "-A")
        out = subprocess.run(["git", "diff", "--cached", "--binary", "--no-renames", self.base],
                             cwd=work, check=True, capture_output=True).stdout
        tree = git(work, "write-tree")
        s = self.store()
        s.submit(project="sandbox", base_sha=self.base, task="t", task_id="x",
                 acceptance=f'touch "{acc_mark}"')
        w = s.lease_work("vivobook", ["codex"])
        s.complete_work(w["attempt_id"], "vivobook", 0, out, tree)
        self.assertEqual(s.get_task("x")["status"], "review_pending")
        t = self.review_once()
        self.assertEqual(t["status"], "escalated")
        self.assertIn("leak", t["last_feedback"])
        self.assertFalse(acc_mark.exists())   # acceptance never ran
        self.assertFalse(self.rmark.exists())  # reviewer never ran


class AdapterMissingTest(WithQueue):
    """Task 6: an adapter that exits 127 (command not found) is a placement failure on this
    runner, never a result: no patch, no verdict, the task stays available to other runners."""
    setUp = ReviewAcceptanceLeaseTest.setUp
    set_review = ReviewRunnerTest.set_review

    def placement_reasons(self):
        with closing(sqlite3.connect(str(self.qhome / "queue.db"))) as db:
            return [r[0] for r in db.execute("SELECT reason FROM placement_failures")]

    def test_worker_exit_127(self):
        self.set_adapter("touch EDITED.txt\nexit 127")
        self.submit()
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "queued")
        self.assertEqual([a["status"] for a in t["attempts"]], ["placement_failed"])
        self.assertIsNone(self.store().get_patch("x"))
        reasons = self.placement_reasons()
        self.assertEqual(len(reasons), 1)
        self.assertIn("127", reasons[0])

    def test_review_exit_127(self):
        self.set_review('echo "vibe: command not found" >&2\nexit 127')
        self.submit(acceptance="test -f EDITED.txt")
        self.assertEqual(self.run_once(self.url, providers="codex").returncode, 0)
        r = self.run_once(self.url, providers="vibe", token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.store().get_task("x")
        self.assertEqual(t["status"], "review_pending")
        self.assertEqual([a["status"] for a in t["attempts"]], ["done", "placement_failed"])
        self.assertIsNone(t["attempts"][1]["verdict"])
        self.assertIn("127", self.placement_reasons()[0])


class StrayFilesRuleTest(unittest.TestCase):
    """Task 6: runner.stray_files / runner.outside_paths, the shared stray-files rule, and
    runner.droppable_scratch_files, the capture-time drop it is paired with."""

    def strays(self, added, paths="", task=""):
        import runner
        return [p for p, _ in runner.stray_files(added, paths, task)]

    def droppable(self, added, paths="", task=""):
        import runner
        return runner.droppable_scratch_files(added, paths, task)

    def test_paths(self):
        self.assertEqual(self.strays(["calc.py"], "calc.py,test_calc.py"), [])
        self.assertEqual(self.strays(["notes.txt"], "calc.py"), ["notes.txt"])
        self.assertEqual(self.strays(["docs/a.md"], "docs/"), [])
        self.assertEqual(self.strays(["docs/a.md"], "docs"), [])
        self.assertEqual(self.strays(["docsx/a.md"], "docs"), ["docsx/a.md"])
        self.assertEqual(self.strays(["notes.txt"], ""), [])  # no paths: no outside check

    def test_clear_junk_is_stray_even_inside_paths_while_declared_dotfiles_and_logs_are_accepted(self):
        # Clear junk is always stray, even inside declared paths.
        for name in ("__pycache__/calc.cpython-310.pyc", "pkg/__pycache__/x.py",
                     "a.orig", "a.rej", "a.bak", "a.swp", "m.pyc", "calc.py~"):
            with self.subTest(name=name):
                self.assertEqual(self.strays([name], "", ""), [name])
                inside = name.split("/")[0]
                self.assertEqual(self.strays([name], inside, ""), [name])
        # Dotfiles, scratch, and .log files are stray outside declared paths
        # (and when paths is empty), but accepted when inside declared paths.
        for name in (".gitignore", "src/.clang-format", ".github/workflows/ci.yml",
                     "testdata/sample.log", "scratch.py", "scratch/notes.md",
                     "debug.log", "sub/run.log"):
            with self.subTest(name=name):
                self.assertEqual(self.strays([name], "", ""), [name])
                self.assertEqual(self.strays([name], "other/", ""), [name])
                inside = name.split("/")[0]
                self.assertEqual(self.strays([name], inside, ""), [])
        for name in ("a.bakery", "pyc.py", "notes_scratch.py", "src/main.py", "debug.logger", "log.txt"):
            with self.subTest(name=name):
                self.assertEqual(self.strays([name], "", ""), [])

    def test_named_exactly_in_task_is_allowed(self):
        self.assertEqual(self.strays([".gitignore"], "", "Add a .gitignore."), [])
        self.assertEqual(self.strays(["notes.txt"], "calc.py", "Also create notes.txt with a summary"), [])
        self.assertEqual(self.strays(["notes.txt"], "calc.py", "Also create `notes.txt`."), [])
        self.assertEqual(self.strays(["notes.txt"], "calc.py", "Also create notes.txt.bak"), ["notes.txt"])
        self.assertEqual(self.strays(["sub/notes.txt"], "calc.py", "edit notes.txt"), ["sub/notes.txt"])
        self.assertEqual(self.strays(["debug.log"], "", "create debug.log"), [])

    def test_reasons(self):
        import runner
        self.assertEqual(runner.stray_files(["notes.txt", "m.pyc"], "calc.py", ""),
                         [("m.pyc", "scratch/build file"), ("notes.txt", "outside declared paths")])

    def test_outside_paths(self):
        import runner
        self.assertEqual(runner.outside_paths(["README.md", "old.py", "calc.py"], "calc.py"),
                         ["README.md", "old.py"])
        self.assertEqual(runner.outside_paths(["README.md"], ""), [])

    def test_droppable_scratch_log_and_build_files(self):
        added = ["app.py", "notes.txt", "src/helper.py", "acceptance/__init__.py", ".scratch_prev.py",
                 "scratch_review.sh", "debug.log", "sub/run.log", "foo.bak", "__pycache__/x.pyc"]
        expected = [".scratch_prev.py", "__pycache__/x.pyc", "debug.log", "foo.bak", "scratch_review.sh",
                    "sub/run.log"]
        self.assertEqual(self.droppable(added, "app.py", "add the app"), expected)
        self.assertEqual(self.droppable(added, "", ""), expected)

    def test_real_files_are_never_dropped(self):
        self.assertEqual(self.droppable(["notes.txt", "src/helper.py", "acceptance/__init__.py"],
                                        "app.py", "add the app"), [])
        self.assertEqual(self.droppable([], "app.py", "add the app"), [])
        # a real file outside the declared paths stays in the patch, so it is still rejected
        self.assertEqual(self.strays(["app.py", "notes.txt"], "app.py", "add the app"), ["notes.txt"])

    def test_named_in_the_task_or_inside_paths_is_not_dropped(self):
        self.assertEqual(self.droppable(["debug.log"], "", "create debug.log"), [])
        self.assertEqual(self.droppable([".editorconfig"], ".editorconfig", "add .editorconfig"), [])
        self.assertEqual(self.droppable(["sample.log", "debug.log"], "sample.log,app.py", "x"), ["debug.log"])
        # Dotfiles and logs inside declared paths are kept; clear junk inside
        # declared paths and scratch/logs outside them are dropped.
        self.assertEqual(
            self.droppable(
                [".github/workflows/ci.yml", "src/.clang-format", "testdata/sample.log",
                 "src/__pycache__/m.pyc", "src/a.swp", "src/b.orig", "src/c.rej", "src/d.bak",
                 "debug.log", "scratch/tmp.py"],
                ".github/,src/,testdata/",
                "x",
            ),
            ["debug.log", "scratch/tmp.py", "src/__pycache__/m.pyc", "src/a.swp",
             "src/b.orig", "src/c.rej", "src/d.bak"],
        )


class StrayFilesRunnerTest(WithQueue):
    """Task 6: the runner drops leftover scratch/build/log files when it captures the patch, and the
    reviewing runner keeps the stray-files rule for real files added outside the declared paths."""
    setUp = ReviewAcceptanceLeaseTest.setUp
    set_review = ReviewRunnerTest.set_review
    review_once = ReviewRunnerTest.review_once

    def worked(self, adapter, **submit):
        self.acc_mark = self.tmp / "acceptance-ran"
        self.set_adapter(adapter)
        submit.setdefault("acceptance", f'touch "{self.acc_mark}"')
        self.submit(**submit)
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def test_scratch_and_log_files_are_dropped_at_capture(self):
        # The reviewer would reject stray files and escalate a patch that does not reproduce its
        # tree, so a pass with no revision proves capture and review see the same cleaned patch.
        self.worked("touch EDITED.txt\n"
                    "echo tmp > .scratch_prev.py\n"
                    "echo tmp > scratch_review.sh\n"
                    "echo tmp > foo.bak\n"
                    "echo trace > debug.log\n"
                    "mkdir -p sub __pycache__\n"
                    "echo trace > sub/run.log\n"
                    "echo bytecode > __pycache__/x.pyc",
                    paths="EDITED.txt")
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("ready", 0), t)
        self.assertTrue(self.acc_mark.exists())
        self.assertTrue(self.rmark.exists())
        worker_attempt = [a for a in t["attempts"] if a["kind"] == "worker"][0]
        self.assertEqual(
            worker_attempt["dropped_files"],
            [".scratch_prev.py", "__pycache__/x.pyc", "debug.log", "foo.bak",
             "scratch_review.sh", "sub/run.log"],
        )
        patch = self.store().get_patch("x")
        self.assertIn(b"EDITED.txt", patch)
        for name in (b"scratch", b"debug.log", b"run.log", b"foo.bak", b"x.pyc"):
            self.assertNotIn(name, patch)

    def test_dotfiles_and_logs_inside_declared_paths_are_kept_and_accepted(self):
        self.worked(
            "mkdir -p .github/workflows src testdata src/__pycache__\n"
            "echo 'name: ci' > .github/workflows/ci.yml\n"
            "echo 'IndentWidth: 4' > src/.clang-format\n"
            "echo 'sample' > testdata/sample.log\n"
            "echo 'junk' > src/__pycache__/x.pyc\n"
            "echo 'swp' > src/file.swp\n"
            "echo 'out' > debug.log",
            paths=".github/,src/,testdata/",
        )
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("ready", 0), t)
        worker_attempt = [a for a in t["attempts"] if a["kind"] == "worker"][0]
        self.assertEqual(
            worker_attempt["dropped_files"],
            ["debug.log", "src/__pycache__/x.pyc", "src/file.swp"],
        )
        patch = self.store().get_patch("x")
        for kept in (b".github/workflows/ci.yml", b"src/.clang-format", b"testdata/sample.log"):
            self.assertIn(kept, patch)
        for dropped in (b"debug.log", b"__pycache__", b"file.swp"):
            self.assertNotIn(dropped, patch)

    def test_real_stray_file_is_rejected_before_acceptance_and_review(self):
        self.worked("touch EDITED.txt\nmkdir -p __pycache__\necho x > __pycache__/m.pyc\necho y > notes.txt",
                    paths="EDITED.txt")
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("queued", 1))
        verdict = t["attempts"][-1]["verdict"]
        self.assertEqual(verdict["verdict"], "reject")
        # notes.txt is real, so capture keeps it in the patch and the reviewing runner rejects it
        # as outside the declared paths; the .pyc it was added with never reaches the patch.
        self.assertIn("notes.txt (outside declared paths)", verdict["reason"])
        self.assertNotIn("__pycache__", verdict["reason"])
        self.assertIn("notes.txt", t["last_feedback"])
        self.assertNotIn("__pycache__", t["last_feedback"])
        self.assertNotIn("EDITED.txt", t["last_feedback"])
        self.assertFalse(self.acc_mark.exists())
        self.assertFalse(self.rmark.exists())

    def test_named_scratch_and_log_files_are_kept(self):
        self.worked("touch EDITED.txt\nprintf 'root = true\\n' > .editorconfig\necho x > sample.log",
                    paths="EDITED.txt,sample.log", task="add .editorconfig and create sample.log")
        t = self.review_once()
        self.assertEqual((t["status"], t["revisions"]), ("ready", 0), t)
        patch = self.store().get_patch("x")
        self.assertIn(b".editorconfig", patch)
        self.assertIn(b"sample.log", patch)

    def test_modified_or_deleted_outside_paths_goes_to_the_reviewer(self):
        (self.repo / "old.txt").write_text("old\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "old")
        base = git(self.repo, "rev-parse", "HEAD")
        self.worked("touch EDITED.txt\necho more >> README.md\nrm old.txt", paths="EDITED.txt", base=base)
        t = self.review_once()
        self.assertEqual(t["status"], "ready")
        self.assertTrue(self.acc_mark.exists())
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertIn("Modified outside declared paths (judge whether each change belongs to this task): "
                      "README.md, old.txt", spec["task"])
        self.assertEqual(spec["outside_paths"], ["README.md", "old.txt"])

    def test_named_dotfile_is_allowed(self):
        self.worked("printf '*.pyc\\n' > .gitignore", task="Create .gitignore ignoring *.pyc", paths="")
        t = self.review_once()
        self.assertEqual(t["status"], "ready")
        self.assertTrue(self.rmark.exists())
        spec = json.loads((self.tmp / "review_input.json").read_text())
        self.assertEqual(spec["task"], "Create .gitignore ignoring *.pyc")
        self.assertEqual(spec["outside_paths"], [])


class HealthPayloadTest(unittest.TestCase):
    """runner._health_payload carries best-effort machine load metrics."""

    def make_runner(self):
        import runner as runner_module
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = SimpleNamespace(
            queue="http://127.0.0.1:9", token="tok", providers=["codex"],
            adapters={}, reviews={}, home=tmp.name, heartbeat=30.0, idle=30.0,
            pool=1, arch="amd64", tags=["gpu"], opt_in_tags=[], roles=None,
            auth_checks={}, projects={}, projects_path=None,
            allowed_remotes=None, clone_dir=tmp.name, _defer_auto_load=True,
        )
        return runner_module.Runner(args)

    def test_payload_includes_machine_load_when_proc_is_readable(self):
        r = self.make_runner()
        payload = r._health_payload(True)
        self.assertIs(payload["health"]["ok"], True)
        self.assertEqual(payload["providers"], ["codex"])
        if os.path.exists("/proc/loadavg"):
            self.assertIsInstance(payload["load1"], float)
            self.assertGreaterEqual(payload["load1"], 0.0)
        if os.path.exists("/proc/meminfo"):
            self.assertIsInstance(payload["mem_available_mb"], int)
            self.assertIsInstance(payload["mem_total_mb"], int)
            self.assertGreater(payload["mem_total_mb"], 0)
            self.assertGreaterEqual(payload["mem_available_mb"], 0)
        if payload.get("cpu_count") is not None:
            self.assertGreaterEqual(payload["cpu_count"], 1)

    def test_metrics_read_never_raises_and_omits_keys_when_proc_fails(self):
        r = self.make_runner()
        for error in (OSError("gone"), PermissionError("denied"),
                      ValueError("bad"), RuntimeError("boom")):
            with self.subTest(error=type(error).__name__):
                with mock.patch("builtins.open", side_effect=error):
                    payload = r._health_payload(True, reason="capacity short")
                self.assertIs(payload["health"]["ok"], True)
                self.assertEqual(payload["health"]["reason"], "capacity short")
                for key in ("load1", "mem_available_mb", "mem_total_mb"):
                    self.assertNotIn(key, payload)
                # cpu_count comes from os.cpu_count(), not from a file, so an
                # unreadable /proc must not drop it.
                if payload.get("cpu_count") is not None:
                    self.assertGreaterEqual(payload["cpu_count"], 1)

    def test_unparsable_proc_lines_omit_only_their_own_key(self):
        r = self.make_runner()
        real_open = builtins.open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/proc/loadavg":
                return io.StringIO("not a number\n")
            if str(path) == "/proc/meminfo":
                return io.StringIO("MemTotal: 8388608 kB\nMemAvailable: oops kB\n")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fake_open):
            payload = r._health_payload(False)
        self.assertIs(payload["health"]["ok"], False)
        self.assertNotIn("load1", payload)
        self.assertNotIn("mem_available_mb", payload)
        self.assertEqual(payload["mem_total_mb"], 8192)
        if payload.get("cpu_count") is not None:
            self.assertIsInstance(payload["cpu_count"], int)

    def test_idle_runner_posts_health_with_machine_load(self):
        # An idle runner never posts a result, so the periodic health post is
        # the only thing that feeds the dashboard's cpu/mem bars.
        import runner as runner_module
        r = self.make_runner()
        posts = []
        now = [1000.0]
        r.clock = lambda: now[0]
        r.post = lambda path, payload: (posts.append((path, payload)), (200, {}))[1]

        r._post_health()
        r._post_health()  # inside the interval: no second post
        self.assertEqual([p for p, _ in posts], ["/v1/runners/health"])
        payload = posts[0][1]
        self.assertIs(payload["health"]["ok"], True)
        if os.path.exists("/proc/meminfo"):
            self.assertIsInstance(payload["mem_total_mb"], int)
        if os.path.exists("/proc/loadavg"):
            self.assertIsInstance(payload["load1"], float)

        now[0] += runner_module.HEALTH_POST_INTERVAL + 1
        r._post_health()
        self.assertEqual(len(posts), 2)

    def test_post_health_counts_skipped_ticks_and_reapplies_the_last_sample(self):
        # The idle-loop tick is coalesced while a health post is in flight
        # (inside HEALTH_POST_INTERVAL), but no longer silently: skipped ticks
        # are counted, the count travels inside the health payload (the
        # runners row the status/metrics views read counters from), and the
        # post that goes out after the interval re-samples, so the last skipped
        # input is re-applied, never lost.
        import runner as runner_module
        r = self.make_runner()
        posts = []
        r.post = lambda path, payload: (posts.append((path, payload)) or (200, {}))
        now = [1000.0]
        r.clock = lambda: now[0]
        samples = iter([{"load1": 1.0}, {"load1": 2.0}])
        with mock.patch.object(runner_module, "_machine_load",
                               side_effect=lambda: next(samples)):
            r._post_health()   # first post goes out (samples load1 1.0)
            r._post_health()   # tick dropped while the post interval runs
            r._post_health()   # tick dropped again
            self.assertEqual(len(posts), 1)
            self.assertEqual(r._health_skipped, 2)  # counted, not silent
            now[0] += runner_module.HEALTH_POST_INTERVAL + 1
            r._post_health()   # interval over: one more post goes out
        self.assertEqual(len(posts), 2)
        path, payload = posts[1]
        self.assertEqual(path, "/v1/runners/health")
        self.assertEqual(payload["health"]["skipped_ticks"], 2)
        self.assertEqual(payload["load1"], 2.0)   # last input, re-applied
        self.assertEqual(r._health_skipped, 0)      # cleared after an accepted post


class SyncRebuildCoalescingTest(unittest.TestCase):
    """The project-sync rebuild (sync_projects) must not skip a tick silently.

    Single-flight under _rebuild_lock (one rebuild in flight at a time);
    ticks coalesced away are counted (_rebuild_skipped) and the count travels
    inside the health payload; a tick coalesced while a rebuild was in flight
    is applied once that rebuild ends, so the final local state always
    matches the newest input (no lost update).
    """

    def make_runner(self):
        import runner as runner_module
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = SimpleNamespace(
            queue="http://127.0.0.1:9", token="tok", providers=["codex"],
            adapters={}, reviews={}, home=tmp.name, heartbeat=30.0, idle=30.0,
            pool=1, arch="amd64", tags=[], opt_in_tags=[], roles=None,
            auth_checks={}, projects={}, projects_path=None,
            allowed_remotes=("https://github.com/owner/",),
            clone_dir=os.path.join(tmp.name, "clones"), _defer_auto_load=True,
        )
        r = runner_module.Runner(args)
        r.clock = lambda: 1000.0
        self.cloned = []
        r.clone_fn = lambda url, tmpdir: self.cloned.append(url)
        return r

    def install_queue(self, r, state):
        """Fake queue GETs: /v1/projects answers with the input as of the
        call. Returns the list of requested paths."""
        gets = []

        def fake_get(path):
            gets.append(path)
            if path == "/v1/projects":
                return 200, {"projects": list(state["projects"])}
            return 404, None

        r.get = fake_get
        return gets

    def run_in_flight_rebuild(self, r, state, ticks):
        """Start one rebuild in a thread and hold it in flight (its first
        GET blocks until released), then fire `ticks` ticks at it. Returns
        (thread, entered, release, gets)."""
        entered = threading.Event()
        release = threading.Event()
        gets = self.install_queue(r, state)

        def blocking_get(path):
            gets.append(path)
            projects = list(state["projects"])  # input captured at call time
            if path == "/v1/projects" and len(gets) == 1:
                entered.set()
                release.wait(10.0)  # the rebuild stays in flight
            return 200, {"projects": projects}

        r.get = blocking_get
        thread = threading.Thread(target=r.sync_projects)
        thread.start()
        self.assertTrue(entered.wait(5.0))
        for _ in range(ticks):
            r.sync_projects()  # ticks arriving during the in-flight rebuild
        return thread, release, gets

    def test_two_inputs_during_one_in_flight_rebuild_apply_newest_and_count(self):
        r = self.make_runner()
        state = {"projects": [{"name": "p1", "url": "https://github.com/owner/p1"}]}
        thread, release, gets = self.run_in_flight_rebuild(r, state, ticks=2)
        # Coalesced away while the rebuild is in flight: counted, not silent,
        # and no second rebuild was started (still single-flight).
        self.assertEqual(r._rebuild_skipped, 2)
        self.assertEqual(len(gets), 1)
        # The input changes while the rebuild is in flight, then it ends.
        state["projects"] = [{"name": "p3", "url": "https://github.com/owner/p3"}]
        release.set()
        thread.join(10.0)
        self.assertFalse(thread.is_alive())
        # The last input was applied once the in-flight rebuild ended: the
        # newest queue list was fetched and rendered, never lost.
        self.assertEqual(gets, ["/v1/projects", "/v1/projects"])
        self.assertEqual(self.cloned, ["https://github.com/owner/p1",
                                       "https://github.com/owner/p3"])
        self.assertEqual(r._rebuild_skipped, 2)  # non-zero coalesced count
        self.assertFalse(r._rebuild_pending)
        self.assertFalse(r._rebuild_in_flight)

    def test_rebuild_skipped_count_reaches_the_health_payload(self):
        r = self.make_runner()
        state = {"projects": [{"name": "p1", "url": "https://github.com/owner/p1"}]}
        thread, release, _gets = self.run_in_flight_rebuild(r, state, ticks=2)
        release.set()
        thread.join(10.0)
        self.assertFalse(thread.is_alive())
        # The count reaches the health payload itself (its output, not the
        # wire): the same chain /v1/runners/health -> runners row -> fleet
        # runners already reads counters from.
        payload = r._health_payload(True)
        self.assertIs(payload["health"]["ok"], True)
        self.assertEqual(payload["health"]["rebuild_skipped"], 2)

    def test_single_input_rebuild_path_is_unchanged(self):
        r = self.make_runner()
        state = {"projects": [{"name": "solo", "url": "https://github.com/owner/solo"}]}
        gets = self.install_queue(r, state)
        r.sync_projects()
        # One input: one rebuild, applied once, nothing coalesced or counted.
        self.assertEqual(gets, ["/v1/projects"])
        self.assertEqual(self.cloned, ["https://github.com/owner/solo"])
        self.assertEqual(r._rebuild_skipped, 0)
        self.assertFalse(r._rebuild_pending)
        self.assertFalse(r._rebuild_in_flight)
        self.assertEqual(r._health_payload(True)["health"]["rebuild_skipped"], 0)
        # The 60 s coalescing is kept: an immediate second tick does not
        # rebuild again (it is only counted, never silent).
        r.sync_projects()
        self.assertEqual(gets, ["/v1/projects"])
        self.assertEqual(r._rebuild_skipped, 1)


def _make_pool_runner(tmp, pool):
    """An in-process Runner with a fake queue client, for pool-loop tests."""
    import runner as runner_module
    work = Path(tmp) / "work"
    attempts = Path(tmp) / "attempts"
    work.mkdir(exist_ok=True)
    attempts.mkdir(exist_ok=True)
    args = SimpleNamespace(
        queue="http://127.0.0.1:8787", token="tok", providers=["vibe"],
        projects_path=str(Path(tmp) / "projects.json"),
        projects={"demo": {"path": tmp, "roles": ["work", "review"], "acceptance_prefix": None}},
        _defer_auto_load=True, allowed_remotes=None, clone_dir=str(Path(tmp) / "clones"),
        home=tmp, heartbeat=15, idle=0.02, pool=pool,
        adapters={"vibe": Path(tmp) / "vibe.sh"}, reviews={"vibe": Path(tmp) / "vibe_review.sh"},
        arch="arm64", tags=[], opt_in_tags=[], roles=["work", "review"], auth_checks={},
    )
    r = runner_module.Runner(args)
    r.sleep = lambda _s: None
    r.post = lambda path, payload: (200, {})
    return r


class PoolOnceFillErrorTest(unittest.TestCase):
    """--once with a pool must not swallow a fill_error: the reason a pool
    slot could not be filled goes to stderr and the exit code is the
    documented --once failure code (1). Success and "nothing to do" stay 0."""

    def test_fill_error_is_reported_on_stderr_and_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            r._capacity_short = lambda: None
            outcomes = iter([
                ({"attempt_id": "worker_111111111111", "task_id": "t1", "kind": "worker"}, None),
                (None, "queue unreachable: connection refused"),
            ])
            r.lease = lambda: next(outcomes)
            r.handle = lambda lease: 0
            err = io.StringIO()
            with redirect_stderr(err):
                rc = r.run(once=True)
            self.assertEqual(rc, 1)
            self.assertIn("queue unreachable: connection refused", err.getvalue())

    def test_a_raising_lease_is_a_fill_error_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            r._capacity_short = lambda: None
            def boom():
                raise RuntimeError("fill exploded")
            r.lease = boom
            r.handle = lambda lease: 0
            err = io.StringIO()
            with redirect_stderr(err):
                rc = r.run(once=True)
            self.assertEqual(rc, 1)
            self.assertIn("lease request failed", err.getvalue())

    def test_success_and_nothing_to_do_exit_codes_are_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            r._capacity_short = lambda: None
            outcomes = iter([
                ({"attempt_id": "worker_111111111111", "task_id": "t1", "kind": "worker"}, None),
                ({"attempt_id": "worker_222222222222", "task_id": "t2", "kind": "worker"}, None),
                (None, None),
            ])
            r.lease = lambda: next(outcomes)
            r.handle = lambda lease: 0
            err = io.StringIO()
            with redirect_stderr(err):
                rc = r.run(once=True)
            self.assertEqual(rc, 0)
            self.assertEqual(err.getvalue(), "")
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            r._capacity_short = lambda: None
            r.lease = lambda: (None, None)
            r.handle = lambda lease: 0
            with redirect_stderr(io.StringIO()):
                rc = r.run(once=True)
            self.assertEqual(rc, 0)  # nothing to do


class CapacityScalesWithSlotsTest(unittest.TestCase):
    """FLEET_MIN_MEM_MB is a per-slot floor: the runner requires
    min_mem_mb * slots_in_flight_after_this_lease before leasing, so a
    --pool N runner cannot take N leases that each fit alone. A one-slot
    runner is unaffected."""

    def _memory_mocks(self, available_mb=1500, min_mem_mb="1000"):
        import runner as runner_module
        from collections import namedtuple
        disk = namedtuple("usage", "total used free")(1 << 40, 0, 1 << 40)
        return mock.patch.dict(os.environ, {"FLEET_MIN_MEM_MB": min_mem_mb}), \
            mock.patch.object(runner_module.preflight, "_available_memory_mb",
                              return_value=available_mb), \
            mock.patch("shutil.disk_usage", return_value=disk)

    def test_second_slot_refused_when_memory_fits_one_slot_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=2)
            lease_calls = []
            def fake_lease():
                lease_calls.append(1)
                n = len(lease_calls)
                return ({"attempt_id": "worker_%012x" % n, "task_id": "t%d" % n,
                         "kind": "worker"}, None)
            r.lease = fake_lease
            r.handle = lambda lease: 0
            env, mem, disk = self._memory_mocks()
            with env, mem, disk:
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = r.run(once=True)
            self.assertEqual(rc, 1)
            self.assertEqual(len(lease_calls), 1)  # the second slot was never requested
            self.assertIn("low memory (1500 MiB available, need 2000 MiB)", err.getvalue())

    def test_one_slot_runner_is_unaffected(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_pool_runner(tmp, pool=1)
            lease_calls = []
            def fake_lease():
                lease_calls.append(1)
                n = len(lease_calls)
                return ({"attempt_id": "worker_%012x" % n, "task_id": "t%d" % n,
                         "kind": "worker"}, None)
            r.lease = fake_lease
            r.handle = lambda lease: 0
            env, mem, disk = self._memory_mocks()
            with env, mem, disk:
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = r.run(once=True)
            self.assertEqual(rc, 0)
            self.assertEqual(len(lease_calls), 1)
            self.assertNotIn("low memory", err.getvalue())


class MachineLoadReportTest(WithQueue):
    """The runner's /v1/runners/health posts carry the machine load, so the
    queue can show CPU/mem bars for every runner."""

    def test_capacity_short_health_post_carries_machine_load(self):
        self.env["FLEET_MIN_MEM_MB"] = str(1 << 40)  # always "capacity short"
        r = self.run_once(self.url)
        self.assertEqual(r.returncode, 1, r.stderr)
        runners = {e["runner"]: e for e in self.store().list_runners()}
        self.assertIn("vm", runners)
        vm = runners["vm"]
        self.assertIs(vm["health"]["ok"], False)
        self.assertIn("reason", vm["health"])
        if os.path.exists("/proc/loadavg"):
            self.assertIsInstance(vm["load1"], float)
        if os.path.exists("/proc/meminfo"):
            self.assertIsInstance(vm["mem_available_mb"], int)
            self.assertIsInstance(vm["mem_total_mb"], int)
            self.assertGreater(vm["mem_total_mb"], 0)
        if vm.get("cpu_count") is not None:
            self.assertIsInstance(vm["cpu_count"], int)


class RunawayGuardUnitTest(unittest.TestCase):
    """The runner's half of the hidden runaway guard: a review lease gets the
    guard's wall clock (never a 600 s cap) and a guard stop is named."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ORCH_RUNAWAY_SECONDS", None)

    def test_review_time_limit_is_the_guard_never_a_small_cap(self):
        self.assertEqual(runner._review_time_limit(1800), 1800)
        self.assertEqual(runner._review_time_limit(600), 1800)    # not clamped down
        self.assertEqual(runner._review_time_limit(4000), 3940)   # a bigger lease keeps it
        os.environ["ORCH_RUNAWAY_SECONDS"] = "0"
        self.assertEqual(runner._review_time_limit(1800), 1800)   # invalid -> default
        os.environ["ORCH_RUNAWAY_SECONDS"] = "2400"
        self.assertEqual(runner._review_time_limit(600), 2400)

    def test_a_lowered_runaway_seconds_is_honoured_not_raised_back(self):
        # ORCH_RUNAWAY_SECONDS is an explicit operator (or test) choice: a
        # bigger lease must never export a larger ORCH_REVIEW_TIMELIMIT that
        # overrides it inside the adapter's time_limit()
        os.environ["ORCH_RUNAWAY_SECONDS"] = "900"
        self.assertEqual(runner._review_time_limit(1800), 900)
        self.assertEqual(runner._review_time_limit(4000), 900)
        self.assertEqual(runner._review_time_limit(600), 900)
        os.environ["ORCH_RUNAWAY_SECONDS"] = "45"
        self.assertEqual(runner._review_time_limit(1800), 45)
        self.assertEqual(runner._runaway_seconds_set(), True)
        os.environ["ORCH_RUNAWAY_SECONDS"] = "lots"
        self.assertEqual(runner._runaway_seconds_set(), False)
        self.assertEqual(runner._review_time_limit(1800), 1800)
        del os.environ["ORCH_RUNAWAY_SECONDS"]
        self.assertEqual(runner._runaway_seconds_set(), False)
        self.assertEqual(runner._review_time_limit(1800), 1800)

    def test_the_runner_review_watchdog_leaves_a_clean_margin(self):
        # the runner's own kill must land after the adapter's --time-limit plus
        # _vibe_loop.py's 60 s grace, so the plain-words guard line is printed
        # and a 1800 s review is never killed at 600 s
        self.assertGreaterEqual(runner.REVIEW_WATCHDOG_MARGIN, 120)
        self.assertGreater(runner.REVIEW_WATCHDOG_MARGIN, 60)
        for work_limit in (600, 1800, 2400, 4000):
            with self.subTest(work_limit=work_limit):
                limit = runner._review_time_limit(work_limit)
                watchdog = runner._review_watchdog_limit(work_limit)
                self.assertEqual(watchdog, limit + runner.REVIEW_WATCHDOG_MARGIN)
                self.assertGreaterEqual(watchdog, limit + 61)
        # the default lease: 1800 s of review plus the margin, never 600 s
        self.assertEqual(runner._review_time_limit(1800), 1800)
        self.assertEqual(runner._review_watchdog_limit(1800), 1920)
        # a small lease does not shorten the review either
        self.assertEqual(runner._review_watchdog_limit(600), 1920)

    def test_runaway_guard_reason_names_the_adapter_line(self):
        line = "stopped at runaway safety guard (2000000 tokens / 1800s)"
        self.assertEqual(
            runner._runaway_guard_reason("", line + "\n"),
            "runaway_guard: %s, no verdict was produced" % line)
        self.assertIsNone(runner._runaway_guard_reason('{"verdict":"pass"}', ""))
        # a no-progress stop and a provider usage limit are told apart
        self.assertIn("no progress", runner._runaway_guard_reason(
            "stopped after 3 chunks with no progress", ""))
        self.assertIsNone(runner._runaway_guard_reason("", "usage limit reached"))


if __name__ == "__main__":
    unittest.main()


class RoleWiringTest(unittest.TestCase):
    """The AI roles and the review-only half: a provider that can only review is
    advertised, never leased for work, and the role's model and effort reach the
    adapter through ORCH_MODEL / ORCH_EFFORT."""

    def make_runner(self, adapters=None, reviews=None, providers=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = SimpleNamespace(
            queue="http://127.0.0.1:9", token="tok",
            providers=list(providers or ["vibe", "claude"]),
            adapters=dict(adapters if adapters is not None else {"vibe": "vibe.sh"}),
            reviews=dict(reviews if reviews is not None
                         else {"vibe": "vibe_review.sh",
                               "claude": "claude_review.sh"}),
            home=tmp.name, heartbeat=30.0, idle=30.0, pool=1, arch=None,
            tags=[], opt_in_tags=[], roles=None, auth_checks={}, projects={},
            projects_path=None, allowed_remotes=None, clone_dir=tmp.name,
            _defer_auto_load=True,
        )
        return runner.Runner(args)

    def test_a_review_only_provider_is_advertised_but_never_a_worker(self):
        r = self.make_runner()
        self.assertEqual(r.work_providers, ["vibe"])
        self.assertEqual(r.review_providers, ["vibe", "claude"])
        # the health payload advertises the union, so the queue never thinks
        # claude vanished while this machine idles on work
        self.assertEqual(r._health_payload(True)["providers"],
                         ["vibe", "claude"])

    def test_a_provider_with_no_review_adapter_is_left_out_of_reviews(self):
        r = self.make_runner(reviews={"vibe": None})
        self.assertEqual(r.review_providers, [])
        self.assertEqual(r.work_providers, ["vibe"])

    def test_the_role_triple_reaches_the_adapter_environment(self):
        env = runner._apply_role_env({}, {"provider": "vibe",
                                         "model": "deepseek-v4-1-flash-1017",
                                         "effort": "xhigh"})
        self.assertEqual(env["ORCH_MODEL"], "deepseek-v4-1-flash-1017")
        self.assertEqual(env["ORCH_EFFORT"], "xhigh")

    def test_a_role_without_a_model_leaves_the_adapter_default_alone(self):
        env = {"ORCH_MODEL": "keep"}
        self.assertEqual(runner._apply_role_env(env, {"provider": "vibe"}), env)
        self.assertEqual(env, {"ORCH_MODEL": "keep"})

    def test_an_absent_or_blank_role_changes_nothing(self):
        self.assertEqual(runner._apply_role_env({"A": "b"}, None), {"A": "b"})
        self.assertEqual(runner._apply_role_env({"A": "b"}, {}), {"A": "b"})
        self.assertEqual(runner._apply_role_env({}, {"model": "  ", "effort": ""}),
                         {})


class ApplyRejectedTest(unittest.TestCase):
    """_apply_rejected on a real repository: whatever goes wrong, the worker
    starts from exactly the base commit."""

    make_runner = RoleWiringTest.make_runner

    def setUp(self):
        self.runner = self.make_runner()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Path(tmp.name) / "tree"
        self.attempt = Path(tmp.name) / "attempt"
        self.attempt.mkdir()
        self.tree.mkdir()
        self.git("init", "-q")
        (self.tree / "README.md").write_text("base\n")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()
        # A small new file, an ignore rule, and big files that do not fit.
        (self.tree / "a_small.txt").write_text("small\n")
        (self.tree / ".gitignore").write_text("*.log\n")
        (self.tree / "b_big.log").write_text("x" * 5000 + "\n")
        (self.tree / "c_big.txt").write_text("y" * 5000 + "\n")
        self.git("add", "-Af")
        patch = self.git("diff", "--cached", "--binary", self.base).encode()
        self.git("reset", "-q", "--hard", self.base)
        self.lease = {"patch_b64": base64.b64encode(patch).decode(),
                      "digest": hashlib.sha256(patch).hexdigest()}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.tree), *args], check=True,
                              capture_output=True, text=True).stdout

    def left_over(self):
        return self.git("status", "--porcelain", "--ignored")

    def apply(self):
        return self.runner._apply_rejected(
            self.lease, str(self.tree), self.base, str(self.attempt))

    def test_a_good_patch_is_applied(self):
        self.assertTrue(self.apply())
        self.assertTrue((self.tree / "c_big.txt").exists())

    def test_a_half_applied_patch_leaves_nothing_behind(self):
        real_git = self.runner._git
        seen = []

        def small_disk(repo, *args, **kwargs):
            if args[0] != "apply":
                return real_git(repo, *args, **kwargs)
            # git really runs out of room part way: files over 1 KiB fail
            done = subprocess.run(
                ["bash", "-c", "trap '' XFSZ; ulimit -f 1; exec \"$@\"", "bash",
                 "git", "-C", str(repo), *args], capture_output=True, text=True)
            seen.append((done.returncode, self.left_over()))
            return done

        with mock.patch.object(self.runner, "_git", side_effect=small_disk):
            self.assertFalse(self.apply())
        self.assertNotEqual(seen[0][0], 0)
        self.assertIn("a_small.txt", seen[0][1])  # it did get half way
        self.assertEqual(self.left_over(), "")
        self.assertEqual(sorted(p.name for p in self.tree.iterdir()),
                         [".git", "README.md"])

    def test_a_failed_write_of_the_patch_is_a_clean_start(self):
        (self.attempt / "rejected.patch").mkdir()  # open() for writing fails
        self.assertFalse(self.apply())
        self.assertEqual(self.left_over(), "")


class ReviewOnlyLeaseAcceptanceTest(unittest.TestCase):
    """A runner started with --providers vibe auto-detects the installed
    review-only provider (claude) and advertises it. The review leases it is
    then handed must be accepted, while claude must never be accepted for a
    worker lease and an unregistered provider must be refused for both."""

    def make_runner(self, providers=("vibe",), adapters=None, reviews=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = SimpleNamespace(
            queue="http://127.0.0.1:9", token="tok",
            providers=list(providers),
            adapters=dict(adapters if adapters is not None else
                          {"vibe": "vibe.sh", "claude": None}),
            reviews=dict(reviews if reviews is not None
                         else {"vibe": "vibe_review.sh",
                               "claude": "claude_review.sh"}),
            home=tmp.name, heartbeat=30.0, idle=30.0, pool=1, arch=None,
            tags=[], opt_in_tags=[], roles=None, auth_checks={}, projects={},
            projects_path=None, allowed_remotes=None, clone_dir=tmp.name,
            _defer_auto_load=True,
        )
        return runner.Runner(args)

    def worker_lease(self, **over):
        lease = {"attempt_id": "worker_" + "1" * 12, "task_id": "x",
                 "kind": "worker", "provider": "vibe", "project": "sandbox",
                 "base_sha": "a" * 40, "task": "do it", "paths": "",
                 "acceptance": "", "work_limit": 60, "revisions": 0,
                 "last_feedback": None}
        lease.update(over)
        return lease

    def review_lease(self, **over):
        patch = b"diff --git a/x b/x\n+one\n"
        lease = {"attempt_id": "review_" + "1" * 12, "task_id": "x",
                 "kind": "review", "provider": "claude", "project": "sandbox",
                 "base_sha": "a" * 40, "task": "do it", "paths": "",
                 "acceptance": "", "work_limit": 60, "revisions": 0,
                 "last_feedback": None,
                 "patch_b64": base64.b64encode(patch).decode("ascii"),
                 "digest": hashlib.sha256(patch).hexdigest(),
                 "tree_id": "b" * 40}
        lease.update(over)
        return lease

    def test_the_review_only_provider_is_accepted_for_a_review_lease(self):
        r = self.make_runner()
        self.assertEqual(r.providers, ["vibe"])
        self.assertEqual(r.review_providers, ["vibe", "claude"])
        self.assertTrue(r._valid_lease(self.review_lease(provider="claude")))

    def test_the_review_only_provider_is_refused_for_a_worker_lease(self):
        r = self.make_runner()
        self.assertTrue(r._valid_lease(self.worker_lease(provider="vibe")))
        self.assertFalse(r._valid_lease(self.worker_lease(provider="claude")))

    def test_an_unregistered_review_provider_is_refused(self):
        r = self.make_runner()
        for provider in ("codex", "evil", ""):
            with self.subTest(provider=provider):
                self.assertFalse(r._valid_lease(self.review_lease(provider=provider)))
                self.assertFalse(r._valid_lease(self.worker_lease(provider=provider)))

    def test_a_worker_without_a_review_adapter_is_not_a_reviewer(self):
        r = self.make_runner(adapters={"vibe": "vibe.sh", "claude": None},
                             reviews={"vibe": "vibe_review.sh", "claude": None})
        self.assertFalse(r._valid_lease(self.review_lease(provider="claude")))

    def test_without_adapter_maps_the_registered_providers_are_taken_at_their_word(self):
        r = self.make_runner(providers=["vibe"], adapters={}, reviews={})
        self.assertEqual((r.work_providers, r.review_providers),
                         (["vibe"], ["vibe"]))
        self.assertTrue(r._valid_lease(self.review_lease(provider="vibe")))
        self.assertTrue(r._valid_lease(self.worker_lease(provider="vibe")))
        self.assertFalse(r._valid_lease(self.review_lease(provider="claude")))


class ReviewOnlyProviderRunTest(WithQueue):
    """The claude lease a --providers vibe runner advertises must run: the
    runner auto-detects claude for reviews only (its binary is on PATH), the
    queue hands it the claude review, and claude's own review adapter runs.
    Reporting that lease as a placement failure leaves the task in
    review_pending for ever."""

    def setUp(self):
        super().setUp()
        self.rmark = self.tmp / "review-ran"
        self.cmark = self.tmp / "claude-review-ran"
        self.review = self.tmp / "review.sh"
        self.claude_review = self.tmp / "claude_review.sh"
        self.write_script(self.review, self.rmark,
                          'echo \'{"verdict":"reject","reason":"wrong reviewer"}\'')
        self.write_script(self.claude_review, self.cmark,
                          'echo \'{"verdict":"pass","reason":"claude reviewed"}\'')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "vibe", "enabled": True, "worker": str(self.adapter),
             "review": str(self.review)},
            # review-only, and installed: the runner adds it to its review half
            {"name": "claude", "enabled": True, "roles": ["review"],
             "bin": "claude", "review": str(self.claude_review)},
        ]}))

    def write_script(self, path, mark, body):
        path.write_text("#!/usr/bin/env bash\nset -u\n"
                        f'echo "$1" >> "{mark}"\n' + body + "\n")
        path.chmod(0o755)

    def review_once(self, providers="vibe"):
        r = self.run_once(self.url, providers=providers,
                          token_file=self.reviewer_token_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.store().get_task("x")

    def test_the_auto_detected_review_only_provider_runs_its_review_lease(self):
        self.submit(acceptance="test -f EDITED.txt && echo ACC-RAN",
                    ai={"worker": {"provider": "vibe",
                                   "model": "deepseek-v4-1-flash-1017"},
                        "critic": {"provider": "claude", "model": "sonnet"}})
        r = self.run_once(self.url, providers="vibe")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")
        t = self.review_once(providers="vibe")
        att = t["attempts"][-1]
        self.assertEqual((att["kind"], att["provider"]), ("review", "claude"))
        self.assertEqual(att["status"], "done")
        self.assertEqual(att["verdict"]["verdict"], "pass")
        self.assertEqual(att["verdict"]["reason"], "claude reviewed")
        self.assertEqual(t["status"], "ready")
        self.assertEqual(t["fallback_note"], "")
        self.assertTrue(self.cmark.exists())   # claude's review adapter ran
        self.assertFalse(self.rmark.exists())  # never another provider's
        self.assertTrue(self.cmark.read_text().strip().startswith(
            str(self.home / "work") + os.sep))


class AcceptanceEnvironmentTest(unittest.TestCase):
    """Acceptance runs code from an unreviewed candidate patch, so its command
    must not see the runner's provider keys, queue/admin tokens, credentials or
    any other variable set on the runner process, while the standard OS, locale
    and toolchain variables a test or build needs still reach it."""

    LEAKED = {"OPENAI_API_KEY": "sk-live-openai-123",
              "ANTHROPIC_API_KEY": "sk-live-anthropic-123",
              "MISTRAL_API_KEY": "sk-live-mistral-123",
              "FLEET_TOKEN": "tok-fleet-secret-123",
              "DUMMY_RUNNER_SECRET": "runner-secret-123",
              "GIT_DIR": "/elsewhere/.git"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        args = SimpleNamespace(
            queue="http://127.0.0.1:9", token="tok", providers=["vibe"],
            adapters={"vibe": "vibe.sh"}, reviews={"vibe": "vibe_review.sh"},
            home=str(self.tmp), heartbeat=30.0, idle=30.0, pool=1, arch=None,
            tags=[], opt_in_tags=[], roles=None, auth_checks={}, projects={},
            projects_path=None, allowed_remotes=None, clone_dir=str(self.tmp),
            _defer_auto_load=True)
        self.runner = runner.Runner(args)

    def run_output(self, command, extra_env=None):
        proc, state, code, output = self.runner._run_acceptance(
            "attempt_" + "1" * 12, str(self.tmp), command, 60,
            extra_env=extra_env)
        self.assertEqual(code, 0, output)
        return output

    def run_acceptance(self, command, extra_env=None):
        """Run one `env` command and return its environment as a dict."""
        env = {}
        for line in self.run_output(command, extra_env).splitlines():
            name, sep, value = line.partition("=")
            if sep and name:
                env[name] = value
        return env

    def test_no_provider_key_or_runner_variable_reaches_the_command(self):
        with mock.patch.dict(os.environ, self.LEAKED):
            env = self.run_acceptance("env")
        for name in self.LEAKED:
            self.assertNotIn(name, env)
        # and not one byte of their values, however they were named
        output = "\n".join("%s=%s" % item for item in env.items())
        for value in self.LEAKED.values():
            self.assertNotIn(value, output)
        # every GIT_* is gone, only the non-prompting marker is left
        self.assertEqual([name for name in env if name.startswith("GIT_")],
                         ["GIT_TERMINAL_PROMPT"])
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        # a probe command cannot reach the credentials either
        self.assertIn("not-set",
                      self.run_output('echo "${DUMMY_RUNNER_SECRET:-not-set}"'))

    def test_standard_variables_and_extra_env_still_get_through(self):
        path = os.environ.get("PATH", os.defpath)
        safe = {"PATH": path, "HOME": str(self.tmp), "LANG": "en_US.UTF-8",
                "LC_ALL": "en_US.UTF-8", "TMPDIR": str(self.tmp),
                "XDG_CACHE_HOME": str(self.tmp / "cache")}
        with mock.patch.dict(os.environ, safe):
            env = self.run_acceptance("env")
        self.assertEqual(env["PATH"], path)
        self.assertEqual(env["HOME"], safe["HOME"])
        self.assertEqual(env["LANG"], "en_US.UTF-8")
        self.assertEqual(env["LC_ALL"], "en_US.UTF-8")
        self.assertEqual(env["TMPDIR"], safe["TMPDIR"])
        self.assertEqual(env["XDG_CACHE_HOME"], safe["XDG_CACHE_HOME"])
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        # extra_env (the venv PATH, FLEET_REQUIRE_TEXTUAL) is laid over it
        venv = str(self.tmp / "venv" / "bin")
        with mock.patch.dict(os.environ, safe):
            output = self.run_output(
                'echo "$PATH"; echo "$FLEET_REQUIRE_TEXTUAL"',
                extra_env={"PATH": venv + os.pathsep + path,
                           "FLEET_REQUIRE_TEXTUAL": "1"})
        self.assertEqual(output.splitlines(),
                         [venv + os.pathsep + path, "1"])
        # a normal test command still works on that environment
        with mock.patch.dict(os.environ, safe):
            self.assertEqual(
                self.run_output('python3 -c "import os; print(os.getcwd())"'),
                str(self.tmp) + "\n")


class AttemptLeaseLifetimeTest(unittest.TestCase):
    """Issue #27: the lease is kept alive from the moment it is taken, the git
    fetch and the worktree preparation included, so a slow setup is never
    handed to a second runner that runs the same task; and an adapter is never
    launched for a lease that was cancelled or lost during that setup."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.home = self.tmp / "runner-home"
        self.home.mkdir()
        # The base commit lives on the upstream only: taking the lease needs a
        # fetch, which is exactly the setup window issue #27 is about.
        self.upstream = self.tmp / "upstream"
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        (self.upstream / "README.md").write_text("sandbox\n")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-qm", "init")
        self.repo = self.tmp / "sandbox"
        git(self.tmp, "clone", "-q", str(self.upstream), str(self.repo))
        (self.upstream / "README.md").write_text("later\n")
        git(self.upstream, "commit", "-qam", "later")
        self.base = git(self.upstream, "rev-parse", "HEAD")
        self.assertNotEqual(
            subprocess.run(["git", "-C", str(self.repo), "cat-file", "-e",
                            self.base + "^{commit}"], capture_output=True).returncode,
            0, "the base commit must not be in the project yet")
        self.mark = self.tmp / "adapter-ran"
        self.adapter = self.tmp / "adapter.sh"
        self.adapter.write_text(
            '#!/usr/bin/env bash\nset -u\ntouch "%s"\n' % self.mark)
        self.adapter.chmod(0o755)
        self.attempt_id = "worker_" + "7" * 12
        self.posted = []
        self.bodies = []

    def lease(self, **over):
        lease = {"attempt_id": self.attempt_id, "task_id": "x", "kind": "worker",
                 "provider": "codex", "project": "sandbox", "base_sha": self.base,
                 "task": "make the edit", "paths": "", "acceptance": "",
                 "work_limit": 60, "revisions": 0, "last_feedback": None,
                 "lease_expires": time.time() + 60}
        lease.update(over)
        return lease

    def local_runner(self, heartbeat=0.05, answer=None):
        """A runner with a fake queue, whose fetch waits for the first
        heartbeat: every run therefore has a known heartbeat in the fetch
        window, and the test says nothing about timing luck."""
        posted = self.posted
        bodies = self.bodies
        upstream = str(self.upstream)

        class LocalRunner(runner.Runner):
            def post(self, path, payload):
                posted.append(path)
                bodies.append((path, payload))
                if answer is not None and path.endswith("/heartbeat"):
                    return answer()
                return 200, {"cancel": False}

            def report(self, path, payload):
                posted.append(path)
                return True

        args = SimpleNamespace(
            queue="http://127.0.0.1:9", token="tok", providers=["codex"],
            adapters={"codex": str(self.adapter)}, reviews={},
            home=str(self.home), heartbeat=heartbeat, idle=1.0, pool=1,
            arch=None, tags=[], opt_in_tags=[], roles=None, auth_checks={},
            projects={"sandbox": str(self.repo)}, projects_path=None,
            allowed_remotes=None, clone_dir=str(self.tmp),
            _defer_auto_load=True)
        r = LocalRunner(args)

        def fetch(repo):
            self.assertTrue(self.wait_for_heartbeat(),
                            "no heartbeat reached the queue during the fetch")
            time.sleep(0.05)  # let the heartbeat thread record what it got
            git(repo, "fetch", "-q", upstream, "main")
            return True

        r._maybe_fetch_origin = fetch
        return r

    def wait_for_heartbeat(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.heartbeats():
                return True
            time.sleep(0.01)
        return False

    def heartbeats(self):
        return [path for path in self.posted if path.endswith("/heartbeat")]

    def test_the_lease_is_kept_alive_while_the_fetch_and_the_setup_run(self):
        r = self.local_runner()
        real_git = r._git
        before_launch = []

        def slow_git(repo, *args, **kwargs):
            out = real_git(repo, *args, **kwargs)
            if args[:2] == ("worktree", "add"):
                self.assertTrue(self.heartbeats(),
                                "no heartbeat while the setup ran")
                self.assertFalse(self.mark.exists(), "the adapter had already run")
                before_launch.append(list(self.posted))
            return out

        r._git = slow_git
        self.assertEqual(r.handle(self.lease()), 0)
        self.assertTrue(before_launch, "the worktree was never prepared")
        self.assertTrue([p for p in before_launch[0] if p.endswith("/heartbeat")])
        self.assertTrue(self.mark.exists())  # the adapter did run, after the setup
        seen = len(self.posted)
        time.sleep(0.3)  # three heartbeat intervals
        self.assertEqual(len(self.posted), seen,
                         "the heartbeat thread outlived the attempt")

    def test_a_cancel_during_the_fetch_never_launches_the_adapter(self):
        r = self.local_runner(answer=lambda: (200, {"cancel": True}))
        self.assertEqual(r.handle(self.lease()), 0)
        self.assertTrue(self.heartbeats(), "the cancel arrived during the fetch")
        self.assertFalse(self.mark.exists(), "the adapter was launched after a cancel")
        results = [(path, body) for path, body in self.bodies
                   if path == "/v1/attempts/%s/result" % self.attempt_id]
        # The outcome is still reported, as for an adapter that was killed:
        # silence would leave the task running until the lease expired, and
        # the expiry would mark the attempt ambiguous instead of cancelled.
        self.assertEqual(len(results), 1, "the cancelled attempt was never reported")
        body = results[0][1]
        self.assertEqual(body["patch_b64"], "")
        self.assertEqual(body["tree_id"], "")
        self.assertEqual(body["digest"], hashlib.sha256(b"").hexdigest())
        self.assertFalse(body["cancel_confirmed"])  # nothing ran, no group to be gone
        self.assertFalse((self.home / "work" / self.attempt_id).exists())

    def test_a_409_during_the_fetch_launches_and_reports_nothing(self):
        r = self.local_runner(answer=lambda: (409, None))
        self.assertEqual(r.handle(self.lease()), 0)
        self.assertTrue(self.heartbeats(), "the 409 arrived during the fetch")
        self.assertFalse(self.mark.exists(), "the adapter was launched after a 409")
        self.assertFalse([p for p in self.posted
                          if p.endswith("/result") or p.endswith("/placement")])


class LeaseStateKillTest(unittest.TestCase):
    """The lease state kills the adapter's process group at most once, only
    while the adapter still runs, and never once it has been waited for: its
    reaped pid may belong to another process."""

    def spawn(self, argv=("sleep", "30"), **kwargs):
        proc = subprocess.Popen(list(argv), start_new_session=True,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **kwargs)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    @staticmethod
    def spy(calls):
        real = os.killpg

        def killpg(pid, sig):
            calls.append((pid, sig))
            return real(pid, sig)
        return killpg

    def test_a_kill_racing_an_attach_kills_the_group_exactly_once(self):
        for _ in range(5):
            state = runner._LeaseState()
            proc = self.spawn()
            calls = []
            with mock.patch.object(runner.os, "killpg", self.spy(calls)):
                threads = [threading.Thread(target=state.attach, args=(proc,)),
                           threading.Thread(target=state.kill, args=(proc,))]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
            self.assertEqual(calls, [(proc.pid, signal.SIGKILL)])
            self.assertTrue(state.killed.is_set())
            self.assertEqual(proc.wait(10), -signal.SIGKILL)

    def test_a_kill_asked_for_before_the_adapter_exists_kills_it_on_attach(self):
        state = runner._LeaseState()
        state.cancel = True  # the cancel arrived while the setup ran
        proc = self.spawn()
        state.attach(proc)
        self.assertTrue(state.killed.is_set())
        self.assertEqual(proc.wait(10), -signal.SIGKILL)

    def test_a_late_409_after_the_wait_never_signals_the_reaped_pid(self):
        state = runner._LeaseState()
        proc = self.spawn(("true",))
        state.attach(proc)
        self.assertEqual(proc.wait(10), 0)
        self.assertIs(state.detach(), proc)
        calls = []
        with mock.patch.object(runner.os, "killpg", self.spy(calls)):
            state.stale = True
            state.kill(proc)  # the late 409, exactly as the heartbeat sends it
            state.kill()
            state.cancel = True
            state.kill(proc)  # and a late cancel, during the cleanup
        self.assertEqual(calls, [])
        self.assertFalse(state.killed.is_set())

    def test_an_adapter_that_already_exited_is_never_signalled(self):
        state = runner._LeaseState()
        proc = self.spawn(("true",))
        state.attach(proc)
        self.assertEqual(proc.wait(10), 0)
        calls = []
        with mock.patch.object(runner.os, "killpg", self.spy(calls)):
            state.kill(proc)
        self.assertEqual(calls, [])

    def test_run_adapter_lets_go_of_the_adapter_before_the_cleanup(self):
        r = runner.Runner.__new__(runner.Runner)
        state = runner._LeaseState()
        proc = subprocess.Popen(["echo", "done"], start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.wait, 10)
        state.attach(proc)
        out, err, code = r._run_adapter(proc, 30, state)
        self.assertEqual(code, 0)
        self.assertIn(b"done", out)
        self.assertIsNone(state.proc)
        self.assertTrue(state.detached)
        calls = []
        with mock.patch.object(runner.os, "killpg", self.spy(calls)):
            state.stale = True
            state.kill()
        self.assertEqual(calls, [])


class CancelDuringSetupTest(WithQueue):
    """A cancel that lands while the lease is being prepared stops the adapter
    from ever running, and the attempt is still reported to the queue: the task
    and the attempt are recorded as cancelled right there, instead of staying
    "running" (a requeue is refused) until the lease expires and the expiry
    marks the attempt ambiguous. That is the outcome contract the heartbeat
    loop states for {"cancel": true} (issue #27)."""

    def make_runner(self):
        args = SimpleNamespace(
            queue=self.url, token=self.token, providers=["codex"],
            adapters={"codex": str(self.adapter)}, reviews={},
            home=str(self.home), heartbeat=0.2, idle=1.0, pool=1, arch=None,
            tags=[], opt_in_tags=[], roles=None, auth_checks={},
            projects={"sandbox": {"path": str(self.repo), "roles": ["work", "review"],
                                  "acceptance_prefix": None}},
            projects_path=None, allowed_remotes=None,
            clone_dir=str(self.home / "clones"), _defer_auto_load=True)
        return runner.Runner(args)

    def test_a_cancel_during_the_setup_is_reported_as_cancelled(self):
        r = self.make_runner()
        real_git = r._git
        states = []

        class Recorded(runner._LeaseState):
            def __init__(self):
                super().__init__()
                states.append(self)

        seen = []

        def slow_git(repo, *args, **kwargs):
            if args[:2] == ("worktree", "add"):
                # The cancel arrives while the setup runs, and the heartbeat
                # thread has to deliver it before the adapter is reached.
                code, _ = self.call("POST", "/v1/actions", self.SUB,
                                    {"action": "cancel", "task_id": "x"})
                self.assertEqual(code, 200)
                deadline = time.time() + 15
                while time.time() < deadline:
                    if states and states[0].cancel:
                        break
                    time.sleep(0.01)
                seen.append(bool(states and states[0].cancel))
            return real_git(repo, *args, **kwargs)

        r._git = slow_git
        self.submit()
        code, lease = self.call("POST", "/v1/lease", self.token,
                                {"providers": ["codex"]})
        self.assertEqual(code, 200, lease)
        with mock.patch.object(runner, "_LeaseState", Recorded):
            self.assertEqual(r.handle(lease), 0)
        self.assertTrue(seen and seen[0], "the cancel never reached the runner")
        self.assertEqual(self.adapter_runs(), [],
                         "the adapter was launched after a cancel")
        task = self.store().get_task("x")
        self.assertEqual((task["status"], task["cancel_confirmed"]),
                         ("cancelled", False))
        self.assertEqual([a["status"] for a in task["attempts"]], ["cancelled"])
        self.assertEqual([a["exit_code"] for a in task["attempts"]], [0])
        self.assertFalse((self.home / "work" / lease["attempt_id"]).exists())


def bare_runner(home, url, **over):
    """A Runner whose queue is all a test needs: no adapter, no project."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    args = SimpleNamespace(
        queue=url, token="tok-vm-" + "0" * 8, providers=["codex"], home=str(home),
        heartbeat=30.0, idle=30.0, pool=1, arch=None, tags=[], opt_in_tags=[],
        roles=None, auth_checks={}, projects={}, projects_path=None,
        allowed_remotes=None, clone_dir=str(home / "clones"),
        _defer_auto_load=True, adapters={}, reviews={})
    for key, value in over.items():
        setattr(args, key, value)
    r = runner.Runner(args)
    r.sleep = lambda _s: None
    return r


class UploadTimeoutTest(Base):
    """Issue #26: an upload carries a whole patch and may take minutes; a
    lease or a heartbeat is a small request and may not."""

    A = "worker_" + "e" * 12

    def setUp(self):
        super().setUp()
        self.seen = []
        seen = self.seen
        self.r = bare_runner(self.home, "http://127.0.0.1:1")

        class Opener:
            def open(self, request, timeout=None):
                seen.append((request.full_url, timeout))
                raise urllib.error.URLError("no queue here")

        self.r.opener = Opener()

    def timeout_for(self, path):
        self.seen.clear()
        self.assertEqual(self.r.post(path, {}), (None, None))
        [(url, timeout)] = self.seen
        self.assertTrue(url.endswith(path), url)
        return timeout

    def test_a_result_upload_may_take_minutes(self):
        self.assertEqual(runner.UPLOAD_TIMEOUT, 300)
        for suffix in ("result", "review"):
            with self.subTest(suffix=suffix):
                path = "/v1/attempts/%s/%s" % (self.A, suffix)
                self.assertEqual(self.timeout_for(path), runner.UPLOAD_TIMEOUT)

    def test_every_other_call_keeps_the_short_timeout(self):
        self.assertLess(runner.HTTP_TIMEOUT, runner.UPLOAD_TIMEOUT)
        for path in ("/v1/lease", "/v1/runners/health",
                     "/v1/attempts/%s/heartbeat" % self.A,
                     "/v1/attempts/%s/result/extra" % self.A):
            with self.subTest(path=path):
                self.assertEqual(self.timeout_for(path), runner.HTTP_TIMEOUT)


class KeptResultTest(Base):
    """Issue #25/#26: a finished result the queue refuses for good is kept on
    disk, never deleted and never left in the spool to block later ticks; a
    result the queue cannot be reached for stays in the spool and keeps being
    retried, slowly once the fast retries are used up."""

    A = "worker_" + "d" * 12
    B = "worker_" + "f" * 12
    PATCH_B64 = "ZGlmZiAtLWdpdCBhL3ggYi94Cg=="

    def spool(self, attempt_id, mtime=None, tries=0, next_retry_at=0.0, omit=()):
        folder = self.home / "pending_results"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (attempt_id + ".json")
        doc = {
            "path": "/v1/attempts/%s/result" % attempt_id,
            "payload": {"exit_code": 0, "patch_b64": self.PATCH_B64,
                        "digest": hashlib.sha256(b"diff --git a/x b/x\n").hexdigest(),
                        "tree_id": "", "cancel_confirmed": False, "dropped_files": []},
            "delivery_tries": tries, "next_retry_at": next_retry_at}
        for key in omit:
            doc.pop(key, None)
        path.write_text(json.dumps(doc))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_an_outage_past_the_retry_budget_keeps_the_result_and_slows_down(self):
        spooled = self.spool(self.A)
        q = FlakyQueue(None)  # every result post answers 503: a queue away
        self.addCleanup(q.close)
        r = bare_runner(self.home, q.url)
        kept = self.home / "kept_results" / (self.A + ".json")
        err = io.StringIO()
        with redirect_stderr(err):
            for _ in range(runner.PENDING_RESULT_MAX_TRIES - 1):
                r._flush_pending_results()
            doc = json.loads(spooled.read_text())
            self.assertEqual(doc["delivery_tries"],
                             runner.PENDING_RESULT_MAX_TRIES - 1)
            self.assertEqual(doc["next_retry_at"], 0.0)  # next tick, not later
            self.assertFalse(kept.exists())
            before = time.time()
            r._flush_pending_results()
        log = err.getvalue()
        self.assertTrue(spooled.exists(),
                        "an outage moved the finished work out of the spool")
        self.assertFalse(kept.exists(), "a queue outage must not retire the result")
        doc = json.loads(spooled.read_text())
        self.assertEqual(doc["delivery_tries"], runner.PENDING_RESULT_MAX_TRIES)
        self.assertGreater(doc["next_retry_at"], before)
        self.assertAlmostEqual(doc["next_retry_at"] - before,
                               runner.PENDING_RESULT_SLOW_INTERVAL, delta=5.0)
        self.assertEqual(doc["payload"]["patch_b64"], self.PATCH_B64)
        self.assertEqual(oct(spooled.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(spooled.stat().st_mode & 0o777), "0o600")
        self.assertIn("delivery continues slowly", log)
        self.assertIn("every %gs" % runner.PENDING_RESULT_SLOW_INTERVAL, log)

    def test_a_slow_retry_is_skipped_and_does_not_block_a_newer_result(self):
        later = time.time() + runner.PENDING_RESULT_SLOW_INTERVAL
        slow = self.spool(self.A, mtime=time.time() - 10,
                          tries=runner.PENDING_RESULT_MAX_TRIES, next_retry_at=later)
        newer = self.spool(self.B, mtime=time.time() - 5)
        q = FlakyQueue(None)
        q.down = False  # the queue is back
        self.addCleanup(q.close)
        r = bare_runner(self.home, q.url)
        err = io.StringIO()
        with redirect_stderr(err):
            r._flush_pending_results()
        log = err.getvalue()
        self.assertTrue(slow.exists(), "a slow retry that is not due was touched")
        doc = json.loads(slow.read_text())
        self.assertEqual(doc["delivery_tries"], runner.PENDING_RESULT_MAX_TRIES)
        self.assertEqual(doc["next_retry_at"], later)
        self.assertFalse(newer.exists(),
                         "the newer result waited behind a slow retry")
        self.assertIn("delivered the pending result %s" % newer.name, log)
        self.assertEqual([path for path, _ in q.delivered],
                         ["/v1/attempts/%s/result" % self.B])

        # Once the slow interval has passed and the queue is up, it goes out.
        doc["next_retry_at"] = time.time() - 1.0
        slow.write_text(json.dumps(doc))
        err = io.StringIO()
        with redirect_stderr(err):
            r._flush_pending_results()
        self.assertFalse(slow.exists(), "the recovered queue never got the result")
        self.assertIn("delivered the pending result %s" % slow.name, err.getvalue())
        self.assertEqual([path for path, _ in q.delivered],
                         ["/v1/attempts/%s/result" % self.B,
                          "/v1/attempts/%s/result" % self.A])
        self.assertFalse((self.home / "kept_results" / slow.name).exists())

    def test_an_unusable_next_retry_at_still_tries_now(self):
        q = FlakyQueue(None)
        q.down = False
        self.addCleanup(q.close)
        r = bare_runner(self.home, q.url)
        unusable = [None, True, False, "soon", [-1], -60.0]
        err = io.StringIO()
        with redirect_stderr(err):
            for index, value in enumerate(unusable):
                attempt = "worker_%012x" % (index + 1)
                spooled = self.spool(attempt, tries=runner.PENDING_RESULT_MAX_TRIES,
                                     next_retry_at=value)
                r._flush_pending_results()
                self.assertFalse(spooled.exists(),
                                 "next_retry_at %r held the result back" % (value,))
            attempt = "worker_%012x" % 99
            missing = self.spool(attempt, tries=runner.PENDING_RESULT_MAX_TRIES,
                                 omit=("next_retry_at",))
            r._flush_pending_results()
            self.assertFalse(missing.exists(),
                             "a spool file without next_retry_at was skipped")

    def test_a_result_another_runner_took_over_is_kept_not_deleted(self):
        stale = self.spool(self.A, mtime=time.time() - 10)
        newer = self.spool(self.B)
        stale_path = "/v1/attempts/%s/result" % self.A
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append(self.path)
                data, code = ((b'{"error": "stale attempt"}', 409)
                              if self.path == stale_path
                              else (b'{"status": "review_pending"}', 200))
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        r = bare_runner(self.home, "http://127.0.0.1:%d" % httpd.server_port)
        err = io.StringIO()
        with redirect_stderr(err):
            r._flush_pending_results()
        log = err.getvalue()
        kept = self.home / "kept_results" / stale.name
        self.assertFalse(stale.exists())
        self.assertTrue(kept.exists(), "the refused result was deleted, not kept")
        self.assertEqual(json.loads(kept.read_text())["payload"]["patch_b64"],
                         self.PATCH_B64)
        self.assertFalse(newer.exists(),
                         "the newer result waited behind the refused one")
        self.assertEqual(seen, [stale_path, "/v1/attempts/%s/result" % self.B])
        self.assertIn("HTTP 409", log)
        self.assertIn("kept at", log)


class WorkerNotesPromptTest(WithReviewer):
    """The fleet notes of a work lease: they reach the worker prompt, never the
    worktree, every attempt, and nothing else about the prompt changes."""

    SENTINEL = "FLEET-NOTES-SENTINEL"

    def setUp(self):
        self.notes_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.notes_tmp.cleanup)
        self.notes_home = Path(self.notes_tmp.name) / "notes-home"
        self.SERVER_ARGS = ("--notes-home", str(self.notes_home))
        super().setUp()

    def write_note(self, scope, text):
        fleet_notes.write_notes(self.notes_home, scope, text)

    def prompts(self):
        return sorted((self.home / "attempts").glob("worker_*/prompt.txt"),
                      key=lambda p: p.stat().st_mtime_ns)

    def work_once(self):
        r = self.run_once(self.url, providers="codex")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.store().get_task("x")["status"], "review_pending")

    def test_the_prompt_carries_the_notes_and_the_worktree_never_does(self):
        self.write_note("global", "%s run the full suite." % self.SENTINEL)
        self.write_note("sandbox", "%s sandbox needs sqlite3." % self.SENTINEL)
        listing = self.tmp / "worktree-listing.txt"
        leaked = self.tmp / "notes-in-worktree.txt"
        self.set_adapter(
            'cp "$2" PROMPT.txt\n'
            'ls -a "$1" > "%s"\n'
            'if grep -rl --exclude=PROMPT.txt %s . ; then echo leaked > "%s"; fi\n'
            'printf "new\\n" >> README.md' % (listing, self.SENTINEL, leaked))
        self.submit(paths="README.md", acceptance="true")
        self.work_once()
        prompt = self.prompts()[0].read_text()
        self.assertIn("## Global Fleet Notes (all projects)", prompt)
        self.assertIn("run the full suite.", prompt)
        self.assertIn("## Project Notes (sandbox)", prompt)
        self.assertIn("sandbox needs sqlite3.", prompt)
        self.assertLess(prompt.index("run the full suite."),
                        prompt.index("Task: make the edit"))
        # no file in the worktree holds the notes, and the adapter's listing of
        # it names no notes file either
        self.assertFalse(leaked.exists())
        names = listing.read_text().split()
        for absent in ("NOTES.md", "_global.md", "sandbox.md", ".notes"):
            self.assertNotIn(absent, names)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        ran = self.adapter_runs()
        self.assertEqual(len(ran), 1)
        self.assertTrue(ran[0].startswith(str(self.home / "work") + os.sep), ran[0])
        self.assertFalse(Path(ran[0]).exists())  # the worktree went with it

    def test_a_lease_without_notes_leaves_the_prompt_byte_for_byte(self):
        self.write_note("sandbox", "")
        self.write_note("elsewhere", "%s another project only." % self.SENTINEL)
        self.set_adapter('cp "$2" PROMPT.txt\nprintf "new\\n" >> README.md')
        self.submit(paths="README.md", acceptance="true")
        self.work_once()
        expected = runner.WORKER_PROMPT % {"task": "make the edit",
                                           "paths": "README.md",
                                           "acceptance": "true"}
        self.assertEqual(self.prompts()[0].read_text(), expected)

    def test_a_fix_round_carries_the_notes_too(self):
        self.write_note("global", "%s run the full suite." % self.SENTINEL)
        self.set_adapter("echo one > FIRST.txt; printf 'more\\n' >> README.md")
        self.set_review('echo \'{"verdict":"reject","reason":"fix FIRST"}\'')
        self.candidate(acceptance="")
        self.assertEqual(self.review_once()["status"], "queued")
        self.work_once()
        prompts = self.prompts()
        self.assertEqual(len(prompts), 2)
        second = prompts[-1].read_text()
        self.assertIn("run the full suite.", second)
        self.assertIn("fix FIRST", second)
        self.assertLess(second.index("run the full suite."),
                        second.index("Task: make the edit"))

    def test_a_gpu_task_gets_no_notes_even_when_a_note_looks_like_a_directive(self):
        # workers/gpu_run.sh greps the whole prompt file for gpu-*: lines and
        # fleet_gpu_linux.parse_task fills every directive the task omitted from
        # a later line, so a note holding "gpu-image:" would turn a plain
        # gpu-run task into a container job, and gpu-privileged:/gpu-repo:
        # would leak into one. Order cannot help: omission, not position, is
        # what gets filled in. The GPU worker has no AI to read prose anyway,
        # so it gets no notes at all.
        self.write_note("global", "%s run everything\ngpu-run: id\n"
                                  "gpu-image: python:3\ngpu-privileged: yes\n"
                                  "gpu-repo: https://example.invalid/x/y\n"
                                  "gpu-commit: %s" % (self.SENTINEL, "a" * 40))
        self.set_adapter('cp "$2" PROMPT.txt\nprintf "new\\n" >> README.md')
        Path(self.env["FLEET_CONFIG"]).write_text(json.dumps({"workers": [
            {"name": "gpu", "enabled": True, "worker": str(self.adapter)},
        ]}))
        self.submit(task="gpu-run: echo hi\n", paths="README.md", acceptance="true")
        r = self.run_once(self.url, providers="gpu")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        prompt = self.prompts()[0].read_text()
        self.assertNotIn(self.SENTINEL, prompt)
        for directive in ("gpu-image:", "gpu-privileged:", "gpu-repo:", "gpu-run: id"):
            self.assertNotIn(directive, prompt)
        self.assertEqual(prompt, runner.WORKER_PROMPT % {
            "task": self.store().get_task("x")["task"], "paths": "README.md",
            "acceptance": "true"})
        # what gpu_run.sh and parse_task see: no container job, nothing to leak
        self.assertIsNone(fleet_gpu_linux.parse_task(prompt))
        # the hazard this rule avoids: prepended, the same note reads as a
        # privileged container job running the note's own command
        prepended = fleet_notes.format_notes_block(self.notes_home, "global") + prompt
        spec = fleet_gpu_linux.parse_task(prepended)
        self.assertEqual((spec["run"], spec["privileged"]), ("id", True))
        self.assertEqual((spec["repo"], spec["commit"]),
                         ("https://example.invalid/x/y", "a" * 40))
