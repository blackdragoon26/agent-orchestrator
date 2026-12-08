"""Behavioral tests for fleet_metrics.py, on fixture homes built in a temp dir.
Run from the repo root: python3 -m unittest -v test_fleet_metrics
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_metrics as fm  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "fleet_metrics.py"
T0 = 1_700_000_000.0

FLEET_SCHEMA = """
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, repo TEXT, base TEXT, base_sha TEXT, task TEXT,
  paths TEXT, acceptance TEXT, work_limit INTEGER, status TEXT,
  revisions INTEGER DEFAULT 0, created REAL, last_feedback TEXT);
CREATE TABLE attempts (
  id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
  started REAL, ended REAL, tree_id TEXT, digest TEXT, verdict TEXT);
CREATE TABLE patches (
  attempt_id TEXT PRIMARY KEY, task_id TEXT, base_sha TEXT,
  tree_id TEXT, digest TEXT, path TEXT);
"""


class Home:
    """A fixture FLEET_HOME: fleet.db, attempt receipts, optional budget.db."""

    def __init__(self, root, name="home", wal=False):
        self.path = Path(root) / name
        (self.path / "attempts").mkdir(parents=True)
        self.db = self.path / "fleet.db"
        with closing(sqlite3.connect(self.db)) as c:
            if wal:
                c.execute("PRAGMA journal_mode=WAL")
            c.executescript(FLEET_SCHEMA)

    def task(self, tid, status, created):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO tasks (id, repo, status, created) VALUES (?, '/r', ?, ?)",
                      (tid, status, created))

    def attempt(self, aid, tid, kind, started, ended, status="done", tree=None,
                verdict=None, receipt="default"):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO attempts (id, task_id, kind, status, started, ended, tree_id, verdict) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (aid, tid, kind, status, started, ended, tree,
                       json.dumps({"verdict": verdict, "reason": "r"}) if verdict else None))
        if receipt is not None:
            d = self.path / "attempts" / aid
            d.mkdir()
            body = {"attempt": aid, "task": tid, "t": started}
            if receipt != "default":
                body.update(receipt)
            (d / "start.json").write_text(json.dumps(body))

    def ledger(self, usage=(), limits=()):
        with closing(sqlite3.connect(self.path / "budget.db")) as c, c:
            c.execute("CREATE TABLE usage (worker TEXT NOT NULL, kind TEXT NOT NULL, "
                      "seconds REAL NOT NULL, ts REAL NOT NULL)")
            c.execute("CREATE TABLE limits (worker TEXT NOT NULL, ts REAL NOT NULL)")
            c.executemany("INSERT INTO usage VALUES (?, ?, ?, ?)", usage)
            c.executemany("INSERT INTO limits VALUES (?, ?)", limits)


def run_cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                          timeout=60)


def fingerprint(home):
    out = {}
    for p in sorted(Path(home).rglob("*")):
        if p.is_file():
            out[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return out


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        h = self.home = Home(self.root)
        # task-a: alpha writes, beta rejects, requeued, alpha rewrites, beta passes
        h.task("task-a", "ready", T0)
        h.attempt("worker_a1", "task-a", "worker", T0 + 10, T0 + 70, tree="ta1",
                  receipt={"provider": "alpha"})
        h.attempt("review_a1", "task-a", "review", T0 + 75, T0 + 95, tree="ta1", verdict="reject",
                  receipt={"provider": "beta"})
        h.attempt("worker_a2", "task-a", "worker", T0 + 125, T0 + 165, tree="ta2",
                  receipt={"provider": "alpha"})
        h.attempt("review_a2", "task-a", "review", T0 + 170, T0 + 180, tree="ta2", verdict="pass",
                  receipt={"provider": "beta"})
        # task-b: provider only in the cmd (old receipts), rejected twice -> escalated
        h.task("task-b", "escalated", T0 + 1000)
        h.attempt("worker_b1", "task-b", "worker", T0 + 1100, T0 + 1200, tree="tb1",
                  receipt={"cmd": "/x/workers/beta.sh"})
        h.attempt("review_b1", "task-b", "review", T0 + 1210, T0 + 1240, tree="tb1", verdict="reject",
                  receipt={"cmd": "/x/workers/alpha_review.sh"})
        h.attempt("worker_b2", "task-b", "worker", T0 + 1300, T0 + 1400, tree="tb2",
                  receipt={"cmd": "/x/workers/beta.sh"})
        h.attempt("review_b2", "task-b", "review", T0 + 1410, T0 + 1430, tree="tb2", verdict="reject")
        # task-c: an ambiguous attempt, then one still launching
        h.task("task-c", "running", T0 + 2000)
        h.attempt("worker_c1", "task-c", "worker", T0 + 2050, T0 + 9000, status="ambiguous",
                  receipt={"provider": "alpha"})
        h.attempt("worker_c2", "task-c", "worker", T0 + 9100, None, status="launching",
                  receipt={"provider": "alpha"})

    def report(self, since=None):
        return fm.build([str(self.home.path)], since)

    def task(self, rep, tid):
        return next(t for t in rep["homes"][0]["tasks"] if t["id"] == tid)

    def provider(self, rep, name):
        return next(p for p in rep["homes"][0]["providers"] if p["provider"] == name)


class TaskFields(Fixture):
    def test_requeued_task(self):
        t = self.task(self.report(), "task-a")
        self.assertEqual(t["state"], "ready")
        self.assertEqual(t["writer"], "alpha")
        self.assertEqual(t["reviewers"], ["beta", "beta"])
        self.assertAlmostEqual(t["queue_s"], 10 + 30)   # created->a1, review end->a2
        self.assertAlmostEqual(t["write_s"], 60 + 40)
        self.assertAlmostEqual(t["review_s"], 20 + 10)
        self.assertEqual(t["rounds"], 2)
        self.assertEqual(t["worker_attempts"], 2)
        self.assertAlmostEqual(t["elapsed_s"], 180)

    def test_provider_from_cmd_and_unknown(self):
        t = self.task(self.report(), "task-b")
        self.assertEqual(t["writer"], "beta")
        self.assertEqual(t["reviewers"], ["alpha", "unknown"])
        self.assertEqual(t["state"], "escalated")

    def test_ambiguous_and_launching_have_no_duration(self):
        t = self.task(self.report(), "task-c")
        self.assertIsNone(t["write_s"])
        self.assertTrue(t["running"])
        self.assertEqual(t["ambiguous"], 1)
        self.assertIsNone(t["elapsed_s"])
        self.assertAlmostEqual(t["queue_s"], 50 + 100)  # second wait starts at the ambiguous end

    def test_missing_receipt_is_unknown(self):
        self.home.task("task-d", "ready", T0 + 3000)
        self.home.attempt("worker_d1", "task-d", "worker", T0 + 3001, T0 + 3002, tree="td",
                          receipt=None)
        self.assertEqual(self.task(self.report(), "task-d")["writer"], "unknown")


class ProviderFields(Fixture):
    def test_writer_role(self):
        rep = self.report()
        alpha, beta = self.provider(rep, "alpha"), self.provider(rep, "beta")
        self.assertEqual((alpha["tasks"], alpha["ready"], alpha["open"]), (2, 1, 1))
        self.assertEqual(alpha["escalation_rate"], 0.0)
        self.assertEqual((beta["tasks"], beta["escalated"]), (1, 1))
        self.assertEqual(beta["escalation_rate"], 1.0)
        self.assertEqual(alpha["worker_attempts"], 4)
        self.assertAlmostEqual(alpha["write_s"]["total"], 100)
        self.assertEqual(alpha["write_s"]["n"], 2)
        # reviews of alpha's patches are linked by tree id
        self.assertEqual(alpha["reviews_of_its_patches"], 2)
        self.assertAlmostEqual(alpha["review_s_of_its_patches"]["total"], 30)
        self.assertEqual(beta["reviews_of_its_patches"], 2)
        self.assertAlmostEqual(alpha["rounds_per_task"], 1.0)   # 2 rounds over 2 tasks
        self.assertAlmostEqual(alpha["queue_s"]["median"], 40)  # waits 10, 30, 50, 100

    def test_reviewer_role(self):
        rep = self.report()
        beta = self.provider(rep, "beta")["as_reviewer"]
        self.assertEqual((beta["reviews"], beta["pass"], beta["reject"]), (2, 1, 1))
        alpha = self.provider(rep, "alpha")["as_reviewer"]
        self.assertEqual((alpha["reviews"], alpha["reject"]), (1, 1))

    def test_review_linked_to_its_tree_not_latest_writer(self):
        h = self.home
        h.task("task-e", "ready", T0 + 5000)
        h.attempt("worker_e1", "task-e", "worker", T0 + 5001, T0 + 5010, tree="te1",
                  receipt={"provider": "alpha"})
        h.attempt("worker_e2", "task-e", "worker", T0 + 5011, T0 + 5020, receipt={"provider": "beta"})
        h.attempt("review_e1", "task-e", "review", T0 + 5021, T0 + 5050, tree="te1", verdict="pass",
                  receipt={"provider": "gamma"})
        rep = self.report()
        self.assertEqual(self.task(rep, "task-e")["writer"], "alpha")  # beta made no candidate
        self.assertEqual(self.provider(rep, "alpha")["reviews_of_its_patches"], 3)

    def test_no_ledger_is_listed(self):
        rep = self.report()
        self.assertIsNone(self.provider(rep, "alpha")["ledger"])
        self.assertTrue(any("no budget.db" in u for u in rep["homes"][0]["unavailable"]))

    def test_ledger_seconds_and_limits(self):
        self.home.ledger(usage=[("alpha", "worker", 60.0, T0 + 70), ("alpha", "worker", 40.0, T0 + 165),
                                ("beta", "review", 20.0, T0 + 95)],
                         limits=[("alpha", T0 + 500), ("alpha", T0 + 600)])
        rep = self.report()
        a = self.provider(rep, "alpha")["ledger"]
        self.assertEqual(a, {"seconds": {"worker": 100.0}, "calls": 2, "limits": 2})
        self.assertEqual(self.provider(rep, "beta")["ledger"]["seconds"], {"review": 20.0})
        self.assertTrue(any(u.startswith("money cost") for u in rep["homes"][0]["unavailable"]))

    def test_unavailable_counts(self):
        un = self.report()["homes"][0]["unavailable"]
        self.assertIn("provider unknown for 1 review attempt(s): start.json has neither provider nor cmd",
                      un)
        self.assertTrue(any(u.startswith("1 ambiguous attempt(s)") for u in un))
        self.assertTrue(any(u.startswith("1 attempt(s) still launching") for u in un))


class Since(Fixture):
    def test_since_filters_tasks_and_ledger(self):
        self.home.ledger(usage=[("alpha", "worker", 60.0, T0 + 70), ("beta", "worker", 100.0, T0 + 1200)],
                         limits=[("alpha", T0 + 10)])
        rep = self.report(since=T0 + 500)
        ids = [t["id"] for t in rep["homes"][0]["tasks"]]
        self.assertEqual(ids, ["task-b", "task-c"])
        self.assertEqual(self.provider(rep, "beta")["ledger"]["calls"], 1)
        self.assertFalse(any(p["provider"] == "alpha" and p["ledger"] and p["ledger"]["calls"]
                             for p in rep["homes"][0]["providers"]))

    def test_parse_since(self):
        self.assertEqual(fm.parse_since("2h", now=10_000.0), 10_000.0 - 7200)
        self.assertEqual(fm.parse_since("3d", now=1e6), 1e6 - 3 * 86400)
        self.assertEqual(fm.parse_since("1700000000"), 1_700_000_000.0)
        self.assertIsInstance(fm.parse_since("2026-01-02"), float)
        with self.assertRaises(ValueError):
            fm.parse_since("yesterday")

    def test_cli_rejects_bad_since(self):
        r = run_cli("--home", str(self.home.path), "--since", "soon")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--since", r.stderr)


class ReadOnly(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Home(tmp.name, wal=True)
        self.home.task("task-a", "ready", T0)
        self.home.attempt("worker_a1", "task-a", "worker", T0 + 1, T0 + 2, tree="t", receipt={"provider": "alpha"})
        self.home.ledger(usage=[("alpha", "worker", 1.0, T0 + 2)])

    def test_files_unchanged(self):
        before = fingerprint(self.home.path)
        self.assertEqual(run_cli("--home", str(self.home.path)).returncode, 0)
        self.assertEqual(run_cli("--home", str(self.home.path), "--json").returncode, 0)
        self.assertEqual(fingerprint(self.home.path), before)

    def test_reads_while_a_writer_holds_the_db_and_writer_is_not_blocked(self):
        writer = sqlite3.connect(self.home.db, timeout=0, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO tasks (id, status, created) VALUES ('task-z', 'queued', ?)", (T0 + 9,))
        rep = fm.build([str(self.home.path)])
        self.assertEqual([t["id"] for t in rep["homes"][0]["tasks"]], ["task-a"])  # uncommitted unseen
        writer.execute("INSERT INTO tasks (id, status, created) VALUES ('task-y', 'queued', ?)", (T0 + 9,))
        writer.execute("COMMIT")
        rep = fm.build([str(self.home.path)])
        self.assertEqual(len(rep["homes"][0]["tasks"]), 3)

    def test_idle_wal_db_gets_no_side_files(self):
        self.assertFalse(Path(f"{self.home.db}-shm").exists())
        fm.build([str(self.home.path)])
        self.assertFalse(Path(f"{self.home.db}-shm").exists())
        self.assertFalse(Path(f"{self.home.db}-wal").exists())

    def test_connection_cannot_write(self):
        with closing(fm.open_ro(self.home.db)) as c:
            with self.assertRaises(sqlite3.OperationalError):
                c.execute("INSERT INTO tasks (id) VALUES ('x')")

    def test_missing_home_creates_nothing(self):
        missing = self.home.path.parent / "nowhere"
        r = run_cli("--home", str(missing))
        self.assertEqual(r.returncode, 1)
        self.assertIn("no fleet.db", r.stdout)
        self.assertFalse(missing.exists())

    def test_empty_db_file_is_an_error_not_a_crash(self):
        other = Path(self.home.path.parent / "empty")
        other.mkdir()
        (other / "fleet.db").write_bytes(b"")
        r = run_cli("--home", str(other))
        self.assertEqual(r.returncode, 1)
        self.assertEqual((other / "fleet.db").read_bytes(), b"")


class Cli(Fixture):
    def test_text_has_one_line_per_task_and_limits_section(self):
        r = run_cli("--home", str(self.home.path))
        self.assertEqual(r.returncode, 0, r.stderr)
        for tid in ("task-a", "task-b", "task-c"):
            self.assertEqual(sum(1 for line in r.stdout.splitlines() if line.strip().startswith(tid)), 1)
        self.assertIn("not computable from this data", r.stdout)
        self.assertIn("providers as writer", r.stdout)
        self.assertIn("providers as reviewer", r.stdout)

    def test_json_and_repeatable_home(self):
        second = Home(self.root, "second")
        second.task("task-x", "ready", T0)
        second.attempt("worker_x1", "task-x", "worker", T0 + 5, T0 + 25, tree="tx",
                       receipt={"provider": "alpha"})
        r = run_cli("--home", str(self.home.path), "--home", str(second.path), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(len(data["homes"]), 2)
        alpha = next(p for p in data["all_homes"]["providers"] if p["provider"] == "alpha")
        self.assertEqual(alpha["tasks"], 3)
        self.assertAlmostEqual(alpha["write_s"]["total"], 120)

    def test_control_characters_are_not_echoed(self):
        self.home.task("task-\x1b[2J", "ready", T0 + 7000)
        r = run_cli("--home", str(self.home.path))
        self.assertNotIn("\x1b", r.stdout)

    def test_hostile_attempt_id_is_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "start.json").write_text(json.dumps({"provider": "evil"}))
        self.home.task("task-f", "ready", T0 + 8000)
        self.home.attempt("../outside", "task-f", "worker", T0 + 8001, T0 + 8002, tree="tf", receipt=None)
        self.assertEqual(self.task(self.report(), "task-f")["writer"], "unknown")


if __name__ == "__main__":
    unittest.main()
