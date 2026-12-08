"""Behavioral acceptance test: memory.py file modes, lesson cleaning and length cap.
Run from the repo root: python3 -m unittest -v test_memory_hardening
"""
import importlib
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())


class MemoryHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "mem"
        os.environ["FLEET_MEMORY_DIR"] = str(self.root)
        self.old_umask = os.umask(0o022)
        import memory
        self.m = importlib.reload(memory)

    def tearDown(self):
        os.umask(self.old_umask)
        os.environ.pop("FLEET_MEMORY_DIR", None)
        self.tmp.cleanup()

    def mode(self, *parts):
        return stat.S_IMODE(os.stat(self.root.joinpath(*parts)).st_mode)

    def lesson_texts(self):
        lines = (self.root / "p" / "lessons.md").read_text().splitlines()
        return [l.split(" ", 2)[2] for l in lines if l.strip()]

    def test_created_files_not_executable(self):
        self.m.get_brief("p")
        self.m.append_lesson("p", "x")
        for f in ("brief.md", "lessons.md"):
            with self.subTest(file=f):
                self.assertEqual(self.mode("p", f), 0o644)

    def test_ansi_and_control_characters_removed(self):
        self.m.append_lesson("p", "red \x1b[31mALERT\x1b[0m bell\x07 osc \x1b]0;title\x07 nul\x00 del\x7f c1\x9b tab\there")
        text = self.lesson_texts()[0]
        for bad in ("\x1b", "\x07", "\x00", "\x7f", "\x9b", "[31m", "[0m", "0;title"):
            self.assertNotIn(bad, text)
        for good in ("red", "ALERT", "bell", "osc", "nul", "del", "c1", "tab here"):
            self.assertIn(good, text)

    def test_unicode_text_kept(self):
        self.m.append_lesson("p", "café — résumé 你好")
        self.assertEqual(self.lesson_texts()[0], "café — résumé 你好")

    def test_long_lesson_capped(self):
        self.m.append_lesson("p", "START " + "y" * 20000 + " END")
        text = self.lesson_texts()[0]
        self.assertLessEqual(len(text), 1000)
        self.assertTrue(text.startswith("START "))
        self.assertTrue(text.endswith("..."))

    def test_short_lesson_unchanged(self):
        self.m.append_lesson("p", "plain lesson, nothing odd")
        self.assertEqual(self.lesson_texts()[0], "plain lesson, nothing odd")

    def test_context_cleans_hand_edited_lessons(self):
        d = self.root / "p"
        d.mkdir(parents=True)
        (d / "lessons.md").write_text("- 2026-01-01T00:00:00Z old \x1b[1mbold\x1b[0m lesson\x07\n")
        ctx = self.m.context_for("p")
        self.assertIn("bold", ctx)
        self.assertNotIn("\x1b", ctx)
        self.assertNotIn("\x07", ctx)


if __name__ == "__main__":
    unittest.main()
