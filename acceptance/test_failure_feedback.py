"""Behavioral acceptance test: when the acceptance command fails, the failure reason (and so the
revision prompt) leads with the failing tests and their errors, then the output tail.
Run from the repo root: python3 -m unittest -v test_failure_feedback
"""
import importlib
import json
import os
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

UNITTEST_OUT = (
    "test_relative (test_mod.Cls.test_relative) ... FAIL\n"
    + "".join(f"noise before {i}\n" for i in range(40))
    + "======================================================================\n"
    "FAIL: test_relative (test_mod.Cls.test_relative) (text='try again in 45 minutes')\n"
    "----------------------------------------------------------------------\n"
    "Traceback (most recent call last):\n"
    '  File "test_mod.py", line 3, in test_relative\n'
    "    raise TypeError('indented, not a key line')\n"
    "AssertionError: None != 1796675580.0\n"
    "======================================================================\n"
    "ERROR: test_import (unittest.loader._FailedTest.test_import)\n"
    "ModuleNotFoundError: No module named 'test_x'\n"
    "----------------------------------------------------------------------\n"
    "Ran 59 tests in 49.691s\n"
    "\n"
    "FAILED (failures=1, errors=1)\n"
    + "".join(f"submitted task-{i} base=95bf82ce6b repo=/tmp/fleet-wt-noise/.fleet-test/repo\n"
              for i in range(300))
    + "NOISE-END\n")

KEY = ["FAIL: test_relative (test_mod.Cls.test_relative) (text='try again in 45 minutes')",
       "AssertionError: None != 1796675580.0",
       "ERROR: test_import (unittest.loader._FailedTest.test_import)",
       "ModuleNotFoundError: No module named 'test_x'"]


class FailureLinesTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)

    def test_unittest_output(self):
        self.assertEqual(self.f.failure_lines(UNITTEST_OUT), KEY)

    def test_pytest_summary(self):
        out = ("collected 3 items\n\ntests/test_a.py F.E\n"
               "=========================== short test summary info ============================\n"
               "FAILED tests/test_a.py::test_x - AssertionError: boom\n"
               "ERROR tests/test_b.py::test_y - ImportError: z\n"
               "========================= 1 failed, 1 passed, 1 error in 0.12s =================\n")
        self.assertEqual(self.f.failure_lines(out),
                         ["FAILED tests/test_a.py::test_x - AssertionError: boom",
                          "ERROR tests/test_b.py::test_y - ImportError: z"])

    def test_dotted_exception_and_duplicates(self):
        out = ("FAIL: test_a (m.C.test_a)\nAssertionError: x\nFAIL: test_a (m.C.test_a)\nAssertionError: x\n"
               "ERROR: test_b (m.C.test_b)\nsubprocess.CalledProcessError: Command 'x' returned 1\n")
        self.assertEqual(self.f.failure_lines(out),
                         ["FAIL: test_a (m.C.test_a)", "AssertionError: x", "ERROR: test_b (m.C.test_b)",
                          "subprocess.CalledProcessError: Command 'x' returned 1"])

    def test_nothing_recognised(self):
        for out in ("", "all good\n", "FAILED (failures=2)\nRan 3 tests\n", "    raise ValueError('x')\n"):
            with self.subTest(out=out):
                self.assertEqual(self.f.failure_lines(out), [])

    def test_bounded_and_fast(self):
        cases = ["".join(f"FAIL: test_{i} ({'x' * 1000})\n" for i in range(2000)),
                 "E" * 1_000_000, "FAIL: " + "y" * 1_000_000]
        for out in cases:
            with self.subTest(size=len(out)):
                start = time.time()
                got = self.f.failure_lines(out)
                self.assertLess(time.time() - start, 2.0)
                self.assertLessEqual(len(got), 30)
                self.assertTrue(all(len(line) <= 300 for line in got))
                self.assertLessEqual(sum(len(line) for line in got), 2400 + 30)


class FeedbackEndToEndTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="feedback-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        self.home, self.repo = t / "home", t / "repo"
        (t / "wt").mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        worker = t / "w.sh"
        worker.write_text("#!/usr/bin/env bash\n"
                          f'n=$(ls "{t}" | grep -c "^prompt_")\n'
                          f'cp "$2" "{t}/prompt_$n.txt"\n'
                          'echo "edit $n" >> "$1/app.txt"\n')
        review = t / "r.sh"
        review.write_text(f'#!/usr/bin/env bash\ntouch "{t}/reviewer_ran"\necho \'{{"verdict": "pass"}}\'\n')
        (t / "acc_out.txt").write_text(UNITTEST_OUT)
        (t / "acc.sh").write_text(f'#!/usr/bin/env bash\ncat "{t}/acc_out.txt"\nexit 1\n')
        (t / "hang.sh").write_text("#!/usr/bin/env bash\n"
                                   "echo 'FAIL: test_hang (m.C.test_hang)'\necho 'AssertionError: stuck'\n"
                                   "sleep 60\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                   ORCH_WORKER_CMD=str(worker), ORCH_REVIEW_CMD=str(review),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(t)))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def fleet(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=self.env,
                              capture_output=True, text=True, timeout=240)

    def run_task(self, acceptance, limit):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "edit app",
                       "--id", "f1", "--acceptance", acceptance, "--work-limit", str(limit))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.fleet("run")
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            status, fb = c.execute("SELECT status, last_feedback FROM tasks WHERE id='f1'").fetchone()
            reasons = [json.loads(v).get("reason", "") for (v,) in c.execute(
                "SELECT verdict FROM attempts WHERE task_id='f1' AND kind='review' AND verdict IS NOT NULL "
                "ORDER BY started")]
        self.assertEqual(status, "escalated", r.stdout + r.stderr)
        self.assertFalse((self.t / "reviewer_ran").exists(), "reviewer launched after a failed acceptance")
        return fb or "", reasons

    def test_failing_tests_lead_the_feedback(self):
        fb, reasons = self.run_task(f"bash {self.t / 'acc.sh'}", 120)
        self.assertEqual(len(reasons), 2)
        for text in [fb] + reasons:
            self.assertTrue(text.startswith("acceptance failed (exit 1)"), text[:80])
            for line in KEY:
                self.assertIn(line, text)
            self.assertIn("NOISE-END", text, "the output tail was dropped")
            self.assertLess(text.index(KEY[0]), text.index("NOISE-END"))
            self.assertLess(text.index(KEY[0]), text.index("submitted task-299"))
            self.assertLessEqual(len(text), 4000)
        prompt2 = (self.t / "prompt_1.txt").read_text()
        self.assertIn("REVISION", prompt2)
        for line in KEY:
            self.assertIn(line, prompt2)

    def test_timeout_keeps_what_was_printed(self):
        fb, reasons = self.run_task(f"bash {self.t / 'hang.sh'}", 4)
        self.assertTrue(fb.startswith("acceptance timed out after 4s"), fb[:80])
        self.assertIn("FAIL: test_hang (m.C.test_hang)", fb)
        self.assertIn("AssertionError: stuck", fb)
        self.assertIn("FAIL: test_hang (m.C.test_hang)", (self.t / "prompt_1.txt").read_text())


if __name__ == "__main__":
    unittest.main()
