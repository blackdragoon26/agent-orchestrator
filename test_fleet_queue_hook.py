"""Behavioral tests for the FLEET_QUEUE_URL hook in fleet.py.

With FLEET_QUEUE_URL set, fleet.py forwards submit/submit-batch/status/requeue
to the shared queue through fleet_queue_cli.py (exiting with its return code,
without touching the local FLEET_HOME) and refuses burn/run/export with exit 2.
With FLEET_QUEUE_URL unset or empty, fleet.py behaves exactly as before: the
same commands write the local FLEET_HOME queue and never reach the shared one.

fleet.py runs as a subprocess (python3 fleet.py ...) with an explicit env dict
copied from os.environ; FLEET_QUEUE_URL and FLEET_HOME are never set in this
process's own os.environ. A real queue_server.py runs on 127.0.0.1 in a temp
dir (the pattern from test_fleet_queue_cli.py), with a temp git repo, a temp
projects file and a submit token file with mode 0600.
Run from the repo root: python3 -m unittest -q test_fleet_queue_hook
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
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(os.getcwd())

from queue_client import QueueClient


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
    """queue_server.py on 127.0.0.1 with --port 0, as in test_fleet_queue_cli.py."""

    def __init__(self, tmp, tokens_doc):
        self.tmp = Path(tmp)
        self.tokens = self.tmp / "tokens.json"
        self.tokens.write_text(json.dumps(tokens_doc))
        os.chmod(self.tokens, 0o600)
        self.out = self.tmp / "server.out"
        self.err = self.tmp / "server.err"
        argv = [sys.executable, str(ROOT / "queue_server.py"), "--host", "127.0.0.1",
                "--port", "0", "--home", str(self.tmp / "server-home"),
                "--tokens", str(self.tokens)]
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


class FleetQueueHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "sandbox"
        self.head = make_repo(self.repo)
        self.projects = self.tmp / "projects.json"
        self.projects.write_text(json.dumps(
            {"projects": [{"name": "sandbox", "path": str(self.repo)}]}))
        self.home = self.tmp / "fleet-home"      # the subprocess's FLEET_HOME

        self.SUB = "tok-sub-" + secrets.token_hex(16)
        doc = {"submit": [h(self.SUB)],
               "actions": [h("tok-act-" + secrets.token_hex(16))],
               "runners": {"vm": h("tok-vm-" + secrets.token_hex(16))}}
        self.srv = Server(self.tmp, doc)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()
        self.url = self.srv.base

        self.token_file = self.tmp / "submit.token"
        self.token_file.write_text(self.SUB + "\n")
        os.chmod(self.token_file, 0o600)

        self.ids = ["q1", "q2", "q3"]
        rows = [
            {"id": "q1", "task": "first hook task", "paths": "docs", "acceptance": "true"},
            "# a comment line",
            "",
            {"id": "q2", "task": "second hook task"},
            {"id": "q3", "task": "third hook task", "work_limit": 600},
        ]
        self.jsonl = self.tmp / "tasks.jsonl"
        self.jsonl.write_text("\n".join(json.dumps(r) if isinstance(r, dict) else r
                                        for r in rows) + "\n")

    # -- helpers -------------------------------------------------------------

    def fleet_env(self, queue_url, home, token_file):
        """An explicit env dict for the fleet.py subprocess, built from a copy
        of os.environ. queue_url=None leaves FLEET_QUEUE_URL absent, "" sets it
        empty; neither this process's os.environ nor FLEET_HOME is ever set
        there, only in this copy."""
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") and not k.lower().endswith("_proxy")}
        env.pop("FLEET_QUEUE_URL", None)
        if queue_url is not None:
            env["FLEET_QUEUE_URL"] = queue_url
        env["FLEET_HOME"] = str(home)
        env["FLEET_QUEUE_TOKEN"] = str(token_file or self.token_file)
        env["FLEET_QUEUE_PROJECTS"] = str(self.projects)
        return env

    def run_fleet(self, *args, queue_url=None, home=None, token_file=None):
        env = self.fleet_env(queue_url, home or self.home, token_file)
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args],
                              capture_output=True, text=True, timeout=60, env=env,
                              cwd=str(self.tmp), stdin=subprocess.DEVNULL)

    def client(self):
        return QueueClient(self.url, str(self.token_file))

    def home_files(self, home=None):
        home = home or self.home
        if not home.exists():
            return []
        return [p for p in home.rglob("*") if p.is_file()]

    # -- (a) FLEET_QUEUE_URL set: submit-batch lands in the shared queue -----

    def test_queue_url_set_submit_batch_goes_to_shared_queue_and_home_stays_empty(self):
        r = self.run_fleet("submit-batch", "--repo", str(self.repo), "--file", str(self.jsonl),
                           queue_url=self.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("3 tasks queued", r.stdout)
        docs = {t["id"]: t for t in self.client().status()}
        self.assertEqual(sorted(docs), self.ids)
        for tid in self.ids:
            self.assertEqual(docs[tid]["status"], "queued")
            self.assertEqual(docs[tid]["base_sha"], self.head)
            self.assertEqual(docs[tid]["project"], "sandbox")
        self.assertEqual(self.home_files(), [])
        self.assertFalse(self.home.exists())

    # -- (b) FLEET_QUEUE_URL set: status lists those ids -----------------------

    def test_queue_url_set_status_lists_the_queued_ids(self):
        r = self.run_fleet("submit-batch", "--repo", str(self.repo), "--file", str(self.jsonl),
                           queue_url=self.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_fleet("status", queue_url=self.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), len(self.ids))
        for tid in self.ids:
            line = next(l for l in lines if l.startswith(tid + " "))
            self.assertIn("queued", line)
        r = self.run_fleet("status", "--id", "q1", queue_url=self.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        self.assertIn("q1", r.stdout)
        self.assertEqual(self.home_files(), [])

    # -- submit / requeue are forwarded too, with the CLI's exit code ----------

    def test_queue_url_set_submit_and_requeue_are_forwarded(self):
        r = self.run_fleet("submit", "--repo", str(self.repo), "--task", "single hook task",
                           "--id", "s1", queue_url=self.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("submitted s1", r.stdout)
        doc = self.client().status("s1")
        self.assertEqual(doc["status"], "queued")
        self.assertEqual(doc["base_sha"], self.head)

        self.client().cancel("s1")
        self.assertEqual(self.client().status("s1")["status"], "cancelled")
        r = self.run_fleet("requeue", "--id", "s1", queue_url=self.url)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("requeued s1", r.stdout)
        self.assertEqual(self.client().status("s1")["status"], "queued")
        self.assertEqual(self.home_files(), [])

    def test_queue_url_set_failure_exits_with_the_cli_return_code(self):
        wrong = "wrong-" + secrets.token_hex(16)
        bad = self.tmp / "bad.token"
        bad.write_text(wrong + "\n")
        os.chmod(bad, 0o600)
        r = self.run_fleet("status", queue_url=self.url, token_file=bad)
        self.assertEqual(r.returncode, 1)
        err = r.stderr.strip()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertNotIn(wrong, r.stdout + r.stderr)
        self.assertNotIn(self.SUB, r.stdout + r.stderr)
        self.assertEqual(self.home_files(), [])

    # -- (c) FLEET_QUEUE_URL set: burn / run / export are refused -------------

    def test_queue_url_set_burn_run_export_exit_2_and_touch_nothing(self):
        for args in (["burn"], ["run", "--once"], ["export", "--id", "q1"]):
            with self.subTest(args=args):
                r = self.run_fleet(*args, queue_url=self.url)
                self.assertEqual(r.returncode, 2, (r.returncode, r.stdout, r.stderr))
                self.assertEqual(r.stdout, "")
                err = r.stderr.strip()
                self.assertEqual(len(err.splitlines()), 1, err)
                self.assertIn("%s is disabled while FLEET_QUEUE_URL is set" % args[0], err)
                if args[0] == "export":
                    self.assertIn("queue_export.py", err)
                else:
                    self.assertNotIn("queue_export.py", err)
        self.assertEqual(self.home_files(), [])
        self.assertFalse(self.home.exists())
        self.assertEqual(self.client().status(), [])

    # -- (d) FLEET_QUEUE_URL unset or empty: local queue as before ------------

    def test_queue_url_unset_or_empty_submit_batch_stays_local(self):
        for label, queue_url in (("unset", None), ("empty", "")):
            with self.subTest(queue_url=label):
                home = self.tmp / ("fleet-home-" + label)
                r = self.run_fleet("submit-batch", "--repo", str(self.repo),
                                   "--file", str(self.jsonl), queue_url=queue_url, home=home)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("3 tasks queued", r.stdout)
                self.assertTrue((home / "fleet.db").exists())
                with closing(sqlite3.connect(home / "fleet.db")) as conn:
                    rows = conn.execute(
                        "SELECT id, status, base_sha FROM tasks ORDER BY id").fetchall()
                self.assertEqual([row[0] for row in rows], self.ids)
                for _tid, status, base_sha in rows:
                    self.assertEqual(status, "queued")
                    self.assertEqual(base_sha, self.head)
                # status still reads the local queue on this path
                r = self.run_fleet("status", queue_url=queue_url, home=home)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                for tid in self.ids:
                    self.assertIn(tid, r.stdout)
                # and nothing reached the shared queue server
                self.assertEqual(self.client().status(), [])


if __name__ == "__main__":
    unittest.main()
