"""Global and per-project Fleet notes, kept on worker1 and never in a repository.

Every note lives under ``<home>/notes``: ``_global.md`` holds the notes that
apply to every project, ``<project>.md`` holds one project's notes. The
directory is ``0700`` and every file ``0600``, writes go through a temporary
file plus ``os.replace``, and symlinks are refused on the directory, the lock,
the note file and a seed file, so a note can never be redirected into a git
checkout or a shared path.

A suggestion is a note a person has to approve before it becomes real:
:func:`propose_suggestion` only appends to ``suggestions.json``, and
:func:`approve_suggestion` holds the notes lock across the whole
read-modify-write -- read the suggestions, read or seed the current note,
compute the new content, write the note, mark the suggestion approved, write
the suggestions -- so a concurrent :func:`write_notes` can never be silently
lost.
"""

import errno
import fcntl
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

#: The scope name that reads and writes the fleet-wide note file.
GLOBAL_SCOPE = "global"
#: Folder under ``home`` that holds every note file.
NOTES_DIR_NAME = "notes"
#: File name of the single exclusive lock, inside the notes folder.
LOCK_NAME = ".notes.lock"
#: File name of the pending/approved/rejected suggestion list.
SUGGESTIONS_NAME = "suggestions.json"
#: File name of the fleet-wide note, inside the notes folder.
GLOBAL_NOTE_NAME = "_global.md"
#: Where a project's first-version ``NOTES.md`` is looked for by default.
DEFAULT_COCKPIT_PROJECTS = "~/cockpit-projects"
#: The two ways an approved suggestion changes a note.
SUGGESTION_MODES = ("append", "replace")
#: Every suggestion id starts with this.
SUGGESTION_ID_PREFIX = "ns_"

_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GLOBAL_HEADER = "## Global Fleet Notes (all projects)"
_REMINDER = ("_Fleet notes live on worker1 only: never add them to a repository, "
             "never commit them and never push them._")


def _validate_text(text, label="text"):
    """``text`` unchanged, or ValueError when it cannot be stored as UTF-8.

    NUL bytes and lone surrogates are refused: a NUL truncates the file for
    most readers, and a lone surrogate cannot even be encoded.
    """
    if not isinstance(text, str):
        raise ValueError("%s must be a string" % label)
    if "\x00" in text:
        raise ValueError("%s must not contain NUL bytes" % label)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("%s must be valid UTF-8 text" % label) from exc
    return text


def validate_scope(scope):
    """The canonical scope name, or ValueError for anything unsafe.

    ``"global"`` is the fleet-wide note. A project scope is a short name a
    file name can be built from, so it never holds a path separator, a NUL, a
    leading dot or underscore, and it is never ``_global`` (the file the
    global scope already owns).
    """
    if not isinstance(scope, str):
        raise ValueError("Invalid notes scope: %r" % (scope,))
    if not scope:
        raise ValueError("Notes scope must not be empty")
    if "\x00" in scope:
        raise ValueError("Notes scope must not contain NUL bytes")
    if "/" in scope or "\\" in scope:
        raise ValueError("Notes scope must not contain a path separator: %r" % scope)
    if scope in (".", "..") or scope.startswith("_"):
        raise ValueError("Invalid notes scope: %r" % scope)
    if scope == GLOBAL_SCOPE:
        return GLOBAL_SCOPE
    if not _SCOPE_RE.fullmatch(scope):
        raise ValueError("Invalid notes scope %r: expected 'global' or a name "
                         "matching %s" % (scope, _SCOPE_RE.pattern))
    return scope


def _home_path(home):
    if home is None or str(home) == "":
        raise ValueError("home must not be empty")
    return Path(os.path.expanduser(str(home)))


def _notes_dir_path(home):
    """``<home>/notes`` as a path, creating and checking nothing."""
    return _home_path(home) / NOTES_DIR_NAME


def _readonly_notes_dir(home):
    """``<home>/notes`` verified like :func:`notes_dir`, but never created.

    Read-only helpers use this instead of :func:`notes_dir`, so a plain read of
    a note that does not exist never leaves an empty notes folder -- or its
    lock -- behind. ``None`` means the folder is not there, which reads as
    "no notes"; a symlink or a file where the folder belongs is refused exactly
    as :func:`notes_dir` refuses it.
    """
    path = _notes_dir_path(home)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("Notes directory is not usable: %s" % path) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("Notes directory is not a real directory: %s" % path)
    return path


def notes_dir(home):
    """``<home>/notes``, created ``0700`` and verified to be a real directory.

    Creating the folder is race-free: ``<home>`` is made with ``makedirs``,
    ``<home>/notes`` with a plain ``mkdir`` whose ``FileExistsError`` means
    another process (or thread) got there first, and the winner is then
    checked with ``lstat`` so a symlink is refused instead of written through.
    """
    base = _home_path(home)
    os.makedirs(base, exist_ok=True)
    path = base / NOTES_DIR_NAME
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass

    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ValueError("Notes directory is not usable: %s" % path) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("Notes directory is not a real directory: %s" % path)
    if stat.S_IMODE(info.st_mode) != 0o700:
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise ValueError("Cannot restrict notes directory %s: %s"
                             % (path, exc)) from exc
    return path


def _open_no_follow(path, flags, mode=0o600):
    """``os.open`` that refuses a symlink and says so in ValueError."""
    try:
        return os.open(path, flags | os.O_NOFOLLOW, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("Refusing symlinked notes path: %s" % path) from exc
        raise


def _read_bytes(path, label):
    """The bytes of ``path``, or None when it does not exist.

    A symlink is refused. Anything else unreadable raises OSError, which the
    caller decides about: a seed treats it as "no seed", a note file reports it.
    """
    try:
        handle_fd = _open_no_follow(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(handle_fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("%s is not a regular file: %s" % (label, path))
        with os.fdopen(handle_fd, "rb") as handle:
            handle_fd = None
            return handle.read()
    finally:
        if handle_fd is not None:
            try:
                os.close(handle_fd)
            except OSError:
                pass


@contextmanager
def _notes_lock(home):
    """One exclusive ``flock`` on ``<home>/notes/.notes.lock``.

    Held across every read-modify-write of a note. Locking is per open file
    description, so a thread, another process, or another ``os.open`` in this
    same process all contend for it exactly the same way -- which is why the
    inner helpers below never take the lock themselves.
    """
    directory = notes_dir(home)
    lock_path = directory / LOCK_NAME
    lock_fd = _open_no_follow(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            if stat.S_IMODE(os.fstat(lock_fd).st_mode) != 0o600:
                os.fchmod(lock_fd, 0o600)
        except OSError:
            pass
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield directory
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def _atomic_write(path, text, mode=0o600):
    """Write ``text`` to ``path`` through a temp file, mode ``0600``."""
    data = text.encode("utf-8")
    handle_fd, tmp_path = tempfile.mkstemp(prefix=".notes-", suffix=".tmp",
                                           dir=str(path.parent))
    try:
        os.fchmod(handle_fd, mode)
        with os.fdopen(handle_fd, "wb") as handle:
            handle_fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if handle_fd is not None:
            try:
                os.close(handle_fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _note_path_in(directory, scope):
    """The file of one scope inside an already-checked notes directory."""
    name = validate_scope(scope)
    path = directory / (GLOBAL_NOTE_NAME if name == GLOBAL_SCOPE else "%s.md" % name)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise ValueError("Notes file is not usable: %s" % path) from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("Refusing symlinked notes file: %s" % path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Notes file is not a regular file: %s" % path)
    return path


def note_path(home, scope):
    """The file of one scope, refusing a symlinked directory or note file."""
    return _note_path_in(notes_dir(home), scope)


def _read_note_file(path):
    """The note's text, or None when the file does not exist yet."""
    data = _read_bytes(path, "Notes file")
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Notes file is not valid UTF-8: %s" % path) from exc
    return _validate_text(text, "note content")


def _read_note(home, scope):
    """One scope's text read-only, or None when there is no note file yet.

    Nothing is created along the way: a missing notes folder reads as "no note
    file", so a read can never leave ``<home>/notes`` or its lock behind.
    """
    directory = _readonly_notes_dir(home)
    if directory is None:
        return None
    return _read_note_file(_note_path_in(directory, scope))


def _write_note_locked(home, scope, text):
    """Write one note; the caller already holds :func:`_notes_lock`."""
    path = note_path(home, scope)
    body = text
    if body and not body.endswith("\n"):
        body += "\n"
    _atomic_write(path, body)
    return body


def _projects_root(cockpit_projects_dir):
    root = DEFAULT_COCKPIT_PROJECTS if cockpit_projects_dir is None else cockpit_projects_dir
    return Path(os.path.expanduser(str(root)))


def _seed_path(project, cockpit_projects_dir=None):
    return _projects_root(cockpit_projects_dir) / project / "NOTES.md"


def _seed_exists(project, cockpit_projects_dir=None):
    """True when something sits at the seed path; the checks come later.

    ``lstat`` is deliberate: it never follows a symlink and never creates or
    touches anything, so a read can decide whether importing is even worth the
    lock without leaving a mark on the seed or on ``home``.
    """
    try:
        os.lstat(_seed_path(project, cockpit_projects_dir))
    except OSError:
        return False
    return True


def _read_seed_file(path):
    """The text of a seed file, or None for "there is no usable seed".

    A missing file, a symlink, a directory or anything else that is not a
    regular file, an unreadable file, invalid UTF-8 and NUL bytes all read as
    "no seed": seeding never raises and never touches the source file.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        data = _read_bytes(path, "Seed notes file")
    except (OSError, ValueError):
        return None
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        return _validate_text(text, "seed notes")
    except ValueError:
        return None


def _current_note_locked(home, scope, cockpit_projects_dir=None):
    """The note's content, seeding a missing project note; lock already held."""
    content = _read_note_file(note_path(home, scope))
    if content is not None:
        return content
    if scope == GLOBAL_SCOPE:
        return ""
    seed = _read_seed_file(_seed_path(scope, cockpit_projects_dir))
    if seed is None or not seed.strip():
        return ""
    return _write_note_locked(home, scope, seed)


def seed_project_notes(home, project, source_path):
    """Copy ``source_path`` into a missing project note; True when it wrote.

    Holding the lock across the exists-check and the write means seeding can
    never overwrite a note another writer just created.
    """
    name = validate_scope(project)
    if name == GLOBAL_SCOPE:
        raise ValueError("Cannot seed the global notes scope from a project")
    if source_path is None or str(source_path) == "":
        raise ValueError("source_path must not be empty")
    source = Path(os.path.expanduser(str(source_path)))
    with _notes_lock(home):
        if _read_note_file(note_path(home, name)) is not None:
            return False
        seed = _read_seed_file(source)
        if seed is None or not seed.strip():
            return False
        _write_note_locked(home, name, seed)
        return True


def read_notes(home, scope, *, cockpit_projects_dir=None):
    """One scope's notes, seeding a project's first version when it is missing.

    Reading a project scope whose note does not exist yet copies
    ``<cockpit_projects_dir>/<scope>/NOTES.md`` into it, under the lock. A
    missing, unreadable or unusable seed reads as empty notes, never an error.

    A note file that does not exist and no seed file to import is the common
    case on a clean home, and it is answered before the lock: taking the lock
    would create ``<home>/notes`` and its lock file just to read nothing.
    """
    name = validate_scope(scope)
    content = _read_note(home, name)
    if content is not None:
        return content
    if name == GLOBAL_SCOPE:
        return ""
    if not _seed_exists(name, cockpit_projects_dir):
        return ""
    with _notes_lock(home):
        return _current_note_locked(home, name, cockpit_projects_dir)


def write_notes(home, scope, content):
    """Replace one scope's notes atomically and return the text written."""
    name = validate_scope(scope)
    text = _validate_text(content, "note content")
    with _notes_lock(home):
        return _write_note_locked(home, name, text)


def _project_names(projects):
    """Project names from a list/tuple/set of names or records, or a doc."""
    if projects is None:
        return []
    if isinstance(projects, str):
        return [projects]
    if isinstance(projects, dict):
        return [entry["name"] for entry in _project_entries(projects)]
    names = []
    if isinstance(projects, (list, tuple, set, frozenset)):
        for item in projects:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
    return names


def list_scopes(home, projects=None, *, cockpit_projects_dir=None):
    """Every scope with its length, whether it has content, pending count.

    ``global`` comes first, then the project names given and the note files
    already on disk, sorted. One unreadable or corrupt note file is skipped
    instead of breaking the listing of the others.
    """
    names = []
    seen = set()

    def add(candidate):
        try:
            name = validate_scope(candidate)
        except (TypeError, ValueError):
            return
        if name in seen:
            return
        seen.add(name)
        names.append(name)

    add(GLOBAL_SCOPE)
    for candidate in _project_names(projects):
        add(candidate)
    directory = _readonly_notes_dir(home)
    entries = []
    if directory is not None:
        try:
            entries = sorted(os.listdir(directory))
        except OSError:
            entries = []
    for entry in entries:
        if not entry.endswith(".md") or entry == GLOBAL_NOTE_NAME:
            continue
        add(entry[:-3])

    rows = []
    for name in [GLOBAL_SCOPE] + sorted(names[1:], key=lambda item: (item.lower(), item)):
        try:
            content = read_notes(home, name, cockpit_projects_dir=cockpit_projects_dir)
            pending = len(list_suggestions(home, scope=name))
        except (OSError, UnicodeError, ValueError):
            continue
        rows.append({
            "scope": name,
            "content_len": len(content),
            "has_content": bool(content.strip()),
            "pending_suggestions": pending,
        })
    return rows


def _load_projects_doc(path):
    try:
        with open(os.path.expanduser(str(path)), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return []


def _project_entries(projects_doc):
    """The usable project records of a projects.json document, or of a list."""
    doc = projects_doc
    if isinstance(doc, (str, bytes, Path)):
        doc = _load_projects_doc(doc)
    if isinstance(doc, dict):
        doc = doc.get("projects")
    if not isinstance(doc, (list, tuple)):
        return []
    return [entry for entry in doc
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
            and entry["name"].strip()]


def _repos_of(entry):
    """The repositories one project record holds, both shapes of record."""
    repos = entry.get("repos")
    if isinstance(repos, list) and repos:
        return [repo for repo in repos if isinstance(repo, dict)]
    repo = entry.get("repo")
    if isinstance(repo, str) and repo.strip():
        return [{"name": entry.get("name"), "path": repo}]
    return []


def _repo_names(repo):
    """Every lower-case name one repository record answers to."""
    names = set()
    for key in ("name", "folder"):
        value = repo.get(key)
        if isinstance(value, str) and value.strip():
            names.add(value.strip().lower())
    for key in ("path", "repo", "dir", "url"):
        value = repo.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        folder = value.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if folder.lower().endswith(".git"):
            folder = folder[:-4]
        if folder:
            names.add(folder.lower())
    return names


def resolve_project_scope(project_or_repo, projects_doc=None):
    """The project a name belongs to: a sub-repo maps back to its parent.

    ``hami-dcu-exporter`` is the queue name of one repository of the multi-repo
    project ``hami``, so both resolve to the ``hami`` notes. Anything that does
    not match a record is returned as it came in.

    A project's own name is matched against every record before any repository
    folder is consulted, so a repository folder that happens to spell another
    project's name (``hami``'s repo ``p4c`` next to a project ``p4c``) cannot
    pull that name onto the wrong project's notes.
    """
    if not isinstance(project_or_repo, str):
        raise ValueError("project name must be a string")
    raw = project_or_repo.strip()
    if not raw:
        raise ValueError("project name must not be empty")
    name = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    wanted = name.lower()
    entries = _project_entries(projects_doc)
    for entry in entries:
        project = entry["name"].strip()
        if project.lower() == wanted:
            return validate_scope(project)
    for entry in entries:
        project = entry["name"].strip()
        for repo in _repos_of(entry):
            if wanted in _repo_names(repo):
                return validate_scope(project)
    return validate_scope(name)


def _suggestions_path(home):
    """The suggestion file's path, creating and checking nothing."""
    return _notes_dir_path(home) / SUGGESTIONS_NAME


def _load_suggestions(home):
    """The suggestion list, oldest first as stored; [] when there is none."""
    directory = _readonly_notes_dir(home)
    if directory is None:
        return []
    path = directory / SUGGESTIONS_NAME
    try:
        data = _read_bytes(path, "Suggestions file")
    except FileNotFoundError:
        return []
    if data is None:
        return []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Suggestions file is not valid UTF-8: %s" % path) from exc
    if not text.strip():
        return []
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise ValueError("Suggestions file is corrupt: %s" % path) from exc
    if not isinstance(doc, list):
        raise ValueError("Suggestions file must hold a list: %s" % path)
    return [dict(item) for item in doc if isinstance(item, dict)]


def _save_suggestions(home, suggestions):
    """Write the suggestion list atomically ``0600``; lock already held."""
    text = json.dumps(list(suggestions), indent=2, sort_keys=True) + "\n"
    _atomic_write(_suggestions_path(home), text)


def _suggestion_index(suggestions, suggestion_id):
    wanted = str(suggestion_id or "").strip()
    if not wanted:
        return None
    for index, suggestion in enumerate(suggestions):
        if suggestion.get("id") == wanted:
            return index
    return None


def _require_pending(suggestions, index, suggestion_id):
    status = suggestions[index].get("status")
    if status != "pending":
        raise ValueError("Suggestion %s is not pending (status %r)"
                         % (suggestion_id, status))


def _created(suggestion):
    try:
        return float(suggestion.get("created") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def propose_suggestion(home, scope, text, *, reason="", mode="append", author=""):
    """Record a note a person still has to approve; returns the suggestion."""
    name = validate_scope(scope)
    if mode not in SUGGESTION_MODES:
        raise ValueError("mode must be one of %s" % (SUGGESTION_MODES,))
    suggestion_text = _validate_text(text, "suggestion text")
    if not suggestion_text.strip():
        raise ValueError("suggestion text must not be empty")
    suggestion_reason = _validate_text(reason, "suggestion reason")
    suggestion_author = _validate_text(author, "suggestion author")
    with _notes_lock(home):
        suggestions = _load_suggestions(home)
        suggestion = {
            "id": SUGGESTION_ID_PREFIX + os.urandom(6).hex(),
            "scope": name,
            "mode": mode,
            "text": suggestion_text,
            "reason": suggestion_reason,
            "author": suggestion_author,
            "created": time.time(),
            "status": "pending",
        }
        suggestions.append(suggestion)
        _save_suggestions(home, suggestions)
    return suggestion


def list_suggestions(home, *, scope=None, status="pending"):
    """Matching suggestions, oldest first; ``status=None`` means all of them."""
    wanted_scope = None if scope is None else validate_scope(scope)
    rows = []
    for suggestion in _load_suggestions(home):
        if wanted_scope is not None and suggestion.get("scope") != wanted_scope:
            continue
        if status is not None and suggestion.get("status") != status:
            continue
        rows.append(suggestion)
    rows.sort(key=_created)
    return rows


def _append_block(current, text):
    """``text`` appended to ``current`` as its own paragraph."""
    block = text if text.endswith("\n") else text + "\n"
    existing = current.rstrip("\n")
    if not existing.strip():
        return block
    return existing + "\n\n" + block


def approve_suggestion(home, suggestion_id, *, cockpit_projects_dir=None):
    """Apply a pending suggestion to its note; returns (suggestion, content).

    The lock covers the whole read-modify-write -- suggestions, the current
    note (seeded when missing), the new content, the note write, the approved
    status and the suggestions write -- so no concurrent writer is lost.
    """
    wanted = str(suggestion_id or "").strip()
    with _notes_lock(home):
        suggestions = _load_suggestions(home)
        index = _suggestion_index(suggestions, wanted)
        if index is None:
            raise KeyError(wanted or suggestion_id)
        _require_pending(suggestions, index, wanted)
        suggestion = suggestions[index]
        scope = validate_scope(suggestion.get("scope"))
        mode = suggestion.get("mode")
        if mode not in SUGGESTION_MODES:
            raise ValueError("Suggestion %s has an invalid mode: %r" % (wanted, mode))
        text = _validate_text(suggestion.get("text") or "", "suggestion text")
        if not text.strip():
            raise ValueError("Suggestion %s has no text" % wanted)

        current = _current_note_locked(home, scope, cockpit_projects_dir)
        new_content = text if mode == "replace" else _append_block(current, text)
        written = _write_note_locked(home, scope, new_content)

        approved = dict(suggestion)
        approved["status"] = "approved"
        approved["resolved_at"] = time.time()
        suggestions[index] = approved
        _save_suggestions(home, suggestions)
    return approved, written


def reject_suggestion(home, suggestion_id):
    """Mark a pending suggestion rejected without touching the note file."""
    wanted = str(suggestion_id or "").strip()
    with _notes_lock(home):
        suggestions = _load_suggestions(home)
        index = _suggestion_index(suggestions, wanted)
        if index is None:
            raise KeyError(wanted or suggestion_id)
        _require_pending(suggestions, index, wanted)
        rejected = dict(suggestions[index])
        rejected["status"] = "rejected"
        rejected["resolved_at"] = time.time()
        suggestions[index] = rejected
        _save_suggestions(home, suggestions)
    return rejected


def format_notes_block(home, project, *, projects_doc=None, cockpit_projects_dir=None):
    """The markdown prompt block for a project, or "" when there is no note.

    The block carries the reminder that these notes live on worker1 and never
    belong in the repository.
    """
    scope = resolve_project_scope(project, projects_doc)
    global_content = read_notes(home, GLOBAL_SCOPE,
                               cockpit_projects_dir=cockpit_projects_dir)
    project_content = ""
    if scope != GLOBAL_SCOPE:
        project_content = read_notes(home, scope, cockpit_projects_dir=cockpit_projects_dir)

    sections = []
    if global_content.strip():
        sections.append("%s\n\n%s" % (_GLOBAL_HEADER, global_content.strip()))
    if project_content.strip():
        sections.append("## Project Notes (%s)\n\n%s" % (scope, project_content.strip()))
    if not sections:
        return ""
    sections.append(_REMINDER)
    return "\n\n".join(sections) + "\n"
