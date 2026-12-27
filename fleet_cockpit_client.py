#!/usr/bin/env python3
"""Client for the cockpit server (cockpit_server.py, docs/cockpit.md) — the
module the fleet TUI imports.

Cockpit traffic is authenticated with the bearer token only: it travels as
"Authorization: Bearer" (never in a URL, query string, body or log) through a
urllib opener that ignores proxy environment variables and never follows
redirects — any 3xx is an error, so the header is never re-sent to whatever
host a Location header names. The token file must not be readable or writable
by group or others. Every request has a timeout, and every non-2xx answer
raises CockpitError(status, message) whose text never contains the token.
Stdlib only.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request

HTTP_TIMEOUT = 30
# A turn runs a whole Vibe session on the server, so it must outlive the
# server's --turn-timeout (300 s by default) rather than the HTTP default.
TURN_TIMEOUT = 320


class CockpitError(Exception):
    """A failed cockpit call: HTTP status (0 when no response arrived) and a
    one-line message that never holds the token.

    ``doc`` is the parsed error body when the server sent one, so a caller can
    read extra keys the answer carries — a 409 busy names the live ``turn``."""

    def __init__(self, status, message, doc=None):
        self.status = status
        self.message = " ".join(str(message).split())
        self.doc = doc if isinstance(doc, dict) else None
        super().__init__(self.status, self.message)

    def payload(self, key, default=None):
        """One key of the error body (```turn`` on a 409 busy), or default."""
        if not self.doc:
            return default
        return self.doc.get(key, default)

    def __str__(self):
        return "cockpit error %s: %s" % (self.status, self.message)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib's default handler would re-send the
    Authorization header to whatever host the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _load_token(path):
    """Refuse a token file that group or others can touch, before any HTTP.
    "~" expands; the content is stripped and must not be empty."""
    expanded = os.path.expanduser(str(path))
    try:
        mode = os.stat(expanded).st_mode
    except OSError as error:
        raise ValueError("cannot stat token file %s: %s" % (path, error.strerror))
    if mode & 0o077:
        raise ValueError("token file %s must not be readable or writable by group or others"
                         % path)
    try:
        with open(expanded, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError("cannot read token file %s: %s" % (path, error))
    if not token:
        raise ValueError("token file %s is empty" % path)
    return token


class CockpitClient:
    """Talks to one cockpit_server.py. url is the base, e.g.
    http://100.64.0.1:8788; token_file holds the raw chat/actions token and
    must be mode 0600-ish."""

    def __init__(self, url, token_file, timeout=HTTP_TIMEOUT, turn_timeout=TURN_TIMEOUT):
        self.url = str(url).rstrip("/")
        self._timeout = timeout
        self._turn_timeout = turn_timeout
        self._token = _load_token(token_file)
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def _clean(self, text):
        """One line, with the token redacted if anything ever echoes it."""
        text = " ".join(str(text).split())
        if self._token and self._token in text:
            text = text.replace(self._token, "<redacted>")
        return text

    def _request(self, method, path, body=None, timeout=None):
        headers = {"Authorization": "Bearer " + self._token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers=headers)
        try:
            with self._opener.open(req, timeout=self._timeout if timeout is None
                                   else timeout) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as error:
            # Every non-2xx answer, including every 3xx: redirects are never
            # followed, so a 302 arrives here as an error.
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
        except urllib.error.URLError as error:
            raise CockpitError(0, self._clean("cannot reach the cockpit at %s: %s"
                                              % (self.url, getattr(error, "reason", error)))) from None
        except OSError as error:
            raise CockpitError(0, self._clean("cannot reach the cockpit at %s: %s"
                                              % (self.url, error))) from None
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
            raise CockpitError(status, self._clean(message), doc)
        return doc

    def _project(self, doc, what):
        if (not isinstance(doc, dict) or not isinstance(doc.get("project"), dict)):
            raise CockpitError(0, self._clean("malformed answer from %s" % what))
        return doc["project"]

    def _list(self, doc, key, what):
        if not isinstance(doc, dict) or not isinstance(doc.get(key), list):
            raise CockpitError(0, self._clean("malformed answer from %s" % what))
        return doc[key]

    # -- endpoints ----------------------------------------------------------

    def health(self):
        """GET /v1/health -> {"ok": True, "version": 1}."""
        return self._request("GET", "/v1/health")

    def list_projects(self):
        """GET /v1/projects -> [project, ...]."""
        return self._list(self._request("GET", "/v1/projects"), "projects",
                          "GET /v1/projects")

    def create_project(self, name, urls=None):
        """POST /v1/projects {"name", "url"} -> project dict.

        ``urls`` is one https url, a list of them (a project holding several
        repositories) or None (a local project: a folder with a README). The
        server rejects a bad name (400, including the reserved ``all``), an url
        outside the allowed prefixes (400) and a conflicting name (409) as
        CockpitError.
        """
        return self._project(self._request("POST", "/v1/projects",
                                           {"name": name, "url": urls}),
                             "POST /v1/projects")

    def add_project(self, name, url=None):
        """Alias of create_project, kept for existing callers."""
        return self.create_project(name, url)

    def add_project_repo(self, project, url):
        """POST /v1/projects/{project}/repos {"url"} -> {"project", "repo",
        "registered"}.

        Clones one more repository into an existing project, registers it on
        the queue under its own name and binds it to the project. The project's
        folder on the server is new; an url the project already holds is
        answered with that repository and no second clone.
        """
        return self._request("POST", "/v1/projects/%s/repos"
                             % urllib.parse.quote(str(project), safe=""),
                             {"url": url})

    def remove_project_repo(self, project, repo):
        """POST /v1/projects/{project}/repos/{repo}/remove -> project dict.

        Only the binding goes away: the repository's folder stays on disk, its
        unpushed commits included.
        """
        return self._project(self._request(
            "POST", "/v1/projects/%s/repos/%s/remove"
            % (urllib.parse.quote(str(project), safe=""),
               urllib.parse.quote(str(repo), safe="")), {}),
            "POST /v1/projects/{name}/repos/{repo}/remove")

    def preview_delete_project(self, project):
        """GET /v1/projects/{project}/delete-preview -> deletion preview dict."""
        return self._request(
            "GET",
            "/v1/projects/%s/delete-preview" % urllib.parse.quote(str(project), safe=""),
        )

    def delete_project(self, project, confirm):
        """POST /v1/projects/{project}/delete {"confirm": name} -> deletion result."""
        return self._request(
            "POST",
            "/v1/projects/%s/delete" % urllib.parse.quote(str(project), safe=""),
            {"confirm": str(confirm or "")},
        )

    def project_deletions(self):
        """GET /v1/projects/deletions -> list of project deletion tombstones."""
        doc = self._request("GET", "/v1/projects/deletions")
        if isinstance(doc, dict) and isinstance(doc.get("deletions"), list):
            return [item for item in doc["deletions"] if isinstance(item, dict)]
        return []

    def dismiss_project_deletion(self, deletion_id, machine, action="dismiss"):
        """POST /v1/projects/deletions/{id}/dismiss -> updated deletion dict.

        ``action="dismiss"`` marks a retired or offline machine as done;
        ``action="retry"`` retries local cockpit folder cleanup for a local error.
        """
        return self._request(
            "POST",
            "/v1/projects/deletions/%s/dismiss" % urllib.parse.quote(str(deletion_id), safe=""),
            {"machine": str(machine or ""), "action": str(action or "dismiss")},
        )

    def list_conversations(self, project=None):
        """GET /v1/conversations[?project=NAME] -> [conversation, ...]."""
        path = "/v1/conversations"
        if project is not None:
            path += "?" + urllib.parse.urlencode({"project": project})
        return self._list(self._request("GET", path), "conversations",
                          "GET /v1/conversations")

    def create_conversation(self, project, message=None, pinned=False,
                            async_=False):
        """POST /v1/conversations {"project", "message": str|null,
        "pinned": bool} -> {"conversation": {...}, "reply": message|null}.
        ``pinned`` keeps at most one pinned (boss) conversation: pinning a
        second one unpins the first server-side.

        With ``async_`` the server answers 202 immediately --
        {"pending": True, "turn": {...}, "conversation": {...}} -- and the
        first turn runs in the background: poll get_conversation for the live
        ``thinking``/``step`` state and the reply, so a long first message
        never hits the client's turn timeout. The synchronous answer (201 with
        ``reply``) is kept for every existing caller."""
        body = {"project": project, "message": message, "pinned": bool(pinned)}
        if async_:
            body["async"] = True
            return self._request("POST", "/v1/conversations", body,
                                 timeout=self._timeout)
        return self._request("POST", "/v1/conversations", body,
                             timeout=self._turn_timeout)

    def get_conversation(self, conversation_id, limit=None, before=None):
        """GET /v1/conversations/{id} -> {"conversation", "messages", "tasks",
        "agents", "turn", "confirm"}.

        Optional ``limit`` and ``before`` request a slice of the transcript
        (the last ``limit`` messages, or up to ``limit`` messages before index
        ``before``) while leaving older servers and callers without them
        unchanged.

        ``agents`` is who is working on this conversation right now: its own
        live (or just finished) turn, any subagent that turn spawned, and every
        queued task / worker / critic attempt of the tasks it submitted, each
        as ``{"id", "role", "provider", "model", "effort", "machine", "status",
        "activity", "steps", "started_at", "finished_at", "task_id"}``.
        """
        path = "/v1/conversations/" + urllib.parse.quote(str(conversation_id), safe="")
        params = []
        if limit is not None:
            params.append(("limit", str(int(limit))))
        if before is not None:
            params.append(("before", str(int(before))))
        if params:
            path += "?" + urllib.parse.urlencode(params)
        return self._request("GET", path)

    def agent_log(self, conversation_id, agent_id):
        """GET /v1/conversations/{id}/agents/{agent_id}/log ->
        {"agent_id", "role", "provider", "model", "effort", "machine",
        "status", "running", "lines": [str, ...]}.

        ``lines`` are bounded, sanitized tail lines of that agent's own log (a
        turn's live ring, or the queue's log of the task a worker/critic
        attempt belongs to), so a caller can poll while ``running`` and read
        something true. An id this conversation does not own is a 404.
        """
        path = ("/v1/conversations/"
                + urllib.parse.quote(str(conversation_id), safe="")
                + "/agents/" + urllib.parse.quote(str(agent_id), safe=":") + "/log")
        doc = self._request("GET", path)
        if not isinstance(doc, dict) or not isinstance(doc.get("lines"), list):
            raise CockpitError(0, self._clean("malformed answer from "
                                              "GET /v1/conversations/{id}/agents/"
                                              "{agent}/log"))
        return doc

    def send_message(self, conversation_id, text, async_=False, client_id=None):
        """POST /v1/conversations/{id}/messages {"text"} ->
        {"message": message, "conversation": {...}}.

        With ``async_`` the server answers 202 immediately —
        {"pending": True, "turn": {...}, "conversation": {...}} — and the turn
        runs in the background: poll get_conversation for the live
        ``thinking``/``step`` state and the reply. The synchronous answer is
        kept for every existing caller.

        ``client_id`` is the message's own stable id: a caller that keeps it
        across a dropped connection makes the retry idempotent, so a turn the
        cockpit already accepted is never run a second time. It is optional,
        and an older server simply refuses the extra key.
        """
        path = "/v1/conversations/" + urllib.parse.quote(str(conversation_id), safe="") + "/messages"
        body = {"text": text}
        if client_id:
            body["client_id"] = str(client_id)
        if async_:
            body["async"] = True
            return self._request("POST", path, body, timeout=self._timeout)
        return self._request("POST", path, body,
                             timeout=self._turn_timeout)

    def enqueue_message(self, conversation_id, text, front=False, client_id=None):
        """POST /v1/conversations/{id}/queue {"text", "front", "client_id"} ->
        {"item": {...}, "queued_messages": [...], "started": bool, "turn": ...}.

        Persists one queued follow-up on worker1 so it still runs even when
        this TUI closes or the laptop sleeps, and only after the current job
        is really finished. ``client_id`` makes timeout retries idempotent."""
        path = ("/v1/conversations/"
                + urllib.parse.quote(str(conversation_id), safe="") + "/queue")
        body = {"text": str(text), "front": bool(front)}
        if client_id:
            body["client_id"] = str(client_id)
        return self._request("POST", path, body, timeout=self._timeout)

    def edit_queued_message(self, conversation_id, item_id, text=None,
                            editing=None):
        """PUT /v1/conversations/{id}/queue/{item_id} ->
        {"item": {...}|None, "queued_messages": [...]}.

        Updates text (empty removes the item) and/or sets/clears the edit-pause
        lease so worker1 does not dispatch the message while it is open in the
        input box."""
        path = ("/v1/conversations/"
                + urllib.parse.quote(str(conversation_id), safe="")
                + "/queue/" + urllib.parse.quote(str(item_id), safe=""))
        body = {}
        if text is not None:
            body["text"] = str(text)
        if editing is not None:
            body["editing"] = bool(editing)
        return self._request("PUT", path, body, timeout=self._timeout)

    def cancel_queued_message(self, conversation_id, item_id):
        """POST /v1/conversations/{id}/queue/{item_id}/cancel ->
        {"removed": {...}, "queued_messages": [...]}."""
        path = ("/v1/conversations/"
                + urllib.parse.quote(str(conversation_id), safe="")
                + "/queue/" + urllib.parse.quote(str(item_id), safe="")
                + "/cancel")
        return self._request("POST", path, {}, timeout=self._timeout)

    def stop_turn(self, conversation_id):
        """POST /v1/conversations/{id}/stop -> {"stopped": bool, "turn": ...}.

        Asks the server to stop the turn this conversation is running. A turn
        that already finished is not an error: ``stopped`` says whether one was
        running, so an idle chat answers calmly instead of failing.
        """
        path = ("/v1/conversations/"
                + urllib.parse.quote(str(conversation_id), safe="") + "/stop")
        return self._request("POST", path, {}, timeout=self._timeout)

    def set_viewing(self, conversation_id, watching=True):
        """POST /v1/viewing {"conversation": id, "watching": bool}.

        The conversation this client is looking at right now. ``watching=False``
        says it no longer is (the screen closed, or another tab opened). The
        server uses it to decide whether a finished reply is worth ringing the
        operator's phone about: a chat that is on screen is not.
        """
        value = str(conversation_id or "").strip() or None
        return self._request("POST", "/v1/viewing",
                             {"conversation": value,
                              "watching": bool(watching)},
                             timeout=self._timeout)

    # -- the autonomous boss watcher -----------------------------------------

    def boss_auto_status(self):
        """GET /v1/boss/auto -> {"enabled", "quiet", "daily_count",
        "daily_cap", "day", "in_flight", "last_summary"}.

        What the dashboard's badge reads: whether the watcher runs, whether
        quiet mode is on, how much of today's cap is spent and the one-line
        summary of the last auto turn.
        """
        doc = self._request("GET", "/v1/boss/auto")
        if not isinstance(doc, dict):
            raise CockpitError(0, self._clean(
                "malformed answer from GET /v1/boss/auto"))
        return doc

    def set_boss_auto_quiet(self, quiet):
        """PUT /v1/boss/auto {"quiet": bool} -> the new status dict.

        Quiet mode is the human's own switch: while it is on the watcher starts
        no auto turn and marks no task as handled, so the tasks that moved wait
        for it to be turned off. The write needs the ``actions`` role, so a
        chat-only token is a 403 (CockpitError).
        """
        if not isinstance(quiet, bool):
            raise ValueError("quiet must be true or false")
        doc = self._request("PUT", "/v1/boss/auto", {"quiet": quiet})
        if not isinstance(doc, dict):
            raise CockpitError(0, self._clean(
                "malformed answer from PUT /v1/boss/auto"))
        return doc

    # -- AI settings (which provider/model/effort each role runs on) ----------

    def get_ai_settings(self):
        """GET /v1/settings/ai -> {"catalog", "defaults", "projects",
        "effective"}.

        ``catalog`` is the provider/model catalog the settings screen renders
        (one entry per provider, one per model, each with its roles, allowed
        efforts, context window and whether the CLI takes an effort flag),
        ``defaults`` the global role triples, ``projects`` the per-project
        overrides, and ``effective`` every role as it resolves right now (a
        ``global`` block plus one block per registered project).
        """
        return self._request("GET", "/v1/settings/ai")

    def put_ai_settings(self, roles, scope="global", project=None):
        """PUT /v1/settings/ai -> the updated view (see get_ai_settings).

        ``roles`` maps a role name (``boss``/``worker``/``critic``) to
        ``{"provider", "model", "effort"}`` -- or to None to drop that project's
        override and fall back to the global one. ``scope`` is ``"global"`` or
        ``"project"`` (with ``project`` naming it). The server validates
        everything against the catalog first, so an unknown provider, model,
        role or effort raises CockpitError(400, ...) and nothing is written.
        The change applies to the next message or task; no restart.
        """
        body = {"scope": str(scope), "roles": roles}
        if project is not None:
            body["project"] = str(project)
        return self._request("PUT", "/v1/settings/ai", body)

    def queued_tasks_for_settings(self, scope="global", project=None, roles=None):
        """GET /v1/settings/ai/queued -> {"count": int, "projects": [...]}."""
        params = [("scope", str(scope))]
        if project is not None:
            params.append(("project", str(project)))
        if roles:
            params.append(("roles", ",".join(str(r) for r in roles)))
        return self._request(
            "GET", "/v1/settings/ai/queued?" + urllib.parse.urlencode(params)
        )

    def switch_queued_tasks(self, scope="global", project=None, roles=None):
        """POST /v1/settings/ai/switch-queued -> {"ok": true, "updated": int}."""
        body = {"scope": str(scope)}
        if project is not None:
            body["project"] = str(project)
        if roles:
            body["roles"] = [str(r) for r in roles]
        return self._request("POST", "/v1/settings/ai/switch-queued", body)

    # -- fleet notes (global + per project, live on worker1 only) -------------

    @staticmethod
    def _note_scope(scope):
        """One scope name, percent-encoded for a url path."""
        name = str(scope or "").strip()
        if not name:
            raise ValueError("notes scope must not be empty")
        return urllib.parse.quote(name, safe="")

    def list_notes(self):
        """GET /v1/notes -> [{"scope", "content_len", "has_content",
        "pending_suggestions"}, ...], the fleet-wide ``global`` scope first."""
        return self._list(self._request("GET", "/v1/notes"), "scopes",
                          "GET /v1/notes")

    def get_notes(self, scope):
        """GET /v1/notes/{scope} -> {"scope", "content", "suggestions"}.

        ``content`` is the note text ("" when there is none yet) and
        ``suggestions`` the pending ones waiting for a person's decision. An
        invalid scope is a CockpitError(400, ...).
        """
        path = "/v1/notes/" + self._note_scope(scope)
        doc = self._request("GET", path)
        if not isinstance(doc, dict) or not isinstance(doc.get("content"), str):
            raise CockpitError(0, self._clean("malformed answer from GET " + path))
        suggestions = doc.get("suggestions")
        return {"scope": str(doc.get("scope") or scope),
                "content": doc["content"],
                "suggestions": suggestions if isinstance(suggestions, list) else []}

    def put_notes(self, scope, content):
        """PUT /v1/notes/{scope} {"content"} -> {"scope", "content"}.

        ``content`` replaces the whole note; the answer carries the text as
        written (a trailing newline is added server-side).
        """
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        return self._request("PUT", "/v1/notes/" + self._note_scope(scope),
                             {"content": content})

    def list_note_suggestions(self, scope=None, status="pending"):
        """GET /v1/notes/suggestions[?scope=&status=] -> [suggestion, ...].

        Oldest first. ``status`` defaults to ``pending``, the suggestions a
        person still has to decide; pass ``"approved"`` or ``"rejected"`` for
        the resolved ones. ``status=None`` sends no filter at all, and the
        server's own default (``pending``) then applies -- so it is the same
        answer as ``"pending"``, never every suggestion.
        """
        params = []
        if scope is not None:
            params.append(("scope", str(scope)))
        if status is not None:
            params.append(("status", str(status)))
        path = "/v1/notes/suggestions"
        if params:
            path += "?" + urllib.parse.urlencode(params)
        return self._list(self._request("GET", path), "suggestions", path)

    def propose_note_suggestion(self, scope, text, reason="", mode="append",
                                author=""):
        """POST /v1/notes/{scope}/suggestions -> the new suggestion dict.

        A suggestion changes nothing by itself: it waits for a person to
        approve it. ``mode`` is ``"append"`` (one more paragraph) or
        ``"replace"`` (the note becomes exactly ``text``).
        """
        body = {"text": str(text), "mode": str(mode or "append")}
        if reason:
            body["reason"] = str(reason)
        if author:
            body["author"] = str(author)
        path = "/v1/notes/%s/suggestions" % self._note_scope(scope)
        doc = self._request("POST", path, body)
        if not isinstance(doc, dict) or not isinstance(doc.get("suggestion"), dict):
            raise CockpitError(0, self._clean("malformed answer from POST " + path))
        return doc["suggestion"]

    def approve_note_suggestion(self, suggestion_id):
        """POST /v1/notes/suggestions/{id}/approve -> {"suggestion", "content"}.

        The note is updated and ``content`` is what it now holds. An unknown id
        is a CockpitError(404, ...); one already approved or rejected is a 409.
        """
        return self._request("POST", "/v1/notes/suggestions/%s/approve"
                             % urllib.parse.quote(str(suggestion_id), safe=""),
                             {})

    def reject_note_suggestion(self, suggestion_id):
        """POST /v1/notes/suggestions/{id}/reject -> {"suggestion"}.

        The suggestion is marked rejected and the note file is left untouched;
        the same 404/409 mapping as approve applies.
        """
        return self._request("POST", "/v1/notes/suggestions/%s/reject"
                             % urllib.parse.quote(str(suggestion_id), safe=""),
                             {})

    def resolve_confirm(self, conversation_id, confirm_id, decision):
        """POST /v1/conversations/{id}/confirm {"confirm_id", "decision"} ->
        {"ok": true, "status": "approved"|"cancelled", "confirm": None}.

        ``decision`` is ``"approve"`` (``y``) or ``"cancel"`` (``n``). Only the
        pinned boss conversation has confirmations: anything else is a 403, and
        a confirmation that was already answered or has expired is a 409 (the
        id is never echoed back).
        """
        path = ("/v1/conversations/"
                + urllib.parse.quote(str(conversation_id), safe="") + "/confirm")
        return self._request("POST", path,
                             {"confirm_id": str(confirm_id),
                              "decision": str(decision)})

    # -- task actions (prepare / confirm / abort / log) -----------------------

    def _task_path(self, task_id, suffix=""):
        return "/v1/tasks/" + urllib.parse.quote(str(task_id), safe="") + suffix

    def prepare_action(self, task_id, action, note=None):
        """POST /v1/tasks/{id}/action {"action", "note": str|null} ->
        {"pending": "<64 hex>", "expires_in": int, "summary": str} (201).

        A prepare never executes anything on the server; only
        confirm_action does. A 409/400 surfaces as CockpitError with a
        readable one-line message."""
        body = {"action": action}
        if note is not None:
            body["note"] = note
        return self._request("POST", self._task_path(task_id, "/action"), body)

    def confirm_action(self, task_id, pending):
        """POST /v1/tasks/{id}/confirm {"pending"} ->
        {"ok": true, "action", "task_id", "result"}. A used, unknown, expired
        or mismatched pending raises CockpitError(409, ...) with a generic
        message (the id is never echoed)."""
        return self._request("POST", self._task_path(task_id, "/confirm"),
                             {"pending": pending})

    def abort_action(self, task_id, pending):
        """POST /v1/tasks/{id}/abort {"pending"} -> {"ok": true}; best-effort,
        the same 409 mapping as confirm."""
        return self._request("POST", self._task_path(task_id, "/abort"),
                             {"pending": pending})

    def task_log(self, task_id):
        """GET /v1/tasks/{id}/log -> {"log": str, "truncated": bool}."""
        return self._request("GET", self._task_path(task_id, "/log"))

    # -- machines (pause / resume with the same prepare/confirm handshake) -----

    def _machine_path(self, runner, suffix=""):
        return "/v1/machines/" + urllib.parse.quote(str(runner), safe="") + suffix

    def list_machines(self):
        """GET /v1/machines -> [{"runner", "arch", "online", "paused",
        "roles", "health", "provider"}, ...]."""
        return self._list(self._request("GET", "/v1/machines"), "machines",
                          "GET /v1/machines")

    def prepare_machine_action(self, runner, action):
        """POST /v1/machines/{runner}/action {"action": "pause"|"resume"} ->
        {"pending": "<64 hex>", "expires_in": int, "summary": str} (201).

        A prepare never executes anything on the server; only
        confirm_machine_action does."""
        return self._request("POST", self._machine_path(runner, "/action"),
                             {"action": action})

    def confirm_machine_action(self, runner, pending):
        """POST /v1/machines/{runner}/confirm {"pending"} ->
        {"ok": true, "action", "runner", "paused": bool, "changed": bool}.
        A used, unknown, expired or mismatched pending raises
        CockpitError(409, ...) with a generic message."""
        return self._request("POST", self._machine_path(runner, "/confirm"),
                             {"pending": pending})

    def abort_machine_action(self, runner, pending):
        """POST /v1/machines/{runner}/abort {"pending"} -> {"ok": true};
        best-effort, the same 409 mapping as confirm."""
        return self._request("POST", self._machine_path(runner, "/abort"),
                             {"pending": pending})
