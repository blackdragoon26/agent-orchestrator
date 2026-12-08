"""Behavioral acceptance test: queue_export.py fetches a ready task and verifies it before writing.
Run from the repo root: python3 -m unittest -v test_queue_export
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from queue_store import QueueStore

ROOT = Path(os.getcwd())


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def git(cwd, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    out = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, input=data).stdout
    return out


class ExportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.repo = self.tmp / "sandbox"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("sandbox\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        work = self.tmp / "work"
        git(self.tmp, "clone", "-q", str(self.repo), str(work))
        (work / "README.md").write_text("sandbox\nchanged\n")
        (work / "new.bin").write_bytes(bytes(range(256)))
        git(work, "add", "-A")
        self.patch = git(work, "diff", "--cached", "--binary", self.base)
        self.tree = git(work, "write-tree").decode().strip()

        self.SUB = "tok-sub-" + secrets.token_hex(16)
        self.ACT = "tok-act-" + secrets.token_hex(16)
        q = self.tmp / "queue"
        q.mkdir()
        tokens = q / "tokens.json"
        tokens.write_text(json.dumps({"submit": [h(self.SUB)], "actions": [h(self.ACT)],
                                      "runners": {"vm": h("tok-vm-" + secrets.token_hex(8))}}))
        os.chmod(tokens, 0o600)
        self.qhome = q / "home"
        out = q / "out"
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        self.env = env
        self.server = subprocess.Popen(
            [sys.executable, str(ROOT / "queue_server.py"), "--host", "127.0.0.1", "--port", "0",
             "--home", str(self.qhome), "--tokens", str(tokens)],
            stdout=out.open("w"), stderr=(q / "err").open("w"), stdin=subprocess.DEVNULL, env=env)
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
        self.token_file = self.tmp / "sub.token"
        self.token_file.write_text(self.SUB + "\n")
        os.chmod(self.token_file, 0o600)
        self.out = self.tmp / "export"

    def _stop(self):
        self.server.terminate()
        self.server.wait(10)

    def ready_task(self, task_id="x", tree=None, finish=True, reviewer="vibe", self_review=()):
        s = QueueStore(str(self.qhome / "queue.db"), self_review=self_review)
        s.submit(project="sandbox", base_sha=self.base, task="change readme", task_id=task_id)
        w = s.lease_work("vm", ["codex"])
        s.complete_work(w["attempt_id"], "vm", 0, self.patch, tree or self.tree)
        if finish:
            r = s.lease_review("vivo", [reviewer])
            digest = hashlib.sha256(self.patch).hexdigest()
            self.assertEqual(s.complete_review(r["attempt_id"], "vivo", "pass", "good", tree or self.tree, digest),
                             "ready")

    def export(self, task_id="x", repo=True, url=None, extra=()):
        argv = [sys.executable, str(ROOT / "queue_export.py"), "--queue", url or self.url,
                "--token-file", str(self.token_file), "--id", task_id, "--out", str(self.out), *extra]
        if repo:
            argv += ["--repo", str(self.repo)]
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, env=self.env,
                              stdin=subprocess.DEVNULL)

    def written(self):
        return sorted(p.name for p in self.out.iterdir()) if self.out.exists() else []

    def test_export_verifies_and_writes(self):
        self.ready_task()
        head_before = git(self.repo, "rev-parse", "HEAD")
        r = self.export()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.written(), ["APPLY.md", "change.patch"])
        self.assertEqual((self.out / "change.patch").read_bytes(), self.patch)
        apply_md = (self.out / "APPLY.md").read_text()
        for needle in (self.base, self.tree, hashlib.sha256(self.patch).hexdigest(), "pass", "codex", "vibe",
                       "cross-model review"):
            self.assertIn(needle, apply_md)
        self.assertNotIn("SELF-REVIEW", apply_md)
        # the repo is only read: no checkout, index or ref change
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), b"")
        self.assertNotIn(self.SUB, r.stdout + r.stderr)
        # the exported patch really reproduces the tree on the base
        check = self.tmp / "check"
        git(self.tmp, "clone", "-q", str(self.repo), str(check))
        git(check, "apply", "--index", str(self.out / "change.patch"))
        self.assertEqual(git(check, "write-tree").decode().strip(), self.tree)

    def test_self_review_is_flagged(self):
        self.ready_task(reviewer="codex", self_review=("codex",))
        r = self.export()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        apply_md = (self.out / "APPLY.md").read_text()
        self.assertIn("SELF-REVIEW", apply_md)
        self.assertNotIn("cross-model review", apply_md)

    def test_unknown_review_kind_is_never_called_cross_model(self):
        import base64
        patch, base, tree = self.patch, self.base, self.tree
        for value in (None, "false", 0):
            doc = {"task_id": "x", "project": "sandbox", "base_sha": base, "tree_id": tree,
                   "digest": hashlib.sha256(patch).hexdigest(), "patch_b64": base64.b64encode(patch).decode(),
                   "verdict": {"verdict": "pass", "reason": ""}, "worker_provider": "codex",
                   "reviewer_provider": "vibe", "self_review": value}

            class Fake(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    body = json.dumps(doc).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            fake = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
            threading.Thread(target=fake.serve_forever, daemon=True).start()
            self.addCleanup(fake.server_close)
            self.addCleanup(fake.shutdown)
            out = self.tmp / ("export-%r" % (value,))
            r = subprocess.run([sys.executable, str(ROOT / "queue_export.py"), "--queue",
                                "http://127.0.0.1:%d" % fake.server_port, "--token-file", str(self.token_file),
                                "--id", "x", "--out", str(out), "--repo", str(self.repo)],
                               capture_output=True, text=True, timeout=60, env=self.env, stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            apply_md = (out / "APPLY.md").read_text()
            self.assertNotIn("cross-model review", apply_md, value)
            self.assertIn("review kind unknown", apply_md, value)

    def test_without_repo_still_checks_digest(self):
        self.ready_task()
        r = self.export(repo=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.out / "change.patch").read_bytes(), self.patch)

    def test_tree_mismatch_writes_nothing(self):
        self.ready_task(tree="e" * 40)
        r = self.export()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.written(), [])

    def test_digest_mismatch_writes_nothing(self):
        self.ready_task()
        with closing(sqlite3.connect(str(self.qhome / "queue.db"))) as db, db:
            db.execute("UPDATE patches SET digest = ?", ("0" * 64,))
            db.execute("UPDATE attempts SET digest = ? WHERE digest IS NOT NULL", ("0" * 64,))
        r = self.export(repo=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.written(), [])

    def test_not_ready_and_unknown(self):
        self.ready_task(finish=False)
        self.assertEqual(self.export().returncode, 1)
        self.assertEqual(self.export(task_id="nope").returncode, 1)
        self.assertEqual(self.written(), [])

    def test_token_file_must_be_private(self):
        self.ready_task()
        os.chmod(self.token_file, 0o644)
        r = self.export()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.written(), [])

    def test_never_follows_redirects(self):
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
                self.send_header("Location", "http://127.0.0.1:%d/x" % thief.server_port)
                self.send_header("Content-Length", "0")
                self.end_headers()

        q = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=q.serve_forever, daemon=True).start()
        self.addCleanup(q.server_close)
        self.addCleanup(q.shutdown)
        r = self.export(url="http://127.0.0.1:%d" % q.server_port)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(seen, [])
        self.assertEqual(self.written(), [])


if __name__ == "__main__":
    unittest.main()
