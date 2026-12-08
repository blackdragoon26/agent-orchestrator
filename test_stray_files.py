"""Behavioral acceptance test: a candidate patch that ADDS files the task does not cover (outside
its paths, or scratch files and dotfiles) is rejected before acceptance and review, with each stray
file and why it is stray in the feedback. Files it modifies or deletes outside the declared paths are not
rejected but are listed for the reviewer to judge.
Run from the repo root: python3 -m unittest -v test_stray_files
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
REASON = ("Stray files added (remove them): .scratch_prev.py (scratch/build file), "
          "notes.txt (outside declared paths), scratch_review.sh (scratch/build file)")


S, O = "scratch/build file", "outside declared paths"


class StrayFilesUnitTest(unittest.TestCase):
    """fleet.stray_files(added, paths, task_text) -> sorted [(path, label)], the shared queue's rule
    (runner.stray_files), so fleet.py and the shared queue judge a patch identically."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)

    def test_with_paths(self):
        paths = "src/app.py, tests/,lib,./docs"
        ok = ["src/app.py", "tests/test_new.py", "lib/x/y.py", "docs/guide.md", "docs/a/b.md"]
        stray = [(".scratch_prev.py", S), ("scratch_review.sh", S), ("src/helper.py", O), ("libfoo.py", O),
                 ("docsx/a.md", O), ("tests/.scratch.py", S), ("tests/__pycache__/a.cpython-313.pyc", S),
                 ("tests/test_new.py.orig", S), ("src/.env", S), ("tests/scratch/notes.md", S)]
        self.assertEqual(self.f.stray_files(ok + [p for p, _ in stray], paths, "fix the app"), sorted(stray))

    def test_without_paths_only_scratch_is_stray(self):
        ok = ["newmod.py", "pkg/util.py", "docs/notes.md", "notscratch.py", "my.scratch.py", "build.bak/readme.md",
              "Scratch.txt"]
        stray = [".scratch_prev.py", "notes/.hidden", "scratch_review.sh", "scratch/notes.md",
                 "src/.env", "x.orig", "y.rej", "z.bak", "a.py~", ".b.py.swp", "c.pyc",
                 "pkg/__pycache__/m.cpython-313.pyc", ".fleet_prompt.txt"]
        for paths in ("", None, " , "):
            with self.subTest(paths=paths):
                self.assertEqual(self.f.stray_files(ok + stray, paths, "add a module"),
                                 sorted((p, S) for p in stray))

    def test_named_exactly(self):
        task = ("Add a .gitignore. Put CI in `.github/workflows/ci.yml` and add (.editorconfig) [.nvmrc], "
                "\".env.example\" and '.tool-versions'; then edit notes.txt and see dir/.envrc")
        ok = [".gitignore", ".github/workflows/ci.yml", ".editorconfig", ".nvmrc", ".env.example", ".tool-versions",
              "notes.txt"]
        stray = [(".envrc", S), ("sub/notes.txt", O), (".env", S)]
        self.assertEqual(self.f.stray_files(ok + [p for p, _ in stray], "src", task), sorted(stray))
        self.assertEqual(self.f.stray_files([".env"], "", None), [(".env", S)])

    def test_only_naming_allows_a_scratch_file(self):
        self.assertEqual(self.f.stray_files([".editorconfig"], ".editorconfig,src/", "x"), [(".editorconfig", S)])
        self.assertEqual(self.f.stray_files([".editorconfig"], ".editorconfig,src/", "add .editorconfig"), [])
        self.assertEqual(self.f.stray_files(["src/.env", ".github/ci.yml"], "src,.github", "x"),
                         [(".github/ci.yml", S), ("src/.env", S)])

    def test_same_answer_as_the_shared_queue(self):
        import runner
        added = ["a.py", ".env", "src/x.py", "Scratch.txt", "docs/a.md", "docsx/b.md", "z.bak", "pkg/__pycache__/m.pyc"]
        for paths, task in (("src,docs", "add a.py"), ("", "x"), ("docs/ src", "edit `.env`, z.bak.")):
            with self.subTest(paths=paths):
                self.assertEqual(self.f.stray_files(added, paths, task), runner.stray_files(added, paths, task))
                self.assertEqual(self.f.outside_paths(added, paths), runner.outside_paths(added, paths))

    def test_nothing_added(self):
        self.assertEqual(self.f.stray_files([], "src/", "x"), [])

    def test_outside_paths(self):
        changed = ["src/app.py", "README.md", "tests/test_a.py", "docs/guide.md", "docsx/a.md", "lib/z.py", "libfoo.py"]
        self.assertEqual(self.f.outside_paths(changed, "src/app.py,tests,docs,lib/"),
                         ["README.md", "docsx/a.md", "libfoo.py"])
        for paths in ("", None, " , "):
            with self.subTest(paths=paths):
                self.assertEqual(self.f.outside_paths(changed, paths), [])


class StrayFilesEndToEndTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="stray-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        self.home, self.repo = t / "home", t / "repo"
        (t / "wt").mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        worker = t / "w.sh"
        worker.write_text("#!/usr/bin/env bash\n"
                          f'n=$(ls "{t}" | grep -c "^prompt_")\n'
                          f'cp "$2" "{t}/prompt_$n.txt"\n'
                          'mkdir -p "$1/tests"\n'
                          'echo "x = 1" > "$1/app.py"\n'
                          'echo "def test(): pass" > "$1/tests/test_app.py"\n'
                          'echo "more" >> "$1/README.md"\n'
                          'if ! grep -q REVISION "$2"; then\n'
                          '  echo "tmp" > "$1/.scratch_prev.py"\n'
                          '  echo "tmp" > "$1/scratch_review.sh"\n'
                          '  echo "tmp" > "$1/notes.txt"\n'
                          'fi\n')
        review = t / "r.sh"
        review.write_text(f'#!/usr/bin/env bash\ntouch "{t}/reviewer_ran"\ncp "$2" "{t}/review_input.json"\n'
                          'echo \'{"verdict": "pass"}\'\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        env.update(FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                   ORCH_WORKER_CMD=str(worker), ORCH_REVIEW_CMD=str(review),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(t)))
        self.repo.mkdir()
        (self.repo / "README.md").write_text("readme\n")
        for args in (["init", "-q"], ["add", "README.md"], ["commit", "-q", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def fleet(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=self.env,
                              capture_output=True, text=True, timeout=180)

    def submit_and_run(self, paths, acc="true", task="add the app"):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", task,
                       "--paths", paths, "--acceptance", acc, "--id", "s1", "--work-limit", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.fleet("run")

    def test_stray_files_rejected_then_fixed(self):
        acc = f'touch "{self.t}/acc_ran_$(ls {self.t} | grep -c "^acc_ran")"'
        r = self.submit_and_run("app.py,tests/", acc)
        out = r.stdout + r.stderr
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            status, revs, fb = c.execute("SELECT status, revisions, last_feedback FROM tasks WHERE id='s1'").fetchone()
            verdicts = [json.loads(v) for (v,) in c.execute(
                "SELECT verdict FROM attempts WHERE task_id='s1' AND kind='review' AND verdict IS NOT NULL "
                "ORDER BY started")]
        self.assertEqual(status, "ready", out)
        self.assertEqual(revs, 1)
        first = verdicts[0]
        self.assertEqual(first["verdict"], "reject")
        self.assertEqual(first["stray_files"], [".scratch_prev.py", "notes.txt", "scratch_review.sh"])
        self.assertIs(first.get("review_ran"), False)
        self.assertEqual(first["reason"], REASON)
        for text in (fb, (self.t / "prompt_1.txt").read_text()):
            self.assertIn(REASON, text)
            self.assertNotIn("tests/test_app.py", text.split("Previous attempt's diff")[0])
            self.assertNotIn("README.md", text.split("Previous attempt's diff")[0])
        self.assertEqual(sorted(p.name for p in self.t.glob("acc_ran_*")), ["acc_ran_0"],
                         "acceptance must not run on a patch with stray files")
        self.assertEqual(verdicts[-1]["verdict"], "pass")
        r = self.fleet("export", "--id", "s1")
        self.assertEqual(r.returncode, 0, r.stderr)
        patch = "".join(p.read_text() for p in (self.home / "export").rglob("change.patch"))
        self.assertIn("app.py", patch)
        self.assertNotIn("scratch", patch)
        self.assertNotIn("notes.txt", patch)
        # README.md was modified outside the declared paths: not rejected, but put to the reviewer
        spec = json.loads((self.t / "review_input.json").read_text())
        self.assertEqual(spec["modified_outside_paths"], ["README.md"])
        note = spec["task"].split("add the app", 1)[1]
        self.assertIn("modified outside declared paths", note.lower())
        self.assertIn("README.md", note)
        self.assertNotIn("app.py", note.replace("README.md", ""))

    def test_everything_declared(self):
        task = "add the app, keeping .scratch_prev.py and scratch_review.sh"
        r = self.submit_and_run("app.py,tests/,README.md,notes.txt", task=task)
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            status, revs = c.execute("SELECT status, revisions FROM tasks WHERE id='s1'").fetchone()
        self.assertEqual((status, revs), ("ready", 0), r.stdout + r.stderr)
        spec = json.loads((self.t / "review_input.json").read_text())
        self.assertEqual(spec.get("modified_outside_paths", []), [])
        self.assertNotIn("outside declared paths", spec["task"].lower())
        self.assertEqual(spec["task"], task)


if __name__ == "__main__":
    unittest.main()
