"""Guarded admin actions for the cockpit's pinned ``boss`` conversation.

Only the one pinned conversation (``conversation["pinned"] is True``) gets
admin powers; every other conversation stays strictly coding-only. This module
is what makes that boundary real: the hard safety rules live here, in Python,
so no prompt can talk its way past them -- a request that trips a rule is
rejected before anything runs, even when a human confirmed it.

Two kinds of action:

* safe / read-only (``status``, ``runners``, ``machines``, ``logs``): answered
  immediately, never a confirmation card. Normal coding tasks queued with
  ``fleet-submit`` are not admin actions at all and never need one either.
* risky (``apply``, ``push``, ``restart``, ``activate``, ``remote``): only ever
  executed after a human approved a plain-words card (``y``) through
  ``ConfirmBoard``; a ``n``, an expiry or a timeout cancels without running
  anything.

Hard safety rules, enforced in code (see ``check_action``/``check_text``):
never touch Myprod; never push ``bpfilter``, ``hami`` or any repo other than
``agent-orchestrator``; never force-push, never ``reset --hard`` published
history; never push without a clean ``privacy_scan.sh``; never commit as
anybody but ``blackdragoon26 <sankalp.jha9643@gmail.com>`` without ``-s`` or
with AI attribution; on ``oracle-main``/``oracle-main-fleet`` only user
``fleet``; never ``sudo``, never destructive recursive deletes outside temp
work, never ``~/.ssh``, ``~/.config`` (except the fleet tool's own), ``/etc``,
``/boot``, ``/mnt/backup``.

Stdlib only. No secret is ever logged: the per-conversation admin token is
generated here, compared by digest, and never written to a file, a message or
a log line.
"""

import os
import re
import secrets
import shlex
import threading
import time

# The two action classes. Anything not listed is refused outright.
SAFE_ACTIONS = ("status", "runners", "machines", "logs")
RISKY_ACTIONS = ("apply", "push", "restart", "activate", "remote")

#: The one repository this fleet may push, and the identity every commit uses.
PUSH_REPO = "agent-orchestrator"
COMMIT_IDENTITY = ("blackdragoon26", "sankalp.jha9643@gmail.com")
COMMIT_NAME = "blackdragoon26"
COMMIT_EMAIL = "sankalp.jha9643@gmail.com"

#: Repositories that must never be pushed from the cockpit.
FORBIDDEN_REPOS = ("bpfilter", "hami", "myprod")

#: The fleet user services a restart may name.
SERVICES = ("fleet-queue", "fleet-runner", "fleet-cockpit")

#: Hosts a risky action may reach, in the operator's own naming.
HOSTS = ("vivobook", "oracle-worker-1", "oracle-main-fleet")
#: Hosts the full activation touches, in the careful order.
ACTIVATION_HOSTS = ("vivobook", "oracle-worker-1", "oracle-main-fleet")
#: The two remote hosts, by the job's naming, for the plain-words summary.
ACTIVATION_SHORT = ("vivobook", "worker1", "oracle-main")
#: Hosts a bare ``remote`` command may target.
REMOTE_HOSTS = ("oracle-worker-1", "oracle-main-fleet")

#: The only user the cockpit may log in as on the oracle-main box.
ORACLE_USER = "fleet"

#: Paths no admin request may read, write or name.
PROTECTED_PATHS = (
    "~/.ssh",
    "/.ssh",
    "~/.config",
    "/etc",
    "/boot",
    "/mnt/backup",
)
#: The fleet tool's own config, the one exception inside ~/.config.
CONFIG_ALLOWED = ("~/.config/fleet", "/.config/fleet", "~/.config/vibe",
                  "/.config/vibe")

#: AI attribution that must never appear in a commit message or a patch.
ATTRIBUTION = (
    "generated with",
    "co-authored-by: claude",
    "co-authored-by: copilot",
    "co-authored-by: cursor",
    "co-authored-by: gemini",
    "co-authored-by: ai",
    "claude.ai",
    "anthropic.com/claude",
    "cursor.com",
    "copilot",
    "chatgpt",
    "openai.com",
    "mistral.ai",
)

#: How long a prepared confirmation stays answerable, and how often the
#: installed helper polls it while the boss waits.
DEFAULT_CONFIRM_TTL = 600.0
DEFAULT_POLL_INTERVAL = 0.5

_MAX_OUTPUT = 20000
_SHA = re.compile(r"[0-9a-f]{7,40}")
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_REPO_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class AdminError(Exception):
    """A refused or failed admin request: an HTTP status and a safe message.

    ``status`` is what the server answers with (400 bad request, 403 a hard
    safety rule, 404 unknown confirmation, 409 already resolved, 502 the queue
    or a command failed). The message is one line and never holds a token.
    """

    def __init__(self, status, message):
        self.status = int(status)
        self.message = " ".join(str(message).split())
        super().__init__(self.message)


class AdminDenied(AdminError):
    """A hard safety rule tripped: refused, never executed, even if confirmed."""

    def __init__(self, message):
        super().__init__(403, message)


# -- hard safety rules -------------------------------------------------------


def _words(text):
    return " ".join(str(text).split()).casefold()


def _boom(text):
    """Normalised, quote-stripped text used by the destructive-delete rules."""
    return _words(text).replace('"', "").replace("'", "")


def check_text(*parts):
    """Refuse text that trips a hard safety rule.

    Every free-text part of a request (a remote command, a commit message, a
    path) goes through here, so a rule cannot be dodged by moving the string
    into another field. Returns normally when the text is clean; raises
    :class:`AdminDenied` with a plain statement of the rule otherwise.
    """
    text = _words(" ".join(str(part) for part in parts if part))
    if not text:
        return
    flat = _boom(text)

    # 1. Myprod is off limits: no repo, path, command, url or task of it.
    if "myprod" in flat:
        raise AdminDenied("refused: Myprod is never touched by the cockpit")

    # 2. Never gain privileges, never delete destructively.
    if re.search(r"(^|[\s;&|(`])sudo([\s;&|)`]|$)", flat):
        raise AdminDenied("refused: sudo is never run from the cockpit")
    if re.search(r"(^|[\s;&|(`])su\s+-", flat):
        raise AdminDenied("refused: sudo is never run from the cockpit")
    for pattern in (r"rm\s+-[a-z]*[rf][a-z]*\s", r"rm\s+--recursive", r"rm\s+--force"):
        for match in re.finditer(pattern, flat):
            tail = flat[match.end():].strip().split(" ")[0]
            if _deletable(tail):
                continue
            raise AdminDenied("refused: destructive recursive delete of %s"
                              % (tail or "a path"))

    # 3. Never a foreign login on the oracle-main box.
    if re.search(r"(ubuntu|root|admin)@oracle-main", flat):
        raise AdminDenied("refused: oracle-main is only ever reached as user "
                          "%s" % ORACLE_USER)
    if re.search(r"(^|[\s;&|(`])root@", flat):
        raise AdminDenied("refused: never log in as root")

    # 4. Never push a repository that is not the fleet's own.
    if re.search(r"git\s+[a-z-]*push", flat):
        for name in FORBIDDEN_REPOS:
            if name in flat and name != PUSH_REPO:
                raise AdminDenied("refused: %s is never pushed from the cockpit"
                                  % name)

    # 5. Never rewrite published history.
    for flag in ("--force", "--force-with-lease", "--force-if-includes",
                 "--mirror", "--delete"):
        if re.search(r"git\s+[a-z-]*push[^;&|]*\s" + re.escape(flag), flat):
            raise AdminDenied("refused: pushing with %s rewrites published "
                              "history" % flag)
    if re.search(r"git\s+push\s+-f\b", flat):
        raise AdminDenied("refused: pushing with -f rewrites published history")
    if re.search(r"git\s+push[^;&|]*\s-f(\s|$)", flat):
        raise AdminDenied("refused: pushing with -f rewrites published history")
    if re.search(r"git\s+reset\s+--hard", flat):
        raise AdminDenied("refused: git reset --hard is never run")
    if re.search(r"git\s+filter-branch", flat):
        raise AdminDenied("refused: filter-branch rewrites published history")

    # 6. Never touch the secrets or the system. The fleet tool's own config is
    # the one allowed corner of ~/.config, so it is cut out before the check.
    scan = flat
    for allowed in CONFIG_ALLOWED:
        scan = scan.replace(allowed, "")
    for path in PROTECTED_PATHS:
        if path in scan:
            raise AdminDenied("refused: %s is not the cockpit's to touch"
                              % path.lstrip("~/"))

    # 7. Never a commit or patch that carries AI attribution.
    for marker in ATTRIBUTION:
        if marker in flat:
            raise AdminDenied("refused: AI attribution is never committed")


def _deletable(target):
    """True for a recursive-delete target that is temp or worktree cleanup."""
    target = target.strip("/'\"`;")
    if not target:
        return False
    for allowed in ("/tmp/", "tmp/", "scratch/", "worktree", "build/", ".cache/",
                    "dist/"):
        if allowed in target + "/" or target.endswith(allowed.rstrip("/")):
            return True
    return False


def action_kind(action):
    """``"safe"``, ``"risky"`` or an :class:`AdminError` for an unknown verb."""
    verb = str(action or "").strip()
    if verb in SAFE_ACTIONS:
        return "safe"
    if verb in RISKY_ACTIONS:
        return "risky"
    raise AdminError(400, "unknown admin action")


def _detail(detail):
    if detail is None:
        return {}
    if not isinstance(detail, dict):
        raise AdminError(400, "detail must be an object")
    clean = {}
    for key, value in detail.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise AdminError(400, "detail values must be strings")
        clean[key] = value
    return clean


def check_action(action, detail=None):
    """Validate one admin request in full; returns ``(kind, detail)``.

    Every rule in the module's docstring is applied here, before anything is
    prepared or executed, so a rejected request never even reaches the
    confirmation card.
    """
    kind = action_kind(action)
    detail = _detail(detail)
    unknown = set(detail) - _ALLOWED_DETAIL
    if unknown:
        raise AdminError(400, "unknown detail keys")
    check_text(action, *(["%s %s" % (k, v) for k, v in sorted(detail.items())]))
    verb = str(action).strip()
    if kind == "safe":
        if verb == "logs":
            task = detail.get("task") or ""
            if not task:
                return kind, detail
            if not _TASK_ID.fullmatch(task):
                raise AdminError(400, "invalid task id")
        return kind, detail
    if verb == "apply":
        _check_apply(detail)
    elif verb == "push":
        _check_push(detail)
    elif verb == "restart":
        _check_restart(detail)
    elif verb == "activate":
        _check_activate(detail)
    elif verb == "remote":
        _check_remote(detail)
    return kind, detail


_ALLOWED_DETAIL = frozenset({
    "task", "repo", "sha", "branch", "service", "host", "command", "user",
    "message", "base", "paths", "limit",
})


def _check_repo(name):
    if not name:
        return PUSH_REPO
    if not _REPO_NAME.fullmatch(name):
        raise AdminError(400, "invalid repo name")
    if name in FORBIDDEN_REPOS or "myprod" in name.casefold():
        raise AdminDenied("refused: %s is never pushed from the cockpit" % name)
    if name != PUSH_REPO:
        raise AdminDenied("refused: only %s is pushed from the cockpit"
                          % PUSH_REPO)
    return name


def _check_apply(detail):
    repo = _check_repo(detail.get("repo") or "")
    task = detail.get("task") or ""
    sha = detail.get("sha") or ""
    if not task and not sha:
        raise AdminError(400, "apply needs a task id or a sha")
    if task and not _TASK_ID.fullmatch(task):
        raise AdminError(400, "invalid task id")
    if sha and not _SHA.fullmatch(sha):
        raise AdminError(400, "invalid sha")
    message = detail.get("message") or ""
    if len(message) > 200:
        raise AdminError(400, "commit message is too long")
    check_text(message)
    return repo


def _check_push(detail):
    _check_repo(detail.get("repo") or PUSH_REPO)
    branch = detail.get("branch") or "main"
    if branch != "main":
        raise AdminDenied("refused: the cockpit only fast-forwards main")
    host = detail.get("host") or "oracle-worker-1"
    if host not in HOSTS:
        raise AdminError(400, "unknown host")
    if host.startswith("oracle-main"):
        raise AdminDenied("refused: commits are pushed through oracle-worker-1")
    sha = detail.get("sha") or ""
    if sha and not _SHA.fullmatch(sha):
        raise AdminError(400, "invalid sha")


def _check_restart(detail):
    service = detail.get("service") or ""
    if service not in SERVICES:
        raise AdminError(400, "unknown service")
    host = detail.get("host") or "vivobook"
    if host != "vivobook":
        raise AdminDenied("refused: the fleet user services run on vivobook")


def _check_activate(detail):
    sha = detail.get("sha") or ""
    if not _SHA.fullmatch(sha):
        raise AdminError(400, "activate needs a sha")


def _check_remote(detail):
    host = detail.get("host") or ""
    command = detail.get("command") or ""
    if host not in REMOTE_HOSTS:
        raise AdminError(400, "unknown host")
    if not command.strip():
        raise AdminError(400, "remote needs a command")
    user = detail.get("user") or ORACLE_USER
    if host == "oracle-main-fleet" and user != ORACLE_USER:
        raise AdminDenied("refused: oracle-main is only ever reached as user "
                          "%s" % ORACLE_USER)


def plain_summary(action, detail=None):
    """One plain-words sentence a non-engineer can approve or refuse."""
    detail = detail or {}
    verb = str(action or "").strip()
    if verb == "apply":
        target = detail.get("task") or detail.get("sha") or ""
        return ("Apply the finished patch for %s to %s (local commit as %s, "
                "signed off)" % (target, _check_repo(detail.get("repo") or ""),
                                 COMMIT_NAME))
    if verb == "push":
        return ("Push %s commits to main via worker-1 after the privacy scan"
                % PUSH_REPO)
    if verb == "restart":
        return ("Restart %s on vivobook" % (detail.get("service") or "a service"))
    if verb == "activate":
        sha = str(detail.get("sha") or "")
        return ("Activate %s across %s (pause, backups, queue first, runners, "
                "cockpit, resume)" % (sha[:7] or "the build",
                                      ", ".join(ACTIVATION_SHORT)))
    if verb == "remote":
        host = detail.get("host") or ""
        name = "oracle-main" if host == "oracle-main-fleet" else host
        return ("Run a command on %s as %s: %s"
                % (name, detail.get("user") or ORACLE_USER,
                   " ".join(str(detail.get("command") or "").split())))
    raise AdminError(400, "unknown admin action")


# -- confirmations -----------------------------------------------------------


class ConfirmBoard:
    """The pending confirmations, one per conversation, at most one at a time.

    Thread-safe, single-use and time-limited: a prepared confirmation can be
    resolved exactly once (``approve`` or ``cancel``); a second resolve, an
    unknown id or one that sat past ``ttl`` raises :class:`AdminError` (409 /
    404). The board lives in the server, not the screen, so leaving the chat
    and coming back still shows the same card. Nothing here ever holds or
    prints a token.
    """

    def __init__(self, ttl=DEFAULT_CONFIRM_TTL, clock=time.time):
        self._ttl = float(ttl)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries = {}
        self._conversations = {}

    # -- writing ----------------------------------------------------------

    def prepare(self, conversation_id, kind, summary, details=None):
        """Record one pending confirmation; returns its public view."""
        conversation_id = str(conversation_id)
        with self._lock:
            self._expire_locked()
            existing = self._conversations.get(conversation_id)
            if existing is not None and existing["status"] == "pending":
                raise AdminError(409, "a confirmation is already pending")
            entry = {
                "id": secrets.token_hex(16),
                "conversation": conversation_id,
                "kind": str(kind),
                "summary": " ".join(str(summary).split()),
                "details": dict(details or {}),
                "status": "pending",
                "created": self._clock(),
                "decided": None,
                "output": None,
                "error": None,
                "claimed": False,
            }
            self._entries[entry["id"]] = entry
            self._conversations[conversation_id] = entry
            return self.view(entry)

    def resolve(self, conversation_id, confirm_id, decision):
        """Answer a pending confirmation once. Returns its public view.

        ``decision`` is ``"approve"`` or ``"cancel"``; anything else is a 400.
        A second answer for the same id is a 409, never a second execution.
        """
        if decision not in ("approve", "cancel"):
            raise AdminError(400, "decision must be approve or cancel")
        conversation_id = str(conversation_id)
        with self._lock:
            entry = self._entries.get(str(confirm_id))
            if entry is None or entry["conversation"] != conversation_id:
                raise AdminError(404, "unknown or expired confirmation")
            if entry["status"] != "pending":
                raise AdminError(409, "this confirmation is already resolved")
            if self._expired_locked_entry(entry):
                entry["status"] = "expired"
                raise AdminError(409, "unknown or expired confirmation")
            entry["status"] = "approved" if decision == "approve" else "cancelled"
            entry["decided"] = self._clock()
            return self.view(entry)

    def claim(self, conversation_id, confirm_id):
        """Take the execution slot of an approved confirmation, exactly once.

        Returns ``(entry, True)`` for the caller that must run it and
        ``(entry, False)`` for every other poller, so a card approved once is
        never executed twice (two helper polls racing on approval).
        """
        conversation_id = str(conversation_id)
        with self._lock:
            entry = self._entries.get(str(confirm_id))
            if entry is None or entry["conversation"] != conversation_id:
                raise AdminError(404, "unknown or expired confirmation")
            if entry["status"] == "approved" and not entry["claimed"]:
                entry["claimed"] = True
                return dict(entry), True
            return dict(entry), False

    def finish(self, conversation_id, confirm_id, status, output=None, error=None):
        """Record the outcome of an executed confirmation."""
        conversation_id = str(conversation_id)
        with self._lock:
            entry = self._entries.get(str(confirm_id))
            if entry is None or entry["conversation"] != conversation_id:
                raise AdminError(404, "unknown or expired confirmation")
            entry["status"] = str(status)
            entry["output"] = None if output is None else str(output)[:_MAX_OUTPUT]
            entry["error"] = None if error is None else str(error)
            return self.result_view(entry)

    # -- reading ----------------------------------------------------------

    def pending(self, conversation_id):
        """The live pending confirmation of one conversation, or None."""
        conversation_id = str(conversation_id)
        with self._lock:
            self._expire_locked()
            entry = self._conversations.get(conversation_id)
            if entry is None or entry["status"] != "pending":
                return None
            return self.view(entry)

    def status(self, conversation_id, confirm_id):
        """One confirmation's full state, by id, for the helper's poll."""
        conversation_id = str(conversation_id)
        with self._lock:
            self._expire_locked()
            entry = self._entries.get(str(confirm_id))
            if entry is None or entry["conversation"] != conversation_id:
                raise AdminError(404, "unknown or expired confirmation")
            return self.result_view(entry)

    def view(self, entry):
        """The public card: no detail a screen must not show, no token."""
        return {
            "id": entry["id"],
            "kind": entry["kind"],
            "summary": entry["summary"],
            "details": dict(entry["details"]),
            "status": entry["status"],
            "created": entry["created"],
            "expires_in": max(0, int(round(
                self._ttl - (self._clock() - entry["created"])))),
        }

    def result_view(self, entry):
        view = self.view(entry)
        view["output"] = entry["output"]
        view["error"] = entry["error"]
        return view

    # -- expiry -----------------------------------------------------------

    def _expired_locked_entry(self, entry):
        if entry["status"] != "pending":
            return False
        return self._clock() - entry["created"] > self._ttl

    def _expire_locked(self):
        for entry in list(self._entries.values()):
            if self._expired_locked_entry(entry):
                entry["status"] = "expired"


# -- the per-conversation admin token ----------------------------------------


class AdminTokens:
    """The internal token the installed ``fleet-admin`` helper presents.

    One random token per conversation, generated on demand and kept in memory
    only; the server compares digests, so the raw value is never stored in a
    file and never appears in an answer or a log line. Only a pinned (boss)
    conversation ever gets one.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._by_conversation = {}
        self._by_digest = {}

    @staticmethod
    def digest(token):
        import hashlib
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    def token_for(self, conversation_id):
        """The (stable) admin token of one conversation; creates it once."""
        conversation_id = str(conversation_id)
        with self._lock:
            token = self._by_conversation.get(conversation_id)
            if token is None:
                token = secrets.token_hex(32)
                self._by_conversation[conversation_id] = token
                self._by_digest[self.digest(token)] = conversation_id
            return token

    def conversation_for(self, digest):
        """The conversation a token digest belongs to, or None."""
        with self._lock:
            return self._by_digest.get(str(digest))


# -- execution ---------------------------------------------------------------


class CommandResult:
    """One command's outcome (returncode plus its two output streams)."""

    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = int(returncode)
        self.stdout = str(stdout or "")
        self.stderr = str(stderr or "")

    @property
    def ok(self):
        return self.returncode == 0

    def text(self):
        body = (self.stdout + ("\n" + self.stderr if self.stderr else "")).strip()
        return body[:_MAX_OUTPUT]


class AdminOps:
    """What the executor needs from the rest of the server.

    The cockpit server builds one of these on the queue client it already
    holds, so a read-only action is a queue read and a pause/resume is the
    queue's own typed action -- no shell, no token in a command line. Tests
    inject a fake instead.
    """

    def status(self):
        raise AdminError(502, "the queue is not configured")

    def runners(self):
        raise AdminError(502, "the queue is not configured")

    def machines(self):
        raise AdminError(502, "the queue is not configured")

    def logs(self, task_id):
        raise AdminError(502, "the queue is not configured")

    def pause(self, runner):
        raise AdminError(502, "the queue is not configured")

    def resume(self, runner):
        raise AdminError(502, "the queue is not configured")

    def preflight(self):
        """Raise unless every runner is online, healthy and idle."""
        raise AdminError(502, "the queue is not configured")


class AdminExecutor:
    """Runs approved admin actions; the only place a command is executed.

    ``run`` is any callable ``(argv, timeout) -> CommandResult`` (argv lists
    only, never a shell); ``ops`` is the queue-facing :class:`AdminOps`.
    ``dry_run`` records what would have run and executes nothing, which is what
    the diagnostics mode and the offline tests use.
    """

    def __init__(self, ops=None, run=None, dry_run=False, privacy_scan="",
                 repo_root="", base_sha="", home=None, timeout=600.0,
                 poll_interval=DEFAULT_POLL_INTERVAL):
        self.ops = ops if ops is not None else AdminOps()
        self._run_command = run if run is not None else self._subprocess
        self.dry_run = bool(dry_run)
        self.privacy_scan = str(privacy_scan or "")
        self.repo_root = str(repo_root or "")
        self.base_sha = str(base_sha or "")
        self.home = os.path.expanduser(str(home or "~"))
        self.timeout = float(timeout)
        self.poll_interval = float(poll_interval)

    # -- commands ---------------------------------------------------------

    def _subprocess(self, argv, timeout=None):
        if self.dry_run:
            return CommandResult(0, "would run: " + " ".join(argv))
        import subprocess
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_") and not key.startswith("FLEET_ADMIN_")}
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            proc = subprocess.run(list(argv), capture_output=True, text=True,
                                  env=env, timeout=timeout or self.timeout)
        except (OSError, subprocess.SubprocessError) as error:
            raise AdminError(502, "cannot run %s: %s" % (argv[0], error))
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    def _local(self, argv, timeout=None):
        return self._run_command(list(argv), timeout or self.timeout)

    def _remote(self, host, command, timeout=None, user=ORACLE_USER):
        """One argv on another host, always as a plain ssh argv (never shell)."""
        if host not in HOSTS:
            raise AdminError(400, "unknown host")
        check_text(command)
        return self._local(["ssh", "%s@%s" % (user, host), command],
                           timeout or self.timeout)

    def _require(self, result, what):
        if not result.ok:
            raise AdminError(502, "%s failed (exit %d): %s"
                             % (what, result.returncode, result.text()[-400:]))
        return result.text()

    # -- safe actions -----------------------------------------------------

    def run_safe(self, action, detail=None):
        """Run a read-only action now; returns its text. Never needs a card."""
        kind, detail = check_action(action, detail)
        if kind != "safe":
            raise AdminError(400, "not a read-only action")
        verb = str(action).strip()
        if verb == "status":
            return self.ops.status()
        if verb == "runners":
            return self.ops.runners()
        if verb == "machines":
            return self.ops.machines()
        if verb == "logs":
            task = detail.get("task") or ""
            if not task:
                raise AdminError(400, "logs needs a task id")
            return self.ops.logs(task)
        raise AdminError(400, "unknown admin action")

    # -- risky actions ----------------------------------------------------

    def run_risky(self, action, detail=None):
        """Execute an approved risky action; returns the real output text."""
        kind, detail = check_action(action, detail)
        if kind != "risky":
            raise AdminError(400, "not a risky action")
        verb = str(action).strip()
        if verb == "apply":
            return self._apply(detail)
        if verb == "push":
            return self._push(detail)
        if verb == "restart":
            return self._restart(detail)
        if verb == "activate":
            return self._activate(detail)
        if verb == "remote":
            return self._remote(detail["host"], detail["command"],
                                user=detail.get("user") or ORACLE_USER).text()
        raise AdminError(400, "unknown admin action")

    def repo_path(self, name):
        name = _check_repo(name)
        if not self.repo_root:
            raise AdminError(502, "the repository root is not configured")
        return os.path.join(self.repo_root, name)

    def _apply(self, detail):
        repo = self.repo_path(detail.get("repo") or "")
        message = (detail.get("message")
                   or "chore: apply %s" % (detail.get("task") or detail.get("sha")))
        check_text(message)
        lines = []
        status = self._require(self._local(["git", "-C", repo, "status", "--porcelain"]),
                              "git status")
        lines.append(status or "(nothing staged)")
        commit = self._local([
            "git", "-C", repo,
            "-c", "user.name=" + COMMIT_NAME,
            "-c", "user.email=" + COMMIT_EMAIL,
            "commit", "-s", "-m", message])
        lines.append(self._require(commit, "git commit"))
        head = self._require(self._local(["git", "-C", repo, "log", "-1",
                                          "--format=%an <%ae>%n%B"]),
                             "git log")
        check_text(head)
        if COMMIT_NAME not in head or COMMIT_EMAIL not in head:
            raise AdminError(502, "the commit was not authored as %s <%s>"
                             % (COMMIT_NAME, COMMIT_EMAIL))
        if "signed-off-by:" not in _words(head):
            raise AdminError(502, "the commit carries no Signed-off-by trailer")
        lines.append(head)
        return "\n".join(line for line in lines if line)

    def _push(self, detail):
        repo = self.repo_path(detail.get("repo") or PUSH_REPO)
        host = detail.get("host") or "oracle-worker-1"
        if not self.privacy_scan:
            raise AdminDenied("refused: pushing without the privacy scan")
        scan = self.privacy_scan_command(repo)
        result = self._local(scan)
        if result.returncode != 0:
            raise AdminDenied("refused: the privacy scan found new hits: %s"
                              % result.text()[-400:])
        self._check_commits(repo, scan_output=result.text())
        sha = detail.get("sha") or ""
        remote = ("cd ~/ao-push && git fetch --prune origin && "
                  "git merge --ff-only %s && git push origin HEAD:main" % sha
                  if sha else
                  "cd ~/ao-push && git fetch --prune origin && git push origin HEAD:main")
        pushed = self._remote(host, remote)
        return "privacy scan: clean\npush: %s" % (pushed or sha or "done")

    def privacy_scan_command(self, repo):
        base = self.base_sha or "HEAD~1"
        return ["bash", self.privacy_scan, repo, base]

    def _check_commits(self, repo, scan_output=""):
        """Every commit to push: right author, one Signed-off-by, no AI marks."""
        base = self.base_sha or "HEAD~1"
        out = self._require(self._local([
            "git", "-C", repo, "log", "%s..HEAD" % base,
            "--format=%an <%ae>%n%(trailers:key=Signed-off-by)%n%B%x00"]),
            "git log")
        check_text(out)
        for chunk in out.split("\x00"):
            block = chunk.strip()
            if not block:
                continue
            lines = block.splitlines()
            author = lines[0]
            if COMMIT_NAME not in author or COMMIT_EMAIL not in author:
                raise AdminDenied("refused: a commit is not authored as %s <%s>"
                                  % (COMMIT_NAME, COMMIT_EMAIL))
            if "signed-off-by:" not in _words(block):
                raise AdminDenied("refused: a commit carries no "
                                  "Signed-off-by trailer")

    def _restart(self, detail):
        service = detail["service"]
        if service not in SERVICES:
            raise AdminError(400, "unknown service")
        result = self._local(["systemctl", "--user", "restart", service + ".service"])
        self._require(result, "restart %s" % service)
        state = self._local(["systemctl", "--user", "is-active", service + ".service"])
        return "%s: %s" % (service, (state.text() or "unknown").strip())

    def _activate(self, detail):
        sha = detail["sha"]
        lines = []
        for step in activation_steps(sha):
            lines.append("== %s: %s" % (step.phase, step.what))
            if step.ops_action == "pause":
                self.ops.pause(step.runner)
                lines.append("  paused %s" % step.runner)
                continue
            if step.ops_action == "resume":
                self.ops.resume(step.runner)
                lines.append("  resumed %s" % step.runner)
                continue
            if step.ops_action == "preflight":
                self.ops.preflight()
                lines.append("  " + (self.ops.runners() or "").strip())
                continue
            if step.host in (None, "vivobook"):
                result = self._local(step.argv)
            else:
                result = self._remote(step.host, shlex.join(step.argv))
            if not result.ok:
                raise AdminError(502, "activation stopped at %s: %s"
                                 % (step.what, result.text()[-400:]))
            if result.text():
                lines.append("  " + result.text())
        return "\n".join(lines)


class Step:
    """One step of the activation: a phase, a host, an argv or an op."""

    def __init__(self, phase, what, host=None, argv=None, ops_action=None,
                 runner=None):
        self.phase = phase
        self.what = what
        self.host = host
        self.argv = list(argv or [])
        self.ops_action = ops_action
        self.runner = runner


def activation_steps(sha):
    """The careful activation, in order, as data.

    pre-flight -> pause every runner -> backups (tree + sqlite online backup of
    ``queue.db``) -> swap both trees -> restart ``fleet-queue`` FIRST -> the
    runners -> ``fleet-cockpit`` -> resume -> verify. Each host is reached as
    ``fleet`` only, nothing is force-pushed, nothing touches Myprod.
    """
    if not _SHA.fullmatch(str(sha or "")):
        raise AdminError(400, "activate needs a sha")
    tree = "~/fleet-run"
    backup = "%s.pre-%s" % (tree, sha)
    steps = [Step(0, "pre-flight: every runner online, healthy and idle",
                  ops_action="preflight")]
    for runner in ("vivobook", "worker1", "oracle-main"):
        steps.append(Step(1, "pause %s" % runner, ops_action="pause", runner=runner))
    steps.append(Step(2, "back up the tree on vivobook",
                      argv=["cp", "-a", tree, backup]))
    for host in ("oracle-worker-1", "oracle-main-fleet"):
        steps.append(Step(2, "back up the tree on %s" % host, host=host,
                          argv=["sh", "-c",
                                "test -e %s || cp -a %s %s" % (backup, tree, backup)]))
    steps.append(Step(2, "online sqlite backup of queue.db on worker1",
                      host="oracle-worker-1",
                      argv=["python3", "-c", _QUEUE_BACKUP_SCRIPT, sha]))
    for host in ACTIVATION_HOSTS:
        fetch = ["git", "-C", tree, "fetch", "-q", "origin"]
        checkout = ["git", "-C", tree, "checkout", "-q", "--detach", sha]
        if host == "vivobook":
            steps.append(Step(3, "swap vivobook to %s" % sha, argv=fetch))
            steps.append(Step(3, "swap vivobook to %s" % sha, argv=checkout))
        else:
            steps.append(Step(3, "swap %s to %s" % (host, sha), host=host,
                              argv=["sh", "-c", " && ".join(
                                  [" ".join(fetch), " ".join(checkout)])]))
    steps.append(Step(4, "restart fleet-queue first (worker1)", host="oracle-worker-1",
                      argv=["systemctl", "--user", "restart", "fleet-queue.service"]))
    steps.append(Step(4, "fleet-queue is active", host="oracle-worker-1",
                      argv=["systemctl", "--user", "is-active", "fleet-queue.service"]))
    steps.append(Step(5, "restart fleet-runner on vivobook",
                      argv=["systemctl", "--user", "restart", "fleet-runner.service"]))
    for host in ("oracle-worker-1", "oracle-main-fleet"):
        steps.append(Step(5, "restart fleet-runner on %s" % host, host=host,
                          argv=["systemctl", "--user", "restart",
                                "fleet-runner.service"]))
    steps.append(Step(6, "restart fleet-cockpit on vivobook",
                      argv=["systemctl", "--user", "restart",
                            "fleet-cockpit.service"]))
    steps.append(Step(6, "fleet-cockpit is active",
                      argv=["systemctl", "--user", "is-active",
                            "fleet-cockpit.service"]))
    for runner in ("vivobook", "worker1", "oracle-main"):
        steps.append(Step(7, "resume %s" % runner, ops_action="resume", runner=runner))
    steps.append(Step(8, "verify: every runner back and healthy",
                      ops_action="preflight"))
    return steps


#: The remote-side sqlite backup: an online backup, then an integrity check.
_QUEUE_BACKUP_SCRIPT = r"""
import os, sqlite3, sys
tag = sys.argv[1]
home = os.path.expanduser('~')
db = os.path.join(home, '.fleet-queue', 'queue.db')
dst = db + '.pre-' + tag
if os.path.exists(dst):
    print('  queue.db backup already present, kept')
else:
    src = sqlite3.connect(db)
    con = sqlite3.connect(dst)
    with con:
        src.backup(con)
    con.close()
    src.close()
ro = sqlite3.connect('file:%s?mode=ro' % dst, uri=True)
integrity = ro.execute('pragma integrity_check').fetchone()[0]
ro.close()
print('  queue.db backup integrity_check = %s' % integrity)
if integrity != 'ok':
    raise SystemExit('queue.db backup integrity_check is %r' % (integrity,))
"""

#: The helper the server deploys into the boss session's own bin directory:
#: ``<vibe-home>/admin-bin/fleet-admin`` (dir 0700, file 0700). It reads its
#: url, its per-conversation token and its conversation id from the turn's
#: environment -- never from argv, never from a prompt -- prints only what the
#: server answers, and never echoes the token.
FLEET_ADMIN_SCRIPT = r'''#!/usr/bin/env python3
"""fleet-admin -- ask the cockpit for one admin action from the boss session.

Usage:
  fleet-admin status | runners | machines | logs --task ID
  fleet-admin apply  [--task ID] [--sha SHA] [--message TEXT]
  fleet-admin push   [--repo agent-orchestrator] [--sha SHA]
  fleet-admin restart --service fleet-cockpit
  fleet-admin activate --sha SHA
  fleet-admin remote --host oracle-worker-1|oracle-main-fleet --command "..."

Read-only verbs answer immediately. A risky verb makes the cockpit show a
plain-words y/n card to the human and waits for it (up to 600 s): on y this
prints the real output of what ran, on n or a timeout it prints
"Cancelled by user" and nothing was executed. The token it presents is the
per-conversation one in $FLEET_ADMIN_TOKEN; it is never printed.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

CONFIRM_WAIT = 600.0
POLL = 0.5


def fail(message, code=2):
    sys.stderr.write("fleet-admin: %s\n" % message)
    raise SystemExit(code)


def request(url, token, path, body=None, timeout=30.0):
    data = None
    headers = {"Authorization": "Bearer " + token}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url + path, data=data, headers=headers,
                                 method="POST" if body is not None else "GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        detail = "HTTP %d" % error.code
        try:
            doc = json.loads(error.read().decode("utf-8") or "{}")
            if isinstance(doc, dict) and isinstance(doc.get("error"), str):
                detail = doc["error"]
        except (UnicodeDecodeError, ValueError, OSError):
            pass
        return error.code, {"error": detail}
    except (urllib.error.URLError, OSError) as error:
        return 0, {"error": "cannot reach the cockpit: %s"
                            % getattr(error, "reason", error)}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleet-admin", add_help=True)
    parser.add_argument("action")
    parser.add_argument("--task", default=None)
    parser.add_argument("--repo", default=None)
    parser.add_argument("--sha", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--service", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--user", default=None)
    parser.add_argument("--command", default=None)
    parser.add_argument("--message", default=None)
    args = parser.parse_args(argv)

    url = os.environ.get("FLEET_ADMIN_URL", "").strip().rstrip("/")
    token = os.environ.get("FLEET_ADMIN_TOKEN", "").strip()
    conversation = os.environ.get("FLEET_ADMIN_CONVERSATION", "").strip()
    if not url or not token or not conversation:
        fail("not running inside the boss conversation")

    detail = {}
    for key in ("task", "repo", "sha", "branch", "service", "host", "user",
                "command", "message"):
        value = getattr(args, key)
        if value:
            detail[key] = value
    status, doc = request(url, token, "/v1/admin/run",
                          {"action": args.action, "detail": detail})
    if status == 200:
        sys.stdout.write(str(doc.get("output") or "") + "\n")
        return 0
    if status != 202:
        fail(str(doc.get("error") or "the cockpit refused the action"))
    confirm = doc.get("confirm") or {}
    confirm_id = str(confirm.get("id") or "")
    if not confirm_id:
        fail("the cockpit answered without a confirmation id")
    sys.stdout.write("waiting for your y/n: %s\n" % confirm.get("summary", "confirm"))
    sys.stdout.flush()
    deadline = time.time() + CONFIRM_WAIT
    while time.time() < deadline:
        status, doc = request(url, token, "/v1/admin/pending/" + confirm_id,
                              timeout=CONFIRM_WAIT)
        if status != 200:
            fail(str(doc.get("error") or "the cockpit refused the poll"))
        state = str(doc.get("status") or "")
        if state == "done":
            sys.stdout.write(str(doc.get("output") or "") + "\n")
            return 0
        if state == "failed":
            fail(str(doc.get("error") or "the action failed"))
        if state in ("cancelled", "expired"):
            sys.stdout.write("Cancelled by user\n")
            return 1
        time.sleep(POLL)
    sys.stdout.write("Cancelled by user (no answer in %ds)\n" % int(CONFIRM_WAIT))
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''
