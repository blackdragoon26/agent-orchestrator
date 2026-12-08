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
tokens: task entries carry only id, status, revisions, timestamps and an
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

    rows = conn.execute(
        "SELECT id, status, revisions, created FROM tasks "
        "ORDER BY created DESC, id DESC LIMIT ?",
        (max(0, int(max_tasks)),),
    ).fetchall()
    tasks = []
    for task_id, status, revisions, created in rows:
        created_at = float(created)
        seen = activity.get(task_id)
        last_activity = created_at if seen is None else max(created_at, seen)
        tasks.append({
            "id": task_id,
            "status": status,
            "revisions": int(revisions),
            "created": created_at,
            "last_activity": last_activity,
            "summary": "",
            "self_reviewed": reviewed.get(task_id),
        })
    return {
        "name": name,
        "available": True,
        "counts": counts,
        "total_tasks": total,
        "tasks": tasks,
        "live": [],
        "runners": _runners(conn, tables),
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


def _runners(conn, tables):
    """The same entries QueueStore.list_runners() returns, read directly."""
    seen = {}
    if "runners" in tables:
        for runner, last_seen in conn.execute("SELECT runner, last_seen FROM runners"):
            seen[runner] = last_seen
    paused = set()
    if "paused_runners" in tables:
        for (runner,) in conn.execute("SELECT runner FROM paused_runners"):
            paused.add(runner)
    runners = []
    for name in sorted(set(seen) | paused):
        attempt_id = task_id = None
        if "attempts" in tables:
            row = conn.execute(
                "SELECT id, task_id FROM attempts "
                "WHERE runner = ? AND status = 'launching' "
                "ORDER BY started DESC, rowid DESC LIMIT 1",
                (name,),
            ).fetchone()
            if row is not None:
                attempt_id, task_id = row
        runners.append({
            "runner": name,
            "last_seen": seen.get(name),
            "paused": name in paused,
            "attempt_id": attempt_id,
            "task_id": task_id,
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
