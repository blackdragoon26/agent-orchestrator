"""Durable SQLite state for the shared fleet queue."""

import base64
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager


_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PROJECT = re.compile(r"[A-Za-z0-9._-]+")
_PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_PROJECT_HOST = re.compile(r"[a-z0-9.-]{1,253}")
_PROJECT_PATH = re.compile(r"[A-Za-z0-9._/-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ATTEMPT_ID = re.compile(r"(?:worker|review)_[0-9a-f]{12}")
_VERDICTS = ("pass", "reject", "escalate", "retry")
_ROLES = ("work", "review")
_ARCHES = ("amd64", "arm64")
_ONLINE_WINDOW = 90.0
# The provider/model a task falls back to when the role's provider is benched,
# out of quota or served by no online runner. It runs through the operator's
# existing Vibe plan, so no extra key is ever needed.
_FALLBACK_PROVIDER = "vibe"
_FALLBACK_MODEL = "mistral-large-4-0"
_FALLBACK_EFFORT = "high"
_AI_ROLES = ("worker", "critic")
# An operator (and the agy CLI itself) calls the Antigravity provider "agy",
# while a runner advertises the registry name ("antigravity"), so every provider
# name that arrives in a task's AI attachment is folded onto the name runners
# advertise before it is compared with one.
_PROVIDER_ALIASES = {"agy": "antigravity"}
_UNSET = object()
_TIMEOUT = 30.0
#: How long a short task name may be: it labels one row of the fleet view, so
#: it is capped rather than trusted to be short.
SHORT_NAME_CHARS = 80
REPORT_MAX_CHARS = 32000
_MODES = frozenset({"code", "report"})
_INFRA_CHECKPOINT_REASONS = frozenset({
    "quota_limit", "usage_limit", "usage limit", "limit",
    "rate_limit", "rate limit", "outage",
    "runner_shutdown", "lease_expired", "runner_crash",
})


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY NOT NULL,
    project TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    task TEXT NOT NULL,
    paths TEXT NOT NULL,
    acceptance TEXT NOT NULL,
    work_limit INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    revisions INTEGER NOT NULL DEFAULT 0,
    priority BLOB NOT NULL,
    created REAL NOT NULL,
    last_feedback TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    interruptions INTEGER NOT NULL DEFAULT 0,
    cancel_confirmed INTEGER NOT NULL DEFAULT 0,
    review_retries INTEGER NOT NULL DEFAULT 0,
    writer TEXT,
    require_arch TEXT,
    require_tags TEXT,
    require_machine TEXT,
    mode TEXT NOT NULL DEFAULT 'code',
    report TEXT NOT NULL DEFAULT '',
    source_conversation TEXT,
    ai TEXT,
    fallback_note TEXT,
    short_name TEXT,
    redo INTEGER NOT NULL DEFAULT 0,
    checkpoint_patch BLOB,
    checkpoint_tree_id TEXT NOT NULL DEFAULT '',
    checkpoint_digest TEXT NOT NULL DEFAULT '',
    checkpoint_report TEXT NOT NULL DEFAULT '',
    checkpoint_reason TEXT NOT NULL DEFAULT '',
    checkpoint_attempt TEXT NOT NULL DEFAULT '',
    checkpoint_runner TEXT NOT NULL DEFAULT '',
    checkpoint_provider TEXT NOT NULL DEFAULT '',
    checkpoint_count INTEGER NOT NULL DEFAULT 0,
    checkpoint_updated REAL,
    checkpoint_returned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    runner TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL,
    started REAL NOT NULL,
    ended REAL,
    lease_expires REAL NOT NULL,
    exit_code INTEGER,
    tree_id TEXT,
    digest TEXT,
    verdict TEXT,
    self_review INTEGER,
    arch_mismatch INTEGER,
    require_arch TEXT,
    tags_mismatch INTEGER,
    dropped_files TEXT
);
CREATE TABLE IF NOT EXISTS patches (
    attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES attempts(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    base_sha TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    patch BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_benches (
    provider TEXT PRIMARY KEY NOT NULL,
    bench_until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS paused_runners (
    runner TEXT PRIMARY KEY NOT NULL
);
CREATE TABLE IF NOT EXISTS runners (
    runner TEXT PRIMARY KEY NOT NULL,
    last_seen REAL,
    projects TEXT,
    projects_since TEXT,
    arch TEXT,
    tags TEXT,
    opt_in_tags TEXT,
    providers TEXT,
    roles TEXT,
    health TEXT,
    health_ts REAL,
    mem_available_mb INTEGER,
    mem_total_mb INTEGER,
    load1 REAL,
    cpu_count INTEGER
);
CREATE TABLE IF NOT EXISTS projects (
    name TEXT PRIMARY KEY NOT NULL,
    url TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS project_deletions (
    id TEXT PRIMARY KEY NOT NULL,
    project TEXT NOT NULL,
    repo_names TEXT NOT NULL,
    created REAL NOT NULL,
    machines TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS placement_failures (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    runner TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (task_id, runner)
);
CREATE TABLE IF NOT EXISTS base_commits (
    project TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    pack BLOB NOT NULL,
    PRIMARY KEY (project, base_sha)
);
CREATE INDEX IF NOT EXISTS queue_order
    ON tasks(priority DESC, created, id)
    WHERE status = 'queued' AND cancel_requested = 0;
CREATE INDEX IF NOT EXISTS attempts_by_task ON attempts(task_id, started, id);
CREATE INDEX IF NOT EXISTS launching_expiry ON attempts(lease_expires)
    WHERE status = 'launching';
CREATE INDEX IF NOT EXISTS patches_by_task ON patches(task_id)
"""

_TASK_FIELDS = """
    id, project, base_sha, task, paths, acceptance, work_limit,
    status, revisions, priority, created, last_feedback, cancel_requested,
    cancel_confirmed, review_retries, writer, require_arch, require_tags,
    require_machine, mode, report, source_conversation,
    ai, fallback_note, short_name,
    checkpoint_count, checkpoint_reason, checkpoint_runner, checkpoint_provider,
    checkpoint_updated
"""


def _unpushed_commits(db, project, base_sha):
    """The lease's ``commits`` when some task brought them for this base."""
    row = db.execute("SELECT pack FROM base_commits WHERE project = ? AND base_sha = ?",
                     (project, base_sha)).fetchone()
    return {} if row is None else {"commits": row["pack"]}


class StaleAttempt(Exception):
    """The attempt no longer belongs to the reporting runner."""


class UnknownTask(KeyError):
    """The task does not exist."""


class ProjectConflict(Exception):
    """The project is already registered with a different URL."""


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _validate_name(value, field):
    if not _matches(_NAME, value):
        raise ValueError(f"invalid {field}")


def _validate_optional_name(value, field):
    if value is None:
        return None
    _validate_name(value, field)
    return value


_ARCH_ALIASES = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
}


def _validate_arch(value, field="arch"):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be one of amd64, arm64")
    normalized = _ARCH_ALIASES.get(value)
    if normalized is None:
        raise ValueError(f"{field} must be one of amd64, arm64")
    return normalized


def _validate_mode(value):
    if value is None:
        return "code"
    if not isinstance(value, str):
        raise ValueError("mode must be one of code, report")
    normalized = value.strip().lower()
    if normalized not in _MODES:
        raise ValueError("mode must be one of code, report")
    return normalized


def _validate_report(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("report must be a string")
    text = _safe_text(value)
    if len(text) > REPORT_MAX_CHARS:
        prefix = "[...truncated...]\n"
        text = prefix + text[-(REPORT_MAX_CHARS - len(prefix)):]
    return text


def _validate_short_name(value):
    """One short task name: a single sanitized line, capped, or ``None``.

    The name is a label on one row of the fleet view, never a second brief: it
    is flattened to one line, stripped of control characters and cut at
    ``SHORT_NAME_CHARS``.  Anything that is not a string is refused (the
    server answers 400), and an empty result stores no name at all.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("short_name must be a string")
    text = " ".join(value.split())
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text:
        return None
    return text[:SHORT_NAME_CHARS].strip() or None


_STRIP_PHASE_SUFFIX_RE = re.compile(r"\s+\((?:redo|review)(?:\s+\d+)?\)$", re.IGNORECASE)
_SECRET_OR_URL_RE = re.compile(
    r"\bBearer\s+\S+|\b(?:sk-|gh[pousr]_|ntfy[_.:-])[-_A-Za-z0-9:.]{6,}|"
    r"https?://\S+|\b[0-9a-fA-F]{24,}\b|/(?:home|etc|var|tmp|root|mnt|usr)/\S*"
)


def _derive_short_name(project, task):
    """Build a readable ``<project>: <what it does>`` label when no title was given.

    Strips URLs, paths, quotes, slashes and token-shaped strings so auto-derived
    names stay safe for phone alerts and ``fleet-admin`` references.
    """
    raw = str(task or "")
    first = ""
    for line in raw.splitlines():
        cleaned = line.strip().lstrip("#*-•>` ").strip()
        if cleaned:
            first = cleaned
            break
    first = _SECRET_OR_URL_RE.sub("", first)
    first = re.sub(r"[\"'`/\\;|$<>]", " ", first)
    first = " ".join(first.split())
    first = "".join(ch for ch in first if ch.isprintable()).strip()
    # Keep up to the first sentence break if there is one early enough.
    for sep in (". ", "; ", " -- "):
        idx = first.find(sep)
        if 8 <= idx <= 56:
            first = first[:idx].strip()
            break
    if not first:
        first = "task"
    prefix = f"{project}: "
    if first.casefold().startswith(prefix.casefold()):
        candidate = first
    else:
        candidate = prefix + first
    if len(candidate) > SHORT_NAME_CHARS:
        cut = candidate[:SHORT_NAME_CHARS].rsplit(" ", 1)[0].strip()
        candidate = cut if len(cut) >= len(prefix) + 4 else candidate[:SHORT_NAME_CHARS].strip()
    return candidate or f"{project}: task"


def _dedupe_short_name(db, short_name):
    """Ensure ``short_name`` is unique among tasks; same name twice gets ``(2)``, ``(3)``..."""
    rows = db.execute("SELECT short_name FROM tasks WHERE short_name IS NOT NULL").fetchall()
    existing = {str(row[0]).casefold() for row in rows if row[0]}
    if short_name.casefold() not in existing:
        return short_name
    n = 2
    while True:
        suffix = f" ({n})"
        max_base = max(1, SHORT_NAME_CHARS - len(suffix))
        base = short_name[:max_base].rstrip()
        candidate = f"{base}{suffix}"
        if candidate.casefold() not in existing:
            return candidate
        n += 1


def _validate_name_list(value, field):
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    seen = set()
    clean = []
    for item in value:
        _validate_name(item, field)
        if item not in seen:
            seen.add(item)
            clean.append(item)
    return clean


def _validate_roles(value):
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise ValueError("roles must be a non-empty list")
    seen = set()
    clean = []
    for role in value:
        if not isinstance(role, str) or role not in _ROLES:
            raise ValueError("role must be work or review")
        if role not in seen:
            seen.add(role)
            clean.append(role)
    return clean


def _validate_health(health):
    if not isinstance(health, dict) or not isinstance(health.get("ok"), bool):
        raise ValueError("health must be an object with a boolean ok field")
    try:
        return json.dumps(health, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("health must be JSON-serializable") from exc


def _validate_optional_int(value, field):
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be an int")
    return value


def _validate_optional_number(value, field):
    if value is None:
        return None
    return _finite_number(value, field)


def _validate_project_name(name):
    if not _matches(_PROJECT_NAME, name):
        raise ValueError("invalid project name")


def _validate_project_url(url):
    if not isinstance(url, str) or not url or len(url) > 300 or url.startswith("-"):
        raise ValueError("invalid project url")
    if not url.startswith("https://"):
        raise ValueError("invalid project url")
    rest = url[len("https://"):]
    slash = rest.find("/")
    if slash <= 0:
        raise ValueError("invalid project url")
    host = rest[:slash]
    full_path = rest[slash:]
    path = rest[slash + 1:]
    if not _matches(_PROJECT_HOST, host):
        raise ValueError("invalid project url")
    if not _matches(_PROJECT_PATH, path):
        raise ValueError("invalid project url")
    if ".." in path or "//" in full_path:
        raise ValueError("invalid project url")


def _validate_projects(projects):
    if projects is None:
        return None
    if not isinstance(projects, dict):
        raise ValueError("projects must be an object")
    validated = {}
    for name, roles in projects.items():
        if not _matches(_PROJECT, name) or name in (".", ".."):
            raise ValueError("invalid project name in projects")
        if not isinstance(roles, list):
            raise ValueError("project roles must be a list")
        seen = set()
        clean_roles = []
        for role in roles:
            if not isinstance(role, str) or role not in _ROLES:
                raise ValueError("project role must be work or review")
            if role in seen:
                raise ValueError("duplicate project role")
            seen.add(role)
            clean_roles.append(role)
        validated[name] = clean_roles
    return validated


def _parse_dict(raw):
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _canonical_provider(name):
    """The name runners advertise for one AI provider (``agy`` -> antigravity)."""
    return _PROVIDER_ALIASES.get(name, name)


def _parse_ai(raw):
    """A task's stored AI attachment as {"worker"/"critic": triple}, or None."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    clean = {role: dict(entry, provider=_canonical_provider(entry["provider"]))
             for role, entry in doc.items()
             if role in _AI_ROLES and isinstance(entry, dict) and entry.get("provider")}
    return clean or None


def _validate_ai(ai):
    """Validate one AI attachment: {"worker": {...}, "critic": {...}} or None.

    Each role is a triple of non-empty strings; a role with no provider is
    dropped (the task then runs wherever the queue places it, as before).
    """
    if ai is None:
        return None
    if not isinstance(ai, dict):
        raise ValueError("ai must be an object")
    unknown = set(ai) - set(_AI_ROLES)
    if unknown:
        raise ValueError("unknown keys in ai")
    clean = {}
    for role in _AI_ROLES:
        if role not in ai:
            continue
        entry = ai[role]
        if not isinstance(entry, dict):
            raise ValueError("ai.%s must be an object" % role)
        extra = set(entry) - {"provider", "model", "effort"}
        if extra:
            raise ValueError("unknown keys in ai.%s" % role)
        provider = _validate_optional_name(entry.get("provider"),
                                           "ai.%s.provider" % role)
        if provider is None:
            continue
        item = {"provider": _canonical_provider(provider)}
        for key in ("model", "effort"):
            value = entry.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError("ai.%s.%s must be a non-empty string" % (role, key))
            item[key] = value.strip()
        clean[role] = item
    return clean or None


def _fallback_role():
    """The triple every role drops back to: Mistral on the Vibe plan."""
    return {"provider": _FALLBACK_PROVIDER, "model": _FALLBACK_MODEL,
            "effort": _FALLBACK_EFFORT}


def _fallback_line(role, wanted):
    """One plain-words note: this task runs on Mistral because <provider> is not."""
    return ("%s provider %s is unavailable (benched, out of quota or served by "
            "no online runner) - this task runs on Mistral (%s) instead."
            % (str(role).capitalize(), wanted, _FALLBACK_MODEL))


def _record_fallback_note(db, task_id, note):
    """Add one plain-words fallback line to a task, keeping the earlier ones.

    A task whose worker and critic both fell back keeps both notes: the second
    one is appended instead of replacing the reason the first one recorded. A
    note already on the task is not repeated.
    """
    if not note:
        return
    row = db.execute("SELECT fallback_note FROM tasks WHERE id = ?",
                     (task_id,)).fetchone()
    previous = (row["fallback_note"] or "").strip() if row is not None else ""
    if note in previous:
        return
    combined = (previous + " " + note) if previous else note
    db.execute("UPDATE tasks SET fallback_note = ? WHERE id = ?",
               (combined, task_id))


def _role_for(ai, role, provider):
    """The triple a lease should run ``role`` with, given the placement.

    A provider the runner could not serve is already recorded as a fallback, so
    the fallback triple is what the runner is told to use for that role. A pin
    that matches the placement passes through unchanged.
    """
    entry = (ai or {}).get(role) or {}
    if not entry:
        return {}
    if _canonical_provider(entry.get("provider")) != _canonical_provider(provider):
        return _fallback_role()
    return dict(entry)


def _critic_target(ai, name):
    """The model ``name`` would run the critic on, or None when it cannot.

    A task that pinned its critic to a specific provider may ONLY be reviewed
    by that provider -- never quietly handed to another provider.
    """
    entry = (ai or {}).get("critic") or {}
    if not entry:
        # No pin: every provider runs its own default critic model.
        return ""
    provider = _canonical_provider(entry.get("provider"))
    if provider == _canonical_provider(name):
        return entry.get("model") or ""
    return None


def _online_providers(db, now, exclude=(), task_id=None, role=None, policy=None):
    """Every provider an online runner advertises right now (a plain set).

    A paused runner is not online, and neither is one whose last health report
    said it is unhealthy (or is older than the online window): holding a task
    back for a runner that cannot take it would stall the task instead.
    ``exclude`` leaves runners out: the one that wrote the patch a review is
    looking for (it can never review it) and the one asking right now.

    ``task_id`` leaves out every runner that already recorded a placement
    failure for that task: it will never be offered the task again
    (``lease_work`` / ``lease_review`` skip those runners outright), so waiting
    for it would stall the task instead of falling back to Mistral.
    ``role`` leaves out runners whose effective roles (their own roles, narrowed
    by ``policy``) do not include it -- a runner registered for work alone never
    reviews, whatever it advertises. A runner that advertises no roles at all
    serves both, as everywhere else.
    """
    names = set()
    skip = frozenset(exclude or ())
    sql = ("SELECT runner, last_seen, providers, roles, health, health_ts "
           "FROM runners WHERE runner NOT IN (SELECT runner FROM paused_runners)")
    params = ()
    if task_id is not None:
        sql += (" AND runner NOT IN (SELECT runner FROM placement_failures"
                " WHERE task_id = ?)")
        params = (task_id,)
    for row in db.execute(sql, params):
        if row["runner"] in skip:
            continue
        last_seen = row["last_seen"]
        if last_seen is None or (now - float(last_seen)) > _ONLINE_WINDOW:
            continue
        if not _runner_health_ok(_parse_dict(row["health"]), row["health_ts"], now):
            continue
        if role is not None and not _serves_role(row["runner"], row["roles"],
                                                 role, policy):
            continue
        names.update(_parse_list(row["providers"]) or ())
    return names


def _serves_role(runner, raw_roles, role, policy=None):
    """True when `runner` advertises `role`: its own roles (both when it named
    none), narrowed by the runner policy exactly as a lease applies it."""
    roles = _parse_list(raw_roles) or list(_ROLES)
    narrowed = ((policy or {}).get(runner) or {}).get("roles")
    if narrowed:
        allowed = set(narrowed)
        roles = [name for name in roles if name in allowed]
    return role in roles


def _parse_list(raw):
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def _parse_projects(raw):
    return _parse_dict(raw)


def _finite_number(value, field):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(number):
                return number
    raise ValueError(f"{field} must be a finite number")


def _safe_text(value):
    """A str SQLite can always bind: lone surrogates are escaped, not raised."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    return value


def _parse_verdict(raw):
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _encode_priority(priority):
    if not isinstance(priority, int) or isinstance(priority, bool):
        raise ValueError("priority must be an int")

    # A signed width prefix makes SQLite's byte ordering match Python int ordering.
    # Within one width, signed values of the same sign sort by their bytes.
    width = (priority.bit_length() + 8) // 8
    ordered_width = (1 << 63) + (width if priority >= 0 else -width)
    return ordered_width.to_bytes(8, "big") + priority.to_bytes(width, "big", signed=True)


def _task_dict(row):
    task = dict(row)
    task["priority"] = int.from_bytes(task["priority"][8:], "big", signed=True)
    task["cancel_requested"] = bool(task["cancel_requested"])
    task["cancel_confirmed"] = bool(task["cancel_confirmed"])
    task["require_tags"] = _parse_list(task.get("require_tags"))
    task["require_machine"] = task.get("require_machine") or None
    task["mode"] = task.get("mode") or "code"
    task["report"] = task.get("report") or ""
    task["source_conversation"] = task.get("source_conversation") or None
    task["ai"] = _parse_ai(task.get("ai"))
    task["fallback_note"] = task.get("fallback_note") or ""
    # One short human-readable name, or "" when the submitting session gave
    # none: every payload carries the field, so a client never has to guess.
    task["short_name"] = task.get("short_name") or ""
    # The checkpoint a run left behind: its patch/tree stay in the database
    # (a task payload never carries raw patch bytes), so the presence, the
    # count and who saved it are what a reader gets.
    task.pop("checkpoint_patch", None)
    task["checkpoint_count"] = int(task.get("checkpoint_count") or 0)
    task["checkpoint_reason"] = task.get("checkpoint_reason") or ""
    task["checkpoint_runner"] = task.get("checkpoint_runner") or ""
    task["checkpoint_provider"] = task.get("checkpoint_provider") or ""
    task["checkpoint_updated"] = task.get("checkpoint_updated")
    task["has_checkpoint"] = task["checkpoint_count"] > 0
    task["waiting_reason"] = ""
    task["attempts"] = []
    return task


def _attempt_dict(row):
    attempt = dict(row)
    if isinstance(attempt["exit_code"], bytes):
        attempt["exit_code"] = int.from_bytes(attempt["exit_code"], "big", signed=True)
    attempt["verdict"] = _parse_verdict(attempt.get("verdict"))
    self_review = attempt.get("self_review")
    # 1 = the review's provider produced the reviewed patch, 0 = cross-model,
    # NULL (worker attempts) stays None.
    attempt["self_review"] = None if self_review is None else bool(self_review)
    arch_mismatch = attempt.get("arch_mismatch")
    # 1 = the reviewer's arch differs from the task's require_arch pin,
    # 0 = they match, NULL (worker attempts, or legacy rows) stays None.
    attempt["arch_mismatch"] = None if arch_mismatch is None else bool(arch_mismatch)
    tags_mismatch = attempt.get("tags_mismatch")
    # 1 = the reviewer's tags do not cover the task's require_tags pin,
    # 0 = they cover them, NULL (worker attempts, or legacy rows) stays None.
    attempt["tags_mismatch"] = None if tags_mismatch is None else bool(tags_mismatch)
    dropped = _parse_list(attempt.get("dropped_files"))
    attempt["dropped_files"] = (
        dropped if dropped is not None
        else ([] if attempt.get("kind") == "worker" else None)
    )
    return attempt


def _resolve_task_id(db, ref, allow_partial=False):
    """Resolve a task reference (exact id, exact short_name, or optional unique substring).

    Writes (cancel, requeue, apply, rereview, set_priority) pass
    ``allow_partial=False`` so a short substring can never act on the wrong task.
    """
    if not isinstance(ref, str) or not ref.strip():
        raise UnknownTask(ref)
    clean = " ".join(ref.split())
    if _matches(_NAME, clean):
        row = db.execute("SELECT id FROM tasks WHERE id = ?", (clean,)).fetchone()
        if row is not None:
            return str(row["id"])
    # Strip trailing phase labels like "(redo)" or "(review)" so the user can
    # copy/paste a live agent or task name directly.
    stripped = _STRIP_PHASE_SUFFIX_RE.sub("", clean).strip()
    targets = [clean.casefold()]
    if stripped and stripped.casefold() != targets[0]:
        targets.append(stripped.casefold())
    rows = db.execute(
        "SELECT id, short_name FROM tasks WHERE short_name IS NOT NULL "
        "ORDER BY created DESC, id DESC"
    ).fetchall()
    for target in targets:
        exact = [str(row["id"]) for row in rows
                 if str(row["short_name"] or "").strip().casefold() == target]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1 and allow_partial:
            return exact[0]
    if allow_partial:
        for target in targets:
            if len(target) < 3:
                continue
            matches = [str(row["id"]) for row in rows
                       if target in str(row["short_name"] or "").casefold()]
            if len(matches) == 1:
                return matches[0]
    raise UnknownTask(ref)


def _find_task(db, task_id, fields, allow_partial=False):
    if _matches(_NAME, task_id):
        task = db.execute(f"SELECT {fields} FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is not None:
            return task
    resolved = _resolve_task_id(db, task_id, allow_partial=allow_partial)
    task = db.execute(f"SELECT {fields} FROM tasks WHERE id = ?", (resolved,)).fetchone()
    if task is not None:
        return task
    raise UnknownTask(task_id)


def _current_attempt(db, attempt_id, runner, now):
    if _matches(_ATTEMPT_ID, attempt_id) and _matches(_NAME, runner):
        attempt = db.execute(
            """
            SELECT a.task_id, a.kind, a.provider, t.base_sha, t.cancel_requested,
                   a.arch_mismatch, a.tags_mismatch
            FROM attempts AS a JOIN tasks AS t ON t.id = a.task_id
            WHERE a.id = ? AND a.runner = ? AND a.status = 'launching'
              AND a.lease_expires >= ?
            """,
            (attempt_id, runner, now),
        ).fetchone()
        if attempt is not None:
            return attempt
    raise StaleAttempt(attempt_id)


def _claimable_attempt(db, attempt_id, runner, expected_kind, now):
    """The attempt this runner may still report on, or StaleAttempt (#25).

    The normal case is the runner's own live lease. An outage longer than the
    lease loses that lease -- ``expire_leases`` has already swept it to
    ``'ambiguous'``, or it merely lapsed in wall time -- and the queue cannot
    tell a dead runner from a slow one holding finished work. That work is
    still worth keeping, so a lapsed attempt of the same runner and kind is
    accepted while nobody has started the task again and the task is still in
    a state the result can land in. Any later attempt row means another runner
    really did take the task over: the late result is stale and loses.
    """
    if _matches(_ATTEMPT_ID, attempt_id) and _matches(_NAME, runner):
        attempt = db.execute(
            """
            SELECT a.task_id, a.kind, a.provider, t.base_sha, t.cancel_requested,
                   a.arch_mismatch, a.tags_mismatch,
                   CASE WHEN a.status = 'launching' AND a.lease_expires >= ?
                        THEN 0 ELSE 1 END AS late,
                   a.status = 'ambiguous' AS swept
            FROM attempts AS a JOIN tasks AS t ON t.id = a.task_id
            WHERE a.id = ? AND a.runner = ? AND a.kind = ?
              AND (
                    (a.status = 'launching' AND a.lease_expires >= ?)
                 OR (
                     (a.status = 'ambiguous'
                      OR (a.status = 'launching' AND a.lease_expires < ?))
                     AND NOT EXISTS (
                         SELECT 1 FROM attempts AS later
                         WHERE later.task_id = a.task_id AND later.rowid > a.rowid
                     )
                     AND (
                         (a.kind = 'worker'
                          AND (t.status IN ('running', 'queued', 'escalated')
                               OR (t.status = 'cancelled' AND t.cancel_requested = 1)))
                      OR (a.kind = 'review'
                          AND (t.status IN ('reviewing', 'review_pending', 'escalated')
                               OR (t.status = 'cancelled' AND t.cancel_requested = 1)))
                     )
                 )
              )
            """,
            (now, attempt_id, runner, expected_kind, now, now),
        ).fetchone()
        if attempt is not None:
            return attempt
    raise StaleAttempt(attempt_id)


def _settle_late_attempt(db, task_id, status, swept, clean_statuses):
    """Un-bill finished work that arrived after its lease lapsed (#25).

    ``expire_leases`` counted the lapse as an interruption and may have left
    its own note on the task. The result arriving now makes the outage a false
    alarm: the interruption goes back, and a clean outcome keeps no note about
    a lease the queue had already written off.
    """
    db.execute(
        """
        UPDATE tasks
        SET interruptions = CASE WHEN ? THEN MAX(0, interruptions - 1)
                                 ELSE interruptions END,
            last_feedback = CASE WHEN ? THEN '' ELSE last_feedback END
        WHERE id = ?
        """,
        (1 if swept else 0, 1 if status in clean_statuses else 0, task_id),
    )


def _release_attempt(db, attempt, attempt_id, now, status):
    db.execute(
        "UPDATE attempts SET status = ?, ended = ? WHERE id = ?",
        (status, now, attempt_id),
    )
    if attempt["cancel_requested"]:
        # A cancel released without the runner's confirmed result is not confirmed.
        task_status = "cancelled"
        db.execute(
            "UPDATE tasks SET status = ?, cancel_confirmed = 0 WHERE id = ?",
            (task_status, attempt["task_id"]),
        )
    else:
        if attempt["kind"] == "review":
            # A review that never reached a verdict goes back to the review queue.
            task_status = "review_pending"
        else:
            task_status = "queued"
        db.execute("UPDATE tasks SET status = ? WHERE id = ?", (task_status, attempt["task_id"]))


def _checkpoint_fields(*, patch=b"", digest="", tree_id="", report="", reason="",
                       exit_code=None, dropped_files=None):
    """Validate the parts of a checkpoint a runner may send.

    Only a patch that is really there needs a digest and a tree: an empty patch
    is not a claim about the tree, it means "keep what the task already has".
    """
    if not isinstance(patch, bytes):
        raise ValueError("patch must be bytes")
    for name, value in (("digest", digest), ("tree_id", tree_id)):
        if not isinstance(value, str):
            raise ValueError("%s must be a string" % name)
    if not patch.strip():
        patch = b""
    if patch:
        if not _matches(_SHA256, digest):
            raise ValueError("digest must be sha256 hex")
        if digest != hashlib.sha256(patch).hexdigest():
            raise ValueError("digest does not match the patch")
        if not _matches(_SHA, tree_id):
            raise ValueError("invalid tree_id")
    else:
        digest = tree_id = ""
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    reason = _safe_text(reason)
    report_text = _validate_report(report)
    if exit_code is not None:
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            raise ValueError("exit_code must be an int")
        if not -(1 << 63) <= exit_code < (1 << 63):
            # SQLite INTEGER is signed 64-bit. Preserve larger Python ints as bytes.
            exit_code = exit_code.to_bytes((exit_code.bit_length() + 8) // 8, "big",
                                           signed=True)
    if dropped_files is None:
        stored_dropped = None
    elif isinstance(dropped_files, (list, tuple)) and all(
        isinstance(item, str) for item in dropped_files
    ):
        stored_dropped = [_safe_text(item) for item in dropped_files]
    else:
        raise ValueError("dropped_files must be a list of strings or None")
    return {"patch": patch, "digest": digest, "tree_id": tree_id,
            "report": report_text, "reason": reason, "exit_code": exit_code,
            "dropped_files": stored_dropped}


def _bench_until(value, now=None):
    """A bench deadline: a finite number of seconds after the epoch, or None."""
    if value is None:
        return None
    value = _finite_number(value, "bench_until")
    if value <= 0 or (now is not None and value <= now):
        raise ValueError("bench_until must be in the future")
    return value


def _merged_dropped_files(db, attempt_id, dropped_files):
    """The files an attempt dropped, keeping what an earlier checkpoint named."""
    row = db.execute("SELECT dropped_files FROM attempts WHERE id = ?",
                     (attempt_id,)).fetchone()
    existing = _parse_list(row["dropped_files"]) if row is not None else None
    merged = list(existing or [])
    for item in dropped_files or []:
        if item not in merged:
            merged.append(item)
    return merged


def _clear_checkpoint(db, task_id):
    """Drop a task's checkpoint: it finished, so nothing is left over."""
    db.execute(
        """
        UPDATE tasks
        SET checkpoint_patch = NULL, checkpoint_tree_id = '', checkpoint_digest = '',
            checkpoint_report = '', checkpoint_reason = '', checkpoint_attempt = '',
            checkpoint_runner = '', checkpoint_provider = '', checkpoint_count = 0,
            checkpoint_updated = NULL, checkpoint_returned = 0
        WHERE id = ?
        """,
        (task_id,),
    )


def _save_checkpoint(db, attempt, attempt_id, runner, now, *, patch=b"", digest="",
                     tree_id="", report="", reason="", exit_code=None,
                     dropped_files=None, bench_until=None, allow_infra=True):
    """Store a run's unfinished work on its task and send the task back.

    Nothing is ever discarded: an empty patch keeps the patch the task already
    stored, and a new report is appended to the stored one instead of replacing
    it. Non-infrastructure stops escalate to the boss without a retry counter
    whenever a run adds nothing new or comes back a second time without
    finishing; infrastructure stops always return to the queue without touching
    ``checkpoint_returned``. ``revisions`` is left alone, because an unfinished
    run is not a reject. A cancel the owner asked for wins: the task is
    cancelled.
    """
    task_id = attempt["task_id"]
    row = db.execute(
        "SELECT checkpoint_patch, checkpoint_tree_id, checkpoint_digest,"
        " checkpoint_report, checkpoint_count, checkpoint_returned"
        " FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    old_patch = row["checkpoint_patch"] or None
    old_tree = row["checkpoint_tree_id"] or ""
    old_digest = row["checkpoint_digest"] or ""
    previous = row["checkpoint_report"] or ""
    patch_progress = bool(patch) and (
        not old_patch or digest != old_digest or tree_id != old_tree
    )
    report_progress = bool(report.strip()) and (report not in previous)
    made_progress = patch_progress or report_progress
    if patch:
        stored_patch, stored_tree, stored_digest = patch, tree_id, digest
    else:
        stored_patch = old_patch
        stored_tree = old_tree
        stored_digest = old_digest
    if report.strip():
        if report in previous:
            stored_report = previous
        elif previous:
            # Tail-capped, so the newest words are the ones that survive.
            stored_report = _validate_report(previous + "\n---\n" + report)
        else:
            stored_report = report
    else:
        stored_report = previous
    stored_dropped = _merged_dropped_files(db, attempt_id, dropped_files)
    count = int(row["checkpoint_count"] or 0) + 1
    cancelled = bool(attempt["cancel_requested"])
    is_infra = allow_infra and (
        (bench_until is not None)
        or (reason.strip().lower() in _INFRA_CHECKPOINT_REASONS)
    )
    already_returned = bool(row["checkpoint_returned"])
    next_returned = 1 if already_returned else 0
    escalated_reason = ""
    if not cancelled and not is_infra:
        next_returned = 1
        if not made_progress:
            escalated_reason = (
                "added nothing new to saved work — boss decides: continue, change, or stop"
            )
        elif already_returned:
            escalated_reason = (
                "came back again without finishing — boss decides: continue, change, or stop"
            )
    next_status = (
        "cancelled" if cancelled
        else "escalated" if escalated_reason
        else "queued"
    )
    attempt_status = "limited" if bench_until is not None else "checkpointed"
    db.execute(
        """
        UPDATE attempts SET status = ?, ended = ?, exit_code = ?, dropped_files = ?
        WHERE id = ?
        """,
        (attempt_status, now, exit_code, json.dumps(stored_dropped), attempt_id),
    )
    if bench_until is not None:
        db.execute(
            """
            INSERT INTO provider_benches (provider, bench_until) VALUES (?, ?)
            ON CONFLICT(provider) DO UPDATE
            SET bench_until = MAX(provider_benches.bench_until, excluded.bench_until)
            """,
            (attempt["provider"], bench_until),
        )
    if escalated_reason:
        feedback = escalated_reason
    elif reason:
        feedback = "checkpoint saved (%s); continuing on next run" % reason
    else:
        feedback = "checkpoint saved; continuing on next run"
    db.execute(
        """
        UPDATE tasks
        SET checkpoint_patch = ?, checkpoint_tree_id = ?, checkpoint_digest = ?,
            checkpoint_report = ?, checkpoint_reason = ?, checkpoint_attempt = ?,
            checkpoint_runner = ?, checkpoint_provider = ?, checkpoint_count = ?,
            checkpoint_updated = ?, checkpoint_returned = ?,
            status = ?,
            last_feedback = CASE WHEN ? THEN last_feedback ELSE ? END,
            cancel_confirmed = CASE WHEN ? THEN 0 ELSE cancel_confirmed END
        WHERE id = ?
        """,
        (stored_patch, stored_tree, stored_digest, stored_report, reason, attempt_id,
         runner, attempt["provider"], count, now, next_returned,
         next_status,
         1 if cancelled else 0, feedback,
         1 if cancelled else 0, task_id),
    )
    return {"status": next_status,
            "attempt_status": attempt_status,
            "checkpoint_count": count,
            "has_patch": bool(stored_patch),
            "tree_id": stored_tree,
            "digest": stored_digest}


def _benched(db, provider, now):
    return db.execute(
        "SELECT 1 FROM provider_benches WHERE provider = ? AND bench_until > ?",
        (provider, now),
    ).fetchone() is not None


def _touch_runner(db, runner, now, projects=_UNSET, arch=_UNSET, tags=_UNSET,
                  opt_in_tags=_UNSET, providers=_UNSET, roles=_UNSET,
                  health=_UNSET, health_ts=_UNSET,
                  mem_available_mb=_UNSET, mem_total_mb=_UNSET,
                  load1=_UNSET, cpu_count=_UNSET):
    """Record that this runner was seen now (even when its lease came back empty)."""
    projects_since = _UNSET
    if projects is not _UNSET:
        if projects is None:
            projects_since = None
        else:
            prev_row = db.execute(
                "SELECT projects, projects_since FROM runners WHERE runner = ?",
                (runner,),
            ).fetchone()
            prev_projects = _parse_projects(prev_row["projects"]) if prev_row is not None else None
            prev_since = _parse_dict(prev_row["projects_since"]) if prev_row is not None else None
            if not isinstance(prev_since, dict):
                prev_since = {}
            new_since = {}
            for pname in projects:
                if prev_projects is not None and pname in prev_projects:
                    if isinstance(prev_since.get(pname), (int, float)):
                        new_since[pname] = float(prev_since[pname])
                else:
                    new_since[pname] = float(now)
            projects_since = new_since
    columns = ["runner", "last_seen"]
    values = [runner, now]
    updates = ["last_seen = excluded.last_seen"]
    for col, val, encode_json in (
        ("projects", projects, True),
        ("projects_since", projects_since, True),
        ("arch", arch, False),
        ("tags", tags, True),
        ("opt_in_tags", opt_in_tags, True),
        ("providers", providers, True),
        ("roles", roles, True),
        ("health", health, False),
        ("health_ts", health_ts, False),
        ("mem_available_mb", mem_available_mb, False),
        ("mem_total_mb", mem_total_mb, False),
        ("load1", load1, False),
        ("cpu_count", cpu_count, False),
    ):
        if val is not _UNSET:
            columns.append(col)
            if encode_json:
                values.append(None if val is None else json.dumps(val))
            else:
                values.append(val)
            updates.append(f"{col} = excluded.{col}")
    col_sql = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    update_sql = ", ".join(updates)
    db.execute(
        f"INSERT INTO runners ({col_sql}) VALUES ({placeholders}) "
        f"ON CONFLICT(runner) DO UPDATE SET {update_sql}",
        values,
    )


def _refresh_runner_liveness(db, runner, now):
    """Mark `runner` seen now, without laundering an unhealthy health report.

    An attempt heartbeat proves the runner process is alive, but it carries no
    health verdict of its own: the runner's stored one is left exactly as it
    was. A runner whose last report said it is fine gets its report re-stamped,
    so a busy runner that stops polling for a while -- it is at full capacity,
    so it has nothing to ask for -- keeps looking healthy instead of ageing out
    into "(unhealthy)". A runner that reported ``ok=False`` stays unhealthy
    until it reports again: only its ``last_seen`` moves.
    """
    row = db.execute("SELECT health FROM runners WHERE runner = ?", (runner,)).fetchone()
    health = _parse_dict(row["health"]) if row is not None else None
    fresh = isinstance(health, dict) and health.get("ok") is True
    _touch_runner(db, runner, now, health_ts=(now if fresh else _UNSET))


def _load_runner_meta(db, runner):
    row = db.execute(
        "SELECT arch, tags, opt_in_tags, roles, health, health_ts FROM runners WHERE runner = ?",
        (runner,),
    ).fetchone()
    if row is None:
        return None, None, None, None, None, None
    return (
        row["arch"],
        _parse_list(row["tags"]),
        _parse_list(row["opt_in_tags"]),
        _parse_list(row["roles"]),
        _parse_dict(row["health"]),
        row["health_ts"],
    )


def _runner_health_ok(health, health_ts, now):
    if health_ts is None:
        return True
    return (
        isinstance(health, dict)
        and health.get("ok") is True
        and (now - health_ts) <= _ONLINE_WINDOW
    )


def _task_matches_runner(task_require_arch, task_require_tags,
                         effective_arch, effective_tags, effective_opt_in_tags,
                         task_require_machine=None, runner_name=None):
    if task_require_machine is not None and runner_name != task_require_machine:
        return False
    if task_require_arch is not None and effective_arch != task_require_arch:
        return False
    task_tags = set(task_require_tags or ())
    if task_require_tags:
        if not (task_tags <= set(effective_tags or ())):
            return False
    if effective_opt_in_tags:
        if not (set(effective_opt_in_tags) <= task_tags):
            return False
    return True


def _apply_policy(policy, runner, opt_in_tags, roles):
    """One runner's reported opt-in tags and roles, narrowed by the policy.

    A policy entry only ever ADDS opt-in tags and REMOVES roles: a runner the
    operator pinned to tagged tasks keeps waiting for one, and one denied a
    role never takes it, whatever it advertises.
    """
    entry = (policy or {}).get(runner) or {}
    if entry.get("opt_in_tags"):
        merged = list(opt_in_tags or ())
        for tag in entry["opt_in_tags"]:
            if tag not in merged:
                merged.append(tag)
        opt_in_tags = merged
    if entry.get("roles"):
        base = roles if roles is not None else list(_ROLES)
        allowed = set(entry["roles"])
        roles = [role for role in base if role in allowed]
    return opt_in_tags, roles


def _runner_serves_project(raw_projects, project, role):
    """True when a runner's reported projects let it take `role` on `project`.

    A runner that never reported its projects serves every project, exactly as
    the leases treat it; one that did must list the project with that role.
    """
    projects = _parse_projects(raw_projects)
    if projects is None:
        return True
    roles = projects.get(project)
    return isinstance(roles, list) and role in roles


def _live_runners(db, now, role, project=None, policy=None):
    """Every runner that could take `role` (on `project`) right now.

    Online, healthy, unpaused, its own roles (narrowed by `policy`) including
    `role`, and -- when it reported projects at all -- listing `project` for
    that role. Yields ``(runner, providers, arch, tags, opt_in_tags)`` with the
    effective tags and roles already applied; ``providers`` is None for a
    runner that never advertised what it runs.
    """
    paused = {row["runner"] for row in db.execute("SELECT runner FROM paused_runners")}
    for row in db.execute(
        "SELECT runner, projects, last_seen, arch, tags, opt_in_tags, providers,"
        " roles, health, health_ts FROM runners"
    ):
        runner = row["runner"]
        if runner in paused:
            continue
        last_seen = row["last_seen"]
        if last_seen is None or (now - float(last_seen)) > _ONLINE_WINDOW:
            continue
        if not _runner_health_ok(_parse_dict(row["health"]), row["health_ts"], now):
            continue
        opt_in_tags, roles = _apply_policy(
            policy, runner, _parse_list(row["opt_in_tags"]), _parse_list(row["roles"]))
        if role not in (roles if roles is not None else _ROLES):
            continue
        if project is not None and not _runner_serves_project(row["projects"], project, role):
            continue
        yield (runner, _parse_list(row["providers"]), row["arch"],
               _parse_list(row["tags"]), opt_in_tags or [])


def _placement_failed_runners(db, task_id):
    """Every runner that already failed to place this task."""
    return {row["runner"] for row in db.execute(
        "SELECT runner FROM placement_failures WHERE task_id = ?", (task_id,))}


def _task_ai(task):
    """A task's AI attachment as a dict, however the story gave it to us."""
    ai = task.get("ai")
    return (_parse_ai(ai) if isinstance(ai, str) else ai) or {}


def _task_tags(task):
    """A task's require_tags pin, whether stored raw or already parsed."""
    raw = task.get("require_tags")
    if isinstance(raw, list):
        return set(raw)
    return set(_parse_list(raw) or ())


def _worker_provider_ready(db, now, providers, wanted, writer):
    """True when a runner advertises a provider this task may be written by.

    ``providers is None`` is a runner that never advertised what it runs: it
    stays compatible, as the lease has always treated it. An empty list is a
    runner that advertised nothing, and one whose every provider is benched has
    nothing available here either: neither can take the work.
    """
    if providers is None:
        return True
    available = [name for name in providers if not _benched(db, name, now)]
    if not available:
        return False
    if wanted is not None:
        return wanted in available
    if writer is not None:
        return writer in available
    return True


def _can_review(db, now, name, worker_provider, worker_model, ai, self_review=()):
    """One provider may review: not benched here, matching the critic role this
    task pinned (when pinned), and NEVER the same model that wrote the patch.
    """
    if _benched(db, name, now):
        return False
    model = _critic_target(ai, name)
    if model is None:
        return False
    if name != worker_provider:
        return True
    if model and worker_model:
        return model != worker_model
    if model and not worker_model:
        return True
    return name in (self_review or ())


def _review_provider_ready(db, now, providers, wanted, worker_provider,
                           worker_model, ai, self_review=()):
    """True when a runner advertises at least one provider that may review.

    Same legacy rule as for work: a runner that never advertised its providers
    stays compatible, an empty list never is.
    """
    if providers is None:
        return True
    for name in providers:
        if wanted is not None and name != wanted:
            continue
        if _can_review(db, now, name, worker_provider, worker_model, ai, self_review):
            return True
    return False


def _runner_serves_provider(db, now, runner, provider, role, policy=None):
    """True when ``runner`` itself advertises ``provider`` for ``role`` now.

    A pause, a stale or unhealthy report, or its own roles narrowed by
    ``policy`` leave it out, exactly as they leave it out of a lease.
    """
    if provider is None:
        return False
    for name, providers, _arch, _tags, _opt_in_tags in _live_runners(
            db, now, role, None, policy):
        if name == runner:
            return provider in (providers or ())
    return False


def _reserved_for_review(db, now, runner, critic_wanted, worker_wanted, writer,
                         task_id, mode, require_machine, policy=None):
    """True when `runner` must stay free to review the task it could write.

    A runner that is the only online one able to run the task's pinned critic
    takes no work for it while another online runner can write it: otherwise
    the writer could never review its own patch. This is the rule
    ``lease_work`` applies, kept in one place so the waiting reason tells the
    same story as the lease.
    """
    if critic_wanted is None or str(mode or "code") == "report":
        return False
    if require_machine == runner:
        return False
    # The runner itself has to serve the pinned critic. A runner that cannot
    # review with it would sit out for nothing, and while every candidate
    # writer sat out no runner could lease the task at all (#23).
    if not _runner_serves_provider(db, now, runner, critic_wanted, "review", policy):
        return False
    other_reviewers = _online_providers(db, now, exclude=(runner,), task_id=task_id,
                                        role="review", policy=policy)
    if critic_wanted in other_reviewers:
        return False
    other_workers = _online_providers(db, now, exclude=(runner,), task_id=task_id,
                                      role="work", policy=policy)
    if worker_wanted is not None:
        return worker_wanted in other_workers
    if writer is not None:
        return writer in other_workers
    return bool(other_workers)


def _work_eligibility(db, task, now, policy=None):
    """How every runner stands towards one queued task: ready, barred, reserved.

    A runner lands in exactly one set, and only after passing every test at
    once: online, healthy, unpaused, serving the task's project for work,
    matching every pin together (``require_machine``, ``require_arch``,
    ``require_tags`` and its own ``opt_in_tags``) and advertising a worker
    provider the task accepts. ``barred`` holds the runners that already failed
    to place this task, ``reserved`` the ones that must stay free to review it.
    """
    project = task.get("project")
    machine = task.get("require_machine") or None
    arch = task.get("require_arch")
    require_tags = _task_tags(task)
    ai = _task_ai(task)
    wanted = (ai.get("worker") or {}).get("provider")
    critic_wanted = (ai.get("critic") or {}).get("provider")
    writer = task.get("writer")
    task_id = task.get("id")
    barred_runners = _placement_failed_runners(db, task_id)
    ready, barred, reserved = set(), set(), set()
    for runner, providers, runner_arch, tags, opt_in_tags in _live_runners(
            db, now, "work", project, policy):
        if not _task_matches_runner(
            arch, list(require_tags), runner_arch, tags, opt_in_tags,
            task_require_machine=machine, runner_name=runner,
        ):
            continue
        if not _worker_provider_ready(db, now, providers, wanted, writer):
            continue
        if _reserved_for_review(db, now, runner, critic_wanted, wanted, writer,
                                task_id, task.get("mode"), machine, policy):
            reserved.add(runner)
        elif runner in barred_runners:
            barred.add(runner)
        else:
            ready.add(runner)
    return ready, barred, reserved


def _review_eligibility(db, task, now, policy=None, self_review=()):
    """How every runner stands towards one review_pending task: ready, barred.

    Mirrors ``lease_review``: online, healthy, unpaused, serving the task's
    project for review, never the runner that wrote the latest patch, its own
    opt-in tags covered by the task's tags, and able to run this task's critic.
    """
    task_id = task.get("id")
    ai = _task_ai(task)
    task_tags = _task_tags(task)
    row = db.execute(
        "SELECT a.runner AS worker_runner, a.provider AS worker_provider,"
        " a.model AS worker_model FROM patches p"
        " LEFT JOIN attempts a ON a.id = p.attempt_id"
        " WHERE p.task_id = ? ORDER BY p.rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    writer = row["worker_runner"] if row is not None else None
    ready, barred = set(), set()
    if writer is None:
        # Never review an unknown writer: the rule cannot be checked, so the
        # candidate is skipped for every runner, exactly as the lease does.
        return ready, barred
    worker_provider = row["worker_provider"]
    worker_model = (row["worker_model"]
                    or ((ai.get("worker") or {}).get("model")) or "")
    wanted = (ai.get("critic") or {}).get("provider")
    barred_runners = _placement_failed_runners(db, task_id)
    for runner, providers, _arch, _tags, opt_in_tags in _live_runners(
            db, now, "review", task.get("project"), policy):
        if runner == writer:
            continue
        if opt_in_tags and not (set(opt_in_tags) <= task_tags):
            continue
        if not _review_provider_ready(db, now, providers, wanted, worker_provider,
                                      worker_model, ai, self_review):
            continue
        (barred if runner in barred_runners else ready).add(runner)
    return ready, barred


def _placement_blocked(db, task, now, policy=None, self_review=()):
    """True when nothing but placement failures holds this task back.

    Clearing the failures would hand the task to a runner that never tried it,
    so ``requeue`` accepts such a task as it stands. A task whose only eligible
    runner is reserved as its sole critic is not helped by that and keeps
    waiting.
    """
    status = task.get("status")
    if status == "queued":
        ready, barred, _reserved = _work_eligibility(db, task, now, policy)
        return not ready and bool(barred)
    if status == "review_pending":
        ready, barred = _review_eligibility(db, task, now, policy, self_review)
        return not ready and bool(barred)
    return False


def _pin_waiting_reason(db, task, now):
    """Why the machine, architecture, or tags a task pinned is not served."""
    machine = task.get("require_machine") or None
    arch = task.get("require_arch")
    require_tags = _task_tags(task)
    if machine:
        row = db.execute(
            "SELECT last_seen, arch, tags, health, health_ts FROM runners WHERE runner = ?",
            (machine,),
        ).fetchone()
        if row is None or row["last_seen"] is None or (now - float(row["last_seen"])) > _ONLINE_WINDOW:
            return f"waiting for {machine} (offline)"
        if db.execute("SELECT 1 FROM paused_runners WHERE runner = ?", (machine,)).fetchone():
            return f"waiting for {machine} (paused)"
        if not _runner_health_ok(_parse_dict(row["health"]), row["health_ts"], now):
            return f"waiting for {machine} (unhealthy)"
        if arch and row["arch"] != arch:
            return f"waiting for {machine} ({arch} required)"
        missing = require_tags - set(_parse_list(row["tags"]) or ())
        if missing:
            return f"waiting for {machine} (tags {' '.join(sorted(missing))} required)"
        return ""
    if not arch:
        return ""
    paused = {r["runner"] for r in db.execute("SELECT runner FROM paused_runners")}
    for row in db.execute(
        "SELECT runner, last_seen, arch, tags, health, health_ts FROM runners"
    ):
        if row["runner"] in paused:
            continue
        if row["last_seen"] is None or (now - float(row["last_seen"])) > _ONLINE_WINDOW:
            continue
        if row["arch"] != arch:
            continue
        if not require_tags <= set(_parse_list(row["tags"]) or ()):
            continue
        if _runner_health_ok(_parse_dict(row["health"]), row["health_ts"], now):
            return ""
    return f"waiting for {arch} (offline)"


def _provider_waiting_reason(db, task, now, policy=None):
    """Why the provider a queued task pinned is not being served.

    Only online, healthy, unpaused runners that serve this project for work and
    match every pin (their own ``opt_in_tags`` included) can answer it: a
    runner that could never take the task never hides a provider miss.
    """
    wanted = (_task_ai(task).get("worker") or {}).get("provider")
    if not wanted:
        return ""
    if _benched(db, wanted, now):
        return f"waiting for {wanted} worker (benched)"
    machine = task.get("require_machine") or None
    arch = task.get("require_arch")
    require_tags = _task_tags(task)
    for runner, providers, runner_arch, tags, opt_in_tags in _live_runners(
            db, now, "work", task.get("project"), policy):
        if not _task_matches_runner(
            arch, list(require_tags), runner_arch, tags, opt_in_tags,
            task_require_machine=machine, runner_name=runner,
        ):
            continue
        if providers is None:
            return ""
        if wanted in providers:
            return ""
    return f"waiting for {wanted} worker (offline)"


def _work_waiting_reason(db, task, now, policy=None):
    """Plain-words explanation for one queued task that no runner can take."""
    ready, barred, reserved = _work_eligibility(db, task, now, policy)
    if ready:
        return ""
    if barred:
        # Never blank: a pinned worker or critic does not make a task whose
        # every eligible runner failed placement look free to run.
        return ("blocked: all eligible runners failed placement for this task - "
                "requeue it to clear the placement failures")
    if reserved:
        return "blocked: matching runner is reserved as sole critic"
    reason = _pin_waiting_reason(db, task, now)
    if reason:
        return reason
    return _provider_waiting_reason(db, task, now, policy)


def _review_waiting_reason(db, task, now, policy=None, self_review=()):
    """Plain-words explanation for one patch that no runner may review."""
    ready, barred = _review_eligibility(db, task, now, policy, self_review)
    if ready:
        return ""
    if barred:
        return ("blocked: all eligible reviewers failed placement for this task - "
                "requeue it to clear the placement failures")
    critic_prov = (_task_ai(task).get("critic") or {}).get("provider")
    if not critic_prov:
        return ""
    if _benched(db, critic_prov, now):
        return f"blocked: {critic_prov} critic is benched"
    row = db.execute(
        "SELECT a.runner AS worker_runner FROM patches p "
        "LEFT JOIN attempts a ON a.id = p.attempt_id "
        "WHERE p.task_id = ? ORDER BY p.rowid DESC LIMIT 1",
        (task.get("id"),),
    ).fetchone()
    writer = row["worker_runner"] if row is not None else None
    exclude = (writer,) if writer else ()
    online = _online_providers(db, now, exclude=exclude,
                               task_id=task.get("id"), role="review", policy=policy)
    if critic_prov not in online:
        return f"blocked: no other online runner has {critic_prov} critic ready"
    return ""


def _waiting_reason(db, task, now, policy=None, self_review=()):
    """Plain-words explanation when a queued or review_pending task is waiting.

    One classifier per status decides, so the reason can never disagree with
    the lease that would (or would not) hand the task over.
    """
    status = task.get("status")
    if status == "review_pending":
        return _review_waiting_reason(db, task, now, policy, self_review)
    if status == "queued":
        return _work_waiting_reason(db, task, now, policy)
    return ""


def _is_known_project(db, project):
    if db.execute("SELECT 1 FROM projects WHERE name = ?", (project,)).fetchone():
        return True
    for row in db.execute("SELECT projects FROM runners WHERE projects IS NOT NULL"):
        parsed = _parse_projects(row["projects"])
        if parsed is not None and project in parsed:
            return True
    return False


def _pending_deletions_for_runner_db(db, runner):
    """Return deletion tombstones still pending or errored for ``runner``."""
    rows = db.execute(
        "SELECT id, project, repo_names, created, machines "
        "FROM project_deletions ORDER BY created DESC, id DESC"
    ).fetchall()
    pending = []
    for row in rows:
        machines = json.loads(row["machines"]) if row["machines"] else {}
        mstate = machines.get(runner)
        if isinstance(mstate, dict) and mstate.get("status") in ("pending", "error"):
            pending.append({
                "id": str(row["id"]),
                "project": str(row["project"]),
                "repo_names": json.loads(row["repo_names"]) if row["repo_names"] else [],
                "created": float(row["created"]),
                "machines": machines,
            })
    return pending


def _completed_deletions_db(db, runner=None):
    """Return deletion records whose deleted repo names have not been
    re-registered in ``projects`` since the deletion.

    When ``runner`` is given, excludes any deletion still pending or errored
    for that runner (those are handled by ``_pending_deletions_for_runner_db``).
    """
    reg_created = {}
    for prow in db.execute("SELECT name, created FROM projects").fetchall():
        reg_created[str(prow["name"])] = float(prow["created"])
    rows = db.execute(
        "SELECT id, project, repo_names, created, machines "
        "FROM project_deletions ORDER BY created DESC, id DESC"
    ).fetchall()
    out = []
    for row in rows:
        if runner is not None:
            machines = json.loads(row["machines"]) if row["machines"] else {}
            mstate = machines.get(runner)
            if isinstance(mstate, dict) and mstate.get("status") in ("pending", "error"):
                continue
        del_created = float(row["created"])
        repos = json.loads(row["repo_names"]) if row["repo_names"] else []
        still_deleted = [
            str(rname) for rname in repos
            if isinstance(rname, str) and rname
            and (rname not in reg_created or reg_created[rname] <= del_created)
        ]
        if not still_deleted:
            continue
        out.append({
            "id": str(row["id"]),
            "project": str(row["project"]),
            "repo_names": still_deleted,
            "created": del_created,
        })
    return out


def _pending_deleted_repos_db(db, runner=None):
    """Set of repo names that currently have a pending or errored deletion
    (scoped to ``runner`` when given, so one offline machine does not hide a
    valid recreation on another machine that already completed the deletion)."""
    pending = set()
    for row in db.execute("SELECT repo_names, machines FROM project_deletions").fetchall():
        machines = json.loads(row["machines"]) if row["machines"] else {}
        if runner is not None:
            mstate = machines.get(runner)
            active = isinstance(mstate, dict) and mstate.get("status") in ("pending", "error")
        else:
            active = any(
                isinstance(m, dict) and m.get("status") in ("pending", "error")
                for m in machines.values()
            )
        if active:
            repos = json.loads(row["repo_names"]) if row["repo_names"] else []
            for rname in repos:
                if isinstance(rname, str) and rname:
                    pending.add(rname)
    return pending


def _has_pending_deletion(db, name):
    """True when any deletion tombstone targeting ``name`` still has an unfinished machine."""
    rows = db.execute(
        "SELECT repo_names, machines FROM project_deletions"
    ).fetchall()
    for row in rows:
        repos = json.loads(row["repo_names"]) if row["repo_names"] else []
        if name not in repos:
            continue
        machines = json.loads(row["machines"]) if row["machines"] else {}
        if any(
            isinstance(m, dict) and m.get("status") in ("pending", "error")
            for m in machines.values()
        ):
            return True
    return False


def _was_project_deleted(db, name, task_created=None):
    """True if ``name`` has an unfinished deletion OR was deleted after ``task_created``."""
    if _has_pending_deletion(db, name):
        return True
    rows = db.execute(
        "SELECT repo_names, created FROM project_deletions"
    ).fetchall()
    if task_created is not None:
        tc = float(task_created)
        for row in rows:
            repos = json.loads(row["repo_names"]) if row["repo_names"] else []
            if name not in repos:
                continue
            if float(row["created"]) >= tc:
                return True
        return False
    proj_row = db.execute(
        "SELECT created FROM projects WHERE name = ?", (name,)
    ).fetchone()
    proj_created = float(proj_row["created"]) if proj_row is not None else None
    for row in rows:
        repos = json.loads(row["repo_names"]) if row["repo_names"] else []
        if name not in repos:
            continue
        if proj_created is None or float(row["created"]) >= proj_created:
            return True
    return False


class QueueStore:
    """Store queue state in a SQLite database shared by runner processes."""

    def __init__(self, path, clock=time.time, self_review=(), require_known_project=False,
                 runner_policy=None):
        # Resolve symlinks before interpreting a following ".." component.
        self._path = os.path.realpath(path)
        self._clock = clock
        self._self_review = frozenset(self_review)
        self._require_known_project = bool(require_known_project)
        self._runner_policy = self._validate_runner_policy(runner_policy)
        for name in self._self_review:
            _validate_name(name, "self_review provider")
        with closing(self._connect()) as db:
            deadline = time.monotonic() + _TIMEOUT
            while True:
                try:
                    mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                    break
                except sqlite3.OperationalError as error:
                    # The first WAL switch can fail without using the busy timeout.
                    if "locked" not in str(error) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            if mode != "wal":
                raise sqlite3.OperationalError("could not enable WAL mode")
            with db:
                db.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA.split(";"):
                    db.execute(statement)
                columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
                if "verdict" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN verdict TEXT")
                if "self_review" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN self_review INTEGER")
                if "arch_mismatch" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN arch_mismatch INTEGER")
                if "require_arch" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN require_arch TEXT")
                if "tags_mismatch" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN tags_mismatch INTEGER")
                if "dropped_files" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN dropped_files TEXT")
                if "model" not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN model TEXT")
                task_columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
                if "cancel_confirmed" not in task_columns:
                    db.execute(
                        "ALTER TABLE tasks ADD COLUMN cancel_confirmed INTEGER NOT NULL DEFAULT 0"
                    )
                for col, col_type in (
                    ("writer", "TEXT"),
                    ("require_arch", "TEXT"),
                    ("require_tags", "TEXT"),
                    ("require_machine", "TEXT"),
                    ("mode", "TEXT NOT NULL DEFAULT 'code'"),
                    ("report", "TEXT NOT NULL DEFAULT ''"),
                    ("source_conversation", "TEXT"),
                    ("review_retries", "INTEGER NOT NULL DEFAULT 0"),
                    # Which provider/model/effort the worker and the critic
                    # run on for this task, and the plain-words note a fallback
                    # leaves behind.
                    ("ai", "TEXT"),
                    ("fallback_note", "TEXT"),
                    # 1 while the queued run is the redo a reject asked for, so
                    # the worker is handed the rejected patch. An explicit
                    # requeue clears it; revisions only counts rejects.
                    ("redo", "INTEGER NOT NULL DEFAULT 0"),
                    # The short human-readable name the submitting session gave
                    # the task: one line, shown wherever the task or its
                    # running agent is listed. A database from before this
                    # column keeps working (the ALTER adds it as NULL).
                    ("short_name", "TEXT"),
                    # The durable checkpoint: what an unfinished run produced
                    # before it stopped (a rate limit, a timeout, an outage).
                    # The task goes back to the queue with it instead of losing
                    # the work or pretending it is finished.
                    ("checkpoint_patch", "BLOB"),
                    ("checkpoint_tree_id", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_digest", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_report", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_attempt", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_runner", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_provider", "TEXT NOT NULL DEFAULT ''"),
                    ("checkpoint_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("checkpoint_updated", "REAL"),
                    ("checkpoint_returned", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if col not in task_columns:
                        db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_type}")
                runner_columns = {row[1] for row in db.execute("PRAGMA table_info(runners)")}
                for col, col_type in (
                    ("projects", "TEXT"),
                    ("projects_since", "TEXT"),
                    ("arch", "TEXT"),
                    ("tags", "TEXT"),
                    ("opt_in_tags", "TEXT"),
                    ("providers", "TEXT"),
                    ("roles", "TEXT"),
                    ("health", "TEXT"),
                    ("health_ts", "REAL"),
                    ("mem_available_mb", "INTEGER"),
                    ("mem_total_mb", "INTEGER"),
                    ("load1", "REAL"),
                    ("cpu_count", "INTEGER"),
                ):
                    if col not in runner_columns:
                        db.execute(f"ALTER TABLE runners ADD COLUMN {col} {col_type}")

    @staticmethod
    def _validate_runner_policy(policy):
        if policy is None:
            return {}
        if not isinstance(policy, dict):
            raise ValueError("runner_policy must be an object")
        clean = {}
        for runner_name, entry in policy.items():
            _validate_name(runner_name, "runner_policy runner")
            if not isinstance(entry, dict):
                raise ValueError("runner_policy entry must be an object")
            unknown = set(entry) - {"opt_in_tags", "roles"}
            if unknown:
                raise ValueError("unknown keys in runner_policy")
            item = {}
            if "opt_in_tags" in entry and entry["opt_in_tags"] is not None:
                item["opt_in_tags"] = _validate_name_list(entry["opt_in_tags"], "opt_in_tags")
            if "roles" in entry and entry["roles"] is not None:
                item["roles"] = _validate_roles(entry["roles"])
            clean[runner_name] = item
        return clean

    def _apply_runner_policy(self, runner, effective_opt_in_tags, effective_roles):
        return _apply_policy(self._runner_policy, runner,
                             effective_opt_in_tags, effective_roles)

    def _connect(self):
        db = sqlite3.connect(self._path, timeout=_TIMEOUT, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def _transaction(self, *, write=True):
        # Connections are local to each operation and can never be shared after a fork.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def submit(self, project, base_sha, task, paths="", acceptance="", work_limit=1800,
               task_id=None, priority=0, require_known_project=None,
               writer=None, require_arch=None, require_tags=None, ai=None,
               short_name=None, require_machine=None, mode="code",
               source_conversation=None, commits=None):
        """Queue one task. ``commits`` is a git pack of the part of base_sha
        that is on no remote; both leases of the task carry it."""
        if not _matches(_PROJECT, project) or project in (".", ".."):
            raise ValueError("invalid project")
        if not _matches(_SHA, base_sha):
            raise ValueError("invalid base_sha")
        if not isinstance(task, str) or not task:
            raise ValueError("task must be a non-empty string")
        if not isinstance(paths, str) or not isinstance(acceptance, str):
            raise ValueError("paths and acceptance must be strings")
        if (not isinstance(work_limit, int) or isinstance(work_limit, bool)
                or not 1 <= work_limit <= 86400):
            raise ValueError("work_limit must be an int in 1..86400")
        if commits is not None and not (isinstance(commits, bytes) and commits):
            raise ValueError("commits must be bytes")
        if task_id is not None:
            _validate_name(task_id, "task_id")
        priority = _encode_priority(priority)
        writer = _validate_optional_name(writer, "writer")
        require_arch = _validate_arch(require_arch, "require_arch")
        require_tags = _validate_name_list(require_tags, "require_tags")
        encoded_tags = None if require_tags is None else json.dumps(require_tags)
        require_machine = _validate_optional_name(require_machine, "require_machine")
        mode = _validate_mode(mode)
        source_conversation = _validate_optional_name(
            source_conversation, "source_conversation")
        ai = _validate_ai(ai)
        encoded_ai = None if ai is None else json.dumps(ai)
        # Every task gets a readable short name; omitted or blank titles are
        # derived from the project and brief, and duplicates get numbered.
        short_name = _validate_short_name(short_name) or _derive_short_name(project, task)
        enforce_known = (self._require_known_project if require_known_project is None
                         else bool(require_known_project))

        with self._transaction() as db:
            if task_id is not None:
                if db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                    return task_id
            if enforce_known and not _is_known_project(db, project):
                raise ValueError(
                    "unknown project %s: not registered and served by no runner (fleet project add)"
                    % project
                )
            if _has_pending_deletion(db, project):
                raise ValueError(
                    "project %s is being deleted and cannot accept new tasks" % project
                )
            short_name = _dedupe_short_name(db, short_name)
            if task_id is None:
                while True:
                    task_id = "t_" + secrets.token_hex(6)
                    if not db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                        break
            db.execute(
                """
                INSERT INTO tasks (id, project, base_sha, task, paths, acceptance,
                                   work_limit, priority, created,
                                   writer, require_arch, require_tags,
                                   require_machine, mode, source_conversation,
                                   ai, short_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, project, base_sha, task, paths, acceptance,
                 work_limit, priority, self._clock(),
                 writer, require_arch, encoded_tags,
                 require_machine, mode, source_conversation,
                 encoded_ai, short_name),
            )
            if commits is not None:
                # Once per base: a batch shares it, and so does a task that is
                # made from this one later.
                db.execute("INSERT OR REPLACE INTO base_commits (project, base_sha, pack)"
                           " VALUES (?, ?, ?)", (project, base_sha, commits))
        return task_id

    def register_project(self, name, url):
        """Register a project URL. Returns ({"name", "url"}, created)."""
        _validate_project_name(name)
        _validate_project_url(url)
        with self._transaction() as db:
            if _has_pending_deletion(db, name):
                raise ProjectConflict(
                    "project %s still has pending deletions on offline machines" % name
                )
            row = db.execute("SELECT url FROM projects WHERE name = ?", (name,)).fetchone()
            if row is not None:
                if row["url"] == url:
                    return {"name": name, "url": url}, False
                raise ProjectConflict(name)
            db.execute(
                "INSERT INTO projects (name, url, created) VALUES (?, ?, ?)",
                (name, url, self._clock()),
            )
            return {"name": name, "url": url}, True

    def unregister_unused_project(self, name):
        """Drop one project row that no task refers to, without a tombstone.

        This is the rollback a caller uses for a registration it made itself
        and then abandoned (a project add that failed halfway): nothing is
        recorded in ``project_deletions``, so no runner is ever asked to delete
        a folder for it. A project with a task in any state is refused, and an
        absent row is not an error.
        """
        _validate_project_name(name)
        if name == "agent-orchestrator":
            raise ValueError("cannot unregister agent-orchestrator")
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM tasks WHERE project = ? LIMIT 1",
                          (name,)).fetchone() is not None:
                raise ProjectConflict("project %s still has tasks" % name)
            removed = db.execute("DELETE FROM projects WHERE name = ?", (name,))
            return {"name": name, "unregistered": bool(removed.rowcount)}

    def list_projects(self):
        """All registered projects sorted by name."""
        with self._transaction(write=False) as db:
            return [
                {"name": row["name"], "url": row["url"]}
                for row in db.execute("SELECT name, url FROM projects ORDER BY name")
            ]

    def list_projects_for_runner(self, runner):
        """Read registered projects and pending/error deletions for ``runner``
        in one consistent read transaction."""
        _validate_name(runner, "runner")
        with self._transaction(write=False) as db:
            projects = [
                {"name": row["name"], "url": row["url"]}
                for row in db.execute("SELECT name, url FROM projects ORDER BY name")
            ]
            deletions = _pending_deletions_for_runner_db(db, runner)
            return projects, deletions

    def list_runner_sync_state(self, runner):
        """Read registered projects, pending/error deletions for ``runner``,
        and historical deleted project records in one consistent transaction."""
        _validate_name(runner, "runner")
        with self._transaction(write=False) as db:
            projects = [
                {"name": row["name"], "url": row["url"]}
                for row in db.execute("SELECT name, url FROM projects ORDER BY name")
            ]
            deletions = _pending_deletions_for_runner_db(db, runner)
            completed = _completed_deletions_db(db, runner=runner)
            return projects, deletions, completed

    def delete_project(self, project, repo_names=None, machines=None,
                       keep_registered=None):
        """Remove a project (and its unshared repos) from the queue registry and
        record a per-machine deletion tombstone so offline runners delete their
        copies when they come back online.

        Never deletes ``agent-orchestrator`` or empty/invalid names.
        ``keep_registered`` names any repo still used by another project so it
        is left in ``projects`` and never deleted on any runner.
        """
        _validate_project_name(project)
        if project == "agent-orchestrator":
            raise ValueError("cannot delete agent-orchestrator")
        keep = {str(n) for n in (keep_registered or ()) if n}
        raw_repos = [project] + [str(n) for n in (repo_names or ()) if n]
        clean_repos = []
        seen = set()
        for rname in raw_repos:
            _validate_project_name(rname)
            if rname == "agent-orchestrator" or rname in keep or rname in seen:
                continue
            seen.add(rname)
            clean_repos.append(rname)

        now = self._clock()
        clean_set = set(clean_repos)
        with self._transaction() as db:
            for rname in clean_repos:
                db.execute("DELETE FROM projects WHERE name = ?", (rname,))
                db.execute(
                    "UPDATE tasks SET status = 'cancelled', cancel_requested = 1, "
                    "cancel_confirmed = 1 WHERE project = ? AND status IN ('queued', 'review_pending')",
                    (rname,),
                )
                db.execute(
                    "UPDATE tasks SET cancel_requested = 1 "
                    "WHERE project = ? AND status IN ('running', 'reviewing')",
                    (rname,),
                )
            # Strip deleted repos from every runner's cached advertised projects
            # so an offline runner's stale list never keeps is_known_project True.
            if clean_set:
                for rrow in db.execute(
                    "SELECT runner, projects, projects_since FROM runners "
                    "WHERE projects IS NOT NULL OR projects_since IS NOT NULL"
                ).fetchall():
                    parsed = _parse_projects(rrow["projects"])
                    parsed_since = _parse_dict(rrow["projects_since"])
                    new_projects = (
                        {k: v for k, v in parsed.items() if k not in clean_set}
                        if parsed is not None else None
                    )
                    new_since = (
                        {k: v for k, v in parsed_since.items() if k not in clean_set}
                        if isinstance(parsed_since, dict) else None
                    )
                    if new_projects != parsed or new_since != parsed_since:
                        db.execute(
                            "UPDATE runners SET projects = ?, projects_since = ? WHERE runner = ?",
                            (
                                None if new_projects is None else json.dumps(new_projects),
                                None if new_since is None else json.dumps(new_since),
                                rrow["runner"],
                            ),
                        )
            known_runners = [
                str(row["runner"]) for row in db.execute(
                    "SELECT runner FROM runners ORDER BY runner"
                ).fetchall()
                if row["runner"]
            ]
            machine_set = list(known_runners)
            for m in (machines or ()):
                ms = str(m or "").strip()
                if ms and ms not in machine_set:
                    machine_set.append(ms)
            machine_map = {
                m: {"status": "pending", "updated": now, "detail": ""}
                for m in sorted(machine_set)
            }
            deletion_id = "del_" + secrets.token_hex(6)
            db.execute(
                "INSERT INTO project_deletions (id, project, repo_names, created, machines) "
                "VALUES (?, ?, ?, ?, ?)",
                (deletion_id, project, json.dumps(clean_repos), now, json.dumps(machine_map)),
            )
            return {
                "id": deletion_id,
                "project": project,
                "repo_names": clean_repos,
                "created": now,
                "machines": machine_map,
            }

    def list_project_deletions(self):
        """Return all recorded project deletions, newest first."""
        with self._transaction(write=False) as db:
            rows = db.execute(
                "SELECT id, project, repo_names, created, machines "
                "FROM project_deletions ORDER BY created DESC, id DESC"
            ).fetchall()
            out = []
            for row in rows:
                out.append({
                    "id": str(row["id"]),
                    "project": str(row["project"]),
                    "repo_names": json.loads(row["repo_names"]) if row["repo_names"] else [],
                    "created": float(row["created"]),
                    "machines": json.loads(row["machines"]) if row["machines"] else {},
                })
            return out

    def get_project_deletion(self, deletion_id):
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT id, project, repo_names, created, machines "
                "FROM project_deletions WHERE id = ?",
                (str(deletion_id),),
            ).fetchone()
            if row is None:
                return None
            return {
                "id": str(row["id"]),
                "project": str(row["project"]),
                "repo_names": json.loads(row["repo_names"]) if row["repo_names"] else [],
                "created": float(row["created"]),
                "machines": json.loads(row["machines"]) if row["machines"] else {},
            }

    def pending_deletions_for_runner(self, runner):
        """Return project deletion tombstones still pending or errored for ``runner``."""
        _validate_name(runner, "runner")
        with self._transaction(write=False) as db:
            return _pending_deletions_for_runner_db(db, runner)

    def ack_project_deletion(self, deletion_id, runner, status="done", detail=""):
        """Record one machine's completion (or error) on a project deletion."""
        _validate_name(runner, "runner")
        status = str(status or "").strip().lower()
        if status not in ("done", "error", "pending"):
            raise ValueError("status must be done, error, or pending")
        detail = _safe_text(str(detail or ""))[:300]
        now = self._clock()
        with self._transaction() as db:
            row = db.execute(
                "SELECT id, project, repo_names, created, machines "
                "FROM project_deletions WHERE id = ?",
                (str(deletion_id),),
            ).fetchone()
            if row is None:
                raise UnknownTask(deletion_id)
            machines = json.loads(row["machines"]) if row["machines"] else {}
            machines[runner] = {"status": status, "updated": now, "detail": detail}
            db.execute(
                "UPDATE project_deletions SET machines = ? WHERE id = ?",
                (json.dumps(machines), str(deletion_id)),
            )
            return {
                "id": str(row["id"]),
                "project": str(row["project"]),
                "repo_names": json.loads(row["repo_names"]) if row["repo_names"] else [],
                "created": float(row["created"]),
                "machines": machines,
            }

    def is_known_project(self, project):
        """True if project is registered or listed in any runner's latest projects."""
        if not _matches(_PROJECT, project) or project in (".", ".."):
            return False
        with self._transaction(write=False) as db:
            return _is_known_project(db, project)

    def report_health(self, runner, health, arch=_UNSET, tags=_UNSET,
                      opt_in_tags=_UNSET, providers=_UNSET, roles=_UNSET,
                      mem_available_mb=_UNSET, mem_total_mb=_UNSET,
                      load1=_UNSET, cpu_count=_UNSET):
        _validate_name(runner, "runner")
        encoded_health = _validate_health(health)
        if arch is not _UNSET:
            arch = _validate_arch(arch, "arch")
        if tags is not _UNSET:
            tags = _validate_name_list(tags, "tags")
        if opt_in_tags is not _UNSET:
            opt_in_tags = _validate_name_list(opt_in_tags, "opt_in_tags")
        if providers is not _UNSET:
            providers = _validate_name_list(providers, "providers")
        if roles is not _UNSET:
            roles = _validate_roles(roles)
        if mem_available_mb is not _UNSET:
            mem_available_mb = _validate_optional_int(mem_available_mb, "mem_available_mb")
        if mem_total_mb is not _UNSET:
            mem_total_mb = _validate_optional_int(mem_total_mb, "mem_total_mb")
        if load1 is not _UNSET:
            load1 = _validate_optional_number(load1, "load1")
        if cpu_count is not _UNSET:
            cpu_count = _validate_optional_int(cpu_count, "cpu_count")

        with self._transaction() as db:
            now = self._clock()
            _touch_runner(
                db, runner, now,
                arch=arch, tags=tags, opt_in_tags=opt_in_tags,
                providers=providers, roles=roles,
                health=encoded_health, health_ts=now,
                mem_available_mb=mem_available_mb, mem_total_mb=mem_total_mb,
                load1=load1, cpu_count=cpu_count,
            )

    def _validate_lease_args(self, runner, providers, lease_seconds, projects=None,
                             arch=_UNSET, tags=_UNSET, opt_in_tags=_UNSET,
                             roles=_UNSET, health=_UNSET, advertise=None):
        _validate_name(runner, "runner")
        if not isinstance(providers, list) or not providers:
            raise ValueError("providers must be a non-empty list")
        providers = tuple(providers)
        for provider in providers:
            _validate_name(provider, "provider")
        if advertise is not None:
            # What this runner advertises is the whole union of what it can
            # work and review on, never just the half this call leases from:
            # an idle work poll must not erase a review-only provider.
            if not isinstance(advertise, list) or not advertise:
                raise ValueError("advertise must be a non-empty list")
            for provider in advertise:
                _validate_name(provider, "advertise provider")
            advertise = tuple(advertise)
        lease_seconds = _finite_number(lease_seconds, "lease_seconds")
        projects = _validate_projects(projects)
        if arch is not _UNSET:
            arch = _validate_arch(arch, "arch")
        if tags is not _UNSET:
            tags = _validate_name_list(tags, "tags")
        if opt_in_tags is not _UNSET:
            opt_in_tags = _validate_name_list(opt_in_tags, "opt_in_tags")
        if roles is not _UNSET:
            roles = _validate_roles(roles)
        if health is not _UNSET:
            health = _validate_health(health)
        return (providers, lease_seconds, projects, arch, tags, opt_in_tags,
                roles, health, advertise)

    def lease_work(self, runner, providers, lease_seconds=120, projects=None,
                   arch=_UNSET, tags=_UNSET, opt_in_tags=_UNSET,
                   roles=_UNSET, health=_UNSET, advertise=None):
        (providers, lease_seconds, projects, arch, tags,
         opt_in_tags, roles, health, advertise) = self._validate_lease_args(
            runner, providers, lease_seconds, projects,
            arch=arch, tags=tags, opt_in_tags=opt_in_tags,
            roles=roles, health=health, advertise=advertise,
        )

        self.expire_leases()
        with self._transaction() as db:
            now = self._clock()
            if projects is not None:
                pending_deleted = _pending_deleted_repos_db(db, runner=runner)
                if pending_deleted:
                    projects = {
                        name: proj_roles
                        for name, proj_roles in projects.items()
                        if name not in pending_deleted
                    }
            _touch_runner(
                db, runner, now, projects=projects,
                arch=arch, tags=tags, opt_in_tags=opt_in_tags,
                providers=list(providers if advertise is None else advertise),
                roles=roles,
                health=health, health_ts=(now if health is not _UNSET else _UNSET),
            )
            if db.execute("SELECT 1 FROM paused_runners WHERE runner = ?", (runner,)).fetchone():
                return None
            (effective_arch, effective_tags, effective_opt_in_tags,
             effective_roles, effective_health, effective_health_ts) = _load_runner_meta(db, runner)
            effective_opt_in_tags, effective_roles = self._apply_runner_policy(
                runner, effective_opt_in_tags, effective_roles
            )
            if not _runner_health_ok(effective_health, effective_health_ts, now):
                return None
            if effective_roles is None:
                effective_roles = ["work", "review"]
            if "work" not in effective_roles:
                return None
            allowed = (None if projects is None
                       else {name for name, proj_roles in projects.items() if "work" in proj_roles})
            if allowed is not None and not allowed:
                return None
            available = [name for name in providers if not _benched(db, name, now)]
            if not available:
                return None
            task = None
            provider = None
            with closing(db.execute(
                """
                SELECT id AS task_id, project, base_sha, task, paths, acceptance,
                       work_limit, revisions, last_feedback,
                       writer, require_arch, require_tags, require_machine,
                       mode, ai, redo,
                       checkpoint_patch, checkpoint_tree_id, checkpoint_digest,
                       checkpoint_report, checkpoint_reason, checkpoint_count,
                       checkpoint_runner, checkpoint_provider
                FROM tasks AS t
                WHERE status = 'queued' AND cancel_requested = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM placement_failures AS p
                      WHERE p.task_id = t.id AND p.runner = ?
                  )
                ORDER BY priority DESC, created, id
                """,
                (runner,),
            )) as cur:
                for row in cur:
                    if allowed is not None and row["project"] not in allowed:
                        continue
                    if not _task_matches_runner(
                        row["require_arch"], _parse_list(row["require_tags"]),
                        effective_arch, effective_tags, effective_opt_in_tags,
                        task_require_machine=row["require_machine"],
                        runner_name=runner,
                    ):
                        continue
                    ai = _parse_ai(row["ai"])
                    wanted = (ai or {}).get("worker", {}).get("provider")
                    note = None
                    if wanted is not None:
                        # The task pins the worker provider: wait for a runner
                        # with that exact provider, never quietly give the task
                        # to another AI.
                        if wanted not in available:
                            continue
                        provider = wanted
                    elif row["writer"] is not None:
                        if row["writer"] not in available:
                            continue
                        provider = row["writer"]
                    else:
                        provider = available[0]
                    # Reserve the sole online critic-capable runner for review
                    # whenever another online runner can write this code task
                    # (otherwise the writer could never review its own patch).
                    critic_wanted = (ai or {}).get("critic", {}).get("provider")
                    if _reserved_for_review(
                        db, now, runner, critic_wanted, wanted, row["writer"],
                        row["task_id"], row["mode"], row["require_machine"],
                        self._runner_policy,
                    ):
                        continue
                    task = row
                    worker_role = _role_for(ai, "worker", provider)
                    critic_role = (ai or {}).get("critic") or {}
                    fallback_note = note
                    break
            if task is None:
                return None
            lease_expires = _finite_number(now + lease_seconds, "lease expiry")
            worker_model = (worker_role.get("model") or None) if isinstance(worker_role, dict) else None
            while True:
                attempt_id = "worker_" + secrets.token_hex(6)
                inserted = db.execute(
                    """
                    INSERT INTO attempts (id, task_id, kind, runner, provider, model,
                                          status, started, lease_expires)
                    VALUES (?, ?, 'worker', ?, ?, ?, 'launching', ?, ?)
                    ON CONFLICT(id) DO NOTHING
                    """,
                    (attempt_id, task["task_id"], runner, provider, worker_model, now, lease_expires),
                )
                if inserted.rowcount:
                    break
            # Kept on the task itself: a plain-words record of why this
            # attempt runs on another provider than the one it asked for.
            _record_fallback_note(db, task["task_id"], fallback_note)
            db.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task["task_id"],))
            # A redo after a reject continues from the patch that was rejected:
            # "fix that problem, keep the rest" means nothing in an empty tree.
            rejected = None
            review_feedback = ""
            if task["redo"]:
                rejected = db.execute(
                    "SELECT patch, digest FROM patches WHERE task_id = ? "
                    "ORDER BY rowid DESC LIMIT 1", (task["task_id"],)
                ).fetchone()
                review_row = db.execute(
                    "SELECT verdict FROM attempts "
                    "WHERE task_id = ? AND kind = 'review' AND status = 'done' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (task["task_id"],),
                ).fetchone()
                parsed_verdict = (
                    _parse_verdict(review_row["verdict"])
                    if review_row is not None else None
                )
                if parsed_verdict is not None and parsed_verdict.get("verdict") == "reject":
                    reason = parsed_verdict.get("reason")
                    review_feedback = reason if isinstance(reason, str) else ""
                else:
                    review_feedback = task["last_feedback"] or ""
            redo = ({"patch": rejected["patch"], "digest": rejected["digest"]}
                    if rejected is not None and rejected["patch"] else {})
            return {
                **redo,
                **_unpushed_commits(db, task["project"], task["base_sha"]),
                "attempt_id": attempt_id,
                "task_id": task["task_id"],
                "kind": "worker",
                "provider": provider,
                "ai": {"worker": worker_role, "critic": critic_role},
                "fallback_note": fallback_note or "",
                "project": task["project"],
                "base_sha": task["base_sha"],
                "task": task["task"],
                "paths": task["paths"],
                "acceptance": task["acceptance"],
                "work_limit": task["work_limit"],
                "revisions": task["revisions"],
                "last_feedback": task["last_feedback"],
                "review_feedback": review_feedback,
                "mode": task["mode"] or "code",
                "lease_expires": lease_expires,
                # The checkpoint an earlier run of this task left behind: what
                # it already produced, so this run continues from it instead of
                # starting over.
                "checkpoint_patch_b64": base64.b64encode(
                    task["checkpoint_patch"] or b"").decode("ascii"),
                "checkpoint_tree_id": task["checkpoint_tree_id"] or "",
                "checkpoint_digest": task["checkpoint_digest"] or "",
                "checkpoint_report": task["checkpoint_report"] or "",
                "checkpoint_reason": task["checkpoint_reason"] or "",
                "checkpoint_count": int(task["checkpoint_count"] or 0),
                "checkpoint_runner": task["checkpoint_runner"] or "",
                "checkpoint_provider": task["checkpoint_provider"] or "",
            }

    def lease_review(self, runner, providers, lease_seconds=120, projects=None,
                     arch=_UNSET, tags=_UNSET, opt_in_tags=_UNSET,
                     roles=_UNSET, health=_UNSET, advertise=None):
        """Lease the next reviewable candidate: a task in review_pending whose
        latest stored patch was produced by a worker attempt of a provider
        other than the reviewer (unless the provider is in self_review).
        The reviewing runner is never the runner that wrote the latest patch.
        That rule fails closed when the writer is unknown: if the patch's
        attempt row is missing (LEFT JOIN attempts gives a NULL worker_runner)
        the candidate is skipped for every runner, because "never review your
        own patch" cannot be checked against a writer that cannot be resolved.
        The task's require_arch / require_tags pin never blocks a review
        lease; a mismatch against the pin is recorded on the attempt and in the
        lease (arch_mismatch / require_arch, tags_mismatch / require_tags)
        instead."""
        (providers, lease_seconds, projects, arch, tags,
         opt_in_tags, roles, health, advertise) = self._validate_lease_args(
            runner, providers, lease_seconds, projects,
            arch=arch, tags=tags, opt_in_tags=opt_in_tags,
            roles=roles, health=health, advertise=advertise,
        )

        self.expire_leases()
        with self._transaction() as db:
            now = self._clock()
            if projects is not None:
                pending_deleted = _pending_deleted_repos_db(db, runner=runner)
                if pending_deleted:
                    projects = {
                        name: proj_roles
                        for name, proj_roles in projects.items()
                        if name not in pending_deleted
                    }
            _touch_runner(
                db, runner, now, projects=projects,
                arch=arch, tags=tags, opt_in_tags=opt_in_tags,
                providers=list(providers if advertise is None else advertise),
                roles=roles,
                health=health, health_ts=(now if health is not _UNSET else _UNSET),
            )
            if db.execute("SELECT 1 FROM paused_runners WHERE runner = ?", (runner,)).fetchone():
                return None
            (effective_arch, effective_tags, effective_opt_in_tags,
             effective_roles, effective_health, effective_health_ts) = _load_runner_meta(db, runner)
            effective_opt_in_tags, effective_roles = self._apply_runner_policy(
                runner, effective_opt_in_tags, effective_roles
            )
            if not _runner_health_ok(effective_health, effective_health_ts, now):
                return None
            if effective_roles is None:
                effective_roles = ["work", "review"]
            if "review" not in effective_roles:
                return None
            allowed = (None if projects is None
                       else {name for name, proj_roles in projects.items() if "review" in proj_roles})
            if allowed is not None and not allowed:
                return None
            candidates = db.execute(
                """
                SELECT t.id AS task_id, t.project, t.base_sha, t.task, t.paths,
                       t.acceptance, t.work_limit, t.revisions, t.last_feedback,
                       t.require_arch, t.require_tags, t.ai,
                       p.tree_id, p.digest, p.patch, a.provider AS worker_provider,
                       a.model AS worker_model, a.runner AS worker_runner
                FROM tasks AS t
                JOIN patches AS p ON p.task_id = t.id
                LEFT JOIN attempts AS a ON a.id = p.attempt_id
                WHERE t.status = 'review_pending' AND t.cancel_requested = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM placement_failures AS pf
                      WHERE pf.task_id = t.id AND pf.runner = ?
                  )
                  AND p.rowid = (SELECT MAX(rowid) FROM patches AS p2 WHERE p2.task_id = t.id)
                ORDER BY t.priority DESC, t.created, t.id
                """,
                (runner,),
            ).fetchall()
            for candidate in candidates:
                writer = candidate["worker_runner"]
                if writer is None or writer == runner:
                    # Never review your own patch -- and fail closed on an
                    # unknown writer: the patch's attempt row is missing
                    # (LEFT JOIN attempts -> NULL), so the rule cannot be
                    # checked. Skip the candidate for every runner rather than
                    # lease it to whoever asks first.
                    continue
                if allowed is not None and candidate["project"] not in allowed:
                    continue
                # The writer's require_arch / require_tags pin where a task may
                # be WRITTEN, never who may review it: any runner with the review
                # role can take the review lease. When the reviewer's arch
                # differs from the pin the mismatch is recorded on the attempt
                # and in the lease instead of filtering the candidate out.
                # The runner's own opt_in_tags floor still applies, though: a
                # runner that only opted into tagged tasks never reviews
                # untagged ones.
                pin_arch = candidate["require_arch"]
                arch_mismatch = pin_arch is not None and effective_arch != pin_arch
                task_tags = set(_parse_list(candidate["require_tags"]) or ())
                # The reviewer's tags must cover the task's require_tags pin;
                # when they do not, the acceptance the reviewer runs locally is
                # just as meaningless as on an arch mismatch.
                tags_mismatch = bool(task_tags) and not (task_tags <= set(effective_tags or ()))
                if effective_opt_in_tags and not (set(effective_opt_in_tags) <= task_tags):
                    continue
                worker_provider = candidate["worker_provider"]
                ai = _parse_ai(candidate["ai"])
                worker_model = (candidate["worker_model"]
                                or ((ai or {}).get("worker") or {}).get("model")
                                or "")
                wanted = (ai or {}).get("critic", {}).get("provider")
                note = None

                def can_review(name):
                    """One provider may review this patch here, or not."""
                    return _can_review(db, now, name, worker_provider, worker_model,
                                       ai, self._self_review)

                reviewer = None
                if wanted is not None:
                    # Pinned critic: ONLY lease to that exact provider, and
                    # still never allow the writer's own model to review it.
                    if wanted in providers and can_review(wanted):
                        reviewer = wanted
                else:
                    reviewer = next((name for name in providers if can_review(name)), None)
                if reviewer is None:
                    continue
                if wanted is not None and reviewer != wanted:
                    note = _fallback_line("critic", wanted)
                self_review = 1 if reviewer == worker_provider else 0
                lease_expires = _finite_number(now + lease_seconds, "lease expiry")
                critic_role = _role_for(ai, "critic", reviewer)
                critic_model = (critic_role.get("model") or None) if isinstance(critic_role, dict) else None
                while True:
                    attempt_id = "review_" + secrets.token_hex(6)
                    inserted = db.execute(
                        """
                        INSERT INTO attempts (id, task_id, kind, runner, provider, model,
                                              status, started, lease_expires, self_review,
                                              arch_mismatch, require_arch, tags_mismatch)
                        VALUES (?, ?, 'review', ?, ?, ?, 'launching', ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO NOTHING
                        """,
                        (attempt_id, candidate["task_id"], runner, reviewer, critic_model, now,
                         lease_expires, self_review,
                         1 if arch_mismatch else 0,
                         pin_arch if arch_mismatch else None,
                         1 if tags_mismatch else 0),
                    )
                    if inserted.rowcount:
                        break
                # The task keeps the plain-words reason, so the operator and
                # the next reviewer see why the critic changed.
                _record_fallback_note(db, candidate["task_id"], note)
                db.execute(
                    "UPDATE tasks SET status = 'reviewing' WHERE id = ?", (candidate["task_id"],)
                )
                return {
                    **_unpushed_commits(db, candidate["project"], candidate["base_sha"]),
                    "attempt_id": attempt_id,
                    "task_id": candidate["task_id"],
                    "kind": "review",
                    "provider": reviewer,
                    "project": candidate["project"],
                    "base_sha": candidate["base_sha"],
                    "task": candidate["task"],
                    "paths": candidate["paths"],
                    "acceptance": candidate["acceptance"],
                    "work_limit": candidate["work_limit"],
                    "revisions": candidate["revisions"],
                    "last_feedback": candidate["last_feedback"],
                    "patch": candidate["patch"],
                    "digest": candidate["digest"],
                    "tree_id": candidate["tree_id"],
                    "worker_provider": worker_provider,
                    "ai": {"worker": (ai or {}).get("worker") or {},
                           "critic": critic_role},
                    "fallback_note": note or "",
                    "self_review": bool(self_review),
                    "arch_mismatch": arch_mismatch,
                    "require_arch": pin_arch if arch_mismatch else None,
                    "tags_mismatch": tags_mismatch,
                    "require_tags": sorted(task_tags) if tags_mismatch else None,
                    "lease_expires": lease_expires,
                }
            return None

    def heartbeat(self, attempt_id, runner, lease_seconds=120):
        """Renew an attempt's lease and keep the runner's liveness fresh.

        A heartbeat is liveness, not a health report: it refreshes the runner
        for the same window a poll would, so a runner busy at full capacity --
        one that has nothing to poll for -- is not mistaken for a sick one.
        """
        now = self._clock()
        if _matches(_NAME, runner):
            # The runner was seen now even when its attempt turns out to be stale,
            # so the last_seen write commits in its own transaction first.
            with self._transaction() as db:
                _refresh_runner_liveness(db, runner, now)
        with self._transaction() as db:
            attempt = _current_attempt(db, attempt_id, runner, now)
            _refresh_runner_liveness(db, runner, now)
            lease_seconds = _finite_number(lease_seconds, "lease_seconds")
            lease_expires = _finite_number(now + lease_seconds, "lease expiry")
            db.execute(
                "UPDATE attempts SET lease_expires = ? WHERE id = ?", (lease_expires, attempt_id)
            )
            return {"cancel": bool(attempt["cancel_requested"])}

    def complete_work(self, attempt_id, runner, exit_code, patch=b"", tree_id="", refused=None,
                      *, cancel_confirmed=False, dropped_files=None, report=None,
                      incomplete=False, incomplete_reason=""):
        if not isinstance(cancel_confirmed, bool):
            raise ValueError("cancel_confirmed must be a bool")
        if not isinstance(exit_code, int):
            raise ValueError("exit_code must be an int")
        if not isinstance(patch, bytes):
            raise ValueError("patch must be bytes")
        if refused is not None and not isinstance(refused, str):
            raise ValueError("refused must be a string or None")
        if refused is not None:
            refused = _safe_text(refused)
        if not isinstance(incomplete, bool):
            raise ValueError("incomplete must be a bool")
        if not isinstance(incomplete_reason, str):
            raise ValueError("incomplete_reason must be a string")
        incomplete_reason = _safe_text(incomplete_reason)
        report_text = _validate_report(report)
        if dropped_files is None:
            dropped_list = []
        elif isinstance(dropped_files, (list, tuple)) and all(
            isinstance(item, str) for item in dropped_files
        ):
            dropped_list = [_safe_text(item) for item in dropped_files]
        else:
            raise ValueError("dropped_files must be a list of strings or None")
        dropped_json = json.dumps(dropped_list)
        has_patch = refused is None and bool(patch.strip())
        if has_patch and not _matches(_SHA, tree_id):
            raise ValueError("invalid tree_id")

        raw_exit_code = exit_code
        if not -(1 << 63) <= exit_code < (1 << 63):
            # SQLite INTEGER is signed 64-bit. Preserve larger Python ints as bytes.
            exit_code = exit_code.to_bytes((exit_code.bit_length() + 8) // 8, "big", signed=True)
        with self._transaction() as db:
            now = self._clock()
            attempt = _claimable_attempt(db, attempt_id, runner, "worker", now)
            task_id = attempt["task_id"]
            task_row = db.execute("SELECT mode FROM tasks WHERE id = ?", (task_id,)).fetchone()
            mode = (task_row["mode"] if task_row is not None else "code") or "code"
            cancelled = bool(attempt["cancel_requested"])
            # Guardrail refusal always wins over an incomplete or timed-out run.
            # Unfinished work without a refusal is checkpointed as non-infra,
            # so stalled or repeating runs escalate to the boss.
            unfinished = (
                (not cancelled)
                and (refused is None)
                and (incomplete or raw_exit_code == 124)
            )
            saved_tree = digest = feedback = None
            saved_report = None
            if cancelled:
                status = "cancelled"
            elif refused is not None:
                status, feedback = "escalated", refused
            elif unfinished:
                kept_patch = patch if patch.strip() else b""
                if kept_patch and not _matches(_SHA, tree_id):
                    raise ValueError("invalid tree_id")
                result = _save_checkpoint(
                    db, attempt, attempt_id, runner, now,
                    patch=kept_patch,
                    digest=hashlib.sha256(kept_patch).hexdigest() if kept_patch else "",
                    tree_id=tree_id if kept_patch else "",
                    report=report_text,
                    reason=incomplete_reason or "timeout",
                    exit_code=exit_code,
                    dropped_files=dropped_list,
                    allow_infra=False,
                )
                if attempt["late"]:
                    _settle_late_attempt(db, task_id, result["status"],
                                         attempt["swept"], ())
                return result["status"]
            elif mode == "report":
                if raw_exit_code != 0:
                    detail = report_text.strip()
                    status = "rejected"
                    feedback = (detail[:500] if detail
                                else f"report worker exited {raw_exit_code}")
                elif has_patch:
                    status, feedback = "rejected", "report task modified repository files"
                elif not report_text.strip():
                    status, feedback = "rejected", "report worker produced no output"
                else:
                    status = "done"
                    saved_report = report_text
            elif not has_patch:
                status, feedback = "rejected", "worker produced no changes"
            else:
                status = "review_pending"
                saved_tree = tree_id
                digest = hashlib.sha256(patch).hexdigest()
                db.execute(
                    """
                    INSERT INTO patches (attempt_id, task_id, base_sha, tree_id, digest, patch)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (attempt_id, task_id, attempt["base_sha"], tree_id, digest, patch),
                )
            db.execute(
                """
                UPDATE attempts
                SET status = ?, exit_code = ?, ended = ?, tree_id = ?, digest = ?, dropped_files = ?
                WHERE id = ?
                """,
                ("cancelled" if cancelled else "done", exit_code, now, saved_tree, digest,
                 dropped_json, attempt_id),
            )
            if cancelled:
                db.execute(
                    """
                    UPDATE tasks SET status = ?, cancel_confirmed = ?,
                                     last_feedback = COALESCE(?, last_feedback)
                    WHERE id = ?
                    """,
                    (status, 1 if cancel_confirmed else 0, feedback, task_id),
                )
            elif saved_report is not None:
                db.execute(
                    """
                    UPDATE tasks SET status = ?, report = ?, last_feedback = '',
                                     review_retries = 0
                    WHERE id = ?
                    """,
                    (status, saved_report, task_id),
                )
            else:
                db.execute(
                    """
                    UPDATE tasks SET status = ?, last_feedback = COALESCE(?, last_feedback),
                                     review_retries = 0
                    WHERE id = ?
                    """,
                    (status, feedback, task_id),
                )
            if status in ("review_pending", "done"):
                # The task finished for real: no checkpoint is left over.
                _clear_checkpoint(db, task_id)
            if attempt["late"]:
                _settle_late_attempt(db, task_id, status, attempt["swept"],
                                     ("review_pending", "done"))
            return status

    def complete_review(self, attempt_id, runner, verdict, reason, tree_id, digest,
                        *, cancel_confirmed=False):
        """Record a review verdict bound to the exact artifact that was leased."""
        if not isinstance(cancel_confirmed, bool):
            raise ValueError("cancel_confirmed must be a bool")
        if verdict not in _VERDICTS:
            raise ValueError("verdict must be one of pass, reject, escalate, retry")
        if not isinstance(reason, str):
            raise ValueError("reason must be a string")
        reason = _safe_text(reason)
        with self._transaction() as db:
            now = self._clock()
            attempt = _claimable_attempt(db, attempt_id, runner, "review", now)
            task_id = attempt["task_id"]
            cancelled = bool(attempt["cancel_requested"])
            patch = db.execute(
                """
                SELECT tree_id, digest FROM patches WHERE task_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            if patch is None or patch["tree_id"] != tree_id or patch["digest"] != digest:
                raise ValueError("tree_id and digest must name the reviewed patch")
            verdict_obj = {"verdict": verdict, "reason": reason}
            pin_mismatch = None
            if attempt["arch_mismatch"]:
                pin_mismatch = "arch_mismatch"
            elif attempt["tags_mismatch"]:
                pin_mismatch = "tags_mismatch"
            if pin_mismatch is not None:
                # This review's acceptance ran on a reviewer that does not
                # satisfy the task's pin, so its local result (pass or fail)
                # is inconclusive for the pin: mark the verdict instead of
                # letting a local failure read as a reject.
                verdict_obj["acceptance_inconclusive"] = True
                verdict_obj["acceptance_inconclusive_reason"] = pin_mismatch
            db.execute(
                """
                UPDATE attempts
                SET status = ?, ended = ?, tree_id = ?, digest = ?, verdict = ?
                WHERE id = ?
                """,
                ("cancelled" if cancelled else "done", now, tree_id, digest,
                 json.dumps(verdict_obj), attempt_id),
            )
            feedback = None
            review_retries = 0
            if cancelled:
                status = "cancelled"
            elif verdict == "pass":
                status = "ready"
            elif verdict == "escalate":
                status, feedback = "escalated", reason
            elif verdict == "retry":
                # Consecutive retries of one patch, counted on the task instead
                # of by scanning every historical review attempt: a review that
                # could not produce a verdict is retried twice, and the third
                # one escalates instead of looping forever.
                review_retries = db.execute(
                    "SELECT review_retries FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()["review_retries"] + 1
                if review_retries >= 3:
                    status = "escalated"
                    feedback = f"review unusable {review_retries}x ({attempt['provider']})"
                else:
                    status = "review_pending"
            else:  # reject
                revisions = db.execute(
                    "SELECT revisions FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()["revisions"]
                if revisions == 0:
                    status, feedback = "queued", reason
                    db.execute(
                        "UPDATE tasks SET revisions = revisions + 1, redo = 1 WHERE id = ?", (task_id,)
                    )
                else:
                    status, feedback = "escalated", reason
            if cancelled:
                db.execute(
                    """
                    UPDATE tasks SET status = ?, cancel_confirmed = ?,
                                     last_feedback = COALESCE(?, last_feedback),
                                     review_retries = ?
                    WHERE id = ?
                    """,
                    (status, 1 if cancel_confirmed else 0, feedback, review_retries,
                     task_id),
                )
            else:
                db.execute(
                    """
                    UPDATE tasks SET status = ?, last_feedback = COALESCE(?, last_feedback),
                                     review_retries = ?
                    WHERE id = ?
                    """,
                    (status, feedback, review_retries, task_id),
                )
            if attempt["late"]:
                _settle_late_attempt(db, task_id, status, attempt["swept"], ("ready",))
            return status

    def checkpoint_work(self, attempt_id, runner, *, patch=b"", digest="", tree_id="",
                        report="", reason="", exit_code=None, dropped_files=None,
                        bench_until=None):
        """Keep what an unfinished run produced and put the task back in the queue.

        A rate limit, a timeout or a lost lease all end a run in the middle of
        its work. What it already produced -- a partial patch, the report so far
        -- is stored on the task, and the task returns to the queue so the next
        run continues from it. Deep work is never thrown away, and unfinished
        work is never shown as finished: no ``review_pending``, ``done`` or
        ``rejected``, and ``revisions`` does not move.
        """
        fields = _checkpoint_fields(patch=patch, digest=digest, tree_id=tree_id,
                                    report=report, reason=reason, exit_code=exit_code,
                                    dropped_files=dropped_files)
        with self._transaction() as db:
            now = self._clock()
            bench_until = _bench_until(bench_until, now)
            attempt = _claimable_attempt(db, attempt_id, runner, "worker", now)
            result = _save_checkpoint(db, attempt, attempt_id, runner, now,
                                      bench_until=bench_until, **fields)
            if attempt["late"]:
                _settle_late_attempt(db, attempt["task_id"], result["status"],
                                     attempt["swept"], ())
            return result

    def report_limit(self, attempt_id, runner, until, *, patch=b"", digest="", tree_id="",
                     report="", reason="", exit_code=None, dropped_files=None):
        """Bench the attempt's provider and send its task back to the queue.

        A caller that reports only an ``until`` keeps the old behaviour. A
        runner that also sends what it already produced gets that stored as a
        checkpoint first, so a rate limit costs the task nothing.

        A deadline that is not in the future is refused: benching a provider
        until the past would mark the attempt limited while sending the task
        straight back to a provider nothing holds back.
        """
        until = _finite_number(until, "until")
        if until <= 0:
            raise ValueError("until must be in the future")
        fields = _checkpoint_fields(patch=patch, digest=digest, tree_id=tree_id,
                                    report=report, reason=reason, exit_code=exit_code,
                                    dropped_files=dropped_files)
        checkpointed = bool(fields["patch"] or fields["report"].strip()
                            or fields["reason"].strip()
                            or fields["exit_code"] is not None
                            or fields["dropped_files"] is not None)
        with self._transaction() as db:
            now = self._clock()
            if until <= now:
                raise ValueError("until must be in the future")
            if not checkpointed:
                attempt = _current_attempt(db, attempt_id, runner, now)
                db.execute(
                    """
                    INSERT INTO provider_benches (provider, bench_until) VALUES (?, ?)
                    ON CONFLICT(provider) DO UPDATE
                    SET bench_until = MAX(provider_benches.bench_until, excluded.bench_until)
                    """,
                    (attempt["provider"], until),
                )
                _release_attempt(db, attempt, attempt_id, now, "limited")
                return None
            attempt = _claimable_attempt(db, attempt_id, runner, "worker", now)
            result = _save_checkpoint(db, attempt, attempt_id, runner, now,
                                      bench_until=until, **fields)
            if attempt["late"]:
                _settle_late_attempt(db, attempt["task_id"], result["status"],
                                     attempt["swept"], ())
            return result

    def report_placement_failure(self, attempt_id, runner, reason):
        with self._transaction() as db:
            now = self._clock()
            attempt = _current_attempt(db, attempt_id, runner, now)
            if not isinstance(reason, str):
                raise ValueError("reason must be a string")
            db.execute(
                "INSERT OR REPLACE INTO placement_failures (task_id, runner, reason) VALUES (?, ?, ?)",
                (attempt["task_id"], runner, reason),
            )
            _release_attempt(db, attempt, attempt_id, now, "placement_failed")

    def release_attempt(self, attempt_id, runner):
        with self._transaction() as db:
            now = self._clock()
            attempt = _current_attempt(db, attempt_id, runner, now)
            _release_attempt(db, attempt, attempt_id, now, "released")

    def expire_leases(self):
        with self._transaction() as db:
            now = self._clock()
            affected = db.execute(
                """
                SELECT task_id, COUNT(*) AS expired
                FROM attempts WHERE status = 'launching' AND lease_expires < ?
                GROUP BY task_id ORDER BY task_id
                """,
                (now,),
            ).fetchall()
            if not affected:
                return []
            db.execute(
                """
                UPDATE attempts SET status = 'ambiguous', ended = ?
                WHERE status = 'launching' AND lease_expires < ?
                """,
                (now, now),
            )
            for task_id, expired in affected:
                task = db.execute(
                    """
                    SELECT status, cancel_requested, interruptions
                    FROM tasks WHERE id = ?
                    """,
                    (task_id,),
                ).fetchone()
                interruptions = task["interruptions"] + expired
                status, feedback = task["status"], None
                cancelled_now = False
                if status in ("running", "reviewing"):
                    # A cancel the owner already asked for wins over the retry
                    # count: a second dead runner never revives a cancelled task.
                    if task["cancel_requested"]:
                        status = "cancelled"
                        # Lease expiry cancels without the runner's confirmed result.
                        cancelled_now = True
                    elif interruptions >= 2:
                        status = "escalated"
                        feedback = f"{interruptions} ambiguous attempts"
                    elif status == "reviewing":
                        status = "review_pending"
                    else:
                        status = "queued"
                db.execute(
                    """
                    UPDATE tasks SET interruptions = ?, status = ?,
                                     cancel_confirmed = CASE WHEN ? THEN 0 ELSE cancel_confirmed END,
                                     last_feedback = COALESCE(?, last_feedback)
                    WHERE id = ?
                    """,
                    (interruptions, status, cancelled_now, feedback, task_id),
                )
            return [task_id for task_id, _ in affected]

    def _maybe_expire_leases(self):
        """Reclaim expired leases before a read answers with a stale status.

        Only a lease call sweeps expired leases, so a task whose runner died
        and that nobody asks for again would read as ``running`` (or
        ``reviewing``) for ever. Every read entry point that reports task or
        attempt state -- ``get_task``, ``list_tasks``, ``list_runners``,
        ``cancel`` -- calls this first. The probe is a plain read, so the
        common case -- nothing is expired -- costs no write transaction. It
        must run outside a ``self._transaction()`` block: ``expire_leases``
        writes on a connection of its own.
        """
        with self._transaction(write=False) as db:
            expired = db.execute(
                """
                SELECT 1 FROM attempts
                WHERE status = 'launching' AND lease_expires < ? LIMIT 1
                """,
                (self._clock(),),
            ).fetchone()
        if expired is not None:
            self.expire_leases()

    def resolve_task_id(self, ref, allow_partial=False):
        """Resolve a task ID or short name to its canonical task_id."""
        with self._transaction(write=False) as db:
            return _resolve_task_id(db, ref, allow_partial=allow_partial)

    def get_task(self, task_id):
        self._maybe_expire_leases()
        with self._transaction(write=False) as db:
            now = self._clock()
            task = _task_dict(_find_task(db, task_id, _TASK_FIELDS, allow_partial=True))
            canonical_id = task["id"]
            task["waiting_reason"] = _waiting_reason(
                db, task, now, policy=self._runner_policy,
                self_review=self._self_review)
            task["attempts"] = [
                _attempt_dict(row) for row in db.execute(
                    # Insertion order breaks timestamp ties.
                    "SELECT * FROM attempts WHERE task_id = ? ORDER BY started, rowid",
                    (canonical_id,),
                )
            ]
            return task

    def list_tasks(self):
        self._maybe_expire_leases()
        with self._transaction(write=False) as db:
            now = self._clock()
            tasks = {
                row["id"]: _task_dict(row)
                for row in db.execute(f"SELECT {_TASK_FIELDS} FROM tasks ORDER BY created, id")
            }
            for task in tasks.values():
                task["waiting_reason"] = _waiting_reason(
                    db, task, now, policy=self._runner_policy,
                    self_review=self._self_review)
            for row in db.execute("SELECT * FROM attempts ORDER BY task_id, started, rowid"):
                tasks[row["task_id"]]["attempts"].append(_attempt_dict(row))
            return list(tasks.values())

    def export(self, task_id):
        """The reviewed artifact of a ready task: its patch and the verdict
        that accepted it, bound together."""
        with self._transaction(write=False) as db:
            task = _find_task(db, task_id, "id, project, base_sha, status")
            canonical_id = task["id"]
            if task["status"] != "ready":
                raise ValueError("task is not ready")
            review = None
            for row in db.execute(
                """
                SELECT id, provider, tree_id, digest, verdict, self_review FROM attempts
                WHERE task_id = ? AND kind = 'review' ORDER BY started DESC, rowid DESC
                """,
                (canonical_id,),
            ):
                parsed = _parse_verdict(row["verdict"])
                if parsed is not None and parsed.get("verdict") == "pass":
                    review = (row, parsed)
                    break
            if review is None:
                raise ValueError("task is not ready")
            row, verdict = review
            # The verdict is bound to one artifact: tree_id AND digest together.
            # If that patch row is not stored, there is nothing to export.
            patch = db.execute(
                """
                SELECT attempt_id, tree_id, digest, patch FROM patches
                WHERE task_id = ? AND tree_id = ? AND digest = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (canonical_id, row["tree_id"], row["digest"]),
            ).fetchone()
            if patch is None:
                raise ValueError("the reviewed patch is not stored")
            worker = db.execute(
                "SELECT provider FROM attempts WHERE id = ?", (patch["attempt_id"],)
            ).fetchone()
            return {
                "task_id": task_id,
                "project": task["project"],
                "base_sha": task["base_sha"],
                "tree_id": patch["tree_id"],
                "digest": patch["digest"],
                "patch": patch["patch"],
                "verdict": verdict,
                "self_review": (None if row["self_review"] is None
                                else bool(row["self_review"])),
                "worker_provider": worker["provider"] if worker is not None else None,
                "reviewer_provider": row["provider"],
            }

    def get_patch(self, task_id):
        if not _matches(_NAME, task_id):
            return None
        with self._transaction(write=False) as db:
            # Patches are retained in insertion order even when timestamps tie.
            row = db.execute(
                "SELECT patch FROM patches WHERE task_id = ? ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return row["patch"] if row is not None else None

    def benched(self, provider):
        _validate_name(provider, "provider")
        with self._transaction(write=False) as db:
            return _benched(db, provider, self._clock())

    def active_benches(self):
        """``{provider: bench_until}`` for every bench still in the future.

        ``bench_until`` is a float epoch second, exactly as the runner reported
        it. A bench whose reset time has passed is not listed: it is over, even
        though its row stays behind as history.
        """
        with self._transaction(write=False) as db:
            now = self._clock()
            rows = db.execute(
                """
                SELECT provider, bench_until FROM provider_benches
                WHERE bench_until > ? ORDER BY provider
                """,
                (now,),
            ).fetchall()
            return {row["provider"]: row["bench_until"] for row in rows}

    def pause_runner(self, runner):
        _validate_name(runner, "runner")
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO paused_runners (runner) VALUES (?)", (runner,))

    def resume_runner(self, runner):
        _validate_name(runner, "runner")
        with self._transaction() as db:
            db.execute("DELETE FROM paused_runners WHERE runner = ?", (runner,))

    def list_runners(self):
        """Every runner this queue has ever seen or that was ever paused,
        ordered by name, with its last heartbeat/lease time and the attempt
        it is currently launching (if any)."""
        # A dead runner's lease is not activity: sweep first, so the entry
        # never names an attempt whose lease already ran out (#34).
        self._maybe_expire_leases()
        with self._transaction(write=False) as db:
            now = self._clock()
            meta = {}
            for row in db.execute(
                """
                SELECT runner, last_seen, projects, projects_since, arch, tags, opt_in_tags,
                       providers, roles, health, health_ts,
                       mem_available_mb, mem_total_mb, load1, cpu_count
                FROM runners
                """
            ):
                meta[row["runner"]] = row
            paused = {row["runner"] for row in db.execute("SELECT runner FROM paused_runners")}
            runners = []
            for name in sorted(set(meta) | paused):
                row = meta.get(name)
                last_seen = row["last_seen"] if row is not None else None
                active_rows = db.execute(
                    """
                    SELECT id, task_id, kind, provider, model, started FROM attempts
                    WHERE runner = ? AND status = 'launching' AND lease_expires >= ?
                    ORDER BY started DESC, rowid DESC
                    """,
                    (name, now),
                ).fetchall()
                attempt = active_rows[0] if active_rows else None
                entry = {
                    "runner": name,
                    "last_seen": last_seen,
                    "online": bool(last_seen is not None and (now - last_seen) <= _ONLINE_WINDOW),
                    "paused": name in paused,
                    "attempt_id": attempt["id"] if attempt is not None else None,
                    "task_id": attempt["task_id"] if attempt is not None else None,
                    "active_attempts": [
                        {
                            "attempt_id": active["id"],
                            "task_id": active["task_id"],
                            "kind": active["kind"],
                            "provider": active["provider"],
                            "model": active["model"],
                            "started": active["started"],
                        }
                        for active in active_rows
                    ],
                    "projects": _parse_projects(row["projects"]) if row is not None else None,
                    "arch": row["arch"] if row is not None else None,
                    "tags": _parse_list(row["tags"]) if row is not None else None,
                    "opt_in_tags": _parse_list(row["opt_in_tags"]) if row is not None else None,
                    "providers": _parse_list(row["providers"]) if row is not None else None,
                    "roles": _parse_list(row["roles"]) if row is not None else None,
                    "health": _parse_dict(row["health"]) if row is not None else None,
                    "health_ts": row["health_ts"] if row is not None else None,
                }
                # Machine load and project advertisement timestamps are optional.
                if row is not None:
                    if row["projects_since"] is not None:
                        parsed_since = _parse_dict(row["projects_since"])
                        if isinstance(parsed_since, dict):
                            entry["projects_since"] = parsed_since
                    for key in ("mem_available_mb", "mem_total_mb", "load1", "cpu_count"):
                        if row[key] is not None:
                            entry[key] = row[key]
                runners.append(entry)
            return runners

    def cancel(self, task_id):
        """Cancel a task that is not yet final.

        An ``applied`` task is final -- its patch is already in the repository
        -- so cancelling it is refused, exactly as ``requeue`` and ``rereview``
        refuse it. Otherwise a cancelled applied task would be a task
        ``requeue`` accepts, and the applied work would run a second time.
        """
        # A task whose runner is gone is not really running: sweep first so
        # the cancel is confirmed now instead of waiting for a dead lease.
        self._maybe_expire_leases()
        with self._transaction() as db:
            row = _find_task(db, task_id, "id, status")
            canonical_id, status = row["id"], row["status"]
            if status == "applied":
                raise ValueError(f"cannot cancel an {status} task")
            if status in ("running", "reviewing"):
                db.execute("UPDATE tasks SET cancel_requested = 1 WHERE id = ?", (canonical_id,))
            elif status != "cancelled":
                # Nothing is running, so nothing can contradict the cancel:
                # it is confirmed immediately.
                db.execute(
                    "UPDATE tasks SET status = 'cancelled', cancel_confirmed = 1 WHERE id = ?",
                    (canonical_id,),
                )

    def mark_applied(self, task_id):
        """Close a ready task as ``applied``: its patch landed in the repo.

        Idempotent by design -- a task already ``applied`` is left untouched,
        so a retried notify (the cockpit, then ``queue_apply``) never fails.
        Only a ``ready`` task may become ``applied``: nothing else has a
        reviewed patch to apply, and an applied task is final (``requeue`` and
        ``rereview`` both refuse it).
        """
        with self._transaction() as db:
            row = _find_task(db, task_id, "id, status")
            canonical_id, status = row["id"], row["status"]
            if status == "applied":
                return
            if status != "ready":
                raise ValueError(f"cannot mark a {status} task as applied")
            db.execute(
                """
                UPDATE tasks SET status = 'applied', cancel_requested = 0,
                                 cancel_confirmed = 1
                WHERE id = ?
                """,
                (canonical_id,),
            )

    def requeue(self, task_id):
        """Send a task back to the queue for a fresh worker run.

        Valid from escalated, rejected or cancelled -- never from ``applied``,
        whose patch is already in the repository. The retry counters are
        cleared with the interruption state, so a requeued task is not stuck
        behind an old "review unusable 3x" count: the next review gets its own
        three attempts. The worker starts from a clean tree: no earlier patch
        is handed over, though all of them stay stored.

        A task that is merely stuck behind placement failures can be requeued
        as it stands, whatever its status: clearing those failures is exactly
        what it needs (#23). Requeue is refused when clearing them would change
        nothing -- a task whose only eligible runner is reserved as its sole
        critic keeps waiting instead of silently losing its turn.
        """
        with self._transaction() as db:
            now = self._clock()
            task = _task_dict(_find_task(db, task_id, _TASK_FIELDS))
            canonical_id, status, project, created = (
                task["id"], task["status"], task["project"], task["created"]
            )
            if _was_project_deleted(db, project, task_created=created):
                raise ValueError(f"cannot requeue task for deleted project {project}")
            if status not in ("escalated", "rejected", "cancelled"):
                if not _placement_blocked(db, task, now, self._runner_policy,
                                          self._self_review):
                    raise ValueError(f"cannot requeue a {status} task")
                # Only the placement failures hold this task back, and its
                # status is already the one it must come back to.
                db.execute("DELETE FROM placement_failures WHERE task_id = ?", (canonical_id,))
                return
            db.execute(
                """
                UPDATE tasks SET status = 'queued', interruptions = 0, cancel_requested = 0,
                                 cancel_confirmed = 0, review_retries = 0, redo = 0,
                                 report = ''
                WHERE id = ?
                """,
                (canonical_id,),
            )
            db.execute("DELETE FROM placement_failures WHERE task_id = ?", (canonical_id,))

    def rereview(self, task_id):
        """Send a task back for REVIEW ONLY: the stored patch is reviewed again
        as it is, and no worker is asked to write the change a second time.

        Valid from escalated, rejected or ready when a patch is stored --
        never from ``applied``, which is final. The
        task flips to review_pending with a fresh retry count and no leftover
        feedback, so the next lease is a review of the existing patch. Every
        stored patch and every prior attempt stays for audit; nothing is
        deleted and the patch bytes are never rewritten.
        """
        with self._transaction() as db:
            row = _find_task(db, task_id, "id, status, project, created")
            canonical_id, status, project, created = (
                row["id"], row["status"], row["project"], row["created"]
            )
            if _was_project_deleted(db, project, task_created=created):
                raise ValueError(f"cannot re-review task for deleted project {project}")
            if status not in ("escalated", "rejected", "ready"):
                raise ValueError(f"cannot re-review a {status} task")
            stored = db.execute(
                "SELECT 1 FROM patches WHERE task_id = ? LIMIT 1", (canonical_id,)
            ).fetchone()
            if stored is None:
                raise ValueError("cannot re-review a task with no stored patch")
            db.execute(
                """
                UPDATE tasks SET status = 'review_pending', review_retries = 0,
                                 last_feedback = '', cancel_requested = 0
                WHERE id = ?
                """,
                (canonical_id,),
            )
            db.execute("DELETE FROM placement_failures WHERE task_id = ?", (canonical_id,))

    def set_priority(self, task_id, priority):
        with self._transaction() as db:
            canonical_id = _find_task(db, task_id, "id")["id"]
            priority = _encode_priority(priority)
            db.execute("UPDATE tasks SET priority = ? WHERE id = ?", (priority, canonical_id))

    def update_queued_ai(self, project, ai):
        """Merge ``ai`` role updates into waiting (``queued``) tasks for ``project``.

        ``project`` must be a non-empty project name (never empty/None so a
        missing project can never accidentally overwrite other projects). Only
        the roles present in ``ai`` (e.g. ``worker`` and/or ``critic``) are
        updated; untouched roles already stored on a task are preserved.
        Running, reviewing, and finished tasks are never touched.
        Returns the number of tasks updated.
        """
        if not isinstance(project, str) or not project.strip():
            raise ValueError("project must be a non-empty string")
        project = project.strip()
        if not isinstance(ai, dict) or not ai:
            raise ValueError("ai must be a non-empty object")
        patch = _validate_ai(ai)
        if patch is None:
            raise ValueError("ai must set a provider for at least one role")
        with self._transaction() as db:
            rows = db.execute(
                "SELECT id, ai FROM tasks WHERE status = 'queued' AND project = ?",
                (project,),
            ).fetchall()
            updated = 0
            for row in rows:
                existing = _parse_dict(row["ai"]) if row["ai"] else {}
                merged = dict(existing) if isinstance(existing, dict) else {}
                merged.update(patch)
                db.execute(
                    "UPDATE tasks SET ai = ? WHERE id = ? AND status = 'queued'",
                    (json.dumps(merged), row["id"]),
                )
                updated += 1
            return updated
