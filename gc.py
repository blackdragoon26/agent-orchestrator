#!/usr/bin/env python3
"""gc - prune old attempt directories from FLEET_HOME.

fleet.py keeps one directory per attempt under FLEET_HOME/attempts
(worker_* and review_*) holding the launch receipt, the exit receipt and,
for candidates, a copy of candidate.patch. Once the attempt is over and its
task has reached a terminal state, that directory is only disk usage, with
one exception: `fleet.py export` reads the patch path recorded in the newest
`patches` row for a task, and that file lives in the attempt directory the
patch was captured in. So that one directory per task is protected. The
second copy of the patch that a review attempt keeps, and patches superseded
by a later revision, are collectable like anything else.

A directory is KEPT when any of these holds, in this order:
  1. it is not a plain directory (a file, or a symlink we will not follow);
  2. the attempt or its task is unknown to the controller database;
  3. the attempt is still launching, so a process may own the directory;
  4. the task is not terminal: queued, running, reviewing, or a state this
     tool does not know;
  5. the task is ready and this directory holds the patch `fleet.py export`
     reads for it - export never clears that path and a ready task never
     leaves that state, so the artifact stays until the human drops it;
  6. its last activity is newer than the cutoff.

The cutoff is held at least one work limit back from now, so shrinking DAYS
cannot reach a directory a worker or reviewer may still be writing: a
controller killed mid-run leaves no timeout behind, and reconcile can hand
gc the attempt of a process that is still running.

An attempt left ambiguous by a crash is collectable like any other once its
task is terminal and it is past the cutoff: the escalation lives on in the
database row.

Age is measured from the newest of the recorded attempt timestamps and the
mtimes of the directory and the entries directly inside it, so a directory
touched after its row was written is not mistaken for an old one. A
directory we cannot date at all is kept. Ages are counted back from now, not
from the cutoff.

The database is opened read-only, and the artifact is identified by its
resolved path and, failing that, by its attempt directory name, so a
differently spelled FLEET_HOME cannot hide it. When the patches table cannot
be read, nothing is deleted. Dry run by default: printing what would go,
deleting needs --apply. No network.

Usage:
  gc.py [DAYS] [--apply | --dry-run] [--verbose] [--home PATH]

Env:
  FLEET_HOME   state dir (default ~/.fleet)
"""
import argparse
import os
import shutil
import sqlite3
import stat
import sys
import time
from pathlib import Path

DEFAULT_DAYS = 7.0
SECONDS_PER_DAY = 86400.0
# task.status: queued -> running -> (reviewing) -> ready | rejected | escalated
TERMINAL_TASK = {"ready", "rejected", "escalated"}
# attempt.status: launching | done | ambiguous
LIVE_ATTEMPT = {"launching"}
EXPORT_SOURCE_STATUS = "ready"


# ---------- paths ----------
def default_home():
    return Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet")).expanduser()


def norm(path):
    """Canonical path: expanded, absolute, symlinks resolved.

    fleet.py records the patch path as a plain string built from FLEET_HOME,
    which may be spelled differently in our process (`~`, a relative value, a
    symlinked parent). Resolving both sides keeps the comparison honest.
    """
    return os.path.realpath(os.path.expanduser(str(path)))


def inside(child, parent):
    """True when `child` lies under `parent` once both are canonical."""
    child, parent = norm(child), norm(parent)
    return child == parent or child.startswith(parent + os.sep)


# ---------- database ----------
def connect_ro(db_path):
    """Read-only handle on the controller database, or None when it is absent."""
    if not Path(db_path).is_file():
        return None
    try:
        conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro",
                               uri=True, timeout=10)
    except sqlite3.Error as e:
        print(f"warning: cannot open {db_path} ({e})", file=sys.stderr)
        return None
    conn.row_factory = sqlite3.Row
    return conn


def load_rows(conn, table, sql, key="id"):
    """Rows of `sql` keyed by `key`, or None when the table cannot be read."""
    if conn is None:
        print(f"warning: no controller database; {table} rows are unknown",
              file=sys.stderr)
        return None
    try:
        return {r[key]: dict(r) for r in conn.execute(sql)}
    except sqlite3.Error as e:
        print(f"warning: cannot read {table} ({e})", file=sys.stderr)
        return None


def load_tasks(conn):
    """Task rows by id. Unreadable means unknown, which keeps their attempts."""
    return load_rows(conn, "tasks", "SELECT id, status, created FROM tasks") or {}


def load_attempts(conn):
    return load_rows(conn, "attempts",
                     "SELECT id, task_id, kind, status, started, ended FROM attempts") or {}


def load_export_sources(conn):
    """The patch path `fleet.py export` would read, per task, or None if unknown.

    export takes the newest patches row for a task (ORDER BY rowid DESC), so
    later rows replace earlier ones here too. A row with no path yields None:
    we know the task has an artifact but not where it is, so all of its
    attempt directories are kept. When the table itself cannot be read the
    whole result is None and the caller refuses to prune.
    """
    rows = load_rows(conn, "patches", "SELECT task_id, path FROM patches ORDER BY rowid",
                     key="task_id")
    if rows is None:
        return None
    return {task_id: (norm(row["path"]) if row.get("path") else None)
            for task_id, row in rows.items()}


def load_work_limit(conn):
    """Longest work limit any task allows, in seconds; 0 when unknown."""
    if conn is None:
        return 0.0
    try:
        row = conn.execute("SELECT MAX(work_limit) AS m FROM tasks").fetchone()
    except sqlite3.Error:
        return 0.0
    return float(row["m"]) if row and row["m"] else 0.0


# ---------- filesystem ----------
def is_plain_dir(path):
    """True only for a real directory: files and symlinks are left alone."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def stamps(path):
    """mtimes of the directory and of the entries directly inside it."""
    try:
        seen = [os.lstat(path).st_mtime]
    except OSError:
        return []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    seen.append(os.lstat(entry.path).st_mtime)
                except OSError:
                    pass
    except OSError:
        pass
    return seen


def last_activity(path, attempt):
    """Newest timestamp attributable to a directory, or None when undatable."""
    seen = stamps(path)
    for key in ("started", "ended"):
        value = (attempt or {}).get(key)
        if isinstance(value, (int, float)):
            seen.append(float(value))
    return max(seen) if seen else None


def dir_size(path):
    """Bytes held by a directory tree, without following symlinks."""
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += dir_size(entry.path)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


# ---------- reporting ----------
def fmt_age(seconds):
    """Compact duration for a report line; never negative."""
    seconds = max(0.0, seconds)
    if seconds >= SECONDS_PER_DAY:
        return f"{seconds / SECONDS_PER_DAY:.1f}d"
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 60:.1f}m"


def fmt_size(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


# ---------- decision ----------
def is_export_source(path, source):
    """True when `path` is the directory export reads the patch from.

    `source` is the recorded patch file (`<attempt dir>/candidate.patch`), so
    the directory to protect is its parent. The canonical paths settle the
    normal case. When the recorded path was written by a controller started
    in another directory, it cannot be canonicalised here, so the attempt
    directory name - a primary key, and unique per row - settles it instead.
    """
    source_dir = os.path.dirname(norm(source))
    return source_dir == norm(path) or os.path.basename(source_dir) == Path(path).name


def judge(name, path, attempts, tasks, export_sources, cutoff, now):
    """Decide one directory. Returns (keep, reason) with a human-readable reason."""
    if not is_plain_dir(path):
        return True, "not a plain directory"

    attempt = attempts.get(name)
    if attempt is None:
        return True, "attempt unknown to the database"

    task_id = attempt.get("task_id")
    task = tasks.get(task_id)
    if task is None:
        return True, f"task {task_id} unknown to the database"

    if attempt.get("status") in LIVE_ATTEMPT:
        return True, f"attempt still {attempt['status']}"

    status = task.get("status")
    if status not in TERMINAL_TASK:
        return True, f"task {task_id} is {status or 'in an unknown state'}, not terminal"

    if status == EXPORT_SOURCE_STATUS and task_id in export_sources:
        source = export_sources[task_id]
        if source is None:
            return True, f"patch path for {task_id} is unrecorded, keeping every attempt"
        if is_export_source(path, source):
            return True, f"export source for task {task_id}"

    activity = last_activity(path, attempt)
    if activity is None:
        return True, "cannot date it"
    age = now - activity
    if activity > cutoff:
        return True, f"last activity {fmt_age(age)} ago, inside the cutoff"
    return False, f"idle {fmt_age(age)}, task {task_id} {status}"


def collect(attempts_dir, tasks, attempts, export_sources, cutoff, now):
    """Split attempt directories into (doomed, kept) lists of (name, path, reason)."""
    doomed, kept = [], []
    try:
        entries = sorted(Path(attempts_dir).iterdir(), key=lambda p: p.name)
    except OSError as e:
        print(f"warning: cannot list {attempts_dir} ({e})", file=sys.stderr)
        return doomed, kept
    for path in entries:
        keep, reason = judge(path.name, path, attempts, tasks, export_sources, cutoff, now)
        (kept if keep else doomed).append((path.name, path, reason))
    return doomed, kept


# ---------- main ----------
def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="gc.py", description="Prune old attempt directories from FLEET_HOME.")
    ap.add_argument("days", nargs="?", type=float, default=DEFAULT_DAYS,
                    help=f"age in days past which a dead attempt goes (default {DEFAULT_DAYS:g})")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="delete the listed directories instead of listing them")
    mode.add_argument("--dry-run", action="store_true",
                      help="list only, change nothing (the default)")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="also explain each directory that is kept")
    ap.add_argument("--home", help="state dir (default: $FLEET_HOME or ~/.fleet)")
    args = ap.parse_args(argv)

    if not args.days > 0:
        ap.error("days must be a positive number")

    home = Path(args.home).expanduser() if args.home else default_home()
    attempts_dir = home / "attempts"
    if not is_plain_dir(attempts_dir):
        print(f"nothing to do: {attempts_dir} is not a directory")
        return 0

    now = time.time()
    asked = now - args.days * SECONDS_PER_DAY
    conn = connect_ro(home / "fleet.db")
    have_db = conn is not None
    try:
        tasks = load_tasks(conn)
        attempts = load_attempts(conn)
        export_sources = load_export_sources(conn)
        work_limit = load_work_limit(conn)
    finally:
        if conn is not None:
            conn.close()

    if export_sources is None:
        if not have_db:
            print(f"no controller database at {home / 'fleet.db'}: every attempt "
                  f"is unknown, so nothing is collectable")
            return 0
        print("refusing to prune: the patches table cannot be read, so the "
              "artifacts fleet.py export needs cannot be identified",
              file=sys.stderr)
        return 2

    cutoff = min(asked, now - work_limit) if work_limit > 0 else asked
    held = cutoff < asked
    printable = time.strftime("%Y-%m-%d %H:%M", time.localtime(cutoff))

    print(f"fleet gc: {attempts_dir}")
    print(f"cutoff: {printable} ({args.days:g}d)"
          + (f", held a work limit of {fmt_age(work_limit)} back from now"
             if held else ""))
    doomed, kept = collect(attempts_dir, tasks, attempts, export_sources, cutoff, now)
    print(f"scanned {len(doomed) + len(kept)} entries: "
          f"{len(doomed)} collectable, {len(kept)} kept")

    if args.verbose:
        for name, _path, reason in kept:
            print(f"keep  {name:24} {reason}")

    if not doomed:
        print("nothing older than the cutoff is collectable")
        return 0

    reclaimed = 0
    failures = 0
    verb = "removed" if args.apply else "would remove"
    for name, path, reason in doomed:
        size = dir_size(path)
        if args.apply:
            if not inside(path, attempts_dir):
                print(f"skip  {name:24} outside {attempts_dir}", file=sys.stderr)
                failures += 1
                continue
            try:
                shutil.rmtree(path)
            except OSError as e:
                print(f"failed to remove {name}: {e}", file=sys.stderr)
                failures += 1
                continue
        reclaimed += size
        print(f"{verb} {name:24} {fmt_size(size):>9}  {reason}")

    total = f"{len(doomed) - failures} directories, {fmt_size(reclaimed)}"
    if args.apply:
        print(f"removed {total}")
    else:
        print(f"would reclaim {total}; dry run, nothing deleted "
              f"(rerun with --apply to delete)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
