#!/usr/bin/env python3
"""preflight - runner-side capability check before a launch.

DESIGN.md "Capability matching": a worker is placed on a runner only if a
recent preflight says the launch can actually happen. A missing or unauthed
CLI is a placement failure, not a worker-quality signal, so it is cheap to
answer before any quota is spent.

Four checks a runner can answer locally:

  cli   the worker's CLI binary resolves on PATH (shutil.which)
  arch  this host's architecture (platform.machine) is one the fleet runs on:
        amd64 runners plus the arm64 control plane and runners
  base  the pinned git base commit exists in the target repo
        (git cat-file -e), so the attempt can be bound to an artifact
  capacity  free disk space where worktrees are created and available memory

CLI version and workspace availability are deferred; noninteractive sign-in is
answered by check_auth(entry) from the worker's "auth_check" argv.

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
import re
import shutil
import signal
import subprocess
import sys
import tempfile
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


def _worktree_tempdir():
    # Follow tempfile's candidate order on fleet hosts without a write probe.
    if tempfile.tempdir is not None:
        return os.fsdecode(tempfile.tempdir)
    candidates = [os.getenv(name) for name in ("TMPDIR", "TEMP", "TMP")]
    candidates.extend(("/tmp", "/var/tmp", "/usr/tmp", "."))
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.abspath(candidate)
        if os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK):
            return path
    raise FileNotFoundError("no usable temporary directory for worktrees")


def _capacity_threshold(name, default):
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


_VM_STAT_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes")
_VM_STAT_AVAILABLE_KEYS = frozenset({
    "Pages free",
    "Pages inactive",
    "Pages speculative",
})


def _read_cgroup_limit(path):
    try:
        with open(path, encoding="ascii") as handle:
            raw = handle.read().strip()
        if raw == "max":
            return None
        value = int(raw)
        return value if value >= 0 else None
    except (OSError, ValueError):
        return None


def _read_cgroup_inactive_file(cg_dir):
    try:
        with open(os.path.join(cg_dir, "memory.stat"), encoding="ascii") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) == 2 and parts[0] == "inactive_file":
                    value = int(parts[1])
                    return value if value >= 0 else 0
    except (OSError, ValueError):
        pass
    return 0


def _cgroup_memory_remaining_mb(
    cgroup_proc_path="/proc/self/cgroup",
    cgroup_root="/sys/fs/cgroup",
):
    rel = None
    try:
        with open(cgroup_proc_path, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("0::"):
                    rel = line[3:].strip().lstrip("/")
                    break
    except (OSError, UnicodeError):
        return None
    if rel is None:
        return None
    cg_dir = os.path.join(cgroup_root, rel)
    limits = [
        val for val in (
            _read_cgroup_limit(os.path.join(cg_dir, "memory.max")),
            _read_cgroup_limit(os.path.join(cg_dir, "memory.high")),
        )
        if val is not None
    ]
    if not limits:
        return None
    limit_bytes = min(limits)
    try:
        with open(os.path.join(cg_dir, "memory.current"), encoding="ascii") as handle:
            current_bytes = int(handle.read().strip())
    except (OSError, ValueError):
        return None
    inactive_file = _read_cgroup_inactive_file(cg_dir)
    working_bytes = max(0, current_bytes - inactive_file)
    return max(0, (limit_bytes - working_bytes) // (1024 ** 2))


def _macos_available_memory_mb(vm_stat_output=None):
    if vm_stat_output is None:
        try:
            result = subprocess.run(
                ["/usr/bin/vm_stat"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        vm_stat_output = result.stdout
    if not vm_stat_output:
        return None

    page_size = 4096
    total_pages = 0
    matched = False
    for line in vm_stat_output.splitlines():
        if "page size of" in line:
            match = _VM_STAT_PAGE_SIZE_RE.search(line)
            if match:
                page_size = int(match.group(1))
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip() in _VM_STAT_AVAILABLE_KEYS:
            raw = value.strip().rstrip(".")
            try:
                total_pages += int(raw)
                matched = True
            except ValueError:
                continue
    if not matched:
        return None
    return (total_pages * page_size) // (1024 ** 2)


def _available_memory_mb(meminfo_path, cgroup_proc_path=None, cgroup_root="/sys/fs/cgroup"):
    if meminfo_path == "/proc/meminfo" and cgroup_proc_path is None and sys.platform == "darwin":
        return _macos_available_memory_mb()

    host_mb = None
    try:
        with open(meminfo_path, encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    host_mb = int(line.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        pass

    if cgroup_proc_path is not None:
        cg_path = cgroup_proc_path
    elif meminfo_path == "/proc/meminfo":
        cg_path = "/proc/self/cgroup"
    else:
        cg_path = None

    cgroup_mb = (
        _cgroup_memory_remaining_mb(cg_path, cgroup_root)
        if cg_path is not None
        else None
    )
    if host_mb is not None and cgroup_mb is not None:
        return min(host_mb, cgroup_mb)
    return host_mb if host_mb is not None else cgroup_mb


def check_capacity(
    path=None,
    meminfo_path="/proc/meminfo",
    cgroup_proc_path=None,
    cgroup_root="/sys/fs/cgroup",
):
    """Check worktree disk space and available memory in MiB."""
    path = _worktree_tempdir() if path is None else os.fsdecode(path)
    disk_free_mb = shutil.disk_usage(path).free // (1024 ** 2)
    mem_available_mb = _available_memory_mb(
        meminfo_path,
        cgroup_proc_path=cgroup_proc_path,
        cgroup_root=cgroup_root,
    )
    min_disk_mb = _capacity_threshold("FLEET_MIN_DISK_MB", 1024)
    min_mem_mb = _capacity_threshold("FLEET_MIN_MEM_MB", 512)
    return {
        "ok": (disk_free_mb >= min_disk_mb
               and (mem_available_mb is None or mem_available_mb >= min_mem_mb)),
        "path": path,
        "disk_free_mb": disk_free_mb,
        "mem_available_mb": mem_available_mb,
        "min_disk_mb": min_disk_mb,
        "min_mem_mb": min_mem_mb,
    }


def _auth_timeout():
    """FLEET_AUTH_TIMEOUT seconds; default 30 when missing, invalid or < 1."""
    try:
        value = int(os.getenv("FLEET_AUTH_TIMEOUT", ""))
    except ValueError:
        return 30
    return value if value >= 1 else 30


def check_auth(entry):
    """Run the entry's "auth_check" argv and report whether the CLI is signed in.

    Returns {"ok", "checked", "reason"}: no auth_check means nothing to run
    (ok True, checked False); exit 0 is signed in (ok True, checked True); a
    nonzero exit is signed out (ok False, checked True); a command that cannot
    be started is also signed out (ok False); a run past FLEET_AUTH_TIMEOUT
    seconds is killed with its whole process group and reported as unknown
    (ok None, checked True), never as signed out.

    The command runs with stdin from /dev/null, no terminal, its own process
    group, cwd a temporary directory, and stdout/stderr discarded: its output
    can name the signed-in account, so it must never reach the result, a log
    or a print.
    """
    argv = entry.get("auth_check") if isinstance(entry, dict) else None
    if not (isinstance(argv, list) and argv
            and all(isinstance(part, str) and part for part in argv)):
        return {"ok": True, "checked": False, "reason": "no auth_check"}
    timeout = _auth_timeout()
    run_env = None
    if os.path.basename(argv[0]) == "agy" and "SSH_CONNECTION" not in os.environ:
        run_env = dict(os.environ)
        run_env["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 22"
    with tempfile.TemporaryDirectory(prefix="fleet-auth-") as cwd:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    cwd=cwd, env=run_env, start_new_session=True)
        except OSError:
            return {"ok": False, "checked": True,
                    "reason": f"auth check could not be started: {argv[0]}"}
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
            return {"ok": None, "checked": True,
                    "reason": f"auth check timed out after {timeout}s"}
    if code == 0:
        return {"ok": True, "checked": True, "reason": "signed in"}
    return {"ok": False, "checked": True, "reason": f"auth check exited {code}"}


def preflight(worker_name, repo, base):
    """Run every check and report all failures, not just the first.

    Returns {"ok": bool, "checks": {...}, "reasons": [...]} plus the inputs, so
    a placement log can record what was tested without a second lookup.
    """
    checks = {
        "cli": check_cli(worker_name),
        "arch": check_arch(),
        "base": check_base(repo, base),
        "capacity": check_capacity(),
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
    capacity = checks["capacity"]
    if capacity["disk_free_mb"] < capacity["min_disk_mb"]:
        reasons.append(f"low disk space in {capacity['path']} "
                       f"({capacity['disk_free_mb']} MiB free, need {capacity['min_disk_mb']} MiB)")
    memory = capacity["mem_available_mb"]
    if memory is not None and memory < capacity["min_mem_mb"]:
        reasons.append(f"low memory ({memory} MiB available, need {capacity['min_mem_mb']} MiB)")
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
