#!/usr/bin/env python3
"""preflight - runner-side capability check before a launch.

DESIGN.md "Capability matching": a worker is placed on a runner only if a
recent preflight says the launch can actually happen. A missing or unauthed
CLI is a placement failure, not a worker-quality signal, so it is cheap to
answer before any quota is spent.

Three checks a runner can answer locally:

  cli   the worker's CLI binary resolves on PATH (shutil.which)
  arch  this host's architecture (platform.machine) is one the fleet runs on:
        amd64 runners plus the arm64 control plane and runners
  base  the pinned git base commit exists in the target repo
        (git cat-file -e), so the attempt can be bound to an artifact

CLI version, noninteractive auth, workspace capacity and availability are the
remaining preflight inputs and are deliberately not answered here - they need
to run the CLI, which is the thing we are deciding whether to do.

Read-only and offline: no network, no writes anywhere. The worker binary comes
from the config/workers.json registry entry (its "bin"/"cmd", else its name),
so adding a worker needs no change here.

Usage:
  python3 preflight.py <worker> <repo> <base>

Exit code 0 when the preflight passes, 1 when it fails, 2 on bad arguments.
"""
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent
WORKERS_CFG = PKG / "config" / "workers.json"

# Architectures the fleet runs on (DESIGN.md "Machines"): x86_64 runners and
# aarch64 control plane/runners. 32-bit and unknown arches cannot host a run.
SUPPORTED_ARCHES = ("x86_64", "aarch64")
ARCH_ALIASES = {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}

GIT_TIMEOUT = 30


# ---------- worker registry ----------
def load_workers():
    """Registry keyed by worker name; empty when the config is missing or bad.

    A worker that is not in the registry still preflights - its name is taken
    as the binary to look for - so a new adapter can be exercised before its
    registry entry lands.
    """
    try:
        cfg = json.loads(WORKERS_CFG.read_text())
    except (OSError, ValueError):
        return {}
    workers = cfg.get("workers", []) if isinstance(cfg, dict) else []
    return {w["name"]: w for w in workers if isinstance(w, dict) and w.get("name")}


def worker_binary(worker_name):
    """The executable to resolve for this worker: registry bin/cmd, else name."""
    entry = load_workers().get(worker_name) or {}
    cmd = entry.get("bin") or entry.get("cmd") or worker_name
    parts = cmd.split()
    return parts[0] if parts else worker_name


# ---------- checks ----------
def check_cli(worker_name):
    binary = worker_binary(worker_name)
    path = shutil.which(binary)
    return {
        "ok": path is not None,
        "worker": worker_name,
        "binary": binary,
        "path": path,
    }


def check_arch():
    machine = platform.machine()
    normalized = ARCH_ALIASES.get(machine.lower(), machine.lower())
    return {
        "ok": normalized in SUPPORTED_ARCHES,
        "machine": machine,
        "normalized": normalized,
        "supported": list(SUPPORTED_ARCHES),
    }


def check_base(repo, base):
    """Does <base> name a commit object in <repo>? Read-only git calls only."""
    path = Path(repo).expanduser()
    info = {"ok": False, "repo": str(path), "base": base, "commit": None,
            "detail": None}
    if not base:
        info["detail"] = "no base ref given"
        return info
    if not path.is_dir():
        info["detail"] = "repo directory not found"
        return info
    git = ["git", "-C", str(path)]
    git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git_env["GIT_NO_LAZY_FETCH"] = "1"
    # Block every transport even on Git versions that ignore GIT_NO_LAZY_FETCH.
    git_env["GIT_ALLOW_PROTOCOL"] = ""
    try:
        exists = subprocess.run(
            [*git, "cat-file", "-e", f"{base}^{{commit}}"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT, env=git_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        info["detail"] = f"git could not be run: {exc}"
        return info
    if exists.returncode != 0:
        stderr = (exists.stderr or "").strip()
        if "not a git repository" in stderr:
            info["detail"] = "not a git repository"
        elif ("Not a valid object name" in stderr
              or "unknown revision" in stderr
              or "Needed a single revision" in stderr):
            info["detail"] = "not a commit in this repo"
        elif stderr:
            info["detail"] = stderr.splitlines()[-1]
        else:
            info["detail"] = "base commit not found"
        return info

    info["ok"] = True
    try:
        resolved = subprocess.run(
            [*git, "rev-parse", "--verify", f"{base}^{{commit}}"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT, env=git_env,
        )
        if resolved.returncode == 0:
            info["commit"] = resolved.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass  # existence is the answer; the sha is a convenience
    return info


def preflight(worker_name, repo, base):
    """Run every check and report all failures, not just the first.

    Returns {"ok": bool, "checks": {...}, "reasons": [...]} plus the inputs, so
    a placement log can record what was tested without a second lookup.
    """
    checks = {
        "cli": check_cli(worker_name),
        "arch": check_arch(),
        "base": check_base(repo, base),
    }
    reasons = []
    if not checks["cli"]["ok"]:
        reasons.append(f"worker CLI '{checks['cli']['binary']}' is not on PATH")
    if not checks["arch"]["ok"]:
        reasons.append(
            f"unsupported architecture '{checks['arch']['machine']}' "
            f"(supported: {', '.join(SUPPORTED_ARCHES)})"
        )
    if not checks["base"]["ok"]:
        base_info = checks["base"]
        reasons.append(f"base '{base}' unavailable in {base_info['repo']}: "
                       f"{base_info['detail']}")
    return {
        "ok": not reasons,
        "worker": worker_name,
        "repo": checks["base"]["repo"],
        "base": base,
        "checks": checks,
        "reasons": reasons,
    }


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print("usage: preflight.py <worker> <repo> <base>", file=sys.stderr)
        sys.exit(2)
    worker_arg, repo_arg, base_arg = sys.argv[1], sys.argv[2], sys.argv[3]
    result = preflight(worker_arg, repo_arg, base_arg)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["ok"] else 1)
