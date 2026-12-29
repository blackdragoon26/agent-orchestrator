#!/usr/bin/env python3
"""Plug a GPU machine into the shared queue, and unplug it (docs/gpu-runner.md).

    fleet gpu check
    fleet gpu plug --queue URL --project NAME --repo HTTPS_URL --token-file FILE
    fleet gpu plug --queue URL --project NAME --repo HTTPS_URL --rented
    fleet gpu plug --ssh USER@LAPTOP ... (a Windows machine, used from this one)
    fleet gpu plug --all-projects --allowed-remotes FILE ... (every project on the queue)
    fleet gpu unplug
    fleet gpu job --ssh USER@LAPTOP ... (one container job, without the queue)
    fleet gpu allow --ssh USER@LAPTOP CODE (runs one privileged job, once)

plug stays in the foreground and is a normal pull runner (runner.py) with fixed
limits: work only, never reviews, one task at a time, and only tasks
that ask for the "gpu" tag. It needs no AI login: workers/gpu_run.sh runs the
command a task names and sends the output back as gpu-result.txt.
"""

import argparse
import contextlib
import fcntl
import getpass
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import fleet_gpu_linux as linux
import runner
from fleet_gpu_linux import LOST, SSH, GpuError

HOME = "~/.fleet-gpu"
LOCK = "~/.fleet-gpu.lock"
SMI_TIMEOUT = 45  # longer than ssh needs to notice that the machine went away
_SSH_HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._@-]*")
# The one folder a Windows machine runs tasks in, inside the user's home.
REMOTE_DIR = ".fleet-gpu-run"
UNPLUG_TIMEOUT = 120
TASK_FILES_MAX = 4 * 1024 * 1024  # wanted files travel in the task's patch
JOB_FILES_MAX = 20 * 1024 ** 3
ASKED_LIMIT = 7200  # seconds, for a task's privileged job
# Logins a rented machine must not hold while it is plugged in.
LOGIN_FILES = ("~/.config/gh/hosts.yml", "~/.git-credentials", "~/.netrc",
               "~/.claude/.credentials.json", "~/.codex/auth.json", "~/.vibe/.env")
LOGIN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
             "SSH_AUTH_SOCK", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
             "OPENAI_API_KEY", "MISTRAL_API_KEY", "GEMINI_API_KEY")


def _say(text):
    try:
        print(text, flush=True)
    except OSError:
        pass  # the terminal is gone (a dropped ssh session): still clean up


# -- the card ----------------------------------------------------------------

# What ssh's own error text (always English) means, most specific first.
_SSH_ERRORS = (
    ("REMOTE HOST IDENTIFICATION HAS CHANGED", "the GPU machine's host key has changed; if that "
     "is expected, remove the old one with ssh-keygen -R and connect once by hand"),
    ("Host key verification failed", "the GPU machine's host key is not known here; connect "
     "once by hand with ssh and accept it"),
    ("Permission denied", "the GPU machine refused this ssh key or user name"),
    ("Could not resolve hostname", "ssh cannot find a machine with that name"),
    ("Connection refused", "the GPU machine is on, but its ssh server is not running"),
    ("timed out", "the GPU machine is off"),
    ("not responding", "the GPU machine is off"),
    ("No route to host", "the GPU machine is off"),
    ("Host is down", "the GPU machine is off"),
)


def _ssh_reason(stderr):
    for text, reason in _SSH_ERRORS:
        if text in stderr:
            return reason
    return "ssh to the GPU machine failed: " + _first_line(
        "\n".join(reversed(stderr.splitlines())))


def _first_line(text):
    return next((line.strip()[:200] for line in text.splitlines() if line.strip()),
                "it gave no reason")


# cmd.exe's words depend on the Windows language and nvidia-smi can exit 255 like
# ssh does, so the remote command turns both problems into exit codes of its own.
_NO_SMI, _BAD_SMI, _BY_HAND = 44, 45, 46


def _smi_there(argv, host):
    command = "where /q %s || exit %d & %s || exit %d & if exist %s exit %d" % (
        argv[0], _NO_SMI, " ".join(argv), _BAD_SMI, linux.HAND, _BY_HAND)
    try:
        proc = subprocess.run([*SSH, host, command], capture_output=True, text=True,
                              errors="replace", stdin=subprocess.DEVNULL, timeout=SMI_TIMEOUT)
    except OSError as error:
        raise GpuError("ssh did not run (%s)" % type(error).__name__)
    except subprocess.TimeoutExpired:
        raise GpuError("the GPU machine is on, but nvidia-smi does not finish")
    if proc.returncode == 255:
        raise GpuError(_ssh_reason(proc.stderr))
    if proc.returncode == _BY_HAND:
        # nvidia-smi has run and answered already: only the mark needs another look.
        live = linux.by_hand_live(host)
        if live is None:  # it went away, or its lock could not be had: nothing is known
            raise GpuError("the GPU machine could not be asked whether a job by hand still runs")
        if live:
            raise GpuError("the GPU machine is busy with a job started by hand")
        return proc.stdout  # the mark was left by a dropped session: the machine is free
    if proc.returncode == _NO_SMI:
        raise GpuError("the GPU machine is on, but has no nvidia-smi; install the NVIDIA driver")
    if proc.returncode:
        raise GpuError("the GPU machine is on, but its NVIDIA driver does not work: "
                       + _first_line(proc.stdout + proc.stderr))
    return proc.stdout


def _smi(argv, host=None):
    if host:
        return _smi_there(argv, host)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=SMI_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GpuError("%s did not run (%s)" % (argv[0], type(error).__name__))
    if proc.returncode != 0:
        raise GpuError("%s failed (exit %d)" % (argv[0], proc.returncode))
    return proc.stdout


def _nvidia_cards(host=None):
    text = _smi(["nvidia-smi", "--query-gpu=name,memory.total",
                 "--format=csv,noheader,nounits"], host)
    cards = []
    for line in filter(str.strip, text.splitlines()):
        name, _, memory = line.rpartition(",")
        if not name.strip() or not memory.strip().isdigit():
            raise GpuError("nvidia-smi gave no usable card")
        cards.append((name.strip(), int(memory)))
    return cards


def _amd_cards():
    text = _smi(["amd-smi", "static", "--asic", "--vram", "--json"])
    cards = []
    try:
        doc = json.loads(text)
        # Newer releases wrap the list in {"gpu_data": [...]}.
        for gpu in doc["gpu_data"] if isinstance(doc, dict) else doc:
            size = gpu["vram"]["size"]
            memory = int(size["value"]) * (1024 if size["unit"].upper().startswith("G") else 1)
            name = str(gpu["asic"].get("market_name") or "N/A")
            cards.append(("AMD GPU (model not reported)" if name == "N/A" else name, memory))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise GpuError("amd-smi gave no usable card")
    return cards


def detect(host=None):
    """(vendor, [(card name, memory in MiB), ...]) or GpuError."""
    if host:  # a Windows machine over ssh: NVIDIA only
        cards = _nvidia_cards(host)
        if not cards:
            raise GpuError("nvidia-smi found no card")
        return "nvidia", cards
    reasons = []
    for tool, vendor, read in (("nvidia-smi", "nvidia", _nvidia_cards),
                               ("amd-smi", "amd", _amd_cards)):
        if shutil.which(tool) is None:
            continue
        try:
            cards = read()
            if cards and all(memory > 0 for _, memory in cards):
                return vendor, cards
            reasons.append("%s found no card" % tool)
        except GpuError as error:
            reasons.append(str(error))
    raise GpuError("; ".join(reasons) or "neither nvidia-smi nor amd-smi is installed")


def describe(cards):
    return ", ".join("%s (%d MiB)" % card for card in cards)


def wait_for(host, idle, sleep=time.sleep, meanwhile=lambda: None):
    """detect(host), waiting while it fails and saying each new reason once."""
    said = None
    while True:
        if _hold.pending:  # Python lost the exception of a stop
            raise KeyboardInterrupt
        try:
            return detect(host)
        except GpuError as error:
            if str(error) != said:
                said = str(error)
                _say(said + "; trying again until it works")
            meanwhile()
            sleep(idle)


# -- a Windows machine over ssh ------------------------------------------------

# Windows keeps a command running after its ssh connection is gone, and a standard
# user may not look up child processes over ssh. So _START puts itself into a job
# that kills everything in it (flag 0x2000) once _START is gone, and notes its id.
_START = """
$api = Add-Type -Name Job -Namespace Fleet -PassThru -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr CreateJobObject(IntPtr security, IntPtr name);
[DllImport("kernel32.dll")] public static extern bool SetInformationJobObject(IntPtr job, int kind, byte[] info, int size);
[DllImport("kernel32.dll")] public static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
'@
$limits = New-Object byte[] 144
$limits[17] = 0x20
$job = $api::CreateJobObject([IntPtr]::Zero, [IntPtr]::Zero)
if (-not $api::SetInformationJobObject($job, 9, $limits, 144) -or
    -not $api::AssignProcessToJobObject($job, [Diagnostics.Process]::GetCurrentProcess().Handle)) {
    [Console]::Error.WriteLine('could not start the command in a job')
    exit 1
}
Set-Content %s\\pid $PID
$run = Start-Process cmd.exe '/d /c %s\\run.cmd' -NoNewWindow -PassThru
$null = $run.Handle
$run.WaitForExit()
exit $run.ExitCode
""" % (REMOTE_DIR, REMOTE_DIR)
# Without task.txt a _START that has not noted its id yet runs nothing.
_STOP = """
Set-Location $HOME
Remove-Item %s\\task.txt -ErrorAction SilentlyContinue
$id = Get-Content %s\\pid -ErrorAction SilentlyContinue
if ($id -and $id -ne $PID -and (Get-Process -Id $id -ErrorAction SilentlyContinue).Name -eq 'powershell') {
    Stop-Process -Force -Id $id
    Start-Sleep 1
    if (Get-Process -Id $id -ErrorAction SilentlyContinue) { exit 1 }
}
if (Test-Path %s) { Remove-Item -Recurse -Force %s -ErrorAction SilentlyContinue }
""" % ((REMOTE_DIR,) * 4) + linux.CLEAR


def _stop_there(host):
    """True when the machine answered and no command of the queue runs there any more."""
    return linux.powershell(host, linux.KEEP_BY_HAND + _STOP + "exit 0\n") == 0


def _has_linux(host):
    """Whether it can run container jobs, or None when it did not say."""
    try:
        code = subprocess.run([*SSH, host, 'if exist "%s" (exit 0) else exit 1' % linux.WSL],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=SMI_TIMEOUT).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {0: True, 1: False}.get(code)


def _run_cmd():
    """Runs the line in task.txt, with an exit code ssh can carry (one byte; 255
    means a lost connection and LOST is ours, so neither may come through).

    for /f hands the line to a new cmd.exe untouched, so quotes, >, & and %VAR%
    mean what they mean at a prompt. In a .cmd file % follows other rules."""
    return "\r\n".join((
        "@echo off", 'cd /d "%~dp0src"',
        'for /f "usebackq delims=" %%L in ("%~dp0task.txt") do cmd /d /s /c "%%L"',
        "set rc=%errorlevel%", 'set /a "low=rc & 255"',
        "if %low%==255 set rc=1", "if %low%==" + str(LOST) + " set rc=1",
        "if not %rc%==0 if %low%==0 set rc=1", "exit %rc%", ""))


def _not_sent(code):
    """Only a lost connection queues the task again; anything else would repeat."""
    if code in (LOST, 255):
        return LOST
    print("could not copy the files to the GPU machine (exit %d)" % code)
    return 1


def run_there(host, command):
    """Send the current worktree's commit to the machine and run the command."""
    code = linux.powershell(host, linux.LOCK + linux.NOT_BY_HAND + _STOP
                            + "\nNew-Item -ItemType Directory -Force %s\n" % REMOTE_DIR)
    if code == linux.BUSY:
        return LOST
    if code:
        return _not_sent(code)
    with tempfile.TemporaryDirectory() as stage:
        src = os.path.join(stage, "src")
        os.mkdir(src)
        archive = subprocess.run(["git", "archive", "--format=tar", "HEAD"],
                                 check=True, stdout=subprocess.PIPE).stdout
        subprocess.run(["tar", "-xf", "-", "-C", src], input=archive, check=True)
        # That user may not create links, so they become what git makes of them on Windows.
        for folder, dirs, files in list(os.walk(src)):
            for link in (Path(folder, name) for name in dirs + files):
                if link.is_symlink():
                    target = os.readlink(link)
                    link.unlink()
                    link.write_bytes(os.fsencode(target))
        Path(stage, "run.cmd").write_bytes(_run_cmd().encode("utf-8"))
        Path(stage, "task.txt").write_bytes((command + "\r\n").encode("utf-8"))
        packed = subprocess.run(["tar", "-cf", "-", "-C", stage, "."], check=True,
                                stdout=subprocess.PIPE,
                                env={**os.environ, "COPYFILE_DISABLE": "1"}).stdout
    code = subprocess.run([*SSH, host, "tar -xf - -C " + REMOTE_DIR], input=packed).returncode
    if code:
        return _not_sent(code)
    code = subprocess.run([*SSH, host, linux.encoded(_START)],
                          stdin=subprocess.DEVNULL).returncode
    if code == 255:
        return LOST
    _stop_there(host)  # the command is over: this only tidies up
    return code


# -- the runner --------------------------------------------------------------

def _only_zombies(group, proc="/proc"):
    """True when Linux still lists the process group but nothing in it can run.
    In a container whose first process never reaps, it stays listed for good."""
    states = []
    for stat in Path(proc).glob("[0-9]*/task/[0-9]*/stat"):  # each thread
        try:
            fields = stat.read_text(errors="replace").rpartition(")")[2].split()
        except OSError:
            continue  # it ended meanwhile
        if int(fields[2]) == group:
            states.append(fields[0])
    return bool(states) and set(states) <= {"Z", "X"}


class GpuRunner(runner.Runner):
    """runner.Runner plus three things: the card is checked before every lease,
    its repos are always fetched, and unplugging hands the task back."""

    gpu = ""
    host = None
    base_tags = ()
    _connected = False
    _asked_linux = float("-inf")
    _attempt = None

    def _capacity_short(self):
        if _hold.pending:  # asked to leave while a task was starting or reporting
            raise KeyboardInterrupt
        if self.host:
            # Say nothing to the queue while it is off, so it shows as offline.
            self.connect()
            return super()._capacity_short()
        try:
            detect()
        except GpuError as error:
            return "GPU not working: %s" % error
        return super()._capacity_short()

    def connect(self):
        """Wait until the host works. It may have changed while it was away, also when
        that was too short to be noticed: so it is asked for Linux every minute."""
        cards = wait_for(self.host, self.idle, self.sleep, self._while_off)[1]
        if not self._connected or self.clock() - self._asked_linux >= 60:
            has = _has_linux(self.host)
            if has is not None:
                self.tags = list(self.base_tags) + (["linux-container"] if has else [])
                self._asked_linux = self.clock()
        if not self._connected:
            self.gpu = describe(cards)
            os.environ["FLEET_GPU"] = self.gpu
            self._connected = True
            _say("GPU ok: " + self.gpu)

    def _while_off(self):
        self._connected = False
        if self.allowed_remotes:  # new projects are cloned and deleted ones confirmed
            self.reload_projects()
            self.sync_projects()

    def _health_payload(self, ok, **extra):
        return super()._health_payload(ok, gpu=self.gpu, **extra)

    def _lease_health(self):
        return {**super()._lease_health(), "gpu": self.gpu}

    def _maybe_fetch_origin(self, repo):
        if self.allowed_remotes and os.path.dirname(os.path.realpath(repo)) == os.path.realpath(
                self.clone_dir):  # not the one given by hand: only from where clones may come
            return super()._maybe_fetch_origin(repo)
        try:
            self.fetch_fn(repo)
        except Exception as error:
            sys.stderr.write("fleet gpu: git fetch failed (%s)\n" % type(error).__name__)
        return True

    def _run_adapter(self, proc, work_limit, state):
        try:
            try:
                _hold.on = False
                if _hold.pending:
                    raise KeyboardInterrupt
                return super()._run_adapter(proc, work_limit, state)
            finally:
                _hold.on = True
        except KeyboardInterrupt:
            state.kill(proc)
            raise
        finally:
            if state.killed.is_set():
                self._wait_stopped(proc)

    def _wait_stopped(self, proc):
        """Keep the task until its command is known to have stopped, however long
        that takes: once it is handed back, another machine may run it."""
        said, ours = False, True
        while not self._stopped(proc):
            if ours:  # a 409: the queue already took it away, but the command may still run
                ours = self.post("/v1/attempts/%s/heartbeat" % self._attempt, {})[0] != 409
            if not said:
                _say("cannot tell yet whether the command has stopped; keeping its task until it has")
                said = True
            self.sleep(min(self.idle, self.heartbeat))

    def _stopped(self, proc):
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            return False
        return self._group_gone(proc) and (not self.host or _stop_there(self.host))

    @staticmethod
    def _group_gone(proc, timeout=10.0):
        return _only_zombies(proc.pid) or runner.Runner._group_gone(proc, timeout)

    def _report_result(self, lease, attempt_id, worktree, base_sha, code,
                       cancel_confirmed=False, report=None, prior_tree_id=""):
        if code == LOST and not cancel_confirmed:
            if self.host:
                _stop_there(self.host)  # it may only have been a short break
            _say("lost the connection to the GPU machine; task %s is back in the queue" % lease["task_id"])
            ok = self.release_attempt(attempt_id)
            self.sleep(self.idle)
            return 0 if ok else 1
        return super()._report_result(lease, attempt_id, worktree, base_sha, code,
                                      cancel_confirmed, report=report,
                                      prior_tree_id=prior_tree_id)

    def handle(self, lease):
        # Only _run_adapter may be interrupted: it knows which command to stop.
        _hold.on = True
        self._attempt = lease.get("attempt_id") if isinstance(lease, dict) else None
        valid = self._valid_lease(lease)
        worktree = (os.path.join(self.home, "work", lease["attempt_id"])
                    if valid else None)
        existed = worktree is not None and os.path.lexists(worktree)
        try:
            return super().handle(lease)
        except KeyboardInterrupt:
            # A clean unplug: the task is queued again now, not when the lease
            # runs out, and it does not count as a lost attempt.
            if valid:
                attempt_id = lease["attempt_id"]
                status, _ = self.post("/v1/attempts/%s/release" % attempt_id, {})
                _say("task %s %s" % (lease["task_id"], "is back in the queue" if status == 200
                      else "goes back to the queue when its lease runs out"))
                if not existed:
                    if os.path.lexists(worktree):
                        proj = (self.projects or {}).get(lease["project"])
                        if proj is not None and proj.get("path"):
                            self._remove_worktree(proj["path"], worktree)
                        else:
                            shutil.rmtree(worktree, ignore_errors=True)
                    if not os.path.lexists(worktree):
                        self._remove_checkpoint_meta(
                            os.path.join(self.home, "attempts", attempt_id))
            raise
        finally:
            # A command that was killed could not remove its own temporary files.
            tmp = os.path.join(self.home, "tmp")
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp, exist_ok=True)
            _hold.on = False


def _refuse_logins():
    found = [path for path in LOGIN_FILES if os.path.exists(os.path.expanduser(path))]
    found += [name for name in LOGIN_ENV if os.environ.get(name)]
    if found:
        raise GpuError("a rented machine must hold no logins; remove: " + ", ".join(found))


def _token(args):
    if args.token_file:
        token = runner._load_token(os.path.expanduser(args.token_file))
    elif sys.stdin.isatty():
        token = getpass.getpass("runner token (not shown, not saved): ").strip()
    else:
        token = sys.stdin.readline().strip()
    if not token:
        raise GpuError("no runner token")
    return token


def _clone(url, dest):
    """The one repo, over https. An existing clone must be of the same repo."""
    if os.path.isdir(dest):
        proc = subprocess.run(["git", "-C", dest, "remote", "get-url", "origin"],
                              capture_output=True, text=True, env=runner.clean_git_env())
        if proc.stdout.strip() != url:
            raise GpuError("%s holds another repo; move it away first" % dest)
        return
    try:
        runner._default_clone(url, dest)
    except BaseException as error:
        shutil.rmtree(dest, ignore_errors=True)
        if isinstance(error, KeyboardInterrupt):
            raise
        raise GpuError("could not clone the repo (%s)" % error)


def _lock():
    """The open lock file, or None when a plugged-in runner holds it."""
    handle = open(os.path.expanduser(LOCK), "a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


# on: a stop has to wait for a safe moment. pending: one is waiting.
_hold = SimpleNamespace(on=False, pending=False)


def _interrupt(signum, frame):
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    _hold.pending = True  # also when Python loses the exception below
    if _hold.on:
        return
    raise KeyboardInterrupt


def cmd_check(args):
    vendor, cards = detect()
    _say("GPU ok: %s, %s" % (vendor, describe(cards)))
    return 0


def cmd_plug(args):
    if args.rented == bool(args.token_file):
        raise GpuError("give --token-file on your own machine, or --rented "
                       "(which asks for the token and never saves it)")
    if bool(args.project) != bool(args.repo) or not (args.project or args.all_projects):
        raise GpuError("give --project and --repo, or --all-projects, or both")
    if args.project and (not runner._PROJECT.fullmatch(args.project) or args.project in (".", "..")):
        raise GpuError("invalid project name")
    if args.repo and not runner.is_valid_remote_url(args.repo):
        raise GpuError("--repo must be a plain https:// URL with no login in it")
    allowed = None
    if args.all_projects:
        allowed = runner._load_allowed_remotes(args.allowed_remotes) if args.allowed_remotes else None
        if args.rented or not allowed:
            raise GpuError("--all-projects needs --allowed-remotes FILE and does not go with --rented")
    if args.ssh and (args.rented or not _SSH_HOST.fullmatch(args.ssh)):
        raise GpuError("--ssh needs USER@MACHINE and does not go with --rented")
    if args.rented:
        _refuse_logins()
    lock = _lock()
    if lock is None:
        raise GpuError("already plugged in; run: fleet gpu unplug")
    home = None
    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, _interrupt)
        lock.truncate(0)
        lock.write(str(os.getpid()))
        lock.flush()
        vendor, cards = ("nvidia", []) if args.ssh else detect()
        if cards:
            _say("GPU ok: %s, %s" % (vendor, describe(cards)))
        token = _token(args)
        if args.rented:
            home = tempfile.mkdtemp(prefix=".fleet-gpu-rented-", dir=os.path.expanduser("~"))
        else:
            home = os.path.expanduser(HOME)
            os.makedirs(home, mode=0o700, exist_ok=True)
        clones = Path(home, "clones")  # of --all-projects; the runner manages these
        # The lock is ours, so worktrees and output here are left over from a stop.
        for name in ("work", "tmp"):
            shutil.rmtree(os.path.join(home, name), ignore_errors=True)
        for half in clones.glob(".tmp-*"):
            shutil.rmtree(half, ignore_errors=True)
        os.mkdir(os.path.join(home, "tmp"))
        os.environ["TMPDIR"] = os.path.join(home, "tmp")
        projects = {}
        if args.project:
            repo = os.path.join(home, "repos", args.project)
            os.makedirs(os.path.dirname(repo), exist_ok=True)
            _clone(args.repo, repo)
            projects[args.project] = {"path": repo, "roles": ["work"], "acceptance_prefix": None}
        rented = ["rented"] if args.rented else []
        tags = ["gpu", vendor, "windows" if args.ssh else "linux"] + rented
        machine = GpuRunner(SimpleNamespace(
            queue=args.queue, token=token, home=home, heartbeat=15, idle=args.idle, pool=1,
            providers=["gpu"], reviews={},
            adapters={"gpu": runner.RUNNER_DIR / "workers" / "gpu_run.sh"},
            projects=projects, allowed_remotes=allowed, clone_dir=str(clones),
            arch="amd64" if args.ssh else runner._normalize_arch(platform.machine()),
            roles=["work"],
            tags=tags,
            opt_in_tags=["gpu"] + rented,
            _defer_auto_load=True))
        machine.gpu = os.environ["FLEET_GPU"] = describe(cards)
        machine.host, machine.base_tags = args.ssh, tags
        os.environ["FLEET_GPU_SSH"] = args.ssh or ""
        os.environ["FLEET_GPU_ALLOW"] = args.allow_with or ""
        if args.ssh:
            machine.connect()
        status, _ = machine.post("/v1/runners/health", machine._health_payload(True))
        if status != 200:
            raise GpuError("the queue cannot be reached" if status is None
                           else "the queue refused this machine (status %s)" % status)
        _say("plugged in: %s, only tasks tagged %s. Ctrl-C or 'fleet gpu unplug' to leave."
             % ("all projects" if allowed else args.project, "+".join(machine.opt_in_tags)))
        try:
            machine.run(False)
        except KeyboardInterrupt:
            machine.post("/v1/runners/health",
                         machine._health_payload(False, state="offline"))
            raise
    except KeyboardInterrupt:
        _say("unplugged")
        return 0
    finally:
        if args.rented and home:
            shutil.rmtree(home, ignore_errors=True)
        lock.close()


def _git_out(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()


def _run_container(host, spec, repo, *args, **kwargs):
    if not spec["sent"]:
        return linux.run(host, spec, *args, **kwargs)
    with tempfile.TemporaryDirectory() as folder:
        source = linux.pack_source(repo, spec["commit"], os.path.join(folder, "src"))
        return linux.run(host, spec, *args, source=source, **kwargs)


def _ask(command, spec, repo, limit, max_bytes):
    """The first try of a privileged job only asks; the same job again gets the result."""
    code = linux.ask_person(spec, repo, limit, max_bytes)
    print("fleet: this job wants a privileged container, so a person has to start it. The person "
          "pastes this:\n\n    %s %s\n\nIt runs the job. After that, send exactly the same job "
          "again: it gets the log and the files. They are also in ~/%s/%s on this machine once "
          "exit-code is there." % (command, code, linux.ASKED, code), flush=True)
    return 1


def cmd_run_there(args):
    host = os.environ["FLEET_GPU_SSH"]
    out = os.environ["FLEET_GPU_OUT"]
    try:
        spec = linux.parse_task(Path(args.prompt).read_text(encoding="utf-8", errors="replace"),
                                _git_out("remote", "get-url", "origin"), _git_out("rev-parse", "HEAD"))
        if spec is None:
            return run_there(host, args.command)
        if spec["privileged"]:  # never from here, whoever says yes
            code = linux.take_result(spec, out)
            if code is not None:
                return code
            command = os.environ.get("FLEET_GPU_ALLOW")
            if not command:
                raise GpuError("privileged jobs are off here (fleet gpu plug --allow-with)")
            return _ask(command, spec, ".", ASKED_LIMIT, TASK_FILES_MAX)
        # The runner stops it at the task's own limit.
        return _run_container(host, spec, ".", out, 86400, TASK_FILES_MAX)
    except GpuError as error:  # the task's own mistake: a result, not a lost machine
        print("fleet: %s" % error)
        return 1


@contextlib.contextmanager
def _logged(path):
    """Everything printed meanwhile, also by commands, goes to the screen and into path."""
    tee = subprocess.Popen(["tee", str(path)], stdin=subprocess.PIPE, start_new_session=True)
    screen = os.dup(1), os.dup(2)
    os.dup2(tee.stdin.fileno(), 1)
    os.dup2(tee.stdin.fileno(), 2)
    tee.stdin.close()
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, _interrupt)
        yield
    finally:
        sys.stdout.flush()
        for copy, real in zip(screen, (1, 2)):
            os.dup2(copy, real)
            os.close(copy)
        tee.wait()


def _ssh_name(name):
    if not _SSH_HOST.fullmatch(name):
        raise GpuError("%r is not USER@MACHINE" % name)
    return name


def cmd_job(args):
    _ssh_name(args.ssh)
    repo, commit, sent = args.repo, args.commit, False
    if repo and not repo.startswith("https://"):  # a local repo: its commit is sent along
        sent = True
        commit = _git_out("-C", repo, "rev-parse", "--verify", (commit or "HEAD") + "^{commit}")
        if not commit:
            raise GpuError("no such commit in %s" % repo)
        if _git_out("-C", repo, "status", "--porcelain"):
            sys.stderr.write("fleet gpu: %s has uncommitted changes; they are not sent\n" % repo)
    spec = linux.make_spec(args.run, args.image, args.dockerfile,
                           _git_out("-C", repo, "remote", "get-url", "origin") if sent else repo,
                           commit, args.file, "lowkey" if args.lowkey else "", args.privileged, sent)
    out = Path(args.out)
    if out.exists() and any(out.iterdir()):
        raise GpuError("%s is not empty" % out)
    result = None
    if spec["privileged"] and not sys.stdin.isatty():
        with contextlib.redirect_stdout(sys.stderr):
            if not (linux.asked_folder(linux.code_of(spec)) / "exit-code").exists():
                return _ask("%s gpu allow --ssh %s" % (runner.RUNNER_DIR / "bin" / "fleet", args.ssh),
                            spec, repo, args.limit, JOB_FILES_MAX)
        result = linux.take_result
    elif spec["privileged"] and not linux.confirm(spec):
        raise GpuError("not started")
    out.mkdir(parents=True, exist_ok=True)
    with _logged(out / "log.txt"):
        if result:
            code = result(spec, out / "files")
        else:
            code = _run_container(args.ssh, spec, repo, out / "files", args.limit, JOB_FILES_MAX,
                                  by_hand=True)
    if code == LOST:
        raise GpuError("lost the connection to the GPU machine; is it still on?")
    _say("exit code %d; log and files are in %s" % (code, out))
    return code


def _run_asked(args, folder, result, claim, release, ask=input):
    """Shows the job in folder, asks, and leaves its log, files and exit code in result.
    claim() is False when it was started before; release() lets it start again."""
    if (folder / "exit-code").exists():
        raise GpuError("that job ran already; its result waits for whoever sent it")
    spec, limit, max_bytes = linux.load_asked(folder, args.code)
    if not linux.confirm(spec, ask):
        raise GpuError("not started")
    if not claim():
        raise GpuError("that job was started already. If that run was cut off, delete ~/%s/%s/started "
                       "on the machine that asked" % (linux.ASKED, args.code))
    code = LOST
    try:
        with _logged(result / "log.txt"):
            code = linux.run(args.ssh, spec, result / "files", limit, max_bytes, by_hand=True,
                             source=folder / "src" if spec["sent"] else None)
    finally:
        if code == LOST:  # one that ran to its end never runs again
            release()
    if code == LOST:
        raise GpuError("lost the connection to the GPU machine; is it still on? "
                       "Then paste the same command again")
    (result / "exit-code").write_text("%d\n" % code)
    return code


def cmd_allow(args, ask=input):
    if ask is input and not sys.stdin.isatty():
        raise GpuError("only a person at a terminal can start this")
    _ssh_name(args.ssh)
    if not re.fullmatch(r"[0-9a-f]{12}", args.code):
        raise GpuError("that is not a code")
    if not args.asked_on:
        folder = linux.asked_folder(args.code)
        started = folder / "started"

        def claim():
            with contextlib.suppress(FileExistsError):
                started.mkdir()
                return True
            return False
        code = _run_asked(args, folder, folder, claim, started.rmdir, ask)
        _say("exit code %d; whoever sent the job gets the result by sending it again" % code)
        return 0
    there = [*SSH, _ssh_name(args.asked_on)]
    path = "%s/%s" % (linux.ASKED, args.code)

    def claim():
        code = subprocess.run(there + ["mkdir %s/started" % path], stdin=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode
        if code == 255:
            raise GpuError("lost the connection to %s; nothing was started" % args.asked_on)
        return code == 0

    def release():
        subprocess.run(there + ["rmdir %s/started" % path], stdin=subprocess.DEVNULL)
    with tempfile.TemporaryDirectory() as asked:
        fetch = subprocess.Popen(there + ["tar -C %s -cf - ." % path], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE)
        with contextlib.suppress(tarfile.TarError, EOFError):
            linux.unpack(fetch.stdout, asked, JOB_FILES_MAX)
        fetch.stdout.close()
        if fetch.wait():
            raise GpuError("could not get that job from %s" % args.asked_on)
        result = Path(tempfile.mkdtemp(prefix="fleet-gpu-result-"))
        try:
            code = _run_asked(args, Path(asked), result, claim, release, ask)
        except BaseException:
            shutil.rmtree(result, ignore_errors=True)
            raise
    # exit-code goes last: with it the result counts as complete.
    names = [name for name in ("log.txt", "files", "exit-code") if (result / name).exists()]
    with tempfile.TemporaryFile() as packed:
        with tarfile.open(fileobj=packed, mode="w") as tar:
            for name in names:
                tar.add(str(result / name), name)
        packed.seek(0)
        if subprocess.run(there + ["tar -C %s -xf -" % path], stdin=packed).returncode:
            raise GpuError("the job ran (exit code %d), but its result could not be sent to %s. "
                           "Send it with: scp -r %s/* %s:%s/"
                           % (code, args.asked_on, result, args.asked_on, path))
    shutil.rmtree(result)
    _say("exit code %d; the result is on %s, and whoever sent the job gets it by sending it again"
         % (code, args.asked_on))
    return 0


def cmd_unplug(args):
    deadline = time.monotonic() + UNPLUG_TIMEOUT
    asked = False
    while True:
        lock = _lock()
        if lock is not None:
            lock.close()
            print("unplugged" if asked else "not plugged in")
            return 0
        pid = Path(os.path.expanduser(LOCK)).read_text(encoding="utf-8").strip()
        if not asked and re.fullmatch(r"[1-9]\d*", pid):
            try:
                os.kill(int(pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            asked = True
        if time.monotonic() >= deadline:
            raise GpuError("still stopping after %d s" % UNPLUG_TIMEOUT)
        time.sleep(0.2)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleet gpu", description="Plug in a GPU machine")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="show the card and its memory").set_defaults(fn=cmd_check)
    plug = sub.add_parser("plug", help="check the card, then take GPU tasks until unplugged")
    plug.add_argument("--queue", required=True, metavar="URL")
    plug.add_argument("--project", default="", help="a project's name on the queue")
    plug.add_argument("--repo", default="", metavar="HTTPS_URL")
    plug.add_argument("--all-projects", action="store_true",
                      help="serve every project registered on the queue, also later ones")
    plug.add_argument("--allowed-remotes", metavar="FILE",
                      help="with --all-projects: where clones may come from (as for runner.py)")
    plug.add_argument("--allow-with", metavar="COMMAND",
                      help="lets tasks ask for a privileged container. COMMAND is what a person "
                           "pastes on their own machine, ending in: fleet gpu allow --ssh ... --from ...")
    plug.add_argument("--token-file", help="this runner's token (mode 0600), own machine only")
    plug.add_argument("--ssh", metavar="USER@MACHINE",
                      help="use the NVIDIA card of a Windows machine over ssh")
    plug.add_argument("--rented", action="store_true",
                      help="save no token, refuse logins, delete the clone on the way out")
    plug.add_argument("--idle", type=float, default=30, help=argparse.SUPPRESS)
    plug.set_defaults(fn=cmd_plug)
    sub.add_parser("unplug", help="stop and hand a running task back").set_defaults(fn=cmd_unplug)
    job = sub.add_parser("job", help="run one container job on a Windows machine, without the queue")
    job.add_argument("--ssh", required=True, metavar="USER@MACHINE")
    job.add_argument("--repo", default="", metavar="HTTPS_URL|FOLDER",
                     help="a public repo, or a local one, whose commit is then sent along")
    job.add_argument("--commit", default="",
                     help="the full 40 characters; for a local repo any name, or none for HEAD")
    job.add_argument("--image", default="")
    job.add_argument("--dockerfile", default="", metavar="PATH", help="in the repo; builds it there")
    job.add_argument("--run", required=True, metavar="COMMAND")
    job.add_argument("--file", action="append", default=[], metavar="PATH",
                     help="a file or folder to bring back; may be given more than once")
    job.add_argument("--out", required=True, metavar="FOLDER", help="for log.txt and the files")
    job.add_argument("--lowkey", action="store_true", help="a quarter of the machine, not all of it")
    job.add_argument("--privileged", action="store_true", help="a person has to start it, each time")
    job.add_argument("--limit", type=int, default=3600, metavar="SECONDS")
    job.set_defaults(fn=cmd_job)
    allow = sub.add_parser("allow", help="run one waiting job in a privileged container, once")
    allow.add_argument("--ssh", required=True, metavar="USER@MACHINE")
    allow.add_argument("--from", dest="asked_on", metavar="MACHINE",
                       help="where the job waits, if not here; its result goes back there")
    allow.add_argument("code")
    allow.set_defaults(fn=cmd_allow)
    there = sub.add_parser("run-there")  # used by workers/gpu_run.sh
    there.add_argument("command")
    there.add_argument("prompt")
    there.set_defaults(fn=cmd_run_there)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except GpuError as error:
        sys.stderr.write("fleet gpu: %s\n" % error)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
