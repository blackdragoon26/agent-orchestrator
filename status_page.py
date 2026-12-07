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
    .attempts { overflow-x: auto; }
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


def render_page(tasks, attempts_by_task):
    parts = [PAGE_START]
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
    db_path = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet")).expanduser() / "fleet.db"
    try:
        output, db_path = output.resolve(), db_path.resolve()
        db_files = {db_path.with_name(db_path.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        if output in db_files:
            parser.error("output path points to the fleet database or a SQLite sidecar")
        tasks, attempts_by_task = read_snapshot(db_path)
        with TemporaryDirectory(dir=output.parent, prefix=".fleet-status-") as temp_dir:
            temp_output = Path(temp_dir) / "fleet_status.html"
            temp_output.write_text(render_page(tasks, attempts_by_task), encoding="utf-8")
            temp_output.replace(output)
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
