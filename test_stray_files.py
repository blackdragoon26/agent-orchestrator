"""Behavioral acceptance test: leftover scratch/build/log files a worker adds are dropped when the
patch is captured, so they never reject a good patch; a candidate patch that ADDS real files the
task does not cover (outside its paths, or dotfiles) is still rejected before acceptance and review,
with each stray file and why it is stray in the feedback. Files it modifies or deletes outside the
declared paths are not rejected but are listed for the reviewer to judge.
Run from the repo root: python3 -m unittest -v test_stray_files
"""
import base64
import hashlib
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
from unittest import mock

import fleet_testenv

ROOT = Path(os.getcwd())
REASON = "Stray files added (remove them): notes.txt (outside declared paths)"


S, O = "scratch/build file", "outside declared paths"


class StrayFilesUnitTest(unittest.TestCase):
    """fleet.stray_files(added, paths, task_text) -> sorted [(path, label)], the shared queue's rule
    (runner.stray_files), so fleet.py and the shared queue judge a patch identically."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)

    def test_with_paths(self):
        paths = "src/app.py, tests/,lib,./docs,.github/,testdata/"
        ok = ["src/app.py", "tests/test_new.py", "lib/x/y.py", "docs/guide.md", "docs/a/b.md",
              ".github/workflows/ci.yml", "testdata/sample.log"]
        # Clear junk (__pycache__, .pyc, .swp, .orig, .rej, .bak, ~) is still
        # stray even inside declared paths; scratch/dot/log files outside
        # declared paths are stray as scratch/build; real files outside are
        # stray as outside declared paths.
        stray = [(".scratch_prev.py", S), ("scratch_review.sh", S), ("src/helper.py", O), ("libfoo.py", O),
                 ("docsx/a.md", O), ("tests/__pycache__/a.cpython-313.pyc", S),
                 ("tests/test_new.py.orig", S), ("tests/.tmp.swp", S), ("src/.env", S),
                 ("debug.log", S), ("other/run.log", S)]
        self.assertEqual(self.f.stray_files(ok + [p for p, _ in stray], paths, "fix the app"), sorted(stray))

    def test_without_paths_only_scratch_is_stray(self):
        ok = ["newmod.py", "pkg/util.py", "docs/notes.md", "notscratch.py", "my.scratch.py", "build.bak/readme.md",
              "Scratch.txt"]
        stray = [".scratch_prev.py", "notes/.hidden", "scratch_review.sh", "scratch/notes.md",
                 "src/.env", "x.orig", "y.rej", "z.bak", "a.py~", ".b.py.swp", "c.pyc",
                 "pkg/__pycache__/m.cpython-313.pyc", ".fleet_prompt.txt", "debug.log", "sub/run.log"]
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
        self.assertEqual(self.f.stray_files(["debug.log"], "", "create debug.log"), [])

    def test_dotfiles_and_logs_inside_paths_are_accepted_while_clear_junk_is_still_stray(self):
        self.assertEqual(
            self.f.stray_files(
                [".github/workflows/ci.yml", "src/.clang-format", "testdata/sample.log", ".editorconfig"],
                ".github/,src/,testdata/,.editorconfig",
                "x",
            ),
            [],
        )
        # Clear junk is still stray even inside declared paths.
        self.assertEqual(
            self.f.stray_files(
                ["src/__pycache__/a.pyc", "src/foo.swp", "src/a.orig", "src/a.rej", "src/a.bak", "src/a.py~"],
                "src/",
                "x",
            ),
            [
                ("src/__pycache__/a.pyc", S),
                ("src/a.bak", S),
                ("src/a.orig", S),
                ("src/a.py~", S),
                ("src/a.rej", S),
                ("src/foo.swp", S),
            ],
        )

    def test_same_answer_as_the_shared_queue(self):
        import runner
        added = ["a.py", ".env", "src/x.py", "Scratch.txt", "docs/a.md", "docsx/b.md", "z.bak", "pkg/__pycache__/m.pyc",
                 "debug.log", "sub/run.log"]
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


class DroppableScratchFilesTest(unittest.TestCase):
    """fleet.droppable_scratch_files(added, paths, task) -> sorted added scratch/build/log paths the
    capture drops, by the shared queue's rule (runner.droppable_scratch_files). A real file is never
    dropped, so stray_files still rejects it."""

    ADDED = ["app.py", "notes.txt", "src/helper.py", "acceptance/__init__.py", ".scratch_prev.py",
             "scratch_review.sh", "debug.log", "sub/run.log", "foo.bak", "__pycache__/x.pyc"]
    SCRATCH = [".scratch_prev.py", "__pycache__/x.pyc", "debug.log", "foo.bak", "scratch_review.sh", "sub/run.log"]

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)

    def test_scratch_log_and_build_files_are_dropped(self):
        self.assertEqual(self.f.droppable_scratch_files(self.ADDED, "app.py", "add the app"), self.SCRATCH)
        for paths in ("", None, " , "):
            with self.subTest(paths=paths):
                self.assertEqual(self.f.droppable_scratch_files(self.ADDED, paths, None), self.SCRATCH)

    def test_real_files_are_never_dropped(self):
        self.assertEqual(self.f.droppable_scratch_files(["notes.txt", "src/helper.py", "acceptance/__init__.py"],
                                                        "app.py", "add the app"), [])
        self.assertEqual(self.f.droppable_scratch_files([], "app.py", "add the app"), [])
        # a real file outside the declared paths stays in the patch, so it is still rejected
        self.assertEqual(self.f.stray_files(["app.py", "notes.txt"], "app.py", "add the app"),
                         [("notes.txt", O)])

    def test_named_in_the_task_or_inside_paths_is_kept(self):
        self.assertEqual(self.f.droppable_scratch_files(["debug.log"], "", "create debug.log"), [])
        self.assertEqual(self.f.droppable_scratch_files([".editorconfig"], ".editorconfig", "add .editorconfig"), [])
        self.assertEqual(self.f.droppable_scratch_files(["sample.log", "debug.log"], "sample.log,app.py", "x"),
                         ["debug.log"])
        # Dotfiles and logs inside declared paths are kept and accepted; clear
        # junk inside declared paths is still dropped.
        self.assertEqual(
            self.f.droppable_scratch_files(
                [".github/workflows/ci.yml", "src/.clang-format", "testdata/sample.log",
                 "src/__pycache__/m.pyc", "src/a.swp", "src/b.orig", "src/c.rej", "src/d.bak",
                 "debug.log", "scratch_tmp.py"],
                ".github/,src/,testdata/",
                "x",
            ),
            ["debug.log", "scratch_tmp.py", "src/__pycache__/m.pyc", "src/a.swp",
             "src/b.orig", "src/c.rej", "src/d.bak"],
        )

    def test_same_answer_as_the_shared_queue(self):
        import runner
        for paths, task in (("app.py", "add the app"), ("", None), ("debug.log,logs/", "create sample.log")):
            with self.subTest(paths=paths):
                self.assertEqual(self.f.droppable_scratch_files(self.ADDED, paths, task),
                                 runner.droppable_scratch_files(self.ADDED, paths or "", task or ""))


class ScratchDropParityTest(unittest.TestCase):
    """fleet.capture_patch and runner._report_result drop the same leftover scratch/build/log files,
    so the patch the queue stores, verify_patch checks and the reviewer applies is one set of bytes."""

    DROPPED = (".scratch_prev.py", "scratch_review.sh", "debug.log", "sub/run.log", "foo.bak", "__pycache__/x.pyc")
    REAL = ("app.py", "notes.txt", "src/helper.py", "acceptance/__init__.py")
    NAMED = (".editorconfig", "sample.log")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="drop-")
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name).resolve()
        tempdir = mock.patch.object(tempfile, "tempdir", str(t))
        tempdir.start()
        self.addCleanup(tempdir.stop)
        self.repo = t / "repo"
        self.repo.mkdir()
        excl = t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(FLEET_HOME=str(t / "home"), FLEET_EXCLUSIONS=str(excl),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(t)))
        environ = mock.patch.dict(os.environ, dict(self.env))
        environ.start()
        self.addCleanup(environ.stop)
        self.git("init", "-q")
        # repo-local settings: the runner's git calls drop every GIT_* variable
        for key, value in (("core.autocrlf", "false"), ("user.name", "t"),
                           ("user.email", "t@example.invalid")):
            self.git("config", key, value)
        (self.repo / "README.md").write_text("readme\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "seed")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env,
                              check=True, capture_output=True, text=True)

    def dirty(self):
        """A worker's leftover scratch/build/log files next to a real change."""
        for name in self.DROPPED + self.REAL + self.NAMED:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x = 1\n" if name.endswith(".py") else "leftover\n")

    def report_result(self, paths, task):
        """(patch, tree_id, digest, dropped_files) the runner posts for this worktree."""
        import runner
        bodies = []
        r = object.__new__(runner.Runner)
        # _report_result delivers through _deliver_attempt_report (spooling on
        # outage and compacting oversized patches); capture the body the queue
        # would receive without any HTTP.
        r._deliver_attempt_report = (
            lambda path, payload, spool_on_failure=True:
            bodies.append(payload) or 200)
        self.assertEqual(r._report_result({"paths": paths, "task": task}, "a1", self.repo, self.base, 0), 0)
        body = bodies[-1]
        return base64.b64decode(body["patch_b64"]), body["tree_id"], body["digest"], body["dropped_files"]

    def apply_at_base(self, patch):
        """Apply the patch to a fresh worktree at base and return the tree it writes."""
        wt = self.t / "check"
        self.git("worktree", "add", "--detach", str(wt), self.base)
        self.addCleanup(lambda: subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(wt)],
            env=self.env, capture_output=True))
        applied = subprocess.run(["git", "-C", str(wt), "apply", "--index", "-"],
                                 input=patch, env=self.env, capture_output=True)
        self.assertEqual(applied.returncode, 0, applied.stderr.decode(errors="replace"))
        return subprocess.run(["git", "-C", str(wt), "write-tree"], env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def test_fleet_capture_patch_drops_scratch_log_and_build_files(self):
        self.dirty()
        patch, tree = self.fleet_capture()
        self.assertIn(b"app.py", patch)
        for name in self.DROPPED:
            self.assertNotIn(name.encode(), patch)
        self.assertEqual(self.apply_at_base(patch), tree)

    def fleet_capture(self):
        import fleet
        return fleet.capture_patch(self.repo, self.base, "app.py", "add the app")

    def test_runner_report_result_drops_them_identically(self):
        self.dirty()
        patch, tree, digest, dropped = self.report_result("app.py", "add the app")
        self.assertEqual(digest, hashlib.sha256(patch).hexdigest())
        self.assertEqual(dropped, sorted(self.DROPPED + self.NAMED))
        for name in self.DROPPED:
            self.assertNotIn(name.encode(), patch)
        self.assertEqual(self.apply_at_base(patch), tree)
        # fleet's capture of the same content is the same patch, tree, and dropped list
        import fleet
        self.assertEqual(fleet.capture_patch(self.repo, self.base, "app.py", "add the app", return_dropped=True),
                         (patch, tree, dropped))

    def test_real_files_outside_paths_survive_and_still_reject(self):
        self.dirty()
        import runner
        patch, tree, _, _ = self.report_result("app.py", "add the app")
        for name in ("notes.txt", "src/helper.py", "acceptance/__init__.py"):
            self.assertIn(name.encode(), patch)
        self.assertEqual(runner.stray_files(["app.py", "notes.txt", "src/helper.py", "acceptance/__init__.py"],
                                            "app.py", "add the app"),
                         [("acceptance/__init__.py", O), ("notes.txt", O), ("src/helper.py", O)])
        self.assertEqual(self.apply_at_base(patch), tree)

    def test_named_scratch_and_log_files_are_kept(self):
        self.dirty()
        patch, tree, _, dropped = self.report_result("app.py,sample.log", "add .editorconfig and create sample.log")
        self.assertIn(b".editorconfig", patch)
        self.assertIn(b"sample.log", patch)
        self.assertEqual(dropped, sorted(self.DROPPED))
        for name in self.DROPPED:  # still dropped: neither the task nor paths names them
            self.assertNotIn(name.encode(), patch)
        self.assertEqual(self.apply_at_base(patch), tree)

    def test_dotfiles_and_logs_inside_declared_paths_are_kept_and_junk_listed(self):
        for name in (".github/workflows/ci.yml", "src/.clang-format", "testdata/sample.log",
                     "src/__pycache__/x.pyc", "src/foo.swp", "debug.log"):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("content\n")
        patch, tree, _, dropped = self.report_result(".github/,src/,testdata/", "add config and fixture")
        for kept in (b".github/workflows/ci.yml", b"src/.clang-format", b"testdata/sample.log"):
            self.assertIn(kept, patch)
        self.assertEqual(dropped, ["debug.log", "src/__pycache__/x.pyc", "src/foo.swp"])
        for name in dropped:
            self.assertNotIn(name.encode(), patch)
        self.assertEqual(self.apply_at_base(patch), tree)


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
                          '  echo "tmp" > "$1/foo.bak"\n'
                          '  echo "trace" > "$1/debug.log"\n'
                          '  mkdir -p "$1/sub" "$1/__pycache__"\n'
                          '  echo "trace" > "$1/sub/run.log"\n'
                          '  echo "bytecode" > "$1/__pycache__/x.pyc"\n'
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

    def export_patch(self):
        r = self.fleet("export", "--id", "s1")
        self.assertEqual(r.returncode, 0, r.stderr)
        return next((self.home / "export").rglob("change.patch"))

    def apply_at_base(self, patch_path, base_sha):
        """Apply an exported patch to a fresh worktree at base and return the tree it writes."""
        check = self.t / "check"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(check), base_sha],
                       env=self.env, check=True, capture_output=True)
        self.addCleanup(lambda: subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(check)],
            env=self.env, capture_output=True))
        applied = subprocess.run(["git", "-C", str(check), "apply", "--index", str(patch_path)],
                                 env=self.env, capture_output=True)
        self.assertEqual(applied.returncode, 0, applied.stderr.decode(errors="replace"))
        return subprocess.run(["git", "-C", str(check), "write-tree"], env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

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
        self.assertEqual(first["stray_files"], ["notes.txt"])
        self.assertIs(first.get("review_ran"), False)
        self.assertEqual(first["reason"], REASON)
        for text in (fb, (self.t / "prompt_1.txt").read_text()):
            self.assertIn(REASON, text)
            self.assertNotIn("tests/test_app.py", text.split("Previous attempt's diff")[0])
            self.assertNotIn("README.md", text.split("Previous attempt's diff")[0])
        self.assertEqual(sorted(p.name for p in self.t.glob("acc_ran_*")), ["acc_ran_0"],
                         "acceptance must not run on a patch with stray files")
        self.assertEqual(verdicts[-1]["verdict"], "pass")
        patch = self.export_patch().read_text()
        self.assertIn("app.py", patch)
        for name in ("scratch", "notes.txt", "debug.log", "run.log", "foo.bak", "x.pyc"):
            self.assertNotIn(name, patch)
        # README.md was modified outside the declared paths: not rejected, but put to the reviewer
        spec = json.loads((self.t / "review_input.json").read_text())
        self.assertEqual(spec["modified_outside_paths"], ["README.md"])
        note = spec["task"].split("add the app", 1)[1]
        self.assertIn("modified outside declared paths", note.lower())
        self.assertIn("README.md", note)
        self.assertNotIn("app.py", note.replace("README.md", ""))

    def test_leftover_scratch_and_log_files_are_dropped_at_capture(self):
        acc = f'touch "{self.t}/acc_ran_$(ls {self.t} | grep -c "^acc_ran")"'
        r = self.submit_and_run("app.py,tests/,README.md,notes.txt", acc)
        out = r.stdout + r.stderr
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            status, revs = c.execute("SELECT status, revisions FROM tasks WHERE id='s1'").fetchone()
            base_sha, = c.execute("SELECT base_sha FROM tasks WHERE id='s1'").fetchone()
            tree_id, digest = c.execute("SELECT tree_id, digest FROM patches WHERE task_id='s1'").fetchone()
            dropped_raw, = c.execute(
                "SELECT dropped_files FROM attempts WHERE task_id='s1' AND kind='worker'").fetchone()
        self.assertEqual((status, revs), ("ready", 0), out)
        self.assertEqual(
            json.loads(dropped_raw),
            [".scratch_prev.py", "__pycache__/x.pyc", "debug.log", "foo.bak",
             "scratch_review.sh", "sub/run.log"],
        )
        self.assertIn("dropped at capture:", out)
        self.assertEqual(sorted(p.name for p in self.t.glob("acc_ran_*")), ["acc_ran_0"])
        self.assertIn("add the app", json.loads((self.t / "review_input.json").read_text())["task"])
        patch_path = self.export_patch()
        patch = patch_path.read_bytes()
        self.assertEqual(hashlib.sha256(patch).hexdigest(), digest)
        self.assertIn(b"app.py", patch)
        self.assertIn(b"notes.txt", patch)
        for name in (b"scratch", b"debug.log", b"run.log", b"foo.bak", b"x.pyc"):
            self.assertNotIn(name, patch)
        self.assertEqual(self.apply_at_base(patch_path, base_sha), tree_id)
        self.assertEqual(git_status(self.repo, self.env), "")

    def test_everything_declared(self):
        task = ("add the app, keeping .scratch_prev.py and scratch_review.sh, and create debug.log")
        r = self.submit_and_run("app.py,tests/,README.md,notes.txt", task=task)
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            status, revs = c.execute("SELECT status, revisions FROM tasks WHERE id='s1'").fetchone()
        self.assertEqual((status, revs), ("ready", 0), r.stdout + r.stderr)
        spec = json.loads((self.t / "review_input.json").read_text())
        self.assertEqual(spec.get("modified_outside_paths", []), [])
        self.assertNotIn("outside declared paths", spec["task"].lower())
        self.assertEqual(spec["task"], task)
        patch = self.export_patch().read_text()
        for name in (".scratch_prev.py", "scratch_review.sh", "debug.log"):
            self.assertIn(name, patch)
        for name in ("foo.bak", "run.log", "x.pyc"):
            self.assertNotIn(name, patch)


def git_status(repo, env):
    return subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], env=env,
                          check=True, capture_output=True, text=True).stdout.strip()


if __name__ == "__main__":
    unittest.main()
