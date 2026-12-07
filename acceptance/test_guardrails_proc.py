"""Behavioral acceptance test: guardrails.is_excluded_process fails closed.
Run from the repo root: python3 -m unittest -v test_guardrails_proc
"""
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())


class ProcessFailClosedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Path(tmp.name) / "exclusions.json"
        os.environ["FLEET_EXCLUSIONS"] = str(self.cfg)
        self.addCleanup(os.environ.pop, "FLEET_EXCLUSIONS", None)
        import guardrails
        self.g = importlib.reload(guardrails)

    def test_missing_config_excludes_every_process(self):
        self.assertTrue(self.g.is_excluded_process("python3"))
        self.assertTrue(self.g.is_excluded_process(""))

    def test_invalid_json_excludes_every_process(self):
        self.cfg.write_text("{not json")
        self.assertTrue(self.g.is_excluded_process("python3"))

    def test_wrong_shape_excludes_every_process(self):
        self.cfg.write_text(json.dumps({"paths": [], "processes": "qemu-*"}))
        self.assertTrue(self.g.is_excluded_process("python3"))

    def test_valid_config_matches_patterns_only(self):
        self.cfg.write_text(json.dumps({"paths": [], "processes": ["qemu-*", "utm*"]}))
        self.assertTrue(self.g.is_excluded_process("qemu-system-aarch64"))
        self.assertTrue(self.g.is_excluded_process("utm"))
        self.assertFalse(self.g.is_excluded_process("python3"))

    def test_valid_empty_list_excludes_nothing(self):
        self.cfg.write_text(json.dumps({"paths": [], "processes": []}))
        self.assertFalse(self.g.is_excluded_process("python3"))


if __name__ == "__main__":
    unittest.main()
