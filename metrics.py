#!/usr/bin/env python3
"""metrics - per-kind and per-provider burn stats from the fleet SQLite db.

Reads the `attempts` table that fleet.py writes and reports, for each attempt
kind (worker, review), how many attempts ran, how much wall-clock time they
burned, and how the reviews voted. Read-only: the connection is opened
read-only, so this never creates or modifies the database. Provider names
come from attempt start receipts. No network.

Columns:
  count    attempts of that kind
  timed    attempts that recorded both a start and an end
  total_s  summed wall seconds (ended - started) over the timed attempts
  avg_s    total_s / timed
  pass     reviews whose verdict was "pass"
  reject   reviews whose verdict was "reject"
  rate     pass / (pass + reject), or - when no review decided

Env:
  FLEET_HOME   state dir (default ~/.fleet)

Usage:
  metrics.py [--db PATH] [--since-hours H] [--attempts DIR]
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import quote

HOME = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet"))
DB_PATH = HOME / "fleet.db"
VERDICT_PASS = "pass"
VERDICT_REJECT = "reject"


# ---------- db ----------
def db_path(path=None):
    return Path(path).expanduser() if path else DB_PATH


def connect(path=None):
    """Open the fleet db read-only. Returns None when the file is not there."""
    p = db_path(path)
    if not p.is_file():
        return None
    conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# ---------- stats ----------
def parse_verdict(raw):
    """The verdict column as stored by fleet.py: a JSON blob, or None.

    fleet.py writes {"verdict": "...", "reason": "..."}. Anything that does not
    parse is kept as its own lowercase label so an odd reviewer output is
    counted rather than silently dropped.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return text.lower()
    if isinstance(data, dict):
        data = data.get("verdict")
    if data is None:
        return None
    return str(data).strip().lower() or None


def wall_seconds(row):
    """ended - started, or None when the attempt never recorded an end."""
    started, ended = row["started"], row["ended"]
    if started is None or ended is None:
        return None
    return max(0.0, float(ended) - float(started))


def _attempt_rows(conn, query, since):
    if since is None:
        return conn.execute(query)
    return conn.execute(query + " WHERE started >= ?", (since,))


def burn_stats(conn, since=None):
    """One record per attempt kind, sorted by kind.

    Each record has: kind, count, timed, seconds, avg, verdicts ({label: n}),
    passed, rejected, pass_rate (None when no review decided).
    """
    stats = {}
    for row in _attempt_rows(conn, "SELECT kind, started, ended, verdict FROM attempts", since):
        kind = (row["kind"] or "unknown").strip().lower()
        s = stats.get(kind)
        if s is None:
            s = stats[kind] = {"kind": kind, "count": 0, "timed": 0,
                               "seconds": 0.0, "verdicts": {}}
        s["count"] += 1
        secs = wall_seconds(row)
        if secs is not None:
            s["timed"] += 1
            s["seconds"] += secs
        v = parse_verdict(row["verdict"])
        if v:
            s["verdicts"][v] = s["verdicts"].get(v, 0) + 1
    out = []
    for kind in sorted(stats):
        s = stats[kind]
        s["avg"] = s["seconds"] / s["timed"] if s["timed"] else 0.0
        passed = s["verdicts"].get(VERDICT_PASS, 0)
        rejected = s["verdicts"].get(VERDICT_REJECT, 0)
        decided = passed + rejected
        s["passed"] = passed
        s["rejected"] = rejected
        s["pass_rate"] = (passed / decided) if decided else None
        out.append(s)
    return out


def provider_of(attempts_dir, attempt_id) -> str:
    """Read the provider name from an attempt's start receipt."""
    path = Path(attempts_dir) / attempt_id / "start.json"
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(receipt, dict):
        return "unknown"
    if "provider" in receipt:
        provider = receipt["provider"]
        return provider if isinstance(provider, str) and provider else "unknown"
    cmd = receipt.get("cmd")
    if not isinstance(cmd, str):
        return "unknown"
    return os.path.basename(cmd).removesuffix(".sh").removesuffix("_review") or "unknown"


def provider_stats(conn, attempts_dir, since=None) -> dict:
    """Aggregate counts, recorded wall times, and verdicts by provider and kind."""
    stats = {}
    query = "SELECT id, kind, started, ended, verdict FROM attempts"
    for attempt_id, kind, started, ended, verdict in _attempt_rows(conn, query, since):
        provider = provider_of(attempts_dir, attempt_id)
        kind = (kind or "unknown").strip().lower()
        totals = stats.setdefault(
            (provider, kind), {"count": 0, "seconds": 0.0, "pass": 0, "reject": 0, "limit": 0}
        )
        totals["count"] += 1
        if started is not None and ended is not None:
            totals["seconds"] += ended - started
        label = parse_verdict(verdict)
        if label in (VERDICT_PASS, VERDICT_REJECT, "limit"):
            totals[label] += 1
    return stats


def render(stats, path=None):
    """The text table __main__ prints."""
    lines = [f"fleet burn stats  db={db_path(path)}"]
    if not stats:
        lines.append("no attempts recorded")
        return "\n".join(lines)
    lines.append("")
    lines.append(f"{'kind':<8} {'count':>6} {'timed':>6} {'total_s':>10} {'avg_s':>8} "
                 f"{'pass':>5} {'reject':>7} {'rate':>5}")
    for s in stats:
        voted = bool(s["verdicts"])
        rate = f"{s['pass_rate'] * 100:.0f}%" if s["pass_rate"] is not None else "-"
        passed = s["passed"] if voted else "-"
        rejected = s["rejected"] if voted else "-"
        lines.append(f"{s['kind']:<8} {s['count']:>6} {s['timed']:>6} "
                     f"{s['seconds']:>10.1f} {s['avg']:>8.1f} "
                     f"{passed:>5} {rejected:>7} {rate:>5}")
    untimed = sum(s["count"] - s["timed"] for s in stats)
    if untimed:
        lines.append("")
        lines.append(f"{untimed} attempt(s) have no end time (launching or ambiguous); "
                     "not counted in total_s or avg_s")
    other = {}
    for s in stats:
        for label, n in s["verdicts"].items():
            if label not in (VERDICT_PASS, VERDICT_REJECT):
                other[label] = other.get(label, 0) + n
    if other:
        lines.append("")
        lines.append("other verdicts: "
                     + ", ".join(f"{k}={v}" for k, v in sorted(other.items())))
    return "\n".join(lines)


def render_providers(stats):
    """Render provider names as single fields by escaping whitespace and percent signs."""
    lines = ["per-provider burn stats",
             f"{'provider':<16} {'kind':<8} {'count':>6} {'total_s':>10} "
             f"{'pass':>5} {'reject':>7} {'limit':>5}"]
    for (provider, kind), totals in sorted(stats.items()):
        label = "".join(quote(char, safe="") if char.isspace() or char == "%" else char
                        for char in provider)
        lines.append(f"{label:<16} {kind:<8} {totals['count']:>6} {totals['seconds']:>10.1f} "
                     f"{totals['pass']:>5} {totals['reject']:>7} {totals['limit']:>5}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="metrics.py",
                                 description="Per-kind and per-provider burn stats from the fleet db.")
    ap.add_argument("--db", help="fleet SQLite file (default: $FLEET_HOME/fleet.db)")
    ap.add_argument("--since-hours", type=float, metavar="H",
                    help="only attempts started in the last H hours")
    ap.add_argument("--attempts", type=Path, metavar="DIR",
                    help="attempt receipts (default: attempts next to the db)")
    a = ap.parse_args(argv)
    conn = connect(a.db)
    if conn is None:
        print(f"no fleet db at {db_path(a.db)} (set FLEET_HOME or pass --db)")
        return 1
    since = time.time() - a.since_hours * 3600 if a.since_hours is not None else None
    attempts_dir = a.attempts.expanduser() if a.attempts else db_path(a.db).parent / "attempts"
    try:
        stats = burn_stats(conn, since=since)
        providers = provider_stats(conn, attempts_dir, since=since)
    except sqlite3.DatabaseError as e:
        print(f"cannot read {db_path(a.db)}: {e}")
        return 1
    finally:
        conn.close()
    print(render(stats, a.db))
    print()
    print(render_providers(providers))
    return 0


if __name__ == "__main__":
    sys.exit(main())
