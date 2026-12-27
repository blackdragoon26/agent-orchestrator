#!/usr/bin/env python3
"""Phone alerts through ntfy when a shared-queue task becomes ready, escalated or rejected.

Usage::

    python3 queue_notify.py --home DIR --url-file PATH --state PATH \
        [--interval SECONDS] [--once] [--notify-existing]
    python3 queue_notify.py --new-url-file PATH
"""

import argparse
import base64
import inspect
import ipaddress
import json
import math
import os
import re
import secrets
import select
import signal
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from queue_snapshot import _read_only_uri

DEFAULT_INTERVAL = 20.0
HTTP_TIMEOUT = 10
DB_TIMEOUT = 1.0
MAX_SEND_TRIES = 3
# Same window the queue server uses to call a runner online.
RUNNER_ONLINE_SEC = 120.0
_GPU_TAG = "gpu"
_GPU_TRY = "gpu_needed"
NOTIFY_STATUSES = frozenset({"ready", "escalated", "rejected"})
_LOCAL_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost"})
# Plain http is only acceptable where the transport is already private: loopback
# (above) or the Tailscale CGNAT range, which is a WireGuard tunnel. A public
# host still needs https.
_TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")
_SAFE_FIELD_RE = re.compile(r"[^A-Za-z0-9._-]", re.ASCII)


class UrlFileError(Exception):
    """Raised when creating or loading the ntfy URL file fails."""


def _one_line(value):
    return " ".join(str(value).split())


def sanitize_field(value):
    """Replace any char outside [A-Za-z0-9._-] with '_' and cut to 64 chars."""
    return _SAFE_FIELD_RE.sub("_", str(value))[:64]


def create_url_file(path):
    """Create PATH exclusively with mode 0600 and a fresh random ntfy topic URL."""
    label = _one_line(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise UrlFileError(f"url file {label}: already exists") from None
    except OSError:
        raise UrlFileError(f"url file {label}: cannot create") from None
    try:
        os.fchmod(fd, 0o600)
        url = f"https://ntfy.sh/fleet-{secrets.token_hex(24)}\n"
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(url.encode("utf-8"))
            fh.flush()
    except OSError:
        raise UrlFileError(f"url file {label}: write failed") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def load_url_file(path):
    """Validate and read the ntfy URL from PATH without ever exposing its content."""
    label = _one_line(path)
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        raise UrlFileError(f"url file {label}: missing") from None
    except OSError:
        raise UrlFileError(f"url file {label}: unreadable") from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UrlFileError(f"url file {label}: not a regular file")
        if stat.S_IMODE(st.st_mode) & 0o077 != 0:
            raise UrlFileError(f"url file {label}: permissions too open")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read()
    except UrlFileError:
        raise
    except OSError:
        raise UrlFileError(f"url file {label}: unreadable") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise UrlFileError(f"url file {label}: invalid encoding") from None

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise UrlFileError(f"url file {label}: empty")
    if len(lines) > 1:
        raise UrlFileError(f"url file {label}: multiple lines")

    url = lines[0]
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise UrlFileError(f"url file {label}: invalid url")

    parsed = urllib.parse.urlsplit(url)
    try:
        _ = parsed.port
    except ValueError:
        raise UrlFileError(f"url file {label}: invalid url") from None

    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if not host:
        raise UrlFileError(f"url file {label}: invalid url")
    if scheme == "https":
        return url
    if scheme == "http" and (host in _LOCAL_HTTP_HOSTS or _is_tailnet(host)):
        return url
    raise UrlFileError(f"url file {label}: must use https")


def _is_tailnet(host):
    """True when host is a Tailscale address (CGNAT range) - a private tunnel."""
    try:
        return ipaddress.ip_address(str(host)) in _TAILNET_NET
    except ValueError:
        return False


_SECRET_RE = re.compile(
    r"\bBearer\s+\S+|\b(?:sk-|gh[pousr]_|ntfy[_.:-])[-_A-Za-z0-9:.]{6,}|"
    r"https?://\S+|\b[0-9a-fA-F]{24,}\b|/(?:home|etc|var|tmp|root|mnt|usr)/\S*"
)


def sanitize_label(value, max_len=80):
    """Single-line printable human label for notifications (redacts tokens/URLs/paths)."""
    cleaned = _SECRET_RE.sub("", str(value or ""))
    text = " ".join(cleaned.split())
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    return text[:max_len].strip()


def read_tasks(home, timeout=DB_TIMEOUT):
    """Read (id, project, status, short_name) for all tasks from home/queue.db read-only."""
    db_path = os.path.join(os.fspath(home), "queue.db")
    if not os.path.isfile(db_path):
        raise FileNotFoundError("queue.db not found")
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True, timeout=timeout)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "short_name" in cols:
            rows = conn.execute(
                "SELECT id, project, status, short_name FROM tasks ORDER BY id"
            ).fetchall()
            return [
                (str(task_id), str(project), str(status), str(short_name or ""))
                for task_id, project, status, short_name in rows
            ]
        rows = conn.execute(
            "SELECT id, project, status FROM tasks ORDER BY id"
        ).fetchall()
        return [(str(task_id), str(project), str(status), "") for task_id, project, status in rows]
    finally:
        conn.close()


def _parse_json_list(raw):
    """Decode a JSON list column (tags/opt_in_tags/providers) into strings."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(item) for item in raw]
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return [item.strip() for item in str(raw).split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _has_gpu_tag(raw):
    return any(tag.casefold() == _GPU_TAG for tag in _parse_json_list(raw))


def read_gpu_waiting_state(home, timeout=DB_TIMEOUT, now=None):
    """Read (gpu_runner_online, {task_id: needs_gpu}) from home/queue.db read-only.

    A runner counts as an online GPU runner when it carries the "gpu" tag and
    reported in within RUNNER_ONLINE_SEC. Legacy databases without the
    ``runners`` or ``require_tags`` columns simply report nothing.
    """
    now = time.time() if now is None else float(now)
    db_path = os.path.join(os.fspath(home), "queue.db")
    if not os.path.isfile(db_path):
        raise FileNotFoundError("queue.db not found")
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True, timeout=timeout)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        gpu_online = False
        if "runners" in tables:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(runners)").fetchall()}
            wanted = [
                name
                for name in ("last_seen", "tags", "opt_in_tags", "providers")
                if name in cols
            ]
            if "last_seen" in cols and len(wanted) > 1:
                for row in conn.execute(
                    "SELECT %s FROM runners" % ", ".join(wanted)
                ).fetchall():
                    record = dict(zip(wanted, row))
                    try:
                        last_seen = float(record.get("last_seen"))
                    except (TypeError, ValueError):
                        continue
                    if (now - last_seen) > RUNNER_ONLINE_SEC:
                        continue
                    if any(
                        _has_gpu_tag(record.get(name))
                        for name in ("tags", "opt_in_tags", "providers")
                    ):
                        gpu_online = True
                        break

        needs_gpu = {}
        if "tasks" in tables:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "require_tags" in cols:
                for task_id, raw in conn.execute(
                    "SELECT id, require_tags FROM tasks ORDER BY id"
                ).fetchall():
                    needs_gpu[str(task_id)] = _has_gpu_tag(raw)
            else:
                for (task_id,) in conn.execute("SELECT id FROM tasks ORDER BY id").fetchall():
                    needs_gpu[str(task_id)] = False
        return gpu_online, needs_gpu
    finally:
        conn.close()


def _parse_gpu_notified(raw):
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, (list, tuple)):
        return {str(k): True for k in raw}
    return {}


def _load_full_state(path):
    """Load (sent, gpu_notified) from PATH, or return None if PATH does not exist."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sent"), dict):
        raise ValueError("invalid state format")
    sent = {str(k): str(v) for k, v in data["sent"].items()}
    return sent, _parse_gpu_notified(data.get("gpu_notified"))


def load_state(path):
    """Load recorded task statuses from PATH, or return None if PATH does not exist."""
    loaded = _load_full_state(path)
    return None if loaded is None else loaded[0]


def load_gpu_notified(path):
    """Load the task ids already alerted about a missing GPU runner from PATH."""
    loaded = _load_full_state(path)
    return {} if loaded is None else loaded[1]


def save_state(path, sent, gpu_notified=None):
    """Write state JSON atomically in the same directory with mode 0600."""
    abs_path = os.path.abspath(os.fspath(path))
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    document = {"sent": sent}
    if gpu_notified:
        document["gpu_notified"] = gpu_notified
    payload = (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=".queue_notify.", suffix=".tmp", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_notification(task_id, project, status, short_name=None):
    """Build (body_bytes, headers_dict) for a task notification.

    Shows the human short name when present (no weird IDs on the phone), and
    falls back to the sanitized task_id for legacy tasks with no short name.
    """
    safe_id = sanitize_field(task_id)
    safe_project = sanitize_field(project)
    label = sanitize_label(short_name) if short_name else ""
    if label:
        if label.casefold().startswith(f"{safe_project.casefold()}:"):
            body = f"{label} — {status}"
        else:
            body = f"{label} ({safe_project}) — {status}"
    else:
        body = f"{safe_id} {status} ({safe_project})"
        if status == "ready":
            body = f"{body} - fleet apply {safe_id}"
    headers = {
        "Title": f"fleet {status}",
        "Tags": "white_check_mark" if status == "ready" else "warning",
    }
    if status in ("escalated", "rejected"):
        headers["Priority"] = "high"
    return body.encode("utf-8"), headers


def build_gpu_needed_notification(task_id, project, short_name=None):
    """Build (body_bytes, headers_dict) for a queued GPU job with no GPU runner up."""
    safe_project = sanitize_field(project)
    body = f"{safe_project} needs the GPU, please turn on the icon"
    headers = {"Title": "fleet gpu needed", "Tags": "computer", "Priority": "default"}
    return body.encode("utf-8"), headers


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects without ever contacting the target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _split_login(url):
    """(url without user:password@, Authorization value or ""). urllib takes a
    login left in the url for part of the host name and never connects."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is None:
        return url, ""
    pair = "%s:%s" % (urllib.parse.unquote(parts.username),
                      urllib.parse.unquote(parts.password or ""))
    bare = parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()
    return bare, "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")


def send_notification(url, task_id, project, status, timeout=HTTP_TIMEOUT,
                      short_name=None):
    """POST one notification to URL. Returns (ok, status_or_error_class)."""
    body, headers = build_notification(task_id, project, status, short_name=short_name)
    return _post(url, body, headers, timeout)


def send_gpu_needed_notification(url, task_id, project, timeout=HTTP_TIMEOUT,
                                 short_name=None):
    """POST the one-time "a queued GPU job needs the GPU" alert. Returns (ok, detail)."""
    body, headers = build_gpu_needed_notification(task_id, project, short_name=short_name)
    return _post(url, body, headers, timeout)


def _post(url, body, headers, timeout=HTTP_TIMEOUT):
    """POST body/headers to URL without proxies or redirects. Returns (ok, detail)."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )
    try:
        url, login = _split_login(url)
        if login:
            headers["Authorization"] = login
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None)
            if code is None:
                code = resp.getcode()
            resp.read(65536)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        return False, str(code)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, BaseException):
            return False, type(reason).__name__
        return False, type(exc).__name__
    except Exception as exc:
        return False, type(exc).__name__

    if isinstance(code, int) and 200 <= code < 300:
        return True, str(code)
    return False, str(code)


def _clear_tries(tries, task_id, keep_status=None):
    for key in [k for k in tries if k[0] == task_id and k[1] != keep_status]:
        del tries[key]


def _accepts_keyword(fn, name):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def run_cycle(
    home,
    url,
    state_path,
    *,
    notify_existing=False,
    tries=None,
    err=None,
    send_fn=send_notification,
    db_timeout=DB_TIMEOUT,
    now=None,
    send_gpu_fn=send_gpu_needed_notification,
    gpu_tries=None,
):
    """Run one poll-and-notify cycle. Returns True if DB read and all sends succeeded."""
    err = err if err is not None else sys.stderr
    if tries is None:
        tries = {}
    if gpu_tries is None:
        gpu_tries = {}
    now = time.time() if now is None else float(now)

    try:
        tasks = read_tasks(home, timeout=db_timeout)
    except (OSError, sqlite3.Error) as exc:
        err.write(f"queue db error: {_one_line(exc)}\n")
        err.flush()
        return False

    try:
        gpu_online, needs_gpu = read_gpu_waiting_state(home, timeout=db_timeout, now=now)
    except (OSError, sqlite3.Error) as exc:
        err.write(f"queue db error: {_one_line(exc)}\n")
        err.flush()
        return False

    try:
        loaded = _load_full_state(state_path)
    except (OSError, ValueError) as exc:
        err.write(f"state file error: {_one_line(exc)}\n")
        err.flush()
        return False

    if loaded is None:
        sent, gpu_notified = None, {}
    else:
        sent, gpu_notified = loaded

    if sent is None and not notify_existing:
        sent = {row[0]: row[2] for row in tasks}
        # A fresh daemon must not alert about GPU jobs it never saw queued.
        gpu_notified = {
            row[0]: now
            for row in tasks
            if row[2] == "queued" and needs_gpu.get(row[0])
        }
        tries.clear()
        gpu_tries.clear()
        try:
            save_state(state_path, sent, gpu_notified)
        except OSError as exc:
            err.write(f"state file error: {_one_line(exc)}\n")
            err.flush()
            return False
        return True

    state_missing = sent is None
    if state_missing:
        sent = {}
    dirty = state_missing
    had_failure = False

    current_ids = {row[0] for row in tasks}
    for key in [k for k in tries if k[0] not in current_ids]:
        del tries[key]
    for key in [k for k in gpu_tries if k not in current_ids]:
        del gpu_tries[key]

    accepts_short_name = _accepts_keyword(send_fn, "short_name")
    gpu_accepts_short_name = _accepts_keyword(send_gpu_fn, "short_name")

    for row in tasks:
        task_id, project, status = row[0], row[1], row[2]
        short_name = row[3] if len(row) > 3 else ""
        prev = sent.get(task_id)
        if prev == status:
            _clear_tries(tries, task_id)
            continue

        if status not in NOTIFY_STATUSES:
            _clear_tries(tries, task_id)
            sent[task_id] = status
            dirty = True
            continue

        _clear_tries(tries, task_id, keep_status=status)
        safe_id = sanitize_field(task_id)
        if accepts_short_name:
            ok, detail = send_fn(url, task_id, project, status, short_name=short_name)
        else:
            ok, detail = send_fn(url, task_id, project, status)
        if ok:
            _clear_tries(tries, task_id)
            sent[task_id] = status
            try:
                save_state(state_path, sent, gpu_notified)
            except OSError as exc:
                err.write(f"state file error: {_one_line(exc)}\n")
                err.flush()
                return False
            dirty = False
            err.write(f"sent {safe_id} {status}\n")
            err.flush()
        else:
            had_failure = True
            key = (task_id, status)
            count = tries.get(key, 0) + 1
            tries[key] = count
            err.write(f"send failed: {safe_id} {status} {detail}\n")
            err.flush()
            if count >= MAX_SEND_TRIES:
                _clear_tries(tries, task_id)
                sent[task_id] = status
                try:
                    save_state(state_path, sent, gpu_notified)
                except OSError as exc:
                    err.write(f"state file error: {_one_line(exc)}\n")
                    err.flush()
                    return False
                dirty = False
                err.write(f"gave up: {safe_id} {status}\n")
                err.flush()

    waiting = [row for row in tasks if row[2] == "queued" and needs_gpu.get(row[0])]
    waiting_ids = {row[0] for row in waiting}
    for key in [k for k in gpu_tries if k not in waiting_ids]:
        del gpu_tries[key]

    for row in waiting:
        task_id, project = row[0], row[1]
        short_name = row[3] if len(row) > 3 else ""
        if task_id in gpu_notified:
            gpu_tries.pop(task_id, None)
            continue
        # A GPU runner is up: stay quiet, and stay unrecorded so the alert can
        # still fire once if that runner goes away before taking the job.
        if gpu_online:
            gpu_tries.pop(task_id, None)
            continue

        safe_id = sanitize_field(task_id)
        if gpu_accepts_short_name:
            ok, detail = send_gpu_fn(url, task_id, project, short_name=short_name)
        else:
            ok, detail = send_gpu_fn(url, task_id, project)
        if ok:
            gpu_notified[task_id] = now
            gpu_tries.pop(task_id, None)
            try:
                save_state(state_path, sent, gpu_notified)
            except OSError as exc:
                err.write(f"state file error: {_one_line(exc)}\n")
                err.flush()
                return False
            dirty = False
            err.write(f"sent {safe_id} {_GPU_TRY}\n")
            err.flush()
        else:
            had_failure = True
            count = gpu_tries.get(task_id, 0) + 1
            gpu_tries[task_id] = count
            err.write(f"send failed: {safe_id} {_GPU_TRY} {detail}\n")
            err.flush()
            if count >= MAX_SEND_TRIES:
                gpu_notified[task_id] = now
                gpu_tries.pop(task_id, None)
                try:
                    save_state(state_path, sent, gpu_notified)
                except OSError as exc:
                    err.write(f"state file error: {_one_line(exc)}\n")
                    err.flush()
                    return False
                dirty = False
                err.write(f"gave up: {safe_id} {_GPU_TRY}\n")
                err.flush()

    if dirty:
        try:
            save_state(state_path, sent, gpu_notified)
        except OSError as exc:
            err.write(f"state file error: {_one_line(exc)}\n")
            err.flush()
            return False

    return not had_failure


def run_loop(
    home,
    url,
    state_path,
    *,
    interval=DEFAULT_INTERVAL,
    notify_existing=False,
    err=None,
    send_fn=send_notification,
    send_gpu_fn=send_gpu_needed_notification,
    sleep_fn=None,
    db_timeout=DB_TIMEOUT,
):
    """Poll forever, sleeping interval between cycles; exit 0 after current cycle on SIGTERM."""
    err = err if err is not None else sys.stderr
    tries = {}
    gpu_tries = {}
    stop = {"flag": False}
    wake_r = wake_w = -1
    prev_handler = None
    installed_signal = False

    if sleep_fn is None:
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)

    def _handle_sigterm(_signum, _frame):
        stop["flag"] = True
        if wake_w >= 0:
            try:
                os.write(wake_w, b"x")
            except OSError:
                pass

    def _interruptible_sleep(seconds):
        if seconds <= 0:
            return
        deadline = time.monotonic() + seconds
        while not stop["flag"]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                ready, _, _ = select.select([wake_r], [], [], remaining)
            except InterruptedError:
                continue
            if ready:
                try:
                    os.read(wake_r, 64)
                except OSError:
                    pass
                return

    if threading.current_thread() is threading.main_thread():
        prev_handler = signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_signal = True

    try:
        while True:
            run_cycle(
                home,
                url,
                state_path,
                notify_existing=notify_existing,
                tries=tries,
                err=err,
                send_fn=send_fn,
                send_gpu_fn=send_gpu_fn,
                db_timeout=db_timeout,
                gpu_tries=gpu_tries,
            )
            if stop["flag"]:
                return 0
            if sleep_fn is not None:
                sleep_fn(interval)
            else:
                _interruptible_sleep(interval)
            if stop["flag"]:
                return 0
    finally:
        if installed_signal:
            signal.signal(signal.SIGTERM, prev_handler)
        for fd in (wake_r, wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="queue_notify.py",
        description="Send ntfy phone alerts when shared-queue tasks become ready, escalated or rejected.",
    )
    parser.add_argument("--new-url-file", help="create a new 0600 ntfy URL file and exit")
    parser.add_argument("--home", help="directory holding queue.db")
    parser.add_argument("--url-file", help="path to 0600 file containing the ntfy URL")
    parser.add_argument("--state", help="path to JSON state file")
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help="seconds between polling cycles (default 20)",
    )
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument(
        "--notify-existing",
        action="store_true",
        help="on first start without a state file, notify existing ready/escalated/rejected tasks",
    )
    return parser


def main(argv=None, *, out=None, err=None, send_fn=send_notification,
         send_gpu_fn=send_gpu_needed_notification, sleep_fn=None):
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.new_url_file is not None:
        if (
            args.home is not None
            or args.url_file is not None
            or args.state is not None
            or args.once
            or args.notify_existing
        ):
            parser.error("--new-url-file cannot be combined with polling options")
        try:
            create_url_file(args.new_url_file)
        except UrlFileError as exc:
            err.write(f"{_one_line(exc)}\n")
            err.flush()
            return 2
        out.write(f"wrote {args.new_url_file}\n")
        out.flush()
        return 0

    missing = [
        flag
        for flag, val in (
            ("--home", args.home),
            ("--url-file", args.url_file),
            ("--state", args.state),
        )
        if val is None
    ]
    if missing:
        parser.error("missing required argument(s): " + ", ".join(missing))

    if not math.isfinite(args.interval) or args.interval < 0:
        parser.error("--interval must be a finite non-negative number")

    try:
        url = load_url_file(args.url_file)
    except UrlFileError as exc:
        err.write(f"{_one_line(exc)}\n")
        err.flush()
        return 2

    if args.once:
        ok = run_cycle(
            args.home,
            url,
            args.state,
            notify_existing=args.notify_existing,
            err=err,
            send_fn=send_fn,
            send_gpu_fn=send_gpu_fn,
        )
        return 0 if ok else 1

    return run_loop(
        args.home,
        url,
        args.state,
        interval=args.interval,
        notify_existing=args.notify_existing,
        err=err,
        send_fn=send_fn,
        send_gpu_fn=send_gpu_fn,
        sleep_fn=sleep_fn,
    )


if __name__ == "__main__":
    sys.exit(main())
