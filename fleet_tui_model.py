#!/usr/bin/env python3
"""Pure data model behind ``fleet tui``.

Stdlib only, and side-effect free except for ``read_live_log_tail``, which
only reads attempt logs.  The TUI layer renders whatever these functions
return: provider brand styles (nerd-font icon, the single-cell badge glyph
and the short coloured text tag that replaces it when there is room), state
dots/words, the human words of a machine's state line, the cpu/mem bars of a
machine, the last finished tasks, project lists, state filters, the graph
state (machines, provider slots, directed arrows numbered like the visible
task list), arrow animation frames and a live log tail reader -- plus the
chat's Markdown helpers (``is_markdown``, ``stabilize_markdown``), which decide
whether a reply is a document to paint and close the blocks a half-arrived
reply left open.
"""

import json
import os
import re
import time
from pathlib import Path

STATE_FILTERS = (
    "all",
    "active",
    "running",
    "reviewing",
    "review_pending",
    "queued",
    "ready",
    "escalated",
    "rejected",
    "failed",
    "applied",
    "cancelled",
)

# Every state that counts as active: the ``running`` tab, the per-project
# badge and ``filter_tasks`` read this one set, so a state can never be active
# in one place and idle in another. ``fleet_tui.ACTIVE_FILTER_STATES`` is an
# alias of it, not a second copy. A task the fleet has stopped working on --
# escalated, rejected, failed, applied, cancelled -- is never here: it finished
# and belongs to the ``recent``/``all`` tabs and to its own status filter.
ACTIVE_STATES = frozenset({"queued", "running", "reviewing", "review_pending"})

# The three visible filter tabs, in the order ``f`` cycles them. ``active``
# is the old internal name of the first one: it still reads as ``running``,
# so an existing caller (or a remembered setting) keeps working unchanged.
STATE_TABS = ("running", "recent", "all")
STATE_FILTER_ALIASES = {"active": "running"}

# ``status:<name>`` filters by one exact status: the ``running`` tab means the
# active states (``ACTIVE_STATES``), so this is the way to ask for a bare
# ``status == running`` row.
STATUS_FILTER_PREFIX = "status:"


def exact_status_filter(value):
    """The exact status a ``status:<name>`` filter selects, or None."""
    text = str(value or "").strip().lower()
    if text.startswith(STATUS_FILTER_PREFIX):
        return text[len(STATUS_FILTER_PREFIX):] or None
    return None


def normalize_state_filter(value):
    """The canonical filter name for a tab: ``active`` -> ``running``.

    A blank value means ``all``. Every other name (a single status such as
    ``ready``) is passed through lowercased and unchanged.
    """
    name = str(value or "").strip().lower()
    return STATE_FILTER_ALIASES.get(name, name) or "all"


# ``all`` labels the "every project" tab and is therefore reserved: a real
# project with that name is labelled ``all (project)`` instead, so the two
# tabs never render identically and each one filters to its own rows.
ALL_PROJECT = "all"
ALL_PROJECT_LABEL = "all (project)"

# Tasks that count as "finished" for the TUI's last-finished list:
# applied/cancelled/dropped/rejected, ready/done, and escalated, which waits
# for a person (never active states).
FINISHED_STATES = frozenset(
    {"applied", "cancelled", "dropped", "rejected", "ready", "done", "escalated"}
)

COUNTED_STATUSES = (
    "queued",
    "running",
    "review_pending",
    "reviewing",
    "ready",
    "escalated",
    "rejected",
    "applied",
    "cancelled",
)

# provider alias -> (brand, label, color, nerd font icon, ascii fallback,
#                    badge glyph, ascii badge, tag)
_PROVIDER_STYLES = {
    "claude": ("anthropic", "Claude", "#d97757", "\uf0e7", "[C]", "\u2733", "C", "claude"),
    "anthropic": ("anthropic", "Claude", "#d97757", "\uf0e7", "[C]", "\u2733", "C", "claude"),
    "vibe": ("mistral", "Mistral", "#ff7000", "\uf06d", "[M]", "\u25c6", "M", "vibe"),
    "mistral": ("mistral", "Mistral", "#ff7000", "\uf06d", "[M]", "\u25c6", "M", "vibe"),
    "antigravity": ("gemini", "Gemini", "#4285f4", "\uf005", "[G]", "\u2726", "G", "gemini"),
    "agy": ("gemini", "Gemini", "#4285f4", "\uf005", "[G]", "\u2726", "G", "gemini"),
    "gemini": ("gemini", "Gemini", "#4285f4", "\uf005", "[G]", "\u2726", "G", "gemini"),
}

_OTHER_STYLE = ("other", "unknown", "#94a3b8", "\u25cf", "[?]", "?", "?", None)

# State -> coloured dot (the word appears once, in DETAILS only):
# green ok, yellow in progress, red needs-you, grey done/idle.
STATE_DOTS = {
    "running": "\u25cf",
    "ready": "\u25cf",
    "reviewing": "\u25d0",
    "review_pending": "\u25d0",
    "queued": "\u25d0",
    "escalated": "!",
    "rejected": "!",
    "cancelled": "\u25cb",
    "applied": "\u25cb",
    "dropped": "\u25cb",
    "done": "\u25cb",
    "idle": "\u25cb",
}
STATE_DOTS_ASCII = {
    "running": "*",
    "ready": "*",
    "reviewing": "%",
    "review_pending": "%",
    "queued": "%",
    "escalated": "!",
    "rejected": "!",
    "cancelled": "o",
    "applied": "o",
    "dropped": "o",
    "done": "o",
    "idle": "o",
}

# State -> the one short word shown next to the dot / in the task list.
# "paused" is a machine state (a paused box shows the word in its title):
# it is a word, never a new glyph.
STATE_WORDS = {
    "running": "writing",
    "reviewing": "reviewing",
    "review_pending": "pending",
    "queued": "queued",
    "ready": "ready",
    "escalated": "escalated",
    "rejected": "rejected",
    "cancelled": "cancelled",
    "applied": "applied",
    "dropped": "dropped",
    "done": "done",
    "paused": "paused",
}

# Runner metric keys copied onto machine boxes (all optional).
METRIC_KEYS = (
    "load1",
    "cpu_count",
    "mem_available_mb",
    "mem_total_mb",
    "disk_used_mb",
    "disk_total_mb",
)

# Arrow animation tracks.
_REVIEW_TRACK = ["·", "·", "·", "·", "·", "▸"]
_REVIEW_TRACK_ASCII = [".", ".", ".", ".", ".", ">"]
_REVIEW_DOT = "●"
_REVIEW_DOT_ASCII = "o"
_WRITE_PULSES = ["◉", "◎", "●", "○"]
_WRITE_PULSES_ASCII = ["*", "o", "O", "."]
_WRITE_HEAD = "──►"
_WRITE_HEAD_ASCII = "-->"
_STATIC_HEAD = "────►"
_STATIC_HEAD_ASCII = "---->"

_LOG_SUFFIXES = (".log", ".txt", ".out")
_PREFERRED_LOGS = ("output.log", "stderr.log", "stdout.log", "worker.log", "review.log")
_DEFAULT_HOMES = ("~/.fleet-runner", "~/.fleet")


def provider_info(provider, ascii_only=False):
    """Brand style for a provider name.

    Returns ``{"brand", "label", "color", "icon", "badge", "tag"}``:
    ``icon`` is the nerd-font glyph, ``badge`` the single-cell glyph badge
    (``◆`` mistral, ``✦`` gemini, ``✳`` claude, ``?`` unknown) used when no
    image logo is rendered, and ``tag`` the short coloured text tag
    (``vibe``/``gemini``/``claude``, or the raw provider lowercased and
    clipped to 6 chars when unknown) that replaces the bare glyph whenever
    there is room for it.  With ``ascii_only`` both glyphs are ASCII.
    """
    key = str(provider or "").strip().lower()
    style = _PROVIDER_STYLES.get(key)
    if style is None:
        brand, _, color, icon, fallback, badge, ascii_badge, tag = _OTHER_STYLE
        label = str(provider or "unknown")
        if tag is None:
            tag = (key[:6] or "?") if key else "?"
    else:
        brand, label, color, icon, fallback, badge, ascii_badge, tag = style
    return {
        "brand": brand,
        "label": label,
        "color": color,
        "icon": fallback if ascii_only else icon,
        "badge": ascii_badge if ascii_only else badge,
        "tag": tag,
    }


def machine_state_words(machine, slot=None):
    """The human words of a machine's DETAILS ``state`` line.

    ``["offline"]`` when the machine is offline; otherwise ``online`` plus
    ``healthy``/``degraded`` (from ``health_ok``), then ``paused`` when
    paused, else the busy word (``writing``/``reviewing``) of a live slot,
    else ``idle``.  ``slot`` picks one provider slot's role; without it the
    first live slot of the machine is used.
    """
    machine = machine or {}
    if not machine.get("online"):
        return ["offline"]
    words = ["online", "healthy" if machine.get("health_ok") else "degraded"]
    if machine.get("paused"):
        words.append("paused")
        return words
    role = None
    if slot is not None:
        role = (slot or {}).get("role")
    else:
        for candidate in machine.get("slots") or []:
            candidate_role = (candidate or {}).get("role")
            if candidate_role and candidate_role != "idle":
                role = candidate_role
                break
    if role == "worker":
        words.append("writing")
    elif role == "review":
        words.append("reviewing")
    else:
        words.append("idle")
    return words


def last_finished(summaries, limit=5):
    """The last ``limit`` finished task summaries, newest first.

    "Finished" means the status is in ``FINISHED_STATES`` (``applied``,
    ``cancelled``, ``dropped``, ``rejected``, ``escalated``, and
    ``ready``/``done`` which are never active).  Newest first by the task's state age (``age_s``); tasks
    without an age sort last.
    """
    finished = [
        summary
        for summary in (summaries or [])
        if str((summary or {}).get("status")) in FINISHED_STATES
    ]

    def age_key(summary):
        try:
            age = float((summary or {}).get("age_s"))
        except (TypeError, ValueError):
            return (1, 0.0)
        if age != age or age in (float("inf"), float("-inf")):
            return (1, 0.0)
        return (0, age)

    finished.sort(key=age_key)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 5
    return finished[: max(0, limit)]


def state_dot(status, ascii_only=False):
    """The coloured state dot for a status (``?`` when unknown)."""
    status = str(status or "?")
    dots = STATE_DOTS_ASCII if ascii_only else STATE_DOTS
    return dots.get(status, "?")


def state_word(status, task_id=None, applied_ids=None):
    """The one short state word (``writing``, ``reviewing``, ...).

    A ``cancelled`` task whose id is in ``applied_ids`` (the applied ledger
    read from ``~/.cache/fleet-queue/applied.json``) reads ``done``: its
    patch was applied and only then cancelled in the queue.
    """
    status = str(status or "?")
    if status == "cancelled" and task_id is not None and applied_ids:
        try:
            if str(task_id) in applied_ids:
                return "done"
        except TypeError:
            pass
    return STATE_WORDS.get(status, status)


# The applied ledger written by ``queue_apply.apply`` on every successful
# apply; tests override the path with this env var.
APPLIED_LEDGER_ENV = "FLEET_QUEUE_APPLIED_LEDGER"
APPLIED_LEDGER_DEFAULT = "~/.cache/fleet-queue/applied.json"


def applied_ledger_path():
    """The applied-ledger file: ``$FLEET_QUEUE_APPLIED_LEDGER`` or the default."""
    override = os.environ.get(APPLIED_LEDGER_ENV)
    if override and str(override).strip():
        return os.path.expanduser(str(override))
    return os.path.expanduser(APPLIED_LEDGER_DEFAULT)


def read_applied_ids(path=None):
    """The set of task ids recorded in the applied ledger (never raises).

    A missing or corrupt ledger is simply empty: it must never break the
    view.  Read once per refresh, off the UI thread (same rules as the
    detail lines).
    """
    if path is None:
        path = applied_ledger_path()
    try:
        with open(os.path.expanduser(str(path)), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    applied = data.get("applied")
    if not isinstance(applied, dict):
        return set()
    return {str(task_id) for task_id in applied.keys()}


def split_urls(text):
    """The repository urls one pasted block names, in order, deduped.

    The new-project field takes one or more GitHub urls separated by newlines,
    commas or spaces (a roster copied out of a browser), and this is the one
    place that splits them. Empty text names no url at all: a local project.
    """
    urls = []
    for chunk in re.split(r"[,\s]+", str(text or "")):
        if chunk and chunk not in urls:
            urls.append(chunk)
    return urls


def merge_projects(queue_projects, cockpit_projects=None):
    """The queue's project registry with the cockpit's own records folded in.

    The queue names a project (or, in a multi-repo project, one of its
    repositories); the cockpit's record adds the ``repos`` list, which is what
    keeps such a project on one sidebar line. A project only the queue knows is
    kept exactly as it is, and the queue's order is preserved.
    """
    merged = {}
    order = []
    for entry in list(queue_projects or []) + list(cockpit_projects or []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if not name:
            continue
        if name not in merged:
            merged[name] = dict(entry)
            order.append(name)
        else:
            merged[name].update(entry)
    return [merged[name] for name in order]


def project_groups(registered_projects=None):
    """``{repo name: project name}`` from the cockpit's project list.

    A project that holds more than one repository registers each of them on the
    queue under its own name, so a task and a runner name the repository. The
    project's ``repos`` list is that grouping, and it is what keeps the sidebar
    at one line per project: every repository of ``p4lang`` folds into the
    ``p4lang`` row. A project without one is its own repository, so a
    single-repo project maps to itself and nothing changes.
    """
    groups = {}
    for project in registered_projects or []:
        if not isinstance(project, dict):
            continue
        name = str(project.get("name") or "")
        if not name:
            continue
        groups[name] = name
        repos = project.get("repos")
        for repo in repos if isinstance(repos, list) else ():
            repo_name = repo.get("name") if isinstance(repo, dict) else repo
            if repo_name:
                groups[str(repo_name)] = name
    return groups


def group_project(name, groups=None):
    """The project a task's or runner's project name belongs to.

    A repository of a multi-repo project answers with that project's name;
    anything else, and every project when no grouping was supplied, answers
    itself.
    """
    name = str(name or "")
    return (groups or {}).get(name, name)


def _deleted_project_timestamps(deletions):
    """``{name: latest_deleted_epoch_or_None}`` from deletion tombstones."""
    deleted = {}
    for entry in deletions or ():
        if not isinstance(entry, dict):
            continue
        ts = _epoch(entry.get("created"))
        candidates = []
        pname = entry.get("project")
        if isinstance(pname, str) and pname:
            candidates.append(pname)
        repos = entry.get("repo_names")
        if isinstance(repos, list):
            for rname in repos:
                if isinstance(rname, str) and rname:
                    candidates.append(rname)
        for cname in candidates:
            if cname not in deleted:
                deleted[cname] = ts
            elif ts is None:
                deleted[cname] = None
            elif deleted[cname] is not None and ts > deleted[cname]:
                deleted[cname] = ts
    return deleted


def _latest_deletion_ts(deleted, *names):
    """``(is_deleted, latest_ts_or_None)`` across ``names``."""
    found = False
    best = None
    for name in names:
        if not name or name not in deleted:
            continue
        found = True
        ts = deleted[name]
        if ts is None:
            return True, None
        if best is None or ts > best:
            best = ts
    return found, best


def extract_projects(tasks, runners, registered_projects=None, deletions=None):
    """``["all"]`` plus every unique project, case-insensitively sorted.

    ``all`` is reserved for the "every project" tab, so a real project with
    that name is labelled ``all (project)`` (see ``project_label``): the two
    tabs stay different and each one filters to the right rows. A repository of
    a multi-repo project is folded into its project (``project_groups``), so
    the sidebar keeps exactly one line per project.

    Projects recorded in ``deletions`` stay hidden when they only appear in
    historical tasks (``created <= deletion.created``) or stale runner lists,
    unless they are currently present in ``registered_projects`` (for instance
    when recreated with the same name later).
    """
    groups = project_groups(registered_projects)
    deleted = _deleted_project_timestamps(deletions)
    registered_names = set()
    names = set()
    for project in registered_projects or []:
        name = project.get("name") if isinstance(project, dict) else project
        if name:
            # the queue lists a multi-repo project once per repository: the
            # grouping folds those names back into the project's one row
            grouped = group_project(name, groups)
            registered_names.add(grouped)
            names.add(grouped)
    for task in tasks or []:
        raw_name = (task or {}).get("project")
        if not raw_name:
            continue
        grouped = group_project(raw_name, groups)
        if grouped in registered_names:
            names.add(grouped)
            continue
        if deleted:
            is_del, del_ts = _latest_deletion_ts(deleted, raw_name, grouped)
            if is_del:
                task_ts = _epoch((task or {}).get("created"))
                if del_ts is None or task_ts is None or task_ts <= del_ts:
                    continue
        names.add(grouped)
    for runner in runners or []:
        projects = (runner or {}).get("projects") or {}
        projects_since = (runner or {}).get("projects_since") or {}
        if not isinstance(projects_since, dict):
            projects_since = {}
        for raw_name in projects:
            if not raw_name:
                continue
            grouped = group_project(raw_name, groups)
            if grouped in registered_names:
                names.add(grouped)
                continue
            if deleted:
                is_del, del_ts = _latest_deletion_ts(deleted, raw_name, grouped)
                if is_del:
                    since_ts = _epoch(projects_since.get(raw_name))
                    if del_ts is None or since_ts is None or since_ts <= del_ts:
                        continue
            names.add(grouped)
    return [ALL_PROJECT] + [
        project_label(name) for name in sorted(names, key=str.lower)
    ]


def project_label(name):
    """The sidebar tab label of a real project name.

    ``all`` belongs to the "every project" tab, so a project actually named
    ``all`` shows as ``all (project)`` -- deterministic, and no new glyph.
    """
    name = str(name or "")
    return ALL_PROJECT_LABEL if name == ALL_PROJECT else name


def project_name(label):
    """The project name a tab label stands for: ``all (project)`` -> ``all``."""
    return ALL_PROJECT if str(label or "") == ALL_PROJECT_LABEL else str(label or "")


def project_filter(label):
    """The project a tab label filters on; ``None`` means every project.

    The reserved ``all`` tab is the only label that means "every project";
    a real project named ``all`` reaches this function as
    ``ALL_PROJECT_LABEL`` and filters on its own name.
    """
    label = str(label or "")
    if label == ALL_PROJECT_LABEL:
        return ALL_PROJECT
    if label == ALL_PROJECT:
        return None
    return label or None


def filter_tasks(tasks, project="all", state_filter="all", groups=None):
    """Tasks visible on one project tab under one state filter.

    ``running`` (and its old name ``active``) means the active states from
    ``ACTIVE_STATES`` -- queued/running/reviewing/review_pending, never a task
    the fleet stopped working on (escalated, rejected, failed, applied,
    cancelled) -- ``all`` means everything, ``status:<name>`` matches one
    exact status (the way to ask for a bare ``running`` row), and any other
    name filters by exact status too. ``groups`` (``project_groups``) folds a
    multi-repo project's repositories into their project, so that one row keeps
    every task of every repository it holds.
    """
    name = project_filter(project)
    state_filter = normalize_state_filter(state_filter) if state_filter else "all"
    exact = exact_status_filter(state_filter)
    visible = []
    for task in tasks or []:
        task = task or {}
        if name is not None and group_project(task.get("project"), groups) != name:
            continue
        status = task.get("status")
        if exact is not None:
            if status != exact:
                continue
        elif state_filter != "all":
            if state_filter == "running":
                if status not in ACTIVE_STATES:
                    continue
            elif status != state_filter:
                continue
        visible.append(task)
    return visible


def build_graph_state(tasks, runners, projects=None, project="all",
                      state_filter="all", now=None, applied_ids=None,
                      deletions=None):
    """Normalized graph state for the TUI.

    Returns projects (tabs), active project/state filter, per-status counts
    for the active project, runner machines with provider slots, directed
    arrows for the visible tasks, normalized task summaries and ``now``.
    ``applied_ids`` (the applied-ledger ids) stamps each summary with
    ``applied`` so a cancelled-but-applied task can be labelled ``done``.
    """
    now = time.time() if now is None else float(now)
    tasks = list(tasks or [])
    runners = list(runners or [])
    project_names = extract_projects(tasks, runners, projects, deletions=deletions)
    groups = project_groups(projects)

    wanted = project_filter(project)
    project_tasks = [
        task for task in tasks
        if wanted is None or group_project((task or {}).get("project"), groups) == wanted
    ]
    counts = {status: 0 for status in COUNTED_STATUSES}
    for task in project_tasks:
        status = (task or {}).get("status")
        if status is None:
            continue
        counts[status] = counts.get(status, 0) + 1

    visible = filter_tasks(tasks, project=project, state_filter=state_filter,
                           groups=groups)
    summaries = [_task_summary(task, now, applied_ids) for task in visible]
    for index, summary in enumerate(summaries):
        # 1-based number in the visible list; arrows carry it as their badge so
        # the DETAILS ``#N`` always matches the arrow label.
        summary["number"] = index + 1
    machines = _machines(runners, project_tasks, now)
    # The exact slot each live attempt occupies, by (task, role): on a pooled
    # runner that id carries the attempt suffix, so an arrow names its own
    # row instead of the bare ``runner:provider`` that no slot carries.
    live_agents = {
        (entry.get("task_id"), entry.get("role")): agent_id
        for entry, agent_id, _label in _live_slots(project_tasks, now)
    }
    arrows = []
    for summary in summaries:
        edge = _arrow(summary, live_agents)
        if edge:
            edge["number"] = summary["number"]
            edge["label"] = _short_label(summary.get("id"), summary["number"])
            arrows.append(edge)

    return {
        "projects": project_names,
        "active_project": project,
        "state_filter": state_filter,
        "counts": counts,
        "machines": machines,
        "arrows": arrows,
        "tasks": summaries,
        "now": now,
    }


def animate_arrow_text(arrow, frame, ascii_only=False):
    """One animation frame of an arrow edge as a single display string."""
    arrow = arrow or {}
    frame = int(frame or 0)
    task_id = str(arrow.get("task_id") or "?")
    writer = str(arrow.get("writer_provider") or "?")
    reviewer = str(arrow.get("reviewer_provider") or arrow.get("to_agent") or "?")
    kind = arrow.get("kind")

    if kind == "reviewing":
        if ascii_only:
            track = list(_REVIEW_TRACK_ASCII)
            track[frame % 6] = _REVIEW_DOT_ASCII
            cells = "".join(track)
        else:
            track = list(_REVIEW_TRACK)
            track[frame % 6] = _REVIEW_DOT
            cells = " ".join(track)
        return "%s %s->%s %s" % (task_id, writer, reviewer, cells)
    if kind == "writing":
        to = str(arrow.get("to_agent") or "queue")
        if ascii_only:
            pulse, head = _WRITE_PULSES_ASCII[frame % 4], _WRITE_HEAD_ASCII
        else:
            pulse, head = _WRITE_PULSES[frame % 4], _WRITE_HEAD
        return "%s %s->%s %s%s" % (task_id, writer, to, pulse, head)
    head = _STATIC_HEAD_ASCII if ascii_only else _STATIC_HEAD
    return "%s %s->%s %s" % (task_id, writer, reviewer, head)


def read_live_log_tail(task_id, attempt_id=None, home_dirs=None, max_lines=40):
    """Last ``max_lines`` lines of an attempt's live log, ``[]`` when none.

    Searches ``<home>/attempts/<attempt_id>/`` in each candidate runner home
    for ``.log``/``.txt``/``.out`` files, preferring the well-known log names.
    ``attempt_id`` may never escape the ``attempts`` directory: path
    separators and ``..`` are rejected.  ``task_id`` is accepted for log
    correlation by callers.
    """
    if not attempt_id:
        return []
    attempt_id = str(attempt_id)
    if (attempt_id in (".", "..")
            or "/" in attempt_id
            or "\\" in attempt_id
            or ".." in attempt_id
            or attempt_id != attempt_id.strip()):
        raise ValueError("invalid attempt_id: %r" % (attempt_id,))
    try:
        max_lines = int(max_lines)
    except (TypeError, ValueError):
        max_lines = 40
    if max_lines <= 0:
        return []
    homes = _DEFAULT_HOMES if home_dirs is None else home_dirs
    for home in homes:
        attempt_dir = Path(os.path.expanduser(str(home))) / "attempts" / attempt_id
        try:
            if not attempt_dir.is_dir():
                continue
            log_path = _pick_log(attempt_dir)
            if log_path is None:
                continue
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        return text.splitlines()[-max_lines:]
    return []


def _pick_log(attempt_dir):
    for name in _PREFERRED_LOGS:
        candidate = attempt_dir / name
        if candidate.is_file():
            return candidate
    matches = sorted(
        path for path in attempt_dir.iterdir()
        if path.is_file() and path.suffix.lower() in _LOG_SUFFIXES
    )
    return matches[0] if matches else None


def _latest_attempt(attempts, kind=None):
    candidates = [
        attempt for attempt in attempts
        if kind is None or (attempt or {}).get("kind") == kind
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda attempt: float(attempt.get("started") or 0.0))


def _duration_s(attempt, now):
    if not attempt or attempt.get("started") is None:
        return None
    started = float(attempt["started"])
    ended = attempt.get("ended")
    end = float(ended) if ended else now
    return max(0.0, end - started)


def _epoch(value):
    """A set epoch-seconds value, or None (missing/zero values are skipped)."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value else None


def _state_since(task, attempts):
    """When the task's current state began (epoch seconds), or None.

    Preference order: the last attempt's ``ended`` (when set), the last
    attempt's ``started``, the task's ``last_activity``, the task's
    ``created``.  Missing/zero values are skipped.
    """
    attempt = _latest_attempt(attempts)
    if attempt:
        for key in ("ended", "started"):
            value = _epoch(attempt.get(key))
            if value is not None:
                return value
    for key in ("last_activity", "created"):
        value = _epoch((task or {}).get(key))
        if value is not None:
            return value
    return None


def _attempt_tokens(attempts):
    """The tokens the task's attempts recorded, or ``None`` when none did.

    The queue records no token count per attempt yet: a runner that reports
    one (``tokens`` on the attempt row) is summed here.  ``None`` keeps
    "unknown" distinct from "no tokens spent" (``0``), so the TUI can show a
    dash for the legacy tasks instead of a fake zero.
    """
    total = None
    for attempt in attempts or []:
        value = _number((attempt or {}).get("tokens"))
        if value is None or value < 0:
            continue
        total = (total or 0.0) + value
    return None if total is None else int(total)


def _task_folder_field(task, attempts, key):
    """A task's own ``workdir`` / ``repo``: the task payload first, then the
    latest attempt that recorded one.

    The queue names a task's checkout two ways -- an explicit ``workdir`` /
    ``repo`` on the task, or the same field on the attempt that ran it.  Either
    has to reach the TUI *before* it falls back to the registered project's
    path, or a task working in a worktree (or in an unregistered repo) shows
    ``-`` or the wrong folder.
    """
    candidates = [(task or {}).get(key)]
    candidates.extend(
        (attempt or {}).get(key) for attempt in reversed(list(attempts or []))
    )
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _task_summary(task, now, applied_ids=None):
    task = task or {}
    attempts = list(task.get("attempts") or [])
    worker = _latest_attempt(attempts, "worker")
    review = _latest_attempt(attempts, "review")
    verdict = (review or {}).get("verdict")
    verdict = verdict if isinstance(verdict, dict) else {}
    state_since = _state_since(task, attempts)
    task_id = task.get("id")
    applied = bool(
        applied_ids is not None and task_id is not None and str(task_id) in applied_ids
    )
    return {
        "id": task_id,
        "applied": applied,
        "project": task.get("project"),
        # The task's own checkout, when the queue recorded one: the work
        # folder resolves from here before any project map is consulted.
        "workdir": _task_folder_field(task, attempts, "workdir"),
        "repo": _task_folder_field(task, attempts, "repo"),
        "status": task.get("status"),
        "task": task.get("task") or "",
        # The short human-readable name the boss set when it queued the task:
        # the one field the task rows and the agent lines name it by.
        "short_name": agent_short_name(task),
        "paths": task.get("paths") or "",
        "acceptance": task.get("acceptance") or "",
        "mode": str(task.get("mode") or "code"),
        "report": str(task.get("report") or ""),
        "require_machine": task.get("require_machine") or None,
        "waiting_reason": str(task.get("waiting_reason") or "").strip(),
        "revisions": task.get("revisions") or 0,
        "last_feedback": task.get("last_feedback") or "",
        "worker_runner": (worker or {}).get("runner"),
        "worker_provider": (worker or {}).get("provider"),
        "worker_attempt_id": (worker or {}).get("id"),
        # The model an attempt ran is optional (the queue records no model
        # yet): it is passed through when an attempt carries one.
        "worker_model": (worker or {}).get("model"),
        "reviewer_runner": (review or {}).get("runner"),
        "reviewer_provider": (review or {}).get("provider"),
        "reviewer_attempt_id": (review or {}).get("id"),
        "reviewer_model": (review or {}).get("model"),
        "tokens": _attempt_tokens(attempts),
        "worker_duration_s": _duration_s(worker, now),
        "review_duration_s": _duration_s(review, now),
        "state_since": state_since,
        "age_s": None if state_since is None else max(0.0, now - state_since),
        "verdict": verdict.get("verdict"),
        "verdict_reason": verdict.get("reason"),
        "attempts": attempts,
    }


def _active_attempts(project_tasks, now):
    """One entry per live attempt of the running/reviewing tasks.

    Keyed by the attempt, never by ``(runner, provider)``: a pooled runner
    running two attempts for the same provider keeps both, so each attempt
    gets its own row (the runners' own ``active_attempts`` payload shows the
    same shape).  Entries are ordered by the attempt's start time.
    """
    active = []
    seen = set()
    for task in project_tasks:
        task = task or {}
        status = task.get("status")
        if status == "running":
            kind = "worker"
        elif status == "reviewing":
            kind = "review"
        else:
            continue
        attempts = task.get("attempts") or []
        attempt = _latest_attempt(attempts, kind) or _latest_attempt(attempts)
        if not attempt:
            continue
        runner, provider = attempt.get("runner"), attempt.get("provider")
        if not runner or not provider:
            continue
        attempt_id = attempt.get("id")
        key = (str(attempt_id), task.get("id")) if attempt_id else (task.get("id"), kind)
        if key in seen:
            continue
        seen.add(key)
        # The model the attempt ran (else the one the task's role config named):
        # the one-line view says which model is really working, never the
        # provider word standing in for it.
        ai_role = "critic" if kind == "review" else "worker"
        ai = task.get("ai") if isinstance(task.get("ai"), dict) else {}
        model = (_clean_field(attempt, ("model", "model_name"))
                 or _clean_field(ai.get(ai_role), ("model", "model_name")))
        base_name = agent_short_name(task)
        if base_name:
            if kind == "review":
                slot_name = "%s (review)" % base_name
            elif int(task.get("revisions") or 0) >= 1:
                revs = int(task.get("revisions") or 0)
                slot_name = ("%s (redo)" % base_name if revs == 1
                             else "%s (redo %d)" % (base_name, revs))
            else:
                slot_name = base_name
        else:
            slot_name = ""
        active.append({
            "runner": runner,
            "provider": provider,
            "role": kind,
            "task_id": task.get("id"),
            "attempt_id": attempt_id,
            "status": attempt.get("status") or status,
            "elapsed_s": _duration_s(attempt, now),
            "started": _number(attempt.get("started")) or 0.0,
            "model": model,
            "short_name": slot_name,
        })
    active.sort(key=lambda entry: entry["started"])
    return active


def _attempt_labels(attempt_ids):
    """Short, unique attempt-id suffixes, aligned with ``attempt_ids``.

    A pooled runner shows one row per live attempt; the suffix is what lets
    the operator tell two rows of the same provider apart without a new
    glyph.  Suffixes grow from four characters until they differ; an empty
    or duplicated id falls back to its 1-based ordinal, and an ordinal that
    is already taken (a tail that happens to be that number) is prefixed
    with ``#`` until it is unique -- two rows never share a label.
    """
    ids = [str(attempt_id or "") for attempt_id in attempt_ids]
    size = 4
    limit = max([len(attempt_id) for attempt_id in ids] or [size])
    while size < limit:
        suffixes = [attempt_id[-size:] for attempt_id in ids]
        if len(set(suffixes)) == len(suffixes):
            break
        size += 1
    labels = []
    for index, attempt_id in enumerate(ids, start=1):
        label = attempt_id[-size:] if attempt_id else ""
        if not label or label in labels:
            label = str(index)
            while label in labels:
                label = "#" + label
        labels.append(label)
    return labels


def _slot_agent_id(runner, provider, label=None):
    """The unique id of one provider slot, pool suffix included.

    A runner with two live attempts of one provider draws one row per
    attempt; the attempt suffix is part of the id, so an arrow, a click or a
    logo names the exact row instead of collapsing to ``runner:provider``.
    """
    agent_id = "%s:%s" % (runner, provider)
    if label:
        agent_id = "%s:%s" % (agent_id, label)
    return agent_id


def _live_slots(project_tasks, now):
    """``[(attempt, agent_id, label)]`` for every live attempt, start order.

    The single source of the pooled-row identity: attempts are grouped per
    ``(runner, provider)`` so the labels grow until they differ inside one
    pool, and a lone attempt keeps the plain ``runner:provider`` id and no
    label.  ``_machines`` and the arrows both come from here, so the machine
    rows and the arrows always name the same slot.
    """
    groups = {}
    for entry in _active_attempts(project_tasks, now):
        groups.setdefault((entry["runner"], entry["provider"]), []).append(entry)
    slots = []
    for entries in groups.values():
        labels = (
            _attempt_labels([entry.get("attempt_id") for entry in entries])
            if len(entries) > 1 else [None] * len(entries)
        )
        for entry, label in zip(entries, labels):
            slots.append(
                (
                    entry,
                    _slot_agent_id(entry["runner"], entry["provider"], label),
                    label,
                )
            )
    return slots


def _idle_slot(runner, provider):
    """An idle provider slot, before any live attempt is folded in."""
    return {
        "agent_id": _slot_agent_id(runner, provider),
        "runner": runner,
        "provider": provider,
        "brand": provider_info(provider)["brand"],
        "role": "idle",
        "task_id": None,
        "attempt_id": None,
        "status": "idle",
        "elapsed_s": None,
    }


def _machines(runners, project_tasks, now):
    live_by_pool = {}
    for entry, agent_id, label in _live_slots(project_tasks, now):
        live_by_pool.setdefault((entry["runner"], entry["provider"]), []).append(
            (entry, agent_id, label)
        )
    machines = []
    for runner in runners:
        runner = runner or {}
        name = runner.get("runner")
        health = runner.get("health") or {}
        slots = []
        for provider in runner.get("providers") or []:
            # Provider order is unchanged; the attempts of one provider keep
            # their start order, so a pooled runner shows one row per live
            # attempt and the pre-pool shape (one attempt per runner) is
            # exactly as before.
            live = list(live_by_pool.get((name, provider)) or [])
            if not live:
                slots.append(_idle_slot(name, provider))
                continue
            for entry, agent_id, label in live:
                slot = _idle_slot(name, provider)
                for key in ("role", "task_id", "attempt_id", "status", "elapsed_s"):
                    slot[key] = entry[key]
                slot["agent_id"] = agent_id
                # The one-line agent view reads these off the slot: the real
                # model, the short task name and the live duration.
                slot["model"] = entry.get("model") or ""
                slot["short_name"] = entry.get("short_name") or ""
                slot["elapsed"] = entry.get("elapsed_s")
                if label is not None:
                    # Only a pooled row needs a disambiguating suffix; a
                    # single live attempt is labelled exactly as before.
                    slot["attempt_label"] = label
                slots.append(slot)
        machine = {
            "runner": name,
            "arch": runner.get("arch"),
            "online": bool(runner.get("online")),
            "paused": bool(runner.get("paused")),
            "health_ok": bool(health.get("ok")),
            "slots": slots,
        }
        # Machine load is optional: copy it when the runner reported it (the
        # queue stores it top-level; older runners only sent it in health).
        for key in METRIC_KEYS:
            value = runner.get(key)
            if value is None:
                value = health.get(key)
            if value is not None:
                machine[key] = value
        machines.append(machine)
    return machines


def _agent(runner, provider, fallback):
    if runner and provider:
        return "%s:%s" % (runner, provider)
    return str(runner or fallback)


def _short_label(task_id, number):
    """The short label carried by an arrow: the id when already short, else the number.

    Never a truncated id: a long id would be cut mid-word on the line, so the
    1-based list number is used instead (it matches ``#N`` in DETAILS).
    """
    task_id = str(task_id or "?")
    if len(task_id) <= 8:
        return task_id
    return str(number if number is not None else "?")


def _number(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def metrics_bars(machine, cells=5):
    """The cpu/mem/disk bar state of one machine.

    Returns ``{"load": entry, "mem": entry, "disk": entry}`` where each entry
    is ``None`` when the runner reported no such metric, else
    ``{"filled": int, "cells": int, "frac": float}``: ``load`` is
    ``load1 / cpu_count``, ``mem`` is ``(mem_total - mem_available) /
    mem_total`` and ``disk`` is ``disk_used_mb / disk_total_mb`` (both disk
    keys are optional -- no runner reports them yet, so the disk bar reads
    empty instead of guessing).  Missing metrics render as grey empty cells.
    """
    machine = machine or {}
    source = machine
    if not any(machine.get(key) is not None for key in METRIC_KEYS):
        health = machine.get("health") or {}
        if any(health.get(key) is not None for key in METRIC_KEYS):
            source = health

    try:
        cells = int(cells)
    except (TypeError, ValueError):
        cells = 5
    if cells <= 0:
        return {"load": None, "mem": None, "disk": None}

    def entry(frac):
        if frac is None:
            return None
        filled = int(round(frac * cells))
        filled = max(0, min(cells, filled))
        return {"filled": filled, "cells": cells, "frac": max(0.0, min(1.0, frac))}

    load1 = _number(source.get("load1"))
    cpu_count = _number(source.get("cpu_count"))
    load_frac = load1 / cpu_count if (load1 is not None and cpu_count) else None
    mem_total = _number(source.get("mem_total_mb"))
    mem_available = _number(source.get("mem_available_mb"))
    mem_frac = None
    if mem_total and mem_available is not None:
        mem_frac = (mem_total - mem_available) / mem_total
    disk_total = _number(source.get("disk_total_mb"))
    disk_used = _number(source.get("disk_used_mb"))
    disk_frac = None
    if disk_total and disk_used is not None:
        disk_frac = disk_used / disk_total
    return {
        "load": entry(load_frac),
        "mem": entry(mem_frac),
        "disk": entry(disk_frac),
    }


def _arrow(task, agent_ids=None):
    """The directed edge of one visible task, or ``None``.

    ``agent_ids`` maps ``(task_id, role)`` to the exact slot id of a live
    attempt (see ``_live_slots``): a pooled row is named
    ``runner:provider:label``, so its arrow attaches to its own row rather
    than to a bare ``runner:provider`` that no slot carries.
    """
    agent_ids = agent_ids or {}
    status = task.get("status")
    task_id = task.get("id")
    worker_runner = task.get("worker_runner")
    worker_provider = task.get("worker_provider")
    reviewer_runner = task.get("reviewer_runner")
    reviewer_provider = task.get("reviewer_provider")
    from_agent = agent_ids.get((task_id, "worker")) or _agent(
        worker_runner, worker_provider, "queue"
    )
    to_agent = agent_ids.get((task_id, "review")) or _agent(
        reviewer_runner, reviewer_provider, "reviewer"
    )

    if status == "reviewing" or (
        status in ("ready", "escalated") and worker_runner and reviewer_runner
    ):
        kind = "reviewing" if status == "reviewing" else status
        return {
            "edge_id": "%s:%s" % (task_id, kind),
            "task_id": task_id,
            "project": task.get("project"),
            "status": status,
            "kind": kind,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "writer_provider": worker_provider,
            "reviewer_provider": reviewer_provider,
            "cross_model": bool(
                worker_provider and reviewer_provider and worker_provider != reviewer_provider
            ),
        }
    if status == "running":
        return {
            "edge_id": "%s:writing" % (task_id,),
            "task_id": task_id,
            "project": task.get("project"),
            "status": status,
            "kind": "writing",
            "from_agent": from_agent,
            "to_agent": "queue",
            "writer_provider": worker_provider,
            "reviewer_provider": None,
            "cross_model": False,
        }
    return None


# ----------------------------------------------------------------------
# Chat usage strip (the thin line under the chat header)
# ----------------------------------------------------------------------
#
# Every figure shown here comes from a real source; nothing is estimated:
#
# - tokens used in the conversation: the ``usage`` object the cockpit serves on
#   ``GET /v1/conversations/{id}`` (its cumulative ``total_tokens``), else the
#   conversation record's own figure, else the per-message usage dicts of the
#   transcript, else the vibe session files under ``$VIBE_HOME``;
# - the context bar: the current session's real context size divided by the
#   active model's real ``context_window`` from ``fleet_ai_config.py``'s
#   catalog (``agy``, ``vibe`` and ``claude`` models alike). A rolled-over
#   session's spend never counts here -- the bar would overstate a window the
#   model is not holding;
# - the per-provider remaining quota: exactly the string the server's honest
#   ``quotas`` map carries, and ``QUOTA_UNAVAILABLE`` for a provider that
#   exposes no figure (none of the three CLIs does).
#
# A remote client (Mac, Termux) therefore needs no ``$VIBE_HOME`` of its own:
# the server's payload answers all three, and the local reads below are the
# graceful fallback for an older server.

# What an unknown quota used to say. Kept as the name older callers import, but
# never rendered: a quota no real source exposes is left out of the strip
# entirely, so the line says nothing rather than "not available".
QUOTA_UNAVAILABLE = "not available"

# Fixed width (cells) of the ctx bar.
USAGE_BAR_WIDTH = 10

# Bar glyphs: unicode filled/empty, ASCII filled/empty, and the unknown
# marker (``?`` is ASCII-safe and never confused with an empty cell).
_BAR_FILLED = "\u2588"      # █
_BAR_EMPTY = "\u2591"       # ░
_BAR_FILLED_ASCII = "#"
_BAR_EMPTY_ASCII = "-"
_BAR_UNKNOWN = "?"


def render_bar(used, total, width=USAGE_BAR_WIDTH, ascii_only=False):
    """One fixed-width bar: ``filled`` cells then ``empty`` cells.

    ``used``/``total`` are the fraction's numerator/denominator.  The bar
    always has exactly ``width`` cells: ``filled = round(used/total * width)``
    clamped to ``0..width``.  When ``total`` is unknown (``None`` or <= 0) or
    ``used`` is ``None`` the bar renders as all-unknown (``?``) cells instead of
    guessing.  ASCII mode uses ``#``/``-``.
    """
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = USAGE_BAR_WIDTH
    if width <= 0:
        return ""
    filled_ch = _BAR_FILLED_ASCII if ascii_only else _BAR_FILLED
    empty_ch = _BAR_EMPTY_ASCII if ascii_only else _BAR_EMPTY
    used_n = _number(used)
    total_n = _number(total)
    if used_n is None or total_n is None or total_n <= 0:
        return _BAR_UNKNOWN * width
    frac = used_n / total_n
    if frac < 0.0:
        frac = 0.0
    elif frac > 1.0:
        frac = 1.0
    filled = int(round(frac * width))
    filled = max(0, min(width, filled))
    return filled_ch * filled + empty_ch * (width - filled)


def percent(used, total):
    """``used/total`` as a whole-number percentage clamped to 0-100.

    Returns ``None`` when the percentage is unknown (``used`` or ``total``
    missing, non-numeric, or ``total`` <= 0) -- never a guessed number.
    """
    used_n = _number(used)
    total_n = _number(total)
    if used_n is None or total_n is None or total_n <= 0:
        return None
    pct = int(round(100.0 * used_n / total_n))
    return max(0, min(100, pct))


def format_tokens(value):
    """A token count in short human form: ``999`` -> ``"999"``, ``12400`` ->
    ``"12.4k"``, ``2500000`` -> ``"2.5M"``.  ``None``/non-numeric/negative
    (never a real figure) renders as ``"?"``."""
    number = _number(value)
    if number is None or number < 0:
        return "?"
    count = int(number)
    if count < 1000:
        return str(count)
    if count < 1000000:
        return "%.1fk" % (count / 1000.0)
    return "%.1fM" % (count / 1000000.0)


#: The braille-dots spinner the live thinking line animates with. A terminal
#: without unicode (``ascii_only``) gets ``SPINNER_ASCII_FRAMES`` instead.
SPINNER_FRAMES = ("\u280b", "\u2819", "\u2839", "\u2838",
                  "\u283c", "\u2834", "\u2826", "\u2827",
                  "\u2807", "\u280f")
SPINNER_ASCII_FRAMES = ("|", "/", "-", "\\")


def spinner_frame(index, ascii_only=False):
    """Frame ``index`` of the spinner (any integer, wrapped, never raising)."""
    frames = SPINNER_ASCII_FRAMES if ascii_only else SPINNER_FRAMES
    try:
        value = int(index)
    except (TypeError, ValueError):
        value = 0
    return frames[value % len(frames)]


def format_elapsed(seconds):
    """Elapsed time in short human form: ``8s``, ``3m12s``, ``1h04m``.

    ``None`` (a turn whose start the server did not report) renders as an empty
    string, so the line says nothing rather than ``0s``: a clock that was never
    read is not a clock that has not moved.
    """
    number = _number(seconds)
    if number is None or number < 0:
        return ""
    total = int(number)
    if total < 60:
        return "%ds" % total
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return "%dm%02ds" % (minutes, secs)
    hours, minutes = divmod(minutes, 60)
    return "%dh%02dm" % (hours, minutes)


def turn_elapsed(turn, now=None):
    """Seconds since one live turn started, or ``None`` when it did not say.

    ``started_at`` is the server's own clock on the turn entry; ``elapsed`` is
    accepted too (an older server), and a turn that carries neither has no
    measurable age here.
    """
    turn = turn if isinstance(turn, dict) else {}
    value = _number(turn.get("elapsed"))
    if value is not None and value >= 0:
        return float(value)
    started = _number(turn.get("started_at"))
    if started is None:
        return None
    reference = _number(now)
    if reference is None:
        reference = time.time()
    elapsed = reference - started
    return elapsed if elapsed >= 0 else 0.0


def format_since(ts):
    """Local clock time ``HH:MM`` for an epoch timestamp, or '' when absent."""
    value = _number(ts)
    if value is None or value <= 0:
        return ""
    try:
        return time.strftime("%H:%M", time.localtime(value))
    except (OSError, OverflowError, ValueError):
        return ""


def thinking_line(turn=None, now=None, index=0, ascii_only=False):
    """The alive status line while a chat turn is running.

    When the server reports what the chat is really doing (``activity``,
    ``machine``, ``activity_since``), shows the current command in plain words,
    which machine it runs on, and since when:
    ``building p4c on vivobook · since 19:10 (42m) ⠋``.
    Falls back to ``thinking... (step 3) ⠹ 12s`` for older servers or turns
    that carry only ``step`` and ``started_at``.
    """
    turn = turn if isinstance(turn, dict) else {}
    frame = spinner_frame(index, ascii_only)
    step = turn.get("step")
    if isinstance(step, bool) or not isinstance(step, int):
        step = 0
    activity = _clean_field(turn, ("activity",))
    machine = readable_machine(turn.get("machine"))
    activity_since = _number(turn.get("activity_since"))
    if activity or machine or activity_since is not None:
        what = activity or "thinking"
        head = "%s on %s" % (what, machine) if machine else what
        since_ts = activity_since if activity_since is not None else _number(turn.get("started_at"))
        since_clock = format_since(since_ts)
        ref = _number(now)
        if ref is None:
            ref = time.time()
        elapsed_s = None if since_ts is None else max(0.0, ref - since_ts)
        elapsed = format_elapsed(elapsed_s)
        sep = " - " if ascii_only else " \u00b7 "
        meta = []
        if since_clock:
            meta.append("since %s" % since_clock)
        if elapsed:
            meta.append("(%s)" % elapsed if since_clock else elapsed)
        if step > 0 and what == "thinking":
            meta.append("step %d" % step)
        tail = " ".join(meta)
        if tail:
            return "%s%s%s %s" % (head, sep, tail, frame)
        return "%s %s" % (head, frame)
    line = "thinking..."
    if step > 0:
        line = "%s (step %d)" % (line, step)
    elapsed = format_elapsed(turn_elapsed(turn, now))
    if elapsed:
        return "%s %s %s" % (line, frame, elapsed)
    return "%s %s" % (line, frame)


#: The word every screen says while it waits on the network with nothing else
#: to show, so "the app is working" and "the app is stuck" never look alike.
LOADING_WORD = "loading..."


def loading_line(label=None, index=0, ascii_only=False):
    """``loading... \\u280b`` -- the one line a waiting screen paints.

    Every network call the TUI makes (the first status fetch, a chat's history,
    a message POST, the conversation list, a task log) is slower than a frame,
    and a screen that shows nothing while it waits reads as a screen that
    failed.  ``label`` says *what* is being waited on (``"loading chat"``,
    ``"sending"``) and is normalised to one line ending in an ellipsis, so every
    caller gets the same shape; ``index`` picks the frame of the same spinner
    the live thinking line uses, so a repaint really moves and a terminal
    without unicode (``ascii_only``) gets the ASCII frames instead of braille.
    """
    text = " ".join(str(label if label is not None else LOADING_WORD).split())
    if not text:
        text = LOADING_WORD
    if not text.endswith("...") and not text.endswith("\u2026"):
        text = text + "..."
    return "%s %s" % (text, spinner_frame(index, ascii_only))


# ---------------------------------------------------------------------------
# The autonomous boss watcher: the day's auto-turn cap
# ---------------------------------------------------------------------------

#: The plain words the dashboard says when the day's auto turns are spent.
#: ASCII only, and about *the human's* consequence ("auto-wake paused"), so the
#: line reads the same on a terminal without unicode and needs no legend.
BOSS_AUTO_CAP_NOTICE = "auto-wake paused: daily limit reached"


def boss_auto_cap_count(doc):
    """``(count, cap)`` the watcher's status reports, or None without one.

    The server sends the day's auto turns started (``daily_count``) and the cap
    it may not pass (``daily_cap``); anything unreadable -- no status yet, an
    older server, a hand-built dict -- is None, so no caller invents a state.
    """
    if not isinstance(doc, dict):
        return None
    try:
        count = int(doc.get("daily_count") or 0)
        cap = int(doc.get("daily_cap") or 0)
    except (TypeError, ValueError):
        return None
    if count < 0 or cap <= 0:
        return None
    return count, cap


def boss_auto_cap_reached(doc):
    """True when today's auto turns are spent: the watcher is standing down."""
    figures = boss_auto_cap_count(doc)
    return bool(figures) and figures[0] >= figures[1]


def boss_auto_cap_line(doc):
    """``auto-wake paused: daily limit reached (200/200)``, or "" while it runs.

    The TUI's status line prepends this to whatever else it says, so the pause
    is stated in plain words with the figures that explain it instead of only
    riding along as a counter the human has to compare against a cap.
    """
    if not boss_auto_cap_reached(doc):
        return ""
    count, cap = boss_auto_cap_count(doc)
    return "%s (%d/%d)" % (BOSS_AUTO_CAP_NOTICE, count, cap)


def provider_bench_line(benches, now=None):
    """``claude is out until 19:30``, or "" while no provider is benched.

    ``benches`` is the queue's ``{provider: bench_until}`` (epoch seconds).
    Only benches that are still in force at ``now`` (``time.time()`` when not
    given) are named, so the line clears itself on the first refresh after a
    reset time passes instead of waiting for the queue to forget the row. The
    reset time is shown in local time, the clock the human reads.
    """
    if not isinstance(benches, dict):
        return ""
    if now is None:
        now = time.time()
    parts = []
    for provider in sorted(benches):
        until = benches[provider]
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            continue
        if not until > now:
            continue
        parts.append("%s is out until %s" % (
            provider, time.strftime("%H:%M", time.localtime(until))))
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# The GPU machine: on, off, or busy with a task
# ---------------------------------------------------------------------------

#: The tag that marks the machine which does the GPU work (a runner may also
#: advertise it as a provider, so both fields are read the same way).
GPU_TAG = "gpu"

#: What the status line calls it.  Short and fixed, so the eye finds it in the
#: line however much else is being said beside it.
GPU_LABEL = "GPU"


def _tag_words(value):
    """``value`` as casefolded words: a list, JSON text, or plain text.

    The runner rows reach the TUI as lists from the queue, but the same data
    comes as raw JSON text from an older server and from the on-disk snapshot
    cache, and a hand-built dict in a test may carry a bare ``"gpu"``.  All of
    them are understood, and nothing unreadable ever raises.
    """
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            value = parsed
        elif isinstance(parsed, str):
            value = [parsed]
        else:
            value = re.split(r"[\s,]+", text)
    elif isinstance(value, dict):
        value = list(value)
    if not isinstance(value, (list, tuple, set)):
        return []
    words = []
    for item in value:
        word = str(item).strip().casefold()
        if word:
            words.append(word)
    return words


def is_gpu_runner(runner):
    """True when ``runner`` is the GPU machine: tagged or advertising ``gpu``."""
    if not isinstance(runner, dict):
        return False
    return any(GPU_TAG in _tag_words(runner.get(key))
               for key in ("tags", "opt_in_tags", "providers"))


def _runner_online(runner):
    """Whether one runner row says it is up.

    ``online`` is the queue's own answer and wins whenever it is a bool.  When
    it is absent (an older server, a hand-built row) ``status``/``state``
    stands in: anything but ``offline``/``dead`` is up.  A row that says
    nothing at all about being up is not counted as up -- the queue lists
    every machine it has *ever* seen, so silence is not a heartbeat.
    """
    online = runner.get("online")
    if isinstance(online, bool):
        return online
    for key in ("status", "state"):
        value = runner.get(key)
        if value is None:
            continue
        return str(value).strip().casefold() not in ("offline", "dead")
    return False


def _runner_busy(runner):
    """Whether one runner row says it is working on something right now."""
    for key in ("current_task", "task"):
        value = runner.get(key)
        if value and str(value).strip().casefold() != "idle":
            return True
    if runner.get("busy"):
        return True
    # The queue's real rows name the attempt they are launching instead.
    for key in ("task_id", "attempt_id"):
        if runner.get(key):
            return True
    return bool(runner.get("active_attempts"))


def _running_gpu_tasks(tasks, names):
    """The running tasks that belong to one of the ``names`` GPU runners.

    A task belongs to the GPU box when it is ``running`` and its
    ``worker_runner``/``runner`` is that box, or when it asks for the ``gpu``
    tag in ``require_tags`` -- the pin that sent it there in the first place.
    """
    if not isinstance(tasks, (list, tuple)):
        return []
    wanted = {str(name).strip().casefold() for name in names if str(name or "").strip()}
    found = []
    for task in tasks:
        if not isinstance(task, dict) or task.get("status") != "running":
            continue
        owners = set()
        for key in ("worker_runner", "runner"):
            value = task.get(key)
            if value:
                owners.add(str(value).strip().casefold())
        if (owners & wanted) or GPU_TAG in _tag_words(task.get("require_tags")):
            found.append(task)
    return found


def _gpu_report(runners, tasks=None):
    """``(status, task)``: status is ""/"on"/"off"/"busy", task the busy one.

    "" means there is no GPU machine to talk about: with none registered the
    status line says nothing at all, so a fleet without a GPU reads exactly as
    it did before this line existed.
    """
    if not isinstance(runners, (list, tuple)):
        return "", None
    gpu_runners = [runner for runner in runners if is_gpu_runner(runner)]
    if not gpu_runners:
        return "", None
    online = [runner for runner in gpu_runners if _runner_online(runner)]
    if not online:
        return "off", None
    if any(_runner_busy(runner) for runner in online):
        return "busy", None
    running = _running_gpu_tasks(tasks, [runner.get("runner") for runner in online])
    if running:
        # One task, one project worth naming: two would only fit as a list
        # nobody can read in a status line.
        return "busy", running[0] if len(running) == 1 else None
    return "on", None


def gpu_status(runners, tasks=None):
    """``""``, ``"on"``, ``"off"`` or ``"busy"``: the GPU machine's state.

    Pure: it reads the runner rows (and, when given, the task list) and never
    touches the clock, the network or the screen.
    """
    return _gpu_report(runners, tasks)[0]


def gpu_status_line(runners, tasks=None):
    """``GPU: off`` / ``GPU: on`` / ``GPU: busy (project)``, or "".

    The status line prepends this beside the bench and cap notices: whether
    the one expensive machine in the fleet is up, and whether it is already
    working, is the question those lines answer for everything else.  With no
    GPU runner registered the line is empty, so a fleet without one is
    untouched.
    """
    status, task = _gpu_report(runners, tasks)
    if not status:
        return ""
    line = "%s: %s" % (GPU_LABEL, status)
    project = ""
    if status == "busy" and isinstance(task, dict):
        project = str(task.get("project") or "").strip()
    return "%s (%s)" % (line, project) if project else line


# ---------------------------------------------------------------------------
# The chat's queue: messages typed while a turn is already running
# ---------------------------------------------------------------------------

#: The one word every waiting message is labelled with, in the panel heading
#: and in the chat's status line, so "is it queued or lost?" has one answer.
QUEUED_LABEL = "queued"

#: The panel's own key hint, shown in the heading when the width allows it.
QUEUE_HINT = "ctrl+o edit, ctrl+g cancel"


def chat_queue_item(text, item_id, editing=False):
    """One queued message: its slot id, its own text, and whether it is open.

    The id is the slot's stable name: a message keeps it while it waits, so an
    edit or a cancel that arrives late (the message already went out) can be
    recognised as stale instead of hitting whichever message is at that index
    by then.
    """
    return {
        "id": item_id,
        "text": str(text if text is not None else ""),
        "editing": bool(editing),
    }


def chat_queue_add(queue, text, item_id):
    """Append one message to the end of the line; return the item it made."""
    item = chat_queue_item(text, item_id)
    queue.append(item)
    return item


def chat_queue_prepend(queue, text, item_id):
    """Insert one message at the front of the line; return the item it made."""
    item = chat_queue_item(text, item_id)
    queue.insert(0, item)
    return item


def chat_queue_index(queue, item_id):
    """The place of ``item_id`` in the line, or -1 when it is not queued."""
    for index, item in enumerate(queue or []):
        if isinstance(item, dict) and item.get("id") == item_id:
            return index
    return -1


def chat_queue_find(queue, item_id):
    """The queued item with ``item_id``, or ``None`` when it is gone."""
    index = chat_queue_index(queue, item_id)
    return queue[index] if index >= 0 else None


def chat_queue_head(queue):
    """The message at the front of the line, ``None`` when nothing waits."""
    queue = queue or []
    return queue[0] if queue else None


def chat_queue_paused(queue):
    """True while the front of the line is being edited (dispatch waits)."""
    head = chat_queue_head(queue)
    return bool(isinstance(head, dict) and head.get("editing"))


def chat_queue_next(queue):
    """The message dispatch may send now, or ``None`` when nothing may go.

    The oldest message goes first; one whose text is open in the editor is
    paused, because sending it now would send half-edited text out from under
    the user. The line is strictly FIFO, so nothing overtakes a paused head:
    the whole queue waits for it to be saved or cancelled.
    """
    head = chat_queue_head(queue)
    if not isinstance(head, dict) or head.get("editing"):
        return None
    return head


def chat_queue_take(queue):
    """Dequeue the message ``chat_queue_next`` allows, or ``None`` while paused."""
    if chat_queue_next(queue) is None:
        return None
    return queue.pop(0)


def chat_queue_begin_edit(queue, item_id):
    """Open one queued message for editing (it pauses the dispatch)."""
    item = chat_queue_find(queue, item_id)
    if item is None:
        return None
    item["editing"] = True
    return item


def chat_queue_save_edit(queue, item_id, text):
    """Store edited text back into its slot and unpause it.

    An emptied slot is a removal, not a blank message: nothing empty is ever
    sent. Returns the saved item, or ``None`` when the message is no longer
    queued (it already went out) or its slot was emptied.
    """
    index = chat_queue_index(queue, item_id)
    if index < 0:
        return None
    value = str(text if text is not None else "").strip()
    if not value:
        queue.pop(index)
        return None
    item = queue[index]
    item["text"] = value
    item["editing"] = False
    return item


def chat_queue_cancel_edit(queue, item_id):
    """Stop editing one message, keeping its text as it was typed first."""
    item = chat_queue_find(queue, item_id)
    if item is None:
        return None
    item["editing"] = False
    return item


def chat_queue_remove(queue, item_id):
    """Drop one waiting message from the line; ``None`` when it is gone."""
    index = chat_queue_index(queue, item_id)
    if index < 0:
        return None
    return queue.pop(index)


def activation_wait_label(waiting_for):
    """Plain words for a fleet update that waits on busy runners, or ``""``.

    ``["worker1"]`` reads ``waiting for worker1``: the chat names what it is
    waiting for instead of a vague ``working``, and an update that waits for
    nothing says nothing at all.
    """
    if isinstance(waiting_for, str):
        waiting_for = [waiting_for]
    names = []
    for name in waiting_for or ():
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    if not names:
        return ""
    return "waiting for " + ", ".join(names)


def chat_queue_wait_note(job_state):
    """Short plain-words reason a server-side queue is waiting, or ``""``."""
    if not isinstance(job_state, dict):
        return ""
    if job_state.get("updating"):
        return "fleet is updating"
    if job_state.get("stuck_paused"):
        return "paused - step in"
    reason = str(job_state.get("continue_reason") or "").strip().lower()
    if job_state.get("needs_continue"):
        if reason == "review_failed":
            return "finishing review first"
        return "continuing current job first"
    if job_state.get("waiting_tasks"):
        return "waiting for worker task"
    return activation_wait_label(job_state.get("activation_waiting_for"))


def chat_queue_heading(queue, width=0, ascii_only=False, note=""):
    """The panel's own line: that these are queued, how many, and the keys.

    An empty line means there is nothing to show, so the panel collapses
    instead of painting an empty frame.
    """
    count = len(queue or [])
    if count <= 0:
        return ""
    if count == 1:
        line = "%s (1 message)" % QUEUED_LABEL
    else:
        line = "%s (%d messages, in order)" % (QUEUED_LABEL, count)
    note_text = " ".join(str(note or "").split())
    if note_text:
        line = "%s - %s" % (line, note_text)
    width = _width(width)
    if width and len(line) + 2 + len(QUEUE_HINT) <= width:
        line = "%s  %s" % (line, QUEUE_HINT)
    return _clip(line, width, ascii_only) if width else line


def chat_queue_row_text(item, position=1, width=0, ascii_only=False):
    """One queued message's row: its place in the line, then its own first line."""
    item = item if isinstance(item, dict) else {}
    text = str(item.get("text") or "").strip()
    first = text.splitlines()[0].strip() if text else ""
    try:
        number = int(position)
    except (TypeError, ValueError):
        number = 1
    line = "%d. %s" % (max(1, number), first or "(empty)")
    if item.get("editing"):
        line = "%s  (editing: enter saves)" % line
    return _clip(line, _width(width), ascii_only) if _width(width) else line


def chat_queue_lines(queue, width=0, ascii_only=False):
    """The whole queued panel as plain lines; ``[]`` when nothing waits."""
    heading = chat_queue_heading(queue, width, ascii_only)
    if not heading:
        return []
    lines = [heading]
    for position, item in enumerate(queue or [], start=1):
        lines.append(chat_queue_row_text(item, position, width, ascii_only))
    return lines


def chat_queue_status(queue):
    """What the chat's status line says once a message is queued."""
    count = len(queue or [])
    if count <= 0:
        return ""
    if count == 1:
        return "queued, runs next"
    return "queued, %d waiting, run in order" % count


def _width(value):
    """``value`` as a non-negative column count (0 when it is not a number)."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def quota_cell(provider, value):
    """One provider's quota cell: ``agy 68%``, or ``""`` for no figure.

    ``value`` is the exact remaining figure the server's map carries (a string,
    or a fraction 0..1 rendered as a percentage). A provider that exposes no
    figure has no cell at all: the strip leaves it out instead of spelling out
    what it cannot know.
    """
    name = str(provider or "").strip()
    text = _number_or_text(value)
    return "%s %s" % (name, text) if text else ""


def _number_or_text(value):
    """``value`` as display text when it is a real figure, else ``None``.

    A non-empty string is shown verbatim; a fraction ``0..1`` becomes a whole
    percentage. Anything else (None, a bool, a non-number, NaN/inf, a number
    outside ``0..1``) is no figure at all.
    """
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, bool):
        return None
    number = _number(value)
    if number is None or number < 0.0 or number > 1.0:
        return None
    return "%d%%" % int(round(100.0 * number))


def quota_segments(quotas, active_provider=None, ascii_only=False):
    """The quota segment candidates of the strip, most detailed first.

    - every provider that really reports a figure, in the server's order
      (``agy 68% | claude 3 requests left``) for a wide terminal;
    - the active provider's own cell plus a count of the rest, for a narrow
      one (``agy 68% +2 more``), when that still says something;
    - the active provider's cell alone;
    - then any provider that DOES expose a figure, on its own
      (``quota: vibe 12 requests left``), so a narrow terminal shortens a real
      figure instead of losing it.

    A provider that exposes no figure has no cell and adds no word: quota no
    real source knows renders as nothing at all, never as "not available". The
    answer is ``[]`` when no provider reports anything, and ``usage_strip``
    then paints the head alone.

    ``quotas`` is the server's ``{provider: text|None}`` map; a value that is
    not a figure counts as no figure. Keys are normalized through
    ``short_provider_name()``, so an ``antigravity`` key matches
    ``active_provider='agy'``.
    """
    quotas = quotas if isinstance(quotas, dict) else {}
    sep = " | " if ascii_only else " \u00b7 "
    values = {}
    for name, value in quotas.items():
        short = short_provider_name(name)
        if short and short not in values:
            values[short] = value
    cells = [(name, quota_cell(name, value)) for name, value in values.items()]
    cells = [cell for cell in cells if cell[1]]
    if not cells:
        return []
    active = short_provider_name(active_provider)
    ordered = sorted(cells, key=lambda cell: 0 if cell[0] == active else 1)
    segments = ["quota: %s" % sep.join(cell for _name, cell in cells)]
    if active and len(cells) > 1:
        own = next((cell for name, cell in cells if name == active), None)
        rest = len(cells) - 1
        if own is not None:
            segments.append("quota: %s +%d more" % (own, rest))
    if ordered:
        segments.append("quota: %s" % ordered[0][1])
    for _name, cell in ordered:
        segments.append("quota: %s" % cell)
    unique = []
    for segment in segments:
        if segment not in unique:
            unique.append(segment)
    return unique


def short_provider_name(name):
    """The short name of one provider (``antigravity`` -> ``agy``)."""
    name = str(name or "").strip()
    return "agy" if name == "antigravity" else name


def usage_head(tokens_used=None, context_tokens=None, context_window=None,
               width=USAGE_BAR_WIDTH, ascii_only=False):
    """The fixed left of the strip: ``tokens: 28.4k  ctx [███░░░░░░] 38%``.

    ``tokens:`` is the conversation's own spend (cumulative, across sessions).
    The bar divides the *current session's* context by the active model's real
    window, both from real sources; when either is unknown the bar is all
    ``?`` with ``?%``. A ``0%`` is only ever painted for a session that really
    holds nothing -- the fresh one a rollover just started -- never for a
    figure nobody knows.
    """
    pct = percent(context_tokens, context_window)
    if pct is None:
        bar = render_bar(None, None, width, ascii_only)
        return "tokens: %s  ctx [%s] ?%%" % (format_tokens(tokens_used), bar)
    return "tokens: %s  ctx [%s] %d%%" % (
        format_tokens(tokens_used),
        render_bar(context_tokens, context_window, width, ascii_only), pct)


def _real_quota_cell(quotas, active_provider=None):
    """The shortest honest real quota cell of the map, or ``None``.

    The active provider's own figure first, then the first provider that
    exposes one. Only a provider that really reports a figure can answer.
    """
    quotas = quotas if isinstance(quotas, dict) else {}
    active = short_provider_name(active_provider)
    candidates = []
    for name, value in quotas.items():
        short = short_provider_name(name)
        if _number_or_text(value):
            candidates.append((0 if short == active else 1, quota_cell(short, value)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def usage_strip(tokens_used=None, context_tokens=None, context_window=None,
                quotas=None, active_provider=None, width=USAGE_BAR_WIDTH,
                ascii_only=False, line_width=0):
    """The whole usage strip, left to right:

    ``tokens: 28.4k  ctx [███░░░░░░] 38%  quota: agy 68% | vibe not available``

    - ``tokens:`` the conversation's spend (``?`` when no real source);
    - ``ctx``: the current session's real context over the active model's real
      window, as a bar and a whole-number percentage (``?%`` when unknown);
    - the per-provider quota segment, the most detailed variant that fits, and
      nothing at all when no provider really reports a figure.

    ``line_width`` is the number of cells the strip may occupy (0 means no
    limit): the quota segment degrades from every provider that reports a
    figure to the active one plus a count, to the active one alone, to any
    provider that really reports one -- clipped to the room left, so a narrow
    terminal shows a shorter real figure. A quota no source knows is never
    written out, so the line never wraps on an ``80x24``, a ``100x30``, a
    ``140x44`` or a narrow Termux terminal.
    """
    head = usage_head(tokens_used, context_tokens, context_window, width,
                      ascii_only)
    segments = quota_segments(quotas, active_provider, ascii_only)
    if not segments:
        return head
    line = "%s  %s" % (head, segments[0])
    if line_width and line_width > 0 and len(line) > line_width:
        fitted = None
        for segment in segments:
            candidate = "%s  %s" % (head, segment)
            if len(candidate) <= line_width:
                fitted = candidate
                break
        if fitted is not None:
            line = fitted
        else:
            # Not even the shortest variant fits beside the head. A real
            # figure is still worth keeping: clip it to the room the head
            # leaves, and keep the head alone when there is no real figure or
            # no room for one.
            cell = _real_quota_cell(quotas, active_provider)
            room = line_width - len(head) - 2
            text = "quota: %s" % cell if cell else ""
            if text and room >= len("quota: ") + 3:
                line = "%s  %s" % (head, text[:room])
            else:
                # The head is the figure a human reads first, so it keeps the
                # line when nothing else fits.
                line = head
    return line



def _tokens_in_usage(usage):
    """One usage dict -> its total token count (``total_tokens``, else
    input+output), or ``None`` when it carries no numeric figure."""
    if not isinstance(usage, dict):
        return None
    total = _number(usage.get("total_tokens"))
    if total is not None and total >= 0:
        return int(total)
    input_tokens = _number(usage.get("input_tokens"))
    output_tokens = _number(usage.get("output_tokens"))
    if input_tokens is not None and output_tokens is not None:
        return int(input_tokens + output_tokens)
    return None


def conversation_tokens(conversation=None, messages=None):
    """Tokens used in ONE conversation, from real usage fields only.

    The conversation record served by the cockpit is checked first (its own
    ``tokens_used``/``total_tokens``/``usage`` field), then the per-message
    ``usage`` dicts of that conversation's transcript (the cockpit stores
    the vibe turn's usage on every assistant message).  Returns the summed
    ``int``, or ``None`` when no real figure exists anywhere.

    A record total of ``0`` is not a figure: the cockpit's ``conversation_view``
    writes 0 for a count that is missing or unusable as well as for a
    conversation that has not run a turn yet, so a zero falls through to the
    transcript instead of masking a real per-message sum.
    """
    conversation = conversation if isinstance(conversation, dict) else {}
    for key in ("tokens_used", "total_tokens"):
        value = _number(conversation.get(key))
        if value is not None and value > 0:
            return int(value)
    own = _tokens_in_usage(conversation.get("usage"))
    if own is not None:
        return own
    total = 0
    found = False
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        value = _tokens_in_usage(message.get("usage"))
        if value is None:
            continue
        total += value
        found = True
    return int(total) if found else None


def _read_json(path):
    """Parse a JSON file, ``None`` on any error (missing, unreadable, bad)."""
    try:
        with open(os.path.expanduser(str(path)), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return None


#: How every fresh-session row the chat engine writes begins -- a rollover, or
#: a switch of provider/model/effort. Any other ``system`` row (a mid-session
#: fallback notice, say) is a note inside the current session, not a boundary.
FRESH_SESSION_PREFIX = "started a fresh session"


def _fresh_session_row(message):
    """True when one message is the chat engine's fresh-session marker."""
    if not isinstance(message, dict) or message.get("role") != "system":
        return False
    text = str(message.get("text") or "").strip().casefold()
    return text.startswith(FRESH_SESSION_PREFIX)


def current_session_messages(messages=None, generation=0):
    """The messages of the session that is current now.

    The chat engine writes one ``system`` row beginning "started a fresh
    session" when it starts a fresh session (a rollover, or a switch of
    provider/model/effort), so only the messages after the last such row
    describe the context the model is holding now. A ``system`` row that is
    some other note -- a mid-session fallback notice, say -- is not a
    boundary: cutting there would throw away the current session's own turns.
    A transcript with no marker row is the conversation's first session --
    unless ``generation`` says a rollover happened, in which case no row can be
    trusted to belong to the current session and none is used.
    """
    messages = list(messages or [])
    start = 0
    marked = False
    for index, message in enumerate(messages):
        if _fresh_session_row(message):
            start = index + 1
            marked = True
    if not marked and _number(generation) and _number(generation) > 0:
        return []
    return messages[start:]


def latest_input_tokens(messages=None, generation=0):
    """``input_tokens`` of the newest turn of the current session, or ``None``."""
    for message in reversed(current_session_messages(messages, generation)):
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        value = _number(usage.get("input_tokens"))
        if value is not None and value > 0:
            return int(value)
    return None


def session_context_tokens(conversation=None, messages=None, vibe_home=None):
    """The current session's real context size: how full the window is now.

    Real sources only, never the conversation's cumulative spend: the newest
    turn of the session that is current (its ``input_tokens``), else that
    session's own ``session_tokens`` (a rollover resets it), else the vibe
    session ``meta.json`` of this conversation's current session id when the
    host has it. The session files are keyed by *session* id, and after a
    rollover they describe a session that is gone, so they answer only the
    conversation's first session (``session_generation`` 0).

    A fresh-session marker row with no turn of its own yet answers ``0``: the
    session really is empty, so the strip paints ``0%`` over an empty bar
    instead of ``?%``, which read as "nobody knows" while the server knew. The
    other direction is unchanged: ``None`` still means "no real source knows",
    which is the transcript-less record and the rolled-over record whose new
    session has not been seen at all.
    """
    conversation = conversation if isinstance(conversation, dict) else {}
    generation = _number(conversation.get("session_generation")) or 0
    value = latest_input_tokens(messages, generation)
    if value is not None:
        return value
    session_tokens = _number(conversation.get("session_tokens"))
    if session_tokens is not None and session_tokens > 0:
        return int(session_tokens)
    session_id = str(conversation.get("session_id") or "")
    if session_id and generation <= 0:
        meta_tokens = read_vibe_session_tokens(session_id, vibe_home=vibe_home)
        if meta_tokens is not None:
            return meta_tokens
    if any(_fresh_session_row(message) for message in list(messages or [])):
        # The marker row proves a fresh session exists and that it has spent
        # nothing yet: an empty window is a real figure.
        return 0
    return None


def vibe_homes(vibe_home=None):
    """Candidate vibe homes, most specific first: the explicit argument, else
    ``$VIBE_HOME`` and then ``~/.vibe`` (the vibe CLI's default home)."""
    homes = []
    if vibe_home:
        homes.append(os.path.abspath(os.path.expanduser(str(vibe_home))))
    else:
        env = str(os.environ.get("VIBE_HOME") or "").strip()
        if env:
            homes.append(os.path.abspath(os.path.expanduser(env)))
        homes.append(os.path.abspath(os.path.expanduser("~/.vibe")))
    seen = set()
    unique = []
    for home in homes:
        if home not in seen:
            seen.add(home)
            unique.append(home)
    return unique


def read_vibe_session_meta(conversation_id, vibe_home=None):
    """The vibe session ``meta.json`` for a conversation id under ``$VIBE_HOME``.

    Looks for the session directory named by the conversation id in the
    session roots the vibe CLI writes (``logs/session/unified/<id>``,
    ``logs/session/active/<id>``, ``logs/session/<id>``).  Returns the parsed
    meta dict, or ``None`` when no such session file exists.
    """
    cid = str(conversation_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or cid in (".", ".."):
        return None
    for home in vibe_homes(vibe_home):
        for root in ("logs/session/unified", "logs/session/active", "logs/session"):
            doc = _read_json(os.path.join(home, root, cid, "meta.json"))
            if isinstance(doc, dict):
                return doc
    return None


def read_vibe_session_tokens(conversation_id, vibe_home=None):
    """Tokens used by the vibe session of a conversation id under ``$VIBE_HOME``.

    Reads ``context_tokens`` from the session's ``meta.json`` (the field the
    vibe CLI writes for the session's current context size).  Returns an
    ``int`` or ``None`` when no session file / field exists -- never a guess.
    """
    meta = read_vibe_session_meta(conversation_id, vibe_home)
    if not isinstance(meta, dict):
        return None
    value = _number(meta.get("context_tokens"))
    if value is None or value < 0:
        return None
    return int(value)


def read_vibe_session_model(conversation_id, vibe_home=None):
    """The model name a conversation's vibe session ran with (``meta.json`` ->
    ``config.active_model``/``config.model_name``), or ``None``."""
    meta = read_vibe_session_meta(conversation_id, vibe_home)
    if not isinstance(meta, dict):
        return None
    config = meta.get("config")
    if not isinstance(config, dict):
        return None
    for key in ("active_model", "model_name", "model"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def read_model_context_window(model, vibe_home=None):
    """Context window size of a model, from the vibe model catalog cache.

    Reads ``model_catalog_cache.json`` under ``$VIBE_HOME`` (each cached entry's
    ``payload.models[]`` carries ``id``, ``aliases`` and
    ``max_context_length``) and matches the model by id or alias.  Returns
    the ``int`` context window, or ``None`` when the model or its context size
    is unknown.
    """
    name = str(model or "").strip().lower()
    if not name:
        return None
    for home in vibe_homes(vibe_home):
        doc = _read_json(os.path.join(home, "model_catalog_cache.json"))
        if not isinstance(doc, dict):
            continue
        models = []
        if isinstance(doc.get("models"), list):
            models.extend(doc["models"])
        for entry in doc.values():
            if not isinstance(entry, dict):
                continue
            payload = entry.get("payload")
            if isinstance(payload, dict) and isinstance(payload.get("models"), list):
                models.extend(payload["models"])
        for item in models:
            if not isinstance(item, dict):
                continue
            names = [str(item.get("id") or "").lower()]
            aliases = item.get("aliases")
            if isinstance(aliases, list):
                names.extend(str(alias or "").lower() for alias in aliases)
            if name not in names:
                continue
            for key in ("max_context_length", "context_length", "context_window"):
                value = _number(item.get(key))
                if value is not None and value > 0:
                    return int(value)
    return None


# -- the live agents panel ----------------------------------------------------
#: What the panel says when nothing is working: it is always visible, so the
#: human never has to wonder whether the cockpit forgot to tell them.
AGENTS_IDLE_LINE = "agents: idle"
#: How long a finished agent stays on the panel, dimmed, before it drops out.
AGENT_FADE_SECONDS = 20.0
#: The panel never takes more than this many lines away from the transcript.
AGENT_PANEL_MAX = 4
AGENT_STATUS_DOTS = {"running": "\u25cf", "queued": "\u25cb",
                     "done": "\u2713", "failed": "\u2715"}
AGENT_STATUS_DOTS_ASCII = {"running": "*", "queued": "o",
                           "done": "+", "failed": "x"}
#: Statuses that mean the agent is over (and so fades out).
AGENT_FINISHED = ("done", "failed")
#: What the panel calls a provider: the CLI's own short name.
_SHORT_PROVIDERS = {"antigravity": "agy", "agy": "agy", "vibe": "vibe",
                    "claude": "claude", "mistral": "mistral"}

#: Machine names as a human reads them.  A host name is not a runner name:
#: ``socket.gethostname()`` answers ``openclaw-server`` on worker1 and
#: ``oracle-worker-1`` is the same box seen from the main machine, so both map
#: onto the one name the queue leases work to.  A runner name the fleet was
#: told about (a custom one) is passed through untouched: nothing here invents
#: a name for a machine.
MACHINE_NAMES = {
    "openclaw-server": "worker1",
    "oracle-worker-1": "worker1",
    "oracle-main-fleet": "oracle-main",
    "vivobook": "vivobook",
}

#: The jobs an agent line names: the role the server reports, folded onto the
#: one short word the panel shows (``reviewer``/``reviewing`` -> ``review``).
JOB_NAMES = {
    "boss": "boss",
    "chat": "chat",
    "worker": "worker",
    "writer": "worker",
    "critic": "critic",
    "review": "review",
    "reviewer": "review",
    "reviewing": "review",
    "subagent": "subagent",
}


def readable_machine(name):
    """The readable name of a machine: ``openclaw-server`` -> ``worker1``.

    Never ``openclaw-server``, never a bare host name: that string is what the
    kernel answers on worker1, not what the fleet calls the box.
    """
    text = " ".join(str(name or "").split())
    if not text:
        return ""
    return MACHINE_NAMES.get(text.casefold(), text)


def _clean_field(entry, keys):
    """The first non-empty single-line text of ``entry`` among ``keys``, or ""."""
    entry = entry if isinstance(entry, dict) else {}
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def short_provider(provider):
    """The compact provider name the panel shows: ``antigravity`` -> ``agy``."""
    text = str(provider or "").strip()
    key = text.lower()
    if key in _SHORT_PROVIDERS:
        return _SHORT_PROVIDERS[key]
    return key[:6]


#: Vendors that prefix a model id with their own name, so the family follows:
#: the panel's provider field already says ``claude``, and ``claude/claude``
#: tells the human nothing.
_MODEL_VENDOR_PREFIXES = frozenset({"claude", "anthropic", "openai", "google"})


def short_model(model):
    """The compact model name: the family, without the effort suffix.

    ``Gemini Neon (High)`` -> ``Neon``, ``claude-sonnet-4-6`` -> ``sonnet``,
    ``deepseek-v4-1-flash-1017`` -> ``deepseek``, ``mistral-large-4-0`` ->
    ``mistral``. The panel has one line per agent, so the model is a hint, not
    the whole identifier.
    """
    text = str(model or "").strip()
    head = text.split("(")[0].split("[")[0].strip()
    if not head:
        return ""
    if " " in head:
        # A spaced name puts the family last: 'Gemini 4 Neon'.
        return head.split()[-1]
    parts = [part for part in head.split("-") if part]
    if not parts:
        return ""
    if parts[0].lower() in _MODEL_VENDOR_PREFIXES and len(parts) > 1:
        return parts[1]
    return parts[0]


def agent_triple(agent):
    """``provider/model/effort`` as the panel shows it: ``agy/Neon/high``.

    Empty parts are dropped, so an agent the server knows little about renders
    a shorter triple instead of a row of slashes.
    """
    agent = agent or {}
    parts = [short_provider(agent.get("provider")), short_model(agent.get("model")),
             str(agent.get("effort") or "").strip()]
    return "/".join(part for part in parts if part)


def agent_finished(agent):
    """True when this agent is over (done or failed)."""
    return str((agent or {}).get("status") or "") in AGENT_FINISHED


def agent_step_count(agent):
    """The agent's step count as a positive int, or None when it has none."""
    value = (agent or {}).get("steps")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def agent_model_name(agent):
    """The real model an agent runs on, never a stand-in: ``mistral-large-4-0``.

    The provider word (``vibe``, ``agy``, ``claude``) is a different field: this
    one is the active model the server, the attempt or the role config named,
    so the panel says which model is really answering. An agent nobody named a
    model for omits the field instead of borrowing the provider's name.
    """
    return _clean_field(agent, ("model", "model_name", "model_id"))


def agent_job(agent):
    """The job an agent is doing: ``boss``/``chat``/``worker``/``critic``/...

    ``reviewer``/``reviewing`` fold onto ``review`` and ``writer`` onto
    ``worker``, so one line reads the same whichever screen built the entry.
    An unknown role still reads as its own short word.
    """
    agent = agent if isinstance(agent, dict) else {}
    role = _clean_field(agent, ("role", "job"))
    if not role:
        return ""
    key = role.casefold()
    return JOB_NAMES.get(key, key[:12])


def agent_short_name(agent):
    """The short human-readable task name the boss gave the task, or ""."""
    return _clean_field(agent, ("short_name", "title"))


def task_display_name(summary):
    """Human-readable task label for lists and lines, keeping ``(redo)``/``(review)``."""
    summary = summary if isinstance(summary, dict) else {}
    explicit = _clean_field(summary, ("display_name",))
    if explicit:
        return explicit
    base = agent_short_name(summary)
    if not base:
        return str(summary.get("id") or "?")
    status = str(summary.get("status") or "").lower()
    try:
        revisions = int(summary.get("revisions") or 0)
    except (TypeError, ValueError):
        revisions = 0
    if status == "reviewing":
        return "%s (review)" % base
    if status == "running" and revisions >= 1:
        return "%s (redo)" % base if revisions == 1 else "%s (redo %d)" % (base, revisions)
    return base


def agent_elapsed(agent, now=None):
    """Seconds since one agent started, or None when it never said when.

    The server's own ``elapsed`` wins; ``started_at`` is measured against
    ``now`` so the panel keeps counting between polls, and an agent whose start
    nobody recorded has no duration rather than a made-up zero.  A finished
    agent's clock stops at ``finished_at``: how long it worked is a fact, not
    something that keeps growing while its row fades out.
    """
    agent = agent if isinstance(agent, dict) else {}
    value = _number(agent.get("elapsed"))
    if value is not None and value >= 0:
        return float(value)
    started = _number(agent.get("started_at"))
    if started is None:
        return None
    reference = _number(now)
    if reference is None:
        reference = time.time()
    finished = _number(agent.get("finished_at"))
    if finished is not None:
        reference = min(reference, finished)
    return max(0.0, reference - started)


def agent_line(agent, ascii_only=False, now=None):
    """One compact line for one running agent, in one order, never wrapped.

    ``● mistral-large-4-0 boss @worker1 panel-wrap bash: pytest 12s``: the
    status symbol, the real model name, the job, the machine, the short task
    name the boss set when it queued the work, what the agent is doing right
    now and how long it has been at it. Every part nobody knows is simply
    absent -- never a placeholder, never a second line.
    """
    agent = agent if isinstance(agent, dict) else {}
    status = str(agent.get("status") or "running")
    dots = AGENT_STATUS_DOTS_ASCII if ascii_only else AGENT_STATUS_DOTS
    parts = [dots.get(status, "?")]
    for part in (agent_model_name(agent), agent_job(agent)):
        if part:
            parts.append(part)
    machine = readable_machine(agent.get("machine"))
    if machine:
        parts.append("@" + machine)
    for part in (agent_short_name(agent),
                 _clean_field(agent, ("activity",))):
        if part:
            parts.append(part)
    elapsed = format_elapsed(agent_elapsed(agent, now))
    if elapsed:
        parts.append(elapsed)
    return " ".join(parts)


def visible_agents(agents, now=None, fade_seconds=AGENT_FADE_SECONDS, seen=None):
    """The agents the panel shows: every running or queued one, plus each
    finished one for ``fade_seconds`` after it finished.

    A finished agent the server did not stamp a ``finished_at`` on is expired
    from the moment it was first seen finished -- ``seen`` remembers that by
    agent id and is updated in place -- so a server that never sets the time
    cannot keep the panel, and the chat's polling, alive forever.
    """
    try:
        now = time.time() if now is None else float(now)
    except (TypeError, ValueError):
        now = time.time()
    try:
        fade = max(0.0, float(fade_seconds))
    except (TypeError, ValueError):
        fade = AGENT_FADE_SECONDS
    shown = []
    for agent in agents or []:
        if not isinstance(agent, dict):
            continue
        if not agent_finished(agent):
            shown.append(agent)
            continue
        finished_at = _epoch(agent.get("finished_at"))
        if finished_at is None and isinstance(seen, dict):
            finished_at = seen.setdefault(str(agent.get("id") or ""), now)
        if finished_at is None or now - finished_at <= fade:
            shown.append(agent)
    return shown


def agents_panel(agents, now=None, fade_seconds=AGENT_FADE_SECONDS,
                 ascii_only=False, width=None, seen=None):
    """The lines of the chat's live agents panel.

    One entry per shown agent -- ``{"id", "text", "dim", "agent"}`` -- running
    and queued first, then the ones fading out, at most ``AGENT_PANEL_MAX``
    lines in all (the rest collapse into one ``agents: +N more`` line). With
    nothing to show the panel is the single dim ``agents: idle`` line, so the
    strip is always there and always honest. ``seen`` is
    :func:`visible_agents`' memory of when an unstamped agent finished.
    """
    shown = visible_agents(agents, now=now, fade_seconds=fade_seconds, seen=seen)
    order = {"running": 0, "queued": 1}
    shown.sort(key=lambda agent: order.get(str(agent.get("status") or ""), 2))
    limit = max(1, int(AGENT_PANEL_MAX))
    overflowing = len(shown) > limit
    # The summary line takes the last slot, so one agent fewer is spelled out.
    keep = limit - 1 if overflowing else limit
    rows = []
    for agent in shown[:keep]:
        rows.append({
            "id": str(agent.get("id") or ""),
            "text": agent_line(agent, ascii_only, now),
            "dim": agent_finished(agent),
            "agent": agent,
        })
    if overflowing:
        rows.append({"id": None,
                     "text": "agents: +%d more" % (len(shown) - keep),
                     "dim": True, "agent": None})
    if not rows:
        rows.append({"id": None, "text": AGENTS_IDLE_LINE, "dim": True,
                     "agent": None})
    if width is not None:
        for row in rows:
            row["text"] = _clip(row["text"], width, ascii_only)
    return rows


def agent_log_header(agent, ascii_only=False):
    """The header of one agent's log modal: role, triple, machine, status."""
    agent = agent or {}
    separator = " | " if ascii_only else " \u00b7 "
    parts = [str(agent.get("role") or "agent")]
    machine = readable_machine(agent.get("machine"))
    # ``provider/model/effort @machine`` is one identity, not two fields.
    identity = " ".join(part for part in
                        (agent_triple(agent), "@" + machine if machine else "")
                        if part)
    if identity:
        parts.append(identity)
    status = str(agent.get("status") or "").strip()
    if status:
        parts.append(status)
    return separator.join(parts)


def _clip(text, width, ascii_only=False):
    """Clip one panel line to ``width`` cells with an ellipsis."""
    text = str(text)
    try:
        width = int(width)
    except (TypeError, ValueError):
        return text
    if width <= 0 or len(text) <= width:
        return text
    ellipsis = "..." if ascii_only else "\u2026"
    if width <= len(ellipsis):
        # Too narrow for the ellipsis itself: the cap still has to hold.
        return text[:width]
    return text[: width - len(ellipsis)] + ellipsis


# ----------------------------------------------------------------------
# Chat replies as Markdown
# ----------------------------------------------------------------------

# One fenced code block delimiter: three or more backticks or tildes, up to
# three spaces of indent. Only the run itself is captured, so a closing fence
# (no info string) and an opening one match the same way.
_MD_FENCE = re.compile(r"^\s{0,3}(?P<fence>`{3,}|~{3,})")
# The block constructs that stand alone on a line.
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_MD_QUOTE = re.compile(r"^\s{0,3}>\s*\S")
_MD_BULLET = re.compile(r"^\s{0,3}[-*+]\s+\S")
_MD_ORDERED = re.compile(r"^\s{0,3}\d{1,9}[.)]\s+\S")
_MD_RULE = re.compile(r"^\s{0,3}(?P<mark>[-*_])(?:\s*(?P=mark)){2,}\s*$")
# The second line of a GFM table: ``|---|:--:|`` and friends. A row of pipes
# on its own is not a table (it is far too common in prose), so the delimiter
# row is what makes one.
_MD_TABLE_DELIMITER = re.compile(
    r"^\s{0,3}\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)+\|?\s*$")
# The inline constructs. Each one demands text that starts and ends on a
# non-space character, so prose arithmetic ("2 * 3 = 6"), a file name with an
# underscore ("fleet_tui_model.py") and a stray marker are never mistaken for
# emphasis.
_MD_INLINE = (
    re.compile(r"\*\*(?=\S)[^\n]*?\S\*\*"),                       # **bold**
    re.compile(r"(?<![\w_])__(?=\S)[^\n]*?\S__(?![\w_])"),         # __bold__
    re.compile(r"(?<![\w*])\*(?=[^\s*])[^*\n]*?[^\s*]\*(?![\w*])"),  # *italic*
    re.compile(r"(?<![\w_])_(?=[^\s_])[^_\n]*?[^\s_]_(?![\w_])"),  # _italic_
    re.compile(r"~~(?=\S)[^\n]*?\S~~"),                            # ~~struck~~
    re.compile(r"`[^`\n]+`"),                                      # `code`
    re.compile(r"\[[^\]\n]+\]\([^)\s]+\)"),                        # [t](url)
)


def _markdown_lines(text):
    """``text`` as lines, with every line ending normalised to ``\\n``."""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _fence_opener(line):
    """``line`` read as a fenced code block's opener, or None when it is not.

    A backtick fence's info string may not contain a backtick (CommonMark), so
    a one-line inline span like ```` ```code``` ```` opens nothing, and neither
    does a line such as "```py`thon".  Read as an opener, the span swallowed
    every line after it as code.
    """
    match = _MD_FENCE.match(line)
    if match is None:
        return None
    if match.group("fence")[0] == "`" and "`" in line[match.end():]:
        return None
    return match


def is_markdown(text):
    """True when ``text`` carries a construct the transcript should paint.

    The chat paints a reply as Markdown when this answers True, and leaves it
    as the plain text it already was when it answers False: a one-line "pong:
    ping" must not be re-wrapped as a document, and the human's own rows are
    never passed through a parser at all.  So only a construct with a real
    meaning is enough -- a heading, a fence, a quote, a list item, a rule, a
    GFM table (a pipe row plus its delimiter row) or an inline emphasis,
    strike, code span or link.
    """
    lines = _markdown_lines(text)
    for index, line in enumerate(lines):
        if (_MD_FENCE.match(line) or _MD_HEADING.match(line)
                or _MD_QUOTE.match(line) or _MD_BULLET.match(line)
                or _MD_ORDERED.match(line) or _MD_RULE.match(line)):
            return True
        if ("|" in line and index + 1 < len(lines)
                and _MD_TABLE_DELIMITER.match(lines[index + 1])):
            return True
    joined = "\n".join(lines)
    return any(pattern.search(joined) for pattern in _MD_INLINE)


def stabilize_markdown(text):
    """``text`` with every block closed, so a partial reply still paints.

    A reply that is still arriving can stop in the middle of a fenced code
    block, and the renderer would then be handed an unterminated fence: the
    transcript closes it here with the marker the last one opened, so the
    streamed lines show as the code block they are instead of flickering into
    a paragraph.  The source ends with a newline so an unterminated line at the
    very end still reads as a line, and the whole thing is idempotent --
    repainting a reply that already ends well changes nothing.  Blank text
    stays blank: an empty row is not a Markdown document.
    """
    body = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not body.strip():
        return ""
    fences = [match.group("fence") for match in
              (_fence_opener(line) for line in body.split("\n")) if match]
    if len(fences) % 2:
        # The last opener is still open: close it with its own marker.
        body = "%s\n%s\n" % (body.rstrip("\n"), fences[-1])
    if not body.endswith("\n"):
        body += "\n"
    return body


def fenced_code_blocks(text):
    """Every fenced code block of ``text``, as ``{"language", "code"}`` dicts.

    This is the pure half of the chat's per-block copy buttons: it answers what
    one block's button must put on the clipboard -- the lines between the
    fences, with neither the opening marker nor the language tag -- and it does
    so without a Markdown parser, so a checkout with no Textual can still check
    the snippet.  A fence opens with ```` ``` ```` or ``~~~`` (three or more,
    indented at most three spaces) and closes with the same character repeated
    at least as many times; a one-line inline span is not an opener, because a
    backtick fence's info string may not hold a backtick.  The text of the block
    is dedented by the fence's own indentation and has its trailing blank space
    removed, which is exactly what the renderer hands to the block it paints.
    A last block that never closes -- a reply still arriving -- runs to the end
    of the text instead of being dropped, so the button a partial reply shows
    copies the code it already has.
    """
    blocks = []
    lines = _markdown_lines(text)
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        opening = _fence_opener(line)
        if opening is None:
            index += 1
            continue
        marker = opening.group("fence")
        indent = len(line[:opening.start("fence")].expandtabs(4))
        language = line[opening.end():].strip()
        code_lines = []
        index += 1
        while index < total:
            line = lines[index]
            stripped = line.strip()
            if (stripped and set(stripped) == {marker[0]}
                    and len(stripped) >= len(marker)):
                index += 1
                break
            code_lines.append(_dedent_line(line, indent))
            index += 1
        blocks.append({
            "language": language,
            "code": "\n".join(code_lines).rstrip(),
        })
    return blocks


def _dedent_line(line, indent):
    """``line`` without up to ``indent`` columns of its own leading spaces."""
    if not indent:
        return line
    removed = 0
    while removed < indent and removed < len(line) and line[removed] == " ":
        removed += 1
    return line[removed:]
