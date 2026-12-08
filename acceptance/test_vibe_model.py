"""Behavioral acceptance test: the Vibe adapters pass the requested model and price cap, read the
model that actually ran from Vibe's session record, and exit 86 with a loud MODEL MISMATCH line
when it differs; fleet.py then discards that run's patch or verdict, benches the provider and
requeues the task without counting a revision.
Run from the repo root: python3 -m unittest -v test_vibe_model
"""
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
WANT = "mistral-large-4-0"
FAKE_VIBE = r'''#!/usr/bin/env python3
import datetime, json, os, sys, uuid
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(argv) + "\n")
wd = argv[argv.index("--workdir") + 1] if "--workdir" in argv else os.getcwd()
model = os.environ.get("FAKE_MODEL") or os.environ.get("ORCH_VIBE_MODEL") or "default-model"
if not os.environ.get("FAKE_NO_RECORD"):
    d = os.path.join(os.environ["VIBE_HOME"], "logs", "session", "unified", str(uuid.uuid4()))
    os.makedirs(d)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump({"session_id": os.path.basename(d), "start_time": now, "end_time": now,
                   "environment": {"working_directory": wd}, "origin_directory": wd,
                   "config": {"active_model": model, "model_name": model}}, f)
print("vibe says hi")
print('{"verdict":"pass"}')
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
'''


def old_record(vibe_home, wd, model, age_s):
    d = vibe_home / "logs" / "session" / "unified" / f"old-{model}-{age_s}"
    d.mkdir(parents=True)
    t = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - age_s))
    (d / "meta.json").write_text(json.dumps({"session_id": d.name, "start_time": t, "end_time": t,
                                             "environment": {"working_directory": str(wd)},
                                             "config": {"active_model": model, "model_name": model}}))


class AdapterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vibemodel-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        bin_ = t / "bin"
        bin_.mkdir()
        (bin_ / "vibe").write_text(FAKE_VIBE)
        (bin_ / "vibe").chmod(0o755)
        self.vhome = t / "vibe-home"
        self.vhome.mkdir()
        self.wt = t / "checkout"
        self.wt.mkdir()
        subprocess.run(["git", "init", "-q", str(self.wt)], check=True)
        self.log = t / "vibe.jsonl"
        (t / "prompt.txt").write_text("do the thing\n")
        (t / "spec.json").write_text(json.dumps({"task": "review this", "acceptance": "true",
                                                 "paths": "", "base": "HEAD"}))
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "ORCH_", "FAKE_")) and k != "VIBE_HOME"}
        self.env.update(PATH=f"{bin_}:{os.environ['PATH']}", VIBE_HOME=str(self.vhome), FAKE_LOG=str(self.log),
                        ORCH_VIBE_MODEL=WANT)

    def run_adapter(self, name, **extra):
        env = {**self.env, **{k: str(v) for k, v in extra.items() if v is not None}}
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
        arg = self.t / ("prompt.txt" if name == "vibe.sh" else "spec.json")
        r = subprocess.run(["bash", str(ROOT / "workers" / name), str(self.wt), str(arg)], cwd=self.t, env=env,
                           capture_output=True, text=True, timeout=60)
        calls = [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        self.assertEqual(len(calls), 1, r.stderr)
        return r, calls[0]

    def each(self):
        return ("vibe.sh", "vibe_review.sh")

    def test_matching_model_passes_through(self):
        for name in self.each():
            r, argv = self.run_adapter(name)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(argv[argv.index("--model") + 1], WANT)
            self.assertIn("vibe says hi", r.stdout)
            self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')
            r, _ = self.run_adapter(name, FAKE_EXIT=7)
            self.assertEqual(r.returncode, 7, r.stderr)

    def test_review_adapter_passes_model_and_price(self):
        _, argv = self.run_adapter("vibe_review.sh", ORCH_VIBE_MAXPRICE="2")
        self.assertEqual(argv[argv.index("--model") + 1], WANT)
        self.assertEqual(argv[argv.index("--max-price") + 1], "2")
        _, argv = self.run_adapter("vibe.sh", ORCH_VIBE_MAXPRICE="2")
        self.assertEqual(argv[argv.index("--max-price") + 1], "2")

    def test_mismatch_fails_loudly(self):
        for name in self.each():
            for code in (0, 7):
                r, _ = self.run_adapter(name, FAKE_MODEL="deepseek-flash", FAKE_EXIT=code)
                self.assertEqual(r.returncode, 86, r.stderr)
                self.assertIn("MODEL MISMATCH", r.stderr)
                self.assertIn(WANT, r.stderr)
                self.assertIn("deepseek-flash", r.stderr)

    def test_missing_record(self):
        for name in self.each():
            r, _ = self.run_adapter(name, FAKE_NO_RECORD=1)
            self.assertEqual(r.returncode, 86, r.stderr)
            self.assertIn("MODEL MISMATCH", r.stderr)
            self.assertIn("no Vibe session record", r.stderr)
            r, _ = self.run_adapter(name, FAKE_NO_RECORD=1, FAKE_EXIT=7)
            self.assertEqual(r.returncode, 7, "a failed run without a record keeps its own exit code")

    def test_other_and_stale_records_are_not_used(self):
        old_record(self.vhome, self.wt, WANT, 3600)                     # this checkout, an hour ago
        old_record(self.vhome, self.t / "elsewhere", WANT, 0)           # another checkout, now
        for name in self.each():
            r, _ = self.run_adapter(name, FAKE_NO_RECORD=1)
            self.assertEqual(r.returncode, 86, "accepted a record that is not this run's")
            r, _ = self.run_adapter(name, FAKE_MODEL="deepseek-flash")
            self.assertEqual(r.returncode, 86, "the run's own record must win over older ones")

    def test_no_model_requested_means_no_check(self):
        for name in self.each():
            r, argv = self.run_adapter(name, ORCH_VIBE_MODEL=None, FAKE_NO_RECORD=1)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("--model", argv)


class FleetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vibemodel-fleet-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        self.home, self.repo = t / "home", t / "repo"
        (t / "wt").mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        self.env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env.pop("FLEET_MISMATCH_BENCH", None)
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def script(self, name, body):
        p = self.t / name
        p.write_text("#!/usr/bin/env bash\n" + body)
        return str(p)

    def go(self, worker, review):
        env = fleet_testenv.guard(self.t, dict(self.env, ORCH_WORKER_CMD=worker, ORCH_REVIEW_CMD=review))
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t)))
        run = lambda *a: subprocess.run([sys.executable, str(ROOT / "fleet.py"), *a], cwd=self.t, env=env,
                                        capture_output=True, text=True, timeout=120)
        r = run("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "edit", "--id", "m1",
                "--work-limit", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run("run", "--once")
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            task = c.execute("SELECT status, revisions FROM tasks WHERE id='m1'").fetchone()
            reviews = c.execute("SELECT verdict FROM attempts WHERE task_id='m1' AND kind='review'").fetchall()
            patches = c.execute("SELECT COUNT(*) FROM patches WHERE task_id='m1'").fetchone()[0]
        flag = self.home / "limit.single.flag"
        return r.stdout + r.stderr, task, reviews, patches, flag

    def check_bench(self, flag):
        self.assertTrue(flag.exists(), "provider not benched after a model mismatch")
        data = json.loads(flag.read_text())
        self.assertEqual(data["source"], "model-mismatch")
        self.assertGreater(data["until"], time.time() + 6 * 3600 - 120)

    def test_worker_mismatch_discards_patch(self):
        worker = self.script("w.sh", 'echo edit >> "$1/app.txt"\n'
                                     f'echo "MODEL MISMATCH: requested {WANT}, session s1 ran deepseek-flash" >&2\n'
                                     "exit 86\n")
        review = self.script("r.sh", f'touch "{self.t}/reviewer_ran"\necho \'{{"verdict":"pass"}}\'\n')
        out, task, reviews, patches, flag = self.go(worker, review)
        self.assertEqual(task, ("queued", 0), out)
        self.assertEqual(patches, 0, "a wrong-model patch was kept")
        self.assertEqual(reviews, [])
        self.assertFalse((self.t / "reviewer_ran").exists())
        self.assertIn("MODEL MISMATCH", out)
        self.check_bench(flag)
        lessons = list(self.t.rglob("lessons.md"))
        self.assertFalse(any("MODEL MISMATCH" in p.read_text() for p in lessons), "mismatch recorded as a lesson")

    def test_review_mismatch_discards_verdict(self):
        worker = self.script("w.sh", 'echo edit >> "$1/app.txt"\n')
        review = self.script("r.sh", 'echo \'{"verdict":"pass"}\'\n'
                                     f'echo "MODEL MISMATCH: requested {WANT}, session s2 ran deepseek-flash" >&2\n'
                                     "exit 86\n")
        out, task, reviews, patches, flag = self.go(worker, review)
        self.assertEqual(task, ("review_pending", 0), out)
        self.assertEqual(patches, 1, "the worker's candidate must be kept for a later review")
        self.assertIn("MODEL MISMATCH", out)
        self.check_bench(flag)


if __name__ == "__main__":
    unittest.main()
