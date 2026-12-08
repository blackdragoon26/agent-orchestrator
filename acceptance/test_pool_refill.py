"""Behavioral acceptance test: in pool mode an idle worker thread picks up a task queued
while another thread is still busy, instead of exiting until the whole pass ends.
Run from the repo root: python3 -m unittest -v test_pool_refill
"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())


def wait_for(pred, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


class PoolRefillTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="refill-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        self.events = self.t / "events.log"
        (self.t / "wt").mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        worker = self.t / "w.sh"
        worker.write_text(
            "#!/usr/bin/env bash\n"
            "name=$(grep -o 'TASK-[A-Z]*' \"$2\" | head -1)\n"
            f'echo "$(date +%s.%N) start $name" >> "{self.events}"\n'
            "if grep -q SLOW \"$2\"; then sleep 8; fi\n"
            "echo x > \"$1/f\"\n"
            f'echo "$(date +%s.%N) end $name" >> "{self.events}"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), FLEET_MEMORY_DIR=str(self.t / "mem"),
                   TMPDIR=str(self.t / "wt"), ORCH_WORKER_CMD=str(worker),
                   ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(self.t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def submit(self, tid, text):
        r = subprocess.run([sys.executable, str(ROOT / "fleet.py"), "submit", "--repo", str(self.repo), "--base", "HEAD",
                            "--task", text, "--work-limit", "60", "--id", tid],
                           cwd=self.t, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def start(self, *args):
        p = subprocess.Popen([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def times(self):
        out = {}
        for line in self.events.read_text().splitlines() if self.events.exists() else []:
            ts, what, name = line.split()
            out.setdefault((what, name), float(ts))
        return out

    def status(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]

    def test_task_queued_mid_pass_starts_before_busy_thread_finishes(self):
        self.submit("a", "TASK-SLOW SLOW edit")
        p = self.start("run", "--pool", "2")
        self.assertTrue(wait_for(lambda: ("start", "TASK-SLOW") in self.times()), "slow task never started")
        time.sleep(2)                                    # the other thread has found nothing and gone idle
        self.submit("b", "TASK-FAST edit")
        self.assertEqual(p.wait(timeout=60), 0)
        t = self.times()
        self.assertIn(("start", "TASK-FAST"), t, "task queued mid-pass never ran")
        self.assertLess(t[("start", "TASK-FAST")], t[("end", "TASK-SLOW")],
                        "task queued mid-pass waited for the busy thread")
        self.assertEqual((self.status("a"), self.status("b")), ("ready", "ready"))

    def test_pass_still_ends_when_everything_is_done(self):
        self.submit("a", "TASK-ONE edit")
        self.submit("b", "TASK-TWO edit")
        start = time.time()
        p = self.start("run", "--pool", "3")
        self.assertEqual(p.wait(timeout=60), 0)
        self.assertLess(time.time() - start, 45)
        self.assertEqual((self.status("a"), self.status("b")), ("ready", "ready"))

    def test_each_task_claimed_once(self):
        for i in range(5):
            self.submit(f"t{i}", f"TASK-N{'ABCDE'[i]} edit")
        p = self.start("run", "--pool", "3")
        self.assertEqual(p.wait(timeout=90), 0)
        starts = [l for l in self.events.read_text().splitlines() if " start " in l]
        self.assertEqual(len(starts), 5, starts)

    def test_sigterm_while_threads_idle(self):
        self.submit("a", "TASK-SLOW SLOW edit")
        p = self.start("run", "--pool", "3")
        self.assertTrue(wait_for(lambda: ("start", "TASK-SLOW") in self.times()))
        time.sleep(2)
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=30)
        leftovers = [x for x in (self.t / "wt").iterdir() if x.name.startswith("fleet-wt-")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
