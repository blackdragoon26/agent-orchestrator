"""Behavioral acceptance test: a sign-in check before any worker or review launch.

A worker entry in workers.json may carry "auth_check": an argv list run non-interactively that
exits 0 when the CLI is signed in. preflight.check_auth(entry) runs it; fleet.py runs it before
launching that provider and benches a signed-out provider instead of failing tasks on it.
Run from the repo root: python3 -m unittest -v test_signin_check
"""
import copy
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

import fleet_testenv

ROOT = Path(os.getcwd())
sys.path.insert(0, str(ROOT))


class CheckAuthTest(unittest.TestCase):
    def setUp(self):
        import preflight
        self.p = importlib.reload(preflight)
        tmp = tempfile.TemporaryDirectory(prefix="auth-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.old = os.environ.get("FLEET_AUTH_TIMEOUT")
        self.addCleanup(self.restore)

    def restore(self):
        if self.old is None:
            os.environ.pop("FLEET_AUTH_TIMEOUT", None)
        else:
            os.environ["FLEET_AUTH_TIMEOUT"] = self.old

    def entry(self, script):
        return {"name": "x", "worker": "w.sh", "auth_check": ["bash", "-c", script]}

    def test_signed_in(self):
        r = self.p.check_auth(self.entry("exit 0"))
        self.assertIs(r["ok"], True)
        self.assertIs(r["checked"], True)

    def test_signed_out(self):
        r = self.p.check_auth(self.entry("echo 'account someone@example.invalid'; exit 3"))
        self.assertIs(r["ok"], False)
        self.assertIs(r["checked"], True)
        self.assertIn("3", r["reason"])
        self.assertNotIn("someone@example.invalid", json.dumps(r), "the check's output must never be repeated")

    def test_no_check_configured(self):
        r = self.p.check_auth({"name": "x", "worker": "w.sh"})
        self.assertIs(r["ok"], True)
        self.assertIs(r["checked"], False)

    def test_timeout_is_unknown_not_signed_out(self):
        os.environ["FLEET_AUTH_TIMEOUT"] = "1"
        start = time.time()
        r = self.p.check_auth(self.entry("sleep 20"))
        self.assertLess(time.time() - start, 10)
        self.assertIsNone(r["ok"])
        self.assertIn("timed out", r["reason"])

    def test_missing_command_is_signed_out(self):
        r = self.p.check_auth({"name": "x", "worker": "w.sh", "auth_check": [str(self.t / "nope")]})
        self.assertIs(r["ok"], False)

    def test_runs_without_a_terminal_or_stdin(self):
        out = self.t / "stdin.txt"
        r = self.p.check_auth(self.entry(f'cat > "{out}"; test -t 0 && exit 9; exit 0'))
        self.assertIs(r["ok"], True)
        self.assertEqual(out.read_text(), "")


class FleetAuthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="auth-fleet-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        self.home, self.repo = t / "home", t / "repo"
        (t / "wt").mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "FLEET_", "ORCH_")) and k != "BASH_ENV"}
        self.env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)
        self.runs = t / "runs"
        self.checks = t / "checks"
        self.worker = self.script("worker.sh", 'echo w >> "{runs}"\necho edit >> "$1/app.txt"\n')
        self.review = self.script("review.sh", 'echo r >> "{runs}"\necho \'{{"verdict":"pass"}}\'\n')

    def script(self, name, body):
        p = self.t / name
        p.write_text("#!/usr/bin/env bash\n" + body.format(runs=self.runs))
        return str(p)

    def auth(self, name, code):
        return ["bash", "-c", f'echo {name} >> "{self.checks}"; exit {code}']

    def provider(self, name, auth_code=None, **flags):
        entry = fleet_testenv.fake_worker(name, worker=self.worker, review=self.review, **flags)
        if auth_code is not None:
            entry["auth_check"] = self.auth(name, auth_code)
        return entry

    def fleet(self, workers, *args, **extra):
        env = fleet_testenv.guard(self.t, dict(self.env, **extra), workers=workers)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t)))
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=env,
                              capture_output=True, text=True, timeout=120)

    def submit(self, workers, tid):
        r = self.fleet(workers, "submit", "--repo", str(self.repo), "--base", "HEAD", "--task", f"edit {tid}",
                       "--id", tid, "--work-limit", "60")
        self.assertEqual(r.returncode, 0, r.stderr)

    def task(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status, revisions FROM tasks WHERE id=?", (tid,)).fetchone()

    def lines(self, path):
        return path.read_text().split() if path.exists() else []

    def flag(self, name):
        p = self.home / f"limit.{name}.flag"
        return json.loads(p.read_text()) if p.exists() else None

    def test_signed_out_worker_is_benched_not_launched(self):
        workers = [self.provider("alpha", auth_code=1)]
        self.submit(workers, "a")
        t0 = time.time()
        r = self.fleet(workers, "run", "--once", FLEET_AUTH_BENCH="900")
        t1 = time.time()
        out = r.stdout + r.stderr
        self.assertEqual(self.lines(self.runs), [], "a signed-out provider was launched")
        self.assertEqual(self.lines(self.checks), ["alpha"])
        self.assertEqual(self.task("a"), ("queued", 0), out)
        flag = self.flag("alpha")
        self.assertIsNotNone(flag, out)
        self.assertEqual(flag["source"], "signed-out")
        self.assertTrue(t0 + 900 - 5 <= flag["until"] <= t1 + 900 + 5, flag)
        self.assertIn("signed out", out)
        db = self.home / "budget.db"
        if db.exists():
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM limits").fetchone()[0], 0)

    def test_default_auth_bench_is_thirty_minutes(self):
        workers = [self.provider("alpha", auth_code=1)]
        self.submit(workers, "a")
        t0 = time.time()
        self.fleet(workers, "run", "--once")
        t1 = time.time()
        flag = self.flag("alpha")
        self.assertTrue(t0 + 1800 - 5 <= flag["until"] <= t1 + 1800 + 5, flag)

    def test_benched_provider_stays_off_until_the_bench_ends(self):
        workers = [self.provider("alpha", auth_code=1)]
        self.submit(workers, "a")
        self.fleet(workers, "run", "--once")
        self.fleet(workers, "run", "--once")
        self.assertEqual(self.lines(self.checks), ["alpha"], "a benched provider was checked or launched again")
        self.assertEqual(self.lines(self.runs), [])

    def test_signed_in_provider_runs_and_is_checked_once_per_process(self):
        workers = [self.provider("alpha", auth_code=0)]
        self.submit(workers, "a")
        self.submit(workers, "b")
        r = self.fleet(workers, "run")
        self.assertEqual(self.task("a")[0], "ready", r.stdout + r.stderr)
        self.assertEqual(self.task("b")[0], "ready")
        self.assertEqual(self.lines(self.runs).count("w"), 2)
        self.assertEqual(self.lines(self.checks), ["alpha"], "the check result must be reused within FLEET_AUTH_TTL")

    def test_ttl_zero_checks_before_every_launch(self):
        workers = [self.provider("alpha", auth_code=0)]
        self.submit(workers, "a")
        self.submit(workers, "b")
        self.fleet(workers, "run", FLEET_AUTH_TTL="0")
        self.assertEqual(self.lines(self.checks).count("alpha"), 4)  # 2 workers + 2 self-reviews

    def test_no_auth_check_means_no_check(self):
        workers = [self.provider("alpha")]
        self.submit(workers, "a")
        r = self.fleet(workers, "run", "--once")
        self.assertEqual(self.task("a")[0], "ready", r.stdout + r.stderr)
        self.assertEqual(self.lines(self.checks), [])

    def test_check_timeout_does_not_block_the_launch(self):
        workers = [self.provider("alpha")]
        workers[0]["auth_check"] = ["bash", "-c", f'echo alpha >> "{self.checks}"; sleep 20']
        self.submit(workers, "a")
        r = self.fleet(workers, "run", "--once", FLEET_AUTH_TIMEOUT="1")
        self.assertEqual(self.task("a")[0], "ready", r.stdout + r.stderr)
        self.assertIsNone(self.flag("alpha"))

    def test_signed_out_reviewer_keeps_the_candidate(self):
        workers = [self.provider("alpha", auth_code=0, drain=False),
                   self.provider("beta", auth_code=1, drain=False)]
        self.submit(workers, "a")
        r = self.fleet(workers, "run", "--once")
        out = r.stdout + r.stderr
        self.assertEqual(self.task("a"), ("review_pending", 0), out)
        self.assertEqual(self.lines(self.runs), ["w"], "the signed-out reviewer was launched")
        self.assertEqual(self.flag("beta")["source"], "signed-out")
        self.assertIsNone(self.flag("alpha"))
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM patches WHERE task_id='a'").fetchone()[0], 1)


WORKERS = {
    "workers": [
        {"name": "a", "enabled": True, "worker": "workers/a.sh", "reset": {"type": "plan"},
         "auth_check": ["agy", "usage", "--json"]},
    ],
}
EXCL = {"paths": ["/etc"], "processes": [], "placeholders": []}


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "config").mkdir()
        (self.root / "workers").mkdir()
        (self.root / "workers" / "a.sh").write_text("#!/bin/bash\n")
        import config_validate
        self.v = importlib.reload(config_validate)

    def check(self, auth_check):
        w = copy.deepcopy(WORKERS)
        w["workers"][0]["auth_check"] = auth_check
        (self.root / "config" / "workers.json").write_text(json.dumps(w))
        (self.root / "config" / "exclusions.json").write_text(json.dumps(EXCL))
        return self.v.validate(self.root)

    def test_valid_auth_check(self):
        self.assertEqual(self.check(["agy", "usage", "--json"]), [])

    def test_invalid_auth_checks(self):
        for bad in ("agy usage", [], ["", "x"], ["agy", 3], {"cmd": "agy"}):
            problems = self.check(bad)
            self.assertTrue(problems, f"accepted auth_check={bad!r}")
            self.assertTrue(any("auth_check" in p for p in problems), problems)

    def test_shipped_config(self):
        self.assertEqual(self.v.validate(ROOT), [])
        cfg = json.loads((ROOT / "config" / "workers.json").read_text())
        by_name = {w["name"]: w for w in cfg["workers"]}
        self.assertEqual(by_name["antigravity"].get("auth_check"), ["agy", "usage", "--json"])
        self.assertNotIn("auth_check", by_name["vibe"])


if __name__ == "__main__":
    unittest.main()
