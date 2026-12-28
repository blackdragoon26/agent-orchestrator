#!/usr/bin/env python3
"""Thin client for the shared fleet queue (queue_server.py, docs/shared-queue.md).

Fleet work is submitted over HTTP with the submit token. The token travels
only as "Authorization: Bearer" (never in a URL, query string, body or log),
through a urllib opener that ignores proxy environment variables and never
follows redirects — any 3xx is an error, so the header is never re-sent to
whatever host a Location header names. The token file must not be readable or
writable by group or others. Every request has a timeout, and every non-2xx
answer raises QueueError(status, message) whose text never contains the token.
A read-only request (GET, HEAD) that dies on a transport reset is retried a
couple of times; a request that changes state (POST) never is, so a reset can
never duplicate work.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

HTTP_TIMEOUT = 30
_SHA = re.compile(r"[0-9a-f]{40}")
# A polling burst can overflow the server's listen backlog, or catch a socket
# the server is closing; both arrive as a reset. Retrying is only safe for a
# method that changes nothing: GET and HEAD. POST (submit, lease, result,
# actions) is never retried, so a reset can never duplicate work.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
_RETRY_DELAYS = (0.05, 0.15)
_RESETS = (ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected)


class QueueError(Exception):
    """A failed queue call: HTTP status (0 when no response arrived) and a
    one-line message that never holds the token."""

    def __init__(self, status, message):
        self.status = status
        self.message = " ".join(str(message).split())
        super().__init__(self.status, self.message)

    def __str__(self):
        return "queue error %s: %s" % (self.status, self.message)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib's default handler would re-send the
    Authorization header to whatever host the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TransportReset(Exception):
    """A reset on the wire (not an HTTP answer): worth one more try when the
    request could not have changed anything server-side."""


def _load_token(path):
    """Refuse a token file that group or others can touch, before any HTTP."""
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
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError("cannot read token file %s: %s" % (path, error))
    if not token:
        raise ValueError("token file %s is empty" % path)
    return token


class QueueClient:
    """Talks to one queue_server.py. url is the base, e.g. http://10.x.y.z:8787;
    token_file holds the raw submit token and must be mode 0600-ish."""

    def __init__(self, url, token_file, timeout=HTTP_TIMEOUT):
        self.url = str(url).rstrip("/")
        self._timeout = timeout
        self._token = _load_token(token_file)
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def _clean(self, text):
        """One line, with the token redacted if anything ever echoes it."""
        text = " ".join(str(text).split())
        if self._token and self._token in text:
            text = text.replace(self._token, "<redacted>")
        return text

    def _request(self, method, path, body=None):
        headers = {"Authorization": "Bearer " + self._token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers=headers)
        delays = _RETRY_DELAYS if method in _IDEMPOTENT_METHODS else ()
        for attempt in range(len(delays) + 1):
            try:
                status, raw = self._open(req)
                break
            except _TransportReset as error:
                # A reset before any byte of an answer: retry a GET/HEAD a
                # couple of times, and give up the same way any other
                # transport failure does -- QueueError(0, ...), no token.
                if attempt >= len(delays):
                    raise QueueError(0, self._clean("cannot reach the queue at %s: %s"
                                                    % (self.url, error))) from None
                time.sleep(delays[attempt])
        doc = None
        if raw:
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                doc = None
        if not 200 <= status < 300:
            message = None
            if isinstance(doc, dict) and isinstance(doc.get("error"), str):
                message = doc["error"]
            if message is None:
                # Never echo a raw body back: it could reflect request data.
                message = "HTTP %d" % status
            raise QueueError(status, self._clean(message))
        return doc

    def _open(self, req):
        """One round trip: (status, body). Every non-2xx answer, including
        every 3xx, comes back as a status -- redirects are never followed, so
        a 302 arrives here as an error. A transport reset raises
        _TransportReset (the caller decides about retrying); any other
        transport failure raises QueueError(0, ...) straight away."""
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as error:
            status = error.code
            try:
                raw = error.read()
            except Exception:
                raw = b""
            finally:
                try:
                    error.close()
                except Exception:
                    pass
            return status, raw
        except urllib.error.URLError as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, _RESETS):
                raise _TransportReset(reason) from None
            raise QueueError(0, self._clean("cannot reach the queue at %s: %s"
                                            % (self.url, reason))) from None
        except OSError as error:
            if isinstance(error, _RESETS):
                raise _TransportReset(error) from None
            raise QueueError(0, self._clean("cannot reach the queue at %s: %s"
                                            % (self.url, error))) from None

    def submit(self, task, short_name=None):
        """POST /v1/tasks with a queue task dict; returns the task id.

        ``short_name`` (the short human-readable task name, also spelled
        ``--title``) is stamped onto the task when it was passed here instead
        of in the dict; nothing is added when neither says one.
        """
        if short_name is not None:
            if not isinstance(task, dict):
                raise QueueError(0, self._clean("a task must be an object"))
            task = dict(task)
            task["short_name"] = " ".join(str(short_name).split())
        doc = self._request("POST", "/v1/tasks", task)
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), str):
            raise QueueError(0, self._clean("malformed answer from POST /v1/tasks"))
        return doc["id"]

    def submit_batch(self, tasks):
        """Submit tasks in order and return their ids. Stops at the first
        error and raises a QueueError naming the failing task id; a duplicate
        id inside the batch is refused the same way."""
        ids = []
        seen = set()
        for index, task in enumerate(tasks):
            task_id = task.get("id") if isinstance(task, dict) else None
            label = task_id if isinstance(task_id, str) and task_id else "task #%d" % (index + 1)
            if task_id is not None:
                if task_id in seen:
                    raise QueueError(0, self._clean("duplicate task id %r in batch (%s)"
                                                    % (task_id, label)))
                seen.add(task_id)
            try:
                ids.append(self.submit(task))
            except QueueError as error:
                raise QueueError(error.status,
                                 self._clean("%s: %s" % (label, error.message))) from None
        return ids

    def status(self, task_id=None):
        """GET /v1/tasks/<id> as a dict, or GET /v1/tasks as a list."""
        if task_id is None:
            return self._request("GET", "/v1/tasks")
        return self._request("GET", "/v1/tasks/" + urllib.parse.quote(str(task_id), safe=""))

    def checkpoint_attempt(self, attempt_id, *, patch=b"", digest="", tree_id="",
                           report="", reason="", exit_code=None, dropped_files=None,
                           bench_until=None):
        """POST /v1/attempts/<id>/checkpoint: keep a run's unfinished work.

        A run that has to stop -- a rate limit, a timeout, a lease about to
        lapse -- hands over what it already produced. The task goes back to the
        queue with that work attached instead of losing it. ``digest`` defaults
        to the sha256 of ``patch``; ``bench_until`` also benches the provider.
        """
        body = {}
        if patch:
            digest = digest or hashlib.sha256(patch).hexdigest()
            body["patch_b64"] = base64.b64encode(patch).decode("ascii")
            body["digest"] = digest
            body["tree_id"] = tree_id
        if report:
            body["report"] = report
        if reason:
            body["reason"] = reason
        if exit_code is not None:
            body["exit_code"] = exit_code
        if dropped_files is not None:
            body["dropped_files"] = list(dropped_files)
        if bench_until is not None:
            body["bench_until"] = bench_until
        return self._request(
            "POST",
            "/v1/attempts/" + urllib.parse.quote(str(attempt_id), safe="") + "/checkpoint",
            body,
        )

    def requeue(self, task_id):
        """POST /v1/actions {"action": "requeue", "task_id": ...}."""
        return self._request("POST", "/v1/actions", {"action": "requeue", "task_id": task_id})

    def rereview(self, task_id):
        """POST /v1/actions {"action": "rereview", "task_id": ...}: review the
        stored patch again without asking a worker to rewrite it."""
        return self._request("POST", "/v1/actions", {"action": "rereview", "task_id": task_id})

    def cancel(self, task_id):
        """POST /v1/actions {"action": "cancel", "task_id": ...}."""
        return self._request("POST", "/v1/actions", {"action": "cancel", "task_id": task_id})

    def mark_applied(self, task_id):
        """POST /v1/actions {"action": "mark_applied", "task_id": ...}: close a
        ready task whose patch was applied to its repository (idempotent)."""
        return self._request("POST", "/v1/actions",
                             {"action": "mark_applied", "task_id": task_id})

    def add_project(self, name, url):
        """POST /v1/projects {"name", "url"} -> {"name", "url"}."""
        doc = self._request("POST", "/v1/projects", {"name": name, "url": url})
        if (not isinstance(doc, dict) or not isinstance(doc.get("name"), str)
                or not isinstance(doc.get("url"), str)):
            raise QueueError(0, self._clean("malformed answer from POST /v1/projects"))
        return doc

    def list_projects(self):
        """GET /v1/projects -> list of {"name", "url"} dicts."""
        doc = self._request("GET", "/v1/projects")
        if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
            raise QueueError(0, self._clean("malformed answer from GET /v1/projects"))
        return doc["projects"]

    def list_project_deletions(self):
        """GET /v1/projects/deletions -> list of project deletion dicts."""
        doc = self._request("GET", "/v1/projects/deletions")
        if not isinstance(doc, dict) or not isinstance(doc.get("deletions"), list):
            raise QueueError(0, self._clean("malformed answer from GET /v1/projects/deletions"))
        return doc["deletions"]

    def list_runners(self):
        """GET /v1/runners -> list of runner status dicts."""
        doc = self._request("GET", "/v1/runners")
        if not isinstance(doc, list):
            raise QueueError(0, self._clean("malformed answer from GET /v1/runners"))
        return doc

    def benches(self):
        """GET /v1/benches -> ``{provider: bench_until}`` (float epoch seconds).

        An older queue server has no such route and answers 404; one that omits
        the key says nothing either way. Both read as "no bench known" instead
        of failing the caller's refresh.
        """
        try:
            doc = self._request("GET", "/v1/benches")
        except QueueError as error:
            if error.status == 404:
                return {}
            raise
        if not isinstance(doc, dict):
            raise QueueError(0, self._clean("malformed answer from GET /v1/benches"))
        benches = doc.get("benches")
        return dict(benches) if isinstance(benches, dict) else {}


def _load_projects(projects_file):
    """The runner's --projects format: {"projects": [{"name", "path"}]}.
    "~" expands and a relative path resolves against the projects file's
    folder; values become real paths so a symlinked repo still matches."""
    file_path = os.path.abspath(os.path.expanduser(str(projects_file)))
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as error:
        raise ValueError("cannot load projects file %s: %s" % (projects_file, error))
    base_dir = os.path.dirname(file_path)
    projects = {}
    if isinstance(doc, dict):
        for entry in doc.get("projects") or []:
            if (isinstance(entry, dict) and isinstance(entry.get("name"), str)
                    and isinstance(entry.get("path"), str)):
                path = os.path.expanduser(entry["path"])
                if not os.path.isabs(path):
                    path = os.path.join(base_dir, path)
                projects[entry["name"]] = os.path.realpath(path)
    return projects


def _git_head(repo):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, env=env)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ValueError("cannot resolve HEAD in repo %s: %s" % (repo, detail))
    sha = proc.stdout.decode("utf-8", "replace").strip()
    if not _SHA.fullmatch(sha):
        raise ValueError("git rev-parse HEAD in %s gave %r" % (repo, sha))
    return sha


def task_from_fleet(line, repo, projects_file):
    """Map one fleet.py jsonl task object to a queue task.

    `line` is a raw jsonl line (or an already-parsed object) with the fields
    cmd_submit_batch in fleet.py accepts — required `task`, optional `id`,
    `paths`, `acceptance`, `work_limit` — plus `priority`, `writer`,
    `require_arch`, `require_tags` and `short_name` (the short human-readable
    task name, also spelled `title`). `repo` is the task's repository:
    project is the name whose path in projects_file equals the repo's real path
    (never guessed; an unknown repo raises ValueError) and base_sha is
    git rev-parse HEAD of the repo. id, task, acceptance, paths, priority,
    work_limit, writer, require_arch, require_tags and short_name are copied
    when present and not None.
    """
    if isinstance(line, (str, bytes)):
        try:
            obj = json.loads(line)
        except ValueError as error:
            raise ValueError("task line is not valid JSON: %s" % error)
    else:
        obj = line
    if not isinstance(obj, dict):
        raise ValueError("a fleet task must be a JSON object")
    task_text = obj.get("task")
    if not isinstance(task_text, str) or not task_text:
        raise ValueError("a fleet task needs a non-empty 'task' string")
    repo_real = os.path.realpath(os.path.expanduser(str(repo)))
    project = None
    for name, path in _load_projects(projects_file).items():
        if path == repo_real:
            project = name
            break
    if project is None:
        raise ValueError("unknown repo %s: no project in %s has that path"
                         % (repo, projects_file))
    queue_task = {"project": project, "base_sha": _git_head(repo_real), "task": task_text}
    for key in ("id", "acceptance", "paths", "priority",
                "work_limit", "writer", "require_arch", "require_tags",
                "require_machine", "mode", "source_conversation",
                "short_name"):
        if key in obj and obj[key] is not None:
            queue_task[key] = obj[key]
    # ``title`` is the other spelling of the same field.
    if "short_name" not in queue_task and obj.get("title") is not None:
        queue_task["short_name"] = obj["title"]
    return queue_task
