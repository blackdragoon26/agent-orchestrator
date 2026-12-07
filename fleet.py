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
  ORCH_WORKER_CMD    worker adapter (default: <pkg>/workers/codex.sh)
  ORCH_REVIEW_CMD    review adapter (default: <pkg>/workers/codex_review.sh)
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

PKG = Path(__file__).resolve().parent
HOME = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet"))
DB_PATH = HOME / "fleet.db"
ATTEMPTS_DIR = HOME / "attempts"
WORKER_CMD = os.environ.get("ORCH_WORKER_CMD", str(PKG / "workers" / "codex.sh"))
REVIEW_CMD = os.environ.get("ORCH_REVIEW_CMD", str(PKG / "workers" / "codex_review.sh"))
DEFAULT_WORK_LIMIT = 1800
import re
LIMIT_FLAG = HOME / "limit.flag"
LIMIT_COOLDOWN = int(os.environ.get("FLEET_COOLDOWN", "1200"))
_LIMIT_RE = re.compile(
    r"usage limit reached|hit your (?:usage|weekly|5-?hour|rate) limit|"
    r"rate limit exceeded|rate.?limited|429 too many requests|too many requests|"
    r"quota exceeded|you'?ve reached your (?:usage|rate|plan) limit|"
    r"limit will reset|please try again in \d",
    re.I)


def _is_limit(text):
    return bool(text and _LIMIT_RE.search(text))


def _set_limit_flag():
    HOME.mkdir(parents=True, exist_ok=True)
    LIMIT_FLAG.write_text(str(time.time()))


def _limit_active():
    try:
        return (time.time() - LIMIT_FLAG.stat().st_mtime) < LIMIT_COOLDOWN
    except FileNotFoundError:
        return False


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
def cmd_submit(a):
    repo = str(Path(a.repo).expanduser().resolve())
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
    repo = str(Path(a.repo).expanduser().resolve())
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


def _claim(conn):
    """Atomically move one queued task to running. Returns the row or None."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status IN ('queued','review_pending') ORDER BY created LIMIT 1"
        ).fetchone()
        if not row:
            conn.execute("COMMIT;")
            return None
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (row["id"],))
        conn.execute("COMMIT;")
        return row
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def _run_attempt(conn, task, kind, cmd, checkout, prompt):
    """Launch one external attempt with crash-safe receipts. Returns attempt_id."""
    attempt_id = f"{kind}_{uuid.uuid4().hex[:12]}"
    # persist launch INTENT before doing anything external
    conn.execute("INSERT INTO attempts (id,task_id,kind,status,started) VALUES (?,?,?,?,?)",
                 (attempt_id, task["id"], kind, "launching", time.time()))
    write_receipt(attempt_id, "start.json",
                  {"attempt": attempt_id, "task": task["id"], "kind": kind,
                   "cmd": cmd, "checkout": str(checkout), "t": time.time()})
    pf = Path(checkout) / ".fleet_prompt.txt"
    pf.write_text(prompt)
    try:
        proc = subprocess.run(["bash", cmd, str(checkout), str(pf)],
                              capture_output=True, text=True, timeout=task["work_limit"])
        code = proc.returncode
        out = (proc.stdout or "")[-6000:]
        err = (proc.stderr or "")[-6000:]
    except subprocess.TimeoutExpired:
        code, out, err = 124, "", "timeout"
    finally:
        pf.unlink(missing_ok=True)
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


def _handle_verdict(conn, task, verdict, patch_bytes, tree_id):
    v = verdict.get("verdict")
    if v == "limit":
        # worker patch is already stored; retry ONLY the review after backoff
        conn.execute("UPDATE tasks SET status='review_pending' WHERE id=?", (task["id"],))
        _set_limit_flag()
        print(f"{task['id']}: review hit usage limit -> review_pending (worker patch kept)")
    elif v == "pass":
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (task["id"],))
        print(f"{task['id']}: PASS -> ready. export with: fleet.py export --id {task['id']}")
    elif task["revisions"] >= 1:
        conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
        print(f"{task['id']}: rejected twice -> escalated. reason: {verdict.get('reason')}")
    else:
        conn.execute("UPDATE tasks SET status='queued', revisions=revisions+1 WHERE id=?",
                     (task["id"],))
        print(f"{task['id']}: rejected (1st) -> revision. reason: {verdict.get('reason')}")


def process_claimed(task, conn):
    # review-only path: worker already produced a candidate, just re-review it
    if task["status"] == "review_pending":
        cand = latest_candidate(conn, task["id"])
        if not cand:
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            print(f"{task['id']}: no stored candidate -> requeued for worker")
            return
        patch_bytes, tree_id = cand
        print(f"claimed {task['id']} (re-review only)")
        conn.execute("UPDATE tasks SET status='reviewing' WHERE id=?", (task["id"],))
        verdict = _review(conn, task, patch_bytes, tree_id)
        _handle_verdict(conn, task, verdict, patch_bytes, tree_id)
        return

    print(f"claimed {task['id']}")
    repo, base_sha = task["repo"], task["base_sha"]
    wt = add_worktree(repo, base_sha)
    try:
        prompt = (f"Task: {task['task']}\n"
                  f"Only edit files under: {task['paths'] or '(repo)'}\n"
                  f"Acceptance: {task['acceptance'] or '(none given)'}\n"
                  "Edit files in this working directory only. Do not commit or push.")
        att_id, code, wout = _run_attempt(conn, task, "worker", WORKER_CMD, wt, prompt)
        if code != 0 and _is_limit(wout):  # only a FAILED run can be a usage limit
            conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            _set_limit_flag()
            print(f"{task['id']}: usage limit hit (worker) -> requeued, backing off")
            return
        patch_bytes, tree_id = capture_patch(wt, base_sha)
        if not patch_bytes.strip():
            conn.execute("UPDATE tasks SET status='rejected' WHERE id=?", (task["id"],))
            print(f"{task['id']}: worker produced no changes -> rejected")
            return
        digest = hashlib.sha256(patch_bytes).hexdigest()
        ok, got = verify_patch(repo, base_sha, patch_bytes, tree_id)
        if not ok:
            conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
            print(f"{task['id']}: patch does not reproduce its tree ({got}) -> escalated")
            return
        patch_path = attempt_dir(att_id) / "candidate.patch"
        patch_path.write_bytes(patch_bytes)
        conn.execute("INSERT OR REPLACE INTO patches VALUES (?,?,?,?,?,?)",
                     (att_id, task["id"], base_sha, tree_id, digest, str(patch_path)))
        conn.execute("UPDATE attempts SET tree_id=?, digest=? WHERE id=?",
                     (tree_id, digest, att_id))
    finally:
        drop_worktree(repo, wt)
    # review as a separate step so a review-time limit never redoes the worker
    conn.execute("UPDATE tasks SET status='reviewing' WHERE id=?", (task["id"],))
    verdict = _review(conn, task, patch_bytes, tree_id)
    _handle_verdict(conn, task, verdict, patch_bytes, tree_id)


def _worker_loop(once):
    """One consumer: claim and process tasks until the queue is empty."""
    conn = db()
    while True:
        if _limit_active():  # window exhausted; stop claiming, let the supervisor wait
            return
        task = _claim(conn)
        if not task:
            return
        try:
            process_claimed(task, conn)
        except Exception as e:
            conn.execute("UPDATE tasks SET status='escalated' WHERE id=?", (task["id"],))
            print(f"{task['id']}: error {e} -> escalated")
        if once:
            return


def _queued_count():
    return db().execute(
        "SELECT COUNT(*) c FROM tasks WHERE status IN ('queued','review_pending','running','reviewing')"
    ).fetchone()["c"]


def drain_pool(pool):
    reconcile(db())  # resolve any crash before starting new work
    pool = max(1, pool or 1)
    if pool == 1:
        _worker_loop(once=False)
        return
    import threading
    threads = [threading.Thread(target=_worker_loop, args=(False,), daemon=True) for _ in range(pool)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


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
        if LIMIT_FLAG.exists():
            LIMIT_FLAG.unlink()  # let this pass try the (possibly reset) window
        drain_pool(pool)
        q = _queued_count()
        if q == 0 and not a.forever:
            print(f"{time.strftime('%H:%M:%S')} burn complete: nothing left queued")
            return
        print(f"{time.strftime('%H:%M:%S')} {q} task(s) still queued (limit/backoff); "
              f"sleeping {cooldown}s then resuming (this is what carries it across the window reset)")
        time.sleep(cooldown)


def _review(conn, task, patch_bytes, tree_id):
    attempt_id = f"review_{uuid.uuid4().hex[:12]}"
    conn.execute("INSERT INTO attempts (id,task_id,kind,status,started,tree_id) VALUES (?,?,?,?,?,?)",
                 (attempt_id, task["id"], "review", "launching", time.time(), tree_id))
    d = attempt_dir(attempt_id)
    write_receipt(attempt_id, "start.json", {"attempt": attempt_id, "task": task["id"], "t": time.time()})
    (d / "candidate.patch").write_bytes(patch_bytes)
    spec = d / "review_input.json"
    spec.write_text(json.dumps({"task": task["task"], "acceptance": task["acceptance"],
                                "paths": task["paths"], "base": task["base_sha"]}))
    # Review the INTEGRATED result: apply the candidate into a fresh worktree so
    # the reviewer can read the whole repo (DESIGN.md, config, etc.) in context.
    wt = add_worktree(task["repo"], task["base_sha"])
    verdict = None
    try:
        ap = subprocess.run(["git", "-C", str(wt), "apply", "--index", "--whitespace=nowarn", "-"],
                            input=patch_bytes, capture_output=True)
        if ap.returncode != 0:
            verdict = {"verdict": "reject", "reason": "candidate patch did not apply for review"}
        else:
            proc = subprocess.run(["bash", REVIEW_CMD, str(wt), str(spec)],
                                  capture_output=True, text=True, timeout=task["work_limit"])
            if proc.returncode != 0 and _is_limit((proc.stdout or "") + (proc.stderr or "")):
                verdict = {"verdict": "limit"}
            else:
                raw = (proc.stdout or "").strip()
                try:
                    verdict = json.loads(raw[raw.rfind("{"):raw.rfind("}") + 1])
                except Exception:
                    verdict = {"verdict": "reject", "reason": f"unparseable review output: {raw[-300:]}"}
    except subprocess.TimeoutExpired:
        verdict = {"verdict": "reject", "reason": "review timeout"}
    finally:
        drop_worktree(task["repo"], wt)
    write_receipt(attempt_id, "exit.json", {"attempt": attempt_id, "verdict": verdict, "t": time.time()})
    conn.execute("UPDATE attempts SET status='done', ended=?, verdict=? WHERE id=?",
                 (time.time(), json.dumps(verdict), attempt_id))
    return verdict


def reconcile(conn=None):
    """Runs at supervisor start / between burn passes, when no worker is live.
    Single supervisor, so in-flight work left by a killed run is safe to retry:
    a task with a stored candidate goes to review_pending (keep the patch), the
    rest go back to queued."""
    conn = conn or db()
    for r in conn.execute("SELECT * FROM attempts WHERE status='launching'").fetchall():
        conn.execute("UPDATE attempts SET status=?, ended=? WHERE id=?",
                     ("done" if has_receipt(r["id"], "exit.json") else "ambiguous",
                      time.time(), r["id"]))
    for t in conn.execute("SELECT * FROM tasks WHERE status IN ('running','reviewing')").fetchall():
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
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
