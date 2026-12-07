"""Behavioral acceptance test for guardrails.py (see DESIGN.md 'Guardrails / exclusions').
Run from the repo root: python3 -m unittest -v test_guardrails
"""
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())
REPO = Path(os.getcwd())


class GuardrailsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(os.path.realpath(self.tmp.name))
        (self.t / "secret").mkdir()
        (self.t / "secretx").mkdir()
        (self.t / "allowed").mkdir()
        (self.t / "home" / "Job").mkdir(parents=True)
        (self.t / "allowed" / "link").symlink_to(self.t / "secret")
        self.cfg = self.t / "exclusions.json"
        self.cfg.write_text(json.dumps({
            "paths": [str(self.t / "secret"), "~/Job"],
            "processes": ["qemu-*", "utm*"],
            "placeholders": [],
        }))
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.t / "home")
        os.environ["FLEET_EXCLUSIONS"] = str(self.cfg)
        import guardrails
        self.g = importlib.reload(guardrails)

    def tearDown(self):
        os.environ.pop("FLEET_EXCLUSIONS", None)
        if self.old_home is not None:
            os.environ["HOME"] = self.old_home
        self.tmp.cleanup()

    def test_prefix_by_component(self):
        self.assertTrue(self.g.is_excluded_path(str(self.t / "secret")))
        self.assertTrue(self.g.is_excluded_path(str(self.t / "secret" / "a" / "b")))
        self.assertFalse(self.g.is_excluded_path(str(self.t / "secretx" / "a")))
        self.assertFalse(self.g.is_excluded_path(str(self.t / "allowed" / "a")))

    def test_dotdot_resolved(self):
        self.assertTrue(self.g.is_excluded_path(str(self.t / "allowed" / ".." / "secret" / "f")))

    def test_symlink_followed(self):
        self.assertTrue(self.g.is_excluded_path(str(self.t / "allowed" / "link" / "f")))

    def test_tilde_in_config_expands_to_home(self):
        self.assertTrue(self.g.is_excluded_path(str(self.t / "home" / "Job" / "x")))
        self.assertTrue(self.g.is_excluded_path("~/Job/x"))

    def test_assert_allowed(self):
        self.g.assert_allowed(str(self.t / "allowed" / "ok"))
        with self.assertRaises(PermissionError) as cm:
            self.g.assert_allowed(str(self.t / "secret" / "f"))
        self.assertIn("secret", str(cm.exception))

    def test_processes(self):
        self.assertTrue(self.g.is_excluded_process("qemu-system-aarch64"))
        self.assertTrue(self.g.is_excluded_process("utm"))
        self.assertFalse(self.g.is_excluded_process("python3"))

    def _broken(self, content):
        if content is None:
            self.cfg.unlink()
        else:
            self.cfg.write_text(content)
        self.g = importlib.reload(self.g)
        self.assertTrue(self.g.is_excluded_path(str(self.t / "allowed" / "ok")))
        with self.assertRaises(PermissionError):
            self.g.assert_allowed(str(self.t / "allowed" / "ok"))

    def test_fail_closed_missing(self):
        self._broken(None)

    def test_fail_closed_invalid_json(self):
        self._broken("{not json")

    def test_fail_closed_wrong_shape(self):
        self._broken(json.dumps({"paths": "not-a-list"}))


class ShippedConfigTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("FLEET_EXCLUSIONS", None)
        import guardrails
        self.g = importlib.reload(guardrails)
        self.cfg = json.loads((REPO / "config" / "exclusions.json").read_text())

    def test_seed_paths(self):
        for p in ("/mnt/backup", "/etc", "/boot", "~/.ssh", "~/.config/gh", "~/Job"):
            self.assertIn(p, self.cfg["paths"])

    def test_mac_placeholders_labelled(self):
        blob = json.dumps(self.cfg["placeholders"]).lower()
        self.assertIn("protected mac work folder", blob)
        self.assertIn("protected mac vm", blob)

    def test_default_config_enforced(self):
        self.assertTrue(self.g.is_excluded_path("/etc/passwd"))
        self.assertTrue(self.g.is_excluded_path("~/.ssh/id_ed25519"))
        self.assertFalse(self.g.is_excluded_path("/etcetera/x"))
        self.assertFalse(self.g.is_excluded_path(str(REPO / "fleet.py")))


if __name__ == "__main__":
    unittest.main()
