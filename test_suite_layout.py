"""The suite itself must be runnable: one name per test file, and every file
imports on a python without the optional TUI packages."""
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

#: Hides rich and textual from a child python, whatever is installed here.
HIDE_TUI = """
import importlib, sys
class Hide:
    def __init__(self, finder):
        self.finder = finder
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("rich", "textual"):
            return None
        return self.finder.find_spec(name, path, target)
sys.meta_path[:] = [Hide(finder) for finder in sys.meta_path]
sys.path.insert(0, ".")
for name in sys.argv[1:]:
    importlib.import_module(name)
"""


class SuiteLayoutTest(unittest.TestCase):
    def test_no_two_test_files_share_a_name(self):
        # Two files with one module name break a plain pytest run.
        names = collections.Counter(
            p.name for p in ROOT.rglob("test_*.py")
            if not any(part.startswith(".") for part in p.relative_to(ROOT).parts))
        self.assertEqual([n for n, count in names.items() if count > 1], [])

    def test_every_tui_test_file_imports_without_textual(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1")
            env.pop("FLEET_TUI_VENV", None)
            env.pop("FLEET_REQUIRE_TEXTUAL", None)
            files = [p for p in sorted(ROOT.glob("test_*.py"))
                     if "fleet_tui" in p.read_text(encoding="utf-8")]
            self.assertTrue(files)
            # each alone, then all in one process as a full run loads them
            names = [p.stem for p in files]
            for group in [[name] for name in names] + [names]:
                with self.subTest(group[0] if len(group) == 1 else "all together"):
                    r = subprocess.run([sys.executable, "-c", HIDE_TUI] + group,
                                       cwd=ROOT, env=env, capture_output=True,
                                       text=True, timeout=120)
                    self.assertEqual(r.returncode, 0, r.stderr[-600:])


class AgentBriefTest(unittest.TestCase):
    """What every Claude session in this repo is told has to be true."""

    def test_claude_md_is_short_and_names_only_real_files(self):
        text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 20)
        names = re.findall(r"`((?:[\w-]+/)*[\w-]+\.(?:py|md)|bin/fleet|workers/)`", text)
        self.assertTrue(names)
        for name in names:
            self.assertTrue((ROOT / name).exists(), name)

    def test_the_old_system_is_not_preapproved(self):
        settings = json.loads(
            (ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual([rule for rule in settings["permissions"]["allow"]
                          if "fleet.py" in rule], [])


if __name__ == "__main__":
    unittest.main()
