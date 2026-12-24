#!/usr/bin/env python3
"""Local snapshot cache for ``fleet tui``.

Dependency-free (stdlib only): no client, no network, no settings.  The TUI
loads the last snapshot at startup so the first paint is instant, and the
background fetcher rewrites it after every successful refresh, so the next
launch opens on the previous state.

The cache lives in ``~/.cache/fleet-tui`` (override with
``$FLEET_TUI_CACHE_DIR``) so it is easy to wipe: ``rm -rf ~/.cache/fleet-tui``.

Only the raw queue payloads are stored -- the task, runner and project lists
exactly as the client returned them -- plus a ``fetched_at`` epoch.  A token,
a URL with credentials or an environment dump never belongs in here.

Snapshot file (``snapshot.json`` inside the cache dir)::

    {"version": 1, "fetched_at": <epoch float>, "tasks": [...],
     "runners": [...], "projects": [...]}

Writes are atomic (temp file in the same directory, then ``os.replace``), so a
reader never sees a half-written file and a failed write leaves the previous
snapshot in place.  Nothing in this module ever raises.
"""

import json
import os
import tempfile

__all__ = ["SNAPSHOT_VERSION", "SNAPSHOT_NAME", "cache_dir", "load_snapshot", "save_snapshot"]

SNAPSHOT_VERSION = 1
SNAPSHOT_NAME = "snapshot.json"

_CACHE_DIR_ENV = "FLEET_TUI_CACHE_DIR"


def cache_dir():
    """The cache directory: ``$FLEET_TUI_CACHE_DIR`` when set, else ``~/.cache/fleet-tui``.

    The directory is not created here; ``save_snapshot`` creates it on demand
    with mode 0700.
    """
    override = os.environ.get(_CACHE_DIR_ENV)
    if override is not None and str(override).strip():
        return os.path.expanduser(str(override))
    return os.path.join(os.path.expanduser("~"), ".cache", "fleet-tui")


def _snapshot_path(directory):
    return os.path.join(str(directory), SNAPSHOT_NAME)


def _valid_snapshot(data):
    """A normalized snapshot dict, or None when ``data`` is the wrong shape."""
    if not isinstance(data, dict):
        return None
    if data.get("version") != SNAPSHOT_VERSION:
        return None
    fetched_at = data.get("fetched_at")
    try:
        fetched_at = float(fetched_at)
    except (TypeError, ValueError):
        return None
    tasks, runners, projects = (
        data.get("tasks"),
        data.get("runners"),
        data.get("projects"),
    )
    if not isinstance(tasks, list):
        return None
    if not isinstance(runners, list):
        return None
    if not isinstance(projects, list):
        return None
    out = {
        "version": SNAPSHOT_VERSION,
        "fetched_at": fetched_at,
        "tasks": tasks,
        "runners": runners,
        "projects": projects,
    }
    if "deletions" in data:
        deletions = data.get("deletions")
        if not isinstance(deletions, list):
            return None
        out["deletions"] = deletions
    return out


def load_snapshot(directory):
    """The last snapshot dict stored in ``directory``, or ``None``.

    Never raises: a missing file, bad JSON, a wrong shape or an unreadable
    directory all return ``None``.
    """
    try:
        with open(_snapshot_path(directory), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return None
    try:
        return _valid_snapshot(data)
    except Exception:
        return None


def save_snapshot(directory, tasks, runners, projects, fetched_at, deletions=None):
    """Write ``snapshot.json`` into ``directory`` atomically; True on success.

    The temp file is created in the same directory and moved over the old
    snapshot with ``os.replace``, so a concurrent reader never sees a
    half-written file and a failed write leaves the previous snapshot intact.
    Never raises: on any failure ``False`` is returned and the caller reports
    it in the status line.
    """
    tmp_path = None
    try:
        directory = str(directory)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            # makedirs only applies the mode to the leaf when it creates it;
            # make sure an existing directory is 0700 as well.
            os.chmod(directory, 0o700)
        except Exception:
            pass
        payload = {
            "version": SNAPSHOT_VERSION,
            "fetched_at": float(fetched_at),
            "tasks": list(tasks or []),
            "runners": list(runners or []),
            "projects": list(projects or []),
        }
        if deletions:
            payload["deletions"] = list(deletions)
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        fd, tmp_path = tempfile.mkstemp(
            prefix=".snapshot-", suffix=".tmp", dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, _snapshot_path(directory))
            tmp_path = None
            return True
        except Exception:
            return False
    except Exception:
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
