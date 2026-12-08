#!/usr/bin/env python3
"""Pull-based fleet runner.

Leases work from queue_server.py and runs the configured worker adapters
locally, one attempt per lease. Threat model: the queue is a remote-execution
channel and may be hostile. The runner trusts no path from the queue (only the
project name is looked up in --projects), enforces this machine's own
exclusions via guardrails.py (so FLEET_EXCLUSIONS overrides them), and never
puts its token on argv, in URLs, or in logs.
"""

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import guardrails
import preflight
import redact

RUNNER_DIR = Path(__file__).resolve().parent

_WORKER_ID = re.compile(r"worker_[0-9a-f]{12}")
_REVIEW_ID = re.compile(r"review_[0-9a-f]{12}")
_ATTEMPT_ID = re.compile(r"(?:worker|review)_[0-9a-f]{12}")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PROJECT = re.compile(r"[A-Za-z0-9._-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_MISSING = object()

# Copied verbatim from fleet.py.
_LIMIT_RE = re.compile(
    r"usage limit reached|hit your (?:usage|weekly|5-?hour|rate) limit|"
    r"rate limit exceeded|rate.?limited|429 too many requests|too many requests|"
    r"quota exceeded|you'?ve reached your (?:usage|rate|plan) limit|"
    r"limit will reset|please try again in \d",
    re.I)

HTTP_TIMEOUT = 30
# After the adapter's process group is killed (timeout, cancel or a 409
# heartbeat), wait at most this many seconds for its output pipes to reach
# EOF before closing them.
PIPE_GRACE = 10.0


def _env_int(name, default):
    """int() of an environment variable; an invalid value means the default."""
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _parse_reset(text, now):
    """fleet.parse_reset on the RAW adapter output, imported lazily inside
    this function and never copied here. fleet.py parses FLEET_COOLDOWN and
    FLEET_MISMATCH_BENCH at import time, so an invalid value makes the import
    itself raise; any failure here means no reset time was printed."""
    try:
        from fleet import parse_reset
        return parse_reset(text, now)
    except Exception:
        return None


def _mismatch_line(out_s, err_s):
    """The first line containing MODEL MISMATCH from stderr, else from stdout,
    redacted; None when neither prints one."""
    for text in (err_s, out_s):
        if not text:
            continue
        for line in redact.redact(text).splitlines():
            if "MODEL MISMATCH" in line:
                return line.strip()
    return None

# -- the stray-files rule -----------------------------------------------------
# Shared by the review flow: which added files are stray, and which
# modified/deleted files fall outside the lease's declared paths. Pure
# functions, no I/O.

_TASK_WORD_STRIP = "\"'()[]{}<>,;:`"
_SCRATCH_SUFFIXES = (".orig", ".rej", ".bak", ".swp", ".pyc", "~")


def _path_entries(paths):
    """Split a lease's paths string into entries: commas and whitespace
    separate entries, empty entries are dropped, a leading "./" is removed."""
    entries = []
    for entry in re.split(r"[,\s]+", paths):
        if entry.startswith("./"):
            entry = entry[2:]
        if entry:
            entries.append(entry)
    return entries


def _inside_paths(path, entries):
    """A file is inside an entry if it equals the entry or starts with
    entry.rstrip("/") + "/"."""
    return any(path == entry or path.startswith(entry.rstrip("/") + "/")
               for entry in entries)


def _is_scratch_build(path):
    """True for a scratch/build file: any path component starts with ".",
    any component equals "__pycache__", any component starts with "scratch"
    (case-sensitive), or the file name ends with a backup/swap suffix."""
    components = path.split("/")
    for component in components:
        if (component.startswith(".") or component == "__pycache__"
                or component.startswith("scratch")):
            return True
    return components[-1].endswith(_SCRATCH_SUFFIXES)


def _task_named_paths(task):
    """The full paths the task text names exactly: each whitespace-separated
    word of the task, with the punctuation characters stripped from both
    ends and "." from its end, compared to the full path."""
    named = set()
    for word in task.split():
        cleaned = word
        previous = None
        while previous != cleaned:
            previous = cleaned
            cleaned = cleaned.strip(_TASK_WORD_STRIP).rstrip(".")
        if cleaned:
            named.add(cleaned)
    return named


def stray_files(added, paths, task):
    """Sorted list of (path, why) for the ADDED repo-relative paths that are
    stray. why is "scratch/build file" or "outside declared paths"
    (scratch/build wins if both apply). A file the task text names exactly
    is never stray. With empty paths there is no outside check at all."""
    entries = _path_entries(paths)
    named = _task_named_paths(task)
    strays = []
    for path in added:
        if path in named:
            continue
        if _is_scratch_build(path):
            strays.append((path, "scratch/build file"))
        elif entries and not _inside_paths(path, entries):
            strays.append((path, "outside declared paths"))
    return sorted(strays)


def outside_paths(changed, paths):
    """Sorted list of the given paths (MODIFIED or DELETED files) that are
    outside the lease's declared paths; [] when paths is empty."""
    entries = _path_entries(paths)
    if not entries:
        return []
    return sorted(p for p in changed if not _inside_paths(p, entries))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib's default handler would re-send the
    Authorization header to whatever host the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _LeaseState:
    """State shared between the heartbeat thread and the main thread while
    one adapter runs."""

    def __init__(self):
        self.stop = threading.Event()
        self.killed = threading.Event()  # the adapter's process group was killed
        self.kill_at = None              # monotonic time of that kill
        self.stale = False               # a heartbeat answered 409
        self.cancel = False              # a heartbeat answered {"cancel": true}
        self.timed_out = False           # the work_limit deadline killed the group

    def kill(self, proc):
        """Kill the adapter's process group once. The adapter runs in its own
        session, so its pgid is its pid."""
        if not self.killed.is_set():
            self.kill_at = time.monotonic()
            self.killed.set()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass


class Runner:
    def __init__(self, args):
        self.queue = args.queue.rstrip("/")
        self.token = args.token
        self.providers = args.providers
        self.adapters = args.adapters
        self.reviews = args.reviews
        self.projects = args.projects
        self.home = args.home
        self.heartbeat = args.heartbeat
        self.idle = args.idle
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())
        # attempt_id -> (repo, worktree) for worktrees this runner created.
        self._created = {}

    # -- HTTP -------------------------------------------------------------

    def post(self, path, payload):
        """POST JSON to the queue. Returns (status, parsed body or None).
        status is None when the queue could not be reached at all. The token
        goes only into the Authorization header of a request to --queue."""
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.queue + path, data=data, method="POST",
            headers={"Authorization": "Bearer " + self.token,
                     "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=HTTP_TIMEOUT) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as error:
            try:
                error.read()
            except Exception:
                pass
            return error.code, None
        except Exception:
            return None, None
        body = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                body = None
        return status, body

    def lease(self):
        """Returns (None, None) when there is no work (204), (lease, None)
        on success, or (None, reason) on any error (3xx, bad status, bad
        JSON, unreachable)."""
        status, body = self.post("/v1/lease", {"providers": self.providers})
        if status == 204:
            return None, None
        if status == 200 and isinstance(body, dict):
            return body, None
        return None, "lease request failed (status %s)" % status

    def report(self, path, payload):
        """True when the queue answered a report with 200."""
        status, _ = self.post(path, payload)
        return status == 200

    # -- lease validation ---------------------------------------------------

    def _valid_lease(self, lease):
        if not isinstance(lease, dict):
            return False
        kind = lease.get("kind", _MISSING)
        if kind == "worker":
            id_re = _WORKER_ID
        elif kind == "review":
            id_re = _REVIEW_ID
        else:
            return False
        attempt_id = lease.get("attempt_id", _MISSING)
        if not (isinstance(attempt_id, str) and id_re.fullmatch(attempt_id)):
            return False
        task_id = lease.get("task_id", _MISSING)
        if not (isinstance(task_id, str) and _TASK_ID.fullmatch(task_id)):
            return False
        project = lease.get("project", _MISSING)
        if not (isinstance(project, str) and _PROJECT.fullmatch(project)
                and project not in (".", "..")):
            return False
        base_sha = lease.get("base_sha", _MISSING)
        if not (isinstance(base_sha, str) and _SHA.fullmatch(base_sha)):
            return False
        work_limit = lease.get("work_limit", _MISSING)
        if not (isinstance(work_limit, int) and not isinstance(work_limit, bool)
                and 1 <= work_limit <= 86400):
            return False
        provider = lease.get("provider", _MISSING)
        if not (isinstance(provider, str) and provider in self.providers):
            return False
        for key in ("task", "paths", "acceptance"):
            if not isinstance(lease.get(key, _MISSING), str):
                return False
        feedback = lease.get("last_feedback", _MISSING)
        if feedback is not _MISSING and not (feedback is None or isinstance(feedback, str)):
            return False
        if kind == "review":
            # A review lease must also name the exact artifact it reviews: a
            # base64 patch whose sha256 is "digest", and the tree it claims.
            patch_b64 = lease.get("patch_b64", _MISSING)
            digest = lease.get("digest", _MISSING)
            tree_id = lease.get("tree_id", _MISSING)
            if not (isinstance(patch_b64, str) and isinstance(digest, str)
                    and isinstance(tree_id, str)):
                return False
            if not _SHA.fullmatch(tree_id) or not _SHA256_HEX.fullmatch(digest):
                return False
            try:
                patch = base64.b64decode(patch_b64, validate=True)
            except (binascii.Error, ValueError):
                return False
            if base64.b64encode(patch).decode("ascii") != patch_b64:
                return False
            if hashlib.sha256(patch).hexdigest() != digest:
                return False
        return True

    # -- helpers ------------------------------------------------------------

    def _git(self, repo, *args, text=True):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=text, env=env)

    def _heartbeat_loop(self, proc, attempt_id, state):
        # Heartbeat until the adapter has exited (or stop is set). A 409 means
        # the attempt is no longer ours: kill the group, report nothing.
        # {"cancel": true} means kill the group but still report the outcome.
        while not state.stop.wait(self.heartbeat):
            if proc.poll() is not None:
                return
            status, body = self.post("/v1/attempts/%s/heartbeat" % attempt_id, {})
            if status == 409:
                state.stale = True
                state.kill(proc)
            elif isinstance(body, dict) and body.get("cancel") is True:
                state.cancel = True
                state.kill(proc)

    @staticmethod
    def _pipe_reader(stream, chunks, stop):
        """Drain one output pipe into chunks from a daemon thread, so adapter
        output can never fill the pipe buffer and block the adapter."""
        def run():
            try:
                fd = stream.fileno()
                while not stop.is_set():
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    chunks.append(data)
            except (OSError, ValueError):
                pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def _run_adapter(self, proc, work_limit, state):
        """Wait for the adapter and collect its output. Returns
        (out, err, exit_code); the exit code is 124 on a timeout. After the
        process group is killed, at most PIPE_GRACE seconds are spent waiting
        for the output pipes; the reader threads are then stopped and joined
        (bounded wait) BEFORE the pipes are closed, so a reader can never read
        from a closed file descriptor that the OS may already have reused, and
        a grandchild that escaped the group and still holds stdout/stderr
        cannot hang us."""
        out_chunks, err_chunks = [], []
        drain_stop = threading.Event()
        readers = [self._pipe_reader(stream, chunks, drain_stop)
                   for stream, chunks in ((proc.stdout, out_chunks),
                                          (proc.stderr, err_chunks))
                   if stream is not None]
        deadline = time.monotonic() + work_limit
        code = None
        while code is None:
            try:
                code = proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    state.timed_out = True
                    state.kill(proc)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    code = 124
        if state.killed.is_set() and state.kill_at is not None:
            remaining = PIPE_GRACE - (time.monotonic() - state.kill_at)
        else:
            remaining = PIPE_GRACE
        end = time.monotonic() + max(0.0, remaining)
        for reader in readers:
            reader.join(timeout=max(0.0, end - time.monotonic()))
        # Stop the readers and wait for them to leave their read loops before
        # the pipes are closed.
        drain_stop.set()
        for reader in readers:
            reader.join(timeout=5.0)
        out, err = b"".join(out_chunks), b"".join(err_chunks)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        return out, err, code

    def _remove_worktree(self, repo, worktree):
        try:
            self._git(repo, "worktree", "remove", "--force", worktree)
            self._git(repo, "worktree", "prune")
        except Exception:
            pass
        shutil.rmtree(worktree, ignore_errors=True)

    def _lease_failed(self, lease, error):
        """An unexpected exception while handling one lease: write one line to
        stderr naming the exception type (never the token), report the
        placement failure when the attempt id is well-formed, remove any
        worktree this runner created for it, and return 1."""
        sys.stderr.write("runner: %s\n" % type(error).__name__)
        attempt_id = lease.get("attempt_id") if isinstance(lease, dict) else None
        if isinstance(attempt_id, str) and _ATTEMPT_ID.fullmatch(attempt_id):
            self.report("/v1/attempts/%s/placement" % attempt_id,
                        {"reason": "runner error: %s" % type(error).__name__})
            entry = self._created.pop(attempt_id, None)
            if entry is not None:
                self._remove_worktree(entry[0], entry[1])
        return 1

    def _report_placement(self, attempt_id, reason):
        ok = self.report("/v1/attempts/%s/placement" % attempt_id, {"reason": reason})
        return 0 if ok else 1

    def _capacity_short(self):
        """preflight.check_capacity on the runner's --home (created when
        missing). Returns the reasons in preflight's wording joined with
        '; ', or None when there is enough disk and memory to take a lease."""
        os.makedirs(self.home, exist_ok=True)
        cap = preflight.check_capacity(self.home)
        if cap["ok"]:
            return None
        reasons = []
        if cap["disk_free_mb"] < cap["min_disk_mb"]:
            reasons.append("low disk space in %s (%d MiB free, need %d MiB)"
                           % (cap["path"], cap["disk_free_mb"], cap["min_disk_mb"]))
        memory = cap["mem_available_mb"]
        if memory is not None and memory < cap["min_mem_mb"]:
            reasons.append("low memory (%d MiB available, need %d MiB)"
                           % (memory, cap["min_mem_mb"]))
        return "; ".join(reasons)

    def _bench_limit(self, attempt_id, out_s, err_s):
        """A FAILED adapter run whose raw output matches _LIMIT_RE: bench the
        provider until 60 s after the reset the CLI printed (fleet.parse_reset
        on the raw output), else for FLEET_COOLDOWN seconds."""
        now = time.time()
        reset = _parse_reset(out_s + "\n" + err_s, now)
        until = reset + 60 if reset is not None else now + _env_int("FLEET_COOLDOWN", 3600)
        ok = self.report("/v1/attempts/%s/limit" % attempt_id, {"until": until})
        return 0 if ok else 1

    def _bench_mismatch(self, attempt_id, provider, out_s, err_s):
        """Exit 86: the run used the wrong model. Its output is discarded; bench
        the provider for FLEET_MISMATCH_BENCH seconds and print the adapter's
        MODEL MISMATCH line (stderr first, redacted)."""
        until = time.time() + _env_int("FLEET_MISMATCH_BENCH", 21600)
        ok = self.report("/v1/attempts/%s/limit" % attempt_id, {"until": until})
        line = _mismatch_line(out_s, err_s) or "MODEL MISMATCH"
        sys.stderr.write("runner: %s wrong model, benched until %s: %s\n"
                         % (provider, time.strftime("%H:%M", time.localtime(until)), line))
        return 0 if ok else 1

    # -- one lease ------------------------------------------------------------

    def handle(self, lease):
        """Handle one lease. Returns the exit code for --once mode."""
        kind = lease.get("kind") if isinstance(lease, dict) else None
        if not self._valid_lease(lease):
            # Run nothing, create nothing outside --home. Report the invalid
            # lease only when the attempt id matches the pattern for its kind.
            attempt_id = lease.get("attempt_id") if isinstance(lease, dict) else None
            pattern = (_WORKER_ID if kind == "worker"
                       else _REVIEW_ID if kind == "review" else None)
            if (pattern is not None and isinstance(attempt_id, str)
                    and pattern.fullmatch(attempt_id)):
                self.report("/v1/attempts/%s/placement" % attempt_id,
                            {"reason": "invalid lease"})
            return 1

        attempt_id = lease["attempt_id"]
        project = lease["project"]
        base_sha = lease["base_sha"]

        # Placement checks, before any worktree exists.
        repo = self.projects.get(project)
        if repo is None:
            return self._report_placement(attempt_id, "unknown project")
        try:
            guardrails.assert_allowed(repo)
        except PermissionError:
            return self._report_placement(attempt_id, "excluded")
        if self._git(repo, "cat-file", "-e", "%s^{commit}" % base_sha).returncode != 0:
            return self._report_placement(attempt_id, "base commit missing")

        worktree = os.path.join(self.home, "work", attempt_id)
        try:
            guardrails.assert_allowed(worktree)
        except PermissionError:
            return self._report_placement(attempt_id, "excluded")

        if kind == "review" and self.reviews.get(lease["provider"]) is None:
            return self._report_placement(attempt_id, "no review adapter")

        attempt_dir = os.path.join(self.home, "attempts", attempt_id)
        os.makedirs(attempt_dir, exist_ok=True)

        if kind == "review":
            return self._handle_review(lease, attempt_id, repo, base_sha,
                                       worktree, attempt_dir)

        prompt_path = os.path.join(attempt_dir, "prompt.txt")

        created = False
        try:
            # Only a worktree this runner created in this attempt (the path
            # did not exist before) may ever be removed again.
            created = not os.path.lexists(worktree)
            if created:
                self._created[attempt_id] = (repo, worktree)
            proc_git = self._git(repo, "worktree", "add", "--detach", worktree, base_sha)
            if proc_git.returncode != 0:
                return self._report_placement(attempt_id, "worktree add failed")

            revisions = lease.get("revisions")
            revisions = revisions if (isinstance(revisions, int)
                                      and not isinstance(revisions, bool)) else 0
            feedback = lease.get("last_feedback")
            prompt = ("Task: %s\n"
                      "Only edit files under: %s\n"
                      "Acceptance: %s\n"
                      "Edit files in this working directory only. Do not commit or push."
                      % (lease["task"], lease["paths"] or "(repo)",
                         lease["acceptance"] or "(none given)"))
            if revisions > 0 and feedback:
                prompt += ("\n\nThis is a REVISION. A previous attempt was rejected.\n"
                           "Reviewer feedback: %s\n"
                           "Fix specifically that problem; keep the rest." % feedback)
            with open(prompt_path, "w", encoding="utf-8") as handle:
                handle.write(prompt)

            adapter = self.adapters[lease["provider"]]
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            with open(os.devnull, "rb") as devnull:
                proc = subprocess.Popen(
                    ["bash", str(adapter), worktree, prompt_path],
                    cwd=worktree, stdin=devnull, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, start_new_session=True)
            state = _LeaseState()
            heartbeat = threading.Thread(
                target=self._heartbeat_loop,
                args=(proc, attempt_id, state), daemon=True)
            heartbeat.start()
            try:
                out, err, code = self._run_adapter(proc, lease["work_limit"], state)
            finally:
                state.stop.set()
                heartbeat.join(timeout=5)

            out_s = out.decode("utf-8", "replace")
            err_s = err.decode("utf-8", "replace")
            with open(os.path.join(attempt_dir, "exit.json"), "w",
                      encoding="utf-8") as handle:
                json.dump({"attempt": attempt_id, "exit_code": code,
                           "stdout_tail": redact.redact(out_s[-6000:]),
                           "stderr_tail": redact.redact(err_s[-6000:]),
                           "ended": time.time()}, handle)

            if state.stale:
                # A 409 heartbeat: the attempt is no longer ours, report nothing.
                return 0

            if code == 127 and not state.cancel:
                # The adapter command itself was not found on this runner: a
                # placement failure, never a result or a verdict.
                return self._report_placement(
                    attempt_id, "adapter exited 127 (command not found)")

            if code == 86 and not state.cancel:
                # The run used the wrong model: its output is discarded (no
                # patch is captured or posted) and the provider is benched.
                return self._bench_mismatch(attempt_id, lease["provider"], out_s, err_s)

            if not state.cancel and code != 0 and _LIMIT_RE.search(out_s + "\n" + err_s):
                return self._bench_limit(attempt_id, out_s, err_s)

            # On cancel the group was killed, but the outcome is still
            # reported: the queue records the task as cancelled and the
            # attempt as cancelled. cancel_confirmed is true only when the
            # adapter's process group was verified gone.
            cancel_confirmed = self._group_gone(proc) if state.cancel else False
            return self._report_result(lease, attempt_id, worktree, base_sha, code,
                                       cancel_confirmed)
        finally:
            if created:
                self._created.pop(attempt_id, None)
                self._remove_worktree(repo, worktree)

    @staticmethod
    def _group_gone(proc, timeout=10.0):
        """True when the adapter's process group is gone: os.killpg(pgid, 0)
        raises ProcessLookupError. Polls for at most timeout seconds."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                pass  # e.g. PermissionError: the group still exists
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _changed_path_refusal(self, worktree, base_sha):
        """The guardrail refusal for the first changed path this machine
        rejects: a path excluded by guardrails, or a symlink resolving
        outside the worktree. Returns the refusal text (it names the path)
        or None. Applied to a worker's own output and, identically, to the
        changed paths of a patch a reviewing runner was handed."""
        changed = self._git(worktree, "diff", "--cached", "--name-only", "-z",
                            "--no-renames", base_sha, text=False).stdout
        worktree_real = os.path.realpath(worktree)
        for raw in changed.split(b"\0"):
            if not raw:
                continue
            name = os.fsdecode(raw)
            full = os.path.join(worktree, name)
            if guardrails.is_excluded_path(full):
                return "path %s is excluded by this machine's guardrails" % name
            if os.path.islink(full):
                try:
                    target = os.path.realpath(full)
                    outside = os.path.commonpath((target, worktree_real)) != worktree_real
                except (OSError, ValueError):
                    outside = True
                if outside:
                    return "symlink %s resolves outside the worktree" % name
        return None

    def _staged_name_status(self, worktree, base_sha):
        """(added, modified_or_deleted) repo-relative paths from
        'git diff --cached --name-status -z --no-renames <base_sha>' in the
        review worktree: status A files, and M/D/T files."""
        raw = self._git(worktree, "diff", "--cached", "--name-status", "-z",
                        "--no-renames", base_sha, text=False).stdout
        added, changed = [], []
        fields = raw.split(b"\0")
        for i in range(0, len(fields) - 1, 2):
            status = os.fsdecode(fields[i])
            name = os.fsdecode(fields[i + 1])
            if status == "A":
                added.append(name)
            elif status in ("M", "D", "T"):
                changed.append(name)
        return added, changed

    def _report_result(self, lease, attempt_id, worktree, base_sha, code,
                       cancel_confirmed=False):
        self._git(worktree, "add", "-A")
        patch = self._git(worktree, "diff", "--cached", "--binary", "--no-renames",
                          base_sha, text=False).stdout
        tree_id = self._git(worktree, "write-tree").stdout.strip()
        refused = self._changed_path_refusal(worktree, base_sha)
        if refused is not None:
            body = {"exit_code": code, "patch_b64": "",
                    "digest": hashlib.sha256(b"").hexdigest(), "tree_id": "",
                    "refused": refused, "cancel_confirmed": cancel_confirmed}
        else:
            body = {"exit_code": code,
                    "patch_b64": base64.b64encode(patch).decode("ascii"),
                    "digest": hashlib.sha256(patch).hexdigest(),
                    "tree_id": tree_id,
                    "cancel_confirmed": cancel_confirmed}
        ok = self.report("/v1/attempts/%s/result" % attempt_id, body)
        return 0 if ok else 1

    # -- review leases ---------------------------------------------------------

    def _run_acceptance(self, attempt_id, worktree, acceptance, work_limit):
        """Run the task's acceptance command in the review worktree: 'bash -c
        <acceptance>' with cwd=worktree, stdin from /dev/null, every GIT_*
        variable removed from the environment, its own session, and the whole
        process group killed at work_limit. Like any adapter run, it is
        covered by the lease: heartbeats go out while it runs, a 409 kills
        the group and posts nothing, and {"cancel": true} kills it and the
        outcome is still posted. Returns (proc, state, exit_code,
        combined_output)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with open(os.devnull, "rb") as devnull:
            proc = subprocess.Popen(["bash", "-c", acceptance], cwd=worktree,
                                    stdin=devnull, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=env,
                                    start_new_session=True)
        state = _LeaseState()
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(proc, attempt_id, state), daemon=True)
        heartbeat.start()
        try:
            out, _, code = self._run_adapter(proc, work_limit, state)
        finally:
            state.stop.set()
            heartbeat.join(timeout=5)
        return proc, state, code, out.decode("utf-8", "replace")

    @staticmethod
    def _parse_review_output(out_s):
        """Parse the JSON object between the last '{' and the last '}' of the
        review adapter's stdout. Returns (verdict, reason): a dict whose
        'verdict' is pass/reject/escalate is accepted; anything else is a
        retry with the unparseable tail."""
        lo = out_s.rfind("{")
        hi = out_s.rfind("}")
        parsed = None
        if 0 <= lo < hi:
            try:
                parsed = json.loads(out_s[lo:hi + 1])
            except ValueError:
                parsed = None
        if (isinstance(parsed, dict)
                and parsed.get("verdict") in ("pass", "reject", "escalate")):
            return parsed["verdict"], str(parsed.get("reason") or "")
        return "retry", "unparseable review output: %s" % out_s[-200:]

    def _handle_review(self, lease, attempt_id, repo, base_sha, worktree,
                       attempt_dir):
        """Serve one review lease: rebuild the leased candidate in a detached
        worktree at base_sha, run the acceptance check, then the provider's
        review adapter, and POST the verdict to .../review. The worktree is
        always removed; the project's own checkout is never touched."""
        patch = base64.b64decode(lease["patch_b64"], validate=True)
        digest = lease["digest"]
        tree_id = lease["tree_id"]
        created = False
        try:
            created = not os.path.lexists(worktree)
            if created:
                self._created[attempt_id] = (repo, worktree)
            proc_git = self._git(repo, "worktree", "add", "--detach", worktree, base_sha)
            if proc_git.returncode != 0:
                return self._report_placement(attempt_id, "worktree add failed")

            patch_path = os.path.join(attempt_dir, "candidate.patch")
            with open(patch_path, "wb") as handle:
                handle.write(patch)
            applied = self._git(worktree, "apply", "--index", patch_path)
            tree = None
            if applied.returncode == 0:
                written = self._git(worktree, "write-tree")
                if written.returncode == 0:
                    tree = written.stdout.strip()
            if applied.returncode != 0 or tree != tree_id:
                ok = self.report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "escalate",
                    "reason": redact.redact("patch does not reproduce its tree"),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False})
                return 0 if ok else 1

            # A reviewing runner never trusts the patch's paths: before
            # anything runs on this machine, every changed path gets the
            # same guardrail checks a worker's output gets.
            refused = self._changed_path_refusal(worktree, base_sha)
            if refused is not None:
                ok = self.report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "escalate", "reason": redact.redact(refused),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False})
                return 0 if ok else 1

            # The stray-files rule, before acceptance and any reviewer: added
            # scratch/build files or files outside the declared paths reject
            # the candidate outright; modified/deleted files outside the
            # declared paths are listed for the reviewer to judge.
            added, modified_or_deleted = self._staged_name_status(worktree, base_sha)
            strays = stray_files(added, lease["paths"], lease["task"])
            if strays:
                ok = self.report("/v1/attempts/%s/review" % attempt_id, {
                    "verdict": "reject",
                    "reason": redact.redact(
                        "Stray files added (remove them): "
                        + ", ".join("%s (%s)" % (p, why) for p, why in strays)),
                    "tree_id": tree_id, "digest": digest,
                    "cancel_confirmed": False})
                return 0 if ok else 1
            outside = outside_paths(modified_or_deleted, lease["paths"])
            task_text = lease["task"]
            if outside:
                task_text += ("\n\nModified outside declared paths (judge whether "
                              "each change belongs to this task): " + ", ".join(outside))

            # Acceptance runs before any reviewer adapter, in the worktree
            # with the candidate applied. A failure is a reject verdict and
            # the review adapter is NOT run.
            acceptance_result = None
            acceptance = lease["acceptance"]
            if acceptance.strip():
                proc_a, astate, acode, aout = self._run_acceptance(
                    attempt_id, worktree, acceptance, lease["work_limit"])
                if astate.stale:
                    # A 409 heartbeat: the attempt is no longer ours, report nothing.
                    return 0
                if astate.cancel:
                    # Cancelled while acceptance ran: the review adapter is
                    # NOT run; the outcome is posted as a reject.
                    confirmed = self._group_gone(proc_a)
                    ok = self.report("/v1/attempts/%s/review" % attempt_id, {
                        "verdict": "reject",
                        "reason": redact.redact("cancelled while acceptance was running"),
                        "tree_id": tree_id, "digest": digest,
                        "cancel_confirmed": confirmed})
                    return 0 if ok else 1
                if astate.timed_out:
                    reason = "acceptance timed out after %ds" % lease["work_limit"]
                elif acode != 0:
                    reason = "acceptance failed (exit %d): %s" % (acode, aout[-1500:])
                else:
                    acceptance_result = {"code": 0,
                                         "output_tail": redact.redact(aout[-1500:])}
                if acceptance_result is None:
                    ok = self.report("/v1/attempts/%s/review" % attempt_id, {
                        "verdict": "reject", "reason": redact.redact(reason),
                        "tree_id": tree_id, "digest": digest,
                        "cancel_confirmed": False})
                    return 0 if ok else 1

            spec = {"task": task_text, "acceptance": lease["acceptance"],
                    "paths": lease["paths"], "base": base_sha,
                    "outside_paths": outside}
            if acceptance_result is not None:
                spec["acceptance_result"] = acceptance_result
            spec_path = os.path.join(attempt_dir, "review_input.json")
            with open(spec_path, "w", encoding="utf-8") as handle:
                json.dump(spec, handle)

            adapter = self.reviews[lease["provider"]]
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            with open(os.devnull, "rb") as devnull:
                proc = subprocess.Popen(
                    ["bash", str(adapter), worktree, spec_path],
                    cwd=worktree, stdin=devnull, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, start_new_session=True)
            state = _LeaseState()
            heartbeat = threading.Thread(
                target=self._heartbeat_loop,
                args=(proc, attempt_id, state), daemon=True)
            heartbeat.start()
            try:
                out, err, code = self._run_adapter(proc, lease["work_limit"], state)
            finally:
                state.stop.set()
                heartbeat.join(timeout=5)

            out_s = out.decode("utf-8", "replace")
            err_s = err.decode("utf-8", "replace")

            if state.stale:
                # A 409 heartbeat: the attempt is no longer ours, report nothing.
                return 0

            if code == 127 and not state.cancel:
                # The adapter command itself was not found on this runner: a
                # placement failure, never a result or a verdict.
                return self._report_placement(
                    attempt_id, "adapter exited 127 (command not found)")

            if code == 86 and not state.cancel:
                # The run used the wrong model: its output is discarded (no
                # verdict is posted, even if stdout holds one).
                return self._bench_mismatch(attempt_id, lease["provider"], out_s, err_s)

            if not state.cancel and code != 0 and _LIMIT_RE.search(out_s + "\n" + err_s):
                return self._bench_limit(attempt_id, out_s, err_s)

            # On cancel the group was killed, but the outcome is still
            # reported: the queue records the task as cancelled. The verdict
            # is sent with cancel_confirmed true only when the group was
            # verified gone.
            cancel_confirmed = self._group_gone(proc) if state.cancel else False
            if state.timed_out:
                verdict, reason = "retry", "review timeout"
            else:
                verdict, reason = self._parse_review_output(out_s)
            ok = self.report("/v1/attempts/%s/review" % attempt_id, {
                "verdict": verdict, "reason": redact.redact(reason),
                "tree_id": tree_id, "digest": digest,
                "cancel_confirmed": cancel_confirmed})
            return 0 if ok else 1
        finally:
            if created:
                self._created.pop(attempt_id, None)
                self._remove_worktree(repo, worktree)

    # -- main loop ------------------------------------------------------------

    def run(self, once):
        while True:
            short = self._capacity_short()
            if short is not None:
                # Not enough disk or memory on this runner: request no lease.
                sys.stderr.write("runner: capacity short: %s\n" % short)
                if once:
                    return 1
                time.sleep(self.idle)
                continue
            lease, error = self.lease()
            if error is not None:
                sys.stderr.write("runner: %s\n" % error)
                code = 1
                if once:
                    return code
                time.sleep(self.idle)
                continue
            if lease is None:
                code = 0  # no work
                if once:
                    return code
                time.sleep(self.idle)
                continue
            try:
                code = self.handle(lease)
            except Exception as error:
                code = self._lease_failed(lease, error)
                if once:
                    return code
                time.sleep(self.idle)
                continue
            if once:
                return code


def _load_token(path):
    """Refuse a token file that group or others can touch, before any HTTP."""
    try:
        mode = os.stat(path).st_mode
    except OSError as error:
        sys.stderr.write("runner: cannot stat token file: %s\n" % error.strerror)
        return None
    if mode & 0o077:
        sys.stderr.write("runner: token file must not be readable or writable "
                         "by group or others\n")
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, UnicodeDecodeError) as error:
        sys.stderr.write("runner: cannot read token file: %s\n" % error)
        return None


def _load_adapters(providers):
    """Map each provider to its worker and review adapter paths; a relative
    path resolves against runner.py's folder. A missing worker entry -> None
    (caller exits 2). A provider without a "review" entry gets None: the
    runner reports placement "no review adapter" if a review lease names it."""
    env = os.environ.get("FLEET_CONFIG")
    path = Path(env) if env else RUNNER_DIR / "config" / "workers.json"
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        sys.stderr.write("runner: cannot load workers registry %s: %s\n" % (path, error))
        return None
    entries = {}
    for worker in (doc.get("workers") if isinstance(doc, dict) else None) or []:
        if (isinstance(worker, dict) and isinstance(worker.get("name"), str)
                and isinstance(worker.get("worker"), str)):
            entries[worker["name"]] = worker
    adapters = {}
    reviews = {}
    for provider in providers:
        entry = entries.get(provider)
        if entry is None:
            sys.stderr.write("runner: provider %r has no entry in the workers "
                             "registry\n" % provider)
            return None
        adapter = Path(entry["worker"])
        if not adapter.is_absolute():
            adapter = RUNNER_DIR / adapter
        adapters[provider] = adapter
        raw_review = entry.get("review")
        if isinstance(raw_review, str) and raw_review:
            review = Path(raw_review)
            if not review.is_absolute():
                review = RUNNER_DIR / review
            reviews[provider] = review
        else:
            reviews[provider] = None
    return adapters, reviews


def _load_projects(path):
    # Relative project paths resolve against the folder of the projects file,
    # not the current directory; "~" still expands. Absolute paths are stored.
    file_path = os.path.abspath(os.path.expanduser(str(path)))
    try:
        doc = json.loads(Path(file_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        sys.stderr.write("runner: cannot load projects file %s: %s\n" % (path, error))
        return None
    base_dir = os.path.dirname(file_path)
    projects = {}
    if isinstance(doc, dict):
        for project in doc.get("projects") or []:
            if (isinstance(project, dict) and isinstance(project.get("name"), str)
                    and isinstance(project.get("path"), str)):
                entry = os.path.expanduser(project["path"])
                if not os.path.isabs(entry):
                    entry = os.path.join(base_dir, entry)
                projects[project["name"]] = os.path.abspath(entry)
    return projects


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pull-based fleet runner")
    parser.add_argument("--queue", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--providers", required=True)
    parser.add_argument("--projects", required=True)
    parser.add_argument("--home", required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--heartbeat", type=float, default=30)
    parser.add_argument("--idle", type=float, default=30)
    args = parser.parse_args(argv)

    token = _load_token(args.token_file)
    if token is None:
        return 2
    providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    if not providers:
        sys.stderr.write("runner: --providers must name at least one provider\n")
        return 2
    adapters = _load_adapters(providers)
    if adapters is None:
        return 2
    args.adapters, args.reviews = adapters
    projects = _load_projects(args.projects)
    if projects is None:
        return 2

    args.token = token
    args.providers = providers
    args.projects = projects
    args.home = args.home
    os.makedirs(os.path.join(args.home, "work"), exist_ok=True)
    os.makedirs(os.path.join(args.home, "attempts"), exist_ok=True)

    runner = Runner(args)
    try:
        return runner.run(args.once)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
