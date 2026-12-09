#!/usr/bin/env python3
"""Submit fleet work to the shared queue (queue_server.py) from the command line.

    python3 fleet_queue_cli.py submit        --repo PATH [--base REF] --task TEXT [--paths P] [--acceptance CMD] [--work-limit N] [--id ID]
    python3 fleet_queue_cli.py submit-batch  --repo PATH [--base REF] --file tasks.jsonl
    python3 fleet_queue_cli.py status        [--id ID] [--all]
    python3 fleet_queue_cli.py requeue       [--status STATUS] [--id ID]
    python3 fleet_queue_cli.py cancel        (--id ID | --status STATUS) [--as applied|dropped]
    python3 fleet_queue_cli.py watch         --id ID [--interval SECONDS] [--timeout SECONDS]
    python3 fleet_queue_cli.py export        --id ID [--repo PATH] [--out DIR]

Commands and flags mirror the matching fleet.py commands. The queue URL, the
token file and the projects file each resolve per value from the environment
(FLEET_QUEUE_URL, FLEET_QUEUE_TOKEN, FLEET_QUEUE_PROJECTS), then from the
client config file (FLEET_CLIENT_CONFIG, default ~/.fleet-client/config.json:
a JSON object with optional string keys "url", "token_file", "projects_file"),
then from the built-in defaults (token file ~/.fleet-client/submit.token,
projects file ~/.fleet-client/projects.json; the URL has no default).
`watch` polls one task in queue_watch.py until it is ready (exit 0),
escalated/rejected/cancelled (exit 2), times out (exit 3) or is unknown
(exit 1); `export` hands a ready task to queue_export.main and returns its
exit code. A QueueError or ValueError exits nonzero with a one-line error.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import queue_export
import queue_watch
from queue_client import QueueClient, QueueError, _load_projects, task_from_fleet

DEFAULT_TOKEN_FILE = "~/.fleet-client/submit.token"
DEFAULT_PROJECTS_FILE = "~/.fleet-client/projects.json"
DEFAULT_CONFIG_FILE = "~/.fleet-client/config.json"
CONFIG_KEYS = ("url", "token_file", "projects_file")
CLOSABLE_STATUSES = ("queued", "review_pending", "ready", "escalated", "rejected")


def _expand(path):
    return os.path.expanduser(str(path))


def _config_path():
    return _expand(os.environ.get("FLEET_CLIENT_CONFIG") or DEFAULT_CONFIG_FILE)


def _load_config(path):
    """The client config file as {known key: string}; {} when it is absent.

    A file that exists but is readable or writable by group or others, is not
    valid JSON, is not a JSON object, or gives a known key a non-string value
    raises ValueError naming the file. Unknown keys are ignored.
    """
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return {}
    if mode & 0o077:
        raise ValueError("client config %s must not be readable or writable by group or others"
                         % path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except (OSError, ValueError) as error:
        raise ValueError("cannot read client config %s: %s" % (path, error))
    try:
        doc = json.loads(raw)
    except ValueError:
        raise ValueError("client config %s is not valid JSON" % path)
    if not isinstance(doc, dict):
        raise ValueError("client config %s must be a JSON object" % path)
    config = {}
    for key in CONFIG_KEYS:
        if key in doc:
            value = doc[key]
            if not isinstance(value, str):
                raise ValueError('client config %s: "%s" must be a string' % (path, key))
            config[key] = value
    return config


def _resolve_settings():
    """url / token file / projects file: env var > client config file > default."""
    path = _config_path()
    config = _load_config(path)
    url = os.environ.get("FLEET_QUEUE_URL") or config.get("url")
    if not url:
        raise ValueError('FLEET_QUEUE_URL is not set: export FLEET_QUEUE_URL or set "url" in %s'
                         % path)
    token_file = (os.environ.get("FLEET_QUEUE_TOKEN") or config.get("token_file")
                  or DEFAULT_TOKEN_FILE)
    projects_file = (os.environ.get("FLEET_QUEUE_PROJECTS") or config.get("projects_file")
                     or DEFAULT_PROJECTS_FILE)
    return SimpleNamespace(url=url, token_file=_expand(token_file),
                           projects_file=_expand(projects_file))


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


def _cmd_submit(args, client, projects_file, settings):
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


def _cmd_submit_batch(args, client, projects_file, settings):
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


def _cmd_status(args, client, projects_file, settings):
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


def _cmd_requeue(args, client, projects_file, settings):
    ids = _ids_for(args, client)
    for task_id in ids:
        client.requeue(task_id)
        print("requeued %s" % task_id)
    print("%d task(s) requeued" % len(ids))
    return 0


def _cmd_cancel(args, client, projects_file, settings):
    ids = _ids_for(args, client)
    for task_id in ids:
        client.cancel(task_id)
        print("cancelled %s" % task_id)
    print("%d task(s) cancelled" % len(ids))
    return 0


def _cmd_watch(args, client, projects_file, settings):
    return queue_watch.watch(client.status, args.id, args.interval, args.timeout,
                             sys.stdout, time.sleep, datetime.datetime.now)


def _projects_repo(projects_file, project):
    """Path of the projects-file entry named `project`, or None when the file
    cannot be read or has no such entry."""
    try:
        return _load_projects(projects_file).get(project)
    except ValueError:
        return None


def _cmd_export(args, client, projects_file, settings):
    task_id = args.id
    out_dir = _expand(args.out) if args.out else _expand(os.path.join("~/fleet-out", task_id))
    # Refuse before the queue is contacted: nothing may be written into an
    # --out that already holds something.
    if os.path.exists(out_dir) and (not os.path.isdir(out_dir) or os.listdir(out_dir)):
        raise ValueError("export --out %s exists and is not an empty directory" % out_dir)
    doc = client.status(task_id)
    project = doc.get("project") if isinstance(doc, dict) else None
    repo = _expand(args.repo) if args.repo else _projects_repo(projects_file, project)
    if args.repo is None and repo is None:
        print("no local repo for project %s: tree not checked" % (project,))
    argv = ["--queue", settings.url, "--token-file", settings.token_file,
            "--id", task_id, "--out", out_dir]
    if repo is not None:
        argv += ["--repo", repo]
    return queue_export.main(argv)


def _seconds(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("invalid seconds value: %r" % (value,))


def _interval(value):
    number = _seconds(value)
    if number < 1:
        raise argparse.ArgumentTypeError("interval must be at least 1 second")
    return number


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

    w = sub.add_parser("watch", help="poll one task's status until it finishes")
    w.add_argument("--id", required=True)
    w.add_argument("--interval", type=_interval, default=20,
                   help="seconds between polls (default 20, minimum 1)")
    w.add_argument("--timeout", type=_seconds, default=0,
                   help="give up after this many seconds (default 0: never)")
    w.set_defaults(fn=_cmd_watch)

    ex = sub.add_parser("export", help="export a ready task's reviewed change via queue_export")
    ex.add_argument("--id", required=True)
    ex.add_argument("--repo", help="default: the projects-file path of the task's project")
    ex.add_argument("--out", help="default: ~/fleet-out/ID")
    ex.set_defaults(fn=_cmd_export)

    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        settings = _resolve_settings()
        client = QueueClient(settings.url, settings.token_file)
        return args.fn(args, client, settings.projects_file, settings)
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
