"""Behavioral acceptance test for budget.py, part 2b: waste estimate and burn proposal.
Run from the repo root: python3 -m unittest -v test_budget_waste
"""
import importlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.getcwd())

H = 3600.0
NOW = 1_800_000_000.0


def cfg(**over):
    workers = [
        {"name": "roll", "enabled": True, "reset": {"type": "rolling", "window_hours": 5, "est_calls": 10}},
        {"name": "roll2", "enabled": True, "reset": {"type": "rolling", "window_hours": 5, "est_calls": 10}},
        {"name": "off", "enabled": False, "reset": {"type": "rolling", "window_hours": 5, "est_calls": 10}},
        {"name": "noest", "enabled": True, "reset": {"type": "rolling", "window_hours": 5}},
        {"name": "cred", "enabled": True, "reset": {"type": "credits"}},
    ]
    return {"workers": workers, **over}


class WasteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FLEET_HOME"] = self.tmp.name
        import budget
        self.b = importlib.reload(budget)
        self.cfg = cfg()

    def tearDown(self):
        os.environ.pop("FLEET_HOME", None)
        self.tmp.cleanup()

    def ww(self, w, **kw):
        return self.b.would_waste(w, now=NOW, config=self.cfg, **kw)

    def burn(self, backlog, **kw):
        return self.b.propose_backlog_burn(backlog, now=NOW, config=self.cfg, **kw)

    def test_no_estimate_possible(self):
        self.assertIsNone(self.ww("cred"))
        self.assertIsNone(self.ww("noest"))
        self.assertIsNone(self.ww("ghost"))

    def test_idle_window_wastes_nothing(self):
        r = self.ww("roll")
        self.assertEqual(r["remaining_calls"], 10)
        self.assertIsNone(r["resets_at"])
        self.assertIsNone(r["hours_left"])
        self.assertFalse(r["wasting"])

    def test_window_about_to_reset(self):
        self.b.record("roll", 30, now=NOW - 4.5 * H)
        self.b.record("roll", 30, now=NOW - 1 * H)
        r = self.ww("roll")
        self.assertEqual(r["remaining_calls"], 8)
        self.assertAlmostEqual(r["resets_at"], NOW + 0.5 * H)
        self.assertAlmostEqual(r["hours_left"], 0.5)
        self.assertTrue(r["wasting"])

    def test_window_far_from_reset(self):
        self.b.record("roll", 30, now=NOW - 1 * H)
        r = self.ww("roll")
        self.assertAlmostEqual(r["hours_left"], 4.0)
        self.assertFalse(r["wasting"])
        self.assertTrue(self.ww("roll", horizon_hours=5)["wasting"])

    def test_calls_outside_window_ignored(self):
        self.b.record("roll", 30, now=NOW - 6 * H)
        self.b.record("roll", 30, now=NOW - 1 * H)
        r = self.ww("roll")
        self.assertEqual(r["remaining_calls"], 9)
        self.assertAlmostEqual(r["resets_at"], NOW + 4 * H)

    def test_exhausted_not_wasting(self):
        for i in range(12):
            self.b.record("roll", 1, now=NOW - 4.5 * H + i)
        r = self.ww("roll")
        self.assertEqual(r["remaining_calls"], 0)
        self.assertFalse(r["wasting"])

    def test_empty_backlog_proposes_nothing(self):
        self.b.record("roll", 30, now=NOW - 4.5 * H)
        self.assertEqual(self.burn([]), "")

    def test_nothing_wasting_proposes_nothing(self):
        self.b.record("roll", 30, now=NOW - 1 * H)
        self.assertEqual(self.burn(["task-a"]), "")

    def test_proposal_names_worker_and_real_backlog_capped(self):
        for i in range(7):
            self.b.record("roll", 1, now=NOW - 4.5 * H + i)
        backlog = [f"task-{i:02d}" for i in range(20)]
        out = self.burn(backlog)
        self.assertIn("roll", out)
        self.assertIn("task-00", out)
        self.assertIn("task-02", out)
        self.assertNotIn("task-03", out)  # only 3 calls remain

    def test_disabled_and_benched_excluded(self):
        for w in ("roll", "off"):
            self.b.record(w, 1, now=NOW - 4.5 * H)
        out = self.burn(["task-a"], benched=["roll"])
        self.assertEqual(out, "")

    def test_soonest_reset_first(self):
        self.b.record("roll", 1, now=NOW - 3.5 * H)   # resets in 1.5h
        self.b.record("roll2", 1, now=NOW - 4.5 * H)  # resets in 0.5h
        out = self.burn(["task-a"])
        names = [line.split(":", 1)[0] for line in out.splitlines() if ":" in line]
        self.assertIn("roll", names)
        self.assertIn("roll2", names)
        self.assertLess(names.index("roll2"), names.index("roll"))

    def test_proposal_spends_nothing(self):
        self.b.record("roll", 1, now=NOW - 4.5 * H)
        before = self.b.window_usage("roll", now=NOW, config=self.cfg)
        self.burn(["task-a", "task-b"])
        self.assertEqual(self.b.window_usage("roll", now=NOW, config=self.cfg), before)

    def test_shipped_config_safe(self):
        out = self.b.propose_backlog_burn(["task-a"], now=NOW)
        self.assertIsInstance(out, str)

    def test_ledger_api_unchanged(self):
        self.b.record("roll", 5, now=NOW)
        u = self.b.window_usage("roll", now=NOW, config=self.cfg)
        self.assertEqual((u["calls"], u["seconds"]), (1, 5))


if __name__ == "__main__":
    unittest.main()
