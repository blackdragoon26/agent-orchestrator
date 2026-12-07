"""Behavioral acceptance test for events.py (append-only JSONL event log).
Run from the repo root: python3 -m unittest -v test_events
"""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FLEET_HOME"] = self.tmp.name
        import events
        self.e = importlib.reload(events)
        self.log = Path(self.tmp.name) / "events.jsonl"

    def tearDown(self):
        os.environ.pop("FLEET_HOME", None)
        self.tmp.cleanup()

    def kinds(self, since=0):
        return [ev["kind"] for ev in self.e.read_since(since)]

    def test_missing_log_yields_nothing(self):
        self.assertEqual(self.kinds(), [])

    def test_emit_and_read_in_order(self):
        self.e.emit("task_claimed", task_id="t1")
        self.e.emit("verdict", task_id="t1", verdict="pass")
        evs = list(self.e.read_since(0))
        self.assertEqual([ev["kind"] for ev in evs], ["task_claimed", "verdict"])
        self.assertEqual(evs[1]["verdict"], "pass")
        self.assertIsInstance(evs[0]["ts"], float)

    def test_read_since_is_strictly_after(self):
        self.e.emit("a")
        ts = list(self.e.read_since(0))[0]["ts"]
        self.e.emit("b")
        self.assertNotIn("a", self.kinds(ts))

    def test_ts_reserved(self):
        with self.assertRaises(ValueError):
            self.e.emit("a", ts=1)

    def test_unserializable_writes_nothing(self):
        self.e.emit("a")
        before = self.log.read_bytes()
        with self.assertRaises((TypeError, ValueError)):
            self.e.emit("b", obj=object())
        with self.assertRaises((TypeError, ValueError)):
            self.e.emit("c", x=float("nan"))
        self.assertEqual(self.log.read_bytes(), before)

    def test_crashed_writer_does_not_poison_log(self):
        self.e.emit("a")
        with open(self.log, "a", encoding="utf-8") as f:
            f.write('{"kind": "partial", "ts": 1')  # writer died mid-line, no newline
        self.e.emit("b")
        self.e.emit("c")
        self.assertEqual(self.kinds(), ["a", "b", "c"])
        for line in self.log.read_text().splitlines():
            if '"b"' in line or '"c"' in line:
                json.loads(line)  # later events must be intact lines of their own

    def test_trailing_partial_line_ignored(self):
        self.e.emit("a")
        with open(self.log, "a", encoding="utf-8") as f:
            f.write('{"kind": "half')
        self.assertEqual(self.kinds(), ["a"])

    def test_garbage_lines_skipped(self):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text('not json\n[1, 2]\n{"kind": "nots"}\n{"ts": "x", "kind": "badts"}\n')
        self.e.emit("ok")
        self.assertEqual(self.kinds(), ["ok"])

    def test_concurrent_writers(self):
        code = ("import sys; sys.path.insert(0, '.'); import events\n"
                "for i in range(200): events.emit('w', n=i, pad='x' * 300)\n")
        procs = [subprocess.Popen([sys.executable, "-c", code], cwd=os.getcwd(),
                                  env={**os.environ, "FLEET_HOME": self.tmp.name})
                 for _ in range(4)]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 800)
        for line in lines:
            json.loads(line)
        self.assertEqual(len(self.kinds()), 800)


if __name__ == "__main__":
    unittest.main()
