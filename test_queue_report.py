"""Behavioral tests for queue_report.py: it pushes the shared queue's read-only
snapshot to a stub fleet collector on 127.0.0.1 (no network outside the loopback).
Every CLI run is a fresh subprocess with cwd at the repo root, so nothing here
depends on what other test modules imported into this process; the one check
that touches sys.modules ('fleet' must not be imported) also runs in a fresh
subprocess. No global state (os.environ, cwd, sys.modules, signal handlers) is
modified: the child environment is a copy, and temp dirs and stub servers are
cleaned up with addCleanup.
Run from the repo root: python3 -m unittest -q test_queue_report
"""
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import queue_snapshot
from queue_store import QueueStore

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "queue_report.py"
SHA = "a" * 40
RUN_TIMEOUT = 60
FLEET_CHECK = "import sys; import queue_report; sys.exit(1 if 'fleet' in sys.modules else 0)"


def child_env():
    """A copy of the environment for the CLI subprocesses: no bytecode in the
    repo, and a dead proxy so a passing run proves proxy variables are ignored."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env[name] = "http://127.0.0.1:1"
    return env


class Collector:
    """Stub fleet collector on 127.0.0.1 in a thread, recording method, path,
    headers and body of every request."""

    def __init__(self, status=200, location=None):
        self.requests = []
        self.status = status
        self.location = location
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _record_and_answer(self):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                body = self.rfile.read(length) if length > 0 else b""
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                if outer.status in (301, 302, 303, 307, 308) and outer.location:
                    self.send_response(outer.status)
                    self.send_header("Location", outer.location)
                else:
                    self.send_response(outer.status)
                payload = b'{"ok": true}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_POST = _record_and_answer
            do_GET = _record_and_answer
            do_PUT = _record_and_answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class QueueReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cockpit_home = self.tmp / "cockpit"
        self.cockpit_home.mkdir()
        self.token = "tok-" + secrets.token_hex(16)
        self.token_file = self.tmp / "report.token"
        self.token_file.write_text(self.token + "\n")
        os.chmod(self.token_file, 0o600)
        # unique marker strings in the seeded task's text, acceptance and paths
        self.markers = tuple("MARKER-%s-" % tag + secrets.token_hex(10)
                             for tag in ("TEXT", "ACC", "PATHS"))

    def seed(self):
        store = QueueStore(str(self.home / "queue.db"))
        store.submit(project="sandbox", base_sha=SHA, task=self.markers[0],
                     paths=self.markers[2], acceptance=self.markers[1], task_id="t1",
                     short_name="sandbox: seeded check")

    def db_bytes(self):
        return (self.home / "queue.db").read_bytes()

    def run_report(self, *extra):
        env = child_env()
        env["FLEET_COCKPIT_HOME"] = str(self.cockpit_home)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--home", str(self.home), *extra],
            cwd=str(ROOT), capture_output=True, text=True, timeout=RUN_TIMEOUT,
            stdin=subprocess.DEVNULL, env=env)

    def start_collector(self, status=200, location=None):
        collector = Collector(status=status, location=location)
        self.addCleanup(collector.stop)
        return collector

    # -- --print ------------------------------------------------------------

    def test_print_writes_the_snapshot_document_with_the_hostname(self):
        self.seed()
        before = self.db_bytes()
        r = self.run_report("--print", "--hostname", "report-host-1",
                            "--name", "fleet-x", "--max-tasks", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 1, "exactly one JSON document on stdout")
        doc = json.loads(lines[0])
        self.assertEqual(set(doc), {"kind", "hostname", "generated_at", "fleets", "ai"})
        self.assertEqual((doc["kind"], doc["hostname"]), ("agent-fleets", "report-host-1"))
        self.assertIsInstance(doc["generated_at"], float)
        self.assertEqual(set(doc["ai"]), {"catalog", "defaults", "projects", "chat"})
        self.assertEqual(doc["ai"]["chat"]["role"], "boss")
        self.assertEqual(doc["ai"]["chat"]["runner"], "report-host-1")
        [fleet] = doc["fleets"]
        self.assertEqual((fleet["name"], fleet["available"], fleet["total_tasks"]),
                         ("fleet-x", True, 1))
        self.assertEqual([t["id"] for t in fleet["tasks"]], ["t1"])
        self.assertEqual(fleet["tasks"][0]["short_name"], "sandbox: seeded check")
        # the document is exactly the snapshot, nothing else added
        expected = queue_snapshot.snapshot(
            str(self.home), name="fleet-x", max_tasks=3,
            cockpit_home=str(self.cockpit_home), chat_runner="report-host-1",
        )
        expected["hostname"] = "report-host-1"
        self.assertEqual({k: v for k, v in doc.items() if k != "generated_at"},
                         {k: v for k, v in expected.items() if k != "generated_at"})
        for marker in self.markers:
            self.assertNotIn(marker, r.stdout)
        self.assertNotIn(self.token, r.stdout + r.stderr)
        self.assertEqual(self.db_bytes(), before)  # --home untouched
        # default hostname is socket.gethostname()
        r2 = self.run_report("--print")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["hostname"], socket.gethostname())

    # -- --once against the stub collector -----------------------------------

    def test_once_posts_to_the_path_with_bearer_and_a_clean_body(self):
        self.seed()
        collector = self.start_collector(status=200)
        before = self.db_bytes()
        # the collector URL's own path and query (even one carrying the token)
        # must be replaced by --path with no query string
        r = self.run_report("--once", "--hostname", "once-host",
                            "--collector-url", collector.url + "/base?auth=" + self.token,
                            "--token-file", str(self.token_file))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(collector.requests), 1)
        request = collector.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/report-agents")  # exactly, no query string
        self.assertNotIn("?", request["path"])
        headers = request["headers"]
        self.assertEqual(headers.get("authorization"), "Bearer " + self.token)
        self.assertEqual(headers.get("content-type"), "application/json")
        for name, value in headers.items():
            if name != "authorization":
                self.assertNotIn(self.token, str(value))
        doc = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(doc["kind"], "agent-fleets")
        self.assertEqual(doc["hostname"], "once-host")
        [fleet] = doc["fleets"]
        self.assertEqual((fleet["name"], fleet["available"], fleet["total_tasks"]),
                         ("shared", True, 1))
        everything = (request["body"].decode("utf-8", "replace") + request["path"]
                      + r.stdout + r.stderr)
        for marker in self.markers:
            self.assertNotIn(marker, everything)
        self.assertNotIn(self.token, everything)
        self.assertEqual(self.db_bytes(), before)  # queue.db bytes unchanged

    def test_redirect_is_a_failure_and_the_location_target_is_never_contacted(self):
        self.seed()
        thief = self.start_collector(status=200)
        redirector = self.start_collector(status=302, location=thief.url + "/steal")
        r = self.run_report("--once", "--collector-url", redirector.url + "/report-agents",
                            "--token-file", str(self.token_file))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(redirector.requests), 1)  # the POST reached the redirector
        self.assertEqual(thief.requests, [])           # and nothing else was contacted
        self.assertNotIn(thief.url, r.stderr)
        self.assertNotIn("/steal", r.stderr)
        self.assertNotIn(self.token, r.stdout + r.stderr)

    def test_http_500_is_exit_1(self):
        self.seed()
        collector = self.start_collector(status=500)
        r = self.run_report("--once", "--collector-url", collector.url,
                            "--token-file", str(self.token_file))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(collector.requests), 1)
        self.assertIn("post failed:", r.stderr)
        self.assertNotIn(self.token, r.stdout + r.stderr)

    # -- refusals: exit 2, no request ----------------------------------------

    def test_token_file_with_mode_0644_is_refused_without_any_request(self):
        self.seed()
        collector = self.start_collector(status=200)
        os.chmod(self.token_file, 0o644)
        r = self.run_report("--once", "--collector-url", collector.url,
                            "--token-file", str(self.token_file))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(collector.requests, [])
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, "one stderr line")
        self.assertIn(str(self.token_file), r.stderr)  # names the file
        self.assertNotIn(self.token, r.stderr)         # never its content

    def test_missing_token_file_is_exit_2_without_any_request(self):
        collector = self.start_collector(status=200)
        missing = self.tmp / "no-such-token-file"
        r = self.run_report("--once", "--collector-url", collector.url,
                            "--token-file", str(missing))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(collector.requests, [])
        self.assertIn(str(missing), r.stderr)
        self.assertNotIn(self.token, r.stderr)

    def test_non_http_scheme_is_exit_2_without_any_request(self):
        self.seed()
        collector = self.start_collector(status=200)
        r = self.run_report("--once", "--collector-url",
                            "ftp://127.0.0.1:%d/report-agents" % collector.server.server_port,
                            "--token-file", str(self.token_file))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(collector.requests, [])
        self.assertNotIn(self.token, r.stdout + r.stderr)

    # -- read-only home -------------------------------------------------------

    def test_queue_db_bytes_unchanged_by_print_and_once(self):
        self.seed()
        before = self.db_bytes()
        collector = self.start_collector(status=200)
        r_print = self.run_report("--print")
        self.assertEqual(r_print.returncode, 0, r_print.stderr)
        r_once = self.run_report("--once", "--collector-url", collector.url,
                                 "--token-file", str(self.token_file))
        self.assertEqual(r_once.returncode, 0, r_once.stderr)
        self.assertEqual(self.db_bytes(), before)

    def test_missing_queue_db_still_posts_an_unavailable_fleet(self):
        collector = self.start_collector(status=200)
        r = self.run_report("--once", "--collector-url", collector.url,
                            "--token-file", str(self.token_file), "--hostname", "empty-host")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(collector.requests), 1)
        doc = json.loads(collector.requests[0]["body"].decode("utf-8"))
        [fleet] = doc["fleets"]
        self.assertEqual((doc["kind"], fleet["name"], fleet["available"],
                          fleet["total_tasks"], fleet["tasks"]), ("agent-fleets", "shared", False, 0, []))
        self.assertEqual(list(self.home.iterdir()), [])  # nothing written into --home
        r_print = self.run_report("--print")
        self.assertEqual(r_print.returncode, 0, r_print.stderr)
        self.assertFalse(json.loads(r_print.stdout)["fleets"][0]["available"])
        self.assertEqual(list(self.home.iterdir()), [])

    # -- module hygiene, checked in a fresh process ---------------------------

    def test_queue_report_does_not_import_fleet(self):
        r = subprocess.run([sys.executable, "-c", FLEET_CHECK], cwd=str(ROOT),
                           capture_output=True, text=True, timeout=RUN_TIMEOUT,
                           stdin=subprocess.DEVNULL, env=child_env())
        self.assertEqual(r.returncode, 0,
                         "queue_report must not import fleet: " + r.stdout + r.stderr)

    def test_once_reports_fresh_ai_block_and_never_leaks_chat_or_tokens(self):
        self.seed()
        (self.cockpit_home / "ai_settings.json").write_text(json.dumps({
            "defaults": {
                "boss": {"provider": "antigravity", "model": "Gemini Neon (High)", "effort": "high"},
                "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
                "critic": {"provider": "claude", "model": "opus", "effort": "high"},
            },
            "projects": {
                "sandbox": {
                    "critic": {"provider": "claude", "model": "sonnet", "effort": "high"},
                },
            },
        }))
        chat_secret = "PRIVATE-CHAT-CONTENT-DO-NOT-SEND"
        (self.cockpit_home / "active_turns.json").write_text(json.dumps({
            "turns": {
                "conv1": {
                    "thinking": True, "finished_at": None, "pid": os.getpid(),
                    "started_at": 100.0, "updated": 9999999999.0,
                    "provider": "antigravity", "model": "Gemini Neon (High)",
                    "short_name": chat_secret, "activity": chat_secret,
                },
            }
        }))
        collector = self.start_collector(status=200)
        r = self.run_report("--once", "--hostname", "oracle-worker-1",
                            "--cockpit-home", str(self.cockpit_home),
                            "--collector-url", collector.url,
                            "--token-file", str(self.token_file))
        self.assertEqual(r.returncode, 0, r.stderr)
        body = collector.requests[0]["body"].decode("utf-8")
        self.assertNotIn(chat_secret, body)
        self.assertNotIn(self.token, body)
        doc = json.loads(body)
        self.assertEqual(doc["ai"]["chat"]["role"], "boss")
        self.assertEqual(doc["ai"]["chat"]["runner"], "worker1")
        self.assertEqual(doc["ai"]["chat"]["active"], [
            {"provider": "antigravity", "model": "Gemini Neon (High)"},
        ])
        self.assertEqual(doc["ai"]["projects"]["sandbox"]["critic"]["model"], "sonnet")
        # Updating ai_settings.json is picked up fresh on the next call.
        (self.cockpit_home / "ai_settings.json").write_text(json.dumps({
            "defaults": {
                "boss": {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"},
                "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
                "critic": {"provider": "claude", "model": "opus", "effort": "high"},
            },
            "projects": {},
        }))
        r2 = self.run_report("--once", "--hostname", "oracle-worker-1",
                             "--cockpit-home", str(self.cockpit_home),
                             "--collector-url", collector.url,
                             "--token-file", str(self.token_file))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        doc2 = json.loads(collector.requests[1]["body"].decode("utf-8"))
        self.assertEqual(doc2["ai"]["defaults"]["boss"]["provider"], "vibe")
        self.assertEqual(doc2["ai"]["projects"], {})


if __name__ == "__main__":
    unittest.main()
