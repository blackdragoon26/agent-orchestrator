"""Tests for ``fleet_tui_cache`` -- the local snapshot cache of ``fleet tui``.

Stdlib only, no textual: this suite also runs under plain ``python3``.
"""

import json
import os
import stat
import tempfile
import unittest
from unittest import mock

import fleet_tui_cache


def _tasks():
    return [
        {
            "id": "t-write",
            "project": "agent-orchestrator",
            "status": "running",
            "task": "Implement multi-slot runner pool",
            "attempts": [
                {
                    "id": "worker_222222222222",
                    "kind": "worker",
                    "runner": "worker1",
                    "provider": "vibe",
                    "started": 1960.0,
                    "ended": None,
                }
            ],
        },
        {
            "id": "t-ready",
            "project": "fleet-src",
            "status": "ready",
            "task": "Add cost guard counters to agent.py",
            "attempts": [],
        },
    ]


def _runners():
    return [
        {
            "runner": "worker1",
            "arch": "arm64",
            "online": True,
            "providers": ["vibe"],
            "health": {"ok": True},
        }
    ]


def _projects():
    return [{"name": "agent-orchestrator"}, {"name": "fleet-src"}]


class TestCacheDir(unittest.TestCase):
    def test_default_is_home_cache_dir(self):
        env = {k: v for k, v in os.environ.items() if k != "FLEET_TUI_CACHE_DIR"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                fleet_tui_cache.cache_dir(),
                os.path.join(os.path.expanduser("~"), ".cache", "fleet-tui"),
            )

    def test_env_override_wins(self):
        with mock.patch.dict(os.environ, {"FLEET_TUI_CACHE_DIR": "/tmp/fleet-tui-cache-test"}):
            self.assertEqual(fleet_tui_cache.cache_dir(), "/tmp/fleet-tui-cache-test")

    def test_blank_env_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"FLEET_TUI_CACHE_DIR": "   "}):
            self.assertEqual(
                fleet_tui_cache.cache_dir(),
                os.path.join(os.path.expanduser("~"), ".cache", "fleet-tui"),
            )

    def test_env_override_is_expanded(self):
        with mock.patch.dict(os.environ, {"FLEET_TUI_CACHE_DIR": "~/x-cache"}):
            self.assertEqual(
                fleet_tui_cache.cache_dir(), os.path.expanduser("~/x-cache")
            )


class TestSnapshotRoundTrip(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_round_trip(self):
        tasks, runners, projects = _tasks(), _runners(), _projects()
        ok = fleet_tui_cache.save_snapshot(self.dir, tasks, runners, projects, 1234.5)
        self.assertTrue(ok)
        snapshot = fleet_tui_cache.load_snapshot(self.dir)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["version"], 1)
        self.assertEqual(snapshot["fetched_at"], 1234.5)
        # the raw payloads are stored exactly as given
        self.assertEqual(snapshot["tasks"], tasks)
        self.assertEqual(snapshot["runners"], runners)
        self.assertEqual(snapshot["projects"], projects)

    def test_save_creates_the_dir_on_demand_with_mode_0700(self):
        target = os.path.join(self.dir, "nested", "cache")
        self.assertFalse(os.path.exists(target))
        self.assertTrue(fleet_tui_cache.save_snapshot(target, [], [], [], 1.0))
        self.assertTrue(os.path.isdir(target))
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode) & 0o777, 0o700)
        self.assertIsNotNone(fleet_tui_cache.load_snapshot(target))

    def test_only_snapshot_json_in_the_dir(self):
        fleet_tui_cache.save_snapshot(self.dir, _tasks(), _runners(), _projects(), 5.0)
        self.assertEqual(sorted(os.listdir(self.dir)), ["snapshot.json"])

    def test_empty_payloads_round_trip(self):
        self.assertTrue(fleet_tui_cache.save_snapshot(self.dir, [], [], [], 0.0))
        snapshot = fleet_tui_cache.load_snapshot(self.dir)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["fetched_at"], 0.0)
        self.assertEqual(snapshot["tasks"], [])
        self.assertEqual(snapshot["runners"], [])
        self.assertEqual(snapshot["projects"], [])

    def test_unicode_task_spec_round_trips_exactly(self):
        task = {
            "id": "t-unicode",
            "project": "pröjekt-☕",
            "status": "running",
            "task": "café ☕ — ünïcode ✓ „quotes“ «guillemets»",
            "attempts": [{"id": "w-ü", "kind": "worker"}],
        }
        self.assertTrue(fleet_tui_cache.save_snapshot(self.dir, [task], [], [], 7.0))
        snapshot = fleet_tui_cache.load_snapshot(self.dir)
        self.assertEqual(snapshot["tasks"], [task])
        self.assertEqual(snapshot["tasks"][0]["task"], task["task"])

    def test_snapshot_file_shape(self):
        fleet_tui_cache.save_snapshot(self.dir, _tasks(), _runners(), _projects(), 42.0)
        with open(os.path.join(self.dir, "snapshot.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(
            sorted(data.keys()), ["fetched_at", "projects", "runners", "tasks", "version"]
        )
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["fetched_at"], 42.0)


class TestLoadNeverRaises(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_dir_returns_none(self):
        self.assertIsNone(
            fleet_tui_cache.load_snapshot(os.path.join(self.dir, "does-not-exist"))
        )

    def test_missing_file_returns_none(self):
        self.assertIsNone(fleet_tui_cache.load_snapshot(self.dir))

    def test_corrupt_json_returns_none(self):
        with open(os.path.join(self.dir, "snapshot.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json at all,,,")
        self.assertIsNone(fleet_tui_cache.load_snapshot(self.dir))

    def test_empty_file_returns_none(self):
        with open(os.path.join(self.dir, "snapshot.json"), "w", encoding="utf-8") as fh:
            fh.write("")
        self.assertIsNone(fleet_tui_cache.load_snapshot(self.dir))

    def test_wrong_shapes_return_none(self):
        path = os.path.join(self.dir, "snapshot.json")
        payloads = [
            [],
            "a string",
            42,
            None,
            {},
            {"version": 2, "fetched_at": 1.0, "tasks": [], "runners": [], "projects": []},
            {"version": 1, "fetched_at": "not-a-number", "tasks": [], "runners": [], "projects": []},
            {"version": 1, "fetched_at": 1.0, "tasks": {}, "runners": [], "projects": []},
            {"version": 1, "fetched_at": 1.0, "tasks": [], "runners": None, "projects": []},
            {"version": 1, "fetched_at": 1.0, "tasks": [], "runners": [], "projects": "x"},
            {"version": 1, "tasks": [], "runners": [], "projects": []},
        ]
        for payload in payloads:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            self.assertIsNone(fleet_tui_cache.load_snapshot(self.dir), repr(payload))

    def test_garbage_directory_argument_returns_none(self):
        self.assertIsNone(fleet_tui_cache.load_snapshot(None))
        self.assertIsNone(fleet_tui_cache.load_snapshot(12345))

    def test_unreadable_dir_returns_none(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("running as root: chmod cannot make a dir unreadable")
        os.chmod(self.dir, 0o000)
        try:
            self.assertIsNone(fleet_tui_cache.load_snapshot(self.dir))
        finally:
            os.chmod(self.dir, 0o700)


class TestAtomicSave(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self):
        self.assertTrue(
            fleet_tui_cache.save_snapshot(self.dir, _tasks(), _runners(), _projects(), 10.0)
        )
        return fleet_tui_cache.load_snapshot(self.dir)

    def test_failed_write_keeps_the_old_snapshot(self):
        old = self._seed()
        # the serialization itself fails: nothing is written at all
        with mock.patch.object(fleet_tui_cache.json, "dumps", side_effect=TypeError("boom")):
            self.assertFalse(
                fleet_tui_cache.save_snapshot(self.dir, ["x"], [], [], 11.0)
            )
        self.assertEqual(fleet_tui_cache.load_snapshot(self.dir), old)
        # the final rename fails: the temp file is cleaned up, the old
        # snapshot survives
        with mock.patch.object(fleet_tui_cache.os, "replace", side_effect=OSError("boom")):
            self.assertFalse(
                fleet_tui_cache.save_snapshot(self.dir, ["y"], [], [], 12.0)
            )
        self.assertEqual(fleet_tui_cache.load_snapshot(self.dir), old)
        self.assertEqual(sorted(os.listdir(self.dir)), ["snapshot.json"])

    def test_save_into_a_file_path_fails_without_raising(self):
        path = os.path.join(self.dir, "a-file")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x")
        self.assertFalse(fleet_tui_cache.save_snapshot(path, [], [], [], 1.0))
        with open(path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "x")

    def test_save_never_raises_on_garbage_arguments(self):
        self.assertFalse(
            fleet_tui_cache.save_snapshot(self.dir, [], [], [], "not-a-number")
        )
        self.assertFalse(fleet_tui_cache.save_snapshot(self.dir, object(), [], [], 1.0))
        # a non-serializable payload fails the write but keeps the old file
        old = self._seed()
        self.assertFalse(
            fleet_tui_cache.save_snapshot(self.dir, [object()], [], [], 13.0)
        )
        self.assertEqual(fleet_tui_cache.load_snapshot(self.dir), old)


if __name__ == "__main__":
    unittest.main()
