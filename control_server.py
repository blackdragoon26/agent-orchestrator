#!/usr/bin/env python3
"""Serve fleet task status over HTTP on the local control plane."""

import hmac
import json
import os
import sqlite3
import sys
from contextlib import closing
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs


def read_tasks(db_uri):
    with closing(sqlite3.connect(db_uri, uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        tasks = {
            row["id"]: dict(row, attempts=[])
            for row in conn.execute("SELECT * FROM tasks ORDER BY created, id")
        }
        for row in conn.execute("SELECT * FROM attempts ORDER BY started, id"):
            task = tasks.get(row["task_id"])
            if task is not None:
                task["attempts"].append(dict(row))
        return list(tasks.values())


def render_page(tasks):
    def field(row, key):
        return escape(str(row[key])) if row[key] is not None else "—"

    def render_task(task):
        attempts = "".join(
            f'<li>{field(attempt, "kind")} · {field(attempt, "status")} '
            f'· Verdict {field(attempt, "verdict")} '
            f'· Digest <code>{field(attempt, "digest")}</code></li>'
            for attempt in task["attempts"]
        )
        attempt_list = f"<ul>{attempts}</ul>" if attempts else "<p>No attempts yet.</p>"
        return (
            f'<article><h2>{field(task, "id")} <span>{field(task, "status")}</span></h2>'
            f'<p class="task">{field(task, "task")}</p>{attempt_list}</article>'
        )

    content = "".join(render_task(task) for task in tasks) or "<p>No tasks yet.</p>"
    return """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fleet tasks</title>
<style>
  :root { color-scheme: dark; }
  body { background: #101318; color: #e6eaf0; font: 1rem/1.5 system-ui, sans-serif;
         max-width: 56rem; margin: 2rem auto; padding: 0 1rem; overflow-wrap: anywhere; }
  article { background: #191e27; border: 1px solid #343e4e; border-radius: .5rem;
            padding: 1rem; margin-bottom: 1rem; }
  h2 { font-size: 1.125rem; margin: 0; }
  span, li { color: #b8c9df; }
  span { margin-left: .5rem; font-weight: normal; }
  .task { white-space: pre-wrap; }
</style>
<main><h1>Fleet tasks</h1>
""" + content + "</main>\n</html>\n"


class ControlHandler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # The request target can contain the access token.
        self.log_message("HTTP %s", code)

    def respond(self, status, content_type, body):
        data = body.encode("utf-8")
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type == "text/html":
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        # The parser's error details can include credentials from the request line.
        self.close_connection = True
        self.respond(code, "text/plain", f"{HTTPStatus(code).phrase}\n")

    def parse_request(self):
        if not super().parse_request():
            return False
        hosts = self.headers.get_all("Host", []) if self.headers else []
        if len(hosts) == 1 and any(
            hosts[0] in (host, f"{host}:{self.server.server_port}")
            for host in ("127.0.0.1", "localhost", "[::1]")
        ):
            return True
        self.send_error(HTTPStatus.MISDIRECTED_REQUEST)
        return False

    def authorized(self, query):
        token = self.server.token
        if not token:
            return True

        tokens = parse_qs(query, keep_blank_values=True).get("token", [])
        if tokens and (len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), token)):
            return False

        headers = self.headers.get_all("Authorization", [])
        if headers:
            scheme, _, value = headers[0].partition(" ")
            return (len(headers) == 1 and scheme.lower() == "bearer"
                    and hmac.compare_digest(value.lstrip(" ").encode("latin-1"), token))
        return bool(tokens)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path not in ("/", "/api/tasks"):
            self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Not found\n")
            return

        if not self.authorized(query):
            self.send_error(HTTPStatus.FORBIDDEN)
            return

        try:
            tasks = read_tasks(self.server.db_uri)
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "text/plain", "Fleet database unavailable\n")
            return

        if path == "/api/tasks":
            self.respond(HTTPStatus.OK, "application/json", json.dumps(tasks, allow_nan=False))
        else:
            self.respond(HTTPStatus.OK, "text/html", render_page(tasks))

    do_HEAD = do_GET


def main():
    fleet_home = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet")).expanduser()
    db_path = (fleet_home / "fleet.db").resolve()
    port = int(os.environ.get("PORT", "8790"))
    with ThreadingHTTPServer(("127.0.0.1", port), ControlHandler) as server:
        server.db_uri = db_path.as_uri() + "?mode=ro"
        server.token = os.environ.get("FLEET_TOKEN", "").encode()
        if not server.token:
            print("Warning: FLEET_TOKEN is unset or empty. Any local process can read task status.",
                  file=sys.stderr, flush=True)
        print(f"Fleet control server listening on http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
