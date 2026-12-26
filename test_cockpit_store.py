"""Behavioral tests for fleet_cockpit_store.py: projects, conversations,
transcripts, atomic writes, file modes and corrupt-state handling. Everything
runs in temp dirs; no network.
Run from the repo root: python3 -m unittest -q test_cockpit_store
"""
import errno
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fleet_cockpit_store
from fleet_cockpit_store import (
    BOSS_AUTO_SEEN_MAX,
    CorruptState,
    ProjectConflict,
    UnknownConversation,
    UnknownProject,
    CockpitStore,
    collapse_title,
    load_runner_projects,
    project_repos,
    repo_name_for,
    validate_project_name,
)


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.now = [1000.0]

        def clock():
            self.now[0] += 1.0
            return self.now[0]

        self.store = CockpitStore(self.tmp / "home", clock=clock)
        self.home = Path(self.store.home)

    def modes(self):
        return {str(p.relative_to(self.home)): stat.S_IMODE(p.stat().st_mode)
                for p in self.home.rglob("*")}

    def test_dirs_and_files_are_private_and_atomic(self):
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.home / "conversations").stat().st_mode), 0o700)
        self.store.add_project("alpha", str(self.tmp / "alpha-repo"), "https://x.test/alpha", "remote")
        self.store.create_conversation("alpha", "sid-1")
        modes = self.modes()
        for name, mode in modes.items():
            if os.path.isdir(self.home / name):
                self.assertEqual(mode, 0o700, name)
            else:
                self.assertEqual(mode, 0o600, name)
        self.assertFalse([n for n in modes if ".tmp." in n])
        # state files parse back
        self.assertEqual(json.loads((self.home / "projects.json").read_text())["projects"][0]["name"],
                         "alpha")

    def test_project_add_list_conflict(self):
        store = self.store
        project, created = store.add_project("alpha", str(self.tmp / "r1"), "https://x.test/a", "remote")
        self.assertTrue(created)
        self.assertEqual(project["kind"], "remote")
        self.assertEqual(project["repo"], os.path.realpath(str(self.tmp / "r1")))
        again, created = store.add_project("alpha", str(self.tmp / "r1"), "https://x.test/a", "remote")
        self.assertFalse(created)
        self.assertEqual(again["name"], "alpha")
        with self.assertRaises(ProjectConflict):
            store.add_project("alpha", str(self.tmp / "r1"), "https://x.test/other", "remote")
        with self.assertRaises(ProjectConflict):
            store.add_project("alpha", str(self.tmp / "r2"), "https://x.test/a", "remote")
        store.add_project("beta", None, None, "local")
        self.assertEqual([p["name"] for p in store.list_projects()], ["alpha", "beta"])
        self.assertEqual(store.get_project("beta")["url"], None)
        with self.assertRaises(UnknownProject):
            store.get_project("nope")
        with self.assertRaises(ValueError):
            store.add_project("Bad Name", None, None, "local")
        with self.assertRaises(ValueError):
            store.add_project("../evil", None, None, "local")

    def test_a_project_holds_several_repositories(self):
        """One project, one repository per url: each keeps its own path and
        its own origin/upstream pair, and the project keeps the first of them
        in the single-repo fields an older reader still uses."""
        store = self.store
        p4c = self.tmp / "p4c"
        p4c.mkdir()
        project, created = store.add_project(
            "p4lang", str(p4c), "https://github.com/p4lang/p4c", "remote",
            repos=[{"name": "p4lang", "path": str(p4c),
                    "url": "https://github.com/p4lang/p4c",
                    "origin": "https://github.com/me/p4c",
                    "upstream": "https://github.com/p4lang/p4c"}])
        self.assertTrue(created)
        self.assertEqual([repo["name"] for repo in project_repos(project)], ["p4lang"])
        self.assertEqual(project["repos"][0]["origin"], "https://github.com/me/p4c")
        self.assertEqual(project["repos"][0]["upstream"], "https://github.com/p4lang/p4c")

        bm = self.tmp / "p4lang-behavioral-model"
        bm.mkdir()
        project, repo = store.add_project_repo(
            "p4lang", str(bm), "https://github.com/p4lang/behavioral-model",
            "https://github.com/me/behavioral-model",
            "https://github.com/p4lang/behavioral-model")
        # the second repository takes a name of its own, the first keeps the
        # project's name (the name a single-repo project is registered under)
        self.assertEqual(repo["name"], "p4lang-behavioral-model")
        self.assertEqual([entry["name"] for entry in project_repos(project)],
                         ["p4lang", "p4lang-behavioral-model"])
        self.assertEqual(store.get_project("p4lang")["repos"][1]["path"],
                         os.path.realpath(str(bm)))
        with self.assertRaises(ValueError):
            store.add_project_repo("p4lang", str(bm), "https://github.com/x/y")
        with self.assertRaises(UnknownProject):
            store.add_project_repo("nope", str(bm), "https://github.com/x/y")

    def test_removing_a_repository_keeps_its_folder(self):
        store = self.store
        first = self.tmp / "one"
        second = self.tmp / "p4lang-two"
        first.mkdir()
        second.mkdir()
        store.add_project("p4lang", str(first), "https://github.com/me/one", "remote")
        store.add_project_repo("p4lang", str(second), "https://github.com/me/two")
        project = store.remove_project_repo("p4lang", "p4lang-two")
        self.assertEqual([entry["name"] for entry in project_repos(project)], ["p4lang"])
        self.assertTrue(second.is_dir(), "the removed repository folder was deleted")
        self.assertEqual(project["repo"], os.path.realpath(str(first)))
        with self.assertRaises(ValueError):
            store.remove_project_repo("p4lang", "p4lang-two")
        with self.assertRaises(UnknownProject):
            store.remove_project_repo("nope", "p4lang")
        # removing the last repository leaves the project with no repo at all
        empty = store.remove_project_repo("p4lang", "p4lang")
        self.assertEqual(project_repos(empty), [])
        self.assertIsNone(empty["repo"])
        self.assertTrue(first.is_dir())

    def test_a_legacy_single_repo_record_still_reads(self):
        """The old ``repo``/``url`` shape is one repository named after the
        project: every reader sees the same thing, and a second repository can
        still be added to it."""
        path = self.tmp / "legacy"
        path.mkdir()
        (self.home / "projects.json").write_text(json.dumps({"projects": [
            {"name": "legacy", "repo": str(path),
             "url": "https://github.com/me/legacy", "kind": "remote", "created": 1.0},
        ]}))
        os.chmod(self.home / "projects.json", 0o600)
        project = self.store.get_project("legacy")
        self.assertNotIn("repos", project)
        self.assertEqual(project_repos(project), [
            {"name": "legacy", "path": os.path.realpath(str(path)),
             "url": "https://github.com/me/legacy"}])
        other = self.tmp / "legacy-other"
        other.mkdir()
        project, repo = self.store.add_project_repo(
            "legacy", str(other), "https://github.com/me/other")
        self.assertEqual(repo["name"], "legacy-other")
        self.assertEqual(project["repo"], os.path.realpath(str(path)))
        self.assertEqual([entry["name"] for entry in project_repos(project)],
                         ["legacy", "legacy-other"])

    def test_repo_names_stay_inside_the_project_name_space(self):
        self.assertEqual(repo_name_for("p4lang", "https://github.com/p4lang/p4c", []),
                         "p4lang")
        self.assertEqual(
            repo_name_for("p4lang", "https://github.com/p4lang/PI.git", ["p4lang"]),
            "p4lang-pi")
        self.assertEqual(
            repo_name_for("p4lang", "https://github.com/p4lang/p4c",
                          ["p4lang", "p4lang-p4c"]),
            "p4lang-p4c-2")
        # every name it hands out is a name the store (and the queue) accept
        for url in ("https://github.com/p4lang/p4c", "https://x.test/a/b..c/"):
            validate_project_name(repo_name_for("p", url, ["p"]))

    def test_seed_from_runner_file(self):
        runner_file = self.tmp / "runner.json"
        repo = self.tmp / "repos" / "thing"
        repo.mkdir(parents=True)
        runner_file.write_text(json.dumps({"projects": [
            {"name": "thing", "path": "repos/thing"},          # relative to the file
            {"name": "abs", "path": str(self.tmp / "abs")},
            {"name": "bad name", "path": str(self.tmp)},
            "not a dict",
            {"name": "thing", "path": str(self.tmp / "dupe")},   # duplicate name
        ]}))
        os.chmod(runner_file, 0o600)
        self.assertEqual(self.store.seed_from_runner_file(str(runner_file)), 2)
        projects = {p["name"]: p for p in self.store.list_projects()}
        self.assertEqual(projects["thing"]["repo"], os.path.realpath(str(repo)))
        self.assertEqual(projects["thing"]["kind"], "local")
        self.assertIsNone(projects["thing"]["url"])
        # second call is a no-op (projects.json exists now)
        self.assertEqual(self.store.seed_from_runner_file(str(runner_file)), 0)
        # a missing runner file seeds an empty index
        other = CockpitStore(self.tmp / "home2")
        self.assertEqual(other.seed_from_runner_file(str(self.tmp / "missing.json")), 0)
        self.assertEqual(other.list_projects(), [])

    def test_load_runner_projects_expands_tilde(self):
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.tmp)
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old_home) if old_home is not None
                        else os.environ.pop("HOME", None))
        runner_file = self.tmp / "r.json"
        runner_file.write_text(json.dumps({"projects": [{"name": "t", "path": "~/tilde-repo"}]}))
        entries = load_runner_projects(str(runner_file))
        self.assertEqual(entries, [{"name": "t", "repo": os.path.realpath(str(self.tmp / "tilde-repo"))}])
        self.assertEqual(load_runner_projects(str(self.tmp / "nope.json")), [])
        self.assertEqual(load_runner_projects(None), [])

    def test_conversation_lifecycle(self):
        store = self.store
        store.add_project("alpha", str(self.tmp / "r"), None, "local")
        conv = store.create_conversation("alpha", "11111111-2222-3333-4444-555555555555")
        self.assertEqual(len(conv["id"]), 12)
        int(conv["id"], 16)
        self.assertEqual(conv["title"], "new conversation")
        self.assertEqual(conv["message_count"], 0)
        self.assertEqual(conv["session_id"], "11111111-2222-3333-4444-555555555555")
        created = conv["created"]

        long_text = "line one\n\n" + "word " * 30
        message, conv = store.append_message(conv["id"], "user", long_text)
        self.assertEqual(message["role"], "user")
        self.assertEqual(message["text"], long_text)
        self.assertFalse(message["stopped"])
        self.assertIsNone(message["usage"])
        self.assertEqual(conv["message_count"], 1)
        self.assertGreater(conv["last_activity"], created)
        self.assertEqual(conv["title"], collapse_title(long_text))
        self.assertLessEqual(len(conv["title"]), 60)

        usage = {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
        message, conv = store.append_message(conv["id"], "assistant", "the reply",
                                             stopped=False, usage=usage)
        self.assertEqual(conv["message_count"], 2)
        self.assertEqual(message["usage"], usage)
        self.assertEqual(conv["title"], collapse_title(long_text))  # title unchanged

        messages = store.read_messages(conv["id"])
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[0]["text"], long_text)
        self.assertEqual(messages[1]["text"], "the reply")

        other = store.create_conversation("alpha", "sid-2")
        self.assertEqual(store.conversation_count("alpha"), 2)
        self.assertEqual([c["id"] for c in store.list_conversations("alpha")],
                         [other["id"], conv["id"]])  # most recent first
        self.assertEqual(len(store.list_conversations()), 2)
        self.assertEqual(store.get_conversation(conv["id"])["message_count"], 2)
        with self.assertRaises(UnknownConversation):
            store.get_conversation("deadbeefdead")
        with self.assertRaises(UnknownConversation):
            store.append_message("deadbeefdead", "user", "x")
        with self.assertRaises(UnknownConversation):
            store.read_messages("deadbeefdead")
        with self.assertRaises(ValueError):
            store.append_message(conv["id"], "robot", "x")
        store.delete_conversation(other["id"])
        self.assertEqual(store.conversation_count("alpha"), 1)
        with self.assertRaises(UnknownConversation):
            store.delete_conversation(other["id"])

    def test_title_defaults_when_first_message_is_blank(self):
        conv = self.store.create_conversation("p", "sid")
        _msg, conv = self.store.append_message(conv["id"], "user", "   \n  ")
        self.assertEqual(conv["title"], "new conversation")

    def test_corrupt_state_is_never_silently_emptied(self):
        store = self.store
        store.add_project("alpha", str(self.tmp / "r"), None, "local")
        conv = store.create_conversation("alpha", "sid")
        store.append_message(conv["id"], "user", "hi")

        (self.home / "projects.json").write_text("{not json")
        with self.assertRaises(CorruptState):
            store.list_projects()
        (self.home / "projects.json").write_text(json.dumps({"projects": {"nope": 1}}))
        with self.assertRaises(CorruptState):
            store.list_projects()

        (self.home / "conversations.json").write_text("[]")
        with self.assertRaises(CorruptState):
            store.get_conversation(conv["id"])

        with open(store.transcript_path(conv["id"]), "a", encoding="utf-8") as handle:
            handle.write("this is not json\n")
        with self.assertRaises(CorruptState):
            store.read_messages(conv["id"])
        with open(store.transcript_path(conv["id"]), "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"role": "robot", "text": "x"}) + "\n")
        with self.assertRaises(CorruptState):
            store.read_messages(conv["id"])

    def test_validate_and_collapse_helpers(self):
        self.assertEqual(validate_project_name("a"), "a")
        self.assertEqual(validate_project_name("a.b-c_d0"), "a.b-c_d0")
        self.assertEqual(validate_project_name("a" * 64), "a" * 64)
        for bad in ("", "A", "-a", ".a", "a b", "a/b", "a" * 65, None, 5):
            with self.assertRaises(ValueError):
                validate_project_name(bad)
        self.assertEqual(collapse_title("  a\n\n b\tc  "), "a b c")
        self.assertEqual(collapse_title("x" * 100), "x" * 60)

    def test_tasks_round_trip_and_old_entries_read_as_empty(self):
        store = self.store
        store.add_project("alpha", str(self.tmp / "r"), None, "local")
        conv = store.create_conversation("alpha", "sid-1")
        # a fresh conversation carries an empty task list
        self.assertEqual(conv["tasks"], [])
        self.assertFalse(conv["pinned"])
        # an old file without the keys reads as [] / not pinned
        old = {"id": "oldconv0000", "project": "alpha", "title": "old",
               "session_id": "sid-old", "created": 1.0, "last_activity": 2.0,
               "message_count": 3}
        doc = json.loads((self.home / "conversations.json").read_text())
        doc["conversations"].append(old)
        (self.home / "conversations.json").write_text(json.dumps(doc))
        self.assertEqual(store.get_conversation("oldconv0000").get("tasks"), None)
        self.assertFalse(store.get_conversation("oldconv0000").get("pinned", False))
        by_id = {c["id"]: c for c in store.list_conversations()}
        self.assertIsNone(by_id["oldconv0000"].get("tasks"))

        entry = store.record_task(conv["id"], "task-1")
        self.assertEqual(entry["tasks"], ["task-1"])
        entry = store.record_task(conv["id"], "task-2")
        self.assertEqual(entry["tasks"], ["task-1", "task-2"])  # newest last
        # deduplicated
        entry = store.record_task(conv["id"], "task-1")
        self.assertEqual(entry["tasks"], ["task-1", "task-2"])
        # round-trips through the file
        self.assertEqual(store.get_conversation(conv["id"])["tasks"],
                         ["task-1", "task-2"])
        # bad ids are refused
        for bad in ("", "../escape", "a" * 65, None, 5, "with space"):
            with self.assertRaises(ValueError):
                store.record_task(conv["id"], bad)
        with self.assertRaises(UnknownConversation):
            store.record_task("deadbeefdead", "task-9")
        # the cap keeps the newest ids
        for i in range(150):
            store.record_task(conv["id"], "t%03d" % i)
        tasks = store.get_conversation(conv["id"])["tasks"]
        self.assertEqual(len(tasks), 100)
        self.assertEqual(tasks[-1], "t149")
        self.assertEqual(tasks[0], "t050")

    def test_pinned_round_trip_at_most_one_and_list_order(self):
        store = self.store
        store.add_project("alpha", str(self.tmp / "r"), None, "local")
        store.add_project("beta", str(self.tmp / "r2"), None, "local")
        first = store.create_conversation("alpha", "sid-1")
        second = store.create_conversation("beta", "sid-2")
        # nothing pinned yet
        self.assertIsNone(store.pinned_conversation())
        # pinning the second unpins the first: at most one
        pinned = store.pin_conversation(second["id"])
        self.assertTrue(pinned["pinned"])
        self.assertEqual(store.pinned_conversation()["id"], second["id"])
        self.assertFalse(store.get_conversation(first["id"])["pinned"])
        # pinning the first again flips back
        store.pin_conversation(first["id"])
        self.assertEqual(store.pinned_conversation()["id"], first["id"])
        self.assertFalse(store.get_conversation(second["id"])["pinned"])
        # create with pinned=True
        third = store.create_conversation("alpha", "sid-3", pinned=True, title="boss")
        self.assertTrue(third["pinned"])
        self.assertEqual(third["title"], "boss")
        self.assertEqual(store.pinned_conversation()["id"], third["id"])
        self.assertFalse(store.get_conversation(first["id"])["pinned"])
        # list order: pinned first, then newest first
        store.append_message(second["id"], "user", "bump second")
        listed = store.list_conversations()
        self.assertEqual([c["id"] for c in listed],
                         [third["id"], second["id"], first["id"]])
        # a project filter shows only that project's own conversations: the
        # boss chat belongs to its own project and does not spill into others
        listed = store.list_conversations("beta")
        self.assertEqual([c["id"] for c in listed], [second["id"]])
        listed = store.list_conversations("alpha")
        self.assertEqual([c["id"] for c in listed],
                         [third["id"], first["id"]])
        # an old entry without the pinned key is not pinned and sorts normally
        doc = json.loads((self.home / "conversations.json").read_text())
        doc["conversations"].append({"id": "legacy00000", "project": "beta",
                                      "title": "legacy", "session_id": "s",
                                      "created": 999.0, "last_activity": 999.0,
                                      "message_count": 0})
        (self.home / "conversations.json").write_text(json.dumps(doc))
        listed = store.list_conversations("beta")
        self.assertEqual([c["id"] for c in listed],
                         [second["id"], "legacy00000"])
        self.assertEqual(store.pinned_conversation()["id"], third["id"])
        with self.assertRaises(UnknownConversation):
            store.pin_conversation("deadbeefdead")


class TranscriptShortWriteTest(unittest.TestCase):
    """A transcript line that never finished being written must not make the
    whole conversation unreadable: append_message either lands every byte or
    leaves nothing behind, and a fragment a crash left at the end of the file
    never hides the messages written before it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = CockpitStore(self.tmp / "home")
        self.home = Path(self.store.home)
        self.store.add_project("alpha", str(self.tmp / "repo"), None, "local")
        self.conversation = self.store.create_conversation("alpha", "sid-1")
        self.cid = self.conversation["id"]
        self.path = Path(self.store.transcript_path(self.cid))

    def short_writer(self, failure=None):
        """An ``os.write`` that commits at most half of every request.

        That is what a write looks like when the disk fills up, when
        RLIMIT_FSIZE is hit or when the kernel takes a partial write. With
        ``failure`` the committed half is kept and the error is raised on top of
        it, which is the case that used to leave a partial line behind.
        """
        real_write = os.write

        def write(fd, data):
            payload = bytes(data)
            committed = payload[:max(1, len(payload) // 2)]
            real_write(fd, committed)
            if failure is not None:
                raise failure
            return len(committed)

        return write

    def texts(self):
        return [message["text"] for message in self.store.read_messages(self.cid)]

    def assert_every_line_is_a_record(self):
        raw = self.path.read_bytes()
        self.assertTrue(raw.endswith(b"\n"), "the transcript is not newline-terminated")
        for line in raw.splitlines():
            self.assertIsInstance(json.loads(line), dict)

    def test_every_byte_reaches_the_disk_through_a_short_write(self):
        with mock.patch.object(fleet_cockpit_store.os, "write", self.short_writer()):
            self.store.append_message(self.cid, "user", "half of me at a time")
        self.assert_every_line_is_a_record()
        self.assertEqual(self.texts(), ["half of me at a time"])

    def test_a_failed_write_leaves_no_partial_line_behind(self):
        self.store.append_message(self.cid, "user", "first")
        before = self.path.read_bytes()
        count = self.store.get_conversation(self.cid)["message_count"]
        with mock.patch.object(
                fleet_cockpit_store.os, "write",
                self.short_writer(OSError(errno.ENOSPC, "No space left on device"))):
            with self.assertRaises(OSError):
                self.store.append_message(self.cid, "assistant", "second, which will not fit")
        # the file is exactly what it was: the half-written line was cut away
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.store.get_conversation(self.cid)["message_count"], count)
        # and the conversation is still readable and still writable
        self.assertEqual(self.texts(), ["first"])
        self.store.append_message(self.cid, "assistant", "second")
        self.assert_every_line_is_a_record()
        self.assertEqual(self.texts(), ["first", "second"])

    def test_a_line_cut_short_by_a_crash_keeps_the_earlier_history(self):
        self.store.append_message(self.cid, "user", "one")
        self.store.append_message(self.cid, "assistant", "two")
        with open(self.path, "ab") as handle:
            handle.write(b'{"role": "user", "text": "cut in the mid')
        self.assertEqual(self.texts(), ["one", "two"])
        # the next append starts its own line instead of gluing onto the fragment
        self.store.append_message(self.cid, "user", "three")
        self.assert_every_line_is_a_record()
        self.assertEqual(self.texts(), ["one", "two", "three"])

    def test_a_complete_record_that_lost_its_newline_is_kept(self):
        self.store.append_message(self.cid, "user", "one")
        record = json.dumps({"role": "assistant", "text": "two", "ts": 5.0,
                             "stopped": False, "usage": None}).encode("utf-8")
        with open(self.path, "ab") as handle:
            handle.write(record)                      # the newline never landed
        self.assertEqual(self.texts(), ["one", "two"])
        self.store.append_message(self.cid, "user", "three")
        self.assert_every_line_is_a_record()
        self.assertEqual(self.texts(), ["one", "two", "three"])

    def test_a_terminated_corrupt_line_still_raises(self):
        """Only a line the end of the file cuts short is tolerated: a whole
        line that is not a message is still the corrupt state it always was."""
        self.store.append_message(self.cid, "user", "one")
        with open(self.path, "ab") as handle:
            handle.write(b"garbage\n")
        with self.assertRaises(CorruptState):
            self.store.read_messages(self.cid)

    def test_a_glued_line_salvages_every_complete_message(self):
        """A record glued behind a half-written one is recovered instead of
        making the whole conversation unreadable (issue #48)."""
        self.store.append_message(self.cid, "user", "one")

        # a prefix cut short, then the next append glued its whole record on
        with open(self.path, "ab") as handle:
            handle.write(b'{"role":"user","text":"hel'
                         b'{"role":"assistant","text":"hi","ts":2}\n')
        self.assertEqual(self.texts(), ["one", "hi"])

        # the same, but the truncation fell inside a UTF-8 character
        with open(self.path, "ab") as handle:
            handle.write(b'{"role":"user","text":"caf\xc3'
                         b'{"role":"assistant","text":"half a rune","ts":3}\n')
        self.assertEqual(self.texts(), ["one", "hi", "half a rune"])

        # two complete records on one line: neither may be lost
        with open(self.path, "ab") as handle:
            handle.write(json.dumps({"role": "user", "text": "glued a"}).encode("utf-8")
                         + json.dumps({"role": "assistant", "text": "glued b",
                                       "ts": 4}).encode("utf-8") + b"\n")
        self.assertEqual(self.texts(), ["one", "hi", "half a rune", "glued a", "glued b"])
        # appending continues on its own line, and every earlier message stays
        self.store.append_message(self.cid, "user", "two")
        self.assertTrue(self.path.read_bytes().endswith(b"\n"))
        self.assertEqual(self.texts()[-1], "two")

    def test_a_glued_line_without_a_complete_message_is_still_corrupt(self):
        """Salvage never invents messages: a broken line holding none of them
        stays the corrupt state it was."""
        self.store.append_message(self.cid, "user", "one")
        with open(self.path, "ab") as handle:
            handle.write(b'{"role":"user","text":"hel{"role":"robot","text":"x"}\n')
        with self.assertRaises(CorruptState):
            self.store.read_messages(self.cid)
        # a whole line that is only a rejected shape is still corruption
        self.path.write_bytes(b"")
        with open(self.path, "ab") as handle:
            handle.write(json.dumps({"role": "robot", "text": "x"}).encode("utf-8") + b"\n")
        with self.assertRaises(CorruptState):
            self.store.read_messages(self.cid)


class SessionAccountingTest(unittest.TestCase):
    """user_turns numbers the turns, session_tokens/total_tokens follow the
    spend, and rollover_session starts a fresh session without losing the
    conversation's total."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = CockpitStore(self.tmp / "home")
        self.home = Path(self.store.home)
        self.conversation = self.store.create_conversation("alpha", "session-1")

    def entry(self):
        return self.store.get_conversation(self.conversation["id"])

    def test_a_new_conversation_starts_every_counter_at_zero(self):
        entry = self.entry()
        self.assertEqual(entry["user_turns"], 0)
        self.assertEqual(entry["session_tokens"], 0)
        self.assertEqual(entry["total_tokens"], 0)
        self.assertEqual(entry["session_generation"], 0)

    def test_only_a_user_message_counts_a_turn(self):
        self.store.append_message(self.conversation["id"], "user", "first")
        self.store.append_message(self.conversation["id"], "assistant", "answer")
        self.store.append_message(self.conversation["id"], "system", "a marker")
        entry = self.entry()
        self.assertEqual(entry["user_turns"], 1)
        self.assertEqual(entry["title"], "first")
        self.store.append_message(self.conversation["id"], "user", "second")
        entry = self.entry()
        self.assertEqual(entry["user_turns"], 2)
        # the title is set by the first user message only
        self.assertEqual(entry["title"], "first")

    def test_an_older_entry_without_the_counters_reads_as_zero(self):
        doc = json.loads((self.home / "conversations.json").read_text())
        doc["conversations"].append({"id": "legacy000000", "project": "alpha",
                                      "title": "legacy", "session_id": "s",
                                      "created": 999.0, "last_activity": 999.0,
                                      "message_count": 2})
        (self.home / "conversations.json").write_text(json.dumps(doc))
        self.store.append_message("legacy000000", "user", "third turn")
        entry = self.store.get_conversation("legacy000000")
        # two rows in an old transcript are one completed turn
        self.assertEqual(entry["user_turns"], 2)
        self.assertEqual(self.store.add_usage("legacy000000", 5)["total_tokens"], 5)
        self.assertEqual(self.store.rollover_session("legacy000000", "fresh")[
            "session_generation"], 1)

    def test_add_usage_accumulates_in_both_counters(self):
        self.store.add_usage(self.conversation["id"], 100)
        entry = self.store.add_usage(self.conversation["id"], 25)
        self.assertEqual(entry["session_tokens"], 125)
        self.assertEqual(entry["total_tokens"], 125)
        with self.assertRaises(ValueError):
            self.store.add_usage(self.conversation["id"], -1)
        with self.assertRaises(ValueError):
            self.store.add_usage(self.conversation["id"], "lots")
        with self.assertRaises(UnknownConversation):
            self.store.add_usage("deadbeefdead", 1)

    def test_rollover_keeps_the_total_and_restarts_the_session(self):
        self.store.add_usage(self.conversation["id"], 140)
        entry = self.store.rollover_session(self.conversation["id"], "session-2")
        self.assertEqual(entry["session_id"], "session-2")
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_tokens"], 0)
        self.assertEqual(entry["total_tokens"], 140)
        entry = self.store.add_usage(self.conversation["id"], 10)
        self.assertEqual(entry["session_tokens"], 10)
        self.assertEqual(entry["total_tokens"], 150)
        with self.assertRaises(ValueError):
            self.store.rollover_session(self.conversation["id"], "")
        with self.assertRaises(UnknownConversation):
            self.store.rollover_session("deadbeefdead", "x")

    def test_add_usage_can_charge_the_session_only_its_own_share(self):
        """A message that rolled over charges the whole turn to total_tokens
        and only its post-rollover share to session_tokens."""
        self.store.add_usage(self.conversation["id"], 150)
        entry = self.store.rollover_session(self.conversation["id"], "session-2")
        self.assertEqual(entry["session_tokens"], 0)
        entry = self.store.add_usage(self.conversation["id"], 200,
                                     session_tokens=50)
        self.assertEqual(entry["session_tokens"], 50)
        self.assertEqual(entry["total_tokens"], 350)
        with self.assertRaises(ValueError):
            self.store.add_usage(self.conversation["id"], 1, session_tokens=-1)
        with self.assertRaises(ValueError):
            self.store.add_usage(self.conversation["id"], 1, session_tokens="lots")



class SessionProviderTest(unittest.TestCase):
    """The triple a conversation's session really runs on, planner included."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("sandbox", str(self.tmp), None, "local")
        self.conversation = self.store.create_conversation("sandbox", "session-1")

    def test_a_planner_triple_is_recorded_and_read_back(self):
        self.store.set_session_provider(self.conversation["id"], "claude",
                                        model="opus", effort="high")
        again = CockpitStore(self.tmp / "home").get_conversation(
            self.conversation["id"])
        self.assertEqual((again["provider"], again["model"], again["effort"]),
                         ("claude", "opus", "high"))
        self.assertFalse(again.get("fallback"))

    def test_switching_back_to_neon_clears_the_fallback_flag(self):
        self.store.set_session_provider(self.conversation["id"], "vibe",
                                        model="mistral-large-4-0",
                                        effort="high", fallback=True)
        self.assertIs(self.store.get_conversation(
            self.conversation["id"]).get("fallback"), True)
        self.store.set_session_provider(self.conversation["id"], "antigravity",
                                        model="Gemini Neon (High)", effort="high")
        entry = self.store.get_conversation(self.conversation["id"])
        self.assertEqual(entry["provider"], "antigravity")
        self.assertFalse(entry.get("fallback"))


class BossAutoStateTest(unittest.TestCase):
    """The auto-boss watcher's own document: defaults, round trip, validation.

    The watcher persists quiet mode, the day its counter belongs to, the tasks
    it already handled, its last summary and the day it last warned about the
    cap. "Never written" has to stay distinguishable from "written with nothing
    seen", because the first is what seeds the queue snapshot on deploy.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = CockpitStore(self.tmp / "home")
        self.home = Path(self.store.home)

    def test_never_written_reads_as_none_and_as_the_defaults(self):
        self.assertIsNone(self.store.load_boss_auto())
        self.assertEqual(self.store.boss_auto_state(), {
            "quiet": False, "day": "", "daily_count": 0, "seen": {},
            "last_summary": "", "cap_notified_day": ""})
        # reading never creates the file (a fresh store stays clean)
        self.assertFalse((self.home / "boss-auto.json").exists())

    def test_round_trip_is_private_atomic_and_capped(self):
        doc = self.store.save_boss_auto({
            "quiet": True, "day": "2024-05-01", "daily_count": 3,
            "seen": {"t_a": "ready", "t_b": "rejected"},
            "last_summary": "[auto] t_a ready: applied the patch",
            "cap_notified_day": "2024-04-30"})
        self.assertTrue(doc["quiet"])
        path = self.home / "boss-auto.json"
        self.assertTrue(path.exists())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse([name for name in os.listdir(self.home) if ".tmp." in name])
        reopened = CockpitStore(self.tmp / "home").load_boss_auto()
        self.assertEqual(reopened, doc)
        # the seen map is bounded: the oldest ids are forgotten first
        many = {"t_%d" % number: "ready" for number in range(3000)}
        saved = self.store.save_boss_auto({"seen": many})
        self.assertEqual(len(saved["seen"]), BOSS_AUTO_SEEN_MAX)
        self.assertIn("t_2999", saved["seen"])
        self.assertNotIn("t_0", saved["seen"])

    def test_update_merges_one_field_and_keeps_the_rest(self):
        self.store.save_boss_auto({"day": "2024-05-01", "daily_count": 2,
                                   "seen": {"t_a": "ready"},
                                   "last_summary": "first"})
        updated = self.store.update_boss_auto(quiet=True)
        self.assertTrue(updated["quiet"])
        self.assertEqual((updated["daily_count"], updated["seen"]),
                         (2, {"t_a": "ready"}))
        self.assertEqual(updated["last_summary"], "first")
        updated = self.store.update_boss_auto(last_summary="[auto] t_a ready: done")
        self.assertEqual(updated["last_summary"], "[auto] t_a ready: done")
        self.assertTrue(updated["quiet"])

    def test_a_wrong_shape_is_refused_before_it_reaches_the_disk(self):
        with self.assertRaises(ValueError):
            self.store.save_boss_auto("not a document")
        with self.assertRaises(ValueError):
            self.store.save_boss_auto({"quiet": "yes"})
        with self.assertRaises(ValueError):
            self.store.save_boss_auto({"daily_count": -1})
        with self.assertRaises(ValueError):
            self.store.save_boss_auto({"daily_count": True})
        with self.assertRaises(ValueError):
            self.store.save_boss_auto({"seen": ["t_a"]})
        self.assertFalse((self.home / "boss-auto.json").exists())

    def test_a_hand_edited_field_reads_as_its_default(self):
        path = self.home / "boss-auto.json"
        path.write_text(json.dumps({"quiet": "yes", "day": "yesterday",
                                    "daily_count": "many",
                                    "seen": {"t_a": "ready", "../x": "ready", "t_c": 5},
                                    "last_summary": "  two\nlines  ",
                                    "cap_notified_day": 5}))
        os.chmod(path, 0o600)
        doc = self.store.load_boss_auto()
        self.assertFalse(doc["quiet"])
        self.assertEqual(doc["day"], "")
        self.assertEqual(doc["daily_count"], 0)
        self.assertEqual(doc["cap_notified_day"], "")
        self.assertEqual(doc["seen"], {"t_a": "ready"})
        self.assertEqual(doc["last_summary"], "two lines")

    def test_corrupt_state_is_never_silently_emptied(self):
        path = self.home / "boss-auto.json"
        path.write_text("{not json")
        os.chmod(path, 0o600)
        with self.assertRaises(CorruptState):
            self.store.load_boss_auto()
        path.write_text(json.dumps(["not", "an", "object"]))
        with self.assertRaises(CorruptState):
            self.store.load_boss_auto()


if __name__ == "__main__":
    unittest.main()
