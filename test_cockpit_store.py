"""Behavioral tests for fleet_cockpit_store.py: projects, conversations,
transcripts, atomic writes, file modes and corrupt-state handling. Everything
runs in temp dirs; no network.
Run from the repo root: python3 -m unittest -q test_cockpit_store
"""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from fleet_cockpit_store import (
    CorruptState,
    ProjectConflict,
    UnknownConversation,
    UnknownProject,
    CockpitStore,
    collapse_title,
    load_runner_projects,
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


if __name__ == "__main__":
    unittest.main()
