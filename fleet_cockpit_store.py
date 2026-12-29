"""On-disk state for the cockpit server (cockpit_server.py): projects,
conversations and per-conversation message transcripts.

Threat model: everything under --home is private to the machine's cockpit
user. The home and conversations directories are 0700 and every file 0600,
so no other local account can read a transcript. Index writes are atomic
(tmp file + fsync + os.replace) so a crash never leaves a half-written
projects.json/conversations.json, transcript appends write every byte of one
line (or roll back to where they started) before they are fsync'd, and corrupt
JSON raises CorruptState instead of being silently emptied.
Stdlib only.
"""

import errno
import json
import math
import os
import re
import secrets
import threading
import time
from uuid import uuid4

PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
TITLE_MAX = 60
ROLES = ("user", "assistant", "system")
# How many task ids a conversation keeps (newest last); the chat screen shows
# at most the last 5, the cap only bounds the file.
TASK_IDS_MAX = 100
# The autonomous boss watcher's own small document under home: quiet mode, the
# day its counter belongs to, the tasks it already handled, its last summary
# and the day it last warned about the daily cap. Written atomically by
# write path only, and read back validated field by field.
BOSS_AUTO_NAME = "boss-auto.json"
MESSAGE_QUEUES_NAME = "message_queues.json"
MAX_QUEUED_MESSAGES = 50
EDIT_LEASE_SECONDS = 120.0
MAX_TRACKED_JOB_TASKS = 50
MAX_PENDING_USER_TEXT_CHARS = 20000
# How many task ids the watcher remembers: the oldest entries are forgotten
# first, so the document cannot grow without bound on a long-lived server. An
# entry recording an actionable state is protected while its task is still in
# the queue -- forgetting one makes the watcher read a handled task as brand
# new on the next tick and re-handle it forever.
BOSS_AUTO_SEEN_MAX = 2000
#: The states the watcher reacts to (``BOSS_AUTO_PROMPTS`` in cockpit_server),
#: so a ``seen`` entry recording one of them is work it already handled (or
#: still owes a turn for). ``done`` belongs here: it starts a report turn too.
BOSS_AUTO_ACTIONABLE_STATUSES = frozenset({"done", "escalated", "ready",
                                           "rejected"})
BOSS_AUTO_SUMMARY_MAX = 300
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# The provider every conversation from before swappable AI really ran on: only
# vibe existed then, so backfilling it is a record, never a guess.
LEGACY_PROVIDER = "vibe"


class StoreError(Exception):
    """Base class for cockpit store failures."""


class UnknownProject(StoreError):
    pass


class ProjectConflict(StoreError):
    def __init__(self, name):
        super().__init__("project conflict: %s" % name)
        self.name = name


class UnknownConversation(StoreError):
    def __init__(self, conversation_id):
        super().__init__("unknown conversation: %s" % conversation_id)
        self.conversation_id = conversation_id


class CorruptState(StoreError):
    """A state file exists but is not the JSON shape we wrote."""


def validate_project_name(name):
    if not isinstance(name, str) or not PROJECT_NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("invalid project name")
    return name


def project_repos(entry):
    """The repositories one project holds, oldest first.

    A projects.json record written before a project could hold more than one
    repository carries a single top-level ``repo``/``url``. It reads as one
    repository named after its project -- the name such a project has always
    had on the queue -- so every caller can treat both shapes the same way.
    """
    if not isinstance(entry, dict):
        return []
    repos = entry.get("repos")
    if isinstance(repos, list) and repos:
        return [dict(repo) for repo in repos if isinstance(repo, dict)]
    repo = entry.get("repo")
    if not repo:
        return []
    return [{"name": entry.get("name"), "path": repo, "url": entry.get("url")}]


def repo_folder(url):
    """The folder a url names last: ``.../p4lang/p4c.git`` -> ``p4c``."""
    text = str(url or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text.rsplit("/", 1)[-1]


def repo_name_for(project_name, url, taken=(), own=None):
    """The name one repository of a project is known by on the queue.

    A project created from a single url *is* that repository and keeps the
    project's own name: exactly the name a single-repo project has always been
    registered under. Every repository beside it is ``<project>-<folder>``,
    with a numeric suffix when that name is already taken. ``own`` says which
    of the two applies and defaults to "the project holds no repository yet".
    """
    taken = {str(name) for name in taken}
    if own is None:
        own = not taken
    if own:
        return validate_project_name(project_name)
    slug = re.sub(r"[^a-z0-9._-]+", "-", repo_folder(url).casefold()).strip("-.")
    if not slug or not slug[0].isalnum():
        slug = "repo"
    candidate = ("%s-%s" % (project_name, slug))[:64].rstrip("-.")
    index = 2
    while candidate in taken:
        suffix = "-%d" % index
        candidate = (("%s-%s" % (project_name, slug))[:64 - len(suffix)]) + suffix
        index += 1
    return candidate


def collapse_title(text):
    """First TITLE_MAX chars of the whitespace-collapsed text."""
    return " ".join(str(text).split())[:TITLE_MAX]


def user_turn_count(entry):
    """How many user messages a conversation entry has seen.

    Entries written by older versions carry no ``user_turns``: their
    transcript holds exactly two rows per turn (user, assistant), so
    ``message_count // 2`` is the same number."""
    value = entry.get("user_turns") if isinstance(entry, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    try:
        return max(0, int(entry.get("message_count", 0)) // 2)
    except (TypeError, ValueError):
        return 0


def counter(entry, key):
    """A non-negative int field of a conversation entry (0 when absent or
    malformed, so an entry written by an older version reads as zero)."""
    value = entry.get(key) if isinstance(entry, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def boss_auto_default():
    """The auto-boss watcher's state before anything was written.

    Quiet off, no day, no count, nothing seen and no summary: the watcher seeds
    ``seen`` from the queue on its first tick, so a fresh deploy never fires.
    """
    return {"quiet": False, "day": "", "daily_count": 0, "seen": {},
            "last_summary": "", "cap_notified_day": ""}


def _boss_auto_day(value):
    """A ``YYYY-MM-DD`` day string, or "" for anything else."""
    if isinstance(value, str) and (not value or _DAY.fullmatch(value)):
        return value
    return ""


def trim_boss_auto_seen(seen, present=None, cap=None):
    """Bound the watcher's ``seen`` map without ever forgetting live work.

    ``present`` is the set of task ids the queue still lists, or None when the
    caller holds no snapshot. Entries whose task the queue no longer has go
    first, then entries recording a passive state, oldest first.

    While ``present`` is known, an entry recording an actionable state
    (``BOSS_AUTO_ACTIONABLE_STATUSES``) is never evicted: forgetting one makes
    the next tick read an already handled task as a new transition and handle
    it again on every tick, so such a map is allowed past ``cap`` rather than
    lose one. With no snapshot nothing can be shown to be live, and the cap
    stays hard -- that is the bound :meth:`CockpitStore.save_boss_auto` puts on
    a document handed to it whole.
    """
    cap = BOSS_AUTO_SEEN_MAX if cap is None else int(cap)
    if len(seen) <= cap:
        return dict(seen)
    kept = dict(seen)
    if present is None:
        # No snapshot: forget what the watcher never reacts to first, then the
        # oldest of whatever is left, so the map cannot outgrow the cap.
        for task_id in [task_id for task_id, status in kept.items()
                        if status not in BOSS_AUTO_ACTIONABLE_STATUSES]:
            if len(kept) <= cap:
                break
            del kept[task_id]
        while len(kept) > cap:
            del kept[next(iter(kept))]
        return kept
    for task_id in [task_id for task_id in kept if task_id not in present]:
        del kept[task_id]
    excess = len(kept) - cap
    for task_id, status in list(kept.items()):
        if excess <= 0:
            break
        if status in BOSS_AUTO_ACTIONABLE_STATUSES:
            continue
        del kept[task_id]
        excess -= 1
    return kept


def _presumed_live(seen):
    """The ids a stored ``seen`` map records, presumed still in the queue.

    Reading and merging hold no queue snapshot, yet they must not undo the
    watcher's protection: trimming there would forget live actionable tasks
    before a tick with the real queue gets to look at them. Only the watcher,
    which does hold the snapshot, trims harder than this.
    """
    return set(seen) if isinstance(seen, dict) else set()


def _boss_auto_seen(value, present=None):
    """Only ``{task id: status}`` pairs the watcher itself writes survive."""
    pairs = {}
    if isinstance(value, dict):
        for task_id, status in value.items():
            if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
                continue
            if not isinstance(status, str) or not status:
                continue
            pairs[task_id] = status[:32]
    if len(pairs) > BOSS_AUTO_SEEN_MAX:
        pairs = trim_boss_auto_seen(pairs, present=present)
    return pairs


def normalize_boss_auto(raw, present=None):
    """A validated auto-boss state document; a wrong shape reads as default.

    Nothing here can raise: the document is this server's own, so a field of an
    unexpected shape (a hand-edited file, an older version) is dropped instead
    of being trusted or crashing the watcher's next tick. ``present`` is the set
    of task ids the caller knows the queue still lists, or None when it holds no
    snapshot (see :func:`trim_boss_auto_seen`).
    """
    doc = boss_auto_default()
    if not isinstance(raw, dict):
        return doc
    quiet = raw.get("quiet")
    doc["quiet"] = quiet if isinstance(quiet, bool) else False
    doc["day"] = _boss_auto_day(raw.get("day"))
    doc["cap_notified_day"] = _boss_auto_day(raw.get("cap_notified_day"))
    count = raw.get("daily_count")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        doc["daily_count"] = count
    summary = raw.get("last_summary")
    if isinstance(summary, str):
        doc["last_summary"] = " ".join(summary.split())[:BOSS_AUTO_SUMMARY_MAX]
    doc["seen"] = _boss_auto_seen(raw.get("seen"), present=present)
    return doc


def backfill_provider(conversations):
    """Name the provider every conversation written before swappable AI ran on.

    A record from before the provider was stored has messages but no
    ``"provider"`` key, and the chat engine cannot resume a session that
    belongs to nobody: those sessions were all vibe's, so recording it is the
    truth, not a guess. A record that already names a provider is never
    touched, and a brand-new empty conversation is left alone (its first turn
    records the provider that really answered). Returns True when any record
    changed, so the caller persists the file once.
    """
    changed = False
    for entry in conversations or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("provider") or "").strip():
            continue
        if counter(entry, "message_count") <= 0 and user_turn_count(entry) <= 0:
            continue
        entry["provider"] = LEGACY_PROVIDER
        changed = True
    return changed


def load_runner_projects(path):
    """Read the runner's --projects file ({"projects": [{"name", "path"}]})
    into [{"name", "repo"}] with absolute real paths. Relative paths resolve
    against the folder of the projects file; "~" expands. Invalid entries
    are skipped, a missing file yields []."""
    if not path:
        return []
    file_path = os.path.abspath(os.path.expanduser(str(path)))
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("projects"), list):
        return []
    base_dir = os.path.dirname(file_path)
    entries = []
    seen = set()
    for entry in doc["projects"]:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        raw_path = entry.get("path")
        if not isinstance(name, str) or not PROJECT_NAME.fullmatch(name) or name in (".", ".."):
            continue
        if not isinstance(raw_path, str) or not raw_path.strip() or name in seen:
            continue
        resolved = os.path.expanduser(raw_path)
        if not os.path.isabs(resolved):
            resolved = os.path.join(base_dir, resolved)
        entries.append({"name": name, "repo": os.path.realpath(resolved)})
        seen.add(name)
    return entries


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path, data):
    """Write data to path atomically with mode 0600: tmp file in the same
    directory, fsync, os.replace, then fsync the directory."""
    tmp = "%s.tmp.%d.%s" % (path, os.getpid(), secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)
    _fsync_dir(os.path.dirname(path) or ".")


def _write_all(fd, data):
    """Write every byte of data, looping over whatever a short write commits.

    ``os.write`` is allowed to take fewer bytes than it was given (a full disk,
    RLIMIT_FSIZE, a signal); one call is not a write. Raising on nothing written
    keeps a hopeless write from spinning.
    """
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write: no bytes accepted")
        view = view[written:]


def _last_line_start(fd, size, chunk=8192):
    """The offset where the file's last, unterminated line begins.

    Equals ``size`` when the file is empty or ends with a newline, so a caller
    can tell whether a fragment is sitting at the end of the file.
    """
    position = size
    while position > 0:
        step = min(chunk, position)
        position -= step
        os.lseek(fd, position, os.SEEK_SET)
        found = os.read(fd, step).rfind(b"\n")
        if found >= 0:
            return position + found + 1
    return 0


_MESSAGE_DECODER = json.JSONDecoder()


def _is_message(value):
    """Whether ``value`` is one message this store writes."""
    return (isinstance(value, dict) and value.get("role") in ROLES
            and isinstance(value.get("text"), str))


def _decode_message(raw):
    """The message one transcript line holds, or None when it holds none."""
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return message if _is_message(message) else None


def _glued_messages(raw):
    """Every message at the head of ``raw``, or None when ``raw`` is not one or
    more messages running end to end (whitespace allowed between them)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    messages = []
    index = 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            value, index = _MESSAGE_DECODER.raw_decode(text, index)
        except ValueError:
            return None
        if not _is_message(value):
            return None
        messages.append(value)
    return messages


def _salvage_messages(raw):
    """The complete messages one line glued together, or None.

    Before writes were made short-write safe, an interrupted append could leave
    an incomplete record with no newline after it, and the next append then put
    its whole record on that same line: either a broken -- possibly truncated
    mid-UTF-8 -- prefix followed by one message, or one message followed by
    another. The salvage point is the earliest ``{`` from which the rest of the
    line decodes as UTF-8 and parses as messages all the way to its end, so a
    broken prefix is never decoded as a whole."""
    start = raw.find(b"{")
    while start >= 0:
        messages = _glued_messages(raw[start:])
        if messages:
            return messages
        start = raw.find(b"{", start + 1)
    return None


def _parse_message(conversation_id, number, raw):
    """The messages one *terminated* transcript line holds, oldest first, or
    CorruptState when it holds none: a line carrying no complete message is
    real corruption, never a short write."""
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        problem = CorruptState("transcript %s line %d is not JSON: %s"
                               % (conversation_id, number, error))
    else:
        if _is_message(message):
            return [message]
        problem = CorruptState("transcript %s line %d has a bad shape"
                               % (conversation_id, number))
    salvaged = _salvage_messages(raw)
    if salvaged:
        return salvaged
    raise problem


def _secure_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


class CockpitStore:
    """projects.json + conversations.json + conversations/<id>.jsonl under
    home. One RLock serializes every read-modify-write so the index and the
    transcript can never disagree."""

    def __init__(self, home, clock=time.time):
        self.home = os.path.abspath(os.path.expanduser(str(home)))
        self._clock = clock
        self._lock = threading.RLock()
        self.projects_path = os.path.join(self.home, "projects.json")
        self.conversations_path = os.path.join(self.home, "conversations.json")
        self.conversations_dir = os.path.join(self.home, "conversations")
        self.boss_auto_path = os.path.join(self.home, BOSS_AUTO_NAME)
        self.message_queues_path = os.path.join(self.home, MESSAGE_QUEUES_NAME)
        _secure_dir(self.home)
        _secure_dir(self.conversations_dir)

    # -- low-level IO ------------------------------------------------------

    def _load(self, path, key):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except FileNotFoundError:
            return {key: []}
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise CorruptState("%s is corrupt: %s" % (os.path.basename(path), error))
        if not isinstance(doc, dict) or not isinstance(doc.get(key), list):
            raise CorruptState("%s has no \"%s\" list" % (os.path.basename(path), key))
        if path == self.conversations_path and backfill_provider(doc[key]):
            # Written once, on the first load that finds a record from before
            # the provider was stored; every later load finds nothing to do.
            self._save(path, doc)
        return doc

    def _save(self, path, doc):
        atomic_write_bytes(path, json.dumps(doc).encode("utf-8"))

    def transcript_path(self, conversation_id):
        return os.path.join(self.conversations_dir, "%s.jsonl" % conversation_id)

    # -- first-start seeding ------------------------------------------------

    def seed_from_runner_file(self, runner_projects_path):
        """When projects.json does not exist yet, seed it from the runner's
        projects file so the sidebar is not empty on day one. Returns the
        number of projects seeded."""
        entries = load_runner_projects(runner_projects_path)
        with self._lock:
            if os.path.exists(self.projects_path):
                return 0
            doc = {"projects": [
                {"name": entry["name"], "repo": entry["repo"], "url": None,
                 "kind": "local", "created": self._clock()}
                for entry in entries
            ]}
            self._save(self.projects_path, doc)
            return len(doc["projects"])

    # -- the auto-boss watcher's state --------------------------------------

    def load_boss_auto(self):
        """The persisted auto-boss state, or None when it was never written.

        None is what the watcher seeds from (it reads the queue once and
        records it), so "never written" must stay distinguishable from "written
        with nothing seen". A file that exists but is not the document we wrote
        raises :class:`CorruptState`, exactly like projects.json.
        """
        with self._lock:
            if not os.path.exists(self.boss_auto_path):
                return None
            try:
                with open(self.boss_auto_path, "r", encoding="utf-8") as handle:
                    doc = json.load(handle)
            except (OSError, UnicodeDecodeError, ValueError) as error:
                raise CorruptState("%s is corrupt: %s"
                                   % (BOSS_AUTO_NAME, error))
            if not isinstance(doc, dict):
                raise CorruptState("%s has no object" % BOSS_AUTO_NAME)
            return normalize_boss_auto(doc, present=_presumed_live(doc.get("seen")))

    def boss_auto_state(self):
        """The persisted auto-boss state with every absent field at default."""
        doc = self.load_boss_auto()
        return boss_auto_default() if doc is None else doc

    def save_boss_auto(self, state, present=None):
        """Persist the whole auto-boss state atomically (0600); returns it.

        The document is validated before anything is written -- ``quiet`` a
        bool, ``daily_count`` a non-negative int, ``seen`` an object -- so a
        caller can never leave a shape on disk the watcher would then have to
        guess at. ``present`` is the set of task ids the caller knows the queue
        still lists; without it the ``seen`` cap is hard, because a document
        handed over whole proves nothing about which tasks are still live.
        """
        if not isinstance(state, dict):
            raise ValueError("boss auto state must be an object")
        quiet = state.get("quiet", False)
        if not isinstance(quiet, bool):
            raise ValueError("quiet must be true or false")
        count = state.get("daily_count", 0)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("daily_count must be a non-negative integer")
        seen = state.get("seen", {})
        if seen is not None and not isinstance(seen, dict):
            raise ValueError("seen must be an object")
        doc = normalize_boss_auto(state, present=present)
        with self._lock:
            self._save(self.boss_auto_path, doc)
            return dict(doc)

    def update_boss_auto(self, **fields):
        """Merge ``fields`` into the persisted auto-boss state, atomically.

        A merge never forgets an entry recording an actionable state: the ids
        the stored map already records are presumed still in the queue, so a
        ``last_summary`` or ``quiet`` write cannot undo the watcher's trim.
        """
        with self._lock:
            merged = self.boss_auto_state()
            merged.update(fields)
            return self.save_boss_auto(
                merged, present=_presumed_live(merged.get("seen")))

    # -- projects -----------------------------------------------------------

    def add_project(self, name, repo, url, kind, repos=None, fleet_owned=None):
        """Insert a project; returns (project dict, created). Raises
        ProjectConflict when the name exists with a different url or repo,
        ValueError on a bad name.

        ``repos`` is the project's repository list (``[{"name", "path", "url",
        "origin", "upstream"}, ...]``). Omitted, the record is the single-repo
        shape every older record has, which :func:`project_repos` reads the
        same way."""
        validate_project_name(name)
        if repo is not None:
            repo = os.path.realpath(os.path.expanduser(str(repo)))
        wanted = [dict(entry) for entry in (repos or [])]
        with self._lock:
            doc = self._load(self.projects_path, "projects")
            for existing in doc["projects"]:
                if existing.get("name") == name:
                    if existing.get("url") == url and existing.get("repo") == repo:
                        return dict(existing), False
                    raise ProjectConflict(name)
            entry = {"name": name, "repo": repo, "url": url, "kind": kind,
                     "created": self._clock()}
            if fleet_owned is not None:
                entry["fleet_owned"] = bool(fleet_owned)
            if wanted:
                entry["repos"] = wanted
            doc["projects"].append(entry)
            self._save(self.projects_path, doc)
            return dict(entry), True

    def add_project_repo(self, name, path, url=None, origin=None, upstream=None,
                         repo_name=None, fleet_owned=None):
        """Bind one repository to an existing project; returns (project, repo).

        The folder is *not* cloned, moved or created here: the caller clones
        first. ``repo_name`` defaults to :func:`repo_name_for` over what the
        project already holds. Raises UnknownProject and ValueError (a path the
        project already lists, or a name already taken in it)."""
        validate_project_name(name)
        path = os.path.realpath(os.path.expanduser(str(path)))
        with self._lock:
            doc = self._load(self.projects_path, "projects")
            entry = None
            for candidate in doc["projects"]:
                if candidate.get("name") == name:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownProject(name)
            repos = project_repos(entry)
            if any(repo.get("path") == path for repo in repos):
                raise ValueError("repository %s is already in the project" % path)
            if repo_name is None:
                repo_name = repo_name_for(name, url or path,
                                          [repo.get("name") for repo in repos])
            validate_project_name(repo_name)
            if any(repo.get("name") == repo_name for repo in repos):
                raise ValueError("repository name %r is taken in the project" % repo_name)
            record = {"name": repo_name, "path": path, "url": url,
                      "origin": origin, "upstream": upstream}
            if fleet_owned is not None:
                record["fleet_owned"] = bool(fleet_owned)
            repos.append(record)
            entry["repos"] = repos
            # The first repository also answers the single-repo fields an older
            # reader (and fleet-submit) still looks at.
            entry["repo"] = repos[0].get("path")
            entry["url"] = repos[0].get("url")
            self._save(self.projects_path, doc)
            return dict(entry), dict(record)

    def remove_project_repo(self, name, repo_name):
        """Unlink one repository from a project; returns the updated project.

        Only the binding is forgotten: the repository's folder is never
        deleted here, so its work tree and its unpushed commits stay on disk.
        Raises UnknownProject and ValueError (the project has no such repo)."""
        with self._lock:
            doc = self._load(self.projects_path, "projects")
            entry = None
            for candidate in doc["projects"]:
                if candidate.get("name") == name:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownProject(name)
            repos = project_repos(entry)
            kept = [repo for repo in repos if repo.get("name") != repo_name]
            if len(kept) == len(repos):
                raise ValueError("unknown repository %r" % (repo_name,))
            if kept:
                entry["repos"] = kept
                entry["repo"] = kept[0].get("path")
                entry["url"] = kept[0].get("url")
            else:
                entry.pop("repos", None)
                entry["repo"] = None
                entry["url"] = None
            self._save(self.projects_path, doc)
            return dict(entry)

    def delete_project(self, name):
        """Remove a project, all its conversations, and their transcript files.

        Refuses ``agent-orchestrator`` (the fleet's own project). Never deletes
        repository folders on disk -- the caller handles fleet-owned folder
        cleanup after checking for shared repos and user-owned paths.
        Returns ``{"project": dict, "deleted_conversations": [id, ...]}``.
        """
        if str(name or "").strip() == "agent-orchestrator":
            raise ValueError("cannot delete agent-orchestrator")
        with self._lock:
            pdoc = self._load(self.projects_path, "projects")
            target = None
            kept_projects = []
            for entry in pdoc["projects"]:
                if entry.get("name") == name and target is None:
                    target = dict(entry)
                else:
                    kept_projects.append(entry)
            if target is None:
                raise UnknownProject(name)
            cdoc = self._load(self.conversations_path, "conversations")
            deleted_cids = []
            kept_convs = []
            for conv in cdoc["conversations"]:
                if conv.get("project") == name:
                    if conv.get("pinned"):
                        raise ValueError(
                            "cannot delete project that owns the pinned boss conversation"
                        )
                    cid = str(conv.get("id") or "")
                    if cid:
                        deleted_cids.append(cid)
                else:
                    kept_convs.append(conv)
            pdoc["projects"] = kept_projects
            self._save(self.projects_path, pdoc)
            cdoc["conversations"] = kept_convs
            self._save(self.conversations_path, cdoc)

            for cid in deleted_cids:
                tpath = self.transcript_path(cid)
                try:
                    os.unlink(tpath)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
            if deleted_cids:
                self._purge_queue_state(deleted_cids)
            return {"project": target, "deleted_conversations": deleted_cids}

    def get_project(self, name):
        with self._lock:
            for project in self._load(self.projects_path, "projects")["projects"]:
                if project.get("name") == name:
                    return dict(project)
        raise UnknownProject(name)

    def list_projects(self):
        with self._lock:
            doc = self._load(self.projects_path, "projects")
            return sorted((dict(p) for p in doc["projects"]),
                          key=lambda p: p.get("name", ""))

    def conversation_count(self, project):
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            return sum(1 for c in doc["conversations"] if c.get("project") == project)

    # -- conversations ------------------------------------------------------

    def create_conversation(self, project, session_id, pinned=False, title=None,
                            model=None, provider=None):
        """Create a conversation with a fresh random id and the given uuid4
        session id. Title starts as "new conversation" (or ``title``) and is
        set from the first user message by append_message. ``pinned`` marks
        the one boss conversation (at most one is pinned; see
        pin_conversation). The entry always carries a ``tasks`` list (task ids
        submitted from this conversation, newest last); entries written by
        older versions lack the key and read as [].  ``model`` is the model
        alias the conversation's session is pinned to ("" when unknown): a
        client shows it, and older entries simply read as empty."""
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            while True:
                conversation_id = secrets.token_hex(6)
                if not any(c.get("id") == conversation_id for c in doc["conversations"]):
                    break
            now = self._clock()
            if pinned:
                # at most one pinned conversation: creating a pinned one
                # unpins every other
                for other in doc["conversations"]:
                    other["pinned"] = False
            entry = {"id": conversation_id, "project": project,
                     "title": title or "new conversation", "session_id": session_id,
                     "created": now, "last_activity": now, "message_count": 0,
                     "pinned": bool(pinned), "tasks": [],
                     "model": str(model or ""),
                     # Which provider owns the session above ("" when nobody
                     # said): a role change starts a fresh session on the new
                     # one instead of resuming another provider's session, and
                     # older entries simply read as empty.
                     "provider": str(provider or ""),
                     # Turn and session accounting: user_turns numbers the
                     # turn output dirs (system marker rows must not shift it),
                     # session_tokens is the current vibe session's spend,
                     # total_tokens the whole conversation's, and
                     # session_generation counts transparent rollovers.
                     "user_turns": 0, "session_tokens": 0, "total_tokens": 0,
                     "session_generation": 0}
            doc["conversations"].append(entry)
            self._save(self.conversations_path, doc)
            path = self.transcript_path(conversation_id)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            return dict(entry)

    def get_conversation(self, conversation_id):
        with self._lock:
            for entry in self._load(self.conversations_path, "conversations")["conversations"]:
                if entry.get("id") == conversation_id:
                    return dict(entry)
        raise UnknownConversation(conversation_id)

    def list_conversations(self, project=None):
        """Conversations, newest first (``last_activity``/``id`` descending).
        With ``project``, only that project's own conversations are returned:
        the boss conversation is scoped to ``agent-orchestrator`` and never
        spills into other projects' views."""
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            convs = [dict(c) for c in doc["conversations"]]
            if project is not None:
                convs = [c for c in convs if c.get("project") == project]
            convs.sort(key=lambda c: (c.get("last_activity", 0), c.get("id", "")),
                       reverse=True)
            # Inside its own project (or the unfiltered list), keep the boss
            # conversation first while preserving newest-first order otherwise.
            convs.sort(key=lambda c: bool(c.get("pinned")), reverse=True)
            return convs

    def conversation_for_session(self, session_id):
        """The conversation whose current session is ``session_id``, or None.

        A turn's environment carries the vibe session id, not the conversation
        id; this is the one lookup that ties the two together (a rolled-over
        conversation carries its fresh session id, so the answer follows the
        rollover automatically).
        """
        if not session_id:
            return None
        with self._lock:
            for entry in self._load(self.conversations_path, "conversations")["conversations"]:
                if entry.get("session_id") == session_id:
                    return dict(entry)
        return None

    def pinned_conversation(self):
        """The one pinned conversation, or None. Old entries without the
        key read as not pinned."""
        with self._lock:
            for entry in self._load(self.conversations_path, "conversations")["conversations"]:
                if entry.get("pinned"):
                    return dict(entry)
        return None

    def ensure_boss_conversation(self, model=None, provider=None):
        """Ensure one pinned ``boss`` conversation exists; returns it when it
        was created and None when there was nothing to do.

        The check and the create happen inside one ``self._lock`` hold, so
        server threads racing on a fresh store (two concurrent
        ``GET /v1/conversations``) can never create two pinned rows. A
        conversation the user pinned themselves is never stolen -- only a
        missing pinned entry is filled -- and with no project yet there is
        nothing to create in, so this stays a no-op without writing a file.
        If an unused auto-created ``boss`` conversation sits in another
        project while ``agent-orchestrator`` is registered, move it into
        ``agent-orchestrator`` so it stays scoped there.
        """
        with self._lock:
            projects = self.list_projects()
            has_ao = any(p.get("name") == "agent-orchestrator" for p in projects)
            existing = self.pinned_conversation()
            if existing is not None:
                if has_ao and existing.get("project") != "agent-orchestrator":
                    doc = self._load(self.conversations_path, "conversations")
                    for entry in doc["conversations"]:
                        if entry.get("id") == existing.get("id"):
                            entry["project"] = "agent-orchestrator"
                            # Moving to a new repo directory invalidates the old
                            # provider session; clearing model + minting a fresh
                            # session id forces a clean summary rollover on the
                            # next turn (without backfill_provider overwriting it).
                            if int(entry.get("message_count") or 0) > 0:
                                entry["model"] = ""
                                entry["session_id"] = str(uuid4())
                            self._save(self.conversations_path, doc)
                            break
                return None
            if not projects:
                return None
            # Prefer agent-orchestrator when present so the admin boss chat
            # lives in its own project rather than whichever project happens
            # to be first in projects.json.
            target = "agent-orchestrator" if has_ao else projects[0]["name"]
            return self.create_conversation(target, str(uuid4()),
                                            pinned=True, title="boss", model=model,
                                            provider=provider)

    def pin_conversation(self, conversation_id):
        """Pin one conversation and unpin every other: at most one
        conversation is pinned at any time. Returns the pinned entry."""
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            entry = None
            for candidate in doc["conversations"]:
                if candidate.get("id") == conversation_id:
                    entry = candidate
                else:
                    candidate["pinned"] = False
            if entry is None:
                raise UnknownConversation(conversation_id)
            entry["pinned"] = True
            self._save(self.conversations_path, doc)
            return dict(entry)

    def record_task(self, conversation_id, task_id):
        """Record a task id submitted from this conversation (newest last,
        deduplicated, capped at TASK_IDS_MAX). Entries written by older
        versions lack the ``tasks`` key and read as []. Returns the updated
        conversation entry."""
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
            raise ValueError("invalid task id %r" % (task_id,))
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            entry = None
            for candidate in doc["conversations"]:
                if candidate.get("id") == conversation_id:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownConversation(conversation_id)
            tasks = entry.get("tasks")
            if not isinstance(tasks, list):
                tasks = []
            tasks = [t for t in tasks if isinstance(t, str)]
            if task_id not in tasks:
                tasks.append(task_id)
            entry["tasks"] = tasks[-TASK_IDS_MAX:]
            self._save(self.conversations_path, doc)
            return dict(entry)

    def find_conversation_for_task(self, task_id):
        """Return the newest conversation that recorded ``task_id``, or None."""
        if not isinstance(task_id, str) or not task_id:
            return None
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            found = None
            for candidate in doc["conversations"]:
                tasks = candidate.get("tasks")
                if isinstance(tasks, list) and task_id in tasks:
                    found = candidate
            return dict(found) if found is not None else None

    def delete_conversation(self, conversation_id):
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            kept = [c for c in doc["conversations"] if c.get("id") != conversation_id]
            if len(kept) == len(doc["conversations"]):
                raise UnknownConversation(conversation_id)
            doc["conversations"] = kept
            self._save(self.conversations_path, doc)
            try:
                os.unlink(self.transcript_path(conversation_id))
            except OSError:
                pass
            self._purge_queue_state([conversation_id])

    def _append_line(self, path, line):
        """Append one newline-terminated line to a transcript, durably.

        The end of the file is recorded before anything is written, so a write
        that stops halfway -- a full disk, RLIMIT_FSIZE, a short write -- is cut
        back to where it started instead of leaving a partial line that would
        swallow every later message and make the whole conversation unreadable.
        A fragment a previous crash left behind is dropped first (a complete
        record that only lost its newline is kept, its newline restored), so the
        file stays strictly newline-delimited.
        """
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            end = os.lseek(fd, 0, os.SEEK_END)
            tail = _last_line_start(fd, end)
            data = line
            if tail < end:
                os.lseek(fd, tail, os.SEEK_SET)
                if _decode_message(os.read(fd, end - tail)) is None:
                    os.ftruncate(fd, tail)
                    end = tail
                else:
                    data = b"\n" + line
            try:
                _write_all(fd, data)
                os.fsync(fd)
            except BaseException:
                try:
                    os.ftruncate(fd, end)
                    os.fsync(fd)
                except OSError:
                    pass
                raise
        finally:
            os.close(fd)

    def append_message(self, conversation_id, role, text, stopped=False, usage=None):
        """Append one message to the transcript (fsync) and advance the
        conversation's message_count/last_activity (and title when this is
        the first message and it is from the user). Returns (message,
        conversation)."""
        if role not in ROLES:
            raise ValueError("invalid role %r" % (role,))
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        if usage is not None and not isinstance(usage, dict):
            raise ValueError("usage must be an object or null")
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            entry = None
            for candidate in doc["conversations"]:
                if candidate.get("id") == conversation_id:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownConversation(conversation_id)
            now = self._clock()
            message = {"role": role, "text": text, "ts": now,
                       "stopped": bool(stopped), "usage": usage}
            line = json.dumps(message).encode("utf-8") + b"\n"
            path = self.transcript_path(conversation_id)
            self._append_line(path, line)
            os.chmod(path, 0o600)
            entry["message_count"] = int(entry.get("message_count", 0)) + 1
            entry["last_activity"] = now
            if role == "user":
                entry["user_turns"] = user_turn_count(entry) + 1
                if entry["user_turns"] == 1:
                    entry["title"] = collapse_title(text) or "new conversation"
            self._save(self.conversations_path, doc)
            return dict(message), dict(entry)

    def add_usage(self, conversation_id, tokens, session_tokens=None):
        """Add one turn's token spend to the conversation: ``session_tokens``
        (the current vibe session) and ``total_tokens`` (every session of this
        conversation). ``session_tokens`` is the share of ``tokens`` that
        belongs to the session still current at the end of the turn (it
        defaults to the whole turn): a message that rolled its session over
        charges the fresh session only its own share, so the rollover threshold
        is not re-triggered by the previous session's spend. Negative or
        non-int values are refused. Returns the updated entry."""
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)) or tokens < 0:
            raise ValueError("tokens must be a non-negative number")
        if session_tokens is None:
            session_tokens = tokens
        if (isinstance(session_tokens, bool)
                or not isinstance(session_tokens, (int, float))
                or session_tokens < 0):
            raise ValueError("session tokens must be a non-negative number")
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            entry = None
            for candidate in doc["conversations"]:
                if candidate.get("id") == conversation_id:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownConversation(conversation_id)
            entry["session_tokens"] = (counter(entry, "session_tokens")
                                       + int(session_tokens))
            entry["total_tokens"] = counter(entry, "total_tokens") + int(tokens)
            self._save(self.conversations_path, doc)
            return dict(entry)

    def rollover_session(self, conversation_id, session_id, provider=None):
        """Point the conversation at a brand new session: the session id is
        replaced, ``session_generation`` is incremented and the new session's
        token counter restarts at zero (``total_tokens`` keeps the
        conversation's whole spend). ``provider`` records which provider the
        fresh session belongs to when the caller knows. Returns the entry."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session id must be a non-empty string")
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            entry = None
            for candidate in doc["conversations"]:
                if candidate.get("id") == conversation_id:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownConversation(conversation_id)
            entry["session_id"] = session_id
            entry["session_generation"] = counter(entry, "session_generation") + 1
            entry["session_tokens"] = 0
            if provider:
                entry["provider"] = str(provider)
            self._save(self.conversations_path, doc)
            return dict(entry)

    def set_session_provider(self, conversation_id, provider, model=None,
                             effort=None, fallback=False):
        """Record which provider, model and effort answer this conversation now.

        The chat engine calls this after every turn, including a turn its
        provider fell back on, so the header and the API show what really
        answered -- and so the next message knows whether the stored session
        still belongs to the resolved triple (a changed model or effort needs a
        fresh session just as a changed provider does). ``fallback`` says the
        session is on the fallback provider because the resolved one could not
        serve it, which is the one case where the header keeps the stored
        values instead of the live settings. Returns the updated entry.
        """
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("provider must be a non-empty string")
        with self._lock:
            doc = self._load(self.conversations_path, "conversations")
            entry = None
            for candidate in doc["conversations"]:
                if candidate.get("id") == conversation_id:
                    entry = candidate
                    break
            if entry is None:
                raise UnknownConversation(conversation_id)
            entry["provider"] = provider.strip()
            if model:
                entry["model"] = str(model)
            if effort:
                entry["effort"] = str(effort)
            if fallback:
                entry["fallback"] = True
            else:
                entry.pop("fallback", None)
            self._save(self.conversations_path, doc)
            return dict(entry)


    def read_messages(self, conversation_id):
        """The full transcript, oldest first.

        A whole line that is not a message raises CorruptState rather than being
        skipped. The *last* line is the one exception: a write cut short by a
        crash, a full disk or RLIMIT_FSIZE leaves bytes with no newline after
        them, and those must never make the messages written before them
        unreadable -- a complete record that only lost its newline is returned,
        anything else is ignored (and the next append_message starts a fresh
        line rather than gluing onto it; see :meth:`_append_line`). A *whole*
        line that glued complete records behind a broken prefix was written
        before that protection landed: every complete message on it is
        salvaged, and only a line holding no complete message is corruption.
        """
        with self._lock:
            self.get_conversation(conversation_id)
            path = self.transcript_path(conversation_id)
            try:
                with open(path, "rb") as handle:
                    raw = handle.read()
            except FileNotFoundError:
                return []
            except OSError as error:
                raise CorruptState("transcript %s is unreadable: %s" % (conversation_id, error))
            lines = raw.split(b"\n")
            tail = lines.pop()
            messages = []
            for number, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                messages.extend(_parse_message(conversation_id, number, line))
            if tail.strip():
                message = _decode_message(tail)
                if message is not None:
                    messages.append(message)
            return messages

    # -- server-side queued messages and per-conversation job state ---------

    @staticmethod
    def _default_job_state():
        return {
            "turn_in_progress": False,
            "needs_continue": False,
            "continue_reason": "",
            "continue_detail": "",
            "continue_attempts": 0,
            "pending_user_text": "",
            "review_failed": False,
            "review_detail": "",
            "stuck_paused": False,
            "stuck_reason": "",
            "resume_at": 0.0,
            "tracked_tasks": [],
            "handled_task_states": {},
            "recent_client_ids": [],
        }

    @classmethod
    def _normalize_job_state(cls, raw):
        doc = cls._default_job_state()
        if not isinstance(raw, dict):
            return doc
        doc["turn_in_progress"] = bool(raw.get("turn_in_progress", False))
        doc["needs_continue"] = bool(raw.get("needs_continue", False))
        doc["continue_reason"] = str(raw.get("continue_reason") or "")[:64]
        doc["continue_detail"] = str(raw.get("continue_detail") or "")[:400]
        attempts = raw.get("continue_attempts", 0)
        if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 0:
            doc["continue_attempts"] = attempts
        doc["pending_user_text"] = str(raw.get("pending_user_text") or "")[:MAX_PENDING_USER_TEXT_CHARS]
        doc["review_failed"] = bool(raw.get("review_failed", False))
        doc["review_detail"] = str(raw.get("review_detail") or "")[:400]
        doc["stuck_paused"] = bool(raw.get("stuck_paused", False))
        doc["stuck_reason"] = str(raw.get("stuck_reason") or "")[:400]
        resume_at = raw.get("resume_at", 0.0)
        if (isinstance(resume_at, (int, float))
                and not isinstance(resume_at, bool)
                and math.isfinite(resume_at)
                and resume_at > 0):
            doc["resume_at"] = float(resume_at)
        else:
            doc["resume_at"] = 0.0
        tasks = raw.get("tracked_tasks")
        if isinstance(tasks, list):
            seen = []
            for tid in tasks:
                if isinstance(tid, str) and TASK_ID.fullmatch(tid) and tid not in seen:
                    seen.append(tid)
            doc["tracked_tasks"] = seen[-MAX_TRACKED_JOB_TASKS:]
        handled = raw.get("handled_task_states")
        if isinstance(handled, dict):
            cleaned = {}
            for tid, st in handled.items():
                if isinstance(tid, str) and TASK_ID.fullmatch(tid) and isinstance(st, str) and st:
                    cleaned[tid] = st.strip().lower()[:32]
            if len(cleaned) > MAX_TRACKED_JOB_TASKS * 2:
                cleaned = dict(list(cleaned.items())[-(MAX_TRACKED_JOB_TASKS * 2):])
            doc["handled_task_states"] = cleaned
        cids = raw.get("recent_client_ids")
        if isinstance(cids, list):
            seen_cids = []
            for cid in cids:
                if isinstance(cid, str) and cid and len(cid) <= 64 and cid not in seen_cids:
                    seen_cids.append(cid)
            doc["recent_client_ids"] = seen_cids[-50:]
        return doc

    def _load_queue_doc(self):
        try:
            with open(self.message_queues_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return {"queues": {}, "job_state": {}}
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise CorruptState("%s is corrupt: %s" % (MESSAGE_QUEUES_NAME, error))
        if not isinstance(raw, dict):
            raise CorruptState("%s has no object" % MESSAGE_QUEUES_NAME)
        queues = raw.get("queues")
        job_state = raw.get("job_state")
        if queues is None:
            queues = {}
        if job_state is None:
            job_state = {}
        if not isinstance(queues, dict) or not isinstance(job_state, dict):
            raise CorruptState("%s has invalid shape" % MESSAGE_QUEUES_NAME)
        return {"queues": queues, "job_state": job_state}

    def _save_queue_doc(self, doc):
        self._save(self.message_queues_path, doc)

    def _purge_queue_state(self, conversation_ids):
        if not conversation_ids:
            return
        try:
            doc = self._load_queue_doc()
        except CorruptState:
            return
        changed = False
        for cid in conversation_ids:
            key = str(cid or "")
            if key in doc["queues"]:
                doc["queues"].pop(key, None)
                changed = True
            if key in doc["job_state"]:
                doc["job_state"].pop(key, None)
                changed = True
        if changed:
            self._save_queue_doc(doc)

    def _public_queue_item(self, item, now):
        editing_until = item.get("editing_until") or 0.0
        try:
            editing = float(editing_until) > float(now)
        except (TypeError, ValueError):
            editing = False
        return {
            "id": str(item.get("id") or ""),
            "text": str(item.get("text") or ""),
            "created_at": float(item.get("created_at") or 0.0),
            "editing": editing,
        }

    def _public_queue(self, items, now):
        return [self._public_queue_item(item, now)
                for item in (items or []) if isinstance(item, dict) and item.get("id")]

    def list_queued_messages(self, conversation_id):
        """Queued messages waiting for ``conversation_id``, oldest first."""
        with self._lock:
            doc = self._load_queue_doc()
            now = self._clock()
            items = doc["queues"].get(str(conversation_id)) or []
            return self._public_queue(items, now)

    def queued_message_count(self, conversation_id):
        """How many messages are currently queued for ``conversation_id``."""
        with self._lock:
            doc = self._load_queue_doc()
            items = doc["queues"].get(str(conversation_id)) or []
            return sum(1 for item in items if isinstance(item, dict) and item.get("id"))

    def enqueue_message(self, conversation_id, text, front=False, client_id=""):
        """Persist one queued message for ``conversation_id`` on worker1.

        If ``client_id`` is provided and matches an already-queued or recently
        accepted item for this conversation, returns that existing state
        idempotently without queueing or executing a duplicate.

        Returns ``(item, queued_messages)``. Raises UnknownConversation when
        the conversation does not exist, ValueError on blank text or full queue.
        """
        value = str(text or "").strip()
        if not value:
            raise ValueError("queued message cannot be empty")
        cid_key = str(client_id or "").strip()[:64]
        with self._lock:
            self.get_conversation(conversation_id)
            doc = self._load_queue_doc()
            key = str(conversation_id)
            items = list(doc["queues"].get(key) or [])
            now = self._clock()
            if cid_key:
                for existing in items:
                    if isinstance(existing, dict) and existing.get("client_id") == cid_key:
                        return (self._public_queue_item(existing, now),
                                self._public_queue(items, now))
                job = self._normalize_job_state(doc["job_state"].get(key))
                if cid_key in job["recent_client_ids"]:
                    # Already accepted & dispatched before a client timeout retry.
                    return ({"id": "", "text": value, "created_at": now,
                             "editing": False, "duplicate": True},
                            self._public_queue(items, now))
            if len(items) >= MAX_QUEUED_MESSAGES:
                raise ValueError("message queue is full (%d max)" % MAX_QUEUED_MESSAGES)
            item = {
                "id": "mq_" + secrets.token_hex(6),
                "text": value,
                "created_at": now,
                "editing_until": 0.0,
            }
            if cid_key:
                item["client_id"] = cid_key
                job = self._normalize_job_state(doc["job_state"].get(key))
                cids = list(job["recent_client_ids"])
                cids.append(cid_key)
                job["recent_client_ids"] = cids[-50:]
                doc["job_state"][key] = job
            if front:
                items.insert(0, item)
            else:
                items.append(item)
            doc["queues"][key] = items
            self._save_queue_doc(doc)
            return self._public_queue_item(item, now), self._public_queue(items, now)

    def edit_queued_message(self, conversation_id, item_id, text=None,
                            editing=None, lease_seconds=EDIT_LEASE_SECONDS):
        """Edit a queued message's text and/or edit-pause lock.

        Returns ``(item_or_None, queued_messages, found)``. ``found`` is False
        when ``item_id`` is no longer queued (already dispatched or cancelled).
        Saving empty text removes the item and returns ``(None, list, True)``.
        """
        with self._lock:
            self.get_conversation(conversation_id)
            doc = self._load_queue_doc()
            key = str(conversation_id)
            items = list(doc["queues"].get(key) or [])
            now = self._clock()
            idx = next((i for i, it in enumerate(items)
                        if isinstance(it, dict) and str(it.get("id")) == str(item_id)), -1)
            if idx < 0:
                return None, self._public_queue(items, now), False
            item = dict(items[idx])
            if text is not None:
                value = str(text).strip()
                if not value:
                    items.pop(idx)
                    if items:
                        doc["queues"][key] = items
                    else:
                        doc["queues"].pop(key, None)
                    self._save_queue_doc(doc)
                    return None, self._public_queue(items, now), True
                item["text"] = value
                item["editing_until"] = 0.0
            if editing is not None:
                if editing:
                    lease = max(1.0, float(lease_seconds or EDIT_LEASE_SECONDS))
                    item["editing_until"] = now + lease
                else:
                    item["editing_until"] = 0.0
            items[idx] = item
            doc["queues"][key] = items
            self._save_queue_doc(doc)
            return self._public_queue_item(item, now), self._public_queue(items, now), True

    def cancel_queued_message(self, conversation_id, item_id):
        """Remove one queued message by id; returns ``(removed_or_None, list)``."""
        with self._lock:
            self.get_conversation(conversation_id)
            doc = self._load_queue_doc()
            key = str(conversation_id)
            items = list(doc["queues"].get(key) or [])
            now = self._clock()
            idx = next((i for i, it in enumerate(items)
                        if isinstance(it, dict) and str(it.get("id")) == str(item_id)), -1)
            if idx < 0:
                return None, self._public_queue(items, now)
            removed = items.pop(idx)
            if items:
                doc["queues"][key] = items
            else:
                doc["queues"].pop(key, None)
            self._save_queue_doc(doc)
            return self._public_queue_item(removed, now), self._public_queue(items, now)

    def peek_next_queued_message(self, conversation_id):
        """Return the oldest waiting message if head is not paused for edit, without removing it."""
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            items = list(doc["queues"].get(key) or [])
            if not items:
                return None
            head = items[0]
            if not isinstance(head, dict) or not head.get("id"):
                return None
            now = self._clock()
            try:
                editing_until = float(head.get("editing_until") or 0.0)
            except (TypeError, ValueError):
                editing_until = 0.0
            if editing_until > now:
                return None
            return self._public_queue_item(head, now)

    def pop_next_queued_message(self, conversation_id):
        """Pop the oldest waiting message if its head is not paused for edit."""
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            items = list(doc["queues"].get(key) or [])
            if not items:
                return None
            head = items[0]
            if not isinstance(head, dict):
                items.pop(0)
                doc["queues"][key] = items
                self._save_queue_doc(doc)
                return None
            now = self._clock()
            try:
                editing_until = float(head.get("editing_until") or 0.0)
            except (TypeError, ValueError):
                editing_until = 0.0
            if editing_until > now:
                # Strictly FIFO: a paused head pauses the whole line.
                return None
            popped = items.pop(0)
            if items:
                doc["queues"][key] = items
            else:
                doc["queues"].pop(key, None)
            self._save_queue_doc(doc)
            return self._public_queue_item(popped, now)

    def requeue_front(self, conversation_id, item):
        """Put a popped message back at the front (e.g. if dispatch raced)."""
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            return
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            items = list(doc["queues"].get(key) or [])
            restored = {
                "id": str(item.get("id") or ("mq_" + secrets.token_hex(6))),
                "text": str(item.get("text") or "").strip(),
                "created_at": float(item.get("created_at") or self._clock()),
                "editing_until": 0.0,
            }
            if not any(isinstance(it, dict) and it.get("id") == restored["id"] for it in items):
                items.insert(0, restored)
                doc["queues"][key] = items
                self._save_queue_doc(doc)

    def get_job_state(self, conversation_id):
        """Return persisted job continuation / worker-wait state for ``cid``."""
        with self._lock:
            doc = self._load_queue_doc()
            return self._normalize_job_state(doc["job_state"].get(str(conversation_id)))

    def update_job_state(self, conversation_id, **fields):
        """Merge ``fields`` into ``conversation_id``'s persisted job state."""
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            merged = self._normalize_job_state(doc["job_state"].get(key))
            merged.update(fields)
            normalized = self._normalize_job_state(merged)
            doc["job_state"][key] = normalized
            self._save_queue_doc(doc)
            return dict(normalized)

    def reset_job_state(self, conversation_id, keep_tasks=()):
        """Reset job state when a fresh user job begins.

        Preserves ``recent_client_ids`` (for enqueue idempotency) and any
        still-in-flight ``keep_tasks`` (and their handled states) so stepping
        in while a worker task is still running never loses track of it.
        """
        keep = [str(t) for t in (keep_tasks or ()) if isinstance(t, str) and TASK_ID.fullmatch(t)]
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            prev = self._normalize_job_state(doc["job_state"].get(key))
            fresh = self._default_job_state()
            fresh["recent_client_ids"] = list(prev["recent_client_ids"])
            if keep:
                kept_tasks = []
                for tid in keep:
                    if tid not in kept_tasks:
                        kept_tasks.append(tid)
                fresh["tracked_tasks"] = kept_tasks[-MAX_TRACKED_JOB_TASKS:]
                fresh["handled_task_states"] = {
                    tid: st for tid, st in prev["handled_task_states"].items()
                    if tid in kept_tasks
                }
            doc["job_state"][key] = fresh
            self._save_queue_doc(doc)
            return dict(fresh)

    def record_job_task(self, conversation_id, task_id):
        """Track a worker task submitted during the current job."""
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
            return self.get_job_state(conversation_id)
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            state = self._normalize_job_state(doc["job_state"].get(key))
            tasks = list(state["tracked_tasks"])
            if task_id not in tasks:
                tasks.append(task_id)
            state["tracked_tasks"] = tasks[-MAX_TRACKED_JOB_TASKS:]
            # Submitting a worker task is forward progress, never stuck.
            state["continue_attempts"] = 0
            state["stuck_paused"] = False
            state["stuck_reason"] = ""
            doc["job_state"][key] = state
            self._save_queue_doc(doc)
            return dict(state)

    def mark_job_task_handled(self, conversation_id, task_id, status):
        """Record that an auto-wake turn handled ``task_id`` in ``status``."""
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
            return self.get_job_state(conversation_id)
        st = str(status or "").strip().lower()[:32]
        if not st:
            return self.get_job_state(conversation_id)
        with self._lock:
            doc = self._load_queue_doc()
            key = str(conversation_id)
            state = self._normalize_job_state(doc["job_state"].get(key))
            handled = dict(state["handled_task_states"])
            handled[task_id] = st
            state["handled_task_states"] = handled
            state["continue_attempts"] = 0
            doc["job_state"][key] = state
            self._save_queue_doc(doc)
            return dict(state)

    def conversations_with_pending_work(self):
        """Conversation ids that have queued messages, pending continue, or tracked tasks."""
        with self._lock:
            doc = self._load_queue_doc()
            cids = set()
            for cid, items in doc["queues"].items():
                if isinstance(items, list) and items:
                    cids.add(str(cid))
            for cid, raw in doc["job_state"].items():
                st = self._normalize_job_state(raw)
                if (st["turn_in_progress"] or st["needs_continue"]
                        or st["review_failed"] or st["tracked_tasks"]
                        or st["resume_at"] > 0.0
                        or bool(st["pending_user_text"])):
                    cids.add(str(cid))
            return sorted(cids)
