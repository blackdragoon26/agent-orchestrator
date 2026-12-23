"""fleet gpu: plug and unplug a GPU machine, with fake nvidia-smi and amd-smi.
Run from the repo root: python3 -m unittest -v test_fleet_gpu
"""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import fleet_gpu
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
sys.exit(fleet_gpu.main())
"""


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
        with self.assertRaises(ProcessLookupError):
            for _ in range(100):
                os.kill(pid, 0)
                time.sleep(0.05)
        self.assertIn("task long is back in the queue", out.read_text())
        self.assertFalse(self.seen()["health"]["ok"])
        self.assertEqual(self.unplug().stdout, "not plugged in\n")
        self.assertEqual(list((self.user / ".fleet-gpu" / "tmp").iterdir()), [])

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
[ -e off ] && { echo "ssh: connect to host laptop port 22: Operation timed out" >&2; exit 255; }
[ -e ssh-error ] && { cat ssh-error >&2; exit 255; }
case "$cmd" in
    "where /q nvidia-smi || exit 44 & nvidia-smi "*" || exit 45")
        [ -e no-smi ] && exit 44
        cmd="${cmd#*& }"; ${cmd%% ||*} || exit 45 ;;
    powershell*) script="$(echo "${cmd##* }" | base64 -d | tr -d '\000')"
        if [[ "$script" != *run.cmd* ]]; then
            [ -e stuck ] && exit 1
            touch cleaned; rm -rf .fleet-gpu-run; mkdir .fleet-gpu-run; exit
        fi
        line="$(tr -d '\r' < .fleet-gpu-run/task.txt)"
        (cd .fleet-gpu-run/src && bash -c "$line"); code=$?
        [ -e off ] && exit 255
        exit $code ;;
    tar*) [ -e full ] && exit 1; exec $cmd ;;
    *) exit 1 ;;
esac
"""


class SshTest(Machine):
    def setUp(self):
        super().setUp()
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
