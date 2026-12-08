#!/usr/bin/env python3
"""fleet_metrics - read-only performance report for one or more fleet homes.

For every home (a FLEET_HOME directory) it reads:
  fleet.db              tasks and attempts tables (opened with mode=ro)
  attempts/<id>/start.json   provider of each attempt
  budget.db             adapter seconds and usage-limit hits, when present (mode=ro)

and reports, per provider and per task: tasks, time queued before a worker
claimed the task, time writing, time in review, review rounds, escalation
rate, and the budget ledger's seconds. It never writes to any home: both
databases are opened read-only and in query_only mode, so a live burner keeps
writing undisturbed. Every report ends with the figures the recorded data
cannot support. Python standard library only. No network.

How each figure is derived (all timestamps are Unix seconds):
  queue    for each worker attempt: its `started` minus the moment the task
           became claimable again (`tasks.created` for the first attempt, the
           previous attempt's `ended` after a requeue). There is no claim
           timestamp; `started` is written right after the worker checkout
           is created, so this includes checkout setup.
  write    ended - started of finished (`done`) worker attempts.
  review   ended - started of finished review attempts.
  rounds   finished review attempts with a pass or reject verdict.
  esc%     escalated / (ready + escalated + rejected) tasks.
  writer   provider of the task's last worker attempt that produced a
           candidate patch (else the last finished, else the last one);
           tasks, esc% and rounds/task per provider are attributed to it.
  ledger   budget.db usage seconds and limit rows (seconds, not money).
  gated    a review attempt whose verdict JSON has acceptance_failed true or
           review_ran false: it ended before the reviewer adapter launched
           (the candidate patch did not apply, or the acceptance command
           failed or timed out). Gated attempts are not reviews: they are
           attributed to no provider (even when an old start.json names one)
           and are left out of as_reviewer, a task's rounds, reviewers and
           review_s, and reviews_of_its_patches. Per task they are counted as
           acceptance_failed (gated with acceptance_failed true) and
           pre_review_rejects (the other gated attempts); per provider as
           writer, acceptance_failed counts the acceptance failures of its
           patches, linked to the writer the way reviews_of_its_patches is.
           The text report shows acc_fail in the task table and the writers
           table.

Usage:
  fleet_metrics.py [--home DIR]... [--since WHEN] [--json]

  --home   fleet home to read; repeat for several (default: ~/.fleet)
  --since  only tasks created at or after WHEN: 90m, 24h, 7d, 2w, an ISO
           date or datetime (local time), or Unix seconds; ledger rows by ts
  --json   print one JSON document instead of text
"""
import argparse
import json
import os
import re
import sqlite3
import statistics
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

DEFAULT_HOME = "~/.fleet"
FINISHED = ("ready", "escalated", "rejected")
DECIDED = ("pass", "reject")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_RECEIPT_MAX = 1 << 20


# ---------- input ----------
def parse_since(text, now=None):
    """WHEN -> Unix seconds. Raises ValueError on anything unrecognised."""
    now = time.time() if now is None else now
    text = text.strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhdw])", text)
    if m:
        unit = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}[m.group(2)]
        return now - float(m.group(1)) * unit
    if re.fullmatch(r"\d{9,}(?:\.\d+)?", text):
        return float(text)
    return datetime.fromisoformat(text).timestamp()


def _idle_wal(path):
    """True for a WAL-mode db that no connection has open (no -wal or -shm
    beside it). A plain mode=ro open would create the -shm index file."""
    try:
        with open(path, "rb") as f:
            header = f.read(20)
    except OSError:
        return False
    if len(header) < 20 or header[18] != 2:
        return False
    return not any(Path(f"{path}{s}").exists() for s in ("-wal", "-shm"))


def open_ro(path):
    """Read-only, query-only connection that creates no file. A db in use is
    read through its WAL as usual; an idle WAL db is read as immutable."""
    path = Path(path).resolve()
    uri = f"{path.as_uri()}?mode=ro" + ("&immutable=1" if _idle_wal(path) else "")
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.execute("PRAGMA query_only = 1")
    return conn


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _receipt(attempts_dir, attempt_id):
    if not isinstance(attempt_id, str) or not _SAFE_ID.fullmatch(attempt_id):
        return None
    path = attempts_dir / attempt_id / "start.json"
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read(_RECEIPT_MAX))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def provider_of(receipt):
    """(provider, source). The receipt's provider field, else the adapter
    script name the way fleet.py names live logs (x_review.sh -> x)."""
    if receipt is None:
        return "unknown", "no-receipt"
    p = receipt.get("provider")
    if isinstance(p, str) and p.strip():
        return p.strip(), "provider"
    cmd = receipt.get("cmd")
    if isinstance(cmd, str) and cmd.strip():
        stem = Path(cmd.strip()).stem.split("_")[0]
        if stem:
            return stem, "cmd"
    return "unknown", "missing"


def verdict_of(raw):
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


def gated_flags(raw):
    """(gated, acceptance_failed) of a verdict JSON. A gated review attempt is
    one whose verdict has acceptance_failed true or review_ran false: it ended
    before the reviewer adapter launched, so no review ran."""
    if raw is None:
        return False, False
    try:
        data = json.loads(str(raw))
    except ValueError:
        return False, False
    if not isinstance(data, dict):
        return False, False
    acc = bool(data.get("acceptance_failed"))
    return (acc or data.get("review_ran") is False), acc


def load_home(home, since=None):
    """Read one home. Returns a dict with tasks, attempts, ledger and notes,
    or raises OSError / sqlite3.Error when fleet.db cannot be read."""
    home = Path(home).expanduser()
    db = home / "fleet.db"
    if not db.is_file():
        raise OSError(f"no fleet.db in {home}")
    notes = []
    with closing(open_ro(db)) as conn:
        tcols, acols = _columns(conn, "tasks"), _columns(conn, "attempts")
        need_t = {"id", "status"}
        need_a = {"id", "task_id", "kind", "status", "started", "ended"}
        if not need_t <= tcols or not need_a <= acols:
            raise sqlite3.DatabaseError(f"{db}: tasks/attempts tables lack the expected columns")
        created = "created" if "created" in tcols else "NULL"
        tree = "tree_id" if "tree_id" in acols else "NULL"
        verdict = "verdict" if "verdict" in acols else "NULL"
        if created == "NULL":
            notes.append("tasks.created is missing: queue time and --since cannot be computed")
        conn.execute("BEGIN")  # one snapshot for both tables
        tasks = [dict(zip(("id", "status", "created"), r)) for r in
                 conn.execute(f"SELECT id, status, {created} FROM tasks")]
        attempts = [dict(zip(("id", "task", "kind", "status", "started", "ended", "tree", "verdict"), r))
                    for r in conn.execute(f"SELECT id, task_id, kind, status, started, ended, {tree}, "
                                          f"{verdict} FROM attempts")]
        conn.execute("COMMIT")
    if since is not None:
        tasks = [t for t in tasks if t["created"] is not None and t["created"] >= since]
    keep = {t["id"] for t in tasks}
    attempts = [a for a in attempts if a["task"] in keep]
    adir = home / "attempts"
    for a in attempts:
        a["kind"] = (a["kind"] or "unknown").strip().lower()
        raw_verdict = a["verdict"]
        a["verdict"] = verdict_of(raw_verdict)
        a["gated"], a["acc_failed"] = gated_flags(raw_verdict)
        if a["kind"] == "review" and a["gated"]:
            # A gated attempt never launched a reviewer, so it is attributed to
            # no provider, even when an old start.json names one.
            a["provider"], a["provider_source"] = None, "gated"
        else:
            a["provider"], a["provider_source"] = provider_of(_receipt(adir, a["id"]))
        done = a["status"] == "done" and a["started"] is not None and a["ended"] is not None
        a["seconds"] = max(0.0, a["ended"] - a["started"]) if done else None
    return {"home": str(home), "tasks": tasks, "attempts": attempts,
            "ledger": load_ledger(home / "budget.db", since), "notes": notes}


def load_ledger(path, since=None):
    """{provider: {kind_seconds: {...}, calls, limits}} or None without budget.db."""
    if not path.is_file():
        return None
    out = {}
    with closing(open_ro(path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cond, args = (" WHERE ts >= ?", (since,)) if since is not None else ("", ())
        if "usage" in tables:
            for worker, kind, n, secs in conn.execute(
                    f"SELECT worker, kind, COUNT(*), SUM(seconds) FROM usage{cond} GROUP BY 1, 2", args):
                e = out.setdefault(worker, {"seconds": {}, "calls": 0, "limits": 0})
                e["seconds"][kind] = float(secs or 0.0)
                e["calls"] += n
        if "limits" in tables:
            for worker, n in conn.execute(f"SELECT worker, COUNT(*) FROM limits{cond} GROUP BY 1", args):
                out.setdefault(worker, {"seconds": {}, "calls": 0, "limits": 0})["limits"] = n
    return out


# ---------- analysis ----------
def task_rows(data):
    """One record per task, in created order."""
    by_task = {}
    for a in data["attempts"]:
        by_task.setdefault(a["task"], []).append(a)
    rows = []
    for t in sorted(data["tasks"], key=lambda t: (t["created"] is None, t["created"] or 0, t["id"])):
        atts = sorted(by_task.get(t["id"], []), key=lambda a: (a["started"] is None, a["started"] or 0, a["id"]))
        anchor, waits = t["created"], []
        workers = []
        for a in atts:
            if a["kind"] == "worker":
                workers.append(a)
                wait = a["started"] - anchor if anchor is not None and a["started"] is not None else None
                a["wait"] = max(0.0, wait) if wait is not None else None
                waits.append(a["wait"])
            anchor = a["ended"]
        for r in (a for a in atts if a["kind"] == "review"):
            r["writer"] = _writer_of(r, workers)
        # gated attempts are not reviews: they count only in the two gated tallies
        reviews = [a for a in atts if a["kind"] == "review" and not a["gated"]
                   and a["seconds"] is not None]
        gated = [a for a in atts if a["kind"] == "review" and a["gated"]]
        last_end = max((a["ended"] for a in atts if a["ended"] is not None), default=None)
        finished = t["status"] in FINISHED
        rows.append({
            "home": data["home"], "id": t["id"], "state": t["status"],
            "writer": _final_writer(workers),
            "writers": [a["provider"] for a in workers],
            "reviewers": [a["provider"] for a in atts
                          if a["kind"] == "review" and not a["gated"]],
            "worker_attempts": len(workers),
            "queue_s": sum(waits) if waits and None not in waits else None,
            "write_s": _sum(a["seconds"] for a in workers),
            "review_s": _sum(a["seconds"] for a in reviews),
            "rounds": sum(1 for a in reviews if a["verdict"] in DECIDED),
            "verdicts": [a["verdict"] for a in reviews],
            "acceptance_failed": sum(1 for a in gated if a["acc_failed"]),
            "pre_review_rejects": sum(1 for a in gated if not a["acc_failed"]),
            "ambiguous": sum(1 for a in atts if a["status"] == "ambiguous"),
            "running": any(a["status"] == "launching" for a in atts),
            "elapsed_s": (last_end - t["created"]) if finished and last_end is not None
            and t["created"] is not None else None,
        })
    return rows


def _final_writer(workers):
    """Provider of the last worker attempt that produced a candidate tree,
    else of the last finished one, else of the last one at all."""
    for pick in (lambda w: w["tree"], lambda w: w["seconds"] is not None, lambda w: True):
        chosen = [w for w in workers if pick(w)]
        if chosen:
            return chosen[-1]["provider"]
    return None


def _writer_of(review, workers):
    """Provider of the worker attempt whose tree this review judged: the same
    tree_id, else the last worker attempt with a tree before the review."""
    earlier = [w for w in workers if (w["started"] or 0) <= (review["started"] or 0)]
    if review["tree"]:
        same = [w for w in earlier if w["tree"] == review["tree"]]
        if same:
            return same[-1]["provider"]
    with_tree = [w for w in earlier if w["tree"]]
    return with_tree[-1]["provider"] if with_tree else None


def _sum(values):
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def _stat(values):
    vals = [v for v in values if v is not None]
    if not vals:
        return {"n": 0, "median": None, "mean": None, "total": None}
    return {"n": len(vals), "median": statistics.median(vals),
            "mean": statistics.fmean(vals), "total": sum(vals)}


def provider_rows(datas, tasks):
    """Per-provider records from the attempts and task rows of one or more homes."""
    attempts = [a for d in datas for a in d["attempts"]]
    names = sorted({a["provider"] for a in attempts if a["provider"] is not None}
                   | {t["writer"] for t in tasks if t["writer"]})
    ledger = {}
    have_ledger = any(d["ledger"] is not None for d in datas)
    for d in datas:
        for name, e in (d["ledger"] or {}).items():
            agg = ledger.setdefault(name, {"seconds": {}, "calls": 0, "limits": 0})
            for k, s in e["seconds"].items():
                agg["seconds"][k] = agg["seconds"].get(k, 0.0) + s
            agg["calls"] += e["calls"]
            agg["limits"] += e["limits"]
    names = sorted(set(names) | set(ledger))
    out = []
    for name in names:
        mine = [t for t in tasks if t["writer"] == name]
        states = {s: sum(1 for t in mine if t["state"] == s) for s in FINISHED}
        finished = sum(states.values())
        wk = [a for a in attempts if a["kind"] == "worker" and a["provider"] == name]
        rv = [a for a in attempts if a["kind"] == "review" and not a["gated"]
              and a["provider"] == name]
        of_mine = [a for a in attempts if a["kind"] == "review" and not a["gated"]
                   and a.get("writer") == name and a["seconds"] is not None]
        acc_fail = [a for a in attempts if a["kind"] == "review" and a["gated"]
                    and a["acc_failed"] and a.get("writer") == name]
        done_rv = [a for a in rv if a["seconds"] is not None]
        out.append({
            "provider": name,
            "tasks": len(mine),
            "ready": states["ready"], "escalated": states["escalated"], "rejected": states["rejected"],
            "open": len(mine) - finished,
            "escalation_rate": states["escalated"] / finished if finished else None,
            "worker_attempts": len(wk),
            "queue_s": _stat(a.get("wait") for a in wk),
            "write_s": _stat(a["seconds"] for a in wk),
            "reviews_of_its_patches": len(of_mine),
            "review_s_of_its_patches": _stat(a["seconds"] for a in of_mine),
            "acceptance_failed": len(acc_fail),
            "rounds_per_task": statistics.fmean(t["rounds"] for t in mine) if mine else None,
            "as_reviewer": {
                "reviews": len(done_rv),
                "pass": sum(1 for a in done_rv if a["verdict"] == "pass"),
                "reject": sum(1 for a in done_rv if a["verdict"] == "reject"),
                "other": sum(1 for a in done_rv if a["verdict"] not in DECIDED),
                "review_s": _stat(a["seconds"] for a in done_rv),
            },
            "ledger": ledger.get(name) if have_ledger else None,
        })
    return out


def unavailable(datas):
    """What the recorded data cannot support, with counts from these homes."""
    attempts = [a for d in datas for a in d["attempts"]]
    out = [
        "money cost: budget.db records adapter seconds and usage-limit hits only, no prices or tokens",
        "exact claim time: no claim timestamp is stored; the worker attempt's start (after checkout "
        "setup) stands in for it",
        "time per task state: tasks.status holds only the current state, with no transition history, "
        "so review_pending parking, patch verification and requeue gaps cannot be split out",
        "review-only claims (review_pending -> review) are not counted as queue time",
        "usage.json call counts are cumulative and untimestamped, so they are not used",
    ]
    for d in datas:
        out.extend(f"{d['home']}: {n}" for n in d["notes"])
        if d["ledger"] is None:
            out.append(f"{d['home']}: no budget.db, so no ledger seconds or limit hits")
    by = {}
    for a in attempts:
        if a["provider"] == "unknown":
            by[a["kind"]] = by.get(a["kind"], 0) + 1
    for kind, n in sorted(by.items()):
        out.append(f"provider unknown for {n} {kind} attempt(s): start.json has neither provider nor cmd")
    amb = sum(1 for a in attempts if a["status"] == "ambiguous")
    if amb:
        out.append(f"{amb} ambiguous attempt(s): their ended is the reconciliation time, so they are "
                   "excluded from write/review time")
    live = sum(1 for a in attempts if a["status"] == "launching")
    if live:
        out.append(f"{live} attempt(s) still launching: no duration yet")
    orphan = sum(1 for a in attempts if a["kind"] == "review" and not a["gated"]
                 and a.get("writer") is None)
    if orphan:
        out.append(f"{orphan} review(s) could not be linked to the worker attempt they judged")
    return out


def build(homes, since=None):
    report = {"generated": time.time(), "since": since, "homes": [], "errors": []}
    datas = []
    for h in homes:
        try:
            d = load_home(h, since)
        except (OSError, sqlite3.Error) as e:
            report["errors"].append({"home": str(Path(h).expanduser()), "error": str(e)})
            continue
        tasks = task_rows(d)
        datas.append((d, tasks))
        report["homes"].append({"home": d["home"], "tasks": tasks,
                                "providers": provider_rows([d], tasks),
                                "unavailable": unavailable([d])})
    if len(datas) > 1:
        all_tasks = [t for _, ts in datas for t in ts]
        report["all_homes"] = {"providers": provider_rows([d for d, _ in datas], all_tasks)}
    return report


# ---------- output ----------
def fmt_s(s):
    if s is None:
        return "-"
    s = int(round(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def clean(text, width=None):
    text = "".join(c if c.isprintable() and not c.isspace() or c == " " else "?" for c in str(text))
    if width and len(text) > width:
        text = text[:width - 1] + "~"
    return text


def _pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def render_providers(rows):
    lines = ["providers as writer (tasks, esc% and rounds by each task's final writer)",
             f"  {'provider':<12} {'tasks':>5} {'ready':>5} {'esc':>4} {'rej':>4} {'open':>4} "
             f"{'esc%':>5} {'att':>4} {'queue_med':>9} {'write_med':>9} {'write_tot':>9} "
             f"{'reviewed':>8} {'rev_med':>8} {'rounds':>6} {'acc_fail':>8}"]
    for p in (p for p in rows if p["tasks"] or p["worker_attempts"]):
        rounds = "-" if p["rounds_per_task"] is None else f"{p['rounds_per_task']:.2f}"
        lines.append(
            f"  {clean(p['provider'], 12):<12} {p['tasks']:>5} {p['ready']:>5} {p['escalated']:>4} "
            f"{p['rejected']:>4} {p['open']:>4} {_pct(p['escalation_rate']):>5} {p['worker_attempts']:>4} "
            f"{fmt_s(p['queue_s']['median']):>9} {fmt_s(p['write_s']['median']):>9} "
            f"{fmt_s(p['write_s']['total']):>9} {p['reviews_of_its_patches']:>8} "
            f"{fmt_s(p['review_s_of_its_patches']['median']):>8} {rounds:>6} "
            f"{p['acceptance_failed']:>8}")
    lines += ["providers as reviewer",
              f"  {'provider':<12} {'reviews':>7} {'pass':>5} {'reject':>6} {'other':>5} "
              f"{'pass%':>5} {'rev_med':>8} {'rev_tot':>8}"]
    for p in (p for p in rows if p["as_reviewer"]["reviews"]):
        r = p["as_reviewer"]
        decided = r["pass"] + r["reject"]
        lines.append(f"  {clean(p['provider'], 12):<12} {r['reviews']:>7} {r['pass']:>5} {r['reject']:>6} "
                     f"{r['other']:>5} {_pct(r['pass'] / decided if decided else None):>5} "
                     f"{fmt_s(r['review_s']['median']):>8} {fmt_s(r['review_s']['total']):>8}")
    if any(p["ledger"] is not None for p in rows):
        lines += ["budget ledger (adapter seconds, not money)",
                  f"  {'provider':<12} {'calls':>5} {'worker':>9} {'review':>9} {'limits':>6}"]
        for p in (p for p in rows if p["ledger"]):
            e = p["ledger"]
            lines.append(f"  {clean(p['provider'], 12):<12} {e['calls']:>5} "
                         f"{fmt_s(e['seconds'].get('worker')):>9} {fmt_s(e['seconds'].get('review')):>9} "
                         f"{e['limits']:>6}")
    return lines


def render_tasks(rows):
    lines = ["tasks",
             f"  {'task':<32} {'state':<14} {'writer':<12} {'reviewers':<24} {'queue':>7} "
             f"{'write':>7} {'review':>7} {'rounds':>6} {'acc_fail':>8} {'att':>3} {'elapsed':>7}"]
    for t in rows:
        state = t["state"] + ("*" if t["running"] else "")
        lines.append(
            f"  {clean(t['id'], 32):<32} {clean(state, 14):<14} {clean(t['writer'] or '-', 12):<12} "
            f"{clean(','.join(t['reviewers']) or '-', 24):<24} {fmt_s(t['queue_s']):>7} "
            f"{fmt_s(t['write_s']):>7} {fmt_s(t['review_s']):>7} {t['rounds']:>6} "
            f"{t['acceptance_failed']:>8} {t['worker_attempts']:>3} {fmt_s(t['elapsed_s']):>7}")
    if any(t["running"] for t in rows):
        lines.append("  * an attempt is still launching")
    return lines


def render(report):
    since = report["since"]
    head = "all tasks" if since is None else \
        "tasks created since " + datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M")
    lines = [f"fleet metrics ({head})"]
    for e in report["errors"]:
        lines.append(f"error: {clean(e['home'])}: {clean(e['error'])}")
    for h in report["homes"]:
        n = len(h["tasks"])
        lines += ["", f"== {clean(h['home'])}  ({n} task(s))"]
        if not n:
            lines.append("  no tasks in range")
        lines += render_providers(h["providers"]) + render_tasks(h["tasks"])
        lines.append("not computable from this data")
        lines += [f"  - {clean(u)}" for u in h["unavailable"]]
    if "all_homes" in report:
        lines += ["", "== all homes"] + render_providers(report["all_homes"]["providers"])
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fleet_metrics.py",
                                 description="Read-only fleet performance report per provider and task.")
    ap.add_argument("--home", action="append", metavar="DIR",
                    help=f"fleet home to read, repeatable (default: {DEFAULT_HOME})")
    ap.add_argument("--since", metavar="WHEN",
                    help="only tasks created since WHEN: 90m, 24h, 7d, 2w, ISO date/datetime, or epoch")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    a = ap.parse_args(argv)
    since = None
    if a.since is not None:
        try:
            since = parse_since(a.since)
        except ValueError:
            ap.error(f"cannot parse --since {a.since!r}")
    report = build(a.home or [DEFAULT_HOME], since)
    if a.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
