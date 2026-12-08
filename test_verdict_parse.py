"""Behavioral acceptance test: a reviewer's verdict is parsed even when its reason contains braces,
the JSON is pretty-printed, or chatter follows it.
Run from the repo root: python3 -m unittest -v test_verdict_parse
"""
import importlib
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
BRACES = "regex {0,40} misses '{ ' headers and {\"a\": 1} payloads"


class ParseVerdictTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)

    def test_cases(self):
        cases = [
            ('{"verdict":"pass"}', "pass", None),
            ('chatter\n' + json.dumps({"verdict": "reject", "reason": BRACES}), "reject", BRACES),
            (json.dumps({"verdict": "reject", "reason": BRACES}, indent=2) + "\nDone.\n", "reject", BRACES),
            ('{"verdict":"pass"}\n{"tokens": 1234, "cost": {"usd": 0.4}}\n', "pass", None),
            ('{"verdict":"reject","reason":"first"}\nthen\n{"verdict":"pass"}', "pass", None),
            ('```json\n{"verdict": "reject", "reason": "x } y"}\n```', "reject", "x } y"),
        ]
        for text, verdict, reason in cases:
            with self.subTest(text=text[:40]):
                got = self.f.parse_verdict(text)
                self.assertIsInstance(got, dict)
                self.assertEqual(got["verdict"], verdict)
                if reason is not None:
                    self.assertEqual(got["reason"], reason)

    def test_unparseable(self):
        for text in ("", "no json here", '{"verdict": "maybe"}', '{"tokens": 3}', '{"verdict": "pass"',
                     "{" * 50000 + "x"):
            with self.subTest(text=text[:30]):
                self.assertIsNone(self.f.parse_verdict(text))


class EndToEndTest(unittest.TestCase):
    def test_reason_with_braces_rejects_instead_of_retrying(self):
        with tempfile.TemporaryDirectory(prefix="verdict-") as d:
            t = Path(d).resolve()
            home, repo = t / "home", t / "repo"
            (t / "wt").mkdir()
            excl = t / "exclusions.json"
            excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
            review = t / "review.sh"
            out = t / "review_output.txt"
            out.write_text("thinking...\n" + json.dumps({"verdict": "reject", "reason": BRACES}) + "\nDone.\n")
            review.write_text(f"#!/usr/bin/env bash\ncat '{out}'\n")
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
            env.update(FLEET_HOME=str(home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                       ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"), ORCH_REVIEW_CMD=str(review),
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
            env = fleet_testenv.guard(t, env)
            repo.mkdir()
            for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
                subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
            run = lambda *a: subprocess.run([sys.executable, str(ROOT / "fleet.py"), *a], cwd=t, env=env,
                                            capture_output=True, text=True, timeout=120)
            r = run("submit", "--repo", str(repo), "--base", "HEAD", "--task", "edit", "--id", "v1",
                    "--work-limit", "60")
            self.assertEqual(r.returncode, 0, r.stderr)
            run("run", "--once")
            with closing(sqlite3.connect(home / "fleet.db")) as c:
                verdicts = [json.loads(v) for (v,) in c.execute(
                    "SELECT verdict FROM attempts WHERE task_id='v1' AND kind='review' AND verdict IS NOT NULL")]
            self.assertTrue(verdicts, "no review verdict recorded")
            self.assertEqual(verdicts[0]["verdict"], "reject")
            self.assertEqual(verdicts[0]["reason"], BRACES)
            self.assertFalse(fleet_testenv.real_cli_called(t))


if __name__ == "__main__":
    unittest.main()
