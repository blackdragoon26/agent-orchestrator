#!/usr/bin/env python3
"""Safe online daily backup of the shared fleet queue SQLite database.

Copies the live WAL database using SQLite's Online Backup API, verifies that
the resulting copy can be opened and passes PRAGMA integrity_check plus a
read of the tasks table, atomically moves it into place, and prunes older
backups so only the newest ``--keep`` (default 7) remain.

Backups stay on the operator's machines (default ``~/.fleet-queue-backups``),
never inside a git repository.
"""

import argparse
import os
import sqlite3
import sys
import time
import urllib.parse
from contextlib import closing


BACKUP_PREFIX = "queue-"
BACKUP_SUFFIX = ".db"
DEFAULT_DB = "~/.fleet-queue/queue.db"
DEFAULT_DEST = "~/.fleet-queue-backups"
DEFAULT_KEEP = 7


def _inside_git_repo(path):
    """True when ``path`` sits inside a git worktree (``.git`` file or dir)."""
    current = os.path.realpath(path)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def verify_backup(path):
    """Open ``path`` read-only, check integrity, and return the task count.

    Raises RuntimeError (or sqlite3.Error) if the backup cannot be opened or
    fails verification.
    """
    uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(path))
    with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise RuntimeError("integrity_check failed: %r" % (row,))
        count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        return int(count)


def list_backups(dest_dir):
    """Existing backup file paths in ``dest_dir``, oldest first."""
    try:
        names = os.listdir(dest_dir)
    except OSError:
        return []
    matches = [
        name for name in names
        if name.startswith(BACKUP_PREFIX) and name.endswith(BACKUP_SUFFIX)
    ]
    matches.sort()
    return [os.path.join(dest_dir, name) for name in matches]


def prune_backups(dest_dir, keep):
    """Remove the oldest backups in ``dest_dir`` beyond ``keep``; return kept paths."""
    keep = max(1, int(keep))
    paths = list_backups(dest_dir)
    excess = len(paths) - keep
    if excess > 0:
        for stale in paths[:excess]:
            try:
                os.unlink(stale)
            except OSError:
                pass
        paths = paths[excess:]
    return paths


def backup_queue(db_path, dest_dir, keep=DEFAULT_KEEP, now=None, allow_in_repo=False):
    """Make one verified online backup of ``db_path`` into ``dest_dir``.

    Returns ``{"path": str, "tasks": int, "kept": int}``.
    """
    src_path = os.path.abspath(os.path.expanduser(str(db_path)))
    dest = os.path.abspath(os.path.expanduser(str(dest_dir)))
    if not os.path.isfile(src_path):
        raise FileNotFoundError("queue database not found: %s" % src_path)
    if not allow_in_repo and _inside_git_repo(dest):
        raise ValueError("refusing to store backups inside a git repository: %s" % dest)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    os.chmod(dest, 0o700)

    ts = time.time() if now is None else float(now)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
    final_name = "%s%s%s" % (BACKUP_PREFIX, stamp, BACKUP_SUFFIX)
    final_path = os.path.join(dest, final_name)
    seq = 1
    while os.path.exists(final_path):
        final_name = "%s%s-%02d%s" % (BACKUP_PREFIX, stamp, seq, BACKUP_SUFFIX)
        final_path = os.path.join(dest, final_name)
        seq += 1
    tmp_path = final_path + ".tmp"

    try:
        # Create temp file 0600 before SQLite writes to it.
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(src_path, timeout=30.0)) as src, \
                closing(sqlite3.connect(tmp_path, timeout=30.0)) as dst:
            src.backup(dst)
            dst.commit()
        task_count = verify_backup(tmp_path)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, final_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise

    kept = prune_backups(dest, keep)
    return {"path": final_path, "tasks": task_count, "kept": len(kept)}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="queue_backup.py",
        description="Safe online daily backup of the shared fleet queue database",
    )
    parser.add_argument("--db", default=DEFAULT_DB,
                        help="path to live queue.db (default: %s)" % DEFAULT_DB)
    parser.add_argument("--dest", default=DEFAULT_DEST,
                        help="backup directory outside any repo (default: %s)" % DEFAULT_DEST)
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                        help="number of recent backups to retain (default: %d)" % DEFAULT_KEEP)
    args = parser.parse_args(argv)
    if args.keep < 1:
        sys.stderr.write("queue_backup: --keep must be >= 1\n")
        return 2
    try:
        result = backup_queue(args.db, args.dest, keep=args.keep)
    except Exception as error:
        sys.stderr.write("queue_backup: %s\n" % error)
        return 1
    sys.stdout.write("backup ok: %s (tasks=%d, kept=%d)\n" % (
        result["path"], result["tasks"], result["kept"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
