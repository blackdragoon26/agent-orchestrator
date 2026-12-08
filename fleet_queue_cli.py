#!/usr/bin/env python3
"""Submit fleet work to the shared queue (queue_server.py) from the command line.

    python3 fleet_queue_cli.py submit        --repo PATH [--base REF] --task TEXT [--paths P] [--acceptance CMD] [--work-limit N] [--id ID]
    python3 fleet_queue_cli.py submit-batch  --repo PATH [--base REF] --file tasks.jsonl
    python3 fleet_queue_cli.py status        [--id ID] [--all]
    python3 fleet_queue_cli.py requeue       [--status STATUS] [--id ID]
    python3 fleet_queue_cli.py cancel        (--id ID | --status STATUS) [--as applied|dropped]

Commands and flags mirror the matching fleet.py commands. The queue URL comes
from FLEET_QUEUE_URL, the token file from FLEET_QUEUE_TOKEN (default
~/.fleet-client/submit.token) and the projects file from FLEET_QUEUE_PROJECTS
(default ~/.fleet-client/projects.json). A QueueError or ValueError exits
nonzero with a one-line error.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from queue_client import QueueClient, QueueError, task_from_fleet

DEFAULT_TOKEN_FILE = "~/.fleet-client/submit.token"
DEFAULT_PROJECTS_FILE = "~/.fleet-client/projects.json"
CLOSABLE_STATUSES = ("queued", "review_pending", "ready", "escalated", "rejected")


def _expand(path):
    return os.path.expanduser(str(path))


def _rev_parse(repo, ref):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", "-C", _expand(repo), "rev-parse", "--verify", "%s^{commit}" % ref],
        capture_output=True, env=env)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ValueError("cannot resolve %s in repo %s: %s" % (ref, repo, detail))
    return proc.stdout.decode("utf-8", "replace").strip()


def _queue_task(line, repo, projects_file, base):
    """One fleet jsonl line (or object) -> a queue task for --repo. task_from_fleet
    pins base_sha to HEAD; --base overrides it when given."""
    task = task_from_fleet(line, repo, projects_file)
    if base != "HEAD":
        task["base_sha"] = _rev_parse(repo, base)
    return task


def _cmd_submit(args, client, projects_file):
    line = {"task": args.task}
    for key in ("id", "paths", "acceptance"):
        value = getattr(args, key)
        if value is not None:
            line[key] = value
    task = _queue_task(line, args.repo, projects_file, args.base)
    if args.work_limit is not None:
        task["work_limit"] = args.work_limit
    task_id = client.submit(task)
    print("submitted %s base=%s project=%s" % (task_id, task["base_sha"][:10], task["project"]))
    return 0


def _cmd_submit_batch(args, client, projects_file):
    tasks = []
    for raw in Path(_expand(args.file)).read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tasks.append(_queue_task(stripped, args.repo, projects_file, args.base))
    ids = client.submit_batch(tasks)
    for task_id, task in zip(ids, tasks):
        print("queued %s: %s" % (task_id, task["task"][:60]))
    print("%d tasks queued" % len(ids))
    return 0


def _self_review_text(value):
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "unknown"


def _print_task(task):
    """One line per task: id, status, and for each attempt runner, provider
    and self_review."""
    parts = [str(task.get("id", "?")), str(task.get("status", "?"))]
    for attempt in task.get("attempts") or []:
        parts.append("[%s runner=%s provider=%s self_review=%s]" % (
            attempt.get("kind", "?"), attempt.get("runner", "?"),
            attempt.get("provider", "?"), _self_review_text(attempt.get("self_review"))))
    print(" ".join(parts))


def _cmd_status(args, client, projects_file):
    if args.id is not None:
        docs = [client.status(args.id)]
    else:
        # The queue lists every task; --all exists for fleet.py parity.
        docs = client.status()
    for doc in docs:
        _print_task(doc)
    return 0


def _ids_for(args, client):
    if args.id is not None:
        return [args.id]
    return [t["id"] for t in client.status() if t.get("status") == args.status]


def _cmd_requeue(args, client, projects_file):
    ids = _ids_for(args, client)
    for task_id in ids:
        client.requeue(task_id)
        print("requeued %s" % task_id)
    print("%d task(s) requeued" % len(ids))
    return 0


def _cmd_cancel(args, client, projects_file):
    ids = _ids_for(args, client)
    for task_id in ids:
        client.cancel(task_id)
        print("cancelled %s" % task_id)
    print("%d task(s) cancelled" % len(ids))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        prog="fleet_queue_cli.py",
        description="Submit fleet work to the shared fleet queue")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("submit")
    s.add_argument("--repo", required=True)
    s.add_argument("--base", default="HEAD")
    s.add_argument("--task", required=True)
    s.add_argument("--paths")
    s.add_argument("--acceptance")
    s.add_argument("--work-limit", type=int, dest="work_limit")
    s.add_argument("--id")
    s.set_defaults(fn=_cmd_submit)

    sb = sub.add_parser("submit-batch")
    sb.add_argument("--repo", required=True)
    sb.add_argument("--base", default="HEAD")
    sb.add_argument("--file", required=True)
    sb.set_defaults(fn=_cmd_submit_batch)

    st = sub.add_parser("status")
    st.add_argument("--id")
    st.add_argument("--all", dest="include_closed", action="store_true",
                    help="parity with fleet.py status; the queue lists every task")
    st.set_defaults(fn=_cmd_status)

    rq = sub.add_parser("requeue")
    rq.add_argument("--status", default="escalated")
    rq.add_argument("--id")
    rq.set_defaults(fn=_cmd_requeue)

    cl = sub.add_parser("cancel")
    target = cl.add_mutually_exclusive_group(required=True)
    target.add_argument("--id")
    target.add_argument("--status", choices=CLOSABLE_STATUSES)
    cl.add_argument("--as", dest="outcome", choices=("applied", "dropped"), default="dropped",
                    help="parity with fleet.py close; the queue records only 'cancelled'")
    cl.set_defaults(fn=_cmd_cancel)

    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        url = os.environ.get("FLEET_QUEUE_URL")
        if not url:
            raise ValueError("FLEET_QUEUE_URL is not set")
        token_file = os.environ.get("FLEET_QUEUE_TOKEN") or DEFAULT_TOKEN_FILE
        projects_file = os.environ.get("FLEET_QUEUE_PROJECTS") or DEFAULT_PROJECTS_FILE
        client = QueueClient(url, _expand(token_file))
        return args.fn(args, client, _expand(projects_file))
    except QueueError as error:
        sys.stderr.write("fleet_queue_cli: %s\n" % " ".join(str(error).split()))
        return 1
    except ValueError as error:
        sys.stderr.write("fleet_queue_cli: %s\n" % " ".join(str(error).split()))
        return 1
    except OSError as error:
        sys.stderr.write("fleet_queue_cli: %s\n" % " ".join(str(error).split()))
        return 1


if __name__ == "__main__":
    sys.exit(main())
