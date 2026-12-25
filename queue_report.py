#!/usr/bin/env python3
"""Push the shared queue's read-only snapshot to the fleet collector.

queue_snapshot.snapshot() builds the document (kind "agent-fleets"); this tool
only sets the hostname and POSTs it, once or forever:

    python3 queue_report.py --home ~/.fleet-queue \
        --collector-url http://collector:8080 --token-file ~/.collector.token

The queue home is only ever read (queue_snapshot opens queue.db through a
sqlite3 mode=ro URI): the queue.db bytes are identical before and after a
report, and nothing is created inside --home. The token travels only as
"Authorization: Bearer" — never in a URL, query string, body or log line —
through a urllib opener that ignores proxy environment variables and never
follows redirects, so a 3xx is a failure and its Location target is never
contacted. The token file is read once at start and must not be accessible by
group or others.

    --print    write one snapshot JSON document to stdout and exit 0; needs
               neither --collector-url nor --token-file and makes no network
               call
    --once     one POST; exit 0 on 2xx, 1 on any other status, network error
               or timeout
    default    POST every --interval seconds forever; a failure is logged as
               one "post failed: <reason>" line to stderr and the loop keeps
               going (the reason is a status code or exception class name,
               never the URL or the token)

Usage::

    python3 queue_report.py --home DIR --collector-url URL --token-file PATH
        [--hostname NAME] [--name NAME] [--max-tasks N] [--path P]
        [--interval SECONDS] [--once] [--print]
"""

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import queue_snapshot

HTTP_TIMEOUT = 10
MAX_BODY_BYTES = 1048576
DEFAULT_PATH = "/report-agents"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib's default handler would re-send the
    Authorization header to whatever host the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener():
    """An opener that ignores proxy environment variables and never redirects."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _load_token(path):
    """Read the bearer token once, refusing a missing, empty or group/other-
    accessible file before any HTTP. The message names the file, never its
    content."""
    try:
        mode = os.stat(path).st_mode
    except OSError as error:
        raise ValueError("cannot stat token file %s: %s" % (path, error.strerror))
    if mode & 0o077:
        raise ValueError("token file %s must not be readable or writable by group or others"
                         % path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
    except UnicodeDecodeError:
        raise ValueError("token file %s is not valid UTF-8 text" % path)
    except OSError as error:
        raise ValueError("cannot read token file %s: %s" % (path, error))
    if not token:
        raise ValueError("token file %s is empty" % path)
    return token


def _post_url(collector_url, path):
    """The POST target: scheme, host and port of collector_url with the path
    replaced by `path` and no query string."""
    try:
        split = urllib.parse.urlsplit(str(collector_url))
        split.port  # an invalid port raises here
    except ValueError as error:
        raise ValueError("invalid collector URL: %s" % error)
    if split.scheme not in ("http", "https"):
        raise ValueError("collector URL scheme must be http or https, got %r" % split.scheme)
    netloc = split.netloc
    if "@" in netloc:
        netloc = netloc.split("@", 1)[1]  # userinfo is not host:port
    if not netloc:
        raise ValueError("collector URL has no host")
    clean_path = str(path).split("?", 1)[0].split("#", 1)[0]
    if not clean_path.startswith("/"):
        clean_path = "/" + clean_path
    return urllib.parse.urlunsplit((split.scheme, netloc, clean_path, "", ""))


def _document(home, name, max_tasks, hostname, cockpit_home=None, chat_runner=None):
    """The snapshot document read fresh every call, with ``hostname`` set."""
    document = queue_snapshot.snapshot(
        home, name=name, max_tasks=max_tasks,
        cockpit_home=cockpit_home,
        chat_runner=chat_runner if chat_runner is not None else hostname,
    )
    document["hostname"] = hostname
    return document


def _post(opener, url, token, document):
    """POST the document once. Returns None on 2xx, else a short reason that
    never contains the URL or the token (a status code or a class name)."""
    body = json.dumps(document).encode("utf-8")
    if len(body) > MAX_BODY_BYTES:
        return "body too large (%d bytes)" % len(body)
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    })
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT) as response:
            status = response.getcode()
            response.read()
    except urllib.error.HTTPError as error:
        # Every non-2xx answer, including every 3xx: redirects are never
        # followed, so a 302 arrives here as an error.
        return "HTTP %d" % error.code
    except Exception as error:  # URLError, timeout, OSError, anything else
        reason = getattr(error, "reason", None)
        return type(reason if reason is not None else error).__name__
    if status is not None and 200 <= status < 300:
        return None
    return "HTTP %s" % status


def _log_failure(reason):
    sys.stderr.write("post failed: %s\n" % reason)
    sys.stderr.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="queue_report.py",
        description="Push the shared queue's read-only snapshot to the fleet collector.")
    parser.add_argument("--home", required=True,
                        help="directory holding queue.db (never written)")
    parser.add_argument("--collector-url", default=None,
                        help="base URL of the fleet collector (scheme http or https)")
    parser.add_argument("--token-file", default=None,
                        help="bearer token file, mode 0600-ish, read once at start")
    parser.add_argument("--hostname", default=None,
                        help="hostname in the document (default socket.gethostname())")
    parser.add_argument("--name", default="shared",
                        help="fleet name in the document (default shared)")
    parser.add_argument("--max-tasks", type=int, default=50,
                        help="maximum tasks in the snapshot (default 50)")
    parser.add_argument("--cockpit-home", default=None,
                        help="directory holding ai_settings.json and active_turns.json (read-only)")
    parser.add_argument("--chat-runner", default=None,
                        help="runner name of the machine hosting the chat")
    parser.add_argument("--path", default=DEFAULT_PATH,
                        help="collector path to POST to (default %s)" % DEFAULT_PATH)
    parser.add_argument("--interval", type=float, default=15.0,
                        help="seconds between POSTs in the default mode (default 15)")
    parser.add_argument("--once", action="store_true",
                        help="POST once: exit 0 on 2xx, 1 on any failure")
    parser.add_argument("--print", dest="print_doc", action="store_true",
                        help="write one snapshot JSON document to stdout and exit 0")
    args = parser.parse_args(argv)

    hostname = args.hostname if args.hostname is not None else socket.gethostname()

    if args.print_doc:
        document = _document(args.home, args.name, args.max_tasks, hostname,
                             cockpit_home=args.cockpit_home,
                             chat_runner=args.chat_runner)
        sys.stdout.write(json.dumps(document) + "\n")
        sys.stdout.flush()
        return 0

    if not args.collector_url:
        parser.error("--collector-url is required unless --print is given")
    if not args.token_file:
        parser.error("--token-file is required unless --print is given")
    try:
        url = _post_url(args.collector_url, args.path)
    except ValueError as error:
        sys.stderr.write("queue_report: %s\n" % error)
        return 2
    try:
        token = _load_token(args.token_file)
    except ValueError as error:
        sys.stderr.write("queue_report: %s\n" % error)
        return 2
    opener = _opener()

    if args.once:
        reason = _post(opener, url, token,
                       _document(args.home, args.name, args.max_tasks, hostname,
                                 cockpit_home=args.cockpit_home,
                                 chat_runner=args.chat_runner))
        if reason is not None:
            _log_failure(reason)
            return 1
        return 0

    interval = args.interval if args.interval > 0 else 0.0
    try:
        while True:
            reason = _post(opener, url, token,
                           _document(args.home, args.name, args.max_tasks, hostname,
                                     cockpit_home=args.cockpit_home,
                                     chat_runner=args.chat_runner))
            if reason is not None:
                _log_failure(reason)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
