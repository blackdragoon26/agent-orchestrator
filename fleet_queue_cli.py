#!/usr/bin/env python3
"""Submit fleet work to the shared queue (queue_server.py) from the command line.

    python3 fleet_queue_cli.py submit        --repo PATH [--base REF] --task TEXT [--paths P] [--acceptance CMD] [--work-limit N] [--id ID] [--writer W] [--require-arch ARCH] [--require-tag TAG ...]
    python3 fleet_queue_cli.py submit-batch  --repo PATH [--base REF] --file tasks.jsonl
    python3 fleet_queue_cli.py runners
    python3 fleet_queue_cli.py status        [--id ID] [--all]
    python3 fleet_queue_cli.py requeue       [--status STATUS] [--id ID] [--review-only]
    python3 fleet_queue_cli.py cancel        (--id ID | --status STATUS) [--as applied|dropped]
    python3 fleet_queue_cli.py watch         --id ID [--interval SECONDS] [--timeout SECONDS]
    python3 fleet_queue_cli.py export        --id ID [--repo PATH] [--out DIR]
    python3 fleet_queue_cli.py apply         ID [--repo PATH] [--onto-head] [--commit] [-m MSG] [--test-timeout N]
    python3 fleet_queue_cli.py project add   SOURCE [--name N] [--clone-to DIR] [--force] [--wait SECONDS] [--no-wait]
    python3 fleet_queue_cli.py project list
    python3 fleet_queue_cli.py tui           [--project NAME] [--refresh SECONDS] [--ascii]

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
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import queue_apply
import queue_commits
import queue_export
import queue_watch
from queue_client import QueueClient, QueueError, _load_projects, task_from_fleet

DEFAULT_TOKEN_FILE = "~/.fleet-client/submit.token"
DEFAULT_PROJECTS_FILE = "~/.fleet-client/projects.json"
DEFAULT_CONFIG_FILE = "~/.fleet-client/config.json"
CONFIG_KEYS = (
    "url",
    "token_file",
    "projects_file",
    "cockpit_url",
    "cockpit_token_file",
)
CLOSABLE_STATUSES = ("queued", "review_pending", "ready", "escalated", "rejected")
WAIT_POLL_INTERVAL = 10
WAIT_DEFAULT_TIMEOUT = 600
RUNNER_ACTIVE_WINDOW = 120
_PROJECT_HOST = re.compile(r"[a-z0-9.-]{1,253}")
_PROJECT_PATH = re.compile(r"[A-Za-z0-9._/-]+")
_GIT_REPO_OVERRIDE_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_SUPER_PREFIX",
)
_wait_sleep = time.sleep
_wait_clock = time.time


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
    """url / token file / projects file / cockpit: env var > client config file > default.

    ``cockpit_url`` has no default (None means "no cockpit"); the cockpit
    token file defaults to the regular ``token_file``.  ``FLEET_COCKPIT_URL``
    and ``FLEET_COCKPIT_TOKEN`` override their config keys, as with the others.
    """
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
    cockpit_url = os.environ.get("FLEET_COCKPIT_URL") or config.get("cockpit_url")
    cockpit_token_file = (os.environ.get("FLEET_COCKPIT_TOKEN")
                          or config.get("cockpit_token_file") or token_file)
    return SimpleNamespace(url=url, token_file=_expand(token_file),
                           projects_file=_expand(projects_file),
                           cockpit_url=_expand(cockpit_url) if cockpit_url else cockpit_url,
                           cockpit_token_file=_expand(cockpit_token_file))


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


def _add_unpushed_commits(repo, tasks):
    """Send the commits of a base that is not on origin along with its tasks:
    runners only fetch origin. Says so once per base, and only warns when it cannot."""
    packs = {}
    for task in tasks:
        sha = task["base_sha"]
        if sha not in packs:
            packs[sha] = None
            try:
                packs[sha] = queue_commits.unpushed(_expand(repo), sha)
                if packs[sha] is not None:
                    sys.stderr.write("base %s is not pushed; its commits go to the queue "
                                     "with the task\n" % sha[:10])
            except queue_commits.PackError as error:
                sys.stderr.write("warning: base %s is not on origin and runners may not "
                                 "find it (%s)\n" % (sha, error))
        if packs[sha] is not None:
            task["commits_b64"] = packs[sha]


_ARCH_ALIASES = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
}


def _normalize_require_arch(value):
    norm = _ARCH_ALIASES.get(str(value).strip().lower())
    if norm is None:
        raise ValueError("invalid --require-arch %r (use amd64, arm64, x86_64, or aarch64)" % (value,))
    return norm


def _safe_term(value):
    return re.sub(r"[^\x20-\x7e]", "?", str(value))


def _cmd_submit(args, client, projects_file, settings):
    line = {"task": args.task}
    for key in ("id", "paths", "acceptance"):
        value = getattr(args, key)
        if value is not None:
            line[key] = value
    task = _queue_task(line, args.repo, projects_file, args.base)
    # ``--title`` and ``--short-name`` are two spellings of the one short
    # human-readable task name the fleet view shows.
    short_name = getattr(args, "short_name", None)
    if short_name:
        task["short_name"] = " ".join(str(short_name).split())
    if args.work_limit is not None:
        task["work_limit"] = args.work_limit
    if args.writer:
        task["writer"] = args.writer
    if args.require_arch:
        task["require_arch"] = _normalize_require_arch(args.require_arch)
    if getattr(args, "require_machine", None):
        task["require_machine"] = str(args.require_machine).strip()
    if getattr(args, "report", False):
        task["mode"] = "report"
    if args.require_tags:
        clean_tags = []
        for raw in args.require_tags:
            tag = str(raw).strip()
            if tag and tag not in clean_tags:
                clean_tags.append(tag)
        if clean_tags:
            task["require_tags"] = clean_tags
    _add_unpushed_commits(args.repo, [task])
    task_id = client.submit(task)
    print("submitted %s base=%s project=%s" % (task_id, task["base_sha"][:10], task["project"]))
    return 0


def _cmd_submit_batch(args, client, projects_file, settings):
    tasks = []
    seen_ids = set()
    for raw in Path(_expand(args.file)).read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        task = _queue_task(stripped, args.repo, projects_file, args.base)
        task_id = task.get("id")
        if task_id is not None:
            if task_id in seen_ids:
                raise ValueError("duplicate task id %r in batch (%s)" % (task_id, task_id))
            seen_ids.add(task_id)
        tasks.append(task)
    _add_unpushed_commits(args.repo, tasks)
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
    waiting = task.get("waiting_reason")
    if isinstance(waiting, str) and waiting.strip():
        parts.append("[%s]" % _safe_term(waiting.strip()))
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
    review_only = getattr(args, "review_only", False)
    if review_only and args.id is None:
        raise ValueError("requeue --review-only needs --id")
    ids = _ids_for(args, client)
    for task_id in ids:
        if review_only:
            # Review only: the stored patch is reviewed again, no worker is
            # asked to write the change a second time.
            client.rereview(task_id)
            print("re-review queued %s" % task_id)
        else:
            client.requeue(task_id)
            print("requeued %s" % task_id)
    print("%d task(s) %s" % (len(ids), "re-review queued" if review_only else "requeued"))
    return 0


def _cmd_cancel(args, client, projects_file, settings):
    """Close tasks: ``--as dropped`` cancels them, ``--as applied`` marks them
    applied -- their patch really landed in the repository."""
    applied = getattr(args, "outcome", "dropped") == "applied"
    ids = _ids_for(args, client)
    for task_id in ids:
        if applied:
            client.mark_applied(task_id)
            print("applied %s" % task_id)
        else:
            client.cancel(task_id)
            print("cancelled %s" % task_id)
    print("%d task(s) %s" % (len(ids), "applied" if applied else "cancelled"))
    return 0


def _health_text(health):
    if isinstance(health, dict) and health.get("ok") is True:
        return "ok"
    if isinstance(health, dict) and health.get("ok") is False:
        return "fail"
    return "unknown"


def _join_or(value, fallback):
    if not isinstance(value, list) or not value:
        return fallback
    return ",".join(_safe_term(item) for item in value)


def _cmd_runners(args, client, projects_file, settings):
    """One line per runner known to the queue:
    <runner> <online|offline>[ paused] arch=.. roles=.. tags=.. opt_in=.. health=.. task=.."""
    runners = client.list_runners()
    if not runners:
        print("no runners")
        return 0
    for entry in runners:
        if not isinstance(entry, dict):
            continue
        parts = [_safe_term(entry.get("runner", "?")),
                 "online" if entry.get("online") else "offline"]
        if entry.get("paused"):
            parts.append("paused")
        arch = entry.get("arch")
        parts.append("arch=%s" % (_safe_term(arch) if arch else "unknown"))
        parts.append("roles=%s" % _join_or(entry.get("roles"), "all"))
        parts.append("tags=%s" % _join_or(entry.get("tags"), "none"))
        parts.append("opt_in=%s" % _join_or(entry.get("opt_in_tags"), "none"))
        parts.append("health=%s" % _health_text(entry.get("health")))
        task_id = entry.get("task_id")
        parts.append("task=%s" % (_safe_term(task_id) if task_id else "idle"))
        print(" ".join(parts))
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


def _emit_line(stream, text):
    stream.write(" ".join(str(text).split()) + "\n")
    flush = getattr(stream, "flush", None)
    if callable(flush):
        flush()


def _validate_project_url(url):
    """Exact mirror of queue_store._validate_project_url."""
    if not isinstance(url, str) or not url or len(url) > 300 or url.startswith("-"):
        raise ValueError("invalid project url")
    if not url.startswith("https://"):
        raise ValueError("invalid project url")
    rest = url[len("https://"):]
    slash = rest.find("/")
    if slash <= 0:
        raise ValueError("invalid project url")
    host = rest[:slash]
    full_path = rest[slash:]
    path = rest[slash + 1:]
    if _PROJECT_HOST.fullmatch(host) is None:
        raise ValueError("invalid project url")
    if _PROJECT_PATH.fullmatch(path) is None:
        raise ValueError("invalid project url")
    if ".." in path or "//" in full_path:
        raise ValueError("invalid project url")


def _normalize_remote_url(raw):
    if raw.startswith("https://"):
        url = raw
    elif raw.startswith("git@") and ":" in raw[4:]:
        host, _, path = raw[4:].partition(":")
        url = "https://%s/%s" % (host, path)
    else:
        raise ValueError("invalid project url")
    _validate_project_url(url)
    return url


def _resolve_project_source(source):
    """Return (https_url, local_real_path_or_None) for `project add SOURCE`."""
    if source.startswith("https://") or (source.startswith("git@") and ":" in source[4:]):
        return _normalize_remote_url(source), None
    expanded = _expand(source)
    if "://" in source and not os.path.exists(expanded):
        raise ValueError("invalid project url")
    if not os.path.isdir(expanded):
        raise ValueError("not a git work tree: %s" % source)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("FLEET_QUEUE_TOKEN", None)
    check = subprocess.run(
        ["git", "-C", expanded, "rev-parse", "--is-inside-work-tree"],
        capture_output=True, stdin=subprocess.DEVNULL, env=env)
    if check.returncode != 0 or check.stdout.decode("utf-8", "replace").strip() != "true":
        raise ValueError("not a git work tree: %s" % source)
    real_path = os.path.realpath(expanded)
    remote = subprocess.run(
        ["git", "-C", real_path, "remote", "get-url", "origin"],
        capture_output=True, stdin=subprocess.DEVNULL, env=env)
    if remote.returncode != 0:
        raise ValueError("no origin remote in %s" % source)
    raw_url = remote.stdout.decode("utf-8", "replace").strip()
    if not raw_url:
        raise ValueError("no origin remote in %s" % source)
    return _normalize_remote_url(raw_url), real_path


def _default_project_name(url):
    rest = url[len("https://"):]
    slash = rest.find("/")
    path = rest[slash + 1:] if slash >= 0 else ""
    component = path.rstrip("/").rsplit("/", 1)[-1]
    if component.endswith(".git"):
        component = component[:-4]
    name = component.lower()
    name = re.sub(r"[^a-z0-9._-]", "-", name)
    name = re.sub(r"^[^a-z0-9]+", "", name)
    if not name:
        raise ValueError("cannot derive default project name from URL; pass --name")
    return name


def _read_projects_doc(projects_file):
    file_path = os.path.abspath(_expand(projects_file))
    if not os.path.exists(file_path):
        return file_path, {"projects": []}
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as error:
        raise ValueError("cannot load projects file %s: %s" % (projects_file, error))
    if not isinstance(doc, dict):
        raise ValueError("projects file %s must be a JSON object" % projects_file)
    entries = doc.get("projects")
    if entries is not None and not isinstance(entries, list):
        raise ValueError("projects file %s: 'projects' must be a list" % projects_file)
    return file_path, doc


def _resolve_entry_path(raw_path, base_dir):
    expanded = os.path.expanduser(raw_path)
    if not os.path.isabs(expanded):
        expanded = os.path.join(base_dir, expanded)
    return os.path.realpath(expanded)


def _check_projects_conflict(projects_file, name, target_real, force):
    file_path, doc = _read_projects_doc(projects_file)
    base_dir = os.path.dirname(file_path)
    for entry in doc.get("projects") or []:
        if isinstance(entry, dict) and entry.get("name") == name:
            raw = entry.get("path")
            existing_real = _resolve_entry_path(raw, base_dir) if isinstance(raw, str) else None
            if existing_real != target_real and not force:
                raise ValueError("project %s is already mapped to %s (use --force to replace)"
                                 % (name, raw))


def _update_projects_file(projects_file, name, target_real, force):
    file_path, doc = _read_projects_doc(projects_file)
    base_dir = os.path.dirname(file_path)
    new_doc = dict(doc)
    old_entries = list(doc.get("projects") or [])
    new_entries = []
    replaced = False
    for entry in old_entries:
        if isinstance(entry, dict) and entry.get("name") == name:
            raw = entry.get("path")
            existing_real = _resolve_entry_path(raw, base_dir) if isinstance(raw, str) else None
            if existing_real == target_real:
                if not replaced:
                    new_entries.append(entry)
                    replaced = True
                continue
            if not force:
                raise ValueError("project %s is already mapped to %s (use --force to replace)"
                                 % (name, raw))
            if not replaced:
                # --force replaces the mapping, not the whole entry: local-only
                # keys ('test', 'after_apply') and the rest survive a re-add.
                replacement = dict(entry)
                replacement["name"] = name
                replacement["path"] = target_real
                new_entries.append(replacement)
                replaced = True
            continue
        new_entries.append(entry)
    if not replaced:
        new_entries.append({"name": name, "path": target_real})
    new_doc["projects"] = new_entries

    parent = os.path.dirname(file_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".projects.", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(new_doc, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, file_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _clone_project(url, clone_dir):
    expanded = os.path.abspath(_expand(clone_dir))
    if os.path.lexists(expanded):
        raise ValueError("clone destination already exists: %s" % clone_dir)
    env = dict(os.environ)
    for key in _GIT_REPO_OVERRIDE_VARS:
        env.pop(key, None)
    env.pop("FLEET_QUEUE_TOKEN", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", "clone", "--quiet", "--", url, expanded],
        capture_output=True, stdin=subprocess.DEVNULL, env=env)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or ("exit %d" % proc.returncode)
        raise ValueError("git clone failed: %s" % detail)
    return os.path.realpath(expanded)


def wait_for_project(list_runners, project, timeout=WAIT_DEFAULT_TIMEOUT,
                     interval=WAIT_POLL_INTERVAL, out=None,
                     sleep=time.sleep, clock=time.time):
    """Poll list_runners() every `interval` seconds until every active,
    unpaused runner reporting a projects dict includes `project`.
    Returns 0 when all waited-for runners are ready, 3 on timeout or when no
    runner is online to serve `project` -- an empty waiting set is not
    readiness, so it never reports success."""
    stream = sys.stdout if out is None else out
    start = None
    seen_state = {}
    while True:
        runners = list_runners()
        now = clock()
        if start is None:
            start = now
        missing = []
        online = 0
        waiting = 0
        for entry in runners:
            if not isinstance(entry, dict):
                continue
            rname = entry.get("runner")
            if not isinstance(rname, str) or not rname:
                continue
            last_seen = entry.get("last_seen")
            paused = bool(entry.get("paused"))
            if last_seen is not None and (now - last_seen) > RUNNER_ACTIVE_WINDOW:
                continue
            if not paused and last_seen is None:
                continue
            online += 1
            if paused:
                state = "paused"
            else:
                waiting += 1
                projects = entry.get("projects")
                if projects is None:
                    state = "old runner, cannot tell"
                elif isinstance(projects, dict) and project in projects:
                    roles = projects[project]
                    roles_str = "+".join(roles) if roles else "-"
                    state = "ready %s" % roles_str
                else:
                    state = "not yet"
                    missing.append(rname)
            if seen_state.get(rname) != state:
                _emit_line(stream, "%s %s" % (rname, state))
                seen_state[rname] = state
        if not waiting:
            # Nothing is online to pick the project up: an empty `missing` list
            # here means "no one to wait for", never "everyone is ready".
            if online:
                _emit_line(stream, "no unpaused runner online: nothing will serve %s yet"
                           % project)
            else:
                _emit_line(stream, "no runners online: nothing will serve %s yet" % project)
            return 3
        if not missing:
            return 0
        if (now - start) >= timeout:
            _emit_line(stream, "timeout waiting for runners: %s" % ", ".join(missing))
            return 3
        sleep(interval)


def _cmd_project_add(args, client, projects_file, settings):
    url, local_real = _resolve_project_source(args.source)
    if local_real is not None and args.clone_to is not None:
        raise ValueError("--clone-to cannot be used with a local repository path")
    name = args.name if args.name is not None else _default_project_name(url)
    clone_abs = None
    if local_real is None and args.clone_to is not None:
        # Check the destination and the local mapping *before* registering: a
        # refused --clone-to must not leave a project on the queue.  lexists on
        # the absolute path matches _clone_project (a dangling symlink counts as
        # occupied); realpath is only for the path-conflict comparison.
        clone_abs = os.path.abspath(_expand(args.clone_to))
        if os.path.lexists(clone_abs):
            raise ValueError("clone destination already exists: %s" % args.clone_to)
        _check_projects_conflict(projects_file, name, os.path.realpath(clone_abs),
                                 force=args.force)
    elif local_real is not None:
        # The local mapping is checked before registering too: a name already
        # mapped to another folder must fail here, never after the project has
        # landed on the queue.
        _check_projects_conflict(projects_file, name, local_real, force=args.force)
    if client is None:
        client = QueueClient(settings.url, settings.token_file)
    try:
        registered = client.add_project(name, url)
    except QueueError as error:
        if error.status == 409:
            raise ValueError("project %s is registered with another url" % name) from None
        if error.status == 400:
            raise ValueError(error.message) from None
        raise
    reg_name = registered["name"]
    reg_url = registered["url"]
    _emit_line(sys.stdout, "registered %s %s" % (reg_name, reg_url))

    if local_real is not None:
        _update_projects_file(projects_file, reg_name, local_real, force=args.force)
    elif clone_abs is not None:
        cloned_real = _clone_project(reg_url, args.clone_to)
        _update_projects_file(projects_file, reg_name, cloned_real, force=args.force)
    else:
        _emit_line(
            sys.stdout,
            "hint: no local mapping added; use --clone-to DIR or add from a local clone",
        )

    if args.no_wait:
        return 0
    return wait_for_project(
        client.list_runners,
        reg_name,
        timeout=args.wait,
        interval=WAIT_POLL_INTERVAL,
        out=sys.stdout,
        sleep=_wait_sleep,
        clock=_wait_clock,
    )


def _cmd_project_list(args, client, projects_file, settings):
    projects = client.list_projects()
    runners = client.list_runners()
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        pname = proj.get("name", "")
        purl = proj.get("url", "")
        parts = [str(pname), str(purl)]
        for runner in runners:
            if not isinstance(runner, dict):
                continue
            rname = runner.get("runner")
            if not isinstance(rname, str) or not rname:
                continue
            rprojs = runner.get("projects")
            if rprojs is None:
                parts.append("%s=?" % rname)
            elif isinstance(rprojs, dict) and pname in rprojs:
                roles = rprojs[pname]
                parts.append("%s=%s" % (rname, "+".join(roles) if roles else "-"))
            else:
                parts.append("%s=-" % rname)
        _emit_line(sys.stdout, " ".join(parts))
    return 0


def _cmd_apply(args, client, projects_file, settings):
    argv = [
        "--id", args.id,
        "--queue", settings.url,
        "--token-file", settings.token_file,
        "--projects", settings.projects_file,
    ]
    if args.repo is not None:
        argv += ["--repo", args.repo]
    if args.onto_head:
        argv.append("--onto-head")
    if args.commit:
        argv.append("--commit")
    if args.message is not None:
        argv += ["-m", args.message]
    if args.test_timeout is not None:
        argv += ["--test-timeout", str(args.test_timeout)]
    try:
        return queue_apply.main(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1


def _cmd_tui(args, client, projects_file, settings):
    # Textual itself missing -> the dedicated install hint.
    try:
        import textual  # noqa: F401
    except ImportError:
        sys.stderr.write(
            "fleet_queue_cli: fleet tui requires textual "
            "(install into ~/.local/share/fleet-tui-venv or pip install textual)\n"
        )
        return 1
    # Textual is importable, so any failure here is a real bug in fleet_tui:
    # report the original exception type and message, never blame textual.
    try:
        import fleet_tui
    except Exception as exc:
        sys.stderr.write(
            "fleet_queue_cli: cannot start the tui: %s: %s\n"
            % (type(exc).__name__, exc)
        )
        return 1
    return fleet_tui.run_tui(
        client=client,
        projects_file=projects_file,
        settings=settings,
        project=args.project,
        refresh=args.refresh,
        ascii_only=args.ascii,
        cockpit_url=getattr(settings, "cockpit_url", None),
        cockpit_token_file=getattr(settings, "cockpit_token_file", None),
    )


def _non_negative_seconds(value):
    number = _seconds(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("seconds must be non-negative")
    return number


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
    s.add_argument("--writer", help="pin the task to this provider (writer)")
    s.add_argument("--require-arch", dest="require_arch",
                   help="only runners on this arch (amd64, arm64, x86_64, aarch64) may take it")
    s.add_argument("--machine", "--require-machine", dest="require_machine", default=None,
                   metavar="NAME", help="pin the task to this specific machine/runner name")
    s.add_argument("--report", "--read-only", dest="report", action="store_true",
                   help="read-only report task: finishes as done with no code changes")
    s.add_argument("--require-tag", action="append", dest="require_tags", default=None,
                   metavar="TAG", help="runner must carry this tag; repeatable")
    s.add_argument("--title", "--short-name", dest="short_name", default=None,
                   metavar="NAME",
                   help="short human-readable task name shown by the fleet view "
                        "(one line; --short-name is the same flag)")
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

    rn = sub.add_parser("runners", help="list runners known to the queue")
    rn.set_defaults(fn=_cmd_runners, needs_client=True)

    rq = sub.add_parser("requeue", help="queue a task again (or re-review its stored patch)")
    rq.add_argument("--status", default="escalated")
    rq.add_argument("--id")
    rq.add_argument("--review-only", dest="review_only", action="store_true",
                    help="review the stored patch again instead of rewriting it "
                         "(needs --id; valid from escalated, rejected or ready)")
    rq.set_defaults(fn=_cmd_requeue)

    cl = sub.add_parser("cancel")
    target = cl.add_mutually_exclusive_group(required=True)
    target.add_argument("--id")
    target.add_argument("--status", choices=CLOSABLE_STATUSES)
    cl.add_argument("--as", dest="outcome", choices=("applied", "dropped"), default="dropped",
                    help="parity with fleet.py close: 'applied' marks a ready task "
                         "applied (its patch landed), 'dropped' cancels it")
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

    ap_apply = sub.add_parser("apply", help="apply a ready task's reviewed patch via queue_apply")
    ap_apply.add_argument("id")
    ap_apply.add_argument("--repo")
    ap_apply.add_argument("--onto-head", action="store_true", dest="onto_head")
    ap_apply.add_argument("--commit", action="store_true")
    ap_apply.add_argument("-m", "--message", dest="message")
    ap_apply.add_argument("--test-timeout", type=float, dest="test_timeout")
    ap_apply.set_defaults(fn=_cmd_apply, needs_client=False)

    proj = sub.add_parser("project", help="register or list projects on the queue")
    proj_sub = proj.add_subparsers(dest="project_cmd", required=True)

    p_add = proj_sub.add_parser("add", help="register a project and update the local mapping")
    p_add.add_argument("source", metavar="SOURCE")
    p_add.add_argument("--name")
    p_add.add_argument("--clone-to", dest="clone_to", metavar="DIR")
    p_add.add_argument("--force", action="store_true")
    p_add.add_argument("--wait", type=_non_negative_seconds, default=WAIT_DEFAULT_TIMEOUT,
                       metavar="SECONDS",
                       help="seconds to wait for runners (default %d)" % WAIT_DEFAULT_TIMEOUT)
    p_add.add_argument("--no-wait", action="store_true", dest="no_wait")
    p_add.set_defaults(fn=_cmd_project_add, needs_client=False)

    p_list = proj_sub.add_parser("list", help="list registered projects and runner readiness")
    p_list.set_defaults(fn=_cmd_project_list)

    tui = sub.add_parser("tui", help="launch interactive Textual TUI for the fleet queue")
    tui.add_argument("--project", default="all", help="initial project tab (default: all)")
    tui.add_argument("--refresh", type=_interval, default=2.0,
                     help="seconds between queue polls (default 2.0, minimum 1)")
    tui.add_argument("--ascii", action="store_true",
                     help="use plain-text icons instead of Nerd Font glyphs")
    tui.set_defaults(fn=_cmd_tui, needs_client=True)

    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        settings = _resolve_settings()
        client = None
        if getattr(args, "needs_client", True):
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
