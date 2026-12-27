"""Container jobs on the NVIDIA card of a Windows machine (docs/gpu-runner.md).

A job names a repo and commit, an image or a Dockerfile, a command, and the files it
wants back. Each job gets a Linux of its own in WSL: a copy of a small clean base. The
job runs there in a container, and then that whole Linux is deleted, with its images
and data. fleet_gpu.py uses this; nothing here knows what a job is for.
"""

import base64
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

SSH = ("ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
       "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3")
LOST = 75  # gpu_run.sh exits with this when the ssh machine went away
DEPLOY = Path(__file__).resolve().parent / "deploy" / "windows-gpu"
WSL = r"C:\Program Files\WSL\wsl.exe"
DIR = ".fleet-gpu-linux"  # in the Windows user's home
DISTRO = "fleet-job"
HAND = DIR + r"\by-hand"  # exists while a job runs that nobody leased from the queue
ASKED = ".fleet-gpu-asked"  # in the home of whoever asks for a privileged job
ASKED_DAYS = 7
UBUNTU = ("https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/"
          "ubuntu-base-24.04.5-base-amd64.tar.gz",
          "e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86")
MODES = ("all-in", "lowkey")
# What _PREPARE and _BASE exit with.
BUSY, _NO_WSL, _NO_BASE, _NO_ROOM = 46, 47, 48, 49


class GpuError(Exception):
    """A plain-words reason why this machine cannot join or run a job."""


# -- what a job is -------------------------------------------------------------

_LINE = re.compile(r"^(?:Task: )?gpu-(repo|commit|image|dockerfile|run|files|mode|privileged):"
                   r"[ \t]*(.*?)[ \t\r]*$", re.M)
_IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._:/@-]*")
_REPO = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]+")


def _inside(path):
    return bool(path) and "\\" not in path and ".." not in path.split("/") and path.isprintable()


def make_spec(run, image="", dockerfile="", repo="", commit="", files=(), mode="", privileged=False,
              sent=False):
    """A checked job, or GpuError. sent: its code comes with it instead of from repo."""
    if sent and not _REPO.fullmatch(repo):
        repo = ""  # then it only says where the submodules' relative URLs start
    if not run:
        raise GpuError("the job has no command")
    if bool(image) == bool(dockerfile):
        raise GpuError("give either an image or a Dockerfile")
    if image and not _IMAGE.fullmatch(image):
        raise GpuError("that is not an image name")
    if (bool(repo) != bool(commit) and not (sent and commit)) or (dockerfile and not commit):
        raise GpuError("a Dockerfile needs a repo, and a repo needs a commit")
    if repo and not _REPO.fullmatch(repo):
        raise GpuError("the job's repo must be a plain https:// URL with no login in it")
    if commit and not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise GpuError("the job's commit must be the full 40 characters")
    if dockerfile and (not _inside(dockerfile) or dockerfile.startswith(("/", "-"))):
        raise GpuError("the Dockerfile must be a path inside the repo")
    if not all(_inside(name) and not name.startswith("-") for name in files):
        raise GpuError("the wanted files must be plain paths")
    mode = mode or MODES[0]
    if mode not in MODES:
        raise GpuError("the mode is all-in or lowkey")
    return {"run": run, "image": image, "dockerfile": dockerfile, "repo": repo, "commit": commit,
            "files": list(files), "mode": mode, "privileged": bool(privileged),
            "sent": bool(sent)}


def parse_task(text, repo="", commit=""):
    """The job in a task's gpu-...: lines, or None when it wants no container.
    Without a repo of its own it gets the task's code, which is sent along."""
    found = {}
    for key, value in _LINE.findall(text):
        if value:
            found.setdefault(key, value)
    if not (found.get("image") or found.get("dockerfile")):
        return None
    if found.get("privileged", "no") not in ("yes", "no"):
        raise GpuError("gpu-privileged is yes or no")
    sent = "repo" not in found and "commit" not in found
    if sent:
        found.update(repo=repo, commit=commit)
    return make_spec(found.get("run", ""), found.get("image", ""), found.get("dockerfile", ""),
                     found.get("repo", ""), found.get("commit", ""),
                     found.get("files", "").replace(",", " ").split(),
                     found.get("mode", "").replace(" ", "-"),
                     found.get("privileged") == "yes", sent)


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env={**env, "GIT_TERMINAL_PROMPT": "0"})


def pack_source(repo, commit, dest):
    """A bare repo in dest with that one commit of a local repo, for the job."""
    os.makedirs(dest)
    done = _git(dest, "init", "-q", "--bare", "--template=")
    if not done.returncode:
        done = _git(dest, "fetch", "-q", "--no-tags", "--depth", "1", "--upload-pack",
                    "git -c uploadpack.allowAnySHA1InWant=true upload-pack",
                    os.path.abspath(repo), "%s:refs/heads/job" % commit)
    if done.returncode:
        raise GpuError("could not pack commit %s of %s" % (commit, repo))
    return dest


# -- a privileged job waits in a folder until a person runs it -------------------

def code_of(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]


def asked_folder(code):
    return Path.home() / ASKED / code


def ask_person(spec, repo, limit, max_bytes):
    """Keeps the job, with its code, for "fleet gpu allow". Its code word."""
    code = code_of(spec)
    folder = asked_folder(code)
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    for old in folder.parent.iterdir():
        if time.time() - old.stat().st_mtime > ASKED_DAYS * 86400:
            shutil.rmtree(old, ignore_errors=True)
    if not (folder / "job.json").exists():
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(mode=0o700)
        if spec["sent"]:
            pack_source(repo, spec["commit"], folder / "src")
        (folder / "job.json").write_text(json.dumps(
            {"spec": spec, "limit": limit, "max_bytes": max_bytes}), encoding="utf-8")
    return code


def take_result(spec, out):
    """What a person's run of this job gave: its log goes to stdout, its files into out.
    The exit code, or None when nobody ran it yet. It can be taken once."""
    folder = asked_folder(code_of(spec))
    try:
        code = int((folder / "exit-code").read_text())
    except FileNotFoundError:
        return None
    print((folder / "log.txt").read_text(encoding="utf-8", errors="replace"), end="", flush=True)
    if (folder / "files").is_dir():
        shutil.copytree(folder / "files", out, dirs_exist_ok=True)
    shutil.rmtree(folder)
    return code


def load_asked(folder, code):
    """The job in that folder. It may come from another machine, so it is checked again."""
    try:
        asked = json.loads(Path(folder, "job.json").read_text(encoding="utf-8"))
        spec = make_spec(**asked["spec"])
        limit, max_bytes = int(asked["limit"]), int(asked["max_bytes"])
    except (OSError, ValueError, KeyError, TypeError):
        raise GpuError("no job with that code is waiting") from None
    if code_of(spec) != code or not spec["privileged"]:
        raise GpuError("that job is not the one with this code")
    return spec, limit, max_bytes


def confirm(spec, ask=input):
    print("This job wants a privileged container. Its code can then do anything inside its own\n"
          "Linux, which is deleted afterwards:\n")
    for key in ("repo", "commit", "image", "dockerfile", "run"):
        if spec[key]:
            print("  %-11s %s" % (key, spec[key].encode("unicode_escape").decode("ascii")))
    if spec["sent"]:
        print("  %-11s sent along by whoever asks, so it may be on no server" % "code")
    return ask("\nRun it once? Type yes: ").strip() == "yes"


# -- PowerShell there ----------------------------------------------------------

def encoded(script):
    script = '$ProgressPreference = "SilentlyContinue"\n' + script
    return "powershell -NoProfile -EncodedCommand " + base64.b64encode(
        script.encode("utf-16-le")).decode("ascii")


def powershell(host, script, timeout=60):
    """Run a PowerShell script there: its exit code, or LOST."""
    try:
        code = subprocess.run([*SSH, host, encoded(script)],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout).returncode
    except (OSError, subprocess.TimeoutExpired):
        return LOST
    return LOST if code == 255 else code


_HEAD = r"""
Set-Location $HOME
$wsl = '%s'
$dir = "$HOME\%s"
$job = "$dir\job"
""" % (WSL, DIR)
# One at a time: held until the script that has it ends.
LOCK = r"""
for ($i = 0; -not $lock; $i++) {
    try { $lock = [IO.File]::Open("$HOME\.fleet-gpu-lock", 'OpenOrCreate', 'ReadWrite', 'None') }
    catch { if ($i -gt 100) { exit %d }; Start-Sleep -Milliseconds 200 }
}
""" % BUSY
# Is a job that nobody leased from the queue still running there? Its mark counts only
# while it is recent (starting and clearing a Linux takes minutes) or while its own Linux
# still runs. An ssh session that dropped in the middle of such a job leaves the mark
# behind: then the machine is free, and the mark goes here, so that it cannot block the
# queue for good. $wsl is set here too: not every caller sends _HEAD along.
_LIVE = r"""
$wsl = '%s'
$hand = "$HOME\%s"
$live = $false
if (Test-Path $hand) {
    $live = (Get-Item $hand).LastWriteTime -gt (Get-Date).AddMinutes(-10)
    if (-not $live -and (Test-Path $wsl)) {
        $env:WSL_UTF8 = 1
        $live = ('' | & $wsl -l --running -q 2>$null) -contains '%s'
    }
    if (-not $live) { Remove-Item $hand -Force -ErrorAction SilentlyContinue }
}
""" % (WSL, HAND, DISTRO)
# A task from the queue never stops a job that a person started, as long as that is live.
NOT_BY_HAND = _LIVE + r"""
if ($live) { exit %d }
""" % BUSY
# The job's Linux goes, with all that is in it.
CLEAR = _HEAD + r"""
if (Test-Path $job) {
    if (Test-Path $wsl) {
        '' | & $wsl --shutdown *> $null
        '' | & $wsl --unregister %s *> $null
    }
    cmd /c rd /s /q $job
    if (Test-Path $job) { exit 1 }
}
""" % DISTRO
_STOP_BY_HAND = CLEAR + r"""
Remove-Item "$HOME\%s" -ErrorAction SilentlyContinue
exit 0
""" % HAND
# For what the queue started. If a person has the machine now, nothing of that is left there.
KEEP_BY_HAND = LOCK + _LIVE + r"""
if ($live) { exit 0 }
"""
STOP = KEEP_BY_HAND + CLEAR + "exit 0\n"


def by_hand_live(host):
    """True while a job started by hand really runs there, False when there is none or its
    stale mark has just been removed, None when the machine could not say.

    Only a plain 1 means that nothing is marked. Anything else - LOST, the lock that could
    not be had, a script that failed - is no answer: reading it as False would put a task
    from the queue beside a job that a person is running."""
    code = powershell(host, LOCK + _LIVE + "if ($live) { exit 0 }\nexit 1\n")
    if code == 0:
        return True
    if code == 1:
        return False
    return None
_MINE = "New-Item -ItemType Directory -Force $job | Out-Null\n"
_HAS_WSL = "if (-not (Test-Path $wsl)) { exit %d }\n" % _NO_WSL
# Is anything running there, or just about to? Then a job started by hand has to wait.
_FREE = r"""
$new = (Get-Date).AddMinutes(-10)
if ((Get-Item .fleet-gpu-run, $job -ErrorAction SilentlyContinue).LastWriteTime -gt $new) { exit %d }
$id = Get-Content .fleet-gpu-run\pid -ErrorAction SilentlyContinue
if ($id -and (Get-Process -Id $id -ErrorAction SilentlyContinue).Name -eq 'powershell') { exit %d }
if (Test-Path $job) {
    $env:WSL_UTF8 = 1
    if (('' | & $wsl -l --running -q 2>$null) -contains '%s') { exit %d }
}
""" % (BUSY, BUSY, DISTRO, BUSY)
# The first step of a job makes the machine its own, or exits with BUSY.
_CLAIM = _HEAD + LOCK + _HAS_WSL + NOT_BY_HAND + CLEAR + _MINE + "exit 0\n"
_CLAIM_BY_HAND = (_HEAD + LOCK + _HAS_WSL + _FREE + CLEAR + _MINE
                  + 'Set-Content "$HOME\\%s" 1\nexit 0\n' % HAND)
# hostFileSystemAccess=false: not even root in Linux can reach a Windows drive.
_PREPARE = _HEAD + r"""
if (-not (Test-Path $wsl)) { exit @NO_WSL@ }
if ((New-Object IO.DriveInfo 'C').AvailableFreeSpace -lt 110GB) { exit @NO_ROOM@ }
Add-Type -AssemblyName Microsoft.VisualBasic
$ram = (New-Object Microsoft.VisualBasic.Devices.ComputerInfo).TotalPhysicalMemory / 1MB
$mem = [int][math]::Max($ram * @SHARE@, 3072)
$cpu = [int][math]::Max([math]::Floor([Environment]::ProcessorCount * @CPUS@), 1)
Set-Content .wslconfig -Encoding ascii -ErrorAction Stop @"
[wsl2]
hostFileSystemAccess=false
guiApplications=false
defaultVhdSize=100GB
swap=0
memory=${mem}MB
processors=$cpu
"@
New-Item -ItemType Directory -Force $job | Out-Null
'' | & $wsl --shutdown *> $null
$base = "$dir\base-@KEY@.vhdx"
if (-not (Test-Path $base)) { exit @NO_BASE@ }
Copy-Item $base "$job\fleet-job.vhdx"
'' | & $wsl --import-in-place @DISTRO@ "$job\fleet-job.vhdx" *> $null
# wsl.exe fails with a negative code, which ssh would carry as 255: never let it look lost.
if ($LASTEXITCODE) { exit 1 }
exit 0
"""
_BASE = _HEAD + r"""
Remove-Item "$dir\base-*.vhdx"
curl.exe -sSL --fail -o "$job\base.tgz" @URL@
if ((Get-FileHash "$job\base.tgz").Hash -ne '@SUM@') { exit 1 }
'' | & $wsl --import @DISTRO@ $job "$job\base.tgz" --version 2 *> $null
if ($LASTEXITCODE) { exit 1 }
exit 0
"""
_KEEP_BASE = _HEAD + r"""
'' | & $wsl --shutdown *> $null
Copy-Item "$job\ext4.vhdx" "$dir\new.vhdx" -ErrorAction Stop
Move-Item -Force "$dir\new.vhdx" "$dir\base-@KEY@.vhdx" -ErrorAction Stop
""" + CLEAR + _MINE + "exit 0\n"


def _fill(script, **values):
    for name, value in values.items():
        script = script.replace("@%s@" % name, str(value))
    return script


# -- running one job -----------------------------------------------------------

def _in_linux(command):
    """For cmd.exe. wsl.exe's own errors are negative, which ssh would turn into 255."""
    # Without PATH= it warns about every Windows folder that Linux cannot see.
    return 'set "PATH=" & "%s" -d %s --cd / -u root --exec %s || if not errorlevel 0 exit 1' % (
        WSL, DISTRO, command)


def _failed(code, what):
    """Only a lost connection queues a task again; anything else would repeat."""
    if code in (LOST, 255):
        return LOST
    print({_NO_WSL: "the GPU machine has no WSL (install.ps1 -Linux)",
           _NO_ROOM: "the GPU machine has less than 110 GB free, so no container jobs"}.get(
               code, "could not %s on the GPU machine (exit %d)" % (what, code)), flush=True)
    return 1


def _start(host, spec):
    """A fresh Linux for this job. 0, 1 (it said why) or LOST."""
    all_in = spec["mode"] == "all-in"
    setup = (DEPLOY / "linux-base.sh").read_bytes()
    key = hashlib.sha256(setup + UBUNTU[1].encode()).hexdigest()[:12]
    prepare = _fill(_PREPARE, NO_WSL=_NO_WSL, NO_ROOM=_NO_ROOM, NO_BASE=_NO_BASE, KEY=key,
                    DISTRO=DISTRO, SHARE=0.75 if all_in else 0.25, CPUS=1 if all_in else 0.25)
    code = powershell(host, prepare, 120)
    if code != _NO_BASE:
        return _failed(code, "start Linux") if code else 0
    print("fleet: setting up Linux on the GPU machine; only the first job waits for this", flush=True)
    code = powershell(host, _fill(_BASE, URL=UBUNTU[0], SUM=UBUNTU[1], DISTRO=DISTRO), 600)
    if code:
        return _failed(code, "install Linux")
    code = subprocess.run([*SSH, host, _in_linux("bash -s")], input=setup).returncode
    if code:
        return _failed(code, "set up Docker")
    code = powershell(host, _fill(_KEEP_BASE, KEY=key), 120)
    if not code:
        code = powershell(host, prepare, 120)
    return _failed(code, "start Linux") if code else 0


def _payload(spec, limit, packed, source=None):
    """Writes the archive that is unpacked in the job's Linux into the open file packed."""
    env = "".join("%s=%s\n" % (name, shlex.quote(value)) for name, value in (
        ("JOB_REPO", spec["repo"]), ("JOB_COMMIT", spec["commit"]), ("JOB_IMAGE", spec["image"]),
        ("JOB_DOCKERFILE", spec["dockerfile"]), ("JOB_RUN", spec["run"]),
        ("JOB_FILES", "\n".join(spec["files"])), ("JOB_MODE", spec["mode"]),
        ("JOB_PRIVILEGED", "1" if spec["privileged"] else "0"), ("JOB_LIMIT", str(limit))))
    with tarfile.open(fileobj=packed, mode="w") as tar:
        for name, data in (("job/env", env.encode()),
                           ("job/run.sh", (DEPLOY / "linux-job.sh").read_bytes())):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            entry.mode = 0o600
            tar.addfile(entry, io.BytesIO(data))
        if source:
            def plain(entry):
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = "root"
                return entry
            tar.add(str(source), "job/src", filter=plain)
    packed.seek(0)


def unpack(stream, out, limit):
    """Plain files only, and only inside out: the archive comes from the job."""
    left = limit
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for entry in tar:
            name = os.path.normpath(entry.name)
            if entry.isdir():
                continue
            if not entry.isreg() or not _inside(name) or name.startswith("/"):
                print("fleet: not a plain file, left out: %r" % name)
            elif entry.size > left:
                print("fleet: too big, left out: %s (%d bytes)" % (name, entry.size))
            else:
                left -= entry.size
                target = Path(out, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as handle:
                    shutil.copyfileobj(tar.extractfile(entry), handle)


def run(host, spec, out, limit, max_bytes, by_hand=False, source=None):
    """Run the job, with its code from pack_source() if it is sent. Its output goes to stdout
    and its files into out. The command's exit code, 1 when it could not run (stdout says
    why), or LOST."""
    code = powershell(host, _CLAIM_BY_HAND if by_hand else _CLAIM)
    if code == BUSY:
        if by_hand:
            raise GpuError("the GPU machine is busy with another job. If one was just cut off, "
                           "try again in ten minutes")
        return LOST  # a person was faster: the task waits in the queue again
    if code:
        return _failed(code, "clean up after the last job")
    try:
        code = _start(host, spec)
        if code:
            return code
        with tempfile.TemporaryFile() as packed:
            _payload(spec, limit, packed, source)
            code = subprocess.run([*SSH, host, _in_linux("tar -xf - -C /")],
                                  stdin=packed).returncode
        if code:
            return _failed(code, "copy the job")
        code = subprocess.run([*SSH, host, _in_linux("bash /job/run.sh")],
                              stdin=subprocess.DEVNULL).returncode
        if code == 255:
            return LOST
        if spec["files"]:
            fetch = subprocess.Popen([*SSH, host, _in_linux("tar -C /job/out -cf - .")],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
            try:
                unpack(fetch.stdout, out, max_bytes)
            except (tarfile.TarError, EOFError, OSError) as error:
                print("fleet: could not get all files back (%s)" % type(error).__name__)
                code = code or 1
            else:
                fetch.stdout.read(1 << 20)  # what follows the archive's end
            finally:
                fetch.stdout.close()
                sent = fetch.wait()
            if sent == 255:
                return LOST
            if sent and not code:  # cut off between two files, the archive still looks complete
                print("fleet: could not get all files back (exit %d)" % sent)
                code = 1
        return code
    finally:
        clear = _STOP_BY_HAND if by_hand else STOP
        if powershell(host, clear) not in (0, LOST) and powershell(host, clear):
            print("fleet: the job's Linux could not be deleted on the GPU machine. The next job "
                  "tries it again, and so does closing the window there", flush=True)
