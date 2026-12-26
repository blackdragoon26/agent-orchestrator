"""Behavioral tests for runner.py project reloading, auto-cloning, roles,
base fetching, acceptance_prefix, and 400 rollback safety."""

import base64
import contextlib
import hashlib
import io
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import runner

ROOT = Path(__file__).resolve().parent


def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
    )
    return subprocess.run(
        ["git", *args], cwd=str(cwd), env=env, check=True,
        capture_output=True, text=True,
    ).stdout.strip()


def _init_repo(path, filename="README.md", content="hello\n"):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / filename).write_text(content, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return _git(path, "rev-parse", "HEAD")


class _Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


class _FakeQueue:
    """Local HTTP queue server on 127.0.0.1:0 recording every request."""

    def __init__(self, *, projects=None, lease_handler=None, projects_handler=None):
        self.projects = list(projects or [])
        self.leases = []
        self.lease_handler = lease_handler
        self.projects_handler = projects_handler
        self.requests = []
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, payload):
                if payload is None:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if isinstance(payload, (bytes, bytearray)):
                    raw = bytes(payload)
                    ctype = "text/plain"
                else:
                    raw = json.dumps(payload).encode("utf-8")
                    ctype = "application/json"
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                auth = self.headers.get("Authorization")
                with fake._lock:
                    fake.requests.append(("GET", self.path, None, auth))
                if self.path == "/v1/projects":
                    if fake.projects_handler is not None:
                        code, body = fake.projects_handler()
                        self._send(code, body)
                        return
                    self._send(200, {"projects": fake.projects})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    parsed = json.loads(raw.decode("utf-8")) if raw else None
                except (UnicodeDecodeError, ValueError):
                    parsed = raw
                auth = self.headers.get("Authorization")
                with fake._lock:
                    fake.requests.append(("POST", self.path, parsed, auth))
                if self.path == "/v1/lease":
                    if fake.lease_handler is not None:
                        code, body = fake.lease_handler(parsed)
                        self._send(code, body)
                        return
                    with fake._lock:
                        next_lease = fake.leases.pop(0) if fake.leases else None
                    if next_lease is None:
                        self._send(204, None)
                    else:
                        self._send(200, next_lease)
                    return
                if self.path.endswith("/heartbeat"):
                    self._send(200, {"cancel": False})
                    return
                if self.path.endswith("/result"):
                    self._send(200, {"status": "review_pending"})
                    return
                if self.path.endswith("/review"):
                    self._send(200, {"status": "ready"})
                    return
                if self.path.endswith("/placement"):
                    self._send(200, {"ok": True})
                    return
                self._send(200, {"ok": True})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)

    def posts(self, path=None):
        with self._lock:
            return [
                (p, body) for m, p, body, _ in self.requests
                if m == "POST" and (path is None or p == path)
            ]

    def gets(self, path=None):
        with self._lock:
            return [
                p for m, p, _, _ in self.requests
                if m == "GET" and (path is None or p == path)
            ]


class RunnerProjectsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.home = self.tmp / "runner-home"
        self.home.mkdir()
        self.clone_dir = self.tmp / "clones"
        self.fake_user_home = self.tmp / "user-home"
        self.fake_user_home.mkdir()

        self.repo = self.tmp / "alpha"
        self.base = _init_repo(self.repo)

        self.adapter = self.tmp / "worker.sh"
        self.set_script(self.adapter, 'cd "$1"\ntouch EDITED.txt')
        self.reviewer = self.tmp / "review.sh"
        self.set_script(
            self.reviewer,
            'echo \'{"verdict":"pass","reason":"ok"}\'',
        )

        self.excl_file = self.tmp / "excl.json"
        self.excl_file.write_text(
            json.dumps({"paths": [], "processes": []}), encoding="utf-8"
        )
        self.workers_file = self.tmp / "workers.json"
        self.workers_file.write_text(json.dumps({"workers": [
            {"name": "codex", "enabled": True,
             "worker": str(self.adapter), "review": str(self.reviewer)},
        ]}), encoding="utf-8")

        self.token = "tok-proj-" + secrets.token_hex(16)
        self.token_file = self.tmp / "runner.token"
        self.token_file.write_text(self.token + "\n", encoding="utf-8")
        os.chmod(self.token_file, 0o600)

        self.projects_file = self.tmp / "projects.json"
        self.write_projects([{"name": "alpha", "path": str(self.repo)}])

        # Isolate guardrails / config env and restore in tearDown.
        self._saved_env = {
            k: os.environ.get(k) for k in ("FLEET_EXCLUSIONS", "FLEET_CONFIG")
        }
        os.environ["FLEET_EXCLUSIONS"] = str(self.excl_file)
        os.environ["FLEET_CONFIG"] = str(self.workers_file)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def set_script(self, path, body):
        Path(path).write_text("#!/usr/bin/env bash\nset -u\n" + body + "\n",
                              encoding="utf-8")
        os.chmod(path, 0o755)

    def write_projects(self, entries):
        self.projects_file.write_text(
            json.dumps({"projects": entries}), encoding="utf-8"
        )

    def start_queue(self, **kwargs):
        q = _FakeQueue(**kwargs)
        self.addCleanup(q.close)
        return q

    def make_runner(self, queue_url, *, allowed_remotes=None, clock=None,
                    sleep=None, clone_fn=None, fetch_fn=None,
                    projects_path=None, projects=None):
        p_path = self.projects_file if projects_path is None else projects_path
        if projects is None:
            loaded = runner._load_projects(p_path) if p_path is not None else {}
        else:
            loaded = projects
        args = types.SimpleNamespace(
            queue=queue_url,
            token=self.token,
            providers=["codex"],
            adapters={"codex": self.adapter},
            reviews={"codex": self.reviewer},
            projects=loaded,
            projects_path=str(p_path) if p_path is not None else None,
            allowed_remotes=allowed_remotes,
            clone_dir=str(self.clone_dir),
            home=str(self.home),
            heartbeat=5.0,
            idle=1.0,
        )
        return runner.Runner(
            args, clock=clock, sleep=sleep, clone_fn=clone_fn, fetch_fn=fetch_fn
        )

    def make_worker_lease(self, **over):
        lease = {
            "attempt_id": "worker_" + "1" * 12,
            "task_id": "t1",
            "kind": "worker",
            "provider": "codex",
            "project": "alpha",
            "base_sha": self.base,
            "task": "edit file",
            "paths": "",
            "acceptance": "",
            "work_limit": 60,
            "revisions": 0,
            "last_feedback": None,
        }
        lease.update(over)
        return lease

    def make_review_lease(self, repo=None, base_sha=None, **over):
        repo = Path(repo or self.repo)
        base_sha = base_sha or self.base
        wt = self.tmp / ("patch-build-" + secrets.token_hex(4))
        _git(self.tmp, "clone", "-q", str(repo), str(wt))
        _git(wt, "checkout", "-q", "--detach", base_sha)
        (wt / "EDITED.txt").write_text("ok\n", encoding="utf-8")
        _git(wt, "add", "-A")
        patch = subprocess.run(
            ["git", "diff", "--cached", "--binary", "--no-renames", base_sha],
            cwd=str(wt), check=True, capture_output=True,
        ).stdout
        tree_id = _git(wt, "write-tree")
        shutil.rmtree(wt)
        lease = {
            "attempt_id": "review_" + "2" * 12,
            "task_id": "t1",
            "kind": "review",
            "provider": "codex",
            "project": "alpha",
            "base_sha": base_sha,
            "task": "edit file",
            "paths": "",
            "acceptance": "true",
            "work_limit": 60,
            "revisions": 0,
            "last_feedback": None,
            "patch_b64": base64.b64encode(patch).decode("ascii"),
            "digest": hashlib.sha256(patch).hexdigest(),
            "tree_id": tree_id,
        }
        lease.update(over)
        return lease

    # -- Behavior 1 -----------------------------------------------------------

    def test_1_reloads_projects_and_merges_auto(self):
        repo_b = self.tmp / "beta"
        _init_repo(repo_b)
        repo_auto_alpha = self.tmp / "auto-alpha"
        _init_repo(repo_auto_alpha)
        repo_gamma = self.tmp / "gamma"
        _init_repo(repo_gamma)

        # Write projects.auto.json with a colliding name ("alpha") and a unique name ("gamma").
        auto_file = self.home / "projects.auto.json"
        auto_file.write_text(json.dumps({"projects": [
            {"name": "alpha", "path": str(repo_auto_alpha),
             "url": "https://github.com/owner/alpha", "roles": ["review"]},
            {"name": "gamma", "path": str(repo_gamma),
             "url": "https://github.com/owner/gamma"},
        ]}), encoding="utf-8")

        q = self.start_queue()
        r = self.make_runner(q.url)

        # Cycle 1: alpha comes from --projects (wins over auto), gamma from auto.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            r.lease()
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(r.projects["alpha"]["path"], str(self.repo))
        self.assertEqual(r.projects["alpha"]["roles"], ["work", "review"])
        sent1 = q.posts("/v1/lease")[0][1]["projects"]
        self.assertEqual(sent1, {
            "alpha": ["work", "review"],
            "gamma": ["work", "review"],
        })

        # Edit --projects: add beta with ["work"], plus invalid entries (bad roles, bad prefix).
        self.write_projects([
            {"name": "alpha", "path": str(self.repo), "roles": ["review"]},
            {"name": "beta", "path": str(repo_b), "roles": ["work"]},
            {"name": "bad_roles", "path": str(repo_b), "roles": ["admin"]},
            {"name": "dup_roles", "path": str(repo_b), "roles": ["work", "work"]},
            {"name": "bad_prefix", "path": str(repo_b), "acceptance_prefix": 123},
            {"name": "bad_quote", "path": str(repo_b), "acceptance_prefix": "env 'unclosed"},
        ])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            r.lease()
        lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 4, err.getvalue())
        self.assertNotIn(self.token, err.getvalue())
        sent2 = q.posts("/v1/lease")[1][1]["projects"]
        self.assertEqual(sent2, {
            "alpha": ["review"],
            "beta": ["work"],
            "gamma": ["work", "review"],
        })

        # Corrupt --projects file: keep last good manual set and log exactly one stderr line.
        self.projects_file.write_text("{not valid json", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            r.lease()
        lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, err.getvalue())
        sent3 = q.posts("/v1/lease")[2][1]["projects"]
        self.assertEqual(sent3, {
            "alpha": ["review"],
            "beta": ["work"],
            "gamma": ["work", "review"],
        })

        # Make --projects unreadable (missing): still keeps last good set, logs one stderr line.
        self.projects_file.unlink()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            r.lease()
        lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, err.getvalue())
        sent4 = q.posts("/v1/lease")[3][1]["projects"]
        self.assertEqual(sent4, sent3)

    # -- Behavior 2 -----------------------------------------------------------

    def test_2_lease_sends_existing_git_worktrees(self):
        plain_dir = self.tmp / "not-a-repo"
        plain_dir.mkdir()
        missing_dir = self.tmp / "does-not-exist"
        bare_dir = self.tmp / "bare.git"
        bare_dir.mkdir()
        _git(bare_dir, "init", "--bare", "-q")
        repo_work_only = self.tmp / "work-only"
        _init_repo(repo_work_only)
        repo_none = self.tmp / "no-roles"
        _init_repo(repo_none)

        self.write_projects([
            {"name": "alpha", "path": str(self.repo)},
            {"name": "workonly", "path": str(repo_work_only), "roles": ["work"]},
            {"name": "noroles", "path": str(repo_none), "roles": []},
            {"name": "plain", "path": str(plain_dir)},
            {"name": "missing", "path": str(missing_dir)},
            {"name": "bare", "path": str(bare_dir)},
        ])
        q = self.start_queue()
        r = self.make_runner(q.url)
        r.lease()

        sent = q.posts("/v1/lease")[0][1]
        self.assertEqual(sent["providers"], ["codex"])
        self.assertEqual(sent["projects"], {
            "alpha": ["work", "review"],
            "workonly": ["work"],
            "noroles": [],
        })

    # -- Behavior 3 -----------------------------------------------------------

    def test_3_sync_rate_limit_validation_and_errors(self):
        clock = _Clock(1000.0)
        # Without --allowed-remotes: never calls GET /v1/projects.
        q_no = self.start_queue(projects=[
            {"name": "newproj", "url": "https://github.com/owner/newproj"},
        ])
        r_no = self.make_runner(q_no.url, allowed_remotes=None, clock=clock)
        r_no.lease()
        self.assertEqual(q_no.gets("/v1/projects"), [])

        # Invalid --allowed-remotes files are rejected at load time.
        bad_remotes = self.tmp / "bad-remotes.json"
        for bad_doc in (
            {"prefixes": ["http://github.com/owner/"]},
            {"prefixes": ["https://github.com/owner"]},
            {"prefixes": ["https:///"]},
            {"prefixes": ["https://user@github.com/owner/"]},
            {"prefixes": "https://github.com/owner/"},
            {},
        ):
            bad_remotes.write_text(json.dumps(bad_doc), encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(runner._load_allowed_remotes(bad_remotes), bad_doc)

        # With --allowed-remotes: rate-limited to once per 60 s, disallowed logged once per name,
        # GET /v1/projects errors log one line and keep running.
        sync_error = {"fail": False}

        def projects_handler():
            if sync_error["fail"]:
                return 500, {"error": "boom"}
            return 200, {"projects": [
                {"name": "alpha", "url": "https://evil.example/alpha"},  # already loaded -> skip
                {"name": "bad_http", "url": "http://github.com/owner/repo"},
                {"name": "bad_user", "url": "https://u:p@github.com/owner/repo"},
                {"name": "bad_dotdot", "url": "https://github.com/owner/../other/repo"},
                {"name": "bad_query", "url": "https://github.com/owner/repo?x=1"},
                {"name": "bad_frag", "url": "https://github.com/owner/repo#main"},
                {"name": "bad_dash", "url": "-https://github.com/owner/repo"},
                {"name": "bad_prefix", "url": "https://github.com/owner2/repo"},
                {"name": "bad_escape", "url": "https://github.com/owner/ok", },
                {"name": "../escape", "url": "https://github.com/owner/escape"},
            ]}

        # Only bad_escape is valid+allowed; let's inspect cloned calls.
        cloned = []

        def fake_clone(url, tmpdir):
            cloned.append((url, tmpdir))
            _init_repo(tmpdir)

        q = self.start_queue(projects_handler=projects_handler)
        r = self.make_runner(
            q.url,
            allowed_remotes=("https://github.com/owner/",),
            clock=clock,
            clone_fn=fake_clone,
        )

        # First lease triggers first sync.
        err1 = io.StringIO()
        with contextlib.redirect_stderr(err1):
            r.lease()
        self.assertEqual(len(q.gets("/v1/projects")), 1)
        self.assertEqual([u for u, _ in cloned], ["https://github.com/owner/ok"])
        logged1 = [ln for ln in err1.getvalue().splitlines() if ln.strip()]
        # 7 disallowed names (alpha already loaded; ../escape invalid name; bad_escape allowed)
        self.assertEqual(len(logged1), 7, err1.getvalue())
        self.assertNotIn("alpha", err1.getvalue())

        # 59 s later: no second sync yet.
        clock.advance(59.0)
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            r.lease()
        self.assertEqual(len(q.gets("/v1/projects")), 1)
        self.assertEqual(err2.getvalue(), "")

        # 1 s later (60 s total): second sync runs, disallowed names NOT logged again!
        clock.advance(1.0)
        err3 = io.StringIO()
        with contextlib.redirect_stderr(err3):
            r.lease()
        self.assertEqual(len(q.gets("/v1/projects")), 2)
        self.assertEqual(err3.getvalue(), "")
        self.assertEqual(len(cloned), 1)

        # 60 s later with GET /v1/projects returning 500: logs one line, lease still runs!
        sync_error["fail"] = True
        clock.advance(60.0)
        err4 = io.StringIO()
        with contextlib.redirect_stderr(err4):
            lease, error = r.lease()
        self.assertIsNone(error)
        self.assertIsNone(lease)
        self.assertEqual(len(q.gets("/v1/projects")), 3)
        self.assertEqual(len(q.posts("/v1/lease")), 4)
        logged4 = [ln for ln in err4.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(logged4), 1, err4.getvalue())
        self.assertNotIn(self.token, err4.getvalue())

    # -- Behavior 4 -----------------------------------------------------------

    def test_4_clone_argv_env_auto_json_existing_and_backoff(self):
        # Pure functions: URL validation, prefix check, clone argv, git env scrubbing.
        self.assertTrue(runner.is_valid_remote_url("https://github.com/owner/repo.git"))
        for bad in (
            "http://github.com/owner/repo",
            "file:///tmp/repo",
            "https://user@github.com/owner/repo",
            "https://user:pass@github.com/owner/repo",
            "https://github.com/owner/../evil/repo",
            "https://github.com/owner/%2e%2e/evil/repo",
            "https://github.com/owner/repo?foo=bar",
            "https://github.com/owner/repo#frag",
            "-https://github.com/owner/repo",
            "--upload-pack=sh",
            "https://github.com/",
            "https://github.com",
            "https:///owner/repo",
            "https://github.com/owner//repo",
            "https://github.com:abc/owner/repo",
            "https://github.com:99999/owner/repo",
            "https://github.com:/owner/repo",
        ):
            self.assertFalse(runner.is_valid_remote_url(bad), bad)

        prefixes = ("https://github.com/owner/",)
        self.assertTrue(runner.is_allowed_remote_url("https://github.com/owner/repo", prefixes))
        self.assertFalse(runner.is_allowed_remote_url("https://github.com/owner/", prefixes))
        self.assertFalse(runner.is_allowed_remote_url("https://github.com/owner2/repo", prefixes))
        self.assertFalse(runner.is_allowed_remote_url("https://github.com/owner/../x/r", prefixes))

        self.assertEqual(
            runner.build_clone_argv("https://github.com/owner/repo", "/tmp/clone-tmp"),
            [
                "git",
                "-c", "protocol.file.allow=never",
                "-c", "core.hooksPath=/dev/null",
                "clone",
                "--quiet",
                "--no-recurse-submodules",
                "--",
                "https://github.com/owner/repo",
                "/tmp/clone-tmp",
            ],
        )

        cleaned = runner.clean_git_env({
            "PATH": "/usr/bin",
            "GIT_DIR": "/evil",
            "GIT_SSH_COMMAND": "sh",
            "GIT_TERMINAL_PROMPT": "1",
        })
        self.assertEqual(cleaned, {"PATH": "/usr/bin", "GIT_TERMINAL_PROMPT": "0"})

        # Default clone passes exact argv, scrubbed env, timeout=600.
        with mock.patch("runner.subprocess.run") as mock_run:
            mock_run.return_value = types.SimpleNamespace(returncode=0)
            runner._default_clone("https://github.com/owner/repo", "/tmp/d")
            mock_run.assert_called_once()
            call_args, call_kwargs = mock_run.call_args
            self.assertEqual(
                call_args[0],
                runner.build_clone_argv("https://github.com/owner/repo", "/tmp/d"),
            )
            self.assertEqual(call_kwargs["timeout"], 600)
            self.assertEqual(call_kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(
                [k for k in call_kwargs["env"] if k.startswith("GIT_")],
                ["GIT_TERMINAL_PROMPT"],
            )

        # End-to-end sync + clone using local bare repo via injected clone_fn.
        bare = self.tmp / "upstream-bare.git"
        _git(self.tmp, "clone", "--bare", "-q", str(self.repo), str(bare))

        # Pre-create an existing directory at clone_dir/existing -> must not be touched.
        existing_dir = self.clone_dir / "existing"
        existing_dir.mkdir(parents=True)
        marker = existing_dir / "keep.txt"
        marker.write_text("untouched\n", encoding="utf-8")

        clock = _Clock(2000.0)
        flaky_fail = {"fail": True}
        clone_calls = []

        def injected_clone(url, tmpdir):
            clone_calls.append((url, tmpdir))
            # tmpdir MUST be a new temp dir inside --clone-dir.
            self.assertEqual(Path(tmpdir).parent, self.clone_dir)
            if url.endswith("/flaky") and flaky_fail["fail"]:
                (Path(tmpdir) / "partial.txt").write_text("partial", encoding="utf-8")
                raise RuntimeError("transient clone failure")
            _git(self.clone_dir, "clone", "--quiet", "--no-recurse-submodules",
                 "--", str(bare), tmpdir)

        q = self.start_queue(projects=[
            {"name": "newrepo", "url": "https://github.com/owner/newrepo"},
            {"name": "existing", "url": "https://github.com/owner/existing"},
            {"name": "flaky", "url": "https://github.com/owner/flaky"},
        ])
        r = self.make_runner(
            q.url,
            allowed_remotes=prefixes,
            clock=clock,
            clone_fn=injected_clone,
        )

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            r.lease()

        # newrepo cloned, renamed to clone_dir/newrepo, recorded in projects.auto.json (0600),
        # and immediately included in the lease request.
        new_dest = self.clone_dir / "newrepo"
        self.assertTrue(new_dest.is_dir())
        auto_path = self.home / "projects.auto.json"
        self.assertTrue(auto_path.exists())
        self.assertEqual(stat.S_IMODE(auto_path.stat().st_mode), 0o600)
        auto_doc = json.loads(auto_path.read_text(encoding="utf-8"))
        self.assertEqual(auto_doc, {"projects": [{
            "name": "newrepo",
            "path": str(new_dest),
            "url": "https://github.com/owner/newrepo",
        }]})
        self.assertNotIn(self.token, auto_path.read_text(encoding="utf-8"))
        sent1 = q.posts("/v1/lease")[0][1]["projects"]
        self.assertIn("newrepo", sent1)
        self.assertNotIn("existing", sent1)
        self.assertNotIn("flaky", sent1)

        # existing was not touched and not cloned.
        self.assertEqual(marker.read_text(encoding="utf-8"), "untouched\n")
        self.assertNotIn("https://github.com/owner/existing", [u for u, _ in clone_calls])

        # flaky failed: its temp dir was cleaned up (no .tmp-* left in clone_dir).
        leftover_tmps = [p.name for p in self.clone_dir.iterdir() if p.name.startswith(".tmp-")]
        self.assertEqual(leftover_tmps, [])
        self.assertFalse((self.clone_dir / "flaky").exists())

        # Failure retry backoff: not retried before 10 minutes (600 s).
        flaky_fail["fail"] = False
        clock.advance(599.0)
        with contextlib.redirect_stderr(io.StringIO()):
            r.lease()
        self.assertEqual(
            [u for u, _ in clone_calls].count("https://github.com/owner/flaky"), 1
        )

        # After 600 s since failure (plus sync interval): retried and succeeds!
        clock.advance(60.0)
        with contextlib.redirect_stderr(io.StringIO()):
            r.lease()
        self.assertEqual(
            [u for u, _ in clone_calls].count("https://github.com/owner/flaky"), 2
        )
        self.assertTrue((self.clone_dir / "flaky").is_dir())
        auto_doc2 = json.loads(auto_path.read_text(encoding="utf-8"))
        self.assertEqual(
            {e["name"] for e in auto_doc2["projects"]},
            {"newrepo", "flaky"},
        )
        self.assertIn("flaky", q.posts("/v1/lease")[-1][1]["projects"])

    # -- Behavior 5 -----------------------------------------------------------

    def test_5_placement_role_not_served(self):
        q = self.start_queue()
        self.write_projects([
            {"name": "alpha", "path": str(self.repo), "roles": ["review"]},
        ])
        r = self.make_runner(q.url)

        # Worker lease for a review-only project -> placement failure "role not served".
        code = r.handle(self.make_worker_lease(project="alpha"))
        self.assertEqual(code, 0)
        placements = [body for p, body in q.posts() if p.endswith("/placement")]
        self.assertEqual(placements, [{"reason": "role not served"}])

        # Review lease for a work-only project -> placement failure "role not served".
        self.write_projects([
            {"name": "alpha", "path": str(self.repo), "roles": ["work"]},
        ])
        r.reload_projects()
        code = r.handle(self.make_review_lease(project="alpha"))
        self.assertEqual(code, 0)
        placements = [body for p, body in q.posts() if p.endswith("/placement")]
        self.assertEqual(
            placements,
            [{"reason": "role not served"}, {"reason": "role not served"}],
        )

    def test_5b_handle_unknown_project_defense_in_depth(self):
        """Unit-level defense in depth: handle() given a lease for a project
        not loaded locally still reports placement 'unknown project'."""
        q = self.start_queue()
        r = self.make_runner(q.url)
        code = r.handle(self.make_worker_lease(project="unloaded"))
        self.assertEqual(code, 0)
        placements = [body for p, body in q.posts() if p.endswith("/placement")]
        self.assertEqual(placements, [{"reason": "unknown project"}])

    # -- Behavior 6 -----------------------------------------------------------

    def test_6_placement_fetch_missing_base_once(self):
        # Verify default fetch argv, env scrubbing, and 300 s timeout.
        with mock.patch("runner.subprocess.run") as mock_run:
            mock_run.return_value = types.SimpleNamespace(returncode=0)
            runner._default_fetch("/tmp/repo")
            mock_run.assert_called_once()
            call_args, call_kwargs = mock_run.call_args
            self.assertIn("fetch", call_args[0])
            self.assertIn("--quiet", call_args[0])
            self.assertIn("origin", call_args[0])
            self.assertEqual(call_kwargs["timeout"], 300)
            self.assertEqual(call_kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(
                [k for k in call_kwargs["env"] if k.startswith("GIT_")],
                ["GIT_TERMINAL_PROMPT"],
            )

        # Create upstream repo + local clone, then push a new commit to upstream only.
        upstream = self.tmp / "upstream"
        _init_repo(upstream)
        local_clone = self.tmp / "local-clone"
        _git(self.tmp, "clone", "-q", str(upstream), str(local_clone))
        (upstream / "new.txt").write_text("newer\n", encoding="utf-8")
        _git(upstream, "add", "-A")
        _git(upstream, "commit", "-qm", "second")
        new_sha = _git(upstream, "rev-parse", "HEAD")

        # Point local_clone's origin at an allowlisted HTTPS URL.
        _git(local_clone, "remote", "set-url", "origin", "https://github.com/owner/local-clone")
        self.write_projects([{"name": "alpha", "path": str(local_clone)}])

        # Case A0: --allowed-remotes absent (None) -> fetch MUST NOT run -> "base commit missing".
        fetch_calls = []

        def fake_fetch(repo):
            fetch_calls.append(repo)
            _git(repo, "fetch", "--quiet", str(upstream), "main")

        q0 = self.start_queue()
        r_no_flag = self.make_runner(q0.url, allowed_remotes=None, fetch_fn=fake_fetch)
        self.assertEqual(
            r_no_flag.handle(self.make_worker_lease(project="alpha", base_sha=new_sha)), 0
        )
        self.assertEqual(fetch_calls, [])
        self.assertEqual(
            [b for p, b in q0.posts() if p.endswith("/placement")],
            [{"reason": "base commit missing"}],
        )

        # Case A: origin is NOT allowlisted -> fetch MUST NOT run -> "base commit missing".
        q1 = self.start_queue()
        r_disallowed = self.make_runner(
            q1.url,
            allowed_remotes=("https://github.com/other/",),
            fetch_fn=fake_fetch,
        )
        code = r_disallowed.handle(self.make_worker_lease(project="alpha", base_sha=new_sha))
        self.assertEqual(code, 0)
        self.assertEqual(fetch_calls, [])
        self.assertEqual(
            [b for p, b in q1.posts() if p.endswith("/placement")],
            [{"reason": "base commit missing"}],
        )

        # Case B: origin IS allowlisted, missing commit STILL missing after fetch -> fetch ONCE.
        q2 = self.start_queue()
        r_missing = self.make_runner(
            q2.url,
            allowed_remotes=("https://github.com/owner/",),
            fetch_fn=lambda repo: fetch_calls.append(("noop", repo)),
        )
        code = r_missing.handle(self.make_worker_lease(project="alpha", base_sha="d" * 40))
        self.assertEqual(code, 0)
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(
            [b for p, b in q2.posts() if p.endswith("/placement")],
            [{"reason": "base commit missing"}],
        )

        # Case B2: origin IS allowlisted, fetch raises -> logs one line, reports "base commit missing".
        q2b = self.start_queue()

        def failing_fetch(repo):
            fetch_calls.append(("fail", repo))
            raise RuntimeError("network down")

        r_fail = self.make_runner(
            q2b.url,
            allowed_remotes=("https://github.com/owner/",),
            fetch_fn=failing_fetch,
        )
        err_fail = io.StringIO()
        with contextlib.redirect_stderr(err_fail):
            code = r_fail.handle(self.make_worker_lease(project="alpha", base_sha="d" * 40))
        self.assertEqual(code, 0)
        self.assertEqual(len([ln for ln in err_fail.getvalue().splitlines() if ln.strip()]), 1)
        self.assertEqual(
            [b for p, b in q2b.posts() if p.endswith("/placement")],
            [{"reason": "base commit missing"}],
        )

        # Case C: origin IS allowlisted, fetch brings in new_sha -> fetch ONCE, worker succeeds!
        fetch_calls.clear()
        q3 = self.start_queue()
        r_ok = self.make_runner(
            q3.url,
            allowed_remotes=("https://github.com/owner/",),
            fetch_fn=fake_fetch,
        )
        code = r_ok.handle(self.make_worker_lease(project="alpha", base_sha=new_sha))
        self.assertEqual(code, 0)
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual([b for p, b in q3.posts() if p.endswith("/placement")], [])
        results = [b for p, b in q3.posts() if p.endswith("/result")]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["exit_code"], 0)

    # -- Behavior 7 -----------------------------------------------------------

    def test_7_acceptance_prefix_wraps_argv(self):
        # With acceptance_prefix "env FLEET_TEST_MARK=1": visible to acceptance command.
        self.write_projects([{
            "name": "alpha",
            "path": str(self.repo),
            "acceptance_prefix": "env FLEET_TEST_MARK=1",
        }])
        q1 = self.start_queue()
        r1 = self.make_runner(q1.url)
        lease1 = self.make_review_lease(
            acceptance='test "${FLEET_TEST_MARK:-}" = "1" && echo MARK_OK',
            acceptance_prefix="env FLEET_TEST_MARK=0",  # queue value must be ignored
        )
        self.assertEqual(r1.handle(lease1), 0)
        reviews1 = [b for p, b in q1.posts() if p.endswith("/review")]
        self.assertEqual(len(reviews1), 1)
        self.assertEqual(reviews1[0]["verdict"], "pass", reviews1[0])

        # Without acceptance_prefix: argv is unchanged ["bash", "-c", acceptance] and mark unset.
        self.write_projects([{"name": "alpha", "path": str(self.repo)}])
        q2 = self.start_queue()
        r2 = self.make_runner(q2.url)
        seen_argv = []
        orig_popen = runner.subprocess.Popen

        def spy_popen(argv, *args, **kwargs):
            seen_argv.append(list(argv))
            return orig_popen(argv, *args, **kwargs)

        lease2 = self.make_review_lease(
            acceptance='test -z "${FLEET_TEST_MARK:-}"',
        )
        with mock.patch("runner.subprocess.Popen", side_effect=spy_popen):
            self.assertEqual(r2.handle(lease2), 0)
        self.assertIn(list(runner._acceptance_isolation_prefix())
                      + ["bash", "-c", 'test -z "${FLEET_TEST_MARK:-}"'], seen_argv)
        reviews2 = [b for p, b in q2.posts() if p.endswith("/review")]
        self.assertEqual(reviews2[0]["verdict"], "pass", reviews2[0])

    # -- Behavior 8 -----------------------------------------------------------

    def test_8_backwards_compat_without_new_flags(self):
        q = self.start_queue()
        q.leases.append(self.make_worker_lease())

        env = dict(os.environ)
        env["HOME"] = str(self.fake_user_home)
        env["FLEET_EXCLUSIONS"] = str(self.excl_file)
        env["FLEET_CONFIG"] = str(self.workers_file)
        for k in list(env):
            if k.lower().endswith("_proxy"):
                del env[k]

        proc = subprocess.run(
            [
                sys.executable, str(ROOT / "runner.py"),
                "--queue", q.url,
                "--token-file", str(self.token_file),
                "--providers", "codex",
                "--projects", str(self.projects_file),
                "--home", str(self.home),
                "--once",
            ],
            env=env, capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(q.gets("/v1/projects"), [])
        self.assertFalse((self.fake_user_home / "fleet-projects").exists())
        lease_posts = q.posts("/v1/lease")
        self.assertEqual(len(lease_posts), 1)
        self.assertEqual(lease_posts[0][1]["providers"], ["codex"])
        self.assertEqual(lease_posts[0][1]["projects"], {"alpha": ["work", "review"]})
        self.assertEqual(lease_posts[0][1]["roles"], ["work", "review"])
        self.assertIs(lease_posts[0][1]["health"]["ok"], True)
        self.assertNotIn("tags", lease_posts[0][1])
        self.assertNotIn("opt_in_tags", lease_posts[0][1])
        self.assertEqual(len([p for p, _ in q.posts() if p.endswith("/result")]), 1)
        self.assertNotIn(self.token, proc.stdout + proc.stderr)

    # -- Behavior 9a & 9b -----------------------------------------------------

    def test_9a_old_server_unknown_keys_falls_back(self):
        clock = _Clock(5000.0)
        server_mode = {"state": "old"}  # "old" | "503" | "new"
        pending = [
            self.make_review_lease(project="alpha"),  # role not served -> work-only locally!
        ]

        def lease_handler(body):
            if server_mode["state"] == "503":
                return 503, {"error": "restarting"}
            if server_mode["state"] == "old" and "projects" in body:
                return 400, {"error": "unknown keys"}
            if pending:
                return 200, pending.pop(0)
            return 204, None

        self.write_projects([
            {"name": "alpha", "path": str(self.repo), "roles": ["work"]},
        ])
        q = self.start_queue(lease_handler=lease_handler)
        r = self.make_runner(q.url, clock=clock)

        # Cycle 1: sends full payload -> 400 unknown keys -> retries providers+projects -> 400 -> retries providers -> gets lease.
        err1 = io.StringIO()
        with contextlib.redirect_stderr(err1):
            lease, error = r.lease()
        self.assertIsNone(error)
        self.assertIsNotNone(lease)
        self.assertEqual(len([ln for ln in err1.getvalue().splitlines() if ln.strip()]), 1)
        posts = [b for _, b in q.posts("/v1/lease")]
        self.assertEqual(len(posts), 3)
        self.assertIn("projects", posts[0])
        self.assertIn("projects", posts[1])
        self.assertNotIn("projects", posts[2])

        # Local role check (5) still applies in fallback mode!
        self.assertEqual(r.handle(lease), 0)
        self.assertEqual(
            [b for p, b in q.posts() if p.endswith("/placement")],
            [{"reason": "role not served"}],
        )

        # 599 s later: still in fallback mode, sends WITHOUT "projects", no extra switch log.
        clock.advance(599.0)
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            lease, error = r.lease()
        self.assertIsNone(error)
        self.assertIsNone(lease)
        self.assertEqual(err2.getvalue(), "")
        posts = [b for _, b in q.posts("/v1/lease")]
        self.assertEqual(len(posts), 4)
        self.assertNotIn("projects", posts[3])

        # At 600 s: re-probe still hits old server -> retries without "projects",
        # extends fallback 600 s, no duplicate switch log.
        clock.advance(1.0)
        err2b = io.StringIO()
        with contextlib.redirect_stderr(err2b):
            lease, error = r.lease()
        self.assertIsNone(error)
        self.assertIsNone(lease)
        self.assertEqual(err2b.getvalue(), "")
        posts = [b for _, b in q.posts("/v1/lease")]
        self.assertEqual(len(posts), 7)
        self.assertIn("projects", posts[4])
        self.assertNotIn("projects", posts[6])

        # 600 s later: re-probe hits transient 503 -> error, stays in expired-fallback state.
        server_mode["state"] = "503"
        clock.advance(600.0)
        lease, error = r.lease()
        self.assertIsNone(lease)
        self.assertIsNotNone(error)
        posts = [b for _, b in q.posts("/v1/lease")]
        self.assertEqual(len(posts), 8)
        self.assertIn("projects", posts[7])

        # Next cycle: server now upgraded -> probes with "projects", succeeds, logs 1 resume line!
        server_mode["state"] = "new"
        err3 = io.StringIO()
        with contextlib.redirect_stderr(err3):
            lease, error = r.lease()
        self.assertIsNone(error)
        self.assertIsNone(lease)
        self.assertEqual(len([ln for ln in err3.getvalue().splitlines() if ln.strip()]), 1)
        posts = [b for _, b in q.posts("/v1/lease")]
        self.assertEqual(len(posts), 9)
        self.assertIn("projects", posts[8])

        # Next cycle stays in normal mode with "projects", no switch log.
        err4 = io.StringIO()
        with contextlib.redirect_stderr(err4):
            r.lease()
        self.assertEqual(err4.getvalue(), "")
        self.assertIn("projects", q.posts("/v1/lease")[9][1])

    def test_9b_other_400_does_not_fall_back(self):
        cases = [
            ("wrong_error_text", {"error": "projects must be an object"}),
            ("extra_key", {"error": "unknown keys", "extra": True}),
            ("non_json_body", b"<html>bad request</html>"),
            ("empty_body", b""),
        ]
        for label, response_body in cases:
            with self.subTest(case=label):
                q = self.start_queue(lease_handler=lambda body, rb=response_body: (400, rb))
                r = self.make_runner(q.url, clock=_Clock(6000.0))

                # Two cycles: neither retries without "projects", both send "projects",
                # both log one line in run(once=True) and lease nothing.
                for cycle in range(2):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        code = r.run(once=True)
                    self.assertEqual(code, 1)
                    lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
                    self.assertEqual(len(lines), 1, err.getvalue())
                    self.assertNotIn(self.token, err.getvalue())

                lease_posts = [b for _, b in q.posts("/v1/lease")]
                self.assertEqual(len(lease_posts), 2)
                for sent in lease_posts:
                    self.assertIn("projects", sent)
                self.assertEqual([p for p, _ in q.posts() if p != "/v1/lease"], [])


if __name__ == "__main__":
    unittest.main()
