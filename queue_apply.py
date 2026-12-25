#!/usr/bin/env python3
"""Apply a ready task's reviewed patch from the shared fleet queue to a local
repository safely.

Usage:
    python3 queue_apply.py --id ID [--repo PATH] [--queue URL]
        [--token-file PATH] [--projects PATH] [--onto-head]
        [--commit -m MSG] [--test-timeout SECONDS]

Exit codes:
    0  applied and verified (and committed if --commit)
    1  failed and undone (or git commit failed; changes stay staged)
    2  refused before touching the repository (or CLI usage error)
    3  undo could not prove a clean working tree / unchanged HEAD
    4  applied, recorded as applied, but a post-apply hook failed (changes kept)
"""

import argparse
import base64
import binascii
import contextlib
import fnmatch
import hashlib
import hmac
import io
import json
import math
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from queue_client import _load_projects
from queue_export import (
    HTTP_TIMEOUT,
    _NoRedirect,
    _SHA,
    _SHA256_HEX,
    _TASK_ID,
    _load_token,
    _reproduces_tree,
)

DEFAULT_TOKEN_FILE = "~/.fleet-client/submit.token"
DEFAULT_PROJECTS_FILE = "~/.fleet-client/projects.json"
DEFAULT_TEST_TIMEOUT = 3600

# Best-effort ledger of successfully applied tasks, read by the fleet TUI to
# label a cancelled-in-the-queue task "done" when its patch was applied.
# Tests override the path with this env var.
APPLIED_LEDGER_ENV = "FLEET_QUEUE_APPLIED_LEDGER"
APPLIED_LEDGER_DEFAULT = "~/.cache/fleet-queue/applied.json"

_GIT_REPO_OVERRIDE_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_SUPER_PREFIX",
)

_IN_PROGRESS_MARKERS = (
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REBASE_HEAD", "rebase"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase/am"),
    ("sequencer", "cherry-pick/sequencer"),
)

_PATH_CHUNK = 500


class _RefuseError(Exception):
    """Refusal before touching the repository (exit code 2)."""


def _redact(text, token):
    out = str(text)
    if token:
        out = out.replace(token, "<redacted>")
    return out


def _write(stream, text, token=None):
    stream.write(_redact(text, token))
    stream.flush()


def _err(stderr, msg, token=None):
    _write(stderr, "queue_apply: %s\n" % msg, token=token)


def applied_ledger_path():
    """The applied-ledger file: ``$FLEET_QUEUE_APPLIED_LEDGER`` or the default."""
    override = os.environ.get(APPLIED_LEDGER_ENV)
    if override and str(override).strip():
        return os.path.expanduser(str(override))
    return os.path.expanduser(APPLIED_LEDGER_DEFAULT)


def record_applied(task_id, repo_path):
    """Record one successful apply in the applied ledger (never raises).

    Appends ``{"task_id", "at", "rc": 0, "repo"}`` under ``{"applied":
    {task_id: ...}}`` at ``~/.cache/fleet-queue/applied.json`` (env override
    ``FLEET_QUEUE_APPLIED_LEDGER``).  The directory is created 0700, the
    file is written 0600 via a temp file + ``os.replace`` (atomic), and any
    error is swallowed: the ledger is bookkeeping for the TUI's "done
    (applied)" label, never a reason to fail an apply.
    """
    try:
        task_id = str(task_id)
        path = applied_ledger_path()
        entry = {
            "task_id": task_id,
            "at": time.time(),
            "rc": 0,
            "repo": os.path.abspath(str(repo_path)),
        }
        data = {"applied": {}}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict) and isinstance(loaded.get("applied"), dict):
                data = loaded
        except (OSError, ValueError):
            # Missing or corrupt ledger: start fresh, never fail the apply.
            pass
        applied = data.get("applied")
        if not isinstance(applied, dict):
            applied = {}
            data["applied"] = applied
        applied[task_id] = entry
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        fd, tmp_path = tempfile.mkstemp(
            prefix=".applied-", suffix=".tmp", dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception:
        pass


def _git_env(preserve_identity=False):
    if preserve_identity:
        env = dict(os.environ)
        for key in _GIT_REPO_OVERRIDE_VARS:
            env.pop(key, None)
    else:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("FLEET_QUEUE_TOKEN", None)
    return env


def _git(repo, *args, literal_pathspecs=False, preserve_identity=False, input_bytes=None):
    cmd = ["git"]
    if literal_pathspecs:
        cmd.append("--literal-pathspecs")
    cmd.extend(["-C", str(repo), *args])
    return subprocess.run(
        cmd,
        capture_output=True,
        env=_git_env(preserve_identity=preserve_identity),
        input=input_bytes,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
    )


def _fetch_export(queue_url, task_id, token, timeout=HTTP_TIMEOUT):
    """GET /v1/tasks/<id>/export with Bearer token, proxies disabled, redirects
    never followed. Returns (doc, patch_bytes) or raises _RefuseError."""
    if not isinstance(queue_url, str) or not queue_url.strip():
        raise _RefuseError("missing queue URL (--queue or FLEET_QUEUE_URL)")
    parsed = urllib.parse.urlsplit(queue_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise _RefuseError("invalid queue URL")

    url = (queue_url.strip().rstrip("/")
           + "/v1/tasks/%s/export" % urllib.parse.quote(str(task_id), safe=""))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Authorization": "Bearer " + token},
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read()
    except urllib.error.HTTPError as error:
        # Never echo raw body or headers; any non-200 including 3xx is refused.
        code = error.code
        try:
            error.close()
        except Exception:
            pass
        raise _RefuseError("export request failed with HTTP %d" % code) from None
    except urllib.error.URLError as error:
        reason = _redact(getattr(error, "reason", error), token)
        raise _RefuseError("cannot reach queue: %s" % reason) from None
    except Exception as error:
        raise _RefuseError("export request failed: %s" % _redact(error, token)) from None

    if status != 200:
        raise _RefuseError("export request returned HTTP %d" % status)

    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _RefuseError("export response is not valid JSON") from None
    if not isinstance(doc, dict):
        raise _RefuseError("export response must be a JSON object")

    resp_task_id = doc.get("task_id")
    project = doc.get("project")
    base_sha = doc.get("base_sha")
    tree_id = doc.get("tree_id")
    digest = doc.get("digest")
    patch_b64 = doc.get("patch_b64")

    if not isinstance(resp_task_id, str) or resp_task_id != task_id:
        raise _RefuseError("export missing or mismatched task_id")
    if not isinstance(project, str) or not project:
        raise _RefuseError("export missing project")
    if not (
        isinstance(base_sha, str)
        and isinstance(tree_id, str)
        and isinstance(digest, str)
        and isinstance(patch_b64, str)
    ):
        raise _RefuseError("export missing required field")
    if not (
        _SHA.fullmatch(base_sha)
        and _SHA.fullmatch(tree_id)
        and _SHA256_HEX.fullmatch(digest)
    ):
        raise _RefuseError("export has malformed sha or digest")

    try:
        patch = base64.b64decode(patch_b64, validate=True)
    except (binascii.Error, ValueError):
        raise _RefuseError("export has invalid base64 patch") from None
    if base64.b64encode(patch).decode("ascii") != patch_b64:
        raise _RefuseError("export has non-canonical base64 patch")
    if not hmac.compare_digest(hashlib.sha256(patch).hexdigest(), digest):
        raise _RefuseError("patch digest mismatch")

    return doc, patch


def _notify_applied(queue_url, task_id, token, timeout=HTTP_TIMEOUT):
    """Tell the queue the task is ``applied``: POST /v1/actions
    ``{"action": "mark_applied", "task_id": ...}``. Returns True on a 2xx.

    Best effort by design: the patch already landed, so a queue that predates
    the action, a submit-only token that is refused, or a queue that cannot be
    reached is *not* a failure -- nothing here raises, and nothing is printed.
    """
    if not isinstance(queue_url, str) or not queue_url.strip():
        return False
    parsed = urllib.parse.urlsplit(queue_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    url = queue_url.strip().rstrip("/") + "/v1/actions"
    body = json.dumps({"action": "mark_applied", "task_id": task_id}).encode("utf-8")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": "Bearer " + str(token or ""),
            "Content-Type": "application/json",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as error:
        try:
            error.close()
        except Exception:
            pass
        return False
    except Exception:
        return False


def _load_local_projects(projects_file):
    """Load project path map via queue_client._load_projects and also read the
    local-only optional per-entry keys ('test', 'after_apply')."""
    try:
        paths_by_name = _load_projects(projects_file)
    except TypeError as error:
        raise ValueError("malformed projects file %s: %s" % (projects_file, error)) from None
    file_path = os.path.abspath(os.path.expanduser(str(projects_file)))
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as error:
        raise ValueError("cannot load projects file %s: %s" % (projects_file, error)) from None

    entries_by_name = {}
    if isinstance(doc, dict):
        raw_projects = doc.get("projects") or []
        if not isinstance(raw_projects, list):
            raise ValueError("projects file %s: 'projects' must be a list" % projects_file)
        for entry in raw_projects:
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("name"), str)
                and isinstance(entry.get("path"), str)
            ):
                entries_by_name[entry["name"]] = entry
    return paths_by_name, entries_by_name


def _validate_entry_config(entry):
    """Extract and validate local-only 'test' and optional 'after_apply' from a
    projects entry. Never reads anything from the queue."""
    if not isinstance(entry, dict):
        raise _RefuseError("missing project entry in local projects file for test command")
    test_cmd = entry.get("test")
    if not isinstance(test_cmd, str) or not test_cmd.strip():
        raise _RefuseError("project entry is missing a non-empty 'test' command")

    raw_hooks = entry.get("after_apply")
    hooks = []
    if raw_hooks is not None:
        if not isinstance(raw_hooks, list):
            raise _RefuseError("project entry 'after_apply' must be a list")
        for idx, item in enumerate(raw_hooks):
            if not isinstance(item, dict):
                raise _RefuseError("after_apply[%d] must be an object" % idx)
            patterns = item.get("if_changed")
            run_cmd = item.get("run")
            if (
                not isinstance(patterns, list)
                or not all(isinstance(p, str) and p for p in patterns)
            ):
                raise _RefuseError(
                    "after_apply[%d].if_changed must be a list of patterns" % idx
                )
            if not isinstance(run_cmd, str) or not run_cmd.strip():
                raise _RefuseError(
                    "after_apply[%d].run must be a non-empty shell command" % idx
                )
            hooks.append({"if_changed": list(patterns), "run": run_cmd})
    return test_cmd, hooks


def _verify_work_tree_top_level(repo_path):
    if not os.path.isdir(repo_path):
        raise _RefuseError("repo path is not a directory: %s" % repo_path)
    proc = _git(repo_path, "rev-parse", "--is-inside-work-tree", "--show-toplevel")
    if proc.returncode != 0:
        raise _RefuseError("repo is not a git work tree: %s" % repo_path)
    lines = proc.stdout.decode("utf-8", "surrogateescape").splitlines()
    if len(lines) < 2 or lines[0].strip() != "true":
        raise _RefuseError("repo is not a git work tree: %s" % repo_path)
    toplevel = os.path.realpath(lines[1])
    if toplevel != os.path.realpath(repo_path):
        raise _RefuseError(
            "repo must be a git work tree top level (top level is %s)" % toplevel
        )
    return toplevel


def _in_progress_op(repo_path):
    proc = _git(repo_path, "rev-parse", "--git-dir")
    if proc.returncode != 0:
        return "unknown git state"
    raw = proc.stdout.decode("utf-8", "surrogateescape").strip()
    git_dir = raw if os.path.isabs(raw) else os.path.join(repo_path, raw)
    for marker, label in _IN_PROGRESS_MARKERS:
        if os.path.exists(os.path.join(git_dir, marker)):
            return label
    return None


def _check_clean_and_idle(repo_path):
    op = _in_progress_op(repo_path)
    if op is not None:
        raise _RefuseError("refusing to apply while %s is in progress" % op)
    proc = _git(repo_path, "status", "--porcelain", "--untracked-files=all")
    if proc.returncode != 0:
        raise _RefuseError("git status failed in %s" % repo_path)
    if proc.stdout != b"":
        raise _RefuseError("working tree is not clean")


def _rev_parse_commit(repo_path, ref):
    proc = _git(repo_path, "rev-parse", "--verify", "%s^{commit}" % ref)
    if proc.returncode != 0:
        return None
    sha = proc.stdout.decode("utf-8", "replace").strip()
    if not _SHA.fullmatch(sha):
        return None
    return sha


def _is_safe_relpath(path):
    if not path or os.path.isabs(path) or "\x00" in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if parts[0] == ".git":
        return False
    return True


def _patch_paths(repo_path, patch_file):
    """Return every repo-relative path touched by patch_file using
    `git apply --numstat -z`."""
    proc = _git(repo_path, "apply", "--numstat", "-z", patch_file)
    if proc.returncode != 0:
        raise _RefuseError("cannot inspect patch paths")
    raw = proc.stdout
    parts = raw.split(b"\x00")
    paths = []
    seen = set()

    def add(raw_path):
        path = raw_path.decode("utf-8", "surrogateescape")
        if not _is_safe_relpath(path):
            raise _RefuseError("unsafe path in patch: %r" % (path,))
        if path not in seen:
            seen.add(path)
            paths.append(path)

    i = 0
    while i < len(parts):
        entry = parts[i]
        if not entry:
            i += 1
            continue
        fields = entry.split(b"\t", 2)
        if len(fields) != 3:
            raise _RefuseError("unexpected git apply --numstat output")
        path_bytes = fields[2]
        if path_bytes == b"":
            if i + 2 >= len(parts):
                raise _RefuseError("truncated rename record in git apply --numstat")
            add(parts[i + 1])
            add(parts[i + 2])
            i += 3
        else:
            add(path_bytes)
            i += 1
    return paths


def _chunks(items, size=_PATH_CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _classify_paths_at_head(repo_path, head_sha, paths):
    """Split paths into (in_head, added_paths) relative to head_sha."""
    if not paths:
        return [], []
    head_set = set()
    for chunk in _chunks(paths):
        proc = _git(
            repo_path,
            "ls-tree",
            "-r",
            "-z",
            head_sha,
            "--",
            *chunk,
            literal_pathspecs=True,
        )
        if proc.returncode != 0:
            raise _RefuseError("git ls-tree failed")
        for record in proc.stdout.split(b"\x00"):
            if not record:
                continue
            tab = record.find(b"\t")
            if tab != -1:
                head_set.add(record[tab + 1 :].decode("utf-8", "surrogateescape"))
    in_head = [p for p in paths if p in head_set]
    added_paths = [p for p in paths if p not in head_set]
    return in_head, added_paths


def _existing_parent_dirs(repo_path, paths):
    existing = set()
    for rel in paths:
        parent = os.path.dirname(rel)
        while parent:
            if parent not in existing and os.path.isdir(os.path.join(repo_path, parent)):
                existing.add(parent)
            parent = os.path.dirname(parent)
    return existing


def _staged_changed_paths(repo_path):
    proc = _git(repo_path, "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD")
    if proc.returncode != 0:
        return []
    paths = [
        item.decode("utf-8", "surrogateescape")
        for item in proc.stdout.split(b"\x00")
        if item
    ]
    return sorted(paths)


def _undo(repo_path, head_sha, in_head, added_paths, pre_existing_dirs, stderr, token):
    """Restore exactly the starting state without a hard reset and without
    touching files outside the patch. Returns True if a clean tree and
    unchanged HEAD are proven, else prints status and returns False (exit 3)."""
    repo_real = os.path.realpath(repo_path)

    # 1. Remove added paths from index and delete them from work tree first
    # (handles file-to-dir / dir-to-file replacements cleanly).
    for chunk in _chunks(added_paths):
        _git(
            repo_path,
            "rm",
            "--cached",
            "--force",
            "--ignore-unmatch",
            "--",
            *chunk,
            literal_pathspecs=True,
        )
    for rel in added_paths:
        if not _is_safe_relpath(rel):
            continue
        full = os.path.join(repo_real, rel)
        parent_real = os.path.realpath(os.path.dirname(full))
        if parent_real != repo_real and not parent_real.startswith(repo_real + os.sep):
            continue
        if os.path.lexists(full):
            if not (os.path.isdir(full) and not os.path.islink(full)):
                try:
                    os.unlink(full)
                except OSError:
                    pass
        # Clean up empty parent directories that did not exist before apply.
        parent = os.path.dirname(rel)
        while parent and parent not in pre_existing_dirs:
            full_dir = os.path.join(repo_real, parent)
            try:
                os.rmdir(full_dir)
            except OSError:
                break
            parent = os.path.dirname(parent)

    # 2. Restore index and work tree from HEAD for every path that was in HEAD.
    for chunk in _chunks(in_head):
        _git(
            repo_path,
            "reset",
            "-q",
            head_sha,
            "--",
            *chunk,
            literal_pathspecs=True,
        )
        _git(
            repo_path,
            "checkout",
            head_sha,
            "--",
            *chunk,
            literal_pathspecs=True,
        )

    # 3. Prove clean tree and unchanged HEAD.
    status_proc = _git(repo_path, "status", "--porcelain", "--untracked-files=all")
    cur_head = _rev_parse_commit(repo_path, "HEAD")
    op = _in_progress_op(repo_path)

    status_text = status_proc.stdout.decode("utf-8", "replace")
    if status_proc.returncode != 0 or status_text != "" or cur_head != head_sha or op is not None:
        _err(stderr, "undo could not prove a clean working tree", token=token)
        if cur_head != head_sha:
            _err(
                stderr,
                "HEAD changed during operation (expected %s, now %s)" % (head_sha, cur_head),
                token=token,
            )
        if op is not None:
            _err(stderr, "git operation still in progress: %s" % op, token=token)
        if status_text:
            _write(stderr, status_text, token=token)
        return False
    return True


def _stream_target(stream, default_stream):
    if stream is default_stream:
        try:
            stream.fileno()
            return None
        except (AttributeError, io.UnsupportedOperation, OSError):
            return subprocess.PIPE
    try:
        stream.fileno()
        return stream
    except (AttributeError, io.UnsupportedOperation, OSError):
        return subprocess.PIPE


def _kill_process_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
    else:
        # Ensure any lingering grandchild in the process group is terminated.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _run_shell(cmd, cwd, env, stdout, stderr, timeout=None, token=None):
    """Run `sh -c cmd` in cwd with stdout/stderr passed through and process
    group timeout enforcement. Returns (returncode, timed_out)."""
    out_target = _stream_target(stdout, sys.stdout)
    err_target = _stream_target(stderr, sys.stderr)
    use_pipe = (out_target is subprocess.PIPE) or (err_target is subprocess.PIPE)

    try:
        proc = subprocess.Popen(
            ["sh", "-c", cmd],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_target,
            stderr=err_target,
            start_new_session=True,
        )
    except OSError as error:
        _err(stderr, "cannot run shell command: %s" % error, token=token)
        return 127, False
    if not use_pipe:
        try:
            rc = proc.wait(timeout=timeout)
            return rc, False
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            return None, True

    try:
        out_b, err_b = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        out_b, err_b = proc.communicate()
        timed_out = True

    if out_target is subprocess.PIPE and out_b:
        _write(stdout, out_b.decode("utf-8", "replace"), token=token)
    if err_target is subprocess.PIPE and err_b:
        _write(stderr, err_b.decode("utf-8", "replace"), token=token)
    if timed_out:
        return None, True
    return proc.returncode, False


def apply(
    task_id,
    *,
    repo=None,
    queue=None,
    token_file=None,
    projects=None,
    onto_head=False,
    commit=False,
    message=None,
    test_timeout=DEFAULT_TEST_TIMEOUT,
    stdout=None,
    stderr=None,
    http_timeout=HTTP_TIMEOUT,
):
    """Fetch, verify, apply, test, optionally commit, and run after_apply hooks
    for a ready task. Returns the CLI exit code (0, 1, 2, 3, or 4)."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    if commit and (not isinstance(message, str) or not message):
        _err(err, "--commit requires -m MSG")
        return 2
    if (
        not isinstance(test_timeout, (int, float))
        or isinstance(test_timeout, bool)
        or not math.isfinite(test_timeout)
        or test_timeout <= 0
    ):
        _err(err, "--test-timeout must be a positive number")
        return 2
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id) or task_id in (".", ".."):
        _err(err, "invalid --id")
        return 2

    queue_url = queue if queue is not None else os.environ.get("FLEET_QUEUE_URL")
    if not queue_url:
        _err(err, "missing queue URL (--queue or FLEET_QUEUE_URL)")
        return 2

    token_path = os.path.expanduser(
        str(
            token_file
            if token_file is not None
            else (os.environ.get("FLEET_QUEUE_TOKEN") or DEFAULT_TOKEN_FILE)
        )
    )
    if err is sys.stderr:
        token = _load_token(token_path)
    else:
        with contextlib.redirect_stderr(err):
            token = _load_token(token_path)
    if not token:
        if token == "":
            _err(err, "token file is empty")
        return 2

    projects_path = (
        projects
        if projects is not None
        else (os.environ.get("FLEET_QUEUE_PROJECTS") or DEFAULT_PROJECTS_FILE)
    )

    try:
        # 1. Fetch & verify export.
        doc, patch = _fetch_export(queue_url, task_id, token, timeout=http_timeout)
        project_name = doc["project"]
        base_sha = doc["base_sha"]
        tree_id = doc["tree_id"]

        # 2. Load projects file and resolve repo.
        paths_by_name = None
        entries_by_name = None
        projects_load_error = None
        try:
            paths_by_name, entries_by_name = _load_local_projects(projects_path)
        except ValueError as error:
            projects_load_error = str(error)

        if repo is not None:
            raw_repo = os.path.expanduser(str(repo))
        else:
            if projects_load_error is not None:
                raise _RefuseError(projects_load_error)
            if project_name not in paths_by_name:
                raise _RefuseError(
                    "project %r not found in projects file and --repo not given"
                    % (project_name,)
                )
            raw_repo = paths_by_name[project_name]

        repo_path = _verify_work_tree_top_level(raw_repo)

        # 3. Clean work tree and no in-progress git operation.
        _check_clean_and_idle(repo_path)

        # 4. base_sha locally present and _reproduces_tree check.
        if _rev_parse_commit(repo_path, base_sha) is None:
            raise _RefuseError(
                "base_sha %s is not present locally; try running git fetch" % base_sha
            )
        if not _reproduces_tree(repo_path, base_sha, tree_id, patch):
            raise _RefuseError(
                "patch does not reproduce reviewed tree %s on %s" % (tree_id, base_sha)
            )

        # 5, 6, 7. Check HEAD vs base_sha.
        head_sha = _rev_parse_commit(repo_path, "HEAD")
        if head_sha is None:
            raise _RefuseError("cannot resolve HEAD in %s" % repo_path)

        at_base = head_sha == base_sha
        if not at_base:
            anc = _git(repo_path, "merge-base", "--is-ancestor", base_sha, head_sha)
            if anc.returncode != 0:
                raise _RefuseError(
                    "HEAD (%s) is not a descendant of base_sha (%s)"
                    % (head_sha, base_sha)
                )
            if not onto_head:
                raise _RefuseError(
                    "HEAD (%s) is ahead of base_sha (%s); pass --onto-head to apply onto HEAD"
                    % (head_sha, base_sha)
                )

        # 8 (pre-check). Resolve local project entry for 'test' and optional 'after_apply'.
        if projects_load_error is not None:
            raise _RefuseError(
                "cannot load projects file for test command: %s" % projects_load_error
            )
        entry = entries_by_name.get(project_name)
        if entry is None:
            for name, path in paths_by_name.items():
                if path == repo_path:
                    entry = entries_by_name.get(name)
                    break
        test_cmd, hooks = _validate_entry_config(entry)

        # Write patch to a temporary file outside the repo and inspect its paths.
        with tempfile.TemporaryDirectory() as tmpdir:
            patch_file = os.path.join(tmpdir, "change.patch")
            with open(patch_file, "wb") as handle:
                handle.write(patch)

            patch_paths = _patch_paths(repo_path, patch_file)
            in_head, added_paths = _classify_paths_at_head(repo_path, head_sha, patch_paths)
            pre_existing_dirs = _existing_parent_dirs(repo_path, added_paths)

            # Apply patch.
            if at_base:
                applied = _git(repo_path, "apply", "--index", patch_file)
                if applied.returncode != 0:
                    detail = applied.stderr.decode("utf-8", "replace").strip()
                    _err(err, "git apply --index failed: %s" % detail, token=token)
                    return (
                        1
                        if _undo(
                            repo_path, head_sha, in_head, added_paths, pre_existing_dirs, err, token
                        )
                        else 3
                    )
                written = _git(repo_path, "write-tree")
                actual_tree = written.stdout.decode("utf-8", "replace").strip()
                if written.returncode != 0 or actual_tree != tree_id:
                    _err(
                        err,
                        "write-tree mismatch (expected %s, got %s)" % (tree_id, actual_tree),
                        token=token,
                    )
                    return (
                        1
                        if _undo(
                            repo_path, head_sha, in_head, added_paths, pre_existing_dirs, err, token
                        )
                        else 3
                    )
            else:
                applied = _git(repo_path, "apply", "--index", "--3way", patch_file)
                unmerged = _git(repo_path, "ls-files", "-u")
                if applied.returncode != 0 or unmerged.returncode != 0 or unmerged.stdout != b"":
                    detail = applied.stderr.decode("utf-8", "replace").strip()
                    _err(err, "git apply --index --3way failed: %s" % detail, token=token)
                    return (
                        1
                        if _undo(
                            repo_path, head_sha, in_head, added_paths, pre_existing_dirs, err, token
                        )
                        else 3
                    )
                _write(
                    out,
                    "NOTE: applied onto HEAD; result is NOT tree-verified against the reviewed tree\n",
                    token=token,
                )

    except _RefuseError as error:
        _err(err, str(error), token=token)
        return 2

    changed_paths = _staged_changed_paths(repo_path)

    # 8. Run project's test command.
    cmd_env = _git_env(preserve_identity=True)
    rc, timed_out = _run_shell(
        test_cmd,
        cwd=repo_path,
        env=cmd_env,
        stdout=out,
        stderr=err,
        timeout=test_timeout,
        token=token,
    )
    if timed_out or rc != 0:
        if timed_out:
            _err(err, "test command timed out after %s seconds" % test_timeout, token=token)
        else:
            _err(err, "test command failed with exit code %d" % rc, token=token)
        return (
            1
            if _undo(repo_path, head_sha, in_head, added_paths, pre_existing_dirs, err, token)
            else 3
        )

    # 10 & 11. Commit or leave staged.
    if commit:
        commit_proc = _git(
            repo_path,
            "commit",
            "-s",
            "-m",
            message,
            preserve_identity=True,
        )
        if commit_proc.returncode != 0:
            detail = (
                commit_proc.stderr.decode("utf-8", "replace").strip()
                or commit_proc.stdout.decode("utf-8", "replace").strip()
            )
            _err(err, "git commit failed (changes left staged): %s" % detail, token=token)
            return 1
        parents_proc = _git(repo_path, "log", "-1", "--format=%P", "HEAD")
        body_proc = _git(repo_path, "log", "-1", "--format=%B", "HEAD")
        new_head = _rev_parse_commit(repo_path, "HEAD")
        parents = parents_proc.stdout.decode("utf-8", "replace").strip()
        body_lines = body_proc.stdout.decode("utf-8", "replace").splitlines()
        has_signoff = any(line.startswith("Signed-off-by: ") for line in body_lines)
        if parents != head_sha or not has_signoff or new_head is None:
            _err(
                err,
                "commit verification failed (parent=%s, expected=%s, signoff=%s)"
                % (parents, head_sha, has_signoff),
                token=token,
            )
            return 1
        _write(out, "committed %s\n" % new_head, token=token)
    else:
        for path in changed_paths:
            _write(out, "%s\n" % path, token=token)
        _write(
            out,
            'git -C %s commit -s -m "<message>"\n' % shlex.quote(repo_path),
            token=token,
        )

    # 12. The work landed (committed above, or staged when --commit was not
    # given): record it in the applied ledger and close the task in the queue
    # *before* running any after_apply hook.  The patch is in the repository
    # either way, so a hook that fails afterwards must not leave the queue
    # re-offering work that is already applied.  Both calls are best-effort
    # and never raise, never undo.
    record_applied(task_id, repo_path)
    _notify_applied(queue_url, task_id, token, timeout=http_timeout)

    # 13. Run matching after_apply hooks in order.
    hook_env = _git_env(preserve_identity=True)
    hook_env.pop("FLEET_QUEUE_TOKEN", None)
    for hook in hooks:
        matched = any(
            fnmatch.fnmatch(path, pattern)
            for path in changed_paths
            for pattern in hook["if_changed"]
        )
        if not matched:
            continue
        hrc, _ = _run_shell(
            hook["run"],
            cwd=repo_path,
            env=hook_env,
            stdout=out,
            stderr=err,
            timeout=None,
            token=token,
        )
        if hrc != 0:
            _err(
                err,
                "after_apply hook failed (exit %s): %s" % (hrc, hook["run"]),
                token=token,
            )
            _err(
                err,
                "task %s is applied and recorded (changes kept); fix the hook failure"
                % task_id,
                token=token,
            )
            return 4

    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="queue_apply.py",
        description="Apply a ready task's reviewed patch from the queue to a local repo safely",
    )
    parser.add_argument("--id", required=True, dest="task_id")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--queue", default=None)
    parser.add_argument("--token-file", default=None, dest="token_file")
    parser.add_argument("--projects", default=None)
    parser.add_argument("--onto-head", action="store_true", dest="onto_head")
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("-m", "--message", dest="message", default=None)
    parser.add_argument(
        "--test-timeout",
        type=float,
        default=DEFAULT_TEST_TIMEOUT,
        dest="test_timeout",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.commit and not args.message:
        parser.error("--commit requires -m MSG")
    if args.message is not None and not args.commit:
        parser.error("-m requires --commit")
    if not math.isfinite(args.test_timeout) or args.test_timeout <= 0:
        parser.error("--test-timeout must be positive")
    return apply(
        args.task_id,
        repo=args.repo,
        queue=args.queue,
        token_file=args.token_file,
        projects=args.projects,
        onto_head=args.onto_head,
        commit=args.commit,
        message=args.message,
        test_timeout=args.test_timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
