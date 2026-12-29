"""End-to-end tests for graceful shutdown checkpoints and startup crash recovery.

Run from the repo root:
    python3 -m unittest test_checkpoint_shutdown_crash
"""

import hashlib
import io
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import queue_server
import runner
from queue_store import QueueStore


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _wait_for(predicate, timeout=15.0, interval=0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class ShutdownCrashBase(unittest.TestCase):
    """Real QueueHTTPServer + real QueueStore + real Runners + git repo."""

    LEASE_SECONDS = 60

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))

        self.repo = self.tmp / "sandbox"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        (self.repo / "tracked.txt").write_text("tracked-content\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "init")
        self.base = _git(self.repo, "rev-parse", "HEAD")

        self.excl_file = self.tmp / "excl.json"
        self.excl_file.write_text(
            json.dumps({"paths": [], "processes": []}),
            encoding="utf-8",
        )
        env_patch = mock.patch.dict(
            os.environ,
            {
                "FLEET_EXCLUSIONS": str(self.excl_file),
                "FLEET_COOLDOWN": "600",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.qhome = self.tmp / "queue-home"
        self.qhome.mkdir()
        self.notes_home = self.tmp / "notes-home"
        self.notes_home.mkdir()
        self.store = QueueStore(str(self.qhome / "queue.db"))

        self.tok_a = "tok-a-" + secrets.token_hex(8)
        self.tok_b = "tok-b-" + secrets.token_hex(8)
        self.tok_rev = "tok-rev-" + secrets.token_hex(8)
        entries = [
            (_sha256(self.tok_a), "runner", "runner-a"),
            (_sha256(self.tok_b), "runner", "runner-b"),
            (_sha256(self.tok_rev), "runner", "runner-rev"),
        ]
        self.httpd = queue_server.QueueHTTPServer(
            ("127.0.0.1", 0),
            queue_server.Handler,
            self.store,
            entries,
            self.LEASE_SECONDS,
            30.0,
            60.0,
            notes_home=str(self.notes_home),
        )
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()
        self.addCleanup(self._stop_server)

        self.ledger_file = self.tmp / "ledger.jsonl"

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def write_adapter(self, name, body):
        script = self.tmp / f"{name}.sh"
        script.write_text(
            "#!/usr/bin/env bash\nset -u\ncd \"$1\"\n" + body + "\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def make_runner(self, name, token, providers, adapters, reviews=None,
                    heartbeat=0.5, idle=0.2, pool=1, keep_default_sleep=False,
                    url=None, home=None):
        home = Path(home) if home is not None else (self.tmp / f"home-{name}")
        home.mkdir(parents=True, exist_ok=True)
        args = SimpleNamespace(
            queue=url or self.url,
            token=token,
            providers=list(providers),
            adapters=dict(adapters),
            reviews=dict(reviews or {}),
            home=str(home),
            heartbeat=heartbeat,
            idle=idle,
            pool=pool,
            arch=None,
            tags=[],
            opt_in_tags=[],
            roles=None,
            auth_checks={},
            projects={
                "sandbox": {
                    "path": str(self.repo),
                    "roles": ["work", "review"],
                    "acceptance_prefix": None,
                }
            },
            projects_path=None,
            allowed_remotes=None,
            clone_dir=str(home / "clones"),
            _defer_auto_load=True,
        )
        r = runner.Runner(args)
        if not keep_default_sleep:
            r.sleep = lambda _s: None
        return r

    def read_ledger(self):
        if not self.ledger_file.exists():
            return []
        return [
            line.strip()
            for line in self.ledger_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def apply_task_patch(self, task_id):
        patch = self.store.get_patch(task_id)
        self.assertIsNotNone(patch, f"task {task_id} has no stored patch")
        check = self.tmp / f"verify-{task_id}-{secrets.token_hex(4)}"
        _git(self.tmp, "clone", "-q", str(self.repo), str(check))
        _git(check, "checkout", "-q", "--detach", self.base)
        pf = self.tmp / f"patch-{secrets.token_hex(4)}.patch"
        pf.write_bytes(patch)
        _git(check, "apply", "--index", "--binary", str(pf))
        return check


class GracefulShutdownTest(ShutdownCrashBase):
    """Tests 1, 2, 3, 4, and 5: real OS signals, child trapping SIGTERM,
    cgroup race, review/_LeaseState.attach, and _run_pool cadence & drain."""

    def test_1_real_sigterm_checkpoints_and_resumes_and_sigint_wakes_idle(self):
        # (a) Real OS SIGTERM during runner.run(once=False)
        ready = self.tmp / "sigterm.ready"
        meta_mode_seen = []
        adapter = self.write_adapter(
            "sigterm_step",
            f"""
if [ ! -f part1.txt ]; then
    echo "from-step1" > part1.txt
    echo "step1" >> "{self.ledger_file}"
    touch "{ready}"
    sleep 30
fi
echo "from-step2" > part2.txt
echo "step2" >> "{self.ledger_file}"
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="two steps across SIGTERM",
            paths="part1.txt part2.txt",
            task_id="t_sigterm",
        )
        ra = self.make_runner(
            "sigterm_a", self.tok_a, ["vibe"], {"vibe": adapter},
            idle=30.0, keep_default_sleep=True,
        )
        ra._shutdown_grace = 1.0

        orig_term = signal.getsignal(signal.SIGTERM)
        orig_int = signal.getsignal(signal.SIGINT)
        installed_during_run = []
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            def send_term():
                if _wait_for(ready.exists, timeout=15.0):
                    installed_during_run.append((
                        signal.getsignal(signal.SIGTERM),
                        signal.getsignal(signal.SIGINT),
                    ))
                    # Verify checkpoint_meta.json exists with mode 0600 and ready=True
                    metas = list((Path(ra.home) / "attempts").glob("worker_*/checkpoint_meta.json"))
                    if metas:
                        st_mode = stat.S_IMODE(metas[0].stat().st_mode)
                        doc = json.loads(metas[0].read_text(encoding="utf-8"))
                        meta_mode_seen.append((st_mode, doc.get("ready")))
                    os.kill(os.getpid(), signal.SIGTERM)

            sender = threading.Thread(target=send_term, daemon=True)
            sender.start()
            rc = ra.run(once=False)
            sender.join(timeout=5.0)
            self.assertEqual(rc, 0)
            self.assertEqual(len(installed_during_run), 1)
            self.assertNotEqual(installed_during_run[0][0], signal.SIG_DFL)
            self.assertIsNot(installed_during_run[0][1], signal.default_int_handler)
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        finally:
            signal.signal(signal.SIGTERM, orig_term)
            signal.signal(signal.SIGINT, orig_int)

        runners_by_name = {entry["runner"]: entry for entry in self.store.list_runners()}
        self.assertIn("runner-a", runners_by_name)
        self.assertFalse(runners_by_name["runner-a"]["health"]["ok"])
        self.assertEqual(runners_by_name["runner-a"]["health"].get("state"), "offline")

        self.assertEqual(meta_mode_seen, [(0o600, True)])
        # After successful checkpoint, worktree and checkpoint_meta.json are cleaned
        self.assertEqual(list((Path(ra.home) / "work").glob("worker_*")), [])
        self.assertEqual(list((Path(ra.home) / "attempts").glob("worker_*/checkpoint_meta.json")), [])

        t_mid = self.store.get_task("t_sigterm")
        self.assertEqual(t_mid["status"], "queued")
        self.assertTrue(t_mid["has_checkpoint"])
        self.assertEqual(t_mid["checkpoint_reason"], "runner_shutdown")

        # Run 2 finishes without repeating step1
        rb = self.make_runner("sigterm_b", self.tok_b, ["vibe"], {"vibe": adapter})
        self.assertEqual(rb.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_sigterm")["status"], "review_pending")
        self.assertEqual(self.read_ledger(), ["step1", "step2"])
        check = self.apply_task_patch("t_sigterm")
        self.assertEqual((check / "part1.txt").read_text(encoding="utf-8").strip(), "from-step1")
        self.assertEqual((check / "part2.txt").read_text(encoding="utf-8").strip(), "from-step2")

        # (b) Real OS SIGINT wakes idle runner.run(once=False) cleanly, reports offline,
        # and restores handlers
        ri = self.make_runner(
            "sigint_idle", self.tok_a, ["vibe"], {"vibe": adapter},
            idle=30.0, keep_default_sleep=True,
        )
        entered_sleep = threading.Event()
        orig_sleep = ri._sleep

        def tracked_sleep(sec):
            entered_sleep.set()
            return orig_sleep(sec)

        ri.sleep = tracked_sleep
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            def send_int():
                if entered_sleep.wait(timeout=10.0):
                    time.sleep(0.05)
                    os.kill(os.getpid(), signal.SIGINT)

            t_int = threading.Thread(target=send_int, daemon=True)
            t_int.start()
            t0 = time.monotonic()
            rc_idle = ri.run(once=False)
            elapsed = time.monotonic() - t0
            t_int.join(timeout=5.0)
            self.assertEqual(rc_idle, 0)
            self.assertLess(elapsed, 5.0, "SIGINT did not wake idle sleep promptly")
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        finally:
            signal.signal(signal.SIGTERM, orig_term)
            signal.signal(signal.SIGINT, orig_int)

        runners_by_name = {entry["runner"]: entry for entry in self.store.list_runners()}
        self.assertFalse(runners_by_name["runner-a"]["health"]["ok"])
        self.assertEqual(runners_by_name["runner-a"]["health"].get("state"), "offline")

    def test_1b_preserves_custom_signal_handlers_for_subclasses(self):
        """A caller/subclass that already installed its own SIGTERM/SIGINT
        handlers (such as GpuRunner / fleet_gpu._interrupt) keeps them intact
        and does not have _shutdown_event tripped by Runner.run()."""
        noop = self.write_adapter("custom_sig_noop", "true")
        r = self.make_runner(
            "custom_sig", self.tok_a, ["vibe"], {"vibe": noop},
            idle=30.0, keep_default_sleep=True,
        )
        entered_sleep = threading.Event()
        orig_sleep = r._sleep

        def tracked_sleep(sec):
            entered_sleep.set()
            return orig_sleep(sec)

        r.sleep = tracked_sleep
        called = []

        def custom_handler(signum, _frame):
            called.append(signum)
            raise KeyboardInterrupt

        orig_term = signal.getsignal(signal.SIGTERM)
        orig_int = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGTERM, custom_handler)
        signal.signal(signal.SIGINT, custom_handler)
        try:
            def send_term():
                if entered_sleep.wait(timeout=10.0):
                    time.sleep(0.05)
                    os.kill(os.getpid(), signal.SIGTERM)

            t = threading.Thread(target=send_term, daemon=True)
            t.start()
            with self.assertRaises(KeyboardInterrupt):
                r.run(once=False)
            t.join(timeout=5.0)
            self.assertEqual(called, [signal.SIGTERM])
            self.assertFalse(r._shutdown_event.is_set())
            self.assertIs(signal.getsignal(signal.SIGTERM), custom_handler)
            self.assertIs(signal.getsignal(signal.SIGINT), custom_handler)
            # Because _shutdown_event was never set, _sleep still actually waits
            t0 = time.monotonic()
            r._sleep(0.15)
            self.assertGreaterEqual(time.monotonic() - t0, 0.1)
        finally:
            signal.signal(signal.SIGTERM, orig_term)
            signal.signal(signal.SIGINT, orig_int)

    def test_2_child_trapping_sigterm_is_sigkilled_before_capture(self):
        ready = self.tmp / "trap.ready"
        child_pid_file = self.tmp / "child.pid"
        late_log = self.tmp / "late_writes.log"
        child_script = self.tmp / "trap_child.py"
        child_script.write_text(
            "import os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8')\n"
            "log = pathlib.Path(sys.argv[2])\n"
            "for i in range(400):\n"
            "    with open(log, 'a', encoding='utf-8') as f:\n"
            "        f.write(f'{i}\\n')\n"
            "    time.sleep(0.03)\n",
            encoding="utf-8",
        )
        adapter = self.write_adapter(
            "trap_leader",
            f"""
trap 'exit 143' TERM
echo "leader-work" > part1.txt
"{sys.executable}" "{child_script}" "{child_pid_file}" "{late_log}" >/dev/null 2>&1 &
while [ ! -s "{child_pid_file}" ]; do sleep 0.02; done
touch "{ready}"
sleep 30 &
wait $!
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="child traps SIGTERM",
            paths="part1.txt",
            task_id="t_trap",
        )
        ra = self.make_runner("trap", self.tok_a, ["vibe"], {"vibe": adapter})
        ra._shutdown_grace = 0.35

        capture_observations = []
        orig_capture = ra._capture_checkpoint

        def spy_capture(*args, **kwargs):
            pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            alive_at_capture = True
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive_at_capture = False
            size_at_capture = late_log.stat().st_size if late_log.exists() else 0
            capture_observations.append((pid, alive_at_capture, size_at_capture))
            return orig_capture(*args, **kwargs)

        ra._capture_checkpoint = spy_capture

        def trigger_shutdown():
            if _wait_for(ready.exists, timeout=15.0):
                ra._shutdown_event.set()

        t = threading.Thread(target=trigger_shutdown, daemon=True)
        t.start()
        rc = ra.run(once=True)
        t.join(timeout=5.0)
        self.assertEqual(rc, 0)

        self.assertEqual(len(capture_observations), 1)
        child_pid, alive_at_capture, size_at_capture = capture_observations[0]
        self.assertFalse(alive_at_capture, "SIGTERM-trapping child was still alive during capture")
        time.sleep(0.25)
        size_after = late_log.stat().st_size if late_log.exists() else 0
        self.assertEqual(size_after, size_at_capture, "child wrote after capture")
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

        task = self.store.get_task("t_trap")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["checkpoint_reason"], "runner_shutdown")
        self.assertTrue(task["has_checkpoint"])

    def test_3_cgroup_sigterm_race_checkpoints_and_never_posts_result(self):
        ready = self.tmp / "cgroup.ready"
        pidfile = self.tmp / "cgroup.pid"
        adapter = self.write_adapter(
            "cgroup_race",
            f"""
echo $$ > "{pidfile}"
echo "partial-cgroup" > part1.txt
touch "{ready}"
sleep 30
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="cgroup sigterm race",
            paths="part1.txt",
            task_id="t_cgroup",
        )
        ra = self.make_runner("cgroup", self.tok_a, ["vibe"], {"vibe": adapter})
        posted_paths = []
        orig_post = ra.post

        def spy_post(path, payload):
            posted_paths.append((path, payload))
            return orig_post(path, payload)

        ra.post = spy_post

        def simulate_cgroup_sigterm():
            if _wait_for(lambda: ready.exists() and pidfile.exists(), timeout=15.0):
                pid = int(pidfile.read_text(encoding="utf-8").strip())
                # Cgroup delivers SIGTERM to both adapter and runner concurrently
                ra._shutdown_event.set()
                try:
                    os.killpg(pid, signal.SIGTERM)
                except OSError:
                    pass

        t = threading.Thread(target=simulate_cgroup_sigterm, daemon=True)
        t.start()
        rc = ra.run(once=True)
        t.join(timeout=5.0)
        self.assertEqual(rc, 0)

        self.assertFalse(
            any(p.endswith("/result") for p, _ in posted_paths),
            f"must NEVER post /result during shutdown: {posted_paths}",
        )
        cp_posts = [(p, body) for p, body in posted_paths if p.endswith("/checkpoint")]
        self.assertEqual(len(cp_posts), 1)
        self.assertEqual(cp_posts[0][1]["reason"], "runner_shutdown")
        task = self.store.get_task("t_cgroup")
        self.assertEqual(task["status"], "queued")
        self.assertTrue(task["has_checkpoint"])

        # Pre-launch shutdown: does not launch adapter, posts empty runner_shutdown checkpoint
        self.store.cancel("t_cgroup")
        ran_marker = self.tmp / "prelaunch.ran"
        adapter_pre = self.write_adapter("prelaunch", f'touch "{ran_marker}"')
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="prelaunch shutdown",
            paths="x.txt",
            task_id="t_prelaunch",
        )
        r_pre = self.make_runner("prelaunch", self.tok_a, ["vibe"], {"vibe": adapter_pre})
        lease_pre, err_pre = r_pre.lease()
        self.assertIsNone(err_pre)
        self.assertIsNotNone(lease_pre)
        self.assertEqual(lease_pre["task_id"], "t_prelaunch")
        r_pre._shutdown_event.set()
        self.assertEqual(r_pre.handle(lease_pre), 0)
        self.assertFalse(ran_marker.exists(), "adapter must not launch when shutting down")
        t_pre = self.store.get_task("t_prelaunch")
        self.assertEqual(t_pre["status"], "queued")
        self.assertEqual(t_pre["checkpoint_reason"], "runner_shutdown")
        self.assertFalse((Path(r_pre.home) / "work" / lease_pre["attempt_id"]).exists())
        self.assertFalse(
            (Path(r_pre.home) / "attempts" / lease_pre["attempt_id"] / "checkpoint_meta.json").exists()
        )

        # Report acceptance shutdown posts runner_shutdown checkpoint
        self.store.cancel("t_prelaunch")
        acc_ready = self.tmp / "rep_acc.ready"
        adapter_rep = self.write_adapter("rep_ok", 'echo "REPORT BODY PART 1"')
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="report acceptance shutdown",
            mode="report",
            acceptance=f'touch "{acc_ready}" && sleep 30',
            task_id="t_rep_sd",
        )
        r_rep = self.make_runner("rep_sd", self.tok_a, ["vibe"], {"vibe": adapter_rep})
        r_rep._shutdown_grace = 0.5

        def trigger_rep_sd():
            if _wait_for(acc_ready.exists, timeout=15.0):
                r_rep._shutdown_event.set()

        t_rep = threading.Thread(target=trigger_rep_sd, daemon=True)
        t_rep.start()
        self.assertEqual(r_rep.run(once=True), 0)
        t_rep.join(timeout=5.0)
        task_rep = self.store.get_task("t_rep_sd")
        self.assertEqual(task_rep["status"], "queued")
        self.assertEqual(task_rep["checkpoint_reason"], "runner_shutdown")

    def test_4_review_skips_verdict_on_shutdown_and_lease_state_attach(self):
        # (a) _LeaseState.attach honors shutdown_event
        ev = threading.Event()
        ev.set()
        st = runner._LeaseState(shutdown_event=ev)
        self.assertIs(st.shutdown_event, ev)
        self.assertFalse(st.shutdown)
        proc = subprocess.Popen(
            ["sleep", "30"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            st.attach(proc)
            self.assertTrue(st.shutdown)
            self.assertFalse(st.killed.is_set())
            rc = proc.wait(timeout=5.0)
            self.assertEqual(rc, -signal.SIGTERM)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5.0)

        # Zero-arg _LeaseState() stays compatible with test_runner.py
        st_default = runner._LeaseState()
        self.assertIsNone(st_default.shutdown_event)
        self.assertFalse(st_default.shutdown)

        # Submit a task and produce a reviewable patch
        worker_adapter = self.write_adapter("w_for_rev", 'echo "ok" > ok.txt')
        rw = self.make_runner("w_rev", self.tok_a, ["vibe"], {"vibe": worker_adapter})

        def submit_and_work(task_id, acceptance=""):
            self.store.submit(
                project="sandbox",
                base_sha=self.base,
                task="review shutdown test",
                paths="ok.txt",
                acceptance=acceptance,
                task_id=task_id,
            )
            self.assertEqual(rw.run(once=True), 0)
            self.assertEqual(self.store.get_task(task_id)["status"], "review_pending")

        # (b) Pre-acceptance / pre-review shutdown returns 0 without verdict
        submit_and_work("t_rev_pre", acceptance="echo should-not-run")
        rev_ran = self.tmp / "rev_pre.ran"
        rev_adapter = self.write_adapter(
            "rev_pre",
            f'touch "{rev_ran}"\necho \'{{"verdict":"pass","reason":"ok"}}\'',
        )
        r_rev1 = self.make_runner("rev1", self.tok_rev, ["claude"], {}, reviews={"claude": rev_adapter})
        lease1, err1 = r_rev1.lease()
        self.assertIsNone(err1)
        self.assertIsNotNone(lease1)
        self.assertEqual(lease1["kind"], "review")
        self.assertEqual(lease1["task_id"], "t_rev_pre")
        posted1 = []
        orig_post1 = r_rev1.post
        r_rev1.post = lambda p, pl: (posted1.append(p) or orig_post1(p, pl))
        r_rev1._shutdown_event.set()
        self.assertEqual(r_rev1.handle(lease1), 0)
        self.assertFalse(rev_ran.exists())
        self.assertFalse(any(p.endswith("/review") for p in posted1), posted1)
        self.assertFalse((Path(r_rev1.home) / "work" / lease1["attempt_id"]).exists())

        # (c) Mid-acceptance shutdown raises _CheckStopped and returns 0 without verdict
        acc_ready = self.tmp / "rev_acc.ready"
        submit_and_work("t_rev_acc", acceptance=f'touch "{acc_ready}" && sleep 30')
        r_rev2 = self.make_runner("rev2", self.tok_rev, ["claude"], {}, reviews={"claude": rev_adapter})
        r_rev2._shutdown_grace = 0.4
        lease2, err2 = r_rev2.lease()
        self.assertIsNone(err2)
        self.assertEqual(lease2["task_id"], "t_rev_acc")
        posted2 = []
        orig_post2 = r_rev2.post
        r_rev2.post = lambda p, pl: (posted2.append(p) or orig_post2(p, pl))

        def trigger_rev2():
            if _wait_for(acc_ready.exists, timeout=15.0):
                r_rev2._shutdown_event.set()

        t2 = threading.Thread(target=trigger_rev2, daemon=True)
        t2.start()
        self.assertEqual(r_rev2.handle(lease2), 0)
        t2.join(timeout=5.0)
        self.assertFalse(rev_ran.exists())
        self.assertFalse(any(p.endswith("/review") for p in posted2), posted2)
        self.assertFalse((Path(r_rev2.home) / "work" / lease2["attempt_id"]).exists())

        # (d) Mid-review-adapter shutdown returns 0 without verdict
        rev_ready = self.tmp / "rev_mid.ready"
        submit_and_work("t_rev_mid", acceptance="")
        rev_slow = self.write_adapter("rev_slow", f'touch "{rev_ready}"\nsleep 30')
        r_rev3 = self.make_runner("rev3", self.tok_rev, ["claude"], {}, reviews={"claude": rev_slow})
        r_rev3._shutdown_grace = 0.4
        lease3, err3 = r_rev3.lease()
        self.assertIsNone(err3)
        self.assertEqual(lease3["task_id"], "t_rev_mid")
        posted3 = []
        orig_post3 = r_rev3.post
        r_rev3.post = lambda p, pl: (posted3.append(p) or orig_post3(p, pl))

        def trigger_rev3():
            if _wait_for(rev_ready.exists, timeout=15.0):
                r_rev3._shutdown_event.set()

        t3 = threading.Thread(target=trigger_rev3, daemon=True)
        t3.start()
        self.assertEqual(r_rev3.handle(lease3), 0)
        t3.join(timeout=5.0)
        self.assertFalse(any(p.endswith("/review") for p in posted3), posted3)
        self.assertFalse((Path(r_rev3.home) / "work" / lease3["attempt_id"]).exists())

    def test_5_run_pool_cadence_and_shutdown_drain(self):
        noop = self.write_adapter("pool_noop", "true")
        r = self.make_runner(
            "pool2", self.tok_a, ["vibe"], {"vibe": noop},
            idle=2.0, pool=2, keep_default_sleep=True,
        )
        r._capacity_short = lambda: None

        lease_calls = []
        flush_calls = []
        in_handle = threading.Event()
        drained = threading.Event()
        delivered_one = False

        def fake_flush():
            flush_calls.append(time.monotonic())

        def fake_lease():
            nonlocal delivered_one
            lease_calls.append(time.monotonic())
            if not delivered_one:
                delivered_one = True
                return {
                    "attempt_id": "worker_" + "a" * 12,
                    "task_id": "t_pool",
                    "kind": "worker",
                }, None
            return None, None

        def fake_handle(_lease):
            in_handle.set()
            r._shutdown_event.wait(timeout=10.0)
            time.sleep(0.15)
            drained.set()
            return 0

        r._flush_pending_results = fake_flush
        r.lease = fake_lease
        r.handle = fake_handle

        result_holder = []

        def run_pool_thread():
            result_holder.append(r.run(once=False))

        t = threading.Thread(target=run_pool_thread, daemon=True)
        t.start()
        self.assertTrue(in_handle.wait(timeout=5.0))
        # Wait 1.2s (> 2 x 0.5s inner slices, < idle=2.0s): must NOT spam flush/lease
        time.sleep(1.2)
        self.assertEqual(len(flush_calls), 1, f"spammed _flush_pending_results: {len(flush_calls)}")
        self.assertEqual(len(lease_calls), 2, f"spammed lease(): {len(lease_calls)}")

        # Trigger shutdown: must wake quickly (< 1s), drain in-flight, not lease again, return 0
        t_sd = time.monotonic()
        r._shutdown_event.set()
        t.join(timeout=5.0)
        elapsed_after_sd = time.monotonic() - t_sd
        self.assertFalse(t.is_alive(), "_run_pool did not exit on shutdown")
        self.assertEqual(result_holder, [0])
        self.assertTrue(drained.is_set(), "_run_pool did not drain in-flight lease")
        self.assertLess(elapsed_after_sd, 1.5)
        self.assertEqual(len(lease_calls), 2, "must not call lease() after shutdown")

    def test_5b_worker_trapping_sigterm_exit_0_checkpoints_and_resumes(self):
        ready = self.tmp / "worker_trap0.ready"
        adapter = self.write_adapter(
            "worker_trap0",
            f"""
if [ ! -f part1.txt ]; then
    trap 'exit 0' TERM
    echo "from-step1" > part1.txt
    echo "step1" >> "{self.ledger_file}"
    touch "{ready}"
    sleep 30 &
    wait $!
    exit 99
fi
echo "from-step2" > part2.txt
echo "step2" >> "{self.ledger_file}"
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="worker traps SIGTERM and exits 0",
            paths="part1.txt part2.txt",
            task_id="t_worker_trap0",
        )
        ra = self.make_runner("wtrap0_a", self.tok_a, ["vibe"], {"vibe": adapter})
        ra._shutdown_grace = 0.5
        posted = []
        orig_post = ra.post

        def spy_post(path, payload):
            posted.append((path, payload))
            return orig_post(path, payload)

        ra.post = spy_post

        def trigger_shutdown():
            if _wait_for(ready.exists, timeout=15.0):
                ra._shutdown_event.set()

        t = threading.Thread(target=trigger_shutdown, daemon=True)
        t.start()
        rc = ra.run(once=True)
        t.join(timeout=5.0)
        self.assertEqual(rc, 0)

        self.assertFalse(
            any(p.endswith("/result") for p, _ in posted),
            f"must NEVER post /result when interrupted by shutdown: {posted}",
        )
        cp_posts = [(p, body) for p, body in posted if p.endswith("/checkpoint")]
        self.assertEqual(len(cp_posts), 1)
        self.assertEqual(cp_posts[0][1]["reason"], "runner_shutdown")
        self.assertEqual(cp_posts[0][1]["exit_code"], 0)

        t_mid = self.store.get_task("t_worker_trap0")
        self.assertEqual(t_mid["status"], "queued")
        self.assertTrue(t_mid["has_checkpoint"])
        self.assertEqual(t_mid["checkpoint_reason"], "runner_shutdown")

        # Run 2 finishes without redoing step 1
        rb = self.make_runner("wtrap0_b", self.tok_b, ["vibe"], {"vibe": adapter})
        self.assertEqual(rb.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_worker_trap0")["status"], "review_pending")
        self.assertEqual(self.read_ledger(), ["step1", "step2"])
        check = self.apply_task_patch("t_worker_trap0")
        self.assertEqual((check / "part1.txt").read_text(encoding="utf-8").strip(), "from-step1")
        self.assertEqual((check / "part2.txt").read_text(encoding="utf-8").strip(), "from-step2")

    def test_5c_report_acceptance_trapping_sigterm_exit_0_checkpoints(self):
        acc_ready = self.tmp / "rep_acc_trap0.ready"
        adapter_rep = self.write_adapter("rep_trap0_worker", 'echo "PARTIAL REPORT BODY"')
        acceptance_cmd = (
            f"trap 'exit 0' TERM; touch \"{acc_ready}\"; sleep 30 & wait $!; exit 99"
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="report acceptance traps SIGTERM and exits 0",
            mode="report",
            acceptance=acceptance_cmd,
            task_id="t_rep_acc_trap0",
        )
        r_rep = self.make_runner("rep_trap0", self.tok_a, ["vibe"], {"vibe": adapter_rep})
        r_rep._shutdown_grace = 0.5
        posted = []
        orig_post = r_rep.post

        def spy_post(path, payload):
            posted.append((path, payload))
            return orig_post(path, payload)

        r_rep.post = spy_post

        def trigger_shutdown():
            if _wait_for(acc_ready.exists, timeout=15.0):
                r_rep._shutdown_event.set()

        t = threading.Thread(target=trigger_shutdown, daemon=True)
        t.start()
        with mock.patch.object(runner, "_acceptance_isolation_prefix", return_value=[]):
            rc = r_rep.run(once=True)
        t.join(timeout=5.0)
        self.assertEqual(rc, 0)

        self.assertFalse(
            any(p.endswith("/result") for p, _ in posted),
            f"must NEVER post /result when acceptance is interrupted by shutdown: {posted}",
        )
        cp_posts = [(p, body) for p, body in posted if p.endswith("/checkpoint")]
        self.assertEqual(len(cp_posts), 1)
        self.assertEqual(cp_posts[0][1]["reason"], "runner_shutdown")
        self.assertEqual(cp_posts[0][1]["exit_code"], 0)

        task = self.store.get_task("t_rep_acc_trap0")
        self.assertEqual(task["status"], "queued")
        self.assertNotEqual(task["status"], "done")
        self.assertTrue(task["has_checkpoint"])
        self.assertEqual(task["checkpoint_reason"], "runner_shutdown")

    def test_5d_review_adapter_trapping_sigterm_exit_0_skips_verdict(self):
        worker_adapter = self.write_adapter("w_for_rev_trap0", 'echo "ok" > ok.txt')
        rw = self.make_runner("w_rev_trap0", self.tok_a, ["vibe"], {"vibe": worker_adapter})
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="review adapter traps SIGTERM and exits 0",
            paths="ok.txt",
            task_id="t_rev_trap0",
        )
        self.assertEqual(rw.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_rev_trap0")["status"], "review_pending")

        rev_ready = self.tmp / "rev_trap0.ready"
        rev_trap = self.write_adapter(
            "rev_trap0",
            f"""
on_term() {{
    echo '{{"verdict": "pass", "reason": "ok"}}'
    exit 0
}}
trap on_term TERM
touch "{rev_ready}"
sleep 30 &
wait $!
exit 99
""",
        )
        r_rev = self.make_runner("rev_trap0", self.tok_rev, ["claude"], {}, reviews={"claude": rev_trap})
        r_rev._shutdown_grace = 0.5
        lease, err = r_rev.lease()
        self.assertIsNone(err)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["kind"], "review")
        self.assertEqual(lease["task_id"], "t_rev_trap0")

        posted = []
        orig_post = r_rev.post

        def spy_post(path, payload):
            posted.append((path, payload))
            return orig_post(path, payload)

        r_rev.post = spy_post

        run_codes = []
        orig_run_adapter = r_rev._run_adapter

        def spy_run_adapter(*args, **kwargs):
            out, err_b, code = orig_run_adapter(*args, **kwargs)
            run_codes.append((out.decode("utf-8", "replace"), code))
            return out, err_b, code

        r_rev._run_adapter = spy_run_adapter

        def trigger_shutdown():
            if _wait_for(rev_ready.exists, timeout=15.0):
                r_rev._shutdown_event.set()

        t = threading.Thread(target=trigger_shutdown, daemon=True)
        t.start()
        rc = r_rev.handle(lease)
        t.join(timeout=5.0)
        self.assertEqual(rc, 0)

        self.assertEqual(len(run_codes), 1)
        self.assertEqual(run_codes[0][1], 0)
        self.assertIn('"verdict": "pass"', run_codes[0][0])
        self.assertFalse(
            any(p.endswith("/review") for p, _ in posted),
            f"must NEVER post /review verdict on shutdown: {posted}",
        )
        task = self.store.get_task("t_rev_trap0")
        self.assertEqual(task["status"], "reviewing")
        self.assertFalse((Path(r_rev.home) / "work" / lease["attempt_id"]).exists())


class CrashRecoveryTest(ShutdownCrashBase):
    """Test 6: Startup crash recovery for orphaned worktrees."""

    def _write_meta(self, runner_obj, attempt_id, doc):
        adir = Path(runner_obj.home) / "attempts" / attempt_id
        adir.mkdir(parents=True, exist_ok=True)
        p = adir / "checkpoint_meta.json"
        p.write_text(json.dumps(doc), encoding="utf-8")
        p.chmod(0o600)
        return p

    def test_6a_mid_checkout_ready_false_preserves_prior_checkpoint(self):
        # Run 1 saves good part1.txt checkpoint via quota limit
        adapter_q = self.write_adapter(
            "mc_quota",
            """
echo "good-part1" > part1.txt
echo "You have hit your usage limit." >&2
exit 1
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="mid checkout crash recovery",
            paths="part1.txt part2.txt",
            task_id="t_mid_co",
        )
        ra = self.make_runner("mc_a", self.tok_a, ["claude"], {"claude": adapter_q})
        self.assertEqual(ra.run(once=True), 0)
        self.assertTrue(self.store.get_task("t_mid_co")["has_checkpoint"])

        # Simulate runner-b leasing attempt 2 and crashing mid-checkout (ready=False)
        # with tracked.txt missing in the half-built worktree.
        rb_crash = self.make_runner("mc_b", self.tok_b, ["vibe"], {"vibe": self.write_adapter("mc_noop", "true")})
        lease2 = self.store.lease_work("runner-b", ["vibe"])
        self.assertIsNotNone(lease2)
        aid2 = lease2["attempt_id"]
        wt2 = Path(rb_crash.home) / "work" / aid2
        wt2.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "--detach", str(wt2), self.base)
        # Remove tracked file to simulate incomplete checkout
        (wt2 / "tracked.txt").unlink()
        meta2 = self._write_meta(rb_crash, aid2, {
            "ready": False,
            "attempt_id": aid2,
            "task_id": "t_mid_co",
            "project": "sandbox",
            "repo": str(self.repo),
            "base_sha": self.base,
            "mode": "code",
            "paths": "part1.txt part2.txt",
            "task": "mid checkout crash recovery",
            "prior_tree_id": "",
        })

        # Recover: must NEVER run git add -A, must clean worktree + meta, must keep part1.txt checkpoint
        git_calls = []
        orig_git = rb_crash._git

        def spy_git(repo_path, *args, **kwargs):
            git_calls.append((str(repo_path), args))
            return orig_git(repo_path, *args, **kwargs)

        rb_crash._git = spy_git
        rb_crash.recover_orphaned_worktrees()
        self.assertFalse(
            any(args[:2] == ("add", "-A") for _, args in git_calls),
            f"git add -A must NEVER run on ready=False orphan: {git_calls}",
        )
        self.assertFalse(wt2.exists())
        self.assertFalse(meta2.exists())

        t_mid = self.store.get_task("t_mid_co")
        self.assertEqual(t_mid["status"], "queued")
        self.assertTrue(t_mid["has_checkpoint"])
        self.assertEqual(t_mid["checkpoint_reason"], "runner_crash")

        # Next run still gets part1.txt AND tracked.txt!
        adapter_fin = self.write_adapter(
            "mc_fin",
            """
test -f part1.txt
test -f tracked.txt
echo "good-part2" > part2.txt
""",
        )
        rb_next = self.make_runner("mc_b2", self.tok_b, ["vibe"], {"vibe": adapter_fin})
        self.assertEqual(rb_next.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_mid_co")["status"], "review_pending")
        check = self.apply_task_patch("t_mid_co")
        self.assertEqual((check / "part1.txt").read_text(encoding="utf-8").strip(), "good-part1")
        self.assertEqual((check / "part2.txt").read_text(encoding="utf-8").strip(), "good-part2")
        self.assertEqual((check / "tracked.txt").read_text(encoding="utf-8").strip(), "tracked-content")

    def test_6b_mid_work_ready_true_clears_stale_index_lock_and_resumes(self):
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="mid work crash recovery",
            paths="part1.txt part2.txt",
            task_id="t_mid_work",
        )
        lease = self.store.lease_work("runner-a", ["vibe"])
        aid = lease["attempt_id"]

        adapter = self.write_adapter(
            "mw_resume",
            f"""
if [ ! -f part1.txt ]; then
    echo "step1" >> "{self.ledger_file}"
    echo "from-redo" > part1.txt
fi
echo "from-part2" > part2.txt
echo "step2" >> "{self.ledger_file}"
""",
        )
        ra = self.make_runner("mw_a", self.tok_a, ["vibe"], {"vibe": adapter})
        wt = Path(ra.home) / "work" / aid
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "--detach", str(wt), self.base)
        (wt / "part1.txt").write_text("from-crashed-run1\n", encoding="utf-8")
        self.ledger_file.write_text("step1\n", encoding="utf-8")
        # Plant stale index.lock
        lock_raw = _git(wt, "rev-parse", "--git-path", "index.lock")
        lock_path = Path(lock_raw) if os.path.isabs(lock_raw) else wt / lock_raw
        lock_path.write_text("stale-lock", encoding="utf-8")
        meta = self._write_meta(ra, aid, {
            "ready": True,
            "attempt_id": aid,
            "task_id": "t_mid_work",
            "project": "sandbox",
            "repo": str(self.repo),
            "base_sha": self.base,
            "mode": "code",
            "paths": "part1.txt part2.txt",
            "task": "mid work crash recovery",
            "prior_tree_id": "",
        })

        # Recovery runs at start of ra.run(once=True): clears index.lock, posts
        # runner_crash checkpoint, removes worktree+meta, then leases & finishes!
        self.assertEqual(ra.run(once=True), 0)
        self.assertFalse(wt.exists())
        self.assertFalse(meta.exists())
        self.assertFalse(lock_path.exists())

        task = self.store.get_task("t_mid_work")
        self.assertEqual(task["status"], "review_pending")
        self.assertEqual(self.read_ledger(), ["step1", "step2"])
        check = self.apply_task_patch("t_mid_work")
        self.assertEqual((check / "part1.txt").read_text(encoding="utf-8").strip(), "from-crashed-run1")
        self.assertEqual((check / "part2.txt").read_text(encoding="utf-8").strip(), "from-part2")

    def test_6c_multi_orphan_isolation_and_run_starts(self):
        # Submit a task for the healthy ready=True orphan
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="healthy orphan task",
            paths="healthy.txt done.txt",
            task_id="t_healthy",
        )
        lease_h = self.store.lease_work("runner-a", ["vibe"])
        aid_h = lease_h["attempt_id"]

        adapter_ok = self.write_adapter(
            "iso_finish",
            """
test -f healthy.txt
echo "done" > done.txt
""",
        )
        ra = self.make_runner("iso_a", self.tok_a, ["vibe"], {"vibe": adapter_ok})
        work_dir = Path(ra.home) / "work"
        work_dir.mkdir(parents=True, exist_ok=True)

        # 1. Failing-git ready=True orphan (corrupt .git pointer)
        aid_bad = "worker_" + "1" * 12
        wt_bad = work_dir / aid_bad
        wt_bad.mkdir()
        (wt_bad / ".git").write_text("gitdir: /nonexistent/broken/gitdir\n", encoding="utf-8")
        (wt_bad / "precious.txt").write_text("keep-me\n", encoding="utf-8")
        meta_bad = self._write_meta(ra, aid_bad, {
            "ready": True,
            "attempt_id": aid_bad,
            "task_id": "t_bad",
            "project": "sandbox",
            "repo": str(self.repo),
            "base_sha": self.base,
            "mode": "code",
            "paths": "precious.txt",
            "task": "failing git",
            "prior_tree_id": "",
        })

        # 2. Clean missing-meta orphan
        aid_clean = "worker_" + "2" * 12
        wt_clean = work_dir / aid_clean
        _git(self.repo, "worktree", "add", "--detach", str(wt_clean), self.base)

        # 3. Dirty missing-meta orphan
        aid_dirty = "worker_" + "3" * 12
        wt_dirty = work_dir / aid_dirty
        _git(self.repo, "worktree", "add", "--detach", str(wt_dirty), self.base)
        (wt_dirty / "untracked.txt").write_text("dirty\n", encoding="utf-8")

        # 4. Healthy ready=True orphan
        wt_h = work_dir / aid_h
        _git(self.repo, "worktree", "add", "--detach", str(wt_h), self.base)
        (wt_h / "healthy.txt").write_text("from-healthy-orphan\n", encoding="utf-8")
        meta_h = self._write_meta(ra, aid_h, {
            "ready": True,
            "attempt_id": aid_h,
            "task_id": "t_healthy",
            "project": "sandbox",
            "repo": str(self.repo),
            "base_sha": self.base,
            "mode": "code",
            "paths": "healthy.txt done.txt",
            "task": "healthy orphan task",
            "prior_tree_id": "",
        })

        # 5. review_* orphan
        aid_rev = "review_" + "5" * 12
        wt_rev = work_dir / aid_rev
        _git(self.repo, "worktree", "add", "--detach", str(wt_rev), self.base)
        rev_adir = Path(ra.home) / "attempts" / aid_rev
        rev_adir.mkdir(parents=True, exist_ok=True)
        (rev_adir / "meta.json").write_text(
            json.dumps({"project": "sandbox", "attempt_id": aid_rev, "kind": "review"}),
            encoding="utf-8",
        )

        # 6. Symlink escaping work/ must be ignored (never followed or removed)
        outside = self.tmp / "outside_dir"
        outside.mkdir()
        (outside / "safe.txt").write_text("untouched\n", encoding="utf-8")
        sym_wt = work_dir / ("worker_" + "6" * 12)
        os.symlink(outside, sym_wt)

        err = io.StringIO()
        with redirect_stderr(err):
            rc = ra.run(once=True)
        self.assertEqual(rc, 0, err.getvalue())

        # Healthy orphan was recovered, cleaned, and then run() leased & finished it!
        self.assertFalse(wt_h.exists())
        self.assertFalse(meta_h.exists())
        self.assertEqual(self.store.get_task("t_healthy")["status"], "review_pending")
        check = self.apply_task_patch("t_healthy")
        self.assertEqual((check / "healthy.txt").read_text(encoding="utf-8").strip(), "from-healthy-orphan")
        self.assertEqual((check / "done.txt").read_text(encoding="utf-8").strip(), "done")

        # Clean missing-meta and review_* were cleaned
        self.assertFalse(wt_clean.exists())
        self.assertFalse(wt_rev.exists())

        # Failing-git and dirty missing-meta were kept intact
        self.assertTrue(wt_bad.exists())
        self.assertTrue(meta_bad.exists())
        self.assertEqual((wt_bad / "precious.txt").read_text(encoding="utf-8").strip(), "keep-me")
        self.assertTrue(wt_dirty.exists())
        self.assertEqual((wt_dirty / "untracked.txt").read_text(encoding="utf-8").strip(), "dirty")
        self.assertTrue((outside / "safe.txt").exists())

    def test_6d_unpersisted_crash_recovery_keeps_worktree_and_meta(self):
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="unpersisted crash recovery",
            paths="valuable.txt",
            task_id="t_unpers_crash",
        )
        lease = self.store.lease_work("runner-a", ["vibe"])
        aid = lease["attempt_id"]

        ra = self.make_runner("unp_a", self.tok_a, ["vibe"], {"vibe": self.write_adapter("u_noop", "true")})
        wt = Path(ra.home) / "work" / aid
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "--detach", str(wt), self.base)
        (wt / "valuable.txt").write_text("cannot-lose\n", encoding="utf-8")
        meta = self._write_meta(ra, aid, {
            "ready": True,
            "attempt_id": aid,
            "task_id": "t_unpers_crash",
            "project": "sandbox",
            "repo": str(self.repo),
            "base_sha": self.base,
            "mode": "code",
            "paths": "valuable.txt",
            "task": "unpersisted crash recovery",
            "prior_tree_id": "",
        })

        err = io.StringIO()
        with mock.patch.object(ra, "_post_report", return_value=(None, None)), \
             mock.patch.object(ra, "_spool_result", return_value=None), \
             redirect_stderr(err):
            ra.recover_orphaned_worktrees()

        self.assertTrue(wt.exists(), "worktree deleted despite unpersisted checkpoint")
        self.assertEqual((wt / "valuable.txt").read_text(encoding="utf-8").strip(), "cannot-lose")
        self.assertTrue(meta.exists(), "checkpoint_meta.json deleted despite unpersisted checkpoint")

    def test_6e_cross_process_flock_protects_live_worker_and_review_attempts(self):
        # 1. Produce a review_pending task first so Runner 1 can lease a live review_*
        prep_adapter = self.write_adapter("flock_prep", 'echo "candidate" > rev_target.txt')
        r_prep = self.make_runner("flock_prep", self.tok_b, ["vibe"], {"vibe": prep_adapter})
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="live review task for flock test",
            paths="rev_target.txt",
            task_id="t_flock_rev",
        )
        self.assertEqual(r_prep.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_flock_rev")["status"], "review_pending")

        # 2. Submit a second task for Runner 1's live worker_* attempt
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="live worker task for flock test",
            paths="live_part1.txt live_part2.txt",
            task_id="t_flock_work",
        )

        shared_home = self.tmp / "shared-flock-home"
        shared_home.mkdir(parents=True, exist_ok=True)
        # Plant an unknown directory name in work/ to verify it is skipped cleanly
        unknown_dir = shared_home / "work" / "unknown_dir_keep"
        unknown_dir.mkdir(parents=True, exist_ok=True)
        (unknown_dir / "keep.txt").write_text("keep\n", encoding="utf-8")

        worker_ready = self.tmp / "flock_worker.ready"
        review_ready = self.tmp / "flock_review.ready"
        worker_adapter = self.write_adapter(
            "flock_live_worker",
            f"""
echo "live-part1" > live_part1.txt
LOCK_RAW=$(git rev-parse --git-path index.lock)
case "$LOCK_RAW" in
    /*) LOCK_PATH="$LOCK_RAW" ;;
    *) LOCK_PATH="$PWD/$LOCK_RAW" ;;
esac
printf 'active-git-lock' > "$LOCK_PATH"
printf '%s\\n%s\\n%s\\n' "$$" "$PWD" "$LOCK_PATH" > "{worker_ready}.tmp"
mv "{worker_ready}.tmp" "{worker_ready}"
sleep 60
""",
        )
        review_adapter = self.write_adapter(
            "flock_live_review",
            f"""
printf '%s\\n%s\\n' "$$" "$PWD" > "{review_ready}.tmp"
mv "{review_ready}.tmp" "{review_ready}"
sleep 60
""",
        )

        # Spawn Runner 1 in a real separate OS process sharing shared_home (pool=2)
        cfg_path = self.tmp / "runner1_flock_cfg.json"
        cfg_path.write_text(
            json.dumps({
                "runner_dir": str(Path(runner.__file__).resolve().parent),
                "queue": self.url,
                "token": self.tok_a,
                "home": str(shared_home),
                "repo": str(self.repo),
                "worker_adapter": str(worker_adapter),
                "review_adapter": str(review_adapter),
            }),
            encoding="utf-8",
        )
        runner1_script = self.tmp / "run_runner1_flock.py"
        runner1_script.write_text(
            "import json, sys\n"
            "from types import SimpleNamespace\n"
            "cfg = json.loads(open(sys.argv[1], encoding='utf-8').read())\n"
            "sys.path.insert(0, cfg['runner_dir'])\n"
            "import runner\n"
            "args = SimpleNamespace(\n"
            "    queue=cfg['queue'],\n"
            "    token=cfg['token'],\n"
            "    providers=['vibe', 'claude'],\n"
            "    adapters={'vibe': cfg['worker_adapter']},\n"
            "    reviews={'claude': cfg['review_adapter']},\n"
            "    home=cfg['home'],\n"
            "    heartbeat=0.5,\n"
            "    idle=0.1,\n"
            "    pool=2,\n"
            "    arch=None,\n"
            "    tags=[],\n"
            "    opt_in_tags=[],\n"
            "    roles=None,\n"
            "    auth_checks={},\n"
            "    projects={\n"
            "        'sandbox': {\n"
            "            'path': cfg['repo'],\n"
            "            'roles': ['work', 'review'],\n"
            "            'acceptance_prefix': None,\n"
            "        }\n"
            "    },\n"
            "    projects_path=None,\n"
            "    allowed_remotes=None,\n"
            "    clone_dir=cfg['home'] + '/clones',\n"
            "    _defer_auto_load=True,\n"
            ")\n"
            "r = runner.Runner(args)\n"
            "r._capacity_short = lambda: None\n"
            "raise SystemExit(r.run(once=True))\n",
            encoding="utf-8",
        )

        p1 = subprocess.Popen(
            [sys.executable, str(runner1_script), str(cfg_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        adapter_pgids = []

        def _cleanup_procs():
            if p1.poll() is None:
                try:
                    os.kill(p1.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    p1.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
            for pgid in list(adapter_pgids):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
            for stream in (p1.stdout, p1.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        self.addCleanup(_cleanup_procs)

        ready_ok = _wait_for(
            lambda: worker_ready.exists() and review_ready.exists(),
            timeout=15.0,
        )
        if not ready_ok:
            _cleanup_procs()
            self.fail(
                "Runner 1 did not start both live attempts in time "
                f"(rc={p1.poll()}, worker_ready={worker_ready.exists()}, "
                f"review_ready={review_ready.exists()})"
            )

        w_lines = worker_ready.read_text(encoding="utf-8").splitlines()
        r_lines = review_ready.read_text(encoding="utf-8").splitlines()
        worker_pgid = int(w_lines[0].strip())
        worker_wt = Path(w_lines[1].strip())
        worker_index_lock = Path(w_lines[2].strip())
        worker_aid = worker_wt.name

        review_pgid = int(r_lines[0].strip())
        review_wt = Path(r_lines[1].strip())
        review_aid = review_wt.name
        adapter_pgids.extend([worker_pgid, review_pgid])

        worker_meta = shared_home / "attempts" / worker_aid / "checkpoint_meta.json"
        self.assertTrue(worker_wt.is_dir())
        self.assertTrue(review_wt.is_dir())
        self.assertTrue(worker_index_lock.exists())
        self.assertTrue(worker_meta.exists())

        # 3. Runner 2 shares the SAME --home while Runner 1 is alive
        finish_adapter = self.write_adapter(
            "flock_finish_worker",
            """
test -f live_part1.txt
echo "live-part2" > live_part2.txt
""",
        )
        r2 = self.make_runner(
            "flock_r2", self.tok_a, ["vibe"], {"vibe": finish_adapter},
            home=shared_home,
        )

        # Invalid attempt ids must be rejected by _attempt_lock
        for bad_id in ("../escape", "unknown_dir_keep", "worker_short", ""):
            with self.assertRaises(ValueError):
                with r2._attempt_lock(bad_id):
                    pass

        # Calling recover_orphaned_worktrees() AND run(once=True) while Runner 1 is alive
        # must leave BOTH live attempts completely untouched.
        r2.recover_orphaned_worktrees()
        self.assertEqual(r2.run(once=True), 0)

        self.assertTrue(review_wt.exists(), "live review_* worktree was deleted!")
        self.assertTrue(worker_wt.exists(), "live worker_* worktree was deleted!")
        self.assertTrue(worker_index_lock.exists(), "live worker index.lock was deleted!")
        self.assertTrue(worker_meta.exists(), "live worker checkpoint_meta.json was deleted!")
        self.assertEqual(
            (worker_wt / "live_part1.txt").read_text(encoding="utf-8").strip(),
            "live-part1",
        )
        self.assertTrue((unknown_dir / "keep.txt").exists())
        self.assertFalse((shared_home / "locks" / "attempt_unknown_dir_keep.lock").exists())

        t_work_live = self.store.get_task("t_flock_work")
        self.assertEqual(t_work_live["status"], "running")
        self.assertFalse(t_work_live["has_checkpoint"])
        self.assertEqual(self.store.get_task("t_flock_rev")["status"], "reviewing")

        # 4. Simulate Runner 1 crash via SIGKILL: kernel releases OS flock immediately
        # even while child adapters (which never inherited the O_CLOEXEC fd) still exist.
        os.kill(p1.pid, signal.SIGKILL)
        p1.wait(timeout=5.0)

        with r2._attempt_lock(worker_aid) as w_locked:
            self.assertTrue(w_locked, "worker flock was not released after Runner 1 SIGKILL")
        with r2._attempt_lock(review_aid) as r_locked:
            self.assertTrue(r_locked, "review flock was not released after Runner 1 SIGKILL")

        # Terminate sleeping adapter process groups cleanly before crash recovery runs git
        for pgid in adapter_pgids:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        adapter_pgids.clear()

        # 5. Now Runner 2 recovers the crashed worktrees and finishes t_flock_work
        self.assertEqual(r2.run(once=True), 0)
        self.assertFalse(review_wt.exists(), "crashed review_* worktree was not cleaned")
        self.assertFalse(worker_wt.exists(), "crashed worker_* worktree was not cleaned")
        self.assertFalse(worker_meta.exists(), "crashed checkpoint_meta.json was not cleaned")
        self.assertFalse(worker_index_lock.exists(), "stale index.lock was not cleaned")
        self.assertTrue((unknown_dir / "keep.txt").exists())

        t_work_done = self.store.get_task("t_flock_work")
        self.assertEqual(t_work_done["status"], "review_pending")
        check = self.apply_task_patch("t_flock_work")
        self.assertEqual((check / "live_part1.txt").read_text(encoding="utf-8").strip(), "live-part1")
        self.assertEqual((check / "live_part2.txt").read_text(encoding="utf-8").strip(), "live-part2")


if __name__ == "__main__":
    unittest.main()
