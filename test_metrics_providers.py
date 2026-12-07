"""Behavioral acceptance test for metrics.py per-provider stats.
Run from the repo root: python3 -m unittest -v test_metrics_providers
"""
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, os.getcwd())
NOW = time.time()


class ProvidersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.att = self.home / "attempts"
        self.att.mkdir()
        self.db = self.home / "fleet.db"
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("CREATE TABLE attempts (id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT, "
                      "started REAL, ended REAL, tree_id TEXT, digest TEXT, verdict TEXT)")
            rows = [
                ("worker_a", "worker", NOW - 100, NOW - 40, None, {"cmd": "/x/workers/codex.sh"}),
                ("worker_b", "worker", NOW - 90, NOW - 60, None, {"cmd": "/x/workers/codex.sh"}),
                ("review_a", "review", NOW - 30, NOW - 20, {"verdict": "pass"}, {"cmd": "/x/workers/codex_review.sh"}),
                ("review_b", "review", NOW - 30, NOW - 10, {"verdict": "reject", "reason": "r"},
                 {"provider": "antigravity"}),
                ("review_c", "review", NOW - 25, NOW - 5, {"verdict": "limit"}, {"cmd": "/x/workers/vibe_review.sh"}),
                ("worker_old", "worker", NOW - 10 * 3600, NOW - 10 * 3600 + 50, None, {"cmd": "/x/workers/vibe.sh"}),
                ("review_noreceipt", "review", NOW - 20, NOW - 15, {"verdict": "pass"}, None),
                ("worker_bad", "worker", NOW - 20, None, None, "corrupt"),
            ]
            for aid, kind, st, en, verdict, receipt in rows:
                c.execute("INSERT INTO attempts (id,task_id,kind,status,started,ended,verdict) VALUES (?,?,?,?,?,?,?)",
                          (aid, "t", kind, "done", st, en, json.dumps(verdict) if verdict else None))
                if receipt is not None:
                    d = self.att / aid
                    d.mkdir()
                    (d / "start.json").write_text(receipt if isinstance(receipt, str)
                                                  else json.dumps({"attempt": aid, **receipt}))
        import metrics
        self.m = importlib.reload(metrics)

    def stats(self, since=None):
        with closing(self.m.connect(str(self.db))) as conn:
            return self.m.provider_stats(conn, self.att, since=since)

    def test_provider_of(self):
        self.assertEqual(self.m.provider_of(self.att, "worker_a"), "codex")
        self.assertEqual(self.m.provider_of(self.att, "review_a"), "codex")
        self.assertEqual(self.m.provider_of(self.att, "review_b"), "antigravity")
        self.assertEqual(self.m.provider_of(self.att, "review_c"), "vibe")
        self.assertEqual(self.m.provider_of(self.att, "review_noreceipt"), "unknown")
        self.assertEqual(self.m.provider_of(self.att, "worker_bad"), "unknown")

    def test_counts_and_verdicts(self):
        s = self.stats()
        self.assertEqual(s[("codex", "worker")]["count"], 2)
        self.assertAlmostEqual(s[("codex", "worker")]["seconds"], 60 + 30)
        self.assertEqual(s[("codex", "review")]["pass"], 1)
        self.assertEqual(s[("antigravity", "review")]["reject"], 1)
        self.assertEqual(s[("vibe", "review")]["limit"], 1)
        self.assertEqual(s[("vibe", "worker")]["count"], 1)
        self.assertEqual(s[("unknown", "review")]["count"], 1)
        self.assertEqual(s[("unknown", "worker")]["count"], 1)

    def test_since_filters_by_start(self):
        s = self.stats(since=NOW - 3600)
        self.assertNotIn(("vibe", "worker"), s)
        self.assertEqual(s[("codex", "worker")]["count"], 2)

    def test_cli(self):
        r = subprocess.run([sys.executable, "metrics.py", "--db", str(self.db), "--since-hours", "1"],
                           cwd=os.getcwd(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertTrue(any(l.split()[:2] == ["codex", "worker"] for l in lines if l.split()), r.stdout)
        self.assertFalse(any(l.split()[:2] == ["vibe", "worker"] for l in lines if l.split()), r.stdout)

    def test_db_opened_read_only(self):
        before = self.db.read_bytes()
        subprocess.run([sys.executable, "metrics.py", "--db", str(self.db)], cwd=os.getcwd(),
                       capture_output=True, text=True, timeout=30)
        self.assertEqual(self.db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
