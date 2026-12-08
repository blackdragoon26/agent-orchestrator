"""Behavioral acceptance test: a provider that hits a usage limit is benched until the
reset time it prints, falling back to FLEET_COOLDOWN when no time can be parsed.
Run from the repo root: python3 -m unittest -v test_bench_reset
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
from datetime import datetime, timezone
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())
# 2026-12-07 18:28:00 UTC
NOW = datetime(2026, 12, 7, 18, 28, tzinfo=timezone.utc).timestamp()
H, M = 3600, 60


def at(day, hh, mm):
    return datetime(2026, 12, day, hh, mm, tzinfo=timezone.utc).timestamp()


class ParseResetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old = {k: os.environ.get(k) for k in ("TZ", "FLEET_HOME")}
        os.environ["TZ"] = "UTC"
        os.environ["FLEET_HOME"] = cls.tmp.name
        time.tzset()
        sys.path.insert(0, str(ROOT))
        import fleet
        cls.f = importlib.reload(fleet)

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        time.tzset()
        cls.tmp.cleanup()

    def p(self, text):
        return self.f.parse_reset(text, now=NOW)

    def test_clock_times(self):
        cases = {
            "You've hit your usage limit. Upgrade to Pro or try again at 9:31 PM.": at(7, 21, 31),
            "ERROR: You’ve hit your usage limit ... try again at 9:31 pm": at(7, 21, 31),
            "Error: usage limit on the 5-hour window. resets at 07:26": at(8, 7, 26),
            "try again at 21:31": at(7, 21, 31),
            "try again at 12:05 AM": at(8, 0, 5),
            "try again at 12:30 PM": at(8, 12, 30),
            "limit reached, resets at 18:28": at(8, 18, 28),
            "try again at 9:31 PM: quota renews then": at(7, 21, 31),
            "(try again at 9:31 pm)": at(7, 21, 31),
            "try again at 9:31PM, thanks": at(7, 21, 31),
            "ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 8th, 2026 2:46 AM.": at(8, 2, 46),
            "try again at December 8, 2026 2:46 AM": at(8, 2, 46),
            "try again at Dec 9th 9:05 PM.": at(9, 21, 5),
            "try again at Dec 13th, 2026 10:00 AM": at(13, 10, 0),
            "You've hit your weekly usage limit. Try again at Dec 14th 6:00 PM.": at(14, 18, 0),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.p(text), want)

    def test_relative_times(self):
        cases = {
            "Rate limited. Please try again in 2 hours 5 minutes.": NOW + 2 * H + 5 * M,
            "please try again in 45 minutes": NOW + 45 * M,
            "429 too many requests, try again in 20s": NOW + 20,
            "try again in 1h 30m": NOW + 90 * M,
            "weekly limit reached, try again in 5 days 12 hours": NOW + 5 * 24 * H + 12 * H,
            "try again in 5d 12h": NOW + 5 * 24 * H + 12 * H,
            "Your weekly limit resets in 6 days.": NOW + 6 * 24 * H,
            "try again in 1 day 2 hours 3 minutes": NOW + 26 * H + 3 * M,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.p(text), want)

    def test_unparseable_is_none(self):
        for text in ("usage limit reached", "", "resets at 25:99", "try again at 13:00 PM",
                     "try again at Feb 30, 2026 9:00 PM",
                     "try again in 0 minutes", "try again in 30 days"):
            with self.subTest(text=text):
                self.assertIsNone(self.p(text))

    def test_clock_times_across_timezones_and_dst(self):
        saved_tz = os.environ.get("TZ")
        try:
            # Non-UTC, no-DST zone (IST = UTC+05:30).
            os.environ["TZ"] = "IST-5:30"
            time.tzset()
            # 2026-12-07 18:28 UTC == 2026-12-07 23:58 IST; 00:15 IST is 17 minutes later.
            self.assertEqual(self.f.parse_reset("resets at 00:15", now=NOW), NOW + 17 * M)

            # DST zone using a POSIX TZ rule (no tzdata dependency):
            # 2026-03-08 02:30 does not exist (spring forward); 2026-11-01 01:30 repeats (fall back).
            os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
            time.tzset()
            before_gap = datetime(2026, 3, 8, 6, 0, tzinfo=timezone.utc).timestamp()  # 01:00 EST
            self.assertIsNone(self.f.parse_reset("try again at Mar 8, 2026 2:30 AM", now=before_gap))

            edt_130 = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc).timestamp()  # 01:30 EDT
            est_130 = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc).timestamp()  # 01:30 EST
            self.assertEqual(self.f.parse_reset("resets at 01:30", now=edt_130 - 600), edt_130)
            self.assertEqual(self.f.parse_reset("resets at 01:30", now=edt_130 + 600), est_130)
        finally:
            if saved_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved_tz
            time.tzset()


class BenchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bench-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        self.adapters = self.t / "adapters"
        self.adapters.mkdir()
        (self.t / "wt").mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        env.update(TZ="UTC", FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl),
                   FLEET_MEMORY_DIR=str(self.t / "mem"), TMPDIR=str(self.t / "wt"), FLEET_COOLDOWN="1",
                   ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"),
                   ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(self.t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def adapter(self, name, body):
        p = self.adapters / name
        p.write_text("#!/usr/bin/env bash\n" + body + "\n")
        return str(p)

    def limit_text(self, hours_ahead):
        when = datetime.fromtimestamp(time.time() + hours_ahead * H, tz=timezone.utc)
        return f"ERROR: You've hit your usage limit. try again at {when.strftime('%I:%M %p').lstrip('0')}."

    def fleet(self, *args, env):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=env,
                              capture_output=True, text=True, timeout=120)

    def submit(self, tid, env):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "edit",
                       "--work-limit", "60", "--id", tid, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def status(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]

    def runs(self, marker):
        return len(marker.read_text().splitlines()) if marker.exists() else 0

    def test_worker_benched_until_printed_reset(self):
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo run >> "{marker}"\necho "{self.limit_text(2)}" >&2\nexit 1')}
        self.submit("a", env)
        out = self.fleet("run", "--once", env=env)
        self.assertEqual(self.status("a"), "queued")
        self.assertEqual(self.runs(marker), 1)
        self.assertIn("until", out.stdout + out.stderr)
        time.sleep(1.5)                                   # FLEET_COOLDOWN=1 has passed
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1, "re-launched before the printed reset time")

    def test_reviewer_benched_until_printed_reset(self):
        marker = self.t / "review_runs"
        env = {**self.env, "ORCH_REVIEW_CMD": self.adapter(
            "r.sh", f'echo run >> "{marker}"\necho "{self.limit_text(3)}" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.status("a"), "review_pending")
        time.sleep(1.5)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)
        self.assertEqual(self.status("a"), "review_pending")

    def test_no_time_falls_back_to_cooldown(self):
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo run >> "{marker}"\necho "usage limit reached" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)
        time.sleep(1.5)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 2, "cooldown fallback did not expire")

    def test_clock_time_already_passed_means_tomorrow(self):
        # a printed clock time 2 minutes ago is tomorrow's reset, not an expired bench
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo run >> "{marker}"\necho "{self.limit_text(-2 / 60)}" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        time.sleep(1.5)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)

    def test_old_flag_format_still_benches(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "limit.single.flag").write_text(str(time.time()))
        marker = self.t / "worker_runs"
        env = {**self.env, "FLEET_COOLDOWN": "1200",
               "ORCH_WORKER_CMD": self.adapter("w.sh", f'echo run >> "{marker}"\necho x > "$1/f"')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 0)

    def test_limit_still_recorded_in_ledger(self):
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo "{self.limit_text(2)}" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        with closing(sqlite3.connect(self.home / "budget.db")) as c:
            self.assertEqual(c.execute("SELECT worker FROM limits").fetchall(), [("single",)])


if __name__ == "__main__":
    unittest.main()
