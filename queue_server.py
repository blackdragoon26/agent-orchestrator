"""HTTP front of the shared fleet queue, on top of queue_store.py.

Threat model: this service is a remote-execution channel. Task creation needs
the submit token, the dashboard (actions token) can only send typed actions,
and runner identity comes only from the runner's token. Tokens are never
logged, never accepted from the query string, and never echoed in responses.
"""

import argparse
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import socket
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import queue_commits
from queue_store import ProjectConflict, QueueStore, StaleAttempt, UnknownTask

try:
    import fleet_notes
except Exception:  # notes are an optional extra; leasing is not
    fleet_notes = None

MAX_BODY = 32 * 1024 * 1024
DRAIN_CAP = 64 * 1024 * 1024
# How long a closing connection may take to drain what the peer still sends.
# A close() with unread bytes in the receive buffer makes the kernel answer
# with RST, which the client sees as "Connection reset by peer" even though its
# response was already written. Lingering briefly avoids that race; it is
# bounded and per connection, so a burst of polling clients cannot stack up.
LINGER_SECONDS = 0.05
# An upload carries a whole patch or the finished result of a task, so it may
# legitimately spend minutes on a slow link: the runner gives such a post its
# own 300 s timeout (runner.UPLOAD_TIMEOUT), which the queue's default request
# deadline would otherwise cut off mid-body. Authenticated POSTs on these routes
# get the longer deadline below; everything else stays bounded by
# --request-deadline, and the per-read client timeout still bounds any stall.
UPLOAD_REQUEST_DEADLINE = 300.0
UPLOAD_ROUTES = frozenset({"/v1/attempts/{id}/result", "/v1/attempts/{id}/review",
                           "/v1/attempts/{id}/checkpoint", "/v1/attempts/{id}/limit",
                           "/v1/tasks"})
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_RUNNER_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_METHODS = {"GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH"}
_WILDCARD_HOSTS = ("", "0.0.0.0", "::", "*")
#: Where worker1 keeps the fleet notes, outside every repository.
DEFAULT_NOTES_HOME = "~/.fleet-cockpit"
#: The project list, when the deployment keeps one next to the notes.
PROJECTS_FILE_NAME = "projects.json"


def default_notes_home():
    """This machine's notes folder: ``$FLEET_NOTES_HOME``, else the default."""
    return os.environ.get("FLEET_NOTES_HOME") or os.path.expanduser(DEFAULT_NOTES_HOME)


def default_projects_path(notes_home):
    """``<notes_home>/projects.json`` when that file exists, else None."""
    if not notes_home:
        return None
    path = os.path.join(os.path.expanduser(str(notes_home)), PROJECTS_FILE_NAME)
    return path if os.path.isfile(path) else None


def notes_for_lease(notes_home, projects_path, project):
    """The notes block a work lease carries, or "" when there is nothing to say.

    Read fresh from ``notes_home`` on every lease, so a note edited in the TUI
    is on the very next task (and on every retry) and nothing is copied into
    the queue database. Every failure is soft on purpose: a broken or missing
    notes folder must never cost a runner its task.
    """
    if fleet_notes is None or not notes_home:
        return ""
    wanted = project.strip() if isinstance(project, str) else ""
    if not wanted:
        # No project named: the fleet-wide note still applies to every task.
        wanted = fleet_notes.GLOBAL_SCOPE
    try:
        text = fleet_notes.format_notes_block(notes_home, wanted,
                                              projects_doc=projects_path)
    except Exception as error:
        sys.stderr.write("queue_server: notes unavailable (%s)\n"
                         % type(error).__name__)
        sys.stderr.flush()
        return ""
    return text if isinstance(text, str) else ""


def fail(reason):
    sys.stderr.write("queue_server: %s\n" % reason)
    sys.stderr.flush()
    raise SystemExit(2)


def check_bind_host(host):
    """Refuse wildcard and unresolvable hosts before any socket is created."""
    if host in _WILDCARD_HOSTS:
        fail("refusing to bind wildcard host %r; give one Tailscale address" % host)
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as error:
        fail("cannot resolve --host %r: %s" % (host, error))
    for info in infos:
        address = info[4][0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.is_unspecified:
            fail("refusing to bind %r: it resolves to the unspecified address %s"
                 % (host, address))


def load_tokens(path):
    """Parse and validate the tokens file; refuse (exit 2) on any problem."""
    try:
        mode = os.stat(path).st_mode
    except OSError as error:
        fail("cannot stat tokens file: %s" % error.strerror)
    if mode & 0o077:
        fail("tokens file must not be readable or writable by group or others")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as error:
        fail("cannot read tokens file: %s" % error)
    try:
        doc = json.loads(text)
    except ValueError as error:
        fail("tokens file is not valid JSON: %s" % error)
    if not isinstance(doc, dict) or not ({"submit", "actions", "runners"} <= set(doc) <= {"submit", "actions", "runners", "runner_policy"}):
        fail('tokens file must be {"submit": [...], "actions": [...], "runners": {...}}')
    for key in ("submit", "actions"):
        if not isinstance(doc[key], list):
            fail('"%s" must be a list of sha256 hex digests' % key)
    if not isinstance(doc["runners"], dict):
        fail('"runners" must be an object mapping runner name to sha256 hex digest')

    entries = []  # (digest, role, runner name or None)
    for role in ("submit", "actions"):
        seen = set()
        for digest in doc[role]:
            if not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
                fail('"%s" entries must be sha256 hex digests' % role)
            if digest not in seen:
                seen.add(digest)
                entries.append((digest, role, None))
    names = set()
    for name, digest in doc["runners"].items():
        if not isinstance(name, str) or not _RUNNER_NAME.fullmatch(name):
            fail("invalid runner name in tokens file")
        if not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
            fail("runner digests must be sha256 hex digests")
        if name not in names:
            names.add(name)
            entries.append((digest, "runner", name))

    roles_by_digest = {}
    runners_by_digest = {}
    for digest, role, name in entries:
        roles_by_digest.setdefault(digest, set()).add(role)
        if role == "runner":
            runners_by_digest.setdefault(digest, set()).add(name)
    for digest, roles in roles_by_digest.items():
        if len(roles) > 1:
            fail("a token digest appears in more than one role")
    for digest, names in runners_by_digest.items():
        if len(names) > 1:
            fail("a token digest is used for more than one runner")
    return entries


def load_runner_policy(path):
    """Read optional runner_policy floor from a validated tokens file."""
    with open(path, "r", encoding="utf-8") as handle:
        doc = json.load(handle)
    policy = doc.get("runner_policy")
    if policy is None:
        return {}
    if not isinstance(policy, dict):
        fail('"runner_policy" must be an object')
    return policy


def lookup_token(entries, digest):
    """Return (role, runner name) for a presented token's digest, else None."""
    for known, role, name in entries:
        if hmac.compare_digest(known, digest):
            return role, name
    return None


def utf8_safe(value):
    """True if every string in a parsed JSON body encodes as UTF-8."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, list):
        return all(utf8_safe(item) for item in value)
    if isinstance(value, dict):
        return all(utf8_safe(key) and utf8_safe(item) for key, item in value.items())
    return True


class _DeadlineRFile:
    """rfile wrapper enforcing a total per-connection read deadline.

    Every underlying read is bounded both by the per-read client timeout and
    by the time left until the deadline, so a client that trickles bytes past
    the deadline gets socket.timeout instead of parking the connection. Reads
    go through read1() one raw call at a time so the deadline is re-checked
    between bytes a trickling client sends.

    The deadline can be pushed out once, by extend_deadline(), for a request
    whose body is a whole upload: the handler only reaches that call with an
    authenticated client on an upload route.
    """

    def __init__(self, rfile, sock, client_timeout, deadline, started=None):
        self._rfile = rfile
        self._sock = sock
        self._client_timeout = client_timeout
        self._deadline = deadline
        self._started = time.monotonic() if started is None else started
        self._pending = b""

    def extend_deadline(self, seconds):
        """Allow the request up to ``seconds`` from the accepted connection.

        Only ever extends: a deadline already further out stays where it is.
        """
        self._deadline = max(self._deadline, self._started + float(seconds))

    def _chunk(self, want):
        if self._pending:
            chunk = self._pending[:want]
            self._pending = self._pending[want:]
            return chunk
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("request deadline exceeded")
        self._sock.settimeout(min(self._client_timeout, remaining))
        return self._rfile.read1(want)

    def read(self, size=-1):
        if size is None or size < 0:
            parts = []
            if self._pending:
                parts.append(self._pending)
                self._pending = b""
            while True:
                chunk = self._chunk(65536)
                if not chunk:
                    break
                parts.append(chunk)
            return b"".join(parts)
        out = bytearray()
        while len(out) < size:
            chunk = self._chunk(min(65536, size - len(out)))
            if not chunk:
                break
            out += chunk
        return bytes(out)

    def read1(self, size=-1):
        if size is None or size < 0:
            size = 65536
        return self._chunk(size)

    def readline(self, size=-1):
        unlimited = size is None or size < 0
        out = bytearray()
        while unlimited or len(out) < size:
            want = 4096 if unlimited else min(4096, size - len(out))
            chunk = self._chunk(want)
            if not chunk:
                break
            newline = chunk.find(b"\n")
            if newline != -1:
                out += chunk[:newline + 1]
                self._pending = chunk[newline + 1:] + self._pending
                break
            out += chunk
        return bytes(out)

    def readinto(self, b):
        data = self.read(len(b))
        b[:len(data)] = data
        return len(data)

    def readable(self):
        return True

    def close(self):
        # StreamRequestHandler.finish() closes rfile; without this the wrapped
        # buffered reader (and the socket's io ref) is never released.
        self._rfile.close()


class QueueHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # socketserver.TCPServer defaults to a listen backlog of 5. The dashboard
    # and the runners poll in bursts (a dozen requests a second is normal), so
    # the kernel queue has to be deep enough that a burst is queued instead of
    # refused: an overflowed backlog is exactly what surfaces as a client-side
    # "cannot reach the queue ... [Errno 104] Connection reset by peer".
    request_queue_size = 128

    def __init__(self, address, handler, store, token_entries, lease_seconds,
                 client_timeout, request_deadline, require_known_project=None,
                 upload_deadline=None, notes_home=None, projects_path=None):
        self.store = store
        self.token_entries = token_entries
        self.lease_seconds = lease_seconds
        self.client_timeout = client_timeout
        self.request_deadline = request_deadline
        # The folder the fleet notes live in, on this machine and outside every
        # repository: a work lease is answered with the notes of its project,
        # read fresh at lease time. It is never stored in the queue database,
        # so an edit in the TUI reaches the next task and every retry. A
        # ``projects.json`` next to the notes (or one named explicitly) maps a
        # multi-repo sub-repo name to its parent project's notes.
        self.notes_home = (default_notes_home() if notes_home is None
                           else str(notes_home))
        self.projects_path = projects_path

        # An authenticated upload may take longer than any other request: the
        # runner posts a whole patch, and a deadline of 60 s cut it off. The
        # value is never below --request-deadline, so the flag can only widen
        # the window for the upload routes.
        self.upload_deadline = max(
            float(request_deadline),
            float(UPLOAD_REQUEST_DEADLINE if upload_deadline is None
                  else upload_deadline))
        if require_known_project is None:
            self.require_known_project = bool(getattr(store, "_require_known_project", False))
        else:
            self.require_known_project = bool(require_known_project)
        super().__init__(address, handler)

    def notes_projects_doc(self):
        """The project list a lease resolves a sub-repo name against.

        Read on every lease, so a ``projects.json`` written next to the notes
        after the server started is honoured without a restart; None when the
        deployment keeps none.
        """
        if self.projects_path is not None:
            return self.projects_path
        return default_projects_path(self.notes_home)

    def handle_error(self, request, client_address):
        # Tracebacks can contain request data (paths, headers); never print
        # them. A connection-level failure is reported with the exception class
        # name only, which is all an operator needs to tell a reset from a
        # timeout, so nothing request-derived can reach the logs.
        error = sys.exc_info()[1]
        name = type(error).__name__ if isinstance(error, BaseException) else "Exception"
        sys.stderr.write("connection error: %s\n" % name)
        sys.stderr.flush()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "queue_server/1.0"
    _pattern = "-"

    def setup(self):
        # Every accepted connection gets the read timeout for the request
        # line, headers and body; a stalled client is dropped, not parked.
        # On top of that, the whole request (from accepting the connection to
        # the end of its body) may take at most --request-deadline seconds,
        # or --upload-deadline for an authenticated upload (see _dispatch).
        self.timeout = self.server.client_timeout
        super().setup()
        started = time.monotonic()
        self.rfile = _DeadlineRFile(
            self.rfile, self.connection, self.server.client_timeout,
            started + self.server.request_deadline, started=started,
        )

    # -- plumbing ---------------------------------------------------------

    def log_message(self, fmt, *args):
        # Default logging echoes the request line (path + query); never log it.
        pass

    def _log(self, status):
        method = self.command if self.command in _METHODS else "-"
        sys.stderr.write("%s %s %d\n" % (method, self._pattern, status))
        sys.stderr.flush()

    def send_error(self, code, message=None, explain=None):
        # Never echo request data back or into the logs.
        self._pattern = "-"
        try:
            body = json.dumps({"error": "bad request"}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if getattr(self, "command", None) != "HEAD":
                self.wfile.write(body)
            self.close_connection = True
        except Exception:
            pass
        self._log(code)

    def _reply(self, status, payload=None, close=False, headers=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        # Always say what happens to the connection. A client that asked for
        # "Connection: close" (that is every urllib request) is told the same,
        # so it stops waiting for another answer on a socket we are tearing
        # down instead of racing the close.
        if close or getattr(self, "close_connection", True):
            self.close_connection = True
            connection = "close"
        else:
            connection = "keep-alive"
        self.send_response(status)
        self.send_header("Connection", connection)
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)
        self._log(status)

    def finish(self):
        # Clean teardown: half-close, drain what the peer may still be sending,
        # then let socketserver close the socket. Closing a socket that still
        # has unread bytes in its receive buffer makes the kernel send RST,
        # which a polling client reports as "Connection reset by peer" even
        # though its response was written.
        try:
            self._linger()
        finally:
            super().finish()

    def _linger(self):
        try:
            self.wfile.flush()
        except Exception:
            pass
        sock = getattr(self, "connection", None)
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            return
        deadline = time.monotonic() + LINGER_SECONDS
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                if not sock.recv(65536):
                    break
        except OSError:
            pass

    def _content_length(self):
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        try:
            return int(raw.strip())
        except ValueError:
            return -1

    def _drain(self, amount, cap=DRAIN_CAP):
        remaining = min(amount, cap)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _discard_body(self):
        length = self._content_length()
        if length > 0:
            if length > DRAIN_CAP:
                self.close_connection = True
            else:
                self._drain(length)

    # -- request entry points ---------------------------------------------

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def __getattr__(self, name):
        # Any method other than GET/POST (PUT, DELETE, PATCH, OPTIONS, HEAD,
        # anything else) lands here instead of the default 501.
        if name.startswith("do_"):
            return self._other_method
        raise AttributeError(name)

    def _other_method(self):
        try:
            self._dispatch_other()
        except socket.timeout:
            # Stalled client: drop the connection without a response or log.
            self.close_connection = True
        except Exception:
            self._safe_reply(500, {"error": "internal error"})

    def _dispatch_other(self):
        # Authenticate first: no/unknown token is 401, any valid token is 405.
        path = self.path.split("?", 1)[0]
        route = match_route(self.command, path)
        self._pattern = route[0] if route else "-"
        role, runner = self._auth()
        self._discard_body()
        if role is None:
            self._reply(401, {"error": "unauthorized"})
            return
        self._reply(405, {"error": "method not allowed"}, headers={"Allow": "GET, POST"})

    def _handle(self):
        try:
            self._dispatch()
        except socket.timeout:
            # Stalled client: drop the connection without a response or log.
            self.close_connection = True
        except UnknownTask:
            self._safe_reply(404, {"error": "unknown task"})
        except StaleAttempt:
            self._safe_reply(409, {"error": "stale attempt"})
        except ProjectConflict:
            self._safe_reply(409, {"error": "project conflict"})
        except ValueError as error:
            self._safe_reply(400, {"error": str(error)})
        except Exception:
            self._safe_reply(500, {"error": "internal error"})

    def _safe_reply(self, status, payload):
        try:
            self._reply(status, payload)
        except Exception:
            pass

    def _dispatch(self):
        if self.command != "POST":
            self._discard_body()
        path = self.path.split("?", 1)[0]
        route = match_route(self.command, path)
        self._pattern = route[0] if route else "-"

        role, runner = self._auth()
        if role is None:
            self._discard_body()
            self._reply(401, {"error": "unauthorized"})
            return
        if route is None:
            self._discard_body()
            self._reply(404, {"error": "not found"})
            return
        pattern, roles, fn, groups = route
        if role not in roles:
            self._discard_body()
            self._reply(403, {"error": "forbidden"})
            return

        # An authenticated upload gets the longer deadline before a single byte
        # of its body is read: a patch may take minutes, and the runner waits
        # UPLOAD_TIMEOUT for the answer. Only the upload routes widen, and only
        # after auth, so an anonymous or small request stays on the short one.
        if self.command == "POST" and pattern in UPLOAD_ROUTES:
            self.rfile.extend_deadline(self.server.upload_deadline)

        body = None
        if self.command == "POST":
            length = self._content_length()
            if length < 0:
                self._reply(400, {"error": "bad Content-Length"})
                return
            if length > MAX_BODY:
                self._drain(length)
                self._reply(413, {"error": "payload too large"}, close=True)
                return
            data = self.rfile.read(length) if length else b""
            if len(data) != length:
                self.close_connection = True
                self._reply(400, {"error": "truncated body"})
                return
            try:
                body = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._reply(400, {"error": "body must be a JSON object"})
                return
            if not isinstance(body, dict):
                self._reply(400, {"error": "body must be a JSON object"})
                return
            if not utf8_safe(body):
                self._reply(400, {"error": "body strings must be UTF-8 encodable"})
                return

        fn(self, body, runner, groups)

    def _auth(self):
        header = self.headers.get("Authorization")
        if header is None:
            return None, None
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None, None
        token = parts[1].strip()
        try:
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            return None, None
        result = lookup_token(self.server.token_entries, digest)
        if result is None:
            return None, None
        return result


# -- routes ---------------------------------------------------------------

ROUTES = []


def route(method, pattern, regex, roles):
    def decorator(fn):
        ROUTES.append((method, pattern, re.compile(regex), roles, fn))
        return fn
    return decorator


def match_route(method, path):
    for m, pattern, regex, roles, fn in ROUTES:
        if m != method:
            continue
        found = regex.fullmatch(path)
        if found:
            return pattern, roles, fn, found.groups()
    return None


def require_keys(body, allowed, required=()):
    """Return an error string if body has unknown/missing keys, else None."""
    unknown = set(body) - allowed
    if unknown:
        return "unknown keys"
    missing = set(required) - set(body)
    if missing:
        return "missing keys"
    return None


def deadline_number(value, field, positive=False):
    """``value`` as a finite float, or ValueError (a 400, never a 500).

    A JSON integer has no bound, so an absurd one must answer 400 rather than
    raise OverflowError from ``float()``. ``positive`` also refuses zero and
    negative values, for a deadline that only makes sense in the future.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("%s must be a number" % field)
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("%s must be a finite number" % field) from None
    if not math.isfinite(number):
        raise ValueError("%s must be a finite number" % field)
    if positive and number <= 0:
        raise ValueError("%s must be a finite number greater than 0" % field)
    return number


def checkpoint_patch(body):
    """The patch fields of a checkpoint body: (patch, digest, tree_id).

    The base64 must be canonical (decoding then encoding gives it back byte for
    byte) and a patch that is really there must carry its own sha256 digest and
    a tree id: a checkpoint is work another run will continue from.
    """
    patch_b64 = body.get("patch_b64", "")
    digest = body.get("digest", "")
    tree_id = body.get("tree_id", "")
    for name, value in (("patch_b64", patch_b64), ("digest", digest),
                        ("tree_id", tree_id)):
        if not isinstance(value, str):
            raise ValueError("%s must be a string" % name)
    try:
        patch = base64.b64decode(patch_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("invalid base64 patch") from None
    if base64.b64encode(patch).decode("ascii") != patch_b64:
        raise ValueError("invalid base64 patch")
    if patch.strip():
        if not _SHA256_HEX.fullmatch(digest):
            raise ValueError("digest must be sha256 hex")
        if not hmac.compare_digest(digest, hashlib.sha256(patch).hexdigest()):
            raise ValueError("digest does not match the patch")
    return patch, digest, tree_id


def checkpoint_body(body):
    """The optional checkpoint fields of a request body, validated.

    Every field is optional: a caller may report a reason alone, a report
    alone, a partial patch alone, or all of them.
    """
    patch, digest, tree_id = checkpoint_patch(body)
    fields = {"patch": patch, "digest": digest, "tree_id": tree_id}
    for name in ("report", "reason"):
        value = body.get(name, "")
        if not isinstance(value, str):
            raise ValueError("%s must be a string" % name)
        fields[name] = value
    exit_code = body.get("exit_code")
    if exit_code is not None and (not isinstance(exit_code, int)
                                  or isinstance(exit_code, bool)):
        raise ValueError("exit_code must be an int")
    fields["exit_code"] = exit_code
    dropped_files = body.get("dropped_files")
    if dropped_files is not None and (not isinstance(dropped_files, list)
                                      or not all(isinstance(item, str)
                                                 for item in dropped_files)):
        raise ValueError("dropped_files must be a list of strings")
    fields["dropped_files"] = dropped_files
    return fields


@route("POST", "/v1/tasks", r"/v1/tasks", {"submit"})
def create_task(handler, body, runner, groups):
    error = require_keys(body, {"project", "base_sha", "task", "paths", "acceptance",
                                "work_limit", "id", "priority",
                                "writer", "require_arch", "require_tags",
                                "require_machine", "mode", "source_conversation",
                                "ai", "short_name", "title", "commits_b64"},
                         {"project", "base_sha", "task"})
    if error:
        handler._reply(400, {"error": error})
        return
    task_id = body.get("id")
    if task_id is not None and not isinstance(task_id, str):
        handler._reply(400, {"error": "id must be a string"})
        return
    # ``--title`` and ``--short-name`` are two spellings of one field: whatever
    # the caller sent travels to the store as ``short_name`` (which sanitizes
    # it and caps it), and nothing is invented when neither was given.
    short_name = body.get("short_name")
    if short_name is None:
        short_name = body.get("title")
    store = handler.server.store
    existed = False
    if task_id is not None:
        try:
            store.get_task(task_id)
            existed = True
        except UnknownTask:
            existed = False
    new_id = store.submit(
        body["project"], body["base_sha"], body["task"],
        paths=body.get("paths", ""),
        acceptance=body.get("acceptance", ""),
        work_limit=body.get("work_limit", 1800),
        task_id=task_id, priority=body.get("priority", 0),
        require_known_project=handler.server.require_known_project,
        writer=body.get("writer"),
        require_arch=body.get("require_arch"),
        require_tags=body.get("require_tags"),
        require_machine=body.get("require_machine"),
        mode=body.get("mode", "code"),
        source_conversation=body.get("source_conversation"),
        # Which provider/model/effort the worker and the critic run on: the
        # cockpit attaches it from its live AI settings at submit time, and the
        # store validates it (400 on anything malformed).
        ai=body.get("ai"),
        # The short human-readable name the submitting session gave the task.
        short_name=short_name,
        # The part of base_sha no remote has (400 when it is not a pack).
        commits=(None if body.get("commits_b64") is None
                 else queue_commits.decode(body["commits_b64"])),
    )
    handler._reply(200 if existed else 201, {"id": new_id})


@route("POST", "/v1/projects", r"/v1/projects", {"submit"})
def create_project(handler, body, runner, groups):
    error = require_keys(body, {"name", "url"}, {"name", "url"})
    if error:
        handler._reply(400, {"error": error})
        return
    project, created = handler.server.store.register_project(body["name"], body["url"])
    handler._reply(201 if created else 200, project)


@route("POST", "/v1/projects/unregister", r"/v1/projects/unregister",
       {"submit", "actions"})
def unregister_project(handler, body, runner, groups):
    """Drop a project row nothing uses, with no deletion tombstone: the
    rollback path for a registration a caller made and then abandoned."""
    error = require_keys(body, {"name"}, {"name"})
    if error:
        handler._reply(400, {"error": error})
        return
    handler._reply(200, handler.server.store.unregister_unused_project(body["name"]))


@route("GET", "/v1/projects", r"/v1/projects", {"submit", "actions", "runner"})
def list_projects(handler, body, runner, groups):
    if runner:
        projects, pending, completed = handler.server.store.list_runner_sync_state(runner)
        payload = {"projects": projects}
        if pending:
            payload["deletions"] = pending
        if completed:
            payload["deleted_projects"] = completed
    else:
        payload = {"projects": handler.server.store.list_projects()}
    handler._reply(200, payload)


@route("POST", "/v1/projects/delete", r"/v1/projects/delete", {"submit", "actions"})
def delete_project(handler, body, runner, groups):
    error = require_keys(
        body,
        {"project", "repo_names", "machines", "keep_registered"},
        {"project"},
    )
    if error:
        handler._reply(400, {"error": error})
        return
    for key in ("repo_names", "machines", "keep_registered"):
        val = body.get(key)
        if val is not None and (not isinstance(val, list)
                                or not all(isinstance(x, str) for x in val)):
            handler._reply(400, {"error": "%s must be a list of strings" % key})
            return
    deletion = handler.server.store.delete_project(
        body["project"],
        repo_names=body.get("repo_names"),
        machines=body.get("machines"),
        keep_registered=body.get("keep_registered"),
    )
    handler._reply(200, {"deletion": deletion})


@route("GET", "/v1/projects/deletions", r"/v1/projects/deletions",
       {"submit", "actions", "runner"})
def list_project_deletions(handler, body, runner, groups):
    if runner:
        projects, pending, completed = handler.server.store.list_runner_sync_state(runner)
        payload = {"deletions": pending}
        if completed:
            payload["deleted_projects"] = completed
        if projects:
            payload["active_projects"] = [p["name"] for p in projects]
        handler._reply(200, payload)
    else:
        deletions = handler.server.store.list_project_deletions()
        handler._reply(200, {"deletions": deletions})


@route("POST", "/v1/projects/deletions/{id}/ack",
       r"/v1/projects/deletions/([^/]+)/ack", {"runner", "actions"})
def ack_project_deletion(handler, body, runner, groups):
    error = require_keys(body, {"status", "detail", "machine"}, {"status"})
    if error:
        handler._reply(400, {"error": error})
        return
    target = runner or body.get("machine")
    if not isinstance(target, str) or not target.strip():
        handler._reply(400, {"error": "machine is required"})
        return
    try:
        updated = handler.server.store.ack_project_deletion(
            urllib.parse.unquote(groups[0]),
            target.strip(),
            status=body.get("status", "done"),
            detail=body.get("detail", ""),
        )
    except UnknownTask:
        handler._reply(404, {"error": "unknown deletion"})
        return
    handler._reply(200, {"ok": True, "deletion": updated})


@route("GET", "/v1/tasks", r"/v1/tasks", {"submit", "actions"})
def list_tasks(handler, body, runner, groups):
    handler._reply(200, handler.server.store.list_tasks())


@route("GET", "/v1/runners", r"/v1/runners", {"submit", "actions"})
def list_runners(handler, body, runner, groups):
    handler._reply(200, handler.server.store.list_runners())


@route("GET", "/v1/benches", r"/v1/benches", {"submit", "actions", "runner"})
def list_benches(handler, body, runner, groups):
    """The provider rate-limit benches still in force, as ``{provider: until}``."""
    handler._reply(200, {"benches": handler.server.store.active_benches()})


@route("POST", "/v1/runners/health", r"/v1/runners/health", {"runner"})
def runner_health(handler, body, runner, groups):
    error = require_keys(
        body,
        {"health", "arch", "tags", "opt_in_tags", "providers", "roles",
         "mem_available_mb", "mem_total_mb", "load1", "cpu_count"},
        {"health"},
    )
    if error:
        handler._reply(400, {"error": error})
        return
    for key in ("mem_available_mb", "mem_total_mb", "cpu_count"):
        value = body.get(key)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            handler._reply(400, {"error": "%s must be an int" % key})
            return
    load1 = body.get("load1")
    if load1 is not None and (isinstance(load1, bool) or not isinstance(load1, (int, float))):
        handler._reply(400, {"error": "load1 must be a number"})
        return
    meta = {
        k: body[k]
        for k in ("arch", "tags", "opt_in_tags", "providers", "roles",
                  "mem_available_mb", "mem_total_mb", "load1", "cpu_count")
        if k in body
    }
    handler.server.store.report_health(runner, body["health"], **meta)
    handler._reply(200, {"ok": True})


@route("GET", "/v1/tasks/{id}", r"/v1/tasks/([^/]+)", {"submit", "actions"})
def get_task(handler, body, runner, groups):
    ref = urllib.parse.unquote(groups[0])
    handler._reply(200, handler.server.store.get_task(ref))


@route("POST", "/v1/lease", r"/v1/lease", {"runner"})
def lease(handler, body, runner, groups):
    error = require_keys(
        body,
        {"providers", "review_providers", "projects", "arch", "tags",
         "opt_in_tags", "roles", "health"},
        {"providers"},
    )
    if error:
        handler._reply(400, {"error": error})
        return
    if "projects" in body:
        projects = body["projects"]
        if not isinstance(projects, dict):
            handler._reply(400, {"error": "projects must be an object"})
            return
    else:
        projects = None
    meta = {
        k: body[k]
        for k in ("arch", "tags", "opt_in_tags", "roles", "health")
        if k in body
    }
    store = handler.server.store
    lease_seconds = handler.server.lease_seconds
    # A runner may be able to review on a provider it cannot work on (claude is
    # the critic only), so the review candidate list travels separately. A list
    # that is missing (an older runner) means "the same providers", and an empty
    # one means "this runner cannot do that half" -- which is how a review-only
    # machine leases reviews and nothing else.
    work_providers = body["providers"]
    review_providers = body.get("review_providers", work_providers)
    for name, value in (("providers", work_providers),
                        ("review_providers", review_providers)):
        if not isinstance(value, list) or not all(
                isinstance(item, str) and item for item in value):
            handler._reply(400, {"error": "%s must be a list of names" % name})
            return
    if not work_providers and not review_providers:
        handler._reply(400, {"error": "providers must be a non-empty list"})
        return
    # What this runner advertises is the union of both halves, whichever half
    # this call ends up leasing from: an idle work poll must never erase a
    # provider the runner can only review on (claude) from the online set.
    advertise = list(work_providers) + [name for name in review_providers
                                        if name not in work_providers]
    lease_dict = None
    if review_providers:
        lease_dict = store.lease_review(runner, review_providers,
                                        lease_seconds=lease_seconds,
                                        projects=projects, advertise=advertise,
                                        **meta)
    if lease_dict is None and work_providers:
        lease_dict = store.lease_work(runner, work_providers,
                                      lease_seconds=lease_seconds, projects=projects,
                                      advertise=advertise, **meta)
    pending_deletions = store.pending_deletions_for_runner(runner)
    extra_headers = {"X-Fleet-Pending-Deletions": "1"} if pending_deletions else None
    if lease_dict is None:
        handler._reply(204, headers=extra_headers)
    else:
        # The bytes of a patch or a commit pack travel as base64, and the
        # answer is built on a copy: what the store handed back is not ours to
        # change, and the notes below are read for this answer only.
        lease_dict = dict(lease_dict)
        if "patch" in lease_dict:
            lease_dict["patch_b64"] = base64.b64encode(lease_dict.pop("patch")).decode("ascii")
        if "commits" in lease_dict:
            lease_dict["commits_b64"] = base64.b64encode(
                lease_dict.pop("commits")).decode("ascii")
        # A work lease is the only kind that carries notes: the store calls it
        # "worker", and this also answers a store that spells it "work".
        if lease_dict.get("kind") in ("work", "worker"):
            notes_text = notes_for_lease(handler.server.notes_home,
                                         handler.server.notes_projects_doc(),
                                         lease_dict.get("project"))
            if notes_text:
                lease_dict["notes"] = notes_text
        handler._reply(200, lease_dict, headers=extra_headers)


@route("POST", "/v1/attempts/{id}/heartbeat", r"/v1/attempts/([^/]+)/heartbeat", {"runner"})
def heartbeat(handler, body, runner, groups):
    if body:
        handler._reply(400, {"error": "unknown keys"})
        return
    store = handler.server.store
    result = store.heartbeat(groups[0], runner,
                             lease_seconds=handler.server.lease_seconds)
    handler._reply(200, result)


@route("POST", "/v1/attempts/{id}/release", r"/v1/attempts/([^/]+)/release", {"runner"})
def release(handler, body, runner, groups):
    if body:
        handler._reply(400, {"error": "unknown keys"})
        return
    handler.server.store.release_attempt(groups[0], runner)
    handler._reply(200, {"ok": True})


@route("POST", "/v1/attempts/{id}/result", r"/v1/attempts/([^/]+)/result", {"runner"})
def result(handler, body, runner, groups):
    error = require_keys(body, {"exit_code", "patch_b64", "digest", "tree_id", "refused",
                                 "cancel_confirmed", "dropped_files", "report",
                                 "incomplete", "incomplete_reason"},
                         {"exit_code", "patch_b64", "digest", "tree_id"})
    if error:
        handler._reply(400, {"error": error})
        return
    exit_code = body["exit_code"]
    patch_b64 = body["patch_b64"]
    digest = body["digest"]
    tree_id = body["tree_id"]
    refused = body.get("refused")
    cancel_confirmed = body.get("cancel_confirmed", False)
    dropped_files = body.get("dropped_files", [])
    report = body.get("report")
    incomplete = body.get("incomplete", False)
    incomplete_reason = body.get("incomplete_reason", "")
    if report is not None and not isinstance(report, str):
        handler._reply(400, {"error": "report must be a string"})
        return
    if not isinstance(incomplete, bool):
        handler._reply(400, {"error": "incomplete must be a JSON boolean"})
        return
    if not isinstance(incomplete_reason, str):
        handler._reply(400, {"error": "incomplete_reason must be a string"})
        return
    if not isinstance(cancel_confirmed, bool):
        handler._reply(400, {"error": "cancel_confirmed must be a JSON boolean"})
        return
    if not isinstance(dropped_files, list) or not all(
        isinstance(item, str) for item in dropped_files
    ):
        handler._reply(400, {"error": "dropped_files must be a list of strings"})
        return
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        handler._reply(400, {"error": "exit_code must be an int"})
        return
    for name, value in (("patch_b64", patch_b64), ("digest", digest),
                        ("tree_id", tree_id)):
        if not isinstance(value, str):
            handler._reply(400, {"error": "%s must be a string" % name})
            return
    if refused is not None and not isinstance(refused, str):
        handler._reply(400, {"error": "refused must be a string"})
        return
    try:
        patch = base64.b64decode(patch_b64, validate=True)
    except (binascii.Error, ValueError):
        handler._reply(400, {"error": "invalid base64 patch"})
        return
    if base64.b64encode(patch).decode("ascii") != patch_b64:
        handler._reply(400, {"error": "invalid base64 patch"})
        return
    if not _SHA256_HEX.fullmatch(digest):
        handler._reply(400, {"error": "digest must be sha256 hex"})
        return
    if not hmac.compare_digest(digest, hashlib.sha256(patch).hexdigest()):
        handler._reply(400, {"error": "digest does not match the patch"})
        return
    status = handler.server.store.complete_work(groups[0], runner, exit_code,
                                                patch=patch, tree_id=tree_id,
                                                refused=refused,
                                                cancel_confirmed=cancel_confirmed,
                                                dropped_files=dropped_files,
                                                report=report,
                                                incomplete=incomplete,
                                                incomplete_reason=incomplete_reason)
    handler._reply(200, {"status": status})


@route("POST", "/v1/attempts/{id}/checkpoint", r"/v1/attempts/([^/]+)/checkpoint",
       {"runner"})
def checkpoint(handler, body, runner, groups):
    """Keep a run's unfinished work instead of losing it.

    A runner that has to stop -- a rate limit, a timeout, a lease about to
    lapse -- posts what it already produced here. The task goes back to the
    queue with that work attached, never to review as if it were finished.
    """
    error = require_keys(body, {"patch_b64", "digest", "tree_id", "report", "reason",
                                "exit_code", "dropped_files", "bench_until"})
    if error:
        handler._reply(400, {"error": error})
        return
    fields = checkpoint_body(body)
    bench_until = (deadline_number(body["bench_until"], "bench_until", positive=True)
                   if "bench_until" in body else None)
    result = handler.server.store.checkpoint_work(groups[0], runner,
                                                  bench_until=bench_until, **fields)
    handler._reply(200, result)


@route("POST", "/v1/attempts/{id}/review", r"/v1/attempts/([^/]+)/review", {"runner"})
def review(handler, body, runner, groups):
    error = require_keys(body, {"verdict", "reason", "tree_id", "digest", "cancel_confirmed"},
                         {"verdict", "reason", "tree_id", "digest"})
    if error:
        handler._reply(400, {"error": error})
        return
    verdict = body["verdict"]
    reason = body["reason"]
    tree_id = body["tree_id"]
    digest = body["digest"]
    cancel_confirmed = body.get("cancel_confirmed", False)
    if not isinstance(cancel_confirmed, bool):
        handler._reply(400, {"error": "cancel_confirmed must be a JSON boolean"})
        return
    for name, value in (("verdict", verdict), ("reason", reason),
                        ("tree_id", tree_id), ("digest", digest)):
        if not isinstance(value, str):
            handler._reply(400, {"error": "%s must be a string" % name})
            return
    status = handler.server.store.complete_review(groups[0], runner, verdict,
                                                  reason, tree_id, digest,
                                                  cancel_confirmed=cancel_confirmed)
    handler._reply(200, {"status": status})


@route("GET", "/v1/tasks/{id}/export", r"/v1/tasks/([^/]+)/export", {"submit"})
def export_task(handler, body, runner, groups):
    try:
        ref = urllib.parse.unquote(groups[0])
        exported = handler.server.store.export(ref)
    except UnknownTask:
        handler._reply(404, {"error": "unknown task"})
        return
    except ValueError:
        handler._reply(409, {"error": "task is not ready"})
        return
    exported = dict(exported)
    exported["patch_b64"] = base64.b64encode(exported.pop("patch")).decode("ascii")
    handler._reply(200, exported)


@route("POST", "/v1/attempts/{id}/limit", r"/v1/attempts/([^/]+)/limit", {"runner"})
def limit(handler, body, runner, groups):
    error = require_keys(body, {"until", "patch_b64", "digest", "tree_id", "report",
                                "reason", "exit_code", "dropped_files"}, {"until"})
    if error:
        handler._reply(400, {"error": error})
        return
    # A deadline in the past (or at the epoch) would bench nothing while
    # marking the attempt limited and handing the task back, so refuse it.
    until = deadline_number(body["until"], "until", positive=True)
    # ``bench_until`` is the checkpoint route's spelling of the deadline, so it
    # is a mistake here: silently ignoring it would bench nothing.
    fields = checkpoint_body(body)
    result = handler.server.store.report_limit(groups[0], runner, until, **fields)
    handler._reply(200, {"ok": True, **(result or {})})


@route("POST", "/v1/attempts/{id}/placement", r"/v1/attempts/([^/]+)/placement", {"runner"})
def placement(handler, body, runner, groups):
    error = require_keys(body, {"reason"}, {"reason"})
    if error:
        handler._reply(400, {"error": error})
        return
    if not isinstance(body["reason"], str):
        handler._reply(400, {"error": "reason must be a string"})
        return
    handler.server.store.report_placement_failure(groups[0], runner, body["reason"])
    handler._reply(200, {"ok": True})


_ACTION_SHAPES = {
    "pause_runner": {"action", "runner"},
    "resume_runner": {"action", "runner"},
    "requeue": {"action", "task_id"},
    "rereview": {"action", "task_id"},
    "cancel": {"action", "task_id"},
    "mark_applied": {"action", "task_id"},
    "set_priority": {"action", "task_id", "priority"},
    "update_queued_ai": {"action", "project", "ai"},
}


@route("POST", "/v1/actions", r"/v1/actions", {"submit", "actions"})
def actions(handler, body, runner, groups):
    action = body.get("action")
    if not isinstance(action, str) or action not in _ACTION_SHAPES:
        handler._reply(400, {"error": "unknown action"})
        return
    if set(body) != _ACTION_SHAPES[action]:
        handler._reply(400, {"error": "unknown keys"})
        return
    store = handler.server.store
    if action in ("pause_runner", "resume_runner"):
        name = body["runner"]
        if not isinstance(name, str):
            handler._reply(400, {"error": "runner must be a string"})
            return
        if action == "pause_runner":
            store.pause_runner(name)
        else:
            store.resume_runner(name)
    elif action in ("requeue", "rereview", "cancel", "mark_applied"):
        task_id = body["task_id"]
        if not isinstance(task_id, str):
            handler._reply(400, {"error": "task_id must be a string"})
            return
        task_id = store.resolve_task_id(task_id)
        if action == "requeue":
            store.requeue(task_id)
        elif action == "rereview":
            # Review only: the stored patch is reviewed again, the writer is
            # not asked to rewrite it.
            store.rereview(task_id)
        elif action == "mark_applied":
            # The patch landed in a repository: close the task. 404 for an
            # unknown id, 409 for a task that was not ready to apply.
            try:
                store.mark_applied(task_id)
            except UnknownTask:
                handler._reply(404, {"error": "unknown task"})
                return
            except ValueError as error:
                handler._reply(409, {"error": str(error)})
                return
        else:
            store.cancel(task_id)
    elif action == "set_priority":
        task_id = body["task_id"]
        priority = body["priority"]
        if not isinstance(task_id, str):
            handler._reply(400, {"error": "task_id must be a string"})
            return
        if not isinstance(priority, int) or isinstance(priority, bool):
            handler._reply(400, {"error": "priority must be an int"})
            return
        store.set_priority(task_id, priority)
    elif action == "update_queued_ai":
        project = body["project"]
        if not isinstance(project, str) or not project.strip():
            handler._reply(400, {"error": "project must be a non-empty string"})
            return
        updated = store.update_queued_ai(project=project.strip(), ai=body["ai"])
        handler._reply(200, {"ok": True, "updated": updated})
        return
    handler._reply(200, {"ok": True})


# -- CLI -------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="HTTP front of the shared fleet queue")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--home", required=True)
    parser.add_argument("--tokens", required=True)
    parser.add_argument("--lease-seconds", type=int, default=120)
    parser.add_argument("--client-timeout", type=float, default=30.0,
                        help="seconds a client may stall while sending its request")
    parser.add_argument("--request-deadline", type=float, default=60.0,
                        help="total seconds from accepting a connection to the end of "
                             "reading its request, on top of the per-read timeout")
    parser.add_argument("--upload-deadline", type=float, default=UPLOAD_REQUEST_DEADLINE,
                        help="total seconds for an authenticated upload (POST /v1/tasks "
                             "and /v1/attempts/<id>/result|review); never below "
                             "--request-deadline")
    parser.add_argument("--self-review", default="", metavar="P1,P2",
                        help="comma-separated providers allowed to review their own output")
    parser.add_argument("--require-known-project", action="store_true",
                        help="refuse tasks for projects neither registered nor served by any runner")
    parser.add_argument("--notes-home", default=None,
                        help="folder of the fleet notes handed to every work lease "
                             "($FLEET_NOTES_HOME, else ~/.fleet-cockpit); a "
                             "projects.json next to it maps a sub-repo to its project")
    args = parser.parse_args(argv)

    if args.client_timeout <= 0:
        fail("--client-timeout must be positive")
    if args.request_deadline <= 0:
        fail("--request-deadline must be positive")
    if args.upload_deadline <= 0:
        fail("--upload-deadline must be positive")
    self_review = [name.strip() for name in args.self_review.split(",") if name.strip()]
    for name in self_review:
        if not _RUNNER_NAME.fullmatch(name):
            fail("--self-review entries must be provider names")
    check_bind_host(args.host)

    token_entries = load_tokens(args.tokens)
    runner_policy = load_runner_policy(args.tokens)

    os.makedirs(args.home, exist_ok=True)
    try:
        store = QueueStore(
            os.path.join(args.home, "queue.db"),
            self_review=self_review,
            require_known_project=args.require_known_project,
            runner_policy=runner_policy,
        )
    except Exception as error:
        fail("cannot open queue store in %s: %s" % (args.home, error))

    server = QueueHTTPServer((args.host, args.port), Handler, store, token_entries,
                             args.lease_seconds, args.client_timeout,
                             args.request_deadline,
                             require_known_project=args.require_known_project,
                             upload_deadline=args.upload_deadline,
                             notes_home=args.notes_home)
    port = server.server_address[1]
    sys.stdout.write("listening on http://%s:%d\n" % (args.host, port))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
