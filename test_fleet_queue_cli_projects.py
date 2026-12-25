"""Behavioral tests for project registration, project listing, apply, unpushed
base warning, QueueClient project/runner calls, and the bin/fleet launcher.

Uses temporary git repos, temporary HOME/config dirs, and a local http.server
on 127.0.0.1 port 0. Never touches the real home directory or external network,
and never sleeps over 1 s (sleep and clock are injected).
"""
import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.path.dirname(os.path.abspath(__file__)))

import fleet_queue_cli
import queue_store
from queue_client import QueueClient, QueueError


def clean_env(home):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.lower().endswith("_proxy")
        and not k.startswith("GIT_")
        and not k.startswith("FLEET_")
    }
    env["HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def git(cwd, *args, home=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if home is not None:
        env["HOME"] = str(home)
    env.update(
        GIT_AUTHOR_NAME="Test User",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="Test User",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        GIT_TERMINAL_PROMPT="0",
    )
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "git %s failed (%d): %s"
            % (" ".join(args), proc.returncode, proc.stderr.decode("utf-8", "replace"))
        )
    return proc.stdout


def make_repo(path, remote_url=None, home=None):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main", home=home)
    git(path, "config", "user.name", "Test User", home=home)
    git(path, "config", "user.email", "test@example.invalid", home=home)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    git(path, "add", "-A", home=home)
    git(path, "commit", "-qm", "init", home=home)
    if remote_url is not None:
        git(path, "remote", "add", "origin", remote_url, home=home)
    return git(path, "rev-parse", "HEAD", home=home).decode("utf-8").strip()


def make_bare_repo_with_commit(bare_path, tmp_dir, home=None):
    bare_path.mkdir(parents=True, exist_ok=True)
    git(bare_path, "init", "-q", "--bare", "-b", "main", home=home)
    seed = tmp_dir / ("seed_" + secrets.token_hex(4))
    sha = make_repo(seed, remote_url=str(bare_path), home=home)
    git(seed, "push", "-q", "-u", "origin", "main", home=home)
    return sha


def make_reviewed_patch(repo, rel_path, new_text, home=None):
    """Build (base_sha, tree_id, digest, patch_b64) in a scratch copy without
    modifying `repo`."""
    base_sha = git(repo, "rev-parse", "HEAD", home=home).decode("utf-8").strip()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td) / "work"
        shutil.copytree(repo, scratch)
        target = scratch / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding="utf-8")
        git(scratch, "add", "-A", home=home)
        patch = git(scratch, "diff", "--cached", "--binary", base_sha, home=home)
        tree_id = git(scratch, "write-tree", home=home).decode("utf-8").strip()
    digest = hashlib.sha256(patch).hexdigest()
    patch_b64 = base64.b64encode(patch).decode("ascii")
    return base_sha, tree_id, digest, patch_b64


class FakeQueue:
    """Local http.server on 127.0.0.1 port 0 implementing the queue endpoints
    used by fleet_queue_cli, queue_client, and queue_apply."""

    def __init__(self, token):
        self.token = token
        self.projects = {}       # name -> url
        self.runners_seq = [[]]  # list of runner snapshots; pops until last remains
        self.exports = {}        # task_id -> (status, doc)
        self.tasks = []          # submitted task bodies
        self.requests = []       # list of (method, path, body_or_None)
        self.force_error = None  # optional (status, message) for next request
        self.force_raw = None    # optional (status, bytes) for next request
        self._lock = threading.Lock()
        queue = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, doc):
                body = json.dumps(doc).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_raw(self, code, raw):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                return json.loads(raw.decode("utf-8")) if raw else {}

            def _authorized(self):
                return self.headers.get("Authorization") == "Bearer " + queue.token

            def _record(self, method, path, body=None):
                with queue._lock:
                    queue.requests.append((method, path, body))

            def _check_forced(self):
                with queue._lock:
                    raw_override = queue.force_raw
                    err_override = queue.force_error
                    queue.force_raw = None
                    queue.force_error = None
                if raw_override is not None:
                    self._send_raw(raw_override[0], raw_override[1])
                    return True
                if err_override is not None:
                    self._send(err_override[0], {"error": err_override[1]})
                    return True
                return False

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                self._record("GET", path, None)
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                if self._check_forced():
                    return
                if path == "/v1/projects":
                    with queue._lock:
                        items = [
                            {"name": name, "url": url}
                            for name, url in sorted(queue.projects.items())
                        ]
                    self._send(200, {"projects": items})
                    return
                if path == "/v1/runners":
                    with queue._lock:
                        if len(queue.runners_seq) > 1:
                            snap = queue.runners_seq.pop(0)
                        else:
                            snap = queue.runners_seq[0]
                    self._send(200, snap)
                    return
                m = re.match(r"^/v1/tasks/([^/]+)/export$", path)
                if m:
                    tid = urllib.parse.unquote(m.group(1))
                    with queue._lock:
                        entry = queue.exports.get(tid)
                    if entry is None:
                        self._send(404, {"error": "unknown task"})
                    else:
                        self._send(entry[0], entry[1])
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                self._record("POST", path, body)
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                if self._check_forced():
                    return
                if path == "/v1/projects":
                    name = body.get("name")
                    url = body.get("url")
                    try:
                        queue_store._validate_project_name(name)
                        queue_store._validate_project_url(url)
                    except ValueError as err:
                        self._send(400, {"error": str(err)})
                        return
                    with queue._lock:
                        existing = queue.projects.get(name)
                        if existing is None:
                            queue.projects[name] = url
                            self._send(201, {"name": name, "url": url})
                        elif existing == url:
                            self._send(200, {"name": name, "url": url})
                        else:
                            self._send(409, {"error": "project conflict"})
                    return
                if path == "/v1/tasks":
                    with queue._lock:
                        tid = body.get("id") or ("t_%d" % (len(queue.tasks) + 1))
                        task = dict(body, id=tid)
                        queue.tasks.append(task)
                    self._send(201, {"id": tid})
                    return
                self._send(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def posts(self, path):
        with self._lock:
            return [req for req in self.requests if req[0] == "POST" and req[1] == path]

    def gets(self, path):
        with self._lock:
            return [req for req in self.requests if req[0] == "GET" and req[1] == path]

    def clear_requests(self):
        with self._lock:
            self.requests.clear()


class FleetQueueCliProjectsTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.token = "tok-sub-" + secrets.token_hex(16)
        self.queue = FakeQueue(self.token)
        self.addCleanup(self.queue.close)

        self.token_file = self.home / "submit.token"
        self.token_file.write_text(self.token + "\n", encoding="utf-8")
        os.chmod(self.token_file, 0o600)

        self.projects_file = self.home / "projects.json"
        self.config_file = self.home / "config.json"
        self._write_config(
            self.config_file,
            {
                "url": self.queue.url,
                "token_file": str(self.token_file),
                "projects_file": str(self.projects_file),
            },
        )

    def _write_config(self, path, doc):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")
        os.chmod(path, 0o600)

    def _cli(self, *args, use_config_only=False, env_extra=None):
        env = clean_env(self.home)
        if use_config_only:
            env["FLEET_CLIENT_CONFIG"] = str(self.config_file)
        else:
            env["FLEET_QUEUE_URL"] = self.queue.url
            env["FLEET_QUEUE_TOKEN"] = str(self.token_file)
            env["FLEET_QUEUE_PROJECTS"] = str(self.projects_file)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(ROOT / "fleet_queue_cli.py"), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            stdin=subprocess.DEVNULL,
        )

    def _run_in_process(self, argv, env_override, fake_sleep=None, fake_clock=None):
        saved_env = dict(os.environ)
        saved_sleep = fleet_queue_cli._wait_sleep
        saved_clock = fleet_queue_cli._wait_clock

        def restore():
            os.environ.clear()
            os.environ.update(saved_env)
            fleet_queue_cli._wait_sleep = saved_sleep
            fleet_queue_cli._wait_clock = saved_clock

        self.addCleanup(restore)
        os.environ.clear()
        os.environ.update(env_override)
        if fake_sleep is not None:
            fleet_queue_cli._wait_sleep = fake_sleep
        if fake_clock is not None:
            fleet_queue_cli._wait_clock = fake_clock
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = fleet_queue_cli.main(argv)
        restore()
        return code, out.getvalue(), err.getvalue()

    # -- 1. QueueClient project and runner methods --------------------------

    def test_1_queue_client_projects_and_runners(self):
        client = QueueClient(self.queue.url, str(self.token_file))
        url1 = "https://example.invalid/org/alpha.git"
        url2 = "https://example.invalid/org/other.git"

        # 201 new and 200 idempotent
        self.assertEqual(client.add_project("alpha", url1), {"name": "alpha", "url": url1})
        self.assertEqual(client.add_project("alpha", url1), {"name": "alpha", "url": url1})

        # 409 conflict
        with self.assertRaises(QueueError) as cm:
            client.add_project("alpha", url2)
        self.assertEqual(cm.exception.status, 409)
        self.assertNotIn(self.token, str(cm.exception))

        # 400 invalid
        with self.assertRaises(QueueError) as cm:
            client.add_project("BAD NAME", url1)
        self.assertEqual(cm.exception.status, 400)

        # list_projects
        self.assertEqual(client.list_projects(), [{"name": "alpha", "url": url1}])

        # list_runners
        runners = [
            {
                "runner": "r1",
                "last_seen": 1000.0,
                "paused": False,
                "projects": {"alpha": ["work", "review"]},
            },
            {
                "runner": "r2",
                "last_seen": 1000.0,
                "paused": True,
                "projects": None,
            },
        ]
        self.queue.runners_seq = [runners]
        self.assertEqual(client.list_runners(), runners)

        # Malformed responses raise QueueError(0, ...)
        self.queue.force_raw = (200, b'{"wrong": 1}')
        with self.assertRaises(QueueError) as cm:
            client.list_projects()
        self.assertEqual(cm.exception.status, 0)

        self.queue.force_raw = (200, b'{"not": "a list"}')
        with self.assertRaises(QueueError) as cm:
            client.list_runners()
        self.assertEqual(cm.exception.status, 0)

        # Server error echoing the token is redacted
        self.queue.force_error = (500, "boom " + self.token)
        with self.assertRaises(QueueError) as cm:
            client.list_projects()
        self.assertEqual(cm.exception.status, 500)
        self.assertNotIn(self.token, str(cm.exception))
        self.assertNotIn(self.token, cm.exception.message)

    # -- 2. project add SOURCE forms and pre-send URL validation ------------

    def test_2_project_add_source_forms_and_invalid_urls(self):
        # https:// source
        r = self._cli("project", "add", "https://example.invalid/org/one.git", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.queue.projects["one"], "https://example.invalid/org/one.git")

        # git@HOST:PATH source -> https://HOST/PATH
        r = self._cli("project", "add", "git@example.invalid:org/two.git", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.queue.projects["two"], "https://example.invalid/org/two.git")

        # Local git work tree with https origin
        repo_https = self.tmp / "local-https"
        make_repo(repo_https, remote_url="https://example.invalid/org/three.git", home=self.home)
        r = self._cli("project", "add", str(repo_https), "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.queue.projects["three"], "https://example.invalid/org/three.git")

        # Local git work tree with git@HOST:PATH origin
        repo_ssh = self.tmp / "local-ssh"
        make_repo(repo_ssh, remote_url="git@example.invalid:org/four.git", home=self.home)
        r = self._cli("project", "add", str(repo_ssh), "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.queue.projects["four"], "https://example.invalid/org/four.git")

        # Local repo with no origin -> exit 1, nothing sent
        repo_no_origin = self.tmp / "no-origin"
        make_repo(repo_no_origin, remote_url=None, home=self.home)
        self.queue.clear_requests()
        r = self._cli("project", "add", str(repo_no_origin), "--no-wait")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.queue.requests, [])

        # Local repo with unsupported scheme origin -> exit 1, nothing sent
        repo_bad_origin = self.tmp / "bad-origin"
        make_repo(repo_bad_origin, remote_url="ssh://git@example.invalid/org/x.git", home=self.home)
        self.queue.clear_requests()
        r = self._cli("project", "add", str(repo_bad_origin), "--no-wait")
        self.assertEqual(r.returncode, 1)
        self.assertIn("invalid project url", r.stderr)
        self.assertEqual(self.queue.requests, [])

        # Invalid URLs rejected BEFORE contacting the queue with "invalid project url"
        bad_urls = [
            "https://example.invalid/o/.._MyProj.git",
            "https://example.invalid/o/../escape.git",
            "https://example.invalid/o//double.git",
            "https://user@example.invalid/o/repo.git",
            "https://example.invalid:8443/o/repo.git",
            "https://example.invalid/o/repo.git?x=1",
            "https://example.invalid/o/repo.git#frag",
            "http://example.invalid/o/plain.git",
            "git@example.invalid:o/.._bad.git",
            "git@example.invalid:o//bad.git",
        ]
        for bad in bad_urls:
            with self.subTest(url=bad):
                self.queue.clear_requests()
                r = self._cli("project", "add", bad, "--no-wait")
                self.assertEqual(r.returncode, 1, (bad, r.stdout, r.stderr))
                self.assertIn("invalid project url", r.stderr)
                self.assertEqual(self.queue.requests, [], "must not contact queue for %s" % bad)

    # -- 3. Default name derivation -----------------------------------------

    def test_3_project_add_default_name_derivation(self):
        # Trailing .git removed, lowercased, leading non-[a-z0-9] stripped.
        # Note: "_.-My_Proj.git" contains no ".." so it satisfies queue_store URL rules.
        url = "https://example.invalid/org/_.-My_Proj.git"
        r = self._cli("project", "add", url, "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("registered my_proj " + url, r.stdout)
        self.assertEqual(self.queue.projects.get("my_proj"), url)

        # Direct helper check for replacing chars outside [a-z0-9._-] with "-"
        self.assertEqual(
            fleet_queue_cli._default_project_name("https://example.invalid/org/My+Repo!1.git"),
            "my-repo-1",
        )

        # Empty derived name -> exit 1 asking for --name, nothing sent
        for empty_url in (
            "https://example.invalid/org/.git",
            "https://example.invalid/org/_-_.git",
        ):
            with self.subTest(url=empty_url):
                self.queue.clear_requests()
                r = self._cli("project", "add", empty_url, "--no-wait")
                self.assertEqual(r.returncode, 1, (empty_url, r.stdout, r.stderr))
                self.assertIn("--name", r.stderr)
                self.assertEqual(self.queue.requests, [])

        # Passing --name overrides default name even when derived name would be empty
        r = self._cli("project", "add", "https://example.invalid/org/_-_.git",
                      "--name", "explicit1", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("registered explicit1 https://example.invalid/org/_-_.git", r.stdout)

    # -- 4. Registration response handling ----------------------------------

    def test_4_project_add_registration_responses(self):
        url1 = "https://example.invalid/org/proj.git"
        url2 = "https://example.invalid/org/proj-other.git"

        # 201 new
        r = self._cli("project", "add", url1, "--name", "proj", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("registered proj " + url1, r.stdout.splitlines())

        # 200 same URL (idempotent)
        r = self._cli("project", "add", url1, "--name", "proj", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("registered proj " + url1, r.stdout.splitlines())

        # 409 conflict
        r = self._cli("project", "add", url2, "--name", "proj", "--no-wait")
        self.assertEqual(r.returncode, 1)
        self.assertIn("project proj is registered with another url", r.stderr)

        # 400 invalid from server -> exit 1 with server's error text
        r = self._cli("project", "add", url1, "--name", "BAD_UPPER", "--no-wait")
        self.assertEqual(r.returncode, 1)
        self.assertIn("invalid project name", r.stderr)

    # -- 5. Local mapping, --clone-to, --force, unknown keys, mode 0600 -----

    def test_5_project_add_local_mapping_clone_force_and_mode(self):
        nested_projects = self.tmp / "nested" / "dir" / "projects.json"
        env_nested = {"FLEET_QUEUE_PROJECTS": str(nested_projects)}

        # URL source without --clone-to: adds no mapping, prints one hint line
        url_no_map = "https://example.invalid/org/nomap.git"
        r = self._cli("project", "add", url_no_map, "--no-wait", env_extra=env_nested)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(nested_projects.exists())
        out_lines = r.stdout.splitlines()
        self.assertEqual(len(out_lines), 2)
        self.assertEqual(out_lines[0], "registered nomap " + url_no_map)
        self.assertTrue(out_lines[1].strip())

        # Path source creates missing folder and projects file with mode 0600
        repo1 = self.tmp / "repo1"
        make_repo(repo1, remote_url="https://example.invalid/org/p1.git", home=self.home)
        link_to_repo1 = self.tmp / "repo1-link"
        os.symlink(repo1, link_to_repo1)
        r = self._cli("project", "add", str(link_to_repo1), "--no-wait", env_extra=env_nested)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(nested_projects.exists())
        self.assertEqual(stat.S_IMODE(os.stat(nested_projects).st_mode), 0o600)
        doc = json.loads(nested_projects.read_text(encoding="utf-8"))
        self.assertEqual(doc["projects"], [{"name": "p1", "path": os.path.realpath(repo1)}])

        # Add an extra entry with unknown keys; ensure future updates preserve it
        doc["projects"].append({
            "name": "keeper",
            "path": "/tmp/keeper-path",
            "test": "pytest -q",
            "after_apply": [{"if_changed": ["*.py"], "run": "true"}],
            "custom_flag": 123,
        })
        nested_projects.write_text(json.dumps(doc), encoding="utf-8")

        # Existing entry with same name and another path -> exit 1 without --force
        repo1_alt = self.tmp / "repo1-alt"
        make_repo(repo1_alt, remote_url="https://example.invalid/org/p1.git", home=self.home)
        r = self._cli("project", "add", str(repo1_alt), "--no-wait", env_extra=env_nested)
        self.assertEqual(r.returncode, 1)
        doc_after_refusal = json.loads(nested_projects.read_text(encoding="utf-8"))
        p1_entry = next(e for e in doc_after_refusal["projects"] if e["name"] == "p1")
        self.assertEqual(p1_entry["path"], os.path.realpath(repo1))

        # With --force -> replaced, other entries & unknown keys kept, mode 0600
        r = self._cli("project", "add", str(repo1_alt), "--force", "--no-wait",
                      env_extra=env_nested)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(nested_projects).st_mode), 0o600)
        doc_after_force = json.loads(nested_projects.read_text(encoding="utf-8"))
        by_name = {e["name"]: e for e in doc_after_force["projects"]}
        self.assertEqual(by_name["p1"]["path"], os.path.realpath(repo1_alt))
        self.assertEqual(by_name["keeper"]["test"], "pytest -q")
        self.assertEqual(by_name["keeper"]["after_apply"],
                         [{"if_changed": ["*.py"], "run": "true"}])
        self.assertEqual(by_name["keeper"]["custom_flag"], 123)

        # URL source with --clone-to DIR using local bare repo via HOME/.gitconfig insteadOf
        bare = self.tmp / "bare-cloned.git"
        make_bare_repo_with_commit(bare, self.tmp, home=self.home)
        clone_url = "https://example.invalid/org/cloned.git"
        gitconfig = self.home / ".gitconfig"
        gitconfig.write_text(
            '[url "file://' + str(bare) + '"]\n'
            '    insteadOf = ' + clone_url + '\n',
            encoding="utf-8",
        )
        clone_dir = self.tmp / "cloned-worktree"
        r = self._cli("project", "add", clone_url, "--clone-to", str(clone_dir),
                      "--no-wait", env_extra=env_nested)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((clone_dir / "README.md").is_file())
        doc_cloned = json.loads(nested_projects.read_text(encoding="utf-8"))
        by_name = {e["name"]: e for e in doc_cloned["projects"]}
        self.assertEqual(by_name["cloned"]["path"], os.path.realpath(clone_dir))

        # --clone-to existing DIR -> exit 1, mapping untouched
        before_bytes = nested_projects.read_bytes()
        r = self._cli("project", "add", "https://example.invalid/org/exists.git",
                      "--clone-to", str(clone_dir), "--no-wait", env_extra=env_nested)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(nested_projects.read_bytes(), before_bytes)

        # Failed git clone -> exit 1, mapping untouched, GIT_TERMINAL_PROMPT=0 verified
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        record_file = self.tmp / "git_clone_probe.txt"
        fake_git = fake_bin / "git"
        # Build shell script without % operator so literal chars cannot break formatting.
        fake_git.write_text(
            "#!/bin/sh\n"
            'printf "prompt=%s\\nargs=%s\\n" "${GIT_TERMINAL_PROMPT:-}" "$*" > "'
            + str(record_file) + '"\n'
            'echo "simulated clone failure" >&2\n'
            "exit 128\n",
            encoding="utf-8",
        )
        os.chmod(fake_git, 0o755)
        fail_dir = self.tmp / "fail-clone"
        env_fail = dict(env_nested)
        env_fail["PATH"] = str(fake_bin) + os.pathsep + os.environ.get("PATH", "")
        r = self._cli("project", "add", "https://example.invalid/org/failclone.git",
                      "--clone-to", str(fail_dir), "--no-wait", env_extra=env_fail)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(nested_projects.read_bytes(), before_bytes)
        probe_text = record_file.read_text(encoding="utf-8")
        self.assertIn("prompt=0", probe_text)
        self.assertIn("clone --quiet -- https://example.invalid/org/failclone.git", probe_text)

    # -- 6. Wait loop with injectable sleep/clock ---------------------------

    def test_6_project_add_wait_polling_and_timeout(self):
        # Success case: polls every 10s, prints only on state changes, skips old/paused/stale.
        now_t = [1000.0]
        sleeps = []

        def fake_clock():
            return now_t[0]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            now_t[0] += seconds

        self.queue.runners_seq = [
            [
                {"runner": "r-active", "last_seen": 990.0, "paused": False, "projects": {}},
                {"runner": "r-old", "last_seen": 995.0, "paused": False, "projects": None},
                {"runner": "r-paused", "last_seen": 995.0, "paused": True, "projects": {}},
                {"runner": "r-stale", "last_seen": 800.0, "paused": False, "projects": {}},
            ],
            [
                # Unchanged state on second poll -> should print NO duplicate lines
                {"runner": "r-active", "last_seen": 1005.0, "paused": False, "projects": {}},
                {"runner": "r-old", "last_seen": 1005.0, "paused": False, "projects": None},
                {"runner": "r-paused", "last_seen": 1005.0, "paused": True, "projects": {}},
            ],
            [
                {
                    "runner": "r-active",
                    "last_seen": 1015.0,
                    "paused": False,
                    "projects": {"waitproj": ["work", "review"]},
                },
                {"runner": "r-old", "last_seen": 1015.0, "paused": False, "projects": None},
                {"runner": "r-paused", "last_seen": 1015.0, "paused": True, "projects": {}},
            ],
        ]
        env = clean_env(self.home)
        env["FLEET_CLIENT_CONFIG"] = str(self.config_file)
        code, out, err = self._run_in_process(
            ["project", "add", "https://example.invalid/org/waitproj.git", "--wait", "60"],
            env,
            fake_sleep=fake_sleep,
            fake_clock=fake_clock,
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(sleeps, [10, 10])
        lines = out.splitlines()
        self.assertIn("r-active not yet", lines)
        self.assertIn("r-old old runner, cannot tell", lines)
        self.assertIn("r-paused paused", lines)
        self.assertIn("r-active ready work+review", lines)
        # No duplicate lines for unchanged polls
        self.assertEqual(lines.count("r-active not yet"), 1)
        self.assertEqual(lines.count("r-old old runner, cannot tell"), 1)
        self.assertEqual(lines.count("r-paused paused"), 1)
        self.assertNotIn("r-stale", out)

        # Timeout case: exit 3 with one line naming missing runners
        now_t = [2000.0]
        sleeps = []
        self.queue.runners_seq = [
            [
                {"runner": "r-missing-a", "last_seen": 1995.0, "paused": False, "projects": {}},
                {"runner": "r-missing-b", "last_seen": 1995.0, "paused": False, "projects": {}},
                {
                    "runner": "r-done",
                    "last_seen": 1995.0,
                    "paused": False,
                    "projects": {"slowproj": ["work"]},
                },
            ]
        ]
        code, out, err = self._run_in_process(
            ["project", "add", "https://example.invalid/org/slowproj.git", "--wait", "20"],
            env,
            fake_sleep=fake_sleep,
            fake_clock=fake_clock,
        )
        self.assertEqual(code, 3, out + err)
        self.assertEqual(sleeps, [10, 10])
        timeout_line = out.splitlines()[-1]
        self.assertIn("r-missing-a", timeout_line)
        self.assertIn("r-missing-b", timeout_line)
        self.assertNotIn("r-done", timeout_line)

    # -- 7. project list formatting -----------------------------------------

    def test_7_project_list_format(self):
        self.queue.projects = {
            "alpha": "https://example.invalid/org/alpha.git",
            "beta": "https://example.invalid/org/beta.git",
        }
        self.queue.runners_seq = [[
            {
                "runner": "r1",
                "last_seen": 1000.0,
                "paused": False,
                "projects": {"alpha": ["work", "review"], "beta": ["work"]},
            },
            {
                "runner": "r2",
                "last_seen": 1000.0,
                "paused": False,
                "projects": {"alpha": ["review"]},
            },
            {
                "runner": "r3",
                "last_seen": 1000.0,
                "paused": False,
                "projects": None,
            },
        ]]
        r = self._cli("project", "list")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(
            lines,
            [
                "alpha https://example.invalid/org/alpha.git r1=work+review r2=review r3=?",
                "beta https://example.invalid/org/beta.git r1=work r2=- r3=?",
            ],
        )

    # -- 8. apply delegates to queue_apply using resolved config ------------

    def test_8_apply_uses_config_and_returns_queue_apply_exit_code(self):
        repo = self.tmp / "apply-repo"
        make_repo(repo, home=self.home)
        base_sha, tree_id, digest, patch_b64 = make_reviewed_patch(
            repo, "README.md", "hello\napplied\n", home=self.home
        )
        self.projects_file.write_text(
            json.dumps({
                "projects": [{
                    "name": "appproj",
                    "path": str(repo),
                    "test": "true",
                }]
            }),
            encoding="utf-8",
        )
        os.chmod(self.projects_file, 0o600)
        self.queue.exports["t_ok"] = (
            200,
            {
                "task_id": "t_ok",
                "project": "appproj",
                "base_sha": base_sha,
                "tree_id": tree_id,
                "digest": digest,
                "patch_b64": patch_b64,
            },
        )

        # Success via client config file only (no FLEET_QUEUE_* env vars)
        self.queue.clear_requests()
        r = self._cli(
            "apply", "t_ok", "--commit", "-m", "apply reviewed task", "--test-timeout", "30",
            use_config_only=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        export_gets = self.queue.gets("/v1/tasks/t_ok/export")
        self.assertEqual(len(export_gets), 1)
        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "hello\napplied\n")
        commit_msg = git(repo, "log", "-1", "--format=%B", "HEAD", home=self.home).decode("utf-8")
        self.assertIn("apply reviewed task", commit_msg)
        self.assertIn("Signed-off-by: ", commit_msg)

        # Exit code 2 (unknown task -> 404 refused by queue_apply) returned unchanged
        r = self._cli("apply", "t_missing", use_config_only=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

        # Exit code 1 (test command fails and patch is undone) returned unchanged
        repo2 = self.tmp / "apply-fail-test"
        make_repo(repo2, home=self.home)
        b2, t2, d2, p2 = make_reviewed_patch(repo2, "README.md", "hello\nfail\n", home=self.home)
        self.projects_file.write_text(
            json.dumps({
                "projects": [{
                    "name": "failproj",
                    "path": str(repo2),
                    "test": "false",
                }]
            }),
            encoding="utf-8",
        )
        self.queue.exports["t_fail"] = (
            200,
            {
                "task_id": "t_fail",
                "project": "failproj",
                "base_sha": b2,
                "tree_id": t2,
                "digest": d2,
                "patch_b64": p2,
            },
        )
        r = self._cli("apply", "t_fail", "--repo", str(repo2), use_config_only=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((repo2 / "README.md").read_text(encoding="utf-8"), "hello\n")

    # -- 9. submit / submit-batch send the commits origin does not have ------

    def test_9_submit_sends_the_commits_of_an_unpushed_base(self):
        bare = self.tmp / "origin.git"
        make_bare_repo_with_commit(bare, self.tmp, home=self.home)
        repo = self.tmp / "work-repo"
        git(self.tmp, "clone", "-q", str(bare), str(repo), home=self.home)
        git(repo, "config", "user.name", "Test User", home=self.home)
        git(repo, "config", "user.email", "test@example.invalid", home=self.home)
        pushed_sha = git(repo, "rev-parse", "HEAD", home=self.home).decode("utf-8").strip()

        self.projects_file.write_text(
            json.dumps({"projects": [{"name": "workproj", "path": str(repo)}]}),
            encoding="utf-8",
        )

        # Pushed base -> nothing said, nothing sent
        self.queue.clear_requests()
        r = self._cli("submit", "--repo", str(repo), "--task", "pushed task", "--id", "p1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("base ", r.stderr)
        self.assertEqual(len(self.queue.posts("/v1/tasks")), 1)

        # Create an unpushed local commit
        (repo / "local.txt").write_text("unpushed\n", encoding="utf-8")
        git(repo, "add", "local.txt", home=self.home)
        git(repo, "commit", "-qm", "local only", home=self.home)
        unpushed_sha = git(repo, "rev-parse", "HEAD", home=self.home).decode("utf-8").strip()
        self.assertNotEqual(unpushed_sha, pushed_sha)

        expected_note = ("base %s is not pushed; its commits go to the queue with the task"
                         % unpushed_sha[:10])

        # submit says so on stderr and the task carries them
        self.queue.clear_requests()
        r = self._cli("submit", "--repo", str(repo), "--task", "unpushed task", "--id", "u1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(expected_note, r.stderr.splitlines())
        self.assertEqual(len(self.queue.posts("/v1/tasks")), 1, "the submit is never blocked")
        self.assertIn("commits_b64", self.queue.posts("/v1/tasks")[0][2])

        # submit-batch says it once and every task carries them
        batch_file = self.tmp / "batch.jsonl"
        batch_file.write_text(
            json.dumps({"id": "ub1", "task": "batch one"}) + "\n"
            + json.dumps({"id": "ub2", "task": "batch two"}) + "\n",
            encoding="utf-8",
        )
        self.queue.clear_requests()
        r = self._cli("submit-batch", "--repo", str(repo), "--file", str(batch_file))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr.splitlines().count(expected_note), 1)
        self.assertEqual(len(self.queue.posts("/v1/tasks")), 2, "submit-batch is never blocked")
        for _, _, task in self.queue.posts("/v1/tasks"):
            self.assertIn("commits_b64", task)

        # Submitting with --base set to the pushed commit says and sends nothing
        self.queue.clear_requests()
        r = self._cli("submit", "--repo", str(repo), "--base", pushed_sha,
                      "--task", "explicit pushed base", "--id", "p2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("base ", r.stderr)
        self.assertEqual(len(self.queue.posts("/v1/tasks")), 1)

        # Without a known origin there is nothing to compare with: a warning only
        git(repo, "remote", "remove", "origin", home=self.home)
        self.queue.clear_requests()
        r = self._cli("submit", "--repo", str(repo), "--task", "no origin", "--id", "n1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("runners may not find it", r.stderr)
        self.assertNotIn("commits_b64", self.queue.posts("/v1/tasks")[0][2])

    # -- 10. bin/fleet executable POSIX sh launcher through symlink ---------

    def test_10_bin_fleet_symlink_launcher(self):
        launcher = ROOT / "bin" / "fleet"
        self.assertTrue(launcher.is_file(), "bin/fleet must exist")

        # Only the owner's bit: a checkout made under umask 077 has 0700.
        mode = stat.S_IMODE(os.stat(launcher).st_mode)
        self.assertEqual(mode & 0o100, 0o100, "bin/fleet must be executable (mode %o)" % mode)

        # Verify git records mode 100755 for bin/fleet (using a temp git repo copy
        # so the test works both before and after bin/fleet is committed).
        git_check_dir = self.tmp / "git-mode-check"
        (git_check_dir / "bin").mkdir(parents=True)
        shutil.copy2(launcher, git_check_dir / "bin" / "fleet")
        git(git_check_dir, "init", "-q", "-b", "main", home=self.home)
        git(git_check_dir, "add", "bin/fleet", home=self.home)
        ls_out = git(git_check_dir, "ls-files", "-s", "bin/fleet", home=self.home).decode("utf-8")
        self.assertTrue(ls_out.startswith("100755 "), "expected git mode 100755, got: %r" % ls_out)

        # Invoke through a symlink in a separate temp directory
        link_dir = self.tmp / "symlink-bin"
        link_dir.mkdir()
        link = link_dir / "fleet"
        os.symlink(launcher, link)

        r = subprocess.run(
            [str(link), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(self.tmp),
            env=clean_env(self.home),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("usage:", r.stdout.lower())
        self.assertIn("project", r.stdout)
        self.assertIn("apply", r.stdout)

        # Exit code is passed through unchanged on error
        r_err = subprocess.run(
            [str(link), "project", "add", "https://example.invalid/o/.._bad.git", "--no-wait"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(self.tmp),
            env=dict(clean_env(self.home), FLEET_CLIENT_CONFIG=str(self.config_file)),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(r_err.returncode, 1)

    # -- 11. Token never appears in stdout, stderr, or exception text -------

    def test_11_token_never_leaked(self):
        # 1. Successful commands
        for argv in (
            ("project", "add", "https://example.invalid/org/safe.git", "--no-wait"),
            ("project", "list"),
        ):
            r = self._cli(*argv)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn(self.token, r.stdout + r.stderr)

        # 2. Server errors that deliberately echo the token back
        for argv in (
            ("project", "add", "https://example.invalid/org/err400.git", "--no-wait"),
            ("project", "list"),
        ):
            self.queue.force_error = (400, "bad input " + self.token)
            r = self._cli(*argv)
            self.assertEqual(r.returncode, 1)
            self.assertNotIn(self.token, r.stdout + r.stderr)

            self.queue.force_error = (500, "server boom " + self.token)
            r = self._cli(*argv)
            self.assertEqual(r.returncode, 1)
            self.assertNotIn(self.token, r.stdout + r.stderr)

        # 3. Wrong token on apply
        wrong_tok = "tok-wrong-" + secrets.token_hex(16)
        wrong_file = self.tmp / "wrong.token"
        wrong_file.write_text(wrong_tok + "\n", encoding="utf-8")
        os.chmod(wrong_file, 0o600)
        r = self._cli("apply", "t_missing", env_extra={"FLEET_QUEUE_TOKEN": str(wrong_file)})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn(wrong_tok, r.stdout + r.stderr)
        self.assertNotIn(self.token, r.stdout + r.stderr)

        # 4. Direct QueueClient exceptions never contain the token
        client = QueueClient(self.queue.url, str(self.token_file))
        for fn in (
            lambda: client.add_project("p", "https://example.invalid/org/p.git"),
            lambda: client.list_projects(),
            lambda: client.list_runners(),
        ):
            self.queue.force_error = (500, "echo " + self.token)
            with self.assertRaises(QueueError) as cm:
                fn()
            self.assertNotIn(self.token, str(cm.exception))
            self.assertNotIn(self.token, cm.exception.message)

    # -- 12. --force keeps the replaced entry's fields (issue #50) ----------

    def test_12_project_add_force_preserves_existing_fields(self):
        url = "https://example.invalid/org/keep.git"
        repo_a = self.tmp / "keep-a"
        make_repo(repo_a, remote_url=url, home=self.home)
        r = self._cli("project", "add", str(repo_a), "--name", "keep", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        doc = json.loads(self.projects_file.read_text(encoding="utf-8"))
        entry = next(e for e in doc["projects"] if e["name"] == "keep")
        entry.update({
            "test": "python3 -m unittest test_keep",
            "after_apply": [{"if_changed": ["*.py"], "run": "make lint"}],
            "roles": ["work", "review"],
            "acceptance_prefix": "nice -n 10 env KEEP=1",
            "url": url,
            "instance_id": "keep-instance-1",
        })
        self.projects_file.write_text(json.dumps(doc), encoding="utf-8")

        def kept_fields(entry_doc):
            return {
                key: entry_doc.get(key)
                for key in ("test", "after_apply", "roles", "acceptance_prefix",
                            "url", "instance_id")
            }

        expected_fields = kept_fields(entry)

        # --force from a second local clone of the same project: the mapping
        # moves, every other key of the entry survives.
        repo_b = self.tmp / "keep-b"
        make_repo(repo_b, remote_url=url, home=self.home)
        r = self._cli("project", "add", str(repo_b), "--name", "keep", "--force", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        entries = [e for e in json.loads(
            self.projects_file.read_text(encoding="utf-8"))["projects"]
            if e["name"] == "keep"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["path"], os.path.realpath(repo_b))
        self.assertEqual(kept_fields(entries[0]), expected_fields)

        # --force with --clone-to keeps them too.
        bare = self.tmp / "keep-bare.git"
        make_bare_repo_with_commit(bare, self.tmp, home=self.home)
        (self.home / ".gitconfig").write_text(
            '[url "file://' + str(bare) + '"]\n'
            '    insteadOf = ' + url + '\n',
            encoding="utf-8",
        )
        clone_dir = self.tmp / "keep-clone"
        r = self._cli("project", "add", url, "--name", "keep",
                      "--clone-to", str(clone_dir), "--force", "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((clone_dir / "README.md").is_file())
        entries = [e for e in json.loads(
            self.projects_file.read_text(encoding="utf-8"))["projects"]
            if e["name"] == "keep"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["path"], os.path.realpath(clone_dir))
        self.assertEqual(kept_fields(entries[0]), expected_fields)

    # -- 13. --wait with no online runner is a failure (issue #53) ----------

    def test_13_project_add_wait_reports_no_online_runners(self):
        now_t = [3000.0]
        sleeps = []

        def fake_clock():
            return now_t[0]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            now_t[0] += seconds

        env = clean_env(self.home)
        env["FLEET_CLIENT_CONFIG"] = str(self.config_file)

        # A queue with no runner at all: registered, but never reported ready.
        self.queue.runners_seq = [[]]
        code, out, err = self._run_in_process(
            ["project", "add", "https://example.invalid/org/norun.git", "--wait", "60"],
            env,
            fake_sleep=fake_sleep,
            fake_clock=fake_clock,
        )
        self.assertIn("norun", self.queue.projects, "registration must still happen")
        self.assertEqual(code, 3, out + err)
        self.assertIn("no runners online", out.splitlines()[-1])
        self.assertEqual(sleeps, [])

        # Stale-only runners are not online either.
        self.queue.runners_seq = [[
            {"runner": "r-stale", "last_seen": 2000.0, "paused": False, "projects": {}},
        ]]
        code, out, err = self._run_in_process(
            ["project", "add", "https://example.invalid/org/staleonly.git", "--wait", "60"],
            env,
            fake_sleep=fake_sleep,
            fake_clock=fake_clock,
        )
        self.assertEqual(code, 3, out + err)
        self.assertIn("no runners online", out.splitlines()[-1])
        self.assertEqual(sleeps, [])

        # Paused-only runners will never pick the project up: say so.
        self.queue.runners_seq = [[
            {"runner": "r-paused", "last_seen": 3000.0, "paused": True, "projects": {}},
        ]]
        code, out, err = self._run_in_process(
            ["project", "add", "https://example.invalid/org/pausedonly.git", "--wait", "60"],
            env,
            fake_sleep=fake_sleep,
            fake_clock=fake_clock,
        )
        self.assertEqual(code, 3, out + err)
        self.assertIn("no unpaused runner online", out.splitlines()[-1])
        self.assertEqual(sleeps, [])

        # An online runner that already serves the project still means success.
        self.queue.runners_seq = [[
            {
                "runner": "r-ready",
                "last_seen": 3000.0,
                "paused": False,
                "projects": {"readyproj": ["work"]},
            },
        ]]
        code, out, err = self._run_in_process(
            ["project", "add", "https://example.invalid/org/readyproj.git", "--wait", "60"],
            env,
            fake_sleep=fake_sleep,
            fake_clock=fake_clock,
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("r-ready ready work", out.splitlines())
        self.assertEqual(sleeps, [])

    # -- 14. --clone-to is validated before registration (issue #54) --------

    def test_14_project_add_validates_clone_to_before_registering(self):
        # (a) --clone-to an existing path: refused, nothing registered.
        occupied = self.tmp / "occupied"
        occupied.mkdir()
        (occupied / "README.md").write_text("taken\n", encoding="utf-8")
        r = self._cli("project", "add", "https://example.invalid/org/taken.git",
                      "--clone-to", str(occupied), "--no-wait")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("clone destination already exists", r.stderr)
        self.assertEqual(self.queue.posts("/v1/projects"), [])
        self.assertNotIn("taken", self.queue.projects)
        self.assertFalse(self.projects_file.exists())
        self.assertEqual((occupied / "README.md").read_text(encoding="utf-8"), "taken\n")

        # (b) --clone-to a dangling symlink: lexists() says occupied, so the
        # project is refused before registration instead of registering a
        # phantom project that _clone_project then refuses to fill.
        dangling = self.tmp / "dangling-link"
        os.symlink(self.tmp / "missing-target", dangling)
        self.assertTrue(os.path.lexists(dangling))
        self.assertFalse(os.path.lexists(os.path.realpath(dangling)))
        r = self._cli("project", "add", "https://example.invalid/org/dangling.git",
                      "--clone-to", str(dangling), "--no-wait")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("clone destination already exists", r.stderr)
        self.assertEqual(self.queue.posts("/v1/projects"), [])
        self.assertNotIn("dangling", self.queue.projects)
        self.assertFalse(self.projects_file.exists())

        # (c) a valid --clone-to with a registration that fails (409 on the
        # name): no clone on disk and no local mapping. The clone would work,
        # so only the failed registration keeps the directory away.
        existing_url = "https://example.invalid/org/dup.git"
        r = self._cli("project", "add", existing_url, "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        other_url = "https://example.invalid/org/dup-other.git"
        bare = self.tmp / "dup-bare.git"
        make_bare_repo_with_commit(bare, self.tmp, home=self.home)
        (self.home / ".gitconfig").write_text(
            '[url "file://' + str(bare) + '"]\n'
            '    insteadOf = ' + other_url + '\n',
            encoding="utf-8",
        )
        target = self.tmp / "dup-clone"
        self.queue.clear_requests()
        r = self._cli("project", "add", other_url, "--name", "dup",
                      "--clone-to", str(target), "--no-wait")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("project dup is registered with another url", r.stderr)
        self.assertEqual(len(self.queue.posts("/v1/projects")), 1)
        self.assertEqual(self.queue.projects.get("dup"), existing_url)
        self.assertFalse(os.path.lexists(target))
        self.assertFalse(self.projects_file.exists())

        # The same --clone-to succeeds once the registration does.
        r = self._cli("project", "add", other_url, "--name", "dupnew",
                      "--clone-to", str(target), "--no-wait")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((target / "README.md").is_file())
        entries = json.loads(self.projects_file.read_text(encoding="utf-8"))["projects"]
        self.assertEqual(entries, [{"name": "dupnew", "path": os.path.realpath(target)}])


if __name__ == "__main__":
    unittest.main()
