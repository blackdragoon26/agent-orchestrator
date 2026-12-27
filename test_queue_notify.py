"""Tests for queue_notify.py covering all numbered behaviors."""

import base64
import hashlib
import http.client
import http.server
import io
import json
import os
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import queue_notify
from queue_store import QueueStore

ROOT = Path(os.getcwd())
SHA = "a" * 40


class _CaptureServer:
    """Local 127.0.0.1:0 HTTP server capturing POST requests and returning scripted responses."""

    def __init__(self, handler_fn=None):
        self.requests = []
        self.lock = threading.Lock()
        self._handler_fn = handler_fn or (lambda req: (200, {}, b"ok"))
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                record = {
                    "method": "POST",
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body.decode("utf-8", "replace"),
                }
                with outer.lock:
                    outer.requests.append(record)
                status, extra_headers, resp_body = outer._handler_fn(record)
                self.send_response(status)
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if resp_body:
                    self.wfile.write(resp_body)

            def do_GET(self):
                with outer.lock:
                    outer.requests.append({"method": "GET", "path": self.path})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, fmt, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/fleet-test-topic-secret"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)


class QueueNotifyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="qnotify-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_path = self.tmp / "state.json"

    def _start_server(self, handler_fn=None):
        srv = _CaptureServer(handler_fn)
        self.addCleanup(srv.close)
        return srv

    def _write_url_file(self, content, mode=0o600, name="ntfy.url"):
        p = self.tmp / name
        p.write_text(content, encoding="utf-8")
        os.chmod(p, mode)
        return p

    def _make_store(self):
        return QueueStore(str(self.home / "queue.db"))

    def _set_task_status(self, task_id, status, project=None):
        db_path = self.home / "queue.db"
        conn = sqlite3.connect(str(db_path))
        try:
            if project is not None:
                conn.execute(
                    "UPDATE tasks SET status = ?, project = ? WHERE id = ?",
                    (status, project, task_id),
                )
            else:
                conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
            conn.commit()
        finally:
            conn.close()

    def _insert_raw_task(self, task_id, project, status, task_text="SECRET-TASK-TEXT", paths="/secret/path"):
        db_path = self.home / "queue.db"
        if not db_path.exists():
            self._make_store()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT INTO tasks (id, project, base_sha, task, paths, acceptance, work_limit, "
                "status, revisions, priority, created, last_feedback, cancel_requested, "
                "interruptions, cancel_confirmed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, X'00', ?, '', 0, 0, 0)",
                (task_id, project, SHA, task_text, paths, "true", 60, status, time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    def test_1_new_url_file(self):
        target = self.tmp / "new.url"
        out, err = io.StringIO(), io.StringIO()
        rc = queue_notify.main(["--new-url-file", str(target)], out=out, err=err)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(out.getvalue(), f"wrote {target}\n")
        self.assertEqual(err.getvalue(), "")

        mode = stat.S_IMODE(target.stat().st_mode)
        self.assertEqual(mode, 0o600)
        content = target.read_text(encoding="utf-8")
        self.assertRegex(content, r"^https://ntfy\.sh/fleet-[0-9a-f]{48}\n$")
        self.assertNotIn(content.strip(), out.getvalue())
        self.assertNotIn(content.strip(), err.getvalue())

        # Second invocation refuses (exit 2) and preserves existing file without leaking URL.
        out2, err2 = io.StringIO(), io.StringIO()
        rc2 = queue_notify.main(["--new-url-file", str(target)], out=out2, err=err2)
        self.assertEqual(rc2, 2)
        self.assertEqual(out2.getvalue(), "")
        self.assertEqual(len(err2.getvalue().splitlines()), 1)
        self.assertIn(str(target), err2.getvalue())
        self.assertNotIn(content.strip(), err2.getvalue())
        self.assertEqual(target.read_text(encoding="utf-8"), content)

    def test_2_url_file_validation(self):
        secret_tok = "fleet-supersecret9988776655"
        bad_cases = [
            ("missing", self.tmp / "does-not-exist.url"),
            ("empty", self._write_url_file("\n  \n", 0o600, "empty.url")),
            ("mode_group", self._write_url_file(f"https://ntfy.sh/{secret_tok}\n", 0o640, "mode_g.url")),
            ("mode_other", self._write_url_file(f"https://ntfy.sh/{secret_tok}\n", 0o604, "mode_o.url")),
            ("mode_0644", self._write_url_file(f"https://ntfy.sh/{secret_tok}\n", 0o644, "mode_644.url")),
            (
                "two_lines",
                self._write_url_file(
                    f"https://ntfy.sh/{secret_tok}\nhttps://ntfy.sh/second\n", 0o600, "two.url"
                ),
            ),
            ("http_remote", self._write_url_file(f"http://ntfy.sh/{secret_tok}\n", 0o600, "http.url")),
            ("http_evil_sub", self._write_url_file(f"http://localhost.evil/{secret_tok}\n", 0o600, "evil.url")),
            ("http_127_0_0_2", self._write_url_file(f"http://127.0.0.2/{secret_tok}\n", 0o600, "ip2.url")),
            # Just outside 100.64.0.0/10: a public http URL is still refused.
            ("http_public_ip", self._write_url_file(f"http://100.128.0.1/{secret_tok}\n", 0o600, "pubip.url")),
            ("http_lookalike", self._write_url_file(f"http://100.64.0.1.evil/{secret_tok}\n", 0o600, "tail_look.url")),
            ("ftp_scheme", self._write_url_file(f"ftp://example.com/{secret_tok}\n", 0o600, "ftp.url")),
            ("bad_port", self._write_url_file(f"http://127.0.0.1:99999/{secret_tok}\n", 0o600, "port.url")),
            ("no_host", self._write_url_file(f"https:///{secret_tok}\n", 0o600, "nohost.url")),
        ]
        for label, url_path in bad_cases:
            with self.subTest(case=label):
                out, err = io.StringIO(), io.StringIO()
                rc = queue_notify.main(
                    ["--home", str(self.home), "--url-file", str(url_path), "--state", str(self.state_path), "--once"],
                    out=out,
                    err=err,
                )
                self.assertEqual(rc, 2)
                self.assertEqual(out.getvalue(), "")
                lines = err.getvalue().splitlines()
                self.assertEqual(len(lines), 1, err.getvalue())
                self.assertIn(str(url_path), lines[0])
                self.assertNotIn(secret_tok, err.getvalue())

        # Valid URLs: https, http://127.0.0.1, http://localhost, and plain http
        # on a Tailscale address (the transport is a WireGuard tunnel there).
        for name, url in (
            ("ok_https.url", f"https://ntfy.sh/{secret_tok}\n"),
            ("ok_127.url", f"http://127.0.0.1:8123/{secret_tok}\n"),
            ("ok_local.url", f"http://localhost:8123/{secret_tok}\n"),
            ("ok_tailnet.url", f"http://100.64.0.1:2586/{secret_tok}\n"),
            ("ok_tailnet_edge.url", f"http://100.127.255.254/{secret_tok}\n"),
        ):
            p = self._write_url_file(url, 0o600, name)
            self.assertEqual(queue_notify.load_url_file(str(p)), url.strip())

    def test_3_read_only_db_and_missing_or_locked(self):
        srv = self._start_server()
        url_file = self._write_url_file(srv.url + "\n")

        # Missing queue.db -> one stderr line, no crash, DB not created, --once exits 1.
        out, err = io.StringIO(), io.StringIO()
        rc = queue_notify.main(
            ["--home", str(self.home), "--url-file", str(url_file), "--state", str(self.state_path), "--once"],
            out=out,
            err=err,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(err.getvalue().splitlines()), 1, err.getvalue())
        self.assertNotIn(srv.url, err.getvalue())
        self.assertFalse((self.home / "queue.db").exists())
        self.assertFalse(self.state_path.exists())

        # Populate DB and verify read-only open leaves queue.db byte-identical.
        store = self._make_store()
        store.submit(project="demo", base_sha=SHA, task="secret", task_id="t1")
        db_bytes_before = hashlib.sha256((self.home / "queue.db").read_bytes()).hexdigest()

        err2 = io.StringIO()
        ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, err=err2, db_timeout=0.05)
        self.assertTrue(ok, err2.getvalue())
        db_bytes_after = hashlib.sha256((self.home / "queue.db").read_bytes()).hexdigest()
        self.assertEqual(db_bytes_before, db_bytes_after)

        # Locked DB (exclusive lock held, including on WAL DB) -> one stderr line, no crash, returns False.
        lock_conn = sqlite3.connect(str(self.home / "queue.db"), isolation_level=None)
        try:
            lock_conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            lock_conn.execute("BEGIN EXCLUSIVE")
            lock_conn.execute("UPDATE tasks SET status = status")
            err3 = io.StringIO()
            ok_locked = queue_notify.run_cycle(self.home, srv.url, self.state_path, err=err3, db_timeout=0.05)
            self.assertFalse(ok_locked)
            self.assertEqual(len(err3.getvalue().splitlines()), 1, err3.getvalue())
            self.assertNotIn(srv.url, err3.getvalue())
        finally:
            try:
                lock_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            lock_conn.close()

        # After lock released, next cycle succeeds cleanly.
        err4 = io.StringIO()
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=err4, db_timeout=0.05))

    def test_4_state_file_atomic_and_mode(self):
        srv = self._start_server()
        store = self._make_store()
        store.submit(project="demo", base_sha=SHA, task="work", task_id="t1")
        self._set_task_status("t1", "ready")

        replace_calls = []
        real_replace = os.replace

        def spy_replace(src, dst):
            replace_calls.append((src, dst))
            self.assertEqual(os.path.dirname(os.path.abspath(src)), os.path.dirname(os.path.abspath(dst)))
            self.assertEqual(stat.S_IMODE(os.stat(src).st_mode), 0o600)
            return real_replace(src, dst)

        with mock.patch("queue_notify.os.replace", side_effect=spy_replace):
            ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO())
        self.assertTrue(ok)
        self.assertTrue(replace_calls)
        self.assertEqual(stat.S_IMODE(self.state_path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")), {"sent": {"t1": "ready"}})
        # No leftover temp files in state directory.
        leftover = [p.name for p in self.state_path.parent.iterdir() if p.name.startswith(".queue_notify.")]
        self.assertEqual(leftover, [])

    def test_5_first_start_no_flood_and_notify_existing(self):
        srv = self._start_server()
        store = self._make_store()
        for tid, st in (("t_ready", "ready"), ("t_esc", "escalated"), ("t_rej", "rejected"), ("t_q", "queued")):
            store.submit(project="demo", base_sha=SHA, task="work", task_id=tid)
            self._set_task_status(tid, st)

        # First start without --notify-existing: records all without sending.
        state_no_flood = self.tmp / "state_no_flood.json"
        err = io.StringIO()
        ok = queue_notify.run_cycle(self.home, srv.url, state_no_flood, notify_existing=False, err=err)
        self.assertTrue(ok, err.getvalue())
        self.assertEqual(len(srv.requests), 0)
        self.assertEqual(
            json.loads(state_no_flood.read_text(encoding="utf-8")),
            {"sent": {"t_ready": "ready", "t_esc": "escalated", "t_rej": "rejected", "t_q": "queued"}},
        )

        # First start WITH --notify-existing: notifies ready/escalated/rejected, records queued silently.
        state_existing = self.tmp / "state_existing.json"
        err2 = io.StringIO()
        ok2 = queue_notify.run_cycle(self.home, srv.url, state_existing, notify_existing=True, err=err2)
        self.assertTrue(ok2, err2.getvalue())
        self.assertEqual(len(srv.requests), 3)
        self.assertEqual(
            json.loads(state_existing.read_text(encoding="utf-8")),
            {"sent": {"t_ready": "ready", "t_esc": "escalated", "t_rej": "rejected", "t_q": "queued"}},
        )

    def test_6_transitions_requeue_and_silent_statuses(self):
        srv = self._start_server()
        store = self._make_store()
        store.submit(project="proj", base_sha=SHA, task="work", task_id="t1")
        tries = {}

        # Cycle 1: first start with queued -> recorded silently.
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 0)

        # Cycle 2: running -> recorded silently.
        self._set_task_status("t1", "running")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 0)
        self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "running")

        # Cycle 3: ready -> sends 1 notification using the human short name.
        self._set_task_status("t1", "ready")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 1)
        self.assertIn("proj: work", srv.requests[-1]["body"])
        self.assertIn("ready", srv.requests[-1]["body"])

        # Cycle 4: still ready -> no duplicate.
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 1)

        # Cycle 5: requeued to queued -> recorded silently.
        self._set_task_status("t1", "queued")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 1)
        self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "queued")

        # Cycle 6: ready again -> sends again!
        self._set_task_status("t1", "ready")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 2)

        # Cycle 7: escalated -> sends.
        self._set_task_status("t1", "escalated")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 3)

        # Cycle 8: rejected -> sends.
        self._set_task_status("t1", "rejected")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 4)

    def test_7_notification_format_headers_and_sanitization(self):
        srv = self._start_server()
        secret_text = "TOP-SECRET-PROMPT-TEXT-42"
        secret_path = "/private/secret/file.py"
        long_id = "id!@# " + ("a" * 70)
        long_proj = "proj/sub\nline " + ("p" * 70)
        expected_id = re.sub(r"[^A-Za-z0-9._-]", "_", long_id)[:64]
        expected_proj = re.sub(r"[^A-Za-z0-9._-]", "_", long_proj)[:64]

        self._insert_raw_task(long_id, long_proj, "ready", task_text=secret_text, paths=secret_path)
        self._insert_raw_task("t_esc", "my_proj", "escalated", task_text=secret_text, paths=secret_path)
        self._insert_raw_task("t_rej", "my_proj", "rejected", task_text=secret_text, paths=secret_path)

        err = io.StringIO()
        ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, notify_existing=True, err=err)
        self.assertTrue(ok, err.getvalue())
        self.assertEqual(len(srv.requests), 3)

        by_title = {r["headers"]["title"]: r for r in srv.requests}

        ready_req = by_title["fleet ready"]
        self.assertEqual(ready_req["method"], "POST")
        self.assertEqual(ready_req["body"], f"{expected_id} ready ({expected_proj}) - fleet apply {expected_id}")
        self.assertEqual(ready_req["headers"]["tags"], "white_check_mark")
        self.assertNotIn("priority", ready_req["headers"])

        esc_req = by_title["fleet escalated"]
        self.assertEqual(esc_req["body"], "t_esc escalated (my_proj)")
        self.assertEqual(esc_req["headers"]["tags"], "warning")
        self.assertEqual(esc_req["headers"]["priority"], "high")

        rej_req = by_title["fleet rejected"]
        self.assertEqual(rej_req["body"], "t_rej rejected (my_proj)")
        self.assertEqual(rej_req["headers"]["tags"], "warning")
        self.assertEqual(rej_req["headers"]["priority"], "high")

        for req in srv.requests:
            self.assertNotIn(secret_text, req["body"])
            self.assertNotIn(secret_path, req["body"])
            for v in req["headers"].values():
                self.assertNotIn(secret_text, v)
                self.assertNotIn(secret_path, v)
        self.assertNotIn(secret_text, err.getvalue())
        self.assertNotIn(secret_path, err.getvalue())

    def test_8_http_timeout_no_proxy_no_redirect(self):
        self.assertEqual(queue_notify.HTTP_TIMEOUT, 10)

        # 1. Proxies ignored even when HTTP_PROXY / http_proxy point to a spy server.
        proxy_srv = self._start_server()
        target_srv = self._start_server(lambda _r: (204, {}, b""))
        saved_env = {k: os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}

        def restore_env():
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.addCleanup(restore_env)
        for k in saved_env:
            os.environ[k] = f"http://127.0.0.1:{proxy_srv.port}"

        ok, detail = queue_notify.send_notification(target_srv.url, "t1", "proj", "ready")
        self.assertTrue(ok)
        self.assertEqual(detail, "204")
        self.assertEqual(len(target_srv.requests), 1)
        self.assertEqual(len(proxy_srv.requests), 0)

        # 2. Redirects (3xx) are NEVER followed and target is NEVER contacted.
        redirect_target = self._start_server()
        redir_srv = self._start_server(
            lambda _r: (302, {"Location": redirect_target.url}, b"moved")
        )
        ok_redir, detail_redir = queue_notify.send_notification(redir_srv.url, "t1", "proj", "ready")
        self.assertFalse(ok_redir)
        self.assertEqual(detail_redir, "302")
        self.assertEqual(len(redirect_target.requests), 0)

        # Explicitly verify HTTPError.close() is called by send_notification and closes its stream.
        fake_fp = io.BytesIO(b"err")
        http_err = urllib.error.HTTPError(
            target_srv.url, 503, "Unavailable", http.client.HTTPMessage(), fake_fp
        )
        with mock.patch.object(http_err, "close", wraps=http_err.close) as close_spy:
            with mock.patch("urllib.request.OpenerDirector.open", side_effect=http_err):
                ok_503, detail_503 = queue_notify.send_notification(target_srv.url, "t1", "proj", "ready")
        self.assertFalse(ok_503)
        self.assertEqual(detail_503, "503")
        self.assertEqual(close_spy.call_count, 1)
        self.assertTrue(fake_fp.closed)

        # 3. URLError with string reason logs 'URLError', NOT 'str'; BaseException reason logs exception class.
        with mock.patch(
            "urllib.request.OpenerDirector.open",
            side_effect=urllib.error.URLError("some string reason containing " + target_srv.url),
        ):
            ok_str, detail_str = queue_notify.send_notification(target_srv.url, "t1", "proj", "ready")
        self.assertFalse(ok_str)
        self.assertEqual(detail_str, "URLError")

        with mock.patch(
            "urllib.request.OpenerDirector.open",
            side_effect=urllib.error.URLError(ConnectionRefusedError("refused")),
        ):
            ok_conn, detail_conn = queue_notify.send_notification(target_srv.url, "t1", "proj", "ready")
        self.assertFalse(ok_conn)
        self.assertEqual(detail_conn, "ConnectionRefusedError")

        # 4. Timeout honored and returns error class without leaking URL.
        silent_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        silent_sock.bind(("127.0.0.1", 0))
        silent_sock.listen(1)
        self.addCleanup(silent_sock.close)
        silent_port = silent_sock.getsockname()[1]
        ok_to, detail_to = queue_notify.send_notification(
            f"http://127.0.0.1:{silent_port}/secret-timeout",
            "t1",
            "proj",
            "ready",
            timeout=0.05,
        )
        self.assertFalse(ok_to)
        self.assertIn(detail_to, ("TimeoutError", "timeout"))

    def test_8b_login_in_the_url_goes_into_a_header(self):
        """A url with user:password@ reaches the server: the login is sent as
        Basic auth and never as part of the host name or the request line."""
        srv = self._start_server(
            lambda r: (200, {}, b"ok") if r["headers"].get("authorization") else (401, {}, b""))
        url = srv.url.replace("http://", "http://phone:p%40ss%3Aword@")
        self.assertEqual(
            queue_notify.send_notification(url, "t1", "proj", "escalated"), (True, "200"))
        (request,) = srv.requests
        kind, _, value = request["headers"]["authorization"].partition(" ")
        self.assertEqual(kind, "Basic")
        self.assertEqual(base64.b64decode(value).decode("utf-8"), "phone:p@ss:word")
        self.assertEqual(request["path"], "/fleet-test-topic-secret")
        self.assertEqual(request["headers"]["host"], "127.0.0.1:%d" % srv.port)

        # Without a login nothing is added.
        self.assertEqual(
            queue_notify.send_notification(srv.url, "t1", "proj", "escalated"), (False, "401"))
        self.assertNotIn("authorization", srv.requests[-1]["headers"])

    def test_9_send_failure_retry_give_up_and_tries_reset(self):
        status_box = {"code": 500}
        srv = self._start_server(lambda _r: (status_box["code"], {}, b"err"))
        store = self._make_store()
        store.submit(project="proj", base_sha=SHA, task="work", task_id="t1")
        self._set_task_status("t1", "queued")

        tries = {}
        # Seed initial state with queued.
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))

        # Transition to ready -> 3 consecutive failures -> give up on 3rd, record, clear tries.
        self._set_task_status("t1", "ready")
        for attempt in (1, 2):
            err = io.StringIO()
            ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=err)
            self.assertFalse(ok)
            self.assertEqual(err.getvalue(), "send failed: t1 ready 500\n")
            self.assertNotIn(srv.url, err.getvalue())
            self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "queued")

        err3 = io.StringIO()
        ok3 = queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=err3)
        self.assertFalse(ok3)
        self.assertEqual(err3.getvalue(), "send failed: t1 ready 500\ngave up: t1 ready\n")
        self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "ready")
        self.assertEqual(tries, {})  # Cleared on give-up!

        # 4th cycle: already recorded, no further send attempted.
        calls_before = len(srv.requests)
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(len(srv.requests), calls_before)

        # Requeue after give-up -> ready again -> must get a fresh 3 tries (NOT give up on try 1!).
        self._set_task_status("t1", "queued")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self._set_task_status("t1", "ready")
        err_r1 = io.StringIO()
        self.assertFalse(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=err_r1))
        self.assertEqual(err_r1.getvalue(), "send failed: t1 ready 500\n")
        self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "queued")

        # Succeed on try 2 -> tries cleared!
        status_box["code"] = 200
        err_r2 = io.StringIO()
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=err_r2))
        self.assertEqual(err_r2.getvalue(), "sent t1 ready\n")
        self.assertEqual(tries, {})

        # Requeue, fail twice on ready, then requeue BEFORE 3rd failure -> tries cleared on status change!
        status_box["code"] = 500
        self._set_task_status("t1", "queued")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self._set_task_status("t1", "ready")
        for _ in range(2):
            self.assertFalse(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(tries.get(("t1", "ready")), 2)

        # Status changes to queued -> tries for t1 must be cleared.
        self._set_task_status("t1", "queued")
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=io.StringIO()))
        self.assertEqual(tries, {})

        # Becomes ready again -> gets full 3 tries (1st failure does not give up).
        self._set_task_status("t1", "ready")
        err_after_requeue = io.StringIO()
        self.assertFalse(
            queue_notify.run_cycle(self.home, srv.url, self.state_path, tries=tries, err=err_after_requeue)
        )
        self.assertEqual(err_after_requeue.getvalue(), "send failed: t1 ready 500\n")
        self.assertEqual(tries.get(("t1", "ready")), 1)
        self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "queued")

    def test_10_logs_once_loop_and_sigterm(self):
        status_box = {"code": 200}
        srv = self._start_server(lambda _r: (status_box["code"], {}, b"ok"))
        url_file = self._write_url_file(srv.url + "\n")
        store = self._make_store()
        store.submit(project="proj", base_sha=SHA, task="work", task_id="t1")
        self._set_task_status("t1", "ready")

        # --once with --notify-existing: logs "sent t1 ready" to stderr and exits 0.
        out, err = io.StringIO(), io.StringIO()
        rc = queue_notify.main(
            [
                "--home", str(self.home),
                "--url-file", str(url_file),
                "--state", str(self.state_path),
                "--once",
                "--notify-existing",
            ],
            out=out,
            err=err,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "sent t1 ready\n")

        # --once when a send fails: exits 1.
        status_box["code"] = 500
        self._set_task_status("t1", "escalated")
        err_fail = io.StringIO()
        rc_fail = queue_notify.main(
            ["--home", str(self.home), "--url-file", str(url_file), "--state", str(self.state_path), "--once"],
            out=io.StringIO(),
            err=err_fail,
        )
        self.assertEqual(rc_fail, 1)
        self.assertEqual(err_fail.getvalue(), "send failed: t1 escalated 500\n")

        # Loop mode with injected sleep_fn and SIGTERM during cycle: completes cycle, exits 0, restores handler.
        status_box["code"] = 200
        slept = []
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, prev_sigterm)

        def fake_sleep(seconds):
            slept.append(seconds)
            if len(slept) == 1:
                self._set_task_status("t1", "rejected")
            elif len(slept) >= 2:
                os.kill(os.getpid(), signal.SIGTERM)

        def send_and_maybe_term(url, tid, proj, st):
            res = queue_notify.send_notification(url, tid, proj, st)
            if st == "rejected":
                # SIGTERM arrives during cycle: current cycle must finish and record state before exiting 0.
                os.kill(os.getpid(), signal.SIGTERM)
            return res

        err_loop = io.StringIO()
        rc_loop = queue_notify.main(
            [
                "--home", str(self.home),
                "--url-file", str(url_file),
                "--state", str(self.state_path),
                "--interval", "7.5",
            ],
            out=io.StringIO(),
            err=err_loop,
            send_fn=send_and_maybe_term,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc_loop, 0)
        self.assertEqual(slept, [7.5])
        self.assertEqual(err_loop.getvalue(), "sent t1 escalated\nsent t1 rejected\n")
        self.assertEqual(json.loads(self.state_path.read_text())["sent"]["t1"], "rejected")
        self.assertEqual(signal.getsignal(signal.SIGTERM), prev_sigterm)

        # Real subprocess SIGTERM while sleeping on a long interval exits 0 promptly (< 1 s).
        sub_state = self.tmp / "sub_state.json"
        proc = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "queue_notify.py"),
                "--home", str(self.home),
                "--url-file", str(url_file),
                "--state", str(sub_state),
                "--interval", "60",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )
        try:
            deadline = time.monotonic() + 5.0
            while not sub_state.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(sub_state.exists(), "subprocess did not complete first cycle")
            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc_sub = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc_sub, 0)
            self.assertLess(elapsed, 2.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    # ---- GPU-needed alerts -------------------------------------------------

    def _set_runner(self, runner, last_seen, tags=("gpu",), opt_in_tags=(), providers=()):
        db_path = self.home / "queue.db"
        if not db_path.exists():
            self._make_store()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO runners (runner, last_seen, tags, opt_in_tags, providers) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    runner,
                    last_seen,
                    json.dumps(list(tags)),
                    json.dumps(list(opt_in_tags)),
                    json.dumps(list(providers)),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _submit_gpu_task(self, task_id="t1", project="hami", require_tags=("gpu",)):
        store = self._make_store()
        store.submit(
            project=project,
            base_sha=SHA,
            task="work",
            task_id=task_id,
            require_tags=list(require_tags) if require_tags is not None else None,
        )
        self._set_task_status(task_id, "queued")
        return store

    def _gpu_requests(self, srv):
        return [r for r in srv.requests if r.get("headers", {}).get("title") == "fleet gpu needed"]

    def test_11_gpu_needed_alert_sent_once_when_runner_offline(self):
        self.assertEqual(queue_notify.RUNNER_ONLINE_SEC, 120.0)
        srv = self._start_server()
        self._submit_gpu_task()

        # Runner absent entirely -> alert fires on the first (notify-existing) cycle.
        err = io.StringIO()
        ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, notify_existing=True, err=err)
        self.assertTrue(ok, err.getvalue())
        gpu_requests = self._gpu_requests(srv)
        self.assertEqual(len(gpu_requests), 1, [r.get("body") for r in srv.requests])
        self.assertEqual(gpu_requests[0]["body"], "hami needs the GPU, please turn on the icon")
        self.assertEqual(gpu_requests[0]["headers"]["tags"], "computer")
        self.assertEqual(gpu_requests[0]["headers"]["priority"], "default")
        self.assertEqual(len(srv.requests), 1)
        state_doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIn("t1", state_doc["gpu_notified"])

        # Second cycle: never a second GPU alert.
        err2 = io.StringIO()
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=err2))
        self.assertEqual(len(self._gpu_requests(srv)), 1)

        # A stale runner does not count as online either -> still exactly one alert.
        self._set_runner("gpu-laptop", time.time() - 5 * queue_notify.RUNNER_ONLINE_SEC)
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO()))
        self.assertEqual(len(self._gpu_requests(srv)), 1)

    def test_11b_first_run_without_notify_existing_stays_quiet(self):
        srv = self._start_server()
        self._submit_gpu_task()
        self._set_runner("gpu-laptop", time.time() - 5 * queue_notify.RUNNER_ONLINE_SEC)

        err = io.StringIO()
        ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, notify_existing=False, err=err)
        self.assertTrue(ok, err.getvalue())
        self.assertEqual(len(srv.requests), 0)
        state_doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state_doc["sent"], {"t1": "queued"})
        self.assertIn("t1", state_doc["gpu_notified"])

        # And still quiet on the next cycles.
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO()))
        self.assertEqual(len(srv.requests), 0)

    def test_12_no_alert_while_gpu_runner_is_online(self):
        srv = self._start_server()
        self._submit_gpu_task()
        self._set_runner("gpu-laptop", time.time(), tags=["gpu"])

        err = io.StringIO()
        ok = queue_notify.run_cycle(self.home, srv.url, self.state_path, notify_existing=True, err=err)
        self.assertTrue(ok, err.getvalue())
        self.assertEqual(self._gpu_requests(srv), [])
        self.assertNotIn("gpu_notified", json.loads(self.state_path.read_text(encoding="utf-8")))

        # The runner goes away before picking the job up -> the alert fires once.
        self._set_runner("gpu-laptop", time.time() - 5 * queue_notify.RUNNER_ONLINE_SEC)
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO()))
        self.assertEqual(len(self._gpu_requests(srv)), 1)
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO()))
        self.assertEqual(len(self._gpu_requests(srv)), 1)

        # A non-gpu runner online does not silence the alert.
        self._set_runner("cpu-laptop", time.time(), tags=["cpu"])
        self._set_runner("gpu-laptop", time.time() - 5 * queue_notify.RUNNER_ONLINE_SEC)
        other_state = self.tmp / "state_other.json"
        self.assertTrue(
            queue_notify.run_cycle(self.home, srv.url, other_state, notify_existing=True, err=io.StringIO())
        )
        self.assertEqual(len(self._gpu_requests(srv)), 2)

    def test_13_non_gpu_task_never_alerts(self):
        srv = self._start_server()
        self._submit_gpu_task(require_tags=None)
        self._set_runner("gpu-laptop", time.time() - 5 * queue_notify.RUNNER_ONLINE_SEC)

        self.assertTrue(
            queue_notify.run_cycle(self.home, srv.url, self.state_path, notify_existing=True, err=io.StringIO())
        )
        # Legacy DBs with no require_tags at all stay quiet too.
        conn = sqlite3.connect(str(self.home / "queue.db"))
        try:
            conn.execute("UPDATE tasks SET require_tags = NULL")
            conn.commit()
        finally:
            conn.close()
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO()))
        self.assertEqual(self._gpu_requests(srv), [])

    def test_14_non_queued_gpu_task_never_alerts(self):
        srv = self._start_server()
        self._submit_gpu_task()
        self._set_runner("gpu-laptop", time.time() - 5 * queue_notify.RUNNER_ONLINE_SEC)

        for status in ("running", "ready", "done", "escalated", "rejected"):
            with self.subTest(status=status):
                self._set_task_status("t1", status)
                state_path = self.tmp / f"state_{status}.json"
                self.assertTrue(
                    queue_notify.run_cycle(
                        self.home, srv.url, state_path, notify_existing=True, err=io.StringIO()
                    )
                )
                self.assertEqual(self._gpu_requests(srv), [])

    def test_15_gpu_alert_gives_up_after_max_tries(self):
        calls = []

        def failing_gpu_send(url, task_id, project):
            calls.append((task_id, project))
            return False, "500"

        srv = self._start_server()
        self._submit_gpu_task()
        gpu_tries = {}
        for _ in range(queue_notify.MAX_SEND_TRIES):
            self.assertFalse(
                queue_notify.run_cycle(
                    self.home,
                    srv.url,
                    self.state_path,
                    notify_existing=True,
                    err=io.StringIO(),
                    send_gpu_fn=failing_gpu_send,
                    gpu_tries=gpu_tries,
                )
            )
        self.assertEqual(len(calls), queue_notify.MAX_SEND_TRIES)
        state_doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIn("t1", state_doc["gpu_notified"])

        # Recorded after giving up -> no further attempts.
        self.assertEqual(gpu_tries, {})
        self.assertTrue(queue_notify.run_cycle(self.home, srv.url, self.state_path, err=io.StringIO()))
        self.assertEqual(len(calls), queue_notify.MAX_SEND_TRIES)

    def test_16_state_file_backwards_compatible(self):
        path = self.tmp / "legacy_state.json"
        path.write_text('{"sent": {"t1": "ready"}}\n', encoding="utf-8")

        self.assertEqual(queue_notify.load_state(str(path)), {"t1": "ready"})
        self.assertEqual(queue_notify.load_state(Path(path)), {"t1": "ready"})
        self.assertEqual(queue_notify.load_gpu_notified(str(path)), {})

        # save_state(path, sent) keeps writing the legacy shape, byte for byte.
        queue_notify.save_state(str(path), {"t2": "escalated"})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"sent": {"t2": "escalated"}})
        self.assertEqual(queue_notify.load_state(str(path)), {"t2": "escalated"})

        # And it can carry the new key when asked.
        queue_notify.save_state(str(path), {"t2": "escalated"}, {"t3": 1.5})
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"sent": {"t2": "escalated"}, "gpu_notified": {"t3": 1.5}},
        )
        self.assertEqual(queue_notify.load_state(str(path)), {"t2": "escalated"})
        self.assertEqual(queue_notify.load_gpu_notified(str(path)), {"t3": 1.5})

        # Missing file: both loaders report nothing new.
        missing = str(self.tmp / "nope.json")
        self.assertIsNone(queue_notify.load_state(missing))
        self.assertEqual(queue_notify.load_gpu_notified(missing), {})

        # A legacy state file still drives run_cycle without surprises.
        srv = self._start_server()
        self._submit_gpu_task(task_id="t9")
        self.assertTrue(
            queue_notify.run_cycle(self.home, srv.url, path, err=io.StringIO())
        )
        self.assertEqual(queue_notify.load_state(str(path)).get("t9"), "queued")


if __name__ == "__main__":
    unittest.main()
