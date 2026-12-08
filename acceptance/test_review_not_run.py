"""Behavioral acceptance test: a review attempt stopped before the reviewer launched (acceptance
failed, patch did not apply) records that no review ran and names no reviewer; fleet_metrics counts
acceptance failures and other pre-review rejects apart from real reviewer verdicts.
Run from the repo root: python3 -m unittest -v test_review_not_run
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())
sys.path.insert(0, str(ROOT))
import fleet_metrics as fm  # noqa: E402

NAMES = ("alpha-w", "zeta-r")
T0 = 1_700_000_000.0


class FleetSide(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="notrun-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        self.home, self.repo = t / "home", t / "repo"
        (t / "wt").mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        worker = t / "w.sh"
        worker.write_text('#!/usr/bin/env bash\necho "edit" >> "$1/app.txt"\n')
        review = t / "r.sh"
        review.write_text(f'#!/usr/bin/env bash\ntouch "{t}/reviewer_ran"\necho \'{{"verdict": "pass"}}\'\n')
        workers = [fleet_testenv.fake_worker(n, drain=False, worker=str(worker), review=str(review))
                   for n in NAMES]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GIT_", "ORCH_WORKER", "ORCH_REVIEW")) and k != "BASH_ENV"}
        env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(t, env, workers=workers)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(t)))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def fleet(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=self.env,
                              capture_output=True, text=True, timeout=180)

    def go(self, acceptance):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "edit app",
                       "--id", "n1", "--acceptance", acceptance, "--work-limit", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.fleet("run")
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            status = c.execute("SELECT status FROM tasks WHERE id='n1'").fetchone()[0]
            atts = c.execute("SELECT id, kind, verdict FROM attempts WHERE task_id='n1' ORDER BY started").fetchall()
        return r, status, atts

    def receipts(self, aid):
        d = self.home / "attempts" / aid
        return {p.name: json.loads(p.read_text()) for p in d.glob("*.json")}

    def calls(self):
        p = self.home / "usage.json"
        u = json.loads(p.read_text()) if p.exists() else {}
        return sum(v.get("calls", 0) for v in u.values())

    def test_failed_acceptance_names_no_reviewer(self):
        r, status, atts = self.go("echo 'FAIL: test_x (m.C.test_x)'; exit 1")
        self.assertEqual(status, "escalated", r.stdout + r.stderr)
        self.assertFalse((self.t / "reviewer_ran").exists())
        reviews = [a for a in atts if a[1] == "review"]
        workers = [a for a in atts if a[1] == "worker"]
        self.assertEqual(len(reviews), 2)
        for aid, _, verdict in reviews:
            v = json.loads(verdict)
            self.assertIs(v.get("review_ran"), False, v)
            self.assertIs(v.get("acceptance_failed"), True, v)
            rec = self.receipts(aid)
            self.assertIn("start.json", rec)
            self.assertIn("exit.json", rec)
            self.assertIsNone(rec["start.json"].get("provider"), rec["start.json"])
            self.assertIs(rec["exit.json"]["verdict"].get("review_ran"), False)
            text = json.dumps(rec)
            for name in NAMES:
                self.assertNotIn(name, text, f"{aid} receipts name a reviewer that never ran")
        self.assertEqual(self.calls(), len(workers), "a reviewer that never ran was counted as used")
        self.assertNotIn("reviewed by", r.stdout)

    def test_real_review_still_names_its_reviewer(self):
        r, status, atts = self.go("true")
        self.assertEqual(status, "ready", r.stdout + r.stderr)
        self.assertTrue((self.t / "reviewer_ran").exists())
        (wid, _, _), (rid, _, verdict) = atts
        writer = self.receipts(wid)["start.json"]["provider"]
        reviewer = self.receipts(rid)["start.json"].get("provider")
        self.assertIn(reviewer, NAMES)
        self.assertNotEqual(reviewer, writer)
        self.assertIsNot(json.loads(verdict).get("review_ran"), False)
        self.assertEqual(self.calls(), 2)


SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, repo TEXT, status TEXT, created REAL, last_feedback TEXT);
CREATE TABLE attempts (id TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
  started REAL, ended REAL, tree_id TEXT, digest TEXT, verdict TEXT);
"""


class MetricsSide(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="notrun-metrics-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        (self.home / "attempts").mkdir(parents=True)
        self.db = self.home / "fleet.db"
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript(SCHEMA)
        # t1: acceptance failure with an OLD receipt naming beta, a patch that did not apply
        # (new receipt, no provider), then a real reject by beta -> escalated.
        self.task("t1", "escalated", T0)
        self.att("w1", "t1", "worker", 10, 20, "tr1", None, "alpha")
        self.att("r1", "t1", "review", 21, 81, "tr1",
                 {"verdict": "reject", "acceptance_failed": True, "reason": "acceptance failed (exit 1)"}, "beta")
        self.att("w2", "t1", "worker", 90, 100, "tr2", None, "alpha")
        self.att("r2", "t1", "review", 101, 102, "tr2",
                 {"verdict": "reject", "review_ran": False, "reason": "candidate patch did not apply for review"},
                 None)
        self.att("w3", "t1", "worker", 110, 120, "tr3", None, "alpha")
        self.att("r3", "t1", "review", 121, 131, "tr3", {"verdict": "reject", "reason": "real defect"}, "beta")
        # t2: a clean pass by beta
        self.task("t2", "ready", T0 + 1000)
        self.att("w4", "t2", "worker", 1010, 1020, "tr4", None, "alpha")
        self.att("r4", "t2", "review", 1021, 1026, "tr4", {"verdict": "pass"}, "beta")

    def task(self, tid, status, created):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO tasks (id, repo, status, created) VALUES (?, '/r', ?, ?)", (tid, status, created))

    def att(self, aid, tid, kind, s, e, tree, verdict, provider):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO attempts (id, task_id, kind, status, started, ended, tree_id, verdict) "
                      "VALUES (?, ?, ?, 'done', ?, ?, ?, ?)",
                      (aid, tid, kind, T0 + s, T0 + e, tree, json.dumps(verdict) if verdict else None))
        d = self.home / "attempts" / aid
        d.mkdir()
        body = {"attempt": aid, "task": tid, "t": T0 + s}
        if provider:
            body["provider"] = provider
        (d / "start.json").write_text(json.dumps(body))

    def report(self):
        rep = fm.build([str(self.home)], None)
        h = rep["homes"][0]
        return {t["id"]: t for t in h["tasks"]}, {p["provider"]: p for p in h["providers"]}

    def test_reviewer_counts_only_reviews_that_ran(self):
        _, provs = self.report()
        beta = provs["beta"]["as_reviewer"]
        self.assertEqual((beta["reviews"], beta["pass"], beta["reject"], beta["other"]), (2, 1, 1, 0))
        self.assertNotIn("unknown", provs, "a gated attempt was attributed to a reviewer")

    def test_task_counts(self):
        tasks, _ = self.report()
        t1, t2 = tasks["t1"], tasks["t2"]
        self.assertEqual(t1["rounds"], 1)
        self.assertEqual(t1["acceptance_failed"], 1)
        self.assertEqual(t1["pre_review_rejects"], 1)
        self.assertEqual(t1["reviewers"], ["beta"])
        self.assertEqual(t1["review_s"], 10)
        self.assertEqual((t2["rounds"], t2["acceptance_failed"], t2["pre_review_rejects"]), (1, 0, 0))

    def test_writer_counts(self):
        _, provs = self.report()
        alpha = provs["alpha"]
        self.assertEqual(alpha["acceptance_failed"], 1)
        self.assertEqual(alpha["reviews_of_its_patches"], 2)

    def test_text_and_json_output(self):
        script = ROOT / "fleet_metrics.py"
        r = subprocess.run([sys.executable, str(script), "--home", str(self.home)],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("acc_fail", r.stdout)
        r = subprocess.run([sys.executable, str(script), "--home", str(self.home), "--json"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        t1 = next(t for t in json.loads(r.stdout)["homes"][0]["tasks"] if t["id"] == "t1")
        self.assertEqual(t1["acceptance_failed"], 1)


if __name__ == "__main__":
    unittest.main()
