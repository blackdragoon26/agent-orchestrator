"""Tests for queue_apply.py (one test per numbered behavior 1..13).

Run from the repo root:
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v test_queue_apply
"""

import base64
import hashlib
import io
import json
import os
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import queue_apply

ROOT = Path(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *args, check=True, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=check,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )


def _make_repo(path, name="Alice Dev", email="alice@example.test"):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", name)
    _git(path, "config", "user.email", email)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    (path / "old.txt").write_text("remove me\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return _git(path, "rev-parse", "HEAD").stdout.decode("utf-8").strip()


def _build_patch(tmp, repo, base_sha, mutate_fn):
    work = Path(tmp) / ("work-" + secrets.token_hex(6))
    _git(tmp, "clone", "-q", str(repo), str(work))
    _git(work, "checkout", "-q", base_sha)
    mutate_fn(work)
    _git(work, "add", "-A")
    patch = _git(work, "diff", "--cached", "--binary", base_sha).stdout
    tree_id = _git(work, "write-tree").stdout.decode("utf-8").strip()
    digest = hashlib.sha256(patch).hexdigest()
    return patch, tree_id, digest


class _LocalQueue:
    """In-process ThreadingHTTPServer on 127.0.0.1:0 serving /v1/tasks/<id>/export
    (GET) and /v1/actions (POST, the applied notify)."""

    def __init__(self, handler_fn, post_fn=None):
        self.handler_fn = handler_fn
        self.post_fn = post_fn or (lambda h: (200, {"ok": True}, {}))
        self.requests = []
        self.posts = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _reply(self, fn):
                status, body, extra_headers = fn(self)
                if isinstance(body, dict):
                    raw = json.dumps(body).encode("utf-8")
                    ctype = "application/json"
                elif isinstance(body, str):
                    raw = body.encode("utf-8")
                    ctype = "text/plain"
                else:
                    raw = body or b""
                    ctype = "application/octet-stream"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_GET(self):
                outer.requests.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                    }
                )
                self._reply(outer.handler_fn)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except ValueError:
                    body = None
                outer.posts.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                self._reply(outer.post_fn)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class QueueApplyTest(unittest.TestCase):
    def setUp(self):
        self._orig_environ = os.environ.copy()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        os.environ["HOME"] = str(self.fake_home)

        self.repo = self.tmp / "sandbox"
        self.base_sha = _make_repo(self.repo)

        def default_mutate(work):
            (work / "README.md").write_text("hello\nupdated\n", encoding="utf-8")
            (work / "old.txt").unlink()
            (work / "sub").mkdir(exist_ok=True)
            (work / "sub" / "new.bin").write_bytes(bytes(range(256)))

        self.patch, self.tree_id, self.digest = _build_patch(
            self.tmp, self.repo, self.base_sha, default_mutate
        )
        self.token = "tok-apply-" + secrets.token_hex(16)
        self.token_file = self.tmp / "submit.token"
        self.token_file.write_text(self.token + "\n", encoding="utf-8")
        os.chmod(self.token_file, 0o600)

        self.projects_file = self.tmp / "projects.json"
        self._write_projects(
            [{"name": "sandbox", "path": str(self.repo), "test": "true"}]
        )

        self.response = self._make_export_doc()
        self.response_status = 200
        self.response_headers = {}

        def serve(handler):
            return self.response_status, self.response, self.response_headers

        self.queue = _LocalQueue(serve)
        self.addCleanup(self.queue.close)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_environ)

    def _make_export_doc(self, **overrides):
        doc = {
            "task_id": "task-1",
            "project": "sandbox",
            "base_sha": self.base_sha,
            "tree_id": self.tree_id,
            "digest": self.digest,
            "patch_b64": base64.b64encode(self.patch).decode("ascii"),
            "verdict": {"verdict": "pass", "reason": "ok"},
            "worker_provider": "codex",
            "reviewer_provider": "vibe",
            "self_review": False,
        }
        doc.update(overrides)
        return doc

    def _write_projects(self, entries, path=None):
        target = Path(path or self.projects_file)
        target.write_text(json.dumps({"projects": entries}), encoding="utf-8")
        return target

    def _clone_repo(self, name):
        dest = self.tmp / name
        _git(self.tmp, "clone", "-q", str(self.repo), str(dest))
        _git(dest, "config", "user.name", "Alice Dev")
        _git(dest, "config", "user.email", "alice@example.test")
        return dest

    def _run_apply(self, task_id="task-1", **kwargs):
        out = io.StringIO()
        err = io.StringIO()
        defaults = {
            "queue": self.queue.url,
            "token_file": str(self.token_file),
            "projects": str(self.projects_file),
            "stdout": out,
            "stderr": err,
        }
        defaults.update(kwargs)
        rc = queue_apply.apply(task_id, **defaults)
        return rc, out.getvalue(), err.getvalue()

    def _run_cli(self, *args, env_extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["HOME"] = str(self.fake_home)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for k in ("FLEET_QUEUE_URL", "FLEET_QUEUE_TOKEN", "FLEET_QUEUE_PROJECTS"):
            env.pop(k, None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(ROOT / "queue_apply.py"), *args],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            stdin=subprocess.DEVNULL,
        )

    def _assert_clean_at(self, repo, expected_head):
        self.assertEqual(
            _git(repo, "status", "--porcelain", "--untracked-files=all").stdout, b""
        )
        self.assertEqual(
            _git(repo, "rev-parse", "HEAD").stdout.decode("utf-8").strip(),
            expected_head,
        )

    # 1. Fetch with Bearer token, proxies off, no redirects, validate JSON/fields/digest.
    def test_1_fetch_and_verify(self):
        trap_hits = []
        trap = _LocalQueue(lambda h: (trap_hits.append(h.headers.get("Authorization")) or 200, "nope", {}))
        self.addCleanup(trap.close)

        # Proxy env vars must be ignored.
        os.environ["HTTP_PROXY"] = trap.url
        os.environ["http_proxy"] = trap.url
        repo_ok = self._clone_repo("repo-ok")
        rc, _, err = self._run_apply(repo=str(repo_ok))
        self.assertEqual(rc, 0, err)
        self.assertEqual(trap_hits, [])
        self.assertEqual(self.queue.requests[-1]["path"], "/v1/tasks/task-1/export")
        self.assertEqual(self.queue.requests[-1]["auth"], "Bearer " + self.token)

        # Redirect must never be followed.
        self.response_status = 302
        self.response = ""
        self.response_headers = {"Location": trap.url + "/steal"}
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        self.assertEqual(trap_hits, [])
        self._assert_clean_at(self.repo, self.base_sha)

        # Non-200 status.
        self.response_headers = {}
        for code in (401, 404, 409, 500):
            self.response_status = code
            self.response = {"error": "nope"}
            rc, _, _ = self._run_apply()
            self.assertEqual(rc, 2)
            self._assert_clean_at(self.repo, self.base_sha)

        # Bad JSON.
        self.response_status = 200
        self.response = "{not valid json"
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        self._assert_clean_at(self.repo, self.base_sha)

        # Missing required fields.
        for field in ("task_id", "project", "base_sha", "tree_id", "digest", "patch_b64"):
            bad = self._make_export_doc()
            bad.pop(field)
            self.response = bad
            rc, _, _ = self._run_apply()
            self.assertEqual(rc, 2, "missing field %s should exit 2" % field)
            self._assert_clean_at(self.repo, self.base_sha)

        # Digest mismatch.
        self.response = self._make_export_doc(digest="0" * 64)
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        self._assert_clean_at(self.repo, self.base_sha)

        # World-readable token file refused before any HTTP.
        before_count = len(self.queue.requests)
        self.response = self._make_export_doc()
        os.chmod(self.token_file, 0o644)
        self.addCleanup(lambda: os.chmod(self.token_file, 0o600))
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        self.assertEqual(len(self.queue.requests), before_count)
        os.chmod(self.token_file, 0o600)

        # Missing queue URL (neither --queue nor FLEET_QUEUE_URL).
        os.environ.pop("FLEET_QUEUE_URL", None)
        rc, _, _ = self._run_apply(queue=None)
        self.assertEqual(rc, 2)
        self._assert_clean_at(self.repo, self.base_sha)

    # 2. Repo resolution (--repo vs projects.json) and git work tree top-level check.
    def test_2_repo_resolution(self):
        # Relative path in projects.json resolved via queue_client._load_projects.
        rel_repo = self._clone_repo("rel-sandbox")
        rel_projects = self.tmp / "rel_projects.json"
        self._write_projects(
            [{"name": "sandbox", "path": "./rel-sandbox", "test": "true"}],
            path=rel_projects,
        )
        rc, _, err = self._run_apply(projects=str(rel_projects))
        self.assertEqual(rc, 0, err)
        self.assertIn("README.md", _git(rel_repo, "diff", "--cached", "--name-only").stdout.decode())

        # --repo overrides the projects entry path.
        override_repo = self._clone_repo("override-sandbox")
        rc, _, err = self._run_apply(repo=str(override_repo))
        self.assertEqual(rc, 0, err)
        self.assertIn("README.md", _git(override_repo, "diff", "--cached", "--name-only").stdout.decode())
        self._assert_clean_at(self.repo, self.base_sha)

        # Unknown project name with no --repo -> exit 2.
        self.response = self._make_export_doc(project="unknown-proj")
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        self.response = self._make_export_doc()

        # Non-git directory -> exit 2.
        not_git = self.tmp / "plain-dir"
        not_git.mkdir()
        rc, _, _ = self._run_apply(repo=str(not_git))
        self.assertEqual(rc, 2)

        # Subdirectory of a git repo (not top level) -> exit 2.
        sub_repo = self._clone_repo("sub-check")
        subdir = sub_repo / "nested"
        subdir.mkdir()
        (subdir / "keep").write_text("x\n", encoding="utf-8")
        _git(sub_repo, "add", "nested/keep")
        _git(sub_repo, "commit", "-qm", "add subdir")
        rc, _, _ = self._run_apply(repo=str(subdir))
        self.assertEqual(rc, 2)

        # Bare git repository -> exit 2.
        bare = self.tmp / "bare.git"
        _git(self.tmp, "clone", "--bare", "-q", str(self.repo), str(bare))
        rc, _, _ = self._run_apply(repo=str(bare))
        self.assertEqual(rc, 2)

        # Malformed projects.json ("projects": 123) refuses cleanly with exit 2.
        bad_proj = self.tmp / "bad_projects.json"
        bad_proj.write_text(json.dumps({"projects": 123}), encoding="utf-8")
        rc, _, _ = self._run_apply(projects=str(bad_proj))
        self.assertEqual(rc, 2)

        # Default ~/.fleet-client/submit.token and ~/.fleet-client/projects.json under fake HOME.
        default_dir = self.fake_home / ".fleet-client"
        default_dir.mkdir(exist_ok=True)
        default_tok = default_dir / "submit.token"
        default_tok.write_text(self.token + "\n", encoding="utf-8")
        os.chmod(default_tok, 0o600)
        default_repo = self._clone_repo("default-home-repo")
        self._write_projects(
            [{"name": "sandbox", "path": str(default_repo), "test": "true"}],
            path=default_dir / "projects.json",
        )
        res = self._run_cli("--id", "task-1", env_extra={"FLEET_QUEUE_URL": self.queue.url})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(
            "README.md",
            _git(default_repo, "diff", "--cached", "--name-only").stdout.decode(),
        )

    # 3. Refuse unless git status is empty and no merge/rebase/cherry-pick/am in progress.
    def test_3_dirty_and_in_progress_refused(self):
        # Modified tracked file.
        (self.repo / "README.md").write_text("dirty\n", encoding="utf-8")
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        _git(self.repo, "checkout", "--", "README.md")

        # Staged change.
        (self.repo / "README.md").write_text("staged\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        _git(self.repo, "reset", "-q", "HEAD", "--", "README.md")
        _git(self.repo, "checkout", "--", "README.md")

        # Untracked file.
        untracked = self.repo / "stray.txt"
        untracked.write_text("hi\n", encoding="utf-8")
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        untracked.unlink()

        # In-progress merge, cherry-pick, rebase-merge, rebase-apply (rebase & am).
        git_dir = self.repo / ".git"
        for marker, is_dir in (
            ("MERGE_HEAD", False),
            ("CHERRY_PICK_HEAD", False),
            ("rebase-merge", True),
            ("rebase-apply", True),
        ):
            target = git_dir / marker
            if is_dir:
                target.mkdir()
                if marker == "rebase-apply":
                    (target / "applying").write_text("1\n", encoding="utf-8")
            else:
                target.write_text(self.base_sha + "\n", encoding="utf-8")
            try:
                rc, _, _ = self._run_apply()
                self.assertEqual(rc, 2, "marker %s must be refused" % marker)
            finally:
                if is_dir:
                    for child in target.iterdir():
                        child.unlink()
                    target.rmdir()
                else:
                    target.unlink()
        self._assert_clean_at(self.repo, self.base_sha)

    # 4. Refuse if base_sha missing locally (suggests git fetch) or _reproduces_tree False.
    def test_4_base_sha_and_tree_check(self):
        # Missing base_sha locally.
        missing_sha = "a" * 40
        self.response = self._make_export_doc(base_sha=missing_sha)
        rc, _, err = self._run_apply()
        self.assertEqual(rc, 2)
        self.assertIn("git fetch", err)
        self._assert_clean_at(self.repo, self.base_sha)

        # _reproduces_tree False (wrong tree_id).
        self.response = self._make_export_doc(tree_id="b" * 40)
        rc, _, _ = self._run_apply()
        self.assertEqual(rc, 2)
        self._assert_clean_at(self.repo, self.base_sha)

    # 5. HEAD == base_sha: git apply --index; write-tree must equal tree_id else undo + exit 1.
    def test_5_apply_at_base_sha(self):
        # Happy path.
        repo_ok = self._clone_repo("at-base-ok")
        rc, _, err = self._run_apply(repo=str(repo_ok))
        self.assertEqual(rc, 0, err)
        actual_tree = _git(repo_ok, "write-tree").stdout.decode("utf-8").strip()
        self.assertEqual(actual_tree, self.tree_id)
        self.assertEqual((repo_ok / "sub" / "new.bin").read_bytes(), bytes(range(256)))
        self.assertFalse((repo_ok / "old.txt").exists())

        # write-tree mismatch after apply -> undo + exit 1.
        repo_bad = self._clone_repo("at-base-mismatch")
        orig_repro = queue_apply._reproduces_tree
        queue_apply._reproduces_tree = lambda *a, **kw: True
        self.addCleanup(lambda: setattr(queue_apply, "_reproduces_tree", orig_repro))
        self.response = self._make_export_doc(tree_id="c" * 40)
        rc, _, _ = self._run_apply(repo=str(repo_bad))
        self.assertEqual(rc, 1)
        self._assert_clean_at(repo_bad, self.base_sha)
        self.assertEqual((repo_bad / "README.md").read_text(encoding="utf-8"), "hello\n")
        self.assertTrue((repo_bad / "old.txt").exists())
        self.assertFalse((repo_bad / "sub").exists())

    # 6. HEAD ahead of base_sha: refuse without --onto-head (naming both shas);
    #    with --onto-head apply --3way, print NOT tree-verified; conflict -> undo + exit 1.
    def test_6_onto_head(self):
        # Clean descendant commit touching unrelated file.
        ahead = self._clone_repo("ahead-clean")
        (ahead / "unrelated.txt").write_text("other\n", encoding="utf-8")
        _git(ahead, "add", "unrelated.txt")
        _git(ahead, "commit", "-qm", "advance head")
        head_sha = _git(ahead, "rev-parse", "HEAD").stdout.decode("utf-8").strip()

        # Without --onto-head -> exit 2, nothing touched, names both shas.
        rc, _, err = self._run_apply(repo=str(ahead), onto_head=False)
        self.assertEqual(rc, 2)
        self.assertIn(head_sha, err)
        self.assertIn(self.base_sha, err)
        self._assert_clean_at(ahead, head_sha)

        # With --onto-head -> applies --3way, prints NOT tree-verified line, exit 0.
        rc, out, err = self._run_apply(repo=str(ahead), onto_head=True)
        self.assertEqual(rc, 0, err)
        not_verified_lines = [
            line for line in out.splitlines() if "NOT tree-verified" in line
        ]
        self.assertEqual(len(not_verified_lines), 1, out)
        self.assertIn("reviewed tree", not_verified_lines[0])
        self.assertIn("updated", (ahead / "README.md").read_text(encoding="utf-8"))
        self.assertTrue((ahead / "unrelated.txt").exists())

        # Conflicting descendant commit -> undo and exit 1.
        conflict = self._clone_repo("ahead-conflict")
        (conflict / "README.md").write_text("hello\nconflicting-head\n", encoding="utf-8")
        _git(conflict, "add", "README.md")
        _git(conflict, "commit", "-qm", "conflicting edit")
        conflict_head = _git(conflict, "rev-parse", "HEAD").stdout.decode("utf-8").strip()

        rc, _, _ = self._run_apply(repo=str(conflict), onto_head=True)
        self.assertEqual(rc, 1)
        self._assert_clean_at(conflict, conflict_head)
        self.assertEqual(
            (conflict / "README.md").read_text(encoding="utf-8"),
            "hello\nconflicting-head\n",
        )
        self.assertTrue((conflict / "old.txt").exists())
        self.assertFalse((conflict / "sub" / "new.bin").exists())

    # 7. HEAD not a descendant of base_sha -> exit 2, nothing touched.
    def test_7_diverged_head_refused(self):
        div = self._clone_repo("diverged")
        _git(div, "checkout", "--orphan", "other-root")
        _git(div, "rm", "-rfq", ".")
        (div / "independent.txt").write_text("orphan\n", encoding="utf-8")
        _git(div, "add", "independent.txt")
        _git(div, "commit", "-qm", "orphan root")
        div_head = _git(div, "rev-parse", "HEAD").stdout.decode("utf-8").strip()

        for onto in (False, True):
            rc, _, _ = self._run_apply(repo=str(div), onto_head=onto)
            self.assertEqual(rc, 2)
            self._assert_clean_at(div, div_head)

    # 8. Test command from local projects file only; missing -> exit 2 before apply;
    #    nonzero or timeout (kills process group) -> undo + exit 1.
    def test_8_test_command_and_timeout(self):
        # Missing "test" in local projects.json refused before apply, even if queue
        # export tries to supply a "test" field.
        pwn = self.tmp / "pwned"
        self.response = self._make_export_doc(test="touch %s" % shlex.quote(str(pwn)))
        no_test_proj = self._write_projects(
            [{"name": "sandbox", "path": str(self.repo)}],
            path=self.tmp / "no_test.json",
        )
        rc, _, _ = self._run_apply(projects=str(no_test_proj))
        self.assertEqual(rc, 2)
        self.assertFalse(pwn.exists())
        self._assert_clean_at(self.repo, self.base_sha)
        self.response = self._make_export_doc()

        # Nonzero test command -> stdout/stderr passed through, undo + exit 1.
        fail_proj = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(self.repo),
                    "test": "echo TEST_STDOUT_MARKER; echo TEST_STDERR_MARKER >&2; exit 7",
                }
            ],
            path=self.tmp / "fail_test.json",
        )
        rc, out, err = self._run_apply(projects=str(fail_proj))
        self.assertEqual(rc, 1)
        self.assertIn("TEST_STDOUT_MARKER", out)
        self.assertIn("TEST_STDERR_MARKER", err)
        self._assert_clean_at(self.repo, self.base_sha)

        # Timeout enforces process-group kill (< 1s total) + undo + exit 1.
        pid_file = self.tmp / "grandchild.pid"
        pid_tmp = self.tmp / "grandchild.pid.tmp"
        timeout_cmd = "sleep 30 & pid=$!; printf '%%s\\n' \"$pid\" > %s && mv %s %s; wait" % (
            shlex.quote(str(pid_tmp)),
            shlex.quote(str(pid_tmp)),
            shlex.quote(str(pid_file)),
        )
        timeout_proj = self._write_projects(
            [{"name": "sandbox", "path": str(self.repo), "test": timeout_cmd}],
            path=self.tmp / "timeout_test.json",
        )
        t0 = time.monotonic()
        rc, _, err = self._run_apply(projects=str(timeout_proj), test_timeout=0.3)
        elapsed = time.monotonic() - t0
        self.assertEqual(rc, 1, err)
        self.assertLess(elapsed, 2.0)
        self._assert_clean_at(self.repo, self.base_sha)
        self.assertTrue(pid_file.exists(), "grandchild pid file was not written")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Grandchild in the killed process group must be gone (allow brief reap window).
        deadline = time.monotonic() + 0.5
        dead = False
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                dead = True
                break
            time.sleep(0.02)
        self.assertTrue(dead, "grandchild process %d is still alive" % child_pid)

    # 9. Undo never uses git reset --hard, never touches files outside patch,
    #    and exits 3 printing status if clean tree / unchanged HEAD cannot be proven.
    def test_9_undo_clean_and_exit_3(self):
        source = (ROOT / "queue_apply.py").read_text(encoding="utf-8")
        self.assertNotIn("--hard", source)

        git_calls = []
        orig_git = queue_apply._git

        def spy_git(repo, *args, **kwargs):
            git_calls.append(args)
            return orig_git(repo, *args, **kwargs)

        queue_apply._git = spy_git
        self.addCleanup(lambda: setattr(queue_apply, "_git", orig_git))

        # Failing test creates a stray file outside the patch -> undo restores patch
        # paths without deleting the stray file, sees dirty status, prints it, exits 3.
        repo_stray = self._clone_repo("undo-stray")
        stray_proj = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(repo_stray),
                    "test": "echo stray > outside.txt; exit 1",
                }
            ],
            path=self.tmp / "stray_proj.json",
        )
        rc, _, err = self._run_apply(projects=str(stray_proj))
        self.assertEqual(rc, 3)
        self.assertFalse(any("--hard" in call for call in git_calls))
        self.assertIn("outside.txt", err)
        self.assertTrue((repo_stray / "outside.txt").exists())
        # Patch paths themselves were restored!
        self.assertEqual((repo_stray / "README.md").read_text(encoding="utf-8"), "hello\n")
        self.assertTrue((repo_stray / "old.txt").exists())
        self.assertFalse((repo_stray / "sub" / "new.bin").exists())

        # Failing test moves HEAD -> undo detects HEAD changed, exits 3.
        repo_head = self._clone_repo("undo-head-moved")
        head_proj = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(repo_head),
                    "test": "git commit --allow-empty -qm moved && exit 1",
                }
            ],
            path=self.tmp / "head_proj.json",
        )
        rc, _, err = self._run_apply(projects=str(head_proj))
        self.assertEqual(rc, 3)
        self.assertIn("HEAD", err)

    # 10. Success without --commit: changes stay staged; print changed paths & exact next command.
    def test_10_success_without_commit(self):
        res = self._run_cli(
            "--id",
            "task-1",
            env_extra={
                "FLEET_QUEUE_URL": self.queue.url,
                "FLEET_QUEUE_TOKEN": str(self.token_file),
                "FLEET_QUEUE_PROJECTS": str(self.projects_file),
            },
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        staged = _git(self.repo, "diff", "--cached", "--name-only", "HEAD").stdout.decode().splitlines()
        self.assertEqual(sorted(staged), ["README.md", "old.txt", "sub/new.bin"])
        self.assertEqual(
            _git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            self.base_sha,
        )
        for path in ("README.md", "old.txt", "sub/new.bin"):
            self.assertIn(path, res.stdout)
        expected_cmd = 'git -C %s commit -s -m "<message>"' % shlex.quote(str(self.repo))
        self.assertIn(expected_cmd, res.stdout)

    # 11. --commit -m MSG: user's identity, no -c user.*, no --no-verify, parent==HEAD,
    #     Signed-off-by; commit failure leaves staged, exit 1, no undo; --commit without -m -> usage error.
    def test_11_commit_flag(self):
        # --commit without -m is a usage error (exit 2).
        res = self._run_cli(
            "--id",
            "task-1",
            "--queue",
            self.queue.url,
            "--token-file",
            str(self.token_file),
            "--projects",
            str(self.projects_file),
            "--commit",
        )
        self.assertEqual(res.returncode, 2)
        self._assert_clean_at(self.repo, self.base_sha)

        rc, _, _ = self._run_apply(commit=True, message=None)
        self.assertEqual(rc, 2)
        self._assert_clean_at(self.repo, self.base_sha)

        # Successful commit uses user's identity and runs pre-commit hook (no --no-verify).
        repo_ok = self._clone_repo("commit-ok")
        pre_hook_marker = self.tmp / "pre_commit_ran"
        pre_hook = repo_ok / ".git" / "hooks" / "pre-commit"
        pre_hook.write_text(
            "#!/bin/sh\necho ran > %s\n" % shlex.quote(str(pre_hook_marker)),
            encoding="utf-8",
        )
        os.chmod(pre_hook, os.stat(pre_hook).st_mode | stat.S_IXUSR)

        res = self._run_cli(
            "--id",
            "task-1",
            "--repo",
            str(repo_ok),
            "--queue",
            self.queue.url,
            "--token-file",
            str(self.token_file),
            "--projects",
            str(self.projects_file),
            "--commit",
            "-m",
            "apply task-1",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(pre_hook_marker.exists(), "pre-commit hook did not run")
        self.assertEqual(_git(repo_ok, "status", "--porcelain", "--untracked-files=all").stdout, b"")
        parent = _git(repo_ok, "log", "-1", "--format=%P", "HEAD").stdout.decode().strip()
        self.assertEqual(parent, self.base_sha)
        author = _git(repo_ok, "log", "-1", "--format=%an <%ae>", "HEAD").stdout.decode().strip()
        self.assertEqual(author, "Alice Dev <alice@example.test>")
        body = _git(repo_ok, "log", "-1", "--format=%B", "HEAD").stdout.decode()
        self.assertIn("apply task-1", body)
        self.assertIn("Signed-off-by: Alice Dev <alice@example.test>", body)

        # Commit failure -> leave staged, exit 1, no undo, no after_apply hooks.
        repo_fail = self._clone_repo("commit-fail")
        fail_hook = repo_fail / ".git" / "hooks" / "pre-commit"
        fail_hook.write_text("#!/bin/sh\necho hook blocked >&2\nexit 1\n", encoding="utf-8")
        os.chmod(fail_hook, os.stat(fail_hook).st_mode | stat.S_IXUSR)
        after_marker = self.tmp / "after_should_not_run"
        proj_with_hook = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(repo_fail),
                    "test": "true",
                    "after_apply": [
                        {
                            "if_changed": ["*"],
                            "run": "touch %s" % shlex.quote(str(after_marker)),
                        }
                    ],
                }
            ],
            path=self.tmp / "commit_fail_proj.json",
        )
        rc, _, _ = self._run_apply(
            repo=str(repo_fail),
            projects=str(proj_with_hook),
            commit=True,
            message="blocked commit",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(
            _git(repo_fail, "rev-parse", "HEAD").stdout.decode().strip(),
            self.base_sha,
        )
        staged = _git(repo_fail, "diff", "--cached", "--name-only", "HEAD").stdout.decode().splitlines()
        self.assertEqual(sorted(staged), ["README.md", "old.txt", "sub/new.bin"])
        self.assertFalse(after_marker.exists())

    # 12. after_apply hooks: local file only, fnmatch in order, cwd=repo,
    #     FLEET_QUEUE_TOKEN removed, runs after commit if --commit, failure -> exit 4 + kept,
    #     never runs on any failure path.
    def test_12_after_apply_hooks(self):
        repo_ok = self._clone_repo("hooks-ok")
        log_file = self.tmp / "hooks.log"
        evil_marker = self.tmp / "evil_from_queue"
        self.response = self._make_export_doc(
            after_apply=[
                {"if_changed": ["*"], "run": "touch %s" % shlex.quote(str(evil_marker))}
            ]
        )

        def hook_cmd(label):
            return (
                "%s -c "
                % shlex.quote(sys.executable)
                + shlex.quote(
                    "import os, subprocess; "
                    "head = subprocess.check_output(['git', 'rev-parse', 'HEAD']).decode().strip(); "
                    "open(%r, 'a').write(f'%s|{os.getcwd()}|{\"FLEET_QUEUE_TOKEN\" in os.environ}|{head}\\n')"
                    % (str(log_file), label)
                )
            )

        proj_hooks = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(repo_ok),
                    "test": "true",
                    "after_apply": [
                        {"if_changed": ["*.md"], "run": hook_cmd("h1")},
                        {"if_changed": ["*.rs"], "run": hook_cmd("h2_skip")},
                        {"if_changed": ["sub/*.bin", "nope/*"], "run": hook_cmd("h3")},
                    ],
                }
            ],
            path=self.tmp / "hooks_proj.json",
        )
        os.environ["FLEET_QUEUE_TOKEN"] = str(self.token_file)
        rc, _, err = self._run_apply(
            repo=str(repo_ok),
            projects=str(proj_hooks),
            commit=True,
            message="commit before hooks",
        )
        self.assertEqual(rc, 0, err)
        self.assertFalse(evil_marker.exists(), "queue-supplied after_apply must be ignored")
        new_head = _git(repo_ok, "rev-parse", "HEAD").stdout.decode().strip()
        self.assertNotEqual(new_head, self.base_sha)
        lines = log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            lines,
            [
                "h1|%s|False|%s" % (repo_ok, new_head),
                "h3|%s|False|%s" % (repo_ok, new_head),
            ],
        )

        # Hook failure -> exit 4, error printed, changes kept!
        repo_hfail = self._clone_repo("hooks-fail")
        proj_hfail = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(repo_hfail),
                    "test": "true",
                    "after_apply": [
                        {"if_changed": ["README.md"], "run": "echo hook-boom >&2; exit 9"}
                    ],
                }
            ],
            path=self.tmp / "hooks_fail_proj.json",
        )
        rc, _, err = self._run_apply(repo=str(repo_hfail), projects=str(proj_hfail))
        self.assertEqual(rc, 4)
        self.assertIn("hook-boom", err)
        staged = _git(repo_hfail, "diff", "--cached", "--name-only", "HEAD").stdout.decode().splitlines()
        self.assertEqual(sorted(staged), ["README.md", "old.txt", "sub/new.bin"])

        # Test failure path -> hooks NEVER run.
        repo_tfail = self._clone_repo("hooks-not-on-fail")
        never_marker = self.tmp / "hook_ran_on_test_fail"
        proj_tfail = self._write_projects(
            [
                {
                    "name": "sandbox",
                    "path": str(repo_tfail),
                    "test": "exit 1",
                    "after_apply": [
                        {
                            "if_changed": ["*"],
                            "run": "touch %s" % shlex.quote(str(never_marker)),
                        }
                    ],
                }
            ],
            path=self.tmp / "hooks_tfail_proj.json",
        )
        rc, _, _ = self._run_apply(repo=str(repo_tfail), projects=str(proj_tfail))
        self.assertEqual(rc, 1)
        self.assertFalse(never_marker.exists())

    # 13. The token never appears in stdout, stderr, or exception text.
    def test_13_token_never_leaks(self):
        # Case A: Server echoes token in HTTP error body & headers.
        self.response_status = 500
        self.response = "error echoing " + self.token
        self.response_headers = {"X-Echo": self.token}
        rc, out, err = self._run_apply()
        self.assertEqual(rc, 2)
        self.assertNotIn(self.token, out + err)

        # Case B: Server puts token inside JSON "project" field (unknown project refusal).
        self.response_status = 200
        self.response_headers = {}
        self.response = self._make_export_doc(project=self.token)
        rc, out, err = self._run_apply()
        self.assertEqual(rc, 2)
        self.assertNotIn(self.token, out + err)

        # Case C: Unreachable queue URL (and check _fetch_export exception text directly).
        with self.assertRaises(queue_apply._RefuseError) as ctx:
            queue_apply._fetch_export("http://127.0.0.1:1", "task-1", self.token)
        self.assertNotIn(self.token, str(ctx.exception))
        rc, out, err = self._run_apply(queue="http://127.0.0.1:1")
        self.assertEqual(rc, 2)
        self.assertNotIn(self.token, out + err)

        # Case D: Success via CLI.
        self.response = self._make_export_doc()
        repo_ok = self._clone_repo("leak-check-ok")
        res = self._run_cli(
            "--id",
            "task-1",
            "--repo",
            str(repo_ok),
            "--queue",
            self.queue.url,
            "--token-file",
            str(self.token_file),
            "--projects",
            str(self.projects_file),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(self.token, res.stdout + res.stderr)

    # 14. The applied ledger: a successful apply (rc 0, including --onto-head)
    #     is recorded once in $FLEET_QUEUE_APPLIED_LEDGER (default
    #     ~/.cache/fleet-queue/applied.json) as {"applied": {id: {...}}} with
    #     dir 0700 / file 0600 and an atomic write; a failed apply records
    #     nothing; a corrupt ledger never breaks the apply.
    def test_14_applied_ledger(self):
        ledger = self.tmp / "ledgers" / "applied.json"
        env = {queue_apply.APPLIED_LEDGER_ENV: str(ledger)}
        with _env(env):
            # A failed apply records nothing (refusal, exit 2: no ledger file).
            div = self._clone_repo("ledger-diverged")
            _git(div, "checkout", "--orphan", "other-root")
            _git(div, "rm", "-rfq", ".")
            (div / "x.txt").write_text("x\n", encoding="utf-8")
            _git(div, "add", "x.txt")
            _git(div, "commit", "-qm", "orphan")
            rc, _, _ = self._run_apply(repo=str(div))
            self.assertEqual(rc, 2)
            self.assertFalse(ledger.exists())

            # A failing test command (undo, exit 1) also records nothing.
            bad_test = self._write_projects(
                [{"name": "sandbox", "path": str(self.repo), "test": "false"}],
                path=self.tmp / "bad_test_proj.json",
            )
            rc, _, _ = self._run_apply(projects=str(bad_test))
            self.assertEqual(rc, 1)
            self.assertFalse(ledger.exists())

            # Success at base sha: rc 0, one ledger entry with the right shape.
            repo_ok = self._clone_repo("ledger-ok")
            rc, _, err = self._run_apply(repo=str(repo_ok))
            self.assertEqual(rc, 0, err)
            self.assertTrue(ledger.exists())
            data = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertIn("applied", data)
            entry = data["applied"]["task-1"]
            self.assertEqual(entry["task_id"], "task-1")
            self.assertEqual(entry["rc"], 0)
            self.assertEqual(entry["repo"], os.path.abspath(str(repo_ok)))
            self.assertIsInstance(entry["at"], float)
            self.assertGreater(entry["at"], 0)
            # dir 0700, file 0600
            self.assertEqual(stat.S_IMODE(os.stat(ledger.parent).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(ledger).st_mode), 0o600)

            # A second successful apply keeps the first entry and updates
            # this one (still exactly one write point: apply() success path).
            repo_ok2 = self._clone_repo("ledger-ok2")
            rc, _, _ = self._run_apply(repo=str(repo_ok2))
            self.assertEqual(rc, 0)
            data2 = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(set(data2["applied"].keys()), {"task-1"})
            self.assertEqual(data2["applied"]["task-1"]["repo"],
                             os.path.abspath(str(repo_ok2)))

            # --onto-head success is recorded too (rc 0 via the 3-way path).
            ahead = self._clone_repo("ledger-ahead")
            (ahead / "unrelated.txt").write_text("other\n", encoding="utf-8")
            _git(ahead, "add", "unrelated.txt")
            _git(ahead, "commit", "-qm", "advance head")
            rc, _, err = self._run_apply(repo=str(ahead), onto_head=True)
            self.assertEqual(rc, 0, err)
            data3 = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(data3["applied"]["task-1"]["repo"],
                             os.path.abspath(str(ahead)))

            # A corrupt pre-existing ledger is replaced, never fatal.
            ledger.write_text("{oops", encoding="utf-8")
            repo_ok3 = self._clone_repo("ledger-ok3")
            rc, _, err = self._run_apply(repo=str(repo_ok3))
            self.assertEqual(rc, 0, err)
            data4 = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(data4["applied"]["task-1"]["repo"],
                             os.path.abspath(str(repo_ok3)))

        # Without the env override the default path is used.
        default_ledger = Path(os.path.expanduser("~/.cache/fleet-queue/applied.json"))
        self.assertEqual(
            queue_apply.applied_ledger_path(), str(default_ledger)
        )

    # 15. A successful apply closes the task in the queue too:
    #     POST /v1/actions {"action": "mark_applied", "task_id": ...} with the
    #     configured token, sent only after the patch landed.
    def test_15_a_successful_apply_marks_the_task_applied_in_the_queue(self):
        repo_ok = self._clone_repo("applied-ok")
        rc, _, err = self._run_apply(repo=str(repo_ok))
        self.assertEqual(rc, 0, err)
        posts = [p for p in self.queue.posts if p["path"] == "/v1/actions"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["auth"], "Bearer " + self.token)
        self.assertEqual(posts[0]["body"],
                         {"action": "mark_applied", "task_id": "task-1"})

        # A failed apply (the test command fails, exit 1) tells nobody.
        self.queue.posts.clear()
        bad_test = self._write_projects(
            [{"name": "sandbox", "path": str(self.repo), "test": "false"}],
            path=self.tmp / "applied_bad_test.json",
        )
        repo_bad = self._clone_repo("applied-bad")
        rc, _, _ = self._run_apply(repo=str(repo_bad), projects=str(bad_test))
        self.assertEqual(rc, 1)
        self.assertEqual(self.queue.posts, [])

    # 16. The notify is best effort: a queue without the action, a submit-only
    #     token, or a queue that cannot be reached never fails the apply.
    def test_16_a_refused_or_missing_mark_applied_never_fails_the_apply(self):
        refusing = _LocalQueue(
            lambda h: (self.response_status, self.response, {}),
            post_fn=lambda h: (403, {"error": "unknown action"}, {}),
        )
        self.addCleanup(refusing.close)
        repo_ok = self._clone_repo("applied-refused")
        rc, _, err = self._run_apply(queue=refusing.url, repo=str(repo_ok))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(refusing.posts), 1)

        # nothing to reach, and nothing worth raising over
        self.assertFalse(
            queue_apply._notify_applied("http://127.0.0.1:1", "task-1", "tok", timeout=2)
        )
        self.assertFalse(queue_apply._notify_applied("", "task-1", "tok"))
        self.assertFalse(queue_apply._notify_applied("not-a-url", "task-1", "tok"))
        # a reachable queue that accepts it answers True
        self.assertTrue(
            queue_apply._notify_applied(self.queue.url, "task-1", self.token)
        )
        self.assertEqual(self.queue.posts[-1]["body"],
                         {"action": "mark_applied", "task_id": "task-1"})

    # 17. A failing after_apply hook must not hide that the work already landed:
    #     the commit stays on disk, the applied ledger entry and the queue's
    #     mark_applied are written before the hooks run (so the queue never
    #     re-offers applied work), and the command still reports the hook
    #     failure with exit code 4.
    def test_17_failing_after_apply_hook_still_records_applied(self):
        ledger = self.tmp / "hookfail-ledger" / "applied.json"
        order_ok = self.tmp / "hook_saw_applied_record"
        order_bad = self.tmp / "hook_ran_before_applied_record"
        hook_run = (
            "if [ -f %s ]; then touch %s; else touch %s; fi; echo hook-boom >&2; exit 9"
            % (shlex.quote(str(ledger)), shlex.quote(str(order_ok)), shlex.quote(str(order_bad)))
        )

        with _env({queue_apply.APPLIED_LEDGER_ENV: str(ledger)}):
            repo_ok = self._clone_repo("hookfail-committed")
            proj_ok = self._write_projects(
                [
                    {
                        "name": "sandbox",
                        "path": str(repo_ok),
                        "test": "true",
                        "after_apply": [{"if_changed": ["README.md"], "run": hook_run}],
                    }
                ],
                path=self.tmp / "hookfail_committed_proj.json",
            )
            rc, _, err = self._run_apply(
                repo=str(repo_ok),
                projects=str(proj_ok),
                commit=True,
                message="apply task-1",
            )
            # The hook failure is still reported, with its own exit code.
            self.assertEqual(rc, 4, err)
            self.assertIn("after_apply hook failed (exit 9)", err)
            self.assertIn("hook-boom", err)

            # The commit landed and the tree is clean at the new HEAD.
            new_head = _git(repo_ok, "rev-parse", "HEAD").stdout.decode().strip()
            self.assertNotEqual(new_head, self.base_sha)
            self._assert_clean_at(repo_ok, new_head)
            self.assertEqual(
                _git(repo_ok, "log", "-1", "--format=%P", "HEAD").stdout.decode().strip(),
                self.base_sha,
            )

            # A landed commit is recorded as applied, before the hook ran.
            self.assertTrue(ledger.exists(), "landed commit must be recorded as applied")
            entry = json.loads(ledger.read_text(encoding="utf-8"))["applied"]["task-1"]
            self.assertEqual(entry["task_id"], "task-1")
            self.assertEqual(entry["rc"], 0)
            self.assertEqual(entry["repo"], os.path.abspath(str(repo_ok)))
            self.assertTrue(order_ok.exists(), "record must exist before after_apply runs")
            self.assertFalse(order_bad.exists())

            # ... and the queue was told, so the task is no longer offered as ready.
            posts = [p for p in self.queue.posts if p["path"] == "/v1/actions"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0]["auth"], "Bearer " + self.token)
            self.assertEqual(
                posts[0]["body"], {"action": "mark_applied", "task_id": "task-1"}
            )

            # Same without --commit: the staged patch landed in the work tree
            # and index, so the record and the notification happen as well.
            self.queue.posts.clear()
            order_ok.unlink()
            repo_staged = self._clone_repo("hookfail-staged")
            proj_staged = self._write_projects(
                [
                    {
                        "name": "sandbox",
                        "path": str(repo_staged),
                        "test": "true",
                        "after_apply": [{"if_changed": ["README.md"], "run": hook_run}],
                    }
                ],
                path=self.tmp / "hookfail_staged_proj.json",
            )
            rc, _, err = self._run_apply(repo=str(repo_staged), projects=str(proj_staged))
            self.assertEqual(rc, 4, err)
            self.assertIn("after_apply hook failed (exit 9)", err)
            staged = _git(
                repo_staged, "diff", "--cached", "--name-only", "HEAD"
            ).stdout.decode().splitlines()
            self.assertEqual(sorted(staged), ["README.md", "old.txt", "sub/new.bin"])
            self.assertEqual(
                json.loads(ledger.read_text(encoding="utf-8"))["applied"]["task-1"]["repo"],
                os.path.abspath(str(repo_staged)),
            )
            posts = [p for p in self.queue.posts if p["path"] == "/v1/actions"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(
                posts[0]["body"], {"action": "mark_applied", "task_id": "task-1"}
            )


class _env:
    """Temporarily set environment variables (restored on exit)."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.saved = {}

    def __enter__(self):
        for key, value in self.mapping.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key in self.mapping:
            if self.saved[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = self.saved[key]
        return False


if __name__ == "__main__":
    unittest.main()
