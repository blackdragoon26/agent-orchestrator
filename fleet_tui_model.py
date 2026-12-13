#!/usr/bin/env python3
"""Pure data model behind ``fleet tui``.

Stdlib only, and side-effect free except for ``read_live_log_tail``, which
only reads attempt logs.  The TUI layer renders whatever these functions
return: provider brand styles, project tabs, state filters, the graph state
(machines, provider slots, directed arrows), arrow animation frames and a
live log tail reader.
"""

import os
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
    "cancelled",
)

ACTIVE_STATES = frozenset({"running", "reviewing", "review_pending", "queued"})

COUNTED_STATUSES = (
    "queued",
    "running",
    "review_pending",
    "reviewing",
    "ready",
    "escalated",
    "rejected",
    "cancelled",
)

# provider alias -> (brand, label, color, nerd font icon, ascii fallback)
_PROVIDER_STYLES = {
    "claude": ("anthropic", "Claude", "#d97757", "\uf0e7", "[C]"),
    "anthropic": ("anthropic", "Claude", "#d97757", "\uf0e7", "[C]"),
    "vibe": ("mistral", "Mistral", "#ff7000", "\uf06d", "[M]"),
    "mistral": ("mistral", "Mistral", "#ff7000", "\uf06d", "[M]"),
    "antigravity": ("gemini", "Gemini", "#4285f4", "\uf005", "[G]"),
    "agy": ("gemini", "Gemini", "#4285f4", "\uf005", "[G]"),
    "gemini": ("gemini", "Gemini", "#4285f4", "\uf005", "[G]"),
}

_OTHER_STYLE = ("other", "unknown", "#94a3b8", "\u25cf", "[?]")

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
    """Brand style for a provider name: ``{"brand", "label", "color", "icon"}``."""
    key = str(provider or "").strip().lower()
    style = _PROVIDER_STYLES.get(key)
    if style is None:
        brand, _, color, icon, fallback = _OTHER_STYLE
        label = str(provider or "unknown")
    else:
        brand, label, color, icon, fallback = style
    return {
        "brand": brand,
        "label": label,
        "color": color,
        "icon": fallback if ascii_only else icon,
    }


def extract_projects(tasks, runners, registered_projects=None):
    """``["all"]`` plus every unique project name, case-insensitively sorted."""
    names = set()
    for task in tasks or []:
        name = (task or {}).get("project")
        if name:
            names.add(str(name))
    for runner in runners or []:
        projects = (runner or {}).get("projects") or {}
        for name in projects:
            if name:
                names.add(str(name))
    for project in registered_projects or []:
        name = project.get("name") if isinstance(project, dict) else project
        if name:
            names.add(str(name))
    return ["all"] + sorted(names, key=str.lower)


def filter_tasks(tasks, project="all", state_filter="all"):
    """Tasks visible on one project tab under one state filter."""
    visible = []
    for task in tasks or []:
        task = task or {}
        if project and project != "all" and task.get("project") != project:
            continue
        status = task.get("status")
        if state_filter and state_filter != "all":
            if state_filter == "active":
                if status not in ACTIVE_STATES:
                    continue
            elif status != state_filter:
                continue
        visible.append(task)
    return visible


def build_graph_state(tasks, runners, projects=None, project="all",
                      state_filter="all", now=None):
    """Normalized graph state for the TUI.

    Returns projects (tabs), active project/state filter, per-status counts
    for the active project, runner machines with provider slots, directed
    arrows for the visible tasks, normalized task summaries and ``now``.
    """
    now = time.time() if now is None else float(now)
    tasks = list(tasks or [])
    runners = list(runners or [])
    project_names = extract_projects(tasks, runners, projects)

    project_tasks = [
        task for task in tasks
        if not project or project == "all" or (task or {}).get("project") == project
    ]
    counts = {status: 0 for status in COUNTED_STATUSES}
    for task in project_tasks:
        status = (task or {}).get("status")
        if status is None:
            continue
        counts[status] = counts.get(status, 0) + 1

    visible = filter_tasks(tasks, project=project, state_filter=state_filter)
    summaries = [_task_summary(task, now) for task in visible]
    machines = _machines(runners, project_tasks, now)
    arrows = [edge for edge in (_arrow(summary) for summary in summaries) if edge]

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


def _task_summary(task, now):
    task = task or {}
    attempts = list(task.get("attempts") or [])
    worker = _latest_attempt(attempts, "worker")
    review = _latest_attempt(attempts, "review")
    verdict = (review or {}).get("verdict")
    verdict = verdict if isinstance(verdict, dict) else {}
    state_since = _state_since(task, attempts)
    return {
        "id": task.get("id"),
        "project": task.get("project"),
        "status": task.get("status"),
        "task": task.get("task") or "",
        "paths": task.get("paths") or "",
        "acceptance": task.get("acceptance") or "",
        "revisions": task.get("revisions") or 0,
        "last_feedback": task.get("last_feedback") or "",
        "worker_runner": (worker or {}).get("runner"),
        "worker_provider": (worker or {}).get("provider"),
        "worker_attempt_id": (worker or {}).get("id"),
        "reviewer_runner": (review or {}).get("runner"),
        "reviewer_provider": (review or {}).get("provider"),
        "reviewer_attempt_id": (review or {}).get("id"),
        "worker_duration_s": _duration_s(worker, now),
        "review_duration_s": _duration_s(review, now),
        "state_since": state_since,
        "age_s": None if state_since is None else max(0.0, now - state_since),
        "verdict": verdict.get("verdict"),
        "verdict_reason": verdict.get("reason"),
        "attempts": attempts,
    }


def _active_attempts(project_tasks, now):
    """``(runner, provider)`` -> active slot info for running/reviewing tasks."""
    active = {}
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
        active[(runner, provider)] = {
            "role": kind,
            "task_id": task.get("id"),
            "attempt_id": attempt.get("id"),
            "status": attempt.get("status") or status,
            "elapsed_s": _duration_s(attempt, now),
        }
    return active


def _machines(runners, project_tasks, now):
    active = _active_attempts(project_tasks, now)
    machines = []
    for runner in runners:
        runner = runner or {}
        name = runner.get("runner")
        health = runner.get("health") or {}
        slots = []
        for provider in runner.get("providers") or []:
            slot = {
                "agent_id": "%s:%s" % (name, provider),
                "runner": name,
                "provider": provider,
                "brand": provider_info(provider)["brand"],
                "role": "idle",
                "task_id": None,
                "attempt_id": None,
                "status": "idle",
                "elapsed_s": None,
            }
            current = active.get((name, provider))
            if current is not None:
                slot.update(current)
            slots.append(slot)
        machines.append({
            "runner": name,
            "arch": runner.get("arch"),
            "online": bool(runner.get("online")),
            "paused": bool(runner.get("paused")),
            "health_ok": bool(health.get("ok")),
            "slots": slots,
        })
    return machines


def _agent(runner, provider, fallback):
    if runner and provider:
        return "%s:%s" % (runner, provider)
    return str(runner or fallback)


def _arrow(task):
    status = task.get("status")
    task_id = task.get("id")
    worker_runner = task.get("worker_runner")
    worker_provider = task.get("worker_provider")
    reviewer_runner = task.get("reviewer_runner")
    reviewer_provider = task.get("reviewer_provider")
    from_agent = _agent(worker_runner, worker_provider, "queue")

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
            "to_agent": _agent(reviewer_runner, reviewer_provider, "reviewer"),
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
