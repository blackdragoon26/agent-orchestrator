"""Behavioral acceptance test for preflight.py hardening.
Run from the repo root: python3 -m unittest -v test_preflight
"""
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

CLEAN = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
CLEAN.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
              "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def make_repo(path, content):
    path.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=path, env=CLEAN, check=True,
                                    capture_output=True, text=True)
    run("init", "-q")
    (path / "f").write_text(content)
    run("add", "f")
    run("commit", "-q", "-m", "c")
    return run("rev-parse", "HEAD").stdout.strip()


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.repo = t / "target"
        self.other = t / "other"
        self.sha = make_repo(self.repo, "target")
        self.other_sha = make_repo(self.other, "other")
        self.saved = {k: os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        import preflight
        self.p = importlib.reload(preflight)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def poison(self):
        os.environ["GIT_DIR"] = str(self.other / ".git")
        os.environ["GIT_WORK_TREE"] = str(self.other)
        os.environ["GIT_INDEX_FILE"] = str(self.other / ".git" / "index")

    def test_base_found(self):
        r = self.p.check_base(str(self.repo), self.sha)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["commit"], self.sha)

    def test_inherited_git_dir_ignored_for_good_base(self):
        self.poison()
        r = self.p.check_base(str(self.repo), self.sha)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["commit"], self.sha)

    def test_inherited_git_dir_cannot_fake_a_base(self):
        self.poison()
        r = self.p.check_base(str(self.repo), self.other_sha)
        self.assertFalse(r["ok"], r)

    def test_inherited_git_dir_not_leaked(self):
        self.poison()
        self.p.check_base(str(self.repo), self.sha)
        self.assertEqual(os.environ["GIT_DIR"], str(self.other / ".git"))

    def test_bad_base_and_non_repo(self):
        self.assertFalse(self.p.check_base(str(self.repo), "deadbeef")["ok"])
        self.assertFalse(self.p.check_base(str(self.repo), "")["ok"])
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        self.assertFalse(self.p.check_base(str(plain), "HEAD")["ok"])

    def test_bin_from_registry(self):
        self.p.load_workers = lambda: {
            "antigravity": {"name": "antigravity", "bin": "agy"},
            "codex": {"name": "codex"},
        }
        self.assertEqual(self.p.worker_binary("antigravity"), "agy")
        self.assertEqual(self.p.worker_binary("codex"), "codex")
        self.assertEqual(self.p.worker_binary("no-such-worker-xyz"), "no-such-worker-xyz")

    def test_missing_cli_fails_with_reason(self):
        r = self.p.preflight("no-such-worker-xyz", str(self.repo), self.sha)
        self.assertFalse(r["ok"])
        self.assertTrue(any("no-such-worker-xyz" in x for x in r["reasons"]), r["reasons"])

    def test_cli_exit_codes(self):
        env = {**CLEAN}
        good = subprocess.run([sys.executable, "preflight.py", "git", str(self.repo), self.sha],
                              cwd=os.getcwd(), env=env, capture_output=True, text=True)
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        bad = subprocess.run([sys.executable, "preflight.py", "git", str(self.repo), "deadbeef"],
                             cwd=os.getcwd(), env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 1)
        usage = subprocess.run([sys.executable, "preflight.py"], cwd=os.getcwd(), env=env,
                               capture_output=True, text=True)
        self.assertEqual(usage.returncode, 2)


if __name__ == "__main__":
    unittest.main()
