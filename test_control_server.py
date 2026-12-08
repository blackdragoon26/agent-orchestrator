"""Behavioral acceptance test for control_server.py: local-only, token-gated, rebinding-safe, read-only.
Run from the repo root: python3 -m unittest -v test_control_server
"""
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(os.getcwd())
TOKEN = "tok-" + "Q7vX2mL9pR4sK8wZ"


class ControlServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ctl-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = self.home / "fleet.db"
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, task TEXT, created REAL)")
            c.execute("CREATE TABLE attempts (id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT, "
                      "verdict TEXT, digest TEXT, started REAL)")
            c.execute("INSERT INTO tasks VALUES ('t1', 'ready', '<script>alert(1)</script> fix it', 1)")
            c.execute("INSERT INTO attempts VALUES ('w1', 't1', 'worker', 'done', NULL, 'abc', 2)")
            c.commit()
        self.db_bytes = self.db.read_bytes()

    def start(self, token):
        env = {k: v for k, v in os.environ.items() if k not in ("FLEET_TOKEN", "PORT")}
        env.update(FLEET_HOME=str(self.home), PORT="0")
        if token is not None:
            env["FLEET_TOKEN"] = token
        self.err = self.home / "stderr.log"
        p = subprocess.Popen([sys.executable, "-u", str(ROOT / "control_server.py")], env=env,
                             stdout=subprocess.PIPE, stderr=self.err.open("w"), text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
        line = p.stdout.readline()
        m = re.search(r"http://127\.0\.0\.1:(\d+)", line)
        self.assertIsNotNone(m, f"no listening line on 127.0.0.1: {line!r}")
        self.port = int(m.group(1))
        return p

    def get(self, path, host=None, headers=None, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        conn.request(method, path, headers=h)
        r = conn.getresponse()
        body = r.read().decode("utf-8", "replace")
        conn.close()
        return r, body

    def test_token_in_query_or_bearer_header(self):
        self.start(TOKEN)
        self.assertEqual(self.get("/api/tasks")[0].status, 403)
        self.assertEqual(self.get("/api/tasks?token=wrong")[0].status, 403)
        self.assertEqual(self.get("/api/tasks", headers={"Authorization": "Bearer wrong"})[0].status, 403)
        r, body = self.get(f"/api/tasks?token={TOKEN}")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body)[0]["id"], "t1")
        r, _ = self.get("/api/tasks", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status, 200)

    def test_token_never_logged(self):
        p = self.start(TOKEN)
        self.get(f"/?token={TOKEN}")
        self.get("/api/tasks", headers={"Authorization": f"Bearer {TOKEN}"})
        self.get(f"/nope?token={TOKEN}")
        time.sleep(0.3)
        p.kill(); p.wait()
        self.assertNotIn(TOKEN, self.err.read_text())

    def test_foreign_host_header_rejected(self):
        self.start(None)
        for host in ("evil.example", f"evil.example:{self.port}", f"127.0.0.1.evil.example:{self.port}"):
            with self.subTest(host=host):
                r, body = self.get("/api/tasks", host=host)
                self.assertIn(r.status, (400, 403, 421))
                self.assertNotIn("t1", body)
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", "localhost", "127.0.0.1"):
            with self.subTest(host=host):
                self.assertEqual(self.get("/api/tasks", host=host)[0].status, 200)

    def test_warns_when_no_token(self):
        p = self.start(None)
        time.sleep(0.3)
        p.kill(); p.wait()
        self.assertIn("FLEET_TOKEN", self.err.read_text())

    def test_html_escaped_and_hardened_headers(self):
        self.start(TOKEN)
        r, body = self.get(f"/?token={TOKEN}")
        self.assertEqual(r.status, 200)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
        csp = r.getheader("Content-Security-Policy") or ""
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(r.getheader("Cache-Control"), "no-store")
        r, _ = self.get(f"/api/tasks?token={TOKEN}")
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")

    def test_other_paths_and_methods(self):
        self.start(TOKEN)
        self.assertEqual(self.get(f"/etc/passwd?token={TOKEN}")[0].status, 404)
        self.assertNotEqual(self.get(f"/api/tasks?token={TOKEN}", method="POST")[0].status, 200)

    def test_database_untouched(self):
        self.start(None)
        for _ in range(3):
            self.get("/api/tasks")
            self.get("/")
        self.assertEqual(self.db.read_bytes(), self.db_bytes)
        self.assertFalse((self.home / "fleet.db-wal").exists() and (self.home / "fleet.db-wal").stat().st_size)

    def test_missing_database_is_503(self):
        self.db.unlink()
        self.start(None)
        self.assertEqual(self.get("/api/tasks")[0].status, 503)
        self.assertFalse(self.db.exists(), "the server created the database")


if __name__ == "__main__":
    unittest.main()
