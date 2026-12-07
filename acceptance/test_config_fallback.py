"""Behavioral acceptance test: config_validate accepts the "fallback" worker flag.
Run from the repo root: python3 -m unittest -v test_config_fallback
"""
import copy
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

WORKERS = {"workers": [
    {"name": "a", "enabled": True, "drain": True, "worker": "workers/a.sh",
     "reset": {"type": "rolling", "window_hours": 5, "est_calls": 40}},
    {"name": "b", "enabled": True, "fallback": True, "worker": "workers/a.sh",
     "reset": {"type": "credits"}},
]}
EXCL = {"paths": ["/etc"], "processes": [], "placeholders": []}


class FallbackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "config").mkdir()
        (self.root / "workers").mkdir()
        (self.root / "workers" / "a.sh").write_text("#!/bin/bash\n")
        import config_validate
        self.v = importlib.reload(config_validate)

    def check(self, mutate=None):
        w = copy.deepcopy(WORKERS)
        if mutate:
            mutate(w)
        (self.root / "config" / "workers.json").write_text(json.dumps(w))
        (self.root / "config" / "exclusions.json").write_text(json.dumps(EXCL))
        return self.v.validate(self.root)

    def test_fallback_true_accepted(self):
        self.assertEqual(self.check(), [])

    def test_fallback_false_accepted(self):
        self.assertEqual(self.check(lambda w: w["workers"][1].update(fallback=False)), [])

    def test_fallback_must_be_bool(self):
        problems = self.check(lambda w: w["workers"][1].update(fallback="yes"))
        self.assertTrue(any("fallback" in p for p in problems), problems)

    def test_drain_and_fallback_together_rejected(self):
        problems = self.check(lambda w: w["workers"][0].update(fallback=True))
        self.assertTrue(any("fallback" in p for p in problems), problems)

    def test_unknown_key_still_rejected(self):
        problems = self.check(lambda w: w["workers"][1].update(fallbak=True))
        self.assertTrue(problems)

    def test_repo_config_still_valid(self):
        self.assertEqual(self.v.validate(Path(os.getcwd())), [])


if __name__ == "__main__":
    unittest.main()
