"""fleet gpu: plug and unplug a GPU machine, with fake nvidia-smi and amd-smi.
Run from the repo root: python3 -m unittest -v test_fleet_gpu
"""
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import fleet_gpu
import fleet_gpu_linux as linux
import fleet_testenv
import runner
from test_runner import ROOT, WithQueue, git

URL = "https://example.com/acme/sandbox"
AMD = [{"gpu": 0, "asic": {"market_name": "AMD Instinct MI300X"},
        "vram": {"type": "HBM", "size": {"value": 196592, "unit": "MB"}}}]
# fleet_gpu in a real process, with "clone" and "fetch" pointed at a local repo.
DRIVER = """
import subprocess, sys
import fleet_gpu, runner
src = sys.argv.pop(1)
def clone(url, dest):
    subprocess.run(["git", "clone", "-q", src, dest], check=True)
    subprocess.run(["git", "-C", dest, "remote", "set-url", "origin", url], check=True)
runner._default_clone = clone
runner._default_fetch = lambda repo: subprocess.run(
    ["git", "-C", repo, "fetch", "-q", src], check=True)
runner.SYNC_INTERVAL = 0.2
sys.exit(fleet_gpu.main())
"""


def _pid_stopped(pid, proc="/proc"):
    """True when pid is gone, or on Linux when every remaining thread of pid
    is already a dead/zombie ('Z'/'X') waiting on a non-reaping PID 1."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    if not Path(proc).is_dir():
        return False
    tasks = list((Path(proc) / str(pid) / "task").glob("[0-9]*/stat"))
    if not tasks:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    states = []
    for stat in tasks:
        try:
            fields = stat.read_text(errors="replace").rpartition(")")[2].split()
        except OSError:
            continue
        if fields:
            states.append(fields[0])
    return bool(states) and set(states) <= {"Z", "X"}


def fake_smi(folder, tool, output, code=0):
    folder.mkdir(exist_ok=True)
    (folder / (tool + ".out")).write_text(output)
    path = folder / tool
    path.write_text('#!/bin/sh\ncat "%s"\nexit %d\n' % (folder / (tool + ".out"), code))
    path.chmod(0o755)


class StopWhileStartingTest(unittest.TestCase):
    def test_a_stop_during_launch_still_stops_the_command(self):
        hold = types.SimpleNamespace(on=True, pending=False)
        machine = fleet_gpu.GpuRunner.__new__(fleet_gpu.GpuRunner)
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        with mock.patch.object(fleet_gpu, "_hold", hold), \
                mock.patch.object(fleet_gpu.signal, "signal"):
            fleet_gpu._interrupt(signal.SIGTERM, None)  # held back, not lost
            self.assertTrue(hold.pending)
            with self.assertRaises(KeyboardInterrupt):
                machine._run_adapter(proc, 60, runner._LeaseState())
            self.assertEqual(proc.wait(10), -signal.SIGKILL)
            with self.assertRaises(KeyboardInterrupt):  # and no further task is taken
                machine._capacity_short()

    def test_a_stop_that_python_loses_still_ends_the_runner(self):
        hold = types.SimpleNamespace(on=False, pending=False)
        with mock.patch.object(fleet_gpu, "_hold", hold), \
                mock.patch.object(fleet_gpu.signal, "signal"):
            with contextlib.suppress(KeyboardInterrupt):  # as a __del__ method would
                fleet_gpu._interrupt(signal.SIGTERM, None)
            with self.assertRaises(KeyboardInterrupt):
                fleet_gpu.GpuRunner.__new__(fleet_gpu.GpuRunner)._capacity_short()

    def test_a_stop_that_python_loses_ends_the_wait_for_the_machine(self):
        hold = types.SimpleNamespace(on=False, pending=False)

        def lost(_):
            self.assertFalse(hold.pending, "still waiting after a stop")
            with contextlib.suppress(KeyboardInterrupt):
                fleet_gpu._interrupt(signal.SIGTERM, None)
        with mock.patch.object(fleet_gpu, "_hold", hold), \
                mock.patch.object(fleet_gpu.signal, "signal"), \
                mock.patch.object(fleet_gpu, "detect", side_effect=fleet_gpu.GpuError("off")), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(KeyboardInterrupt):
            fleet_gpu.wait_for("me@laptop", 0, lost)


class OnlyZombiesTest(unittest.TestCase):
    def test_only_a_group_in_which_nothing_can_run(self):
        proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proc)
        self.assertFalse(fleet_gpu._only_zombies(7, proc))  # nothing known

        def thread(pid, tid, state, group):
            path = proc / str(pid) / "task" / str(tid)
            path.mkdir(parents=True)
            (path / "stat").write_text("%d (a) R b) %s 1 %d 7 0\n" % (tid, state, group))
        thread(8, 8, "Z", 7)
        thread(9, 9, "R", 9)
        self.assertTrue(fleet_gpu._only_zombies(7, proc))
        thread(8, 10, "S", 7)  # its main thread ended, another one runs on
        self.assertFalse(fleet_gpu._only_zombies(7, proc))

    def test_a_task_with_only_zombies_left_is_not_kept(self):
        machine = fleet_gpu.GpuRunner.__new__(fleet_gpu.GpuRunner)
        with mock.patch.object(fleet_gpu, "_only_zombies", return_value=True), \
                mock.patch.object(runner.Runner, "_group_gone", return_value=False):
            self.assertTrue(machine._stopped(mock.Mock(pid=7)))

    def test_losing_the_lease_does_not_count_as_stopped(self):
        machine = fleet_gpu.GpuRunner.__new__(fleet_gpu.GpuRunner)
        machine.idle = machine.heartbeat = 0
        machine.sleep = mock.Mock()
        machine.post = mock.Mock(side_effect=[(200, {}), (409, {})])
        with mock.patch.object(machine, "_stopped", side_effect=[False] * 4 + [True]) as stopped, \
                contextlib.redirect_stdout(io.StringIO()):
            machine._wait_stopped(None)
        self.assertEqual((stopped.call_count, machine.post.call_count), (5, 2))


class DetectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name) / "smi"
        self.bin.mkdir()
        (self.bin / "cat").symlink_to(shutil.which("cat"))
        patcher = mock.patch.dict(os.environ, {"PATH": str(self.bin)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nvidia_card_and_memory(self):
        fake_smi(self.bin, "nvidia-smi", "NVIDIA GeForce RTX 4060 Laptop GPU, 8188\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fleet_gpu.main(["check"]), 0)
        self.assertEqual(out.getvalue(),
                         "GPU ok: nvidia, NVIDIA GeForce RTX 4060 Laptop GPU (8188 MiB)\n")

    def test_amd_card_in_both_json_shapes(self):
        for doc in (AMD, {"gpu_data": AMD}):
            fake_smi(self.bin, "amd-smi", json.dumps(doc))
            self.assertEqual(fleet_gpu.detect(), ("amd", [("AMD Instinct MI300X", 196592)]))

    def test_a_card_that_does_not_work_is_refused(self):
        for tool, output, code in (("nvidia-smi", "driver mismatch", 9),
                                   ("nvidia-smi", "No devices were found\n", 0),
                                   ("nvidia-smi", "Card, [N/A]\n", 0),
                                   ("nvidia-smi", "", 0),
                                   ("amd-smi", "not json", 0),
                                   ("amd-smi", "[]", 0),
                                   ("amd-smi", '{"gpu_data": [{"asic": {}}]}', 0)):
            with self.subTest(tool=tool, output=output):
                fake_smi(self.bin, tool, output, code)
                with self.assertRaises(fleet_gpu.GpuError):
                    fleet_gpu.detect()
                (self.bin / tool).unlink()
        with self.assertRaisesRegex(fleet_gpu.GpuError, "neither"):
            fleet_gpu.detect()


class Machine(WithQueue):
    def setUp(self):
        super().setUp()
        self.user = self.tmp / "user"
        self.user.mkdir()
        self.bin = self.tmp / "smi"
        fake_smi(self.bin, "nvidia-smi", "Test Card, 8188\n")
        self.gpu_env = {k: v for k, v in self.env.items() if k not in fleet_gpu.LOGIN_ENV}
        self.gpu_env.update(HOME=str(self.user), PYTHONPATH=str(ROOT),
                            PATH="%s%s%s" % (self.bin, os.pathsep, self.env["PATH"]))

    def command(self, *args):
        return [sys.executable, "-u", "-c", DRIVER, str(self.repo), *args]

    def plug(self, *extra, rented=False):
        """A plugged-in machine: (process, its output file)."""
        out = self.tmp / ("plug-%d.out" % time.monotonic_ns())
        args = ["plug", "--queue", self.url, "--project", "sandbox", "--repo", URL,
                "--idle", "0.2", *extra]
        args += ["--rented"] if rented else ["--token-file", str(self.token_file)]
        with out.open("w") as handle:
            proc = subprocess.Popen(self.command(*args), env=self.gpu_env, text=True,
                                    stdin=subprocess.PIPE, stdout=handle, stderr=handle)
        self.addCleanup(self.reap, proc)
        proc.stdin.write(self.token + "\n" if rented else "")
        proc.stdin.close()
        self.until(lambda: "plugged in" in out.read_text() or proc.poll() is not None)
        self.assertIn("plugged in", out.read_text())
        return proc, out

    def reap(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(10)

    def until(self, check, timeout=30):
        deadline = time.time() + timeout
        while not check():
            self.assertLess(time.time(), deadline, "timed out")
            time.sleep(0.05)

    def unplug(self):
        return subprocess.run(self.command("unplug"), env=self.gpu_env, timeout=60,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def status(self, task_id):
        return self.store().get_task(task_id)["status"]

    def seen(self):
        return {entry["runner"]: entry for entry in self.store().list_runners()}["vm"]

    def start_long_task(self):
        """A GPU task whose command is running now; returns the command's pid."""
        pidfile = self.tmp / "command.pid"
        self.submit("long", require_tags=["gpu"],
                    task='gpu-run: echo $$ > "%s"; exec sleep 60' % pidfile)
        self.until(lambda: pidfile.exists() and pidfile.read_text().strip())
        return int(pidfile.read_text())


class PlugTest(Machine):
    def test_only_gpu_tasks_run_and_the_result_comes_back(self):
        self.submit("early", require_tags=["gpu", "nvidia"], paths="gpu-result.txt",
                    task="gpu-run: echo hello; echo '*.txt' > .gitignore; git add -A; git -c user.name=t -c user.email=t@t commit -qm junk; exit 3\nMore words.")
        self.submit("normal", task="gpu-run: echo no")
        self.submit("amd-only", require_tags=["gpu", "amd"], task="gpu-run: echo no")
        self.assertEqual(self.status("early"), "queued")  # no GPU online: it waits
        # A commit made after the machine cloned is fetched, not refused.
        self.plug()
        self.until(lambda: self.status("early") == "review_pending")
        (self.repo / "later.txt").write_text("later\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "later")
        self.submit("newer", base=git(self.repo, "rev-parse", "HEAD"), require_tags=["gpu"],
                    task="gpu-run: cat later.txt")
        self.until(lambda: self.status("newer") == "review_pending")
        patch = self.store().get_patch("early").decode()
        self.assertEqual(patch.count("diff --git"), 1)
        for text in ("gpu-result.txt", "+gpu: Test Card (8188 MiB)", "+exit code: 3", "+hello"):
            self.assertIn(text, patch)
        self.assertEqual(self.status("normal"), "queued")
        self.assertEqual(self.status("amd-only"), "queued")
        seen = self.seen()
        self.assertEqual((seen["tags"], seen["opt_in_tags"], seen["roles"], seen["providers"]),
                         (["gpu", "nvidia", "linux"], ["gpu"], ["work"], ["gpu"]))
        self.assertEqual(seen["projects"], {"sandbox": ["work"]})
        self.assertEqual(seen["health"]["gpu"], "Test Card (8188 MiB)")

    def test_the_result_is_reviewed_on_a_machine_without_a_gpu(self):
        self.submit("x", require_tags=["gpu"], paths="gpu-result.txt", task="gpu-run: echo hi")
        self.plug()
        self.until(lambda: self.status("x") == "review_pending")
        (self.tmp / "fake-workers.json").write_text(json.dumps(
            {"workers": [fleet_testenv.fake_worker("vibe")]}))
        done = self.run_once(self.url, "vibe", token_file=self.reviewer_token_file)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.status("x"), "ready")

    def test_the_result_is_kept_when_the_repo_ignores_it(self):
        (self.repo / ".gitignore").write_text("*.txt\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")
        self.submit("x", base=git(self.repo, "rev-parse", "HEAD"), require_tags=["gpu"],
                    task="gpu-run: echo hi")
        self.plug()
        self.until(lambda: self.status("x") == "review_pending")

    def test_the_launcher_needs_no_client_config(self):
        done = subprocess.run([str(ROOT / "bin" / "fleet"), "gpu", "check"], env=self.gpu_env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout),
                         (0, "GPU ok: nvidia, Test Card (8188 MiB)\n"), done.stderr)

    def test_unplug_hands_the_running_task_back(self):
        proc, out = self.plug()
        pid = self.start_long_task()
        done = self.unplug()
        self.assertEqual((done.returncode, done.stdout), (0, "unplugged\n"), done.stderr)
        self.assertEqual(proc.wait(10), 0)
        task = self.store().get_task("long")
        self.assertEqual(task["status"], "queued")
        self.assertEqual([a["status"] for a in task["attempts"]], ["released"])
        self.until(lambda: _pid_stopped(pid), timeout=5)
        self.assertIn("task long is back in the queue", out.read_text())
        self.assertFalse(self.seen()["health"]["ok"])
        self.assertEqual(self.unplug().stdout, "not plugged in\n")
        self.assertEqual(list((self.user / ".fleet-gpu" / "tmp").iterdir()), [])
        self.assertEqual(list((self.user / ".fleet-gpu" / "work").iterdir()), [])
        attempts = list((self.user / ".fleet-gpu" / "attempts").iterdir())
        self.assertEqual(len(attempts), 1)
        self.assertFalse((attempts[0] / "checkpoint_meta.json").exists())

    def test_a_card_that_stops_working_takes_no_more_tasks(self):
        self.plug()
        fake_smi(self.bin, "nvidia-smi", "", 9)
        self.until(lambda: self.seen()["health"]["ok"] is False)
        self.submit("x", require_tags=["gpu"], task="gpu-run: true")
        time.sleep(1)
        self.assertEqual(self.status("x"), "queued")

    def test_rented_machine_saves_nothing(self):
        fake_smi(self.bin, "amd-smi", json.dumps(AMD))
        (self.bin / "nvidia-smi").unlink()
        self.submit("plain", require_tags=["gpu"], task="gpu-run: echo no")
        self.submit("ok", require_tags=["gpu", "rented"], task="gpu-run: env")
        proc, _ = self.plug(rented=True)
        self.until(lambda: self.status("ok") == "review_pending")
        self.assertEqual(self.status("plain"), "queued")
        self.assertNotIn(self.token, self.store().get_patch("ok").decode())
        for path in self.user.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.token.encode(), path.read_bytes(), path)
        proc.send_signal(signal.SIGHUP)  # what a closed ssh session sends
        self.assertEqual(proc.wait(30), 0)
        self.assertEqual([p.name for p in self.user.iterdir()], [".fleet-gpu.lock"])

    def test_refusals(self):
        base = ["plug", "--queue", self.url, "--project", "sandbox", "--repo", URL]
        token = ["--token-file", str(self.token_file)]

        def refused(args, why, stdin=""):
            done = subprocess.run(self.command(*args), env=self.gpu_env, input=stdin,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIn(why, done.stderr)
            self.assertNotIn(self.token, done.stdout + done.stderr)

        refused(base, "--token-file")
        refused(base + token + ["--rented"], "--token-file")
        refused(base[:-1] + ["https://user:pw@example.com/a/b"] + token, "no login")
        refused(base + ["--rented"], "refused this machine", stdin="wrong\n")
        self.gpu_env["GH_TOKEN"] = "x"
        refused(base + ["--rented"], "GH_TOKEN", stdin=self.token + "\n")
        fake_smi(self.bin, "nvidia-smi", "", 9)
        refused(base + token, "nvidia-smi failed")

    def test_the_queue_enforces_the_limits_of_a_rented_token(self):
        """The documented runner_policy holds whatever the machine claims."""
        store = type(self.store())(str(self.qhome / "queue.db"), runner_policy={
            "vm": {"opt_in_tags": ["gpu", "rented"], "roles": ["work"]}})
        self.submit("normal")
        self.submit("plain", require_tags=["gpu"])
        claims = {"tags": ["gpu", "rented"], "opt_in_tags": None, "roles": ["work", "review"]}
        self.assertIsNone(store.lease_work("vm", ["gpu"], **claims))
        self.assertIsNone(store.lease_review("vm", ["gpu"], **claims))
        self.submit("ok", require_tags=["gpu", "rented"])
        self.assertEqual(store.lease_work("vm", ["gpu"], **claims)["task_id"], "ok")


# Stands in for ssh to a Windows machine: "off" means it does not answer.
FAKE_SSH = r"""#!/usr/bin/env bash
cmd="${@: -1}"
cd "$FAKE_LAPTOP" || exit 255
# A job by hand counts while its mark is recent, or while its Linux still runs.
live() { [ -e by-hand ] && { [ -d linux ] || [ -n "$(find by-hand -mmin -10)" ]; }; }
[ -e off ] && { echo "ssh: connect to host laptop port 22: Operation timed out" >&2; exit 255; }
[ -e ssh-error ] && { cat ssh-error >&2; exit 255; }
case "$cmd" in
    "where /q nvidia-smi || exit 44 & nvidia-smi "*" || exit 45 & if exist .fleet-gpu-linux\\by-hand exit 46")
        [ -e no-smi ] && exit 44
        cmd="${cmd#*& }"; ${cmd%% ||*} || exit 45
        [ -e by-hand ] && exit 46
        exit 0 ;;
    'if exist "C:\Program Files\WSL\wsl.exe" (exit 0) else exit 1') [ -e base ] ;;
    'set "PATH=" & "C:\Program Files\WSL\wsl.exe" -d fleet-job --cd / -u root --exec '*' || if not errorlevel 0 exit 1')
        cmd="${cmd#*--exec }"; cmd="${cmd% || if*}"
        [ -d linux ] || exit 1
        case "$cmd" in
            "bash -s") cat > setup.sh ;;
            "tar -xf - -C /") tar -xf - -C linux ;;
            "bash /job/run.sh")
                sed "s#/job/#$PWD/linux/job/#g" linux/job/run.sh > linux/run.sh
                JOB="$PWD/linux/job" PATH="$FAKE_DOCKER:$PATH" bash linux/run.sh; code=$?
                [ -e off ] && exit 255
                exit $code ;;
            "tar -C /job/out -cf - .") tar -C linux/job/out -cf - .
                [ ! -e cut-off ] || exit "$(cat cut-off)" ;;
            *) exit 1 ;;
        esac ;;
    powershell*) script="$(echo "${cmd##* }" | base64 -d | tr -d '\000')"
        case "$script" in
            *import-in-place*) echo "$script" > prepare.ps1; [ -s base ] || exit 48
                mkdir linux; exit ;;
            *base.tgz*) mkdir linux; exit ;;
            *new.vhdx*) echo ready >> base; rm -rf linux; exit ;;
            # A job by hand marks the machine, unless the queue's Linux is running there.
            *Set-Content*by-hand*) [ -d linux ] && exit 46; [ -e stuck ] && exit 1
                touch by-hand; exit 0 ;;
        esac
        # The queue asks whether a job by hand runs (exit 46), a stop asks the same and
        # goes on to clear (exit 0), and the question alone answers 0 for live, 1 for not.
        if [[ "$script" == *'if ($live) { exit 46 }'* ]]; then
            live && exit 46
            rm -f by-hand
        elif [[ "$script" == *'if ($live) { exit 0 }'* ]]; then
            live && exit 0
            rm -f by-hand
            [[ "$script" == *'rd /s /q'* ]] || exit 1
        fi
        if [[ "$script" != *run.cmd* ]]; then
            rm -rf linux by-hand
            [ -e stuck ] && exit 1
            touch cleaned; rm -rf .fleet-gpu-run; mkdir .fleet-gpu-run; exit
        fi
        line="$(tr -d '\r' < .fleet-gpu-run/task.txt)"
        (cd .fleet-gpu-run/src && bash -c "$line"); code=$?
        [ -e off ] && exit 255
        exit $code ;;
    "mkdir .fleet-gpu-asked/"* | "rmdir .fleet-gpu-asked/"*) cd "$HOME"; exec $cmd ;;
    "tar -C .fleet-gpu-asked/"*" -xf -") [ -e no-upload ] && exit 1; cd "$HOME"; exec $cmd ;;
    "tar -C .fleet-gpu-asked/"*) cd "$HOME"; exec $cmd ;;  # the machine a job was sent from
    tar*) [ -e full ] && exit 1; exec $cmd ;;
    *) exit 1 ;;
esac
"""


# Stands in for docker in the job's Linux. "Containers" are plain processes in /work.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$JOB/docker.txt"
case "$1" in
    info | kill) ;;
    pull) [ "$3" != missing/image ] && echo "$3" ;;
    build) [ -f "${@: -2:1}" ] && echo built ;;
    create) printf '%s' "${@: -1}" > "$JOB/command" ;;
    start) cd "$JOB/work" && sh -c "$(cat "$JOB/command")"; echo $? > "$JOB/code" ;;
    inspect) [[ "$3" == *OOM* ]] && echo false || cat "$JOB/code" ;;
    cp) cp -R "$JOB${3#job:}" "$4" ;;
esac
"""


class SshTest(Machine):
    def setUp(self):
        super().setUp()
        docker = self.tmp / "docker"
        docker.mkdir()
        for name, text in (("docker", FAKE_DOCKER), ("dockerd", "#!/bin/sh\n"),
                           ("awk", "#!/bin/sh\necho 16000000\n"),
                           ("timeout", '#!/bin/sh\nshift 2\nexec "$@"\n')):
            (docker / name).write_text(text)
            (docker / name).chmod(0o755)
        self.gpu_env["FAKE_DOCKER"] = str(docker)
        self.laptop = self.tmp / "laptop"
        self.laptop.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(0o755)
        self.gpu_env["FAKE_LAPTOP"] = str(self.laptop)

    def test_runs_there_and_a_lost_machine_gives_the_task_back(self):
        self.submit("x", require_tags=["gpu", "nvidia"], paths="gpu-result.txt",
                    task="gpu-run: pwd; cat README.md; exit 4")
        self.plug("--ssh", "me@laptop")
        self.until(lambda: self.status("x") == "review_pending")
        patch = self.store().get_patch("x").decode()
        for text in (".fleet-gpu-run/src", "+sandbox", "+exit code: 4", "+gpu: Test Card"):
            self.assertIn(text, patch)
        off = self.laptop / "off"
        self.submit("y", require_tags=["gpu"], task='gpu-run: touch "%s"' % off)
        self.until(lambda: [a["status"] for a in self.store().get_task("y")["attempts"]]
                   == ["released"])
        time.sleep(1)  # still off: the task waits and nobody takes it
        self.assertEqual(self.status("y"), "queued")
        self.assertEqual(len(self.store().get_task("y")["attempts"]), 1)

    def test_waits_until_the_machine_is_on(self):
        off = self.laptop / "off"
        off.touch()
        args = ["plug", "--queue", self.url, "--project", "sandbox", "--repo", URL, "--idle",
                "0.2", "--token-file", str(self.token_file), "--ssh", "me@laptop"]
        out = self.tmp / "wait.out"
        with out.open("w") as handle:
            proc = subprocess.Popen(self.command(*args), env=self.gpu_env, stdout=handle,
                                    stderr=handle, stdin=subprocess.DEVNULL)
        self.addCleanup(self.reap, proc)
        self.until(lambda: "the GPU machine is off; trying again" in out.read_text())
        # Each new problem is named once, and fixing it is enough to go on.
        refused = self.laptop / "ssh-error"
        refused.write_text("me@laptop: Permission denied (publickey).\n")
        off.unlink()
        self.until(lambda: "refused this ssh key" in out.read_text())
        time.sleep(1)
        self.assertEqual(out.read_text().count("refused this ssh key"), 1)
        refused.unlink()
        self.until(lambda: "plugged in" in out.read_text())

    def test_unplug_while_waiting_for_the_machine(self):
        (self.laptop / "off").touch()
        out = self.tmp / "wait.out"
        with out.open("w") as handle:
            proc = subprocess.Popen(
                self.command("plug", "--queue", self.url, "--project", "sandbox", "--repo", URL,
                             "--token-file", str(self.token_file), "--ssh", "me@laptop"),
                env=self.gpu_env, stdout=handle, stderr=handle, stdin=subprocess.DEVNULL)
        self.addCleanup(self.reap, proc)
        self.until(lambda: "trying again" in out.read_text())
        self.assertEqual(self.unplug().stdout, "unplugged\n")
        self.assertEqual(proc.wait(10), 0)

    def test_the_task_is_kept_until_the_command_there_has_stopped(self):
        for problem in ("off", "stuck"):  # no answer, or the command would not stop
            with self.subTest(problem=problem):
                proc, out = self.plug("--ssh", "me@laptop")
                pidfile = self.tmp / "command.pid"
                pidfile.unlink(missing_ok=True)
                self.submit(problem, require_tags=["gpu", "windows"],
                            task='gpu-run: echo $$ > "%s"; exec sleep 60' % pidfile)
                self.until(pidfile.exists)
                (self.laptop / problem).touch()
                proc.send_signal(signal.SIGTERM)
                self.until(lambda: "keeping its task" in out.read_text())

                def expires():
                    return self.store().get_task(problem)["attempts"][0]["lease_expires"]
                before = expires()
                self.until(lambda: expires() > before)  # the lease is kept alive
                self.assertIsNone(proc.poll())
                self.assertEqual(self.status(problem), "running")
                (self.laptop / problem).unlink()
                self.assertEqual(proc.wait(30), 0)
                task = self.store().get_task(problem)
                self.assertEqual([a["status"] for a in task["attempts"]], ["released"])
                self.store().cancel(problem)

    def test_unplug_stops_the_command_there(self):
        self.plug("--ssh", "me@laptop")
        self.start_long_task()
        (self.laptop / "cleaned").unlink()
        self.assertEqual(self.unplug().returncode, 0)
        self.assertTrue((self.laptop / "cleaned").exists())
        self.assertEqual(self.status("long"), "queued")

    def test_every_failure_says_what_is_wrong(self):
        """Only a machine that does not answer is called off."""
        def reason():
            with self.assertRaises(fleet_gpu.GpuError) as caught:
                fleet_gpu.detect("me@laptop")
            return str(caught.exception)

        error = self.laptop / "ssh-error"
        with mock.patch.dict(os.environ, self.gpu_env):
            for stderr, why in (
                    ("ssh: connect to host laptop port 22: Connection timed out", "is off"),
                    ("Connection timed out during banner exchange", "is off"),
                    ("ssh: connect to host laptop port 22: No route to host", "is off"),
                    ("Timeout, server laptop not responding.", "is off"),
                    ("me@laptop: Permission denied (publickey).", "refused this ssh key"),
                    ("No ED25519 host key is known for laptop and you have requested strict "
                     "checking.\nHost key verification failed.", "host key is not known"),
                    ("@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\n"
                     "Host key verification failed.", "host key has changed"),
                    ("ssh: Could not resolve hostname laptop: Name or service not known",
                     "cannot find a machine with that name"),
                    ("ssh: connect to host laptop port 22: Connection refused",
                     "ssh server is not running"),
                    ("some notice\nsomething new\n", "failed: something new"),
                    ("", "it gave no reason")):
                with self.subTest(stderr=stderr):
                    error.write_text(stderr + "\n")
                    self.assertIn(why, reason())
                    self.assertEqual("is off" in reason(), why == "is off")
            error.unlink()
            fake_smi(self.bin, "nvidia-smi", "NVIDIA-SMI has failed because it couldn't "
                     "communicate with the NVIDIA driver.\n", 255)  # ssh's own code too
            self.assertRegex(reason(), "machine is on, .* driver does not work: NVIDIA-SMI has")
            fake_smi(self.bin, "nvidia-smi", "")
            self.assertIn("found no card", reason())
            (self.laptop / "no-smi").touch()
            self.assertIn("is on, but has no nvidia-smi", reason())
            with mock.patch.object(fleet_gpu, "SMI_TIMEOUT", 0.2):
                (self.laptop / "no-smi").unlink()
                (self.bin / "nvidia-smi").write_text("#!/bin/sh\nexec sleep 5\n")
                self.assertIn("nvidia-smi does not finish", reason())

    def test_a_job_started_by_hand_keeps_the_queue_waiting(self):
        """Its mark is fresh and its Linux runs there: this is a job, not a leftover."""
        self.with_linux()
        (self.laptop / "linux").mkdir()
        (self.laptop / "by-hand").touch()
        with mock.patch.dict(os.environ, self.gpu_env):
            with self.assertRaisesRegex(fleet_gpu.GpuError, "busy with a job started by hand"):
                fleet_gpu.detect("me@laptop")
            self.assertTrue(linux.by_hand_live("me@laptop"))
        self.assertTrue((self.laptop / "by-hand").exists())

    def test_a_mark_left_by_a_dropped_ssh_session_is_cleared(self):
        """Its Linux is gone and the mark is old: nothing runs there, so the mark goes."""
        self.with_linux()
        mark = self.laptop / "by-hand"
        mark.touch()
        old = time.time() - 3600
        os.utime(mark, (old, old))
        with mock.patch.dict(os.environ, self.gpu_env):
            self.assertFalse(linux.by_hand_live("me@laptop"))
        self.assertFalse(mark.exists())

    def test_a_stale_mark_does_not_hide_the_cards(self):
        """nvidia-smi answered before the mark was seen, so the queue gets that answer:
        the mark is cleared and the cards are told, without a second nvidia-smi."""
        self.with_linux()
        mark = self.laptop / "by-hand"
        mark.touch()
        old = time.time() - 3600
        os.utime(mark, (old, old))
        runs = self.tmp / "smi-runs.txt"
        (self.bin / "nvidia-smi").write_text(
            '#!/bin/sh\necho run >> "%s"\ncat "%s"\n' % (runs, self.bin / "nvidia-smi.out"))
        with mock.patch.dict(os.environ, self.gpu_env):
            self.assertEqual(fleet_gpu.detect("me@laptop"), ("nvidia", [("Test Card", 8188)]))
        # The mark went, and nvidia-smi ran once: detect met the mark itself.
        self.assertFalse(mark.exists())
        self.assertEqual(runs.read_text().split(), ["run"])

    def test_a_mark_that_could_not_be_checked_is_not_called_free(self):
        """Only a plain 1 says that nothing is marked: a lost machine, a lock that could
        not be had (46, as busy) or a script that failed leave the machine unknown."""
        for code in (linux.BUSY, linux.LOST, 2):
            with self.subTest(code=code), mock.patch.object(linux, "powershell", return_value=code):
                self.assertIsNone(linux.by_hand_live("me@laptop"))
        with mock.patch.object(linux, "powershell", return_value=0):
            self.assertTrue(linux.by_hand_live("me@laptop"))
        with mock.patch.object(linux, "powershell", return_value=1):
            self.assertFalse(linux.by_hand_live("me@laptop"))

    def test_a_machine_lost_while_the_mark_is_checked_is_no_job(self):
        (self.laptop / "off").touch()
        with mock.patch.dict(os.environ, self.gpu_env):
            self.assertIsNone(linux.by_hand_live("me@laptop"))

    def test_losing_the_machine_while_the_mark_is_checked_is_said(self):
        self.with_linux()
        (self.laptop / "by-hand").touch()
        with mock.patch.dict(os.environ, self.gpu_env), \
                mock.patch.object(linux, "by_hand_live", return_value=None), \
                self.assertRaisesRegex(fleet_gpu.GpuError, "could not be asked whether a job"):
            fleet_gpu.detect("me@laptop")

    def test_links_become_files_that_windows_can_create(self):
        """A user who is no administrator cannot make links there: the copy failed."""
        (self.repo / "folder").mkdir()
        (self.repo / "folder" / "real.txt").write_text("real\n")
        (self.repo / "link.txt").symlink_to("folder/real.txt")
        (self.repo / "linked").symlink_to("folder")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "links")
        self.plug("--ssh", "me@laptop")
        self.submit("x", base=git(self.repo, "rev-parse", "HEAD").strip(), require_tags=["gpu"],
                    task="gpu-run: find . -type l | wc -l; cat link.txt; echo; cat linked; echo; cat folder/real.txt")
        self.until(lambda: self.status("x") == "review_pending")
        self.assertRegex(self.store().get_patch("x").decode(),
                         r"\+ *0\n\+folder/real\.txt\n\+folder\n\+real\n")

    def test_a_copy_that_fails_is_a_result_and_not_a_loop(self):
        (self.laptop / "full").touch()
        self.submit("x", require_tags=["gpu"], paths="gpu-result.txt", task="gpu-run: echo hi")
        self.plug("--ssh", "me@laptop")
        self.until(lambda: self.status("x") == "review_pending")
        self.assertIn("could not copy the files", self.store().get_patch("x").decode())

    def test_exit_codes_ssh_cannot_carry_are_changed(self):
        text = fleet_gpu._run_cmd()
        for code in ("255", "75"):
            self.assertIn("if %%low%%==%s set rc=1" % code, text)


    # -- container jobs --

    def with_linux(self):
        """The laptop has WSL. An empty base means that its Linux is not set up yet."""
        (self.laptop / "base").touch()

    def docker_calls(self):
        """Keeps what docker was told, since the job's Linux is deleted."""
        kept = self.tmp / "docker.txt"
        text = Path(self.gpu_env["FAKE_DOCKER"], "docker")
        text.write_text(text.read_text().replace('"$JOB/docker.txt"', '"%s"' % kept))
        return lambda: kept.read_text().splitlines()

    def job(self, *extra, out="out"):
        return subprocess.run(
            self.command("job", "--ssh", "me@laptop", "--out", str(self.tmp / out), *extra),
            env=self.gpu_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_a_container_task_brings_back_its_result_and_files(self):
        self.with_linux()
        calls = self.docker_calls()
        self.plug("--ssh", "me@laptop")
        self.assertIn("linux-container", self.seen()["tags"])
        for name in ("x", "y"):
            self.submit(name, require_tags=["gpu", "nvidia", "linux-container"],
                        paths="gpu-result.txt gpu-files",
                        # its code comes from here: nothing could be had from example.com
                        task="gpu-image: acme/tool:1\n"
                             "gpu-files: out/a.txt, gone.txt\ngpu-mode: lowkey\n"
                             "gpu-run: mkdir out; echo %s > out/a.txt; echo hello; cat README.md; exit 4" % name)
            self.until(lambda: self.status(name) == "review_pending")
            patch = self.store().get_patch(name).decode()
            for text in ("+gpu-image: acme/tool:1", "+hello", "+sandbox", "+exit code: 4", "+" + name,
                         "b/gpu-files/out/a.txt", "b/gpu-files/log.txt", "+fleet: no such file: gone.txt"):
                self.assertIn(text, patch)
            self.assertFalse((self.laptop / "linux").exists())  # nothing stays behind
        self.assertEqual((self.laptop / "base").read_text(), "ready\n")  # set up only once
        self.assertIn("0.25", (self.laptop / "prepare.ps1").read_text())
        created = [line for line in calls() if line.startswith("create")]
        self.assertEqual(len(created), 2)
        for line in created:
            self.assertIn("--security-opt no-new-privileges", line)
            self.assertNotIn("--privileged", line)
            self.assertNotIn("gpu-driver", line)

    def test_a_laptop_lost_during_a_container_task_gives_it_back(self):
        self.with_linux()
        (self.laptop / "base").write_text("ready\n")
        self.plug("--ssh", "me@laptop")
        self.submit("x", require_tags=["gpu", "linux-container"],
                    task='gpu-image: a\ngpu-repo: \ngpu-commit: \ngpu-run: touch "%s"'
                         % (self.laptop / "off"))
        self.until(lambda: [a["status"] for a in self.store().get_task("x")["attempts"]]
                   == ["released"])

    def test_a_laptop_without_wsl_gets_no_container_tasks(self):
        self.plug("--ssh", "me@laptop")
        self.assertNotIn("linux-container", self.seen()["tags"])

    def allow(self, code, answer, *extra):
        """What a person pastes and types."""
        args = types.SimpleNamespace(ssh="me@laptop", code=code, asked_on=None)
        vars(args).update(extra)
        with mock.patch.dict(os.environ, self.gpu_env), contextlib.redirect_stdout(io.StringIO()) as shown:
            before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
            try:
                return fleet_gpu.cmd_allow(args, lambda _: answer), shown.getvalue()
            finally:
                for sig, handler in before.items():
                    signal.signal(sig, handler)

    def test_a_privileged_job_runs_only_when_a_person_starts_it(self):
        self.with_linux()
        calls = self.docker_calls()
        args = ("--image", "a", "--run", "echo ran; echo x > r; exit 3", "--file", "r", "--privileged")
        asked = self.job(*args)
        self.assertEqual(asked.returncode, 1)
        code = re.search(r"bin/fleet gpu allow --ssh me@laptop ([0-9a-f]{12})\n", asked.stderr)[1]
        no_person = subprocess.run(self.command("allow", "--ssh", "me@laptop", code), text=True,
                                   env=self.gpu_env, capture_output=True, input="yes\n")
        self.assertIn("only a person at a terminal", no_person.stderr)
        with self.assertRaisesRegex(fleet_gpu.GpuError, "not started"):
            self.allow(code, "y")
        with self.assertRaisesRegex(fleet_gpu.GpuError, "no job with that code"):
            self.allow("0" * 12, "yes")
        self.assertEqual(self.job(*args).returncode, 1)
        self.assertFalse((self.tmp / "docker.txt").exists())
        self.assertIn("echo ran", self.allow(code, "yes")[1])
        self.assertIn("--privileged", [c for c in calls() if c.startswith("create")][0])
        with self.assertRaisesRegex(fleet_gpu.GpuError, "ran already"):
            self.allow(code, "yes")
        done = self.job(*args)  # the same job again gets the result, and does not run again
        self.assertEqual((done.returncode, "ran\n" in done.stdout), (3, True), done.stderr)
        self.assertEqual((self.tmp / "out/files/r").read_text(), "x\n")
        self.assertEqual(len([c for c in calls() if c.startswith("create")]), 1)
        self.assertEqual(self.job(*args, out="again").returncode, 1)  # the yes was for one run

    def test_a_task_asks_for_a_privileged_job_and_gets_its_result(self):
        self.with_linux()
        self.docker_calls()
        self.plug("--ssh", "me@laptop", "--allow-with", "fleet gpu allow --ssh me@laptop --from box")

        def submit(name):
            self.submit(name, require_tags=["gpu", "linux-container"], paths="gpu-result.txt gpu-files",
                        task="gpu-image: a\ngpu-privileged: yes\ngpu-files: r\n"
                             "gpu-run: cat README.md > r; echo ran; exit 3")
            self.until(lambda: self.status(name) == "review_pending")
            return self.store().get_patch(name).decode()
        code = re.search(r"\+    fleet gpu allow --ssh me@laptop --from box ([0-9a-f]{12})\n",
                         submit("first"))[1]
        self.assertFalse((self.tmp / "docker.txt").exists())
        folder = self.user / ".fleet-gpu-asked" / code
        job = (folder / "job.json").read_text()
        (folder / "job.json").write_text(job.replace("echo ran", "echo other"))
        with self.assertRaisesRegex(fleet_gpu.GpuError, "not the one with this code"):
            self.allow(code, "yes", ("asked_on", "box"))
        (folder / "job.json").write_text(job)
        self.allow(code, "yes", ("asked_on", "box"))
        patch = submit("second")
        for text in ("+ran", "+exit code: 3", "b/gpu-files/r", "+sandbox"):
            self.assertIn(text, patch)
        self.assertFalse(folder.exists())

    def asked(self, run):
        """A privileged job that waits for a person: its code."""
        self.with_linux()
        said = self.job("--image", "a", "--run", run, "--privileged").stderr
        return re.search(r"--ssh me@laptop ([0-9a-f]{12})\n", said)[1]

    def test_one_yes_never_runs_a_job_twice(self):
        calls = self.docker_calls()
        code = self.asked("echo ran")

        class Slow(str):  # a second terminal is done before this one gets its yes
            def strip(slow):
                self.allow(code, "yes")
                return "yes"
        with self.assertRaisesRegex(fleet_gpu.GpuError, "started already"):
            self.allow(code, Slow())
        self.assertEqual(len([c for c in calls() if c.startswith("create")]), 1)

    def test_a_result_that_cannot_be_sent_does_not_run_the_job_again(self):
        calls = self.docker_calls()
        code = self.asked("echo ran")
        (self.laptop / "no-upload").touch()
        with self.assertRaisesRegex(fleet_gpu.GpuError, "Send it with: scp -r (.*)/") as sent:
            self.allow(code, "yes", ("asked_on", "box"))
        kept = Path(re.search(r"scp -r (\S+)/\*", str(sent.exception))[1])
        self.addCleanup(shutil.rmtree, kept)
        self.assertEqual((kept / "exit-code").read_text(), "0\n")
        (self.laptop / "no-upload").unlink()
        with self.assertRaisesRegex(fleet_gpu.GpuError, "started already"):
            self.allow(code, "yes", ("asked_on", "box"))
        self.assertEqual(len([c for c in calls() if c.startswith("create")]), 1)

    def test_a_cut_off_privileged_run_can_start_again(self):
        self.docker_calls()
        code = self.asked("echo ran")
        (self.laptop / "off").touch()
        with self.assertRaises(fleet_gpu.GpuError):
            self.allow(code, "yes")
        (self.laptop / "off").unlink()
        self.assertIn("echo ran", self.allow(code, "yes")[1])

    def run_linux(self, by_hand=False, **spec):
        """linux.run() in this process: (exit code, what it said)."""
        spec = linux.make_spec(**{"run": "echo hi > a", "image": "a", "files": ["a"], **spec})
        out = self.tmp / "direct.txt"
        with mock.patch.dict(os.environ, self.gpu_env), out.open("w") as log:
            with contextlib.redirect_stdout(log):
                code = linux.run("me@laptop", spec, self.tmp / "direct", 60, 9999, by_hand)
        return code, out.read_text()

    def test_a_queued_job_never_stops_one_started_by_hand(self):
        self.with_linux()
        self.docker_calls()
        (self.laptop / "by-hand").touch()  # it came after the queue's last look
        (self.laptop / "linux").mkdir()
        self.assertEqual(self.run_linux()[0], fleet_gpu.LOST)
        self.assertTrue((self.laptop / "linux").exists() and (self.laptop / "by-hand").exists())

    def test_giving_a_task_back_never_stops_a_job_started_by_hand(self):
        linux_there, by_hand = self.laptop / "linux", self.laptop / "by-hand"
        start = "mkdir '%s'; touch '%s'; exit %%d" % (linux_there, by_hand)
        self.plug("--ssh", "me@laptop")
        for name, task, status in (("over", start % 0, "review_pending"),  # it came in between
                                   ("busy", start % 75, "released")):
            with self.subTest(name):
                self.submit(name, require_tags=["gpu"], paths="gpu-result.txt", task="gpu-run: " + task)
                self.until(lambda: status in [self.status(name)] + [
                    a["status"] for a in self.store().get_task(name)["attempts"]])
                self.assertTrue(linux_there.exists() and by_hand.exists())
                linux_there.rmdir()
                by_hand.unlink()

    def test_files_that_did_not_all_arrive_are_no_success(self):
        self.with_linux()
        self.docker_calls()
        (self.laptop / "cut-off").write_text("3")
        code, said = self.run_linux()
        self.assertEqual((code, "could not get all files back (exit 3)" in said), (1, True))
        (self.laptop / "cut-off").write_text("255")
        self.assertEqual(self.run_linux()[0], fleet_gpu.LOST)

    def test_a_cleanup_that_fails_is_said_and_is_no_lost_connection(self):
        self.with_linux()
        self.docker_calls()
        code, said = self.run_linux(run="echo hi > a; touch '%s'" % (self.laptop / "stuck"))
        self.assertEqual((code, "could not be deleted" in said), (0, True))
        code, said = self.run_linux()
        self.assertEqual((code, "could not clean up after the last job" in said), (1, True))

    def test_without_allow_with_a_task_gets_no_privileged_container(self):
        self.with_linux()
        self.plug("--ssh", "me@laptop")
        self.submit("x", require_tags=["gpu"], task="gpu-image: a\ngpu-privileged: yes\ngpu-run: id")
        self.until(lambda: self.status("x") == "review_pending")
        self.assertIn("privileged jobs are off here", self.store().get_patch("x").decode())

    def test_a_commit_that_is_on_no_server_is_sent(self):
        self.with_linux()
        local = self.tmp / "local"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(local)], check=True)
        git(local, "remote", "set-url", "origin", URL)
        git(local, "config", "user.name", "t")
        git(local, "config", "user.email", "t@example.com")
        (local / "new.txt").write_text("only here\n")
        git(local, "add", "-A")
        git(local, "commit", "-qm", "new")
        (local / "new.txt").write_text("not committed\n")
        done = self.job("--image", "a", "--repo", str(local), "--run",
                        "cat new.txt; git remote get-url origin; git rev-list --count HEAD")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("only here\n%s\n1\n" % URL, done.stdout)
        self.assertIn("uncommitted changes", done.stderr)
        gone = self.job("--image", "a", "--repo", str(local), "--commit", "nope", "--run", "true",
                        out="gone")
        self.assertIn("no such commit", gone.stderr)

    def test_one_connection_serves_every_project(self):
        allowed = self.tmp / "allowed.json"
        allowed.write_text(json.dumps({"prefixes": ["https://example.com/acme/"]}))
        store = self.store()
        store.register_project("first", "https://example.com/acme/first")
        store.register_project("foreign", "https://example.org/other/foreign")
        self.plug("--ssh", "me@laptop", "--all-projects", "--allowed-remotes", str(allowed))

        def runs(project):
            self.submit("t-" + project, project=project, require_tags=["gpu"], task="gpu-run: echo hi")
            self.until(lambda: self.status("t-" + project) == "review_pending")
        runs("sandbox")  # the one given by hand
        runs("first")
        off = self.laptop / "off"
        off.touch()
        clones = self.user / ".fleet-gpu" / "clones"
        store.delete_project("first")  # both also work while the laptop is off
        store.register_project("late", "https://example.com/acme/late")
        self.until(lambda: not (clones / "first").exists() and (clones / "late").exists())
        self.until(lambda: store.list_project_deletions()[0]["machines"]["vm"]["status"] == "done")
        self.submit("t-late", project="late", require_tags=["gpu"], task="gpu-run: echo hi")
        time.sleep(0.5)
        self.assertEqual(self.status("t-late"), "queued")
        off.unlink()  # the icon goes on
        self.until(lambda: self.status("t-late") == "review_pending")
        self.assertEqual(set(self.seen()["projects"]), {"sandbox", "late"})

    def test_a_job_by_hand(self):
        self.with_linux()
        done = self.job("--image", "a", "--file", "r.bin", "--run",
                        "printf 'a\\000b' > r.bin; test -e ../../../by-hand && echo marked; exit 3")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual((self.tmp / "out/files/r.bin").read_bytes(), b"a\0b")
        self.assertIn("marked", (self.tmp / "out/log.txt").read_text())
        self.assertFalse((self.laptop / "linux").exists() or (self.laptop / "by-hand").exists())
        self.assertIn("is not empty", self.job("--image", "a", "--run", "true").stderr)
        (self.laptop / "linux").mkdir()  # the queue's job is running there
        busy = self.job("--image", "a", "--run", "true", out="busy")
        self.assertIn("busy with another job", busy.stderr)
        self.assertTrue((self.laptop / "linux").exists())
        (self.laptop / "by-hand").touch()  # and the queue waits for a job by hand
        with mock.patch.dict(os.environ, self.gpu_env), \
                self.assertRaisesRegex(fleet_gpu.GpuError, "started by hand"):
            fleet_gpu.detect("me@laptop")

    def test_an_image_that_cannot_be_had_is_a_result(self):
        self.with_linux()
        done = self.job("--image", "missing/image", "--run", "true")
        self.assertEqual(done.returncode, 1)
        self.assertIn("could not pull the image", done.stdout)


class ContainerJobTest(unittest.TestCase):
    SHA = "a" * 40

    def test_a_task_names_its_job(self):
        self.assertIsNone(linux.parse_task("gpu-run: dir\ngpu-files: x"))
        spec = linux.parse_task("Task: gpu-dockerfile: docker/Dockerfile\ngpu-files: a.txt, out\n"
                                "gpu-mode: all in\ngpu-run: make test\ngpu-run: other", URL, self.SHA)
        self.assertEqual(spec, {
            "run": "make test", "image": "", "dockerfile": "docker/Dockerfile", "repo": URL,
            "commit": self.SHA, "files": ["a.txt", "out"], "mode": "all-in", "privileged": False,
            "sent": True})
        other = linux.parse_task("gpu-image: a\ngpu-repo: https://example.com/b/c\n"
                                 "gpu-commit: %s\ngpu-run: x" % ("b" * 40), URL, self.SHA)
        self.assertEqual((other["repo"], other["commit"], other["sent"]),
                         ("https://example.com/b/c", "b" * 40, False))
        with self.assertRaises(linux.GpuError):  # never another repo at this task's commit
            linux.parse_task("gpu-image: a\ngpu-repo: https://example.com/b/c\ngpu-run: x",
                             URL, self.SHA)

    def test_bad_jobs_are_refused(self):
        good = {"run": "x", "dockerfile": "Dockerfile", "repo": URL, "commit": self.SHA}
        linux.make_spec(**good)
        for bad in ({"run": ""}, {"image": "a"}, {"dockerfile": ""}, {"dockerfile": "../x"},
                    {"dockerfile": "/x"}, {"dockerfile": "--x"}, {"commit": "main"}, {"commit": ""},
                    {"repo": "http://example.com/a"}, {"repo": "https://me:pw@example.com/a"},
                    {"repo": "--upload-pack=x"}, {"files": ["../x"]}, {"files": ["-x"]},
                    {"files": ["a\nb"]}, {"mode": "fast"},
                    {"dockerfile": "", "image": "--privileged"}):
            with self.subTest(bad=bad), self.assertRaises(linux.GpuError):
                linux.make_spec(**{**good, **bad})

    def test_unpack_takes_only_plain_files_inside_the_folder(self):
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w") as tar:
            for name, kind, size in (("./ok/a", tarfile.REGTYPE, 3), ("../out", tarfile.REGTYPE, 3),
                                     ("/abs", tarfile.REGTYPE, 3), ("link", tarfile.SYMTYPE, 0),
                                     ("big", tarfile.REGTYPE, 9), ("b", tarfile.REGTYPE, 3)):
                entry = tarfile.TarInfo(name)
                entry.type, entry.size, entry.linkname = kind, size, "/etc/passwd"
                tar.addfile(entry, io.BytesIO(b"x" * size))
        packed.seek(0)
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as said:
            linux.unpack(packed, Path(tmp, "files"), 6)
            found = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*") if p.is_file())
        self.assertEqual(found, ["files/b", "files/ok/a"])
        self.assertEqual(said.getvalue().count("left out"), 4)

    def test_what_the_job_says_cannot_leave_its_quotes(self):
        spec = linux.make_spec("echo 'a' \"$(touch bad)\"; exit", image="a")
        packed = io.BytesIO()
        linux._payload(spec, 5, packed)
        with tarfile.open(fileobj=packed) as tar:
            env = tar.extractfile("job/env").read().decode()
        shown = subprocess.run(["bash", "-c", env + 'printf %s "$JOB_RUN"'],
                               capture_output=True, text=True).stdout
        self.assertEqual(shown, spec["run"])

    def test_every_script_fits_into_one_windows_command(self):
        # cmd.exe takes 8191 characters. The filled-in values make them only a little longer.
        for script in (linux.LOCK + linux.NOT_BY_HAND + fleet_gpu._STOP, linux.KEEP_BY_HAND + fleet_gpu._STOP,
                       linux._CLAIM, linux._CLAIM_BY_HAND, linux._PREPARE, linux._BASE, linux._KEEP_BASE):
            self.assertLess(len(linux.encoded(script)), 7000)

    def test_a_wsl_that_will_not_import_is_no_lost_connection(self):
        """wsl.exe fails with a negative code, which ssh turns into 255 - the code for a dropped
        connection. A machine that cannot have a Linux at all (virtualization off in the BIOS,
        a pending reboot) then looks lost, and gpu_run.sh queues the task again for ever."""
        for name in ("_PREPARE", "_BASE"):
            script = getattr(linux, name)
            with self.subTest(script=name):
                self.assertIn("--import", script)
                self.assertNotRegex(script, r"exit \$LASTEXITCODE")
                self.assertTrue(script.endswith("if ($LASTEXITCODE) { exit 1 }\nexit 0\n"))

    def test_linux_gets_no_windows_drives(self):
        self.assertIn("hostFileSystemAccess=false", linux._PREPARE)
        self.assertIn("Set-Content .wslconfig -Encoding ascii -ErrorAction Stop", linux._PREPARE)

    def test_a_job_by_hand_counts_only_while_it_is_alive(self):
        """A mark left by a dropped ssh session is no job: it must not block the queue."""
        for script in (linux.NOT_BY_HAND, linux.KEEP_BY_HAND):
            with self.subTest(script=script[:30]):
                # fleet_gpu.py sends these without _HEAD, so each sets what it uses.
                self.assertIn("$wsl = '%s'" % linux.WSL, script)
                self.assertIn('.fleet-gpu-linux\\by-hand', script)
                self.assertIn("(Get-Item $hand).LastWriteTime -gt (Get-Date).AddMinutes(-10)", script)
                self.assertIn("-l --running -q 2>$null) -contains 'fleet-job'", script)
                self.assertIn("if (-not $live) { Remove-Item $hand", script)
        self.assertIn("if ($live) { exit %d }" % linux.BUSY, linux.NOT_BY_HAND)
        self.assertIn("if ($live) { exit 0 }", linux.KEEP_BY_HAND)


class InstallerTest(unittest.TestCase):
    def test_window_lock_is_held_by_a_user_who_may_write(self):
        """Windows does not honour an exclusive lock of a user with read rights only:
        "on" then saw no open window and turned everything off again."""
        text = (Path(__file__).parent / "deploy" / "windows-gpu" / "install.ps1").read_text(encoding="utf-8")
        self.assertRegex(text, r'icacls "\$dir\\window\.lock".*"\*\$\{me\}:M"')
        self.assertIn("""$lock = [IO.File]::Open("$PSScriptRoot\\window.lock", 'Open', 'ReadWrite', 'None')""",
                      text)

    def test_a_wsl_that_was_there_before_is_not_taken_over(self):
        """The mark that lets -Remove take WSL away was also set for a WSL of someone else."""
        text = (Path(__file__).parent / "deploy" / "windows-gpu" / "install.ps1").read_text(encoding="utf-8")
        self.assertRegex(text, r"""(?s)wslservice\.exe"\) -and -not \(Test-Path "\$dir\\linux\.txt"\)\)\) \{\s+throw""")
        self.assertEqual(text.count("""Set-Content "$dir\\linux.txt\""""), 1)
        self.assertRegex(text, r"""Set-Content "\$dir\\linux\.txt" .*\n\s+\$code = \(Start-Process msiexec\.exe "/i """)

    def test_removing_linux_takes_its_network_away(self):
        """WSL's uninstaller left its virtual switch and network adapter on the machine."""
        text = (Path(__file__).parent / "deploy" / "windows-gpu" / "install.ps1").read_text(encoding="utf-8")
        removal = text.split("function Remove-Linux {")[1].split("\n}\n")[0]
        self.assertRegex(removal, r"Get-HnsNetwork .*Name -like 'WSL\*' \| Remove-HnsNetwork")

    def test_removing_linux_survives_folders_that_are_not_there(self):
        """Without a container job yet there is neither .fleet-gpu-linux nor .wslconfig.
        rd and del then write to stderr, which under $ErrorActionPreference = 'Stop' would
        end Remove-Linux before linux.txt goes: -Remove Linux and -Remove All break."""
        text = (Path(__file__).parent / "deploy" / "windows-gpu" / "install.ps1").read_text(encoding="utf-8")
        removal = text.split("function Remove-Linux {")[1].split("\n}\n")[0]
        self.assertNotIn("2>$null", removal)  # a PowerShell redirect here would end it
        self.assertRegex(removal, r'if \(Test-Path \$linuxDir\) \{ cmd /c "rd /s /q .* 2>nul" \}')
        self.assertRegex(removal, r'if \(Test-Path \$wslCfg\) \{ cmd /c "del /q .* 2>nul" \}')
        # rd takes a link away without following it: that user could have made one.
        self.assertIn(r'"$env:SystemDrive\Users\$user\.fleet-gpu-linux"', removal)
        self.assertRegex(removal, r"Remove-Item \"\$dir\\linux\.txt\"")


class RunnerTest(unittest.TestCase):
    def runner(self, **values):
        machine = object.__new__(fleet_gpu.GpuRunner)
        vars(machine).update(host="h", idle=0, sleep=None, base_tags=["gpu"], tags=["gpu"], **values)
        return machine

    def test_linux_that_comes_or_goes_unnoticed_is_found(self):
        now, answers = [0], iter([None, True, False])
        machine = self.runner(clock=lambda: now[0])
        seen = []
        with mock.patch.object(fleet_gpu, "wait_for", lambda *_: ("nvidia", [("Card", 1)])), \
                mock.patch.object(fleet_gpu, "_has_linux", lambda _: next(answers)), \
                mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()):
            for now[0] in (0, 1, 2, 70):  # no answer, asked again, not yet, a minute later
                machine.connect()
                seen.append("linux-container" in machine.tags)
        self.assertEqual(seen, [False, True, True, False])

    def test_clones_are_fetched_only_from_where_they_may_come(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, url in (("clones/ok", "https://example.com/a/ok"),
                              ("clones/old", "https://example.org/b/old"),
                              ("by-hand", "https://example.org/b/by-hand")):
                subprocess.run(["git", "init", "-q", tmp + "/" + name], check=True)
                git(tmp + "/" + name, "remote", "add", "origin", url)
            fetched = []
            machine = self.runner(allowed_remotes=["https://example.com/a/"], clone_dir=tmp + "/clones",
                                  fetch_fn=lambda repo: fetched.append(os.path.basename(repo)))
            for name in ("clones/ok", "clones/old", "by-hand"):
                machine._maybe_fetch_origin(tmp + "/" + name)
        self.assertEqual(fetched, ["ok", "by-hand"])

    def test_report_result_forwards_prior_tree_id(self):
        machine = self.runner(release_attempt=mock.Mock(return_value=True))
        machine.host = None
        machine.sleep = mock.Mock()
        lease = {"task_id": "t1"}
        with mock.patch.object(runner.Runner, "_report_result", return_value=0) as super_report:
            rc = machine._report_result(
                lease, "worker_0123456789ab", "/tmp/wt", "a" * 40, 0,
                cancel_confirmed=False, report="ok", prior_tree_id="b" * 40)
        self.assertEqual(rc, 0)
        super_report.assert_called_once_with(
            lease, "worker_0123456789ab", "/tmp/wt", "a" * 40, 0,
            False, report="ok", prior_tree_id="b" * 40)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = machine._report_result(
                lease, "worker_0123456789ab", "/tmp/wt", "a" * 40, fleet_gpu.LOST,
                cancel_confirmed=False, prior_tree_id="b" * 40)
        self.assertEqual(rc, 0)
        machine.release_attempt.assert_called_once_with("worker_0123456789ab")

    def test_unplug_cleans_created_worktree_and_keeps_preexisting_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            attempt_id = "worker_0123456789ab"
            lease = {
                "kind": "worker",
                "attempt_id": attempt_id,
                "task_id": "t1",
                "project": "sandbox",
                "base_sha": "a" * 40,
                "work_limit": 60,
                "provider": "gpu",
                "task": "gpu-run: true",
                "paths": "",
                "acceptance": "",
            }
            worktree = Path(tmp, "work", attempt_id)
            attempt_dir = Path(tmp, "attempts", attempt_id)
            meta = attempt_dir / "checkpoint_meta.json"

            # Created during handle(): removed via _remove_worktree + checkpoint_meta removed.
            machine = self.runner(
                home=tmp,
                work_providers={"gpu"},
                review_providers=set(),
                projects={"sandbox": {"path": "/repo/sandbox", "roles": ["work"], "acceptance_prefix": None}},
                post=mock.Mock(return_value=(200, {})),
            )
            removed = []

            def fake_handle(_lease):
                worktree.mkdir(parents=True)
                attempt_dir.mkdir(parents=True, exist_ok=True)
                meta.write_text("{}")
                raise KeyboardInterrupt

            def fake_remove_worktree(repo, wt):
                removed.append((repo, wt))
                shutil.rmtree(wt)

            with mock.patch.object(runner.Runner, "handle", side_effect=fake_handle), \
                    mock.patch.object(machine, "_remove_worktree", side_effect=fake_remove_worktree), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(KeyboardInterrupt):
                machine.handle(lease)
            self.assertEqual(removed, [("/repo/sandbox", str(worktree))])
            self.assertFalse(worktree.exists())
            self.assertFalse(meta.exists())

            # Created during handle() when project is unknown: falls back to rmtree.
            machine.projects = {}
            with mock.patch.object(runner.Runner, "handle", side_effect=fake_handle), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(KeyboardInterrupt):
                machine.handle(lease)
            self.assertFalse(worktree.exists())
            self.assertFalse(meta.exists())

            # Pre-existing worktree before handle(): must not be deleted.
            worktree.mkdir(parents=True)
            (worktree / "keep.txt").write_text("keep")
            attempt_dir.mkdir(parents=True, exist_ok=True)
            meta.write_text("{}")
            machine.projects = {"sandbox": {"path": "/repo/sandbox", "roles": ["work"], "acceptance_prefix": None}}
            with mock.patch.object(runner.Runner, "handle", side_effect=KeyboardInterrupt), \
                    mock.patch.object(machine, "_remove_worktree") as rm_wt, \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(KeyboardInterrupt):
                machine.handle(lease)
            rm_wt.assert_not_called()
            self.assertTrue((worktree / "keep.txt").exists())
            self.assertTrue(meta.exists())


class WorkerScriptTest(unittest.TestCase):
    def work(self, task, ssh=False):
        """gpu_run.sh on that task: the files of its result."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tree = Path(tmp.name, "tree")
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        git(tree, "commit", "-q", "--allow-empty", "-m", "x")
        Path(tmp.name, "task").write_text(task)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "FLEET_"))}
        if ssh:  # stands in for the job there
            Path(tmp.name, "python3").write_text(
                '#!/bin/sh\ncase "$*" in *run-there*) echo said; echo mine > "$FLEET_GPU_OUT/log.txt" ;;'
                ' *) exec "%s" "$@" ;; esac\n' % sys.executable)
            Path(tmp.name, "python3").chmod(0o755)
            env.update(FLEET_GPU_SSH="h", PATH=tmp.name + os.pathsep + env["PATH"])
        subprocess.run(["bash", str(ROOT / "workers" / "gpu_run.sh"), str(tree), tmp.name + "/task"],
                       env=env, check=True, capture_output=True)
        return {str(p.relative_to(tree)): p.read_text() for p in tree.rglob("*")
                if p.is_file() and ".git" not in p.parts}

    def test_a_container_job_never_runs_on_the_machine_itself(self):
        many = "".join("gpu-files: f%d\n" % n for n in range(30))
        for line in ("gpu-image:ubuntu", "gpu-image:\tubuntu", "Task: gpu-dockerfile:D", "gpu-image:\u00a0a", many + "gpu-image: a"):
            with self.subTest(line=line[-20:]):
                said = self.work(line + "\ngpu-run: echo ran-$((1+1))")["gpu-result.txt"]
                self.assertIn("runs no container jobs", said)
                self.assertNotIn("ran-2", said)

    def test_the_jobs_own_log_file_is_kept(self):
        files = self.work("gpu-image:a\ngpu-files: log.txt\ngpu-run: x", ssh=True)
        self.assertEqual((files["gpu-files/log.txt"], files["gpu-files/fleet-log.txt"]), ("mine\n", "said\n"))


class LostMachineTest(Machine):
    LEASE = 2

    def test_power_loss_mid_task_queues_it_again(self):
        proc, _ = self.plug()
        pid = self.start_long_task()
        proc.kill()  # no goodbye
        proc.wait(10)
        os.kill(pid, signal.SIGKILL)
        time.sleep(2.5)
        self.store().expire_leases()
        self.assertEqual(self.status("long"), "queued")
        left = self.user / ".fleet-gpu" / "work"
        self.assertEqual(len(list(left.iterdir())), 1)
        (self.tmp / "command.pid").unlink()
        self.plug()  # power is back: it cleans up and takes the task again
        self.until(lambda: self.status("long") == "running")
        self.assertEqual(len(self.store().get_task("long")["attempts"]), 2)
        self.until(lambda: (self.tmp / "command.pid").exists())
        self.assertEqual(self.unplug().returncode, 0)
        self.assertEqual(list(left.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
