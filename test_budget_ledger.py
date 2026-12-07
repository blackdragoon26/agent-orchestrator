"""Behavioral acceptance test for budget.py, part 2a: the usage ledger.
Run from the repo root: python3 -m unittest -v test_budget_ledger
"""
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

CFG = {"workers": [
    {"name": "roll", "enabled": True, "reset": {"type": "rolling", "window_hours": 5}},
    {"name": "cred", "enabled": True, "reset": {"type": "credits"}},
    {"name": "plan", "enabled": True, "reset": {"type": "plan"}},
]}
H = 3600.0
NOW = 1_800_000_000.0


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FLEET_HOME"] = self.tmp.name
        import budget
        self.b = importlib.reload(budget)
        self.db = Path(self.tmp.name) / "budget.db"

    def tearDown(self):
        os.environ.pop("FLEET_HOME", None)
        self.tmp.cleanup()

    def use(self, w, now=NOW):
        return self.b.window_usage(w, now=now, config=CFG)

    def test_default_db_under_fleet_home(self):
        self.b.record("roll", 10, now=NOW)
        self.assertTrue(self.db.is_file())

    def test_empty(self):
        u = self.use("roll")
        self.assertEqual(u["calls"], 0)
        self.assertEqual(u["seconds"], 0)

    def test_rolling_window(self):
        self.b.record("roll", 30, now=NOW - 6 * H)    # outside 5h window
        self.b.record("roll", 20, now=NOW - 1 * H)    # inside
        self.b.record("roll", 5.5, now=NOW - 60)      # inside
        u = self.use("roll")
        self.assertEqual(u["calls"], 2)
        self.assertAlmostEqual(u["seconds"], 25.5)
        self.assertAlmostEqual(u["window_start"], NOW - 5 * H)

    def test_window_boundary_inclusive(self):
        self.b.record("roll", 1, now=NOW - 5 * H)
        self.assertEqual(self.use("roll")["calls"], 1)

    def test_future_records_excluded(self):
        self.b.record("roll", 7, now=NOW + 10)
        self.assertEqual(self.use("roll")["calls"], 0)

    def test_window_slides(self):
        self.b.record("roll", 10, now=NOW)
        self.assertEqual(self.use("roll", now=NOW + 4 * H)["calls"], 1)
        self.assertEqual(self.use("roll", now=NOW + 6 * H)["calls"], 0)

    def test_no_window_types_count_all_time(self):
        for w in ("cred", "plan"):
            self.b.record(w, 3, now=NOW - 1000 * H)
            self.b.record(w, 4, now=NOW - 1)
            u = self.use(w)
            self.assertEqual(u["calls"], 2, w)
            self.assertAlmostEqual(u["seconds"], 7)
            self.assertIsNone(u["window_start"])

    def test_unknown_worker_counts_all_time(self):
        self.b.record("ghost", 2, now=NOW - 100 * H)
        u = self.use("ghost")
        self.assertEqual(u["calls"], 1)
        self.assertIsNone(u["window_start"])

    def test_workers_isolated(self):
        self.b.record("roll", 10, now=NOW)
        self.assertEqual(self.use("cred")["calls"], 0)

    def test_kind_recorded_and_counted(self):
        self.b.record("roll", 10, kind="worker", now=NOW)
        self.b.record("roll", 4, kind="review", now=NOW)
        self.assertEqual(self.use("roll")["calls"], 2)

    def test_bad_input(self):
        for bad in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.b.record("roll", bad, now=NOW)
        with self.assertRaises(ValueError):
            self.b.record("", 1, now=NOW)
        self.assertEqual(self.use("roll")["calls"], 0)

    def test_explicit_db_path(self):
        other = Path(self.tmp.name) / "other.db"
        self.b.record("roll", 10, now=NOW, db_path=other)
        self.assertEqual(self.b.window_usage("roll", now=NOW, config=CFG, db_path=other)["calls"], 1)
        self.assertEqual(self.use("roll")["calls"], 0)

    def test_persists_across_processes(self):
        code = ("import sys; sys.path.insert(0, '.'); import budget; "
                f"budget.record('roll', 9, now={NOW})")
        subprocess.run([sys.executable, "-c", code], check=True, cwd=os.getcwd(),
                       env={**os.environ, "FLEET_HOME": self.tmp.name})
        self.assertEqual(self.use("roll")["calls"], 1)

    def test_shipped_config_loads(self):
        cfg = self.b.load_config()
        names = [w["name"] for w in cfg["workers"]]
        self.assertIn("codex", names)
        u = self.b.window_usage("codex", now=NOW)
        self.assertEqual(u["calls"], 0)

    def test_main_runs(self):
        r = subprocess.run([sys.executable, "budget.py"], cwd=os.getcwd(),
                           env={**os.environ, "FLEET_HOME": self.tmp.name},
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("codex", r.stdout)


if __name__ == "__main__":
    unittest.main()
