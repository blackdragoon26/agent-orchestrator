"""Behavioral acceptance test for memory.py (see DESIGN.md 'Per-project memory').
Run from the repo root: python3 -m unittest -v test_memory
"""
import importlib
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

LESSON_RE = re.compile(r"^- \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\S* (?P<text>.*)$")


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "mem"
        os.environ["FLEET_MEMORY_DIR"] = str(self.root)
        import memory
        self.m = importlib.reload(memory)

    def tearDown(self):
        os.environ.pop("FLEET_MEMORY_DIR", None)
        self.tmp.cleanup()

    def test_new_brief_is_template(self):
        text = self.m.get_brief("proj")
        f = self.root / "proj" / "brief.md"
        self.assertTrue(f.is_file())
        self.assertEqual(f.read_text(), text)
        for h in ("## Goals", "## Conventions", "## Never"):
            self.assertIn(h, text)

    def test_existing_brief_never_overwritten(self):
        d = self.root / "proj"
        d.mkdir(parents=True)
        (d / "brief.md").write_text("my own brief\n")
        self.assertEqual(self.m.get_brief("proj"), "my own brief\n")
        self.assertEqual((d / "brief.md").read_text(), "my own brief\n")

    def test_append_lesson_one_line_each(self):
        self.m.append_lesson("proj", "first lesson")
        self.m.append_lesson("proj", "second\nlesson\r\nwith newlines")
        lines = (self.root / "proj" / "lessons.md").read_text().splitlines()
        lines = [l for l in lines if l.strip()]
        self.assertEqual(len(lines), 2, lines)
        texts = []
        for l in lines:
            mt = LESSON_RE.match(l)
            self.assertIsNotNone(mt, l)
            texts.append(mt.group("text"))
        self.assertEqual(texts[0], "first lesson")
        self.assertNotIn("\n", texts[1])
        self.assertIn("second", texts[1])
        self.assertIn("with newlines", texts[1])

    def test_bad_project_names_rejected(self):
        for bad in ("", ".", "..", "a/b", "../escape", "/abs"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.m.get_brief(bad)
                with self.assertRaises(ValueError):
                    self.m.append_lesson(bad, "x")
        self.assertFalse((Path(self.tmp.name) / "escape").exists())

    def test_read_all_brief_then_lessons(self):
        self.m.get_brief("proj")
        self.m.append_lesson("proj", "a lesson")
        out = self.m.read_all("proj")
        self.assertIn("## Goals", out)
        self.assertIn("a lesson", out)
        self.assertLess(out.index("## Goals"), out.index("a lesson"))

    def test_context_for_keeps_newest_within_budget(self):
        self.m.get_brief("proj")
        for i in range(200):
            self.m.append_lesson("proj", f"lesson-number-{i:03d} " + "x" * 40)
        ctx = self.m.context_for("proj", max_bytes=2000)
        self.assertLessEqual(len(ctx.encode("utf-8")), 2000)
        self.assertIn("## Goals", ctx)
        self.assertIn("lesson-number-199", ctx)
        self.assertNotIn("lesson-number-000", ctx)

    def test_backslash_name_allowed(self):
        self.m.append_lesson("a\\b", "ok")
        self.assertTrue((self.root / "a\\b" / "lessons.md").is_file())

    def test_lessons_without_trailing_newline(self):
        d = self.root / "proj"
        d.mkdir(parents=True)
        (d / "lessons.md").write_text("- 2026-01-01T00:00:00Z hand edited")
        self.m.append_lesson("proj", "new one")
        lines = (d / "lessons.md").read_text().splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(lines[1].endswith("new one"))

    def test_symlinked_project_dir_refused(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "evil").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.m.append_lesson("evil", "x")
        with self.assertRaises(ValueError):
            self.m.get_brief("evil")
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_files_refused(self):
        outside = Path(self.tmp.name) / "outside.md"
        outside.write_text("keep\n")
        d = self.root / "proj"
        d.mkdir(parents=True)
        (d / "lessons.md").symlink_to(outside)
        (d / "brief.md").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.m.append_lesson("proj", "x")
        with self.assertRaises(ValueError):
            self.m.get_brief("proj")
        self.assertEqual(outside.read_text(), "keep\n")

    def test_context_for_skips_oversized_lesson(self):
        self.m.get_brief("proj")
        self.m.append_lesson("proj", "old-small-lesson")
        self.m.append_lesson("proj", "mid-small-lesson")
        with open(self.root / "proj" / "lessons.md", "a") as f:     # hand-written; append_lesson caps length
            f.write("- 2026-01-01T00:00:00Z huge " + "y" * 5000 + "\n")
        ctx = self.m.context_for("proj", max_bytes=1500)
        self.assertLessEqual(len(ctx.encode("utf-8")), 1500)
        self.assertNotIn("yyyy", ctx)
        self.assertIn("old-small-lesson", ctx)
        self.assertIn("mid-small-lesson", ctx)
        self.assertLess(ctx.index("old-small-lesson"), ctx.index("mid-small-lesson"))

    def test_projects_are_isolated(self):
        self.m.append_lesson("one", "only in one")
        self.assertNotIn("only in one", self.m.read_all("two"))


if __name__ == "__main__":
    unittest.main()
