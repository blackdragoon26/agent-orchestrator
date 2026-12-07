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


@contextmanager
def _ledger(db_path):
    if db_path is None:
        db_path = Path(os.environ.get("FLEET_HOME", "~/.fleet")).expanduser() / "budget.db"
    db_path = Path(db_path)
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


def main() -> None:
    config = load_config()
    now = time.time()
    for entry in config["workers"]:
        worker = entry["name"]
        usage = window_usage(worker, now=now, config=config)
        print(f"{worker}: calls={usage['calls']} seconds={usage['seconds']}")


if __name__ == "__main__":
    main()
