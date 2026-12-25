#!/usr/bin/env python3
"""Pick a worker by fair-use and run its adapter on one task.

Loose coupling: nothing here names a specific worker. Adding one means
dropping a workers/<name>.sh and a line in config/workers.json. The
adapter edits files in the task's git repo only; it never commits or
pushes. The cycle commits the diff.

Fair-use goal (the anti-waste rule): keep every worker's tank draining
evenly within its reset window, so no window resets with fuel left.
`calls` is per current window; budget.py rolls it over on reset and
pulls backlog work before a window would reset unused.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
USAGE = STATE / "usage.json"


def worker_name(worker):
    name = worker.get("name")
    if not name:
        raise ValueError("worker entry without a name in config/workers.json: %r" % (worker,))
    return name


def adapter_path(worker):
    """The worker's adapter script. config/workers.json stores it under "worker";
    "adapter" is the older spelling of the same key, still accepted."""
    path = worker.get("worker") or worker.get("adapter")
    if not path:
        raise ValueError('worker %r has no adapter in config/workers.json: set "worker"'
                         % worker.get("name"))
    return ROOT / path


def load_workers():
    """Enabled registry entries. A review-only provider (roles: ["review"]) has
    no worker adapter by design, so it is never dispatchable and is dropped."""
    cfg = json.loads((ROOT / "config" / "workers.json").read_text())
    workers = []
    for entry in cfg.get("workers") or []:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        if list(entry.get("roles") or []) == ["review"]:
            continue
        workers.append(entry)
    return workers


def load_usage():
    return json.loads(USAGE.read_text()) if USAGE.exists() else {}


def save_usage(usage):
    STATE.mkdir(exist_ok=True)
    USAGE.write_text(json.dumps(usage, indent=2))


def pick_worker(workers, usage, exclude=()):
    """Lowest load relative to weight = most spare capacity = picked next.
    Ties break toward the worker used least recently."""
    best, best_key = None, None
    for w in workers:
        name = worker_name(w)
        if name in exclude:
            continue
        rec = usage.get(name, {"calls": 0, "last": 0.0})
        weight = float(w.get("weight") or 1.0)
        key = (rec.get("calls", 0) / weight, rec.get("last", 0.0))
        if best_key is None or key < best_key:
            best, best_key = w, key
    return best


def run_adapter(worker, workdir, prompt):
    adapter = adapter_path(worker)
    prompt_file = Path(workdir) / ".orch_prompt.txt"
    prompt_file.write_text(prompt)
    started = time.time()
    try:
        proc = subprocess.run(
            ["bash", str(adapter), str(workdir), str(prompt_file)],
            capture_output=True, text=True,
        )
    finally:
        prompt_file.unlink(missing_ok=True)
    return {
        "worker": worker_name(worker),
        "exit": proc.returncode,
        "stdout_tail": proc.stdout[-4000:],
        "stderr_tail": proc.stderr[-4000:],
        "seconds": round(time.time() - started, 1),
    }


def dispatch(workdir, prompt, exclude=()):
    workers = load_workers()
    usage = load_usage()
    worker = pick_worker(workers, usage, exclude=exclude)
    if not worker:
        return {"error": "no eligible worker", "excluded": list(exclude)}
    result = run_adapter(worker, workdir, prompt)
    rec = usage.setdefault(worker_name(worker), {"calls": 0, "last": 0.0})
    rec["calls"] += 1
    rec["last"] = time.time()
    save_usage(usage)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("usage: dispatch.py <workdir> <promptfile>", file=sys.stderr)
        sys.exit(2)
    wd, pf = sys.argv[1], sys.argv[2]
    print(json.dumps(dispatch(wd, Path(pf).read_text()), indent=2))
