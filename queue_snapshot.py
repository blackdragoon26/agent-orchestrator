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
import os
import socket
import sqlite3
import sys
import time
import urllib.parse

KIND = "agent-fleets"


def snapshot(home, name="shared", max_tasks=50):
    """Build the snapshot document for the queue stored in ``home``."""
    now = time.time()
    return {
        "kind": KIND,
        "hostname": socket.gethostname(),
        "generated_at": now,
        "fleets": [_fleet(os.fspath(home), name, max_tasks, now)],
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

    counts = {}
    for status, count in conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status"):
        counts[status if isinstance(status, str) else str(status)] = int(count)
    total = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])

    activity = _attempt_activity(conn, tables)
    reviewed = _self_reviewed(conn, tables)
    workers = _latest_attempts_by_kind(conn, tables, "worker")
    reviewers = _latest_attempts_by_kind(conn, tables, "review")

    task_cols = _table_columns(conn, "tasks")
    project_expr = "project" if "project" in task_cols else "NULL"
    rows = conn.execute(
        "SELECT id, status, revisions, created, %s FROM tasks "
        "ORDER BY created DESC, id DESC LIMIT ?" % project_expr,
        (max(0, int(max_tasks)),),
    ).fetchall()
    tasks = []
    for task_id, status, revisions, created, project in rows:
        created_at = float(created)
        seen = activity.get(task_id)
        last_activity = created_at if seen is None else max(created_at, seen)
        worker_runner, worker_provider = workers.get(task_id, (None, None))
        reviewer_runner, reviewer_provider = reviewers.get(task_id, (None, None))
        tasks.append({
            "id": task_id,
            "project": project,
            "status": status,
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
        for row_runner, row_id, row_task_id, row_kind, row_provider, row_started in conn.execute(
            "SELECT runner, id, task_id, kind, provider, started FROM attempts "
            "WHERE status = 'launching' ORDER BY started DESC, rowid DESC"
        ):
            active_by_runner.setdefault(row_runner, []).append({
                "attempt_id": row_id,
                "task_id": row_task_id,
                "kind": row_kind,
                "provider": row_provider,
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
    args = parser.parse_args(argv)
    document = snapshot(args.home, name=args.name, max_tasks=args.max_tasks)
    sys.stdout.write(json.dumps(document) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
