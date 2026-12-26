#!/usr/bin/env python3
"""Print a read-only snapshot of the shared fleet queue for the control dashboard.

The snapshot has the same document shape as Myprod's
``tools/fleet/agent_reporter.py`` reports::

    {"kind": "agent-fleets", "hostname": "...", "generated_at": 1700000000.0,
     "fleets": [FLEET]}

A fleet home is a directory holding ``queue.db`` (the tables ``tasks``,
``attempts``, ``runners``, ``paused_runners`` and ``provider_benches`` written
by queue_store.py). The database is only ever opened through a sqlite3
``mode=ro`` URI: nothing inside the home is created, moved or written, and the
queue.db bytes are unchanged by a snapshot.

The dashboard never receives task text, acceptance commands, paths, patches or
tokens: task entries carry only id, project, status, revisions, timestamps,
worker/reviewer runner and provider metadata, self-review status and an
always-empty summary.

Usage::

    python3 queue_snapshot.py --home DIR [--name NAME] [--max-tasks N]

or importable::

    snapshot(home, name="shared", max_tasks=50) -> dict
"""

import argparse
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
import urllib.parse

import fleet_ai_config
import redact

KIND = "agent-fleets"
ACTIVE_TURNS_NAME = "active_turns.json"
ACTIVE_TURN_STALE_SECONDS = 8 * 3600
SHORT_NAME_LIMIT = 120
#: ``queue_store.expire_leases`` escalates a task once its ``interruptions``
#: count plus the dead attempts it just reclaimed reaches this limit. The
#: snapshot uses the same number, so a dead runner reads exactly as the sweep
#: would write it.
ESCALATE_AFTER_INTERRUPTIONS = 2

_MACHINE_NAMES = {
    "openclaw-server": "worker1",
    "oracle-worker-1": "worker1",
    "oracle-main-fleet": "oracle-main",
    "vivobook": "vivobook",
}

_PROVIDER_BINS = {
    "antigravity": "agy",
    "vibe": "vibe",
    "claude": "claude",
}


def _readable_machine(name):
    text = " ".join(str(name or "").split())
    if not text:
        return ""
    return _MACHINE_NAMES.get(text.casefold(), text)


def _default_cockpit_home():
    env_home = (os.environ.get("FLEET_COCKPIT_HOME") or "").strip()
    if env_home:
        return os.path.expanduser(env_home)
    return os.path.expanduser("~/.fleet-cockpit")


def _pid_alive(pid):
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


def _chat_providers(catalog, search_path=None):
    """Providers serving ``boss`` whose CLI binary is ready on this machine."""
    if search_path is None:
        raw_path = os.environ.get("PATH") or ""
        parts = [p for p in raw_path.split(os.pathsep) if p]
        local_bin = os.path.expanduser("~/.local/bin")
        if local_bin not in parts:
            parts.append(local_bin)
        effective_path = os.pathsep.join(parts)
    else:
        effective_path = str(search_path)
    ready = []
    for provider in fleet_ai_config.providers_for(catalog, "boss"):
        binary = _PROVIDER_BINS.get(provider, provider)
        if binary and shutil.which(binary, path=effective_path):
            ready.append(provider)
    return ready


def _active_chat_turns(cockpit_home, now):
    """Read live chat turns strictly read-only, exposing only provider and model."""
    if not cockpit_home:
        return []
    path = os.path.join(os.fspath(cockpit_home), ACTIVE_TURNS_NAME)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    turns = doc.get("turns") if isinstance(doc, dict) else None
    if not isinstance(turns, dict):
        return []
    rows = []
    for entry in turns.values():
        if not isinstance(entry, dict):
            continue
        if not entry.get("thinking", True):
            continue
        if entry.get("finished_at") is not None:
            continue
        pid = entry.get("pid")
        if pid is not None and not _pid_alive(pid):
            continue
        updated = entry.get("updated")
        if updated is not None:
            try:
                updated_val = float(updated)
            except (TypeError, ValueError):
                updated_val = None
            if (updated_val is not None and math.isfinite(updated_val)
                    and (now - updated_val) > ACTIVE_TURN_STALE_SECONDS):
                continue
        raw_provider = str(entry.get("provider") or "").strip()
        provider = (fleet_ai_config.canonical_provider(raw_provider)
                    if raw_provider else None)
        raw_model = str(entry.get("model") or "").strip()
        model = redact.sanitize_line(raw_model, limit=120).strip() or None if raw_model else None
        if not provider and not model:
            continue
        try:
            started_at = float(entry.get("started_at") or 0.0)
        except (TypeError, ValueError):
            started_at = 0.0
        rows.append((started_at, provider or "", model or "",
                     {"provider": provider, "model": model}))
    rows.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in rows]


def _ai_block(cockpit_home=None, chat_runner=None, now=None,
              chat_providers=None, search_path=None):
    """Top-level ``ai`` block read fresh from disk: catalog, defaults, projects, chat."""
    now = time.time() if now is None else float(now)
    resolved_home = (_default_cockpit_home() if cockpit_home is None
                     else os.fspath(cockpit_home))
    catalog = fleet_ai_config.load_catalog(resolved_home)
    settings = fleet_ai_config.load_settings(resolved_home, catalog)
    runner_name = _readable_machine(
        chat_runner if chat_runner is not None else socket.gethostname()
    )
    providers = (list(chat_providers) if chat_providers is not None
                 else _chat_providers(catalog, search_path=search_path))
    return {
        "catalog": catalog,
        "defaults": settings["defaults"],
        "projects": settings["projects"],
        "chat": {
            "role": "boss",
            "runner": runner_name,
            "providers": providers,
            "active": _active_chat_turns(resolved_home, now),
        },
    }


_BARE_BEARER_RE = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)


def _sanitize_short_name(value):
    """One safe short task name (no control chars, keys or tokens), or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    scrubbed = _BARE_BEARER_RE.sub("[REDACTED:bearer-token]", value)
    cleaned = redact.sanitize_line(scrubbed, limit=SHORT_NAME_LIMIT).strip()
    return cleaned or None


def _resolve_attempt_model(raw_model, task_ai_raw, kind, provider):
    """Best-known model for an active attempt: stored column, else task AI config."""
    if isinstance(raw_model, str) and raw_model.strip():
        return raw_model.strip()
    if isinstance(task_ai_raw, str) and task_ai_raw.strip():
        try:
            parsed = json.loads(task_ai_raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            role = "critic" if kind == "review" else "worker"
            entry = parsed.get(role)
            if isinstance(entry, dict):
                canon_attempt = fleet_ai_config.canonical_provider(provider)
                canon_wanted = fleet_ai_config.canonical_provider(entry.get("provider"))
                if canon_wanted and canon_wanted == canon_attempt:
                    model = entry.get("model")
                    if isinstance(model, str) and model.strip():
                        return model.strip()
                elif (canon_wanted
                      and canon_attempt == fleet_ai_config.FALLBACK["provider"]):
                    return fleet_ai_config.FALLBACK["model"]
    return None


def snapshot(home, name="shared", max_tasks=50, cockpit_home=None,
             chat_runner=None, chat_providers=None, search_path=None):
    """Build the snapshot document for the queue stored in ``home``."""
    now = time.time()
    hostname = socket.gethostname()
    return {
        "kind": KIND,
        "hostname": hostname,
        "generated_at": now,
        "fleets": [_fleet(os.fspath(home), name, max_tasks, now)],
        "ai": _ai_block(
            cockpit_home=cockpit_home,
            chat_runner=chat_runner if chat_runner is not None else hostname,
            now=now,
            chat_providers=chat_providers,
            search_path=search_path,
        ),
    }


def _fleet(home, name, max_tasks, now):
    db_path = os.path.join(home, "queue.db")
    if not os.path.isfile(db_path):
        return _unavailable(name, "queue.db not found")
    try:
        conn = sqlite3.connect(_read_only_uri(db_path), uri=True, timeout=5)
    except sqlite3.Error as exc:
        return _unavailable(name, "cannot open queue.db: %s" % _one_line(exc))
    try:
        return _available(conn, name, max_tasks, now)
    except sqlite3.Error as exc:
        return _unavailable(name, "cannot read queue.db: %s" % _one_line(exc))
    finally:
        conn.close()


def _unavailable(name, message):
    return {
        "name": name,
        "available": False,
        "error": message,
        "counts": {},
        "total_tasks": 0,
        "tasks": [],
        "live": [],
        "runners": [],
        "benches": [],
    }


def _read_only_uri(path):
    return "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(path), safe="/")


def _tables(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _table_columns(conn, table):
    return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _parse_list(raw):
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def _available(conn, name, max_tasks, now):
    tables = _tables(conn)
    if "tasks" not in tables:
        raise sqlite3.OperationalError("no tasks table")

    task_cols = _table_columns(conn, "tasks")
    expired = _expired_statuses(conn, tables, task_cols, now)

    counts = {}
    for status, count in conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status"):
        counts[status if isinstance(status, str) else str(status)] = int(count)
    for stored, shown in expired.values():
        remaining = counts.get(stored, 0) - 1
        if remaining > 0:
            counts[stored] = remaining
        else:
            counts.pop(stored, None)
        counts[shown] = counts.get(shown, 0) + 1
    total = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])

    activity = _attempt_activity(conn, tables)
    reviewed = _self_reviewed(conn, tables)
    workers = _latest_attempts_by_kind(conn, tables, "worker")
    reviewers = _latest_attempts_by_kind(conn, tables, "review")

    project_expr = "project" if "project" in task_cols else "NULL"
    short_name_expr = "short_name" if "short_name" in task_cols else "NULL"
    rows = conn.execute(
        "SELECT id, status, revisions, created, %s, %s FROM tasks "
        "ORDER BY created DESC, id DESC LIMIT ?" % (project_expr, short_name_expr),
        (max(0, int(max_tasks)),),
    ).fetchall()
    tasks = []
    for task_id, status, revisions, created, project, short_name in rows:
        created_at = float(created)
        seen = activity.get(task_id)
        last_activity = created_at if seen is None else max(created_at, seen)
        worker_runner, worker_provider = workers.get(task_id, (None, None))
        reviewer_runner, reviewer_provider = reviewers.get(task_id, (None, None))
        reclaimed = expired.get(task_id)
        tasks.append({
            "id": task_id,
            "project": project,
            "short_name": _sanitize_short_name(short_name),
            "status": status if reclaimed is None else reclaimed[1],
            "revisions": int(revisions),
            "created": created_at,
            "last_activity": last_activity,
            "summary": "",
            "self_reviewed": reviewed.get(task_id),
            "worker_runner": worker_runner,
            "worker_provider": worker_provider,
            "reviewer_runner": reviewer_runner,
            "reviewer_provider": reviewer_provider,
        })
    return {
        "name": name,
        "available": True,
        "counts": counts,
        "total_tasks": total,
        "tasks": tasks,
        "live": [],
        "runners": _runners(conn, tables, now),
        "benches": _benches(conn, tables, now),
    }


def _reclaimed_status(status, cancel_requested, interruptions, dead):
    """The status ``queue_store.expire_leases`` writes after ``dead`` attempts
    of this task died with the task in ``status``."""
    if cancel_requested:
        return "cancelled"
    if int(interruptions or 0) + int(dead) >= ESCALATE_AFTER_INTERRUPTIONS:
        return "escalated"
    return "review_pending" if status == "reviewing" else "queued"


def _expired_statuses(conn, tables, task_cols, now):
    """task_id -> (stored status, effective status) for every ``running`` or
    ``reviewing`` task whose live attempt is gone or whose lease ran out while
    no write path ran ``expire_leases``.

    The snapshot opens queue.db read-only and never reclaims a lease, so it
    reports what that sweep would have written instead of the stale row a dead
    runner left behind: ``cancel_requested`` cancels, ``interruptions`` plus the
    reclaimed attempts escalates at ``ESCALATE_AFTER_INTERRUPTIONS``, and
    anything else falls back to ``queued`` (``review_pending`` for a review).
    A task keeps its status when it still has a live attempt whose lease has not
    run out, or when the lease cannot be read at all.
    """
    if "attempts" not in tables:
        return {}
    attempt_cols = _table_columns(conn, "attempts")
    live = "ended IS NULL" if "ended" in attempt_cols else "status = 'launching'"
    lease_expr = "lease_expires" if "lease_expires" in attempt_cols else "NULL"
    now = float(now)
    live_tasks = set()
    running_lease = set()
    dead = {}
    for task_id, lease in conn.execute(
            "SELECT task_id, %s FROM attempts WHERE %s" % (lease_expr, live)):
        live_tasks.add(task_id)
        if lease is None:
            continue
        if float(lease) >= now:
            running_lease.add(task_id)   # the runner is alive: nothing to reclaim
        else:
            dead[task_id] = dead.get(task_id, 0) + 1
    cancel_expr = "cancel_requested" if "cancel_requested" in task_cols else "0"
    interrupts_expr = "interruptions" if "interruptions" in task_cols else "0"
    expired = {}
    for task_id, status, cancel_requested, interruptions in conn.execute(
            "SELECT id, status, %s, %s FROM tasks "
            "WHERE status IN ('running', 'reviewing')"
            % (cancel_expr, interrupts_expr)):
        if task_id in running_lease:
            continue
        if task_id in live_tasks and task_id not in dead:
            continue              # a live attempt whose lease cannot be read
        expired[task_id] = (
            status,
            _reclaimed_status(status, cancel_requested, interruptions,
                              dead.get(task_id, 0)))
    return expired


def _attempt_activity(conn, tables):
    """task_id -> the latest started/ended stamp over all of its attempts."""
    activity = {}
    if "attempts" not in tables:
        return activity
    for task_id, started, ended in conn.execute(
            "SELECT task_id, started, ended FROM attempts"):
        stamp = activity.get(task_id)
        for value in (started, ended):
            if value is None:
                continue
            value = float(value)
            if stamp is None or value > stamp:
                stamp = value
        activity[task_id] = stamp
    return activity


def _parse_verdict(raw):
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _self_reviewed(conn, tables):
    """task_id -> the self_review flag of the task's latest review attempt that
    has a verdict (True/False), or None when there is none."""
    reviewed = {}
    if "attempts" not in tables:
        return reviewed
    for task_id, verdict, self_review in conn.execute(
            "SELECT task_id, verdict, self_review FROM attempts WHERE kind = 'review' "
            "ORDER BY started DESC, rowid DESC"):
        if task_id in reviewed or _parse_verdict(verdict) is None:
            continue
        reviewed[task_id] = None if self_review is None else bool(self_review)
    return reviewed


def _latest_attempts_by_kind(conn, tables, kind):
    """task_id -> (runner, provider) of the task's latest attempt of ``kind``."""
    latest = {}
    if "attempts" not in tables:
        return latest
    for task_id, runner, provider in conn.execute(
        "SELECT task_id, runner, provider FROM attempts WHERE kind = ? "
        "ORDER BY started DESC, rowid DESC",
        (kind,),
    ):
        if task_id not in latest:
            latest[task_id] = (runner, provider)
    return latest


def _runners(conn, tables, now):
    """The same entries QueueStore.list_runners() returns, read directly."""
    meta = {}
    if "runners" in tables:
        runner_cols = _table_columns(conn, "runners")
        select_cols = [
            "runner",
            "last_seen" if "last_seen" in runner_cols else "NULL",
            "arch" if "arch" in runner_cols else "NULL",
            "providers" if "providers" in runner_cols else "NULL",
            "roles" if "roles" in runner_cols else "NULL",
            "mem_available_mb" if "mem_available_mb" in runner_cols else "NULL",
            "mem_total_mb" if "mem_total_mb" in runner_cols else "NULL",
            "load1" if "load1" in runner_cols else "NULL",
            "cpu_count" if "cpu_count" in runner_cols else "NULL",
        ]
        for (runner, last_seen, arch, providers, roles,
             mem_available_mb, mem_total_mb, load1, cpu_count) in conn.execute(
            "SELECT %s FROM runners" % ", ".join(select_cols)
        ):
            meta[runner] = {
                "last_seen": last_seen,
                "arch": arch if isinstance(arch, str) else None,
                "providers": _parse_list(providers),
                "roles": _parse_list(roles),
                "mem_available_mb": mem_available_mb,
                "mem_total_mb": mem_total_mb,
                "load1": load1,
                "cpu_count": cpu_count,
            }
    paused = set()
    if "paused_runners" in tables:
        for (runner,) in conn.execute("SELECT runner FROM paused_runners"):
            paused.add(runner)
    active_by_runner = {}
    if "attempts" in tables:
        attempt_cols = _table_columns(conn, "attempts")
        model_expr = "a.model" if "model" in attempt_cols else "NULL"
        task_cols = _table_columns(conn, "tasks") if "tasks" in tables else set()
        if "tasks" in tables and "ai" in task_cols:
            query = (
                "SELECT a.runner, a.id, a.task_id, a.kind, a.provider, %s, t.ai, a.started "
                "FROM attempts a LEFT JOIN tasks t ON t.id = a.task_id "
                "WHERE a.status = 'launching' ORDER BY a.started DESC, a.rowid DESC"
                % model_expr
            )
        else:
            query = (
                "SELECT a.runner, a.id, a.task_id, a.kind, a.provider, %s, NULL, a.started "
                "FROM attempts a WHERE a.status = 'launching' "
                "ORDER BY a.started DESC, a.rowid DESC" % model_expr
            )
        for (row_runner, row_id, row_task_id, row_kind, row_provider,
             row_model, row_task_ai, row_started) in conn.execute(query):
            active_by_runner.setdefault(row_runner, []).append({
                "attempt_id": row_id,
                "task_id": row_task_id,
                "kind": row_kind,
                "provider": row_provider,
                "model": _resolve_attempt_model(
                    row_model, row_task_ai, row_kind, row_provider
                ),
                "started": None if row_started is None else float(row_started),
            })
    runners = []
    for name in sorted(set(meta) | paused):
        info = meta.get(name)
        last_seen = info["last_seen"] if info is not None else None
        active = active_by_runner.get(name, [])
        current = active[0] if active else None
        runners.append({
            "runner": name,
            "last_seen": last_seen,
            "online": bool(last_seen is not None and (now - float(last_seen)) <= 90.0),
            "paused": name in paused,
            "arch": info["arch"] if info is not None else None,
            "providers": info["providers"] if info is not None else None,
            "roles": info["roles"] if info is not None else None,
            "mem_available_mb": info["mem_available_mb"] if info is not None else None,
            "mem_total_mb": info["mem_total_mb"] if info is not None else None,
            "load1": info["load1"] if info is not None else None,
            "cpu_count": info["cpu_count"] if info is not None else None,
            "attempt_id": current["attempt_id"] if current is not None else None,
            "task_id": current["task_id"] if current is not None else None,
            "kind": current["kind"] if current is not None else None,
            "provider": current["provider"] if current is not None else None,
            "active_attempts": active,
        })
    return runners


def _benches(conn, tables, now):
    if "provider_benches" not in tables:
        return []
    return [
        {"provider": provider, "until": float(until)}
        for provider, until in conn.execute(
            "SELECT provider, bench_until FROM provider_benches "
            "WHERE bench_until > ? ORDER BY provider",
            (now,),
        )
    ]


def _one_line(value):
    return " ".join(str(value).split())


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="queue_snapshot.py",
        description="Print a read-only snapshot of the shared fleet queue as JSON.")
    parser.add_argument("--home", required=True,
                        help="directory holding queue.db")
    parser.add_argument("--name", default="shared",
                        help="fleet name in the document (default shared)")
    parser.add_argument("--max-tasks", type=int, default=50,
                        help="maximum tasks in the snapshot (default 50)")
    parser.add_argument("--cockpit-home", default=None,
                        help="directory holding ai_settings.json and active_turns.json (read-only)")
    parser.add_argument("--chat-runner", default=None,
                        help="runner name of the machine hosting the chat")
    args = parser.parse_args(argv)
    document = snapshot(args.home, name=args.name, max_tasks=args.max_tasks,
                        cockpit_home=args.cockpit_home,
                        chat_runner=args.chat_runner)
    sys.stdout.write(json.dumps(document) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
