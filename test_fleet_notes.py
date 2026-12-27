"""Behavioral acceptance test for fleet_notes.py: notes on worker1 only.

Run from the repo root: python3 -m unittest -v test_fleet_notes
"""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

import fleet_notes


class NotesTestCase(unittest.TestCase):
    """A throwaway home plus an empty cockpit-projects folder per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.projects = self.root / "cockpit-projects"
        self.projects.mkdir()

    # helpers -----------------------------------------------------------

    def notes(self):
        return self.home / "notes"

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def seed(self, project, content, name="NOTES.md"):
        folder = self.projects / project
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def read(self, scope):
        return fleet_notes.read_notes(self.home, scope,
                                      cockpit_projects_dir=self.projects)

    def write(self, scope, content):
        return fleet_notes.write_notes(self.home, scope, content)

    def scopes(self, projects=None):
        return fleet_notes.list_scopes(self.home, projects,
                                       cockpit_projects_dir=self.projects)

    def propose(self, scope, text, **kwargs):
        return fleet_notes.propose_suggestion(self.home, scope, text, **kwargs)


class NotesDirTest(NotesTestCase):
    def test_notes_dir_is_private_and_a_real_directory(self):
        path = fleet_notes.notes_dir(self.home)
        self.assertEqual(path, self.notes())
        self.assertTrue(path.is_dir())
        self.assertFalse(path.is_symlink())
        self.assertEqual(self.mode(path), 0o700)

    def test_notes_dir_creates_a_missing_home(self):
        home = self.root / "deep" / "deeper" / "home"
        path = fleet_notes.notes_dir(home)
        self.assertEqual(path, home / "notes")
        self.assertEqual(self.mode(path), 0o700)

    def test_notes_dir_tightens_loose_permissions(self):
        (self.home / "notes").mkdir(mode=0o755)
        fleet_notes.notes_dir(self.home)
        self.assertEqual(self.mode(self.notes()), 0o700)

    def test_concurrent_first_use_creates_the_folder_once(self):
        home = self.root / "brand-new" / "home"
        count = 12
        barrier = threading.Barrier(count)
        results = []
        errors = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(10)
                path = fleet_notes.notes_dir(home)
            except BaseException as exc:  # FileExistsError and friends
                with lock:
                    errors.append(exc)
                return
            with lock:
                results.append(path)

        threads = [threading.Thread(target=worker) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(results, [home / "notes"] * count)
        self.assertEqual(self.mode(home / "notes"), 0o700)

    def test_a_symlinked_notes_dir_is_refused(self):
        real = self.root / "elsewhere"
        real.mkdir()
        os.symlink(real, self.notes())
        with self.assertRaises(ValueError):
            fleet_notes.notes_dir(self.home)
        with self.assertRaises(ValueError):
            self.write("global", "x")

    def test_a_notes_file_where_the_folder_belongs_is_refused(self):
        self.notes().write_text("not a directory\n")
        with self.assertRaises(ValueError):
            fleet_notes.notes_dir(self.home)

    def test_notes_dir_needs_a_home(self):
        with self.assertRaises(ValueError):
            fleet_notes.notes_dir("")
        with self.assertRaises(ValueError):
            fleet_notes.notes_dir(None)


class WriteReadTest(NotesTestCase):
    def test_project_and_global_notes_roundtrip(self):
        self.assertEqual(self.write("hami", "scenario 3 is slow"),
                         "scenario 3 is slow\n")
        self.assertEqual(self.read("hami"), "scenario 3 is slow\n")
        self.assertEqual(self.write("global", "lease twice before retrying"),
                         "lease twice before retrying\n")
        self.assertEqual(self.read("global"), "lease twice before retrying\n")
        self.assertEqual(self.mode(self.notes() / "hami.md"), 0o600)
        self.assertEqual(self.mode(self.notes() / "_global.md"), 0o600)

    def test_global_scope_lives_in_its_own_file(self):
        self.write("global", "shared")
        self.assertEqual(fleet_notes.note_path(self.home, "global"),
                         self.notes() / "_global.md")
        self.assertEqual(fleet_notes.note_path(self.home, "hami"),
                         self.notes() / "hami.md")
        self.assertEqual(sorted(p.name for p in self.notes().iterdir()),
                         [".notes.lock", "_global.md"])

    def test_reading_a_missing_note_is_empty(self):
        self.assertEqual(self.read("hami"), "")
        self.assertEqual(self.read("global"), "")
        self.assertFalse((self.notes() / "hami.md").exists())
        self.assertFalse((self.notes() / "_global.md").exists())

    def test_first_write_creates_the_notes_dir(self):
        self.assertFalse(self.notes().exists())
        self.write("hami", "note")
        self.assertEqual(self.mode(self.notes()), 0o700)
        self.assertEqual(self.mode(self.notes() / "hami.md"), 0o600)

    def test_empty_write_is_an_empty_note(self):
        self.assertEqual(self.write("hami", ""), "")
        self.assertEqual((self.notes() / "hami.md").read_bytes(), b"")
        self.assertEqual(self.read("hami"), "")

    def test_one_trailing_newline_is_added_and_never_two(self):
        self.assertEqual(self.write("hami", "line"), "line\n")
        self.assertEqual(self.write("hami", "line\n"), "line\n")
        self.assertEqual((self.notes() / "hami.md").read_bytes(), b"line\n")

    def test_multiline_and_non_ascii_text_survives(self):
        text = "café — naïve\nsecond line\n\n- bullet ✓"
        written = self.write("hami", text)
        self.assertEqual(written, text + "\n")
        self.assertEqual(self.read("hami"), text + "\n")

    def test_written_files_are_replaced_not_appended_to(self):
        self.write("hami", "old content")
        self.write("hami", "new")
        self.assertEqual(self.read("hami"), "new\n")


class ValidationTest(NotesTestCase):
    def test_accepted_scopes(self):
        for name in ("global", "hami", "a", "A1", "a.b_c-d", "x" * 64):
            with self.subTest(scope=name):
                self.assertEqual(fleet_notes.validate_scope(name), name)

    def test_refused_scopes(self):
        for name in ("", " ", ".", "..", "a/b", "a\\b", "a\x00b", "_global",
                     "_hidden", ".hidden", "-dash", "x" * 65, "a b", "a\nb"):
            with self.subTest(scope=name):
                with self.assertRaises(ValueError):
                    fleet_notes.validate_scope(name)
        with self.assertRaises(ValueError):
            fleet_notes.validate_scope(None)
        with self.assertRaises(ValueError):
            fleet_notes.validate_scope(7)

    def test_traversal_never_reaches_outside_the_notes_dir(self):
        for name in ("../escape", "..", ".", "sub/dir", "a\\b", "_global"):
            with self.subTest(scope=name):
                with self.assertRaises(ValueError):
                    self.write(name, "x")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ["cockpit-projects", "home"])

    def test_a_symlinked_note_file_is_refused(self):
        target = self.root / "outside.md"
        target.write_text("repo content\n", encoding="utf-8")
        fleet_notes.notes_dir(self.home)
        os.symlink(target, self.notes() / "hami.md")

        with self.assertRaises(ValueError):
            fleet_notes.note_path(self.home, "hami")
        with self.assertRaises(ValueError):
            self.read("hami")
        with self.assertRaises(ValueError):
            self.write("hami", "written through the link")
        self.assertEqual(target.read_text(encoding="utf-8"), "repo content\n")

    def test_a_directory_where_the_note_belongs_is_refused(self):
        fleet_notes.notes_dir(self.home)
        (self.notes() / "hami.md").mkdir()
        with self.assertRaises(ValueError):
            self.read("hami")

    def test_a_symlinked_lock_file_is_refused(self):
        fleet_notes.notes_dir(self.home)
        target = self.root / "elsewhere.lock"
        target.write_text("")
        os.symlink(target, self.notes() / ".notes.lock")
        with self.assertRaises(ValueError):
            self.write("global", "x")

    def test_nul_bytes_are_refused_by_write_notes(self):
        with self.assertRaises(ValueError):
            self.write("hami", "before\x00after")
        self.assertFalse((self.notes() / "hami.md").exists())

    def test_lone_surrogates_are_refused_by_write_notes(self):
        with self.assertRaises(ValueError):
            self.write("hami", "bad \ud800 text")
        with self.assertRaises(ValueError):
            self.write("hami", "bad \udcff text")
        self.assertFalse((self.notes() / "hami.md").exists())

    def test_nul_bytes_and_surrogates_are_refused_by_propose_suggestion(self):
        with self.assertRaises(ValueError):
            self.propose("hami", "before\x00after")
        with self.assertRaises(ValueError):
            self.propose("hami", "bad \ud800 text")
        with self.assertRaises(ValueError):
            self.propose("hami", "fine", reason="bad \ud800 reason")
        with self.assertRaises(ValueError):
            self.propose("hami", "fine", reason="nul \x00 reason")
        with self.assertRaises(ValueError):
            self.propose("hami", "fine", author="bad \udfff author")
        self.assertEqual(fleet_notes.list_suggestions(self.home), [])

    def test_propose_suggestion_validates_scope_mode_and_text(self):
        with self.assertRaises(ValueError):
            self.propose("../hami", "text")
        with self.assertRaises(ValueError):
            self.propose("_global", "text")
        with self.assertRaises(ValueError):
            self.propose("hami", "text", mode="prepend")
        with self.assertRaises(ValueError):
            self.propose("hami", "")
        with self.assertRaises(ValueError):
            self.propose("hami", "   \n\t ")
        with self.assertRaises(ValueError):
            self.propose("hami", None)
        self.assertEqual(fleet_notes.list_suggestions(self.home), [])

    def test_write_notes_rejects_a_non_string(self):
        with self.assertRaises(ValueError):
            self.write("hami", b"bytes\n")
        with self.assertRaises(ValueError):
            self.write("hami", None)


class SeedTest(NotesTestCase):
    def test_first_read_copies_the_project_notes(self):
        source = self.seed("hami", "first version notes\n")
        self.assertEqual(self.read("hami"), "first version notes\n")
        self.assertEqual((self.notes() / "hami.md").read_text(encoding="utf-8"),
                         "first version notes\n")
        self.assertEqual(self.mode(self.notes() / "hami.md"), 0o600)
        self.assertEqual(source.read_text(encoding="utf-8"), "first version notes\n")

    def test_a_later_edit_is_never_overwritten_by_the_seed(self):
        source = self.seed("hami", "seed text\n")
        self.assertEqual(self.read("hami"), "seed text\n")
        self.write("hami", "edited by a person")
        source.write_text("seed changed later\n", encoding="utf-8")
        self.assertEqual(self.read("hami"), "edited by a person\n")
        self.assertEqual(self.write("hami", "again"), "again\n")
        self.assertEqual(self.read("hami"), "again\n")

    def test_seed_project_notes_copies_once(self):
        source = self.seed("hami", "explicit seed\n")
        self.assertTrue(fleet_notes.seed_project_notes(self.home, "hami", source))
        self.assertEqual(self.read("hami"), "explicit seed\n")
        self.assertFalse(fleet_notes.seed_project_notes(self.home, "hami", source))
        self.write("hami", "mine")
        self.assertFalse(fleet_notes.seed_project_notes(self.home, "hami", source))
        self.assertEqual(self.read("hami"), "mine\n")

    def test_seed_project_notes_refuses_the_global_scope(self):
        source = self.seed("hami", "text\n")
        with self.assertRaises(ValueError):
            fleet_notes.seed_project_notes(self.home, "global", source)
        with self.assertRaises(ValueError):
            fleet_notes.seed_project_notes(self.home, "../hami", source)
        with self.assertRaises(ValueError):
            fleet_notes.seed_project_notes(self.home, "hami", "")

    def test_a_missing_seed_is_no_seed(self):
        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())
        self.assertFalse(fleet_notes.seed_project_notes(
            self.home, "hami", self.projects / "hami" / "absent.md"))

    def test_the_global_scope_is_never_seeded(self):
        self.seed("global", "project folder that happens to be named global\n")
        self.assertEqual(self.read("global"), "")
        self.assertFalse((self.notes() / "_global.md").exists())

    def test_a_symlinked_seed_is_no_seed(self):
        real = self.root / "real-notes.md"
        real.write_text("linked seed\n", encoding="utf-8")
        folder = self.projects / "hami"
        folder.mkdir()
        os.symlink(real, folder / "NOTES.md")

        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())
        self.assertEqual(self.scopes(["hami"])[1]["has_content"], False)
        self.assertEqual(fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects), "")
        self.assertEqual(real.read_text(encoding="utf-8"), "linked seed\n")

    def test_a_directory_seed_is_no_seed(self):
        (self.projects / "hami" / "NOTES.md").mkdir(parents=True)
        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())

    def test_an_unreadable_seed_is_no_seed(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a 0o000 file")
        source = self.seed("hami", "unreadable seed\n")
        os.chmod(source, 0o000)
        self.addCleanup(os.chmod, source, 0o600)

        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())
        self.assertEqual(self.scopes(["hami"])[1]["content_len"], 0)
        self.assertEqual(fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects), "")

    def test_a_bad_utf8_seed_is_no_seed(self):
        source = self.seed("hami", b"good bytes then \xff\xfe broken\n")
        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())
        self.assertEqual([row["scope"] for row in self.scopes(["hami"])], ["global", "hami"])
        self.assertEqual(fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects), "")
        self.assertEqual(source.read_bytes(), b"good bytes then \xff\xfe broken\n")

    def test_a_seed_with_nul_bytes_is_no_seed(self):
        source = self.seed("hami", b"before\x00after\n")
        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())
        self.assertEqual(source.read_bytes(), b"before\x00after\n")

    def test_a_whitespace_only_seed_writes_nothing(self):
        self.seed("hami", "   \n\n\t\n")
        self.assertEqual(self.read("hami"), "")
        self.assertFalse((self.notes() / "hami.md").exists())

    def test_the_seed_source_is_never_modified(self):
        source = self.seed("hami", "content stays\n")
        before = (source.read_bytes(), self.mode(source), source.stat().st_mtime_ns)
        self.read("hami")
        fleet_notes.seed_project_notes(self.home, "another", source)
        self.assertEqual((source.read_bytes(), self.mode(source),
                          source.stat().st_mtime_ns), before)

    def test_the_default_projects_dir_is_under_home(self):
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.root / "fake-home")
        self.addCleanup(self._restore_home, old_home)
        folder = Path(os.environ["HOME"]) / "cockpit-projects" / "hami"
        folder.mkdir(parents=True)
        (folder / "NOTES.md").write_text("default dir seed\n", encoding="utf-8")

        self.assertEqual(fleet_notes.read_notes(self.home, "hami"),
                         "default dir seed\n")

    def _restore_home(self, old_home):
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home

    def test_cockpit_projects_dir_accepts_a_tilde(self):
        self.seed("hami", "tilde seed\n")
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.root)
        self.addCleanup(self._restore_home, old_home)
        text = fleet_notes.read_notes(self.home, "hami",
                                      cockpit_projects_dir="~/cockpit-projects")
        self.assertEqual(text, "tilde seed\n")

    def test_seeding_cannot_overwrite_a_concurrent_write(self):
        """The lock covers the exists-check and the write, not just the write."""
        self.seed("hami", "seed text\n")
        real_read_seed = fleet_notes._read_seed_file
        reached = threading.Event()
        release = threading.Event()

        def blocking_read_seed(path):
            reached.set()
            release.wait(20)
            return real_read_seed(path)

        fleet_notes._read_seed_file = blocking_read_seed
        self.addCleanup(setattr, fleet_notes, "_read_seed_file", real_read_seed)

        errors = []

        def seed_reader():
            try:
                fleet_notes.read_notes(self.home, "hami",
                                       cockpit_projects_dir=self.projects)
            except BaseException as exc:
                errors.append(exc)

        def writer():
            try:
                self.write("hami", "edited by a person")
            except BaseException as exc:
                errors.append(exc)

        reader_thread = threading.Thread(target=seed_reader)
        reader_thread.start()
        self.assertTrue(reached.wait(20), "reading never reached the seed file")
        writer_thread = threading.Thread(target=writer)
        writer_thread.start()
        time.sleep(0.3)
        self.assertTrue(writer_thread.is_alive(),
                        "write_notes ran while the seed was still being copied")
        release.set()
        reader_thread.join(30)
        writer_thread.join(30)

        self.assertEqual(errors, [])
        self.assertEqual(self.read("hami"), "edited by a person\n")


class ListScopesTest(NotesTestCase):
    def test_global_first_then_sorted_project_names(self):
        for name in ("zeta", "alpha", "Mid"):
            self.write(name, "note for %s" % name)
        self.write("global", "fleet wide")
        rows = self.scopes(["zeta", "alpha", "zeta", "Mid", "../bad", ""])
        self.assertEqual([row["scope"] for row in rows],
                         ["global", "alpha", "Mid", "zeta"])
        self.assertEqual(rows[0]["content_len"], len("fleet wide\n"))
        self.assertEqual(rows[0]["has_content"], True)

    def test_empty_global_row_comes_first(self):
        rows = self.scopes()
        self.assertEqual(rows, [{"scope": "global", "content_len": 0,
                                 "has_content": False, "pending_suggestions": 0}])

    def test_notes_on_disk_are_listed_without_being_named(self):
        self.write("hami", "seeded")
        self.assertEqual([row["scope"] for row in self.scopes()], ["global", "hami"])

    def test_pending_suggestions_are_counted_per_scope(self):
        self.propose("hami", "one")
        self.propose("hami", "two")
        approved = self.propose("hami", "three")
        fleet_notes.approve_suggestion(self.home, approved["id"],
                                      cockpit_projects_dir=self.projects)
        self.propose("global", "fleet wide suggestion")

        rows = {row["scope"]: row for row in self.scopes(["hami"])}
        self.assertEqual(rows["hami"]["pending_suggestions"], 2)
        self.assertEqual(rows["global"]["pending_suggestions"], 1)

    def test_a_corrupt_note_file_does_not_break_the_listing(self):
        self.write("hami", "fine")
        fleet_notes.notes_dir(self.home)
        (self.notes() / "broken.md").write_bytes(b"\xff\xfe not utf-8\n")
        (self.notes() / "withnul.md").write_bytes(b"a\x00b\n")

        self.assertEqual([row["scope"] for row in self.scopes()],
                         ["global", "hami"])
        self.assertEqual(self.scopes(["hami"])[1]["has_content"], True)

    def test_a_symlinked_note_file_is_skipped(self):
        target = self.root / "outside.md"
        target.write_text("repo file\n", encoding="utf-8")
        fleet_notes.notes_dir(self.home)
        os.symlink(target, self.notes() / "linked.md")
        self.write("hami", "fine")
        self.assertEqual([row["scope"] for row in self.scopes()], ["global", "hami"])

    def test_a_project_scope_seeds_while_listing(self):
        self.seed("hami", "seed while listing\n")
        rows = self.scopes(["hami"])
        self.assertEqual(rows[1]["content_len"], len("seed while listing\n"))
        self.assertEqual((self.notes() / "hami.md").read_text(encoding="utf-8"),
                         "seed while listing\n")


class ReadCreatesNothingTest(NotesTestCase):
    """A read that finds no note and no seed leaves the home exactly as it was.

    The queue server reads the notes block on every lease, so a lease on a
    clean home must not create ``<home>/notes`` (or the lock inside it) just to
    report that there is nothing to say.
    """

    def fresh_home(self):
        home = self.root / "fresh-home"
        self.assertFalse(home.exists())
        return home

    def left(self, home):
        return sorted(str(path.relative_to(home)) for path in home.rglob("*"))

    def test_an_empty_read_of_a_missing_home_creates_nothing(self):
        home = self.fresh_home()
        self.assertEqual(fleet_notes.read_notes(
            home, "demo", cockpit_projects_dir=self.projects), "")
        self.assertEqual(fleet_notes.format_notes_block(
            home, "demo", cockpit_projects_dir=self.projects), "")
        self.assertEqual(fleet_notes.list_scopes(
            home, ["demo"], cockpit_projects_dir=self.projects)[1]["content_len"], 0)
        self.assertEqual(fleet_notes.list_suggestions(home), [])
        self.assertFalse(home.exists())
        self.assertEqual(self.left(home), [])

    def test_an_empty_read_of_an_existing_home_creates_nothing(self):
        self.assertEqual(self.left(self.home), [])
        self.assertEqual(fleet_notes.read_notes(
            self.home, "demo", cockpit_projects_dir=self.projects), "")
        self.assertEqual(fleet_notes.format_notes_block(
            self.home, "demo", cockpit_projects_dir=self.projects), "")
        self.assertEqual(self.left(self.home), [])
        self.assertFalse((self.notes() / ".notes.lock").exists())


class ResolveProjectScopeTest(NotesTestCase):
    DOC = {"projects": [
        {"name": "hami", "repos": [
            {"name": "hami", "path": "/repos/hami"},
            {"name": "hami-dcu-exporter", "path": "/repos/dcu-exporter"},
            {"name": "hami-scheduler", "path": "/repos/scheduler"},
        ]},
        {"name": "oldstyle", "repo": "/repos/oldstyle"},
    ]}

    def test_a_sub_repo_maps_back_to_its_project(self):
        self.assertEqual(
            fleet_notes.resolve_project_scope("hami-dcu-exporter", self.DOC), "hami")
        self.assertEqual(
            fleet_notes.resolve_project_scope("hami-scheduler", self.DOC), "hami")

    def test_the_project_name_itself_resolves_to_itself(self):
        self.assertEqual(fleet_notes.resolve_project_scope("hami", self.DOC), "hami")
        self.assertEqual(
            fleet_notes.resolve_project_scope("oldstyle", self.DOC), "oldstyle")

    def test_a_repo_path_or_folder_resolves(self):
        self.assertEqual(
            fleet_notes.resolve_project_scope("/repos/dcu-exporter", self.DOC), "hami")
        self.assertEqual(
            fleet_notes.resolve_project_scope("dcu-exporter", self.DOC), "hami")
        self.assertEqual(
            fleet_notes.resolve_project_scope("/repos/oldstyle/", self.DOC), "oldstyle")

    COLLIDING = {"projects": [
        {"name": "hami", "repos": [{"name": "hami-p4c", "path": "/r/p4c"}]},
        {"name": "p4c", "repo": "/s/p4c"},
    ]}

    def test_an_exact_project_name_beats_another_projects_repo_folder(self):
        # "p4c" is both a project of its own and the folder of a hami repo.
        self.assertEqual(
            fleet_notes.resolve_project_scope("p4c", self.COLLIDING), "p4c")
        self.assertEqual(
            fleet_notes.resolve_project_scope("/s/p4c", self.COLLIDING), "p4c")

    def test_the_sub_repo_of_the_first_project_still_answers_to_it(self):
        self.assertEqual(
            fleet_notes.resolve_project_scope("hami-p4c", self.COLLIDING), "hami")
        self.assertEqual(
            fleet_notes.resolve_project_scope("/r/hami-p4c", self.COLLIDING), "hami")

    def test_exact_names_win_whatever_the_record_order(self):
        forward = self.COLLIDING
        backward = {"projects": list(reversed(self.COLLIDING["projects"]))}
        for doc in (forward, backward):
            with self.subTest(doc=doc):
                self.assertEqual(
                    fleet_notes.resolve_project_scope("p4c", doc), "p4c")
                self.assertEqual(
                    fleet_notes.resolve_project_scope("hami-p4c", doc), "hami")

    def test_a_later_projects_name_is_not_shadowed_by_an_earlier_repo(self):
        doc = {"projects": [
            {"name": "hami", "repos": [
                {"name": "hami", "path": "/repos/hami"},
                {"name": "hami-scheduler", "path": "/repos/scheduler"},
            ]},
            {"name": "scheduler", "repo": "/srv/scheduler"},
        ]}
        self.assertEqual(fleet_notes.resolve_project_scope("scheduler", doc),
                         "scheduler")
        self.assertEqual(fleet_notes.resolve_project_scope("hami-scheduler", doc),
                         "hami")

    def test_a_bare_list_of_records_works(self):
        doc = [{"name": "hami", "repos": [{"name": "hami-dcu-exporter"}]}]
        self.assertEqual(
            fleet_notes.resolve_project_scope("hami-dcu-exporter", doc), "hami")

    def test_a_record_written_before_multi_repo_works(self):
        doc = {"projects": [{"name": "old", "repo": "/srv/old", "url": "https://e/old"}]}
        self.assertEqual(fleet_notes.resolve_project_scope("old", doc), "old")
        self.assertEqual(fleet_notes.resolve_project_scope("srv/old", doc), "old")

    def test_a_projects_file_path_works(self):
        path = self.root / "projects.json"
        path.write_text(json.dumps(self.DOC), encoding="utf-8")
        self.assertEqual(
            fleet_notes.resolve_project_scope("hami-dcu-exporter", str(path)), "hami")

    def test_an_unknown_name_is_passed_through(self):
        self.assertEqual(fleet_notes.resolve_project_scope("solo", self.DOC), "solo")
        self.assertEqual(fleet_notes.resolve_project_scope("solo", None), "solo")
        self.assertEqual(fleet_notes.resolve_project_scope("solo", {"projects": []}),
                         "solo")
        self.assertEqual(
            fleet_notes.resolve_project_scope("solo", self.root / "absent.json"), "solo")

    def test_a_pathy_name_resolves_to_a_safe_component(self):
        self.assertEqual(fleet_notes.resolve_project_scope("../escape", self.DOC),
                         "escape")
        self.assertEqual(fleet_notes.resolve_project_scope("a/b/../../c", self.DOC),
                         "c")
        self.assertEqual(fleet_notes.resolve_project_scope("hami.git/", self.DOC),
                         "hami")

    def test_an_unsafe_name_is_refused(self):
        for name in ("", "   ", ".", "..", "a/..", "_global", "x" * 65):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    fleet_notes.resolve_project_scope(name, self.DOC)
        with self.assertRaises(ValueError):
            fleet_notes.resolve_project_scope(None, self.DOC)


class SuggestionTest(NotesTestCase):
    def test_propose_records_a_pending_suggestion(self):
        suggestion = self.propose("hami", "the exporter needs a retry",
                                  reason="seen twice", author="worker1")
        self.assertTrue(suggestion["id"].startswith("ns_"))
        self.assertEqual(len(suggestion["id"]), len("ns_") + 12)
        int(suggestion["id"][len("ns_"):], 16)
        self.assertEqual(suggestion["scope"], "hami")
        self.assertEqual(suggestion["mode"], "append")
        self.assertEqual(suggestion["text"], "the exporter needs a retry")
        self.assertEqual(suggestion["reason"], "seen twice")
        self.assertEqual(suggestion["author"], "worker1")
        self.assertEqual(suggestion["status"], "pending")
        self.assertIsInstance(suggestion["created"], float)
        self.assertEqual(fleet_notes.list_suggestions(self.home), [suggestion])
        self.assertEqual(
            self.mode(fleet_notes.notes_dir(self.home) / "suggestions.json"), 0o600)
        self.assertFalse((self.notes() / "hami.md").exists())

    def test_ids_are_unique(self):
        ids = {self.propose("hami", "text %d" % index)["id"] for index in range(20)}
        self.assertEqual(len(ids), 20)

    def test_list_filters_by_scope_and_status(self):
        hamis = self.propose("hami", "hami one")
        others = self.propose("other", "other one")
        fleet = self.propose("global", "global one")

        self.assertEqual([s["id"] for s in fleet_notes.list_suggestions(self.home)],
                         [hamis["id"], others["id"], fleet["id"]])
        self.assertEqual(
            [s["scope"] for s in fleet_notes.list_suggestions(self.home, scope="hami")],
            ["hami"])
        self.assertEqual(
            len(fleet_notes.list_suggestions(self.home, status=None)), 3)
        self.assertEqual(
            fleet_notes.list_suggestions(self.home, status="approved"), [])
        with self.assertRaises(ValueError):
            fleet_notes.list_suggestions(self.home, scope="../hami")

    def test_suggestions_come_back_oldest_first(self):
        proposed = [self.propose("hami", "text %d" % index) for index in range(4)]
        stored = fleet_notes.list_suggestions(self.home, status=None)
        self.assertEqual([s["id"] for s in stored], [s["id"] for s in proposed])
        self.assertEqual([_created(s) for s in stored],
                         sorted(_created(s) for s in stored))

    def test_approve_appends_with_a_clean_separation(self):
        self.write("hami", "existing note")
        suggestion = self.propose("hami", "extra paragraph")

        approved, content = fleet_notes.approve_suggestion(
            self.home, suggestion["id"], cockpit_projects_dir=self.projects)

        self.assertEqual(content, "existing note\n\nextra paragraph\n")
        self.assertEqual(self.read("hami"), content)
        self.assertEqual(approved["status"], "approved")
        self.assertIsInstance(approved["resolved_at"], float)
        self.assertEqual(approved["id"], suggestion["id"])
        self.assertEqual(fleet_notes.list_suggestions(self.home), [])
        self.assertEqual(
            fleet_notes.list_suggestions(self.home, status="approved"), [approved])

    def test_approve_append_to_an_empty_note(self):
        suggestion = self.propose("hami", "first paragraph")
        self.assertEqual(self.read("hami"), "")
        _, content = fleet_notes.approve_suggestion(
            self.home, suggestion["id"], cockpit_projects_dir=self.projects)
        self.assertEqual(content, "first paragraph\n")
        self.assertEqual(self.read("hami"), "first paragraph\n")

    def test_approve_replace_swaps_the_whole_note(self):
        self.write("hami", "old note")
        suggestion = self.propose("hami", "new note", mode="replace")
        _, content = fleet_notes.approve_suggestion(
            self.home, suggestion["id"], cockpit_projects_dir=self.projects)
        self.assertEqual(content, "new note\n")
        self.assertEqual(self.read("hami"), "new note\n")

    def test_approve_seeds_a_missing_project_note_first(self):
        self.seed("hami", "seed from the repo\n")
        suggestion = self.propose("hami", "added by a suggestion")
        _, content = fleet_notes.approve_suggestion(
            self.home, suggestion["id"], cockpit_projects_dir=self.projects)
        self.assertEqual(content, "seed from the repo\n\nadded by a suggestion\n")

    def test_approve_an_unknown_id_raises_keyerror(self):
        self.write("hami", "unchanged")
        with self.assertRaises(KeyError):
            fleet_notes.approve_suggestion(self.home, "ns_does_not_exist",
                                           cockpit_projects_dir=self.projects)
        self.assertEqual(self.read("hami"), "unchanged\n")

    def test_approving_twice_raises_valueerror(self):
        suggestion = self.propose("hami", "only once")
        fleet_notes.approve_suggestion(self.home, suggestion["id"],
                                       cockpit_projects_dir=self.projects)
        with self.assertRaises(ValueError):
            fleet_notes.approve_suggestion(self.home, suggestion["id"],
                                           cockpit_projects_dir=self.projects)
        self.assertEqual(self.read("hami"), "only once\n")

    def test_reject_leaves_the_note_untouched(self):
        self.write("hami", "the note stays")
        before = (self.notes() / "hami.md").read_bytes()
        suggestion = self.propose("hami", "never applied")

        rejected = fleet_notes.reject_suggestion(self.home, suggestion["id"])

        self.assertEqual(rejected["status"], "rejected")
        self.assertIsInstance(rejected["resolved_at"], float)
        self.assertEqual((self.notes() / "hami.md").read_bytes(), before)
        self.assertEqual(fleet_notes.list_suggestions(self.home), [])
        self.assertEqual(
            [s["id"] for s in fleet_notes.list_suggestions(self.home, status="rejected")],
            [suggestion["id"]])
        with self.assertRaises(ValueError):
            fleet_notes.approve_suggestion(self.home, suggestion["id"],
                                           cockpit_projects_dir=self.projects)
        with self.assertRaises(ValueError):
            fleet_notes.reject_suggestion(self.home, suggestion["id"])

    def test_reject_an_unknown_id_raises_keyerror(self):
        with self.assertRaises(KeyError):
            fleet_notes.reject_suggestion(self.home, "ns_missing")
        with self.assertRaises(KeyError):
            fleet_notes.reject_suggestion(self.home, "")

    def test_a_corrupt_suggestions_file_raises(self):
        self.propose("hami", "one")
        (self.notes() / "suggestions.json").write_bytes(b"\xff\xfe broken")
        with self.assertRaises(ValueError):
            fleet_notes.list_suggestions(self.home)

    def test_suggestions_survive_one_another(self):
        first = self.propose("hami", "one")
        second = self.propose("hami", "two")
        fleet_notes.reject_suggestion(self.home, first["id"])
        self.assertEqual([s["id"] for s in fleet_notes.list_suggestions(self.home)],
                         [second["id"]])
        stored = json.loads((self.notes() / "suggestions.json").read_text("utf-8"))
        self.assertEqual([row["id"] for row in stored], [first["id"], second["id"]])


def _created(suggestion):
    return suggestion["created"]


class FormatNotesBlockTest(NotesTestCase):
    def test_no_notes_means_no_block(self):
        self.assertEqual(fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects), "")

    def test_whitespace_only_notes_mean_no_block(self):
        self.write("global", "   \n\n")
        self.write("hami", "\t\n")
        self.assertEqual(fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects), "")

    def test_global_notes_only(self):
        self.write("global", "lease twice before retrying")
        block = fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects)
        self.assertIn("## Global Fleet Notes (all projects)", block)
        self.assertIn("lease twice before retrying", block)
        self.assertNotIn("## Project Notes", block)
        self.assertIn("worker1", block)
        self.assertIn("commit", block)

    def test_project_notes_only(self):
        self.write("hami", "the exporter retries twice")
        block = fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects)
        self.assertIn("## Project Notes (hami)", block)
        self.assertIn("the exporter retries twice", block)
        self.assertNotIn("## Global Fleet Notes", block)
        self.assertIn("worker1", block)
        self.assertIn("commit", block)

    def test_both_sections_in_order(self):
        self.write("global", "fleet note")
        self.write("hami", "project note")
        block = fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects)
        self.assertLess(block.index("## Global Fleet Notes (all projects)"),
                        block.index("## Project Notes (hami)"))
        self.assertLess(block.index("## Project Notes (hami)"), block.index("worker1"))

    def test_a_sub_repo_shows_the_parent_project_notes(self):
        self.write("hami", "parent project note")
        block = fleet_notes.format_notes_block(
            self.home, "hami-dcu-exporter", projects_doc=ResolveProjectScopeTest.DOC,
            cockpit_projects_dir=self.projects)
        self.assertIn("## Project Notes (hami)", block)
        self.assertIn("parent project note", block)

    def test_a_project_named_like_a_parents_repo_shows_its_own_notes(self):
        doc = {"projects": [
            {"name": "hami", "repos": [{"name": "hami-p4c", "path": "/r/p4c"}]},
            {"name": "p4c", "repo": "/s/p4c"},
        ]}
        self.write("hami", "notes of the parent project")
        self.write("p4c", "notes of the p4c project")
        block = fleet_notes.format_notes_block(
            self.home, "p4c", projects_doc=doc, cockpit_projects_dir=self.projects)
        self.assertIn("## Project Notes (p4c)", block)
        self.assertIn("notes of the p4c project", block)
        self.assertNotIn("notes of the parent project", block)
        self.assertNotIn("(hami)", block)

    def test_seeded_notes_appear_in_the_block(self):
        self.seed("hami", "seed appears\n")
        block = fleet_notes.format_notes_block(
            self.home, "hami", cockpit_projects_dir=self.projects)
        self.assertIn("seed appears", block)


class ConcurrencyTest(NotesTestCase):
    def test_the_lock_is_exclusive_across_threads(self):
        fleet_notes.notes_dir(self.home)
        held = threading.Event()
        release = threading.Event()
        waited = []

        def holder():
            with fleet_notes._notes_lock(self.home):
                held.set()
                release.wait(10)

        def waiter():
            held.wait(10)
            start = time.monotonic()
            with fleet_notes._notes_lock(self.home):
                waited.append(time.monotonic() - start)

        holder_thread = threading.Thread(target=holder)
        waiter_thread = threading.Thread(target=waiter)
        holder_thread.start()
        self.assertTrue(held.wait(10))
        waiter_thread.start()
        time.sleep(0.3)
        release.set()
        holder_thread.join(20)
        waiter_thread.join(20)
        self.assertEqual(len(waited), 1)
        self.assertGreater(waited[0], 0.15)

    def test_concurrent_approvals_lose_no_append(self):
        self.write("hami", "base note")
        texts = ["appended %d" % index for index in range(8)]
        suggestions = [self.propose("hami", text) for text in texts]

        errors = []
        barrier = threading.Barrier(len(suggestions))
        lock = threading.Lock()

        def approve(suggestion):
            try:
                barrier.wait(20)
                fleet_notes.approve_suggestion(
                    self.home, suggestion["id"], cockpit_projects_dir=self.projects)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=approve, args=(suggestion,))
                   for suggestion in suggestions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        content = self.read("hami")
        for text in texts:
            self.assertIn(text, content)
            self.assertEqual(content.count(text), 1)
        self.assertTrue(content.startswith("base note"))
        self.assertTrue(content.endswith("\n"))
        self.assertEqual(fleet_notes.list_suggestions(self.home), [])
        self.assertEqual(len(fleet_notes.list_suggestions(self.home,
                                                          status="approved")),
                         len(texts))

    def test_concurrent_writes_are_atomic_for_readers(self):
        payload_a = ("alpha header\n" + "a" * 40000 + "\n").encode("utf-8")
        payload_b = ("bravo header\n" + "b" * 40000 + "\n").encode("utf-8")
        self.write("global", payload_a.decode("utf-8"))
        allowed = {payload_a.decode("utf-8"), payload_b.decode("utf-8")}

        stop = threading.Event()
        errors = []
        mismatches = []
        counts = []
        lock = threading.Lock()

        def writer(payload):
            try:
                for _ in range(15):
                    self.write("global", payload.decode("utf-8"))
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        def reader():
            seen = 0
            try:
                # At least one read, whatever the scheduler does to the start.
                while True:
                    text = self.read("global")
                    seen += 1
                    if text not in allowed:
                        with lock:
                            mismatches.append(text[:80])
                    if stop.is_set():
                        break
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            with lock:
                counts.append(seen)

        writers = [threading.Thread(target=writer, args=(payload,))
                   for payload in (payload_a, payload_b)]
        readers = [threading.Thread(target=reader) for _ in range(2)]
        for thread in readers + writers:
            thread.start()
        for thread in writers:
            thread.join(60)
        stop.set()
        for thread in readers:
            thread.join(30)

        self.assertEqual(errors, [])
        self.assertEqual(mismatches, [])
        self.assertGreater(sum(counts), 0)
        self.assertIn(self.read("global"), allowed)

    def test_write_notes_and_approve_share_one_lock(self):
        """Both must wait on the same lock file, not on one each."""
        self.write("hami", "base note")
        suggestion = self.propose("hami", "suggested line")
        started = {"write": threading.Event(), "approve": threading.Event()}
        errors = []
        guard = threading.Lock()

        def do_write():
            started["write"].set()
            try:
                self.write("hami", "written while approving")
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        def do_approve():
            started["approve"].set()
            try:
                fleet_notes.approve_suggestion(
                    self.home, suggestion["id"], cockpit_projects_dir=self.projects)
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        writer = threading.Thread(target=do_write)
        approver = threading.Thread(target=do_approve)
        with fleet_notes._notes_lock(self.home):
            writer.start()
            approver.start()
            self.assertTrue(started["write"].wait(20))
            self.assertTrue(started["approve"].wait(20))
            time.sleep(0.3)
            self.assertTrue(writer.is_alive(),
                            "write_notes wrote while the lock was held elsewhere")
            self.assertTrue(approver.is_alive(),
                            "approve_suggestion ran while the lock was held elsewhere")
            self.assertEqual((self.notes() / "hami.md").read_text(encoding="utf-8"),
                             "base note\n")
            self.assertEqual(
                [row["status"] for row in
                 fleet_notes.list_suggestions(self.home, status=None)],
                ["pending"])
        writer.join(30)
        approver.join(30)
        self.assertFalse(writer.is_alive())
        self.assertFalse(approver.is_alive())
        self.assertEqual(errors, [])

    def test_approve_reads_the_note_under_the_lock(self):
        """The base an append builds on is read while the lock is held.

        A base read outside the lock would let a concurrent ``write_notes``
        land first and then be overwritten by "old base + suggestion", losing
        that writer's edit. Here the approval is paused inside its note read:
        a writer must not be able to run until the approval is done.
        """
        self.write("hami", "base note")
        suggestion = self.propose("hami", "approved line")

        real_read_note_file = fleet_notes._read_note_file
        reached = threading.Event()
        release = threading.Event()
        paused = []

        def blocking_read_note_file(path):
            if not paused:
                paused.append(path)
                reached.set()
                release.wait(30)
            return real_read_note_file(path)

        fleet_notes._read_note_file = blocking_read_note_file
        self.addCleanup(setattr, fleet_notes, "_read_note_file", real_read_note_file)

        errors = []
        guard = threading.Lock()
        results = []

        def do_approve():
            try:
                results.append(fleet_notes.approve_suggestion(
                    self.home, suggestion["id"], cockpit_projects_dir=self.projects))
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        def do_write():
            try:
                self.write("hami", "written by a person")
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        approver = threading.Thread(target=do_approve)
        approver.start()
        self.assertTrue(reached.wait(30), "approval never read the note")
        writer = threading.Thread(target=do_write)
        writer.start()
        time.sleep(0.3)
        self.assertTrue(writer.is_alive(),
                        "write_notes got the lock while the approval was reading "
                        "the note it is about to append to")
        release.set()
        approver.join(30)
        writer.join(30)
        fleet_notes._read_note_file = real_read_note_file

        self.assertFalse(approver.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        _, returned = results[0]
        self.assertEqual(returned, "base note\n\napproved line\n")
        # The writer waited, so it wrote last and its edit is what is on disk.
        self.assertEqual(self.read("hami"), "written by a person\n")

    def test_an_approval_and_a_write_never_lose_each_other(self):
        """Real flock contention: the writer's text is never silently dropped."""
        for round_index in range(12):
            with self.subTest(round=round_index):
                self.write("hami", "base %d" % round_index)
                text = "approved %d" % round_index
                written = "written %d" % round_index
                suggestion = self.propose("hami", text)

                barrier = threading.Barrier(2)
                errors = []
                guard = threading.Lock()

                def do_approve():
                    try:
                        barrier.wait(20)
                        fleet_notes.approve_suggestion(
                            self.home, suggestion["id"],
                            cockpit_projects_dir=self.projects)
                    except BaseException as exc:
                        with guard:
                            errors.append(exc)

                def do_write():
                    try:
                        barrier.wait(20)
                        self.write("hami", written)
                    except BaseException as exc:
                        with guard:
                            errors.append(exc)

                threads = [threading.Thread(target=do_approve),
                           threading.Thread(target=do_write)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(60)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])

                final = self.read("hami")
                if text in final:
                    # The approval ran second, so it had to build on the note
                    # the writer left behind.
                    self.assertEqual(
                        final, "%s\n\n%s\n" % (written, text),
                        "the approval did not build on the writer's note")
                else:
                    # The write ran second and replaced the whole note.
                    self.assertEqual(final, written + "\n")
                self.assertEqual(fleet_notes.list_suggestions(self.home), [])
                self.assertEqual(
                    [row["status"] for row in
                     fleet_notes.list_suggestions(self.home, status=None)
                     if row["id"] == suggestion["id"]],
                    ["approved"])

    def test_writes_and_approvals_never_double_apply(self):
        self.write("hami", "base\n")
        texts = ["suggestion %d" % index for index in range(3)]
        suggestions = [self.propose("hami", text) for text in texts]
        writers_content = ["writer zero", "writer one"]

        errors = []
        lock = threading.Lock()
        returned = []

        def approve(suggestion):
            try:
                approved, content = fleet_notes.approve_suggestion(
                    self.home, suggestion["id"], cockpit_projects_dir=self.projects)
                with lock:
                    returned.append((approved, content))
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        def writer(content):
            try:
                for _ in range(5):
                    self.write("hami", content)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = ([threading.Thread(target=approve, args=(suggestion,))
                    for suggestion in suggestions]
                   + [threading.Thread(target=writer, args=(content,))
                      for content in writers_content])
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(len(returned), len(texts))
        for approved, content in returned:
            self.assertIn(approved["text"], content)

        final = self.read("hami")
        self.assertTrue(final.endswith("\n"))
        # A writer replaces the whole note, so a suggestion's text may be gone;
        # it must never be there twice, which is what a double apply looks like.
        for text in texts:
            self.assertLessEqual(final.count(text), 1,
                                 "applied more than once: %r" % text)
        # At least one writer ran, and a write replaces the whole note, so what
        # is on disk is the last writer's text plus whatever was appended after
        # it. An approval that built on a stale "base" would leave "base" here.
        self.assertTrue(
            any(final == content + "\n" or final.startswith(content + "\n\n")
                for content in writers_content),
            "no writer's edit survived, note is: %r" % final[:120])
        self.assertEqual(
            [row["status"] for row in fleet_notes.list_suggestions(self.home,
                                                                   status=None)],
            ["approved", "approved", "approved"])


if __name__ == "__main__":
    unittest.main()
