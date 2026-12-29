"""HTTP server half of the cockpit: projects and conversations over HTTP.

Threat model: this service is a remote-execution channel — every
conversation turn runs the vibe CLI on this machine. Requests need a bearer
token (chat or actions role, digests in a 0600 tokens file); tokens are never
accepted from the query string, never logged, never echoed in responses, and
unknown paths get 404 without a hint. All state lives under --home with 0700
directories and 0600 files. Prompts are user input, so the vibe argv is always
a list, the clone only ever targets --allowed-remotes prefixes over https,
and git runs with GIT_* scrubbed and GIT_TERMINAL_PROMPT=0. Stdlib only.
"""

import argparse
import base64
import binascii
import contextlib
import ctypes
import datetime
import fcntl
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from fleet_cockpit_chat import (
    ACTIVE_TURNS_NAME,
    DEFAULT_RUNAWAY_SECONDS,
    DEFAULT_STALE_TURN_SECONDS,
    FAILED_NOTE,
    ChatConfig,
    ChatEngine,
    ChatError,
    TurnBoard,
)
from fleet_cockpit_admin import (
    ACTIVATION_FOLLOWUP_CHARS,
    ACTIVATION_RUNNERS,
    ACTIVATION_STALE_AFTER,
    COCKPIT_HOSTS,
    CODE_REVIEWS_FILE,
    DEFAULT_CONFIRM_TTL,
    FLEET_ADMIN_SCRIPT,
    AdminError,
    AdminExecutor,
    AdminOps,
    AdminTokens,
    CodeReviewStore,
    ConfirmBoard,
    blocking_runners,
    check_action,
    confirm_notifier,
    chat_notifier,
    is_auto_approved,
    plain_summary,
)
from fleet_cockpit_pending import PendingStore, is_pending_id
from fleet_cockpit_store import (
    CorruptState,
    ProjectConflict,
    StoreError,
    UnknownConversation,
    UnknownProject,
    CockpitStore,
    atomic_write_bytes,
    boss_auto_default,
    load_runner_projects,
    project_repos,
    repo_name_for,
    trim_boss_auto_seen,
    validate_project_name,
)
from fleet_cockpit_agy import AgyRunner, AgySessions
from fleet_cockpit_claude import (DEFAULT_EFFORT as CLAUDE_DEFAULT_EFFORT,
                                  DEFAULT_MODEL as CLAUDE_DEFAULT_MODEL,
                                  ClaudeRunner, ClaudeSessions)
from fleet_cockpit_vibe import (ConfirmWaits, ProviderUnavailableError,
                                SessionEnvMixin, VibeFailure, VibeRunner, tail)
import fleet_ai_config
import fleet_cockpit_chat
import fleet_notes
import queue_client
import redact

AGY_SESSIONS_NAME = "agy_sessions.json"
CLAUDE_SESSIONS_NAME = "claude_sessions.json"
#: Where the detached activation helper leaves the note the restarted cockpit
#: owes every chat the drain refused (0600, removed once delivered).
ACTIVATION_NOTICES_NAME = "activation_notices.json"
#: What a chat is told while an activation is waiting for the live turns to
#: finish. Plain words: nothing was killed, the chat only has to ask again.
ACTIVATION_DRAINING_MESSAGE = ("fleet update in progress — restarting once live "
                               "chats finish; try again in a moment")
MAX_BODY = 1024 * 1024
DRAIN_CAP = 16 * 1024 * 1024
MAX_MESSAGE_CHARS = 20000
MAX_NOTE_CHARS = 4000
LOG_CAP_BYTES = 256 * 1024
CLONE_TIMEOUT = 600
GIT_TIMEOUT = 15
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_RUNNER_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_WILDCARD_HOSTS = ("", "0.0.0.0", "::", "*")
_METHODS = {"GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH"}
# Machine pause/resume actions (mapped onto the queue's typed /v1/actions).
MACHINE_ACTIONS = ("pause", "resume")
# The sidebar reserves this label for its "every project" tab, so a project
# may not take it: the two tabs would otherwise render alike and filter alike.
RESERVED_PROJECT_NAMES = ("all",)
# The submit spool: one JSON line per task a session submitted through
# fleet-submit, {"session": <vibe session id>, "task_id": <id>}, drained by
# the turn that owns the session and recorded on the conversation.
SUBMIT_SPOOL_NAME = "submit-spool.jsonl"
# The spool is written by TWO processes: this server drains it (read, then
# rewrite) while fleet-submit — a separate process started by the session —
# appends to it. The in-process state.spool_lock cannot serialize against
# that, so both sides additionally hold an exclusive flock on
# <spool>.lock. The lock lives on a separate, never-replaced file because
# the drain swaps the spool's own inode (atomic tmp+replace), so a lock on
# the spool itself would stop being shared after the first drain — the same
# reason runner_registry locks a .lock sidecar. Never truncate or rewrite
# the spool without holding this lock on both sides.
SUBMIT_SPOOL_LOCK_SUFFIX = ".lock"
# Per-subprocess chunk size handed to vibe's --max-turns. A message that needs
# more is continued silently by the chat engine, so this only bounds one
# subprocess run.
VIBE_CHUNK_MAX_TURNS = 100
# How many recorded task ids GET /v1/conversations/{id} resolves and returns.
TASKS_SHOWN_MAX = 5
# The live agents panel: how long one queue call may take before the panel
# answers from what the server already knows, how many log lines one agent's
# log returns and how long each of them may be.
QUEUE_AGENT_TIMEOUT = 3.0
AGENT_LOG_TAIL_LINES = 200
AGENT_LOG_LINE_CHARS = 400
# How long one per-provider quota answer is reused. The usage strip is
# repainted on every conversation load, every finished turn and every settings
# change, so a probe (a provider CLI, say) must never run once per poll; 30 s is
# short enough that "remaining" never lies about a plan that just moved.
QUOTA_CACHE_SECONDS = 30.0
# Where the vibe CLI writes a session's own files, relative to its home: the
# session's meta.json and context-breakdown.json are the honest sources of its
# real context size (see vibe_session_context_tokens).
VIBE_SESSION_ROOTS = ("logs/session/unified", "logs/session/active",
                      "logs/session")
# The keys of a vibe context-breakdown.json that are metadata, not parts of the
# prompt: summing one of them would double-count the total or add a wall clock
# to a token count (see vibe_session_context_tokens).
VIBE_BREAKDOWN_META_KEYS = ("total", "totals", "limit", "max", "timestamp",
                            "time", "updated", "created", "session_id", "model",
                            "provider", "context_window", "window", "remaining")
# How every fresh-session row the chat engine writes begins: a rollover, or a
# switch of provider/model/effort. Any other system row is a mid-session note,
# not a boundary (see current_session_messages).
FRESH_SESSION_PREFIX = "started a fresh session"
_GIT_REPO_OVERRIDE_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_SUPER_PREFIX",
)
_IDENTITY = re.compile(r"(.+?)\s*<([^<>\s]+@[^<>\s]+)>")
DEFAULT_GIT_IDENTITY = "blackdragoon26 <sankalp.jha9643@gmail.com>"
# A long-running server hands its environment to every process it spawns
# through /proc/<pid>/environ while it is dumpable, and this one holds queue
# tokens and provider credentials no chat subprocess may read back.
# PR_SET_DUMPABLE 0 closes that door for the whole life of the process; execve
# resets the flag in the child, so subprocesses keep their own environment.
PR_SET_DUMPABLE = 4


def _harden_process_procfs():
    """Best effort prctl(PR_SET_DUMPABLE, 0) for this process: True when it is
    non-dumpable afterwards. False -- never an exception -- on a platform without
    prctl or a libc without the symbol, so startup cannot be broken by it."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_DUMPABLE, ctypes.c_ulong(0), 0, 0, 0) >= 0
    except (AttributeError, OSError, TypeError, ValueError):
        return False


class HttpError(Exception):
    """A request-scoped failure with an HTTP status and a safe message.

    ``payload`` carries extra JSON keys the client needs alongside the error
    (a 409 busy answers the live ``turn`` so a TUI can attach to it instead of
    retrying blindly)."""

    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.message = " ".join(str(message).split())
        self.payload = dict(payload or {})


def parse_project_urls(raw):
    """The repository urls one create/add request names, in order, deduped.

    ``raw`` is one url, a list of them, or a string holding several separated
    by newlines, commas or spaces (what a pasted block or the TUI's one url
    field carries). None or blank means no url at all: a local project.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        chunks = [chunk for chunk in re.split(r"[,\s]+", raw) if chunk]
    elif isinstance(raw, list):
        chunks = []
        for item in raw:
            if not isinstance(item, str):
                raise HttpError(400, "url must be a string, a list of strings or null")
            chunks.extend([chunk for chunk in re.split(r"[,\s]+", item) if chunk])
    else:
        raise HttpError(400, "url must be a string, a list of strings or null")
    urls = []
    for url in chunks:
        if url not in urls:
            urls.append(url)
    return urls


def fail(reason):
    sys.stderr.write("cockpit_server: %s\n" % reason)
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
    return host


def resolve_bind_hosts(names):
    """Validate every --host entry and drop duplicates, keeping the order."""
    hosts = []
    for name in names:
        check_bind_host(name)
        if name not in hosts:
            hosts.append(name)
    return hosts


# -- tokens ---------------------------------------------------------------


def load_tokens(path):
    """Parse and validate the cockpit tokens file; refuse (exit 2) on any
    problem. The file is {"chat": [...], "actions": [...]} of sha256 hex
    digests and must not be readable or writable by group or others."""
    expanded = os.path.abspath(os.path.expanduser(str(path)))
    try:
        mode = os.stat(expanded).st_mode
    except OSError as error:
        fail("cannot stat tokens file: %s" % error.strerror)
    if mode & 0o077:
        fail("tokens file must not be readable or writable by group or others")
    try:
        with open(expanded, "r", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as error:
        fail("cannot read tokens file: %s" % error)
    try:
        doc = json.loads(text)
    except ValueError as error:
        fail("tokens file is not valid JSON: %s" % error)
    if not isinstance(doc, dict) or set(doc) != {"chat", "actions"}:
        fail('tokens file must be {"chat": [...], "actions": [...]}')
    entries = []
    seen = {}
    for role in ("chat", "actions"):
        if not isinstance(doc[role], list):
            fail('"%s" must be a list of sha256 hex digests' % role)
        for digest in doc[role]:
            if not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
                fail('"%s" entries must be sha256 hex digests' % role)
            if digest in seen and seen[digest] != role:
                fail("a token digest appears in more than one role")
            seen[digest] = role
            entries.append((digest, role))
    return entries


def dialable(address):
    """The address the installed helper can dial for a bound listener: a
    wildcard bind is reached over loopback, and a bare IPv6 address is
    bracketed for a url."""
    text = str(address or "")
    if text in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    if ":" in text and not text.startswith("["):
        return "[%s]" % text
    return text


def lookup_token(entries, digest):
    """Return the role for a presented token's digest, else None."""
    for known, role in entries:
        if hmac.compare_digest(known, digest):
            return role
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


# -- remote url rules (same shape as runner.py) ----------------------------


def is_valid_remote_url(url):
    """True when url is a valid https remote URL: starts with 'https://',
    not starting with '-', no userinfo, no '..', no query/fragment, no
    whitespace or control chars, non-empty host and path."""
    if not isinstance(url, str) or not url or url.startswith("-"):
        return False
    if not url.startswith("https://"):
        return False
    if "?" in url or "#" in url or "\\" in url:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in url):
        return False
    if ".." in url or ".." in urllib.parse.unquote(url):
        return False
    rest = url[len("https://"):]
    slash = rest.find("/")
    if slash <= 0:
        return False
    authority = rest[:slash]
    path = rest[slash + 1:]
    if not authority or "@" in authority or authority.endswith(":") or not path or "//" in rest:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return False
    if (parsed.scheme != "https" or parsed.username is not None
            or parsed.password is not None):
        return False
    if not parsed.hostname or parsed.query or parsed.fragment:
        return False
    return True


def is_valid_remote_prefix(prefix):
    """True when prefix starts with 'https://' and ends with '/', with a
    valid host and no userinfo, '..', query, fragment, or whitespace."""
    if (not isinstance(prefix, str) or not prefix.startswith("https://")
            or not prefix.endswith("/")):
        return False
    if "?" in prefix or "#" in prefix or "\\" in prefix:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in prefix):
        return False
    if ".." in prefix or ".." in urllib.parse.unquote(prefix):
        return False
    rest = prefix[len("https://"):]
    slash = rest.find("/")
    if slash <= 0:
        return False
    authority = rest[:slash]
    if not authority or "@" in authority or authority.endswith(":") or "//" in rest:
        return False
    try:
        parsed = urllib.parse.urlsplit(prefix)
        _ = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment)


def is_allowed_remote_url(url, prefixes):
    """True when url passes validation and starts with an allowed prefix."""
    if not prefixes or not is_valid_remote_url(url):
        return False
    for prefix in prefixes:
        if (is_valid_remote_prefix(prefix) and url.startswith(prefix)
                and len(url) > len(prefix)):
            return True
    return False


def load_allowed_remotes(path):
    """Read {"prefixes": [...]} from --allowed-remotes into a tuple of valid
    prefixes; () when unset or unusable (then no remote clone is allowed)."""
    if not path:
        return ()
    file_path = os.path.abspath(os.path.expanduser(str(path)))
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return ()
    if not isinstance(doc, dict) or not isinstance(doc.get("prefixes"), list):
        return ()
    return tuple(p for p in doc["prefixes"] if is_valid_remote_prefix(p))


# -- git -------------------------------------------------------------------


def _decode(data):
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")


def clean_git_env(environ=None):
    """Copy environ with every GIT_* variable removed and GIT_TERMINAL_PROMPT=0."""
    src = os.environ if environ is None else environ
    env = {k: v for k, v in src.items() if not k.startswith("GIT_")}
    for key in _GIT_REPO_OVERRIDE_VARS:
        env.pop(key, None)
    env.pop("FLEET_QUEUE_TOKEN", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(argv, cwd=None, timeout=GIT_TIMEOUT):
    return subprocess.run(argv, cwd=cwd, env=clean_git_env(), stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=timeout)


def remove_tree(path):
    shutil.rmtree(path, ignore_errors=True)


class GitError(Exception):
    pass


def git_clone(url, dest, timeout=CLONE_TIMEOUT):
    """git clone --quiet -- <url> <dest> with a scrubbed env; returns the real
    path of the new work tree. On failure the destination is removed."""
    if os.path.lexists(dest):
        raise GitError("destination already exists: %s" % dest)
    proc = run_git(["git", "clone", "--quiet", "--", url, dest], timeout=timeout)
    if proc.returncode != 0:
        remove_tree(dest)
        detail = tail(_decode(proc.stderr)) or ("git clone exited %d" % proc.returncode)
        raise GitError("git clone failed: %s" % detail)
    return os.path.realpath(dest)


def git_init_local(dest, name, identity):
    """git init -b main + README.md + .gitignore + one commit with the given
    identity. Never pushes, never runs gh."""
    user_name, user_email = identity
    proc = run_git(["git", "init", "-q", "-b", "main", dest], timeout=CLONE_TIMEOUT)
    if proc.returncode != 0:
        remove_tree(dest)
        detail = tail(_decode(proc.stderr)) or ("git init exited %d" % proc.returncode)
        raise GitError("git init failed: %s" % detail)
    with open(os.path.join(dest, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("# %s\n" % name)
    with open(os.path.join(dest, ".gitignore"), "w", encoding="utf-8") as handle:
        handle.write(".venv/\n__pycache__/\n*.pyc\n")
    proc = run_git(["git", "-C", dest, "add", "-A"])
    if proc.returncode != 0:
        remove_tree(dest)
        raise GitError("git add failed: %s" % (tail(_decode(proc.stderr)) or "exit %d" % proc.returncode))
    proc = run_git(["git", "-C", dest,
                    "-c", "user.name=%s" % user_name,
                    "-c", "user.email=%s" % user_email,
                    "-c", "commit.gpgsign=false",
                    "commit", "-q", "-m", "chore: start %s" % name])
    if proc.returncode != 0:
        remove_tree(dest)
        detail = tail(_decode(proc.stderr)) or ("git commit exited %d" % proc.returncode)
        raise GitError("git commit failed: %s" % detail)
    return os.path.realpath(dest)


def parse_git_identity(identity):
    found = _IDENTITY.fullmatch(str(identity).strip())
    if not found:
        fail("--git-identity must look like 'Name <email@example.com>'")
    return found.group(1), found.group(2)


def fork_url(url, fork_owner):
    """The operator's own fork of one https repository, or None.

    Only a plain ``https://host/owner/name`` url is rewritten: a deeper path, a
    url that is already the fork's, or no configured fork owner keeps the clone
    on the url it came from. Nothing is fetched or pushed here.
    """
    owner = str(fork_owner or "").strip()
    if not owner or not is_valid_remote_url(url):
        return None
    parts = urllib.parse.urlsplit(url)
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) != 2:
        return None
    if segments[0].casefold() == owner.casefold():
        return None
    candidate = "%s://%s/%s/%s" % (parts.scheme, parts.netloc, owner, segments[1])
    return None if candidate == url else candidate


def _normalize_remote_url(url):
    """One comparable spelling of a remote url for identity checks.

    Whitespace goes, a trailing ``/`` and ``.git`` go, and the scheme and
    hostname are lowercased while the path stays exactly as written: the same
    remote written as ``.../p4c``, ``.../p4c.git`` or ``.../p4c/`` compares
    equal, while a different owner or repository never does.
    """
    text = str(url or "").strip()
    while text.endswith("/"):
        text = text[:-1]
    if text.endswith(".git"):
        text = text[:-4]
    while text.endswith("/"):
        text = text[:-1]
    parts = urllib.parse.urlsplit(text)
    if not parts.scheme and not parts.netloc:
        return text
    netloc = parts.netloc
    userinfo, at, host = netloc.rpartition("@")
    netloc = (userinfo + at if at else "") + host.lower()
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment))


def git_remote_exists(url, timeout=GIT_TIMEOUT):
    """True when ``git ls-remote`` reaches ``url`` cleanly without prompting."""
    if not is_valid_remote_url(url):
        return False
    try:
        proc = run_git(["git", "ls-remote", "--quiet", "--", url], timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def add_upstream_remote(repo, upstream_url):
    """Attach ``upstream`` pointing at the original repository URL."""
    proc = run_git(["git", "-C", repo, "remote", "add", "upstream", upstream_url])
    if proc.returncode != 0:
        detail = tail(_decode(proc.stderr)) or ("git remote add exited %d" % proc.returncode)
        raise GitError("cannot set the upstream remote: %s" % detail)


def set_repo_remotes(repo, url, fork_owner):
    """``origin`` = the operator's fork, ``upstream`` = the original repository.

    A fresh clone has origin on the url it came from. With a fork owner
    configured that url moves to ``upstream`` and the fork becomes ``origin``,
    the pair a worker and the push rules expect; with none the clone keeps the
    single origin it has always had. Returns ``(origin, upstream)`` for the
    project record. Never fetches, pushes or forces anything.
    """
    fork = fork_url(url, fork_owner)
    if not fork:
        return str(url or ""), None
    proc = run_git(["git", "-C", repo, "remote", "rename", "origin", "upstream"])
    if proc.returncode != 0:
        detail = tail(_decode(proc.stderr)) or ("git remote rename exited %d" % proc.returncode)
        raise GitError("cannot set the upstream remote: %s" % detail)
    proc = run_git(["git", "-C", repo, "remote", "add", "origin", fork])
    if proc.returncode != 0:
        detail = tail(_decode(proc.stderr)) or ("git remote add exited %d" % proc.returncode)
        raise GitError("cannot set the origin remote: %s" % detail)
    return fork, url


def project_ready(repo):
    """True when repo exists, is a git work tree and has at least one commit."""
    if not repo or not os.path.isdir(repo):
        return False
    try:
        proc = run_git(["git", "-C", repo, "rev-parse", "--is-inside-work-tree"])
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0 or _decode(proc.stdout).strip() != "true":
        return False
    try:
        proc = run_git(["git", "-C", repo, "rev-parse", "--verify", "-q", "HEAD"])
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def git_branch(repo):
    try:
        proc = run_git(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    branch = _decode(proc.stdout).strip()
    return branch or None


def repo_context(repos):
    """One line per repository of a multi-repo project, for a chat header.

    Each line carries the name the queue knows the repository by, the path it
    is checked out at and the two remotes a worker fetches and pushes through,
    so a conversation can name the right repository in one ``fleet-submit
    --repo <name>`` without reading anything.
    """
    lines = ["Repositories in this project (name path origin upstream):"]
    for entry in repos or []:
        lines.append("  %s %s origin=%s upstream=%s" % (
            entry.get("name") or "?",
            entry.get("path") or "(none)",
            entry.get("origin") or entry.get("url") or "(none)",
            entry.get("upstream") or "(none)"))
    return lines


#: What a chat is told about tests, in the same words for every project.
BRIEF_TESTS = ("The --acceptance command runs after the worker anyway, so ask in the "
               "BRIEF for one test file to be run at most, never the whole suite.")
REPORT_TESTS = ("When you report a test run, paste the real last line of its output "
                "(like \"FAILED (failures=7)\"), failures too, never your own count.")
#: Plain-words reply rule applied to every chat (coding, planning, and boss).
PLAIN_REPLY_RULE = (
    "Reply in plain words, at most 8 short lines: what happened, what it means, "
    "and what you need from the user. Refer to tasks by their short name "
    "(never raw IDs), omit file links or function names unless asked, and "
    "never say done on code you wrote yourself before another model reviewed it."
)
#: Guidance for keeping chats responsive while long builds run.
LONG_JOB_RULE = (
    "Long jobs: never sit waiting or block the chat on a long build -- queue "
    "it with fleet-submit (wakes automatically when done) or run it in the "
    "background (detached to a log file), report that it started, and stop immediately."
)
#: How a chat queues work that needs the GPU laptop, and what it does with the
#: privileged-container answer -- two lines, the same words in every header.
GPU_RULE = (
    "GPU jobs: add --require-tag gpu, plus --require-tag linux-container only "
    "for a Linux container job (the BRIEF has gpu-image: or gpu-dockerfile:, "
    "and gpu-run:); add --work-limit SEC when needed and omit --acceptance, "
    "since reviewers have no GPU."
)
GPU_PRIVILEGED_RULE = (
    "A GPU task just waits in the queue while the laptop is off: never cancel "
    "it or resend it. With gpu-privileged: yes the GPU runner runs no container "
    "and returns a fleet gpu allow command for the human: show that exact "
    "command to them and never run it yourself."
)


def build_preamble(project_name, repo, is_boss=False, repos=None):
    """Small context header for the first message of a conversation: project
    name, absolute repo path, branch and one literal, copy-pasteable
    `fleet-submit` command template. No file contents and no top-level
    listing (the listing invited repo archaeology and, with the queueing rules
    below, ate the 15-line cap). At most ~15 lines, plus one line per
    repository once a project holds several.

    ``is_boss`` is the pinned ``boss`` conversation: it alone gets the
    ``fleet-admin`` instructions and the plain-words confirmation rule. Every
    other conversation keeps exactly the coding-only header below and has no
    admin helper at all.

    ``repos`` is the project's repository list: a project that holds more than
    one names every repository (name, path, remotes) where a single-repo
    project names its one repository and branch.
    """
    if is_boss:
        return _boss_preamble(project_name, repo, repos)
    lines = ["Project: %s" % project_name]
    if repos:
        lines.extend(repo_context(repos))
    else:
        usable = bool(repo) and os.path.isdir(repo)
        lines.append("Repository: %s" % (repo or "(none)"))
        lines.append("Branch: %s" % (git_branch(repo) if usable else "unknown"))
    lines.append("The fleet queue is available through this cockpit server "
                 "(projects and tasks over HTTP). Fleet notes live here too: "
                 "propose one with fleet-note-suggest --scope <project|global> "
                 "--reason \"...\" --text \"...\", never by editing the notes "
                 "file yourself.")
    lines.append("Queue the work with fleet-submit. When the user asks to create "
                 "or queue a task, call it on your very first tool call, exactly "
                 "like this, and always pass a short human-readable --title "
                 "(a few words like \"bpfilter: fix number parsing\", never the "
                 "brief) so the fleet view can name it:")
    lines.append("Add --arch amd64 (routes to vivobook), --machine <name> "
                 "(pins to one machine; waits while offline), or --report "
                 "(read-only/report task, finishes as done with no code "
                 "changes and returns its report).")
    lines.append('fleet-submit --repo %s --task-file - --paths "a.py b.py" '
                 '--acceptance "<cmd>" --title "<short task name>" <<\'BRIEF\''
                 % (repos[0].get("name") if repos else project_name))
    lines.append("<the brief: what to change, where, and how to check it>")
    lines.append("BRIEF")
    lines.append("Do not run git, grep, cat, ls, ps or curl, and do not read "
                 "repository files before queueing: the fleet workers do the "
                 "reading and the coding.")
    lines.append("Put any \"check whether X is supported\" or \"find how Y works\" "
                 "instruction inside the BRIEF; the worker investigates it. "
                 + BRIEF_TESTS + " " + REPORT_TESTS)
    lines.append(LONG_JOB_RULE)
    lines.append(GPU_RULE)
    lines.append(GPU_PRIVILEGED_RULE)
    lines.append(PLAIN_REPLY_RULE)
    return "\n".join(lines[:15 + len(repos or ())])


def build_plan_preamble(project_name, repo, repos=None):
    """The header a read-only planner conversation starts its session with.

    Claude answering a project conversation plans: it may read and search the
    repository, and it has no ``fleet-submit``, no admin helper and no way to
    edit anything. The header says exactly that instead of handing it the
    queue-submission template a coding conversation gets. At most ~10 lines,
    plus one line per repository of a multi-repo project (``repos``).
    """
    usable = bool(repo) and os.path.isdir(repo)
    lines = ["Project: %s" % project_name]
    if repos:
        lines.extend(repo_context(repos))
    else:
        lines.append("Repository: %s" % (repo or "(none)"))
        lines.append("Branch: %s" % (git_branch(repo) if usable else "unknown"))
    lines.extend([
        "You are in a read-only planning conversation with the human: read and "
        "search the repository (Read, Glob, Grep) and think the design through "
        "with them.",
        "You cannot edit files, run commands, queue tasks or push anything, and "
        "no admin action exists here.",
        "Answer with the plan, the trade-offs and the questions worth settling "
        "before any code is written; the human decides what gets built and "
        "queues it.",
        PLAIN_REPLY_RULE,
    ])
    return "\n".join(lines[:10 + len(repos or ())])


def _boss_preamble(project_name, repo, repos=None):
    """The pinned ``boss`` header: the same coding-only rules, plus the guarded
    admin helper and the plain-words confirmation rule. At most ~15 lines, plus
    one line per repository of a multi-repo project (``repos``)."""
    lines = ["Project: %s" % project_name]
    if repos:
        lines.extend(repo_context(repos))
    else:
        lines.append("Repository: %s" % (repo or "(none)"))
    lines.extend([
        "You are the boss conversation, the only one with admin powers; normal "
        "coding tasks still go through fleet-submit exactly as below and never "
        "need a confirmation, and a lasting note is proposed with "
        "fleet-note-suggest --scope <project|global> --reason \"...\" --text "
        "\"...\" (never edit a notes file yourself).",
        "Admin work goes through fleet-admin: status, runners, machines, logs "
        "(read-only, answered at once), and apply, push, restart, activate, "
        "remote (risky; --task accepts a task name or ID). A risky call shows "
        "a plain-words y/n card; tell the human in one short sentence, check a "
        "still-pending one with fleet-admin wait --confirm-id ID, and never "
        "retry a cancelled action.",
        "apply, push and activate are auto-approved with no card in this "
        "conversation, for agent-orchestrator only; every other project and "
        "every restart/remote still waits for the human's y/n.",
        "Hard rules, refused in code: never Myprod; only agent-orchestrator is "
        "ever pushed (never bpfilter, hami or upstream repos); never force "
        "push; never sudo; never ~/.ssh, /etc, /boot, /mnt/backup; oracle-main "
        "only as user fleet; commits are blackdragoon26 "
        "<sankalp.jha9643@gmail.com>, always signed off (-s), never with AI "
        "attribution.",
        'fleet-submit --repo %s --task-file - --paths "a.py b.py" '
        '--acceptance "<cmd>" --title "<short task name>" <<\'BRIEF\''
        % (repos[0].get("name") if repos else project_name),
        "Add --arch amd64 (routes to vivobook), --machine <name> (pins to one "
        "machine; waits while offline), or --report (read-only/report task, "
        "finishes as done with no code changes and returns its report).",
        "<the brief: what to change, where, and how to check it>",
        "BRIEF",
        "Queue work with fleet-submit on your first tool call with a short "
        "human-readable --title (like \"bpfilter: fix number parsing\"); do "
        "not run git, grep, cat, ls or curl, and do not read repo files before "
        "queueing. Put checks in the BRIEF. " + BRIEF_TESTS + " " + REPORT_TESTS,
        LONG_JOB_RULE,
        GPU_RULE,
        GPU_PRIVILEGED_RULE,
        PLAIN_REPLY_RULE,
    ])
    return "\n".join(lines[:15 + len(repos or ())])


def _lock_runner_projects(path):
    """Resolve symlinks on ``path`` and acquire an exclusive advisory lock on
    its sibling ``.<basename>.lock`` file (shared with ``runner.py``)."""
    raw_path = os.path.abspath(os.path.expanduser(str(path)))
    file_path = os.path.realpath(raw_path)
    parent = os.path.dirname(file_path) or "."
    os.makedirs(parent, exist_ok=True)
    lock_path = os.path.join(parent, ".%s.lock" % os.path.basename(file_path))
    lock_fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
    except Exception:
        lock_fh.close()
        raise
    return file_path, lock_fh


def _unlock_runner_projects(lock_fh):
    if lock_fh is None:
        return
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        lock_fh.close()
    except OSError:
        pass


def append_runner_project(path, name, repo):
    """Append {"name", "path"} to the runner's projects file atomically,
    preserving its mode (0600 for a new file). Skipped when the name is
    already listed, with this path or another. The file is only created when it
    does not exist: an unreadable or differently shaped file is refused, never
    replaced, because that file is another component's registry."""
    try:
        file_path, lock_fh = _lock_runner_projects(path)
    except OSError as error:
        raise ValueError("runner projects file %s is unreadable: %s"
                         % (path, error))
    try:
        try:
            mode = os.stat(file_path).st_mode & 0o777
        except OSError:
            mode = 0o600
        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except FileNotFoundError:
            doc = {"projects": []}
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise ValueError("runner projects file %s is unreadable: %s"
                             % (file_path, error))
        if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
            raise ValueError("runner projects file %s has no projects list"
                             % (file_path,))
        for entry in doc["projects"]:
            if isinstance(entry, dict) and entry.get("name") == name:
                return False
        doc["projects"].append({
            "name": name,
            "path": repo,
            "instance_id": uuid4().hex[:16],
        })
        atomic_write_bytes(file_path, json.dumps(doc).encode("utf-8"))
        os.chmod(file_path, mode)
        return True
    finally:
        _unlock_runner_projects(lock_fh)


def remove_runner_projects(path, names):
    """Remove entries whose ``name`` is in ``names`` from the runner projects
    file atomically, preserving its mode. Missing files are a no-op."""
    targets = {str(n) for n in (names or ()) if n and n != "agent-orchestrator"}
    if not path or not targets:
        return False
    try:
        file_path, lock_fh = _lock_runner_projects(path)
    except OSError:
        return False
    try:
        try:
            mode = os.stat(file_path).st_mode & 0o777
        except OSError:
            return False
        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
            return False
        if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
            return False
        before = len(doc["projects"])
        doc["projects"] = [
            entry for entry in doc["projects"]
            if not (isinstance(entry, dict) and entry.get("name") in targets)
        ]
        if len(doc["projects"]) == before:
            return False
        atomic_write_bytes(file_path, json.dumps(doc).encode("utf-8"))
        os.chmod(file_path, mode)
        return True
    finally:
        _unlock_runner_projects(lock_fh)


# -- queue registration ------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects on the queue either."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class QueueUnreachable(Exception):
    """The queue could not be reached; registration is best-effort."""


class QueueRejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class QueueRegistrar:
    """POST /v1/projects {"name", "url"} on the shared queue with the submit
    token, mirroring queue_client.py: Bearer header only, no proxies, no
    redirects, the token never logged. ``unregister`` is the matching rollback
    for a row this client created itself ("POST /v1/projects/unregister")."""

    def __init__(self, url, token, timeout=10.0):
        self.url = str(url).rstrip("/")
        self._token = token
        self._timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def _request(self, method, path, body=None):
        """One queue request; returns ``(status, raw bytes)``. Raises
        QueueRejected(status, message) on any non-2xx answer and
        QueueUnreachable when the queue cannot be reached. The token only ever
        travels in the Bearer header, and is scrubbed from any message."""
        data = None
        headers = {"Authorization": "Bearer " + self._token}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers=headers)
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
            message = "HTTP %d" % status
            try:
                doc = json.loads(raw.decode("utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("error"), str):
                    message = doc["error"]
            except (UnicodeDecodeError, ValueError):
                pass
            if self._token and self._token in message:
                message = message.replace(self._token, "<redacted>")
            raise QueueRejected(status, message)
        except (urllib.error.URLError, OSError) as error:
            raise QueueUnreachable(str(getattr(error, "reason", error))) from None

    def register(self, name, url):
        """Register one project. True when the queue created the row (201),
        False when it already held it (200): only a row this call created may
        ever be unregistered again."""
        status, _ = self._request("POST", "/v1/projects",
                                  {"name": name, "url": url})
        return status == 201

    def list_projects(self):
        """The project rows the queue holds (``GET /v1/projects``).

        Used to catch up on projects this cockpit stored while the queue was
        away: a malformed answer is as useless as an unreachable queue, so it
        raises QueueUnreachable instead of returning a guess.
        """
        _, raw = self._request("GET", "/v1/projects")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueUnreachable("queue sent an unreadable project list") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
            raise QueueUnreachable("queue sent no project list")
        return [entry for entry in doc["projects"] if isinstance(entry, dict)]

    def unregister(self, name):
        """Drop a project row this client created; returns the queue's
        ``{"name", "unregistered"}`` answer."""
        _, raw = self._request("POST", "/v1/projects/unregister", {"name": name})
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {"name": name, "unregistered": False}
        return doc if isinstance(doc, dict) else {"name": name, "unregistered": False}


def load_queue_token(path):
    """Best-effort load of a queue token file (mode check, strip, non-empty).
    Returns None when unset or unusable — the caller warns and skips
    registration. The value is never logged."""
    if not path:
        return None
    expanded = os.path.abspath(os.path.expanduser(str(path)))
    try:
        mode = os.stat(expanded).st_mode
    except OSError:
        return None
    if mode & 0o077:
        return None
    try:
        with open(expanded, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


# -- task actions on the queue (prepare/confirm handshake) -------------------


class QueueActions:
    """Read one task and run destructive task actions on the shared queue,
    using only the server-held tokens: the actions token for
    cancel/requeue/log/task reads, the submit token for the derived task of a
    note-requeue. A token from a request body or header is never used, never
    logged, and redacted from any queue error message.

    The per-task paths (``/v1/tasks/{id}/cancel`` etc.) are primary; a queue
    that answers 404 for them falls back to the typed ``POST /v1/actions``
    route, and the log falls back to ``GET /v1/tasks/{id}`` rendered as text.
    """

    def __init__(self, url, actions_token, submit_token=None, timeout=10.0):
        self.url = str(url).rstrip("/")
        self._actions_token = actions_token
        self._submit_token = submit_token
        self._timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def _clean(self, text, token):
        text = " ".join(str(text).split())
        if token and token in text:
            text = text.replace(token, "<redacted>")
        return text

    def _request(self, method, path, body, token, timeout=None):
        """One queue request; returns (status, raw bytes). Raises
        QueueRejected(status, message) on any non-2xx and QueueUnreachable
        when the queue cannot be reached. ``timeout`` bounds one call more
        tightly than the client's own (the agents panel must never wait on a
        wedged queue)."""
        if not token:
            raise QueueUnreachable("the queue token is not configured")
        data = None
        headers = {"Authorization": "Bearer " + token}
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
            message = "HTTP %d" % status
            try:
                doc = json.loads(raw.decode("utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("error"), str):
                    message = doc["error"]
            except (UnicodeDecodeError, ValueError):
                pass
            raise QueueRejected(status, self._clean(message, token))
        except (urllib.error.URLError, OSError) as error:
            raise QueueUnreachable(
                self._clean(str(getattr(error, "reason", error)), token)) from None
        return status, raw

    def _task_path(self, task_id, suffix=""):
        return "/v1/tasks/" + urllib.parse.quote(str(task_id), safe="") + suffix

    def _post_task_verb(self, task_id, verb):
        """POST /v1/tasks/{id}/{verb} with the actions token; on a 404 from a
        queue without the per-task route, POST /v1/actions instead."""
        try:
            self._request("POST", self._task_path(task_id, "/" + verb), {},
                          self._actions_token)
        except QueueRejected as error:
            if error.status != 404:
                raise
            self._request("POST", "/v1/actions",
                          {"action": verb, "task_id": task_id}, self._actions_token)

    def cancel(self, task_id):
        self._post_task_verb(task_id, "cancel")

    def requeue(self, task_id):
        self._post_task_verb(task_id, "requeue")

    def mark_applied(self, task_id):
        """POST /v1/actions {"action": "mark_applied", "task_id": ...}: close a
        ready task whose patch landed in a repository. The typed route is the
        only one -- there is no per-task ``/applied`` path to fall back from --
        and it is idempotent on the queue's side."""
        self._request("POST", "/v1/actions",
                      {"action": "mark_applied", "task_id": task_id},
                      self._actions_token)

    def list_runners(self):
        """GET /v1/runners with the actions token -> the queue's runner list
        (a bare JSON array of runner dicts)."""
        _status, raw = self._request("GET", "/v1/runners", None, self._actions_token)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, list):
            raise QueueRejected(0, "malformed answer from the queue")
        return [entry for entry in doc if isinstance(entry, dict)]

    def find_runner(self, runner):
        """The runner's dict from GET /v1/runners, or None when the queue
        has never seen that runner."""
        for entry in self.list_runners():
            if entry.get("runner") == runner:
                return entry
        return None

    def runner_action(self, runner, action):
        """POST /v1/actions {"action": "pause_runner"|"resume_runner",
        "runner": runner} with the actions token — the queue's typed action
        route for pausing/resuming one machine."""
        verb = {"pause": "pause_runner", "resume": "resume_runner"}[action]
        self._request("POST", "/v1/actions",
                      {"action": verb, "runner": runner}, self._actions_token)

    def list_tasks(self):
        """GET /v1/tasks with the actions token -> the queue's task list."""
        _status, raw = self._request("GET", "/v1/tasks", None, self._actions_token)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, list):
            raise QueueRejected(0, "malformed answer from the queue")
        return [entry for entry in doc if isinstance(entry, dict)]

    def benches(self, timeout=None):
        """GET /v1/benches -> ``{provider: bench_until}`` (float epoch seconds).

        Delegates to :meth:`queue_client.QueueClient.benches` using the
        server-held token so 404/transport-reset handling stays in one place.
        """
        token = self._actions_token or self._submit_token
        if not token:
            raise QueueUnreachable("the queue token is not configured")
        client = object.__new__(queue_client.QueueClient)
        client.url = self.url
        client._timeout = self._timeout if timeout is None else timeout
        client._token = token
        client._opener = self._opener
        try:
            return client.benches()
        except queue_client.QueueError as error:
            if error.status == 0:
                raise QueueUnreachable(error.message) from None
            raise QueueRejected(error.status, error.message) from None

    def update_queued_ai(self, project, ai):
        """Switch waiting (``queued``) tasks in ``project`` to ``ai`` settings."""
        _status, raw = self._request(
            "POST", "/v1/actions",
            {"action": "update_queued_ai", "project": project or "", "ai": ai},
            self._actions_token,
        )
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 0
        return int(doc.get("updated") or 0) if isinstance(doc, dict) else 0

    def delete_project(self, project, repo_names=None, machines=None,
                       keep_registered=None):
        """POST /v1/projects/delete with the actions token -> deletion dict."""
        payload = {"project": str(project)}
        if repo_names is not None:
            payload["repo_names"] = [str(n) for n in repo_names]
        if machines is not None:
            payload["machines"] = [str(m) for m in machines]
        if keep_registered is not None:
            payload["keep_registered"] = [str(n) for n in keep_registered]
        _status, raw = self._request(
            "POST", "/v1/projects/delete", payload, self._actions_token
        )
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("deletion"), dict):
            raise QueueRejected(0, "malformed answer from the queue")
        return doc["deletion"]

    def project_deletions(self):
        """GET /v1/projects/deletions with the actions token -> list of deletions."""
        _status, raw = self._request(
            "GET", "/v1/projects/deletions", None, self._actions_token
        )
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("deletions"), list):
            raise QueueRejected(0, "malformed answer from the queue")
        return [entry for entry in doc["deletions"] if isinstance(entry, dict)]

    def ack_project_deletion(self, deletion_id, machine, status="done", detail=""):
        """POST /v1/projects/deletions/{id}/ack with the actions token."""
        path = "/v1/projects/deletions/%s/ack" % urllib.parse.quote(
            str(deletion_id), safe=""
        )
        _status, raw = self._request(
            "POST",
            path,
            {"machine": str(machine), "status": str(status), "detail": str(detail or "")},
            self._actions_token,
        )
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("deletion"), dict):
            raise QueueRejected(0, "malformed answer from the queue")
        return doc["deletion"]

    def export_task(self, task_id):
        """GET /v1/tasks/{id}/export with the submit token (its own role) -> the
        reviewed patch, decoded. Never logged: the body is a patch, not text."""
        _status, raw = self._request("GET", self._task_path(task_id, "/export"),
                                     None, self._submit_token)
        try:
            doc = json.loads(raw.decode("utf-8"))
            patch = base64.b64decode(str(doc.get("patch_b64") or ""), validate=True)
        except (UnicodeDecodeError, ValueError, binascii.Error):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, dict):
            raise QueueRejected(0, "malformed answer from the queue")
        return {"patch": patch,
                "digest": str(doc.get("digest") or ""),
                "base_sha": str(doc.get("base_sha") or ""),
                "tree_id": str(doc.get("tree_id") or "")}

    def task(self, task_id, timeout=None):
        """GET /v1/tasks/{id} with the actions token -> the task dict."""
        _status, raw = self._request("GET", self._task_path(task_id), None,
                                     self._actions_token, timeout=timeout)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, dict):
            raise QueueRejected(0, "malformed answer from the queue")
        return doc

    def submit_task(self, task):
        """POST /v1/tasks with the submit token -> the new task id."""
        _status, raw = self._request("POST", "/v1/tasks", task, self._submit_token)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise QueueRejected(0, "malformed answer from the queue") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), str):
            raise QueueRejected(0, "malformed answer from the queue")
        return doc["id"]

    def task_log(self, task_id, cap=LOG_CAP_BYTES, timeout=None):
        """GET /v1/tasks/{id}/log with the actions token -> (text, truncated).

        A queue without the log route falls back to GET /v1/tasks/{id}, which
        is rendered as a text log. The result is capped at ``cap`` bytes of
        UTF-8; ``truncated`` is True when the cap cut it. The body is never
        logged.
        """
        try:
            _status, raw = self._request("GET", self._task_path(task_id, "/log"),
                                         None, self._actions_token,
                                         timeout=timeout)
            text, truncated = _log_text_from_body(raw)
        except QueueRejected as error:
            if error.status != 404:
                raise
            _status, raw = self._request("GET", self._task_path(task_id), None,
                                         self._actions_token, timeout=timeout)
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                doc = None
            text = _task_log_text(doc if isinstance(doc, dict) else {})
            truncated = False
        capped, capped_flag = _cap_utf8(text, cap)
        return capped, capped_flag or truncated


def _log_text_from_body(raw):
    """(text, truncated) from a queue log body: {"log": str, ...} when the
    queue answers JSON with a log field, the raw body otherwise."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw.decode("utf-8", "replace"), False
    if isinstance(doc, dict) and isinstance(doc.get("log"), str):
        return doc["log"], bool(doc.get("truncated"))
    if isinstance(doc, dict):
        return json.dumps(doc, indent=2, sort_keys=True, default=str), bool(
            doc.get("truncated"))
    return raw.decode("utf-8", "replace"), False


def _task_log_text(task):
    """Render one task dict (the queue's GET /v1/tasks/{id}) as a plain text
    log: one line per field, then one line per attempt."""
    lines = [
        "task %s" % (task.get("id") or "?"),
        "project %s" % (task.get("project") or "?"),
        "status %s" % (task.get("status") or "?"),
    ]
    mode = str(task.get("mode") or "code")
    if mode != "code":
        lines.append("mode %s" % mode)
    if task.get("require_machine"):
        lines.append("require_machine %s" % task.get("require_machine"))
    if task.get("waiting_reason"):
        lines.append("waiting_reason %s" % task.get("waiting_reason"))
    lines.extend([
        "revisions %s" % (task.get("revisions") or 0),
        "base_sha %s" % (task.get("base_sha") or "?"),
        "paths %s" % (task.get("paths") or ""),
        "acceptance %s" % (task.get("acceptance") or ""),
        "last_feedback %s" % (task.get("last_feedback") or ""),
        "task %s" % (task.get("task") or ""),
    ])
    report = task.get("report")
    if isinstance(report, str) and report.strip():
        lines.append("report:")
        lines.append(report.strip())
    lines.append("attempts:")
    for attempt in task.get("attempts") or []:
        if not isinstance(attempt, dict):
            continue
        lines.append("  %s %s %s %s verdict=%s exit=%s" % (
            attempt.get("id") or "?",
            attempt.get("kind") or "?",
            attempt.get("runner") or "?",
            attempt.get("status") or "?",
            attempt.get("verdict") or "-",
            attempt.get("exit_code") if attempt.get("exit_code") is not None else "-",
        ))
    return "\n".join(lines)


def _cap_utf8(text, cap):
    """Cap text at ``cap`` bytes of UTF-8 -> (text, truncated). A cut inside a
    multi-byte sequence is trimmed so the result still decodes cleanly."""
    data = text.encode("utf-8")
    if len(data) <= cap:
        return text, False
    data = data[:cap]
    while data and (data[-1] & 0xC0) == 0x80:
        data = data[:-1]
    return data.decode("utf-8", "replace"), True


class ActionFailed(Exception):
    """A confirmed action whose queue steps failed partway; carries the
    result JSON recording what did happen (answered as 502)."""

    def __init__(self, result):
        super().__init__("queue action failed")
        self.result = result


ACTIONS = ("cancel", "requeue", "note-requeue")


def action_summary(action, task_id, note):
    """One plain line naming exactly what a confirm will do. Built without
    any queue call (a prepare never touches the queue)."""
    if action == "cancel":
        return "cancel %s" % task_id
    if action == "requeue":
        return "requeue %s" % task_id
    collapsed = " ".join(str(note).split())
    return "note-requeue %s with note: %s" % (task_id, collapsed)


def execute_task_action(state, task_id, action, note):
    """Run one confirmed action through the server-held queue tokens. Only a
    confirm that matched a fresh prepare gets here. Returns the result dict;
    raises HttpError (404/502) or ActionFailed (502 with the partial result)."""
    queue = state.queue_actions
    if queue is None:
        raise HttpError(502, "the queue is not configured")
    try:
        if action == "cancel":
            queue.cancel(task_id)
            return {"cancelled": task_id}
        if action == "requeue":
            queue.requeue(task_id)
            return {"requeued": task_id}
        # note-requeue: the queue cannot carry feedback on a requeue, so derive
        # a new task through the submit path, then cancel the old one.
        try:
            task = queue.task(task_id)
        except QueueRejected as error:
            if error.status == 404:
                raise HttpError(404, "unknown task")
            raise
        # An applied task's patch is already in the repository: deriving a new
        # task from it would run that work a second time, and the cancel of the
        # old task is refused for the same reason. Refuse before anything is
        # submitted.
        if task.get("status") == "applied":
            raise HttpError(409, "cannot requeue an applied task")
        try:
            revisions = int(task.get("revisions") or 0)
        except (TypeError, ValueError):
            revisions = 0
        new_id = "%s-r%d" % (task_id, revisions + 1)
        brief = "%s\n\n## Feedback\n\n%s" % (str(task.get("task") or ""), note)
        derived = {
            "id": new_id,
            "project": task.get("project"),
            "base_sha": task.get("base_sha"),
            "task": brief,
            "paths": task.get("paths") or "",
            "acceptance": task.get("acceptance") or "",
        }
        for key in ("work_limit", "priority", "writer", "require_arch",
                    "require_tags", "require_machine", "mode", "ai",
                    "short_name", "source_conversation"):
            value = task.get(key)
            if value is None:
                continue
            # The queue refuses an empty name or mode ("invalid <field>"): an
            # empty value here means the old task never set it either, so the
            # queue's own default stands instead of a 400 on the retry.
            if isinstance(value, str) and not value.strip():
                continue
            derived[key] = value
        result = {"submitted": None, "cancelled": None}
        try:
            queue.submit_task(derived)
            result["submitted"] = new_id
        except (QueueRejected, QueueUnreachable):
            # The submit failed: nothing was cancelled.
            raise ActionFailed(result) from None
        try:
            queue.cancel(task_id)
            result["cancelled"] = task_id
        except (QueueRejected, QueueUnreachable):
            raise ActionFailed(result) from None
        return result
    except QueueRejected as error:
        if error.status == 404:
            raise HttpError(404, "unknown task")
        raise HttpError(502, "the queue rejected the action")
    except QueueUnreachable:
        raise HttpError(502, "the queue is unreachable")


# -- machine pause / resume (same prepare/confirm handshake as tasks) --------


def machine_summary(action, runner):
    """One plain line naming exactly what a machine confirm will do. Built
    without any queue call (a prepare never touches the queue)."""
    if action == "pause":
        return "pause %s (no new work; a running attempt finishes)" % runner
    return "resume %s (takes new work again)" % runner


def execute_machine_action(state, runner, action):
    """Run one confirmed machine action through the server-held queue
    tokens. Only a confirm that matched a fresh prepare gets here. Returns
    {"runner", "paused", "changed"}; a runner the queue does not know is a
    404 and never reaches the pause/resume queue call."""
    queue = state.queue_actions
    if queue is None:
        raise HttpError(502, "the queue is not configured")
    try:
        known = queue.find_runner(runner)
    except QueueRejected:
        raise HttpError(502, "the queue rejected the runner list")
    except QueueUnreachable:
        raise HttpError(502, "the queue is unreachable")
    if known is None:
        raise HttpError(404, "unknown machine")
    was_paused = bool(known.get("paused"))
    try:
        queue.runner_action(runner, action)
    except QueueRejected as error:
        if error.status == 404:
            raise HttpError(404, "unknown machine")
        raise HttpError(502, "the queue rejected the action")
    except QueueUnreachable:
        raise HttpError(502, "the queue is unreachable")
    paused = action == "pause"
    return {"runner": runner, "paused": paused, "changed": paused != was_paused}


def machine_view(runner):
    """One entry of GET /v1/machines from the queue's runner dict."""
    providers = runner.get("providers")
    provider = None
    if isinstance(providers, list) and providers:
        provider = providers[0] if isinstance(providers[0], str) else None
    health = runner.get("health")
    return {
        "runner": runner.get("runner"),
        "arch": runner.get("arch"),
        "online": bool(runner.get("online")),
        "paused": bool(runner.get("paused")),
        "roles": runner.get("roles") if isinstance(runner.get("roles"), list) else [],
        "health": health if isinstance(health, dict) else None,
        "provider": provider,
    }


# -- tasks recorded on the conversation that created them ---------------------

# The "no docs were fetched" marker of ``conversation_tasks``: it has to stay
# distinct from ``None``, which is what a queue that cannot answer returns.
_TASK_DOCS_UNFETCHED = object()


def conversation_tasks(state, conversation, limit=TASKS_SHOWN_MAX,
                       docs=_TASK_DOCS_UNFETCHED):
    """Resolve the conversation's recorded task ids (newest last, at most
    ``limit``) into [{"id", "status"}]. A task id the queue no longer knows
    is skipped; a queue that cannot answer keeps the id with status
    "unknown" so the screen never breaks.

    ``docs`` are the task dicts the caller already fetched for this answer
    (``conversation_task_docs``): one GET of a conversation then costs one
    queue read per task, not two. ``None`` is that helper's answer when the
    queue could not be read at all, which is *not* the same as an empty list:
    every recorded id is then kept with status "unknown" instead of dropped.
    """
    raw = conversation.get("tasks")
    ids = [t for t in (raw or []) if isinstance(t, str)][-limit:]
    if docs is not _TASK_DOCS_UNFETCHED:
        if docs is None:
            # The queue could not be read: the tasks are not gone, they are
            # simply unknown, so every recorded id is kept.
            return [{"id": task_id, "status": "unknown"} for task_id in ids]
        by_id = {str(doc.get("id")): doc for doc in docs if isinstance(doc, dict)}
        out = []
        for task_id in ids:
            if task_id not in by_id:
                continue
            doc = by_id[task_id]
            entry = {"id": task_id,
                     "status": str(doc.get("status") or "unknown")}
            short_name = _task_short_name(doc)
            if short_name:
                entry["short_name"] = short_name
            display_name = _task_display_name(doc)
            if display_name and display_name != task_id:
                entry["display_name"] = display_name
            waiting = doc.get("waiting_reason")
            if isinstance(waiting, str) and waiting.strip():
                entry["waiting_reason"] = waiting.strip()
            out.append(entry)
        return out
    queue = state.queue_actions
    out = []
    for task_id in ids:
        status = "unknown"
        waiting = ""
        short_name = ""
        display_name = ""
        if queue is not None:
            try:
                doc = queue.task(task_id)
                status = str(doc.get("status") or "unknown")
                short_name = _task_short_name(doc)
                display_name = _task_display_name(doc)
                if isinstance(doc.get("waiting_reason"), str):
                    waiting = doc["waiting_reason"].strip()
            except QueueRejected as error:
                if error.status == 404:
                    continue  # gone: skip it
                status = "unknown"
            except QueueUnreachable:
                status = "unknown"
        entry = {"id": task_id, "status": status}
        if short_name:
            entry["short_name"] = short_name
        if display_name and display_name != task_id:
            entry["display_name"] = display_name
        if waiting:
            entry["waiting_reason"] = waiting
        out.append(entry)
    return out


# -- the live agents of one conversation -------------------------------------
#
# GET /v1/conversations/{id} answers "agents": who is working on this
# conversation right now. Two sources are joined -- the conversation's own
# chat/boss turn (from the TurnBoard, with any subagent it spawned) and every
# queued task, worker attempt and critic attempt of every task the
# conversation submitted. An agent id either names a turn ("turn:<conv>", or
# "turn:<conv>:s1" for its first subagent) or a queue row
# ("attempt:<attempt_id>", "task:<task_id>"), and belongs to exactly one
# conversation: the log route checks that before it answers anything.

TURN_AGENT_PREFIX = "turn:"
ATTEMPT_AGENT_PREFIX = "attempt:"
TASK_AGENT_PREFIX = "task:"
# Attempt statuses: launching and running are live, done finished, anything
# else stopped.
ATTEMPT_RUNNING = frozenset({"launching", "running"})
ATTEMPT_DONE = frozenset({"done"})


def conversation_task_docs(state, conversation, limit=TASKS_SHOWN_MAX):
    """The conversation's recorded tasks (newest last, at most ``limit``) as
    the queue's own dicts, or ``None`` when the queue cannot be read at all.

    Every call is bounded by ``QUEUE_AGENT_TIMEOUT``. ``None`` -- no queue
    configured, unreachable, or refusing for any reason other than "no such
    task" -- means the tasks are *unknown*, not absent: the caller keeps the
    recorded ids (with status "unknown") instead of dropping them. A task the
    queue no longer knows is skipped.
    """
    raw = conversation.get("tasks")
    ids = [task_id for task_id in (raw or []) if isinstance(task_id, str)][-limit:]
    if not ids:
        return []
    queue = state.queue_actions
    if queue is None:
        return None
    docs = []
    for task_id in ids:
        try:
            doc = queue.task(task_id, timeout=QUEUE_AGENT_TIMEOUT)
        except QueueRejected as error:
            if error.status == 404:
                continue  # gone: skip it
            return None
        except QueueUnreachable:
            return None
        if isinstance(doc, dict):
            docs.append(doc)
    return docs


def _attempt_status(attempt):
    """"running", "done" or "failed" for one queue attempt row."""
    status = str(attempt.get("status") or "").lower()
    if status in ATTEMPT_RUNNING:
        return "running"
    if status in ATTEMPT_DONE:
        return "done"
    return "failed"


def _attempt_activity(role, attempt, task=None):
    """What one attempt is doing, in the panel's words."""
    status = _attempt_status(attempt)
    is_report = isinstance(task, dict) and str(task.get("mode") or "code") == "report"
    if status == "running":
        if role == "critic":
            return "reviewing the patch"
        return "running report" if is_report else "writing the patch"
    if status == "done":
        if role == "critic":
            verdict = attempt.get("verdict")
            decision = ""
            if isinstance(verdict, dict):
                for key in ("verdict", "decision", "outcome"):
                    if isinstance(verdict.get(key), str) and verdict[key].strip():
                        decision = " ".join(verdict[key].split())[:20]
                        break
            return ("verdict %s" % decision) if decision else "reviewed the patch"
        if is_report:
            tstatus = str((task or {}).get("status") or "").lower()
            return "report ready" if tstatus == "done" else ("failed (%s)" % (tstatus or "done"))
        return "patch ready"
    return "stopped (%s)" % (str(attempt.get("status") or "unknown"),)


def _ai_field(cfg, key):
    """One string field of a task's ``ai`` role block, or "" when it has none."""
    value = cfg.get(key) if isinstance(cfg, dict) else None
    return " ".join(value.split()) if isinstance(value, str) else ""


def _ai_identity(ai, role):
    """(provider, model, effort) a task's ``ai`` block records for ``role``.

    The block comes from the queue's own store, so it can be missing, ``None``,
    ``{}`` or carry a ``None`` role: nothing here may raise, and nothing here
    may turn ``None`` into the literal ``"None"`` the panel would then show.
    """
    if not isinstance(ai, dict):
        return "", "", ""
    cfg = ai.get(role)
    if not isinstance(cfg, dict):
        return "", "", ""
    return tuple(_ai_field(cfg, key) for key in ("provider", "model", "effort"))


def _task_short_name(task):
    """The short human-readable name the boss queued one task under, or ""."""
    task = task if isinstance(task, dict) else {}
    for key in ("short_name", "title"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _task_display_name(task, attempt=None, role=None, ordinal=1):
    """Human name of a task or attempt, keeping ``(redo)`` / ``(review)`` suffixes."""
    task = task if isinstance(task, dict) else {}
    base = _task_short_name(task)
    if not base:
        return ""
    if role == "critic" or (isinstance(attempt, dict)
                            and str(attempt.get("kind") or "") == "review"):
        return "%s (review)" % base if ordinal <= 1 else "%s (review %d)" % (base, ordinal)
    if role == "worker" or (isinstance(attempt, dict)
                            and str(attempt.get("kind") or "") == "worker"):
        if ordinal >= 2:
            redo_num = ordinal - 1
            return "%s (redo)" % base if redo_num == 1 else "%s (redo %d)" % (base, redo_num)
        return base
    status = str(task.get("status") or "").lower()
    revisions = int(task.get("revisions") or 0)
    if status == "reviewing":
        return "%s (review)" % base
    if status == "running" and revisions >= 1:
        return "%s (redo)" % base if revisions == 1 else "%s (redo %d)" % (base, revisions)
    return base


def _attempt_agent(task, attempt, role, ordinal=1):
    """One worker/critic attempt as an agent entry (fields as agent_view)."""
    provider, model, effort = _ai_identity(task.get("ai"), role)
    return {
        "id": ATTEMPT_AGENT_PREFIX + str(attempt.get("id") or ""),
        "role": role,
        "provider": str(attempt.get("provider") or "") or provider,
        # The model the attempt recorded, else the one the task's role config
        # names: the panel shows the real model, never the provider word.
        "model": str(attempt.get("model") or "") or model,
        "effort": effort,
        "machine": str(attempt.get("runner") or ""),
        "status": _attempt_status(attempt),
        "activity": _attempt_activity(role, attempt, task=task),
        "steps": None,
        "started_at": attempt.get("started"),
        "finished_at": attempt.get("ended"),
        "task_id": str(task.get("id") or ""),
        "short_name": _task_display_name(task, attempt=attempt, role=role, ordinal=ordinal),
    }


def _task_agent_entries(task):
    """The agents one queue task contributes: its queued row, then each of its
    worker and critic attempts (newest last, as the queue lists them)."""
    task_id = str(task.get("id") or "")
    if not task_id:
        return []
    entries = []
    attempts = [attempt for attempt in (task.get("attempts") or [])
                if isinstance(attempt, dict)]
    status = str(task.get("status") or "").lower()
    if status == "queued" and not attempts:
        # Nothing has picked it up yet: it is still an agent of this
        # conversation, waiting for a runner.
        provider, model, effort = _ai_identity(task.get("ai"), "worker")
        waiting = str(task.get("waiting_reason") or "").strip()
        entries.append({
            "id": TASK_AGENT_PREFIX + task_id,
            "role": "worker",
            "provider": provider,
            "model": model,
            "effort": effort,
            "machine": str(task.get("require_machine") or ""),
            "status": "queued",
            "activity": waiting or "queued",
            "steps": None,
            "started_at": None,
            "finished_at": None,
            "task_id": task_id,
            "short_name": _task_short_name(task),
        })
    worker_count = 0
    review_count = 0
    _NON_REVISION_STATUSES = frozenset({"ambiguous", "released", "placement_failed"})
    for attempt in attempts:
        role = "critic" if str(attempt.get("kind") or "") == "review" else "worker"
        astat = str(attempt.get("status") or "").lower()
        if role == "critic":
            if astat not in _NON_REVISION_STATUSES:
                review_count += 1
            ordinal = max(1, review_count)
        else:
            if astat not in _NON_REVISION_STATUSES:
                worker_count += 1
            ordinal = max(1, worker_count)
        entries.append(_attempt_agent(task, attempt, role, ordinal=ordinal))
    return entries


def conversation_agents(state, conversation, docs=_TASK_DOCS_UNFETCHED):
    """Every agent of one conversation, in the ``agent_view`` shape.

    The conversation's own live (or just finished) turn and its subagents come
    first -- that is the agent the human is talking to -- then the queued tasks
    and the worker/critic attempts of every task it submitted. ``docs`` are the
    task dicts already fetched for the same answer (``None`` when the queue
    could not be read at all: the turn is then the only agent this server
    knows). A pinned conversation whose turn is parked on a plain-words card
    says so -- the human is being waited on, and the panel must not look stuck
    -- while a subagent that is working keeps saying what it is working on.
    """
    conversation_id = str(conversation.get("id") or "")
    agents = state.active_turns.agents(conversation_id)
    pending = None
    if conversation.get("pinned"):
        pending = state.confirms.pending(conversation_id)
    if pending is not None:
        for agent in agents:
            if agent["status"] == "running" and agent["role"] != "subagent":
                agent["activity"] = "waiting for confirm"
    if docs is _TASK_DOCS_UNFETCHED:
        docs = conversation_task_docs(state, conversation)
    for task in docs or []:
        agents.extend(fleet_cockpit_chat.agent_view(entry)
                      for entry in _task_agent_entries(task))
    return [agent for agent in agents if agent is not None]


def _log_answer(agent, lines):
    """The one field shape both halves of the agent-log route answer with."""
    return {
        "agent_id": agent["id"],
        "role": agent["role"],
        "provider": agent["provider"],
        "model": agent["model"],
        "effort": agent["effort"],
        "machine": agent["machine"],
        "status": agent["status"],
        "running": agent["status"] in ("running", "queued"),
        "lines": lines,
    }


def agent_log_view(state, conversation, agent_id):
    """The answer of GET /v1/conversations/{id}/agents/{agent_id}/log.

    ``agent_id`` must name an agent this conversation owns: a turn or subagent
    of its own board entry, or the task/attempt row of one of its own tasks.
    Anything else is a 404 with a generic body -- a conversation never learns
    about another one's work, and never about a task id it did not submit.

    A turn (or one of its subagents) is answered straight from the board: this
    route is polled every 1.5 s, and reading a local ring must never query the
    queue.
    """
    conversation_id = str(conversation.get("id") or "")
    wanted = str(agent_id or "")
    if wanted.startswith(TURN_AGENT_PREFIX):
        agent = state.active_turns.agent(conversation_id, wanted)
        if agent is None:
            raise HttpError(404, "unknown agent")
        return _log_answer(agent, redact.sanitize_lines(
            state.active_turns.agent_log(conversation_id, wanted),
            AGENT_LOG_TAIL_LINES, AGENT_LOG_LINE_CHARS))
    agents = conversation_agents(state, conversation)
    agent = next((item for item in agents if item["id"] == wanted), None)
    if agent is None:
        raise HttpError(404, "unknown agent")
    return _log_answer(agent, _agent_lines(state, conversation, agent))


def _agent_lines(state, conversation, agent):
    """The bounded, sanitized log lines of one agent of one conversation."""
    task_id = agent.get("task_id") or ""
    queue = state.queue_actions
    if not task_id or queue is None:
        return []
    try:
        text, _truncated = queue.task_log(task_id, timeout=QUEUE_AGENT_TIMEOUT)
    except QueueRejected as error:
        if error.status == 404:
            raise HttpError(404, "unknown agent")
        return []
    except QueueUnreachable:
        return []
    return redact.sanitize_lines(text, AGENT_LOG_TAIL_LINES, AGENT_LOG_LINE_CHARS)


def spool_lock_path(spool_path):
    """Path of the cross-process lock file guarding the spool at spool_path."""
    return spool_path + SUBMIT_SPOOL_LOCK_SUFFIX


@contextlib.contextmanager
def spool_file_lock(spool_path):
    """Exclusive flock on the spool's sidecar lock file, held across the whole
    read-drain-rewrite (server) or append (fleet-submit). The lock file is
    created 0600 and never replaced, so every writer — in this process or in
    a fleet-submit subprocess — locks the same inode. Yields nothing."""
    fd = os.open(spool_lock_path(spool_path), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def append_submit_spool_line(spool_path, session, task_id):
    """Append one {"session", "task_id"} line to the spool, holding the same
    flock fleet-submit's embedded script takes. Tests use this to play the
    external appender; the server itself only drains."""
    line = (json.dumps({"session": session, "task_id": task_id}) + "\n").encode("utf-8")
    with spool_file_lock(spool_path):
        fd = os.open(spool_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)


def drain_submit_spool(state, session_id=None, conversation_id=None):
    """Remove and return the task ids fleet-submit recorded for one vibe
    session id or conversation id ({"session", "conversation", "task_id"} lines
    of the submit spool). Lines of other sessions (and unparseable ones) are
    kept. Never raises.

    The read-drain-rewrite runs under the cross-process flock as well as
    state.spool_lock: fleet-submit appends from its own process, and a line
    appended between the read and the rewrite would be silently lost
    without the shared lock. Losing the lock (a missing or unwritable home,
    a failing flock) is not fatal either: the drain reports no submitted
    task ids and leaves the spool alone."""
    if not session_id and not conversation_id:
        return []
    with state.spool_lock:
        path = os.path.join(state.store.home, SUBMIT_SPOOL_NAME)
        try:
            with spool_file_lock(path):
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        raw = handle.read()
                except (FileNotFoundError, OSError, UnicodeDecodeError):
                    return []
                kept = []
                submitted = []
                for line in raw.splitlines():
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        kept.append(line)
                        continue
                    matched = (
                        isinstance(entry, dict)
                        and isinstance(entry.get("task_id"), str)
                        and (
                            (conversation_id and entry.get("conversation") == conversation_id)
                            or (session_id and entry.get("session") == session_id)
                        )
                    )
                    if matched:
                        submitted.append(entry["task_id"])
                    else:
                        kept.append(line)
                if submitted:
                    try:
                        data = ("\n".join(kept) + "\n").encode("utf-8") if kept else b""
                        atomic_write_bytes(path, data)
                    except OSError:
                        pass
                return submitted
        except OSError:
            return []


def sync_conversation_tasks(state, conversation):
    """Drain any tasks this conversation already queued via fleet-submit
    (even mid-turn) and record them on the conversation. Returns the
    refreshed conversation dict."""
    if not isinstance(conversation, dict):
        return conversation
    conv_id = str(conversation.get("id") or "")
    session_id = conversation.get("session_id")
    if not conv_id:
        return conversation
    drained = drain_submit_spool(state, session_id=session_id,
                                 conversation_id=conv_id)
    updated = conversation
    for task_id in drained:
        try:
            updated = state.store.record_task(conv_id, task_id)
        except (ValueError, UnknownConversation, StoreError):
            pass
        try:
            if hasattr(state.store, "record_job_task"):
                state.store.record_job_task(conv_id, task_id)
        except (ValueError, UnknownConversation, StoreError):
            pass
    return updated


# -- fleet-submit: the guarded task submit helper inside the session ----------
#
# Deployed by the server as <vibe-home>/bin/fleet-submit (0755). It reads its
# queue url, submit token file, project list and spool from the turn's
# environment (set by _SessionEnvVibe), never from argv or a prompt: a session
# can submit a task, nothing else -- no git, no fleet, no curl.

FLEET_SUBMIT_SCRIPT = r'''#!/usr/bin/env python3
"""fleet-submit -- submit one task to the fleet queue from a cockpit session.

Usage: fleet-submit --repo NAME --task-file - [--paths P] [--acceptance C]
                    [--arch amd64|arm64] [--machine NAME] [--report]
                    [--title "short task name"] [--base REF]
                    [--require-tag TAG] [--work-limit SEC]

Reads the task brief from --task-file ("-" means stdin), POSTs it to the
queue's submit path with the submit token the cockpit server holds (the
token file named by $FLEET_QUEUE_SUBMIT_TOKEN_FILE), and prints only the new
task id on stdout. It refuses -- with a message on stderr and no queue call --
a repo that is not in the cockpit's project list ($FLEET_COCKPIT_PROJECTS), a
path outside the repo's top level, a task text over 8000 characters, and an
--arch that is not one of amd64, arm64, x86_64 or aarch64. --repo names one
repository: a project's own name, or the name of one repository inside a
multi-repo project, so a task always runs in exactly one work tree. --arch pins
the task to a machine of that architecture (amd64 is vivobook). --title (also
spelled --short-name) is the short human-readable name the fleet view shows for
this task: one line, capped at 80 characters, never the brief itself. Never use
git, fleet or curl to create a task; use this helper. --require-tag TAG
(repeatable, and one value may list several tags separated by commas or spaces)
asks for a runner that carries every tag -- gpu, and linux-container for a
container job -- and the task waits in the queue while no such runner is up.
--work-limit SEC is how many seconds a worker may spend on the task (an integer
in 1..86400; the queue's own default is 1800).
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

MAX_TASK_CHARS = 8000
#: How long a short task name may be: it is a label on one row of the fleet
#: view, not a second brief.
MAX_TITLE_CHARS = 80
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
SHA = re.compile(r"[0-9a-f]{40}")
#: The architectures a task may be pinned to, with every spelling that means
#: one: the queue routes an ``amd64`` task to a machine that builds and tests
#: on it, and holds it while that machine is offline.
ARCHES = {"amd64": "amd64", "x86_64": "amd64",
          "arm64": "arm64", "aarch64": "arm64"}
#: One runner tag: a short safe token, the same shape the queue registers on a
#: runner (``gpu``, ``linux-container``, ``on-demand``), so a value that is not
#: one is a refusal and never a task waiting for a tag nothing carries.
TAG = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
#: The longest a task may be allowed to run: the queue refuses anything outside
#: 1..86400 seconds, so the helper refuses it first, before a POST.
MAX_WORK_LIMIT = 86400


def fail(message):
    sys.stderr.write("fleet-submit: %s\n" % message)
    raise SystemExit(2)


def checked_title(raw):
    """One short task name: a single sanitized line, capped, or "".

    It becomes a label on a running-agent row, so it is flattened to one line,
    stripped of control characters and cut at ``MAX_TITLE_CHARS``; an empty
    value means the task simply has no name (the view then falls back).
    """
    text = " ".join(str(raw or "").split())
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text:
        return ""
    if len(text) > MAX_TITLE_CHARS:
        text = text[:MAX_TITLE_CHARS].strip()
    return text


def checked_arch(raw):
    """One ``--arch`` value, normalized; anything else is refused (exit 2).

    ``x86_64`` and ``aarch64`` are the same requirement as ``amd64`` and
    ``arm64``, so they travel as one of those two. An empty value means no pin
    at all, which is what every task that does not care about the machine gets.
    """
    text = str(raw or "").strip().casefold()
    if not text:
        return ""
    arch = ARCHES.get(text)
    if arch is None:
        fail("--arch must be amd64, arm64, x86_64 or aarch64")
    return arch


def checked_tags(raw_values):
    """Every ``--require-tag`` value, lowercased, validated, in first-seen order.

    The flag is repeatable, and one value may carry several tags separated by
    commas or spaces -- the way a brief or a note spells them -- so
    ``--require-tag gpu --require-tag linux-container`` says exactly what
    ``--require-tag "gpu, linux-container"`` says. A repeated tag travels once,
    and a value that is not a safe runner tag is refused before the queue
    hears of it: the task would otherwise wait for a tag no runner carries.
    """
    tags = []
    for raw in raw_values or ():
        for chunk in re.split(r"[,\s]+", str(raw or "")):
            if not chunk:
                continue
            tag = chunk.casefold()
            if not TAG.fullmatch(tag):
                fail("invalid --require-tag %r" % chunk)
            if tag not in tags:
                tags.append(tag)
    return tags


def checked_work_limit(raw):
    """``--work-limit`` as a positive number of seconds, or None when unset.

    It bounds how long a worker may spend on the task, so anything that is not
    a plain integer in 1..86400 is refused here rather than by the queue.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not re.fullmatch(r"[0-9]+", text):
        fail("--work-limit must be an integer number of seconds (1..%d)"
             % MAX_WORK_LIMIT)
    seconds = int(text)
    if not 1 <= seconds <= MAX_WORK_LIMIT:
        fail("--work-limit must be between 1 and %d seconds" % MAX_WORK_LIMIT)
    return seconds


def read_token(path):
    try:
        mode = os.stat(path).st_mode
    except OSError:
        fail("cannot read the submit token file")
    if mode & 0o077:
        fail("the submit token file must not be readable by group or others")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
    except (OSError, UnicodeDecodeError):
        fail("cannot read the submit token file")
    if not token:
        fail("the submit token file is empty")
    return token


def project_repo(projects_path, repo):
    """The absolute repo path of a cockpit project or of one repository inside
    it, or None when the name is in neither list.

    A project's own name wins, so a single-repo project (whose only repository
    is named after the project) resolves exactly as it always has; a
    multi-repo project resolves each of its repositories by its own name, which
    is the name the queue registered it under. One task still runs in exactly
    one repository.
    """
    try:
        with open(projects_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    projects = doc.get("projects") if isinstance(doc, dict) else None
    if not isinstance(projects, list):
        return None
    for entry in projects:
        if isinstance(entry, dict) and entry.get("name") == repo:
            path = entry.get("repo")
            return os.path.realpath(os.path.expanduser(str(path))) if path else None
    for entry in projects:
        repos = entry.get("repos") if isinstance(entry, dict) else None
        for candidate in repos if isinstance(repos, list) else ():
            if isinstance(candidate, dict) and candidate.get("name") == repo:
                path = candidate.get("path")
                return os.path.realpath(os.path.expanduser(str(path))) if path else None
    return None


def ai_roles(repo):
    """The worker and critic roles from the cockpit's AI settings, or None.

    The settings file and the package directory that reads it are named by the
    cockpit (FLEET_AI_SETTINGS / FLEET_AI_MODULE) and never by the session. With
    no settings file yet -- a fresh install, where nobody has opened the
    settings screen -- the shipped defaults still pin the task, so a first task
    already runs on the configured worker and critic instead of on whatever the
    queue happens to place it on. A session without the wiring, or settings that
    do not validate, submits the task exactly as before: no pins, the queue's
    own placement.
    """
    path = os.environ.get("FLEET_AI_SETTINGS", "").strip()
    module_dir = os.environ.get("FLEET_AI_MODULE", "").strip()
    if not path or not module_dir:
        return None
    try:
        if module_dir not in sys.path:
            sys.path.insert(0, module_dir)
        import fleet_ai_config
        home = os.path.dirname(os.path.abspath(path))
        catalog = fleet_ai_config.load_catalog(home)
        settings = fleet_ai_config.load_settings(home, catalog)
        return {
            "worker": fleet_ai_config.resolve_role(settings, "worker",
                                                   project=repo, catalog=catalog),
            "critic": fleet_ai_config.resolve_role(settings, "critic",
                                                   project=repo, catalog=catalog),
        }
    except Exception:
        return None


def check_path(repo, raw):
    """One --paths entry: refused when it is absolute, escapes the repo's
    top level (".."), or resolves (through symlinks) outside the repo."""
    if not raw or raw != raw.strip():
        return None
    if raw.startswith("/") or "\\" in raw or "\x00" in raw:
        return None
    parts = [p for p in raw.split("/")]
    if any(p in ("", ".", "..") for p in parts):
        return None
    candidate = os.path.realpath(os.path.join(repo, *parts))
    if candidate != repo and not candidate.startswith(repo + os.sep):
        return None
    return "/".join(parts)


def main():
    parser = argparse.ArgumentParser(
        prog="fleet-submit",
        description="submit one task to the fleet queue (guarded)")
    parser.add_argument("--repo", required=True, help="cockpit project name")
    parser.add_argument("--task-file", required=True,
                        help="task brief file, or '-' for stdin")
    parser.add_argument("--paths", default="",
                        help="comma/space separated paths inside the repo "
                             "(optional with --report)")
    parser.add_argument("--acceptance", default="", help="acceptance criteria")
    parser.add_argument("--arch", default="",
                        help="require an architecture: amd64/x86_64 or "
                             "arm64/aarch64 (amd64 tasks run on vivobook)")
    parser.add_argument("--machine", "--require-machine", dest="machine",
                        default="",
                        help="pin the task to one machine/runner by name "
                             "(e.g. vivobook, worker1, oracle-main)")
    parser.add_argument("--report", "--read-only", dest="report",
                        action="store_true",
                        help="read-only report mode: finishes as done with no "
                             "code changes and returns its report")
    # One flag, two spellings: --title reads best in prose, --short-name says
    # exactly what the field is. Either one sets the same short task name.
    parser.add_argument("--title", "--short-name", dest="short_name",
                        default="",
                        help="a short human-readable name for the task "
                             "(one line, at most 80 characters)")
    parser.add_argument("--base", default="HEAD",
                        help="git ref or commit to base the task on "
                             "(default: HEAD; commits that are not pushed "
                             "are sent along with the task)")
    parser.add_argument("--require-tag", action="append", default=[],
                        dest="require_tags", metavar="TAG",
                        help="the task needs a runner carrying this tag "
                             "(repeatable; one value may list several tags "
                             "separated by commas or spaces)")
    parser.add_argument("--work-limit", default=None, metavar="SEC",
                        help="how long a worker may spend on the task, in "
                             "seconds (an integer in 1..86400)")
    args = parser.parse_args()

    # Before anything else can reach the queue: an unknown architecture is a
    # refusal, never a task the queue would have to guess about.
    arch = checked_arch(args.arch)
    machine = str(args.machine or "").strip()
    if machine and not NAME.fullmatch(machine):
        fail("invalid --machine name")
    short_name = checked_title(args.short_name)
    # Which runner tags and how long a worker may take: both are refusals
    # before the queue hears of them when they are not what the queue accepts.
    require_tags = checked_tags(args.require_tags)
    work_limit = checked_work_limit(args.work_limit)
    base_ref = str(args.base or "HEAD").strip()
    if (not base_ref or base_ref.startswith("-")
            or any(ch.isspace() or ord(ch) < 0x20 for ch in base_ref)):
        fail("invalid --base ref")

    queue_url = os.environ.get("FLEET_QUEUE_URL", "").strip().rstrip("/")
    token_file = os.environ.get("FLEET_QUEUE_SUBMIT_TOKEN_FILE", "").strip()
    projects_path = os.environ.get("FLEET_COCKPIT_PROJECTS", "").strip()
    if not queue_url or not token_file or not projects_path:
        fail("not running inside a cockpit session (queue/token/projects unset)")

    if not NAME.fullmatch(args.repo or ""):
        fail("invalid --repo name")
    repo = project_repo(projects_path, args.repo)
    if repo is None:
        fail("repo %r is not in the cockpit's project list" % args.repo)

    if args.task_file == "-":
        text = sys.stdin.read()
    else:
        try:
            with open(args.task_file, "r", encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            fail("cannot read --task-file")
    if len(text) > MAX_TASK_CHARS:
        fail("task text is over %d characters" % MAX_TASK_CHARS)

    paths = []
    for chunk in re.split(r"[,\s]+", args.paths or ""):
        if not chunk:
            continue
        checked = check_path(repo, chunk)
        if checked is None:
            fail("path %r is outside the repo's top level" % chunk)
        paths.append(checked)
    if not paths and not args.report:
        fail("--paths is empty")

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"

    def run_git_cmd(argv, timeout=15):
        return subprocess.run(["git", "-C", repo] + argv,
                              capture_output=True, text=True, env=env,
                              timeout=timeout)

    def remote_origin_url():
        try:
            proc = run_git_cmd(["config", "--get", "remote.origin.url"])
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    origin_url = remote_origin_url()
    fetched_origin = False

    def fetch_origin_once():
        nonlocal fetched_origin
        if fetched_origin or not origin_url.startswith("https://"):
            return
        fetched_origin = True
        try:
            run_git_cmd(["fetch", "--quiet", "origin"], timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass

    def resolve_base(ref):
        try:
            proc = run_git_cmd(["rev-parse", "--verify", ref + "^{commit}"])
        except (OSError, subprocess.SubprocessError):
            return ""
        sha = proc.stdout.strip() if proc.returncode == 0 else ""
        return sha if SHA.fullmatch(sha) else ""

    base_sha = resolve_base(base_ref)
    if not base_sha and origin_url.startswith("https://"):
        fetch_origin_once()
        base_sha = resolve_base(base_ref)
    if not base_sha:
        if base_ref == "HEAD":
            fail("cannot resolve the repo's HEAD")
        fail("cannot resolve --base %r in %s" % (base_ref, args.repo))

    # Workers only fetch origin (the operator's fork). Commits it does not have
    # yet travel with the task, so a task can build on work nobody pushed.
    commits = None
    if origin_url:
        module_dir = os.environ.get("FLEET_AI_MODULE", "").strip()
        if module_dir and module_dir not in sys.path:
            sys.path.insert(0, module_dir)
        try:
            import queue_commits
            commits = queue_commits.unpushed(repo, base_sha)
        except (ImportError, ValueError) as error:
            problem = ("commit %s is not on origin and cannot be sent with the "
                       "task: %s" % (base_sha[:10], error))
            # Another kind of origin was never checked here: a runner on this
            # machine may well have the commit, so that one is only told.
            if origin_url.startswith("https://"):
                fail(problem)
            sys.stderr.write("warning: %s\n" % problem)

    token = read_token(token_file)
    payload = {
        "project": args.repo,
        "base_sha": base_sha,
        "task": text,
        "paths": " ".join(paths),
        "acceptance": args.acceptance or "",
    }
    if commits:
        payload["commits_b64"] = commits
    # Which machine this task needs: the queue holds an ``amd64`` task for a
    # machine that builds and tests on it instead of placing it anywhere.
    if arch:
        payload["require_arch"] = arch
    if machine:
        payload["require_machine"] = machine
    # The runner tags a task needs (gpu, linux-container, ...): the queue holds
    # it for a runner that carries every one of them, and while none is up the
    # task simply waits there.
    if require_tags:
        payload["require_tags"] = require_tags
    # How long a worker may spend on it, in seconds; unset leaves the queue's
    # own default in place.
    if work_limit is not None:
        payload["work_limit"] = work_limit
    if args.report:
        payload["mode"] = "report"
    conversation = os.environ.get("FLEET_COCKPIT_CONVERSATION", "").strip()
    if conversation:
        payload["source_conversation"] = conversation
    # The short name the human queued this work under: it is what the fleet
    # view names the task by while it runs.
    if short_name:
        payload["short_name"] = short_name
    # Which worker and critic this task should run on (from the cockpit's live
    # settings): the queue routes by it and falls back to Mistral when the
    # named provider is down, out of quota or served by no online runner.
    roles = ai_roles(args.repo)
    if roles is not None:
        payload["ai"] = roles
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        queue_url + "/v1/tasks", data=body, method="POST",
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(
                urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as error:
        detail = "HTTP %d" % error.code
        try:
            doc = json.loads(error.read().decode("utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("error"), str):
                detail = doc["error"]
        except (UnicodeDecodeError, ValueError, OSError):
            pass
        fail("the queue refused the submit: %s" % detail)
    except (urllib.error.URLError, OSError) as error:
        fail("cannot reach the queue: %s" % getattr(error, "reason", error))
    try:
        doc = json.loads(raw.decode("utf-8"))
        task_id = doc["id"] if isinstance(doc, dict) else None
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        task_id = None
    if not isinstance(task_id, str) or not task_id:
        fail("malformed answer from the queue")

    spool = os.environ.get("FLEET_COCKPIT_SPOOL", "").strip()
    session = os.environ.get("FLEET_COCKPIT_SESSION", "").strip()
    if spool and (session or conversation):
        try:
            rec = {"task_id": task_id}
            if session:
                rec["session"] = session
            if conversation:
                rec["conversation"] = conversation
            line = json.dumps(rec) + "\n"
            # The cockpit server drains this same file from another process
            # (read, then rewrite), so the append must hold the same
            # exclusive flock on <spool>.lock that drain_submit_spool holds
            # around its read-drain-rewrite. The lock sits on a separate,
            # never-replaced sidecar file because the drain swaps the spool's
            # inode with an atomic replace; without the shared lock a line
            # appended during the drain would be silently lost.
            lock_fd = os.open(spool + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                fd = os.open(spool, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, line.encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
        except OSError as error:
            sys.stderr.write("fleet-submit: cannot record the id for the "
                             "conversation: %s\n" % error)
    # Only the new task id goes to stdout.
    sys.stdout.write(task_id + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def install_fleet_submit(vibe_home):
    """Deploy <vibe_home>/bin/fleet-submit (0755) — the guarded helper a
    conversation session may call to submit a task. Returns its path, or
    None when the vibe home cannot be written (the server still serves; the
    sessions just have no helper)."""
    try:
        bin_dir = os.path.join(str(vibe_home), "bin")
        os.makedirs(bin_dir, mode=0o700, exist_ok=True)
        os.chmod(bin_dir, 0o700)
        path = os.path.join(bin_dir, "fleet-submit")
        current = None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                current = handle.read()
        except (OSError, UnicodeDecodeError):
            current = None
        if current != FLEET_SUBMIT_SCRIPT:
            atomic_write_bytes(path, FLEET_SUBMIT_SCRIPT.encode("utf-8"))
        os.chmod(path, 0o755)
        return path
    except OSError as error:
        sys.stderr.write("cockpit_server: cannot install fleet-submit into %s: %s\n"
                         % (vibe_home, error))
        sys.stderr.flush()
        return None


# -- fleet-note-suggest: the guarded notes helper inside the session ----------
#
# Deployed by the server next to fleet-submit as <vibe-home>/bin/fleet-note-suggest
# (0755). A session may propose a note through it, and nothing else: the helper
# never writes a notes file, because a note only changes when a person approves
# the suggestion in the cockpit. It reads the cockpit url and its own token from
# the turn's environment ($FLEET_NOTES_URL / $FLEET_NOTES_TOKEN, minted once and
# kept in memory only), never from argv or a prompt.

FLEET_NOTE_SUGGEST_SCRIPT = r'''#!/usr/bin/env python3
"""fleet-note-suggest -- propose a fleet note for a person to approve.

Usage: fleet-note-suggest --scope <project|global> --reason "..." --text "..."
                          [--mode append|replace] [--author NAME]
                          [--url URL] [--token-file PATH]

POSTs the suggestion to the cockpit named by $FLEET_NOTES_URL (or
$FLEET_ADMIN_URL, or --url) with this turn's own token ($FLEET_NOTES_TOKEN,
$FLEET_ADMIN_TOKEN, or --token-file), and prints only the new suggestion id on
stdout. It NEVER writes a notes file: a note changes only when a person
approves the suggestion in the cockpit. Use it for what is worth remembering
across sessions -- a build quirk, a reviewer preference, an environment fact --
and put the evidence in --reason so the human can judge it. --text "-" reads
the note from stdin. --mode replace asks for the note to become exactly this
text once approved; the default, append, adds it as one more paragraph.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

MODES = ("append", "replace")


class RedirectRefused(Exception):
    """Raised instead of following a redirect: the token stays put."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect handler that refuses every redirect.

    urllib re-issues the request with the same headers on a 301/302/303/307, so
    following one would hand this turn's bearer token to whatever host the
    answer named. The cockpit never redirects, and the helper never follows.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RedirectRefused("%d to %s" % (code, newurl))


def fail(message):
    sys.stderr.write("fleet-note-suggest: %s\n" % message)
    raise SystemExit(2)


def cockpit_url(raw):
    """The cockpit base url, without a trailing slash."""
    url = str(raw or "").strip().rstrip("/")
    if not url:
        fail("no cockpit url: set $FLEET_NOTES_URL")
    if not url.startswith(("http://", "https://")):
        fail("the cockpit url must be http:// or https://")
    return url


def cockpit_token(args):
    """The turn's own notes token, from the environment or a token file."""
    if args.token_file:
        path = os.path.expanduser(str(args.token_file))
        try:
            with open(path, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError as error:
            fail("cannot read %s: %s" % (path, error.strerror))
        except UnicodeDecodeError:
            fail("cannot read %s: not UTF-8 text" % path)
        if not token:
            fail("%s is empty" % path)
        return token
    token = (os.environ.get("FLEET_NOTES_TOKEN")
             or os.environ.get("FLEET_ADMIN_TOKEN") or "").strip()
    if not token:
        fail("no cockpit token: set $FLEET_NOTES_TOKEN")
    return token


def main():
    parser = argparse.ArgumentParser(
        prog="fleet-note-suggest",
        description="propose a fleet note for a person to approve")
    parser.add_argument("--scope", required=True,
                        help="a project name, or 'global' for every project")
    parser.add_argument("--text", required=True,
                        help="the note itself, or '-' to read it from stdin")
    parser.add_argument("--reason", default="",
                        help="why the note is worth keeping (the evidence)")
    parser.add_argument("--mode", default="append", choices=MODES,
                        help="append a paragraph (default) or replace the note")
    parser.add_argument("--author", default="", help="who proposes it")
    parser.add_argument("--url", default="", help="cockpit base url")
    parser.add_argument("--token-file", default="",
                        help="file holding the cockpit token ($FLEET_NOTES_TOKEN)")
    args = parser.parse_args()

    text = sys.stdin.read() if args.text == "-" else args.text
    if not text.strip():
        fail("--text must not be empty")
    scope = str(args.scope or "").strip()
    if not scope or "/" in scope or "\\" in scope or "\x00" in scope:
        fail("--scope must be one project name, or global")
    body = json.dumps({"text": text, "reason": args.reason,
                       "mode": args.mode, "author": args.author}).encode("utf-8")
    url = cockpit_url(args.url or os.environ.get("FLEET_NOTES_URL")
                      or os.environ.get("FLEET_ADMIN_URL"))
    request = urllib.request.Request(
        url + "/v1/notes/%s/suggestions" % urllib.parse.quote(scope, safe=""),
        data=body, method="POST",
        headers={"Authorization": "Bearer " + cockpit_token(args),
                 "Content-Type": "application/json"})
    # No proxy from the environment and no redirect is ever followed: the
    # token stays on the one host this turn was handed.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                        NoRedirect())
    try:
        with opener.open(request, timeout=30) as answer:
            raw = answer.read()
    except RedirectRefused as error:
        fail("the cockpit answered a redirect (%s); not following it" % error)
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        try:
            error.close()
        except Exception:
            pass
        fail("the cockpit refused the suggestion: %s"
             % (" ".join(detail.split())[:300] or "HTTP %d" % error.code))
    except (urllib.error.URLError, OSError) as error:
        fail("cannot reach the cockpit: %s" % getattr(error, "reason", error))
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        fail("the cockpit answered something that is not JSON")
    suggestion = doc.get("suggestion") if isinstance(doc, dict) else None
    if not isinstance(suggestion, dict) or not suggestion.get("id"):
        fail("the cockpit answered no suggestion")
    # Only the new suggestion id goes to stdout.
    sys.stdout.write(str(suggestion["id"]) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def install_fleet_note_suggest(vibe_home):
    """Deploy <vibe_home>/bin/fleet-note-suggest (0755), beside fleet-submit.

    Returns its path, or None when the vibe home cannot be written (the server
    still serves; the sessions simply have no notes helper).
    """
    try:
        bin_dir = os.path.join(str(vibe_home), "bin")
        os.makedirs(bin_dir, mode=0o700, exist_ok=True)
        os.chmod(bin_dir, 0o700)
        path = os.path.join(bin_dir, "fleet-note-suggest")
        current = None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                current = handle.read()
        except (OSError, UnicodeDecodeError):
            current = None
        if current != FLEET_NOTE_SUGGEST_SCRIPT:
            atomic_write_bytes(path, FLEET_NOTE_SUGGEST_SCRIPT.encode("utf-8"))
        os.chmod(path, 0o755)
        return path
    except OSError as error:
        sys.stderr.write("cockpit_server: cannot install fleet-note-suggest into "
                         "%s: %s\n" % (vibe_home, error))
        sys.stderr.flush()
        return None


ADMIN_BIN_NAME = "admin-bin"
#: What ``--admin-repo-root`` defaults to: the operator's own checkout.
DEFAULT_ADMIN_REPO_ROOT = "~/agent-orchestrator"
ADMIN_HELPER_NAME = "fleet-admin"


def path_without_admin_bin(path):
    """``path`` without any ``admin-bin`` directory it inherited.

    A turn's environment is inherited from whoever started this server, and a
    cockpit started from inside a boss session already carries an ``admin-bin``
    on its own PATH. The admin helper belongs to the pinned boss alone, so no
    inherited entry may hand it to a coding-only conversation: the boss's own
    directory is put back by its turn's environment (see ``SessionEnvMixin``).
    """
    kept = [item for item in str(path or "").split(os.pathsep)
            if item and os.path.basename(os.path.normpath(item)) != ADMIN_BIN_NAME]
    return os.pathsep.join(kept)


class QueueAdminOps(AdminOps):
    """The executor's queue side: read-only reads plus pause/resume.

    Everything goes through the server-held actions token on the queue's own
    typed API, so a read-only admin answer costs no shell and no token ever
    appears in a command line. Failures become :class:`AdminError` with a
    safe one-line message.
    """

    def __init__(self, state):
        self._state = state

    def _queue(self):
        queue = self._state.queue_actions
        if queue is None:
            raise AdminError(502, "the queue is not configured")
        return queue

    def _runners(self):
        queue = self._queue()
        try:
            return queue.list_runners()
        except QueueRejected:
            raise AdminError(502, "the queue rejected the runner list")
        except QueueUnreachable:
            raise AdminError(502, "the queue is unreachable")

    @staticmethod
    def _one_line(runner):
        health = runner.get("health")
        state = "ok" if isinstance(health, dict) and health.get("ok") else "bad"
        roles = runner.get("roles") if isinstance(runner.get("roles"), list) else []
        return "%s %s%s health=%s roles=%s task=%s" % (
            runner.get("runner"), "online" if runner.get("online") else "offline",
            " paused" if runner.get("paused") else "", state,
            ",".join(str(r) for r in roles) or "-",
            runner.get("task_id") or "idle")

    def _task_counts(self):
        """The queue's own task counts by status, best effort: a status read
        must still answer when the queue cannot be asked."""
        try:
            tasks = self._queue().list_tasks()
        except (QueueRejected, QueueUnreachable):
            return None
        counts = {}
        for task in tasks:
            status = str(task.get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
        return counts

    def status(self):
        runners = self._runners()
        online = sum(1 for runner in runners if runner.get("online"))
        paused = sum(1 for runner in runners if runner.get("paused"))
        live = len(self._state.active_turns.snapshot())
        lines = ["%d machine(s): %d online, %d paused; %d live turn(s) here"
                 % (len(runners), online, paused, live)]
        lines.extend(self._one_line(runner) for runner in runners)
        counts = self._task_counts()
        if counts is None:
            lines.append("queue: task counts unavailable")
        elif counts:
            lines.append("queue: %d task(s) -- %s"
                         % (sum(counts.values()),
                            ", ".join("%s %d" % (name, counts[name])
                                      for name in sorted(counts))))
        else:
            lines.append("queue: no tasks")
        return "\n".join(lines)

    def runners(self):
        return "\n".join(self._one_line(runner) for runner in self._runners())

    def machines(self):
        lines = []
        for runner in self._runners():
            providers = runner.get("providers")
            provider = (",".join(str(p) for p in providers if p)
                        if isinstance(providers, list) and providers
                        else "-")
            health = runner.get("health")
            lines.append("%s %s %s provider=%s health=%s paused=%s" % (
                runner.get("runner"), runner.get("arch") or "?",
                "online" if runner.get("online") else "offline",
                provider,
                "ok" if isinstance(health, dict) and health.get("ok") else "bad",
                "yes" if runner.get("paused") else "no"))
        return "\n".join(lines)

    def logs(self, task_id):
        queue = self._queue()
        try:
            text, truncated = queue.task_log(task_id)
        except QueueRejected as error:
            if error.status == 404:
                raise AdminError(404, "unknown task")
            raise AdminError(502, "the queue rejected the log request")
        except QueueUnreachable:
            raise AdminError(502, "the queue is unreachable")
        return str(text) + ("\n(log truncated)" if truncated else "")

    def _act(self, runner, action):
        queue = self._queue()
        try:
            queue.runner_action(runner, action)
        except QueueRejected as error:
            if error.status == 404:
                raise AdminError(404, "unknown machine")
            raise AdminError(502, "the queue rejected the %s" % action)
        except QueueUnreachable:
            raise AdminError(502, "the queue is unreachable")

    def pause(self, runner):
        self._act(runner, "pause")

    def resume(self, runner):
        self._act(runner, "resume")

    def preflight(self):
        """Refuse unless every runner an activation restarts
        (``ACTIVATION_RUNNERS``) is listed, online, healthy and idle. Others, like
        a GPU laptop that is often off, do not count.

        An empty list is a failure, not a pass: a queue that lists no machine
        would otherwise let an activation pause nothing, restart everything and
        then "resume" nobody. ``health`` must be a dict saying ``ok: True`` --
        a missing or shapeless health is not a healthy machine.

        A busy runner is named on the error (``waiting_for``), so the activation
        the server records as ``waiting`` says which runner it waits for.
        """
        problems = []
        waiting_for = []
        runners = self._runners()
        if not runners:
            raise AdminError(409, "pre-flight failed: the queue lists no machine")
        listed = {runner.get("runner"): runner for runner in runners}
        for name in ACTIVATION_RUNNERS:
            runner = listed.get(name)
            if runner is None:
                problems.append("%s is not listed" % name)
                waiting_for.append(name)
                continue
            if not runner.get("online"):
                problems.append("%s is offline" % name)
                waiting_for.append(name)
            health = runner.get("health")
            if not (isinstance(health, dict) and health.get("ok") is True):
                problems.append("%s health is not ok" % name)
                if name not in waiting_for:
                    waiting_for.append(name)
            if runner.get("task_id"):
                problems.append("%s still has task %s" % (name, runner["task_id"]))
                if name not in waiting_for:
                    waiting_for.append(name)
        if problems:
            raise AdminError(409, "pre-flight failed: " + "; ".join(problems),
                             waiting_for=waiting_for)
        return True

    # -- the activation drain ----------------------------------------------
    #
    # An activation restarts this very server, so it waits for the chats that
    # are answering right now instead of cutting them off. The turn board is
    # the only honest answer to "is somebody live", and the store is the only
    # honest answer to "is this the boss conversation".

    def live_turns(self):
        """Every live turn, named the way a human reads it.

        ``pinned`` and ``role`` are what the drain uses to leave the boss turn
        alone: it is the turn that asked for the activation, so it cannot
        finish before the activation's own answer does.
        """
        board = getattr(self._state, "active_turns", None)
        if board is None:
            return []
        turns = []
        for conversation_id, entry in board.snapshot().items():
            if not isinstance(entry, dict):
                continue
            try:
                conversation = self._state.store.get_conversation(str(conversation_id))
            except (StoreError, KeyError):
                # A conversation deleted mid-turn is still live; it just has no
                # project or title left to name it by.
                conversation = {}
            turns.append({
                "conversation_id": str(conversation_id),
                "pinned": bool(conversation.get("pinned")),
                "project": str(conversation.get("project") or ""),
                "title": str(conversation.get("title") or ""),
                "started_at": entry.get("started_at"),
                "activity": str(entry.get("activity") or ""),
                "role": str(entry.get("role") or ""),
            })
        return turns

    def set_activation_draining(self, draining, sha=""):
        """Turn the drain on, or off (which returns and clears the waiters)."""
        return self._state.set_activation_draining(draining, sha=sha)

    def activation_waiters(self):
        """The conversation ids refused a turn while the drain was on."""
        return self._state.activation_waiters()

    def task(self, task_id):
        """One task's own record, with the status an apply must see."""
        queue = self._queue()
        try:
            return queue.task(task_id)
        except QueueRejected as error:
            if error.status == 404:
                raise AdminError(404, "unknown task")
            raise AdminError(502, "the queue rejected the task read")
        except QueueUnreachable:
            raise AdminError(502, "the queue is unreachable")

    def export(self, task_id):
        """A ready task's reviewed patch, decoded, with its digest and base."""
        queue = self._queue()
        try:
            return queue.export_task(task_id)
        except QueueRejected as error:
            if error.status == 404:
                raise AdminError(404, "unknown task")
            if error.status == 409:
                raise AdminError(409, "task %s is not ready" % task_id)
            raise AdminError(502, "the queue rejected the export")
        except QueueUnreachable:
            raise AdminError(502, "the queue is unreachable")

    def mark_applied(self, task_id):
        """Close a task as ``applied`` in the queue after its patch landed."""
        queue = self._queue()
        try:
            queue.mark_applied(task_id)
        except QueueRejected as error:
            if error.status == 404:
                raise AdminError(404, "unknown task")
            if error.status == 409:
                raise AdminError(409, "task %s is not ready to apply" % task_id)
            raise AdminError(502, "the queue rejected the applied mark")
        except QueueUnreachable:
            raise AdminError(502, "the queue is unreachable")


def install_fleet_admin(vibe_home):
    """Deploy <vibe_home>/admin-bin/fleet-admin (dir 0700, file 0700).

    This is the guarded helper only the pinned ``boss`` conversation may call.
    It lives in its own directory, not next to ``fleet-submit``, because a
    coding-only session must have no admin helper on its PATH at all: the
    turn's environment puts this directory on PATH only for the boss. Returns
    the directory, or None when the vibe home cannot be written.
    """
    try:
        admin_dir = os.path.join(str(vibe_home), ADMIN_BIN_NAME)
        os.makedirs(admin_dir, mode=0o700, exist_ok=True)
        os.chmod(admin_dir, 0o700)
        path = os.path.join(admin_dir, ADMIN_HELPER_NAME)
        wanted = FLEET_ADMIN_SCRIPT.encode("utf-8")
        current = None
        try:
            with open(path, "rb") as handle:
                current = handle.read()
        except OSError:
            current = None
        if current != wanted:
            # A helper an earlier cockpit deployed -- an older CONFIRM_WAIT,
            # say -- must not survive a restart: the installed copy is
            # refreshed whenever its bytes differ from this build's.
            atomic_write_bytes(path, wanted)
        os.chmod(path, 0o700)
        return admin_dir
    except OSError as error:
        sys.stderr.write("cockpit_server: cannot install fleet-admin into %s: %s\n"
                         % (vibe_home, error))
        sys.stderr.flush()
        return None


class _SessionEnvVibe(SessionEnvMixin, VibeRunner):
    """VibeRunner with the fleet-submit wiring and the boss-only admin
    environment; both live in SessionEnvMixin so the agy runner gets the same
    powers (see _SessionEnvAgy)."""


class _SessionEnvAgy(SessionEnvMixin, AgyRunner):
    """AgyRunner with the same fleet-submit wiring and boss-only admin
    environment as the vibe runner: the boss keeps full admin powers
    whichever provider is answering."""


class _SessionEnvClaude(SessionEnvMixin, ClaudeRunner):
    """ClaudeRunner with the exact same fleet-submit wiring and boss-only admin
    environment as the vibe and agy runners, never more."""


#: How long a TUI's "I am looking at this conversation" report counts. The
#: chat screen refreshes it on mount and on every poll of a live turn, so a
#: reply that lands while the human is reading is never pinged; a client that
#: crashed or was closed stops counting on its own, and its chat pings again.
VIEWING_TTL_SECONDS = 120.0


class Viewers:
    """Which conversation each client is looking at right now, best effort.

    Presence only decides whether a finished reply is worth ringing a phone
    about, so it is deliberately tiny and forgiving: a report names one
    conversation, an empty report clears it, and a report older than ``ttl``
    counts for nothing (a TUI that died never said goodbye). Nothing here
    identifies a client, and nothing is written to disk.
    """

    def __init__(self, ttl=VIEWING_TTL_SECONDS, clock=time.time):
        self._ttl = float(ttl)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries = {}

    def note(self, conversation_id):
        """Record that one conversation is on somebody's screen now."""
        key = str(conversation_id or "").strip()
        if not key:
            return
        with self._lock:
            self._entries[key] = self._clock()

    def clear(self, conversation_id):
        """Forget one conversation (the screen that showed it is gone)."""
        key = str(conversation_id or "").strip()
        if not key:
            return
        with self._lock:
            self._entries.pop(key, None)

    def viewing(self, conversation_id):
        """True while a live report says that chat is being watched."""
        key = str(conversation_id or "").strip()
        if not key:
            return False
        now = self._clock()
        with self._lock:
            stamp = self._entries.get(key)
            if stamp is None:
                return False
            if now - float(stamp) > self._ttl:
                self._entries.pop(key, None)
                return False
            return True

    def snapshot(self):
        """The conversation ids currently being watched (fresh ones only)."""
        with self._lock:
            keys = list(self._entries)
        return [key for key in keys if self.viewing(key)]


# -- the autonomous boss watcher ---------------------------------------------
#
# A background watcher polls the shared queue and, the moment a task moves into
# ``ready``, ``rejected`` or ``escalated``, starts one turn in the pinned ``★``
# boss conversation naming that task. It is a *message*, not a shortcut: the
# turn runs in the same conversation, under the same fleet-admin helper and
# behind the same y/n confirmation cards a human's message gets, so every risky
# action still needs the human's ``y``. Two rules keep it calm -- one turn at a
# time (never while the boss conversation is busy), and at most one task per
# tick, oldest first, with the rest of a burst left pending.
#
#: The task states the watcher reacts to, and the one-line message each starts.
BOSS_AUTO_PROMPTS = {
    "ready": "[auto] %s is ready, handle it (verify, apply/test/push/activate; "
             "apply, push and activate are auto-approved for agent-orchestrator "
             "only, everything else still waits for a y/n card).",
    "done": "[auto] %s is done (report).",
    "rejected": "[auto] %s is rejected, investigate why it failed and requeue a "
                "fixed task if appropriate.",
    "escalated": "[auto] %s is escalated, investigate why it escalated and "
                 "handle or requeue if appropriate.",
}
#: Prompts for waking a non-boss project chat when its own task finishes.
CHAT_AUTO_PROMPTS = {
    "ready": "[auto] %s is ready (reviewed and passed). Summarize the result "
             "for the user or queue follow-up work if needed.",
    "done": "[auto] %s is done (report).",
    "rejected": "[auto] %s is rejected, investigate why it failed and requeue a "
                "fixed task if appropriate.",
    "escalated": "[auto] %s is escalated, investigate why it escalated and "
                 "handle or requeue if appropriate.",
}
#: Maximum report text embedded directly in an auto wake message.
AUTO_REPORT_PROMPT_CHARS = 8000
#: Project whose tasks always wake the pinned boss conversation.
BOSS_AUTO_OWN_PROJECT = "agent-orchestrator"
#: How many auto boss turns one day may start before the watcher stands down.
#: Two hundred turns is a working day's worth of hands-off progress; the cap is
#: a runaway guard, not a budget the operator has to think about.
BOSS_AUTO_DEFAULT_CAP = 200
#: How much of a finished auto turn's answer rides along in its summary line.
BOSS_AUTO_SUMMARY_CHARS = 200


def one_line(text):
    """Whitespace-collapsed text (the summary line is always one line)."""
    return " ".join(str(text or "").split())


def boss_auto_summary(auto, message, stopped=False):
    """One concise line about a finished auto turn: what the phone shows."""
    auto = auto if isinstance(auto, dict) else {}
    label = str(auto.get("short_name") or auto.get("task_id") or "?")
    status = str(auto.get("status") or "?")
    if stopped:
        detail = "stopped"
    else:
        text = (message or {}).get("text") if isinstance(message, dict) else ""
        detail = chat_reply_headline(text) or "no reply"
    return one_line("[auto] %s %s: %s" % (label, status, detail))[
        :BOSS_AUTO_SUMMARY_CHARS]


def fleet_updating(state):
    """True while a fleet update is actively draining or swapping trees.

    Unlike :func:`activation_waiting`, a merely ``waiting`` marker (a pre-flight
    that stood down because a runner was busy, with nothing swapping and no
    restart scheduled) or an unapproved confirm card does *not* count as an
    active update.
    """
    draining = getattr(state, "activation_draining", None)
    try:
        if draining is not None and draining():
            return True
    except Exception:
        return True
    executor = getattr(state, "admin_executor", None)
    marker = None
    if executor is not None:
        try:
            marker = executor.activation_marker()
        except Exception:
            return True
    if isinstance(marker, dict) and str(marker.get("state") or "") == "in-flight":
        try:
            updated = float(marker.get("updated") or 0.0)
        except (TypeError, ValueError):
            updated = 0.0
        if not updated or time.time() - updated <= ACTIVATION_STALE_AFTER:
            return True
    return False


def activation_waiting(state):
    """True while an activation is waiting for its moment.

    Three things mean "an activation is pending": the drain is on (it is
    waiting for the live chats to finish), the executor recorded a marker that
    is ``in-flight`` or ``waiting`` (a runner was busy when it was asked for, or
    it is running right now), or an ``activate`` confirmation card is still on
    the board. A turn started in any of those would either be restarted away or
    queue work behind a tree swap, so the autonomous boss stands down and
    leaves its transitions pending for the tick after the activation landed. A
    marker older than ``ACTIVATION_STALE_AFTER`` belongs to a helper that died
    and never blocks anything.
    """
    draining = getattr(state, "activation_draining", None)
    try:
        if draining is not None and draining():
            return True
    except Exception:
        return True
    executor = getattr(state, "admin_executor", None)
    marker = None
    if executor is not None:
        try:
            marker = executor.activation_marker()
        except Exception:
            return True
    if isinstance(marker, dict) and str(marker.get("state") or "") in (
            "in-flight", "waiting"):
        try:
            updated = float(marker.get("updated") or 0.0)
        except (TypeError, ValueError):
            updated = 0.0
        if not updated or time.time() - updated <= ACTIVATION_STALE_AFTER:
            return True
    confirms = getattr(state, "confirms", None)
    if confirms is not None:
        try:
            if confirms.has_pending("activate"):
                return True
        except Exception:
            return True
    return False


def activation_waiting_for(state):
    """The runners an activation is waiting for, or ``[]`` when it waits for none.

    Only a fresh ``waiting`` marker counts: that is the one an activation left
    behind when its pre-flight stood down because a runner was still busy. The
    chat names those runners ("waiting for worker1") instead of the generic
    "working". A marker older than ``ACTIVATION_STALE_AFTER`` belongs to a
    helper that died and names nobody.
    """
    executor = getattr(state, "admin_executor", None)
    if executor is None:
        return []
    try:
        marker = executor.activation_marker()
    except Exception:
        return []
    if not isinstance(marker, dict) or str(marker.get("state") or "") != "waiting":
        return []
    try:
        updated = float(marker.get("updated") or 0.0)
    except (TypeError, ValueError):
        updated = 0.0
    if updated and time.time() - updated > ACTIVATION_STALE_AFTER:
        return []
    names = []
    for name in marker.get("waiting_for") or ():
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    return names


#: Guards the per-state retry record below, not the retry itself.
_ACTIVATION_RETRY_GUARD = threading.Lock()


def _activation_retry_guard(state):
    """The lock and the flag that keep one activation retry in flight."""
    with _ACTIVATION_RETRY_GUARD:
        guard = getattr(state, "_activation_retry_guard", None)
        if not isinstance(guard, dict):
            guard = {"lock": threading.Lock(), "running": False}
            try:
                state._activation_retry_guard = guard
            except Exception:
                return None
        return guard


def _release_activation_retry(guard):
    with guard["lock"]:
        guard["running"] = False


def _note_waiting_runners(executor, marker, names):
    """Refresh a waiting marker's runners, keeping its own stale clock.

    A retry that keeps finding the runner busy must not keep the marker young
    forever, so the original ``updated`` is written back untouched.
    """
    wanted = [name for name in (names or []) if name]
    recorded = [str(name) for name in (marker.get("waiting_for") or [])]
    if wanted == recorded:
        return
    try:
        executor.record_activation(marker.get("sha") or "", "waiting",
                                   waiting_for=wanted,
                                   followup=marker.get("followup") or "",
                                   updated=marker.get("updated") or None)
    except Exception:
        pass


def maybe_retry_waiting_activation(state, async_run=True):
    """Retry an activation that stood down for a busy runner; True when started.

    A ``waiting`` marker is the only activation nobody would ever pick up: the
    pre-flight stood down before a tree was paused or swapped, so the commit is
    not applied and no detached helper is coming back for it. The dispatcher's
    and the auto boss's every tick asks here, and the moment every activation
    runner is online, healthy and idle the very same sha -- with the followup it
    saved -- is activated.

    A marker older than ``ACTIVATION_STALE_AFTER`` is dropped instead: the
    thing that wrote it is gone and nothing is waiting for it any more. It is
    dropped as ``abandoned`` while it still remembers the commit that ran
    before this sha's first swap, so the retry after it keeps its rollback.
    A drain or swap in progress, and a retry already running (one flag per
    state), both stand this pass down. ``async_run`` puts the activation on a
    daemon thread so a tick never blocks on it; tests run it inline.
    """
    executor = getattr(state, "admin_executor", None)
    ops = getattr(executor, "ops", None)
    if executor is None or ops is None:
        return False
    try:
        marker = executor.activation_marker()
    except Exception:
        return False
    if not isinstance(marker, dict) or str(marker.get("state") or "") != "waiting":
        return False
    sha = str(marker.get("sha") or "").strip()
    if not sha:
        return False
    try:
        updated = float(marker.get("updated") or 0.0)
    except (TypeError, ValueError):
        updated = 0.0
    if updated and time.time() - updated > ACTIVATION_STALE_AFTER:
        # Nothing is waiting for this marker any more, but a marker that
        # remembers the commit which ran before this sha's first swap is kept
        # as ``abandoned`` instead of being forgotten: the tree may already be
        # on the target, and a later activation of the very same sha would then
        # have no rollback at all. An ``abandoned`` marker refuses nothing and
        # holds no drain back, so the commit stays retryable.
        try:
            if str(marker.get("prev_sha") or marker.get("rollback_sha") or ""):
                executor.record_activation(sha, "abandoned")
            else:
                executor.forget_activation()
        except Exception:
            pass
        return False
    if fleet_updating(state):
        return False
    guard = _activation_retry_guard(state)
    if guard is None:
        return False
    with guard["lock"]:
        if guard["running"]:
            return False
        guard["running"] = True
    started = False
    try:
        try:
            ops.preflight()
        except AdminError as error:
            # Still busy: only the names it waits for may change.
            if error.status == 409:
                _note_waiting_runners(executor, marker, blocking_runners(error))
            return False
        except Exception:
            return False
        detail = {"sha": sha}
        followup = str(marker.get("followup") or "").strip()
        if followup:
            detail["followup"] = followup
        started = True
    finally:
        if not started:
            _release_activation_retry(guard)

    def run():
        try:
            executor.run_risky("activate", dict(detail))
        except Exception:
            # A retry that fails again leaves its own marker behind (waiting,
            # applied or forgotten); this pass has nothing left to add.
            pass
        finally:
            _release_activation_retry(guard)

    if not async_run:
        run()
        return True
    thread = threading.Thread(target=run, name="cockpit-activation-retry",
                              daemon=True)
    try:
        thread.start()
    except Exception:
        _release_activation_retry(guard)
        return False
    return True


def start_boss_auto_turn(state, conversation, task_id, status, text,
                         short_name=""):
    """Start one auto turn in the pinned boss conversation; True when it ran.

    It goes through the same 409-busy path a human's message takes, so a live
    turn (human or auto) or an unanswered confirmation card is never overtaken.
    The turn carries ``auto=``, which is what keeps the generic chat-reply ping
    from firing a second time and what lets the watcher record the summary.

    While an activation is waiting (see :func:`activation_waiting`) it is not
    started either: the restart it asks for would cut the turn off, and the tick
    that wanted it will find the task again once the activation is done.
    """
    conversation_id = str((conversation or {}).get("id") or "")
    if not conversation_id:
        return False
    if activation_waiting(state):
        return False
    try:
        auto_doc = {"conversation": conversation_id,
                    "task_id": str(task_id), "status": str(status)}
        if short_name:
            auto_doc["short_name"] = str(short_name)
        start_async_turn(state, conversation_id, text, auto=auto_doc)
    except HttpError:
        # A busy conversation is the "skip this tick" answer, never an error.
        return False
    return True


def finish_boss_auto_turn(state, auto, message, stopped=False, requeue=False):
    """Close one auto turn through the watcher that started it."""
    watcher = getattr(state, "boss_auto", None)
    if watcher is None:
        return ""
    try:
        return watcher.finish_turn(auto, message, stopped=stopped, requeue=requeue)
    except Exception:
        # A finished turn may never be failed by its own bookkeeping.
        return ""


class BossAutoWatcher:
    """The autonomous boss: one task transition, one boss turn, at a time.

    ``tick()`` is the whole behaviour and is callable on its own (tests drive it
    directly); ``start()`` only puts it on a timer, and only when the caller
    opted in with a positive interval *and* the queue is wired -- so a server
    built directly, by a test or by an embedder, never polls anything on its
    own. The CLI is what turns it on in the real service.

    The single-turn rule is enforced twice: ``self._in_flight`` under
    ``self._lock`` (one watcher pass at a time) and the boss conversation's own
    state (a live turn of any kind, or a pending confirmation card). A busy
    tick changes nothing, so every pending task is looked at again later.
    """

    def __init__(self, state, interval=0.0, daily_cap=BOSS_AUTO_DEFAULT_CAP,
                 clock=None, day=None, dispatch=None):
        self.state = state
        self.store = getattr(state, "store", None)
        self.interval = max(0.0, float(interval or 0.0))
        self.daily_cap = max(1, int(daily_cap or BOSS_AUTO_DEFAULT_CAP))
        self._clock = (clock if clock is not None
                       else (lambda: _state_now(self.state)))
        # The local calendar day the daily cap counts in (the operator's own
        # clock: "200 turns a day" means their day, not UTC's).
        self._day = day if day is not None else self._local_day
        self._dispatch = dispatch
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._in_flight = False

    # -- lifecycle ---------------------------------------------------------

    def enabled(self):
        """True when a tick would really look at the queue."""
        return self.interval > 0 and getattr(self.state, "queue_actions", None) is not None

    def start(self):
        """Start the polling thread (idempotent; a no-op while disabled)."""
        if not self.enabled():
            return None
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        thread = threading.Thread(target=self._loop, name="cockpit-boss-auto",
                                  daemon=True)
        self._thread = thread
        thread.start()
        return thread

    def stop(self, timeout=5.0):
        """Ask the thread to finish and wait for it (idempotent)."""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def _loop(self):
        # ``wait`` first: the first poll happens one interval after startup,
        # never in the middle of a server's own startup work.
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception:
                sys.stderr.write("cockpit_server: boss watcher tick failed\n")
                sys.stderr.flush()

    def _local_day(self):
        return time.strftime("%Y-%m-%d", time.localtime(self._clock()))

    def _today(self):
        try:
            return str(self._day() or "")
        except Exception:
            return self._local_day()

    # -- the switch --------------------------------------------------------

    def status(self):
        """The status the badge and ``GET /v1/boss/auto`` report.

        ``daily_count >= daily_cap`` is the stand-down state: the watcher starts
        no further auto turn today, so a client can read the cap's remaining
        room straight off the two figures without a separate flag.
        """
        doc = self._doc()
        day = self._today()
        count = int(doc["daily_count"]) if doc["day"] == day else 0
        return {"enabled": self.enabled(), "quiet": bool(doc["quiet"]),
                "daily_count": count, "daily_cap": self.daily_cap,
                "day": day, "in_flight": bool(self._in_flight),
                "last_summary": doc["last_summary"]}

    def set_quiet(self, quiet):
        """Turn quiet mode on or off (persisted); returns the new status."""
        if not isinstance(quiet, bool):
            raise ValueError("quiet must be true or false")
        self.store.update_boss_auto(quiet=quiet)
        return self.status()

    # -- one pass ----------------------------------------------------------

    def tick(self):
        """One pass over the queue; the task id it started a turn for, or None."""
        with self._lock:
            if self._in_flight:
                return None
            # Before standing down for a waiting activation, give it its chance:
            # the runner it waits for may be free again by now.
            try:
                maybe_retry_waiting_activation(self.state)
            except Exception:
                pass
            snapshot = self._snapshot()
            if snapshot is None:
                # An unreachable queue says nothing about a task's state: never
                # seed and never fire on a guess.
                return None
            # The queue is reachable: catch up on projects stored while it was
            # away. A sync failure is a log line, never a broken watcher.
            try:
                sync_unregistered_projects(self.state)
            except Exception:
                sys.stderr.write("cockpit_server: project sync failed\n")
                sys.stderr.flush()
            doc = self._doc_or_none()
            if doc is None:
                self._seed(snapshot)
                return None
            day = self._today()
            if doc["day"] != day:
                # A new day: the cap starts over (and may warn once again).
                doc["day"] = day
                doc["daily_count"] = 0
            transitions = self._transitions(snapshot, doc["seen"])
            if not transitions:
                self._remember(doc, snapshot)
                self._write(doc)
                return None
            if doc["quiet"]:
                # Quiet: no auto turn, and nothing marked as handled -- the
                # burst waits, untouched, for the human to turn quiet off.
                self._write(doc)
                return None
            if doc["daily_count"] >= self.daily_cap:
                if doc["cap_notified_day"] != day:
                    doc["cap_notified_day"] = day
                    self._write(doc)
                    self._notify(BOSS_AUTO_CAP_NOTE % {
                        "count": doc["daily_count"], "cap": self.daily_cap})
                    return None
                self._write(doc)
                return None
            picked = None
            for task_id, status, task in transitions:
                conversation = self._target_conversation(task)
                if conversation is None:
                    continue
                if self._busy(conversation):
                    continue
                picked = (conversation, task_id, status, task)
                break
            if picked is None:
                # Leave everything pending; not one task is marked seen.
                self._write(doc)
                return None
            conversation, task_id, status, task = picked
            self._in_flight = True
            started = self._start(conversation, task_id, status, task=task)
            if not started:
                self._in_flight = False
                self._write(doc)
                return None
            # Only the task that really started is handled; the rest of a burst
            # keeps its previous entry, so the next tick sees it again.
            doc["daily_count"] = int(doc["daily_count"]) + 1
            self._remember(doc, snapshot, started=task_id, status=status)
            self._write(doc)
            return task_id

    def finish_turn(self, auto, message, stopped=False, requeue=False):
        """Close one auto turn: persist its summary, then ring the phone once.

        When ``requeue=True`` (the auto-wake turn hit a provider quota/outage),
        revert the task's ``seen`` entry (if still equal to ``status``) and
        decrement ``daily_count`` under ``self._lock``, clear ``_in_flight``,
        and skip the failure phone alert so the task wakes again cleanly after
        ``resume_at``.

        The summary is written before the alert is attempted and whether or not
        ntfy is configured, so a missing or broken phone can never cost the
        operator the record of what the turn answered. Nothing in here can
        raise into the turn that just finished, and the in-flight guard is
        cleared either way.
        """
        auto = dict(auto or {})
        if requeue:
            task_id = str(auto.get("task_id") or "")
            status = str(auto.get("status") or "")
            with self._lock:
                try:
                    doc = self._doc()
                    if task_id and doc["seen"].get(task_id) == status:
                        doc["seen"].pop(task_id, None)
                    doc["daily_count"] = max(0, int(doc.get("daily_count") or 0) - 1)
                    self._write(doc)
                except Exception:
                    pass
                self._in_flight = False
            return ""
        try:
            summary = boss_auto_summary(auto, message, stopped=stopped)
        except Exception:
            summary = ""
        if summary:
            try:
                self.store.update_boss_auto(last_summary=summary)
            except Exception:
                pass
        with self._lock:
            self._in_flight = False
        if summary:
            self._notify(summary, auto)
        return summary

    # -- pieces ------------------------------------------------------------

    def _doc(self):
        """The persisted state, or its defaults when it was never written."""
        try:
            doc = self.store.load_boss_auto()
        except Exception:
            doc = None
        return boss_auto_default() if doc is None else doc

    def _doc_or_none(self):
        """The persisted state, or None when it was never written (seed me)."""
        try:
            return self.store.load_boss_auto()
        except Exception:
            # A corrupt document is rewritten from the queue's current state
            # instead of stopping the watcher for good.
            return None

    def _write(self, doc):
        """Persist the fields a tick owns -- never ``quiet`` or the summary.

        The quiet switch is the human's (an HTTP PUT may land mid-tick) and
        ``last_summary`` belongs to the turn that just finished, so a tick
        writes back only what it actually decided, merged into whatever the
        store holds at that moment.
        """
        self.store.update_boss_auto(day=doc["day"],
                                    daily_count=doc["daily_count"],
                                    seen=doc["seen"],
                                    cap_notified_day=doc["cap_notified_day"])

    def _snapshot(self):
        """The queue's tasks, or None when it could not be read."""
        queue = getattr(self.state, "queue_actions", None)
        if queue is None:
            return None
        try:
            tasks = queue.list_tasks()
        except Exception:
            return None
        return [task for task in tasks if isinstance(task, dict)]

    def _seed(self, snapshot):
        """Remember the queue exactly as it is now: a deploy never fires.

        Every seeded id is live by definition, so the map is capped the way a
        tick would cap it: a long queue's passive rows do not all have to be
        remembered, while a seeded actionable row is never dropped (dropping it
        would fire a turn for work that was already there).
        """
        doc = boss_auto_default()
        doc["day"] = self._today()
        seen = {}
        for task in snapshot:
            task_id = _auto_task_id(task)
            if task_id:
                seen[task_id] = _auto_task_status(task)
        doc["seen"] = trim_boss_auto_seen(seen, present=set(seen))
        self._write(doc)

    def _transitions(self, snapshot, seen):
        """Every actionable move, oldest first: [(task id, status, task), ...]."""
        found = []
        for task in snapshot:
            task_id = _auto_task_id(task)
            if not task_id:
                continue
            status = _auto_task_status(task)
            if status not in BOSS_AUTO_PROMPTS:
                continue
            if seen.get(task_id) == status:
                continue
            found.append((_auto_task_created(task), task_id, status, task))
        found.sort(key=lambda entry: (entry[0], entry[1]))
        return [(task_id, status, task) for _created, task_id, status, task in found]

    def _remember(self, doc, snapshot, started=None, status=None):
        """Record the passive states, plus the one task this tick handled.

        An actionable task that was *not* started -- a burst's leftovers, a
        quiet period, a busy conversation -- keeps its previous entry, so the
        next tick still reads it as an unhandled transition.
        """
        seen = doc["seen"]
        present = set()
        for task in snapshot:
            task_id = _auto_task_id(task)
            if not task_id:
                continue
            present.add(task_id)
            current = _auto_task_status(task)
            if current in BOSS_AUTO_PROMPTS:
                if task_id == started and current == status:
                    seen[task_id] = current
                continue
            seen[task_id] = current
        # Capped, but never at the cost of re-handling: only entries for tasks
        # the queue dropped, and passive states, are ever forgotten.
        doc["seen"] = trim_boss_auto_seen(seen, present=present)

    def _boss_conversation(self):
        """The pinned ``★`` boss conversation, created when it is missing."""
        store = self.store
        try:
            conversation = store.pinned_conversation()
        except Exception:
            return None
        if conversation is not None:
            return conversation
        try:
            ensure_boss_conversation(store, default_model(self.state),
                                     boss_provider(self.state))
        except Exception:
            return None
        try:
            return store.pinned_conversation()
        except Exception:
            return None

    def _busy(self, conversation):
        """True while the boss conversation must not be given another turn."""
        conversation_id = str((conversation or {}).get("id") or "")
        if not conversation_id:
            return True
        # A fleet update is waiting (draining, a waiting or in-flight activation
        # marker, an activate card on the board): a turn started now would be
        # restarted away or queue work behind a tree swap, so this tick stands
        # down and its transitions stay pending for the tick after it landed.
        if activation_waiting(self.state):
            return True
        turns = getattr(self.state, "active_turns", None)
        if turns is not None:
            try:
                if turns.get(conversation_id) is not None:
                    return True
            except Exception:
                return True
        confirms = getattr(self.state, "confirms", None)
        if confirms is not None:
            try:
                if confirms.pending(conversation_id) is not None:
                    return True
            except Exception:
                return True
        if self.store is not None and hasattr(self.store, "get_job_state"):
            try:
                job = self.store.get_job_state(conversation_id)
                if job.get("turn_in_progress"):
                    return True
                resume_at = float(job.get("resume_at") or 0.0)
                if resume_at > 0.0 and float(self._clock()) < resume_at:
                    return True
            except Exception:
                pass
        return False

    def _target_conversation(self, task):
        """Which conversation to wake for ``task``.

        ``agent-orchestrator`` tasks always wake the pinned boss conversation.
        Every other project wakes the chat that started the task, falling back
        to the boss conversation only when that chat is gone or unknown.
        """
        task = task if isinstance(task, dict) else {}
        project = str(task.get("project") or "")
        if project == BOSS_AUTO_OWN_PROJECT:
            return self._boss_conversation()
        task_id = _auto_task_id(task)
        origin_id = str(task.get("source_conversation") or "").strip()
        if origin_id:
            try:
                return self.store.get_conversation(origin_id)
            except Exception:
                pass
        if task_id and hasattr(self.store, "find_conversation_for_task"):
            try:
                found = self.store.find_conversation_for_task(task_id)
                if found is not None:
                    return found
            except Exception:
                pass
        return self._boss_conversation()

    def _auto_prompt(self, conversation, task_id, status, task=None):
        """The message that wakes ``conversation`` for ``task_id``."""
        label = _task_short_name(task) or task_id
        if status == "done":
            report = str((task or {}).get("report") or "").strip()
            if not report:
                queue = getattr(self.state, "queue_actions", None)
                if queue is not None and hasattr(queue, "task"):
                    try:
                        full = queue.task(task_id)
                        if isinstance(full, dict):
                            report = str(full.get("report") or "").strip()
                            label = _task_short_name(full) or label
                    except Exception:
                        pass
            if len(report) > AUTO_REPORT_PROMPT_CHARS:
                prefix = "[...truncated...]\n"
                report = prefix + report[-(AUTO_REPORT_PROMPT_CHARS - len(prefix)):]
            if report:
                return "[auto] %s is done (report):\n\n%s" % (label, report)
            return "[auto] %s is done (report)." % label
        prompts = (BOSS_AUTO_PROMPTS if (conversation or {}).get("pinned")
                   else CHAT_AUTO_PROMPTS)
        return prompts[status] % label

    def _start(self, conversation, task_id, status, task=None):
        """Start one auto turn; False when it did not start."""
        text = self._auto_prompt(conversation, task_id, status, task=task)
        short_name = _task_short_name(task)
        dispatch = self._dispatch
        try:
            if dispatch is not None:
                return bool(dispatch(conversation, task_id, status, text))
            return bool(start_boss_auto_turn(self.state, conversation, task_id,
                                             status, text, short_name=short_name))
        except Exception:
            return False

    def _notify(self, summary, auto=None):
        """Hand one line to the phone publisher; never raises."""
        notify = getattr(self.state, "chat_notify", None)
        summary = one_line(summary)
        if notify is None or not summary:
            return False
        payload = {"summary": summary, "kind": "boss auto"}
        conversation_id = str((auto or {}).get("conversation") or "")
        if conversation_id:
            payload["conversation"] = conversation_id
        try:
            notify(payload)
        except Exception:
            # A phone may never fail, delay or change the turn it describes.
            return False
        return True


BOSS_AUTO_CAP_NOTE = ("[auto] daily cap reached: %(count)d/%(cap)d auto turns "
                      "today, standing down until tomorrow")
#: The job's ``stuck_reason`` when a waiting task cannot be woken because the
#: day's auto turns are spent: the one place the pause is described, so the
#: dashboard, the job status and the tests all say the same thing.
BOSS_AUTO_CAP_PAUSE_REASON = ("auto-boss daily cap reached; step in to handle "
                              "finished task")


def _auto_task_id(task):
    """A queue task's id, or "" when it has none worth acting on."""
    task_id = (task or {}).get("id")
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        return ""
    return task_id


def _auto_task_status(task):
    """A queue task's status as a short lowercase word ("" when unknown)."""
    status = (task or {}).get("status")
    return status.strip().lower()[:32] if isinstance(status, str) else ""


def _auto_task_created(task):
    """A queue task's creation stamp for the oldest-first order (0 when none)."""
    created = (task or {}).get("created")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return 0.0
    return float(created)


# -- server-side message queue dispatcher ------------------------------------
#
# Queued messages live on worker1 (CockpitStore's message_queues.json), never
# only in an open TUI on the operator's laptop. When a turn ends, the
# dispatcher checks whether the current job is *really* finished before sending
# the next queued message:
#   - code review failed -> auto-continue to fix the review first;
#   - active worker task in flight -> wait calmly (never count as stuck);
#   - worker task finished and awaiting auto-wake -> let BossAutoWatcher wake
#     the chat first (never fire the next queued message prematurely);
#   - turn stopped at a limit -> auto-continue the old job first;
#   - only once the job is truly finished -> pop and start the next queued
#     message (unless its head is currently paused in an edit lease).

IN_FLIGHT_TASK_STATUSES = frozenset({"queued", "running", "review_pending", "reviewing"})
ACTIONABLE_TASK_STATUSES = frozenset(BOSS_AUTO_PROMPTS)
MAX_AUTO_CONTINUES = 3
DEFAULT_QUOTA_COOLDOWN = 3600
QUOTA_RESET_MARGIN_SECONDS = 60.0
QUEUE_DISPATCH_INTERVAL = 5.0
WORKER_WAIT_CACHE_SECONDS = 5.0
LIMIT_CONTINUE_PROMPT = (
    "[auto] The previous turn stopped before finishing (%s). "
    "Continue from where you left off and finish the current job."
)
QUOTA_CONTINUE_PROMPT = (
    "[auto] AI provider is available again. "
    "Continue from where you left off and finish the current job."
)
QUOTA_CONTINUE_WITH_TEXT_PROMPT = (
    QUOTA_CONTINUE_PROMPT
    + "\n\nOriginal message to handle if not already completed:\n%s"
)
REVIEW_CONTINUE_PROMPT = (
    "[auto] Code review did not pass (%s). "
    "Fix the remaining issues, verify the relevant tests, and finish the current job."
)
STUCK_PAUSED_NOTE = (
    "Paused automatic retries after %d attempts (%s). "
    "Queued messages are waiting until you step in."
)


def _env_int(name, default):
    """Positive integer from environment variable ``name``, or ``default``."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


def _state_now(state):
    """Current wall-clock epoch for ``state`` (injectable for tests)."""
    clock = getattr(state, "clock", None)
    if callable(clock):
        return float(clock())
    store = getattr(state, "store", None)
    sclock = getattr(store, "_clock", None)
    if callable(sclock):
        return float(sclock())
    return float(time.time())


def _next_local_midnight(now):
    """Epoch seconds of the next local midnight (00:00:00) plus a 5s buffer."""
    lt = time.localtime(float(now))
    tomorrow = datetime.date(lt.tm_year, lt.tm_mon, lt.tm_mday) + datetime.timedelta(days=1)
    return float(time.mktime((tomorrow.year, tomorrow.month, tomorrow.day,
                              0, 0, 5, 0, 0, -1)))


def _conversation_providers(state, conversation, errors=()):
    """Canonical provider names actually configured/used for this conversation."""
    providers = set()
    for err in errors or ():
        prov = str(getattr(err, "provider", "") or "").strip()
        if prov:
            providers.add(fleet_ai_config.canonical_provider(prov.lower()))
    project = (conversation or {}).get("project")
    engine = getattr(state, "chat", None)
    role = None
    if engine is not None and callable(getattr(engine, "role_for", None)):
        role = engine.role_for(project)
    elif callable(getattr(state, "role_for", None)):
        try:
            role = state.role_for("boss", project=project)
        except Exception:
            role = None
    if isinstance(role, dict) and role.get("provider"):
        prov = fleet_ai_config.canonical_provider(str(role["provider"]).strip().lower())
        runners = getattr(state, "runners", None) or {}
        custom_factory = (
            engine is not None
            and getattr(engine, "runner_factory", None) is not None
            and getattr(engine, "runner_factory", None) != getattr(state, "runner_for", None)
        )
        if custom_factory or prov in runners or str(role["provider"]) in runners:
            providers.add(prov)
    fallback = getattr(engine, "fallback", None) if engine is not None else None
    if fallback is None:
        fallback = getattr(state, "fallback_role", None)
    if isinstance(fallback, dict) and fallback.get("provider"):
        providers.add(fleet_ai_config.canonical_provider(
            str(fallback["provider"]).strip().lower()))
    return providers


def _parse_reset(text, now=None):
    """Best-effort quota reset parser via lazy ``fleet`` import."""
    try:
        import fleet
        return fleet.parse_reset(text, now=now)
    except Exception:
        return None


def _compute_quota_resume_at(state, conversation, error):
    """Earliest future reset + 60s across primary/fallback errors and active
    benches for this conversation's actual providers, or ``now + cooldown``."""
    now = _state_now(state)
    all_errors = [error] + list(getattr(error, "prior_errors", None) or ())
    candidates = []
    for err in all_errors:
        msg = str(getattr(err, "message", "") or "")
        if msg:
            parsed = _parse_reset(msg, now=now)
            if parsed is not None and parsed > now:
                candidates.append(float(parsed))
        raw = getattr(err, "raw", None)
        if raw:
            parsed = _parse_reset(redact.redact(str(raw)), now=now)
            if parsed is not None and parsed > now:
                candidates.append(float(parsed))
    allowed = _conversation_providers(state, conversation, errors=all_errors)
    queue = getattr(state, "queue_actions", None)
    if allowed and queue is not None and callable(getattr(queue, "benches", None)):
        try:
            benches = queue.benches() or {}
        except Exception:
            benches = {}
        if isinstance(benches, dict):
            for prov, bench_until in benches.items():
                if not isinstance(prov, str) or not prov.strip():
                    continue
                canon = fleet_ai_config.canonical_provider(prov.strip().lower())
                if canon not in allowed:
                    continue
                if (isinstance(bench_until, (int, float))
                        and not isinstance(bench_until, bool)
                        and math.isfinite(bench_until)
                        and float(bench_until) > now):
                    candidates.append(float(bench_until))
    if candidates:
        return min(candidates) + QUOTA_RESET_MARGIN_SECONDS
    override = getattr(state, "quota_cooldown", None)
    cooldown = (float(override) if override is not None
                else float(_env_int("FLEET_COOLDOWN", DEFAULT_QUOTA_COOLDOWN)))
    return now + cooldown


def _quota_pause_note(error, until, now):
    """One calm, secret-free system note explaining the automatic pause."""
    provider = str(getattr(error, "provider", "") or "AI provider")
    secs = max(0, int(round(float(until) - float(now))))
    if secs >= 3600:
        wait_str = "%dh %dm" % (secs // 3600, (secs % 3600) // 60)
    elif secs >= 60:
        wait_str = "%dm" % max(1, (secs + 30) // 60)
    else:
        wait_str = "%ds" % max(1, secs)
    when = time.strftime("%H:%M", time.localtime(float(until)))
    return ("Paused (%s unavailable; waiting ~%s until %s to resume "
            "automatically, or send a message to retry now)."
            % (provider, wait_str, when))


def conversation_worker_task_state(state, conversation_id, docs=None,
                                   tracked_only=False):
    """Inspect worker tasks belonging to ``conversation_id``'s current job.

    Returns ``{"in_flight": [tid, ...], "unhandled_actionable": [(tid, status), ...],
    "queue_unreachable": bool}``. A task that no longer exists on the queue
    (404) is treated as closed; a transient queue outage fails safe by setting
    ``queue_unreachable=True`` so queued messages never fire prematurely.
    """
    result = {"in_flight": [], "unhandled_actionable": [], "queue_unreachable": False}
    store = getattr(state, "store", None)
    if store is None:
        return result
    try:
        conversation = store.get_conversation(conversation_id)
    except Exception:
        return result
    conversation = sync_conversation_tasks(state, conversation)
    job_state = (store.get_job_state(conversation_id)
                 if hasattr(store, "get_job_state") else {})
    tracked = list(job_state.get("tracked_tasks") or [])
    handled = dict(job_state.get("handled_task_states") or {})
    candidate_ids = list(tracked)
    if not tracked_only and not candidate_ids:
        # Fallback for tasks submitted right before an upgrade: only when
        # tracked_tasks is empty, check the most recent 3 tasks.
        for tid in (conversation.get("tasks") or [])[-3:]:
            if isinstance(tid, str) and tid and tid not in candidate_ids:
                candidate_ids.append(tid)
    if not candidate_ids:
        return result
    doc_map = {}
    if isinstance(docs, list):
        for entry in docs:
            if isinstance(entry, dict) and entry.get("id"):
                doc_map[str(entry["id"])] = entry
    queue = getattr(state, "queue_actions", None)
    tracked_set = set(tracked)
    for tid in candidate_ids:
        task_doc = doc_map.get(tid)
        if task_doc is None:
            if queue is None or not hasattr(queue, "task"):
                continue
            try:
                task_doc = queue.task(tid)
            except QueueRejected as exc:
                if getattr(exc, "status", 0) == 404:
                    continue
                result["queue_unreachable"] = True
                continue
            except (QueueUnreachable, Exception):
                result["queue_unreachable"] = True
                continue
        if not isinstance(task_doc, dict):
            continue
        status = str(task_doc.get("status") or "").strip().lower()
        if status in IN_FLIGHT_TASK_STATUSES:
            result["in_flight"].append(tid)
            if tid in handled and hasattr(store, "update_job_state"):
                # Task was requeued and is running again: clear prior handled
                # state so its next completion is properly waited on.
                new_handled = dict(handled)
                new_handled.pop(tid, None)
                handled = new_handled
                try:
                    store.update_job_state(conversation_id,
                                           handled_task_states=new_handled)
                except Exception:
                    pass
        elif tid in tracked_set and status in ACTIONABLE_TASK_STATUSES:
            if handled.get(tid) != status:
                result["unhandled_actionable"].append((tid, status))
    return result


def conversation_has_active_worker_tasks(state, conversation_id, use_cache=False):
    """True while ``conversation_id`` has any current-job worker task in flight.

    ``use_cache=True`` caches the queue probe for ``WORKER_WAIT_CACHE_SECONDS``
    so hot runner poll loops never hammer the queue with HTTP calls.
    """
    cache = getattr(state, "_worker_wait_cache", None)
    lock = getattr(state, "_worker_wait_lock", None)
    cid = str(conversation_id or "")
    if use_cache and isinstance(cache, dict) and lock is not None:
        now = time.monotonic()
        with lock:
            entry = cache.get(cid)
            if entry is not None and (now - entry[0]) < WORKER_WAIT_CACHE_SECONDS:
                return bool(entry[1])
    info = conversation_worker_task_state(state, cid, tracked_only=True)
    active = bool(info["in_flight"])
    if use_cache and isinstance(cache, dict) and lock is not None:
        with lock:
            cache[cid] = (time.monotonic(), active)
    return active


class MessageQueueDispatcher:
    """Server-side FIFO dispatcher for queued messages and job continuation.

    Lives on worker1 so queued messages keep flowing even when the operator's
    Mac is off, and never sends the next queued message until the current job
    is really finished.
    """

    def __init__(self, state, interval=0.0, max_auto_continues=MAX_AUTO_CONTINUES,
                 auto_nudge_boss=False, clock=None):
        self.state = state
        self.interval = max(0.0, float(interval or 0.0))
        self.max_auto_continues = max(1, int(max_auto_continues or MAX_AUTO_CONTINUES))
        self.auto_nudge_boss = bool(auto_nudge_boss)
        self._clock = clock
        self._lock = threading.RLock()
        self._conv_locks = {}
        self._stop = threading.Event()
        self._thread = None

    def _now(self):
        if callable(self._clock):
            return float(self._clock())
        return _state_now(self.state)

    def _conv_lock(self, conversation_id):
        key = str(conversation_id or "")
        with self._lock:
            lock = self._conv_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._conv_locks[key] = lock
            return lock

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            if self.interval <= 0:
                return False
            self._stop.clear()
            self.auto_nudge_boss = True
            thread = threading.Thread(target=self._loop,
                                      name="cockpit-queue-dispatch",
                                      daemon=True)
            self._thread = thread
            thread.start()
            return True

    def stop(self, timeout=5.0):
        with self._lock:
            thread = self._thread
            self._stop.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def _loop(self):
        # Run one pass shortly after startup so queued messages / pending
        # continuations survive a cockpit restart without waiting a full tick.
        if not self._stop.wait(0.2):
            try:
                self.tick()
            except Exception:
                pass
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception:
                pass

    def job_status_view(self, conversation_id, docs=None):
        """Public summary of whether this conversation's current job is busy."""
        store = self.state.store
        job = (store.get_job_state(conversation_id)
               if hasattr(store, "get_job_state") else {})
        task_state = conversation_worker_task_state(self.state, conversation_id,
                                                    docs=docs)
        waiting_tasks = list(task_state["in_flight"])
        for tid, _st in task_state["unhandled_actionable"]:
            if tid not in waiting_tasks:
                waiting_tasks.append(tid)
        turn_live = self.state.active_turns.get(conversation_id) is not None
        confirm_live = self.state.confirms.pending(conversation_id) is not None
        pending_user_text = str(job.get("pending_user_text") or "")
        needs_continue = bool(job.get("needs_continue") or job.get("review_failed")
                              or pending_user_text)
        continue_reason = (
            "review_failed" if job.get("review_failed")
            else (str(job.get("continue_reason") or "")
                  or ("quota" if pending_user_text else ""))
        )
        stuck_paused = bool(job.get("stuck_paused"))
        stuck_reason = str(job.get("stuck_reason") or "")
        resume_at = float(job.get("resume_at") or 0.0)
        waiting_reset = resume_at > self._now()
        waiting_on_work = bool(waiting_tasks or task_state["queue_unreachable"])
        busy = bool(turn_live or confirm_live
                    or (not stuck_paused and not waiting_reset
                        and (waiting_on_work or needs_continue)))
        return {
            "waiting_tasks": waiting_tasks,
            "needs_continue": needs_continue,
            "continue_reason": continue_reason,
            "stuck_paused": stuck_paused,
            "stuck_reason": stuck_reason,
            "resume_at": resume_at,
            "updating": fleet_updating(self.state),
            "activation_waiting_for": activation_waiting_for(self.state),
            "busy": busy,
        }

    def tick(self):
        """Scan every conversation with pending work and advance what is ready."""
        # An activation that only waits for a busy runner is retried from here
        # too, and even when nothing is queued anywhere: nothing else would ever
        # pick it up once that runner finishes.
        try:
            maybe_retry_waiting_activation(self.state)
        except Exception:
            pass
        store = self.state.store
        if not hasattr(store, "conversations_with_pending_work"):
            return []
        acted = []
        for cid in store.conversations_with_pending_work():
            outcome = self.maybe_dispatch(cid)
            if outcome in ("continued", "dispatched"):
                acted.append((cid, outcome))
        return acted

    def _start_continue(self, conversation_id, prompt, replaying_pending=False):
        try:
            start_async_turn(self.state, conversation_id, prompt,
                             is_continue=True,
                             replaying_pending=replaying_pending)
            return True
        except HttpError:
            return False

    def maybe_dispatch(self, conversation_id):
        """Advance ``conversation_id`` if idle: continue unfinished job or pop next queued."""
        nudge_boss = False
        outcome = "idle"
        with self._conv_lock(conversation_id):
            store = self.state.store
            try:
                conversation = store.get_conversation(conversation_id)
            except Exception:
                return "idle"
            if (callable(getattr(self.state, "is_deleting_project", None))
                    and self.state.is_deleting_project(conversation.get("project"))):
                return "busy"
            # Only an update that is really under way (a drain, or a swap in
            # flight) holds a queued message back. A merely ``waiting`` marker
            # -- a pre-flight that stood down for a busy runner, with nothing
            # paused or swapped -- must never stop the chats from working.
            if fleet_updating(self.state):
                return "busy"
            if self.state.active_turns.get(conversation_id) is not None:
                return "busy"
            if self.state.confirms.pending(conversation_id) is not None:
                return "busy"

            job = store.get_job_state(conversation_id)
            if job.get("turn_in_progress"):
                # The server crashed or restarted mid-turn (no live turn on the
                # board, yet turn_in_progress remained True on disk). Convert it
                # into a pending continuation so we finish the interrupted job
                # first instead of firing the next queued message over it.
                job = store.update_job_state(
                    conversation_id,
                    turn_in_progress=False,
                    needs_continue=True,
                    continue_reason=(job.get("continue_reason")
                                     or ("review_failed" if job.get("review_failed") else "interrupted")),
                    continue_detail=(job.get("continue_detail")
                                     or "previous turn was interrupted by a server restart"),
                )
            now = self._now()
            resume_at = float(job.get("resume_at") or 0.0)
            if resume_at > 0.0 and now < resume_at:
                return "waiting_reset"
            task_state = conversation_worker_task_state(self.state, conversation_id)

            # 1. Code review failed -> continue the old job to fix review first.
            if job.get("review_failed"):
                attempts = int(job.get("continue_attempts") or 0)
                detail = str(job.get("review_detail") or job.get("continue_detail")
                             or "review did not pass")
                if attempts < self.max_auto_continues:
                    store.update_job_state(
                        conversation_id,
                        needs_continue=False,
                        review_failed=False,
                        continue_attempts=attempts + 1,
                    )
                    if self._start_continue(conversation_id,
                                            REVIEW_CONTINUE_PROMPT % detail):
                        return "continued"
                    # Could not start (race/drain): restore pending flag.
                    store.update_job_state(
                        conversation_id,
                        needs_continue=True,
                        review_failed=True,
                        continue_attempts=attempts,
                    )
                    return "busy"
                self._pause_stuck(conversation_id, attempts, detail)
                return "paused"

            # 2. Active worker tasks in flight (or queue unreachable): wait
            #    calmly. Never count as stuck, never fire queued messages yet.
            if task_state["in_flight"] or task_state["queue_unreachable"]:
                return "waiting_tasks"

            # 3. Worker tasks finished and waiting for BossAutoWatcher to wake
            #    this conversation: do not jump ahead with the next queued msg.
            #    Guard against deadlocks where BossAutoWatcher already saw the
            #    transition (so it will never fire again), or is muted/at cap.
            unhandled = list(task_state["unhandled_actionable"])
            if unhandled:
                watcher = getattr(self.state, "boss_auto", None)
                watcher_doc = None
                if watcher is not None and hasattr(watcher, "_doc"):
                    try:
                        watcher_doc = watcher._doc()
                    except Exception:
                        watcher_doc = None
                seen_map = (watcher_doc.get("seen")
                            if isinstance(watcher_doc, dict) else None) or {}
                still_unhandled = []
                for tid, st in unhandled:
                    if seen_map.get(tid) == st:
                        # Watcher already recorded this exact transition and
                        # will not re-wake for it: mark handled to avoid deadlock.
                        store.mark_job_task_handled(conversation_id, tid, st)
                    else:
                        still_unhandled.append((tid, st))
                unhandled = still_unhandled

            if unhandled:
                watcher = getattr(self.state, "boss_auto", None)
                blocked_reason = ""
                daily_cap_hit = False
                if watcher is None:
                    blocked_reason = "auto-boss watcher is unavailable"
                elif not watcher.enabled() and not self.auto_nudge_boss:
                    blocked_reason = "auto-boss watcher is not running; step in to handle finished task"
                else:
                    try:
                        wdoc = watcher._doc()
                    except Exception:
                        wdoc = {}
                    if wdoc.get("quiet"):
                        blocked_reason = "auto-boss is muted; step in to handle finished task"
                    elif (wdoc.get("day") == watcher._today()
                          and int(wdoc.get("daily_count") or 0) >= watcher.daily_cap):
                        daily_cap_hit = True
                if daily_cap_hit:
                    already_waiting = float(job.get("resume_at") or 0.0) > 0.0
                    until = _next_local_midnight(now)
                    store.update_job_state(
                        conversation_id,
                        resume_at=until,
                        stuck_paused=False,
                        stuck_reason="",
                    )
                    if not already_waiting:
                        note = ("Paused until midnight (%s; will resume "
                                "automatically tomorrow, or send a message to "
                                "step in now)." % BOSS_AUTO_CAP_PAUSE_REASON)
                        try:
                            store.append_message(conversation_id, "system", note)
                        except Exception:
                            pass
                    return "waiting_reset"
                if blocked_reason:
                    has_queued = bool(store.queued_message_count(conversation_id))
                    note = ("Queued messages are waiting (%s)." % blocked_reason
                            if has_queued else "")
                    self._pause_stuck(conversation_id, 0, blocked_reason, note=note)
                    return "paused"
                nudge_boss = bool(self.auto_nudge_boss)
                outcome = "waiting_tasks"
            elif (not job.get("stuck_paused")
                  and (job.get("needs_continue") or job.get("pending_user_text"))):
                # 4. Turn stopped at a limit or quota wait -> continue the old job first.
                attempts = int(job.get("continue_attempts") or 0)
                reason = str(job.get("continue_reason") or "")
                detail = str(job.get("continue_detail") or reason
                             or "limit reached")
                pending_text = str(job.get("pending_user_text") or "")
                is_quota_continue = (
                    reason == "quota"
                    or (not job.get("needs_continue") and bool(pending_text))
                )
                if is_quota_continue or attempts < self.max_auto_continues:
                    next_attempts = attempts if is_quota_continue else attempts + 1
                    prev_needs_continue = bool(job.get("needs_continue"))
                    store.update_job_state(
                        conversation_id,
                        needs_continue=False,
                        continue_attempts=next_attempts,
                    )
                    if is_quota_continue:
                        prompt = (QUOTA_CONTINUE_WITH_TEXT_PROMPT % pending_text
                                  if pending_text else QUOTA_CONTINUE_PROMPT)
                    else:
                        prompt = LIMIT_CONTINUE_PROMPT % detail
                    if self._start_continue(
                        conversation_id, prompt,
                        replaying_pending=(is_quota_continue and bool(pending_text)),
                    ):
                        return "continued"
                    store.update_job_state(
                        conversation_id,
                        needs_continue=prev_needs_continue,
                        continue_attempts=attempts,
                    )
                    return "busy"
                self._pause_stuck(conversation_id, attempts, detail)
                return "paused"
            elif job.get("stuck_paused"):
                return "paused"
            else:
                # 5. The old job is truly finished -> prune settled tracked_tasks
                #    so idle conversations stop showing up on periodic ticks, then
                #    peek head, start the turn, and remove head only after the
                #    turn has really started (so no error or crash can drop it).
                if job.get("tracked_tasks"):
                    store.update_job_state(
                        conversation_id,
                        tracked_tasks=[],
                        handled_task_states={},
                    )
                item = store.peek_next_queued_message(conversation_id)
                if item is None:
                    return "idle"
                try:
                    start_async_turn(self.state, conversation_id, item["text"])
                except Exception:
                    # Leave the item untouched at the front of the persisted queue.
                    return "busy"
                try:
                    store.cancel_queued_message(conversation_id, item["id"])
                except Exception:
                    pass
                return "dispatched"

        if nudge_boss:
            watcher = getattr(self.state, "boss_auto", None)
            if watcher is not None:
                try:
                    watcher.tick()
                except Exception:
                    pass
        return outcome

    def _pause_stuck(self, conversation_id, attempts, detail, note=None):
        store = self.state.store
        job = store.get_job_state(conversation_id)
        was_paused = bool(job.get("stuck_paused"))
        store.update_job_state(
            conversation_id,
            needs_continue=False,
            review_failed=False,
            stuck_paused=True,
            stuck_reason=str(detail or "stopped before finishing")[:400],
        )
        if not was_paused:
            if note is None:
                if store.queued_message_count(conversation_id):
                    note = STUCK_PAUSED_NOTE % (
                        max(1, int(attempts)),
                        str(detail or "stopped before finishing"),
                    )
                else:
                    note = ("Stopped automatic retries after %d attempts (%s)."
                            % (max(1, int(attempts)),
                               str(detail or "stopped before finishing")))
            if note:
                try:
                    store.append_message(conversation_id, "system", note)
                except Exception:
                    pass


# -- state -------------------------------------------------------------------


#: The key the installed fleet-note-suggest helper's own token is minted under.
NOTE_HELPER_TOKEN_KEY = "fleet-note-suggest"


class NoteHelperTokens:
    """The internal token the installed ``fleet-note-suggest`` helper presents.

    One random token, generated on demand and kept in memory only; the server
    compares digests, so the raw value is never stored in a file and never
    appears in an answer or a log line. It resolves to the ``notes`` role and
    nothing else, and that role reaches the one propose route: a session may
    suggest a note, and never read one, replace one, approve its own
    suggestion, or reach a chat, actions or admin route with it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._tokens = {}
        self._by_digest = {}

    @staticmethod
    def digest(token):
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    def token_for(self, key):
        """The (stable) notes token of one key; created once, then reused."""
        key = str(key)
        with self._lock:
            token = self._tokens.get(key)
            if token is None:
                token = os.urandom(32).hex()
                self._tokens[key] = token
                self._by_digest[self.digest(token)] = key
            return token

    def owner_for(self, digest):
        """The key a token digest belongs to, or None."""
        with self._lock:
            return self._by_digest.get(str(digest))


class CockpitState:
    """Everything the handlers need; injected so tests can fake the queue and
    the vibe runner. Holds one lock per conversation id so only one turn per
    conversation runs at a time."""

    def __init__(self, store, vibe, projects_root, turns_dir, allowed_prefixes=(),
                 runner_projects=None, queue=None, git_identity=("", ""),
                 fork_owner="",
                 queue_actions_token=None, queue_actions=None, pending=None,
                 chat=None, active_turns=None, chat_config=None, confirms=None,
                 admins=None, admin_executor=None, ai_home=None, runners=None,
                 fallback_role=None, vibe_home=None, quota_provider=None,
                 viewers=None, chat_notify=None, boss_auto=None,
                 boss_daily_cap=BOSS_AUTO_DEFAULT_CAP, code_reviewer=None,
                 boss_availability_probe=None, clock=None, quota_cooldown=None):
        self.store = store
        self.vibe = vibe
        self.clock = clock
        self.quota_cooldown = quota_cooldown
        self.projects_root = projects_root
        self.turns_dir = turns_dir
        self.allowed_prefixes = tuple(allowed_prefixes)
        self.runner_projects = runner_projects
        self.queue = queue
        self.git_identity = git_identity
        # Whose fork ``origin`` points at for every cloned repository (see
        # set_repo_remotes). Empty keeps the clone's own origin, which is what
        # a server with no fork configured has always done.
        self.fork_owner = str(fork_owner or "").strip()
        # Accepted and stored; never logged. Step 2 executes task actions
        # through queue_actions (which holds the actions/submit tokens).
        self.queue_actions_token = queue_actions_token
        self.queue_actions = queue_actions
        # The prepare/confirm pending store (one lock inside; no background
        # thread, expiry is lazy plus pruned on prepare). The same store
        # serves task actions (kind="task", keyed by task id) and machine
        # pause/resume (kind="machine", keyed by runner name): the kind tag
        # keeps the two from ever sharing a slot, so a task id and a runner
        # name that happen to be equal cannot consume each other's pending.
        self.pending = pending if pending is not None else PendingStore()
        # Serializes submit-spool drains across parallel conversations.
        self.spool_lock = threading.Lock()
        self.projects_lock = threading.Lock()
        self._deleting_lock = threading.Lock()
        self._deleting_projects = set()
        # Serializes the read-modify-write of ai_settings.json: two settings
        # saves at once must never interleave a stale document over a fresh one.
        self.ai_settings_lock = threading.Lock()
        self._locks_guard = threading.Lock()
        self._conversation_locks = {}
        # The turn engine (per-message guard, auto-continue, rollover) and the
        # live turn board the HTTP side reads. Both are built here when the
        # caller did not pass them, so an in-process test gets a working
        # server without wiring either one.
        self._chat_guard = threading.Lock()
        self.chat = chat
        self.code_reviewer = code_reviewer
        self.chat_config = chat_config
        # The token the installed fleet-note-suggest helper presents, in
        # memory only: proposing a note is every chat's job, and the token
        # reaches nothing but the notes routes.
        self.note_tokens = NoteHelperTokens()
        # Where ai_settings.json (and the optional ai_catalog.json overlay)
        # live, and how to build a runner per provider. With no factory for a
        # provider the engine keeps the single runner it was built with, so an
        # in-process test needs no wiring at all.
        self.ai_home = (self.store.home if ai_home is None
                        else os.path.abspath(os.path.expanduser(str(ai_home))))
        self.runners = dict(runners or {})
        self.fallback_role = (None if fallback_role is False
                              else (dict(fallback_role) if isinstance(fallback_role, dict)
                                    else None))
        self.boss_availability_probe = boss_availability_probe
        self._boss_avail_lock = threading.Lock()
        self._boss_avail_cache = {}
        self._boss_avail_ttl = 60.0
        self.active_turns = active_turns if active_turns is not None else TurnBoard()
        # The activation drain. While a fleet update waits for the live chats
        # to finish, a new turn in a chat conversation is refused with a plain
        # words 503 -- never killed, never started and then restarted away --
        # and its conversation id is remembered so the restarted cockpit can
        # tell it the update landed. The boss conversation is exempt: it is the
        # one asking for the activation.
        self._activation_guard = threading.Lock()
        self._activation_draining = False
        self._activation_waiters = []
        # The boss conversation's admin side: the pending confirmations (one
        # at a time, single-use, TTL-bounded), the per-conversation admin
        # tokens the installed fleet-admin helper presents (digests only, kept
        # in memory and never logged) and the one executor that runs an
        # approved action. A coding-only conversation can reach none of them.
        self.confirms = confirms if confirms is not None else ConfirmBoard()
        self.admins = admins if admins is not None else AdminTokens()
        self.admin_executor = admin_executor
        # Where the usage strip reads the current session's real context from:
        # the vibe home this server runs its turns in. "" reads no session
        # files, and the strip then falls back to the conversation's own record.
        self.vibe_home = (os.path.abspath(os.path.expanduser(str(vibe_home)))
                          if vibe_home else "")
        # The injectable, honest quota source for the per-provider quota cells:
        # a callable taking one short provider name and returning its real
        # remaining plan/quota (a string or a fraction 0..1) or None. None --
        # the default -- reports "not available" for every provider, because
        # none of the three CLIs exposes a remaining figure (asking a model
        # instead would cost a request and would be a guess).
        self.quota_provider = quota_provider
        self.quota_cache_seconds = QUOTA_CACHE_SECONDS
        self.quota_clock = time.monotonic
        self._quota_guard = threading.Lock()
        self._quota_cache = None
        self._quota_probe = None
        self._quota_stamp = 0.0
        # Which conversation a TUI is looking at right now (a short-lived
        # presence report): a reply that lands in a chat nobody is watching is
        # the one worth a phone alert.
        self.viewers = viewers if viewers is not None else Viewers()
        # The best-effort phone alert of a finished chat reply, sharing the
        # confirm card's own publisher (never None in a real server; a test
        # leaves it None and nothing is ever sent).
        self.chat_notify = chat_notify
        # The autonomous boss watcher. Off unless somebody opts in: an interval
        # of 0 (the default) means a server built directly -- by a test, by an
        # embedder -- never polls the queue on its own; the CLI passes
        # --boss-watch-interval (60 s), which is what turns it on in the real
        # service. ``tick()`` stays callable on its own either way.
        self.boss_auto = (boss_auto if boss_auto is not None
                          else BossAutoWatcher(self, interval=0.0,
                                               daily_cap=boss_daily_cap))
        self._worker_wait_lock = threading.Lock()
        self._worker_wait_cache = {}
        self.queue_dispatcher = MessageQueueDispatcher(self, interval=0.0)
        # The stop request of every conversation that runs a turn: a turn the
        # human stopped ends between steps, and its thread frees the lock.
        self._stops_guard = threading.Lock()
        self._stop_signals = {}
        self._turn_threads_lock = threading.Lock()
        self._turn_threads = []

    def join_turns(self, timeout=5.0):
        """Wait for spawned async turn threads to finish (for clean teardown)."""
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        while True:
            with self._turn_threads_lock:
                alive = [t for t in self._turn_threads if t.is_alive()]
                self._turn_threads = alive
            if not alive:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for thread in alive:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                thread.join(timeout=left)

    # -- the activation drain ----------------------------------------------

    def set_activation_draining(self, draining, sha=""):
        """Turn the drain on, or off -- off returns and clears the waiters.

        On: every new chat turn is refused from now until the cockpit is
        restarted (``sha`` names the commit being activated, and travels with
        the drain's own calls). Off: the activation gave up before it changed
        anything, and the callers get back the conversation ids the drain
        refused, so they may be told (or simply dropped) exactly once.
        """
        with self._activation_guard:
            self._activation_draining = bool(draining)
            if self._activation_draining:
                return []
            waiters = list(self._activation_waiters)
            self._activation_waiters = []
        return waiters

    def activation_draining(self):
        """True while an activation is waiting for the live chats to finish."""
        with self._activation_guard:
            return self._activation_draining

    def note_activation_waiter(self, conversation_id):
        """Remember one chat that was refused a turn by the drain."""
        key = str(conversation_id or "").strip()
        if not key:
            return
        with self._activation_guard:
            if key not in self._activation_waiters:
                self._activation_waiters.append(key)

    def activation_waiters(self):
        """The conversation ids refused a turn by the drain, each once."""
        with self._activation_guard:
            return list(self._activation_waiters)

    # -- stopping a running turn -------------------------------------------

    def begin_stop_signal(self, conversation_id):
        """The signal a turn started now watches for a stop request."""
        signal = threading.Event()
        with self._stops_guard:
            self._stop_signals[str(conversation_id)] = signal
        return signal

    def end_stop_signal(self, conversation_id):
        """Forget a finished turn's signal (its thread is done with it)."""
        with self._stops_guard:
            self._stop_signals.pop(str(conversation_id), None)

    def request_stop(self, conversation_id):
        """Ask the running turn of one conversation to stop; False when idle."""
        with self._stops_guard:
            signal = self._stop_signals.get(str(conversation_id))
        if signal is None:
            return False
        signal.set()
        return True

    def chat_engine(self):
        """The conversation turn engine, built once from this state."""
        with self._chat_guard:
            if self.chat is None:
                self.chat = ChatEngine(
                    store=self.store, vibe=self.vibe, turns_dir=self.turns_dir,
                    preamble=build_preamble,
                    config=self.chat_config or ChatConfig(),
                    board=self.active_turns,
                    resolve=lambda project: self.role_for("boss", project),
                    runner_factory=self.runner_for,
                    fallback=self.fallback_role,
                    code_reviewer=self.code_reviewer,
                    notes_provider=self.notes_block,
                    worker_waiting=lambda cid: conversation_has_active_worker_tasks(
                        self, cid, use_cache=True))
            return self.chat

    # -- fleet notes ---------------------------------------------------------

    def notes_block(self, project_name):
        """The fleet notes block a chat header carries for one project, or "".

        The notes live on worker1, outside every repository, and are read from
        disk on every call, so a note edited between two messages reaches the
        next fresh session. ``projects_doc`` is the current project list, so a
        repository of a multi-repo project (``hami``'s ``hami-dcu-exporter``,
        say) resolves to its project's notes, and ``cockpit_projects_dir``
        lets a project with no note yet seed from its first-version
        ``NOTES.md``. A lookup that fails -- an unusable notes directory, a
        project name that is not a scope -- reads as no notes: a broken notes
        read never kills a chat.
        """
        try:
            return fleet_notes.format_notes_block(
                self.store.home, project_name,
                projects_doc=self.store.projects_path,
                cockpit_projects_dir=self.projects_root)
        except (OSError, ValueError, UnicodeError):
            return ""

    # -- swappable AI -------------------------------------------------------

    def ai_catalog(self):
        """The provider/model catalog: built-in plus the user overlay."""
        return fleet_ai_config.load_catalog(self.ai_home)

    def ai_settings(self):
        """The stored role settings (starting defaults when there is no file)."""
        return fleet_ai_config.load_settings(self.ai_home, self.ai_catalog())

    def save_ai_settings(self, settings):
        """Validate and persist one settings document atomically (0600)."""
        return fleet_ai_config.save_settings(self.ai_home, settings,
                                            self.ai_catalog())

    def role_for(self, role, project=None):
        """The (provider, model, effort) one role runs with for a project."""
        return fleet_ai_config.resolve_role(self.ai_settings(), role,
                                            project=project,
                                            catalog=self.ai_catalog())

    def runner_for(self, role):
        """The session runner for one resolved role; the built-in one when this
        state knows no factory for that provider (so the chat still answers)."""
        role = role or {}
        factory = self.runners.get(str(role.get("provider") or ""))
        if factory is None:
            return self.vibe
        return factory(str(role.get("provider") or ""),
                       str(role.get("model") or ""),
                       str(role.get("effort") or ""))

    def provider_quotas(self):
        """The remaining plan/quota of each provider, from a real source only.

        ``quota_provider`` is the injectable probe and the only way a figure can
        appear (see ``CockpitState.__init__``); with none injected every
        provider answers None, which the strip shows as "not available". One
        answer is reused for ``quota_cache_seconds``, so a chat that repaints
        the strip on every poll never runs a probe -- or a provider CLI -- once
        per request, and the ``GET /v1/conversations/{id}`` path never stalls.
        The probe itself runs OUTSIDE the guard: a slow provider CLI must not
        hold up the requests that only want to read the cache, and the cached
        stamp is the clock read after the probe returned, so a slow probe is
        never aged out the moment it lands.
        """
        probe = self.quota_provider
        if probe is None:
            return fleet_ai_config.provider_quotas()
        with self._quota_guard:
            fresh = (self._quota_cache is not None
                     and self._quota_probe is probe
                     and self.quota_clock() - self._quota_stamp
                     < float(self.quota_cache_seconds))
            if fresh:
                return dict(self._quota_cache)
        quotas = fleet_ai_config.provider_quotas(probe)
        with self._quota_guard:
            self._quota_cache = quotas
            self._quota_probe = probe
            self._quota_stamp = self.quota_clock()
        return dict(quotas)

    def _probe_boss_availability(self, provider):
        """Cached local availability check for one boss provider."""
        probe = self.boss_availability_probe
        if not callable(probe):
            return {"available": True, "reason": ""}
        now = time.monotonic()
        with self._boss_avail_lock:
            cached = self._boss_avail_cache.get(provider)
            if cached is not None and (now - cached[0]) < self._boss_avail_ttl:
                return dict(cached[1])
        try:
            res = probe(provider)
        except Exception:
            res = {"available": True, "reason": ""}
        if not isinstance(res, dict):
            res = {"available": bool(res), "reason": ""}
        entry = {
            "available": bool(res.get("available", True)),
            "reason": str(res.get("reason") or ""),
        }
        with self._boss_avail_lock:
            self._boss_avail_cache[provider] = (now, entry)
        return dict(entry)

    def ai_availability(self, catalog=None):
        """Per-role, per-provider live availability so settings warn before picking."""
        catalog = self.ai_catalog() if catalog is None else catalog
        avail = {role: {} for role in fleet_ai_config.ROLES}
        for provider in fleet_ai_config.providers_for(catalog, "boss"):
            avail["boss"][provider] = self._probe_boss_availability(provider)
        runners = None
        if self.queue_actions is not None and hasattr(self.queue_actions, "list_runners"):
            try:
                runners = self.queue_actions.list_runners()
            except Exception:
                runners = None
        for role, runner_role in (("worker", "work"), ("critic", "review")):
            for provider in fleet_ai_config.providers_for(catalog, role):
                if runners is None:
                    avail[role][provider] = {"available": True, "runners": [], "reason": ""}
                    continue
                ready = []
                for r in runners:
                    if not isinstance(r, dict):
                        continue
                    if not r.get("online") or r.get("paused"):
                        continue
                    r_roles = r.get("roles")
                    if isinstance(r_roles, list) and r_roles and runner_role not in r_roles:
                        continue
                    r_provs = [
                        fleet_ai_config.canonical_provider(str(p))
                        for p in (r.get("providers") or ())
                        if isinstance(p, str) and p
                    ]
                    if provider in r_provs:
                        name = str(r.get("runner") or "")
                        if name:
                            ready.append(name)
                ready = sorted(set(ready))
                if ready:
                    avail[role][provider] = {"available": True, "runners": ready, "reason": ""}
                else:
                    avail[role][provider] = {
                        "available": False,
                        "runners": [],
                        "reason": "no online runner has %s ready" % provider,
                    }
        return avail

    def settings_view(self):
        """GET /v1/settings/ai: the catalog, both scopes, every effective role,
        and live per-role provider availability."""
        catalog = self.ai_catalog()
        settings = self.ai_settings()
        names = [project.get("name") for project in self.store.list_projects()]
        names += [name for name in (settings.get("projects") or {}) if name not in names]
        effective = {"global": fleet_ai_config.effective(settings, catalog)}
        for name in names:
            effective[name] = fleet_ai_config.effective(settings, catalog,
                                                        project=name)
        return {"catalog": catalog, "defaults": settings["defaults"],
                "projects": settings["projects"], "effective": effective,
                "availability": self.ai_availability(catalog)}

    def queued_tasks_for_scope(self, scope="global", project=None, roles=None):
        """Count waiting (``queued``) tasks affected by a settings change."""
        if scope == "project" and not str(project or "").strip():
            raise HttpError(400, "project is required when scope is project")
        if self.queue_actions is None:
            return {"count": 0, "projects": []}
        try:
            all_tasks = self.queue_actions.list_tasks()
        except (QueueRejected, QueueUnreachable) as exc:
            raise HttpError(502, "cannot read queue tasks: %s" % exc) from None
        wanted_roles = [r for r in (roles or ("worker", "critic"))
                        if r in ("worker", "critic")]
        if not wanted_roles:
            return {"count": 0, "projects": []}
        settings = self.ai_settings()
        overrides = settings.get("projects") or {}
        matched_projects = set()
        count = 0
        target_project = str(project or "").strip()
        for task in all_tasks:
            if str(task.get("status") or "").lower() != "queued":
                continue
            proj = str(task.get("project") or "").strip()
            if not proj:
                continue
            if scope == "project":
                if proj == target_project:
                    count += 1
                    matched_projects.add(proj)
            else:
                proj_ov = overrides.get(proj) or {}
                if any(not isinstance(proj_ov.get(r), dict) for r in wanted_roles):
                    count += 1
                    matched_projects.add(proj)
        return {"count": count, "projects": sorted(matched_projects)}

    def switch_queued_tasks(self, scope="global", project=None, roles=None):
        """Update waiting (``queued``) tasks to match the current effective AI settings."""
        if scope == "project" and not str(project or "").strip():
            raise HttpError(400, "project is required when scope is project")
        if self.queue_actions is None:
            return {"ok": True, "updated": 0}
        wanted_roles = [r for r in (roles or ("worker", "critic"))
                        if r in ("worker", "critic")]
        if not wanted_roles:
            return {"ok": True, "updated": 0}
        info = self.queued_tasks_for_scope(scope, project, roles=wanted_roles)
        settings = self.ai_settings()
        overrides = settings.get("projects") or {}
        total = 0
        for proj in info["projects"]:
            if scope == "project":
                proj_roles = wanted_roles
            else:
                proj_ov = overrides.get(proj) or {}
                proj_roles = [r for r in wanted_roles
                              if not isinstance(proj_ov.get(r), dict)]
            if not proj_roles:
                continue
            ai_block = {r: self.role_for(r, proj) for r in proj_roles}
            try:
                total += self.queue_actions.update_queued_ai(proj, ai_block)
            except (QueueRejected, QueueUnreachable) as exc:
                raise HttpError(502, "failed to switch queued tasks: %s" % exc) from None
        return {"ok": True, "updated": total}

    def update_ai_settings(self, body):
        """Apply one PUT /v1/settings/ai body and answer with the new view.

        Either a scoped patch -- ``{"scope": "global", "roles": {...}}`` or
        ``{"scope": "project", "project": NAME, "roles": {...}}``, where a role
        maps to a triple (or to null to drop a project override) -- or a whole
        document (``{"defaults": ..., "projects": ...}``). Everything is
        validated against the catalog first, so an unknown provider, model,
        role or effort is a 400 and nothing is written. The whole
        read-modify-write runs under one lock, so two saves cannot lose one
        another's roles.
        """
        with self.ai_settings_lock:
            return self._update_ai_settings(body)

    def _check_settings_save(self, clean, prev_settings, catalog, changed_roles=None,
                             scope="global", project=None):
        """Refuse saving same-model worker/critic pairs or unavailable AIs."""
        # 1. Cross-model review rule: critic must use a different model than worker.
        scopes_to_check = [("global", fleet_ai_config.effective(clean, catalog))]
        if scope == "project" and project:
            scopes_to_check.append((project, fleet_ai_config.effective(
                clean, catalog, project=project)))
        else:
            for pname in (clean.get("projects") or {}):
                scopes_to_check.append((pname, fleet_ai_config.effective(
                    clean, catalog, project=pname)))
        for sname, eff in scopes_to_check:
            w = eff.get("worker") or {}
            c = eff.get("critic") or {}
            if (w.get("provider") and w.get("provider") == c.get("provider")
                    and w.get("model") and w.get("model") == c.get("model")):
                raise ValueError(
                    "critic must use a different model than worker (%s / %s)"
                    % (w.get("provider"), w.get("model"))
                )
        # 2. Availability rule: tell the operator before picking an unavailable AI.
        avail = self.ai_availability(catalog)
        to_verify = []
        if scope == "project" and project:
            proj_ov = (clean.get("projects") or {}).get(project) or {}
            prev_ov = (prev_settings.get("projects") or {}).get(project) or {}
            for role_name in (changed_roles or tuple(proj_ov)):
                entry = proj_ov.get(role_name)
                if not isinstance(entry, dict):
                    continue
                prev_entry = prev_ov.get(role_name) if isinstance(prev_ov, dict) else None
                if (isinstance(prev_entry, dict)
                        and prev_entry.get("provider") == entry.get("provider")
                        and role_name not in (changed_roles or ())):
                    continue
                to_verify.append((role_name, entry.get("provider")))
        else:
            for role_name in fleet_ai_config.ROLES:
                entry = (clean.get("defaults") or {}).get(role_name) or {}
                prev_entry = (prev_settings.get("defaults") or {}).get(role_name) or {}
                if changed_roles is not None and role_name not in changed_roles:
                    continue
                # Allow leaving an untouched role alone when changing another role.
                if (changed_roles is not None
                        and prev_entry.get("provider") == entry.get("provider")
                        and prev_entry.get("model") == entry.get("model")
                        and prev_entry.get("effort") == entry.get("effort")
                        and len(changed_roles) > 1):
                    continue
                to_verify.append((role_name, entry.get("provider")))
        for role_name, provider in to_verify:
            info = (avail.get(role_name) or {}).get(provider)
            if isinstance(info, dict) and info.get("available") is False:
                reason = info.get("reason") or "not available"
                raise ValueError("%s is not available for %s: %s"
                                 % (provider, role_name, reason))

    def _update_ai_settings(self, body):
        """``update_ai_settings`` with the settings lock already held."""
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        unknown = set(body) - {"scope", "project", "roles", "defaults", "projects"}
        if unknown:
            raise ValueError("unknown keys: %s" % ", ".join(sorted(unknown)))
        catalog = self.ai_catalog()
        settings = self.ai_settings()
        if "defaults" in body or "projects" in body:
            clean = fleet_ai_config.validate_settings(
                {"defaults": body.get("defaults", settings["defaults"]),
                 "projects": body.get("projects", settings["projects"])}, catalog)
            changed = [r for r in fleet_ai_config.ROLES
                       if clean["defaults"].get(r) != settings["defaults"].get(r)]
            self._check_settings_save(clean, settings, catalog,
                                      changed_roles=changed, scope="global")
            for pname, ov in (clean.get("projects") or {}).items():
                prev_ov = (settings.get("projects") or {}).get(pname) or {}
                pchanged = [r for r in ov if ov.get(r) != prev_ov.get(r)]
                if pchanged:
                    self._check_settings_save(clean, settings, catalog,
                                              changed_roles=pchanged,
                                              scope="project", project=pname)
            self.save_ai_settings(clean)
            return self.settings_view()
        scope = body.get("scope", "global")
        roles = body.get("roles")
        if not isinstance(roles, dict) or not roles:
            raise ValueError("roles must be a non-empty object")
        unknown = set(roles) - set(fleet_ai_config.ROLES)
        if unknown:
            raise ValueError("unknown roles: %s" % ", ".join(sorted(unknown)))
        if scope == "global":
            defaults = dict(settings["defaults"])
            defaults.update(roles)
            clean = fleet_ai_config.validate_settings(
                {"defaults": defaults, "projects": settings["projects"]}, catalog)
            self._check_settings_save(clean, settings, catalog,
                                      changed_roles=set(roles), scope="global")
        elif scope == "project":
            name = body.get("project")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("project is required when scope is project")
            name = name.strip()
            overrides = dict((settings.get("projects") or {}).get(name) or {})
            for role_name, entry in roles.items():
                if entry is None:
                    overrides.pop(role_name, None)
                else:
                    overrides[role_name] = entry
            projects = dict(settings.get("projects") or {})
            if overrides:
                projects[name] = overrides
            else:
                projects.pop(name, None)
            clean = fleet_ai_config.validate_settings(
                {"defaults": settings["defaults"], "projects": projects}, catalog)
            set_roles = {r for r, e in roles.items() if e is not None}
            self._check_settings_save(clean, settings, catalog,
                                      changed_roles=set_roles,
                                      scope="project", project=name)
        else:
            raise ValueError("scope must be global or project")
        self.save_ai_settings(clean)
        return self.settings_view()

    def conversation_lock(self, conversation_id):
        with self._locks_guard:
            lock = self._conversation_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._conversation_locks[conversation_id] = lock
            return lock

    def mark_deleting_project(self, name):
        with self._deleting_lock:
            self._deleting_projects.add(str(name))

    def unmark_deleting_project(self, name):
        with self._deleting_lock:
            self._deleting_projects.discard(str(name))

    def is_deleting_project(self, name):
        with self._deleting_lock:
            return str(name) in self._deleting_projects


def _token_total(value):
    """A token count as a non-negative ``int``; missing or bad data reads 0."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        return 0
    return int(value)


def conversation_view(conversation, default_model=None, ai=None):
    view = {
        "id": conversation["id"],
        "project": conversation["project"],
        "title": conversation.get("title", "new conversation"),
        "created": conversation.get("created", 0.0),
        "last_activity": conversation.get("last_activity", 0.0),
        "message_count": conversation.get("message_count", 0),
        "pinned": bool(conversation.get("pinned", False)),
        # The conversation's whole token spend (every session, including the
        # ones a rollover replaced); 0 for conversations that have not run a
        # turn yet, or whose stored count is missing or unusable.
        "total_tokens": _token_total(conversation.get("total_tokens")),
        # The model alias the conversation's session is pinned to: the one
        # stored on the entry, else the server's own default (entries written
        # by older versions carry no model). Empty only when neither is known.
        "model": str(conversation.get("model") or default_model or ""),
        # The provider that answers this conversation ("" for entries written
        # before providers were swappable, and for a session nobody has run).
        "provider": str(conversation.get("provider") or ""),
    }
    if ai is not None:
        # The boss triple in force for this conversation, fallback included:
        # what the chat header shows, resolved live from the settings. The
        # provider and model at the top of the view follow it, so a client
        # reading either shape sees the same answer.
        view["ai"] = dict(ai)
        view["provider"] = str(ai.get("provider") or view["provider"])
        view["model"] = str(ai.get("model") or view["model"])
    return view


def active_ai(state, conversation):
    """The boss triple that answers one conversation right now.

    The live settings win: saving a new boss role updates the header of every
    conversation, the pinned ``boss`` included, exactly as it updates what the
    next message runs on. The one exception is a session that really did fall
    back -- the turn that fell back recorded it on the conversation -- and that
    session keeps showing the provider and model that answered, so the header
    never claims a provider the transcript did not get. Never raises: a broken
    settings file leaves the stored values in place.
    """
    stored_provider = str(conversation.get("provider") or "")
    stored_model = str(conversation.get("model") or "")
    try:
        role = state.role_for("boss", conversation.get("project"))
    except Exception:
        return {"provider": stored_provider, "model": stored_model, "effort": ""}
    if conversation.get("pinned"):
        # The pinned admin boss keeps Neon whatever a project override says the
        # boss runs on: the engine protects the turn, and the header says the
        # same thing instead of naming a planner that will never answer it.
        try:
            catalog = state.ai_catalog()
        except Exception:
            catalog = None
        role = fleet_ai_config.admin_boss_role(role, catalog)
    effort = role.get("effort") or ""
    if conversation.get("fallback"):
        return {"provider": stored_provider or role["provider"],
                "model": stored_model or role["model"], "effort": effort}
    return {"provider": role["provider"], "model": role["model"], "effort": effort}


def default_model(state):
    """The model alias this server pins on every new session ("" if unknown)."""
    return str(getattr(getattr(state, "vibe", None), "model", "") or "")


def _read_json_document(path):
    """One JSON document, None on any error (missing, unreadable, malformed)."""
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def operator_home():
    """The operator's own home: where ``~/fleet-run`` and ``~/agent-orchestrator`` live.

    The admin executor's ``home`` is that, never ``--home``: ``--home`` is the
    cockpit's *state* directory (``~/.fleet-cockpit``), so an activation would
    otherwise back up and swap ``~/.fleet-cockpit/fleet-run`` -- which does not
    exist -- and fail at its first step. Expanded at call time, from this
    process's own environment.
    """
    return os.path.expanduser("~")


def vibe_home_of(state):
    """The vibe home this server can read a session's own files from (empty: none).

    The state's own setting wins, then the runner it holds: that runner is what
    points every turn's ``VIBE_HOME`` at a directory, and its sessions are the
    ones this server's conversations run in. A state that knows of no vibe home
    reads no session files at all, so the usage strip falls back to the
    conversation's own record rather than to a guess.
    """
    home = getattr(state, "vibe_home", "")
    if not home:
        home = getattr(getattr(state, "vibe", None), "vibe_home", "")
    if not home:
        return ""
    return os.path.abspath(os.path.expanduser(str(home)))


def vibe_session_context_tokens(session_id, vibe_home):
    """The real context size of one vibe session, from its own files.

    ``meta.json``'s ``context_tokens`` is the figure the CLI itself reports for
    the session's context (it equals the last turn's input tokens);
    ``context-breakdown.json`` -- the parts the prompt the session holds is made
    of -- answers only when neither file reports such a figure (a session whose
    ``meta.json`` is missing or unreadable still has its breakdown). Only the
    breakdown's own buckets are summed: a ``total``/``limit``/``timestamp`` key
    is metadata, and adding it would double-count or add a wall clock to tokens.
    Returns None when that session is not on this host: a figure that is not
    here is never estimated.
    """
    cid = str(session_id or "").strip()
    if not cid or not vibe_home or "/" in cid or "\\" in cid or cid in (".", ".."):
        return None
    for root in VIBE_SESSION_ROOTS:
        folder = os.path.join(vibe_home, root, cid)
        meta = _read_json_document(os.path.join(folder, "meta.json"))
        if isinstance(meta, dict):
            value = _token_total(meta.get("context_tokens"))
            if value > 0:
                return value
        breakdown = _read_json_document(os.path.join(folder, "context-breakdown.json"))
        if isinstance(breakdown, dict):
            total = sum(_token_total(part) for key, part in breakdown.items()
                        if str(key) not in VIBE_BREAKDOWN_META_KEYS)
            if total > 0:
                return total
    return None


def current_session_messages(messages=None, generation=0):
    """The messages of the session that is current now.

    The chat engine writes one ``system`` row beginning "started a fresh
    session" when it starts a fresh session (a rollover, or a switch of
    provider/model/effort), so only the messages after the last such row can
    describe the context the model is holding now. A ``system`` row that is
    some other note -- a mid-session fallback notice, say -- is not a boundary:
    cutting there would drop the current session's own turns. A transcript with
    no marker row is the conversation's first session -- unless ``generation``
    says a rollover has happened, in which case which rows belong to the
    current session is unknowable and none of them is used (an old session's
    input tokens would overstate the bar).
    """
    messages = list(messages or [])
    start = 0
    marked = False
    for index, message in enumerate(messages):
        if _fresh_session_row(message):
            start = index + 1
            marked = True
    if not marked and _token_total(generation) > 0:
        return []
    return messages[start:]


def current_session_is_known(messages=None, generation=0):
    """True when the transcript names the session that is current now.

    A ``started a fresh session`` row is that name: everything after it belongs
    to the session the model is holding, so its being empty is a real (empty)
    context rather than an unknown one.
    """
    return any(_fresh_session_row(message) for message in messages or [])


def latest_input_tokens(messages=None, generation=0):
    """``input_tokens`` of the newest turn of the current session, or None."""
    for message in reversed(current_session_messages(messages, generation)):
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        value = _token_total(usage.get("input_tokens"))
        if value > 0:
            return value
    return None


def _fresh_session_row(message):
    """True when one message is the chat engine's fresh-session marker."""
    if not isinstance(message, dict) or message.get("role") != "system":
        return False
    text = str(message.get("text") or "").strip().casefold()
    return text.startswith(FRESH_SESSION_PREFIX)


def conversation_context_tokens(state, conversation, messages=None, provider=None):
    """How full the model's window is, in the current session's real tokens.

    Only the session that is current counts: the vibe session's own files on
    this host first (its real context size), else the newest turn's reported
    input tokens, else the session's own spend (``session_tokens``, which a
    rollover resets). The conversation's ``total_tokens`` is deliberately never
    used here -- those tokens mostly belong to sessions that are gone. The
    session files are the vibe CLI's, so they answer only a conversation that
    really runs on vibe: another provider's turns leave no such files, and
    reading them would report some other session's context.

    A rollover starts an empty session, and an empty session is a real figure:
    the transcript's fresh-session marker row says which session is current, so
    a current session with no turn in it yet answers ``0`` -- a genuinely empty
    window -- instead of ``None``, which used to paint ``[????????] ?%`` over a
    bar that had just been reset. ``None`` therefore means "no real source
    knows", not "the session is new".
    """
    conversation = conversation if isinstance(conversation, dict) else {}
    provider = str(provider or conversation.get("provider") or "")
    value = None
    if provider == "vibe":
        session_id = str(conversation.get("session_id") or "")
        value = vibe_session_context_tokens(session_id, vibe_home_of(state))
    if value is not None:
        return value
    generation = _token_total(conversation.get("session_generation"))
    value = latest_input_tokens(messages, generation)
    if value is not None:
        return value
    session_tokens = _token_total(conversation.get("session_tokens"))
    if session_tokens > 0:
        return session_tokens
    if current_session_is_known(messages, generation):
        # The marker row names the session that is current, and it has spent
        # nothing yet: the bar is empty, not unknown.
        return 0
    return None


def context_window_for(state, provider, model):
    """The model's real context window from the catalog, or None when unknown."""
    provider = str(provider or "")
    model = str(model or "")
    if not provider or not model:
        return None
    try:
        catalog = state.ai_catalog()
    except Exception:
        catalog = fleet_ai_config.load_catalog()
    window = fleet_ai_config.context_window(catalog, provider, model)
    return window if window > 0 else None


def provider_quotas_of(state):
    """The honest per-provider quota map of one state (None unless exposed)."""
    getter = getattr(state, "provider_quotas", None)
    if callable(getter):
        try:
            quotas = getter()
        except Exception:
            quotas = None
        if isinstance(quotas, dict):
            return quotas
    return fleet_ai_config.provider_quotas()


def _tokens_in_usage(usage):
    """One usage dict -> its total token count (``total_tokens``, else
    input+output), or 0 when it carries no numeric figure."""
    if not isinstance(usage, dict):
        return 0
    total = _token_total(usage.get("total_tokens"))
    if total > 0:
        return total
    input_tokens = _token_total(usage.get("input_tokens"))
    output_tokens = _token_total(usage.get("output_tokens"))
    if input_tokens > 0 or output_tokens > 0:
        return input_tokens + output_tokens
    return 0


def messages_total_tokens(messages=None):
    """The summed ``usage`` of one transcript, or 0 when it carries none."""
    total = 0
    for message in messages or []:
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            continue
        total += _tokens_in_usage(usage)
    return total


def conversation_usage(state, conversation, messages=None, ai=None):
    """The usage strip's whole server-side answer for one conversation.

    ``total_tokens`` is the conversation's spend across every session and
    provider -- a rollover never resets it -- while ``session_tokens`` is the
    session that is current now, and ``context_tokens``/``context_window`` are
    the real numbers the bar divides (None when they are genuinely unknown, so
    the strip paints ``?`` rather than a made-up percentage). A record whose own
    total is 0 (the store writes 0 for a missing figure) falls back to the sum
    of the transcript's per-message usage dicts. ``quotas`` carries a provider's
    exact remaining figure only when a real source exposes one: None means
    "not available", which is the client's word, never a guess made here.
    """
    conversation = conversation if isinstance(conversation, dict) else {}
    messages = messages if isinstance(messages, list) else []
    if ai is None:
        ai = active_ai(state, conversation)
    ai = ai if isinstance(ai, dict) else {}
    provider = str(ai.get("provider") or conversation.get("provider") or "")
    model = str(ai.get("model") or conversation.get("model") or "")
    total = _token_total(conversation.get("total_tokens"))
    if total <= 0:
        total = messages_total_tokens(messages)
    return {
        "total_tokens": total,
        "session_tokens": _token_total(conversation.get("session_tokens")),
        "context_tokens": conversation_context_tokens(state, conversation,
                                                      messages, provider),
        "context_window": context_window_for(state, provider, model),
        "provider": provider,
        "model": model,
        "quotas": provider_quotas_of(state),
    }


def boss_role(state, project=None):
    """The boss role for one project, resolved from the live settings.

    A settings file that does not validate (or a state with no AI wiring) falls
    back to the built-in runner's own model with no provider named, so a
    conversation can always be created and always gets an answer.
    """
    try:
        return state.role_for("boss", project)
    except Exception:
        return {"provider": "", "model": default_model(state), "effort": ""}


def boss_provider(state):
    """The provider a new boss conversation starts on ("" when unknown)."""
    return boss_role(state)["provider"]


def ensure_boss_conversation(store, model=None, provider=None):
    """Ensure a pinned ``boss`` conversation exists; returns it when created.

    Idempotent and race-free: the check and the create run inside the store's
    own lock (``CockpitStore.ensure_boss_conversation``), so repeated calls --
    once at startup and once per ``GET /v1/conversations``, from any number of
    threads -- can never duplicate the boss. A conversation the user pinned
    themselves is left exactly as it is. The conversation created here is
    titled ``boss`` and lives in the first project of the sidebar, on
    ``model`` (the server's default); with no project yet there is nothing to
    create in and this returns None.
    """
    return store.ensure_boss_conversation(model, provider)


def deliver_activation_notices(store, notices_path, collect=None):
    """Tell every chat that waited out a fleet update that it is done.

    The detached activation helper waits for the cockpit's last live turn and
    then leaves one 0600 file naming the conversations it refused while the
    drain was on. The restarted cockpit delivers exactly one ``system`` note to
    each of them and removes the file, so a later restart never repeats it.

    A notice that carries its own ``message`` -- what a rollback writes when the
    build it swapped in never came back healthy -- is delivered as that message
    to the pinned boss conversation as well, because that is the conversation
    that asked for the activation and the one the human reads.

    ``collect``, when it is a dict, receives the notice's own ``followup`` and
    ``message`` fields before the file goes away: the caller starts the
    follow-up turn once its sockets are bound (see
    :func:`start_activation_followup`), and only a successful activation leaves
    a follow-up at all.

    Never fails startup: a file that is missing, unreadable or corrupt is
    simply forgotten, and a conversation deleted in the meantime is skipped.
    Returns how many chats were actually told.
    """
    path = str(notices_path or "")
    if not path or not os.path.exists(path):
        return 0
    document = None
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        document = None
    # Gone before the first note: a delivery that crashes halfway must not be
    # replayed over the chats that already read theirs at the next startup.
    try:
        os.unlink(path)
    except OSError:
        pass
    if not isinstance(document, dict):
        return 0
    sha = str(document.get("sha") or "")
    message = document.get("message")
    message = " ".join(message.split()) if isinstance(message, str) else ""
    followup = document.get("followup")
    followup = " ".join(followup.split()) if isinstance(followup, str) else ""
    if isinstance(collect, dict):
        # What the restarted cockpit still owes the boss: the rollback's own
        # message, and the prompt a successful activation asked to run.
        collect["message"] = message
        collect["followup"] = followup
        collect["sha"] = sha
    if message:
        text = message
    elif sha:
        text = "Fleet updated to %s and the cockpit restarted." % sha
    else:
        text = "Fleet updated and the cockpit restarted."
    targets = []
    for value in document.get("conversations") or []:
        conversation_id = str(value or "").strip()
        if conversation_id:
            targets.append(conversation_id)
    if message:
        # The note explains a rollback, so the boss -- the conversation that
        # asked for the activation -- always reads it, pinned right now.
        try:
            boss = store.pinned_conversation()
        except Exception:
            boss = None
        if isinstance(boss, dict) and str(boss.get("id") or ""):
            targets.append(str(boss["id"]))
    delivered = 0
    seen = set()
    for conversation_id in targets:
        if conversation_id in seen:
            continue
        seen.add(conversation_id)
        try:
            store.append_message(conversation_id, "system", text)
        except (UnknownConversation, StoreError):
            continue
        except ValueError:
            continue
        delivered += 1
    return delivered


def activation_followup(notices):
    """The prompt a successful activation left for the boss, or "".

    Only a successful activation writes one: a rollback writes its own
    ``message`` instead, and a follow-up must never run over a build that had
    to be put back. Anything empty, shapeless or over-long is dropped rather
    than started.
    """
    notices = notices if isinstance(notices, dict) else {}
    message = notices.get("message")
    if isinstance(message, str) and message.strip():
        return ""
    prompt = notices.get("followup")
    if not isinstance(prompt, str):
        return ""
    prompt = one_line(prompt)
    if not prompt or len(prompt) > ACTIVATION_FOLLOWUP_CHARS:
        return ""
    return prompt


def start_activation_followup(state, notices, start=None):
    """Start the one turn a successful activation left, in the pinned boss chat.

    Called once, at startup, after the sockets are bound and the waiting chats
    have been told the fleet is back: the restarted cockpit owes the boss the
    follow-up it asked for on the card, and running it here -- through the
    ordinary asynchronous turn path, so the same guardrails and cards apply --
    is what turns "activate, then do X" into one request.

    Never raises into startup: a busy boss conversation, a deleted one or a
    store that cannot answer simply means no turn was started. Returns the
    conversation id when one was, "" otherwise. ``start`` is the turn starter
    (:func:`start_async_turn` in the server, a recorder in tests).
    """
    prompt = activation_followup(notices)
    if not prompt:
        return ""
    try:
        conversation = state.store.pinned_conversation()
    except Exception:
        return ""
    if not isinstance(conversation, dict):
        return ""
    conversation_id = str(conversation.get("id") or "").strip()
    if not conversation_id:
        return ""
    starter = start if start is not None else start_async_turn
    try:
        starter(state, conversation_id, prompt)
    except HttpError:
        # A busy conversation is not a startup failure: the note the boss
        # already has is the whole answer this activation owed it.
        return ""
    return conversation_id


def project_view(state, stored):
    """The JSON view of one project.

    ``repos`` (name, path, url, origin, upstream) appears only for a project
    that holds more than one repository: a single-repo project is that one
    repository, so the older shape stays exactly as it was.
    """
    repo = stored.get("repo")
    repos = project_repos(stored)
    view = {
        "name": stored["name"],
        "repo": repo,
        "url": stored.get("url"),
        "kind": stored.get("kind", "local"),
        "ready": all(project_ready(entry.get("path")) for entry in repos) if repos
                 else project_ready(repo),
        "conversations": state.store.conversation_count(stored["name"]),
    }
    if len(repos) > 1:
        view["repos"] = repos
    return view


def check_project_urls(state, urls):
    """Refuse, before any clone, a url that is not an allowed https remote."""
    prefixes = state.allowed_prefixes
    for url in urls:
        if not is_valid_remote_url(url):
            raise HttpError(400, "invalid project url")
        if not is_allowed_remote_url(url, prefixes):
            raise HttpError(400, "url is not under an allowed remote prefix: %s"
                            % (", ".join(prefixes) or "(none configured)"))
    return prefixes


def _no_fork_warning(missing_forks):
    """One-line notice when repos had no fork and fell back to the original."""
    missing = [str(url) for url in (missing_forks or ()) if url]
    if not missing:
        return None
    if len(missing) == 1:
        return ("no fork yet (%s); cloned original - pushing won't work "
                "until you fork it" % missing[0])
    return ("no fork yet (%s); cloned originals - pushing won't work "
            "until you fork them" % ", ".join(missing))


def _project_folder_conflict(dest):
    """The 409 that names the folder already standing in the way."""
    return HttpError(409, "project directory already exists: %s" % dest)


def _stored_repo_paths(state):
    """Every repository path the store already binds, realpath'd.

    A folder another project is bound to is never adopted by a second project:
    two owners would later race over the same work tree.
    """
    lister = getattr(getattr(state, "store", None), "list_projects", None)
    if lister is None:
        return set()
    paths = set()
    for project in lister() or ():
        for repo in project_repos(project):
            path = str(repo.get("path") or "")
            if path:
                paths.add(os.path.realpath(path))
    return paths


def _git_config_value(dest, key):
    """One value configured at ``dest``, or None when unset/unreadable.

    ``git config --get`` reports the url as it was configured, so an
    ``url.*.insteadOf`` rewrite (a test fixture, a mirror) can never make an
    existing folder look like it came from another repository.
    """
    try:
        proc = run_git(["git", "-C", dest, "config", "--get", key])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _decode(proc.stdout).strip() or None


def _git_rev_parse(dest, *args):
    """``git -C dest rev-parse <args>``, or None when git cannot run at all."""
    try:
        return run_git(["git", "-C", dest, "rev-parse", *args])
    except (OSError, subprocess.SubprocessError):
        return None


def _owns_git_dir(dest, git_meta):
    """True when git reports ``git_meta`` as both ``dest``'s git dir and its
    common dir.

    A linked ``git worktree`` resolves both to a git directory inside another
    repository (and a submodule to one under its superproject), so its folder
    is not a work tree of its own. Relative output is reported from ``dest``.
    """
    expected = os.path.realpath(git_meta)
    for option in ("--git-dir", "--git-common-dir"):
        proc = _git_rev_parse(dest, option)
        if proc is None or proc.returncode != 0:
            return False
        reported = _decode(proc.stdout).strip()
        if not reported:
            return False
        if os.path.realpath(os.path.join(dest, reported)) != expected:
            return False
    return True


def _try_relink_existing_repo(state, dest, repo_name, url):
    """Adopt ``dest``, a folder already on disk, as the repository ``url`` names.

    Removing a repository from a project keeps its folder -- unpushed work stays
    on disk -- so adding the same URL again finds that folder instead of
    cloning it. It is adopted only when it *is* what the clone would have made:
    a standalone work tree rooted exactly at ``dest``, owning its own git
    directory rather than pointing into another repository's, with a commit at
    HEAD and its ``origin`` on that URL (or on the operator's fork of it, with
    ``upstream`` on the URL). Anything else is a 409 naming the folder. Nothing
    inside ``dest`` is touched: no remote is added or renamed, no file
    rewritten, nothing fetched.

    Returns ``(repo_record, missing_fork_url)``.
    """
    if os.path.islink(dest) or not os.path.isdir(dest):
        raise _project_folder_conflict(dest)
    real_dest = os.path.realpath(dest)
    if real_dest in _stored_repo_paths(state):
        raise _project_folder_conflict(dest)
    toplevel = _git_rev_parse(dest, "--show-toplevel")
    if toplevel is None or toplevel.returncode != 0:
        raise _project_folder_conflict(dest)
    if os.path.realpath(_decode(toplevel.stdout).strip()) != real_dest:
        # A directory inside somebody else's work tree is not a repository of
        # its own: adopting it would hand the parent's history to a project.
        raise _project_folder_conflict(dest)
    git_meta = os.path.join(dest, ".git")
    if os.path.islink(git_meta) or not os.path.isdir(git_meta):
        # A ``.git`` file names another repository's git directory (a linked
        # ``git worktree``, a submodule): the folder only borrows that history,
        # so it is not the standalone work tree a clone would have left.
        raise _project_folder_conflict(dest)
    if not _owns_git_dir(dest, git_meta):
        raise _project_folder_conflict(dest)
    head = _git_rev_parse(dest, "--verify", "HEAD")
    if head is None or head.returncode != 0:
        # An empty or aborted clone has nothing to work on and nothing to push.
        raise _project_folder_conflict(dest)
    origin_url = _git_config_value(dest, "remote.origin.url")
    if not origin_url:
        raise _project_folder_conflict(dest)
    upstream_url = _git_config_value(dest, "remote.upstream.url")
    if upstream_url and _normalize_remote_url(upstream_url) != _normalize_remote_url(url):
        raise _project_folder_conflict(dest)
    fork = fork_url(url, getattr(state, "fork_owner", None))
    if fork and _normalize_remote_url(origin_url) == _normalize_remote_url(fork):
        # The operator cloned the fork and upstream is the original: the pair a
        # worker expects, so nothing is missing and no fork notice is due. A
        # fork clone without that upstream is not the shape a clone leaves, and
        # recording an ``upstream`` the work tree does not have would lie.
        if not upstream_url or \
                _normalize_remote_url(upstream_url) != _normalize_remote_url(url):
            raise _project_folder_conflict(dest)
        return {"name": repo_name, "path": real_dest, "url": url,
                "origin": origin_url, "upstream": upstream_url,
                "fleet_owned": False}, None
    if _normalize_remote_url(origin_url) == _normalize_remote_url(url):
        return {"name": repo_name, "path": real_dest, "url": url,
                "origin": origin_url, "upstream": None,
                "fleet_owned": False}, (fork or None)
    raise _project_folder_conflict(dest)


def clone_project_repo(state, project_name, url, repos, own=None):
    """Clone one allowed url under projects_root and point its remotes.

    ``own`` picks the repository's name (see ``repo_name_for``): a project
    created from one url *is* that repository, while a project created from
    several names each of them ``<project>-<folder>``. When ``fork_owner`` is
    configured and ``url`` belongs to another owner, the operator's fork is
    cloned directly as ``origin`` (with ``url`` attached as ``upstream``) if
    it exists; otherwise ``url`` itself is cloned so the operator can read,
    build and work locally right away, and the missing fork URL is returned so
    the caller can report a one-line notice. Returns ``(repo_record,
    missing_fork_url)``; nothing is registered and nothing is stored yet, so a
    caller that fails afterwards removes the clone it got.
    """
    repo_name = repo_name_for(project_name, url, [repo["name"] for repo in repos],
                              own=own)
    dest = os.path.join(state.projects_root, repo_name)
    if os.path.lexists(dest):
        raise _project_folder_conflict(dest)
    fork = fork_url(url, state.fork_owner)
    missing_fork = None
    if fork and git_remote_exists(fork):
        try:
            path = git_clone(fork, dest)
            add_upstream_remote(path, url)
        except GitError as error:
            remove_tree(dest)
            raise HttpError(500, str(error))
        origin, upstream = fork, url
    else:
        if fork:
            missing_fork = fork
        try:
            path = git_clone(url, dest)
        except GitError as error:
            remove_tree(dest)
            raise HttpError(500, str(error))
        origin, upstream = str(url or ""), None
    return {"name": repo_name, "path": path, "url": url,
            "origin": origin, "upstream": upstream, "fleet_owned": True}, missing_fork


def _clone_or_relink_project_repo(state, project_name, url, repos, own=None):
    """``clone_project_repo``, but a folder that already exists under
    ``projects_root`` is re-linked instead of refused.

    Returns ``(repo_record, missing_fork_url, cloned_fresh)``. ``cloned_fresh``
    is False for a re-linked folder: it belongs to work the operator already
    had, so no rollback may ever delete it.
    """
    repo_name = repo_name_for(project_name, url, [repo["name"] for repo in repos],
                              own=own)
    dest = os.path.join(state.projects_root, repo_name)
    if os.path.lexists(dest):
        repo, missing_fork = _try_relink_existing_repo(state, dest, repo_name, url)
        return repo, missing_fork, False
    repo, missing_fork = clone_project_repo(state, project_name, url, repos, own=own)
    return repo, missing_fork, True


def register_project_repo(state, repo):
    """Register one repo on the shared queue under its own name; returns
    ``(accepted, created)``.

    Registers ``origin`` (the operator's fork when ``--fork-owner`` is active,
    otherwise the original URL) so workers can fetch and build from branches
    that exist on the operator's fork (such as open PR branches). ``created``
    is True only when this call made the row (201): a row the queue already
    held (200) is somebody else's and must never be rolled back by us. A queue
    that is unreachable leaves the repo unregistered (a warning on the log),
    exactly as a single project always did.
    """
    if state.queue is None:
        return False, False
    worker_url = repo.get("origin") or repo["url"]
    try:
        created = state.queue.register(repo["name"], worker_url)
    except QueueRejected as error:
        if error.status == 409:
            raise HttpError(409, "project conflict")
        raise HttpError(500, "queue rejected registration: %s" % error.message)
    except QueueUnreachable:
        sys.stderr.write("cockpit_server: queue unreachable; repository %s kept "
                         "locally unregistered\n" % repo["name"])
        sys.stderr.flush()
        return False, False
    return True, bool(created)


def retry_project_registration(state, project):
    """Register every remote repository of an already stored project again.

    A project added while the queue was down is stored locally but never
    registered; the operator's repeat add is the natural moment to catch up,
    so the same name and urls are retried instead of answered with nothing
    done. Returns True only when the queue accepted every remote repository
    (a row it already held counts); a local project with no remote repository,
    or a queue that is gone, is not a success.
    """
    seen_remote = False
    every_accepted = True
    for repo in project_repos(project):
        if not (repo.get("origin") or repo.get("url")):
            continue
        seen_remote = True
        accepted, _created = register_project_repo(state, repo)
        every_accepted = every_accepted and bool(accepted)
    return bool(seen_remote and every_accepted)


def sync_unregistered_projects(state):
    """Register the stored remote repositories the queue does not hold yet.

    The periodic catch-up for a project stored while the queue was down
    (issue #49): the local row exists and the queue never heard of it. Runs as
    a compare-and-register pass under ``state.projects_lock``, so a deletion
    running at the same time cannot slip between the read and the
    registration and have its row created again by us.

    Best effort against the queue: an unreachable queue or an unreadable
    project list ends the pass with nothing registered, and one refused
    repository (a 409 deletion tombstone on an offline machine, say) is
    logged and skipped so it never blocks the repositories after it. Returns
    the names of the repositories this pass registered.
    """
    queue = getattr(state, "queue", None)
    if queue is None or not hasattr(queue, "list_projects"):
        return []
    with state.projects_lock:
        try:
            rows = queue.list_projects()
        except QueueRejected as error:
            sys.stderr.write("cockpit_server: queue rejected listing the "
                             "projects: %s\n" % error.message)
            sys.stderr.flush()
            return []
        except QueueUnreachable:
            sys.stderr.write("cockpit_server: queue unreachable; projects "
                             "stay locally unregistered\n")
            sys.stderr.flush()
            return []
        known = {entry.get("name") for entry in rows if isinstance(entry, dict)}
        registered = []
        for project in state.store.list_projects():
            for repo in project_repos(project):
                if not (repo.get("origin") or repo.get("url")):
                    continue
                name = repo.get("name")
                if name in known:
                    continue
                try:
                    accepted, _created = register_project_repo(state, repo)
                except HttpError as error:
                    # One refused row is that row's problem: the rest of the
                    # projects still get their chance on this pass.
                    sys.stderr.write("cockpit_server: project sync could not "
                                     "register %s: %s\n" % (name, error.message))
                    sys.stderr.flush()
                    continue
                if accepted:
                    registered.append(name)
                    known.add(name)
        return registered


def unregister_created_repos(state, names):
    """Drop the queue rows this add created (and only those) after it failed.

    Best effort by design: this is a rollback on the way to a different error,
    so a queue that rejects or cannot be reached is reported on stderr and
    never replaces the error that triggered the rollback.
    """
    queue = getattr(state, "queue", None)
    if queue is None:
        return
    for name in names or ():
        try:
            queue.unregister(name)
        except QueueRejected as error:
            sys.stderr.write("cockpit_server: queue rejected unregistering %s: %s\n"
                             % (name, error.message))
            sys.stderr.flush()
        except QueueUnreachable:
            sys.stderr.write("cockpit_server: queue unreachable; %s stays "
                             "registered\n" % name)
            sys.stderr.flush()


def add_remote_project(state, name, urls):
    """Clone the allowed https urls into projects_root, register every
    repository on the queue, and store the project. Returns (project, created,
    registered, warning).

    One url gives the project its own repository (``projects_root/<name>``,
    registered under the project's name, exactly as before); several give one
    repository per folder, each registered under its own name so a worker can
    pick one with ``fleet-submit --repo <name>``. A folder already on disk is
    re-linked to its url when it is that repository (see
    ``_try_relink_existing_repo``), which is what removing a repository from a
    project and adding it back does.

    ``registered`` is True when every repository is on the queue afterwards.
    When the add fails after registering, only the rows this add created (201)
    are unregistered again: a row the queue already held stays untouched. A
    repeat add is a retry of that registration, so it answers with the same
    ``registered`` figure instead of nothing.
    """
    check_project_urls(state, urls)
    with state.projects_lock:
        try:
            existing = state.store.get_project(name)
        except UnknownProject:
            existing = None
        if existing is not None:
            if [repo.get("url") for repo in project_repos(existing)] == list(urls):
                # Same name, same urls: no second clone, but the queue may have
                # been down when this project was stored, so register its
                # repositories again and report what the queue holds now.
                registered = retry_project_registration(state, existing)
                return existing, False, registered, None
            raise HttpError(409, "project conflict")
        repos = []
        missing_forks = []
        created_names = []
        cloned_paths = []
        own = len(urls) == 1
        try:
            for url in urls:
                repo, missing_fork, cloned_fresh = _clone_or_relink_project_repo(
                    state, name, url, repos, own=own)
                repos.append(repo)
                if cloned_fresh:
                    cloned_paths.append(repo["path"])
                if missing_fork:
                    missing_forks.append(missing_fork)
            registered = True
            for repo in repos:
                accepted, created = register_project_repo(state, repo)
                if created:
                    created_names.append(repo["name"])
                registered = accepted and registered
            if isinstance(state.store, CockpitStore):
                project, created = state.store.add_project(
                    name, repos[0]["path"], repos[0]["url"], "remote",
                    repos=repos,
                    fleet_owned=any(bool(r.get("fleet_owned")) for r in repos))
            else:
                project, created = state.store.add_project(
                    name, repos[0]["path"], repos[0]["url"], "remote", repos=repos)
        except ProjectConflict:
            for path in cloned_paths:
                remove_tree(path)
            unregister_created_repos(state, created_names)
            raise HttpError(409, "project conflict")
        except BaseException:
            # Never leave a clone behind that makes the name unwaddable later,
            # nor a queue row this add made that would answer 200 next time.
            # A re-linked folder is never removed: its unpushed work was here
            # before this add and stays after it.
            for path in cloned_paths:
                remove_tree(path)
            unregister_created_repos(state, created_names)
            raise
        return project, created, registered, _no_fork_warning(missing_forks)


def _pending_local_deletions_path(state):
    home = getattr(getattr(state, "store", None), "home", None)
    if not home:
        return None
    return os.path.join(str(home), "pending_project_deletions.json")


def _load_pending_local_deletions(state):
    path = _pending_local_deletions_path(state)
    if not path:
        return set()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return set()
    if isinstance(doc, list):
        return {str(x) for x in doc if isinstance(x, str) and x}
    return set()


def _save_pending_local_deletions(state, names):
    path = _pending_local_deletions_path(state)
    if not path:
        return
    try:
        atomic_write_bytes(path, json.dumps(sorted(names)).encode("utf-8"))
        os.chmod(path, 0o600)
    except OSError as exc:
        sys.stderr.write(
            "cockpit: failed to save pending local deletions to %s: %s\n" % (path, exc)
        )


def add_local_project(state, name):
    """git init a brand new empty project under projects_root/<name>, append
    it to the runner's projects file, and store it. Returns (project,
    created)."""
    with state.projects_lock:
        dest = os.path.join(state.projects_root, name)
        try:
            existing = state.store.get_project(name)
        except UnknownProject:
            existing = None
        if existing is not None:
            if existing.get("url") is None and existing.get("repo") == os.path.realpath(dest):
                return existing, False
            raise HttpError(409, "project conflict")
        if os.path.lexists(dest):
            raise _project_folder_conflict(dest)
        pending_names = _load_pending_local_deletions(state)
        queue = getattr(state, "queue_actions", None)
        if queue is not None and hasattr(queue, "project_deletions"):
            deletions = None
            try:
                deletions = queue.project_deletions()
            except QueueRejected as exc:
                if getattr(exc, "status", None) == 404:
                    deletions = []
                elif name in pending_names:
                    raise HttpError(
                        502,
                        "could not check pending deletions on queue: %s" % exc.message,
                    )
            except QueueUnreachable as exc:
                if name in pending_names:
                    raise HttpError(
                        502,
                        "could not check pending deletions on queue: %s" % exc,
                    )
            if deletions is not None:
                for item in (deletions or ()):
                    if not isinstance(item, dict):
                        continue
                    targets = set(item.get("repo_names") or ())
                    if item.get("project"):
                        targets.add(str(item["project"]))
                    if name not in targets:
                        continue
                    machines = item.get("machines") or {}
                    if any(
                        isinstance(m, dict) and m.get("status") in ("pending", "error")
                        for m in machines.values()
                    ):
                        raise HttpError(
                            409,
                            "project %s still has pending deletions on offline machines" % name,
                        )
                if name in pending_names:
                    pending_names.discard(name)
                    _save_pending_local_deletions(state, pending_names)
        try:
            repo = git_init_local(dest, name, state.git_identity)
        except GitError as error:
            raise HttpError(500, str(error))
        try:
            if isinstance(state.store, CockpitStore):
                project, created = state.store.add_project(
                    name, repo, None, "local", fleet_owned=True)
            else:
                project, created = state.store.add_project(name, repo, None, "local")
        except Exception:
            # Never leave a directory behind that makes the name unwaddable.
            remove_tree(dest)
            raise
        if state.runner_projects:
            # The runner projects file belongs to the runner: writing it is a
            # convenience, so a refusal must not undo a project that is
            # otherwise fine. The runner re-reads it on every lease.
            try:
                append_runner_project(state.runner_projects, name, repo)
            except (OSError, ValueError) as error:
                sys.stderr.write("cockpit_server: project %s not added to the "
                                 "runner projects file: %s\n" % (name, error))
                sys.stderr.flush()
        return project, created


def add_project_repository(state, name, url):
    """Clone one allowed https url beside a project's existing repositories,
    register it on the queue under its own name, and bind it to the project.

    Returns ``(project, repo record, registered, warning)``, where
    ``registered`` is True when the queue accepted the repository (a row it
    already held counts). A folder already under ``projects_root`` is re-linked
    when it is that very repository (see ``_try_relink_existing_repo``) and
    refused with a 409 naming it otherwise: a name or folder the project
    already uses is never copied over. Every failure after a clone removes only
    that clone -- never a re-linked folder -- and the queue row is unregistered
    again only when this call made it.
    """
    check_project_urls(state, [url])
    with state.projects_lock:
        try:
            existing = state.store.get_project(name)
        except UnknownProject:
            raise HttpError(404, "unknown project")
        repos = project_repos(existing)
        for repo in repos:
            if repo.get("url") == url:
                # The project already holds this repository: no clone, but the
                # registration may never have reached the queue, so retry this
                # one repository -- and never its unrelated siblings.
                accepted, _created = register_project_repo(state, repo)
                return existing, repo, accepted, None
        repo, missing_fork, cloned_fresh = _clone_or_relink_project_repo(
            state, name, url, repos)
        created = False
        try:
            accepted, created = register_project_repo(state, repo)
            if isinstance(state.store, CockpitStore):
                project, record = state.store.add_project_repo(
                    name, repo["path"], url, repo["origin"], repo["upstream"],
                    repo_name=repo["name"],
                    fleet_owned=bool(repo.get("fleet_owned")))
            else:
                project, record = state.store.add_project_repo(
                    name, repo["path"], url, repo["origin"], repo["upstream"],
                    repo_name=repo["name"])
        except BaseException:
            # A re-linked folder holds work that predates this add: it is never
            # removed here, only a clone this call made itself.
            if cloned_fresh:
                remove_tree(repo["path"])
            if created:
                unregister_created_repos(state, [repo["name"]])
            raise
        warning = _no_fork_warning([missing_fork] if missing_fork else ())
        return project, record, accepted, warning


def remove_project_repository(state, name, repo_name):
    """Unlink one repository from a project; returns the updated project.

    The repository's folder is never deleted -- not by this function, not by
    the store: only the project's binding goes away, so the work tree and its
    unpushed commits stay on disk for the operator.
    """
    with state.projects_lock:
        return state.store.remove_project_repo(name, repo_name)


def _is_fleet_owned_folder(projects_root, path):
    """True only when ``path`` is a direct, non-symlink child of ``projects_root``
    and is never ``agent-orchestrator``.

    Guarantees we NEVER touch user-owned directories outside ``projects_root``,
    parent/sibling paths, or symlinks pointing anywhere else.
    """
    if not projects_root or not path:
        return False
    raw_root = os.path.abspath(os.path.expanduser(str(projects_root)))
    real_root = os.path.realpath(raw_root)
    abs_path = os.path.abspath(os.path.expanduser(str(path)))
    if os.path.islink(abs_path):
        return False
    base = os.path.basename(abs_path)
    if not base or base in (".", "..", "agent-orchestrator"):
        return False
    parent = os.path.realpath(os.path.dirname(abs_path))
    if parent != real_root:
        return False
    if os.path.exists(abs_path):
        real_path = os.path.realpath(abs_path)
        if real_path != os.path.join(real_root, base):
            return False
    return True


def _paths_overlap(path_a, path_b):
    """True if two paths resolve to the same directory or one contains the other."""
    if not path_a or not path_b:
        return False
    ra = os.path.realpath(os.path.abspath(os.path.expanduser(str(path_a))))
    rb = os.path.realpath(os.path.abspath(os.path.expanduser(str(path_b))))
    return (ra == rb
            or ra.startswith(rb + os.sep)
            or rb.startswith(ra + os.sep))


def _other_project_bindings(store, exclude_name):
    """Return ``(names_set, realpaths_set)`` of repos still bound to other projects."""
    other_names = {"agent-orchestrator"}
    other_paths = set()
    for entry in store.list_projects():
        if not isinstance(entry, dict) or entry.get("name") == exclude_name:
            continue
        pname = entry.get("name")
        if pname:
            other_names.add(str(pname))
        for repo in project_repos(entry):
            rname = repo.get("name")
            rpath = repo.get("path")
            if rname:
                other_names.add(str(rname))
            if rpath:
                other_paths.add(os.path.realpath(os.path.abspath(os.path.expanduser(str(rpath)))))
    return other_names, other_paths


def _is_repo_fleet_owned(projects_root, project_entry, repo_entry):
    """True only when the folder is BOTH a direct non-symlink child of
    ``projects_root`` AND carries fleet-created provenance.

    A folder created by the user inside ``projects_root`` and hand-registered
    as a ``local`` project without ``fleet_owned=True`` is never deleted.
    """
    rpath = str((repo_entry or {}).get("path") or "")
    if not _is_fleet_owned_folder(projects_root, rpath):
        return False
    repo_flag = (repo_entry or {}).get("fleet_owned")
    if repo_flag is False:
        return False
    proj_flag = (project_entry or {}).get("fleet_owned")
    if proj_flag is False:
        return False
    if repo_flag is True or proj_flag is True:
        return True
    # Legacy records created before provenance tracking: remote projects were
    # exclusively created via git clone into a non-existent dir in projects_root.
    return str((project_entry or {}).get("kind") or "") == "remote"


def _inspect_repo_git_warnings(path):
    """Inspect a local git repo for unpushed commits, unsaved changes, and stashes.

    Purely read-only (never fetches, never touches remotes or GitHub).
    Records any git command error/timeout in ``check_errors`` so failures never
    masquerade as "no warnings".
    """
    result = {
        "unpushed_commits": [],
        "unpushed_count": 0,
        "unsaved_changes": [],
        "unsaved_count": 0,
        "stashes": [],
        "stash_count": 0,
        "no_remote": False,
        "check_errors": [],
    }
    if not path or os.path.islink(path) or not os.path.isdir(path):
        return result
    if not os.path.exists(os.path.join(path, ".git")):
        return result
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"

    def _run_git(argv, label):
        try:
            proc = subprocess.run(
                ["git", "-C", path] + argv,
                capture_output=True, text=True, env=env, timeout=10,
            )
            if proc.returncode != 0:
                err = " ".join((proc.stderr or "").split())[:120]
                result["check_errors"].append(
                    "%s check failed%s" % (label, (": " + err) if err else "")
                )
            return proc.returncode, proc.stdout
        except subprocess.TimeoutExpired:
            result["check_errors"].append("%s check timed out" % label)
            return 1, ""
        except (OSError, subprocess.SubprocessError) as exc:
            result["check_errors"].append("%s check failed: %s" % (label, exc))
            return 1, ""

    rc, out = _run_git(["status", "--porcelain"], "git status")
    if rc == 0:
        dirty = [line.rstrip() for line in out.splitlines() if line.strip()]
        result["unsaved_count"] = len(dirty)
        result["unsaved_changes"] = dirty[:20]

    rc_st, st_out = _run_git(["stash", "list"], "git stash")
    if rc_st == 0:
        stashes = [line.strip() for line in st_out.splitlines() if line.strip()]
        result["stash_count"] = len(stashes)
        result["stashes"] = stashes[:20]

    rc_rem, rem_out = _run_git(["remote"], "git remote")
    if rc_rem != 0:
        return result
    remotes = [r.strip() for r in rem_out.splitlines() if r.strip()]
    # Check if repository has any commits at all (an empty git-init repo has no HEAD).
    has_head = False
    try:
        probe = subprocess.run(
            ["git", "-C", path, "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True, text=True, env=env, timeout=10,
        )
        has_head = probe.returncode == 0
    except (OSError, subprocess.SubprocessError):
        has_head = False

    if remotes:
        rev_args = (["--branches", "HEAD"] if has_head else ["--branches"]) + ["--not", "--remotes"]
        rc_log, log_out = _run_git(["log"] + rev_args + ["--oneline", "-n", "20"], "unpushed commits")
        if rc_log == 0:
            commits = [line.strip() for line in log_out.splitlines() if line.strip()]
            result["unpushed_commits"] = commits
            rc_cnt, cnt_out = _run_git(["rev-list", "--count"] + rev_args, "unpushed count")
            if rc_cnt == 0 and cnt_out.strip().isdigit():
                result["unpushed_count"] = int(cnt_out.strip())
            else:
                result["unpushed_count"] = len(commits)
    else:
        result["no_remote"] = True
        if has_head:
            rc_log, log_out = _run_git(["log", "--all", "--oneline", "-n", "20"], "local commits")
            if rc_log == 0:
                commits = [line.strip() for line in log_out.splitlines() if line.strip()]
                result["unpushed_commits"] = commits
                rc_cnt, cnt_out = _run_git(["rev-list", "--count", "--all"], "local commit count")
                if rc_cnt == 0 and cnt_out.strip().isdigit():
                    result["unpushed_count"] = int(cnt_out.strip())
                else:
                    result["unpushed_count"] = len(commits)
    return result


def _known_machines(state):
    """Return ``(machines_list, runner_names_set, runners_ok, runner_error, local_active_tasks)``."""
    by_name = {}
    runner_names = set()
    runners_ok = True
    runner_error = None
    local = fleet_cockpit_chat.local_machine()
    local_active_tasks = set()
    queue = getattr(state, "queue_actions", None)
    if queue is not None:
        try:
            for entry in queue.list_runners():
                rname = str(entry.get("runner") or "").strip()
                if not rname:
                    continue
                runner_names.add(rname)
                online = bool(entry.get("online"))
                by_name[rname] = {
                    "machine": rname,
                    "online": online,
                    "status": "online" if online else "offline",
                }
                if local and rname == local:
                    tid = entry.get("task_id")
                    if tid:
                        local_active_tasks.add(str(tid))
                    for act in entry.get("active_attempts") or ():
                        if isinstance(act, dict) and act.get("task_id"):
                            local_active_tasks.add(str(act["task_id"]))
        except (QueueRejected, QueueUnreachable, Exception) as exc:
            runners_ok = False
            runner_error = "could not check remote machines: %s" % exc
    if local and local not in by_name:
        by_name[local] = {
            "machine": local,
            "online": True,
            "status": "online (local)",
        }
    return ([by_name[k] for k in sorted(by_name)],
            runner_names, runners_ok, runner_error, local_active_tasks)


def _plan_project_deletion(state, name):
    """Compute what will be deleted, what will be kept, and all safety warnings."""
    if str(name or "").strip() == "agent-orchestrator":
        raise HttpError(400, "cannot delete agent-orchestrator")
    try:
        project = state.store.get_project(name)
    except UnknownProject:
        raise HttpError(404, "unknown project")
    all_convs = [c for c in state.store.list_conversations(name) if isinstance(c, dict)]
    if any(c.get("pinned") for c in all_convs):
        raise HttpError(400, "cannot delete project that owns the pinned boss conversation")
    other_names, other_paths = _other_project_bindings(state.store, name)
    repos = project_repos(project)
    delete_folders = []
    kept_folders = []
    unshared_repo_names = []
    keep_registered = []
    unpushed_warnings = []
    unsaved_warnings = []
    stash_warnings = []
    check_errors = []

    # If another project uses a repo literally named after this project, keep it
    # registered on the queue even if this project's own repos have other names.
    if name in other_names and name not in keep_registered:
        keep_registered.append(name)

    for repo in repos:
        rname = str(repo.get("name") or name)
        rpath = str(repo.get("path") or "")
        shared = (
            rname in other_names
            or rname == "agent-orchestrator"
            or any(_paths_overlap(rpath, op) for op in other_paths)
        )
        fleet_owned = _is_repo_fleet_owned(state.projects_root, project, repo)
        if shared:
            kept_folders.append({
                "name": rname,
                "path": rpath,
                "reason": "used by another project",
            })
            if rname not in keep_registered:
                keep_registered.append(rname)
            continue
        if rname not in unshared_repo_names:
            unshared_repo_names.append(rname)
        if fleet_owned:
            delete_folders.append({"name": rname, "path": rpath, "_repo": dict(repo)})
            git_warn = _inspect_repo_git_warnings(rpath)
            if git_warn["unpushed_count"] > 0:
                unpushed_warnings.append({
                    "repo": rname,
                    "count": git_warn["unpushed_count"],
                    "commits": git_warn["unpushed_commits"],
                    "no_remote": git_warn["no_remote"],
                })
            if git_warn["unsaved_count"] > 0:
                unsaved_warnings.append({
                    "repo": rname,
                    "count": git_warn["unsaved_count"],
                    "files": git_warn["unsaved_changes"],
                })
            if git_warn["stash_count"] > 0:
                stash_warnings.append({
                    "repo": rname,
                    "count": git_warn["stash_count"],
                    "stashes": git_warn["stashes"],
                })
            for cerr in git_warn.get("check_errors") or ():
                check_errors.append("%s: %s" % (rname, cerr))
        else:
            kept_folders.append({
                "name": rname,
                "path": rpath,
                "reason": "not a fleet-owned folder (kept on disk)",
            })

    # If project name itself is not shared, ensure it's in unshared_repo_names
    # so any queue entry under the project name is cleaned too.
    if name not in other_names and name not in keep_registered and name not in unshared_repo_names:
        unshared_repo_names.insert(0, name)

    convs = [c for c in all_convs if not c.get("pinned")]
    active_chats = []
    turns = getattr(state, "active_turns", None)
    for c in convs:
        cid = str(c.get("id") or "")
        if cid and turns is not None and turns.get(cid) is not None:
            active_chats.append({
                "id": cid,
                "title": str(c.get("title") or "chat"),
            })

    has_settings = bool((state.ai_settings().get("projects") or {}).get(name))

    running_tasks = []
    queued_tasks = []
    tasks_ok = True
    target_task_projects = set(unshared_repo_names)
    queue = getattr(state, "queue_actions", None)
    if queue is not None and target_task_projects:
        try:
            for task in queue.list_tasks():
                if str(task.get("project") or "") not in target_task_projects:
                    continue
                st = str(task.get("status") or "")
                entry = {
                    "id": str(task.get("id") or ""),
                    "name": str(task.get("short_name") or task.get("id") or ""),
                    "project": str(task.get("project") or ""),
                    "status": st,
                }
                if st in ("running", "reviewing"):
                    running_tasks.append(entry)
                elif st in ("queued", "review_pending"):
                    queued_tasks.append(entry)
        except (QueueRejected, QueueUnreachable, Exception) as exc:
            tasks_ok = False
            check_errors.append("could not check queue tasks: %s" % exc)

    machines, runner_names, runners_ok, runner_error, local_active_tasks = _known_machines(state)
    if runner_error:
        check_errors.append(runner_error)
    local_machine = fleet_cockpit_chat.local_machine()
    uninspected_machines = [
        m["machine"] for m in machines
        if m["machine"] and m["machine"] != local_machine
    ]
    public_delete_folders = [{"name": f["name"], "path": f["path"]} for f in delete_folders]
    local_running_tasks = [
        t for t in running_tasks if t["id"] in local_active_tasks
    ]
    return {
        "project": name,
        "local_machine": local_machine or "this machine",
        "will_delete": {
            "folders": public_delete_folders,
            "queue_entries": unshared_repo_names,
            "conversations": len(convs),
            "conversation_titles": [str(c.get("title") or "chat") for c in convs[:10]],
            "settings": has_settings,
        },
        "will_keep": {
            "folders": kept_folders,
            "github": "never touched",
        },
        "warnings": {
            "unpushed_commits": unpushed_warnings,
            "unsaved_changes": unsaved_warnings,
            "stashes": stash_warnings,
            "running_tasks": running_tasks,
            "queued_tasks": queued_tasks,
            "active_chats": active_chats,
            "check_errors": check_errors,
            "uninspected_machines": uninspected_machines,
        },
        "machines": machines,
        "_internal": {
            "project": project,
            "delete_folders": delete_folders,
            "kept_folders": kept_folders,
            "unshared_repo_names": unshared_repo_names,
            "keep_registered": keep_registered,
            "conversation_ids": [str(c.get("id") or "") for c in convs if c.get("id")],
            "runner_names": runner_names,
            "runners_ok": runners_ok,
            "tasks_ok": tasks_ok,
            "local_running_tasks": local_running_tasks,
        },
    }


def preview_delete_project(state, name):
    """Dry-run preview of deleting a project: what goes, what stays, and all warnings."""
    with state.projects_lock:
        plan = _plan_project_deletion(state, name)
    plan.pop("_internal", None)
    return plan


def delete_project_everywhere(state, name, confirm_name, stop_wait_seconds=5.0):
    """Delete a project across the cockpit, queue, and every machine.

    Requires ``confirm_name == name``. Never touches GitHub, never deletes
    ``agent-orchestrator``, never deletes user-owned folders outside
    ``projects_root`` or without fleet provenance, never follows symlinks,
    refuses if an active chat turn does not stop in time or if the queue runner
    list cannot be read, and never deletes or unregisters a repository still
    bound to another project.
    """
    if str(name or "").strip() == "agent-orchestrator":
        raise HttpError(400, "cannot delete agent-orchestrator")
    if str(confirm_name or "").strip() != str(name):
        raise HttpError(400, "type the exact project name to confirm")

    state.mark_deleting_project(name)
    try:
        with state.projects_lock:
            return _delete_project_everywhere_locked(
                state, name, stop_wait_seconds=stop_wait_seconds
            )
    finally:
        state.unmark_deleting_project(name)


def _failed_deletions_path(state):
    return os.path.join(str(state.store.home), "failed_deletions.json")


def _load_failed_deletions(state):
    path = _failed_deletions_path(state)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _save_failed_deletions(state, doc):
    path = _failed_deletions_path(state)
    try:
        atomic_write_bytes(path, json.dumps(doc, indent=2, sort_keys=True).encode("utf-8"))
        os.chmod(path, 0o600)
    except OSError:
        pass


def _record_failed_deletion_paths(state, deletion_id, paths):
    """Persist the exact verified fleet-owned paths that failed to delete."""
    clean = [str(p) for p in (paths or ()) if p]
    if not deletion_id:
        return
    doc = _load_failed_deletions(state)
    if clean:
        doc[str(deletion_id)] = clean
    else:
        doc.pop(str(deletion_id), None)
    _save_failed_deletions(state, doc)


def _local_runner_busy_on_repos(state, unshared_repo_names):
    """Re-check whether the local runner currently has an active task on
    ``unshared_repo_names``. Returns ``(busy, error_or_none)``."""
    queue = getattr(state, "queue_actions", None)
    if queue is None or not unshared_repo_names:
        return False, None
    _machines, _runners, runners_ok, runner_error, local_active_tasks = _known_machines(state)
    if not runners_ok:
        return True, runner_error or "could not re-check local runner state"
    if not local_active_tasks:
        return False, None
    target_set = set(unshared_repo_names)
    try:
        for task in queue.list_tasks():
            if (str(task.get("id") or "") in local_active_tasks
                    and str(task.get("project") or "") in target_set
                    and str(task.get("status") or "") in ("running", "reviewing")):
                return True, "local runner is actively working on %s (%s)" % (
                    task.get("project"), task.get("short_name") or task.get("id")
                )
    except (QueueRejected, QueueUnreachable, Exception) as exc:
        return True, "could not re-check active tasks: %s" % exc
    return False, None


def _delete_project_everywhere_locked(state, name, stop_wait_seconds=5.0):
    """Body of ``delete_project_everywhere`` with projects_lock held and
    ``name`` marked as deleting so no new chat turn can start mid-delete."""
    plan = _plan_project_deletion(state, name)
    internal = plan["_internal"]
    project_entry = internal["project"]
    delete_folders = internal["delete_folders"]
    kept_folders = internal["kept_folders"]
    unshared_repo_names = internal["unshared_repo_names"]
    keep_registered = internal["keep_registered"]
    conv_ids = internal["conversation_ids"]
    runner_names = internal["runner_names"]
    runners_ok = internal["runners_ok"]
    tasks_ok = internal["tasks_ok"]
    local_running_tasks = internal["local_running_tasks"]
    queue = getattr(state, "queue_actions", None)

    # Refuse to delete if the queue is configured but its runner or task list
    # could not be read: never fail open on safety checks.
    if queue is not None and not runners_ok:
        raise HttpError(
            502,
            "could not read machine list from queue; refusing to delete "
            "until the queue is reachable",
        )
    if queue is not None and not tasks_ok:
        raise HttpError(
            502,
            "could not read task list from queue; refusing to delete "
            "without checking for active tasks",
        )

    # Refuse to remove local folders while this machine's runner is actively
    # executing a task in them (otherwise rmtree would rip out its repo mid-run).
    if local_running_tasks and delete_folders:
        task_names = ", ".join(t["name"] for t in local_running_tasks[:3])
        raise HttpError(
            409,
            "a task on this machine is still using %s (%s); cancel or wait "
            "for it to finish before deleting" % (name, task_names),
        )

    machine_names = [m["machine"] for m in plan["machines"]]
    local_machine = fleet_cockpit_chat.local_machine()
    if local_machine and local_machine not in machine_names:
        machine_names.append(local_machine)

    # 1. Stop any active chat turns for this project and WAIT for them to
    #    finish before touching folders or transcripts. If any turn is still
    #    live after stop_wait_seconds, refuse cleanly (409) before deleting.
    for cid in conv_ids:
        try:
            state.request_stop(cid)
        except Exception:
            pass
    turns = getattr(state, "active_turns", None)
    if conv_ids and turns is not None:
        deadline = time.monotonic() + max(0.0, float(stop_wait_seconds))
        while True:
            still_live = [cid for cid in conv_ids if turns.get(cid) is not None]
            if not still_live:
                break
            if time.monotonic() >= deadline:
                raise HttpError(
                    409,
                    "a chat turn for %s is still running; stop it and try again" % name,
                )
            time.sleep(0.05)

    # 2. Remove from queue registry & record per-machine tombstone FIRST so
    #    no runner can ever auto-clone or lease the project again.
    deletion_doc = None
    if queue is not None:
        # Record the pending deletion locally BEFORE writing the queue tombstone
        # so a crash right after the tombstone still fails closed on recreate.
        pending_names = _load_pending_local_deletions(state)
        added_pending = set()
        for pname in [name] + [str(r) for r in (unshared_repo_names or ()) if r]:
            if pname and pname not in pending_names:
                pending_names.add(pname)
                added_pending.add(pname)
        if added_pending:
            _save_pending_local_deletions(state, pending_names)
        try:
            deletion_doc = queue.delete_project(
                name,
                repo_names=unshared_repo_names,
                machines=machine_names,
                keep_registered=keep_registered,
            )
        except QueueRejected as exc:
            if added_pending:
                pending_names.difference_update(added_pending)
                _save_pending_local_deletions(state, pending_names)
            raise HttpError(502, "queue rejected project deletion: %s" % exc.message)
        except QueueUnreachable as exc:
            if added_pending:
                pending_names.difference_update(added_pending)
                _save_pending_local_deletions(state, pending_names)
            raise HttpError(502, "queue is unreachable: %s" % exc)

    # 3. Re-check local runner right after the tombstone (no new leases can
    #    start now): if the local runner leased a task during the chat-stop
    #    wait gap, defer local folder deletion and record the exact verified
    #    paths as a retryable local cockpit error rather than ripping out a
    #    live task's repo.
    other_names, other_paths = _other_project_bindings(state.store, name)
    verified_targets = []
    for entry in delete_folders:
        rname = entry["name"]
        rpath = entry["path"]
        repo_meta = entry.get("_repo") or entry
        if (rname in other_names
                or rname == "agent-orchestrator"
                or any(_paths_overlap(rpath, op) for op in other_paths)
                or not _is_repo_fleet_owned(state.projects_root, project_entry, repo_meta)):
            continue
        verified_targets.append((rname, rpath))

    removed_folders = []
    folder_errors = []
    failed_paths = []
    busy_now, busy_reason = (
        _local_runner_busy_on_repos(state, unshared_repo_names)
        if verified_targets else (False, None)
    )
    if busy_now:
        folder_errors.append(busy_reason or "local runner busy; retry once task exits")
        failed_paths.extend(rpath for _rname, rpath in verified_targets)
    else:
        for rname, rpath in verified_targets:
            if os.path.lexists(rpath) and not os.path.islink(rpath):
                try:
                    shutil.rmtree(rpath)
                    removed_folders.append(rpath)
                except OSError as exc:
                    folder_errors.append("%s: %s" % (rname, exc))
                    failed_paths.append(rpath)
            else:
                removed_folders.append(rpath)

    if deletion_doc is not None and failed_paths:
        _record_failed_deletion_paths(state, deletion_doc["id"], failed_paths)

    # 4. Remove unshared entries from local runner projects file if configured.
    if state.runner_projects and unshared_repo_names:
        try:
            remove_runner_projects(state.runner_projects, unshared_repo_names)
        except Exception:
            pass

    # 5. Remove per-project AI settings override (best-effort so an unrelated
    #    settings validation error never leaves a half-deleted project).
    removed_settings = False
    try:
        with state.ai_settings_lock:
            settings = state.ai_settings()
            projects_cfg = dict(settings.get("projects") or {})
            if name in projects_cfg:
                projects_cfg.pop(name, None)
                clean = fleet_ai_config.validate_settings(
                    {"defaults": settings["defaults"], "projects": projects_cfg},
                    state.ai_catalog(),
                )
                state.save_ai_settings(clean)
                removed_settings = True
    except Exception as exc:
        sys.stderr.write("cockpit_server: could not remove AI settings for %s: %s\n"
                         % (name, exc))
        sys.stderr.flush()

    # 6. Delete project, its conversations, transcript files, and turn dirs.
    store_result = state.store.delete_project(name)
    deleted_cids = store_result.get("deleted_conversations") or []
    turns_root = getattr(state, "turns_dir", None)
    for cid in deleted_cids:
        try:
            state.active_turns.finish(cid, status="stopped")
        except Exception:
            pass
        try:
            state.viewers.clear(cid)
        except Exception:
            pass
        if turns_root and cid:
            cdir = os.path.join(str(turns_root), str(cid))
            if (os.path.lexists(cdir) and not os.path.islink(cdir)
                    and _is_fleet_owned_folder(turns_root, cdir)):
                try:
                    shutil.rmtree(cdir)
                except OSError:
                    pass

    # 7. Record local cockpit status on the tombstone.
    if deletion_doc is not None and local_machine:
        if local_machine not in runner_names:
            local_status = "error" if folder_errors else "done"
            local_detail = (
                "errors: " + "; ".join(folder_errors)
                if folder_errors
                else "cockpit copy, chats, and settings removed"
            )
            try:
                deletion_doc = queue.ack_project_deletion(
                    deletion_doc["id"], local_machine,
                    status=local_status, detail=local_detail,
                )
            except (QueueRejected, QueueUnreachable) as exc:
                folder_errors.append("local ACK failed: %s" % exc)
        elif folder_errors:
            try:
                deletion_doc = queue.ack_project_deletion(
                    deletion_doc["id"], local_machine + "-cockpit",
                    status="error",
                    detail="cockpit delete failed: " + "; ".join(folder_errors),
                )
            except (QueueRejected, QueueUnreachable) as exc:
                folder_errors.append("local error ACK failed: %s" % exc)
    elif deletion_doc is None:
        now = time.time()
        local_status = "error" if folder_errors else "done"
        local_detail = (
            "errors: " + "; ".join(folder_errors)
            if folder_errors
            else "cockpit copy, chats, and settings removed"
        )
        deletion_doc = {
            "id": "local_" + uuid4().hex[:12],
            "project": name,
            "repo_names": unshared_repo_names,
            "created": now,
            "machines": {
                (local_machine or "local"): {
                    "status": local_status,
                    "updated": now,
                    "detail": local_detail,
                }
            },
        }

    return {
        "deleted": True,
        "project": name,
        "deletion": deletion_doc,
        "removed_folders": removed_folders,
        "kept_folders": kept_folders,
        "deleted_conversations": deleted_cids,
        "removed_settings": removed_settings,
        "errors": folder_errors,
    }


def resolve_project_deletion_machine(state, deletion_id, machine, action="dismiss"):
    """Dismiss a retired/offline machine or retry a local cockpit deletion error."""
    queue = getattr(state, "queue_actions", None)
    if queue is None:
        raise HttpError(502, "queue is not configured")
    machine = str(machine or "").strip()
    if not machine:
        raise HttpError(400, "machine is required")
    action = str(action or "dismiss").strip().lower()
    if action not in ("dismiss", "retry"):
        raise HttpError(400, "action must be dismiss or retry")
    try:
        deletions = queue.project_deletions()
    except (QueueRejected, QueueUnreachable) as exc:
        raise HttpError(502, "could not read deletions from queue: %s" % exc)
    target = next((d for d in deletions if str(d.get("id") or "") == str(deletion_id)), None)
    if target is None:
        raise HttpError(404, "unknown deletion")

    local_machine = fleet_cockpit_chat.local_machine()
    if action == "retry":
        m_entry = (target.get("machines") or {}).get(machine)
        if not isinstance(m_entry, dict) or m_entry.get("status") != "error":
            raise HttpError(400, "retry is only allowed for a machine in error state")
        _machines, runner_names, runners_ok, _rerr, _active = _known_machines(state)
        if not runners_ok:
            raise HttpError(502, "could not read runner list from queue")
        if local_machine and local_machine in runner_names:
            if machine != local_machine + "-cockpit":
                raise HttpError(
                    400,
                    "when a local runner exists, retry only accepts %s-cockpit"
                    % local_machine,
                )
        elif machine not in (local_machine, (local_machine or "") + "-cockpit"):
            raise HttpError(400, "retry is only supported for the local cockpit machine")

        busy_now, busy_reason = _local_runner_busy_on_repos(
            state, target.get("repo_names") or ()
        )
        if busy_now:
            raise HttpError(409, busy_reason or "local runner is still busy on this project")

        with state.projects_lock:
            recorded = _load_failed_deletions(state).get(str(deletion_id)) or []
            if not recorded:
                raise HttpError(
                    400,
                    "no recorded failed paths to retry for this deletion; "
                    "remove any leftover folder manually or use dismiss",
                )
            # Exclude NOTHING: the deleted project is already gone from the
            # store, so any live project with the same name is a newly recreated
            # project whose folder MUST be protected!
            other_names, other_paths = _other_project_bindings(state.store, None)
            errors = []
            still_failed = []
            kept_live = []
            removed_any = False
            for rpath in recorded:
                base = os.path.basename(os.path.abspath(str(rpath)))
                if base in other_names or base == "agent-orchestrator":
                    kept_live.append(base)
                    continue
                if any(_paths_overlap(rpath, op) for op in other_paths):
                    kept_live.append(base)
                    continue
                if not _is_fleet_owned_folder(state.projects_root, rpath):
                    kept_live.append(base)
                    continue
                if os.path.lexists(rpath) and not os.path.islink(rpath):
                    try:
                        shutil.rmtree(rpath)
                        removed_any = True
                    except OSError as exc:
                        errors.append("%s: %s" % (base, exc))
                        still_failed.append(rpath)
            _record_failed_deletion_paths(state, deletion_id, still_failed)
        status = "error" if errors else "done"
        if errors:
            detail = "cockpit retry failed: " + "; ".join(errors)
        elif kept_live and not removed_any:
            detail = "kept folder in use by current project: " + ", ".join(kept_live)
        elif kept_live:
            detail = "removed leftover copy; kept in-use folder: " + ", ".join(kept_live)
        else:
            detail = "local cockpit copy removed on retry"
    else:
        status = "done"
        detail = "dismissed by operator"
    try:
        updated = queue.ack_project_deletion(deletion_id, machine, status=status, detail=detail)
    except QueueRejected as exc:
        raise HttpError(exc.status if exc.status in (400, 404) else 502, exc.message)
    except QueueUnreachable as exc:
        raise HttpError(502, "queue is unreachable: %s" % exc)
    return {"deletion": updated}


def run_turn_full(state, conversation, text, stop=None, finish_board=True):
    """Run one user message and return the full :class:`TurnRun`."""
    store = state.store
    run = state.chat_engine().run(conversation["id"], text, stop=stop,
                                  finish_board=finish_board)
    # Tasks a session submitted through fleet-submit during this turn are
    # recorded on the conversation that created them (newest last). A message
    # that rolled its session over may have submitted from either session.
    for session_id in run.session_ids or [conversation.get("session_id")]:
        for task_id in drain_submit_spool(state, session_id=session_id,
                                          conversation_id=conversation["id"]):
            try:
                store.record_task(conversation["id"], task_id)
            except (ValueError, UnknownConversation, StoreError):
                pass
            try:
                if hasattr(store, "record_job_task"):
                    store.record_job_task(conversation["id"], task_id)
            except (ValueError, UnknownConversation, StoreError):
                pass
    return run


def run_turn(state, conversation, text, stop=None, finish_board=True):
    """Run one user message for the conversation through the chat engine and
    store it (the exact text the caller sent; the preamble is never stored)
    plus the assistant reply. Returns the assistant message dict.

    The engine owns the per-message work: the hidden runaway guard, the silent
    auto-continue across vibe's chunk limits, and transparent session
    rollover. ``stop`` is the signal a human's stop request sets: the engine
    ends the turn between steps (killing the run it is waiting on) and stores
    the reply it got so far. The user's own message is stored at the start of
    the turn, so it survives a failure, a stop and a rollover alike. A missing
    repo is a 409.

    ``finish_board`` is passed straight to the engine: the asynchronous turn
    passes False, because it still has the submit spool to drain and (on
    failure) the note that answers the message to store, and only then may the
    conversation leave the board. Every caller that has nothing left to write
    keeps the default, so its turn ends inside the engine exactly as before.
    """
    return run_turn_full(state, conversation, text, stop=stop,
                         finish_board=finish_board).message


def _record_turn_job_outcome(state, conversation_id, run, failed, stopped,
                             auto=None, failure_reason="", quota_until=0.0,
                             text="", is_continue=False,
                             replaying_pending=False):
    """Persist whether ``conversation_id``'s current job finished or must continue."""
    store = getattr(state, "store", None)
    if store is None or not hasattr(store, "update_job_state"):
        return
    try:
        review_failed = bool(getattr(run, "review_failed", False))
        review_detail = str(getattr(run, "review_detail", "") or "")
        stop_kind = str(getattr(run, "stop_kind", "") or "")
        limit_reason = str(getattr(run, "limit_reason", "") or "")
        user_stopped = bool(stopped or stop_kind == "user_stop")
        prev_job = (store.get_job_state(conversation_id)
                    if hasattr(store, "get_job_state") else {})
        has_parked_user = bool(str(prev_job.get("pending_user_text") or ""))
        keep_parked_user = bool(
            has_parked_user
            and (auto is not None or (is_continue and not replaying_pending))
        )

        if user_stopped:
            # An explicit user stop (ctrl+x) always wins over quota pause,
            # review_failed, or limit auto-continue: never restart a turn the
            # user just stopped.
            if auto is not None:
                tid = str((auto or {}).get("task_id") or "")
                st = str((auto or {}).get("status") or "")
                if tid and st and hasattr(store, "mark_job_task_handled"):
                    store.mark_job_task_handled(conversation_id, tid, st)
            store.update_job_state(
                conversation_id,
                turn_in_progress=False,
                resume_at=0.0,
                needs_continue=False,
                review_failed=False,
                continue_reason="",
                continue_detail="",
                pending_user_text="",
                stuck_paused=False,
                stuck_reason="",
            )
            return

        if quota_until and float(quota_until) > 0.0:
            # Provider quota/outage pause: park until resume_at without setting
            # stuck_paused or incrementing continue_attempts.
            if auto is None:
                fields = {
                    "turn_in_progress": False,
                    "resume_at": float(quota_until),
                    "needs_continue": True,
                    "continue_reason": "quota",
                    "continue_detail": str(failure_reason or "provider unavailable")[:400],
                    "stuck_paused": False,
                    "stuck_reason": "",
                }
                if not is_continue and isinstance(text, str) and text.strip():
                    fields["pending_user_text"] = text
                store.update_job_state(conversation_id, **fields)
            else:
                # Auto-wake hit quota: leave needs_continue/continue_reason/
                # pending_user_text untouched and do NOT mark_job_task_handled
                # (watcher requeues).
                store.update_job_state(
                    conversation_id,
                    turn_in_progress=False,
                    resume_at=float(quota_until),
                    stuck_paused=False,
                    stuck_reason="",
                )
            return

        # Once BossAutoWatcher delivered an auto-wake turn for (task_id, status),
        # that wake transition has been consumed by this conversation regardless
        # of whether the turn succeeded, failed, hit a limit, or failed review.
        if auto is not None:
            tid = str((auto or {}).get("task_id") or "")
            st = str((auto or {}).get("status") or "")
            if tid and st and hasattr(store, "mark_job_task_handled"):
                store.mark_job_task_handled(conversation_id, tid, st)
        if failed:
            if keep_parked_user:
                store.update_job_state(
                    conversation_id,
                    turn_in_progress=False,
                    resume_at=0.0,
                    needs_continue=True,
                    review_failed=False,
                    continue_reason="quota",
                    stuck_paused=False,
                    stuck_reason="",
                )
            else:
                # Pause the queue on a non-quota failed turn so the periodic
                # dispatcher never burns through remaining queued messages.
                reason = str(failure_reason or "turn failed")[:400]
                store.update_job_state(
                    conversation_id,
                    turn_in_progress=False,
                    resume_at=0.0,
                    needs_continue=False,
                    review_failed=False,
                    pending_user_text="",
                    stuck_paused=True,
                    stuck_reason=reason,
                )
            return
        if review_failed:
            fields = {
                "turn_in_progress": False,
                "resume_at": 0.0,
                "needs_continue": True,
                "review_failed": True,
                "review_detail": review_detail or "code review did not pass",
                "continue_reason": "review_failed",
                "continue_detail": review_detail or "code review did not pass",
                "stuck_paused": False,
                "stuck_reason": "",
            }
            if not keep_parked_user:
                fields["pending_user_text"] = ""
            store.update_job_state(conversation_id, **fields)
            return
        if stop_kind == "limit":
            # Waiting for an active worker task must never count as stuck or
            # trigger a redundant auto-continue loop: BossAutoWatcher will wake
            # this conversation when the worker task finishes.
            if conversation_has_active_worker_tasks(state, conversation_id):
                fields = {
                    "turn_in_progress": False,
                    "resume_at": 0.0,
                    "needs_continue": bool(keep_parked_user),
                    "review_failed": False,
                    "continue_attempts": 0,
                    "stuck_paused": False,
                    "stuck_reason": "",
                }
                if keep_parked_user:
                    fields["continue_reason"] = "quota"
                else:
                    fields["pending_user_text"] = ""
                store.update_job_state(conversation_id, **fields)
            else:
                fields = {
                    "turn_in_progress": False,
                    "resume_at": 0.0,
                    "needs_continue": True,
                    "review_failed": False,
                    "continue_reason": "limit",
                    "continue_detail": limit_reason or "stopped at limit",
                    "stuck_paused": False,
                    "stuck_reason": "",
                }
                if not keep_parked_user:
                    fields["pending_user_text"] = ""
                store.update_job_state(conversation_id, **fields)
            return
        # Clean completion!
        if auto is not None:
            # Auto-wake succeeded cleanly: clear resume_at and continue_attempts
            # while preserving any pre-existing needs_continue / pending_user_text
            # (e.g. a parked user turn waiting behind the auto-wake).
            store.update_job_state(
                conversation_id,
                turn_in_progress=False,
                resume_at=0.0,
                continue_attempts=0,
                stuck_paused=False,
                stuck_reason="",
            )
        elif keep_parked_user:
            # A limit-continue or review-fix turn for an earlier auto-wake
            # finished cleanly: restore quota continue so post-turn dispatch
            # immediately replays the parked user turn.
            store.update_job_state(
                conversation_id,
                turn_in_progress=False,
                resume_at=0.0,
                needs_continue=True,
                continue_reason="quota",
                continue_detail="",
                review_failed=False,
                review_detail="",
                continue_attempts=0,
                stuck_paused=False,
                stuck_reason="",
            )
        else:
            store.update_job_state(
                conversation_id,
                turn_in_progress=False,
                resume_at=0.0,
                needs_continue=False,
                review_failed=False,
                review_detail="",
                continue_reason="",
                continue_detail="",
                continue_attempts=0,
                pending_user_text="",
                stuck_paused=False,
                stuck_reason="",
            )
    except Exception:
        pass


def _async_turn(state, conversation_id, text, lock, stop=None, auto=None,
                is_continue=False, replaying_pending=False):
    """Body of an asynchronous turn: run it, record a plain-English failure
    message when it cannot finish, then clear the live turn and free the
    conversation. Never raises into the request thread that started it.

    A turn that answered pings the operator's phone when that conversation is
    not on anybody's screen (see :func:`announce_chat_reply`); that is decided
    here, where the reply and the presence report are both in hand. An ``auto``
    turn (the boss watcher's) is the exception: it sends its own single summary
    line instead, so the same turn never rings twice.

    The conversation leaves the board in this function's ``finally:``, never
    inside the engine: the submit spool still has to be drained into the
    conversation's task list, and a failed turn still has to store the note
    that answers it, so a poll that sees no live turn must find every one of
    those writes already done -- otherwise it paints the pre-reply transcript
    (still ending at a fresh-session marker, ``session_tokens`` still 0), stops
    polling, and the reply the turn really produced is never shown.
    """
    run = None
    message = None
    conversation = None
    stopped = False
    status = None
    failed = False
    failure_reason = ""
    quota_until = 0.0
    try:
        conversation = state.store.get_conversation(conversation_id)
        run = run_turn_full(state, conversation, text, stop=stop,
                            finish_board=False)
        message = run.message
        stopped = bool(stop is not None and stop.is_set())
    except (VibeFailure, ChatError, HttpError) as error:
        if stop is not None and stop.is_set():
            stopped = True
            status = "stopped"
        else:
            failure_reason = error.message
            _store_turn_failure(state, conversation_id, failure_reason)
            status = "failed"
            failed = True
    except ProviderUnavailableError as error:
        if stop is not None and stop.is_set():
            stopped = True
            status = "stopped"
            try:
                message, _entry = state.store.append_message(
                    conversation_id, "assistant",
                    fleet_cockpit_chat.STOPPED_NOTE % {"reason": "stopped by you"},
                    stopped=True)
            except (ValueError, StoreError):
                pass
        else:
            failure_reason = error.message
            prev_job = {}
            if hasattr(state.store, "get_job_state"):
                try:
                    prev_job = state.store.get_job_state(conversation_id)
                except Exception:
                    prev_job = {}
            already_waiting = float(prev_job.get("resume_at") or 0.0) > 0.0
            now = _state_now(state)
            quota_until = _compute_quota_resume_at(state, conversation, error)
            status = "failed"
            if not already_waiting:
                _store_turn_failure(state, conversation_id, failure_reason)
                try:
                    state.store.append_message(
                        conversation_id, "system",
                        _quota_pause_note(error, quota_until, now))
                except (ValueError, StoreError):
                    pass
    except StoreError:
        failure_reason = "internal error"
        _store_turn_failure(state, conversation_id, failure_reason)
        status = "failed"
        failed = True
    except Exception:
        sys.stderr.write("cockpit_server: asynchronous turn failed\n")
        sys.stderr.flush()
        failure_reason = "internal error"
        _store_turn_failure(state, conversation_id, failure_reason)
        status = "failed"
        failed = True
    finally:
        _record_turn_job_outcome(state, conversation_id, run, failed, stopped,
                                 auto=auto, failure_reason=failure_reason,
                                 quota_until=quota_until, text=text,
                                 is_continue=is_continue,
                                 replaying_pending=replaying_pending)
        state.active_turns.finish(conversation_id,
                                  status="stopped" if stopped else status)
        state.end_stop_signal(conversation_id)
        try:
            lock.release()
        except RuntimeError:
            pass
        if auto is not None:
            finish_boss_auto_turn(state, auto, message, stopped=stopped,
                                  requeue=bool(quota_until > 0.0 and not stopped))
    if auto is None and isinstance(message, dict) and not stopped:
        announce_chat_reply(state, conversation_id, message)
    dispatcher = getattr(state, "queue_dispatcher", None)
    if dispatcher is not None and not failed and not quota_until:
        try:
            dispatcher.maybe_dispatch(conversation_id)
        except Exception:
            pass


def _store_turn_failure(state, conversation_id, reason):
    """Answer an asynchronous turn that failed with a stored, safe message
    (the raw tail stays in the server log)."""
    try:
        state.store.append_message(conversation_id, "assistant",
                                   FAILED_NOTE % {"reason": reason}, stopped=True)
    except (ValueError, StoreError):
        pass


def start_async_turn(state, conversation_id, text, auto=None, is_continue=False,
                     replaying_pending=False):
    """Start one user message in a background thread and answer 202 straight
    away, so a long multi-step turn never hits a client HTTP timeout.

    ``auto`` marks the boss watcher's own turn (``{"conversation", "task_id",
    "status"}``): it runs through exactly the same path, guardrails and cards,
    and only its phone summary differs. ``is_continue`` marks an automatic
    continuation of an unfinished job (keeps tracked worker tasks and retry
    counters instead of resetting them).

    Raises HttpError(409, "busy") — carrying the live ``turn`` — while the
    conversation already runs a turn, and the usual 404 for an unknown id."""
    if state.activation_draining():
        # A fleet update is waiting for the live chats to finish and is about
        # to restart this server: a chat turn started now would be cut off
        # mid-answer. It is refused instead, in plain words, and remembered so
        # the restarted cockpit can tell it the update landed. The pinned boss
        # conversation is exempt: it is the one asking for the activation.
        try:
            waiting = state.store.get_conversation(conversation_id)
        except StoreError:
            waiting = None
        if waiting is not None and not waiting.get("pinned"):
            state.note_activation_waiter(conversation_id)
            raise HttpError(503, ACTIVATION_DRAINING_MESSAGE,
                            payload={"updating": True})
    lock = state.conversation_lock(conversation_id)
    if not lock.acquire(blocking=False):
        raise HttpError(409, "busy",
                        payload={"turn": state.active_turns.view(conversation_id)})
    try:
        conversation = state.store.get_conversation(conversation_id)
        if (callable(getattr(state, "is_deleting_project", None))
                and state.is_deleting_project(conversation.get("project"))):
            raise HttpError(409, "project is being deleted")
        project = state.store.get_project(conversation["project"])
        repo = project.get("repo")
        if not repo or not os.path.isdir(repo):
            raise HttpError(409, "project repository is not available locally")
        if auto is None and not is_continue and hasattr(state.store, "reset_job_state"):
            try:
                task_state = conversation_worker_task_state(
                    state, conversation_id, tracked_only=True)
                if task_state.get("queue_unreachable"):
                    keep = list(state.store.get_job_state(conversation_id).get("tracked_tasks") or [])
                else:
                    keep = list(task_state["in_flight"])
                state.store.reset_job_state(conversation_id, keep_tasks=keep)
            except Exception:
                pass
        if hasattr(state.store, "update_job_state"):
            try:
                state.store.update_job_state(conversation_id, turn_in_progress=True)
            except Exception:
                pass
        # Mark the turn live before the thread starts: the 202 answer and the
        # very first poll must both see it, carrying the identity that will
        # answer it. Without the role and the triple here, every poll between
        # the 202 and the engine's own start would show the boss conversation
        # as a plain "chat" turn on no provider at all.
        answering = active_ai(state, conversation)
        conv_title = " ".join(str(conversation.get("title") or "").split())
        if not conv_title or conv_title.lower() == "new conversation":
            conv_title = "boss" if conversation.get("pinned") else "chat"
        proj_prefix = "%s: " % project["name"]
        turn_name = (conv_title if conv_title.casefold().startswith(proj_prefix.casefold())
                     else "%s%s" % (proj_prefix, conv_title))
        state.active_turns.start(
            conversation_id,
            role="boss" if conversation.get("pinned") else "chat",
            provider=answering.get("provider"),
            model=answering.get("model"),
            effort=answering.get("effort"),
            machine=fleet_cockpit_chat.local_machine(),
            short_name=turn_name)
        signal = state.begin_stop_signal(conversation_id)
        thread = threading.Thread(
            target=_async_turn,
            args=(state, conversation_id, text, lock, signal, auto,
                  bool(is_continue), bool(replaying_pending)),
            name="cockpit-turn", daemon=True)
        if hasattr(state, "_turn_threads_lock") and hasattr(state, "_turn_threads"):
            with state._turn_threads_lock:
                state._turn_threads = [t for t in state._turn_threads if t.is_alive()]
                state._turn_threads.append(thread)
        thread.start()
    except BaseException:
        # Nothing will run, so nothing may stay live on the board: a stuck
        # "thinking..." entry leaves the screen waiting on a turn that will
        # never answer.
        if hasattr(state.store, "update_job_state"):
            try:
                state.store.update_job_state(conversation_id, turn_in_progress=False)
            except Exception:
                pass
        state.active_turns.finish(conversation_id)
        state.end_stop_signal(conversation_id)
        try:
            lock.release()
        except RuntimeError:
            pass
        raise
    return conversation, state.active_turns.view(conversation_id)


#: How much of a reply one phone alert carries: the conversation's own name,
#: then the first non-empty line of what the boss answered, never more.
CHAT_PING_NAME_CHARS = 80
CHAT_PING_REPLY_CHARS = 160


def chat_reply_headline(text):
    """The first non-empty line of one reply, collapsed and bounded.

    Whitespace is flattened and the line is cut to ``CHAT_PING_REPLY_CHARS``, so
    a reply that starts with a table, a code block or a very long sentence still
    becomes one short, safe line on a phone. Nothing here reads a credential:
    the summary is the conversation's name plus this line.
    """
    for line in str(text or "").splitlines():
        clean = " ".join(line.split())
        if clean:
            return clean[:CHAT_PING_REPLY_CHARS]
    return ""


def announce_chat_reply(state, conversation_id, message):
    """Ring the operator's phone about a reply nobody is watching.

    Returns True when an alert was handed to the publisher. A conversation that
    a TUI reports as being on screen is never pinged -- the human is reading it
    -- and an unset or broken ntfy, or a reply with no text, simply means no
    alert. Nothing blocks: the publisher hands the send to its own thread.
    """
    notify = getattr(state, "chat_notify", None)
    if notify is None:
        return False
    viewers = getattr(state, "viewers", None)
    if viewers is not None and viewers.viewing(conversation_id):
        return False
    headline = chat_reply_headline((message or {}).get("text")
                                  if isinstance(message, dict) else "")
    if not headline:
        return False
    try:
        conversation = state.store.get_conversation(conversation_id)
    except Exception:
        conversation = {}
    conversation = conversation if isinstance(conversation, dict) else {}
    name = " ".join(str(conversation.get("title") or conversation_id).split())
    summary = "%s: %s" % (name[:CHAT_PING_NAME_CHARS], headline)
    try:
        notify({"summary": summary, "kind": "chat reply",
                "conversation": str(conversation_id)})
    except Exception:
        # A phone alert may never fail, delay or change a reply that landed.
        return False
    return True


# -- routes ------------------------------------------------------------------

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


def methods_for(path):
    """The methods that do have a route for ``path`` (empty: no such path).

    A path the cockpit serves with another verb is a 405 that names the verbs
    it takes (``PUT`` exists only for the AI settings), not a 404 that hides
    the difference.
    """
    return [method for method in ("GET", "POST", "PUT")
            if any(entry[0] == method and entry[2].fullmatch(path)
                   for entry in ROUTES)]


def require_keys(body, allowed, required=()):
    """Return an error string if body has unknown/missing keys, else None."""
    unknown = set(body) - set(allowed)
    if unknown:
        return "unknown keys"
    missing = set(required) - set(body)
    if missing:
        return "missing keys"
    return None


@route("GET", "/v1/health", r"/v1/health", {"chat", "actions"})
def health(handler, body, role, groups):
    handler._reply(200, {"ok": True, "version": 1})


@route("GET", "/v1/settings/ai", r"/v1/settings/ai", {"chat", "actions"})
def get_ai_settings(handler, body, role, groups):
    """The provider/model catalog, both settings scopes and every effective
    role: what the settings screen renders and what the chat header reads."""
    handler._reply(200, handler.server.state.settings_view())


@route("PUT", "/v1/settings/ai", r"/v1/settings/ai", {"chat", "actions"})
def put_ai_settings(handler, body, role, groups):
    """Update global defaults or one project's overrides (see
    CockpitState.update_ai_settings); answers with the new view, 400 on an
    unknown provider/model/role/effort."""
    handler._reply(200, handler.server.state.update_ai_settings(body))


@route("GET", "/v1/settings/ai/queued", r"/v1/settings/ai/queued", {"chat", "actions"})
def get_ai_settings_queued(handler, body, role, groups):
    """Count waiting (``queued``) tasks affected by a settings change."""
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    scope = (qs.get("scope") or ["global"])[0]
    project = (qs.get("project") or [None])[0]
    raw_roles = (qs.get("roles") or [""])[0]
    roles = [r.strip() for r in raw_roles.split(",") if r.strip()] or None
    if scope not in ("global", "project"):
        raise HttpError(400, "scope must be global or project")
    if scope == "project" and not str(project or "").strip():
        raise HttpError(400, "project is required when scope is project")
    handler._reply(200, handler.server.state.queued_tasks_for_scope(
        scope, project, roles=roles))


@route("POST", "/v1/settings/ai/switch-queued", r"/v1/settings/ai/switch-queued", {"chat", "actions"})
def post_ai_settings_switch_queued(handler, body, role, groups):
    """Switch waiting (``queued``) tasks to the newly saved AI settings."""
    error = require_keys(body, {"scope", "project", "roles"}, {"scope"})
    if error:
        raise HttpError(400, error)
    scope = str(body.get("scope") or "")
    if scope not in ("global", "project"):
        raise HttpError(400, "scope must be global or project")
    project = body.get("project")
    if project is not None and not isinstance(project, str):
        raise HttpError(400, "project must be a string")
    if scope == "project" and not str(project or "").strip():
        raise HttpError(400, "project is required when scope is project")
    roles = body.get("roles")
    if roles is not None and (not isinstance(roles, list)
                              or not all(isinstance(r, str) for r in roles)):
        raise HttpError(400, "roles must be a list of role names")
    handler._reply(200, handler.server.state.switch_queued_tasks(
        scope, project, roles=roles))


@route("GET", "/v1/boss/auto", r"/v1/boss/auto", {"chat", "actions"})
def get_boss_auto(handler, body, role, groups):
    """The autonomous boss watcher's status: the TUI badge's figures plus
    whether a fleet update is currently in progress."""
    doc = dict(handler.server.state.boss_auto.status() or {})
    doc["updating"] = fleet_updating(handler.server.state)
    handler._reply(200, doc)


@route("PUT", "/v1/boss/auto", r"/v1/boss/auto", {"actions"})
def put_boss_auto(handler, body, role, groups):
    """Turn the watcher's quiet mode on or off, persistently.

    ``quiet`` is the only key: the switch is either on or off, and nothing here
    can start a turn. The role is ``actions`` alone -- the same token the task
    actions need -- so a chat-only client can read the badge but never turn the
    autonomous boss loose (or mute it)."""
    error = require_keys(body, {"quiet"}, {"quiet"})
    if error:
        raise HttpError(400, error)
    quiet = body["quiet"]
    if not isinstance(quiet, bool):
        raise HttpError(400, "quiet must be true or false")
    handler._reply(200, handler.server.state.boss_auto.set_quiet(quiet))


@route("GET", "/v1/projects", r"/v1/projects", {"chat", "actions"})
def list_projects(handler, body, role, groups):
    state = handler.server.state
    projects = [project_view(state, p) for p in state.store.list_projects()]
    handler._reply(200, {"projects": projects})


# -- fleet notes ------------------------------------------------------------
#
# The notes live on worker1 under <home>/notes and never in a repository. A
# suggestion is a note a person still has to approve, so a session can only
# propose one; the note file itself changes on approve. Every route takes a
# chat or actions token, exactly like /v1/projects; the propose route alone also
# takes the ``notes`` role, the one a session's own helper token resolves to.

#: The roles every notes route accepts, exactly like /v1/projects. Reading a
#: note, replacing it, and approving or rejecting a suggestion all need one of
#: these: the ``notes`` role a session's own helper token resolves to is not in
#: this set, so no coding chat ever writes a note or approves a suggestion.
NOTE_ROLES = {"chat", "actions"}
#: The one route a session may reach: proposing. The installed
#: fleet-note-suggest helper's token resolves to the ``notes`` role, which
#: appears here and nowhere else -- a session suggests a note, a person decides.
NOTE_PROPOSE_ROLES = NOTE_ROLES | {"notes"}


def notes_state(handler):
    """The state whose notes these are, and the home they live under."""
    state = handler.server.state
    return state, state.store.home


def note_scope(groups):
    """The scope named in the url path, percent-decoded."""
    return urllib.parse.unquote(str(groups[0]))


def note_project_names(state):
    """Every registered project's name, for the scope listing."""
    try:
        projects = state.store.list_projects()
    except StoreError:
        return []
    names = []
    for project in projects:
        name = project.get("name") if isinstance(project, dict) else None
        if isinstance(name, str) and name.strip():
            names.append(name)
    return names


@route("GET", "/v1/notes", r"/v1/notes", NOTE_ROLES)
def list_note_scopes(handler, body, role, groups):
    """``{"scopes": [...]}``: every scope with its size and waiting count."""
    state, home = notes_state(handler)
    handler._reply(200, {"scopes": fleet_notes.list_scopes(
        home, projects=note_project_names(state),
        cockpit_projects_dir=state.projects_root)})


@route("GET", "/v1/notes/suggestions", r"/v1/notes/suggestions", NOTE_ROLES)
def list_note_suggestions(handler, body, role, groups):
    """``{"suggestions": [...]}``; ``?scope=`` and ``?status=`` filter it.

    ``status`` defaults to ``pending``, the suggestions a person still has to
    decide on.
    """
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    scope = (query.get("scope") or [None])[0]
    status = (query.get("status") or ["pending"])[0] or "pending"
    _, home = notes_state(handler)
    handler._reply(200, {"suggestions": fleet_notes.list_suggestions(
        home, scope=scope, status=status)})


@route("POST", "/v1/notes/suggestions/{id}/approve",
       r"/v1/notes/suggestions/([^/]+)/approve", NOTE_ROLES)
def approve_note_suggestion(handler, body, role, groups):
    """Apply one pending suggestion to its note: the note's new content too.

    An id no suggestion carries is a 404; one already approved or rejected is a
    409, so a double tap changes nothing.
    """
    state, home = notes_state(handler)
    suggestion_id = urllib.parse.unquote(str(groups[0]))
    try:
        suggestion, content = fleet_notes.approve_suggestion(
            home, suggestion_id, cockpit_projects_dir=state.projects_root)
    except KeyError:
        raise HttpError(404, "unknown suggestion")
    except ValueError as error:
        raise HttpError(409, str(error))
    handler._reply(200, {"suggestion": suggestion, "content": content})


@route("POST", "/v1/notes/suggestions/{id}/reject",
       r"/v1/notes/suggestions/([^/]+)/reject", NOTE_ROLES)
def reject_note_suggestion(handler, body, role, groups):
    """Mark one pending suggestion rejected; the note file is never touched."""
    _, home = notes_state(handler)
    suggestion_id = urllib.parse.unquote(str(groups[0]))
    try:
        suggestion = fleet_notes.reject_suggestion(home, suggestion_id)
    except KeyError:
        raise HttpError(404, "unknown suggestion")
    except ValueError as error:
        raise HttpError(409, str(error))
    handler._reply(200, {"suggestion": suggestion})


@route("POST", "/v1/notes/{scope}/suggestions",
       r"/v1/notes/([^/]+)/suggestions", NOTE_PROPOSE_ROLES)
def propose_note_suggestion(handler, body, role, groups):
    """Record a suggestion a person still has to approve (201).

    The only notes route a session's own token reaches: proposing writes no
    note and approves nothing.
    """
    error = require_keys(body or {}, {"text", "reason", "mode", "author"},
                         {"text"})
    if error:
        raise HttpError(400, error)
    text = body["text"]
    if not isinstance(text, str):
        raise HttpError(400, "text must be a string")
    reason = body.get("reason", "")
    mode = body.get("mode", "append")
    author = body.get("author", "")
    for key, value in (("reason", reason), ("mode", mode), ("author", author)):
        if not isinstance(value, str):
            raise HttpError(400, "%s must be a string" % key)
    _, home = notes_state(handler)
    scope = fleet_notes.validate_scope(note_scope(groups))
    suggestion = fleet_notes.propose_suggestion(
        home, scope, text, reason=reason, mode=mode, author=author)
    handler._reply(201, {"suggestion": suggestion})


@route("GET", "/v1/notes/{scope}", r"/v1/notes/([^/]+)", NOTE_ROLES)
def get_notes(handler, body, role, groups):
    """One scope's notes, their pending suggestions, and the scope itself.

    A project with no note yet is seeded from its own ``NOTES.md`` on this
    first read, so a project's existing notes are never lost.
    """
    state, home = notes_state(handler)
    scope = fleet_notes.validate_scope(note_scope(groups))
    handler._reply(200, {
        "scope": scope,
        "content": fleet_notes.read_notes(
            home, scope, cockpit_projects_dir=state.projects_root),
        "suggestions": fleet_notes.list_suggestions(home, scope=scope,
                                                    status="pending"),
    })


@route("PUT", "/v1/notes/{scope}", r"/v1/notes/([^/]+)", NOTE_ROLES)
def put_notes(handler, body, role, groups):
    """Replace one scope's notes with ``{"content": "..."}``."""
    error = require_keys(body or {}, {"content"}, {"content"})
    if error:
        raise HttpError(400, error)
    content = body["content"]
    if not isinstance(content, str):
        raise HttpError(400, "content must be a string")
    _, home = notes_state(handler)
    scope = fleet_notes.validate_scope(note_scope(groups))
    written = fleet_notes.write_notes(home, scope, content)
    handler._reply(200, {"scope": scope, "content": written})


@route("POST", "/v1/projects", r"/v1/projects", {"chat", "actions"})
def create_project(handler, body, role, groups):
    error = require_keys(body, {"name", "url"}, {"name", "url"})
    if error:
        raise HttpError(400, error)
    name = body["name"]
    if not isinstance(name, str):
        raise HttpError(400, "name must be a string")
    try:
        validate_project_name(name)
    except ValueError as error:
        raise HttpError(400, str(error))
    if name in RESERVED_PROJECT_NAMES:
        raise HttpError(400, "project name %r is reserved" % name)
    urls = parse_project_urls(body["url"])
    state = handler.server.state
    if not urls:
        project, created = add_local_project(state, name)
        registered, warning = False, None
    else:
        project, created, registered, warning = add_remote_project(state, name, urls)
    view = project_view(state, project)
    if created:
        view["registered"] = registered
        if warning:
            view["warning"] = warning
        reply = {"project": view}
        if warning:
            reply["warning"] = warning
        handler._reply(201, reply)
    else:
        if registered is not None and urls:
            # A repeat add of a remote project: ``registered`` is True when the
            # queue holds every one of its repositories (rows it already held
            # count), and False when the queue was unreachable. A local project
            # has nothing to register and keeps its old answer.
            view["registered"] = bool(registered)
        handler._reply(200, {"project": view})


@route("POST", "/v1/projects/{name}/repos", r"/v1/projects/([^/]+)/repos",
       {"chat", "actions"})
def add_project_repo(handler, body, role, groups):
    """``{"url"}``: clone one more repository into an existing project.

    The repository is registered on the queue under its own name and bound to
    the project; the project answers with its full repository list.
    """
    error = require_keys(body, {"url"}, {"url"})
    if error:
        raise HttpError(400, error)
    name = groups[0]
    try:
        validate_project_name(name)
    except ValueError as error:
        raise HttpError(404, str(error))
    urls = parse_project_urls(body["url"])
    if len(urls) != 1:
        raise HttpError(400, "url must name exactly one repository")
    state = handler.server.state
    project, repo, registered, warning = add_project_repository(state, name, urls[0])
    reply = {"project": project_view(state, project), "repo": repo,
             "registered": registered}
    if warning:
        reply["warning"] = warning
    handler._reply(201, reply)


@route("POST", "/v1/projects/{name}/repos/{repo}/remove",
       r"/v1/projects/([^/]+)/repos/([^/]+)/remove", {"chat", "actions"})
def remove_project_repo(handler, body, role, groups):
    """Unlink one repository from a project; its folder stays on disk."""
    error = require_keys(body, set(), set())
    if error:
        raise HttpError(400, error)
    name = groups[0]
    try:
        validate_project_name(name)
    except ValueError as error:
        raise HttpError(404, str(error))
    state = handler.server.state
    project = remove_project_repository(state, name, groups[1])
    handler._reply(200, {"project": project_view(state, project), "removed": True})


@route("GET", "/v1/projects/deletions", r"/v1/projects/deletions", {"chat", "actions"})
def list_project_deletions(handler, body, role, groups):
    """Return recorded project deletions and each machine's completion status."""
    state = handler.server.state
    queue = getattr(state, "queue_actions", None)
    if queue is None:
        handler._reply(200, {"deletions": []})
        return
    try:
        deletions = queue.project_deletions()
    except (QueueRejected, QueueUnreachable) as exc:
        raise HttpError(502, "could not read project deletions from queue: %s" % exc)
    handler._reply(200, {"deletions": deletions})


@route("POST", "/v1/projects/deletions/{id}/dismiss",
       r"/v1/projects/deletions/([^/]+)/dismiss", {"chat", "actions"})
def post_project_deletion_dismiss(handler, body, role, groups):
    """Dismiss a retired/offline machine or retry a local cockpit deletion error."""
    error = require_keys(body, {"machine", "action"}, {"machine"})
    if error:
        raise HttpError(400, error)
    machine = body.get("machine")
    action = body.get("action", "dismiss")
    if not isinstance(machine, str) or not isinstance(action, str):
        raise HttpError(400, "machine and action must be strings")
    result = resolve_project_deletion_machine(
        handler.server.state, urllib.parse.unquote(groups[0]), machine, action=action
    )
    handler._reply(200, result)


@route("GET", "/v1/projects/{name}/delete-preview",
       r"/v1/projects/([^/]+)/delete-preview", {"chat", "actions"})
def get_project_delete_preview(handler, body, role, groups):
    """Dry-run preview of what deleting ``name`` will remove and warn about."""
    name = urllib.parse.unquote(groups[0])
    try:
        validate_project_name(name)
    except ValueError as error:
        raise HttpError(404, str(error))
    handler._reply(200, preview_delete_project(handler.server.state, name))


@route("POST", "/v1/projects/{name}/delete",
       r"/v1/projects/([^/]+)/delete", {"chat", "actions"})
def post_project_delete(handler, body, role, groups):
    """Delete a project everywhere after confirming by exact project name."""
    error = require_keys(body, {"confirm"}, {"confirm"})
    if error:
        raise HttpError(400, error)
    confirm = body.get("confirm")
    if not isinstance(confirm, str):
        raise HttpError(400, "confirm must be a string")
    name = urllib.parse.unquote(groups[0])
    try:
        validate_project_name(name)
    except ValueError as error:
        raise HttpError(404, str(error))
    result = delete_project_everywhere(handler.server.state, name, confirm)
    handler._reply(200, result)


@route("GET", "/v1/conversations", r"/v1/conversations", {"chat", "actions"})
def list_conversations(handler, body, role, groups):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query,
                                  keep_blank_values=True)
    if set(query) - {"project"}:
        raise HttpError(400, "unknown query keys")
    project = None
    if "project" in query:
        values = query["project"]
        if len(values) != 1:
            raise HttpError(400, "project must be given at most once")
        project = values[0]
    state = handler.server.state
    model = default_model(state)
    # A fresh or upgraded cockpit always has its pinned boss conversation
    # ready: this is idempotent, so a repeated GET never duplicates it. It is
    # created on the boss role's own model, so the header never claims the
    # server's fallback default while the settings name something else.
    boss = boss_role(state)
    ensure_boss_conversation(state.store, boss["model"] or model, boss["provider"])
    conversations = [conversation_view(c, model, active_ai(state, c))
                     for c in state.store.list_conversations(project)]
    handler._reply(200, {"conversations": conversations})


@route("POST", "/v1/conversations", r"/v1/conversations", {"chat", "actions"})
def create_conversation(handler, body, role, groups):
    error = require_keys(body, {"project", "message", "pinned", "async"},
                         {"project", "message"})
    if error:
        raise HttpError(400, error)
    project_name = body["project"]
    message = body["message"]
    pinned = body.get("pinned", False)
    if not isinstance(project_name, str):
        raise HttpError(400, "project must be a string")
    if message is not None and not isinstance(message, str):
        raise HttpError(400, "message must be a string or null")
    if isinstance(message, str) and len(message) > MAX_MESSAGE_CHARS:
        raise HttpError(400, "message is too long")
    if not isinstance(pinned, bool):
        raise HttpError(400, "pinned must be a boolean")
    wants_async = _wants_async(handler, body)
    state = handler.server.state
    if (callable(getattr(state, "is_deleting_project", None))
            and state.is_deleting_project(project_name)):
        raise HttpError(409, "project is being deleted")
    try:
        state.store.get_project(project_name)
    except UnknownProject:
        raise HttpError(404, "unknown project")
    role = boss_role(state, project_name)
    conversation = state.store.create_conversation(project_name, str(uuid4()),
                                                   model=role["model"],
                                                   provider=role["provider"])
    if pinned:
        # At most one pinned conversation: pinning this one unpins the rest.
        conversation = state.store.pin_conversation(conversation["id"])
    if message and wants_async:
        # 202 straight away: the first turn runs in its own thread (a long
        # first message must not sit on the client's HTTP timeout) and the
        # chat screen opens onto the live "thinking... (step N)" line.
        try:
            conversation, turn = start_async_turn(state, conversation["id"], message)
        except (ProviderUnavailableError, VibeFailure, HttpError):
            state.store.delete_conversation(conversation["id"])
            raise
        handler._reply(202, {"pending": True, "reply": None, "turn": turn,
                             "conversation": conversation_view(
                                 conversation, default_model(state),
                                 active_ai(state, conversation))})
        return
    lock = state.conversation_lock(conversation["id"])
    with lock:
        reply = None
        if message:
            try:
                reply = run_turn(state, conversation, message)
            except (ProviderUnavailableError, VibeFailure, HttpError):
                state.store.delete_conversation(conversation["id"])
                raise
        updated = state.store.get_conversation(conversation["id"])
    handler._reply(201, {"conversation": conversation_view(
        updated, default_model(state), active_ai(state, updated)), "reply": reply})


def _wants_async(handler, body):
    """True when the caller asked for a non-blocking turn: ``"async": true``
    in the body or ``?async=1`` (the TUI uses the body form)."""
    value = body.get("async", False)
    if not isinstance(value, bool):
        raise HttpError(400, "async must be a boolean")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query,
                                  keep_blank_values=True)
    if set(query) - {"async"}:
        raise HttpError(400, "unknown query keys")
    if "async" in query:
        values = query["async"]
        if len(values) != 1:
            raise HttpError(400, "async must be given at most once")
        flag = values[0].strip().casefold()
        if flag not in ("1", "0", "true", "false", "yes", "no"):
            raise HttpError(400, "async must be 1 or 0")
        value = value or flag in ("1", "true", "yes")
    return bool(value)


#: How many messages' ``client_id``s one conversation remembers once accepted
#: or queued, so a client whose connection dropped *after* the cockpit took the
#: message can retry it without it ever running twice. Bounded, and kept with
#: the conversation's own queue/job state, so it survives a restart.
MAX_RECENT_CLIENT_IDS = 50


def _request_client_id(body):
    """The optional idempotency key a client sends with a direct chat turn."""
    client_id = body.get("client_id", "")
    if client_id is None:
        return ""
    if not isinstance(client_id, str):
        raise HttpError(400, "client_id must be a string")
    return client_id.strip()[:64]


#: Serialises every read-modify-write of a conversation's
#: ``recent_client_ids``: claiming an id for a turn, the enqueue that must
#: honour an existing claim, and giving a claim back when the turn was refused.
#: The store's own lock makes each single write atomic, not the check-then-add,
#: so without this shared guard the two could drop each other's id.
_CLIENT_ID_GUARD = threading.RLock()


def _recent_client_ids(state, conversation_id):
    """The ``client_id``s this conversation has already accepted."""
    store = getattr(state, "store", None)
    getter = getattr(store, "get_job_state", None)
    if not callable(getter):
        return []
    try:
        job = getter(conversation_id)
    except Exception:
        return []
    recent = job.get("recent_client_ids") if isinstance(job, dict) else None
    if not isinstance(recent, list):
        return []
    return [cid for cid in recent if isinstance(cid, str) and cid]


def _write_recent_client_ids(state, conversation_id, recent):
    """Persist one conversation's accepted ``client_id``s, bounded."""
    store = getattr(state, "store", None)
    updater = getattr(store, "update_job_state", None)
    if not callable(updater):
        return False
    try:
        updater(conversation_id,
                recent_client_ids=list(recent)[-MAX_RECENT_CLIENT_IDS:])
    except Exception:
        return False
    return True


def reserve_turn_client_id(state, conversation_id, client_id):
    """Claim ``client_id`` for a message this server is about to accept.

    The claim is written *before* the turn starts, not after it finishes: a
    client whose connection dropped cannot tell an accepted turn whose answer
    got lost from a refused one, so its retry -- a second POST, or the /queue
    fallback -- lands while the first turn is still running. Claiming first is
    what makes that retry a duplicate instead of a second run. The claim lives
    in the conversation's own persisted job state, beside its queue, so both
    paths and a restarted server see it.

    Returns False when the id was already claimed; True otherwise, including
    for a client that sent no id at all (nothing to claim, never refused).
    """
    if not client_id:
        return True
    with _CLIENT_ID_GUARD:
        recent = _recent_client_ids(state, conversation_id)
        if client_id in recent:
            return False
        # A job state that cannot be written must not refuse the message: the
        # turn itself fails on that store anyway.
        _write_recent_client_ids(
            state, conversation_id,
            [cid for cid in recent if cid != client_id] + [client_id])
        return True


def release_turn_client_id(state, conversation_id, client_id):
    """Give a claim back: the turn was refused, so nothing ran.

    Without this a message refused for a busy conversation, a full queue or a
    fleet update in progress would stay remembered as accepted, and the retry
    -- the only way it ever runs -- would be answered as a duplicate.
    """
    if not client_id:
        return False
    with _CLIENT_ID_GUARD:
        recent = _recent_client_ids(state, conversation_id)
        if client_id not in recent:
            return False
        return _write_recent_client_ids(
            state, conversation_id, [cid for cid in recent if cid != client_id])


def _reply_duplicate_turn(handler, state, conversation_id, wants_async):
    """Answer a retried ``client_id`` from the state that already exists.

    Nothing runs twice: the caller gets the conversation as it stands, plus the
    live turn when one is still going, so a retrying client attaches to the
    turn it already started instead of starting a second one.
    """
    conversation = state.store.get_conversation(conversation_id)
    doc = {"duplicate": True,
           "turn": state.active_turns.view(conversation_id),
           "conversation": conversation_view(conversation,
                                             default_model(state),
                                             active_ai(state, conversation))}
    if wants_async:
        doc["pending"] = True
        handler._reply(202, doc)
        return
    doc["message"] = None
    handler._reply(200, doc)


@route("POST", "/v1/conversations/{id}/messages", r"/v1/conversations/([^/]+)/messages",
       {"chat", "actions"})
def post_message(handler, body, role, groups):
    error = require_keys(body, {"text", "async", "client_id"}, {"text"})
    if error:
        raise HttpError(400, error)
    text = body["text"]
    if not isinstance(text, str):
        raise HttpError(400, "text must be a string")
    if len(text) > MAX_MESSAGE_CHARS:
        raise HttpError(400, "text is too long")
    wants_async = _wants_async(handler, body)
    state = handler.server.state
    conversation_id = groups[0]
    client_id = _request_client_id(body)
    # Claim the message's id before anything runs, so a retry that lands while
    # this very turn is still going -- the dropped connection -- is recognised
    # as a duplicate instead of starting the message a second time.
    if not reserve_turn_client_id(state, conversation_id, client_id):
        # The client lost the connection after the turn was accepted and is
        # retrying (or re-queueing) the very same message: never run it twice.
        _reply_duplicate_turn(handler, state, conversation_id, wants_async)
        return
    if wants_async:
        # 202 straight away: the turn runs in its own thread and the client
        # polls GET /v1/conversations/{id} for the live turn and the reply.
        try:
            conversation, turn = start_async_turn(state, conversation_id, text)
        except BaseException:
            # Refused, so nothing ran: the claim goes back and a retry of this
            # same message may still be the one that runs it.
            release_turn_client_id(state, conversation_id, client_id)
            raise
        try:
            messages = state.store.read_messages(conversation_id)
        except Exception:
            # A transcript that cannot be read is the GET path's business: the
            # turn still started, so usage falls back to the record.
            messages = []
        handler._reply(202, {"pending": True, "turn": turn,
                             "conversation": conversation_view(
                                 conversation, default_model(state),
                                 active_ai(state, conversation)),
                             # The transcript goes too, so the session's own
                             # latest input tokens answer for a provider whose
                             # turns the server cannot read off $VIBE_HOME.
                             "usage": conversation_usage(state, conversation,
                                                         messages)})
        return
    lock = state.conversation_lock(conversation_id)
    if not lock.acquire(blocking=False):
        # Refused: no turn will run, so the claim must not keep a retry from
        # ever running the message.
        release_turn_client_id(state, conversation_id, client_id)
        raise HttpError(409, "busy",
                        payload={"turn": state.active_turns.view(conversation_id)})
    try:
        conversation = state.store.get_conversation(conversation_id)
        if (callable(getattr(state, "is_deleting_project", None))
                and state.is_deleting_project(conversation.get("project"))):
            raise HttpError(409, "project is being deleted")
        if hasattr(state.store, "reset_job_state"):
            try:
                task_state = conversation_worker_task_state(
                    state, conversation_id, tracked_only=True)
                if task_state.get("queue_unreachable"):
                    keep = list(state.store.get_job_state(conversation_id).get("tracked_tasks") or [])
                else:
                    keep = list(task_state["in_flight"])
                state.store.reset_job_state(conversation_id, keep_tasks=keep)
            except Exception:
                pass
        message = run_turn(state, conversation, text)
        updated = state.store.get_conversation(conversation_id)
        try:
            messages = state.store.read_messages(conversation_id)
        except Exception:
            # A transcript that cannot be read is the GET path's business: the
            # answer just went through, so usage falls back to the record.
            messages = []
    except BaseException:
        # The turn did not answer: the message never ran here, so its claim
        # goes back and the caller may still send it.
        release_turn_client_id(state, conversation_id, client_id)
        raise
    finally:
        lock.release()
    # A synchronous reply is a reply like any other: ping the phone when that
    # conversation is not on anybody's screen.
    announce_chat_reply(state, conversation_id, message)
    handler._reply(200, {"message": message, "conversation": conversation_view(
        updated, default_model(state), active_ai(state, updated)),
        # The answered turn's own usage, so a client that never re-reads the
        # conversation still paints the strip from the server's figures.
        "usage": conversation_usage(state, updated, messages)})


@route("GET", "/v1/conversations/{id}", r"/v1/conversations/([^/]+)", {"chat", "actions"})
def get_conversation(handler, body, role, groups):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(
        getattr(handler, "path", "") or "").query, keep_blank_values=True)
    if set(query) - {"limit", "before"}:
        raise HttpError(400, "unknown query keys")
    limit = None
    if "limit" in query:
        values = query["limit"]
        if len(values) != 1:
            raise HttpError(400, "limit must be given at most once")
        try:
            limit = int(values[0])
        except (TypeError, ValueError):
            raise HttpError(400, "limit must be a positive integer")
        if limit < 1:
            raise HttpError(400, "limit must be a positive integer")
    before = None
    if "before" in query:
        values = query["before"]
        if len(values) != 1:
            raise HttpError(400, "before must be given at most once")
        try:
            before = int(values[0])
        except (TypeError, ValueError):
            raise HttpError(400, "before must be a non-negative integer")
        if before < 0:
            raise HttpError(400, "before must be a non-negative integer")
    state = handler.server.state
    # The live turn is read FIRST, and deliberately: a turn leaves the board
    # only after the reply, the usage counters and the session it produced are
    # all in the store (see ChatEngine.run and _async_turn), so a ``turn`` of
    # None proves the store already holds the finished answer. Reading the turn
    # last would let a turn finish while the queue reads below are in flight,
    # and answer stale pre-reply messages and a stale ``session_tokens`` with
    # turn=None -- exactly the poll that paints the pre-reply screen, stops
    # polling and goes idle without ever showing the reply.
    turn = state.active_turns.view(groups[0])
    conversation = state.store.get_conversation(groups[0])
    # Drain any tasks submitted mid-turn so the Agents box and tasks line see
    # newly queued jobs immediately while the chat is still working.
    conversation = sync_conversation_tasks(state, conversation)
    all_messages = state.store.read_messages(groups[0])
    total_messages = len(all_messages)
    if limit is not None or before is not None:
        end = total_messages if before is None else min(total_messages, before)
        start = 0 if limit is None else max(0, end - limit)
        messages = all_messages[start:end]
    else:
        start = 0
        messages = all_messages
    # The boss's pending plain-words card, or None. It lives on the server, so
    # leaving the chat screen and coming back shows the same card. A
    # coding-only conversation is never shown one: it has no admin powers, so
    # a stray entry for it could only be a bug.
    confirm = (state.confirms.pending(groups[0])
               if conversation.get("pinned") else None)
    # One queue read per recorded task serves both the task line and the
    # agents panel below.
    docs = conversation_task_docs(state, conversation)
    ai = active_ai(state, conversation)
    queued_messages = (state.store.list_queued_messages(groups[0])
                       if hasattr(state.store, "list_queued_messages") else [])
    updating = fleet_updating(state)
    # The runners an activation that stood down for a busy one waits for: the
    # chat says "waiting for worker1" instead of a vague "working".
    waiting_for = activation_waiting_for(state)
    dispatcher = getattr(state, "queue_dispatcher", None)
    job_state = (dispatcher.job_status_view(groups[0], docs=docs)
                 if dispatcher is not None else {
                     "waiting_tasks": [], "needs_continue": False,
                     "continue_reason": "", "stuck_paused": False,
                     "stuck_reason": "", "updating": updating,
                     "activation_waiting_for": waiting_for,
                     "busy": bool(turn or confirm),
                 })
    handler._reply(200, {"conversation": conversation_view(
                             conversation, default_model(state), ai),
                         "messages": messages,
                         "messages_total": total_messages,
                         "messages_offset": start,
                         "has_older_messages": start > 0,
                         # The usage strip's numbers, resolved here so a remote
                         # client (Mac, Termux) needs no $VIBE_HOME of its own:
                         # the conversation's spend, the current session's real
                         # context against the active model's real window, and
                         # each provider's remaining quota when one exists.
                         "usage": conversation_usage(state, conversation,
                                                     all_messages, ai),
                         "tasks": conversation_tasks(state, conversation,
                                                     docs=docs),
                         # Who is working on this conversation right now: its
                         # own turn (and any subagent), plus the queued tasks
                         # and worker/critic attempts it submitted.
                         "agents": conversation_agents(state, conversation,
                                                       docs=docs),
                         "turn": turn,
                         "confirm": confirm,
                         "queued_messages": queued_messages,
                         "job_state": job_state,
                         "updating": updating,
                         "activation_waiting_for": waiting_for})


@route("POST", "/v1/conversations/{id}/queue",
       r"/v1/conversations/([^/]+)/queue", {"chat", "actions"})
def post_queue_message(handler, body, role, groups):
    """Append (or prepend) a queued message on worker1 for this conversation."""
    error = require_keys(body, {"text", "front", "client_id"}, {"text"})
    if error:
        raise HttpError(400, error)
    text = body["text"]
    front = body.get("front", False)
    client_id = body.get("client_id", "")
    if not isinstance(text, str):
        raise HttpError(400, "text must be a string")
    if not isinstance(front, bool):
        raise HttpError(400, "front must be a boolean")
    if client_id is not None and not isinstance(client_id, str):
        raise HttpError(400, "client_id must be a string")
    if len(text) > MAX_MESSAGE_CHARS:
        raise HttpError(400, "text is too long")
    state = handler.server.state
    cid = groups[0]
    try:
        conversation = state.store.get_conversation(cid)
    except UnknownConversation:
        raise HttpError(404, "unknown conversation")
    if (callable(getattr(state, "is_deleting_project", None))
            and state.is_deleting_project(conversation.get("project"))):
        raise HttpError(409, "project is being deleted")
    try:
        # Under the same guard as a turn's claim: an id is either already
        # accepted (so this enqueue is the duplicate it is) or it is queued,
        # and neither side can drop the other's id on the way through.
        with _CLIENT_ID_GUARD:
            item, queued = state.store.enqueue_message(
                cid, text, front=front, client_id=str(client_id or ""))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    dispatcher = getattr(state, "queue_dispatcher", None)
    started = False
    if not item.get("duplicate"):
        conv_lock = (dispatcher._conv_lock(cid)
                     if dispatcher is not None else threading.RLock())
        step_in_started = False
        with conv_lock:
            job = (state.store.get_job_state(cid)
                   if hasattr(state.store, "get_job_state") else {})
            now = _state_now(state)
            resume_at = float(job.get("resume_at") or 0.0)
            if (not job.get("turn_in_progress")
                    and state.active_turns.get(cid) is None
                    and state.confirms.pending(cid) is None
                    and not fleet_updating(state)
                    and resume_at > now):
                # Human step-in during a quota or daily-cap pause ALWAYS wins:
                # clear resume_at (via reset_job_state inside start_async_turn)
                # and start the human's turn immediately without re-pausing.
                try:
                    start_async_turn(state, cid, item["text"])
                    step_in_started = True
                except HttpError:
                    step_in_started = False
                if step_in_started:
                    try:
                        state.store.cancel_queued_message(cid, item["id"])
                    except Exception:
                        pass
                    started = True
                    queued = state.store.list_queued_messages(cid)
        if not step_in_started and dispatcher is not None:
            outcome = dispatcher.maybe_dispatch(cid)
            started = outcome == "dispatched"
            if started:
                queued = state.store.list_queued_messages(cid)
    handler._reply(201, {
        "item": item,
        "queued_messages": queued,
        "started": started,
        "turn": state.active_turns.view(cid) if started else None,
        "updating": fleet_updating(state),
        "activation_waiting_for": activation_waiting_for(state),
    })


@route("PUT", "/v1/conversations/{id}/queue/{item_id}",
       r"/v1/conversations/([^/]+)/queue/([^/]+)", {"chat", "actions"})
def put_queue_message(handler, body, role, groups):
    """Edit one queued message's text and/or pause its dispatch while editing."""
    error = require_keys(body, {"text", "editing"})
    if error:
        raise HttpError(400, error)
    if "text" not in body and "editing" not in body:
        raise HttpError(400, "text or editing is required")
    text = body.get("text")
    editing = body.get("editing")
    if text is not None:
        if not isinstance(text, str):
            raise HttpError(400, "text must be a string")
        if len(text) > MAX_MESSAGE_CHARS:
            raise HttpError(400, "text is too long")
    if editing is not None and not isinstance(editing, bool):
        raise HttpError(400, "editing must be a boolean")
    state = handler.server.state
    cid, item_id = groups[0], groups[1]
    dispatcher = getattr(state, "queue_dispatcher", None)
    conv_lock = (dispatcher._conv_lock(cid)
                 if dispatcher is not None else threading.RLock())
    with conv_lock:
        try:
            item, queued, found = state.store.edit_queued_message(
                cid, item_id, text=text, editing=editing)
        except UnknownConversation:
            raise HttpError(404, "unknown conversation")
        if not found:
            raise HttpError(404, "queued message not found")
        if dispatcher is not None and not (item and item.get("editing")):
            if dispatcher.maybe_dispatch(cid) == "dispatched":
                queued = state.store.list_queued_messages(cid)
    handler._reply(200, {"item": item, "queued_messages": queued,
                         "updating": fleet_updating(state),
                         "activation_waiting_for": activation_waiting_for(state)})


@route("POST", "/v1/conversations/{id}/queue/{item_id}/cancel",
       r"/v1/conversations/([^/]+)/queue/([^/]+)/cancel", {"chat", "actions"})
def post_cancel_queue_message(handler, body, role, groups):
    """Remove one queued message from worker1."""
    error = require_keys(body, set())
    if error:
        raise HttpError(400, error)
    state = handler.server.state
    cid, item_id = groups[0], groups[1]
    dispatcher = getattr(state, "queue_dispatcher", None)
    conv_lock = (dispatcher._conv_lock(cid)
                 if dispatcher is not None else threading.RLock())
    with conv_lock:
        try:
            removed, queued = state.store.cancel_queued_message(cid, item_id)
        except UnknownConversation:
            raise HttpError(404, "unknown conversation")
        if removed is None:
            raise HttpError(404, "queued message not found")
        if dispatcher is not None:
            if dispatcher.maybe_dispatch(cid) == "dispatched":
                queued = state.store.list_queued_messages(cid)
    handler._reply(200, {"removed": removed, "queued_messages": queued,
                         "updating": fleet_updating(state),
                         "activation_waiting_for": activation_waiting_for(state)})


@route("GET", "/v1/conversations/{id}/agents/{agent}/log",
       r"/v1/conversations/([^/]+)/agents/([^/]+)/log", {"chat", "actions"})
def conversation_agent_log(handler, body, role, groups):
    """One agent's live log: the turn's own bounded ring, or the queue's log
    of the task a worker/critic attempt belongs to.

    The agent id is checked against this conversation's own agents first, so a
    conversation can never read another one's work: an id it does not own is a
    404 with a generic body, never a hint about whose id it was.
    """
    state = handler.server.state
    conversation = state.store.get_conversation(groups[0])
    conversation = sync_conversation_tasks(state, conversation)
    agent_id = urllib.parse.unquote(groups[1])
    handler._reply(200, agent_log_view(state, conversation, agent_id))


# -- the boss conversation's admin side --------------------------------------
#
# Only the pinned conversation has admin powers. The installed fleet-admin
# helper authenticates with its per-conversation token (role "admin", digest
# only); the TUI resolves the card with the ordinary chat token. Every route
# below re-checks pinned=True and answers 403 for a coding-only conversation,
# so a second pinned row (an old store, a hand-edited file) can never inherit
# the powers by accident.


def _admin_conversation(handler):
    """The pinned conversation of an admin request, or 403/404."""
    conversation_id = getattr(handler, "_admin_conversation", None)
    if not conversation_id:
        raise HttpError(403, "admin is only available in the boss conversation")
    state = handler.server.state
    conversation = state.store.get_conversation(conversation_id)
    if not conversation.get("pinned"):
        raise HttpError(403, "admin is only available in the boss conversation")
    return conversation


@route("POST", "/v1/conversations/{id}/stop", r"/v1/conversations/([^/]+)/stop",
       {"chat", "actions"})
def stop_conversation(handler, body, role, groups):
    """Stop the turn this conversation runs, cleanly.

    ``{"stopped": true, "turn": null}`` once the turn is asked to end: the
    engine stops between steps (killing the run it is waiting on), stores what
    the boss had said and frees the conversation for the next message. A chat
    that is idle is not an error -- ``stopped`` is simply false, so a screen
    can call this calmly.
    """
    error = require_keys(body, set(), set())
    if error:
        raise HttpError(400, error)
    state = handler.server.state
    conversation_id = groups[0]
    state.store.get_conversation(conversation_id)
    stopped = state.request_stop(conversation_id)
    if not stopped and state.active_turns.get(conversation_id) is not None:
        # A turn that predates this server's own signal cannot be asked to
        # stop: end it on the board, so the screen does not wait forever.
        state.active_turns.finish(conversation_id, status="stopped")
        stopped = True
    handler._reply(200, {"stopped": bool(stopped),
                         "turn": state.active_turns.view(conversation_id)})


@route("POST", "/v1/viewing", r"/v1/viewing", {"chat", "actions"})
def post_viewing(handler, body, role, groups):
    """Report which conversation a TUI is looking at right now.

    ``{"conversation": id}`` means that chat is on screen (so a finished reply
    is not worth a phone alert); ``{"conversation": id, "watching": false}``
    means it no longer is. Presence only decides whether to ping: it is never
    an authorization, and an unknown id is accepted as-is because a
    conversation can be created between the report and the reply.
    """
    error = require_keys(body, {"conversation", "watching"}, {"conversation"})
    if error:
        raise HttpError(400, error)
    value = body["conversation"]
    if value is not None and not isinstance(value, str):
        raise HttpError(400, "conversation must be a string or null")
    watching = body.get("watching", True)
    if not isinstance(watching, bool):
        raise HttpError(400, "watching must be a boolean")
    state = handler.server.state
    if value and watching:
        state.viewers.note(value)
    elif value:
        state.viewers.clear(value)
    handler._reply(200, {"ok": True, "watching": bool(value and watching),
                         "viewing": state.viewers.snapshot()})


@route("POST", "/v1/conversations/{id}/confirm", r"/v1/conversations/([^/]+)/confirm",
       {"chat", "actions"})
def conversation_confirm(handler, body, role, groups):
    error = require_keys(body, {"confirm_id", "decision"}, {"confirm_id", "decision"})
    if error:
        raise HttpError(400, error)
    confirm_id = body["confirm_id"]
    decision = body["decision"]
    if not isinstance(confirm_id, str):
        raise HttpError(400, "confirm_id must be a string")
    if not isinstance(decision, str):
        raise HttpError(400, "decision must be a string")
    state = handler.server.state
    conversation = state.store.get_conversation(groups[0])
    if not conversation.get("pinned"):
        raise HttpError(403, "admin is only available in the boss conversation")
    try:
        entry = state.confirms.resolve(conversation["id"], confirm_id, decision)
    except AdminError as error:
        raise HttpError(error.status, error.message)
    if decision == "approve" and state.admin_executor is not None:
        # The human's y is the whole gate: the approved action starts here, on
        # its own thread, so it runs whether or not anybody ever polls the
        # card. The claim inside makes a second starter a no-op.
        _start_admin_execution(state, conversation["id"], confirm_id)
    handler._reply(200, {"ok": True, "status": entry["status"],
                         "confirm": state.confirms.pending(conversation["id"])})


def _finish_admin(state, conversation_id, confirm_id, status, output=None,
                  error=None):
    """Record an executed card's outcome; a card already pruned is fine."""
    try:
        state.confirms.finish(conversation_id, confirm_id, status, output, error)
    except AdminError:
        pass


def _execute_approved_admin(state, conversation_id, confirm_id):
    """Claim one approved card and run it -- exactly once, whoever asked.

    The claim is the single gate: the approval route starts this on its own
    thread the moment the human answers, and a poll of the same card finds it
    already claimed and only reads its state. Two starters, one execution.
    """
    try:
        entry, mine = state.confirms.claim(conversation_id, confirm_id)
    except AdminError:
        return
    if not mine:
        return
    try:
        output = state.admin_executor.run_risky(entry["kind"], entry["details"])
    except AdminError as error:
        _finish_admin(state, conversation_id, confirm_id, "failed", None,
                      error.message)
    except Exception:
        sys.stderr.write("cockpit_server: admin action failed\n")
        sys.stderr.flush()
        _finish_admin(state, conversation_id, confirm_id, "failed", None,
                      "internal error")
    else:
        _finish_admin(state, conversation_id, confirm_id, "done", output)


def _start_admin_execution(state, conversation_id, confirm_id):
    """Run an approved card in the background, off the request's own thread.

    A long action (an activation restarts three machines) must never be one
    long HTTP request: the answer goes out at once and the card's state is
    what the helper reads.
    """
    if state.admin_executor is None:
        return None
    thread = threading.Thread(target=_execute_approved_admin,
                              args=(state, conversation_id, confirm_id),
                              name="fleet-admin-%s" % str(confirm_id)[:8],
                              daemon=True)
    thread.start()
    return thread


@route("POST", "/v1/admin/run", r"/v1/admin/run", {"admin"})
def admin_run(handler, body, role, groups):
    error = require_keys(body, {"action", "detail"}, {"action"})
    if error:
        raise HttpError(400, error)
    action = body["action"]
    if not isinstance(action, str):
        raise HttpError(400, "action must be a string")
    conversation = _admin_conversation(handler)
    state = handler.server.state
    if state.admin_executor is None:
        raise HttpError(502, "admin actions are not configured")
    try:
        # The server's --cockpit-host, as the executor took it: the admin rules
        # that name a host (restart) follow the machine the cockpit runs on, and
        # so does the card's own sentence.
        local_host = getattr(state.admin_executor, "local_host", "vivobook")
        kind, detail = check_action(
            action, body.get("detail"), local_host=local_host)
        if kind == "safe":
            output = state.admin_executor.run_safe(action, detail)
            handler._reply(200, {"ok": True, "status": "done",
                                 "output": output})
            return
        summary = plain_summary(action, detail, local_host=local_host)
        if kind == "risky" and is_auto_approved(
                action, detail, conversation=conversation,
                ops=getattr(state.admin_executor, "ops", None)):
            # The pinned boss conversation, agent-orchestrator, and one of
            # apply/push/activate on main: policy is the whole answer, so the
            # card is born approved and the action starts now. `check_action`
            # already ran above, so every hard rule still applies first.
            confirm = state.confirms.prepare_auto(conversation["id"], action,
                                                  summary, detail)
            _start_admin_execution(state, conversation["id"], confirm["id"])
            handler._reply(202, {"ok": False, "status": "approved",
                                 "auto_approved": True, "confirm": confirm})
            return
        confirm = state.confirms.prepare(conversation["id"], action, summary, detail)
    except AdminError as error:
        raise HttpError(error.status, error.message)
    handler._reply(202, {"ok": False, "status": "pending", "confirm": confirm})


@route("GET", "/v1/admin/pending/{id}", r"/v1/admin/pending/([^/]+)", {"admin"})
def admin_pending(handler, body, role, groups):
    conversation = _admin_conversation(handler)
    state = handler.server.state
    if state.admin_executor is None:
        raise HttpError(502, "admin actions are not configured")
    try:
        status = state.confirms.status(conversation["id"], groups[0])
    except AdminError as error:
        raise HttpError(error.status, error.message)
    if status["status"] == "approved":
        # An approved card nobody has claimed yet (the approver's own thread is
        # a moment behind, or the card was approved by an older server): the
        # action starts here, on its own thread, and this request only reads
        # the card. Nothing is executed twice: the claim is single-use.
        _start_admin_execution(state, conversation["id"], groups[0])
        try:
            status = state.confirms.status(conversation["id"], groups[0])
        except AdminError as error:
            raise HttpError(error.status, error.message)
    handler._reply(200, {"confirm": status["id"], "status": status["status"],
                         "summary": status["summary"],
                         "output": status.get("output"),
                         "error": status.get("error")})


# -- task actions: prepare / confirm / abort / log ---------------------------
#
# A prepare NEVER touches the queue: it only records (task_id, action, note)
# in the pending store and answers with a random single-use id. Only a
# confirm that matches a fresh prepare executes, and it runs through the
# server-held queue tokens (never a token from the request).


def _route_task_id(handler, groups):
    task_id = groups[0]
    if not _TASK_ID.fullmatch(task_id):
        raise HttpError(404, "unknown task")
    return task_id


@route("POST", "/v1/tasks/{id}/action", r"/v1/tasks/([^/]+)/action", {"chat", "actions"})
def task_action(handler, body, role, groups):
    error = require_keys(body, {"action", "note"}, {"action"})
    if error:
        raise HttpError(400, error)
    task_id = _route_task_id(handler, groups)
    action = body["action"]
    note = body.get("note")
    if not isinstance(action, str) or action not in ACTIONS:
        raise HttpError(400, "unknown action")
    if action == "note-requeue":
        if not isinstance(note, str):
            raise HttpError(400, "note must be a string for note-requeue")
        if not 1 <= len(note) <= MAX_NOTE_CHARS:
            raise HttpError(400, "note must be 1..%d characters" % MAX_NOTE_CHARS)
    elif note is not None:
        raise HttpError(400, "note must be absent or null for this action")
    state = handler.server.state
    pending_id, expires_in = state.pending.prepare(task_id, action, note, kind="task")
    handler._reply(201, {
        "pending": pending_id,
        "expires_in": expires_in,
        "summary": action_summary(action, task_id, note),
    })


@route("POST", "/v1/tasks/{id}/confirm", r"/v1/tasks/([^/]+)/confirm", {"chat", "actions"})
def task_confirm(handler, body, role, groups):
    error = require_keys(body, {"pending"}, {"pending"})
    if error:
        raise HttpError(400, error)
    task_id = _route_task_id(handler, groups)
    pending = body["pending"]
    if not isinstance(pending, str):
        raise HttpError(400, "pending must be a string")
    state = handler.server.state
    entry = state.pending.take(pending, task_id, kind="task")
    if entry is None:
        # Generic body: never echo the id.
        raise HttpError(409, "unknown or expired pending action")
    result = execute_task_action(state, task_id, entry["action"], entry["note"])
    handler._reply(200, {"ok": True, "action": entry["action"], "task_id": task_id,
                         "result": result})


@route("POST", "/v1/tasks/{id}/abort", r"/v1/tasks/([^/]+)/abort", {"chat", "actions"})
def task_abort(handler, body, role, groups):
    error = require_keys(body, {"pending"}, {"pending"})
    if error:
        raise HttpError(400, error)
    task_id = _route_task_id(handler, groups)
    pending = body["pending"]
    if not isinstance(pending, str):
        raise HttpError(400, "pending must be a string")
    state = handler.server.state
    if not state.pending.abort(pending, task_id, kind="task"):
        raise HttpError(409, "unknown or expired pending action")
    handler._reply(200, {"ok": True})


@route("GET", "/v1/tasks/{id}/log", r"/v1/tasks/([^/]+)/log", {"chat", "actions"})
def task_log(handler, body, role, groups):
    task_id = _route_task_id(handler, groups)
    state = handler.server.state
    if state.queue_actions is None:
        raise HttpError(502, "the queue is not configured")
    try:
        text, truncated = state.queue_actions.task_log(task_id)
    except QueueRejected as error:
        if error.status == 404:
            raise HttpError(404, "unknown task")
        raise HttpError(502, "the queue rejected the log request")
    except QueueUnreachable:
        raise HttpError(502, "the queue is unreachable")
    handler._reply(200, {"log": text, "truncated": truncated})


# -- machine actions: the same prepare / confirm / abort handshake ------------
#
# POST /v1/machines/{runner}/action prepares only (zero queue calls, exactly
# like a task prepare); POST .../confirm is the only request that executes,
# and it runs through the server-held actions token against the queue's typed
# POST /v1/actions. The pending id is recorded as kind="machine" in the same
# PendingStore the task actions use, keyed by (kind, runner, action), so a
# machine pending can never be confirmed as a task pending with the same id
# (and vice versa) even though both share the allowed charset. A runner the
# queue does not know is a 404 on confirm and never reaches the pause/resume
# queue call.


def _route_runner(handler, groups):
    runner = groups[0]
    if not _RUNNER_NAME.fullmatch(runner):
        raise HttpError(404, "unknown machine")
    return runner


@route("GET", "/v1/machines", r"/v1/machines", {"chat", "actions", "admin"})
def list_machines(handler, body, role, groups):
    state = handler.server.state
    if state.queue_actions is None:
        raise HttpError(502, "the queue is not configured")
    try:
        runners = state.queue_actions.list_runners()
    except QueueRejected:
        raise HttpError(502, "the queue rejected the runner list")
    except QueueUnreachable:
        raise HttpError(502, "the queue is unreachable")
    handler._reply(200, {"machines": [machine_view(r) for r in runners]})


@route("POST", "/v1/machines/{runner}/action", r"/v1/machines/([^/]+)/action",
       {"chat", "actions"})
def machine_action(handler, body, role, groups):
    error = require_keys(body, {"action"}, {"action"})
    if error:
        raise HttpError(400, error)
    runner = _route_runner(handler, groups)
    action = body["action"]
    if not isinstance(action, str) or action not in MACHINE_ACTIONS:
        raise HttpError(400, "unknown action")
    state = handler.server.state
    pending_id, expires_in = state.pending.prepare(runner, action, None, kind="machine")
    handler._reply(201, {
        "pending": pending_id,
        "expires_in": expires_in,
        "summary": machine_summary(action, runner),
    })


@route("POST", "/v1/machines/{runner}/confirm", r"/v1/machines/([^/]+)/confirm",
       {"chat", "actions"})
def machine_confirm(handler, body, role, groups):
    error = require_keys(body, {"pending"}, {"pending"})
    if error:
        raise HttpError(400, error)
    runner = _route_runner(handler, groups)
    pending = body["pending"]
    if not isinstance(pending, str):
        raise HttpError(400, "pending must be a string")
    state = handler.server.state
    entry = state.pending.take(pending, runner, kind="machine")
    if entry is None:
        # Generic body: never echo the id.
        raise HttpError(409, "unknown or expired pending action")
    result = execute_machine_action(state, runner, entry["action"])
    handler._reply(200, {"ok": True, "action": entry["action"], "runner": runner,
                         "paused": result["paused"], "changed": result["changed"]})


@route("POST", "/v1/machines/{runner}/abort", r"/v1/machines/([^/]+)/abort",
       {"chat", "actions"})
def machine_abort(handler, body, role, groups):
    error = require_keys(body, {"pending"}, {"pending"})
    if error:
        raise HttpError(400, error)
    runner = _route_runner(handler, groups)
    pending = body["pending"]
    if not isinstance(pending, str):
        raise HttpError(400, "pending must be a string")
    state = handler.server.state
    if not state.pending.abort(pending, runner, kind="machine"):
        raise HttpError(409, "unknown or expired pending action")
    handler._reply(200, {"ok": True})


# -- HTTP plumbing (same discipline as queue_server.py) ---------------------


class _DeadlineRFile:
    """rfile wrapper enforcing a per-request read deadline."""

    def __init__(self, rfile, sock, client_timeout, deadline):
        self._rfile = rfile
        self._sock = sock
        self._client_timeout = client_timeout
        self._deadline = deadline
        self._pending = b""

    def reset(self, deadline):
        """Start a fresh deadline: a kept-alive connection serves many
        requests and each one gets the full --request-deadline."""
        self._deadline = deadline

    def close(self):
        try:
            self._rfile.close()
        except OSError:
            pass

    def fileno(self):
        return self._rfile.fileno()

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


class CockpitHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, state, token_entries, client_timeout,
                 request_deadline, boss_watch_interval=0.0):
        self.state = state
        self.token_entries = token_entries
        self.client_timeout = client_timeout
        self.request_deadline = request_deadline
        # The autonomous boss watcher is off unless the caller opts in with a
        # positive interval: a server built directly (a test, an embedder)
        # never spawns a thread and never polls the queue by itself. The CLI
        # passes --boss-watch-interval (60 s), so the real service runs it.
        self.boss_watch_interval = max(0.0, float(boss_watch_interval or 0.0))
        super().__init__(address, handler)
        watcher = getattr(state, "boss_auto", None)
        if watcher is not None and self.boss_watch_interval > 0:
            watcher.interval = self.boss_watch_interval
            watcher.start()
        dispatcher = getattr(state, "queue_dispatcher", None)
        if dispatcher is not None and self.boss_watch_interval > 0:
            dispatcher.interval = min(QUEUE_DISPATCH_INTERVAL,
                                      max(1.0, self.boss_watch_interval))
            dispatcher.start()

    def server_close(self):
        super().server_close()
        # The polling threads are this server's: closing the server stops them.
        watcher = getattr(getattr(self, "state", None), "boss_auto", None)
        if watcher is not None:
            try:
                watcher.stop()
            except Exception:
                pass
        dispatcher = getattr(getattr(self, "state", None), "queue_dispatcher", None)
        if dispatcher is not None:
            try:
                dispatcher.stop()
            except Exception:
                pass

    def handle_error(self, request, client_address):
        # Tracebacks can contain request data (paths, headers); never print them.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cockpit_server/1.0"
    _pattern = "-"

    def setup(self):
        self.timeout = self.server.client_timeout
        self._admin_conversation = None
        super().setup()
        self.rfile = _DeadlineRFile(
            self.rfile, self.connection, self.server.client_timeout,
            time.monotonic() + self.server.request_deadline,
        )

    def handle_one_request(self):
        # A kept-alive connection serves many requests: each one gets the full
        # deadline, counted from when its request line starts arriving.
        self.rfile.reset(time.monotonic() + self.server.request_deadline)
        super().handle_one_request()

    # -- plumbing -----------------------------------------------------------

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
        self.send_response(status)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)
        self._log(status)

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

    # -- request entry points -----------------------------------------------

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def __getattr__(self, name):
        # Any method other than GET/POST lands here instead of the default 501.
        if name.startswith("do_"):
            return self._other_method
        raise AttributeError(name)

    def _other_method(self):
        try:
            self._dispatch_other()
        except socket.timeout:
            self.close_connection = True
        except Exception:
            self._safe_reply(500, {"error": "internal error"})

    def _dispatch_other(self):
        # Authenticate first: no/unknown token is 401, any valid token is 405.
        path = self.path.split("?", 1)[0]
        route = match_route(self.command, path)
        self._pattern = route[0] if route else "-"
        role = self._auth()
        self._discard_body()
        if role is None:
            self._reply(401, {"error": "unauthorized"})
            return
        self._reply(405, {"error": "method not allowed"},
                    headers={"Allow": "GET, POST, PUT"})

    def _handle(self):
        try:
            self._dispatch()
        except socket.timeout:
            # Stalled client: drop the connection without a response or log.
            self.close_connection = True
        except HttpError as error:
            payload = {"error": error.message}
            payload.update(error.payload or {})
            self._safe_reply(error.status, payload)
        except ChatError as error:
            self._safe_reply(error.status, {"error": error.message})
        except VibeFailure as error:
            # A vibe turn that failed: 500, as it always was. (VibeFailure is a
            # ProviderUnavailableError -- that is what makes the engine fall
            # back -- so this clause must come first.) The raw tail goes to the
            # server log only, never to the client.
            if error.raw:
                sys.stderr.write("cockpit_server: vibe turn failed: %s\n"
                                 % redact.sanitize_line(error.raw))
                sys.stderr.flush()
            self._safe_reply(500, {"error": error.message})
        except ProviderUnavailableError as error:
            # A provider that cannot serve the turn at all, with the engine's
            # fallback already spent (an agy outage, say): 503 says the
            # provider is down, not that the server broke. The raw tail stays
            # in the server log.
            if error.raw:
                sys.stderr.write("cockpit_server: %s unavailable\n" % error.provider)
                sys.stderr.flush()
            self._safe_reply(503, {"error": error.message,
                                   "provider": error.provider})
        except UnknownConversation:
            self._safe_reply(404, {"error": "unknown conversation"})
        except UnknownProject:
            self._safe_reply(404, {"error": "unknown project"})
        except ProjectConflict:
            self._safe_reply(409, {"error": "project conflict"})
        except ActionFailed as error:
            # Generic error; the result JSON records what did happen.
            self._safe_reply(502, {"error": "queue action failed",
                                   "result": error.result})
        except (CorruptState, StoreError):
            self._safe_reply(500, {"error": "internal error"})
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
        if self.command not in ("POST", "PUT"):
            self._discard_body()
        path = self.path.split("?", 1)[0]
        route = match_route(self.command, path)
        self._pattern = route[0] if route else "-"

        role = self._auth()
        if role is None:
            self._discard_body()
            self._reply(401, {"error": "unauthorized"})
            return
        if route is None:
            self._discard_body()
            allowed = methods_for(path)
            if allowed:
                self._reply(405, {"error": "method not allowed"},
                            headers={"Allow": ", ".join(allowed)})
                return
            self._reply(404, {"error": "not found"})
            return
        pattern, roles, fn, groups = route
        if role not in roles:
            self._discard_body()
            self._reply(403, {"error": "forbidden"})
            return

        body = None
        if self.command in ("POST", "PUT"):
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

        fn(self, body, role, groups)

    def _auth(self):
        # A kept-alive connection serves several requests: never let one
        # request's admin identity leak into the next.
        self._admin_conversation = None
        header = self.headers.get("Authorization")
        if header is None:
            return None
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        try:
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            return None
        role = lookup_token(self.server.token_entries, digest)
        if role is not None:
            return role
        # The per-conversation admin token the installed fleet-admin helper
        # presents. It is compared by digest and only ever resolves to the one
        # pinned conversation it was minted for; the raw value is never stored.
        state = getattr(self.server, "state", None)
        admins = getattr(state, "admins", None)
        if admins is not None:
            conversation_id = admins.conversation_for(digest)
            if conversation_id is not None:
                self._admin_conversation = conversation_id
                return "admin"
        # The per-conversation notes token the installed fleet-note-suggest
        # helper presents: it resolves to the ``notes`` role, which reaches the
        # one propose route and nothing else -- never a read, a write, an
        # approval or any chat, actions or admin route.
        notes = getattr(state, "note_tokens", None)
        if notes is not None and notes.owner_for(digest) is not None:
            return "notes"
        return None


# -- CLI ---------------------------------------------------------------------


def build_parser():
    """The CLI parser, on its own so its defaults can be asserted directly."""
    parser = argparse.ArgumentParser(
        description="Cockpit server: projects and vibe conversations over HTTP")
    parser.add_argument("--host", required=True, action="append", metavar="ADDRESS",
                        help="address to bind, repeatable (e.g. the Tailscale IP and "
                             "127.0.0.1); every entry must be explicit, never a wildcard")
    parser.add_argument("--port", type=int, default=8788, help="TCP port to listen on")
    parser.add_argument("--home", default="~/.fleet-cockpit",
                        help="state directory (created 0700, files 0600)")
    parser.add_argument("--tokens", default=None,
                        help='bearer token digests, {"chat": [...], "actions": [...]}; '
                             'default <home>/tokens.json, must be 0600-ish')
    parser.add_argument("--queue", default=None,
                        help="base URL of the shared queue, e.g. http://queue:8787; "
                             "remote projects are registered there on add")
    parser.add_argument("--queue-submit-token", default=None,
                        help="token file used to register projects on the queue; when "
                             "unset/unusable, registration is skipped with a warning")
    parser.add_argument("--queue-actions-token", default=None,
                        help="actions token file for the queue; task actions "
                             "(cancel/requeue/log) go through this token, never a "
                             "request token, and it is never logged")
    parser.add_argument("--pending-ttl", type=float, default=120.0,
                        help="seconds a prepared (pending) task action stays "
                             "confirmable; must be positive (default 120)")
    parser.add_argument("--confirm-ttl", type=float, default=DEFAULT_CONFIRM_TTL,
                        help="seconds the boss conversation's plain-words y/n "
                             "card stays answerable; must be positive "
                             "(default %d)" % int(DEFAULT_CONFIRM_TTL))
    parser.add_argument("--notify-url-file", default=None,
                        help="0600 file holding the ntfy url a confirm card's "
                             "phone alert is published to; $FLEET_NOTIFY_URL "
                             "wins when it is set, the default is "
                             "~/.fleet-notify.url, and an unset or unusable "
                             "ntfy means no alert -- never a failed card")
    parser.add_argument("--admin-repo-root", default=DEFAULT_ADMIN_REPO_ROOT,
                        help="the local checkout the admin actions apply to and "
                             "push from; a directory that holds it "
                             "(~/fleet-run) works too (default %s)"
                             % DEFAULT_ADMIN_REPO_ROOT)
    parser.add_argument("--admin-base-sha", default="",
                        help="the commit the privacy scan and the author checks "
                             "compare against (default the pushed commit's "
                             "parent)")
    parser.add_argument("--privacy-scan", default="",
                        help="privacy_scan.sh path the push action must run "
                             "first; unset means every push is refused")
    parser.add_argument("--cockpit-host", default="vivobook",
                        choices=list(COCKPIT_HOSTS), dest="cockpit_host",
                        help="the machine this cockpit runs on: its own tree, "
                             "queue, runner and push rendezvous are handled "
                             "locally instead of over ssh (default vivobook)")
    parser.add_argument("--admin-timeout", type=float, default=600.0,
                        help="seconds one admin command may run (default 600)")
    parser.add_argument("--admin-dry-run", action="store_true",
                        help="run no admin command at all: report what would "
                             "have run (diagnostics and tests)")
    parser.add_argument("--vibe-home", default="~/.vibe-cockpit",
                        help="VIBE_HOME passed to every vibe subprocess (deploy-side config)")
    parser.add_argument("--vibe-cmd", default="vibe",
                        help="vibe command as an argv prefix, e.g. 'vibe' or "
                             "'python3 /path/to/vibe'")
    parser.add_argument("--model", default="mistral-large-4",
                        help="model alias pinned on every new conversation session "
                             "when the AI settings name none")
    parser.add_argument("--agy-cmd", default="agy",
                        help="agy (Antigravity) command as an argv prefix, for the "
                             "boss role when it runs on the agy provider")
    parser.add_argument("--claude-cmd", default="claude",
                        help="claude (Claude Code) command as an argv prefix, for "
                             "a project's read-only planner boss")
    parser.add_argument("--ai-home", default="",
                        help="directory holding ai_settings.json and the optional "
                             "ai_catalog.json (default: --home)")
    parser.add_argument("--projects-root", default="~/cockpit-projects",
                        help="directory project repositories are cloned/initialized into")
    parser.add_argument("--runner-projects", default=None,
                        help='runner projects file {"projects": [{"name", "path"}]}; '
                             'seeded into projects.json on first start and appended to '
                             'for every new local project')
    parser.add_argument("--allowed-remotes", default=None,
                        help='allowed remote prefixes {"prefixes": ["https://host/org/"]}; '
                             'no remote clone happens outside this list')
    parser.add_argument("--git-identity", default=DEFAULT_GIT_IDENTITY,
                        help="'Name <email>' used for the initial commit of local projects")
    parser.add_argument("--fork-owner", default="",
                        help="your GitHub account: every cloned repository gets "
                             "origin = your fork and upstream = the original "
                             "repository; unset keeps origin on the clone's url")
    # The per-message turn/token/second limits are gone: a user message may
    # take as many subprocess runs as it needs until the single hidden runaway
    # guard trips. These three flags are still accepted so an existing unit
    # file keeps starting the server unchanged; their values are superseded by
    # the guard (see --runaway-tokens/--runaway-seconds).
    parser.add_argument("--max-turns", type=int, default=6,
                        help="legacy, accepted and superseded: per-message turn "
                             "limits are gone (see --runaway-tokens)")
    parser.add_argument("--max-tokens", type=int, default=60000,
                        help="legacy, accepted and superseded (see "
                             "--runaway-tokens)")
    parser.add_argument("--time-limit", type=int, default=180,
                        help="legacy, accepted and superseded (see "
                             "--runaway-seconds)")
    parser.add_argument("--runaway-tokens", type=int, default=None,
                        help="pin the one hidden per-message guard: stop a single "
                             "user message after this many NEW tokens (uncached "
                             "input + output). Default: scaled from the answering "
                             "model's context window (4 x the window, never below "
                             "2000000, never above 16000000)")
    parser.add_argument("--runaway-seconds", type=float,
                        default=DEFAULT_RUNAWAY_SECONDS,
                        help="the one hidden per-message guard: stop after this "
                             "many seconds of wall clock in a single user "
                             "message (default 1800)")
    parser.add_argument("--rollover-tokens", type=int, default=None,
                        help="start a fresh vibe session (summary carried over) "
                             "once the current session has spent this many "
                             "tokens (default: 70%% of the model's context "
                             "window, never below 140000)")
    parser.add_argument("--turn-timeout", type=float, default=3600.0,
                        help="seconds before the cockpit kills a vibe turn's "
                             "process group (default 3600)")
    parser.add_argument("--client-timeout", type=float, default=30.0,
                        help="seconds a client may stall while sending its request")
    parser.add_argument("--request-deadline", type=float, default=60.0,
                        help="total seconds from accepting a connection to the end of "
                             "reading its request, on top of the per-read timeout")
    parser.add_argument("--boss-watch-interval", type=float, default=60.0,
                        help="seconds between the autonomous boss watcher's queue "
                             "polls; the watcher starts one boss turn when a task "
                             "moves into ready/rejected/escalated. 0 (or a negative "
                             "value) turns it off entirely (default 60)")
    parser.add_argument("--boss-daily-cap", type=int, default=BOSS_AUTO_DEFAULT_CAP,
                        help="how many auto boss turns one day may start before the "
                             "watcher stands down until tomorrow (default %d)"
                             % BOSS_AUTO_DEFAULT_CAP)
    return parser


def make_code_reviewer(state, run_cmd=None):
    """Build the live cross-model code reviewer closure wired into ChatEngine."""
    def _review(repo, before_head, writer_role, project, extra_writers=None):
        critic = state.role_for("critic", project)
        catalog = state.ai_catalog() if hasattr(state, "ai_catalog") else None
        return fleet_cockpit_chat.cross_model_review_diff(
            repo=repo, before_baseline=before_head,
            writer_role=writer_role, critic_role=critic,
            run_cmd=run_cmd, catalog=catalog,
            extra_writers=extra_writers,
        )
    return _review


def make_commit_reviewer(state, run_cmd=None):
    """Build the live cross-model commit reviewer closure wired into AdminExecutor."""
    def _review_commit(repo, sha="HEAD", base=None, project="agent-orchestrator",
                       extra_writers=None):
        boss_role = state.role_for("boss", project)
        worker_role = state.role_for("worker", project)
        critic = state.role_for("critic", project)
        catalog = state.ai_catalog() if hasattr(state, "ai_catalog") else None

        def _fmt(role):
            return "/".join(
                p for p in (str((role or {}).get("provider") or "").strip(),
                            str((role or {}).get("model") or "").strip()) if p
            )

        known = [w for w in (extra_writers or ()) if isinstance(w, str) and w.strip()]
        # If real writer(s) were recorded on the commit/tree (from apply or
        # chat), always exclude them; also exclude the current boss and worker
        # roles when no prior writer was recorded so neither can self-approve.
        excluded = list(known)
        boss_label = _fmt(boss_role)
        worker_label = _fmt(worker_role)
        if not excluded:
            for lbl in (boss_label, worker_label):
                if lbl and lbl not in excluded:
                    excluded.append(lbl)
        elif boss_label and boss_label not in excluded:
            excluded.append(boss_label)
        primary_writer = ({"provider": "", "model": excluded[0]}
                          if known else boss_role)
        res = fleet_cockpit_chat.cross_model_review_commit(
            repo=repo, sha=sha, base=base,
            writer_role=primary_writer, critic_role=critic,
            catalog=catalog, run_cmd=run_cmd,
            extra_writers=excluded,
        )
        res["writers"] = excluded
        res["writer"] = ", ".join(excluded)
        return res
    return _review_commit


def main(argv=None):
    # Before anything else: a dumpable server hands its own environment to every
    # chat subprocess it spawns, through /proc/<pid>/environ.
    _harden_process_procfs()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.client_timeout <= 0:
        fail("--client-timeout must be positive")
    if args.request_deadline <= 0:
        fail("--request-deadline must be positive")
    if args.turn_timeout <= 0:
        fail("--turn-timeout must be positive")
    if args.pending_ttl <= 0:
        fail("--pending-ttl must be positive")
    if args.confirm_ttl <= 0:
        fail("--confirm-ttl must be positive")
    if args.admin_timeout <= 0:
        fail("--admin-timeout must be positive")
    if args.boss_daily_cap < 1:
        fail("--boss-daily-cap must be positive")
    try:
        chat_config = ChatConfig(runaway_tokens=args.runaway_tokens,
                                 runaway_seconds=args.runaway_seconds,
                                 rollover_tokens=args.rollover_tokens)
    except ValueError as error:
        fail(str(error))
    hosts = resolve_bind_hosts(args.host)

    home = os.path.abspath(os.path.expanduser(args.home))
    tokens_path = args.tokens or os.path.join(home, "tokens.json")
    token_entries = load_tokens(tokens_path)
    git_identity = parse_git_identity(args.git_identity)

    os.makedirs(home, mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)
    store = CockpitStore(home)
    if args.runner_projects:
        seeded = store.seed_from_runner_file(args.runner_projects)
        if seeded:
            sys.stderr.write("cockpit_server: seeded %d project(s) from %s\n"
                             % (seeded, args.runner_projects))
            sys.stderr.flush()
    # Where ai_settings.json (and the optional ai_catalog.json overlay) live:
    # read here too, because the pinned boss is created on the model its role
    # names, not on a hard-coded one.
    ai_home = os.path.abspath(os.path.expanduser(args.ai_home or home))
    startup_catalog = fleet_ai_config.load_catalog(ai_home)
    startup_boss = fleet_ai_config.resolve_role(
        fleet_ai_config.load_settings(ai_home, startup_catalog), "boss",
        catalog=startup_catalog)
    # No pinned conversation yet (a fresh cockpit, or one upgraded from a
    # version that did not create it): make the boss -- title "boss", in the
    # first project of the sidebar, on the boss role's model (pinned on its
    # session at the first turn). Idempotent: never a second one.
    boss = ensure_boss_conversation(store, startup_boss["model"],
                                   startup_boss["provider"])
    if boss is not None:
        sys.stderr.write("cockpit_server: pinned boss conversation %s in project %s\n"
                         % (boss["id"], boss["project"]))
        sys.stderr.flush()
    turns_dir = os.path.join(home, "turns")
    os.makedirs(turns_dir, mode=0o700, exist_ok=True)
    os.chmod(turns_dir, 0o700)
    projects_root = os.path.abspath(os.path.expanduser(args.projects_root))
    os.makedirs(projects_root, mode=0o700, exist_ok=True)
    os.chmod(projects_root, 0o700)

    prefixes = load_allowed_remotes(args.allowed_remotes)
    queue = None
    submit_token = load_queue_token(args.queue_submit_token)
    if args.queue and submit_token:
        queue = QueueRegistrar(args.queue, submit_token)
    elif args.queue:
        sys.stderr.write("cockpit_server: --queue given but no usable --queue-submit-token; "
                         "project registration is skipped\n")
        sys.stderr.flush()
    queue_actions_token = load_queue_token(args.queue_actions_token)
    queue_actions = None
    if args.queue and queue_actions_token:
        queue_actions = QueueActions(args.queue, queue_actions_token, submit_token)
    elif args.queue:
        sys.stderr.write("cockpit_server: --queue given but no usable "
                         "--queue-actions-token; task actions answer 502\n")
        sys.stderr.flush()

    vibe_home = os.path.abspath(os.path.expanduser(args.vibe_home))
    if not os.path.isdir(vibe_home):
        sys.stderr.write("cockpit_server: VIBE_HOME %s does not exist; the first turn will "
                         "fail until it is configured\n" % vibe_home)
        sys.stderr.flush()
    # The guarded submit helper lives inside the session's VIBE_HOME; the
    # turn environment puts its bin dir on PATH and names the queue, the
    # submit token file (never the token itself), the project list and the
    # spool. Without a queue + submit token there is nothing to submit with.
    submit_env = {}
    # The admin wiring is boss-only, so it starts from an environment that
    # carries none of it: a FLEET_ADMIN_* variable in the operator's own shell
    # must never leak into a coding-only session.
    turn_environ = {key: value for key, value in os.environ.items()
                    if not key.startswith("FLEET_ADMIN_")}
    # Nor an inherited admin helper directory: only the pinned boss's own turn
    # puts one back on PATH.
    if "PATH" in turn_environ:
        turn_environ["PATH"] = path_without_admin_bin(turn_environ["PATH"])
    submit_bin = ""
    if os.path.isdir(vibe_home):
        helper = install_fleet_submit(vibe_home)
        if helper is not None:
            bin_dir = os.path.dirname(helper)
            submit_bin = bin_dir
            turn_environ["PATH"] = bin_dir + os.pathsep + turn_environ.get("PATH", "")
        # The guarded notes helper sits beside fleet-submit, in the same bin
        # directory the turn's PATH already names: a session proposes a note
        # through it and never writes a notes file.
        install_fleet_note_suggest(vibe_home)
    if args.queue and submit_token and args.queue_submit_token:
        submit_env["FLEET_QUEUE_URL"] = str(args.queue)
        submit_env["FLEET_QUEUE_SUBMIT_TOKEN_FILE"] = os.path.abspath(
            os.path.expanduser(args.queue_submit_token))
        submit_env["FLEET_COCKPIT_PROJECTS"] = store.projects_path
        submit_env["FLEET_COCKPIT_SPOOL"] = os.path.join(home, SUBMIT_SPOOL_NAME)
    # The legacy per-message limits are accepted but no longer passed to vibe:
    # the subprocess gets the guard numbers as its chunk limits, and the chat
    # engine continues the message silently when a chunk ends.
    sys.stderr.write("cockpit_server: per-message limits are gone; the hidden "
                     "guard is %s new tokens (uncached input + output) / %ds per "
                     "message (rollover %s)\n"
                     % ("pinned at %d" % chat_config.runaway_tokens
                        if chat_config.runaway_tokens is not None
                        else "scaled with the model's context window",
                        int(chat_config.runaway_seconds),
                        "at %d tokens per session" % chat_config.rollover_tokens
                        if chat_config.rollover_tokens is not None
                        else "scaled with the model's context window"))
    sys.stderr.flush()
    # The boss conversation's admin side. The helper lives in its own 0700
    # directory (never beside fleet-submit), the token map is in memory only,
    # and the url the helper calls is this machine's loopback: a session runs
    # on this host, so nothing admin-shaped ever leaves it.
    admin_tokens = AdminTokens()
    admin_bin = None
    if os.path.isdir(vibe_home):
        admin_bin = install_fleet_admin(vibe_home)
    admin_executor = AdminExecutor(
        ops=None, dry_run=args.admin_dry_run,
        privacy_scan=os.path.abspath(os.path.expanduser(args.privacy_scan))
        if args.privacy_scan else "",
        repo_root=os.path.abspath(os.path.expanduser(args.admin_repo_root)),
        base_sha=args.admin_base_sha, home=operator_home(),
        timeout=args.admin_timeout,
        # The machine this cockpit runs on: its own tree, queue, runner and
        # push rendezvous are local, every other host is reached over ssh.
        local_host=args.cockpit_host,
        queue_url=str(args.queue or ""),
        queue_token_file=(os.path.abspath(os.path.expanduser(
            args.queue_actions_token)) if args.queue_actions_token else ""),
        # The rollback's phone alert, named by file only: the url and the token
        # are read at the moment of the alert, never copied into a script.
        notify_url_file=str(args.notify_url_file or ""))
    if not admin_executor.privacy_scan:
        sys.stderr.write("cockpit_server: --privacy-scan is unset; every admin "
                         "push is refused until it is configured\n")
        sys.stderr.flush()
    # Swappable AI. The catalog says which provider/model/effort each role is
    # on; a settings change is read per turn, so the very next message already
    # uses it. Both factories hand the runner the same submit wiring and the
    # same boss-only admin environment, so the agent keeps its powers whichever
    # CLI answers. The catalog is read through the state (which merges the
    # on-disk overlay) rather than closed over the startup snapshot, so a
    # hand-edited ai_catalog.json applies to the next turn too.
    catalog = startup_catalog
    live_state = {}

    def current_catalog():
        """The catalog in force now: the state's, or the startup one."""
        state = live_state.get("state")
        return state.ai_catalog() if state is not None else startup_catalog
    # fleet-submit reads the same live settings to pin each task's worker and
    # critic: the file to read, and the directory the reader lives in (the
    # session's PATH never carries this checkout).
    submit_env["FLEET_AI_SETTINGS"] = os.path.join(ai_home,
                                                  fleet_ai_config.SETTINGS_NAME)
    submit_env["FLEET_AI_MODULE"] = os.path.dirname(
        os.path.abspath(fleet_ai_config.__file__))
    agy_sessions = AgySessions(os.path.join(ai_home, AGY_SESSIONS_NAME))
    claude_sessions = ClaudeSessions(os.path.join(ai_home, CLAUDE_SESSIONS_NAME))
    # A Claude project conversation is a read-only planner: its child gets the
    # operator's own environment -- their own Anthropic login included, nothing
    # invented, no API key forced in -- minus the cockpit's admin and submit
    # wiring, and with the fleet-submit and admin-helper directories dropped
    # from PATH. It is never handed a FLEET_ADMIN_*/FLEET_SUBMIT_* variable:
    # those belong to the boss conversation alone.
    claude_environ = {key: value for key, value in turn_environ.items()
                      if not key.startswith(("FLEET_ADMIN_", "FLEET_SUBMIT_"))}
    claude_strip_dirs = [item for item in (submit_bin, admin_bin) if item]
    # Filled in once the sockets are bound (see admin_env below): the box is
    # shared by every runner this server builds, including the per-turn ones.
    admin_box = {}

    def admin_env_now(session_id, conversation_id=None, is_boss=None):
        provider = admin_box.get("fn")
        if provider is None:
            return {}
        return provider(session_id, conversation_id, is_boss)

    def vibe_runner(provider, model, effort):
        catalog = current_catalog()
        return _SessionEnvVibe(
            args.vibe_cmd, vibe_home, model or args.model,
            VIBE_CHUNK_MAX_TURNS, chat_config.guard_tokens(),
            max(1, int(chat_config.runaway_seconds)), args.turn_timeout,
            environ=turn_environ, submit_env=submit_env,
            admin_env=admin_env_now, admin_bin=admin_bin,
            effort=(effort if fleet_ai_config.supports_effort_flag(
                catalog, provider, model) else None))

    def agy_runner(provider, model, effort):
        catalog = current_catalog()
        return _SessionEnvAgy(
            args.agy_cmd, model, effort=effort or "high",
            turn_timeout=args.turn_timeout,
            confirm_allowance=args.confirm_ttl,
            supports_effort=fleet_ai_config.supports_effort_flag(
                catalog, provider, model),
            sessions=agy_sessions, environ=turn_environ,
            submit_env=submit_env, admin_env=admin_env_now,
            admin_bin=admin_bin)

    def claude_runner(provider, model, effort):
        """Claude Code for boss and project chats with the exact same
        submit/admin powers and guards as agy and vibe, never more."""
        catalog = current_catalog()
        return _SessionEnvClaude(
            args.claude_cmd, model or CLAUDE_DEFAULT_MODEL,
            effort=effort or CLAUDE_DEFAULT_EFFORT,
            turn_timeout=args.turn_timeout,
            supports_effort=fleet_ai_config.supports_effort_flag(
                catalog, provider, model),
            sessions=claude_sessions, environ=turn_environ,
            submit_env=submit_env, admin_env=admin_env_now,
            admin_bin=admin_bin, read_only=False, preamble="")

    def _boss_availability_probe(provider):
        import preflight as _preflight
        canon = fleet_ai_config.canonical_provider(provider)
        cmd_map = {
            "antigravity": args.agy_cmd,
            "vibe": args.vibe_cmd,
            "claude": args.claude_cmd,
        }
        auth_map = {
            "antigravity": ["agy", "usage", "--json"],
            "claude": ["claude", "auth", "status"],
        }
        raw_cmd = cmd_map.get(canon) or canon
        try:
            parts = shlex.split(raw_cmd) if isinstance(raw_cmd, str) else list(raw_cmd)
        except ValueError:
            parts = [str(raw_cmd)]
        binary = parts[0] if parts else canon
        search = os.environ.get("PATH") or ""
        local_bin = os.path.expanduser("~/.local/bin")
        if local_bin not in search.split(os.pathsep):
            search = (search + os.pathsep + local_bin) if search else local_bin
        resolved = (binary if os.path.isabs(binary) and os.access(binary, os.X_OK)
                    else shutil.which(binary, path=search))
        if not resolved:
            return {"available": False,
                    "reason": "%s is not installed on this machine" % os.path.basename(binary)}
        auth_argv = auth_map.get(canon)
        # Only run the CLI's real sign-in probe when the configured command is
        # the real binary itself (not a custom stub script like `python3 stub.py`).
        if auth_argv and len(parts) == 1 and os.path.basename(binary) == auth_argv[0]:
            check_argv = [resolved] + auth_argv[1:]
            res = _preflight.check_auth({"auth_check": check_argv})
            if isinstance(res, dict) and res.get("ok") is False:
                return {"available": False,
                        "reason": "%s is not signed in on this machine" % canon}
        return {"available": True, "reason": ""}

    # Keyed by the catalog's provider name: "antigravity" is what the catalog
    # and every runner say, "agy" is only the CLI's own name.
    runners = {fleet_ai_config.canonical_provider("vibe"): vibe_runner,
               fleet_ai_config.canonical_provider("agy"): agy_runner,
               fleet_ai_config.canonical_provider("claude"): claude_runner}
    vibe = vibe_runner("vibe", args.model, "")
    active_turns = TurnBoard(
        os.path.join(home, ACTIVE_TURNS_NAME),
        # A turn sitting on a confirm card is not stale: the card may stay
        # answerable for the whole confirm ttl, so that hour is added to the
        # window the board keeps a live turn alive for.
        stale_after=max(DEFAULT_STALE_TURN_SECONDS,
                        chat_config.runaway_seconds + args.turn_timeout
                        + args.confirm_ttl),
        # The machine this cockpit runs on, as the agents panel shows it:
        # ``--cockpit-host`` normalized to its readable name, so the kernel's
        # ``openclaw-server`` never reaches a panel.
        machine=args.cockpit_host)
    # The confirm-wait clock: while a plain-words card is pending the human is
    # thinking, so that time is taken out of the message's guard and the
    # runner does not hard-kill the turn that is waiting on the answer.
    confirm_waits = ConfirmWaits()
    # The phone alert of a prepared card: best effort, off the request thread,
    # and silent about where it went (see fleet_cockpit_admin.ConfirmPing).
    confirm_ping = confirm_notifier(url_file=args.notify_url_file or "")
    # The phone alert of a finished chat reply: the same publisher, titled for
    # a reply, and used only when the reply lands in a chat nobody is watching.
    chat_ping = chat_notifier(url_file=args.notify_url_file or "")

    state = CockpitState(store=store, vibe=vibe, projects_root=projects_root,
                         turns_dir=turns_dir, allowed_prefixes=prefixes,
                         runner_projects=args.runner_projects, queue=queue,
                         git_identity=git_identity, fork_owner=args.fork_owner,
                         queue_actions_token=queue_actions_token,
                         queue_actions=queue_actions,
                         pending=PendingStore(ttl=args.pending_ttl),
                         active_turns=active_turns,
                         chat_config=chat_config,
                         confirms=ConfirmBoard(ttl=args.confirm_ttl,
                                               waits=confirm_waits,
                                               notify=confirm_ping),
                         admins=admin_tokens, admin_executor=admin_executor,
                         ai_home=ai_home, runners=runners,
                         fallback_role=None,
                         # The vibe home every turn runs with: where the usage
                         # strip reads the current session's real context from.
                         vibe_home=vibe_home, chat_notify=chat_ping,
                         # The autonomous boss watcher, on the interval the
                         # operator asked for; the server starts the thread
                         # once its sockets are bound.
                         boss_daily_cap=args.boss_daily_cap,
                         boss_availability_probe=_boss_availability_probe)
    live_state["state"] = state
    live_code_reviewer = make_code_reviewer(state)
    live_commit_reviewer = make_commit_reviewer(state)
    code_review_store = CodeReviewStore(os.path.join(home, CODE_REVIEWS_FILE))
    state.code_reviewer = live_code_reviewer
    # Built from the state, so a turn resolves the boss role and picks its
    # runner per message (and falls back to Mistral when it must).
    state.chat = ChatEngine(store=store, vibe=vibe, turns_dir=turns_dir,
                            preamble=build_preamble,
                            plan_preamble=build_plan_preamble,
                            config=chat_config,
                            board=active_turns, waits=confirm_waits,
                            resolve=lambda project: state.role_for("boss", project),
                            runner_factory=state.runner_for,
                            fallback=state.fallback_role,
                            code_reviewer=live_code_reviewer,
                            review_store=code_review_store,
                            notes_provider=state.notes_block,
                            worker_waiting=lambda cid: conversation_has_active_worker_tasks(
                                state, cid, use_cache=True))
    admin_executor.ops = QueueAdminOps(state)
    admin_executor.configure_review(review_store=code_review_store,
                                    require_review=True,
                                    commit_reviewer=live_commit_reviewer)
    # The activation drain's own two files: the live-turn board the detached
    # helper watches before it restarts this cockpit, and the note it leaves
    # for the chats the drain refused. Both live in the operator's home, so the
    # helper (which outlives this process) reads and writes the same ones.
    activation_notices = os.path.join(home, ACTIVATION_NOTICES_NAME)
    admin_executor.configure_drain(active_turns_path=active_turns.path,
                                   notices_path=activation_notices,
                                   cockpit_pid=os.getpid())
    # The note the last activation owed: delivered once, now, and its file
    # removed so a later restart never repeats it. The note's own follow-up
    # travels out through ``owed``: it is started once the sockets are bound.
    owed = {}
    delivered = deliver_activation_notices(store, activation_notices, owed)
    if delivered:
        sys.stderr.write("cockpit_server: told %d waiting chat(s) the fleet "
                         "was updated\n" % delivered)
        sys.stderr.flush()

    # Filled in once the sockets are bound, so a --port 0 run still tells the
    # helper the port it really listens on. Until then the helper gets nothing.
    admin_url = {}

    def probe_machines():
        """(bare, authed) status of ``/v1/machines`` on this cockpit.

        The server holds token *digests*, never a chat token, so the
        authenticated half presents the boss conversation's own admin token --
        which may read the machine list and nothing more. Returns ``(0, 0)``
        when there is nothing to dial yet.
        """
        url = admin_url.get("base")
        if not url:
            return 0, 0

        def status(headers):
            request = urllib.request.Request(url + "/v1/machines",
                                             headers=headers)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(request, timeout=10) as answer:
                    return int(answer.status)
            except urllib.error.HTTPError as error:
                try:
                    error.close()
                except Exception:
                    pass
                return int(error.code)
            except (urllib.error.URLError, OSError):
                return 0

        bare = status({})
        token = ""
        try:
            conversation = store.pinned_conversation()
        except StoreError:
            conversation = None
        if conversation:
            token = admin_tokens.token_for(conversation["id"])
        authed = status({"Authorization": "Bearer " + token}) if token else 0
        return bare, authed

    def admin_env(session_id, conversation_id=None, is_boss=None):
        """The boss session's admin variables, or {} for every other one.

        The conversation and its boss flag come from the turn itself
        (``budget["conversation"]``/``budget["boss"]``), because during a
        session rollover the fresh session id is not in the store until its
        first answer lands -- a lookup would strip the admin wiring from
        exactly the turn that is rolling over. The store is still the final
        word on the *pinned* flag, so unpinning a conversation stops the token
        at the next turn. Nothing is logged.
        """
        cid = str(conversation_id or "")
        if cid:
            try:
                pinned = bool(store.get_conversation(cid).get("pinned"))
            except (StoreError, KeyError):
                return {}
        else:
            try:
                conversation = store.conversation_for_session(session_id)
            except StoreError:
                return {}
            if conversation is None:
                return {}
            cid = str(conversation.get("id") or "")
            pinned = bool(conversation.get("pinned"))
        if is_boss is False or not cid or not pinned:
            return {}
        url = admin_url.get("base")
        if not url:
            return {}
        return {
            "FLEET_ADMIN_URL": url,
            "FLEET_ADMIN_TOKEN": admin_tokens.token_for(cid),
            "FLEET_ADMIN_CONVERSATION": cid,
        }

    admin_box["fn"] = admin_env
    servers = [CockpitHTTPServer((host, args.port), Handler, state, token_entries,
                                 args.client_timeout, args.request_deadline,
                                 # The real service is what enables the
                                 # watcher; a server built anywhere else stays
                                 # off unless its caller passes an interval.
                                 boss_watch_interval=args.boss_watch_interval)
               for host in hosts]
    for server in servers:
        sys.stdout.write("listening on http://%s:%d\n"
                         % (server.server_address[0], server.server_address[1]))
    sys.stdout.flush()
    # The installed fleet-admin helper runs in a session on this machine, so it
    # reaches the cockpit over loopback: the first loopback listener when there
    # is one, else the first bound address, spelled the way it can be dialled
    # (a wildcard bind is reached over 127.0.0.1).
    loopback = next((server for server in servers
                     if str(server.server_address[0]).startswith("127.")), servers[0])
    admin_url["base"] = "http://%s:%d" % (
        dialable(loopback.server_address[0]), loopback.server_address[1])
    # The installed fleet-note-suggest helper runs in a session on this machine
    # too, so it dials the same loopback base. Its token is minted here and
    # kept in memory only: it resolves to the ``notes`` role and nothing else,
    # so every conversation can propose a note and never write one.
    submit_env["FLEET_NOTES_URL"] = admin_url["base"]
    submit_env["FLEET_NOTES_TOKEN"] = state.note_tokens.token_for(
        NOTE_HELPER_TOKEN_KEY)
    admin_executor.machines_url = admin_url["base"] + "/v1/machines"
    admin_executor.probe_machines = probe_machines
    # The first address serves the foreground; every other one gets a thread.
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    # One successful activation may have asked for a follow-up: the boss reads
    # it now, as one ordinary asynchronous turn in the conversation that asked
    # for the update, with the sockets bound and every waiting chat told.
    followup_chat = start_activation_followup(state, owed)
    if followup_chat:
        sys.stderr.write("cockpit_server: started the activation follow-up in "
                         "%s\n" % followup_chat)
        sys.stderr.flush()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
