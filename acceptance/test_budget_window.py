"""Behavioral acceptance test for budget.would_waste window chaining.
A usage window opens at the first call made while no window is open and lasts
window_hours; the next window opens at the first call at or after that reset.
Run from the repo root: python3 -m unittest -v test_budget_window
"""
import importlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.getcwd())

H = 3600.0
NOW = 1_800_000_000.0
CFG = {"workers": [
    {"name": "roll", "enabled": True, "reset": {"type": "rolling", "window_hours": 5, "est_calls": 10}},
]}


class WindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FLEET_HOME"] = self.tmp.name
        import budget
        self.b = importlib.reload(budget)

    def tearDown(self):
        os.environ.pop("FLEET_HOME", None)
        self.tmp.cleanup()

    def calls(self, *hours_ago):
        for h in hours_ago:
            self.b.record("roll", 1, now=NOW - h * H)

    def ww(self):
        return self.b.would_waste("roll", now=NOW, config=CFG)

    def test_continuous_use_chains_windows(self):
        self.calls(*[x / 2 for x in range(24, -1, -1)])   # every 30 min, 12h ago .. now
        r = self.ww()                                      # windows open at -12h, -7h, -2h
        self.assertAlmostEqual(r["resets_at"], NOW + 3 * H)
        self.assertEqual(r["used_calls"], 5)
        self.assertEqual(r["remaining_calls"], 5)
        self.assertFalse(r["wasting"])

    def test_new_window_after_gap(self):
        self.calls(6, 5.5, 0.5)                            # window -6h..-1h, then one at -0.5h
        r = self.ww()
        self.assertAlmostEqual(r["resets_at"], NOW + 4.5 * H)
        self.assertEqual(r["used_calls"], 1)

    def test_reset_boundary_opens_new_window(self):
        self.calls(6, 1)                                   # -1h is exactly the reset of the -6h window
        r = self.ww()
        self.assertAlmostEqual(r["resets_at"], NOW + 4 * H)
        self.assertEqual(r["used_calls"], 1)

    def test_elapsed_window_is_idle(self):
        self.calls(8, 7.5)
        r = self.ww()
        self.assertIsNone(r["resets_at"])
        self.assertEqual(r["used_calls"], 0)
        self.assertEqual(r["remaining_calls"], 10)
        self.assertFalse(r["wasting"])

    def test_single_window_unchanged(self):
        self.calls(4.5, 1)
        r = self.ww()
        self.assertAlmostEqual(r["resets_at"], NOW + 0.5 * H)
        self.assertEqual(r["used_calls"], 2)
        self.assertTrue(r["wasting"])


if __name__ == "__main__":
    unittest.main()
