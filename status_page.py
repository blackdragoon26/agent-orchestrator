#!/usr/bin/env python3
"""Render a static HTML snapshot of the fleet database."""

import argparse
from collections import defaultdict
from contextlib import closing
from html import escape
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time

import budget


PAGE_START = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Fleet status</title>
  <style>
    :root { color-scheme: dark; }
    body { margin: 0; background: #11151c; color: #e6edf3; font: 1rem/1.5 system-ui, sans-serif; }
    main { max-width: 72rem; margin: auto; padding: 1rem; }
    article { padding: 1rem; margin-block: 1rem; border: 1px solid #394251;
              border-radius: .6rem; background: #1a212c; }
    header { display: flex; flex-wrap: wrap; align-items: center; gap: .75rem; }
    h2 { margin: 0; font-size: 1.2rem; }
    h2, p, td { overflow-wrap: anywhere; }
    .status { padding: .1rem .6rem; border-radius: 1rem; background: #34455d; }
    .status[data-status="ready"] { background: #24543f; }
    .status[data-status="escalated"], .status[data-status="rejected"] { background: #6a3542; }
    .description, .verdict { white-space: pre-wrap; }
    .attempts, #budget { overflow-x: auto; }
    table { width: 100%; min-width: 40rem; border-collapse: collapse; }
    caption, th, td { padding: .4rem .6rem; text-align: left; vertical-align: top; }
    caption { padding-left: 0; font-weight: bold; }
    th, td { border-bottom: 1px solid #394251; }
  </style>
</head>
<body>
  <main>
    <h1>Fleet status</h1>
"""


def read_snapshot(db_path):
    attempts_by_task = defaultdict(list)
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tasks = db.execute("SELECT id, task, status FROM tasks ORDER BY created, id").fetchall()
        for attempt in db.execute(
            "SELECT task_id, id, kind, status, verdict, digest FROM attempts ORDER BY started, id"
        ):
            attempts_by_task[attempt["task_id"]].append(attempt)
    return tasks, attempts_by_task


def display(value):
    return escape(str(value)) if value is not None and value != "" else "&mdash;"


def render_attempts(attempts):
    if not attempts:
        return "<p>No attempts yet.</p>"

    rows = [
        f"<tr><td>{display(attempt['kind'])}</td>"
        f"<td><code>{display(attempt['id'])}</code></td>"
        f"<td>{display(attempt['status'])}</td>"
        f"<td class=\"verdict\">{display(attempt['verdict'])}</td>"
        f"<td><code>{display(attempt['digest'])}</code></td></tr>"
        for attempt in attempts
    ]
    return (
        '<div class="attempts"><table><caption>Attempts</caption>'
        '<thead><tr><th scope="col">Kind</th><th scope="col">Attempt ID</th>'
        '<th scope="col">Status</th><th scope="col">Verdict</th>'
        '<th scope="col">Digest</th></tr></thead><tbody>\n'
        + "\n".join(rows)
        + "\n</tbody></table></div>"
    )


def render_budget(db_path, snapshot_path):
    start = '<section id="budget"><h2>Budget</h2>'
    end = "</section>"
    try:
        config = budget.load_config()
    except (OSError, ValueError) as exc:
        message = escape(" ".join(str(exc).splitlines()))
        return f"{start}<p>Could not load worker configuration. {message}</p>{end}"

    rows = []
    try:
        try:
            db_path.stat()
        except FileNotFoundError:
            has_ledger = False
        else:
            has_ledger = True
            # window_usage can initialize its database, so give it a private copy.
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("VACUUM INTO ?", (str(snapshot_path),))

        now = time.time()
        for worker in config.get("workers", []):
            name = worker["name"]
            if has_ledger:
                usage = budget.window_usage(name, now=now, config=config, db_path=snapshot_path)
            else:
                usage = {"calls": 0, "seconds": 0}
            estimate = budget.would_waste(name, now=now, config=config, db_path=snapshot_path)

            label = escape(name)
            enabled = escape(str(bool(worker.get("enabled", True))).lower())
            calls = escape(str(usage["calls"]))
            seconds = escape(str(usage["seconds"]))
            remaining = escape(str(estimate["remaining_calls"])) if estimate is not None else ""
            hours_left = estimate["hours_left"] if estimate is not None else None
            resets_in = escape(f"{hours_left:.1f}") if hours_left is not None else "-"
            wasting = escape(str(estimate is not None and estimate["wasting"]).lower())
            rows.append(
                f'<tr data-worker="{label}" data-enabled="{enabled}" data-calls="{calls}"'
                f' data-remaining="{remaining}" data-wasting="{wasting}">'
                f"<td>{label}</td><td>{enabled}</td><td>{calls}</td><td>{seconds}</td>"
                f"<td>{remaining or '-'}</td><td>{resets_in}</td><td>{wasting}</td></tr>"
            )
    except (OSError, sqlite3.Error) as exc:
        message = escape(" ".join(str(exc).splitlines()))
        return f"{start}<p>Could not read budget ledger. {message}</p>{end}"

    return (
        f"{start}<table>"
        '<thead><tr><th scope="col">Worker</th><th scope="col">Enabled</th>'
        '<th scope="col">Calls</th><th scope="col">Seconds</th><th scope="col">Remaining</th>'
        '<th scope="col">Resets in (hours)</th><th scope="col">Wasting</th></tr></thead><tbody>\n'
        + "\n".join(rows)
        + f"\n</tbody></table>{end}"
    )


def render_page(tasks, attempts_by_task, budget_panel):
    parts = [PAGE_START, budget_panel]
    if not tasks:
        parts.append("<p>No tasks yet.</p>")
    for task in tasks:
        task_id = task["id"]
        status = display(task["status"])
        parts.append(
            f'<article><header><h2>{display(task_id)}</h2>'
            f'<span class="status" data-status="{status}">{status}</span></header>\n'
            f'<p class="description">{display(task["task"])}</p>\n'
            f'{render_attempts(attempts_by_task.get(task_id, []))}\n</article>'
        )
    parts.append("  </main>\n</body>\n</html>\n")
    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", default="fleet_status.html", type=Path,
                        help="output HTML path (default: ./fleet_status.html)")
    output = parser.parse_args().output.expanduser()
    fleet_home = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet")).expanduser()
    try:
        output, fleet_home = output.resolve(), fleet_home.resolve()
        db_path = (fleet_home / "fleet.db").resolve()
        sidecar_suffixes = ("", "-wal", "-shm", "-journal")
        db_files = {db_path.with_name(db_path.name + suffix) for suffix in sidecar_suffixes}
        if output in db_files:
            parser.error("output path points to the fleet database or a SQLite sidecar")

        budget_link = fleet_home / "budget.db"
        try:
            budget_path = budget_link.resolve()
        except (OSError, RuntimeError):
            # Let render_budget report the ledger read error inside the page.
            budget_path = budget_link
        budget_files = {
            path.with_name(path.name + suffix)
            for path in (budget_link, budget_path)
            for suffix in sidecar_suffixes
        }
        if output in budget_files:
            parser.error("output path points to the budget database or a SQLite sidecar")

        tasks, attempts_by_task = read_snapshot(db_path)
        with TemporaryDirectory(dir=output.parent, prefix=".fleet-status-") as temp_dir:
            work_dir = Path(temp_dir)
            budget_panel = render_budget(budget_path, work_dir / "budget.db")
            temp_output = work_dir / "fleet_status.html"
            temp_output.write_text(render_page(tasks, attempts_by_task, budget_panel), encoding="utf-8")
            temp_output.replace(output)
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
