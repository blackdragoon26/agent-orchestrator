"""Local SQLite ledger for worker usage."""

import json
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


def load_config(path=None) -> dict:
    if path is None:
        path = Path(__file__).resolve().parent / "config" / "workers.json"
    with Path(path).open(encoding="utf-8") as source:
        return json.load(source)


def _ledger_path(db_path):
    if db_path is None:
        db_path = Path(os.environ.get("FLEET_HOME", "~/.fleet")).expanduser() / "budget.db"
    return Path(db_path)


@contextmanager
def _ledger(db_path):
    db_path = _ledger_path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS usage (
                worker TEXT NOT NULL,
                kind TEXT NOT NULL,
                seconds REAL NOT NULL,
                ts REAL NOT NULL
            )
        """)
        yield db


def record(worker, seconds, kind="worker", now=None, db_path=None) -> None:
    if not worker:
        raise ValueError("worker must not be empty")
    seconds = float(seconds)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("seconds must be finite and nonnegative")
    if now is None:
        now = time.time()
    with _ledger(db_path) as db:
        db.execute(
            "INSERT INTO usage (worker, kind, seconds, ts) VALUES (?, ?, ?, ?)",
            (worker, kind, seconds, now),
        )


def window_start(worker, now=None, config=None) -> float | None:
    if now is None:
        now = time.time()
    if config is None:
        config = load_config()
    for entry in config.get("workers", []):
        if entry["name"] == worker:
            reset = entry.get("reset", {})
            if reset.get("type") == "rolling":
                return now - reset["window_hours"] * 3600.0
            break
    return None


def window_usage(worker, now=None, config=None, db_path=None) -> dict:
    if now is None:
        now = time.time()
    start = window_start(worker, now=now, config=config)
    query = "SELECT COUNT(*), COALESCE(SUM(seconds), 0.0) FROM usage WHERE worker = ? AND ts <= ?"
    params = (worker, now)
    if start is not None:
        query += " AND ts >= ?"
        params += (start,)
    with _ledger(db_path) as db:
        calls, seconds = db.execute(query, params).fetchone()
    return {"calls": calls, "seconds": seconds, "window_start": start}


def would_waste(worker, now=None, config=None, db_path=None, horizon_hours=2.0) -> dict | None:
    """Estimate unused calls at the next rolling reset."""
    if now is None:
        now = time.time()
    if config is None:
        config = load_config()
    reset = next(
        (entry.get("reset", {}) for entry in config.get("workers", []) if entry["name"] == worker),
        {},
    )
    window_hours = reset.get("window_hours")
    est_calls = reset.get("est_calls")
    if (
        reset.get("type") != "rolling"
        or not isinstance(window_hours, (int, float))
        or not math.isfinite(window_hours)
        or type(est_calls) is not int
        or est_calls <= 0
    ):
        return None

    window_seconds = window_hours * 3600.0
    lookback_seconds = max(7 * 24 * 3600.0, 3 * window_seconds)
    used_calls, resets_at = 0, None
    path = _ledger_path(db_path)
    if path.exists():
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            # A ledger can exist before the recorder has created its table.
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'usage'"
            ).fetchone()
            if table is not None:
                for (ts,) in db.execute(
                    """
                    SELECT ts FROM usage
                    WHERE worker = ? AND ts BETWEEN ? AND ?
                    ORDER BY ts
                    """,
                    (worker, now - lookback_seconds, now),
                ):
                    if resets_at is None or ts >= resets_at:
                        resets_at = ts + window_seconds
                        used_calls = 0
                    used_calls += 1

    if resets_at is not None and resets_at <= now:
        used_calls, resets_at = 0, None
    remaining_calls = max(0, est_calls - used_calls)
    hours_left = (resets_at - now) / 3600.0 if resets_at is not None else None
    return {
        "worker": worker,
        "est_calls": est_calls,
        "used_calls": used_calls,
        "remaining_calls": remaining_calls,
        "resets_at": resets_at,
        "hours_left": hours_left,
        "wasting": remaining_calls > 0 and hours_left is not None and hours_left <= horizon_hours,
    }


def propose_backlog_burn(backlog, now=None, config=None, db_path=None, horizon_hours=2.0, benched=()) -> str:
    """Suggest queued tasks for human approval before rolling windows reset."""
    if not backlog:
        return ""
    if now is None:
        now = time.time()
    if config is None:
        config = load_config()
    benched = set(benched)
    estimates = []
    for entry in config.get("workers", []):
        worker = entry["name"]
        if not entry.get("enabled", True) or worker in benched:
            continue
        estimate = would_waste(worker, now=now, config=config, db_path=db_path, horizon_hours=horizon_hours)
        if estimate is not None and estimate["wasting"]:
            estimates.append(estimate)

    lines = []
    for estimate in sorted(estimates, key=lambda estimate: estimate["resets_at"]):
        remaining = estimate["remaining_calls"]
        tasks = ", ".join(" ".join(str(task).splitlines()) for task in backlog[:remaining])
        lines.append(
            f"{estimate['worker']}: {remaining} calls reset unused in {estimate['hours_left']:.1f}h; "
            f"could run: {tasks}"
        )
    return "\n".join(lines)


def main() -> None:
    config = load_config()
    now = time.time()
    for entry in config["workers"]:
        worker = entry["name"]
        usage = window_usage(worker, now=now, config=config)
        print(f"{worker}: calls={usage['calls']} seconds={usage['seconds']}")
        print(f"{worker}: would_waste={would_waste(worker, now=now, config=config)}")


if __name__ == "__main__":
    main()
