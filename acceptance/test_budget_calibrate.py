"""Behavioral acceptance test: budget.py learns est_calls from recorded usage-limit hits.
Windows chain as in would_waste: a window opens at the first call made while none is
open and lasts window_hours. A limit hit belongs to the window it falls in; that
window's sample is the number of its calls with ts <= the limit time.
Run from the repo root: python3 -m unittest -v test_budget_calibrate
"""
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

H = 3600.0
NOW = 1_800_000_000.0
CFG = {"workers": [
    {"name": "roll", "enabled": True, "reset": {"type": "rolling", "window_hours": 5, "est_calls": 40}},
    {"name": "other", "enabled": True, "reset": {"type": "rolling", "window_hours": 5, "est_calls": 40}},
    {"name": "cred", "enabled": True, "reset": {"type": "credits"}},
]}


class CalibrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FLEET_HOME"] = self.tmp.name
        import budget
        self.b = importlib.reload(budget)

    def tearDown(self):
        os.environ.pop("FLEET_HOME", None)
        self.tmp.cleanup()

    def window(self, start_h_ago, calls, limit=True, worker="roll"):
        """`calls` calls one minute apart from start_h_ago, then a limit hit right after the last."""
        t0 = NOW - start_h_ago * H
        for i in range(calls):
            self.b.record(worker, 10, now=t0 + i * 60)
        if limit:
            self.b.record_limit(worker, now=t0 + calls * 60)

    def est(self, worker="roll"):
        return self.b.estimate_calls(worker, now=NOW, config=CFG)

    def test_no_data_uses_config(self):
        e = self.est()
        self.assertEqual(e["est_calls"], 40)
        self.assertEqual(e["source"], "config")
        self.assertEqual(e["samples"], [])

    def test_non_rolling_is_none(self):
        self.assertIsNone(self.est("cred"))

    def test_median_of_limit_windows(self):
        self.window(30, 30)
        self.window(20, 50)
        self.window(10, 44)
        e = self.est()
        self.assertEqual(e["source"], "limits")
        self.assertEqual(sorted(e["samples"]), [30, 44, 50])
        self.assertEqual(e["est_calls"], 44)

    def test_only_last_three_limit_windows(self):
        self.window(40, 10)
        self.window(30, 30)
        self.window(20, 50)
        self.window(10, 44)
        e = self.est()
        self.assertEqual(sorted(e["samples"]), [30, 44, 50])
        self.assertEqual(e["est_calls"], 44)

    def test_calls_after_limit_in_same_window_not_counted(self):
        self.window(10, 25)
        self.b.record("roll", 10, now=NOW - 10 * H + 40 * 60)   # same window, after the hit
        self.assertEqual(self.est()["samples"], [25])

    def test_no_limits_but_more_calls_than_config(self):
        self.window(20, 30, limit=False)
        self.window(2, 45, limit=False)
        e = self.est()
        self.assertEqual(e["source"], "observed")
        self.assertEqual(e["est_calls"], 45)

    def test_no_limits_fewer_calls_keeps_config(self):
        self.window(2, 12, limit=False)
        self.assertEqual(self.est()["source"], "config")
        self.assertEqual(self.est()["est_calls"], 40)

    def test_workers_isolated(self):
        self.window(10, 20, worker="other")
        self.assertEqual(self.est()["source"], "config")
        self.assertEqual(self.est("other")["est_calls"], 20)

    def test_old_history_ignored(self):
        self.window(24 * 10, 20)                                # older than the lookback
        self.assertEqual(self.est()["source"], "config")

    def test_would_waste_uses_estimate(self):
        self.window(10, 20)
        for i in range(5):
            self.b.record("roll", 10, now=NOW - 1 * H + i)
        r = self.b.would_waste("roll", now=NOW, config=CFG)
        self.assertEqual(r["est_calls"], 20)
        self.assertEqual(r["used_calls"], 5)
        self.assertEqual(r["remaining_calls"], 15)

    def test_record_limit_validates(self):
        with self.assertRaises(ValueError):
            self.b.record_limit("", now=NOW)

    def test_cli_calibrate_is_read_only(self):
        self.window(10, 33, worker="codex")
        db = Path(self.tmp.name) / "budget.db"
        before = db.read_bytes()
        r = subprocess.run([sys.executable, "budget.py", "calibrate"], cwd=os.getcwd(),
                           env={**os.environ}, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        line = next((l for l in r.stdout.splitlines() if l.split()[:1] == ["codex"]), "")
        self.assertIn("33", line, r.stdout)
        self.assertIn("limits", line, r.stdout)
        self.assertEqual(db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
