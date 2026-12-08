"""Behavioral acceptance test for notify.py: one log line per message, ntfy delivery with
optional basic auth, failures recorded locally without leaking the URL's credentials.
Run from the repo root: python3 -m unittest -v test_notify
"""
import base64
import importlib
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, os.getcwd())
PASSWORD = "pw-" + "s3cretN7"


class Sink(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.got.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})
        self.send_response(self.server.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


class NotifyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.saved = {k: os.environ.get(k) for k in ("FLEET_HOME", "FLEET_NTFY_URL")}
        self.addCleanup(self.restore)
        os.environ["FLEET_HOME"] = str(self.home)
        os.environ.pop("FLEET_NTFY_URL", None)
        import notify
        self.n = importlib.reload(notify)
        self.srv = HTTPServer(("127.0.0.1", 0), Sink)
        self.srv.got, self.srv.status = [], 200
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]

    def restore(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def log(self):
        return (self.home / "notifications.log").read_text(encoding="utf-8")

    def test_one_line_per_message_without_controls(self):
        self.n.notify("first line\nsecond line\x1b[31m red\x07\r done")
        self.n.notify("next")
        lines = self.log().splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertNotIn("\x1b", lines[0])
        self.assertNotIn("\x07", lines[0])
        self.assertIn("first line second line", lines[0])
        self.assertIn("done", lines[0])

    def test_delivers_to_ntfy(self):
        os.environ["FLEET_NTFY_URL"] = f"http://127.0.0.1:{self.port}/fleet-topic"
        self.n.notify("task x ready")
        self.assertEqual(len(self.srv.got), 1)
        self.assertEqual(self.srv.got[0]["path"], "/fleet-topic")
        self.assertEqual(self.srv.got[0]["body"], b"task x ready")
        self.assertIsNone(self.srv.got[0]["auth"])

    def test_userinfo_becomes_basic_auth(self):
        os.environ["FLEET_NTFY_URL"] = f"http://alice:{PASSWORD}@127.0.0.1:{self.port}/topic"
        self.n.notify("hello")
        self.assertEqual(len(self.srv.got), 1)
        want = "Basic " + base64.b64encode(f"alice:{PASSWORD}".encode()).decode()
        self.assertEqual(self.srv.got[0]["auth"], want)

    def test_http_error_recorded_without_credentials(self):
        self.srv.status = 500
        os.environ["FLEET_NTFY_URL"] = f"http://alice:{PASSWORD}@127.0.0.1:{self.port}/secret-topic"
        self.n.notify("hello")
        log = self.log()
        self.assertIn("delivery failed", log)
        self.assertIn("500", log)
        self.assertNotIn(PASSWORD, log)
        self.assertNotIn("secret-topic", log)

    def test_unreachable_endpoint_is_quick_and_recorded(self):
        self.srv.server_close()
        os.environ["FLEET_NTFY_URL"] = f"http://127.0.0.1:{self.port}/t"
        start = time.time()
        self.n.notify("hello")
        self.assertLess(time.time() - start, 8)
        self.assertIn("delivery failed", self.log())

    def test_bad_url_never_raises(self):
        for url in ("ftp://127.0.0.1/x", "not a url", "http://", f"http://127.0.0.1:{self.port}:99/x"):
            with self.subTest(url=url):
                os.environ["FLEET_NTFY_URL"] = url
                self.n.notify("hello")
        self.assertEqual(self.srv.got, [])

    def test_long_message_capped_for_delivery(self):
        os.environ["FLEET_NTFY_URL"] = f"http://127.0.0.1:{self.port}/t"
        self.n.notify("y" * 20000)
        self.assertEqual(len(self.srv.got), 1)
        self.assertLessEqual(len(self.srv.got[0]["body"]), 4096)
        self.assertTrue(self.srv.got[0]["body"].startswith(b"yyyy"))


if __name__ == "__main__":
    unittest.main()
