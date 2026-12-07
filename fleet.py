#!/usr/bin/env python3
"""fleet - phase 1 of the agent orchestrator (single machine, one worker).

The Controller. Plain software, no model in its path. It owns the job
lifecycle in SQLite, runs a worker in a disposable git worktree, captures the
result as a patch bound to (base commit, tree id, digest), gets a fresh-context
review, and lets the human export + apply the approved patch. Nothing is ever
pushed by this tool.

Worker and reviewer are external commands (adapters), so swapping Codex for
another CLI is one env var. Defaults target the Codex adapters.

Commands:
  fleet.py submit  --repo PATH --base REF --task "..." [--paths p1,p2]
                   [--acceptance "shell cmd"] [--work-limit SECONDS] [--id ID]
  fleet.py run     [--once]        # claim one queued task, run worker+review
  fleet.py status  [--id ID]
  fleet.py export  --id ID [--out DIR]
  fleet.py reconcile               # resolve attempts left ambiguous by a crash

Env:
  FLEET_HOME         state dir (default ~/.fleet)
  FLEET_CONFIG       workers.json to read instead of config/workers.json beside fleet.py
  ORCH_WORKER_CMD    worker adapter (default: <pkg>/workers/codex.sh)
  ORCH_REVIEW_CMD    review adapter (default: <pkg>/workers/codex_review.sh)
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import budget
import guardrails
import memory

PKG = Path(__file__).resolve().parent
HOME = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet"))
DB_PATH = HOME / "fleet.db"
ATTEMPTS_DIR = HOME / "attempts"
DEFAULT_WORK_LIMIT = 1800
MAX_INTERRUPTED = 2
USAGE_PATH = HOME / "usage.json"
LIMIT_COOLDOWN = int(os.environ.get("FLEET_COOLDOWN", "1200"))
_LIMIT_RE = re.compile(
    r"usage limit reached|hit your (?:usage|weekly|5-?hour|rate) limit|"
    r"rate limit exceeded|rate.?limited|429 too many requests|too many requests|"
    r"quota exceeded|you'?ve reached your (?:usage|rate|plan) limit|"
    r"limit will reset|please try again in \d",
    re.I)


def _is_limit(text):
    return bool(text and _LIMIT_RE.search(text))


# ---------- per-project memory (DESIGN.md 'Per-project memory') ----------
def _project_of(repo):
    """The project name is the basename of the task's repo path."""
    return os.path.basename(os.path.normpath(str(repo)))


def _memory_context(repo):
    """context_for(project) to prepend to worker prompts. Any memory failure is
    one printed warning; memory must never change a task's outcome."""
    project = _project_of(repo)
    try:
        return memory.context_for(project)
    except Exception as error:
        print(f"warning: project memory for {project!r} unavailable: {error}", file=sys.stderr)
        return ""


def _lesson(repo, task_id, reason):
    """Append '<task_id>: <reason>' to the project's lessons. A memory failure is
    printed, never raised."""
    project = _project_of(repo)
    try:
        memory.append_lesson(project, f"{task_id}: {reason}")
    except Exception as error:
        print(f"warning: could not record a lesson for {project!r}: {error}", file=sys.stderr)


# ---------- live view: every attempt streams to ~/.fleet/live/<provider>/ ----------
LIVE_DIR = HOME / "live"
LIVE_KEEP = 2 * 86400            # live logs are a view, not a record; receipts are the record
_CHILD_PGIDS = set()             # process groups of running attempts, killed on shutdown
_SHUTDOWN = threading.Event()
_SHUTDOWN_CODE = None


def _live_path(cmd, task_id, kind):
    provider = Path(cmd).stem.split("_")[0]          # workers/codex_review.sh -> codex
    d = LIVE_DIR / provider
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in d.glob("*.log"):
        try:
            if now - old.stat().st_mtime > LIVE_KEEP:
                old.unlink()
        except OSError:
            pass
    return d / f"{time.strftime('%m%d-%H%M%S')}.{task_id}.{kind}.log"


def _check_shutdown():
    if _SHUTDOWN.is_set():
        raise SystemExit(_SHUTDOWN_CODE)


def _signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


def _wait_for_adapter(proc, timeout):
    deadline = time.monotonic() + timeout
    while True:
        _check_shutdown()
        remaining = deadline - time.monotonic()
        try:
            return proc.wait(timeout=min(0.25, max(0, remaining)))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout) from None


def _stream_run(argv, timeout, live, provider, kind):
    """Run argv, teeing stdout and stderr line by line into the live log while
    keeping both captured. Returns (code, stdout, stderr); raises
    subprocess.TimeoutExpired after killing the whole process group."""
    out_buf, err_buf = [], []
    with open(live, "a", buffering=1, errors="replace") as lf:
        lf.write(f"=== {' '.join(argv[:2])} start {time.strftime('%H:%M:%S')} ===\n")
        _check_shutdown()
        started = time.monotonic()
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, errors="replace",
                                bufsize=1, start_new_session=True)
        _CHILD_PGIDS.add(proc.pid)
        lock = threading.Lock()

        def pump(stream, buf):
            with stream:
                for line in stream:
                    buf.append(line)
                    with lock:
                        lf.write(line)

        pumps = []
        try:
            for stream, buf in ((proc.stdout, out_buf), (proc.stderr, err_buf)):
                thread = threading.Thread(target=pump, args=(stream, buf), daemon=True)
                thread.start()
                pumps.append(thread)
            code = _wait_for_adapter(proc, timeout)
        except subprocess.TimeoutExpired:
            _signal_group(proc.pid, signal.SIGKILL)
            proc.wait()
            with lock:
                lf.write(f"=== killed after {timeout}s timeout ===\n")
            raise
        finally:
            try:
                if _SHUTDOWN.is_set() or proc.poll() is None:
                    _signal_group(proc.pid, signal.SIGKILL)
                    proc.wait()
                for thread in pumps:
                    thread.join(timeout=5)
                if _SHUTDOWN.is_set():
                    _signal_group(proc.pid, signal.SIGKILL)
            finally:
                _CHILD_PGIDS.discard(proc.pid)
                try:
                    budget.record(provider, time.monotonic() - started, kind=kind)
                except Exception as error:
                    print(f"{provider}: could not record {kind} budget usage: {error}", file=sys.stderr)
        with lock:
            lf.write(f"=== exit {code} at {time.strftime('%H:%M:%S')} ===\n")
    return code, "".join(out_buf), "".join(err_buf)


def _run_acceptance(wt, acceptance, work_limit):
    """Run the task's acceptance command in the review worktree: 'bash -c
    <acceptance>' with cwd=wt, stdin from /dev/null, every GIT_* variable
    removed from the environment, its own process group registered in
    _CHILD_PGIDS, and timeout=work_limit (the whole group is killed on
    timeout). Returns (timed_out, exit_code, combined_output). This is not a
    worker/review run, so nothing is recorded in the budget ledger."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.Popen(["bash", "-c", acceptance], cwd=str(wt),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace",
                            bufsize=1, env=env, start_new_session=True)
    _CHILD_PGIDS.add(proc.pid)
    buf = []

    def pump():
        with proc.stdout:
            for line in proc.stdout:
                buf.append(line)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    timed_out = False
    try:
        deadline = time.monotonic() + work_limit
        while True:
            _check_shutdown()
            remaining = deadline - time.monotonic()
            try:
                proc.wait(timeout=min(0.25, max(0.0, remaining)))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
    finally:
        if proc.poll() is None:
            _signal_group(proc.pid, signal.SIGKILL)  # timeout or shutdown: kill the group
        code = proc.wait()
        thread.join(timeout=5)
        _CHILD_PGIDS.discard(proc.pid)
    return timed_out, code, "".join(buf)


def _kill_children_and_exit(signum, _frame):
    # Check shutdown at safe points so a signal cannot interrupt setup or cleanup.
    global _SHUTDOWN_CODE
    if _SHUTDOWN_CODE is None:
        _SHUTDOWN_CODE = 128 + signum
        _SHUTDOWN.set()
        for pg in list(_CHILD_PGIDS):
            _signal_group(pg, signal.SIGTERM)


# ---------- worker pool (multi-provider, fair-use) ----------
# A single-adapter override keeps the old env-based tests working.
_SINGLE_WORKER = os.environ.get("ORCH_WORKER_CMD")
_SINGLE_REVIEW = os.environ.get("ORCH_REVIEW_CMD")


def _workers_config_path():
    """FLEET_CONFIG points worker_pool at another workers.json; unset, the
    default is config/workers.json beside fleet.py."""
    env = os.environ.get("FLEET_CONFIG")
    return Path(env) if env else PKG / "config" / "workers.json"


def worker_pool():
    """Enabled workers as {name, weight, drain, fallback, worker, review} dicts.
    Adapter paths resolve relative to fleet.py's folder unless absolute."""
    if _SINGLE_WORKER:
        # A single-adapter override keeps the old env-based tests working. With
        # exactly one provider there is nobody else to review, so it is treated
        # as a drain provider and may review its own work.
        return [{"name": "single", "weight": 1.0, "drain": True,
                 "worker": _SINGLE_WORKER, "review": _SINGLE_REVIEW or _SINGLE_WORKER}]
    cfg = json.loads(_workers_config_path().read_text())
    pool = []
    for w in cfg.get("workers", []):
        if not w.get("enabled", True):
            continue
        pool.append({
            "name": w["name"], "weight": float(w.get("weight", 1.0)) or 1.0,
            "drain": bool(w.get("drain", False)),
            "fallback": bool(w.get("fallback", False)),
            "worker": str(PKG / w["worker"]),
            "review": str(PKG / w.get("review", w["worker"])),
        })
    return pool


def _limit_flag(name):
    return HOME / f"limit.{name}.flag"


def _limited(name):
    try:
        return (time.time() - _limit_flag(name).stat().st_mtime) < LIMIT_COOLDOWN
    except FileNotFoundError:
        return False


def _set_limited(name):
    HOME.mkdir(parents=True, exist_ok=True)
    _limit_flag(name).write_text(str(time.time()))
    try:
        budget.record_limit(name)
    except Exception as error:
        print(f"   [{name}] could not record the usage limit in the budget ledger: {error}",
              file=sys.stderr)
    print(f"   [{name} benched for ~{LIMIT_COOLDOWN // 60}m after a usage limit]")


def all_limited(pool):
    return bool(pool) and all(_limited(w["name"]) for w in pool)


def load_usage():
    try:
        return json.loads(USAGE_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def record_use(name):
    HOME.mkdir(parents=True, exist_ok=True)
    u = load_usage()
    u.setdefault(name, {"calls": 0})
    u[name]["calls"] += 1
    USAGE_PATH.write_text(json.dumps(u, indent=2))


def pick(pool, exclude=()):
    """Fair use: the available (not benched, not excluded) worker with the
    lowest calls-per-weight, chosen by tier -- drain providers first (the
    expiring seat is spent first), then providers that are neither drain nor
    fallback, then fallback providers, but only when every drain provider in
    the pool is benched (a disabled one is not in the pool; an available but
    excluded drain provider still blocks the fallback tier)."""
    usage = load_usage()
    avail = [w for w in pool if w["name"] not in exclude and not _limited(w["name"])]
    if not avail:
        return None
    drains = [w for w in avail if w.get("drain")]
    if drains:
        tier = drains
    else:
        plain = [w for w in avail if not w.get("fallback")]
        if plain:
            tier = plain
        elif all(_limited(w["name"]) for w in pool if w.get("drain")):
            tier = [w for w in avail if w.get("fallback")]
            if not tier:
                return None
        else:
            return None
    return min(tier, key=lambda w: usage.get(w["name"], {"calls": 0})["calls"] / w["weight"])


# ---------- fallback mode (persisted in FLEET_HOME; one log line per switch) ----------
FALLBACK_MODE_PATH = HOME / "fallback_mode"
_MODE_LOCK = threading.Lock()


def _fallback_mode():
    try:
        return FALLBACK_MODE_PATH.read_text().strip() == "1"
    except OSError:
        return False


def _set_fallback_mode(on):
    HOME.mkdir(parents=True, exist_ok=True)
    if on:
        FALLBACK_MODE_PATH.write_text("1\n")
    else:
        FALLBACK_MODE_PATH.unlink(missing_ok=True)


def _note_worker_pick(pool, w):
    """Track fallback mode across picks, restarts and separate run invocations.
    A worker pick that lands on a fallback provider enters fallback mode; a
    worker pick that lands on a drain provider leaves it. Each switch is
    printed exactly once, guarded by a lock for pool mode."""
    with _MODE_LOCK:
        mode = _fallback_mode()
        if w.get("fallback") and not mode:
            _set_fallback_mode(True)
            drains = ",".join(p["name"] for p in pool if p.get("drain"))
            print(f"{drains} benched, falling back to {w['name']}")
        elif w.get("drain") and mode:
            _set_fallback_mode(False)
            print(f"{w['name']} back, resuming")


# ---------- git helpers ----------
def git(repo, *args, check=True, text=True):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=text, check=check)


def rev_parse(repo, ref):
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def add_worktree(repo, base_sha):
    wt = Path(tempfile.mkdtemp(prefix="fleet-wt-"))
    git(repo, "worktree", "add", "--detach", str(wt), base_sha)
    return wt


def drop_worktree(repo, wt):
    try:
        git(repo, "worktree", "remove", "--force", str(wt), check=False)
    finally:
        shutil.rmtree(wt, ignore_errors=True)


def capture_patch(wt, base_sha):
    """Stage everything in the worktree and return (patch_bytes, tree_id)."""
    git(wt, "add", "-A")
    tree_id = git(wt, "write-tree").stdout.strip()
    # diff from base commit's tree to the staged tree, full and binary-safe
    proc = subprocess.run(["git", "-C", str(wt), "diff", "--cached", "--binary", base_sha],
                          capture_output=True, check=True)
    return proc.stdout, tree_id


def verify_patch(repo, base_sha, patch_bytes, expected_tree):
    """Apply the patch to a fresh worktree at base and confirm the tree matches."""
    wt = add_worktree(repo, base_sha)
    try:
        ap = subprocess.run(["git", "-C", str(wt), "apply", "--index", "--whitespace=nowarn", "-"],
                            input=patch_bytes, capture_output=True)
        if ap.returncode != 0:
            return False, ap.stderr.decode(errors="replace")
        tree = git(wt, "write-tree").stdout.strip()
        return (tree == expected_tree), tree
    finally:
        drop_worktree(repo, wt)


# ---------- db ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, repo TEXT, base TEXT, base_sha TEXT, task TEXT,
  paths TEXT, acceptance TEXT, work_limit INTEGER, status TEXT,
  revisions INTEGER DEFAULT 0, created REAL
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
  started REAL, ended REAL, tree_id TEXT, digest TEXT, verdict TEXT
);
CREATE TABLE IF NOT EXISTS patches (
  attempt_id TEXT PRIMARY KEY, task_id TEXT, base_sha TEXT,
  tree_id TEXT, digest TEXT, path TEXT
);
"""
# task.status: queued -> running -> (reviewing) -> ready | rejected | escalated
# attempt.kind: worker | review ; attempt.status: launching | done | ambiguous


def db():
    HOME.mkdir(parents=True, exist_ok=True)
    ATTEMPTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE tasks ADD COLUMN last_feedback TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    return conn


# ---------- receipts ----------
def attempt_dir(attempt_id):
    d = ATTEMPTS_DIR / attempt_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_receipt(attempt_id, name, data):
    (attempt_dir(attempt_id) / name).write_text(json.dumps(data, indent=2))


def has_receipt(attempt_id, name):
    return (attempt_dir(attempt_id) / name).exists()


# ---------- commands ----------
def _exclusion(path):
    try:
        guardrails.assert_allowed(path)
    except Exception as error:
        return f"excluded {os.fspath(path)!r}: {error}"
    return None


def _submission_repo(path):
    repo = str(Path(path).expanduser().resolve())
    reason = _exclusion(repo)
    if reason is not None:
        print(reason, file=sys.stderr)
        raise SystemExit(1)
    return repo


def _escalate_excluded(conn, task_id, repo, paths):
    for path in paths:
        reason = _exclusion(path)
        if reason is not None:
            conn.execute("UPDATE tasks SET status='escalated', last_feedback=? WHERE id=?",
                         (reason, task_id))
            print(f"{task_id}: {reason} -> escalated", file=sys.stderr)
            _lesson(repo, task_id, reason)
            return True
    return False


def cmd_submit(a):
    repo = _submission_repo(a.repo)
    base_sha = rev_parse(repo, a.base)
    payload = json.dumps({"repo": repo, "base_sha": base_sha, "task": a.task,
                          "paths": a.paths or "", "acceptance": a.acceptance or ""},
                         sort_keys=True)
    task_id = a.id or ("t_" + hashlib.sha256(payload.encode()).hexdigest()[:12])
    conn = db()
    row = conn.execute("SELECT id, status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row:
        print(f"{task_id} already exists (status={row['status']}); submit is idempotent")
        return
    conn.execute(
        "INSERT INTO tasks (id,repo,base,base_sha,task,paths,acceptance,work_limit,status,created)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (task_id, repo, a.base, base_sha, a.task, a.paths or "", a.acceptance or "",
         a.work_limit or DEFAULT_WORK_LIMIT, "queued", time.time()))
    print(f"submitted {task_id} base={base_sha[:10]} repo={repo}")


def cmd_submit_batch(a):
    repo = _submission_repo(a.repo)
    base_sha = rev_parse(repo, a.base)
    conn = db()
    n = 0
    for line in Path(a.file).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        t = json.loads(line)
        tid = t.get("id") or ("t_" + hashlib.sha256((repo + t["task"]).encode()).hexdigest()[:12])
        if conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
            print(f"skip {tid} (exists)")
            continue
        conn.execute(
            "INSERT INTO tasks (id,repo,base,base_sha,task,paths,acceptance,work_limit,status,created)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tid, repo, a.base, base_sha, t["task"], t.get("paths", ""), t.get("acceptance", ""),
             t.get("work_limit", DEFAULT_WORK_LIMIT), "queued", time.time()))
        print(f"queued {tid}: {t['task'][:60]}")
        n += 1
    print(f"{n} tasks queued")


_CLAIM_SKIP = threading.local()   # per-pass task ids parked as review_pending (no reviewer)


def _claim(conn):
    """Atomically move one queued task to running. Returns the row or None.
    Tasks in this pass's _CLAIM_SKIP set (parked as review_pending for lack of
    a reviewer) are not claimed again within the same pass."""
    skip = getattr(_CLAIM_SKIP, "ids", ())
    conn.execute("BEGIN IMMEDIATE;")
    try:
        if skip:
            marks = ",".join("?" * len(skip))
            row = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('queued','review_pending') "
                f"AND id NOT IN ({marks}) ORDER BY created LIMIT 1",
                tuple(skip),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('queued','review_pending') ORDER BY created LIMIT 1"
            ).fetchone()
        if _SHUTDOWN.is_set() or not row:
            conn.execute("COMMIT;")
            return None
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (row["id"],))
        conn.execute("COMMIT;")
        return row
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def _run_attempt(conn, task, kind, cmd, checkout, prompt, provider):
    """Launch one external attempt with crash-safe receipts. Returns attempt_id."""
    _check_shutdown()
    attempt_id = f"{kind}_{uuid.uuid4().hex[:12]}"
    # persist launch INTENT before doing anything external
    conn.execute("INSERT INTO attempts (id,task_id,kind,status,started) VALUES (?,?,?,?,?)",
                 (attempt_id, task["id"], kind, "launching", time.time()))
    write_receipt(attempt_id, "start.json",
                  {"attempt": attempt_id, "task": task["id"], "kind": kind,
                   "cmd": cmd, "checkout": str(checkout), "t": time.time(), "provider": provider})
    pf = Path(checkout) / ".fleet_prompt.txt"
    pf.write_text(prompt)
    try:
        code, out, err = _stream_run(
            ["bash", cmd, str(checkout), str(pf)], task["work_limit"],
            _live_path(cmd, task["id"], kind), provider, kind)
        _check_shutdown()
        out, err = out[-6000:], err[-6000:]
    except subprocess.TimeoutExpired:
        code, out, err = 124, "", "timeout"
    finally:
        pf.unlink(missing_ok=True)
    _check_shutdown()
    write_receipt(attempt_id, "exit.json",
                  {"attempt": attempt_id, "code": code, "t": time.time(),
                   "stdout_tail": out, "stderr_tail": err})
    conn.execute("UPDATE attempts SET status='done', ended=? WHERE id=?",
                 (time.time(), attempt_id))
    return attempt_id, code, (out or "") + "\n" + (err or "")


def latest_candidate(conn, task_id):
    """The most recent stored, intact candidate patch for a task, or None."""
    r = conn.execute("SELECT * FROM patches WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                     (task_id,)).fetchone()
    if not r:
        return None
    try:
        pb = Path(r["path"]).read_bytes()
    except FileNotFoundError:
        return None
    if hashlib.sha256(pb).hexdigest() != r["digest"]:
        return None
    return pb, r["tree_id"]


def _candidate_provider(conn, task_id):
    """The 'provider' recorded in start.json of the attempt that produced the
    task's latest stored candidate, or None when it cannot be determined."""
    r = conn.execute("SELECT attempt_id FROM patches WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                     (task_id,)).fetchone()
    if not r:
        return None
    try:
        start = json.loads((ATTEMPTS_DIR / r["attempt_id"] / "start.json").read_text())
    except (OSError, ValueError):
        return None
    return start.get("provider")


def _do_review(conn, task, patch_bytes, tree_id, pool, worker_name=None):
    """Pick a reviewer (a drain worker's output may be reviewed by pick(pool),
    self-review allowed; any other worker's output only by
    pick(pool, exclude=[worker]), never by the same provider), run it, record
    usage, and apply the verdict. Returns False if no reviewer is available
    right now (task parked as review_pending, candidate kept)."""
    _check_shutdown()
    worker = next((w for w in pool if w["name"] == worker_name), None)
    if worker and worker.get("drain"):
        rev = pick(pool)  # a drain provider reviews its own work (cheapest way to drain it)
    else:
        rev = pick(pool, exclude=[worker_name] if worker_name else [])
    if not rev:
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: no reviewer available -> review_pending (patch kept)")
        return False
    conn.execute("UPDATE tasks SET status='reviewing' WHERE id=?", (task["id"],))
    try:
        verdict = _review(conn, task, patch_bytes, tree_id, rev["review"], rev["name"])
    except SystemExit:
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (task["id"],))
        raise
    if not verdict.get("acceptance_failed"):
        record_use(rev["name"])  # no reviewer adapter ran on an acceptance failure
    v = verdict.get("verdict")
    if v == "limit":
        _set_limited(rev["name"])
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        print(f"{task['id']}: {rev['name']} usage limit (review) -> review_pending (patch kept)")
    elif v == "retry":
        n = conn.execute("SELECT COUNT(*) c FROM attempts WHERE task_id=? AND kind='review'",
                         (task["id"],)).fetchone()["c"]
        if n >= 3:
            reason = f"review unusable {n}x ({rev['name']})"
            conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {reason} -> escalated")
            _lesson(task["repo"], task["id"], reason)
        else:
            conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
            print(f"{task['id']}: review unusable ({rev['name']}) -> re-review (patch kept)")
    elif v == "pass":
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (task["id"],))
        print(f"{task['id']}: PASS (reviewed by {rev['name']}) -> ready")
    elif task["revisions"] >= 1:
        reason = verdict.get("reason", "")
        conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
        print(f"{task['id']}: rejected twice -> escalated. reason: {reason}")
        _lesson(task["repo"], task["id"], reason)
    else:
        reason = verdict.get("reason", "")
        conn.execute("UPDATE tasks SET status='queued', revisions=revisions+1, last_feedback=? WHERE id=?",
                     (reason, task["id"]))
        print(f"{task['id']}: rejected (1st) -> revision. reason: {reason}")
        _lesson(task["repo"], task["id"], reason)
    return True


def process_claimed(task, conn):
    _check_shutdown()
    pool = worker_pool()
    # review-only path: worker already produced a candidate, just re-review it
    if task["status"] == "review_pending":
        cand = latest_candidate(conn, task["id"])
        if not cand:
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            print(f"{task['id']}: no stored candidate -> requeued for worker")
            return
        patch_bytes, tree_id = cand
        print(f"claimed {task['id']} (re-review)")
        # the worker is the provider of the attempt that produced the candidate;
        # if that is missing, any reviewer is allowed
        return _do_review(conn, task, patch_bytes, tree_id, pool,
                          worker_name=_candidate_provider(conn, task["id"]))

    w = pick(pool)
    if not w:
        conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
        return
    _note_worker_pick(pool, w)
    print(f"claimed {task['id']} -> worker={w['name']}")
    repo, base_sha = task["repo"], task["base_sha"]
    wt = add_worktree(repo, base_sha)
    try:
        if _escalate_excluded(conn, task["id"], repo, (repo, wt)):
            return
        prompt = (f"Task: {task['task']}\n"
                  f"Only edit files under: {task['paths'] or '(repo)'}\n"
                  f"Acceptance: {task['acceptance'] or '(none given)'}\n"
                  "Edit files in this working directory only. Do not commit or push.")
        ctx = _memory_context(repo)
        if ctx:
            prompt = ctx + "\n" + prompt
        fb = task["last_feedback"] if "last_feedback" in task.keys() else None
        if task["revisions"] and fb:
            cand = latest_candidate(conn, task["id"])
            prior = cand[0].decode("utf-8", "replace")[:3000] if cand else ""
            prompt += (f"\n\nThis is a REVISION. A previous attempt was rejected.\n"
                       f"Reviewer feedback: {fb}\n"
                       f"Fix specifically that problem; keep the rest. Previous attempt's diff:\n{prior}")
        att_id, code, wout = _run_attempt(conn, task, "worker", w["worker"], wt, prompt, w["name"])
        record_use(w["name"])
        if code != 0 and _is_limit(wout):  # only a FAILED run can be a usage limit
            _set_limited(w["name"])
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {w['name']} usage limit (worker) -> requeued")
            return
        patch_bytes, tree_id = capture_patch(wt, base_sha)
        # Include both paths of a rename and preserve Git's raw filenames.
        changed = git(wt, "diff", "--cached", "--name-only", "-z", "--no-renames",
                      base_sha, "--", text=False).stdout
        paths = (os.path.join(wt, os.fsdecode(path)) for path in changed.split(b"\0") if path)
        if _escalate_excluded(conn, task["id"], repo, paths):
            return
        if not patch_bytes.strip():
            conn.execute("UPDATE tasks SET status='rejected' WHERE id=?", (task["id"],))
            print(f"{task['id']}: worker produced no changes -> rejected")
            _lesson(repo, task["id"], "worker produced no changes")
            return
        digest = hashlib.sha256(patch_bytes).hexdigest()
        ok, got = verify_patch(repo, base_sha, patch_bytes, tree_id)
        if not ok:
            reason = f"patch does not reproduce its tree ({got})"
            conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
            print(f"{task['id']}: {reason} -> escalated")
            _lesson(repo, task["id"], reason)
            return
        patch_path = attempt_dir(att_id) / "candidate.patch"
        patch_path.write_bytes(patch_bytes)
        conn.execute("INSERT OR REPLACE INTO patches VALUES (?,?,?,?,?,?)",
                     (att_id, task["id"], base_sha, tree_id, digest, str(patch_path)))
        conn.execute("UPDATE attempts SET tree_id=?, digest=? WHERE id=?",
                     (tree_id, digest, att_id))
    finally:
        drop_worktree(repo, wt)
    # review as a separate step, by a different provider when possible
    return _do_review(conn, task, patch_bytes, tree_id, pool, worker_name=w["name"])


def _worker_loop(once):
    """One consumer: claim and process tasks until the queue is empty or every
    provider is benched on a usage limit. A task parked as review_pending for
    lack of a reviewer is not reclaimed within the same pass, so the pass ends
    when nothing else is claimable."""
    conn = db()
    pool = worker_pool()
    _CLAIM_SKIP.ids = set()
    try:
        while not _SHUTDOWN.is_set():
            if all_limited(pool):  # every provider exhausted; let the supervisor wait
                return
            task = _claim(conn)
            if not task:
                return
            try:
                no_reviewer = process_claimed(task, conn)
            except Exception as e:
                conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
                print(f"{task['id']}: error {e} -> escalated")
                _lesson(task["repo"], task["id"], f"error {e}")
                no_reviewer = False
            if no_reviewer is False:
                # parked as review_pending for lack of a reviewer: not claimable again this pass
                _CLAIM_SKIP.ids.add(task["id"])
            if once:
                return
    finally:
        _CLAIM_SKIP.ids = ()


def _queued_count():
    return db().execute(
        "SELECT COUNT(*) c FROM tasks WHERE status IN ('queued','review_pending','running','reviewing')"
    ).fetchone()["c"]


def drain_pool(pool):
    reconcile(db())  # resolve any crash before starting new work
    pool = max(1, pool or 1)
    if pool == 1:
        _worker_loop(once=False)
        _check_shutdown()
        return
    threads = [threading.Thread(target=_worker_loop, args=(False,), daemon=True) for _ in range(pool)]
    for t in threads:
        if _SHUTDOWN.is_set():
            break
        t.start()
    deadline = None
    while any(t.is_alive() for t in threads):
        if _SHUTDOWN.is_set():
            if deadline is None:
                deadline = time.monotonic() + 20
            if time.monotonic() >= deadline:
                break
        time.sleep(0.1)
    _check_shutdown()


def cmd_run(a):
    reconcile(db())
    if not _queued_count():
        print("no queued tasks")
        return
    if a.once:
        _worker_loop(once=True)
        return
    pool = max(1, a.pool or 1)
    print(f"draining queue with {pool} concurrent workers...")
    drain_pool(pool)
    print("pool drained")


def cmd_burn(a):
    """Keep draining the queue, backing off on usage limits and resuming
    after the window resets, until nothing is left queued (or forever)."""
    pool = max(1, a.pool or 1)
    cooldown = a.cooldown or LIMIT_COOLDOWN
    while True:
        # per-worker benches expire by age (LIMIT_COOLDOWN), so each pass simply
        # retries whichever providers are available again.
        drain_pool(pool)
        q = _queued_count()
        if q == 0 and not a.forever:
            print(f"{time.strftime('%H:%M:%S')} burn complete: nothing left queued")
            return
        print(f"{time.strftime('%H:%M:%S')} {q} task(s) still queued (limit/backoff); "
              f"sleeping {cooldown}s then resuming (this is what carries it across the window reset)")
        remaining = cooldown
        deadline = time.monotonic() + remaining
        while remaining > 0.25:
            time.sleep(0.25)
            _check_shutdown()
            remaining = max(0, deadline - time.monotonic())
        time.sleep(remaining)
        _check_shutdown()


def _review(conn, task, patch_bytes, tree_id, review_cmd, provider):
    _check_shutdown()
    attempt_id = f"review_{uuid.uuid4().hex[:12]}"
    conn.execute("INSERT INTO attempts (id,task_id,kind,status,started,tree_id) VALUES (?,?,?,?,?,?)",
                 (attempt_id, task["id"], "review", "launching", time.time(), tree_id))
    # Review the INTEGRATED result: apply the candidate into a fresh worktree so
    # the reviewer can read the whole repo (DESIGN.md, config, etc.) in context.
    wt = add_worktree(task["repo"], task["base_sha"])
    verdict = None
    try:
        d = attempt_dir(attempt_id)
        write_receipt(attempt_id, "start.json",
                      {"attempt": attempt_id, "task": task["id"], "t": time.time(),
                       "provider": provider, "checkout": str(wt)})
        (d / "candidate.patch").write_bytes(patch_bytes)
        spec = d / "review_input.json"
        spec_data = {"task": task["task"], "acceptance": task["acceptance"],
                     "paths": task["paths"], "base": task["base_sha"]}
        spec.write_text(json.dumps(spec_data))
        ap = subprocess.run(["git", "-C", str(wt), "apply", "--index", "--whitespace=nowarn", "-"],
                            input=patch_bytes, capture_output=True)
        if ap.returncode != 0:
            verdict = {"verdict": "reject", "reason": "candidate patch did not apply for review"}
        else:
            acceptance = (task["acceptance"] or "").strip()
            if acceptance:
                # Acceptance check: run in the review worktree with the candidate
                # applied, before any reviewer adapter is launched. A failure is a
                # reject verdict, but no review run happened (no ledger/usage record).
                work_limit = task["work_limit"] or DEFAULT_WORK_LIMIT
                timed_out, acode, aout = _run_acceptance(wt, acceptance, work_limit)
                if timed_out:
                    verdict = {"verdict": "reject", "acceptance_failed": True,
                               "reason": f"acceptance timed out after {work_limit}s"}
                elif acode != 0:
                    verdict = {"verdict": "reject", "acceptance_failed": True,
                               "reason": f"acceptance failed (exit {acode}): {aout[-1500:]}"}
                else:
                    spec_data["acceptance_result"] = {"code": 0, "output_tail": aout[-1500:]}
                    spec.write_text(json.dumps(spec_data))
            if verdict is None:
                rcode, rout, rerr = _stream_run(
                    ["bash", review_cmd, str(wt), str(spec)], task["work_limit"],
                    _live_path(review_cmd, task["id"], "review"), provider, "review")
                _check_shutdown()
                if rcode != 0 and _is_limit(rout + rerr):
                    verdict = {"verdict": "limit"}
                else:
                    raw = rout.strip()
                    try:
                        verdict = json.loads(raw[raw.rfind("{"):raw.rfind("}") + 1])
                    except Exception:
                        verdict = {"verdict": "retry", "reason": f"unparseable review output: {raw[-200:]}"}
    except subprocess.TimeoutExpired:
        verdict = {"verdict": "retry", "reason": "review timeout"}
    finally:
        drop_worktree(task["repo"], wt)
    _check_shutdown()
    write_receipt(attempt_id, "exit.json", {"attempt": attempt_id, "verdict": verdict, "t": time.time()})
    conn.execute("UPDATE attempts SET status='done', ended=?, verdict=? WHERE id=?",
                 (time.time(), json.dumps(verdict), attempt_id))
    return verdict


def reconcile(conn=None):
    """Runs at supervisor start / between burn passes, when no worker is live.
    Retry interrupted work up to the per-task escalation threshold, resuming
    review when an intact candidate is available."""
    conn = conn or db()
    for r in conn.execute("SELECT * FROM attempts WHERE status='launching'").fetchall():
        conn.execute("UPDATE attempts SET status=?, ended=? WHERE id=?",
                     ("done" if has_receipt(r["id"], "exit.json") else "ambiguous",
                      time.time(), r["id"]))
    for t in conn.execute("SELECT * FROM tasks WHERE status IN ('running','reviewing')").fetchall():
        interrupted = conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE task_id=? AND status='ambiguous'",
            (t["id"],),
        ).fetchone()[0]
        if interrupted >= MAX_INTERRUPTED:
            reason = f"interrupted {interrupted} times, escalated by reconcile"
            conn.execute(
                "UPDATE tasks SET status='escalated', last_feedback=? WHERE id=?",
                (reason, t["id"]),
            )
            _lesson(t["repo"], t["id"], reason)
            continue
        nxt = "review_pending" if latest_candidate(conn, t["id"]) else "queued"
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (nxt, t["id"]))


def cmd_reconcile(a):
    reconcile()
    print("reconcile done")


def cmd_requeue(a):
    conn = db()
    status = a.status or "escalated"
    ids = ([a.id] if a.id else
           [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE status=?", (status,))])
    for tid in ids:
        conn.execute("UPDATE tasks SET status='queued', revisions=0 WHERE id=?", (tid,))
        # ambiguous attempts from before the requeue no longer count toward
        # MAX_INTERRUPTED in reconcile
        conn.execute("UPDATE attempts SET status='ambiguous_cleared' WHERE task_id=? AND status='ambiguous'",
                     (tid,))
        print(f"requeued {tid}")
    print(f"{len(ids)} task(s) requeued")


def cmd_status(a):
    conn = db()
    q = "SELECT * FROM tasks" + (" WHERE id=?" if a.id else "") + " ORDER BY created"
    rows = conn.execute(q, (a.id,) if a.id else ()).fetchall()
    for t in rows:
        print(f"{t['id']}  {t['status']:10} rev={t['revisions']} base={t['base_sha'][:10]}  {t['task'][:60]}")
        for at in conn.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY started", (t["id"],)):
            extra = at["verdict"] or at["digest"] or ""
            print(f"    - {at['kind']:6} {at['status']:9} {str(extra)[:70]}")


def cmd_export(a):
    conn = db()
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (a.id,)).fetchone()
    if not t:
        sys.exit(f"no such task {a.id}")
    if t["status"] != "ready":
        sys.exit(f"{a.id} is {t['status']}, only 'ready' tasks export")
    p = conn.execute("SELECT * FROM patches WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (a.id,)).fetchone()
    patch_bytes = Path(p["path"]).read_bytes()
    if hashlib.sha256(patch_bytes).hexdigest() != p["digest"]:
        sys.exit("DIGEST MISMATCH: stored patch changed on disk, refusing to export")
    out = Path(a.out or (HOME / "export" / a.id)).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "change.patch").write_bytes(patch_bytes)
    (out / "APPLY.md").write_text(
        f"# Apply {a.id}\n\n"
        f"Reviewed and approved. Base `{p['base_sha']}`, expected tree `{p['tree_id']}`.\n\n"
        f"```\n"
        f"cd {t['repo']}\n"
        f"git switch -c fleet/{a.id} {p['base_sha']}\n"
        f"git apply --index {out / 'change.patch'}\n"
        f"test \"$(git write-tree)\" = \"{p['tree_id']}\" && echo TREE_OK\n"
        f"# run the acceptance check: {t['acceptance'] or '(none)'}\n"
        f"git commit -s -m \"<your message>\"\n"
        f"# then push from your own account\n"
        f"```\n")
    print(f"exported to {out} (base {p['base_sha'][:10]}, tree {p['tree_id'][:10]})")
    print(f"next: read {out / 'APPLY.md'} and apply it yourself")


_COLORS = {"codex": "36", "vibe": "33", "antigravity": "35"}


def cmd_watch(a):
    """Follow what the workers are doing right now. Tails every live log under
    ~/.fleet/live (or one provider with --only), printing new lines as they land."""
    root = LIVE_DIR / a.only if a.only else LIVE_DIR
    root.mkdir(parents=True, exist_ok=True)
    offsets, last = {}, None
    start = time.time()
    print(f"watching {root} (Ctrl-C to stop)", flush=True)
    while True:
        for f in sorted(root.rglob("*.log"), key=lambda x: x.stat().st_mtime):
            try:
                size = f.stat().st_size
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if f not in offsets:
                # on first sight, replay the tail of logs touched recently, skip old ones
                if mtime < start - a.since:
                    offsets[f] = size
                    continue
                offsets[f] = max(0, size - a.backlog)
            if size <= offsets[f]:
                continue
            with open(f, "r", errors="replace") as fh:
                fh.seek(offsets[f])
                chunk = fh.read()
                offsets[f] = fh.tell()
            provider = f.parent.name
            _, task_id, kind = (f.stem.split(".") + ["", ""])[:3]
            tag = f"[{provider} {kind} {task_id}]"
            if sys.stdout.isatty() and provider in _COLORS:
                tag = f"\033[{_COLORS[provider]}m{tag}\033[0m"
            if last != f:
                print(f"\n{tag}" if a.only else "", flush=True)
                last = f
            for line in chunk.splitlines():
                print(f"  {line}" if a.only else f"{tag} {line}", flush=True)
        time.sleep(1)


def main():
    ap = argparse.ArgumentParser(prog="fleet.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit"); s.add_argument("--repo", required=True)
    s.add_argument("--base", default="HEAD"); s.add_argument("--task", required=True)
    s.add_argument("--paths"); s.add_argument("--acceptance")
    s.add_argument("--work-limit", type=int, dest="work_limit"); s.add_argument("--id")
    s.set_defaults(fn=cmd_submit)
    r = sub.add_parser("run"); r.add_argument("--once", action="store_true")
    r.add_argument("--pool", type=int, default=1); r.set_defaults(fn=cmd_run)
    sb = sub.add_parser("submit-batch"); sb.add_argument("--repo", required=True)
    sb.add_argument("--base", default="HEAD"); sb.add_argument("--file", required=True)
    sb.set_defaults(fn=cmd_submit_batch)
    bn = sub.add_parser("burn"); bn.add_argument("--pool", type=int, default=5)
    bn.add_argument("--cooldown", type=int); bn.add_argument("--forever", action="store_true")
    bn.set_defaults(fn=cmd_burn)
    rq = sub.add_parser("requeue"); rq.add_argument("--status", default="escalated")
    rq.add_argument("--id"); rq.set_defaults(fn=cmd_requeue)
    st = sub.add_parser("status"); st.add_argument("--id"); st.set_defaults(fn=cmd_status)
    e = sub.add_parser("export"); e.add_argument("--id", required=True); e.add_argument("--out")
    e.set_defaults(fn=cmd_export)
    rc = sub.add_parser("reconcile"); rc.set_defaults(fn=cmd_reconcile)
    w = sub.add_parser("watch"); w.add_argument("--only", help="codex | vibe | antigravity")
    w.add_argument("--since", type=int, default=600, help="replay logs touched in the last N seconds")
    w.add_argument("--backlog", type=int, default=4000, help="bytes of each recent log to replay")
    w.set_defaults(fn=cmd_watch)
    a = ap.parse_args()
    if a.cmd in ("run", "burn"):
        signal.signal(signal.SIGTERM, _kill_children_and_exit)
        signal.signal(signal.SIGINT, _kill_children_and_exit)
    a.fn(a)
    _check_shutdown()


if __name__ == "__main__":
    main()
