"""Behavioral acceptance test for the budget panel in status_page.py.
Run from the repo root: python3 -m unittest -v test_status_budget
"""
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())
CLEAN = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
CLEAN.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
              "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


class StatusBudgetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        self.home = self.t / "home"
        self.env = fleet_testenv.guard(self.t, {**CLEAN, "FLEET_HOME": str(self.home)})
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        repo = self.t / "repo"
        repo.mkdir()
        for a in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "c"]):
            subprocess.run(["git", *a], cwd=repo, env=CLEAN, check=True, capture_output=True)
        subprocess.run([sys.executable, str(ROOT / "fleet.py"), "submit", "--repo", str(repo), "--base", "HEAD",
                        "--task", "demo <task>", "--id", "demo"], env=self.env, check=True, capture_output=True)

    def record(self, worker, n, hours_ago):
        code = ("import sys, time; sys.path.insert(0, '.'); import budget\n"
                f"for i in range({n}): budget.record({worker!r}, 10, now=time.time() - {hours_ago} * 3600 + i)\n")
        subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env, check=True)

    def page(self):
        out = self.t / "out.html"
        r = subprocess.run([sys.executable, "status_page.py", str(out)], cwd=ROOT, env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return out.read_text()

    def panel(self, html):
        m = re.search(r'<section[^>]*id="budget"[^>]*>(.*?)</section>', html, re.S)
        self.assertIsNotNone(m, "no <section id=\"budget\"> in page")
        return m.group(1)

    def test_tasks_still_rendered(self):
        html = self.page()
        self.assertIn("demo", html)
        self.assertIn("demo &lt;task&gt;", html)

    def test_panel_lists_enabled_workers_with_usage(self):
        self.record("codex", 3, 1)
        p = self.panel(self.page())
        self.assertIn("codex", p)
        self.assertRegex(p, r'data-worker="codex"[^>]*data-calls="3"')
        self.assertRegex(p, r'data-worker="codex"[^>]*data-remaining="37"')

    def test_panel_flags_waste(self):
        self.record("codex", 2, 4.5)
        p = self.panel(self.page())
        self.assertRegex(p, r'data-worker="codex"[^>]*data-wasting="true"')

    def test_panel_with_empty_ledger(self):
        p = self.panel(self.page())
        self.assertRegex(p, r'data-worker="codex"[^>]*data-calls="0"')
        self.assertRegex(p, r'data-worker="codex"[^>]*data-wasting="false"')

    def test_ledger_untouched(self):
        self.record("codex", 1, 1)
        db = self.home / "budget.db"
        before = db.read_bytes()
        self.page()
        self.assertEqual(db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
