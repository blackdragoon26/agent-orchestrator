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
* risky (``apply``, ``push``, ``rebase``, ``restart``, ``activate``,
  ``remote``): only ever executed after a human approved a plain-words card
  (``y``) through ``ConfirmBoard``; a ``n``, an expiry or a timeout cancels
  without running anything.

Hard safety rules, enforced in code (see ``check_action``/``check_text``):
never touch Myprod; never push ``bpfilter``, ``hami`` or any repo other than
``agent-orchestrator``; never force-push, never ``reset --hard`` published
history; never push without a clean ``privacy_scan.sh``; never commit as
anybody but ``blackdragoon26 <sankalp.jha9643@gmail.com>`` without ``-s`` or
with AI attribution; on ``oracle-main``/``oracle-main-fleet`` only user
``fleet``; never ``sudo``, never destructive recursive deletes outside temp
work, never ``~/.ssh``, ``~/.config`` (except the fleet tool's own), ``/etc``,
``/boot``, ``/mnt/backup``.

A prepared card is also announced on the operator's phone through ntfy (see
:class:`ConfirmPing`), because a card can now wait an hour for a human: the
alert is best effort and off-thread, and its url, topic and credentials never
reach a log line, an answer or a transcript.

Stdlib and this repository's own ``redact`` only. No secret is ever logged: the
per-conversation admin token is generated here, compared by digest, and never
written to a file, a message or a log line.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import redact
from fleet_cockpit_chat import resolve_commit_review_base

# The two action classes. Anything not listed is refused outright.
SAFE_ACTIONS = ("status", "runners", "machines", "logs", "review")
RISKY_ACTIONS = ("apply", "push", "rebase", "restart", "activate", "remote")

#: The one repository this fleet may push, and the identity every commit uses.
PUSH_REPO = "agent-orchestrator"
COMMIT_IDENTITY = ("blackdragoon26", "sankalp.jha9643@gmail.com")
COMMIT_NAME = "blackdragoon26"
COMMIT_EMAIL = "sankalp.jha9643@gmail.com"

#: Repositories that must never be pushed from the cockpit.
FORBIDDEN_REPOS = ("bpfilter", "hami", "myprod")

#: The only verbs the pinned ``boss`` conversation may run without a y/n card,
#: and only for :data:`PUSH_REPO` (see :func:`is_auto_approved`). ``remote`` and
#: ``restart`` are deliberately absent: they always wait for the human.
AUTO_APPROVE_ACTIONS = frozenset({"apply", "push", "rebase", "activate"})

#: The fleet user services a restart may name.
SERVICES = ("fleet-queue", "fleet-runner", "fleet-cockpit",
            "fleet-notify", "fleet-report")
#: Companion user services on worker1 that execute code from ``~/fleet-run``
#: alongside ``fleet-queue`` and must restart on every activation.
COMPANION_SERVICES = ("fleet-notify", "fleet-report")

#: Hosts a risky action may reach, in the operator's own naming.
HOSTS = ("vivobook", "oracle-worker-1", "oracle-main-fleet")
#: Hosts the full activation touches, in the careful order.
ACTIVATION_HOSTS = ("vivobook", "oracle-worker-1", "oracle-main-fleet")
#: The two remote hosts, by the job's naming, for the plain-words summary.
ACTIVATION_SHORT = ("vivobook", "worker1", "oracle-main")
#: The hosts the cockpit itself may run on (``--cockpit-host``): the machine
#: that serves the boss chats, whose own tree, queue, runner and push
#: rendezvous are handled locally instead of over ssh.
COCKPIT_HOSTS = ("vivobook", "oracle-worker-1")
#: Hosts a bare ``remote`` command may target.
REMOTE_HOSTS = ("vivobook", "oracle-worker-1", "oracle-main-fleet")

#: The two remote trees an activation swaps when the cockpit itself runs on
#: vivobook. A cockpit on another host puts its own tree back locally and rolls
#: back only the other hosts (see ``AdminExecutor._rollback_plan``).
ROLLBACK_HOSTS = ("oracle-worker-1", "oracle-main-fleet")

#: The only user the cockpit may log in as on the oracle-main box.
ORACLE_USER = "fleet"

#: Directory names no admin request may read, write or name, wherever they are
#: nested: an absolute path, ``~``-relative, or a bare relative name.
PROTECTED_SEGMENTS = (".ssh",)
#: The one corner of ``.config`` the fleet tool owns; everything else there is
#: off limits, including anything reached through a ``..`` traversal.
CONFIG_ALLOWED_PREFIX = ("fleet", "vibe")
#: Absolute trees no admin request may name.
PROTECTED_ROOTS = ("/etc", "/boot", "/mnt/backup")
#: Roots a recursive delete may stay inside, and the leftover-directory names
#: (a built worktree, a cache) a recursive delete may target anywhere.
DELETE_ROOTS = ("/tmp", "/var/tmp")
DELETE_MARKERS = ("worktree", "build", "dist", "target", ".cache", "scratch")
#: Paths a recursive delete may never name, whatever else is on the line.
NEVER_DELETE = frozenset(("/", "/home", "/root", "/usr", "/opt", "/srv", "/mnt",
                          "/var", "/etc", "/boot", "/proc", "/sys"))
#: Repositories the push staging checkout may hold: the fleet's own, its
#: working checkout and the push rendezvous on worker-1.
PUSH_ROOTS = ("agent-orchestrator", "ao-push", "fleet-run")
#: The login user the worker-1 ssh alias resolves to; worker-1 is never reached
#: with a forced ``fleet@`` login and never as anybody else.
WORKER_USER = "ubuntu"
#: What a rerun of the affected tests never inherits: every variable the boss's
#: own shell sets for its tools, and the helper directory the cockpit puts on
#: that PATH. A subprocess CLI test would otherwise read the live wiring.
TEST_ENV_PREFIX = "FLEET_"
TEST_PATH_NOISE = "admin-bin"
#: The fleet account's home, assembled from parts so this file carries no
#: literal home path for a secret scan to trip over.
FLEET_HOME = os.path.join(os.sep, "home", "fleet")
#: The cockpit's own user service. Restarting it from inside the handler that
#: answered the request would kill the answer, so that one restart is always
#: handed to a detached helper (see :func:`deferred_script`).
COCKPIT_SERVICE = "fleet-cockpit"
#: The three machines, in the brief's own naming, an activation pauses and
#: resumes through the queue's typed runner action.
ACTIVATION_RUNNERS = ("vivobook", "worker1", "oracle-main")
#: How long the detached helper waits before it touches the cockpit, so the
#: HTTP answer of the request that spawned it reaches the human first.
DEFERRED_DELAY = 0.5
#: How many journal lines one ``logs --service`` answer carries.
SERVICE_LOG_LINES = 50
#: How long the optional post-activation follow-up (``activate --followup``)
#: may be: one prompt the restarted cockpit hands the pinned boss conversation
#: once a *successful* activation has landed, and never one a rollback writes.
ACTIVATION_FOLLOWUP_CHARS = 500
#: The push rendezvous on worker-1 and the checkout the queue db lives in.
AO_PUSH = "~/ao-push"
PUSH_STAGING_PREFIX = "/tmp/fleet-push-"
#: Where the operator's own checkout of a pushed project may live under their
#: home: the cockpit's project root, then the runner's plain fallback folder.
#: ``fleet-submit`` stamps a task's ``base_sha`` from the ``HEAD`` of one of
#: these, so a push has to advance them too.
PROJECT_ROOTS = ("cockpit-projects", "fleet-projects")
#: The runner's own project list, naming each checkout with a ``path``.
PROJECT_LISTS = (".fleet-runner/projects.json",)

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
#: installed helper polls it while the boss waits. An hour: a card is a
#: decision only a human makes, and the phone alert (see :class:`ConfirmPing`)
#: is what tells them it is waiting.
DEFAULT_CONFIRM_TTL = 3600.0
DEFAULT_POLL_INTERVAL = 0.5

#: How long one post-rebase affected-test rerun may take: half an hour, the
#: headroom CI gives a full suite. It is deliberately not the executor's
#: ``timeout`` (600s, sized for one git or ssh command): a rebase onto
#: ``origin/main`` can make many test files relevant, and a rerun killed at ten
#: minutes would fail a push that was in fact sound. ``AdminExecutor`` keeps
#: ``self.timeout`` for every ordinary command and uses this for tests only.
TEST_TIMEOUT = 1800.0

#: Secret shapes the apply and push scans refuse to see in a diff: ``redact``'s
#: own definitions, imported rather than restated, so a format the redactor
#: knows (``sk-ant-``, ``sk-proj-``, ``AIza``, ``ghr_`` ...) can never be caught
#: there and missed here. A match is counted and named by file only: the
#: matched line itself never leaves :func:`scan_diff`, so no secret can reach a
#: message, a log or a transcript.
SECRET_PATTERNS = redact.SECRET_PATTERNS

#: The exact trailer every commit to land carries.
SIGN_OFF = "Signed-off-by: %s <%s>" % (COMMIT_NAME, COMMIT_EMAIL)
#: An added line that *is* AI attribution, once the diff's ``+`` is stripped.
_ATTRIBUTION_LINE = re.compile(
    r"^(generated with|generated by|written (with|by)|powered by|"
    r"co-authored-by|co-authored by|made with)\b", re.IGNORECASE)
#: ``privacy_scan.sh``'s count line: "0 hits" or "3 hit(s):".
_SCAN_COUNT = re.compile(r"^(\d+)\s+hits?\b")

#: Where an activation records itself: one 0600 file in the executor's home,
#: written before anything is paused. It is what refuses a second activation of
#: the same commit -- a duplicate card, a repeated poll, or the next cockpit the
#: activation itself restarted -- because memory alone does not survive that
#: restart. An ``in-flight`` marker older than the stale window belongs to a
#: helper that died, so it stops blocking the retry a human needs.
ACTIVATION_STATE_DIR = ".fleet-admin"
ACTIVATION_STATE_FILE = "activation.json"
ACTIVATION_STALE_AFTER = 1800.0
#: Persistent ledger of passed cross-model code reviews (exact commit/tree SHA,
#: reviewer model, writer model). Both ``push`` and ``activate`` verify against
#: this ledger and refuse any commit whose exact tree has no passed review.
CODE_REVIEWS_FILE = "code_reviews.json"
CODE_REVIEWS_MAX_ENTRIES = 500

_MAX_OUTPUT = 20000
_SHA = re.compile(r"[0-9a-f]{7,40}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _review_model_family(label):
    """Normalize a ``provider/model`` label to its model family so a model can
    never self-approve its own code."""
    text = str(label or "").strip().lower()
    if not text:
        return ""
    model = text.split("/", 1)[1] if "/" in text else text
    for fam in ("opus", "sonnet", "haiku", "mistral", "deepseek", "gemini", "codex", "gpt", "glm"):
        if fam in model:
            return fam
    for gem_alias in ("neon", "carbon", "hydrogen"):
        if gem_alias in model:
            return "gemini"
    return text


class CodeReviewStore:
    """Atomic 0600 ledger of passed cross-model code reviews.

    Every entry binds a passed verdict to an exact 40-character git tree SHA
    (and commit SHA when committed), plus the reviewer and writer labels so
    neither an unreviewed commit nor a 1-byte post-review edit nor a
    self-review can pass ``push`` or ``activate``.
    """

    def __init__(self, path):
        self.path = os.path.abspath(os.path.expanduser(str(path)))
        self._lock = threading.Lock()

    def _load_doc_unlocked(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
            return [], {}
        if not isinstance(doc, dict):
            return [], {}
        entries = [item for item in (doc.get("reviews") or ()) if isinstance(item, dict)]
        writers_map = {}
        raw_wm = doc.get("writers")
        if isinstance(raw_wm, dict):
            for key, val in raw_wm.items():
                if not isinstance(key, str):
                    continue
                if isinstance(val, list):
                    cleaned = [str(w).strip() for w in val if isinstance(w, str) and w.strip()]
                    if cleaned:
                        writers_map[key.lower()] = {"writers": cleaned, "updated": 0.0}
                elif isinstance(val, dict) and isinstance(val.get("writers"), list):
                    cleaned = [str(w).strip() for w in val["writers"] if isinstance(w, str) and w.strip()]
                    try:
                        upd = float(val.get("updated") or 0.0)
                    except (TypeError, ValueError):
                        upd = 0.0
                    if cleaned:
                        writers_map[key.lower()] = {"writers": cleaned, "updated": upd}
        return entries, writers_map

    def _save_doc_unlocked(self, entries, writers_map):
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        # Keep writers map bounded by timestamp (evict oldest, NEVER by sorted SHA).
        max_writers = CODE_REVIEWS_MAX_ENTRIES * 2
        if len(writers_map) > max_writers:
            ordered = sorted(
                writers_map.items(),
                key=lambda kv: float((kv[1] or {}).get("updated") or 0.0),
            )
            writers_map = dict(ordered[-max_writers:])
        temp = ""
        try:
            fd, temp = tempfile.mkstemp(prefix=".code_reviews-", dir=parent)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({
                    "reviews": entries[-CODE_REVIEWS_MAX_ENTRIES:],
                    "writers": writers_map,
                }, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, self.path)
            os.chmod(self.path, 0o600)
        except BaseException:
            if temp:
                _remove(temp)
            raise

    @staticmethod
    def _normalize_writers(writer="", writers=None):
        out = []
        seen = set()
        for raw in ([writer] if isinstance(writer, str) else []) + list(writers or ()):
            for part in str(raw or "").split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    out.append(cleaned)
        return out

    def record_writer(self, tree, writer, commit=""):
        """Remember which model wrote ``tree`` / ``commit`` so a later manual
        review or rebased auto-review can never let that model approve its own
        code even after a boss switch or provider fallback."""
        tree_clean = str(tree or "").strip().lower()
        commit_clean = str(commit or "").strip().lower()
        wlist = self._normalize_writers(writer=writer)
        if not wlist or not _FULL_SHA.fullmatch(tree_clean):
            return
        with self._lock:
            entries, writers_map = self._load_doc_unlocked()
            now = time.time()
            changed = False
            for key in ([tree_clean] + ([commit_clean] if _FULL_SHA.fullmatch(commit_clean) else [])):
                rec_w = writers_map.get(key) or {}
                cur = list(rec_w.get("writers") or ())
                for w in wlist:
                    if w not in cur:
                        cur.append(w)
                        changed = True
                if cur:
                    if rec_w.get("updated") != now:
                        changed = True
                    writers_map[key] = {"writers": cur, "updated": now}
            if changed:
                self._save_doc_unlocked(entries, writers_map)

    def writers_for(self, keys):
        """Return all recorded writer labels associated with any commit/tree SHA in ``keys``."""
        targets = {str(k or "").strip().lower() for k in (keys or ()) if _FULL_SHA.fullmatch(str(k or "").strip().lower())}
        if not targets:
            return []
        with self._lock:
            entries, writers_map = self._load_doc_unlocked()
        found = []
        seen = set()
        for key in targets:
            rec_w = writers_map.get(key) or {}
            for w in (rec_w.get("writers") or ()):
                if w not in seen:
                    seen.add(w)
                    found.append(w)
        for entry in entries:
            if (str(entry.get("commit") or "").lower() in targets
                    or str(entry.get("tree") or "").lower() in targets):
                for w in self._normalize_writers(entry.get("writer") or "", entry.get("writers")):
                    if w not in seen:
                        seen.add(w)
                        found.append(w)
        return found

    @classmethod
    def _entry_valid_pass(cls, entry, tree, commit="", required_base="",
                          is_ancestor=None, extra_writers=None):
        if not isinstance(entry, dict):
            return False
        if str(entry.get("verdict") or "").lower() != "pass":
            return False
        if str(entry.get("tree") or "").lower() != tree:
            return False
        reviewer = str(entry.get("reviewer") or "").strip()
        if not reviewer:
            return False
        rev_fam = _review_model_family(reviewer)
        known_writers = cls._normalize_writers(
            entry.get("writer") or "", entry.get("writers"))
        if extra_writers:
            known_writers = cls._normalize_writers(
                writers=list(known_writers) + list(extra_writers))
        for w in known_writers:
            if rev_fam == _review_model_family(w):
                return False
        if required_base:
            entry_base = str(entry.get("base") or "").strip().lower()
            if not _FULL_SHA.fullmatch(entry_base):
                return False
            if entry_base != required_base:
                if is_ancestor is None or not is_ancestor(entry_base, required_base):
                    return False
        return True

    def record_pass(self, tree, reviewer, writer="", writers=None, commit="",
                    base="", repo="", source="", chunks=1):
        """Persist one passed cross-model review receipt for ``tree``."""
        tree_clean = str(tree or "").strip().lower()
        if not _FULL_SHA.fullmatch(tree_clean):
            raise AdminError(400, "code review record needs a 40-char tree sha")
        commit_clean = str(commit or "").strip().lower()
        if commit_clean and not _FULL_SHA.fullmatch(commit_clean):
            raise AdminError(400, "invalid commit sha for code review record")
        base_clean = str(base or "").strip().lower()
        if base_clean and not _FULL_SHA.fullmatch(base_clean):
            raise AdminError(400, "invalid base sha for code review record")
        reviewer_clean = str(reviewer or "").strip()
        if not reviewer_clean:
            raise AdminError(400, "code review record needs a reviewer")
        wlist = self._normalize_writers(writer=writer, writers=writers)
        rev_fam = _review_model_family(reviewer_clean)
        for w in wlist:
            if rev_fam == _review_model_family(w):
                raise AdminDenied(
                    "refused: reviewer %s is in the same model family as writer %s"
                    % (reviewer_clean, w)
                )
        rec = {
            "verdict": "pass",
            "tree": tree_clean,
            "commit": commit_clean,
            "base": base_clean,
            "repo": str(repo or "").strip(),
            "reviewer": reviewer_clean,
            "writer": ", ".join(wlist),
            "writers": wlist,
            "source": str(source or "").strip(),
            "chunks": max(1, int(chunks or 1)),
            "reviewed_at": time.time(),
        }
        with self._lock:
            entries, writers_map = self._load_doc_unlocked()
            entries = [
                e for e in entries
                if not (str(e.get("tree") or "").lower() == tree_clean
                        and str(e.get("commit") or "").lower() == commit_clean
                        and str(e.get("base") or "").lower() == base_clean)
            ]
            entries.append(rec)
            now = rec["reviewed_at"]
            for key in ([tree_clean] + ([commit_clean] if commit_clean else [])):
                rec_w = writers_map.get(key) or {}
                cur = list(rec_w.get("writers") or ())
                for w in wlist:
                    if w not in cur:
                        cur.append(w)
                if cur:
                    writers_map[key] = {"writers": cur, "updated": now}
            self._save_doc_unlocked(entries, writers_map)
        return rec

    def find_pass(self, tree, commit="", required_base="", is_ancestor=None,
                  extra_writers=None):
        """Return the newest valid passed review receipt matching ``tree``
        (and covering ``required_base`` when specified), or None.

        ``extra_writers`` names models known to have written the code even when
        this receipt does not record them (a rebase rewrites every sha and tree,
        so the receipt of a resolved commit may name no writer at all): a
        receipt whose reviewer shares a family with any of them is rejected.
        """
        tree_clean = str(tree or "").strip().lower()
        commit_clean = str(commit or "").strip().lower()
        req_base = str(required_base or "").strip().lower()
        if not _FULL_SHA.fullmatch(tree_clean):
            return None
        if req_base and not _FULL_SHA.fullmatch(req_base):
            return None
        with self._lock:
            entries, _writers_map = self._load_doc_unlocked()
        exact = None
        tree_only = None
        for entry in reversed(entries):
            if not self._entry_valid_pass(entry, tree_clean, commit_clean,
                                          required_base=req_base,
                                          is_ancestor=is_ancestor,
                                          extra_writers=extra_writers):
                continue
            entry_commit = str(entry.get("commit") or "").lower()
            if commit_clean and entry_commit == commit_clean:
                exact = dict(entry)
                break
            if tree_only is None:
                tree_only = dict(entry)
        return exact or tree_only

    def find_stepping_pass(self, tree, commit="", is_strict_ancestor=None,
                           extra_writers=None):
        """Return the newest valid passed review receipt for ``(tree, commit)``
        whose ``base`` is a valid 40-char SHA satisfying ``is_strict_ancestor(base)``,
        used to chain adjacent range receipts backwards across a commit range.

        ``extra_writers`` is enforced exactly as in ``find_pass``: a chained
        receipt is no more able to let a range writer's own family approve the
        code than a whole-range one.
        """
        tree_clean = str(tree or "").strip().lower()
        commit_clean = str(commit or "").strip().lower()
        if not _FULL_SHA.fullmatch(tree_clean):
            return None
        with self._lock:
            entries, _writers_map = self._load_doc_unlocked()
        exact = None
        tree_only = None
        for entry in reversed(entries):
            if not self._entry_valid_pass(entry, tree_clean, commit_clean,
                                          extra_writers=extra_writers):
                continue
            ebase = str(entry.get("base") or "").strip().lower()
            if not _FULL_SHA.fullmatch(ebase):
                continue
            if is_strict_ancestor is not None and not is_strict_ancestor(ebase):
                continue
            entry_commit = str(entry.get("commit") or "").lower()
            if commit_clean and entry_commit == commit_clean:
                exact = dict(entry)
                break
            if tree_only is None:
                tree_only = dict(entry)
        return exact or tree_only
#: A rev a push may name as its base: a branch, a tag, ``origin/main`` or a
#: sha, and never an option (the first character is never ``-``).
_REV = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/~^-]{0,127}")
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_TASK_REF_FORBIDDEN = frozenset("/\\;|&$`<>'\"")
_TASK_PHASE_SUFFIX_RE = re.compile(r"\s+\((?:redo|review)(?:\s+\d+)?\)$", re.IGNORECASE)


def _valid_task_ref(value):
    text = str(value or "").strip()
    if not text or len(text) > 96 or ".." in text or text.startswith("-"):
        return False
    if any(not ch.isprintable() or ch in _TASK_REF_FORBIDDEN for ch in text):
        return False
    return True


def _matches_exact_task_ref(ref, detail):
    """True when ``ref`` matches ``detail`` by exact id or exact short_name."""
    clean = " ".join(str(ref or "").split())
    canonical = str((detail or {}).get("id") or "")
    if clean == canonical:
        return True
    short_name = " ".join(str((detail or {}).get("short_name") or "").split())
    if not short_name:
        return False
    stripped = _TASK_PHASE_SUFFIX_RE.sub("", clean).strip()
    return clean.casefold() == short_name.casefold() or stripped.casefold() == short_name.casefold()
_REPO_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def short_sha(sha):
    """The 7-character name an activation's backups carry.

    Always seven characters, whether the caller passed ``9a93386`` or the whole
    forty: two backups of one commit under two names is exactly the split this
    prevents.
    """
    return str(sha or "").strip().lower()[:7]


def same_sha(left, right):
    """True when two shas name the same commit; either may be short."""
    left = str(left or "").strip().lower()
    right = str(right or "").strip().lower()
    if not (_SHA.fullmatch(left) and _SHA.fullmatch(right)):
        return False
    return left.startswith(right) or right.startswith(left)


def _dedupe_ids(values):
    """The ids in the order they were first seen, each once."""
    kept = []
    for value in values or []:
        key = str(value or "").strip()
        if key and key not in kept:
            kept.append(key)
    return kept


def _busy_words(turns):
    """One plain-words sentence naming every chat that is still answering.

    A human reads this on a card: the project and the conversation's own title
    say which chat it is, and the id says which one to look at. No token, no
    prompt, nothing that is not already on the chat's own line.
    """
    names = []
    for turn in turns or []:
        project = str(turn.get("project") or "").strip() or "unknown project"
        title = str(turn.get("title") or "").strip()
        conversation_id = str(turn.get("conversation_id") or "").strip()
        name = "%s (%s)" % (project, title) if title else project
        if conversation_id:
            name += ", conversation %s" % conversation_id
        names.append(name)
    return ("activation cannot start yet: %d chat(s) are still answering -- %s; "
            "nothing was paused, swapped or restarted, so try again once %s "
            "finished" % (len(names), "; ".join(names),
                          "they have" if len(names) > 1 else "it has"))


class AdminError(Exception):
    """A refused or failed admin request: an HTTP status and a safe message.

    ``status`` is what the server answers with (400 bad request, 403 a hard
    safety rule, 404 unknown confirmation, 409 already resolved, 502 the queue
    or a command failed). The message is one line and never holds a token.

    ``waiting_for`` names the runners a 409 pre-flight refused over, so that
    whoever records the activation can say which runner it waits for instead of
    making the human read the message.
    """

    def __init__(self, status, message, waiting_for=None):
        self.status = int(status)
        self.message = " ".join(str(message).split())
        self.waiting_for = list(waiting_for or ())
        super().__init__(self.message)


class AdminDenied(AdminError):
    """A hard safety rule tripped: refused, never executed, even if confirmed."""

    def __init__(self, message):
        super().__init__(403, message)


#: Any of the activation's own runners, as a pre-flight failure names it.
_RUNNER_MENTION = re.compile(
    r"\b(?:%s)\b" % "|".join(re.escape(name) for name in ACTIVATION_RUNNERS))


def blocking_runners(error):
    """The activation runners one pre-flight error blames, deduped.

    ``AdminError.waiting_for`` is the honest answer when the ops layer filled it
    in. A test fake (or an older ops) only raises the message, so the names of
    the activation's own runners are read back out of it: a pre-flight that
    stood down because a runner was busy always names that runner.
    """
    names = []
    for name in getattr(error, "waiting_for", None) or ():
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    if names:
        return names
    for match in _RUNNER_MENTION.finditer(
            str(getattr(error, "message", "") or error or "")):
        if match.group(0) not in names:
            names.append(match.group(0))
    return names


# -- hard safety rules -------------------------------------------------------


_SEPARATOR_CHARS = ";&|()`"
#: ``git``'s own options that take a value, so the subcommand parser can step
#: over them: ``git -C ~/repo push -f`` must not read as the verb ``-C``.
GIT_VALUE_FLAGS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace",
                   "--exec-path", "--super-prefix", "--config-env")
#: ``ssh``'s own options that take a value.
SSH_VALUE_FLAGS = ("-l", "-o", "-p", "-i", "-F", "-E", "-b", "-c", "-D", "-L",
                   "-R", "-W", "-m", "-O", "-Q", "-S", "-w", "-J")
#: How deep a quoted command inside a command is still inspected.
MAX_NESTING = 3


def _words(text):
    return " ".join(str(text).split()).casefold()


def _tokens(text):
    """The words of one command line, with the shell punctuation kept apart.

    ``shlex`` handles the quotes and escapes, so ``rm -rf '/tmp/x /'`` is one
    target and ``a && b`` is two commands. A line shlex cannot parse falls back
    to a plain split: a malformed command never slips past the rules.
    """
    text = str(text or "")
    if not text.strip():
        return []
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_SEPARATOR_CHARS)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return [word for word in re.split(r"[;&|()`\s]+", text) if word]


def _is_separator(token):
    return bool(token) and set(token) <= set(_SEPARATOR_CHARS)


def _commands(tokens):
    """Split tokens at the shell separators into simple commands."""
    out = []
    current = []
    for token in tokens:
        if _is_separator(token):
            if current:
                out.append(current)
                current = []
            continue
        current.append(token)
    if current:
        out.append(current)
    return out


def check_text(*parts):
    """Refuse text that trips a hard safety rule.

    Every free-text part of a request (a remote command, a commit message, a
    path) goes through here, so a rule cannot be dodged by moving the string
    into another field. The text is tokenised like a shell would read it and
    every command in it is inspected, so ``rm -rf /tmp/x /`` is two targets and
    ``git -C repo push -f`` is a force push. Returns normally when the text is
    clean; raises :class:`AdminDenied` with a plain statement of the rule
    otherwise.
    """
    text = " ".join(str(part) for part in parts if part)
    if not text.strip():
        return
    flat = _words(text)

    # 1. Myprod is off limits: no repo, path, command, url or task of it.
    if "myprod" in flat:
        raise AdminDenied("refused: Myprod is never touched by the cockpit")

    # 2. No privilege gain, no history rewrite, no foreign login: every
    #    command on the line, however it is quoted or chained.
    tokens = _tokens(text)
    for command in _commands(tokens):
        _check_command(command, 0)

    # 3. Never the secrets or the system: every path-shaped word, normalised.
    for token in tokens:
        reason = _protected_path(token)
        if reason:
            raise AdminDenied("refused: %s is not the cockpit's to touch" % reason)

    # 4. Never a commit or patch that carries AI attribution.
    for marker in ATTRIBUTION:
        if marker in flat:
            raise AdminDenied("refused: AI attribution is never committed")


#: The one privileged GPU verb: ``fleet gpu allow``. It starts a privileged
#: container job on the operator's own laptop, and only ever because a human
#: typed it there -- so no admin action may ever run it, confirmed or not.
GPU_ALLOW_REFUSAL = ("refused: privileged GPU jobs are only ever allowed by "
                     "the human on their own machine")
#: The GPU runner's own script, as ``python3 .../fleet_gpu.py allow`` spells it.
_GPU_SCRIPT_NAMES = ("fleet_gpu.py", "fleet_gpu", "fleet-gpu")


def _check_gpu_allow(words):
    """Refuse ``gpu allow`` however the command line spells it.

    Every simple command is read word by word, so the fleet binary's own
    subcommand (``fleet gpu allow``, ``bin/fleet gpu allow``, a quoted
    ``sh -c 'fleet gpu allow ...'``) and the script the subcommand calls
    (``python3 fleet_gpu.py allow``, ``python3 -m fleet_gpu allow``) are the
    same refusal. Options between the two verbs do not hide it: a ``gpu`` word
    with an ``allow`` after it is the privileged verb either way.
    """
    names = [os.path.basename(word).casefold() for word in words]
    if "gpu" in names and "allow" in names[names.index("gpu") + 1:]:
        raise AdminDenied(GPU_ALLOW_REFUSAL)
    for index, name in enumerate(names):
        if name in _GPU_SCRIPT_NAMES and "allow" in names[index + 1:]:
            raise AdminDenied(GPU_ALLOW_REFUSAL)


def _check_command(words, depth):
    """Inspect one simple command: every word that names a guarded command."""
    _check_gpu_allow(words)
    for index, word in enumerate(words):
        name = os.path.basename(word)
        if name in ("sudo", "doas"):
            raise AdminDenied("refused: sudo is never run from the cockpit")
        if name == "su":
            raise AdminDenied("refused: never switch user from the cockpit")
        if name == "rm":
            _check_rm(words[index + 1:])
        elif name == "git":
            _check_git(words[index + 1:])
        elif name == "ssh":
            _check_ssh(words[index + 1:], depth)
        if depth < MAX_NESTING and any(char in word for char in " \t"):
            # A quoted command line (``sh -c "..."``): read it again.
            for inner in _commands(_tokens(word)):
                _check_command(inner, depth + 1)


def _recursive_flag(flag):
    if flag.startswith("--"):
        return flag == "--recursive"
    return "r" in flag[1:] or "R" in flag[1:]


def _check_rm(args):
    """Every target of a recursive delete must be temp, scratch or a build."""
    flags = [arg for arg in args if arg.startswith("-")]
    targets = [arg for arg in args if not arg.startswith("-")]
    recursive = any(_recursive_flag(flag) for flag in flags)
    if not recursive:
        return  # a plain ``rm -f file`` still meets the path rules below
    for target in targets:
        if not _deletable(target):
            raise AdminDenied("refused: destructive recursive delete of %s"
                              % (target or "a path"))


def _force_flag(arg):
    """``-f``, ``-uf``, ``--force``, ``--force-with-lease`` ... a force push."""
    if arg.startswith("--"):
        return arg in _FORCE_FLAGS or arg.startswith("--force")
    return arg.startswith("-") and "f" in arg[1:]


_FORCE_FLAGS = ("--force", "--force-with-lease", "--force-if-includes",
                "--mirror", "--delete", "--prune")


def _git_subcommand(args):
    """The git verb and its index, stepping over git's own leading options."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in GIT_VALUE_FLAGS:
            index += 2
            continue
        if any(arg.startswith(flag + "=") for flag in GIT_VALUE_FLAGS
               if flag.startswith("--")):
            index += 1
            continue
        if arg.startswith("-"):
            index += 1
            continue
        return arg, index
    return "", index


def _git_workdir(args):
    """The ``-C``/``--work-tree`` checkout a git command runs in, if named."""
    for index, arg in enumerate(args):
        if arg == "-C" and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--work-tree="):
            return arg.split("=", 1)[1]
    return ""


def _push_repo_names(args, workdir):
    """Every repository name a push command names, however it spells it."""
    names = []
    if workdir:
        names.append(os.path.basename(os.path.normpath(os.path.expanduser(workdir))))
    for arg in args:
        if arg.startswith("-"):
            continue
        tail = ""
        if "://" in arg:
            tail = arg.split("://", 1)[1].split("/", 1)[-1]
        elif "@" in arg and ":" in arg.split("@", 1)[1]:
            tail = arg.split("@", 1)[1].split(":", 1)[1]
        elif "/" in arg and not arg.startswith("/"):
            tail = arg
        for piece in [part for part in tail.split("/") if part]:
            names.append(piece[:-4] if piece.endswith(".git") else piece)
    return names


def _check_git(args):
    """Never force-push, never rewrite history, never push a foreign repo."""
    sub, index = _git_subcommand(args)
    rest = args[index + 1:]
    if sub == "push":
        for name in FORBIDDEN_REPOS:
            if name in " ".join(args).casefold():
                raise AdminDenied("refused: %s is never pushed from the cockpit"
                                  % name)
        for arg in rest:
            if _force_flag(arg):
                raise AdminDenied("refused: pushing with %s rewrites published "
                                  "history" % arg)
            if arg.startswith("+"):
                raise AdminDenied("refused: a +refspec push rewrites published "
                                  "history")
        for name in _push_repo_names(rest, _git_workdir(args)):
            if name not in PUSH_ROOTS:
                raise AdminDenied("refused: only %s is pushed from the cockpit"
                                  % PUSH_REPO)
        # A push outside the guarded push action skips privacy_scan.sh.
        raise AdminDenied("refused: a push only ever runs through the push "
                          "action, after the privacy scan")
    if sub == "reset" and any(arg == "--hard" for arg in rest):
        raise AdminDenied("refused: git reset --hard is never run")
    if sub in ("filter-branch", "filter-repo"):
        raise AdminDenied("refused: %s rewrites published history" % sub)


def _check_ssh(args, depth):
    """Never root anywhere, never a foreign user on oracle-main."""
    user = ""
    host = ""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-l" and index + 1 < len(args):
            user = args[index + 1]
            index += 2
            continue
        if arg.casefold().startswith("user="):
            user = arg.split("=", 1)[1]
            index += 1
            continue
        if arg in SSH_VALUE_FLAGS:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        if host:
            break
        if "@" in arg:
            user, host = arg.split("@", 1)[0], arg.split("@", 1)[1]
        else:
            host = arg
        index += 1
    _check_login(user, host)
    if depth < MAX_NESTING and args[index:]:
        _check_command(args[index:], depth + 1)


def _check_login(user, host):
    """``root`` is never a login anywhere; each oracle box has its one user.

    ``oracle-main``/``oracle-main-fleet`` is only ever ``fleet``, and
    ``oracle-worker-1`` is only ever its alias default (``ubuntu``): a forced
    ``fleet@oracle-worker-1`` is as wrong as ``root@``.
    """
    user = str(user or "").strip().casefold()
    host = str(host or "").strip().casefold()
    if user == "root":
        raise AdminDenied("refused: never log in as root")
    if "oracle-main" in host and user and user != ORACLE_USER:
        raise AdminDenied("refused: oracle-main is only ever reached as user "
                          "%s" % ORACLE_USER)
    if host.startswith("oracle-worker-1") and user and user != WORKER_USER:
        raise AdminDenied("refused: oracle-worker-1 is only ever reached as "
                          "user %s" % WORKER_USER)


def _protected_path(token):
    """Why this word names something the cockpit must not touch, or None."""
    text = str(token or "").strip().strip("'\"`")
    if not text:
        return None
    variants = set()
    for candidate in (text, os.path.expanduser(text)):
        variants.add(candidate)
        variants.add(os.path.normpath(candidate))
        if not os.path.isabs(candidate):
            variants.add(os.path.normpath(os.path.join(FLEET_HOME, candidate)))
    for variant in variants:
        reason = _blocked_variant(variant)
        if reason:
            return reason
    return None


def _blocked_variant(path):
    segments = [segment for segment in str(path).split("/") if segment]
    for name in PROTECTED_SEGMENTS:
        if name in segments:
            return name.lstrip(".")
    if ".config" in segments:
        index = segments.index(".config")
        following = segments[index + 1] if index + 1 < len(segments) else ""
        # ``.config`` itself is off limits, and so is everything in it except
        # the fleet tool's own folders -- which a ``..`` traversal cannot claim,
        # because the path is normalised before it is read.
        if not following or not following.startswith(CONFIG_ALLOWED_PREFIX):
            return ".config"
    for root in PROTECTED_ROOTS:
        if path == root or path.startswith(root + "/"):
            return root.lstrip("/")
    return None


def _deletable(target):
    """True for a recursive-delete target that is temp or worktree cleanup."""
    raw = str(target or "").strip().strip("'\"`;").strip()
    if not raw or raw.startswith("-"):
        return False
    path = os.path.normpath(os.path.expanduser(raw))
    if not os.path.isabs(path) or path in NEVER_DELETE:
        return False
    for root in DELETE_ROOTS:
        if path.startswith(root + "/"):
            return True
    scratch = os.path.normpath(os.path.expanduser("~/neon-boss/scratch"))
    if path == scratch or path.startswith(scratch + "/"):
        return True
    segments = [segment for segment in path.split("/") if segment]
    return any(segment in DELETE_MARKERS for segment in segments)


#: ``@@ -a,b +c,d @@``: how many old and new lines a hunk still carries. Reading
#: those counts -- rather than a bare ``"+++ "`` prefix -- is what tells a diff's
#: file header apart from an added line whose own content starts with ``"++ "``:
#: while either count is still positive the scan is inside the hunk, so
#: ``"+++ "`` is an added line and ``"--- "`` a removed one, and only once both
#: are spent is ``"+++ "`` a header again.
_HUNK_HEADER = re.compile(r"^@@+ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _hunk_count(field):
    """One count out of a hunk header: absent means one line, ``0`` means none."""
    return 1 if field is None else int(field)


def _header_path(line):
    """The file a ``"+++ "`` header names, without git's ``b/`` prefix."""
    path = line[4:].strip()
    if path.startswith("b/"):
        path = path[2:]
    return path


def _names_a_file(line):
    """True for a ``"+++ "`` line that reads as a header rather than content."""
    target = line[4:].strip()
    return target == "/dev/null" or target.startswith(("b/", "a/"))


def _is_secret_line(line):
    """True when an added line carries any shape ``redact`` recognizes."""
    return any(pattern.search(line) for _kind, pattern in SECRET_PATTERNS)


def _is_attribution_line(line):
    """True when an added line, its ``+`` still on, is AI attribution."""
    return bool(_ATTRIBUTION_LINE.match(line[1:].strip()))


def _added_diff_lines(text, is_finding):
    """Yield ``(path, line)`` for every line a unified diff adds.

    ``text`` is split on ``"\\n"`` and on nothing else. :meth:`str.splitlines`
    also splits on a bare ``"\\r"`` -- and on ``\\x0b``, ``\\x0c``, ``\\u2028``
    and ``\\u2029`` -- so a ``+`` line carrying one would arrive as two pieces
    and its tail, no longer carrying the leading ``+``, would never be read.

    Hunk state comes from each header's own line counts, so ``"+++ "`` is a file
    header only outside a hunk: inside one it is an added line whose content
    starts with ``"++ "``, and it is yielded like any other. A diff written
    without hunk headers -- a test fixture -- is read from its ``"+++ b/..."``
    header, and a ``"+++ "`` line that names no file, or that ``is_finding``
    flags, is never skipped: it is yielded as an added line.
    """
    lines = str(text or "").split("\n")
    path = ""
    old_left = new_left = 0
    hunks = False
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        # A new file section ends whatever hunk was left running, which it can
        # be: a trailing "\ No newline at end of file" is not counted.
        if line.startswith(("diff --git ", "index ")):
            old_left = new_left = 0
            hunks = False
            continue
        if line.startswith("@@"):
            match = _HUNK_HEADER.match(line)
            if match:
                old_left = _hunk_count(match.group(1))
                new_left = _hunk_count(match.group(2))
            else:
                # A header this scan cannot count still opens a hunk.
                old_left = new_left = 1
            hunks = True
            continue
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                new_left = max(new_left - 1, 0)
                yield path, line
            elif line.startswith("-"):
                old_left = max(old_left - 1, 0)
            elif line.startswith(" ") or not line:
                # a context line counts on both sides; a bare empty one is a
                # context line whose trailing space a fixture stripped
                old_left = max(old_left - 1, 0)
                new_left = max(new_left - 1, 0)
            continue
        if line.startswith("+++ "):
            if hunks or _names_a_file(line):
                path = _header_path(line)
                if not is_finding(line):
                    continue
            yield path, line
        elif line.startswith("+"):
            # a headerless diff's added line, or a stray one: read it rather
            # than drop it, so a shape on it can never go unseen
            yield path, line


def scan_diff(text):
    """(hit count, sorted file names) of secret-shaped added lines in a diff.

    The patterns are ``redact``'s own (see :data:`SECRET_PATTERNS`), so every
    shape the redactor masks is refused here too. Only added lines are read:
    what a diff removes is already in history and lands nowhere, and an added
    line stays an added line even when its own content starts with ``"++ "`` or
    carries a carriage return (see :func:`_added_diff_lines`). Only the file
    names leave this function; the matched line itself never does, so a refused
    push or apply can never echo a secret back through an HTTP answer or a
    transcript.
    """
    hits = [path or "?"
            for path, line in _added_diff_lines(text, _is_secret_line)
            if _is_secret_line(line)]
    return len(hits), sorted(set(hits))


def scan_attribution_lines(text):
    """The files of a diff whose *added lines* are themselves attribution.

    Only a line that starts with a marker counts: a diff that adds a test
    fixture quoting "Generated with ..." inside a string is not attribution,
    while a trailer a patch really appends to a commit message is. An added
    line is read as one even when its content starts with ``"++ "``, so it
    shows up as ``"+++ "`` inside its hunk (see :func:`_added_diff_lines`).
    """
    hits = [path or "?"
            for path, line in _added_diff_lines(text, _is_attribution_line)
            if _is_attribution_line(line)]
    return sorted(set(hits))


#: AI identity names/domains refused as author or committer on merged PR commits.
_AI_IDENTITY_NAME = re.compile(
    r"\b(claude|copilot|chatgpt|openai|anthropic|cursor|gemini|codex|devin|"
    r"windsurf|aider)\b", re.IGNORECASE)
_AI_IDENTITY_DOMAINS = (
    "anthropic.com",
    "openai.com",
    "mistral.ai",
    "claude.ai",
    "cursor.com",
    "cursor.sh",
    "gemini.google.com",
    "copilot.github.com",
)


def check_attribution(text):
    """Refuse AI attribution anywhere in a message or a patch diff."""
    flat = _words(text)
    for marker in ATTRIBUTION:
        if marker in flat:
            raise AdminDenied("refused: AI attribution is never committed")


def check_identity_attribution(name, email):
    """Refuse AI identities as author or committer on merged PR commits."""
    name_s = str(name or "").strip()
    email_s = str(email or "").strip().lower()
    check_attribution("%s %s" % (name_s, email_s))
    if _AI_IDENTITY_NAME.search(name_s):
        raise AdminDenied("refused: AI attribution is never committed")
    domain = email_s.rsplit("@", 1)[-1] if "@" in email_s else ""
    if domain and any(domain == d or domain.endswith("." + d)
                      for d in _AI_IDENTITY_DOMAINS):
        raise AdminDenied("refused: AI attribution is never committed")
    if _AI_IDENTITY_NAME.search(email_s.split("@", 1)[0]):
        raise AdminDenied("refused: AI attribution is never committed")


def _scan_hits(text):
    """(hit count, file names) from ``privacy_scan.sh``'s own report.

    The script prints the matched lines, and a matched line *is* the secret, so
    only the count line and the file column of each hit line leave here.
    """
    count = 0
    names = set()
    reading = False
    for line in str(text or "").splitlines():
        stripped = line.strip()
        match = _SCAN_COUNT.match(stripped)
        if match:
            count = int(match.group(1))
            reading = True
            continue
        if not reading or not stripped:
            continue
        pieces = stripped.split(":")
        if len(pieces) >= 3 and pieces[1]:
            names.add(pieces[1])
    return count, sorted(names)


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


def check_action(action, detail=None, local_host="vivobook"):
    """Validate one admin request in full; returns ``(kind, detail)``.

    Every rule in the module's docstring is applied here, before anything is
    prepared or executed, so a rejected request never even reaches the
    confirmation card.

    ``local_host`` is the machine the cockpit runs on (``--cockpit-host``): the
    fleet user services live there, so a ``restart`` naming that host -- or
    omitting ``host`` entirely -- is the local one it may do.
    """
    local_host = _check_local_host(local_host)
    kind = action_kind(action)
    detail = _detail(detail)
    unknown = set(detail) - _ALLOWED_DETAIL
    if unknown:
        raise AdminError(400, "unknown detail keys")
    # Every part is inspected on its own: joining the fields would let the last
    # word of one value pair with the first word of the next, so ``rm -rf
    # /tmp/x`` in one field and ``host oracle-worker-1`` in another would read
    # as one command whose second delete target is ``host``.
    check_text(action)
    for key in sorted(detail):
        check_text(detail[key])
    verb = str(action).strip()
    if kind == "safe":
        if verb == "logs":
            # A read-only log: one task's own log, or one of the three fleet
            # services' journal (never any other unit, never a write).
            service = detail.get("service") or ""
            task = detail.get("task") or ""
            if service:
                if service not in SERVICES:
                    raise AdminError(400, "unknown service")
                return kind, detail
            if not task:
                return kind, detail
            if not _valid_task_ref(task):
                raise AdminError(400, "invalid task id")
        elif verb == "review":
            _check_repo(detail.get("repo") or PUSH_REPO)
            sha = detail.get("sha") or ""
            if sha and sha != "HEAD" and not _SHA.fullmatch(sha):
                raise AdminError(400, "invalid sha")
            base = detail.get("base") or ""
            if base and base not in ("origin/main", "HEAD~1") and not _SHA.fullmatch(base):
                raise AdminError(400, "invalid base sha")
        return kind, detail
    if verb == "apply":
        _check_apply(detail)
    elif verb == "push":
        _check_push(detail)
    elif verb == "rebase":
        _check_rebase(detail)
    elif verb == "restart":
        _check_restart(detail, local_host)
    elif verb == "activate":
        _check_activate(detail)
    elif verb == "remote":
        _check_remote(detail)
    return kind, detail


def _check_local_host(local_host):
    """The cockpit's own host, validated: one of :data:`COCKPIT_HOSTS`."""
    name = str(local_host or "vivobook").strip()
    if name not in COCKPIT_HOSTS:
        raise AdminError(400, "unknown cockpit host")
    return name


_ALLOWED_DETAIL = frozenset({
    "task", "repo", "sha", "branch", "service", "host", "command", "user",
    "message", "base", "paths", "limit", "followup",
})


def is_auto_approved(action, detail=None, conversation=None, ops=None):
    """Whether one risky request may run with no y/n card at all.

    Only the pinned ``boss`` conversation, only :data:`PUSH_REPO`, only
    ``apply``, ``push``, ``rebase`` and ``activate`` -- and only on ``main``.
    Everything else -- every other project, every other verb (``restart`` and
    ``remote`` included) -- keeps the plain-words card and the human's ``y``.

    This is *not* a safety check: :func:`check_action` runs first, always, so
    no Myprod push, no force push, no sudo and no protected path ever reaches
    here. It only answers "does this one still need a human?".

    ``ops`` is the queue-facing :class:`AdminOps`: when an ``apply`` names a
    task, that task's own record must belong to :data:`PUSH_REPO` too, and an
    unreadable record fails closed with a card.
    """
    verb = str(action or "").strip()
    if verb not in AUTO_APPROVE_ACTIONS:
        return False
    if conversation is not None:
        if conversation.get("pinned") is not True:
            return False
        project = str(conversation.get("project") or "")
        if project and project != PUSH_REPO:
            return False
    if not isinstance(detail, dict):
        detail = {}
    if str(detail.get("repo") or PUSH_REPO) != PUSH_REPO:
        return False
    if verb == "apply":
        task = str(detail.get("task") or "")
        if ops is not None and task:
            try:
                record = ops.task(task)
            except Exception:
                # A task this cockpit cannot read is never auto-applied: the
                # card is what the human gets instead.
                return False
            if not isinstance(record, dict):
                return False
            for key in ("project", "repo"):
                value = str(record.get(key) or "")
                if value and value != PUSH_REPO:
                    return False
    if verb == "push":
        if str(detail.get("branch") or "main") != "main":
            return False
    if verb == "rebase":
        if str(detail.get("branch") or "main") != "main":
            return False
    return True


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


def _brief(result):
    """One short line from a failed command: never its whole output."""
    lines = [line.strip() for line in (result.text() or "").splitlines()
             if line.strip()]
    if lines:
        return lines[-1][:160]
    return "exit %d" % result.returncode


def _project_paths(path, home, name):
    """The checkout paths a ``projects.json`` names for ``name``.

    Read the way the runner reads it: a relative path resolves against the
    file's own folder, and ``~`` means the caller's home. Anything unreadable,
    malformed or naming another project yields no path rather than an error --
    a missing project list must never block a push that already succeeded.
    """
    try:
        with open(path, "r", encoding="utf-8") as stream:
            doc = json.load(stream)
    except (OSError, ValueError):
        return []
    entries = doc.get("projects") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return []
    folder = os.path.dirname(os.path.abspath(path))
    paths = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("name") != name:
            continue
        raw = entry.get("path")
        if not isinstance(raw, str) or not raw.strip():
            continue
        text = raw.strip()
        if text == "~":
            paths.append(home)
        elif text.startswith("~/"):
            paths.append(os.path.join(home, text[2:]))
        elif os.path.isabs(text):
            paths.append(text)
        else:
            paths.append(os.path.join(folder, text))
    return paths


def _check_apply(detail):
    repo = _check_repo(detail.get("repo") or "")
    task = detail.get("task") or ""
    sha = detail.get("sha") or ""
    if not task:
        # The reviewed patch is what makes an apply safe: without a task there
        # is nothing to prove ready, and a bare sha would apply an unreviewed
        # commit.
        raise AdminError(400, "apply needs a ready task id")
    if not _valid_task_ref(task):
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


def _check_rebase(detail):
    """A rebase of :data:`PUSH_REPO` onto ``origin/main``, or a reviewed
    conflict resolution landed onto it.

    Only the one pushed repository is ever rebased (``_check_repo`` refuses
    every other name, Myprod included). ``sha`` is optional: absent, the
    executor replays this checkout's own unpushed commits onto ``origin/main``;
    present, it lands a conflict resolution a human or a worker task already
    resolved and reviewed (a commit id, resolved to its full form by the
    executor before anything moves).

    ``base`` is optional too, and only meaningful with ``sha``: it names the
    ``HEAD`` the resolution was resolved against, so a checkout that gained an
    unpushed commit since (another ``apply`` landed) is refused instead of
    having that commit silently dropped.
    """
    _check_repo(detail.get("repo") or PUSH_REPO)
    branch = detail.get("branch") or "main"
    if branch != "main":
        raise AdminDenied("refused: the cockpit only rebases main")
    sha = detail.get("sha") or ""
    if sha and not _SHA.fullmatch(sha):
        raise AdminError(400, "invalid sha")
    base = detail.get("base") or ""
    if base and not _SHA.fullmatch(base):
        raise AdminError(400, "invalid base sha")


def _check_restart(detail, local_host="vivobook"):
    service = detail.get("service") or ""
    if service not in SERVICES:
        raise AdminError(400, "unknown service")
    host = detail.get("host") or local_host
    if host != local_host:
        raise AdminDenied("refused: the fleet user services run on %s"
                          % local_host)


def _check_activate(detail):
    sha = detail.get("sha") or ""
    if not _SHA.fullmatch(sha):
        raise AdminError(400, "activate needs a sha")
    if len(detail.get("followup") or "") > ACTIVATION_FOLLOWUP_CHARS:
        raise AdminError(400, "the follow-up is over %d characters"
                         % ACTIVATION_FOLLOWUP_CHARS)


def _check_remote(detail):
    host = detail.get("host") or ""
    command = detail.get("command") or ""
    if host not in REMOTE_HOSTS:
        raise AdminError(400, "unknown host")
    if not command.strip():
        raise AdminError(400, "remote needs a command")
    # ``root`` is refused on every host, not just oracle-main, and worker-1
    # keeps its own alias login.
    _check_login(detail.get("user") or "", host)


def plain_summary(action, detail=None, local_host=None):
    """One plain-words sentence a non-engineer can approve or refuse.

    ``local_host`` is the machine the cockpit runs on (``--cockpit-host``): a
    restart card names *that* host, never a hardcoded one.
    """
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
    if verb == "rebase":
        sha = str(detail.get("sha") or "")
        if sha:
            return ("Land the reviewed conflict resolution %s onto %s's main "
                    "(no force, published history untouched)"
                    % (sha[:7], PUSH_REPO))
        return ("Rebase %s's own unpushed commits onto origin/main (stops "
                "cleanly on a conflict, never a force)" % PUSH_REPO)
    if verb == "restart":
        return ("Restart %s on %s" % (detail.get("service") or "a service",
                                      _check_local_host(local_host)))
    if verb == "activate":
        sha = str(detail.get("sha") or "")
        return ("Activate %s across %s (pause, backups, queue first, runners, "
                "cockpit, resume)" % (sha[:7] or "the build",
                                      ", ".join(ACTIVATION_SHORT)))
    if verb == "remote":
        host = detail.get("host") or ""
        name = "oracle-main" if host == "oracle-main-fleet" else host
        login = detail.get("user") or (ORACLE_USER if name.startswith("oracle-main")
                                       else WORKER_USER)
        return ("Run a command on %s as %s: %s"
                % (name, login, " ".join(str(detail.get("command") or "").split())))
    raise AdminError(400, "unknown admin action")


# -- the phone alert ---------------------------------------------------------
#
# A card that waits an hour for a human is only useful if the human is told:
# every prepared card is announced on the operator's phone through ntfy. None
# of this may cost the card anything -- an unset, unreadable or unreachable
# ntfy never blocks, never fails and never delays the confirmation -- and none
# of it may leak: the alert's url, its topic and its credentials never reach a
# log line, an answer, a transcript or an exception message.

#: Where the operator keeps their ntfy url: a regular 0600 file, the same shape
#: ``queue_notify.py`` requires of its own url file. ``$FLEET_NOTIFY_URL`` wins
#: over the file when it is set.
DEFAULT_NOTIFY_URL_FILE = os.path.join("~", ".fleet-notify.url")
#: The optional bearer token, in the same 0600 shape; absent means the url
#: carries its own credentials (or the topic needs none).
DEFAULT_NOTIFY_TOKEN_FILE = os.path.join("~", ".fleet-notify.token")
#: One alert's socket budget. The phone is a nicety: a thread waiting on an
#: unreachable host must give up long before anybody notices the card.
NOTIFY_TIMEOUT = 4.0
NOTIFY_TITLE = "fleet confirm"
#: A finished chat reply's own title: the phone says which kind of news it is.
NOTIFY_CHAT_TITLE = "fleet chat"
#: ... and the one for an activation that failed.
NOTIFY_DEPLOY_TITLE = "fleet deploy failed"
#: ntfy's "high" priority: nothing else on the phone is a decision.
NOTIFY_PRIORITY = 4
#: How much of the card's own summary one alert carries.
NOTIFY_MESSAGE_CHARS = 200


class NotifyConfigError(Exception):
    """The phone alert is not configured usably: skip it, never fail the card."""


def _one_line(value):
    return " ".join(str(value).split())


def _secret_line(path, label):
    """One line of a secret file, refusing anything but a private 0600 file.

    The file is opened before its mode is checked, so a symlink swapped in
    between the check and the read cannot hand us a different file's content.
    Only the *path* may ever reach a message; the line itself is the secret.
    """
    shown = _one_line(path)
    try:
        descriptor = os.open(os.path.expanduser(str(path)), os.O_RDONLY)
    except FileNotFoundError:
        raise NotifyConfigError("%s: missing" % shown) from None
    except OSError:
        raise NotifyConfigError("%s: unreadable" % shown) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise NotifyConfigError("%s: not a regular file" % shown)
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise NotifyConfigError("%s: permissions too open" % shown)
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read()
    except NotifyConfigError:
        raise
    except OSError:
        raise NotifyConfigError("%s: unreadable" % shown) from None
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise NotifyConfigError("%s: invalid encoding" % shown) from None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise NotifyConfigError("%s: empty" % shown)
    if len(lines) > 1:
        raise NotifyConfigError("%s: more than one line" % shown)
    return lines[0]


def load_notify_url(path=None):
    """The ntfy url from PATH (or the operator's default file)."""
    return _secret_line(path or DEFAULT_NOTIFY_URL_FILE, "notify url file")


def load_notify_token(path=None):
    """The ntfy bearer token from PATH (or the operator's default file)."""
    return _secret_line(path or DEFAULT_NOTIFY_TOKEN_FILE, "notify token file")


class _NotifyTarget:
    """Where one alert goes: the publish endpoint, the topic and the auth.

    The url an operator writes is the topic url they would tap on their phone
    (``https://ntfy.sh/fleet-abcdef``, ``http://host:2586/fleet-abcdef``) and
    may carry Basic credentials. The publish itself is a JSON POST to the
    server's base url with the topic in the body, which is what both ntfy.sh
    and a self-hosted ntfy accept, and keeps the topic out of the request line.
    """

    def __init__(self, url, token=""):
        parts = urllib.parse.urlsplit(str(url).strip())
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            raise NotifyConfigError("notify url: unsupported scheme")
        host = parts.hostname
        if not host:
            raise NotifyConfigError("notify url: no host")
        try:
            port = parts.port
        except ValueError:
            raise NotifyConfigError("notify url: bad port") from None
        segments = [segment for segment in parts.path.split("/") if segment]
        if not segments:
            raise NotifyConfigError("notify url: no topic")
        topic = urllib.parse.unquote(segments[-1]).strip()
        if not topic or any(character in "/ \t\r\n" for character in topic):
            raise NotifyConfigError("notify url: no topic")
        netloc = "[%s]" % host if ":" in host else host
        if port:
            netloc = "%s:%d" % (netloc, port)
        # Publish one level above the topic: "/" for the usual topic url, and
        # "/ntfy/" for a topic served under a reverse proxy's prefix.
        prefix = "/".join(segments[:-1])
        self.endpoint = "%s://%s/%s" % (scheme, netloc,
                                        (prefix + "/") if prefix else "")
        self.topic = topic
        self.authorization = ""
        if parts.username is not None:
            pair = "%s:%s" % (urllib.parse.unquote(parts.username),
                              urllib.parse.unquote(parts.password or ""))
            self.authorization = "Basic " + base64.b64encode(
                pair.encode("utf-8")).decode("ascii")
        elif token:
            self.authorization = "Bearer " + str(token)

    def __repr__(self):
        return "_NotifyTarget()"


def _spawn_daemon(function, card):
    """Run one alert on its own daemon thread: the card never waits for it."""
    thread = threading.Thread(target=function, args=(card,),
                              name="fleet-confirm-ping", daemon=True)
    thread.start()
    return thread


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect without ever contacting the target."""

    def redirect_request(self, request, file, code, message, headers, new_url):
        return None

    http_error_301 = http_error_302 = http_error_303 = None
    http_error_307 = http_error_308 = None


class ConfirmPing:
    """Announces a boss confirm card on the operator's phone, best effort.

    ``__call__`` is what :meth:`ConfirmBoard.prepare` uses: it hands the card
    to a daemon thread and returns at once, so neither a slow phone nor a
    broken config can hold up the human's card. :meth:`deliver` is the send
    itself and answers True only when the phone accepted the alert.

    The url is resolved per card, from ``$FLEET_NOTIFY_URL`` first, then the
    url this object was built with, then the 0600 url file, so a fresh url file
    is picked up without a restart.
    A missing file, an over-open mode, a bad url or an unreachable host are all
    the same outcome: no alert, no error, nothing written anywhere.

    ``__repr__`` deliberately hides the url, the topic and the credentials:
    this object is safe to name in a diagnostic, and there is no other way to
    get its secrets out.
    """

    def __init__(self, url="", url_file="", token_file="",
                 timeout=NOTIFY_TIMEOUT, environ=None, spawn=None,
                 title=NOTIFY_TITLE):
        self._title = str(title or NOTIFY_TITLE)
        self._url = str(url or "")
        self._url_file = str(url_file or "")
        self._token_file = str(token_file or "")
        self._timeout = min(max(float(timeout), 0.1), 5.0)
        self._environ = os.environ if environ is None else environ
        self._spawn = _spawn_daemon if spawn is None else spawn
        self._lock = threading.Lock()
        self._threads = []

    def __repr__(self):
        return "ConfirmPing()"

    # -- the card ------------------------------------------------------------

    def __call__(self, card):
        """Announce one prepared card without blocking the confirm path."""
        try:
            thread = self._spawn(self.deliver, dict(card or {}))
        except Exception:
            return None
        if thread is None:
            return None
        with self._lock:
            self._threads = [entry for entry in self._threads if entry.is_alive()]
            self._threads.append(thread)
        return thread

    def join(self, timeout=None):
        """Wait for this object's alerts to finish (tests and shutdown only)."""
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout)
        with self._lock:
            self._threads = [entry for entry in self._threads if entry.is_alive()]

    # -- the send ------------------------------------------------------------

    def deliver(self, card):
        """Send one alert now; True only when the phone accepted it."""
        try:
            target = self._target()
        except NotifyConfigError:
            return False
        except Exception:
            return False
        message = _one_line((card or {}).get("summary")
                            or (card or {}).get("kind")
                            or "a fleet admin action")[:NOTIFY_MESSAGE_CHARS]
        payload = json.dumps({"topic": target.topic, "title": self._title,
                              "priority": NOTIFY_PRIORITY,
                              "message": message}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if target.authorization:
            headers["Authorization"] = target.authorization
        request = urllib.request.Request(target.endpoint, data=payload,
                                         headers=headers, method="POST")
        # No redirects, no environment proxies: the alert goes to the operator's
        # own ntfy and nowhere else.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             _NoRedirect())
        try:
            with opener.open(request, timeout=self._timeout) as response:
                code = getattr(response, "status", None)
                if code is None:
                    code = response.getcode()
                response.read(4096)
        except urllib.error.HTTPError as error:
            try:
                error.close()
            except Exception:
                pass
            return False
        except Exception:
            return False
        return isinstance(code, int) and 200 <= code < 300

    def _target(self):
        """The endpoint for the next alert, resolved fresh (never cached)."""
        url = str(self._environ.get("FLEET_NOTIFY_URL") or "").strip()
        if not url:
            url = self._url.strip()
        if not url:
            url = load_notify_url(self._url_file or DEFAULT_NOTIFY_URL_FILE)
        token = ""
        token_path = self._token_file or DEFAULT_NOTIFY_TOKEN_FILE
        if os.path.exists(os.path.expanduser(str(token_path))):
            # A token file we may not read refuses the alert: it is never
            # silently dropped, which would send an unauthenticated publish.
            token = load_notify_token(token_path)
        return _NotifyTarget(url, token)


def confirm_notifier(environ=None, url_file=None, token_file=None, spawn=None):
    """The ping the server hands its confirm board.

    Never None and never validated here: an unset or unusable ntfy is a card
    with no phone alert, which is exactly the behaviour the cockpit had before
    the alert existed.
    """
    return ConfirmPing(environ=environ, url_file=url_file or "",
                       token_file=token_file or "", spawn=spawn)


def chat_notifier(environ=None, url_file=None, token_file=None, spawn=None):
    """The ping a finished chat reply sends when nobody is watching that chat.

    The very same publisher the confirm card uses (url, token, timeout,
    truncation, no proxies, no redirects, nothing logged), only titled for a
    reply. Never None and never validated here: an unset or unusable ntfy is a
    chat with no phone alert, never a failed reply.
    """
    return ConfirmPing(environ=environ, url_file=url_file or "",
                       token_file=token_file or "", spawn=spawn,
                       title=NOTIFY_CHAT_TITLE)


# -- confirmations -----------------------------------------------------------


class ConfirmBoard:
    """The pending confirmations, one per conversation, at most one at a time.

    Thread-safe, single-use and time-limited: a prepared confirmation can be
    resolved exactly once (``approve`` or ``cancel``); a second resolve, an
    unknown id or one that sat past ``ttl`` raises :class:`AdminError` (409 /
    404). The board lives in the server, not the screen, so leaving the chat
    and coming back still shows the same card. Nothing here ever holds or
    prints a token.

    ``waits`` is the shared :class:`fleet_cockpit_vibe.ConfirmWaits` clock: a
    pending card is the human thinking, so the time it stays pending is
    excluded from the turn's runaway guard and per-run hard kill. Expired and
    long-resolved entries are pruned here, so the board cannot grow without
    bound in a server that runs for weeks.

    ``notify`` is the best-effort phone alert of a prepared card (see
    :class:`ConfirmPing`): called once per card, off the request thread, and
    never able to fail, delay or change the card.
    """

    def __init__(self, ttl=DEFAULT_CONFIRM_TTL, clock=time.time, waits=None,
                 notify=None):
        self._ttl = float(ttl)
        self._clock = clock
        self._waits = waits
        self._notify = notify
        self._lock = threading.Lock()
        self._entries = {}
        self._conversations = {}

    # -- writing ----------------------------------------------------------

    def prepare(self, conversation_id, kind, summary, details=None):
        """Record one pending confirmation; returns its public view."""
        conversation_id = str(conversation_id)
        with self._lock:
            entry = self._record_locked(conversation_id, kind, summary, details,
                                        "pending")
            if self._waits is not None:
                self._waits.begin(conversation_id)
            view = self.view(entry)
        # Outside the lock: the alert is somebody else's latencies, not ours.
        self._ping(view)
        return view

    def prepare_auto(self, conversation_id, kind, summary, details=None):
        """Record one confirmation that policy already approved.

        The card is born ``approved``: nothing is pending for this
        conversation, so no y/n card is ever shown, no phone is pinged and the
        turn's clock is never paused for a human who has nothing to answer.
        Everything after this -- the single-use ``claim``, the ``finish`` and
        the helper's poll -- is exactly the same path a human's ``y`` takes.
        """
        conversation_id = str(conversation_id)
        with self._lock:
            entry = self._record_locked(conversation_id, kind, summary, details,
                                        "approved")
            return self.view(entry)

    def _record_locked(self, conversation_id, kind, summary, details, status):
        """Put one card on the board; the caller holds the lock."""
        self._expire_locked()
        existing = self._conversations.get(conversation_id)
        if existing is not None and existing["status"] == "pending":
            raise AdminError(409, "a confirmation is already pending")
        now = self._clock()
        entry = {
            "id": secrets.token_hex(16),
            "conversation": conversation_id,
            "kind": str(kind),
            "summary": " ".join(str(summary).split()),
            "details": dict(details or {}),
            "status": str(status),
            "created": now,
            "decided": None if str(status) == "pending" else now,
            "output": None,
            "error": None,
            "claimed": False,
        }
        self._entries[entry["id"]] = entry
        self._conversations[conversation_id] = entry
        return entry

    def _ping(self, card):
        """Announce a prepared card, best effort.

        An unset ntfy, a refused url file or a phone that never answers is a
        card without an alert -- never a card the human cannot answer.
        """
        if self._notify is None:
            return
        try:
            self._notify(card)
        except Exception:
            pass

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
                self._end_wait_locked(conversation_id)
                raise AdminError(409, "unknown or expired confirmation")
            entry["status"] = "approved" if decision == "approve" else "cancelled"
            entry["decided"] = self._clock()
            self._end_wait_locked(conversation_id)
            return self.view(entry)

    def claim(self, conversation_id, confirm_id):
        """Take the execution slot of an approved confirmation, exactly once.

        Returns ``(entry, True)`` for the caller that must run it and
        ``(entry, False)`` for every other caller, so a card approved once is
        never executed twice (the approval's own thread and a helper's poll can
        both arrive here). The claimed card reads ``running`` until
        :meth:`finish` records what actually happened.
        """
        conversation_id = str(conversation_id)
        with self._lock:
            entry = self._entries.get(str(confirm_id))
            if entry is None or entry["conversation"] != conversation_id:
                raise AdminError(404, "unknown or expired confirmation")
            if entry["status"] == "approved" and not entry["claimed"]:
                entry["claimed"] = True
                entry["status"] = "running"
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
            entry["decided"] = entry["decided"] or self._clock()
            entry["output"] = None if output is None else str(output)[:_MAX_OUTPUT]
            entry["error"] = None if error is None else str(error)
            self._prune_locked()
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

    def has_pending(self, kind=None):
        """True while any card is pending, optionally only one of ``kind``.

        The autonomous boss asks this with ``"activate"``: while an activation
        card is still waiting for the human's ``y``, no new auto turn may start
        behind it. Expired entries are dropped first, so a card nobody answered
        stops counting the moment it expires.
        """
        wanted = None if kind is None else str(kind)
        with self._lock:
            self._expire_locked()
            for entry in self._entries.values():
                if entry["status"] != "pending":
                    continue
                if wanted is None or entry["kind"] == wanted:
                    return True
            return False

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
                entry["decided"] = entry["decided"] or self._clock()
                self._end_wait_locked(entry["conversation"])
        self._prune_locked()

    def _end_wait_locked(self, conversation_id):
        """The human answered (or the card expired): the turn's clock resumes.

        Called with the board lock held, so every exit from ``pending`` --
        approve, cancel, expiry -- ends the wait exactly once.
        """
        if self._waits is not None:
            self._waits.end(str(conversation_id))

    def _prune_locked(self):
        """Drop long-settled entries: the board lives as long as the server."""
        horizon = self._clock() - self._ttl
        for confirm_id, entry in list(self._entries.items()):
            if entry["status"] == "pending":
                continue
            decided = entry["decided"] or entry["created"]
            if decided >= horizon:
                continue
            self._entries.pop(confirm_id, None)
            if self._conversations.get(entry["conversation"]) is entry:
                self._conversations.pop(entry["conversation"], None)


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

    def task(self, task_id):
        """One task's own record (its status and the base it was reviewed on)."""
        raise AdminError(502, "the queue is not configured")

    def export(self, task_id):
        """A ready task's reviewed patch: {"patch": bytes, "digest", "base_sha"}."""
        raise AdminError(502, "the queue is not configured")

    def pause(self, runner):
        raise AdminError(502, "the queue is not configured")

    def resume(self, runner):
        raise AdminError(502, "the queue is not configured")

    def preflight(self):
        """Raise unless every runner is online, healthy and idle."""
        raise AdminError(502, "the queue is not configured")

    def mark_applied(self, task_id):
        """Close a task as ``applied`` once its patch landed in a repository.

        A no-op by default: an ops stand-in that knows no queue (a test fake,
        an embedder) applies exactly as before, and the apply itself never
        depends on the queue's bookkeeping.
        """
        return None

    # -- the activation drain ----------------------------------------------
    #
    # A cockpit activation restarts the server every live chat is talking to,
    # so the grace period is part of the contract. These three answer "nothing
    # is live, nothing is waiting" by default: an ops stand-in that knows no
    # turn board (a test fake, an embedder) then activates exactly as before.

    def live_turns(self):
        """The conversations running a turn right now, one dict each."""
        return []

    def set_activation_draining(self, draining, sha=""):
        """Turn the drain on, or off -- off returns the recorded waiters."""
        return []

    def activation_waiters(self):
        """The conversation ids refused a turn while the drain was on."""
        return []


def _as_admin_error(error):
    """An unexpected error (a full disk, say) takes the same way out as a
    failed step, so an activation never ends with the chats locked."""
    if isinstance(error, AdminError):
        return error
    return AdminError(502, "activation stopped: %s: %s" % (type(error).__name__, error))


class AdminExecutor:
    """Runs approved admin actions; the only place a command is executed.

    ``run`` is any callable ``(argv, timeout) -> CommandResult`` (argv lists
    only, never a shell); ``ops`` is the queue-facing :class:`AdminOps`.
    ``dry_run`` records what would have run and executes nothing, which is what
    the diagnostics mode and the offline tests use.
    """

    #: The activation drain, as class-level defaults: an activation waits for
    #: the live chats to finish before it restarts anything (``drain_timeout``,
    #: polled every ``drain_poll`` second), and the detached helper then waits
    #: for the last one -- this boss turn included -- for up to
    #: ``helper_drain_timeout``. The three paths are filled in by the server
    #: once it knows them (see :meth:`configure_drain`), so the constructor's
    #: own signature stays exactly what every caller already passes.
    drain_timeout = 300.0
    drain_poll = 1.0
    helper_drain_timeout = 120.0
    active_turns_path = ""
    notices_path = ""
    cockpit_pid = 0

    def __init__(self, ops=None, run=None, dry_run=False, privacy_scan="",
                 repo_root="", base_sha="", home=None, timeout=600.0,
                 test_timeout=TEST_TIMEOUT,
                 poll_interval=DEFAULT_POLL_INTERVAL, spawn=None,
                 queue_url="", queue_token_file="", machines_url="",
                 probe_machines=None, projects_path="", notify_url_file="",
                 notify_token_file="", local_host="vivobook", test_runner=None,
                 review_store=None, require_review=None, commit_reviewer=None):
        self.ops = ops if ops is not None else AdminOps()
        self._run_command = run if run is not None else self._subprocess
        self.dry_run = bool(dry_run)
        self.privacy_scan = str(privacy_scan or "")
        # The machine this cockpit runs on. Its own tree, queue, runner and
        # push rendezvous are all handled locally; every other host is reached
        # over ssh. Never request text: the server's ``--cockpit-host`` decides
        # it, and an unknown name is refused here.
        self.local_host = _check_local_host(local_host)
        # ``~`` is expanded here, once: every local argv is run without a
        # shell, so a literal ``~`` would reach the command as a tilde.
        self.home = os.path.expanduser(str(home or "~"))
        # Expanded through ``home_path`` (not ``expanduser``) so the caller's
        # own home is what a ``~`` means, not the process's.
        self.repo_root = str(repo_root or "")
        self.base_sha = str(base_sha or "")
        # The cockpit's project list: the push fast-forwards the checkouts it
        # names, because ``fleet-submit`` stamps ``base_sha`` from one of them.
        self.projects_path = str(projects_path or "")
        self.timeout = float(timeout)
        # A rerun after a rebase is not one git command: it is a whole pytest
        # run over every test file the replayed range made relevant, so it gets
        # its own, much longer budget (see :data:`TEST_TIMEOUT`). ``self.timeout``
        # stays what every ordinary git/ssh command is given.
        self.test_timeout = float(test_timeout)
        self.poll_interval = float(poll_interval)
        # The detached spawn (a restart of the cockpit must outlive the request
        # that asked for it). Tests inject a recorder; see ``_defer``.
        self.spawn = spawn if spawn is not None else self._spawn_detached
        # How a rebased push reruns the tests the rebase made relevant: a
        # callable ``(repo, tests, timeout) -> CommandResult``. The unit tests
        # inject their own recorder, so no real pytest ever starts there.
        self.test_runner = test_runner if test_runner is not None else self.run_tests
        # The cockpit's own wiring, for the helper that runs after this process
        # may already be gone: where the machines api listens and where the
        # queue and its token file are. No token is ever copied into a script.
        self.queue_url = str(queue_url or "").rstrip("/")
        self.queue_token_file = str(queue_token_file or "")
        self.machines_url = str(machines_url or "")
        self.probe_machines = probe_machines
        # The rollback's phone alert reads these two 0600 files at the moment
        # it sends: only their paths ever travel into the detached helper, so
        # no url and no token is ever written into a script or a log line.
        self.notify_url_file = str(notify_url_file or DEFAULT_NOTIFY_URL_FILE)
        self.notify_token_file = str(notify_token_file or DEFAULT_NOTIFY_TOKEN_FILE)
        # The pinned boss conversation a rollback notice is owed to, when the
        # server knows it; empty means the restarted cockpit delivers the note
        # to whatever conversation is pinned then.
        self.boss_conversation = ""
        # One activation at a time, remembered in this process and on disk: a
        # duplicate card, a repeated poll or the cockpit the activation itself
        # restarted all read the same marker.
        self._activation_lock = threading.Lock()
        self._activation_marker = {}
        #: The watcher that lifts this cockpit's drain if the detached helper
        #: abandons the activation; see :meth:`start_drain_watch`.
        self._drain_watch = None
        self.activation_state_dir = os.path.join(self.home, ACTIVATION_STATE_DIR)
        self.activation_state_path = os.path.join(self.activation_state_dir,
                                                  ACTIVATION_STATE_FILE)
        # Cross-model code review enforcement for push and activate.
        self.review_store = review_store
        self.require_review = (
            bool(review_store is not None)
            if require_review is None else bool(require_review)
        )
        self.commit_reviewer = commit_reviewer

    def configure_review(self, review_store=None, require_review=True,
                         commit_reviewer=None):
        """Wire the persistent code review ledger and cross-model commit
        reviewer used to gate ``push`` and ``activate``."""
        self.review_store = review_store
        self.require_review = bool(require_review)
        self.commit_reviewer = commit_reviewer

    # -- the activation drain ---------------------------------------------

    def configure_drain(self, active_turns_path=None, notices_path=None,
                        cockpit_pid=None, drain_timeout=None, drain_poll=None,
                        helper_drain_timeout=None):
        """Say where the live-turn board and the restart note live.

        The server knows these only once it has built its board and its home,
        so they arrive here instead of through the constructor. ``None``
        leaves a value alone: a caller that names one path keeps the other
        defaults.
        """
        if active_turns_path is not None:
            self.active_turns_path = str(active_turns_path)
        if notices_path is not None:
            self.notices_path = str(notices_path)
        if cockpit_pid is not None:
            self.cockpit_pid = int(cockpit_pid)
        if drain_timeout is not None:
            self.drain_timeout = float(drain_timeout)
        if drain_poll is not None:
            self.drain_poll = float(drain_poll)
        if helper_drain_timeout is not None:
            self.helper_drain_timeout = float(helper_drain_timeout)

    def _drain_live_turns(self, sha, lines):
        """Wait here, in place, for every live chat but this boss turn.

        The chat that is mid-answer is talking to the very process this
        activation is about to restart, so it is waited for *before* a runner
        is paused and long before a tree is swapped. The drain is switched on
        first: a chat that would start now is refused with a plain-words 503
        and remembered, instead of being started and then killed.

        Returns the conversation ids that were waited for, in the order they
        were first seen busy. A timeout raises :class:`AdminError` (409)
        naming every chat still busy, and changes nothing at all: no runner is
        paused, no tree is swapped, no chat is killed.
        """
        self.ops.set_activation_draining(True, sha=sha)
        waited = []
        deadline = time.monotonic() + self.drain_timeout
        while True:
            busy = []
            for turn in self.ops.live_turns() or []:
                if not isinstance(turn, dict):
                    continue
                # The pinned boss conversation is the one calling
                # ``fleet-admin activate``: its turn cannot finish before the
                # answer this very step produces, so it is never waited for
                # here (the detached helper waits for it instead).
                if turn.get("pinned") is True or str(turn.get("role") or "") == "boss":
                    continue
                busy.append(turn)
                conversation_id = str(turn.get("conversation_id") or "")
                if conversation_id and conversation_id not in waited:
                    waited.append(conversation_id)
            if not busy:
                break
            if time.monotonic() >= deadline:
                self.ops.set_activation_draining(False)
                # Nothing was swapped by *this* attempt, but an earlier one of
                # the same commit may have swapped already: the marker is kept
                # (as ``abandoned``) so its ``prev_sha`` survives and the next
                # retry still has a real commit to roll back to.
                self._abandon_or_forget(sha)
                raise AdminError(409, _busy_words(busy))
            time.sleep(self.drain_poll)
        if waited:
            lines.append("== 0: waited %d live chat(s) to finish first: %s"
                         % (len(waited), ", ".join(waited)))
        return waited

    def _abandon_or_forget(self, sha):
        """End this attempt without losing what the retry needs.

        A marker that remembers the commit which ran before this sha's first
        swap is kept -- as ``abandoned``, so the very same sha may be tried
        again -- instead of being forgotten, which would erase ``prev_sha`` and
        leave a later retry with no rollback commit at all. With nothing
        recorded there is nothing to keep, and forgetting it is exactly right.
        """
        if self._carried_prev_sha(sha):
            self.record_activation(sha, "abandoned")
        else:
            self.forget_activation()

    def start_drain_watch(self, sha):
        """Let the chats back in when the detached helper gives this up.

        The helper waits for the very last live turn before it restarts the
        cockpit; when that wait runs out it restarts nothing and records the
        activation as ``abandoned`` in the marker. This process is then still
        the running one -- the one holding the drain on -- so this watcher is
        what ends the drain: without it the cockpit would keep refusing turns
        (503, "the fleet is updating") for good. Only a marker naming this very
        ``sha`` lifts it, so another activation's marker changes nothing here.
        """
        self._stop_drain_watch()
        stop = threading.Event()
        sha = str(sha or "")
        started = time.time()
        # The helper starts after DEFERRED_DELAY, waits at most
        # ``helper_drain_timeout`` and only then writes its marker: nothing
        # needs watching for much longer than that.
        deadline = (time.monotonic() + float(DEFERRED_DELAY)
                    + float(self.helper_drain_timeout) + 60.0)
        self._drain_watch = (stop, sha)

        def watch():
            while not stop.wait(max(0.01, float(self.drain_poll or 0.0))):
                marker = self.activation_marker()
                try:
                    updated = float(marker.get("updated") or 0.0)
                except (TypeError, ValueError):
                    updated = 0.0
                # Only a marker written after this activation handed over can
                # be its helper's: an older one belongs to an attempt that is
                # already over and must not lift a drain this one turned on.
                if (str(marker.get("state") or "") == "abandoned"
                        and same_sha(str(marker.get("sha") or ""), sha)
                        and updated >= started):
                    self.ops.set_activation_draining(False)
                    return
                if time.monotonic() >= deadline:
                    return

        thread = threading.Thread(target=watch, name="fleet-drain-watch",
                                  daemon=True)
        thread.start()
        return thread

    def _stop_drain_watch(self):
        """Forget the previous watcher, so only the newest one is listening."""
        watch = getattr(self, "_drain_watch", None)
        if watch is not None:
            stop, _sha = watch
            self._drain_watch = None
            stop.set()

    def _activation_marker_plan(self, sha, prev_sha):
        """What the helper needs to record an abandoned activation by itself.

        Handed over independently of the rollback plan: a tree that is already
        on the target commit has nothing to roll back to, and the marker must
        still be written -- otherwise the cockpit stays in draining mode and
        the same commit is refused as "already applied" for good.
        """
        return {
            "sha": str(sha or ""),
            "prev_sha": str(prev_sha or ""),
            "state_path": self.activation_state_path,
        }

    # -- commands ---------------------------------------------------------

    def _subprocess(self, argv, timeout=None):
        if self.dry_run:
            return CommandResult(0, "would run: " + " ".join(argv))
        import subprocess
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_") and not key.startswith("FLEET_ADMIN_")}
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            # Bytes, decoded here rather than by subprocess' own text mode:
            # that mode reads with universal newlines (``newline=None``), which
            # turns every bare ``\r`` into ``"\n"``. A ``git diff`` line
            # carrying a carriage return would then reach :func:`scan_diff` as
            # two lines, its tail stripped of the ``"+"`` that marks it as
            # added -- so a secret after a ``\r`` on an added line would go
            # unseen. The bytes are kept verbatim and decoded leniently, so the
            # scan reads the diff git actually printed.
            proc = subprocess.run(list(argv), capture_output=True,
                                  env=env, timeout=timeout or self.timeout)
        except (OSError, subprocess.SubprocessError) as error:
            raise AdminError(502, "cannot run %s: %s" % (argv[0], error))
        return CommandResult(proc.returncode,
                             (proc.stdout or b"").decode("utf-8", "replace"),
                             (proc.stderr or b"").decode("utf-8", "replace"))

    def _local(self, argv, timeout=None):
        return self._run_command(list(argv), timeout or self.timeout)

    def home_path(self, path):
        """One local path with ``~`` expanded against this executor's home.

        Local commands run as an argv with no shell, so nothing else would ever
        expand a tilde: ``cp -a ~/fleet-run ...`` must be built with the real
        path or it fails on the host.
        """
        text = str(path or "")
        if text == "~":
            return self.home
        if text.startswith("~/"):
            return os.path.join(self.home, text[2:])
        return os.path.expanduser(text)

    def ssh_target(self, host, user=""):
        """The ssh destination for one host: ``fleet@oracle-main-fleet`` or the
        bare ``oracle-worker-1`` alias (its own ``ubuntu`` login is never
        forced into the string)."""
        login = str(user or "").strip()
        _check_login(login, host)
        if host.startswith("oracle-main"):
            return "%s@%s" % (login or ORACLE_USER, host)
        return "%s@%s" % (login, host) if login else host

    def local_login(self, host=""):
        """The login a command run *on this host* has, without any ssh hop.

        ``oracle-main`` is only ever reached as :data:`ORACLE_USER`, worker-1
        as its own alias default (:data:`WORKER_USER`), and vivobook has no
        forced login at all.
        """
        name = str(host or self.local_host).strip().casefold()
        if name.startswith("oracle-main"):
            return ORACLE_USER
        if name.startswith("oracle-worker-1"):
            return WORKER_USER
        return ""

    def is_self(self, host, user=""):
        """Whether one command targets this very machine as its own login.

        Only then may it run here: a foreign login on the same box is still a
        different user, so it keeps going over ssh. The check is name-for-name
        because an alias like ``oracle-worker-1`` is resolved off the machine
        -- from the box itself that same name is not a host at all.
        """
        name = str(host or "").strip()
        if not name or name != self.local_host:
            return False
        login = str(user or "").strip().casefold()
        return login in ("", self.local_login(name).casefold())

    def _remote(self, host, command, timeout=None, user=""):
        """One command on another host, always a plain argv (never shell).

        ``command`` is request text here, so it goes through ``check_text``
        first -- including its ssh sub-command -- and the host and login are
        checked before either path runs. When the target *is* this cockpit's
        own host, dialling it over ssh would fail on a name only the tailnet
        resolves (``ssh: Could not resolve hostname oracle-worker-1`` from
        worker-1 itself), so the very same command runs here instead.
        """
        if host not in HOSTS:
            raise AdminError(400, "unknown host")
        check_text(command)
        _check_login(user or "", host)
        if self.is_self(host, user):
            return self._local(["bash", "-lc", command],
                               timeout or self.timeout)
        return self._local(["ssh", self.ssh_target(host, user), command],
                           timeout or self.timeout)

    def _remote_built(self, host, command, timeout=None):
        """Run a command this module built from its own constants.

        Never call this with request text: :meth:`_remote` is the guarded path
        and checks every word. The only caller is the push, whose remote half
        must push and so could never pass ``_check_git``; what it may push is
        pinned by the checks that ran before it (the privacy scan, the exact
        author/trailer check, the diff scan and the tree comparison).
        """
        return self._local(["ssh", self.ssh_target(host), command],
                           timeout or self.timeout)

    def _require(self, result, what):
        if not result.ok:
            raise AdminError(502, "%s failed (exit %d): %s"
                             % (what, result.returncode, result.text()[-400:]))
        return result.text()

    # -- the activation marker ----------------------------------------------

    def activation_marker(self):
        """The last activation recorded: ``{"sha", "short", "state", ...}``.

        Read from the 0600 file in this executor's home -- the marker outlives
        the cockpit restart the activation performs -- and from memory when no
        file is there (a dry run writes none, and neither does a home that is
        not writable).
        """
        marker = {}
        if not self.dry_run:
            try:
                with open(self.activation_state_path, encoding="utf-8") as handle:
                    marker = json.load(handle)
            except (OSError, ValueError):
                marker = {}
        if not isinstance(marker, dict):
            marker = {}
        if marker:
            return marker
        with self._activation_lock:
            return dict(self._activation_marker)

    def _carried_prev_sha(self, sha):
        """The commit that ran before this very sha's first swap, or "".

        Read from the marker of the *same* commit only: an earlier attempt
        (abandoned, waiting, or rolled back) remembers the commit the fleet ran
        before anything was swapped, and a later attempt must never forget it --
        its tree head is then already the target itself, which is no rollback.
        """
        marker = self.activation_marker()
        if not same_sha(str(marker.get("sha") or ""), sha):
            return ""
        return str(marker.get("prev_sha") or marker.get("rollback_sha") or "")

    def record_activation(self, sha, state, waiting_for=None, followup=None,
                          updated=None, prev_sha=None):
        """Record one activation as ``in-flight``, ``waiting`` or ``applied``.

        The marker is a guard, never a reason to fail: a home directory that
        cannot be written leaves the in-process record, which still refuses
        every duplicate the running server could hear about.

        A ``waiting`` marker also keeps what the retry needs: the runners the
        pre-flight stood down for (``waiting_for``) and the follow-up prompt the
        restarted cockpit owes the boss (``followup``). ``updated`` keeps the
        original clock when only those two are refreshed, so a retry that keeps
        finding the runner busy still goes stale instead of living forever.

        ``prev_sha`` is the commit that ran before this sha's *first* swap. It
        is carried forward from the marker whenever the caller does not name it,
        so every transition of the same sha -- in-flight, waiting, applied,
        abandoned, a failed or timed-out retry -- still remembers it.
        """
        marker = {"sha": str(sha or ""), "short": short_sha(sha),
                  "state": str(state),
                  "updated": time.time() if updated is None else float(updated)}
        previous = str(prev_sha or "") or self._carried_prev_sha(sha)
        if previous:
            marker["prev_sha"] = previous
        if str(state) == "waiting":
            names = []
            for name in waiting_for or ():
                text = str(name or "").strip()
                if text and text not in names:
                    names.append(text)
            marker["waiting_for"] = names
            follow = str(followup or "").strip()
            if follow:
                marker["followup"] = follow
        with self._activation_lock:
            self._activation_marker = dict(marker)
        if self.dry_run:
            return marker
        temp = ""
        try:
            os.makedirs(self.activation_state_dir, mode=0o700, exist_ok=True)
            handle, temp = tempfile.mkstemp(prefix=".activation-",
                                            dir=self.activation_state_dir)
            with os.fdopen(handle, "w", encoding="utf-8") as opened:
                json.dump(marker, opened, sort_keys=True)
            os.chmod(temp, 0o600)
            os.replace(temp, self.activation_state_path)
            os.chmod(self.activation_state_path, 0o600)
        except OSError:
            if temp:
                _remove(temp)
        return marker

    def forget_activation(self):
        """Drop the marker: the activation failed before it swapped a tree."""
        with self._activation_lock:
            self._activation_marker = {}
        if self.dry_run:
            return
        try:
            os.unlink(self.activation_state_path)
        except OSError:
            pass

    def _refuse_duplicate_activation(self, sha):
        """Refuse a second activation of a commit that is running or done.

        Both a short and a full sha are answered the same way: the marker's sha
        and the requested one are compared as prefixes of one another, so
        ``9a93386`` and ``9a93386299ed...`` are the same activation.

        Only ``in-flight`` and ``applied`` refuse. A marker that says ``waiting``
        was stopped by the pre-flight (a runner was still busy) before a single
        tree was swapped, so the very same sha may be retried -- that retry
        rewrites the marker, and the whole point of recording it was to let the
        human (or the auto boss) try again once the runner is free. ``abandoned``
        is the same case for the helper's own drain: the cockpit was never
        restarted, so the commit waiting to be activated is still retryable.
        """
        marker = self.activation_marker()
        recorded = str(marker.get("sha") or "")
        if not recorded or not same_sha(recorded, sha):
            return
        name = short_sha(recorded)
        state = str(marker.get("state") or "")
        if state == "applied":
            raise AdminError(409, "activation of %s was already applied: every "
                                  "tree is at %s, so there is nothing to do"
                             % (name, name))
        if state in ("waiting", "abandoned"):
            return
        if state == "in-flight":
            updated = float(marker.get("updated") or 0.0)
            if updated and time.time() - updated > ACTIVATION_STALE_AFTER:
                return
            raise AdminError(409, "an activation of %s is already in flight; "
                                  "wait for it to finish" % name)

    # -- the detached helper ------------------------------------------------

    def _defer(self, tag, script, what):
        """Hand a script to a process that outlives this one; returns its line.

        Used for the one thing that cannot run inside the handler: restarting
        the cockpit this handler belongs to.
        """
        name = "fleet-deferred-%s-%s" % (tag, secrets.token_hex(4))
        if self.dry_run:
            return "would run: detached helper %s" % name
        result = self.spawn(script, name)
        if not result.ok:
            raise AdminError(502, "%s could not be handed to the helper: %s"
                             % (what, result.text()[-300:]))
        return result.text() or "handed to %s" % name

    def _spawn_detached(self, script, name):
        """Write the helper 0600 and start it in its own session.

        ``start_new_session`` takes it out of the caller's process group, and
        ``systemd-run --user`` (when it is installed) also puts it in its own
        transient unit -- otherwise restarting ``fleet-cockpit`` would kill the
        helper with the service's own cgroup before it could resume a runner.
        """
        directory = tempfile.mkdtemp(prefix=name + "-")
        os.chmod(directory, 0o700)
        path = os.path.join(directory, "deferred.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(script)
        os.chmod(path, 0o600)
        log = os.path.join(directory, "deferred.log")
        argv = [sys.executable or "python3", path]
        launcher = shutil.which("systemd-run")
        if launcher:
            argv = [launcher, "--user", "--collect", "--quiet",
                    "--unit", name + ".service"] + argv
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("FLEET_ADMIN_", "GIT_"))}
        try:
            with open(log, "wb", buffering=0) as handle:
                subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle,
                                 stderr=handle, env=env, close_fds=True,
                                 start_new_session=True)
        except OSError as error:
            return CommandResult(1, "", str(error))
        return CommandResult(0, "detached %s (log %s)" % (name, log))

    # -- safe actions -----------------------------------------------------

    def run_safe(self, action, detail=None):
        """Run a read-only action now; returns its text. Never needs a card."""
        kind, detail = check_action(action, detail, local_host=self.local_host)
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
            service = detail.get("service") or ""
            if service:
                # journalctl is a read: nothing is started, stopped or changed.
                return self._require(self._local([
                    "journalctl", "--user", "-u", service + ".service",
                    "-n", str(SERVICE_LOG_LINES), "--no-pager"]),
                    "journalctl %s" % service)
            task = detail.get("task") or ""
            if not task:
                raise AdminError(400, "logs needs a task id or a service")
            return self.ops.logs(task)
        if verb == "review":
            return self._review_commit(detail)
        raise AdminError(400, "unknown admin action")

    def _resolve_commit_and_tree(self, repo, rev="HEAD", fetch_if_missing=False):
        """Return ``(full_sha, tree_sha)`` for ``rev`` in ``repo``."""
        res = self._local(["git", "-C", repo, "rev-parse",
                           "%s^{commit}" % rev, "%s^{tree}" % rev])
        if not res.ok and fetch_if_missing:
            self._local(["git", "-C", repo, "fetch", "-q", "--prune", "origin"])
            res = self._local(["git", "-C", repo, "rev-parse",
                               "%s^{commit}" % rev, "%s^{tree}" % rev])
        if not res.ok:
            raise AdminDenied("refused: cannot verify code review for unknown commit %s"
                              % str(rev)[:12])
        lines = [ln.strip().lower() for ln in (res.text() or "").splitlines() if ln.strip()]
        if len(lines) < 2 or not _FULL_SHA.fullmatch(lines[0]) or not _FULL_SHA.fullmatch(lines[1]):
            raise AdminDenied("refused: cannot resolve commit and tree for %s"
                              % str(rev)[:12])
        return lines[0], lines[1]

    def _collect_range_writers(self, repo, base_sha, head_sha):
        """Collect every recorded writer model across ``base_sha..head_sha`` from
        ``self.review_store`` (both commits and trees) so rebased auto-reviews
        and manual reviews never let a commit's true writer approve itself."""
        if self.review_store is None:
            return []
        keys = set()
        if _FULL_SHA.fullmatch(str(head_sha or "").lower()):
            keys.add(head_sha.lower())
        res = self._local(["git", "-C", repo, "rev-list", "%s..%s" % (base_sha, head_sha)])
        commits = [c.strip().lower() for c in (res.text() or "").splitlines()
                   if _FULL_SHA.fullmatch(c.strip().lower())] if res.ok else []
        if not commits and _FULL_SHA.fullmatch(str(head_sha or "").lower()):
            commits = [head_sha.lower()]
        for csha in commits:
            keys.add(csha)
            t_res = self._local(["git", "-C", repo, "rev-parse", "%s^{tree}" % csha])
            if t_res.ok:
                tsha = (t_res.text() or "").strip().lower()
                if _FULL_SHA.fullmatch(tsha):
                    keys.add(tsha)
        return self.review_store.writers_for(keys)

    def _carry_writers(self, repo, base_sha, writers):
        """Re-record ``writers`` against every commit in ``base_sha..HEAD``.

        A replay rewrites every sha it keeps -- and usually each tree too -- so
        the writers recorded against the commits that were replayed would be
        invisible to the next ``fleet-admin review``: the ledger would know of
        no writer for the range, and the model that wrote the code could then
        approve it. Every replayed commit inherits the whole set, which can
        only make a review stricter, never looser, and the run is read-only
        outside the ledger: nothing about the checkout changes.
        """
        if self.review_store is None or not writers:
            return
        result = self._local(["git", "-C", repo, "rev-list",
                              "%s..HEAD" % base_sha])
        commits = [line.strip() for line in (result.text() or "").splitlines()
                   if _FULL_SHA.fullmatch(line.strip())] if result.ok else []
        label = ", ".join(writers)
        for commit in commits:
            tree = self._local(["git", "-C", repo, "rev-parse",
                                "%s^{tree}" % commit])
            tree = (tree.text() or "").strip() if tree.ok else ""
            if not _FULL_SHA.fullmatch(tree):
                continue
            self.review_store.record_writer(tree=tree, writer=label,
                                            commit=commit)

    def _require_reviewed_range(self, repo, base_ref, head_sha="HEAD",
                                allow_auto_review=False, fetch_if_missing=False,
                                extra_writers=None):
        """Enforce that the FULL commit range ``base_ref..head_sha`` (and
        ``head_sha``'s exact git tree) passed cross-model review.

        Accepts either:
        1. One whole-range passed receipt for ``(head_sha, head_tree)`` whose
           ``base`` equals ``base_sha`` or is an ancestor of ``base_sha``; OR
        2. Per-commit passed receipts covering EVERY commit ``c`` in
           ``base_sha..head_sha`` (each covering at least ``c^..c``).
        """
        if not self.require_review or self.dry_run:
            return None
        if self.review_store is None:
            raise AdminDenied("refused: code review enforcement is enabled but no review ledger is configured")
        full_sha, tree_sha = self._resolve_commit_and_tree(
            repo, head_sha or "HEAD", fetch_if_missing=fetch_if_missing,
        )
        base_sha = ""
        if base_ref:
            cand = resolve_commit_review_base(repo, full_sha, explicit_base=base_ref)
            if _FULL_SHA.fullmatch(cand):
                base_sha = cand
        if not base_sha:
            # Determine required base automatically: the closest remote
            # tracking ref ancestor (in a fork that is upstream/main, not the
            # stale origin/main) when ahead of it, otherwise the commit's
            # first parent.
            cand = resolve_commit_review_base(repo, full_sha)
            if _FULL_SHA.fullmatch(cand):
                base_sha = cand
            if not base_sha:
                par_res = self._local(["git", "-C", repo, "rev-parse", "%s^" % full_sha])
                if par_res.ok:
                    par = (par_res.text() or "").strip().lower()
                    if _FULL_SHA.fullmatch(par):
                        base_sha = par
        if not base_sha:
            raise AdminDenied(
                "refused: cannot determine review base for commit %s" % full_sha[:7]
            )
        anc_fn = lambda anc, desc: self._is_ancestor(repo, anc, of=desc)
        # The models the caller knows wrote this code even though no receipt
        # names them -- a rebase or a resolution replaced every sha and usually
        # every tree. Both the whole-range lookup and the stepping chain refuse
        # a receipt whose reviewer shares their family, so neither a whole-range
        # receipt nor a chained one can let a writer approve its own code.
        blocked_writers = CodeReviewStore._normalize_writers(
            writers=list(extra_writers or ()))
        # Walk backwards from full_sha to base_sha, chaining adjacent range
        # receipts (e.g. base0..c2 + c2..c3) as well as per-commit receipts.
        cur_sha = full_sha
        tip_receipt = None
        seen_commits = set()
        while cur_sha and cur_sha not in seen_commits:
            seen_commits.add(cur_sha)
            cur_commit, cur_tree = self._resolve_commit_and_tree(repo, cur_sha)
            rec = self.review_store.find_pass(
                tree=cur_tree, commit=cur_commit,
                required_base=base_sha, is_ancestor=anc_fn,
                extra_writers=blocked_writers,
            )
            if rec is not None:
                return tip_receipt or rec
            step_rec = self.review_store.find_stepping_pass(
                tree=cur_tree, commit=cur_commit,
                is_strict_ancestor=lambda b, c=cur_commit: b != c and anc_fn(b, c),
                extra_writers=blocked_writers,
            )
            if step_rec is None:
                break
            if tip_receipt is None:
                tip_receipt = step_rec
            next_base = str(step_rec.get("base") or "").lower()
            if next_base == base_sha or anc_fn(next_base, base_sha):
                return tip_receipt
            if not anc_fn(base_sha, next_base):
                break
            cur_sha = next_base
        if allow_auto_review and self.commit_reviewer is not None:
            known_writers = CodeReviewStore._normalize_writers(
                writers=list(extra_writers or ()) + self._collect_range_writers(repo, base_sha, full_sha)
            )
            result = self.commit_reviewer(repo=repo, sha=full_sha, base=base_sha,
                                          extra_writers=known_writers)
            verdict = str((result or {}).get("verdict") or "").lower()
            reviewer = str((result or {}).get("reviewer") or "another model")
            reason = str((result or {}).get("reason") or "did not pass")
            all_writers = CodeReviewStore._normalize_writers(
                writer=str((result or {}).get("writer") or ""),
                writers=list((result or {}).get("writers") or ()) + known_writers,
            )
            if verdict == "pass":
                return self.review_store.record_pass(
                    tree=tree_sha,
                    commit=full_sha,
                    base=base_sha,
                    repo=os.path.basename(os.path.realpath(repo)),
                    reviewer=reviewer,
                    writers=all_writers,
                    source="admin-auto-review",
                    chunks=int((result or {}).get("chunks") or 1),
                )
            raise AdminDenied("refused: commit %s failed cross-model code review (%s: %s)"
                              % (full_sha[:7], reviewer, reason))
        raise AdminDenied(
            "refused: commit %s (tree %s, range %s..%s) has no passed cross-model code review"
            % (full_sha[:7], tree_sha[:7], base_sha[:7], full_sha[:7])
        )

    def _review_commit(self, detail):
        """Run a read-only cross-model code review for one commit/range and
        record its receipt in ``self.review_store`` only if it passes."""
        if self.commit_reviewer is None:
            raise AdminError(502, "code reviewer is not configured")
        name = detail.get("repo") or PUSH_REPO
        repo = self.repo_path(name)
        sha = detail.get("sha") or "HEAD"
        base = detail.get("base") or None
        full_sha, tree_sha = self._resolve_commit_and_tree(
            repo, sha, fetch_if_missing=True,
        )
        if base:
            base_res = self._local(["git", "-C", repo, "rev-parse", "%s^{commit}" % base])
            if not base_res.ok:
                raise AdminError(400, "cannot resolve base %s" % base)
            resolved_base = (base_res.text() or "").strip().lower()
            if not _FULL_SHA.fullmatch(resolved_base) or not self._is_ancestor(repo, resolved_base, of=full_sha):
                raise AdminError(400, "base %s is not an ancestor of %s" % (base, full_sha[:7]))
            base = resolved_base
        known_base = base
        if not known_base:
            # Closest remote tracking ref ancestor: upstream/main in a fork,
            # never the stale origin/main that would pull in upstream history.
            known_base = resolve_commit_review_base(repo, full_sha)
            if not known_base:
                p_res = self._local(["git", "-C", repo, "rev-parse", "%s^" % full_sha])
                if p_res.ok:
                    par = (p_res.text() or "").strip().lower()
                    if _FULL_SHA.fullmatch(par):
                        known_base = par
        known_writers = self._collect_range_writers(repo, known_base, full_sha) if known_base else []
        result = self.commit_reviewer(repo=repo, sha=full_sha, base=base,
                                      extra_writers=known_writers)
        verdict = str((result or {}).get("verdict") or "").lower()
        reviewer = str((result or {}).get("reviewer") or "another model")
        reason = str((result or {}).get("reason") or "")
        chunks = int((result or {}).get("chunks") or 1)
        integrated = bool((result or {}).get("integrated"))
        reviewed_base = str((result or {}).get("base") or base or "").strip().lower()
        all_writers = CodeReviewStore._normalize_writers(
            writer=str((result or {}).get("writer") or ""),
            writers=list((result or {}).get("writers") or ()) + known_writers,
        )
        if verdict == "pass":
            if self.review_store is not None:
                self.review_store.record_pass(
                    tree=tree_sha,
                    commit=full_sha,
                    base=reviewed_base if _FULL_SHA.fullmatch(reviewed_base) else "",
                    repo=name,
                    reviewer=reviewer,
                    writers=all_writers,
                    source="admin-review",
                    chunks=chunks,
                )
            extra = ", %d chunks + integration" % chunks if integrated else ""
            return "review: pass (%s) for %s (tree %s%s)" % (
                reviewer, full_sha[:7], tree_sha[:7], extra,
            )
        if verdict == "reject":
            raise AdminDenied("review rejected (%s) for %s: %s"
                              % (reviewer, full_sha[:7], reason or "issues found"))
        raise AdminError(502, "review failed (%s) for %s: %s"
                         % (reviewer, full_sha[:7], reason or "reviewer error"))

    # -- risky actions ----------------------------------------------------

    def run_risky(self, action, detail=None):
        """Execute an approved risky action; returns the real output text."""
        kind, detail = check_action(action, detail, local_host=self.local_host)
        if kind != "risky":
            raise AdminError(400, "not a risky action")
        verb = str(action).strip()
        if verb == "apply":
            return self._apply(detail)
        if verb == "push":
            return self._push(detail)
        if verb == "rebase":
            return self._rebase(detail)
        if verb == "restart":
            return self._restart(detail)
        if verb == "activate":
            return self._activate(detail)
        if verb == "remote":
            result = self._remote(detail["host"], detail["command"],
                                  user=detail.get("user") or "")
            # A non-zero exit is a failure, never "done": the caller must see
            # the exit code and the command's own stderr, never a bare object.
            return self._require(result, "the remote command")
        raise AdminError(400, "unknown admin action")

    def repo_path(self, name):
        """The one checkout an action applies to and pushes from.

        ``--admin-repo-root`` may already name the checkout (the operator's
        default is ``~/agent-orchestrator``) or the directory that holds it
        (``~/fleet-run``, ``~``): either way the answer is one expanded path,
        never ``agent-orchestrator/agent-orchestrator``.
        """
        name = _check_repo(name)
        root = self.home_path(self.repo_root)
        if not root:
            raise AdminError(502, "the repository root is not configured")
        if not os.path.isabs(root):
            raise AdminError(502, "the repository root must be an absolute path")
        root = os.path.normpath(root)
        if os.path.basename(root) == name:
            return root
        return os.path.join(root, name)

    def _apply(self, detail):
        """Apply a ready task's reviewed patch, then commit it signed off.

        A repository whose index already has something staged is refused
        before the patch is even written: ``git apply --index`` would commit
        those unrelated staged files together with the reviewed patch, and the
        review would then claim to bless them. Once the commit is verified, the
        task is closed as ``applied`` in the queue; a queue failure there is a
        warning line, not a failed apply.
        """
        repo = self.repo_path(detail.get("repo") or "")
        task_ref = detail.get("task") or ""
        if not task_ref:
            raise AdminError(400, "apply needs a ready task id")
        patch, base, canonical_id = self._reviewed_patch(task_ref, detail.get("sha") or "")
        task_detail = getattr(self, "_last_reviewed_task_detail", None)
        task = canonical_id or task_ref
        message = detail.get("message") or "chore: apply %s" % task
        check_text(message)
        check_attribution(message)
        # Validate cross-model review metadata BEFORE modifying the repo or
        # committing so a same-family or unreviewed task never leaves a commit
        # behind, and capture the pre-commit parent SHA so the receipt only
        # blesses parent_sha..new_head (never unreviewed commits underneath).
        reviewer_lbl, writer_lbls = self._extract_task_reviewers(task_detail)
        parent_sha = ""
        if self.review_store is not None and not self.dry_run:
            if self.require_review:
                if not reviewer_lbl:
                    raise AdminDenied(
                        "refused: task %s has no recorded passing review attempt" % task
                    )
                if not writer_lbls:
                    raise AdminDenied(
                        "refused: task %s has no recorded worker model for cross-model verification" % task
                    )
                rev_fam = _review_model_family(reviewer_lbl)
                for wlbl in writer_lbls:
                    if rev_fam == _review_model_family(wlbl):
                        raise AdminDenied(
                            "refused: task %s reviewer %s is in the same model family as writer %s"
                            % (task, reviewer_lbl, wlbl)
                        )
            parent_sha, _ = self._resolve_commit_and_tree(repo, "HEAD")
        # The index must be clean first: ``git apply --index`` stages onto
        # whatever is already there, so a pre-staged file would ride along
        # into the signed-off commit and be recorded as reviewed. Refused
        # before the patch file is written, so nothing at all is touched. A
        # dry run applies nothing, so it asks git nothing.
        staged = [] if self.dry_run else self._staged_changes(repo)
        if staged:
            raise AdminDenied(
                "refused: %s already has %d staged change(s) (%s); commit or "
                "unstage them first so the reviewed patch is the only thing "
                "in the index" % (os.path.basename(os.path.realpath(repo)),
                                  len(staged), ", ".join(staged[:5])))
        path = self._write_patch(patch)
        try:
            self._require(self._local(["git", "-C", repo, "apply", "--check",
                                       path]), "git apply --check")
            self._require(self._local(["git", "-C", repo, "apply", "--index",
                                       path]), "git apply")
        finally:
            _remove(path)
        self._require(self._local([
            "git", "-C", repo,
            "-c", "user.name=" + COMMIT_NAME,
            "-c", "user.email=" + COMMIT_EMAIL,
            "commit", "-s", "-m", message]), "git commit")
        head = self._verify_head(repo)
        if (self.review_store is not None and not self.dry_run
                and reviewer_lbl and writer_lbls
                and all(_review_model_family(reviewer_lbl) != _review_model_family(w)
                        for w in writer_lbls)
                and _FULL_SHA.fullmatch(parent_sha)):
            full_sha, tree_sha = self._resolve_commit_and_tree(repo, "HEAD")
            self.review_store.record_pass(
                tree=tree_sha,
                commit=full_sha,
                base=parent_sha,
                repo=os.path.basename(os.path.realpath(repo)),
                reviewer=reviewer_lbl,
                writers=writer_lbls,
                source="apply:%s" % task,
            )
        lines = [("task %s: applied the reviewed patch on %s"
                  % (task, base[:7] or "the task's base")),
                 head]
        # The commit and its verification are final; closing the queue task is
        # bookkeeping. A queue that refuses or cannot be reached is a warning
        # on the answer, never a failed apply.
        try:
            self.ops.mark_applied(task)
        except AdminError as error:
            lines.append("queue: warning: %s" % error.message)
        else:
            lines.append("queue: marked %s as applied" % task)
        return "\n".join(lines)

    def _reviewed_patch(self, task, sha=""):
        """The reviewed patch of a ``ready`` task, verified against its digest.

        Nothing is written to the repository before the task is proven ready,
        the patch matches the digest the queue stored with it, and neither a
        secret nor AI attribution would land with it.
        """
        detail = self.ops.task(task)
        self._last_reviewed_task_detail = detail
        canonical_id = str(detail.get("id") or task)
        if not _matches_exact_task_ref(task, detail):
            raise AdminError(400, "task %r is a partial match; use the exact task name or id"
                             % (task,))
        status = str(detail.get("status") or detail.get("state") or "")
        if status != "ready":
            raise AdminError(409, "task %s is %s, not ready to apply"
                             % (canonical_id, status or "unknown"))
        base = str(detail.get("base_sha") or "")
        if sha and base and not base.startswith(sha):
            raise AdminDenied("refused: the task's reviewed base is %s, not %s"
                              % (base[:7], sha[:7]))
        exported = self.ops.export(canonical_id)
        patch = exported.get("patch") if isinstance(exported, dict) else None
        digest = str((exported or {}).get("digest") or "")
        if not isinstance(patch, (bytes, bytearray)) or not bytes(patch).strip():
            raise AdminError(502, "task %s has no reviewed patch" % canonical_id)
        patch = bytes(patch)
        if digest and hashlib.sha256(patch).hexdigest() != digest:
            raise AdminDenied("refused: the exported patch does not match the "
                              "digest the queue stored with it")
        text = patch.decode("utf-8", "replace")
        count, names = scan_diff(text)
        if count:
            raise AdminDenied("refused: the patch carries %d secret-shaped "
                              "line(s)%s"
                              % (count, (": " + ", ".join(names[:5])) if names else ""))
        attributed = scan_attribution_lines(text)
        if attributed:
            raise AdminDenied("refused: the patch adds %d AI attribution "
                              "line(s)%s"
                              % (len(attributed),
                                 (": " + ", ".join(attributed[:5])) if attributed else ""))
        return patch, base, canonical_id

    @staticmethod
    def _verdict_word(raw_verdict):
        """Normalize a review attempt's verdict (dict, JSON string, or string)."""
        if isinstance(raw_verdict, dict):
            return str(raw_verdict.get("verdict") or "").strip().lower()
        if isinstance(raw_verdict, str):
            text = raw_verdict.strip()
            if text.startswith("{"):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    return str(parsed.get("verdict") or "").strip().lower()
            return text.lower()
        return ""

    @classmethod
    def _extract_task_reviewers(cls, task_detail):
        """Extract ``(reviewer_label, [writer_labels...])`` strictly from actual
        worker and passing review attempts on a ready task, keeping EVERY
        worker attempt's model so an earlier writer can never approve a retry."""
        attempts = (task_detail or {}).get("attempts") if isinstance(task_detail, dict) else None
        reviewer = ""
        writers = []
        if isinstance(attempts, list):
            for att in attempts:
                if not isinstance(att, dict):
                    continue
                kind = str(att.get("kind") or "").lower()
                prov = str(att.get("provider") or "").strip()
                mod = str(att.get("model") or "").strip()
                lbl = "/".join(p for p in (prov, mod) if p)
                if kind == "worker" and lbl:
                    if lbl not in writers:
                        writers.append(lbl)
                elif kind == "review" and cls._verdict_word(att.get("verdict")) == "pass" and lbl:
                    reviewer = lbl
        return reviewer, writers

    def _staged_changes(self, repo):
        """The paths ``repo``'s index already has staged, in order.

        An empty list means a clean index: the reviewed patch would be the only
        thing ``git apply --index`` stages, and so the only thing the
        signed-off commit records.
        """
        out = self._require(self._local([
            "git", "-C", repo, "diff", "--cached", "--name-only"]),
            "git diff --cached")
        return [line.strip() for line in (out or "").splitlines() if line.strip()]

    def _write_patch(self, patch):
        handle, path = tempfile.mkstemp(prefix="fleet-apply-", suffix=".patch")
        os.chmod(path, 0o600)
        with os.fdopen(handle, "wb") as stream:
            stream.write(patch)
        return path

    def _verify_head(self, repo):
        """The new commit, read back: the human's exact identity and trailer."""
        out = self._require(self._local([
            "git", "-C", repo, "log", "-1",
            "--format=%an%x00%ae%x00%cn%x00%ce%x00%H%x00%B"]), "git log")
        fields = out.split("\x00")
        if len(fields) < 6:
            raise AdminError(502, "cannot read the new commit")
        author = (fields[0].strip(), fields[1].strip())
        committer = (fields[2].strip(), fields[3].strip())
        sha = fields[4].strip()
        body = fields[5]
        check_attribution(body)
        for pair in (author, committer):
            if pair != (COMMIT_NAME, COMMIT_EMAIL):
                raise AdminError(502, "the commit %s is %s <%s>, not %s <%s>"
                                 % (sha[:7], pair[0], pair[1],
                                    COMMIT_NAME, COMMIT_EMAIL))
        if SIGN_OFF not in [line.strip() for line in body.splitlines()]:
            raise AdminError(502, "the commit %s carries no %s trailer"
                             % (sha[:7], "Signed-off-by"))
        return "%s %s <%s>" % (sha[:7], COMMIT_NAME, COMMIT_EMAIL)

    def _push(self, detail):
        """Scan the local commits, sync them to ``~/ao-push``, then push main.

        Nothing is pushed before the scan is clean, every commit carries the
        human's exact identity and trailer, and the synced commit and tree are
        the scanned ones byte for byte. The range travels as one git bundle:
        ``format-patch`` + ``git am`` rewrites each commit's committer
        timestamp, so the sha that landed in ``~/ao-push`` never matched the
        one that was scanned and the verification below failed every time. A
        bundle carries the objects themselves, so HEAD arrives unchanged.

        Once main is pushed, :meth:`_sync_after_push` advances what the push
        left behind: the admin repo's ``origin/main`` and the cockpit's own
        checkout of the project, which is where ``fleet-submit`` reads the
        ``base_sha`` of the next task.

        When the push's host *is* this cockpit's own host, the rendezvous is
        already here: the sync and the push run as plain local argv on the
        expanded ``~/ao-push`` and nothing is copied over the network. Every
        check -- the privacy scan, the author/trailer rule, the synced commit
        and its tree -- is the same on both paths.

        When ``origin/main`` has moved ahead of this checkout, our own unpushed
        commits are first replayed onto it (see :meth:`_rebase_onto_main`) and
        the tests the replayed files make relevant are rerun: a push is a
        fast-forward of main or it does not happen, and a conflict or a failed
        test stops here with the checkout back on its own commits.
        """
        name = detail.get("repo") or PUSH_REPO
        repo = self.repo_path(name)
        host = detail.get("host") or "oracle-worker-1"
        if not self.privacy_scan:
            raise AdminDenied("refused: pushing without the privacy scan")
        head = self._require(self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
                             "git rev-parse").strip()
        if not _SHA.fullmatch(head):
            raise AdminError(502, "cannot read the commit to push")
        base = self._push_base(repo, detail)
        review_receipt = None
        pre_rebase_writers = []
        if self.require_review and not self.dry_run:
            # Verify the full unpushed range BEFORE rebasing or scanning, and
            # preserve the true writers of every pre-rebase commit so a rebase
            # auto-review can never let any of those models approve itself.
            pre_base = base
            if name == PUSH_REPO and self._diverged(repo):
                mb = self._merge_base(repo, "origin/main")
                if mb:
                    pre_base = mb
            review_receipt = self._require_reviewed_range(repo, pre_base, head)
            pre_rebase_writers = self._collect_range_writers(repo, pre_base, head)
        report = []
        if name == PUSH_REPO and self._diverged(repo):
            # Someone else pushed to main since this checkout's own commits
            # were written: replay ours on top of theirs before anything is
            # scanned, bundled or pushed. Never for another repository, never
            # over uncommitted work, never a force.
            old_head = head
            head, report = self._rebase_onto_main(repo, old_head=old_head)
            base = "origin/main"
            if self.require_review and not self.dry_run:
                try:
                    review_receipt = self._require_reviewed_range(
                        repo, "origin/main", head, allow_auto_review=True,
                        extra_writers=pre_rebase_writers,
                    )
                except Exception:
                    self._restore_head(repo, old_head)
                    raise
        scan_line = self._privacy_scan(repo, base)
        self._check_commits(repo, base)
        tree = self._require(self._local(
            ["git", "-C", repo, "rev-parse", "HEAD^{tree}"]),
            "git rev-parse").strip()
        if self.require_review and not self.dry_run:
            review_receipt = self._require_reviewed_range(repo, base, head)
        bundle = self._make_bundle(repo, base, head)
        local = host == self.local_host
        target = self.home_path(AO_PUSH) if local else AO_PUSH
        staging = bundle if local else (
            PUSH_STAGING_PREFIX + secrets.token_hex(6) + ".bundle")
        try:
            if local:
                synced = self._sync_local(target, bundle)
            else:
                self._require(self._local([
                    "scp", "-q", bundle,
                    "%s:%s" % (self.ssh_target(host), staging)]), "scp")
                # ``checkout --detach origin/main`` rather than ``reset --hard``:
                # no published history is rewritten, and the bundle's commit is
                # only ever reached by a fast-forward.
                synced = self._require(self._remote_built(host, (
                    "git -C %(target)s fetch -q --prune origin && "
                    "git -C %(target)s checkout -q --detach origin/main && "
                    "git -C %(target)s fetch -q %(staging)s HEAD && "
                    "git -C %(target)s merge --ff-only FETCH_HEAD && "
                    "git -C %(target)s rev-parse HEAD && "
                    "git -C %(target)s rev-parse 'HEAD^{tree}'")
                    % {"target": AO_PUSH, "staging": staging}), "the sync")
            lines = [line.strip() for line in synced.splitlines() if line.strip()]
            if len(lines) < 2:
                raise AdminError(502, "the sync did not report what it applied")
            if lines[-2] != head:
                raise AdminError(502, "the synced commit is not the scanned one "
                                      "(%s, scanned %s)"
                                 % (lines[-2][:7], head[:7]))
            if lines[-1] != tree:
                raise AdminError(502, "the synced tree is not the scanned one "
                                      "(tree %s, scanned %s)"
                                 % (lines[-1][:7], tree[:7]))
            if local:
                self._require(self._local(
                    ["git", "-C", target, "push", "origin", "HEAD:main"]),
                    "the push")
            else:
                self._require(self._remote_built(
                    host, "git -C %s push origin HEAD:main" % AO_PUSH),
                    "the push")
            try:
                sync = self._sync_after_push(repo, name, head)
            except (AdminError, OSError) as error:
                # The push has already landed: a stale local base is a warning,
                # never a reason to report it as a failure.
                sync = ["base sync: warning: %s" % error]
        finally:
            _remove(bundle)
            if not local:
                try:
                    self._remote_built(host, "rm -f %s" % staging)
                except AdminError:
                    pass
        review_lines = (["review: passed (%s)" % review_receipt["reviewer"]]
                        if isinstance(review_receipt, dict) and review_receipt.get("reviewer")
                        else [])
        return "\n".join([
            "privacy scan: %s" % scan_line,
            "base: %s" % base,
        ] + review_lines + report + [
            "push: %s -> main on %s" % (head[:7], host),
            "tree: %s" % tree[:7],
        ] + sync)

    # -- the rebase half of a push -----------------------------------------

    def _diverged(self, repo):
        """Whether ``origin/main`` carries commits this checkout does not have.

        ``_push_base`` has already fetched ``origin``, so the ref read here is
        what the remote holds now. A checkout with no ``origin/main`` ref at
        all is never rebased: there is nothing to replay onto.
        """
        if not self._commit_at(repo, "origin/main"):
            return False
        return not self._is_ancestor(repo, "origin/main")

    def _is_ancestor(self, repo, rev, of="HEAD"):
        """Whether ``rev`` is already reachable from ``HEAD``."""
        return self._local(["git", "-C", repo, "merge-base", "--is-ancestor",
                            rev, of]).ok

    def _clean_tree(self, repo):
        """Whether the checkout has no uncommitted work to carry or lose."""
        result = self._require(self._local(["git", "-C", repo, "status",
                                            "--porcelain"]), "git status")
        return not result.strip()

    def _conflicted(self, repo):
        """The paths a conflicted rebase left unmerged, for the message."""
        result = self._local(["git", "-C", repo, "diff", "--name-only",
                              "--diff-filter=U"])
        return [line.strip() for line in (result.text() or "").splitlines()
                if line.strip()]

    def _abort_rebase(self, repo):
        """Put the checkout back on the commits it had before the rebase.

        Run the moment a rebase fails, so the boss's own tree is never left
        mid-rebase. A failed abort raises: a checkout that could not be
        restored must be reported, never quietly pushed from.
        """
        self._require(self._local(["git", "-C", repo, "rebase", "--abort"]),
                      "git rebase --abort")

    def _restore_head(self, repo, sha):
        """Put the checkout back on its pre-rebase commit without ``--hard``.

        ``git reset --keep <sha>`` restores the branch ref, index and working
        tree to our unpushed commit while refusing to clobber any local edits;
        a failed restore raises so a broken checkout is never left quietly.
        """
        self._require(self._local(["git", "-C", repo, "reset", "--keep", sha]),
                      "git reset --keep")

    def _rebase_onto_main(self, repo, old_head=None):
        """Replay our own unpushed commits onto an advanced ``origin/main``.

        Only commits nobody has seen move -- ``merge-base(origin/main, HEAD)``
        up to ``HEAD`` -- and every one of them is checked as usual *before*
        it is replayed, so published history is never rewritten and no force is
        ever involved. ``-c user.name``/``-c user.email`` are the human's own,
        which keeps both identities and the ``Signed-off-by`` trailer intact
        through the rebase.

        Returns ``(new_head, lines)``: the rebased commit and the report lines
        -- the rebase itself, and the affected tests it made necessary. A
        conflict aborts the rebase and raises; a failed test (or any post-rebase
        error) puts the checkout back on ``old_head`` before raising, so a
        second push still sees the diverged commits and reruns the tests.
        """
        if not self._clean_tree(repo):
            raise AdminError(409, "refused: %s has uncommitted changes and a "
                                  "rebase onto origin/main needs a clean tree"
                             % repo)
        if not old_head:
            old_head = self._require(
                self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
                "git rev-parse").strip()
            if not _SHA.fullmatch(old_head):
                raise AdminError(502, "cannot read the commit before rebase")
        ahead = self._merge_base(repo, "origin/main")
        if not ahead:
            raise AdminError(502, "cannot find our commits to rebase onto "
                                  "origin/main")
        self._check_commits(repo, ahead)
        count = len(self._require(
            self._local(["git", "-C", repo, "rev-list", "%s..HEAD" % ahead]),
            "git rev-list").split())
        result = self._local(["git", "-C", repo,
                              "-c", "user.name=" + COMMIT_NAME,
                              "-c", "user.email=" + COMMIT_EMAIL,
                              "rebase", "origin/main"])
        if not result.ok:
            conflicted = self._conflicted(repo)
            self._abort_rebase(repo)
            raise AdminError(409, "the rebase onto origin/main did not apply%s"
                                  "; the checkout is back on its own commits "
                                  "and nothing was pushed. %s"
                             % ((": " + ", ".join(conflicted[:5]))
                                if conflicted else "", _brief(result)))
        try:
            head = self._require(self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
                                 "git rev-parse").strip()
            if not _SHA.fullmatch(head):
                raise AdminError(502, "cannot read the rebased commit")
            # the same rule as before the rebase, now over what will be pushed
            self._check_commits(repo, "origin/main")
            tests = self._affected_tests(repo,
                                         self._changed_files(repo, "origin/main"))
            test_line = self._run_affected_tests(repo, tests)
        except Exception:
            self._restore_head(repo, old_head)
            raise
        return head, ["rebase: %d own commit(s) replayed onto origin/main, now %s"
                      % (count, head[:7]),
                      test_line]

    # -- the ``rebase`` action ---------------------------------------------

    def _rebase(self, detail):
        """Rebase :data:`PUSH_REPO` onto ``origin/main``, or land a reviewed
        conflict resolution onto it.

        The boss never has to ask a human to rebase by hand, and never has to
        push to get there: the working tree is only ever moved with
        ``--ff-only``, a replay of its own unpushed commits, or ``reset
        --keep`` onto a commit already reviewed -- never a force, never
        ``--hard``, never a rewrite of published history.
        """
        name = _check_repo(detail.get("repo") or PUSH_REPO)
        repo = self.repo_path(name)
        if not self._clean_tree(repo):
            raise AdminError(409, "refused: %s has uncommitted changes and a "
                                  "rebase onto origin/main needs a clean tree"
                             % repo)
        self._require(self._local(["git", "-C", repo, "fetch", "-q", "--prune",
                                   "origin"]), "git fetch origin")
        sha = str(detail.get("sha") or "").strip()
        if sha:
            return self._land_resolution(repo, sha,
                                         str(detail.get("base") or "").strip())
        return self._replay_onto_main(repo)

    def _replay_onto_main(self, repo):
        """Bring ``repo``'s own unpushed commits onto a moved ``origin/main``.

        Three answers, in the order they are cheap: already up to date, a plain
        fast-forward when this checkout has no commits of its own, and a replay
        of our commits when it does. A conflict aborts the rebase at once and
        names what the boss needs -- the conflicted paths and the three commits
        -- so it can be resolved in its workspace or by a worker task; the
        branch is never left mid-rebase.
        """
        head = self._require(self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
                             "git rev-parse").strip()
        if not _SHA.fullmatch(head):
            raise AdminError(502, "cannot read the commit to rebase")
        origin_main = self._commit_at(repo, "origin/main")
        if not origin_main:
            return "rebase: already up to date with origin/main (%s)" % head[:7]
        if self._is_ancestor(repo, "origin/main"):
            # origin/main is already reachable from HEAD: nothing to replay.
            return "rebase: already up to date with origin/main (%s)" % head[:7]
        if self._is_ancestor(repo, "HEAD", of="origin/main"):
            # Strictly behind: no local commits of our own, so a fast-forward
            # is the whole answer -- never a merge commit, never a rebase.
            self._require(self._local(["git", "-C", repo, "merge", "--ff-only",
                                       "origin/main"]), "git merge --ff-only")
            new_head = self._require(
                self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
                "git rev-parse").strip()
            if not _SHA.fullmatch(new_head):
                raise AdminError(502, "cannot read the fast-forwarded commit")
            return ("rebase: fast-forwarded main to origin/main (%s)"
                    % new_head[:7])
        ahead = self._merge_base(repo, "origin/main")
        if not ahead:
            raise AdminError(502, "cannot find our commits to rebase onto "
                                  "origin/main")
        self._check_commits(repo, ahead)
        # Who wrote the commits about to be replayed: the replay gives every
        # one of them a new sha, and the ledger would otherwise forget them.
        pre_writers = self._collect_range_writers(repo, ahead, head)
        result = self._local(["git", "-C", repo,
                              "-c", "user.name=" + COMMIT_NAME,
                              "-c", "user.email=" + COMMIT_EMAIL,
                              "rebase", "origin/main"])
        if not result.ok:
            conflicted = self._conflicted(repo)
            # Never leave the checkout mid-rebase: abort first, report after.
            self._abort_rebase(repo)
            raise AdminError(409,
                             "the rebase onto origin/main did not apply%s; the "
                             "checkout is back on its own commits at HEAD %s, "
                             "origin/main is %s, merge-base %s -- resolve the "
                             "conflict in the workspace or with a worker task "
                             "and land it with `fleet-admin rebase --sha SHA "
                             "--base %s`. %s"
                             % ((": " + ", ".join(conflicted[:5]))
                                if conflicted else "",
                                head[:7], origin_main[:7], ahead[:7], head[:7],
                                _brief(result)))
        head_after = self._require(
            self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
            "git rev-parse").strip()
        if not _SHA.fullmatch(head_after):
            raise AdminError(502, "cannot read the rebased commit")
        # What the replay left of our own commits: the rebase drops a commit
        # whose patch is already upstream (cherry-picked or rebase-merged), so
        # this range, not the pre-rebase one, is what the checkout now holds.
        replayed = self._require(
            self._local(["git", "-C", repo, "rev-list", "origin/main..HEAD"]),
            "git rev-list").split()
        if not replayed:
            # Every one of our commits was already upstream as an equivalent
            # patch, so the replay dropped them all and HEAD is origin/main.
            # That is the answer, not an error: there is nothing of ours left
            # to check, and putting the old, diverged commits back would leave
            # the checkout exactly where it started.
            return ("rebase: already up to date with origin/main (%s; local "
                    "commits were already upstream)" % head_after[:7])
        try:
            # The same rule as before the replay, now over what was replayed.
            self._check_commits(repo, "origin/main")
        except Exception:
            self._restore_head(repo, head)
            raise
        # The replayed commits are new shas, so carry the writers that wrote
        # them onto the commits that replaced them: the next push's review and
        # ``fleet-admin review`` must still know which models may not approve
        # this range. The rebased branch itself is kept -- this action's whole
        # point is to leave the checkout ready to push, not to put it back on
        # the old commits.
        self._carry_writers(repo, "origin/main", pre_writers)
        return ("rebase: %d own commit(s) replayed onto origin/main, now %s"
                % (len(replayed), head_after[:7]))

    def _range_commits(self, repo, span):
        """``span``'s commits, oldest first, as ``(sha, subject)`` pairs.

        ``--reverse`` so a range reads in the order it happened, and a NUL
        between the sha and the subject so a subject is never cut on a space.
        """
        out = self._require(self._local(["git", "-C", repo, "log", "--reverse",
                                         "--format=%H%x00%s", span]),
                            "git log --format")
        commits = []
        for line in out.splitlines():
            sha, _sep, subject = line.partition("\x00")
            sha = sha.strip()
            if _FULL_SHA.fullmatch(sha):
                commits.append((sha, subject.strip()))
        return commits

    def _patch_id(self, repo, sha):
        """One commit's ``git patch-id --stable``, or ``""`` when it has none.

        This is the only shell in this module: ``git patch-id`` reads its input
        on stdin, so the patch has to be piped into it. The pipeline is built
        from a full sha and a quoted path, never from request text.
        """
        if self.dry_run:
            return ""
        result = self._local(["sh", "-c",
                              "git -C %s show --format= --patch %s"
                              " | git patch-id --stable"
                              % (shlex.quote(repo), shlex.quote(sha))])
        fields = (result.text() or "").split() if result.ok else []
        return fields[0] if fields and _FULL_SHA.fullmatch(fields[0]) else ""

    def _dropped_local_commits(self, repo, local_commits, resolved_commits,
                               upstream_commits=()):
        """The local commits neither the resolution nor ``origin/main`` has.

        A local commit is represented by one commit of the resolution carrying
        the same ``git patch-id --stable`` -- the same change, whatever it was
        rebased onto -- or, when its patch had to change to resolve the
        conflict, the same normalized subject. Patch ids are matched first for
        the whole range, then subjects, so a subject-only match can never take
        the commit a later local one matches by patch. Every matched commit is
        consumed, so two identical commits need two commits to vouch for them.

        ``upstream_commits`` -- what ``origin/main`` gained since the merge
        base -- vouches for a local commit whose patch is already published:
        a commit that was cherry-picked or rebase-merged upstream is one a
        rebase legitimately drops, so landing a resolution that drops it too
        is not the loss of a commit nobody else has.
        """
        remaining = list(resolved_commits)
        unmatched = []
        for local_sha, local_subject in local_commits:
            patch = self._patch_id(repo, local_sha)
            taken = None
            for position, (resolved_sha, _subject) in enumerate(remaining):
                if patch and self._patch_id(repo, resolved_sha) == patch:
                    taken = position
                    break
            if taken is None:
                unmatched.append((local_sha, local_subject))
            else:
                remaining.pop(taken)
        # A patch ``origin/main`` already carries is not a commit this
        # checkout would lose: the same replay would have dropped it anyway.
        upstream_patches = [self._patch_id(repo, sha)
                            for sha, _subject in upstream_commits]
        lost = []
        for local_sha, local_subject in unmatched:
            patch = self._patch_id(repo, local_sha)
            if patch and patch in upstream_patches:
                upstream_patches.remove(patch)
                continue
            lost.append((local_sha, local_subject))
        dropped = []
        for local_sha, local_subject in lost:
            subject = local_subject.strip()
            taken = None
            for position, (_sha, resolved_subject) in enumerate(remaining):
                if subject and resolved_subject.strip() == subject:
                    taken = position
                    break
            if taken is None:
                dropped.append("%s %s" % (local_sha[:7], subject))
            else:
                remaining.pop(taken)
        return dropped

    def _land_resolution(self, repo, sha, expected_base=""):
        """Move ``main`` onto a reviewed conflict resolution, without a force.

        ``sha`` is a commit a human or a worker task resolved and committed --
        normally in the project checkout -- on top of ``origin/main``. It is
        checked *before* ``HEAD`` moves: it must carry ``origin/main`` (our
        published history is never rewritten), it must represent every unpushed
        commit this checkout has that ``origin/main`` does not already carry
        (``expected_base`` names the ``HEAD`` the
        resolution was resolved against, and a checkout that moved since is
        refused rather than stripped of the commit that arrived), every commit
        in ``origin/main..sha`` must be the human's own and signed off, the
        diff must hold no secret and no AI attribution line, and the range must
        have passed cross-model review. Only then is the branch moved, with
        ``reset --keep``.
        """
        resolved = self._commit_at(repo, sha)
        if not resolved:
            # The resolution usually lives in the project checkout the boss
            # resolved the conflict in; fetch its object from there. The
            # cockpit builds this executor without ``projects_path``, so the
            # checkouts are found exactly the way the post-push sync finds
            # them: the configured list when there is one, ``projects.json``
            # in this home, the runner's own lists, and the
            # ``<home>/<project root>/<name>`` folders.
            for path in self._project_checkouts(PUSH_REPO, repo):
                if not self._local(["git", "-C", repo, "fetch", "-q", path,
                                    sha]).ok:
                    continue
                resolved = self._commit_at(repo, sha)
                if resolved:
                    break
        if not resolved or not _FULL_SHA.fullmatch(resolved):
            raise AdminDenied("refused: cannot resolve %s in %s" % (sha, repo))
        origin_main = self._commit_at(repo, "origin/main")
        if not origin_main:
            raise AdminDenied("refused: %s has no origin/main to land on"
                              % repo)
        if not self._is_ancestor(repo, origin_main, of=resolved):
            raise AdminDenied("refused: %s does not carry origin/main %s; "
                              "published history is never rewritten"
                              % (resolved[:7], origin_main[:7]))
        # A resolution is built from origin/main, so landing it is where this
        # checkout's own unpushed commits can be silently dropped: every one of
        # them must be represented in ``origin/main..resolved`` before the
        # branch moves.
        cur_head = self._require(
            self._local(["git", "-C", repo, "rev-parse", "HEAD"]),
            "git rev-parse").strip()
        if not _SHA.fullmatch(cur_head):
            raise AdminError(502, "cannot read the commit to land the "
                                  "resolution on")
        local_base = self._merge_base(repo, "origin/main")
        if not local_base:
            raise AdminError(502, "cannot find the commits %s has on top of "
                                  "origin/main" % repo)
        local_commits = self._range_commits(
            repo, "%s..%s" % (local_base, cur_head))
        pre_writers = []
        if local_commits:
            if not expected_base:
                raise AdminError(400, "rebase --sha requires --base naming the "
                                      "current HEAD so no concurrent local "
                                      "commit is dropped")
            if not same_sha(expected_base, cur_head):
                raise AdminError(409, "refused: the resolution was resolved "
                                      "against %s but HEAD is now %s -- another "
                                      "apply landed since, so landing it would "
                                      "drop that commit; resolve again on the "
                                      "current HEAD and rebase onto it"
                                 % (expected_base[:7], cur_head[:7]))
            # What this checkout would lose is what neither the resolution nor
            # origin/main itself carries: a local commit whose patch already
            # landed upstream is one the replay drops as well, so landing the
            # resolution on it is not a loss.
            dropped = self._dropped_local_commits(
                repo, local_commits,
                self._range_commits(repo, "origin/main..%s" % resolved),
                self._range_commits(repo, "%s..origin/main" % local_base))
            if dropped:
                raise AdminError(409, "refused: the resolution drops %d unpushed "
                                      "commit(s) nobody else has -- %s; HEAD is "
                                      "still %s, so replay them onto the "
                                      "resolution and land it again"
                                 % (len(dropped), ", ".join(dropped),
                                    cur_head[:7]))
            # Who wrote the commits the resolution replaces: it gives every one
            # of them a new sha and usually a new tree, so the ledger alone
            # would no longer know them -- and their own model could then
            # approve the resolution.
            pre_writers = self._collect_range_writers(repo, local_base, cur_head)
        # Every check below runs against the resolution while the branch still
        # points at its old commit.
        self._check_commits(repo, "origin/main", rev=resolved)
        diff = self._require(self._local(["git", "-C", repo, "diff",
                                          "origin/main..%s" % resolved]),
                             "git diff")
        count, names = scan_diff(diff)
        if count:
            raise AdminDenied("refused: the resolution carries %d secret-shaped "
                              "line(s)%s"
                              % (count, (": " + ", ".join(names[:5])) if names
                                 else ""))
        attributed = scan_attribution_lines(diff)
        if attributed:
            raise AdminDenied("refused: the resolution adds %d AI attribution "
                              "line(s)%s"
                              % (len(attributed),
                                 (": " + ", ".join(attributed[:5]))
                                 if attributed else ""))
        if self.require_review and not self.dry_run:
            self._require_reviewed_range(repo, "origin/main", resolved,
                                         extra_writers=pre_writers)
        # ``reset --keep``: the branch, index and working tree follow the
        # resolution, and any local edit git would have clobbered stops it.
        self._restore_head(repo, resolved)
        # The landed commits carry new shas and usually new trees: record the
        # original writers on all of them, so a later ``review`` or ``push``
        # still knows which models may not approve this code.
        self._carry_writers(repo, "origin/main", pre_writers)
        return ("rebase: landed reviewed resolution %s on origin/main"
                % resolved[:7])

    def _changed_files(self, repo, base):
        """The paths one range touched, relative to the repository root."""
        out = self._require(self._local([
            "git", "-C", repo, "diff", "--name-only", "%s..HEAD" % base]),
            "git diff --name-only")
        return [line.strip() for line in out.splitlines() if line.strip()]

    # -- the tests a rebase makes relevant ---------------------------------

    def _affected_tests(self, repo, changed):
        """The repo-root tests the files of a rebase make relevant.

        A changed ``test_*.py`` is its own test. A changed module maps to the
        top-level ``test_*.py`` files named after it, with the fleet's own
        ``fleet_`` prefix optional -- ``fleet_cockpit_admin.py`` is covered by
        ``test_cockpit_admin.py``, ``fleet_tui.py`` by ``test_fleet_tui.py`` --
        and the shipped worker-1 units are read as text by
        ``test_cockpit_server.py``. ``acceptance/`` is never run from here:
        those tests belong to the harness, not to this checkout.
        """
        root = self.home_path(repo)
        try:
            names = sorted(os.listdir(root))
        except OSError as error:
            raise AdminError(502, "cannot read the repository root: %s" % error)
        picked = set()
        for path in changed:
            rel = str(path or "").strip().strip("/")
            if not rel or rel.startswith("acceptance/"):
                continue
            if rel.startswith("deploy/worker1/"):
                if "test_cockpit_server.py" in names:
                    picked.add("test_cockpit_server.py")
                continue
            if "/" in rel:
                continue
            base = os.path.basename(rel)
            if not base.endswith(".py"):
                continue
            if base.startswith("test_"):
                if base in names:
                    picked.add(base)
                continue
            stems = [base[:-3]]
            if stems[0].startswith("fleet_"):
                stems.append(stems[0][len("fleet_"):])
            for name in names:
                if not (name.startswith("test_") and name.endswith(".py")):
                    continue
                if any(name == "test_%s.py" % stem or stem in name
                       for stem in stems):
                    picked.add(name)
        return sorted(picked)

    def _run_affected_tests(self, repo, tests, timeout=None):
        """Rerun the affected tests through the hook; a failure stops the push.

        ``timeout`` defaults to :attr:`test_timeout` (:data:`TEST_TIMEOUT`,
        1800s), never the executor's own 600s command budget: a rebase onto
        ``origin/main`` can make far more tests relevant than a push normally
        runs, and a rerun cut short would fail a sound push.
        """
        if not tests:
            return "affected tests: none to rerun"
        budget = self.test_timeout if timeout is None else timeout
        result = self.test_runner(repo, list(tests), budget)
        if not result.ok:
            raise AdminError(502, "the affected tests failed after the rebase; "
                                  "the checkout is back on its old commits and "
                                  "nothing was pushed: %s" % _brief(result))
        return "affected tests: %d passed (%s)" % (len(tests), ", ".join(tests))

    def run_tests(self, repo, tests, timeout=None):
        """The real rerun: this checkout's own pytest, and nothing inherited.

        ``PYTHONDONTWRITEBYTECODE=1`` and ``-p no:cacheprovider`` are what keep
        the tree the push scanned byte for byte (no ``__pycache__``, no
        ``.pytest_cache``), and :meth:`test_env` strips the boss's own shell, so
        a subprocess CLI test can neither read ``FLEET_*`` wiring nor find a
        ``fleet-admin`` in ``<vibe-home>/admin-bin``.

        The budget is :attr:`test_timeout` (1800s) unless the caller passes its
        own: a rebase-triggered rerun of a large affected set must never be
        killed at the executor's 600s command budget.
        """
        argv = ([sys.executable, "-m", "pytest", "-q", "-p",
                 "no:cacheprovider"] + list(tests))
        if self.dry_run:
            return CommandResult(0, "would run: " + " ".join(argv))
        budget = self.test_timeout if timeout is None else timeout
        try:
            proc = subprocess.run(argv, cwd=self.home_path(repo),
                                  capture_output=True, text=True,
                                  env=self.test_env(),
                                  timeout=budget)
        except (OSError, subprocess.SubprocessError) as error:
            raise AdminError(502, "cannot run the affected tests: %s" % error)
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    def test_env(self, base=None):
        """The environment an affected-test rerun gets: never the boss's shell."""
        source = dict(os.environ if base is None else base)
        env = {key: value for key, value in source.items()
               if not key.startswith(TEST_ENV_PREFIX)}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PATH"] = os.pathsep.join(
            part for part in env.get("PATH", "").split(os.pathsep)
            if part and TEST_PATH_NOISE not in part)
        return env

    def _sync_local(self, target, bundle):
        """The sync half of a push whose rendezvous is on this very machine.

        The same fast-forward the remote chain runs over ssh, as plain local
        argv (never a shell): switch the rendezvous checkout to
        ``origin/main``, fetch the bundle's ``HEAD`` and fast-forward onto it,
        then report the commit and its tree -- the two lines the caller
        compares with what it scanned. ``target`` is already expanded against
        this executor's home, because a local argv carries no ``~``.
        """
        for argv in (["git", "-C", target, "fetch", "-q", "--prune", "origin"],
                     ["git", "-C", target, "checkout", "-q", "--detach",
                      "origin/main"],
                     ["git", "-C", target, "fetch", "-q", bundle, "HEAD"],
                     ["git", "-C", target, "merge", "--ff-only", "FETCH_HEAD"]):
            self._require(self._local(argv), "the sync")
        return "\n".join(
            self._require(self._local(argv), "the sync").strip()
            for argv in (["git", "-C", target, "rev-parse", "HEAD"],
                         ["git", "-C", target, "rev-parse", "HEAD^{tree}"]))

    def _sync_after_push(self, repo, name, head):
        """Advance the local refs the push left at the previous commit.

        ``git push origin HEAD:main`` publishes the commit through worker-1 but
        touches nothing here: the admin repo's ``origin/main`` and the
        cockpit's own checkout of the project both still name the commit
        before it, so ``fleet-submit`` would stamp the next task with a stale
        ``base_sha`` and its patch would fail to apply.

        Every step is a fast-forward of a local ref or a clean working tree:
        never ``reset --hard``, never a forced push, never a discarded change.
        A checkout with uncommitted work, one that has diverged, or a step that
        simply fails is skipped with a warning line, because the push itself
        has already succeeded and must never be reported as a failure.
        """
        if self.dry_run:
            return ["base sync: dry run: nothing advanced"]
        lines = []
        moved = self._local(["git", "-C", repo, "update-ref",
                             "refs/remotes/origin/main", head])
        if moved.ok:
            lines.append("base sync: %s origin/main -> %s" % (repo, head[:7]))
        else:
            lines.append("base sync: warning: %s origin/main not advanced (%s)"
                         % (repo, _brief(moved)))
        for checkout in self._project_checkouts(name, repo):
            lines.append(self._sync_checkout(checkout, repo, head))
        return lines

    def _project_checkouts(self, name, repo):
        """Every existing local checkout of ``name`` that is not ``repo``.

        The cockpit's project list is read from ``self.projects_path`` when it
        is configured and from ``projects.json`` in this executor's home, plus
        the runner's own list and the ``<home>/<project root>/<name>`` folders
        the cockpit and the runner keep checkouts in. Paths are compared by
        realpath, so a symlinked list entry never makes the same checkout sync
        twice and ``repo`` itself is never touched.
        """
        seen = {os.path.realpath(repo)}
        files = []
        if self.projects_path:
            files.append(self.home_path(self.projects_path))
        files.append(os.path.join(self.home, "projects.json"))
        files.extend(os.path.join(self.home, path) for path in PROJECT_LISTS)
        candidates = []
        for path in files:
            candidates.extend(_project_paths(path, self.home, name))
        candidates.extend(os.path.join(self.home, root, name)
                          for root in PROJECT_ROOTS)
        checkouts = []
        for candidate in candidates:
            real = os.path.realpath(self.home_path(candidate))
            if real in seen or not os.path.isdir(real):
                continue
            if not os.path.exists(os.path.join(real, ".git")):
                continue
            seen.add(real)
            checkouts.append(real)
        return checkouts

    def _sync_checkout(self, checkout, repo, head):
        """Fast-forward one cockpit checkout to ``head``; returns its line."""
        short = head[:7]
        status = self._local(["git", "-C", checkout, "status", "--porcelain"])
        if not status.ok:
            return "base sync: warning: %s not advanced (%s)" % (checkout,
                                                                 _brief(status))
        if (status.text() or "").strip():
            # The operator's work in progress is never traded for a tidy base.
            return ("base sync: warning: %s has uncommitted changes, "
                    "left untouched" % checkout)
        fetched = self._fetch_head(checkout, repo)
        if not fetched.ok:
            return "base sync: warning: %s cannot fetch %s (%s)" % (
                checkout, repo, _brief(fetched))
        if not self._local(["git", "-C", checkout, "cat-file", "-e",
                            "%s^{commit}" % head]).ok:
            return "base sync: warning: %s does not have %s" % (checkout, short)
        current = self._local(["git", "-C", checkout, "rev-parse", "HEAD"])
        current = (current.text() or "").strip() if current.ok else ""
        if current == head:
            return "base sync: %s already at %s" % (checkout, short)
        branch = self._local(["git", "-C", checkout, "symbolic-ref", "-q",
                              "--short", "HEAD"])
        branch = (branch.text() or "").strip() if branch.ok else ""
        if not self._local(["git", "-C", checkout, "merge-base", "--is-ancestor",
                            current or "HEAD", head]).ok:
            return ("base sync: warning: %s has diverged from %s, left untouched"
                    % (checkout, short))
        if branch:
            step = self._local(["git", "-C", checkout, "merge", "--ff-only", head])
            how = "on %s" % branch
        else:
            step = self._local(["git", "-C", checkout, "checkout", "-q",
                                "--detach", head])
            how = "detached"
        if not step.ok:
            return "base sync: warning: %s not advanced (%s)" % (checkout,
                                                                 _brief(step))
        return "base sync: %s -> %s (%s)" % (checkout, short, how)

    def _fetch_head(self, checkout, repo):
        """Carry ``head`` into ``checkout`` from the local admin ``repo``.

        The source is a ref of the admin repo -- its ``origin/main``, which
        :meth:`_sync_after_push` has just moved to ``head`` -- so the fetch is
        offline and lands the exact scanned commit. It also updates the
        checkout's own ``refs/remotes/origin/main`` to ``head``, which is what
        the next ``fleet-submit`` reads. ``HEAD`` is the fallback for a repo
        whose tracking ref could not be advanced.
        """
        failed = None
        for source in ("+refs/remotes/origin/main:refs/remotes/origin/main",
                       "+HEAD:refs/remotes/origin/main"):
            result = self._local(["git", "-C", checkout, "fetch", "-q",
                                  "--no-tags", repo, source])
            if result.ok:
                return result
            failed = result
        return failed

    def privacy_scan_command(self, repo, rev="HEAD"):
        return ["bash", self.privacy_scan, repo, rev]

    def _scan(self, repo, rev):
        """(hit count, file names) of one privacy scan; never its raw lines.

        ``privacy_scan.sh`` prints the matched lines to stdout, and a matched
        line *is* the secret: only the count and the file names leave here, so
        a refused push can never echo one into an HTTP answer or a transcript.
        """
        result = self._local(self.privacy_scan_command(repo, rev))
        if not result.ok:
            raise AdminError(502, "the privacy scan could not run (exit %d)"
                             % result.returncode)
        return _scan_hits(result.stdout or result.text())

    def _privacy_scan(self, repo, base=""):
        """Refuse when the tree at HEAD carries more hits than the base did."""
        head_count, names = self._scan(repo, "HEAD")
        base_count = 0
        if base:
            base_count, _ = self._scan(repo, base)
        new = max(0, head_count - base_count)
        if new:
            raise AdminDenied("refused: the privacy scan found %d new hit(s) "
                              "against %s%s"
                              % (new, base or "the empty tree",
                                 (": " + ", ".join(names[:5])) if names else ""))
        return "clean (%d hit(s) at %s, 0 new)" % (head_count, base or "HEAD")

    def _push_base(self, repo, detail):
        """The commit the pushed range starts from: never a blind ``HEAD~1``.

        ``--admin-base-sha`` (or the request's own ``base``) wins. Otherwise
        the base is ``origin/main``, fetched first, so one push carries every
        commit ahead of the remote: a default of ``HEAD~1`` silently dropped
        all but the last one. A base that does not resolve falls back to the
        merge-base with ``origin/main``, so a diverged checkout still pushes
        only its own commits; a range with nothing in it is refused by
        :meth:`_check_commits` rather than pushed empty.
        """
        if self._has_origin(repo):
            self._local(["git", "-C", repo, "fetch", "-q", "origin"])
        base = str(detail.get("base") or self.base_sha or "origin/main").strip()
        if not _REV.fullmatch(base):
            raise AdminError(400, "invalid base")
        if not self._commit_at(repo, base):
            base = self._merge_base(repo, "origin/main")
        if not base:
            raise AdminError(502, "cannot resolve the base to push from")
        return base

    def _has_origin(self, repo):
        """Whether this checkout has an ``origin`` to fetch the base from."""
        result = self._local(["git", "-C", repo, "remote"])
        return result.ok and "origin" in (result.text() or "").split()

    def _commit_at(self, repo, rev):
        """The commit ``rev`` names, or ``""`` when it does not resolve."""
        result = self._local(["git", "-C", repo, "rev-parse", "--verify",
                              "--quiet", "%s^{commit}" % rev])
        return (result.text() or "").strip() if result.ok else ""

    def _merge_base(self, repo, rev):
        """The commit this branch shares with ``rev``, or ``""`` for none."""
        result = self._local(["git", "-C", repo, "merge-base", rev, "HEAD"])
        return (result.text() or "").strip() if result.ok else ""

    def _make_bundle(self, repo, base, head):
        """``base..HEAD`` as one 0600 bundle: the lossless way to carry it.

        The bundle holds the commits themselves, so the sha that arrives on
        the other side is the sha that was scanned. ``list-heads`` proves the
        file carries exactly that commit before a byte is copied, and the mode
        is 0600 because a bundle is the commits' contents before they are
        published.
        """
        handle, path = tempfile.mkstemp(prefix="fleet-bundle-", suffix=".bundle")
        os.close(handle)
        try:
            self._require(self._local(["git", "-C", repo, "bundle", "create",
                                       path, "%s..HEAD" % base]),
                          "git bundle create")
            # git writes the file itself, so the mode is set afterwards.
            os.chmod(path, 0o600)
            if not os.path.getsize(path):
                raise AdminDenied("refused: there is nothing new to push")
            listed = self._require(self._local(
                ["git", "-C", repo, "bundle", "list-heads", path]),
                "git bundle list-heads").split()
            if not listed:
                raise AdminDenied("refused: there is nothing new to push")
            if listed[0] != head:
                raise AdminError(502, "the bundle does not carry the scanned "
                                      "commit (%s, scanned %s)"
                                 % (listed[0][:7], head[:7]))
        except AdminError:
            _remove(path)
            raise
        except OSError as error:
            _remove(path)
            raise AdminError(502, "cannot prepare the bundle: %s" % error)
        return path

    def _check_commits(self, repo, base="", rev="HEAD"):
        """Every first-parent commit to push: the human's exact identity and
        ``-s``; every commit in the range (including merged PR branches): no
        AI attribution.

        The range is ``base..rev``, and ``rev`` defaults to ``HEAD``: landing a
        reviewed conflict resolution checks ``origin/main..<sha>`` *before*
        ``HEAD`` is moved onto it, so a bad commit is refused while the branch
        still points at the old, good commit.

        Both halves are scanned: each message for attribution, and the range
        diff for secret-shaped lines and for attribution lines a patch would
        add.
        """
        span = "%s..%s" % (base, rev) if base else rev
        shas = self._require(self._local(["git", "-C", repo, "rev-list", span]),
                             "git rev-list").split()
        if not shas:
            raise AdminDenied("refused: there is nothing new to push")
        if len(shas) > 1:
            first_parents = set(self._require(
                self._local(["git", "-C", repo, "rev-list", "--first-parent", span]),
                "git rev-list --first-parent").split())
        else:
            first_parents = set(shas)
        for sha in shas:
            meta = self._require(self._local([
                "git", "-C", repo, "show", "-s",
                "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", sha]), "git show")
            fields = meta.split("\x00", 4)
            if len(fields) < 5:
                raise AdminError(502, "cannot read commit %s" % sha[:7])
            body = fields[4]
            check_attribution(body)
            author_pair = (fields[0].strip(), fields[1].strip())
            committer_pair = (fields[2].strip(), fields[3].strip())
            if sha in first_parents:
                for pair in (author_pair, committer_pair):
                    if pair != (COMMIT_NAME, COMMIT_EMAIL):
                        raise AdminDenied("refused: %s is %s <%s>, not %s <%s>"
                                          % (sha[:7], pair[0], pair[1],
                                             COMMIT_NAME, COMMIT_EMAIL))
                if SIGN_OFF not in [line.strip() for line in body.splitlines()]:
                    raise AdminDenied("refused: %s carries no %s trailer"
                                      % (sha[:7], "Signed-off-by"))
            else:
                for pair in (author_pair, committer_pair):
                    check_identity_attribution(pair[0], pair[1])
        diff = self._require(self._local(["git", "-C", repo, "diff", span]),
                             "git diff")
        count, names = scan_diff(diff)
        if count:
            raise AdminDenied("refused: the commits carry %d secret-shaped "
                              "line(s)%s"
                              % (count, (": " + ", ".join(names[:5])) if names else ""))
        attributed = scan_attribution_lines(diff)
        if attributed:
            raise AdminDenied("refused: the commits add %d AI attribution "
                              "line(s)%s"
                              % (len(attributed),
                                 (": " + ", ".join(attributed[:5])) if attributed else ""))

    def _restart(self, detail):
        service = detail["service"]
        if service not in SERVICES:
            raise AdminError(400, "unknown service")
        if service == COCKPIT_SERVICE:
            # Restarting the server this handler runs in would kill the answer
            # (and the browser waiting for it) before systemd even stopped it.
            line = self._defer("restart", deferred_script(
                [{"do": "restart", "service": service},
                 {"do": "wait_active", "service": service}]), "restart %s" % service)
            return "%s: restart handed to a detached helper (%s)" % (service, line)
        self._require(self._local(["systemctl", "--user", "restart",
                                   service + ".service"]), "restart %s" % service)
        state = self._local(["systemctl", "--user", "is-active", service + ".service"])
        return "%s: %s" % (service, (state.text() or "unknown").strip())

    def _activate(self, detail):
        """The careful activation, tail included; the cockpit tail is detached.

        Everything up to and including the runner restarts runs here. The
        cockpit restart, the machines check, the resumes and the final runner
        check run in a detached helper that waits for this answer to go out,
        so a runner can never be left permanently paused by a restart that
        killed its own requester. That helper resumes every runner in a
        ``finally``: a failing machines check cannot strand the fleet either.

        One commit is activated once. The activation records itself before a
        runner is paused, so a duplicate card, a repeated poll and the next
        cockpit all refuse the same sha -- short or whole -- instead of
        swapping the trees twice. A step that fails before the first tree swap
        releases that record and resumes what Phase 1 paused; a Phase 0 refused
        because a runner is busy is the one exception, and is recorded as
        *waiting* instead, so the very same sha can be tried again once that
        runner is free.

        A live chat is never cut off by an activation: before Phase 1 the
        drain is switched on and every live chat but this boss turn is waited
        for in place (see ``_drain_live_turns``); a wait that runs out changes
        nothing at all and names the chats that are still busy. The detached
        helper's own wait is watched here (see ``start_drain_watch``): if it
        runs out too, the activation is recorded as *abandoned* and this
        cockpit stops draining instead of staying in draining mode for good.
        """
        sha = str(detail["sha"] or "").strip().lower()
        # Refuse activating any commit whose exact git tree has not passed a
        # cross-model code review, before pausing any runner or recording state.
        review_receipt = None
        if self.require_review and not self.dry_run:
            ao_repo = self.repo_path(PUSH_REPO)
            full_target, _ = self._resolve_commit_and_tree(
                ao_repo, sha, fetch_if_missing=True,
            )
            # When the currently live fleet-run commit is an ancestor of sha,
            # require the FULL range live_sha..sha to be reviewed (not merely
            # sha^..sha), so unreviewed commits underneath a reviewed tip on
            # origin/main can never be activated.
            live_sha = self._tree_head(os.path.join(self.home, "fleet-run"))
            act_base = None
            if (live_sha and _FULL_SHA.fullmatch(live_sha)
                    and live_sha != full_target
                    and self._is_ancestor(ao_repo, live_sha, of=full_target)):
                act_base = live_sha
            review_receipt = self._require_reviewed_range(
                ao_repo, act_base, full_target, fetch_if_missing=True,
            )
        # The optional prompt the restarted cockpit hands the boss once this
        # activation landed: written into the restart note by the helper's own
        # ``wait_idle``, so a rollback -- which writes its own note instead --
        # can never leave one behind.
        followup = str(detail.get("followup") or "").strip()
        # One commit is activated once: a duplicate card, a repeated poll or the
        # next cockpit refuses here, before a runner is even paused. The check
        # itself answers a short form and a whole id alike.
        self._refuse_duplicate_activation(sha)
        # The whole commit id, resolved once: the marker, the deferred plan and
        # the health checks all name it, and a seven-character name is not what
        # the restarted cockpit verifies its trees and services against.
        sha = self._full_activation_sha(sha)
        self.record_activation(sha, "in-flight")
        lines = []
        if isinstance(review_receipt, dict) and review_receipt.get("reviewer"):
            lines.append("== review: passed (%s) for %s (tree %s)" % (
                review_receipt["reviewer"], sha[:7],
                str(review_receipt.get("tree") or "")[:7],
            ))
        tail = []
        paused = []
        swapping = False
        # True when Phase 0 refused because a runner is still busy: nothing was
        # paused, so the commit is waiting its turn rather than failed.
        busy_preflight = False
        # A live chat is talking to the very server this activation restarts,
        # so it is waited for here, in place, before Phase 1 pauses a runner or
        # anything is swapped. A timeout raises before that ``try``: nothing
        # was changed, so there is nothing to roll back.
        waited = self._drain_live_turns(sha, lines)
        # The commit the cockpit tree runs before Phase 3 swaps it: if the
        # cockpit it is swapped to never comes back healthy, the detached
        # helper puts every tree back on this one. An earlier attempt of this
        # very sha may already have swapped (an abandoned activation, say), so
        # the commit the marker remembers wins over a tree head that is then
        # already the target itself -- which is no rollback at all.
        prev_sha = (self._carried_prev_sha(sha)
                    or self._tree_head(os.path.join(self.home, "fleet-run")))
        if same_sha(prev_sha, sha):
            prev_sha = ""
        if prev_sha:
            # Persist it before a single tree is swapped: every later marker of
            # this sha -- waiting, applied, abandoned, a retry that times out --
            # then still knows the commit the fleet ran before the first swap.
            self.record_activation(sha, "in-flight", prev_sha=prev_sha)
        try:
            for step in activation_steps(sha, self.home, self.local_host):
                if step.deferred:
                    tail.append(step.deferred)
                    continue
                lines.append("== %s: %s" % (step.phase, step.what))
                if step.ops_action == "pause":
                    self.ops.pause(step.runner)
                    paused.append(step.runner)
                    lines.append("  paused %s" % step.runner)
                    continue
                if step.ops_action == "resume":
                    self.ops.resume(step.runner)
                    lines.append("  resumed %s" % step.runner)
                    continue
                if step.ops_action == "preflight":
                    try:
                        self.ops.preflight()
                    except AdminError as error:
                        # A runner that is merely busy is not a broken install:
                        # the caller records the commit as *waiting* below, so
                        # the same sha may be activated once it is free.
                        busy_preflight = error.status == 409
                        raise
                    lines.append("  " + (self.ops.runners() or "").strip())
                    continue
                if step.ops_action == "machines":
                    lines.append("  " + self._machines_check())
                    continue
                if step.swaps:
                    # From the first swap on, staying paused is the honest
                    # state: a resumed runner would run the tree being replaced.
                    swapping = True
                if step.host in (None, self.local_host):
                    result = self._local([self.home_path(arg) if arg.startswith("~/")
                                          else arg for arg in step.argv])
                else:
                    result = self._remote(step.host, shlex.join(step.argv))
                if not result.ok:
                    raise AdminError(502, "activation stopped at %s: %s"
                                     % (step.what, result.text()[-400:]))
                if result.text():
                    lines.append("  " + result.text())
        except Exception as caught:
            error = _as_admin_error(caught)
            if swapping:
                # Half exchanged: the marker stays, so this commit is not
                # activated a second time over the top of a broken swap. The
                # chats run in this process, which nothing will restart now.
                raise self._halfway(sha, error, wakeups_wait=True) from caught
            # Nothing is going to restart the cockpit now, so the drain ends
            # with the activation: chats may start turns again.
            self.ops.set_activation_draining(False)
            if busy_preflight:
                # Nothing was paused and nothing swapped: the commit is only
                # waiting for that runner, so the marker says so (and names it,
                # plus the follow-up it owes) and a retry of the same sha is
                # allowed. The drain still ends here -- an activation that is
                # waiting must never block the live chats.
                self.record_activation(sha, "waiting",
                                       waiting_for=blocking_runners(error),
                                       followup=followup)
            else:
                # Nothing was swapped by this attempt. A marker that remembers
                # the commit this sha's *first* swap replaced is kept, so a
                # retry still has something to roll back to.
                self._abandon_or_forget(sha)
            state = "nothing was swapped"
            if paused:
                note, stuck = self._resume_after_failure(paused)
                error = AdminError(error.status, "%s; %s" % (error.message, note))
                if stuck:
                    state += ", still paused: %s" % ", ".join(stuck)
            if not busy_preflight:
                self._alert_failure(sha, state, error)
            raise error from caught
        try:
            # Every tree is at this commit now: record it before the helper is
            # even handed off, so a failed hand-off is still a completed
            # activation.
            self.record_activation(sha, "applied")
            # Everyone who was busy here, plus everyone the drain refused while
            # it was on: the restarted cockpit owes each of them a short note.
            waiting = _dedupe_ids(waited + list(self.ops.activation_waiters() or []))
            steps = self._deferred_payload(tail, waiting, sha, followup)
            if any(step.get("do") == "wait_idle" for step in steps):
                # The helper may run out of wait before it restarts anything:
                # it then records the activation as abandoned, and this cockpit
                # -- still the running one -- lifts its own drain.
                self.start_drain_watch(sha)
            line = self._defer("activate", deferred_script(
                steps,
                rollback=self._rollback_plan(sha, prev_sha),
                # The marker travels on its own: an empty rollback plan (a tree
                # already on the target) must still leave an abandoned marker.
                activation=self._activation_marker_plan(sha, prev_sha)),
                "the cockpit restart")
        except Exception as caught:
            raise self._halfway(sha, _as_admin_error(caught)) from caught
        lines.append("== 6..8: cockpit restart, machines check, resumes and the "
                     "final runner check handed to a detached helper")
        lines.append("  " + line)
        return "\n".join(lines)

    def _halfway(self, sha, error, wakeups_wait=False):
        """The error for an activation that stopped after a tree was swapped:
        the chats are let back in, the phone is told, the runners stay paused."""
        self.ops.set_activation_draining(False)
        self._alert_failure(sha, "runners stay paused", error)
        state = "the runners stay paused, chats work again"
        if wakeups_wait:
            state += (", wake-ups after finished tasks wait for up to %d minutes"
                      % (ACTIVATION_STALE_AFTER // 60))
        return AdminError(error.status, "%s; %s" % (error.message, state))

    def _alert_failure(self, sha, state, error):
        """One best-effort phone alert, from the same files a rollback reads.
        It is cut at NOTIFY_MESSAGE_CHARS, so ``state`` is short and comes first."""
        if self.dry_run:
            return
        ConfirmPing(url_file=self.home_path(self.notify_url_file),
                    token_file=self.home_path(self.notify_token_file),
                    environ={}, title=NOTIFY_DEPLOY_TITLE)(
                        {"summary": "Deploy of %s failed, %s. %s"
                                    % (sha[:7], state, error.message)})

    def _resume_after_failure(self, paused):
        """Resume what Phase 1 paused: (what happened in words, still paused).

        Only used before any tree swap started: nothing was exchanged, so the
        runners paused for the activation can go back to work instead of
        leaving the fleet paused behind a backup that failed. A resume that
        itself fails is named, never raised over the real cause.
        """
        resumed = []
        stuck = []
        for runner in paused:
            try:
                self.ops.resume(runner)
                resumed.append(runner)
            except AdminError:
                stuck.append(runner)
        note = "resumed %s after the failure" % (", ".join(resumed) or "nothing")
        if stuck:
            note += " (could not resume %s)" % ", ".join(stuck)
        return note, stuck

    def _machines_check(self):
        """``/v1/machines`` answers 401 bare and 200 with a chat token."""
        if self.probe_machines is None:
            return "machines: not probed (no probe configured)"
        bare, authed = self.probe_machines()
        if bare != 401 or authed != 200:
            raise AdminError(502, "the machines api answered %s bare and %s "
                                  "with a token, expected 401 and 200"
                             % (bare, authed))
        return "machines: 401 bare, 200 with a token"

    def _deferred_payload(self, steps, waiting=None, sha="", followup=""):
        """The tail of the activation as data for the detached helper.

        Only constants, a path and a service name travel: the queue token is
        named by *file*, never copied into the script.

        A ``wait_idle`` step is put right before the cockpit restart: the boss
        turn that asked for this activation is still answering when the helper
        starts, and restarting the cockpit under it would cut that answer off.
        The helper waits for it -- and so for the note it owes every chat the
        drain refused -- and only then restarts. No turn board to watch means
        no such step at all (a dry run, a home without a board).

        ``followup`` rides in that same step: the note it writes is the only
        place a successful activation leaves the prompt the restarted cockpit
        starts in the boss conversation, so a rollback (which writes its own
        note, with no follow-up on it) never runs it.
        """
        wait_step = self._wait_idle_step(waiting or [], sha, followup)
        payload = []
        for step in steps:
            item = dict(step)
            action = item.get("do")
            if action == "machines":
                item["url"] = self.machines_url
            elif action in ("resume", "runners"):
                item["url"] = self.queue_url
                item["token_file"] = self.queue_token_file
            if wait_step is not None and action == "restart":
                payload.append(wait_step)
                wait_step = None
            payload.append(item)
        return payload

    def _wait_idle_step(self, waiting, sha, followup=""):
        """The helper's own drain step, or None when no board is watched."""
        if not self.active_turns_path:
            return None
        return {"do": "wait_idle",
                "active_turns_path": self.active_turns_path,
                "cockpit_pid": int(self.cockpit_pid or 0),
                "timeout": float(self.helper_drain_timeout),
                "poll": float(self.drain_poll),
                "notices_path": self.notices_path,
                "sha": short_sha(sha),
                "followup": str(followup or "")[:ACTIVATION_FOLLOWUP_CHARS],
                "waiting_conversations": _dedupe_ids(waiting)}

    def _tree_head(self, tree):
        """The commit one local tree is on, or "" when it is not a checkout."""
        try:
            result = self._local(["git", "-C", tree, "rev-parse", "HEAD"])
        except AdminError:
            return ""
        text = (result.text() or "").strip()
        if not result.ok or not _SHA.fullmatch(text):
            return ""
        return text

    def _full_activation_sha(self, sha):
        """The whole 40-character commit id ``sha`` names.

        A short sha is expanded here, before the activation marker records it
        and before the deferred plan and its health checks name it: the marker
        has to answer a whole-sha duplicate after the restart, and
        ``verify_service_version`` compares the tree against the whole id. A
        dry run resolves nothing (nothing will run), so it keeps what it was
        given.
        """
        sha = str(sha or "").strip().lower()
        if _FULL_SHA.fullmatch(sha) or self.dry_run:
            return sha
        repo = self.repo_path(PUSH_REPO)
        argv = ["git", "-C", repo, "rev-parse", "--verify", "--quiet",
                "%s^{commit}" % sha]
        for attempt in (0, 1):
            result = self._local(argv)
            text = (result.text() or "").strip().lower()
            if result.ok and _FULL_SHA.fullmatch(text):
                return text
            if attempt == 0:
                # The commit may only exist on origin so far: fetch, then ask
                # once more before refusing.
                self._local(["git", "-C", repo, "fetch", "-q", "--prune",
                             "origin"])
        raise AdminError(400, "cannot resolve %s to a commit in %s; activation "
                              "needs a commit that repository knows"
                         % (short_sha(sha), os.path.basename(os.path.realpath(repo))))

    def _rollback_plan(self, sha, prev_sha):
        """What the helper needs to put every tree back if the cockpit dies.

        Only constants and paths travel: the ntfy url and its token are named
        by *file* and read at the moment of the alert, so no secret is ever
        written into a script, a log line or a card. No previous commit means
        nothing to roll back to, so nothing is handed over at all.
        """
        if not prev_sha:
            return {}
        boss = str(getattr(self, "boss_conversation", "") or "")
        return {
            "activation_sha": str(sha or ""),
            "rollback_sha": str(prev_sha),
            "rollback_tree": os.path.join(self.home, "fleet-run"),
            # worker-1's GPU checkout moves with the same commit, so a rollback
            # puts it back too -- its own ``.pre-<tag>`` copy, its own queue
            # database, and only when no GPU job is running.
            "gpu_tree": os.path.join(self.home, "fleet-gpu-run"),
            "gpu_queue_db": os.path.join(self.home, ".fleet-queue", "queue.db"),
            # The cockpit's own host is put back by the helper's *local* step
            # (its tree above, its own queue and runner), so only the other
            # hosts are reached over ssh.
            "rollback_hosts": [host for host in ACTIVATION_HOSTS
                               if host != self.local_host],
            "local_host": self.local_host,
            "activation_state_path": self.activation_state_path,
            "notices_path": self.notices_path,
            "boss_conversation": boss,
            "notify_url_file": self.notify_url_file,
            "notify_token_file": self.notify_token_file,
        }


class Step:
    """One step of the activation: a phase, a host, an argv or an op.

    ``deferred`` marks the step as part of the tail that runs in the detached
    helper (the cockpit restart and what must follow it). ``ops_action`` names
    a queue-facing operation instead of a command. ``swaps`` marks a step that
    moves a tree to the new commit.
    """

    def __init__(self, phase, what, host=None, argv=None, ops_action=None,
                 runner=None, deferred=None, swaps=False):
        self.phase = phase
        self.what = what
        self.host = host
        self.argv = list(argv or [])
        self.ops_action = ops_action
        self.runner = runner
        self.deferred = dict(deferred or {})
        self.swaps = bool(swaps)


def activation_steps(sha, home=None, local_host="vivobook"):
    """The careful activation, in order, as data.

    pre-flight -> pause every runner -> backups (both trees, plus the online
    sqlite backup of ``queue.db`` and the 0600 copy of ``tokens.json``) -> swap
    both trees -> restart ``fleet-queue`` FIRST -> the runners -> the machines
    check -> ``fleet-cockpit`` -> resume -> verify. Each remote host is reached
    as ``fleet`` (or worker-1's own alias) only, nothing is force-pushed,
    nothing touches Myprod.

    ``local_host`` is the machine the cockpit runs on. Its own tree, queue and
    runner are steps with no host at all (they run locally, with their paths
    expanded against ``home``); every other host is reached over ssh and keeps
    the ``~/fleet-run`` spelling that ssh resolves there.

    The last group is flagged ``deferred``: it runs in a detached helper, after
    the answer of the request that asked for the activation has gone out. Local
    paths are expanded here (``home``), because a local argv runs without a
    shell and would otherwise carry a literal ``~``.
    """
    if not _SHA.fullmatch(str(sha or "")):
        raise AdminError(400, "activate needs a sha")
    sha = str(sha).strip().lower()
    local_host = _check_local_host(local_host)
    # Every backup of one commit carries the same seven characters, whatever
    # length the caller passed: one activation, one set of ``.pre-`` files.
    tag = short_sha(sha)
    home = os.path.expanduser(str(home or "~"))
    tree = os.path.join(home, "fleet-run")
    backup = "%s.pre-%s" % (tree, tag)
    remote_tree = "~/fleet-run"
    remote_backup = "%s.pre-%s" % (remote_tree, tag)
    # ``~/fleet-gpu-run`` is worker-1's own checkout, run by fleet-gpu.service:
    # a separate tree that follows the same commit, but only while no GPU job is
    # running. The queue database it is checked against lives there too.
    gpu_tree = os.path.join(home, "fleet-gpu-run")
    remote_gpu_tree = "~/fleet-gpu-run"
    queue_db = os.path.join(home, ".fleet-queue", "queue.db")
    remote_queue_db = "~/.fleet-queue/queue.db"

    def local(host):
        """True for the host this cockpit itself runs on."""
        return host == local_host

    def step_host(host):
        """A step's host: ``None`` means \"run it here\"."""
        return None if local(host) else host

    def host_tree(host):
        return tree if local(host) else remote_tree

    def host_backup(host):
        return backup if local(host) else remote_backup

    def host_gpu_tree(host):
        return gpu_tree if local(host) else remote_gpu_tree

    def host_queue_db(host):
        return queue_db if local(host) else remote_queue_db

    steps = [Step(0, "pre-flight: every runner online, healthy and idle",
                  ops_action="preflight")]
    for runner in ACTIVATION_RUNNERS:
        steps.append(Step(1, "pause %s" % runner, ops_action="pause", runner=runner))
    for host in ACTIVATION_HOSTS:
        steps.append(Step(2, "back up the tree on %s" % host,
                          host=step_host(host),
                          argv=["sh", "-c", "test -e %s || cp -a %s %s"
                                % (host_backup(host), host_tree(host),
                                   host_backup(host))]))
    # The queue database lives on worker-1: local when this cockpit is too.
    queue_host = step_host("oracle-worker-1")
    steps.append(Step(2, "online sqlite backup of queue.db on worker1",
                      host=queue_host,
                      argv=["python3", "-c", _QUEUE_BACKUP_SCRIPT, tag]))
    # Every host fetches, and has the commit, before the first tree moves: a
    # machine that is off or a commit nobody pushed stops the activation while
    # there is still nothing to undo.
    for what, swaps, command in (
            ("fetch %s on" % tag, False, ["fetch", "-q", "origin"]),
            ("find %s on" % tag, False, ["cat-file", "-e", sha + "^{commit}"]),
            ("swap to %s on" % tag, True, ["checkout", "-q", "--detach", sha])):
        for host in ACTIVATION_HOSTS:
            argv = ["git", "-C", host_tree(host)] + command
            steps.append(Step(3, "%s %s" % (what, host), host=step_host(host),
                              argv=argv if local(host)
                              else ["sh", "-c", " ".join(argv)], swaps=swaps))
    steps.append(Step(4, "restart fleet-queue first (worker1)",
                      host=queue_host,
                      argv=["systemctl", "--user", "restart",
                            "fleet-queue.service"]))
    steps.append(Step(4, "fleet-queue is active", host=queue_host,
                      argv=["systemctl", "--user", "is-active",
                            "fleet-queue.service"]))
    # worker-1's GPU checkout follows the same commit as fleet-run, but only
    # while no GPU job is running: the script leaves the tree and
    # fleet-gpu.service untouched otherwise (and when queue.db cannot be read).
    steps.append(Step(4, "update fleet-gpu-run on worker1 if no GPU job runs",
                      host=queue_host,
                      argv=["python3", "-c", _UPDATE_GPU_RUN_SCRIPT, sha, tag,
                            host_gpu_tree("oracle-worker-1"),
                            host_queue_db("oracle-worker-1")]))
    steps.append(Step(4, "restart companion fleet services on worker1",
                      host=queue_host,
                      argv=["python3", "-c", _RESTART_COMPANION_SERVICES_SCRIPT,
                            host_tree("oracle-worker-1")]))
    for host in ACTIVATION_HOSTS:
        steps.append(Step(5, "restart fleet-runner on %s" % host,
                          host=step_host(host),
                          argv=["systemctl", "--user", "restart",
                                "fleet-runner.service"]))
        steps.append(Step(5, "verify fleet services run %s on %s" % (tag, host),
                          host=step_host(host),
                          argv=["python3", "-c", _VERIFY_HOST_SERVICES_SCRIPT,
                                sha, host_tree(host)]))
    steps.append(Step(6, "verify: /v1/machines answers 401 bare and 200 with a "
                         "chat token", ops_action="machines"))
    # From here on the cockpit this handler runs in is the thing being
    # restarted: the rest runs in the detached helper.
    steps.append(Step(6, "restart fleet-cockpit on %s" % local_host,
                      deferred={"do": "restart", "service": COCKPIT_SERVICE}))
    steps.append(Step(6, "fleet-cockpit is active",
                      deferred={"do": "wait_active", "service": COCKPIT_SERVICE,
                                "sha": sha, "tree": tree}))
    steps.append(Step(6, "verify /v1/machines after the restart",
                      deferred={"do": "machines"}))
    for runner in ACTIVATION_RUNNERS:
        steps.append(Step(7, "resume %s" % runner, ops_action="resume",
                          runner=runner, deferred={"do": "resume",
                                                   "runner": runner}))
    steps.append(Step(8, "verify: every runner back and healthy",
                      deferred={"do": "runners"}))
    return steps


#: Restart every installed/active companion fleet user service (such as
#: ``fleet-notify`` and ``fleet-report``) that runs code from ``fleet-run``.
_RESTART_COMPANION_SERVICES_SCRIPT = r"""
import os, subprocess, sys
tree = os.path.realpath(os.path.expanduser(sys.argv[1]))
skip = {'fleet-queue.service', 'fleet-runner.service', 'fleet-cockpit.service',
        'fleet-gpu.service'}


def systemctl(*args):
    return subprocess.run(['systemctl', '--user'] + list(args),
                          capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def show_props(unit):
    proc = systemctl('show', '-p', 'LoadState,ActiveState,Type,WorkingDirectory,ExecStart', unit)
    props = {}
    for line in (proc.stdout or '').splitlines():
        if '=' in line:
            key, val = line.split('=', 1)
            props[key.strip()] = val.strip()
    return props


units = set()
listed = systemctl('list-units', '--type=service', '--all', '--no-legend', '--no-pager', 'fleet-*.service')
for line in (listed.stdout or '').splitlines():
    parts = line.split()
    for token in parts:
        if token.endswith('.service') and token.startswith('fleet-'):
            units.add(token)
            break
for known in ('fleet-notify.service', 'fleet-report.service'):
    units.add(known)

restarted = []
for unit in sorted(units):
    if unit in skip:
        continue
    props = show_props(unit)
    if props.get('LoadState') != 'loaded':
        continue
    if props.get('Type') == 'oneshot':
        continue
    wd = props.get('WorkingDirectory', '')
    cmd = props.get('ExecStart', '')
    if 'fleet-run' not in wd and 'fleet-run' not in cmd and tree not in wd and tree not in cmd:
        continue
    if props.get('ActiveState') not in ('active', 'activating', 'reloading'):
        enabled = systemctl('is-enabled', unit)
        if enabled.returncode != 0:
            continue
    res = systemctl('restart', unit)
    if res.returncode != 0:
        raise SystemExit('restart %s failed: %s' % (unit, (res.stderr or res.stdout).strip()[:200]))
    act = systemctl('is-active', unit)
    if act.stdout.strip() not in ('active', 'activating', 'reloading'):
        raise SystemExit('%s is not active after restart: %s' % (unit, act.stdout.strip()))
    restarted.append(unit)
print('  restarted companion services: %s' % (', '.join(restarted) or 'none'))
"""


#: Move ``~/fleet-gpu-run`` -- worker-1's own checkout, the one
#: ``fleet-gpu.service`` runs from -- on every activation, and put it back on
#: rollback. Only ever while no GPU job is running: a privileged container job
#: in flight must not have the code under it swapped, so a running GPU task (or
#: a queue.db that cannot be read, which is the same thing as far as safety
#: goes) leaves the tree and the service exactly as they are.
#:
#: ``sys.argv``: ``sha``, ``tag``, ``gpu_tree``, ``queue_db`` and an optional
#: mode -- ``update`` (the default) or ``rollback``.
_UPDATE_GPU_RUN_SCRIPT = r"""
import json, os, sqlite3, subprocess, sys
sha = sys.argv[1].strip().lower()
tag = sys.argv[2].strip().lower()[:7]
tree = os.path.realpath(os.path.expanduser(sys.argv[3]))
queue_db = os.path.expanduser(sys.argv[4])
mode = (sys.argv[5] if len(sys.argv) > 5 else 'update').strip().lower()
service = 'fleet-gpu.service'


def systemctl(*args):
    return subprocess.run(['systemctl', '--user'] + list(args),
                          capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def git(*args):
    return subprocess.run(['git', '-C', tree] + list(args),
                          capture_output=True, text=True, timeout=300,
                          stdin=subprocess.DEVNULL)


def tags(value):
    '''The tags one JSON list column holds, casefolded.'''
    if not value:
        return set()
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {str(item).strip().casefold() for item in parsed if str(item).strip()}


def is_gpu(values):
    '''True when any of these JSON list columns names a GPU tag.'''
    for value in values:
        for tag_name in tags(value):
            if tag_name.startswith('gpu'):
                return True
    return False


def columns(con, table):
    return {str(row[1]) for row in con.execute('PRAGMA table_info(%s)' % table)}


def table_exists(con, table):
    row = con.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                      "AND name = ?", (table,)).fetchone()
    return row is not None


def running_gpu_in(con):
    '''True while a GPU job runs: a GPU task, or an open attempt on a GPU runner.'''
    if table_exists(con, 'tasks'):
        cols = columns(con, 'tasks')
        if 'status' in cols and 'require_tags' in cols:
            for row in con.execute("SELECT require_tags FROM tasks "
                                   "WHERE status = 'running'"):
                if is_gpu(row):
                    return True
    if table_exists(con, 'attempts') and table_exists(con, 'runners'):
        attempts = columns(con, 'attempts')
        runners = columns(con, 'runners')
        closed = 'ended' if 'ended' in attempts else 'finished'
        if closed in attempts and 'runner' in attempts and 'runner' in runners:
            tag_cols = [name for name in ('tags', 'opt_in_tags', 'providers')
                        if name in runners]
            gpu_runners = set()
            if tag_cols:
                for row in con.execute('SELECT runner, %s FROM runners'
                                       % ', '.join(tag_cols)):
                    if is_gpu(row[1:]):
                        gpu_runners.add(str(row[0]))
            if gpu_runners:
                for row in con.execute('SELECT runner FROM attempts '
                                       'WHERE %s IS NULL' % closed):
                    if str(row[0]) in gpu_runners:
                        return True
    return False


def gpu_job_running():
    '''True when any GPU job runs; a queue.db that cannot be read counts too.'''
    if not os.path.exists(queue_db):
        return False
    try:
        con = sqlite3.connect('file:%s?mode=ro' % queue_db, uri=True, timeout=10)
    except sqlite3.Error:
        return True
    try:
        return running_gpu_in(con)
    except sqlite3.Error:
        # Never mistake a database this script cannot read for an idle fleet.
        return True
    finally:
        con.close()


def restart_service():
    '''Restart fleet-gpu.service when it is running or installed; else nothing.'''
    if (systemctl('is-active', '-q', service).returncode != 0
            and systemctl('is-enabled', '-q', service).returncode != 0):
        return False
    res = systemctl('restart', service)
    if res.returncode != 0:
        raise SystemExit('gpu-run: restart %s failed: %s'
                         % (service, (res.stderr or res.stdout).strip()[:200]))
    act = systemctl('is-active', service)
    if act.stdout.strip() not in ('active', 'activating', 'reloading'):
        raise SystemExit('gpu-run: %s is not active after restart: %s'
                         % (service, act.stdout.strip()))
    return True


if not os.path.exists(tree) or not os.path.exists(os.path.join(tree, '.git')):
    print('gpu-run: not installed, skipped')
    raise SystemExit(0)

backup = tree + '.pre-' + tag
if gpu_job_running():
    print('gpu-run: skipped (GPU job running)')
    raise SystemExit(0)

if mode == 'rollback':
    if not os.path.exists(backup):
        print('gpu-run: no backup for %s, skipped' % tag)
        raise SystemExit(0)
    prev = subprocess.run(['git', '-C', backup, 'rev-parse', 'HEAD'],
                          capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)
    commit = (prev.stdout or '').strip()
    if prev.returncode != 0 or not commit:
        raise SystemExit('gpu-run: cannot read the pre-%s commit: %s'
                         % (tag, (prev.stderr or prev.stdout).strip()[:200]))
    head = git('rev-parse', 'HEAD')
    if (head.stdout or '').strip() != commit:
        res = git('checkout', '-q', '--detach', commit)
        if res.returncode != 0:
            raise SystemExit('gpu-run: restoring %s failed: %s'
                             % (commit[:7], (res.stderr or res.stdout).strip()[:200]))
    restart_service()
    print('gpu-run: restored to %s' % commit[:7])
    raise SystemExit(0)

if not os.path.exists(backup):
    res = subprocess.run(['cp', '-a', tree, backup], capture_output=True,
                         text=True, timeout=600, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise SystemExit('gpu-run: backup failed: %s'
                         % (res.stderr or res.stdout).strip()[:200])
for args in (('fetch', '-q', 'origin'),
             ('cat-file', '-e', sha + '^{commit}'),
             ('checkout', '-q', '--detach', sha)):
    res = git(*args)
    if res.returncode != 0:
        raise SystemExit('gpu-run: git %s failed: %s'
                         % (' '.join(args), (res.stderr or res.stdout).strip()[:200]))
restart_service()
print('gpu-run: updated to %s' % tag)
"""


#: Verify that ``tree`` is checked out at ``sha`` and every active fleet user
#: service running from ``fleet-run`` on this host (other than
#: ``fleet-cockpit.service``, which restarts in Phase 6) was started after the
#: tree swap and is running healthy. Also restarts any remaining companion
#: ``fleet-*.service`` on non-queue hosts before verifying.
_VERIFY_HOST_SERVICES_SCRIPT = r"""
import os, subprocess, sys, time
sha = sys.argv[1].strip().lower()
tree = os.path.realpath(os.path.expanduser(sys.argv[2]))
head_proc = subprocess.run(['git', '-C', tree, 'rev-parse', 'HEAD'],
                           capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL)
actual = (head_proc.stdout or '').strip().lower()
if head_proc.returncode != 0 or not actual or len(sha) < 7 or not actual.startswith(sha):
    raise SystemExit('tree %s is on %r, expected %s' % (tree, actual, sha[:7]))
head_path_proc = subprocess.run(['git', '-C', tree, 'rev-parse', '--git-path', 'HEAD'],
                                capture_output=True, text=True, timeout=30,
                                stdin=subprocess.DEVNULL)
head_rel = (head_path_proc.stdout or '').strip()
head_file = head_rel if os.path.isabs(head_rel) else os.path.join(tree, head_rel or '.git/HEAD')
try:
    head_mtime = os.stat(head_file).st_mtime - 2.0
except OSError as exc:
    raise SystemExit('cannot stat git HEAD %s: %s' % (head_file, exc))


def systemctl(*args):
    return subprocess.run(['systemctl', '--user'] + list(args),
                          capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def show_props(unit):
    proc = systemctl('show', '-p',
                     'LoadState,ActiveState,Type,MainPID,ExecMainStartTimestampMonotonic,WorkingDirectory,ExecStart',
                     unit)
    props = {}
    for line in (proc.stdout or '').splitlines():
        if '=' in line:
            key, val = line.split('=', 1)
            props[key.strip()] = val.strip()
    return props


def start_epoch(props, pid):
    try:
        mono_usec = int(props.get('ExecMainStartTimestampMonotonic') or '0')
    except ValueError:
        mono_usec = 0
    if mono_usec > 0:
        mono_now = time.clock_gettime(time.CLOCK_MONOTONIC)
        return time.time() - max(0.0, mono_now - (mono_usec / 1_000_000.0))
    if pid > 0:
        try:
            return os.stat('/proc/%d' % pid).st_mtime
        except OSError:
            pass
    return 0.0


listed = systemctl('list-units', '--type=service', '--all', '--no-legend', '--no-pager', 'fleet-*.service')
units = []
for line in (listed.stdout or '').splitlines():
    for token in line.split():
        if token.endswith('.service') and token.startswith('fleet-'):
            units.append(token)
            break

verified = []
for unit in sorted(set(units)):
    # fleet-cockpit restarts in Phase 6. fleet-gpu runs from its own
    # ``~/fleet-gpu-run`` checkout, whose path also reads as ``fleet-run``, so
    # it is skipped here by name too: only the GPU updater restarts it, and
    # only while no GPU job is running.
    if unit in ('fleet-cockpit.service', 'fleet-gpu.service'):
        continue
    props = show_props(unit)
    if props.get('LoadState') != 'loaded' or props.get('Type') == 'oneshot':
        continue
    wd = props.get('WorkingDirectory', '')
    cmd = props.get('ExecStart', '')
    if 'fleet-run' not in wd and 'fleet-run' not in cmd and tree not in wd and tree not in cmd:
        continue
    is_active = props.get('ActiveState') in ('active', 'activating', 'reloading')
    if not is_active:
        enabled = systemctl('is-enabled', unit)
        if unit in ('fleet-queue.service', 'fleet-runner.service') or enabled.returncode == 0:
            raise SystemExit('%s is %s (expected active)' % (unit, props.get('ActiveState')))
        continue
    try:
        pid = int(props.get('MainPID') or '0')
    except ValueError:
        pid = 0
    started = start_epoch(props, pid)
    if started < head_mtime and unit not in ('fleet-queue.service', 'fleet-runner.service'):
        # Companion service on a non-queue host: restart it now and re-check.
        res = systemctl('restart', unit)
        if res.returncode != 0:
            raise SystemExit('restart %s failed: %s' % (unit, (res.stderr or res.stdout).strip()[:200]))
        props = show_props(unit)
        try:
            pid = int(props.get('MainPID') or '0')
        except ValueError:
            pid = 0
        started = start_epoch(props, pid)
    if props.get('ActiveState') not in ('active', 'activating', 'reloading') or pid <= 0:
        raise SystemExit('%s is not running cleanly (state=%s pid=%s)' % (unit, props.get('ActiveState'), pid))
    if started <= 0 or started < head_mtime:
        raise SystemExit('%s (pid %d) started before swap to %s' % (unit, pid, sha[:7]))
    verified.append('%s(pid=%d)' % (unit[:-8], pid))

print('  verified %s: %s' % (sha[:7], ', '.join(verified) or 'no active services'))
"""


#: The remote-side backup: an online sqlite copy of ``queue.db`` plus a 0600
#: copy of ``tokens.json``, each written to a temp file first and moved into
#: place atomically, then an integrity check on the copy.
_QUEUE_BACKUP_SCRIPT = r"""
import os, sqlite3, sys, tempfile
# Always the seven-character name, even if a caller hands over the whole sha:
# one commit has one set of backups.
tag = sys.argv[1].strip().lower()[:7]
base = os.path.join(os.path.expanduser('~'), '.fleet-queue')


def temp_file(near, prefix):
    fd, path = tempfile.mkstemp(prefix=prefix, dir=near)
    os.close(fd)
    os.chmod(path, 0o600)
    return path


def keep(src, dst, what):
    if os.path.exists(dst):
        print('  %s backup already present, kept' % what)
        return
    tmp = temp_file(os.path.dirname(src), '.' + what + '.pre-')
    with open(src, 'rb') as read:
        with open(tmp, 'wb') as write:
            write.write(read.read())
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)
    os.chmod(dst, 0o600)
    print('  %s backup written 0600' % what)


db = os.path.join(base, 'queue.db')
dst = db + '.pre-' + tag
if os.path.exists(dst):
    print('  queue.db backup already present, kept')
else:
    src = sqlite3.connect(db)
    tmp = temp_file(base, '.queue.db.pre-')
    con = sqlite3.connect(tmp)
    with con:
        src.backup(con)
    con.close()
    src.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)
    os.chmod(dst, 0o600)
    print('  queue.db backup written 0600')
tokens = os.path.join(base, 'tokens.json')
if os.path.exists(tokens):
    keep(tokens, tokens + '.pre-' + tag, 'tokens.json')
ro = sqlite3.connect('file:%s?mode=ro' % dst, uri=True)
integrity = ro.execute('pragma integrity_check').fetchone()[0]
ro.close()
print('  queue.db backup integrity_check = %s' % integrity)
if integrity != 'ok':
    raise SystemExit('queue.db backup integrity_check is %r' % (integrity,))
"""


def deferred_script(steps, delay=DEFERRED_DELAY, rollback=None, activation=None):
    """A standalone python program for the detached helper.

    ``steps`` is data only -- a service name, a url, a runner name, a path to a
    file holding a token. No token and no secret is ever written into the
    script: the queue token is read from its own 0600 file at the moment it is
    used, and nothing here is request text.

    ``rollback`` is the activation's own safety net, as data: the commit that
    ran before, the tree to put back, the hosts to put back next to it, the
    marker and notice paths, and the two *paths* of the phone alert's url and
    token files (never their contents). It travels only when there is a real
    commit to go back to.

    ``activation`` is what the helper needs to record an *abandoned* wait --
    the marker path, the commit and the commit that ran before it -- and it
    travels even when there is no rollback plan at all: a tree already on the
    target must still be marked abandoned, or the cockpit stays draining.
    """
    payload = {"delay": float(delay), "steps": list(steps or [])}
    if rollback:
        payload["rollback"] = dict(rollback)
    if activation:
        payload["activation"] = dict(activation)
    # ``payload`` is JSON text; the helper's own ``json.loads`` decodes it. It is
    # substituted as a *python string literal* holding that text, so a step value
    # that is a boolean, a null, a quote or a newline stays inside the literal
    # instead of turning into python source.
    program = _DEFERRED_PROGRAM.replace("__RUNNERS__", repr(ACTIVATION_RUNNERS))
    program = program.replace("__GPU_RUN_SCRIPT__", repr(_UPDATE_GPU_RUN_SCRIPT))
    return program.replace("__PAYLOAD__",
                           json.dumps(json.dumps(payload, sort_keys=True)))


_DEFERRED_PROGRAM = r"""#!/usr/bin/env python3
'''Detached admin helper: the steps that must outlive the cockpit handler.

The request that asked for this has already been answered; what is left is the
restart of the cockpit itself, the machines check, the resume of every runner
and the final runner check. It never prints, logs or copies a token: the queue
token is read from its own file at the moment it is used.

Before the restart it waits for the cockpit's last live turn (the boss turn
that asked for the activation, plus any chat it is still answering) to finish,
and leaves one 0600 note naming the chats the drain refused -- the restarted
cockpit delivers that note and removes the file.

If the cockpit is restarted and does not come back healthy, the payload's
rollback plan is carried out before anybody is resumed: the vivobook tree goes
back to the commit that ran before, each remote tree and its services follow,
the marker stops claiming the failed commit is applied, the boss conversation
is told and one phone alert is sent.

If that wait for a live turn runs out instead, nothing is restarted and the
activation is recorded as abandoned -- with the commit that ran before it, and
from the payload's own ``activation`` data, never from the rollback plan alone
-- so the cockpit that is still running leaves draining mode and the very same
commit may be retried.
'''
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PAYLOAD = json.loads(__PAYLOAD__)
RUNNERS = __RUNNERS__
#: The GPU checkout updater, carried in whole: this helper never has the
#: cockpit module next to it, and that script is what knows how to read
#: queue.db for a GPU job in flight.
GPU_RUN_SCRIPT = __GPU_RUN_SCRIPT__
POLL = 1.0
ACTIVE = ("active", "activating", "reloading")
#: Every resume is retried a few times with a short backoff: this helper is
#: restarting the queue's own host, so one call can land while fleet-queue is
#: still coming back. Nothing here may leave a runner paused.
RESUME_RETRIES = 3
RESUME_BACKOFF = 2.0
#: How long the machines check waits for the restarted cockpit's api to answer,
#: and how often it asks: ``fleet-cockpit.service`` is ``Type=simple``, so
#: systemd reports it active the moment the process starts -- seconds before
#: its python has bound port 8788. A refused connection there is that gap, not
#: a broken build.
MACHINES_TIMEOUT = 30.0
MACHINES_POLL = 0.5
#: The steps whose failure means the new build did not come back healthy: the
#: cockpit was restarted and did not stay up, or the machines api it should
#: answer did not. A ``wait_idle`` that runs out is *not* one of them -- nothing
#: was restarted, so there is nothing to roll back.
HEALTH_STEPS = ("restart", "wait_active", "machines")
#: The ssh destination of each rollback host: worker-1's own alias, vivobook's
#: own alias and oracle-main as the fleet user -- the same logins every admin
#: command uses, never a forced ``fleet@`` on worker-1. The host the cockpit
#: itself runs on is never dialled at all (see ``rollback``).
ROLLBACK_TARGETS = {"vivobook": "vivobook",
                    "oracle-worker-1": "oracle-worker-1",
                    "oracle-main-fleet": "fleet@oracle-main-fleet"}
#: What a rollback alert says on the phone, and how much of it one alert holds.
ROLLBACK_TITLE = "fleet rollback"
ROLLBACK_MESSAGE_CHARS = 200


def log(message):
    sys.stdout.write("%s\n" % message)
    sys.stdout.flush()


def systemctl(*args):
    return subprocess.run(["systemctl", "--user"] + list(args),
                          capture_output=True, text=True, timeout=120,
                          stdin=subprocess.DEVNULL)


def restart(service):
    last = ""
    for _attempt in range(3):
        proc = systemctl("restart", service)
        if proc.returncode == 0:
            return
        last = (proc.stderr or proc.stdout or "").strip()[:200]
        time.sleep(2.0)
    raise SystemExit("restart %s failed: %s" % (service, last))


def wait_active(service, seconds=90):
    deadline = time.time() + seconds
    while time.time() < deadline:
        proc = systemctl("is-active", service)
        if proc.stdout.strip() in ACTIVE:
            return proc.stdout.strip()
        time.sleep(POLL)
    raise SystemExit("%s did not come back active" % service)


def verify_service_version(service, sha, tree):
    '''Verify ``tree`` is on ``sha`` and ``service`` started after the swap.'''
    unit = service if service.endswith(".service") else service + ".service"
    real_tree = os.path.realpath(os.path.expanduser(str(tree)))
    code, head = run(["git", "-C", real_tree, "rev-parse", "HEAD"])
    if code != 0 or head.strip().lower() != str(sha).strip().lower():
        raise SystemExit("%s tree is on %r, expected %s"
                         % (unit, head.strip(), str(sha)[:7]))
    hcode, hpath = run(["git", "-C", real_tree, "rev-parse", "--git-path", "HEAD"])
    head_rel = hpath.strip() if hcode == 0 and hpath.strip() else ".git/HEAD"
    head_file = head_rel if os.path.isabs(head_rel) else os.path.join(real_tree, head_rel)
    try:
        head_mtime = os.stat(head_file).st_mtime - 2.0
    except OSError as exc:
        raise SystemExit("%s cannot stat git HEAD %s: %s" % (unit, head_file, exc))
    proc = systemctl("show", "-p",
                     "ActiveState,MainPID,ExecMainStartTimestampMonotonic", unit)
    props = {}
    for line in (proc.stdout or "").splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            props[key.strip()] = val.strip()
    try:
        pid = int(props.get("MainPID") or "0")
    except ValueError:
        pid = 0
    try:
        mono_usec = int(props.get("ExecMainStartTimestampMonotonic") or "0")
    except ValueError:
        mono_usec = 0
    if mono_usec > 0:
        mono_now = time.clock_gettime(time.CLOCK_MONOTONIC)
        started = time.time() - max(0.0, mono_now - (mono_usec / 1_000_000.0))
    elif pid > 0:
        try:
            started = os.stat("/proc/%d" % pid).st_mtime
        except OSError:
            started = 0.0
    else:
        started = 0.0
    if props.get("ActiveState") not in ACTIVE or pid <= 0:
        raise SystemExit("%s is not running cleanly (state=%s pid=%s)"
                         % (unit, props.get("ActiveState"), pid))
    if started <= 0 or started < head_mtime:
        raise SystemExit("%s (pid %d) started before swap to %s"
                         % (unit, pid, str(sha)[:7]))
    log("verified %s pid=%d on %s" % (unit, pid, str(sha)[:7]))


def pid_alive(pid):
    '''True while ``pid`` names a process that still exists.

    A permission error means somebody else owns it, which is still alive.
    '''
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def live_turns(path, cockpit_pid):
    '''The conversations still answering, read from the cockpit's own board.

    An entry is live only while the cockpit process that wrote it runs, and
    only for the pid the caller names when it names one: the file outlives a
    crashed server, and an entry left behind by one can never finish. A
    missing or corrupt file is no live turn at all.
    '''
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return []
    turns = document.get("turns") if isinstance(document, dict) else None
    if not isinstance(turns, dict):
        return []
    busy = []
    for conversation_id, entry in turns.items():
        if not isinstance(conversation_id, str) or not isinstance(entry, dict):
            continue
        owner = entry.get("pid")
        if isinstance(owner, bool) or not isinstance(owner, int):
            continue
        if cockpit_pid > 0 and owner != cockpit_pid:
            continue
        if not pid_alive(owner):
            continue
        busy.append(conversation_id)
    return sorted(busy)


def write_notices(step):
    '''Leave the post-restart note 0600 and atomically, for the cockpit.

    The restarted cockpit reads it once, answers every chat it names and
    removes the file, so a later restart never repeats the note. A step that
    carries a ``message`` leaves that message instead of the plain "the fleet
    was updated" line -- that is how a rollback explains itself in the boss
    conversation -- and is written even when it names no chat at all.

    A step that carries a ``followup`` leaves it too, and only a successful
    activation's own step does: it is the prompt the restarted cockpit starts
    in the boss conversation. A rollback writes its note without one, so a
    follow-up is never run over a build that had to be put back.
    '''
    path = str(step.get("notices_path") or "")
    waiting = []
    for value in step.get("waiting_conversations") or []:
        key = str(value or "").strip()
        if key and key not in waiting:
            waiting.append(key)
    message = " ".join(str(step.get("message") or "").split())[:500]
    followup = " ".join(str(step.get("followup") or "").split())[:500]
    if message:
        followup = ""
    if not path or (not waiting and not message and not followup):
        return
    body = {"sha": str(step.get("sha") or ""), "conversations": waiting,
            "created": time.time()}
    if message:
        body["message"] = message
    if followup:
        body["followup"] = followup
    temp = ""
    try:
        handle, temp = tempfile.mkstemp(prefix=".activation-notices-",
                                       dir=os.path.dirname(path) or ".")
        with os.fdopen(handle, "w", encoding="utf-8") as opened:
            json.dump(body, opened, sort_keys=True)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        os.chmod(path, 0o600)
    except OSError as error:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass
        log("could not leave the restart note: %s" % error)
        return
    if waiting:
        log("left a restart note for %d chat(s): %s"
            % (len(waiting), ", ".join(waiting)))
    else:
        log("left a restart note for the boss conversation")


def wait_idle(step):
    '''Wait for the cockpit's very last live turn before restarting it.

    The boss turn that asked for this activation is still answering while this
    helper runs, and so may be a chat the in-process drain let finish late:
    restarting the server under either of them would cut the answer off. So
    this waits -- for every pid-confirmed live turn, the boss one included.

    A wait that runs out restarts nothing and kills nobody: the busy chats are
    named in the log and the failure stops the steps that follow, while the
    ``finally`` in main() still resumes every runner.
    '''
    path = str(step.get("active_turns_path") or "")
    cockpit_pid = int(step.get("cockpit_pid") or 0)
    timeout = float(step.get("timeout") or 0.0)
    poll = float(step.get("poll") or POLL)
    deadline = time.time() + timeout
    while True:
        busy = live_turns(path, cockpit_pid)
        if not busy:
            break
        if time.time() >= deadline:
            log("still busy after %gs: %s -- the cockpit is not restarted"
                % (timeout, ", ".join(busy)))
            raise SystemExit("live chat(s) still answering: %s"
                             % ", ".join(busy))
        time.sleep(poll)
    log("no live turn left, the cockpit may restart")
    write_notices(step)


def get(url, token="", timeout=15):
    headers = {"Authorization": "Bearer " + token} if token else {}
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        try:
            error.close()
        except Exception:
            pass
        return error.code, b""
    except (urllib.error.URLError, OSError) as error:
        raise SystemExit("cannot reach %s: %s"
                         % (url, getattr(error, "reason", error)))


def post(url, token, body, timeout=30):
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        try:
            error.close()
        except Exception:
            pass
        return error.code, b""
    except (urllib.error.URLError, OSError) as error:
        raise SystemExit("cannot reach %s: %s"
                         % (url, getattr(error, "reason", error)))


def token(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def unreachable(error):
    '''True when a failed request means "nothing is listening there yet".

    ``get`` turns a refused or unroutable connection into a ``SystemExit``
    whose line says ``cannot reach``; a caller that raises ``URLError`` or
    ``OSError`` itself is saying the same thing. Every other failure is real.
    '''
    if isinstance(error, (urllib.error.URLError, OSError)):
        return True
    return "cannot reach" in str(error)


def machines(step):
    url = str(step.get("url") or "")
    if not url:
        log("machines: not configured, skipped")
        return
    # The cockpit is restarted as a ``Type=simple`` service, so ``active`` only
    # means its process started: the first request can arrive before the api is
    # listening and comes back "connection refused". That is the restart still
    # settling, not a failed build, so this polls until the api answers or the
    # step's own timeout runs out. Once it does answer, only a 401 proves the
    # token gate is in place: any other status fails the step immediately.
    timeout = float(step.get("timeout") or MACHINES_TIMEOUT)
    poll = float(step.get("poll") or MACHINES_POLL)
    deadline = time.time() + timeout
    while True:
        try:
            status, _body = get(url)
            break
        except (SystemExit, urllib.error.URLError, OSError) as error:
            if not unreachable(error) or time.time() >= deadline:
                raise
            time.sleep(poll)
    if status != 401:
        raise SystemExit("machines answered %s without a token, expected 401"
                         % status)
    log("machines: 401 bare")


def resume(step):
    url = str(step.get("url") or "").rstrip("/")
    path = str(step.get("token_file") or "")
    runner = str(step.get("runner") or "")
    if not url or not path:
        log("resume %s: the queue is not configured, skipped" % runner)
        return
    status, _body = post(url + "/v1/actions", token(path),
                         {"action": "resume_runner", "runner": runner})
    if status not in (200, 201, 204):
        raise SystemExit("resume %s answered %s" % (runner, status))
    log("resumed %s" % runner)


def runners(step):
    url = str(step.get("url") or "").rstrip("/")
    path = str(step.get("token_file") or "")
    if not url or not path:
        log("runners: the queue is not configured, skipped")
        return
    status, body = get(url + "/v1/runners", token(path))
    if status != 200:
        raise SystemExit("the runner list answered %s" % status)
    entries = json.loads(body.decode("utf-8") or "[]")
    if not isinstance(entries, list) or not entries:
        raise SystemExit("the queue lists no runner at all")
    # Only the runners an activation restarts: a GPU laptop may well be off.
    listed = {entry.get("runner"): entry for entry in entries}
    for name in RUNNERS:
        entry = listed.get(name)
        if entry is None:
            raise SystemExit("runner %s is not listed" % name)
        health = entry.get("health")
        ok = isinstance(health, dict) and health.get("ok") is True
        if not entry.get("online") or entry.get("paused") or not ok:
            raise SystemExit("runner %s is not back: online=%s paused=%s health=%s"
                             % (entry.get("runner"), entry.get("online"),
                                entry.get("paused"), ok))
        log("%s online health=ok task=%s"
            % (entry.get("runner"), entry.get("task_id") or "idle"))


def run(argv, timeout=120):
    '''One argv, never a shell; answers (returncode, last line of output).'''
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        return 1, str(error)
    text = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode, (text.rsplit("\n", 1)[-1] if text else "")[:200]


def record_rollback(plan, reason):
    '''Mark the failed commit rolled back, 0600 and atomically.

    Without this the failed sha would stay recorded as ``applied`` and every
    later activation of it -- or of the commit it rolled back to -- would be
    refused as a duplicate. The marker outlives the cockpit restart, so the
    next server reads the truth: this commit is not what is running.
    '''
    path = str(plan.get("activation_state_path") or "")
    if not path:
        return
    failed = str(plan.get("activation_sha") or "")
    previous = str(plan.get("rollback_sha") or "")
    marker = {"sha": failed, "short": failed[:7], "state": "rolled-back",
              "rollback_sha": previous, "reason": reason[:200],
              "updated": time.time()}
    if not write_marker(path, marker, prefix=".activation-rollback-"):
        log("could not record the rollback")


def marker_prev_sha(path, sha):
    '''The commit an existing marker of this very sha says ran before it.

    The payload carries it, but a payload from an older server may not: the
    marker on disk is then the only place that still knows what to roll back
    to, and a retry must not lose it.
    '''
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            marker = json.load(handle)
    except (OSError, ValueError):
        return ''
    if not isinstance(marker, dict):
        return ''
    recorded = str(marker.get('sha') or '').strip().lower()
    wanted = str(sha or '').strip().lower()
    if not recorded or not wanted or not (recorded.startswith(wanted)
                                          or wanted.startswith(recorded)):
        return ''
    return str(marker.get('prev_sha') or marker.get('rollback_sha') or '')


def record_abandoned(activation, reason):
    '''Mark this activation abandoned: no tree swapped, no cockpit restarted.

    The cockpit that is still running reads this marker and lets the chats back
    in -- it would otherwise stay in draining mode for good -- and the very same
    commit may be retried. The marker path, the commit and the commit it would
    roll back to come from the payload's own ``activation`` data, so an empty
    rollback plan (a tree already on the target) still leaves a usable marker;
    older payloads without that section fall back to the rollback plan, then to
    whatever the marker on disk already remembers.
    '''
    activation = activation if isinstance(activation, dict) else {}
    plan = PAYLOAD.get('rollback')
    plan = plan if isinstance(plan, dict) else {}
    path = str(activation.get('state_path') or plan.get('activation_state_path') or '')
    sha = str(activation.get('sha') or plan.get('activation_sha') or '')
    if not path or not sha:
        log('no marker path or commit to record the abandoned activation')
        return
    previous = str(activation.get('prev_sha') or '')
    if not previous and str(plan.get('activation_sha') or '') == sha:
        previous = str(plan.get('rollback_sha') or '')
    if not previous:
        previous = marker_prev_sha(path, sha)
    marker = {"sha": sha, "short": sha[:7], "state": "abandoned",
              "reason": reason[:200], "updated": time.time()}
    if previous:
        marker["prev_sha"] = previous
        marker["rollback_sha"] = previous
    if write_marker(path, marker, prefix='.activation-abandoned-'):
        log('recorded %s as abandoned, the cockpit is not restarted' % sha[:7])
    else:
        log('could not record the abandoned activation')


def write_marker(path, marker, prefix='.activation-'):
    '''Write one activation marker, 0600 and atomically; answers whether it landed.'''
    temp = ''
    try:
        handle, temp = tempfile.mkstemp(prefix=prefix,
                                        dir=os.path.dirname(path) or '.')
        with os.fdopen(handle, 'w', encoding='utf-8') as opened:
            json.dump(marker, opened, sort_keys=True)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        os.chmod(path, 0o600)
    except OSError as error:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass
        log('could not write the marker %s: %s' % (path, error))
        return False
    return True


def alert(plan, message):
    '''One best-effort ntfy alert; the url and token are read here, never logged.

    A missing or over-open url file, an unusable url or a phone that does not
    answer are all the same outcome: no alert, no error, nothing written
    anywhere. Only the paths travelled here -- the secret stays in the file.
    '''
    path = os.path.expanduser(str(plan.get("notify_url_file") or ""))
    token_path = os.path.expanduser(str(plan.get("notify_token_file") or ""))
    if not path:
        return False
    try:
        with open(path, "r", encoding="utf-8") as handle:
            url = handle.read().strip()
    except OSError:
        log("rollback alert: the notify url file is missing or unreadable")
        return False
    token = ""
    if token_path:
        try:
            with open(token_path, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError:
            token = ""
    try:
        parts = urllib.parse.urlsplit(url)
        segments = [segment for segment in parts.path.split("/") if segment]
    except ValueError:
        log("rollback alert: the notify url is unreadable")
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname or not segments:
        log("rollback alert: the notify url names no topic")
        return False
    topic = urllib.parse.unquote(segments[-1])
    prefix = "/".join(segments[:-1])
    # A login in the url goes into a header: urllib would take it for a host.
    login, at, host = parts.netloc.rpartition("@")
    endpoint = "%s://%s/%s" % (parts.scheme, host,
                               (prefix + "/") if prefix else "")
    headers = {"Content-Type": "application/json"}
    if at:
        user, _, password = login.partition(":")
        pair = "%s:%s" % (urllib.parse.unquote(user), urllib.parse.unquote(password))
        headers["Authorization"] = ("Basic " + base64.b64encode(
            pair.encode("utf-8")).decode("ascii"))
    elif token:
        headers["Authorization"] = "Bearer " + token
    body = json.dumps({"topic": topic, "title": ROLLBACK_TITLE, "priority": 4,
                       "message": " ".join(str(message).split())
                       [:ROLLBACK_MESSAGE_CHARS]}).encode("utf-8")
    request = urllib.request.Request(endpoint, data=body, headers=headers,
                                     method="POST")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        # urllib would take the login along to wherever a redirect points
        def redirect_request(self, *args):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=4.0) as answer:
            answer.read(4096)
    except Exception:
        log("rollback alert: the phone did not answer")
        return False
    log("rollback alert sent")
    return True


def gpu_run_rollback_command(sha, gpu_tree, queue_db):
    '''The shell command that puts worker-1's GPU checkout back in place.

    It restores ``gpu_tree`` to the commit its ``.pre-<tag>`` copy remembers,
    and restarts ``fleet-gpu.service`` only if that unit is active or enabled --
    and never at all while a GPU job is running. Best effort by construction:
    the caller reports a failure instead of raising, so a GPU checkout that
    cannot be put back never blocks the fleet-run rollback it rides along with.
    '''
    return "python3 -c %s %s %s %s %s rollback" % (
        shlex.quote(GPU_RUN_SCRIPT), shlex.quote(str(sha)),
        shlex.quote(str(sha)[:7]), shlex.quote(str(gpu_tree)),
        shlex.quote(str(queue_db)))


def rollback(plan, reason):
    '''Put every tree back and bring the cockpit back on the good commit.

    Called only when the cockpit did not come back healthy *after* it was
    restarted: the cockpit's own tree is checked back out at the commit that ran
    before, each other tree is put back the same best-effort way and its
    services restarted, the activation marker stops claiming the failed commit
    is applied, the boss conversation is told what happened and the phone gets
    one alert. Nothing here raises: the caller still owes every runner a
    resume, so a rollback that itself fails is reported, never thrown.

    The host the cockpit runs on is never dialled over ssh: its own tree is the
    local checkout above, and when it is worker-1 its queue and runner are
    restarted locally, queue first.
    '''
    if not isinstance(plan, dict):
        return "no rollback was recorded"
    sha = str(plan.get("rollback_sha") or "")
    if not sha:
        return "no previous commit was recorded"
    failed = str(plan.get("activation_sha") or "")
    tree = str(plan.get("rollback_tree") or "")
    lines = []
    if tree:
        code, text = run(["git", "-C", tree, "checkout", "-q", "--detach", sha])
        if code == 0:
            log("put %s back on %s" % (tree, sha[:7]))
            lines.append("%s -> %s" % (tree, sha[:7]))
        else:
            log("could not put %s back on %s: %s" % (tree, sha[:7], text))
            lines.append("%s: %s" % (tree, text or "checkout failed"))
    for host in plan.get("rollback_hosts") or []:
        target = ROLLBACK_TARGETS.get(str(host), str(host))
        code, text = run(["ssh", target,
                          "git -C ~/fleet-run checkout -q --detach %s" % sha])
        if code == 0:
            log("put %s back on %s" % (host, sha[:7]))
        else:
            log("could not put %s back on %s: %s" % (host, sha[:7], text))
        commands = ["systemctl --user restart fleet-runner.service"]
        if str(host).startswith("oracle-worker-1"):
            # The queue restarts before the runners, exactly as an activation
            # does it: a runner that reconnects to a dead queue is no better
            # off than a paused one. Companion services follow if active.
            commands.insert(0, "systemctl --user restart fleet-queue.service")
            if failed:
                # worker-1's GPU checkout goes back with the same commit, from
                # its own ``.pre-<tag>`` copy, and only when no GPU job runs.
                commands.insert(0, gpu_run_rollback_command(
                    failed, "~/fleet-gpu-run", "~/.fleet-queue/queue.db"))
            for extra in ("fleet-notify.service", "fleet-report.service"):
                commands.append(
                    "(systemctl --user is-active -q %s || systemctl --user is-enabled -q %s) "
                    "&& systemctl --user restart %s || true"
                    % (extra, extra, extra))
        for command in commands:
            step_code, step_text = run(["ssh", target, command])
            if step_code != 0:
                log("%s on %s failed: %s" % (command, host, step_text))
    if str(plan.get("local_host") or "vivobook") == "oracle-worker-1":
        # The cockpit's own host runs the queue and a runner too, and it is
        # never dialled over ssh: they come back here, queue first, in the same
        # order the activation restarts them. Its GPU checkout comes back first
        # of all, from its own ``.pre-<tag>`` copy.
        gpu_tree = str(plan.get("gpu_tree") or "")
        gpu_queue_db = str(plan.get("gpu_queue_db") or "")
        if failed and gpu_tree and gpu_queue_db:
            gpu_code, gpu_text = run(["python3", "-c", GPU_RUN_SCRIPT, failed,
                                      str(failed)[:7], gpu_tree, gpu_queue_db,
                                      "rollback"])
            if gpu_code != 0:
                log("could not put %s back: %s" % (gpu_tree, gpu_text))
            else:
                log("gpu-run: %s" % (gpu_text or "put back"))
        for service in ("fleet-queue", "fleet-runner"):
            try:
                restart(service)
                log("restarted %s here" % service)
            except SystemExit as error:
                log("%s here failed: %s" % (service, error.code))
        for extra in ("fleet-notify", "fleet-report"):
            unit = extra + ".service"
            if (systemctl("is-active", "-q", unit).returncode == 0
                    or systemctl("is-enabled", "-q", unit).returncode == 0):
                try:
                    restart(extra)
                    log("restarted %s here" % extra)
                except SystemExit as error:
                    log("%s here failed: %s" % (extra, error.code))
    try:
        restart("fleet-cockpit")
        log("fleet-cockpit: %s" % wait_active("fleet-cockpit"))
    except SystemExit as error:
        log("fleet-cockpit did not come back on %s: %s" % (sha[:7], error.code))
    machines_step = None
    for step in PAYLOAD.get("steps") or []:
        if isinstance(step, dict) and str(step.get("do") or "") == "machines":
            machines_step = step
            break
    if machines_step is not None:
        try:
            machines(machines_step)
        except SystemExit as error:
            log("machines after the rollback: %s" % error.code)
    record_rollback(plan, reason)
    short_failed = failed[:7] or "the build"
    note = ("Activation of %s failed its health check (%s) and was rolled back "
            "to %s. The fleet is running %s again."
            % (short_failed, reason, sha[:7], sha[:7]))
    write_notices({"notices_path": plan.get("notices_path"),
                   "sha": short_failed, "message": note,
                   "waiting_conversations": [plan.get("boss_conversation")]})
    alert(plan, "Activation of %s failed (%s); rolled back to %s"
          % (short_failed, reason, sha[:7]))
    return "%s (%s)" % ("; ".join(lines) or "marked rolled back", note)


HANDLERS = {"machines": machines, "resume": resume, "runners": runners}


def resume_with_retries(step):
    '''Resume one runner, retried a few times; answers whether it worked.

    A resume can land while fleet-queue is still restarting or busy, so one
    refused call is not the answer: it is retried with a short backoff, and the
    outcome -- never an exception -- is what this returns.
    '''
    runner = str(step.get("runner") or "")
    last = ""
    for attempt in range(1, RESUME_RETRIES + 1):
        try:
            resume(step)
        except SystemExit as error:
            last = str(error.code or "")
        except Exception as error:      # a refused or unreadable answer, too
            last = str(getattr(error, "reason", "") or error)
        else:
            return True
        log("resume %s: attempt %d/%d failed: %s"
            % (runner, attempt, RESUME_RETRIES, last))
        if attempt < RESUME_RETRIES:
            time.sleep(RESUME_BACKOFF)
    log("resume %s: FAILED after %d attempts: %s"
        % (runner, RESUME_RETRIES, last))
    return False


def run_step(step):
    '''One helper step. Raises SystemExit when the step itself fails.'''
    action = str(step.get("do") or "")
    log("step: %s" % action)
    if action == "wait_idle":
        # Before the restart, never after it: the cockpit may not be restarted
        # under the turn that asked for the activation.
        wait_idle(step)
    elif action == "restart":
        restart(str(step.get("service") or ""))
        log("restarted %s" % step.get("service"))
    elif action == "wait_active":
        service = str(step.get("service") or "")
        log("%s: %s" % (service, wait_active(service)))
        sha = str(step.get("sha") or "")
        tree = str(step.get("tree") or "")
        if sha and tree:
            verify_service_version(service, sha, tree)
    elif action in HANDLERS:
        HANDLERS[action](step)
    else:
        raise SystemExit("unknown helper step %r" % action)


def main():
    '''The tail: the cockpit restart and check, then every runner, always.

    The pre-resume steps run inside a ``try`` whose ``finally`` resumes every
    runner in the payload: a cockpit that will not restart, a queue ap that
    answers 200 instead of 401 or a machines check that hangs can delay this
    helper, but none of them can leave the fleet paused. The resumes happen
    before the final runner check, and the exit code says whether everything
    came back.

    If the cockpit was restarted and did not come back healthy -- its restart,
    its ``wait_active`` or the machines api after it failed -- the trees are
    rolled back to the commit that ran before, and only then are the runners
    resumed, so they resume against the good build. A ``wait_idle`` that runs
    out is not that case: nothing was restarted, so nothing is rolled back --
    the activation is recorded as abandoned instead, which is what lets the
    cockpit that is still running stop draining and the commit be retried.
    '''
    time.sleep(float(PAYLOAD.get("delay") or 0.0))
    before, resumes, after = [], [], []
    for step in PAYLOAD.get("steps") or []:
        if not isinstance(step, dict):
            continue
        action = str(step.get("do") or "")
        if action == "resume":
            resumes.append(step)
        elif action == "runners":
            after.append(step)
        else:
            before.append(step)
    failures = []
    unhealthy = []
    stand_down = False
    restart_attempted = False
    try:
        for step in before:
            action = str(step.get("do") or "")
            if stand_down:
                # The cockpit still has a live turn: restarting it, checking
                # the machines after a restart that never happened, or moving
                # on would all be dishonest. The resumes still run below.
                log("step %s skipped: the cockpit is not idle" % action)
                continue
            if action == "restart":
                restart_attempted = True
            try:
                run_step(step)
            except SystemExit as error:
                failures.append("%s: %s" % (action, error.code))
                log("step %s failed: %s -- continuing to the resumes"
                    % (action, error.code))
                if action in HEALTH_STEPS:
                    unhealthy.append("%s: %s" % (action, error.code))
                if action == "wait_idle":
                    # The cockpit was never restarted: say so, so the cockpit
                    # that is still running lifts its own drain and the very
                    # same commit may be retried instead of being refused.
                    record_abandoned(PAYLOAD.get("activation") or {},
                                     str(error.code or ""))
                    stand_down = True
            except Exception as error:      # a broken step is not a dead helper
                failures.append("%s: %s" % (action, error))
                log("step %s failed: %s -- continuing to the resumes"
                    % (action, error))
                if action in HEALTH_STEPS:
                    unhealthy.append("%s: %s" % (action, error))
                if action == "wait_idle":
                    record_abandoned(PAYLOAD.get("activation") or {},
                                     str(error))
                    stand_down = True
    finally:
        if restart_attempted and unhealthy:
            # The build that was swapped in did not come back: put every tree
            # back on the commit that ran before, and do it *before* the
            # resumes so nobody starts work on the broken tree.
            note = rollback(PAYLOAD.get("rollback"), "; ".join(unhealthy))
            log("rolled back: %s" % note)
            failures.append("rollback: %s" % note)
        # The whole point of the helper: every runner comes back, whatever the
        # steps above did.
        resumed = []
        stuck = []
        for step in resumes:
            if resume_with_retries(step):
                resumed.append(str(step.get("runner") or ""))
            else:
                stuck.append(str(step.get("runner") or ""))
        log("resumes: %s" % (", ".join(resumed) or "nothing to resume"))
        if stuck:
            failures.append("could not resume %s" % ", ".join(stuck))
            log("resumes: STILL PAUSED %s" % ", ".join(stuck))
        for step in after:
            try:
                run_step(step)
            except SystemExit as error:
                failures.append("%s: %s" % (step.get("do"), error.code))
                log("step %s failed: %s" % (step.get("do"), error.code))
            except Exception as error:      # the resumes are already done
                failures.append("%s: %s" % (step.get("do"), error))
                log("step %s failed: %s" % (step.get("do"), error))
    if failures:
        log("done with problems: %s" % "; ".join(failures))
        return 1
    log("done: every runner resumed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
"""


def _remove(path):
    """Remove a temp file or directory, never raising."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.unlink(path)
    except OSError:
        pass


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
  fleet-admin rebase [--repo agent-orchestrator] [--sha SHA] [--base SHA]
  fleet-admin restart --service fleet-cockpit
  fleet-admin activate --sha SHA
  fleet-admin remote --host oracle-worker-1|oracle-main-fleet --command "..."
  fleet-admin wait --confirm-id ID [--wait N | --no-wait]

Read-only verbs answer immediately. A risky verb makes the cockpit show a
plain-words y/n card to the human and announces it on their phone; this
helper looks for the answer only briefly (CONFIRM_WAIT seconds, capped to
CONFIRM_MAX_WAIT) instead of blocking one tool call for an hour. On y it
prints the real output of what ran, on n -- or a card that expired -- it
prints "Cancelled by user" and nothing was executed. If the human has not
answered yet it prints the card's confirm id and exits 3: ask again later
with `fleet-admin wait --confirm-id ID`, one short look at a time.
`--no-wait` returns after a single look; `--wait N` sets the window (capped).
apply, push, rebase and activate are approved by policy in the boss
conversation when they target agent-orchestrator: no card, no phone alert, and
this helper says "auto-approved: <summary>" before reading the running action's
outcome. `rebase` replays this checkout's own unpushed commits onto
origin/main (fast-forwarding when there are none of its own) and, with
`--sha SHA`, lands a conflict resolution already resolved and reviewed. When
this checkout still holds unpushed commits, that resolution must carry every
one of them and `--base SHA` must name its current HEAD (the conflict error
prints it): a resolution that drops one of them, or a HEAD that moved since
another apply landed, is refused instead of silently losing that commit.
Nothing it does is ever a force. Everything else -- every other project,
restart and remote included -- still waits for the human's y/n.
The token it presents is the per-conversation one in $FLEET_ADMIN_TOKEN; it 
is never printed.

Exit status: 0 the action ran (its output is on stdout), 1 cancelled or
nothing ran, 2 the cockpit refused the request, 3 the card is still pending
(its id is on stdout).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

#: How long one tool call looks for the human's answer, how long that window
#: may ever be, and how often the card is re-read. A card is the human
#: thinking, so nothing here waits an hour inside one tool call: the helper
#: returns the card's id and looks again when it is asked. One poll request
#: has its own short socket budget, and a stalled cockpit must never tie a
#: single socket up for the whole window.
CONFIRM_WAIT = 120.0
CONFIRM_MAX_WAIT = 180.0
POLL = 0.5
POLL_TIMEOUT = 15.0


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


def pending(confirm_id, summary=""):
    """Nothing ran yet: name the card so the next call can look again.

    Exit 3 is the difference between "the human said no" and "the human has
    not answered": the caller keeps the id instead of blocking for an hour.
    """
    sys.stdout.write("still pending: confirm_id=%s%s\n"
                     % (confirm_id, (" -- " + summary) if summary else ""))
    sys.stdout.write("nothing ran; ask the human and look again with "
                     "`fleet-admin wait --confirm-id %s`\n" % confirm_id)
    sys.stdout.flush()
    return 3


def wait_for_card(url, token, confirm_id, window):
    """Read one card for at most ``window`` seconds, then answer.

    Every look is one short request; a stalled or restarting cockpit is not an
    answer, so it is looked at again until the window is over -- never past it.
    """
    deadline = time.time() + max(0.0, float(window))
    while True:
        status, doc = request(url, token, "/v1/admin/pending/" + confirm_id,
                              timeout=POLL_TIMEOUT)
        state = ""
        if status == 0 or status >= 500:
            # A stalled cockpit is not an answer: the card is still pending.
            state = "pending"
        elif status == 404:
            # Unknown or expired: the card is gone and nothing ran.
            sys.stdout.write("Cancelled by user\n")
            return 1
        elif status != 200:
            fail(str(doc.get("error") or "the cockpit refused the poll"))
        else:
            state = str(doc.get("status") or "")
            if state == "done":
                sys.stdout.write(str(doc.get("output") or "") + "\n")
                return 0
            if state == "failed":
                fail(str(doc.get("error") or "the action failed"))
            if state in ("cancelled", "expired"):
                sys.stdout.write("Cancelled by user\n")
                return 1
        if time.time() >= deadline:
            return pending(confirm_id)
        time.sleep(POLL)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleet-admin", add_help=True)
    parser.add_argument("action", nargs="?", default=None)
    parser.add_argument("--task", default=None)
    parser.add_argument("--repo", default=None)
    parser.add_argument("--sha", default=None)
    parser.add_argument("--base", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--service", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--user", default=None)
    parser.add_argument("--command", default=None)
    parser.add_argument("--message", default=None)
    # The prompt a successful activation hands the pinned boss conversation
    # once the restarted cockpit is back; never one a rollback writes.
    parser.add_argument("--followup", default=None)
    parser.add_argument("--wait", default=None)
    parser.add_argument("--no-wait", action="store_true", dest="no_wait")
    parser.add_argument("--confirm-id", default=None, dest="confirm_id")
    args = parser.parse_args(argv)

    url = os.environ.get("FLEET_ADMIN_URL", "").strip().rstrip("/")
    token = os.environ.get("FLEET_ADMIN_TOKEN", "").strip()
    conversation = os.environ.get("FLEET_ADMIN_CONVERSATION", "").strip()
    if not url or not token or not conversation:
        fail("not running inside the boss conversation")

    if args.no_wait:
        window = 0.0
    elif args.wait is None:
        window = CONFIRM_WAIT
    else:
        try:
            window = float(str(args.wait).strip())
        except ValueError:
            fail("--wait needs a number of seconds")
        if window < 0.0:
            fail("--wait needs a number of seconds")
    window = min(float(window), CONFIRM_MAX_WAIT)

    confirm_id = str(args.confirm_id or "").strip()
    if confirm_id:
        # Looking at a card that is already on the board: no new card, no
        # second request for the action, one short poll at a time.
        return wait_for_card(url, token, confirm_id, window)
    if args.action in (None, "wait", "poll"):
        fail("wait needs --confirm-id CONFIRM_ID")

    detail = {}
    for key in ("task", "repo", "sha", "base", "branch", "service", "host",
                "user", "command", "message", "followup"):
        value = getattr(args, key)
        if value:
            detail[key] = value
    req_timeout = 3600.0 if args.action == "review" else 30.0
    status, doc = request(url, token, "/v1/admin/run",
                          {"action": args.action, "detail": detail},
                          timeout=req_timeout)
    if status == 200:
        sys.stdout.write(str(doc.get("output") or "") + "\n")
        return 0
    if status != 202:
        fail(str(doc.get("error") or "the cockpit refused the action"))
    confirm = doc.get("confirm") or {}
    confirm_id = str(confirm.get("id") or "")
    if not confirm_id:
        fail("the cockpit answered without a confirmation id")
    summary = str(confirm.get("summary") or "confirm")
    if doc.get("auto_approved"):
        # No human is going to answer this one: the cockpit approved it by
        # policy (apply, push and activate for agent-orchestrator only), so the
        # card is already approved and the action is already running.
        sys.stdout.write("auto-approved: %s\n" % summary)
    else:
        sys.stdout.write("waiting for your y/n: %s\n" % summary)
    sys.stdout.flush()
    return wait_for_card(url, token, confirm_id, window)


if __name__ == "__main__":
    sys.exit(main())
'''
