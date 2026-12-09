"""Behavioral tests for --require-known-project on the shared fleet queue."""

import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import select
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import fleet_queue_cli
import queue_server
from queue_store import QueueStore

ROOT = Path(__file__).resolve().parent
SHA = "a" * 40
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ENV_KEYS = (
    "FLEET_QUEUE_URL",
    "FLEET_QUEUE_TOKEN",
    "FLEET_QUEUE_PROJECTS",
    "FLEET_CLIENT_CONFIG",
)


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _expected_error(name):
    return {
        "error": "unknown project %s: not registered and served by no runner (fleet project add)"
        % name,
    }


def _clean_env():
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
    )
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True
    ).stdout


def _make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("repo\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return _git(path, "rev-parse", "HEAD").decode("utf-8").strip()


def _http_call(base, method, path, token=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token is not None:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


class _Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class _QuietHandler(queue_server.Handler):
    def _log(self, status):
        method = self.command if self.command in queue_server._METHODS else "-"
        self.server.recorded_logs.append("%s %s %d" % (method, self._pattern, status))


class _SubprocessServer:
    """Run queue_server.py on 127.0.0.1 port 0 without sleeping."""

    def __init__(self, tmp, tokens_path, extra_args=()):
        self.err_path = tmp / "server.err"
        self._err_fh = self.err_path.open("w", encoding="utf-8")
        argv = [
            sys.executable,
            str(ROOT / "queue_server.py"),
            "--host", "127.0.0.1",
            "--port", "0",
            "--home", str(tmp / "home"),
            "--tokens", str(tokens_path),
            *extra_args,
        ]
        self.proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=self._err_fh,
            stdin=subprocess.DEVNULL,
            env=_clean_env(),
        )
        self.base = None

    def wait_listening(self, timeout=10.0):
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise AssertionError("queue_server did not print listening address")
        line = self.proc.stdout.readline().decode("utf-8", "replace")
        match = re.search(r"listening on (http://127\.0\.0\.1:\d+)", line)
        if not match:
            self._err_fh.flush()
            raise AssertionError(
                "unexpected queue_server output %r: %s"
                % (line, self.err_path.read_text(encoding="utf-8"))
            )
        self.base = match.group(1)
        return self.base

    def stop(self):
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        finally:
            if self.proc.stdout is not None:
                self.proc.stdout.close()
            self._err_fh.close()

    def stderr_text(self):
        return self.err_path.read_text(encoding="utf-8")


class QueueKnownProjectTest(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_dir.name)
        self.clock = _Clock()
        self.tok_submit = "sub-" + secrets.token_hex(16)
        self.tok_actions = "act-" + secrets.token_hex(16)
        self.tok_a = "runa-" + secrets.token_hex(16)
        self.tok_b = "runb-" + secrets.token_hex(16)
        self.tokens_path = self.tmp / "tokens.json"
        self.tokens_path.write_text(
            json.dumps({
                "submit": [_sha256(self.tok_submit)],
                "actions": [_sha256(self.tok_actions)],
                "runners": {
                    "runner-a": _sha256(self.tok_a),
                    "runner-b": _sha256(self.tok_b),
                },
            }),
            encoding="utf-8",
        )
        os.chmod(self.tokens_path, 0o600)
        self.token_entries = queue_server.load_tokens(str(self.tokens_path))
        self._servers = []
        self._subprocs = []

    def tearDown(self):
        try:
            for srv, thread in reversed(self._servers):
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5)
                logs = "\n".join(srv.recorded_logs)
                for tok in (self.tok_submit, self.tok_actions, self.tok_a, self.tok_b):
                    self.assertNotIn(tok, logs)
            for proc_srv in reversed(self._subprocs):
                proc_srv.stop()
                err = proc_srv.stderr_text()
                for tok in (self.tok_submit, self.tok_actions, self.tok_a, self.tok_b):
                    self.assertNotIn(tok, err)
        finally:
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self._tmp_dir.cleanup()

    def _start_server(self, name="default", *, store_require=False, server_require=None):
        db_path = str(self.tmp / ("%s.db" % name))
        store = QueueStore(db_path, clock=self.clock, require_known_project=store_require)
        kwargs = {
            "lease_seconds": 120,
            "client_timeout": 10.0,
            "request_deadline": 20.0,
        }
        if server_require is not None:
            kwargs["require_known_project"] = server_require
        srv = queue_server.QueueHTTPServer(
            ("127.0.0.1", 0), _QuietHandler, store, self.token_entries, **kwargs
        )
        srv.recorded_logs = []
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self._servers.append((srv, thread))
        return "http://127.0.0.1:%d" % srv.server_address[1], srv, store

    def _start_subprocess_server(self, subdir, extra_args=()):
        run_dir = self.tmp / subdir
        run_dir.mkdir(parents=True, exist_ok=True)
        proc_srv = _SubprocessServer(run_dir, self.tokens_path, extra_args=extra_args)
        self._subprocs.append(proc_srv)
        base = proc_srv.wait_listening()
        return base, proc_srv

    def _task_body(self, project, task_id="t1"):
        return {
            "id": task_id,
            "project": project,
            "base_sha": SHA,
            "task": "work on " + project,
        }

    def test_1_require_known_project_flag_and_option(self):
        # Default store and server options are OFF.
        _, default_srv, default_store = self._start_server("default_off")
        self.assertFalse(default_srv.require_known_project)
        self.assertEqual(default_store.submit("anything", SHA, "task", task_id="t0"), "t0")

        # Store option ON refuses unknown projects directly and via server constructor.
        strict_store = QueueStore(
            str(self.tmp / "strict_store.db"), clock=self.clock, require_known_project=True
        )
        with self.assertRaises(ValueError) as ctx:
            strict_store.submit("nope", SHA, "task", task_id="t1")
        self.assertEqual(str(ctx.exception), _expected_error("nope")["error"])

        # Server constructor option ON enables enforcement even with a default store.
        base_on, srv_on, _ = self._start_server("ctor_on", server_require=True)
        self.assertTrue(srv_on.require_known_project)
        self.assertEqual(
            _http_call(base_on, "POST", "/v1/tasks", self.tok_submit, self._task_body("nope")),
            (400, _expected_error("nope")),
        )

        # CLI flag --require-known-project turns enforcement ON; default CLI is OFF.
        cli_on_base, _ = self._start_subprocess_server("cli_on", ("--require-known-project",))
        self.assertEqual(
            _http_call(cli_on_base, "POST", "/v1/tasks", self.tok_submit, self._task_body("nope")),
            (400, _expected_error("nope")),
        )
        cli_off_base, _ = self._start_subprocess_server("cli_off")
        self.assertEqual(
            _http_call(cli_off_base, "POST", "/v1/tasks", self.tok_submit, self._task_body("nope")),
            (201, {"id": "t1"}),
        )

    def test_2_accepts_registered_or_runner_served_project(self):
        base, _, _ = self._start_server("known_sources", server_require=True)

        # Registered project is accepted.
        code, _ = _http_call(
            base, "POST", "/v1/projects", self.tok_submit,
            {"name": "registered", "url": "https://github.com/org/registered"},
        )
        self.assertEqual(code, 201)
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit,
                       self._task_body("registered", "t_reg")),
            (201, {"id": "t_reg"}),
        )

        # Runner-local project (not registered, present in a runner's latest projects) is accepted.
        code, _ = _http_call(
            base, "POST", "/v1/lease", self.tok_a,
            {"providers": ["codex"], "projects": {"sandbox": ["work"]}},
        )
        self.assertEqual(code, 204)
        code, _ = _http_call(
            base, "POST", "/v1/lease", self.tok_b,
            {"providers": ["vibe"], "projects": {"review-only": ["review"]}},
        )
        self.assertEqual(code, 204)

        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit,
                       self._task_body("sandbox", "t_sb")),
            (201, {"id": "t_sb"}),
        )
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit,
                       self._task_body("review-only", "t_rev")),
            (201, {"id": "t_rev"}),
        )

        # Dropping a project from the runner's latest lease makes it unknown again.
        code, _ = _http_call(
            base, "POST", "/v1/lease", self.tok_a,
            {"providers": ["codex"], "projects": {}},
        )
        self.assertEqual(code, 204)
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit,
                       self._task_body("sandbox", "t_sb2")),
            (400, _expected_error("sandbox")),
        )

    def test_3_unknown_project_refused_with_400_and_not_stored(self):
        base, _, _ = self._start_server("refuse_unknown", server_require=True)

        for proj, tid in (("typo-proj", "t_typo"), ("my_proj.1", "t_dot")):
            code, resp = _http_call(
                base, "POST", "/v1/tasks", self.tok_submit, self._task_body(proj, tid)
            )
            self.assertEqual(code, 400)
            self.assertEqual(resp, _expected_error(proj))
            self.assertEqual(_http_call(base, "GET", "/v1/tasks/" + tid, self.tok_submit)[0], 404)

        self.assertEqual(_http_call(base, "GET", "/v1/tasks", self.tok_submit), (200, []))

    def test_4_null_runner_projects_does_not_allow_unknown(self):
        base, _, _ = self._start_server("null_projects", server_require=True)

        # Legacy runner omits "projects", recording projects=None.
        code, _ = _http_call(base, "POST", "/v1/lease", self.tok_a, {"providers": ["codex"]})
        self.assertEqual(code, 204)

        # Runner-b advertises a project, then falls back to legacy lease (resets projects to None).
        code, _ = _http_call(
            base, "POST", "/v1/lease", self.tok_b,
            {"providers": ["vibe"], "projects": {"ephemeral": ["work"]}},
        )
        self.assertEqual(code, 204)
        code, _ = _http_call(base, "POST", "/v1/lease", self.tok_b, {"providers": ["vibe"]})
        self.assertEqual(code, 204)

        code, runners = _http_call(base, "GET", "/v1/runners", self.tok_submit)
        self.assertEqual(code, 200)
        self.assertEqual({r["runner"]: r["projects"] for r in runners},
                         {"runner-a": None, "runner-b": None})

        for proj, tid in (("anything", "t_any"), ("ephemeral", "t_eph")):
            self.assertEqual(
                _http_call(base, "POST", "/v1/tasks", self.tok_submit, self._task_body(proj, tid)),
                (400, _expected_error(proj)),
            )
        self.assertEqual(_http_call(base, "GET", "/v1/tasks", self.tok_submit), (200, []))

    def test_5_flag_off_accepts_unknown_project(self):
        base, _, _ = self._start_server("flag_off")
        self.assertEqual(
            _http_call(base, "GET", "/v1/projects", self.tok_submit),
            (200, {"projects": []}),
        )
        self.assertEqual(_http_call(base, "GET", "/v1/runners", self.tok_submit), (200, []))

        code, resp = _http_call(
            base, "POST", "/v1/tasks", self.tok_submit, self._task_body("unregistered-proj", "tu")
        )
        self.assertEqual((code, resp), (201, {"id": "tu"}))

        code, task = _http_call(base, "GET", "/v1/tasks/tu", self.tok_submit)
        self.assertEqual(code, 200)
        self.assertEqual((task["project"], task["status"]), ("unregistered-proj", "queued"))

    def test_6_cli_shows_unknown_project_error(self):
        base, _ = self._start_subprocess_server("cli_test", ("--require-known-project",))

        repo = self.tmp / "ghost-repo"
        _make_repo(repo)
        token_file = self.tmp / "submit.token"
        token_file.write_text(self.tok_submit + "\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
        projects_file = self.tmp / "projects.json"
        projects_file.write_text(
            json.dumps({"projects": [{"name": "ghost-proj", "path": str(repo)}]}),
            encoding="utf-8",
        )

        os.environ["FLEET_QUEUE_URL"] = base
        os.environ["FLEET_QUEUE_TOKEN"] = str(token_file)
        os.environ["FLEET_QUEUE_PROJECTS"] = str(projects_file)
        os.environ["FLEET_CLIENT_CONFIG"] = str(self.tmp / "nonexistent-config.json")

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fleet_queue_cli.main(["submit", "--repo", str(repo), "--task", "fix bug"])

        self.assertEqual(rc, 1)
        stderr_text = err.getvalue()
        self.assertIn("unknown project ghost-proj", stderr_text)
        self.assertNotIn(self.tok_submit, out.getvalue() + stderr_text)
        self.assertEqual(_http_call(base, "GET", "/v1/tasks", self.tok_submit), (200, []))

    def test_7_registering_or_leasing_makes_submit_succeed(self):
        base, _, _ = self._start_server("become_known", server_require=True)

        # Path A: registering via POST /v1/projects makes the same submit succeed.
        reg_body = self._task_body("proj-reg", "t_reg")
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit, reg_body),
            (400, _expected_error("proj-reg")),
        )
        code, _ = _http_call(
            base, "POST", "/v1/projects", self.tok_submit,
            {"name": "proj-reg", "url": "https://github.com/org/proj-reg"},
        )
        self.assertEqual(code, 201)
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit, reg_body),
            (201, {"id": "t_reg"}),
        )

        # Path B: a runner leasing with the project in "projects" makes the same submit succeed.
        local_body = self._task_body("proj-local", "t_local")
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit, local_body),
            (400, _expected_error("proj-local")),
        )
        code, _ = _http_call(
            base, "POST", "/v1/lease", self.tok_a,
            {"providers": ["codex"], "projects": {"proj-local": ["work"]}},
        )
        self.assertEqual(code, 204)
        self.assertEqual(
            _http_call(base, "POST", "/v1/tasks", self.tok_submit, local_body),
            (201, {"id": "t_local"}),
        )

        code, tasks = _http_call(base, "GET", "/v1/tasks", self.tok_submit)
        self.assertEqual(code, 200)
        self.assertEqual({t["id"]: t["status"] for t in tasks},
                         {"t_reg": "queued", "t_local": "queued"})


if __name__ == "__main__":
    unittest.main()
