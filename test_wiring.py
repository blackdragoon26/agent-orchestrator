"""Behavioral acceptance test: fleet.py masks secrets in what it persists (live logs, exit
receipts, review reasons, feedback, lessons) but never rewrites patches, and refuses to
launch when preflight.check_capacity says disk or memory is short.
Run from the repo root: python3 -m unittest -v test_wiring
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
TOKEN = "ghp_" + "Wz8Kq2Lm7Np4Rs6Tv9Xy1Ab3Cd5Ef7Gh9Ij0"      # split: never a literal token in the repo
KEY_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "BKcwggSjAgEAAoIBAQC7Vq3fXy9Lm2Pn"   # split, fake
PEM = "-----BEGIN " + "PRIVATE KEY-----\n" + KEY_BODY + "\n" + KEY_BODY[::-1] + "\n-----END " + "PRIVATE KEY-----"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wiring-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home, self.repo, self.mem = self.t / "home", self.t / "repo", self.t / "mem"
        (self.t / "wt").mkdir()
        self.marker = self.t / "worker_ran"
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        worker = self.t / "w.sh"
        worker.write_text("#!/usr/bin/env bash\n"
                          f'touch "{self.marker}"\n'
                          f'echo "worker stdout uses {TOKEN}"\n'
                          f'echo "worker stderr uses {TOKEN}" >&2\n'
                          f"printf '%s\\n' '{PEM}'\n"
                          f'echo "config_token = \\"{TOKEN}\\"" > "$1/settings.py"\n')
        review = self.t / "r.sh"
        review.write_text("#!/usr/bin/env bash\n"
                          f"echo '{json.dumps({'verdict': 'reject', 'reason': 'hardcodes ' + TOKEN})}'\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        for k in ("FLEET_MIN_DISK_MB", "FLEET_MIN_MEM_MB"):
            env.pop(k, None)
        env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), FLEET_MEMORY_DIR=str(self.mem),
                   TMPDIR=str(self.t / "wt"), ORCH_WORKER_CMD=str(worker), ORCH_REVIEW_CMD=str(review),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(self.t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t)))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def fleet(self, *args, env=None):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=env or self.env,
                              capture_output=True, text=True, timeout=180)

    def submit(self, tid="w1"):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "add settings",
                       "--id", tid, "--work-limit", "60")
        self.assertEqual(r.returncode, 0, r.stderr)

    def status(self, tid="w1"):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]


class RedactWiringTest(Base):
    def test_persisted_output_is_masked_but_patches_are_not(self):
        self.submit()
        r = self.fleet("run")
        self.assertEqual(self.status(), "escalated", r.stdout + r.stderr)
        leaks, patches = [], []
        for p in list(self.home.rglob("*")) + list(self.mem.rglob("*")):
            if not p.is_file():
                continue
            text = p.read_bytes().decode("utf-8", "replace")
            if p.name == "candidate.patch":
                patches.append(text)
            elif p.suffix in (".json", ".log", ".md", ".txt") and (TOKEN in text or KEY_BODY in text):
                leaks.append(str(p.relative_to(self.t)))
        self.assertEqual(leaks, [], "secret persisted unmasked")
        self.assertTrue(patches, "no candidate.patch kept")
        self.assertTrue(all(TOKEN in t for t in patches), "candidate.patch was rewritten")
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            rows = c.execute("SELECT last_feedback FROM tasks").fetchall() + \
                   c.execute("SELECT verdict FROM attempts WHERE verdict IS NOT NULL").fetchall()
        for (v,) in rows:
            self.assertNotIn(TOKEN, v or "")
        masked = "".join(p.read_text(errors="replace") for p in (self.home / "attempts").rglob("exit.json"))
        self.assertIn("[REDACTED", masked)
        lessons = list(self.mem.rglob("lessons.md"))
        self.assertTrue(lessons and "hardcodes [REDACTED" in lessons[0].read_text())
        self.assertNotIn(TOKEN, r.stdout + r.stderr)

    def test_export_keeps_the_real_patch(self):
        review = self.t / "pass.sh"
        review.write_text("#!/usr/bin/env bash\necho '{\"verdict\": \"pass\"}'\n")
        env = dict(self.env, ORCH_REVIEW_CMD=str(review))
        self.submit()
        self.fleet("run", env=env)
        self.assertEqual(self.status(), "ready")
        r = self.fleet("export", "--id", "w1", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        exported = "".join(p.read_text() for p in (self.home / "export").rglob("change.patch"))
        self.assertIn(TOKEN, exported)


class CapacityWiringTest(Base):
    def test_low_disk_blocks_launch(self):
        self.submit()
        env = dict(self.env, FLEET_MIN_DISK_MB="999999999")
        r = self.fleet("run", "--once", env=env)
        self.assertFalse(self.marker.exists(), "worker launched despite low disk")
        self.assertEqual(self.status(), "queued")
        self.assertIn("disk", (r.stdout + r.stderr).lower())
        self.assertEqual([x for x in (self.t / "wt").iterdir() if x.name.startswith("fleet-wt-")], [])

    def test_low_memory_blocks_launch(self):
        self.submit()
        env = dict(self.env, FLEET_MIN_MEM_MB="999999999")
        r = self.fleet("run", "--once", env=env)
        self.assertFalse(self.marker.exists(), "worker launched despite low memory")
        self.assertEqual(self.status(), "queued")
        self.assertIn("memory", (r.stdout + r.stderr).lower())

    def test_enough_capacity_runs(self):
        review = self.t / "pass.sh"
        review.write_text("#!/usr/bin/env bash\necho '{\"verdict\": \"pass\"}'\n")
        self.submit()
        self.fleet("run", "--once", env=dict(self.env, ORCH_REVIEW_CMD=str(review)))
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.status(), "ready")


if __name__ == "__main__":
    unittest.main()
