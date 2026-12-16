"""Behavioral tests for fleet_queue_cli.py against a real queue_server.py
started on 127.0.0.1 in a temp dir (the pattern from test_queue_server.py), a
temp git repo and a temp projects file.
Run from the repo root: python3 -m unittest -q test_fleet_queue_cli
"""
import builtins
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(os.getcwd())

import fleet_queue_cli
from queue_client import QueueClient
from queue_store import QueueStore


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True).stdout


def clean_env():
    return {
        k: v for k, v in os.environ.items()
        if not k.lower().endswith("_proxy")
        and not k.startswith("FLEET_QUEUE_")
        and k != "FLEET_CLIENT_CONFIG"
    }


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("repo\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return git(path, "rev-parse", "HEAD").decode().strip()


class Server:
    """queue_server.py on 127.0.0.1 with --port 0, as in test_queue_server.py."""

    def __init__(self, tmp, tokens_doc):
        self.tmp = Path(tmp)
        self.tokens = self.tmp / "tokens.json"
        self.tokens.write_text(json.dumps(tokens_doc))
        os.chmod(self.tokens, 0o600)
        self.out = self.tmp / "server.out"
        self.err = self.tmp / "server.err"
        argv = [sys.executable, str(ROOT / "queue_server.py"), "--host", "127.0.0.1",
                "--port", "0", "--home", str(self.tmp / "home"), "--tokens", str(self.tokens)]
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


class FleetQueueCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "sandbox"
        self.head = make_repo(self.repo)
        self.projects = self.tmp / "projects.json"
        self.projects.write_text(json.dumps(
            {"projects": [{"name": "sandbox", "path": str(self.repo)}]}))

        self.SUB = "tok-sub-" + secrets.token_hex(16)
        self.ACT = "tok-act-" + secrets.token_hex(16)
        self.VM = "tok-vm-" + secrets.token_hex(16)
        doc = {"submit": [h(self.SUB)], "actions": [h(self.ACT)], "runners": {"vm": h(self.VM)}}
        self.srv = Server(self.tmp, doc)
        self.addCleanup(self.srv.stop)
        self.srv.wait_listening()
        self.url = self.srv.base

        self.token_file = self.tmp / "submit.token"
        self.token_file.write_text(self.SUB + "\n")
        os.chmod(self.token_file, 0o600)

    def cli(self, *args, token_file=None, env_extra=None):
        env = clean_env()
        env["HOME"] = str(self.tmp / "empty-home")
        env["FLEET_CLIENT_CONFIG"] = str(self.tmp / "no-config.json")
        env["FLEET_QUEUE_URL"] = self.url
        env["FLEET_QUEUE_TOKEN"] = str(token_file or self.token_file)
        env["FLEET_QUEUE_PROJECTS"] = str(self.projects)
        if env_extra:
            env.update(env_extra)
        return subprocess.run([sys.executable, str(ROOT / "fleet_queue_cli.py"), *args],
                              capture_output=True, text=True, timeout=60, env=env,
                              stdin=subprocess.DEVNULL)

    def client(self):
        return QueueClient(self.url, str(self.token_file))

    # -- submit-batch / status ----------------------------------------------

    def test_submit_batch_lands_every_task_and_status_lists_them(self):
        jsonl = self.tmp / "tasks.jsonl"
        rows = [
            {"id": "b1", "task": "first task", "paths": "docs", "acceptance": "true",
             "priority": 3},
            "# a comment line",
            "",
            {"id": "b2", "task": "second task"},
            {"id": "b3", "task": "third task", "work_limit": 600},
        ]
        jsonl.write_text("\n".join(json.dumps(r) if isinstance(r, dict) else r
                                   for r in rows) + "\n")
        r = self.cli("submit-batch", "--repo", str(self.repo), "--file", str(jsonl))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("3 tasks queued", r.stdout)
        for tid in ("b1", "b2", "b3"):
            self.assertIn("queued %s:" % tid, r.stdout)

        client = self.client()
        for tid in ("b1", "b2", "b3"):
            doc = client.status(tid)
            self.assertEqual(doc["status"], "queued")
            self.assertEqual(doc["base_sha"], self.head)
            self.assertEqual(doc["project"], "sandbox")

        r = self.cli("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 3)
        for tid in ("b1", "b2", "b3"):
            line = next(l for l in lines if l.startswith(tid + " "))
            self.assertIn("queued", line)

        r = self.cli("status", "--id", "b1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        self.assertIn("b1", r.stdout)
        self.assertIn("queued", r.stdout)

    def test_submit_single_task(self):
        r = self.cli("submit", "--repo", str(self.repo), "--task", "single task",
                     "--id", "s1", "--paths", "docs,README.md", "--acceptance", "true",
                     "--work-limit", "300")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("submitted s1", r.stdout)
        doc = self.client().status("s1")
        self.assertEqual(doc["status"], "queued")
        self.assertEqual(doc["base_sha"], self.head)
        self.assertEqual(doc["paths"], "docs,README.md")
        self.assertEqual(doc["acceptance"], "true")
        self.assertEqual(doc["work_limit"], 300)

    def test_status_prints_attempt_runner_provider_self_review(self):
        client = self.client()
        client.submit({"project": "sandbox", "base_sha": self.head, "task": "t", "id": "att1"})
        store = QueueStore(str(self.srv.tmp / "home" / "queue.db"))
        self.assertIsNotNone(store.lease_work("vm", ["codex"]))
        r = self.cli("status", "--id", "att1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        line = r.stdout.splitlines()[0]
        self.assertIn("att1", line)
        self.assertIn("running", line)
        self.assertIn("runner=vm", line)
        self.assertIn("provider=codex", line)
        self.assertIn("self_review=unknown", line)  # a worker attempt has no self_review

    def test_cancel_and_requeue_from_cli(self):
        self.client().submit({"project": "sandbox", "base_sha": self.head, "task": "t",
                              "id": "c1"})
        r = self.cli("cancel", "--id", "c1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cancelled c1", r.stdout)
        r = self.cli("status", "--id", "c1")
        self.assertIn("cancelled", r.stdout)
        r = self.cli("requeue", "--id", "c1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("requeued c1", r.stdout)
        r = self.cli("status", "--id", "c1")
        self.assertIn("queued", r.stdout)

    def test_requeue_review_only_reviews_the_stored_patch(self):
        client = self.client()
        client.submit({"project": "sandbox", "base_sha": self.head, "task": "t",
                       "id": "rv1"})
        store = QueueStore(str(self.srv.tmp / "home" / "queue.db"))
        w = store.lease_work("vm", ["codex"])
        patch = b"diff --git a b\n"
        digest = hashlib.sha256(patch).hexdigest()
        store.complete_work(w["attempt_id"], "vm", 0, patch, "b" * 40)
        for _ in range(3):  # three unusable reviews escalate it, patch stored
            r = store.lease_review("vivo", ["vibe"])
            store.complete_review(r["attempt_id"], "vivo", "retry", "unparseable",
                                  "b" * 40, digest)
        self.assertEqual(client.status("rv1")["status"], "escalated")
        r = self.cli("requeue", "--id", "rv1", "--review-only")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("re-review queued rv1", r.stdout)
        doc = client.status("rv1")
        self.assertEqual((doc["status"], doc["review_retries"]), ("review_pending", 0))
        # review only: no worker rewrite, the same patch is leased to a reviewer
        self.assertIsNone(store.lease_work("vm", ["codex"]))
        self.assertEqual(store.lease_review("vivo", ["vibe"])["patch"], patch)
        # the flag needs an id, and the plain requeue path still works
        r = self.cli("requeue", "--review-only")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--review-only needs --id", r.stderr)
        store.submit("sandbox", self.head, "other", task_id="plain")
        store.cancel("plain")
        r = self.cli("requeue", "--id", "plain")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("requeued plain", r.stdout)
        self.assertEqual(client.status("plain")["status"], "queued")

    # -- failures: nonzero exit, one-line error, no token leak ---------------

    def test_wrong_token_exits_nonzero_without_leaking_it(self):
        wrong = "wrong-" + secrets.token_hex(16)
        bad = self.tmp / "bad.token"
        bad.write_text(wrong + "\n")
        os.chmod(bad, 0o600)
        r = self.cli("status", token_file=bad)
        self.assertNotEqual(r.returncode, 0)
        err = r.stderr.strip()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertNotIn(wrong, r.stdout + r.stderr)
        self.assertNotIn(self.SUB, r.stdout + r.stderr)

    def test_token_file_mode_0644_exits_nonzero(self):
        os.chmod(self.token_file, 0o644)
        r = self.cli("status")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertNotIn(self.SUB, r.stdout + r.stderr)

    def test_unknown_repo_exits_nonzero(self):
        other = self.tmp / "other-repo"
        make_repo(other)
        r = self.cli("submit", "--repo", str(other), "--task", "nope")
        self.assertNotEqual(r.returncode, 0)
        err = r.stderr.strip()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("unknown repo", err)

    def test_submit_batch_with_duplicate_id_fails_and_names_it(self):
        jsonl = self.tmp / "dup.jsonl"
        jsonl.write_text(json.dumps({"id": "d1", "task": "one"}) + "\n"
                         + json.dumps({"id": "d2", "task": "two"}) + "\n"
                         + json.dumps({"id": "d2", "task": "two again"}) + "\n")
        r = self.cli("submit-batch", "--repo", str(self.repo), "--file", str(jsonl))
        self.assertNotEqual(r.returncode, 0)
        err = r.stderr.strip()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("d2", err)

    def test_missing_queue_url_exits_nonzero(self):
        env = clean_env()
        env["HOME"] = str(self.tmp / "empty-home")
        env["FLEET_CLIENT_CONFIG"] = str(self.tmp / "no-config.json")
        env["FLEET_QUEUE_TOKEN"] = str(self.token_file)
        env["FLEET_QUEUE_PROJECTS"] = str(self.projects)
        r = subprocess.run([sys.executable, str(ROOT / "fleet_queue_cli.py"), "status"],
                           capture_output=True, text=True, timeout=60, env=env,
                           stdin=subprocess.DEVNULL)
        self.assertNotEqual(r.returncode, 0)
        err = r.stderr.strip()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("FLEET_QUEUE_URL", err)


class FleetTuiImportErrorTest(unittest.TestCase):
    """``_cmd_tui`` must only blame textual when textual itself is missing."""

    def _tui_args(self):
        return fleet_queue_cli.build_parser().parse_args(["tui"])

    def _run_cmd_tui(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = fleet_queue_cli._cmd_tui(
                self._tui_args(),
                client=mock.MagicMock(),
                projects_file="/tmp/projects.json",
                settings=mock.MagicMock(),
            )
        return rc, err.getvalue()

    def test_fleet_tui_import_error_is_reported_verbatim(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "fleet_tui":
                raise ImportError("boom")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=fake_import):
            rc, err = self._run_cmd_tui()
        self.assertEqual(rc, 1)
        # the real exception type and message survive ...
        self.assertIn("ImportError", err)
        self.assertIn("boom", err)
        self.assertIn("cannot start the tui", err)
        # ... and textual is never mentioned (it imported fine)
        self.assertNotIn("textual", err)

    def test_missing_textual_prints_the_textual_message(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "textual":
                raise ImportError("No module named 'textual'")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=fake_import):
            rc, err = self._run_cmd_tui()
        self.assertEqual(rc, 1)
        self.assertIn("requires textual", err)
        self.assertIn("fleet-tui-venv", err)


class BinFleetLauncherTest(unittest.TestCase):
    """bin/fleet: POSIX sh launcher picking the tui venv interpreter."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # guarantee a python3 on PATH even if the runner only exposes the
        # venv interpreter: shim python3 -> sys.executable
        shim = self.tmp / "bin"
        shim.mkdir()
        python3 = shim / "python3"
        python3.write_text("#!/bin/sh\nexec %s \"$@\"\n" % sys.executable)
        os.chmod(python3, 0o755)
        self.env = clean_env()
        self.env["PATH"] = str(shim) + os.pathsep + self.env.get("PATH", "")

    def _run_fleet(self, *args, home="unset"):
        env = dict(self.env)
        if home == "unset":
            env.pop("HOME", None)
        else:
            env["HOME"] = str(home)
        return subprocess.run(
            ["sh", str(ROOT / "bin" / "fleet"), *args],
            capture_output=True, text=True, timeout=60, env=env,
            stdin=subprocess.DEVNULL,
        )

    def test_tui_uses_venv_python_when_present_and_passes_all_args(self):
        home = self.tmp / "home"
        venv_python = home / ".local" / "share" / "fleet-tui-venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text('#!/bin/sh\necho "VENVPY $*"\n')
        os.chmod(venv_python, 0o755)
        r = self._run_fleet("tui", "--project", "sandbox", "--refresh", "5", home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("VENVPY", r.stdout)
        # every argument is passed through unchanged, after the cli path
        self.assertIn("fleet_queue_cli.py tui --project sandbox --refresh 5", r.stdout)

    def test_without_venv_falls_back_to_python3(self):
        home = self.tmp / "home-no-venv"
        (home / ".local" / "share").mkdir(parents=True)
        r = self._run_fleet("tui", "--help", home=home)
        # python3 ran the real CLI: argparse printed the tui help, exit 0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tui", r.stdout)
        self.assertNotIn("VENVPY", r.stdout)

    def test_unset_home_and_no_args_do_not_trip_set_u(self):
        r = self._run_fleet()  # no args, HOME unset
        self.assertNotEqual(r.returncode, 0)
        combined = (r.stdout + r.stderr).lower()
        self.assertNotIn("unbound", combined)
        self.assertNotIn("parameter not set", combined)
        # and with HOME unset plus the tui arg, it still falls back to python3
        r = self._run_fleet("tui", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tui", r.stdout)


if __name__ == "__main__":
    unittest.main()
