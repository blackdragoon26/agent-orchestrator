"""Append-only JSON Lines log for Fleet events."""

import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


def _log_path():
    return Path(os.environ.get("FLEET_HOME", "~/.fleet")).expanduser() / "events.jsonl"


def emit(kind, **fields):
    """Append an event with the current timestamp."""
    if "ts" in fields:
        raise ValueError("ts is reserved")

    event = {"kind": kind, "ts": float(time.time()), **fields}
    line = (json.dumps(event, allow_nan=False) + "\n").encode("utf-8")

    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        # Keep the tail check and append together when writers race to recover.
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.fstat(fd).st_size:
            with path.open("rb") as log:
                log.seek(-1, os.SEEK_END)
                if log.read(1) != b"\n":
                    line = b"\n" + line
        if os.write(fd, line) != len(line):
            raise OSError("short write to the Fleet event log")
    finally:
        os.close(fd)


def _reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _read_events(path, ts):
    try:
        log = path.open("rb")
    except FileNotFoundError:
        return

    with log:
        for line in log:
            if not line.endswith(b"\n"):
                break
            try:
                event = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict) or not isinstance(event.get("kind"), str):
                continue
            event_ts = event.get("ts")
            if type(event_ts) in (int, float) and event_ts > ts:
                yield event


def read_since(ts):
    """Yield complete events newer than ts in file order."""
    return _read_events(_log_path(), ts)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        os.environ["FLEET_HOME"] = directory
        emit("task_claimed", task_id="demo")
        emit("verdict", task_id="demo", verdict="pass")
        for event in read_since(0):
            print(json.dumps(event))
