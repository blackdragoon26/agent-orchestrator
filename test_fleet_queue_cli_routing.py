import hashlib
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

from queue_client import QueueClient
from queue_store import QueueStore

ROOT = Path(__file__).resolve().parent


def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _clean_env():
    return {
        k: v for k, v in os.environ.items()
        if not k.lower().endswith("_proxy")
        and not k.startswith("FLEET_QUEUE_")
        and k != "FLEET_CLIENT_CONFIG"
    }


def _make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, env=env, check=True)
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, env=env, check=True)


class TestFleetQueueCliRouting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "demo"
        _make_repo(self.repo)
        self.projects = self.tmp / "projects.json"
        self.projects.write_text(json.dumps(
            {"projects": [{"name": "demo", "path": str(self.repo)}]}
        ), encoding="utf-8")

        self.sub_tok = "tok-sub-" + secrets.token_hex(8)
        self.run_tok = "tok-run-" + secrets.token_hex(8)
        tokens = self.tmp / "tokens.json"
        tokens.write_text(json.dumps({
            "submit": [_h(self.sub_tok)],
            "actions": [],
            "runners": {"oracle-main": _h(self.run_tok)},
        }), encoding="utf-8")
        os.chmod(tokens, 0o600)
        self.token_file = self.tmp / "submit.token"
        self.token_file.write_text(self.sub_tok + "\n", encoding="utf-8")
        os.chmod(self.token_file, 0o600)

        self.out = self.tmp / "srv.out"
        self.err = self.tmp / "srv.err"
        self.out_f = self.out.open("w")
        self.err_f = self.err.open("w")
        self.addCleanup(self.out_f.close)
        self.addCleanup(self.err_f.close)
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "queue_server.py"),
             "--host", "127.0.0.1", "--port", "0",
             "--home", str(self.tmp / "home"), "--tokens", str(tokens)],
            stdout=self.out_f, stderr=self.err_f, stdin=subprocess.DEVNULL, env=_clean_env(),
        )
        self.addCleanup(self._stop)
        self.url = None
        deadline = time.time() + 15
        while time.time() < deadline:
            m = re.search(r"listening on (http://127\.0\.0\.1:\d+)", self.out.read_text())
            if m:
                self.url = m.group(1)
                break
            time.sleep(0.05)
        self.assertIsNotNone(self.url)

    def _stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)

    def _cli(self, *args):
        env = _clean_env()
        env["HOME"] = str(self.tmp / "empty-home")
        env["FLEET_CLIENT_CONFIG"] = str(self.tmp / "no-config.json")
        env["FLEET_QUEUE_URL"] = self.url
        env["FLEET_QUEUE_TOKEN"] = str(self.token_file)
        env["FLEET_QUEUE_PROJECTS"] = str(self.projects)
        return subprocess.run(
            [sys.executable, str(ROOT / "fleet_queue_cli.py"), *args],
            capture_output=True, text=True, timeout=30, env=env, stdin=subprocess.DEVNULL,
        )

    def test_submit_forwards_writer_require_arch_and_require_tags(self):
        r = self._cli(
            "submit", "--repo", str(self.repo), "--id", "t-route",
            "--task", "Build on arm64", "--writer", "vibe",
            "--require-arch", "arm64", "--require-tag", "on-demand", "--require-tag", "opus-gate",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        task = QueueClient(self.url, str(self.token_file)).status("t-route")
        self.assertEqual(task["writer"], "vibe")
        self.assertEqual(task["require_arch"], "arm64")
        self.assertEqual(task["require_tags"], ["on-demand", "opus-gate"])

        # x86_64 alias normalizes to amd64; invalid arch fails cleanly
        r2 = self._cli("submit", "--repo", str(self.repo), "--id", "t-x86",
                       "--task", "x86 task", "--require-arch", "x86_64",
                       "--require-tag", "", "--require-tag", "a", "--require-tag", "a")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        task2 = QueueClient(self.url, str(self.token_file)).status("t-x86")
        self.assertEqual(task2["require_arch"], "amd64")
        self.assertEqual(task2["require_tags"], ["a"])

        r3 = self._cli("submit", "--repo", str(self.repo), "--id", "t-bad",
                       "--task", "bad arch", "--require-arch", "sparc")
        self.assertNotEqual(r3.returncode, 0)

    def test_runners_subcommand_prints_online_arch_roles_tags_and_health(self):
        store = QueueStore(str(self.tmp / "home" / "queue.db"))
        store.report_health(
            "oracle-main",
            {"ok": True, "mem_mb": 18000, "disk_mb": 120000},
            arch="arm64",
            tags=["always-on"],
            opt_in_tags=[],
            providers=["vibe", "antigravity"],
            roles=["work", "review"],
        )
        r = self._cli("runners")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("oracle-main", out)
        self.assertIn("online", out)
        self.assertIn("arch=arm64", out)
        self.assertIn("health=ok", out)
        self.assertIn("roles=work,review", out)


if __name__ == "__main__":
    unittest.main()
