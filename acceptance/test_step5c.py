"""Behavioral acceptance test for step 5c: fallback providers and cross-model review.
Uses FLEET_CONFIG to point fleet.py at a test workers.json; never the repo's config.
Run from the repo root: python3 -m unittest -v test_step5c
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


class Step5cTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="s5c-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.home.mkdir()
        self.repo = self.t / "repo"
        self.marks = self.t / "marks"
        self.marks.mkdir()
        (self.t / "wt").mkdir()
        self.adapters = self.t / "adapters"
        self.adapters.mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        self.cfg = self.t / "workers.json"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("GIT_") and k not in ("BASH_ENV", "ORCH_WORKER_CMD", "ORCH_REVIEW_CMD")}
        self.env.update(
            FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), FLEET_MEMORY_DIR=str(self.t / "mem"),
            TMPDIR=str(self.t / "wt"),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
        )
        self.env = fleet_testenv.guard(self.t, self.env)          # PATH shims: second safety net
        self.env["FLEET_CONFIG"] = str(self.cfg)                # this test's own fake workers
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t),
                                                 "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)
        self.configure()

    # ---------- helpers ----------
    def entry(self, name, **flags):
        w = self.adapters / f"{name}.sh"
        r = self.adapters / f"{name}_review.sh"
        w.write_text(f'#!/usr/bin/env bash\necho {name} > "$1/by_{name}.txt"\ntouch "{self.marks}/wrote_{name}"\n')
        r.write_text(f'#!/usr/bin/env bash\ntouch "{self.marks}/reviewed_{name}"\necho \'{{"verdict":"pass"}}\'\n')
        e = {"name": name, "enabled": True, "worker": str(w), "review": str(r), "reset": {"type": "credits"}}
        e.update(flags)
        return e

    def configure(self, codex_enabled=True, plain=False):
        workers = [self.entry("codex", drain=True, enabled=codex_enabled),
                   self.entry("vibe", fallback=True),
                   self.entry("antigravity", fallback=True)]
        if plain:
            workers.append(self.entry("plain"))
        self.cfg.write_text(json.dumps({"workers": workers}))

    def bench(self, name):
        (self.home / f"limit.{name}.flag").write_text("x")

    def unbench(self, name):
        (self.home / f"limit.{name}.flag").unlink(missing_ok=True)

    def fleet(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t,
                              env=self.env, capture_output=True, text=True, timeout=120)

    def submit(self, tid):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "edit",
                       "--work-limit", "60", "--id", tid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def run_once(self):
        r = self.fleet("run", "--once")
        return r.stdout + r.stderr

    def status(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]

    def wrote(self):
        return sorted(p.name[6:] for p in self.marks.glob("wrote_*"))

    def reviewed(self):
        return sorted(p.name[9:] for p in self.marks.glob("reviewed_*"))

    def clear_marks(self):
        for p in self.marks.iterdir():
            p.unlink()

    # ---------- tests ----------
    def test_drain_provider_first(self):
        self.submit("a")
        out = self.run_once()
        self.assertEqual(self.status("a"), "ready", out)
        self.assertEqual(self.wrote(), ["codex"])
        self.assertEqual(self.reviewed(), ["codex"])
        self.assertNotIn("falling back", out)

    def test_fallback_when_drain_benched_with_cross_model_review(self):
        self.bench("codex")
        self.submit("a")
        out = self.run_once()
        self.assertEqual(self.status("a"), "ready", out)
        self.assertIn("codex benched, falling back", out)
        writer, reviewer = self.wrote(), self.reviewed()
        self.assertEqual(len(writer), 1)
        self.assertEqual(len(reviewer), 1)
        self.assertIn(writer[0], ("vibe", "antigravity"))
        self.assertIn(reviewer[0], ("vibe", "antigravity"))
        self.assertNotEqual(writer, reviewer)

    def test_fallback_when_drain_disabled(self):
        self.configure(codex_enabled=False)
        self.submit("a")
        out = self.run_once()
        self.assertEqual(self.status("a"), "ready", out)
        self.assertIn(self.wrote()[0], ("vibe", "antigravity"))
        self.assertNotEqual(self.wrote(), self.reviewed())

    def test_plain_provider_preferred_over_fallback(self):
        self.configure(plain=True)
        self.bench("codex")
        self.submit("a")
        self.run_once()
        self.assertEqual(self.wrote(), ["plain"])

    def test_no_self_review_on_fallback(self):
        self.bench("codex")
        self.bench("antigravity")
        self.submit("a")
        self.run_once()
        self.assertEqual(self.wrote(), ["vibe"])
        self.assertEqual(self.reviewed(), [])
        self.assertEqual(self.status("a"), "review_pending")
        self.unbench("antigravity")
        self.run_once()                                   # re-review of the stored candidate
        self.assertEqual(self.wrote(), ["vibe"])
        self.assertEqual(self.reviewed(), ["antigravity"])
        self.assertEqual(self.status("a"), "ready")

    def test_no_spin_when_no_reviewer(self):
        self.bench("codex")
        self.bench("antigravity")
        self.submit("a")
        r = subprocess.run([sys.executable, str(ROOT / "fleet.py"), "run"], cwd=self.t, env=self.env,
                           capture_output=True, text=True, timeout=60)  # must return, not loop on review_pending
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertEqual(self.status("a"), "review_pending")
        self.assertEqual(self.wrote(), ["vibe"])
        self.assertLess(r.stdout.count("no reviewer available"), 5, r.stdout[-2000:])

    def test_back_to_drain_when_unbenched(self):
        self.bench("codex")
        self.submit("a")
        self.run_once()
        self.assertNotIn("codex", self.wrote())
        self.clear_marks()
        self.unbench("codex")
        self.submit("b")
        out = self.run_once()
        self.assertEqual(self.wrote(), ["codex"])
        self.assertIn("codex back", out)
        self.clear_marks()
        self.submit("c")
        out = self.run_once()
        self.assertEqual(self.wrote(), ["codex"])
        self.assertNotIn("codex back", out)              # only on the switch, not every pick
        self.assertNotIn("falling back", out)

    def test_repo_config_marks_fallbacks_valid(self):
        r = subprocess.run([sys.executable, "config_validate.py"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
