import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from queue_store import QueueStore

ROOT = Path(os.getcwd())
SHA = "a" * 40
TREE1 = "b" * 40
TREE2 = "c" * 40
PATCH1 = b"diff --git a/x b/x\n+one\n"
PATCH2 = b"diff --git a/x b/x\n+two\n"


def _digest(patch):
    return hashlib.sha256(patch).hexdigest()


FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if os.environ.get("FAKE_CLI_MODE") == "token_cap":
    print("working on it...")
    print("Stopped: token_limit")
    sys.exit(1)
print('{"verdict":"pass"}')
'''


class TestReviewerIsNeverTheWritingRunner(unittest.TestCase):
    def _store(self, tmp, **kw):
        return QueueStore(os.path.join(tmp, "queue.db"), **kw)

    def test_same_provider_review_on_but_writer_runner_cannot_review_own_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, self_review=("vibe",))
            store.submit("demo", SHA, "task", task_id="t1")
            w = store.lease_work("worker1", ["vibe"])
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            self.assertIsNone(store.lease_review("worker1", ["vibe"]))
            self.assertEqual(store.get_task("t1")["status"], "review_pending")
            rev = store.lease_review("vivobook", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], "t1")
            self.assertEqual(rev["provider"], "vibe")

    def test_writer_runner_cannot_review_even_with_a_different_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.submit("demo", SHA, "task", task_id="t1")
            w = store.lease_work("worker1", ["antigravity"])
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            self.assertIsNone(store.lease_review("worker1", ["vibe"]))
            rev = store.lease_review("oracle-main", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], "t1")

    def test_writer_runner_skips_own_task_but_still_reviews_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, self_review=("vibe",))
            store.submit("demo", SHA, "first", task_id="t1")
            store.submit("demo", SHA, "second", task_id="t2")
            w1 = store.lease_work("worker1", ["vibe"])
            store.complete_work(w1["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            w2 = store.lease_work("vivobook", ["vibe"])
            store.complete_work(w2["attempt_id"], "vivobook", 0, patch=PATCH2, tree_id=TREE2)
            rev = store.lease_review("worker1", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], w2["task_id"])
            self.assertNotEqual(rev["task_id"], w1["task_id"])

    def test_rule_follows_the_latest_patch_author_after_a_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, self_review=("vibe",))
            store.submit("demo", SHA, "task", task_id="t1")
            w = store.lease_work("worker1", ["vibe"])
            store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH1, tree_id=TREE1)
            r = store.lease_review("vivobook", ["vibe"])
            store.complete_review(r["attempt_id"], "vivobook", "reject", "needs work", TREE1, _digest(PATCH1))
            self.assertEqual(store.get_task("t1")["status"], "queued")
            w2 = store.lease_work("vivobook", ["vibe"])
            self.assertIsNotNone(w2)
            store.complete_work(w2["attempt_id"], "vivobook", 0, patch=PATCH2, tree_id=TREE2)
            self.assertIsNone(store.lease_review("vivobook", ["vibe"]))
            rev = store.lease_review("worker1", ["vibe"])
            self.assertIsNotNone(rev)
            self.assertEqual(rev["task_id"], "t1")


class ReviewAdapterScriptTest(unittest.TestCase):
    """The review adapters (workers/*_review.sh) are bounded: the prompt names
    the touched paths and forbids repo-wide reading, the model CLI gets real cap
    flags / env caps, and a token-cap stop prints one line on stderr."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="review-adapter-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.bin = self.t / "bin"
        self.bin.mkdir()
        for cli in ("vibe", "codex", "agy"):
            p = self.bin / cli
            p.write_text(FAKE_CLI)
            p.chmod(0o755)
        self.wt = self.t / "checkout"
        self.wt.mkdir()
        (self.wt / "mod.py").write_text("x = 1\n")
        (self.wt / "test_mod.py").write_text("def test_mod(): pass\n")
        self.log = self.t / "cli.jsonl"
        self.env = {"PATH": f"{self.bin}:{os.environ['PATH']}",
                    "HOME": str(self.t), "FAKE_LOG": str(self.log)}

    def run_adapter(self, name, spec, **extra_env):
        spec_path = self.t / "review_input.json"
        spec_path.write_text(json.dumps(spec))
        env = dict(self.env)
        env.update(extra_env)
        r = subprocess.run(["bash", str(ROOT / "workers" / name), str(self.wt), str(spec_path)],
                           cwd=self.t, env=env, capture_output=True, text=True, timeout=60)
        argv = json.loads(self.log.read_text().splitlines()[-1]) if self.log.exists() else None
        return r, argv

    def spec(self, **extra):
        spec = {"task": "Add widget()", "acceptance": "true",
                "paths": "mod.py  other.py\n   extra.py", "base": "abc123"}
        spec.update(extra)
        return spec

    def prompt_of(self, argv, flag="-p"):
        return argv[argv.index(flag) + 1]

    def test_vibe_prompt_names_touched_paths_and_forbids_repo_wide_reading(self):
        r, argv = self.run_adapter("vibe_review.sh", self.spec(
            acceptance_result={"code": 0, "output_tail": "OK"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')
        p = self.prompt_of(argv)
        # whitespace-collapsed touched paths are stated
        self.assertIn("mod.py other.py extra.py", p)
        # a touched module's own test file is allowed
        self.assertIn("test_mod.py", p)
        self.assertIn("Read ONLY the diff", p)
        self.assertIn("Stop reading as soon as you can decide", p)
        # no repo-wide exploration, no "read any file"
        self.assertNotIn("any file", p)
        self.assertNotIn("DESIGN.md", p)

    def test_touched_paths_are_capped_at_40(self):
        paths = " ".join("f%02d.py" % i for i in range(45))
        r, argv = self.run_adapter("vibe_review.sh", self.spec(paths=paths))
        self.assertEqual(r.returncode, 0, r.stderr)
        p = self.prompt_of(argv)
        self.assertIn("first 40 of 45", p)
        self.assertIn("f39.py", p)
        self.assertNotIn("f40.py", p)

    def test_vibe_gets_real_cap_flags_and_env_overrides_change_them(self):
        cases = [
            ({}, ("120000", "1200")),
            ({"ORCH_REVIEW_MAXTOKENS": "5000", "ORCH_REVIEW_TIMELIMIT": "90"}, ("5000", "90")),
            ({"ORCH_VIBE_TIMELIMIT": "900"}, ("120000", "900")),
            ({"ORCH_WORK_LIMIT": "1740"}, ("120000", "1740")),
            ({"ORCH_REVIEW_TIMELIMIT": "90", "ORCH_VIBE_TIMELIMIT": "900",
              "ORCH_WORK_LIMIT": "1740"}, ("120000", "90")),
        ]
        for extra_env, (tokens, limit) in cases:
            with self.subTest(extra_env=extra_env):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter("vibe_review.sh", self.spec(), **extra_env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(argv[argv.index("--max-tokens") + 1], tokens)
                self.assertEqual(argv[argv.index("--time-limit") + 1], limit)

    def test_token_cap_exit_prints_the_one_line_reason(self):
        r, argv = self.run_adapter("vibe_review.sh", self.spec(), FAKE_CLI_MODE="token_cap")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(), ["review: stopped at token cap"])
        # the model output still streamed through
        self.assertIn("Stopped: token_limit", r.stdout)

    def test_arch_pin_note_is_in_the_prompt(self):
        r, argv = self.run_adapter("vibe_review.sh", self.spec(
            arch_pin={"require_arch": "amd64", "runner_arch": "arm64"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        p = self.prompt_of(argv)
        self.assertIn("produced on arm64 for a task pinned to amd64", p)
        self.assertIn("a pass is not evidence about that arch", p)
        self.assertIn("say so in the verdict", p)
        # no arch_pin in the spec -> no note
        self.log.unlink(missing_ok=True)
        r, argv = self.run_adapter("vibe_review.sh", self.spec())
        self.assertNotIn("pinned to", self.prompt_of(argv))

    def test_codex_and_agy_prompts_name_touched_paths_and_are_capped(self):
        for name, flag in (("codex_review.sh", None), ("antigravity_review.sh", "-p")):
            with self.subTest(adapter=name):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, self.spec(), ORCH_REVIEW_TIMELIMIT="90")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')
                p = argv[-1] if flag is None else self.prompt_of(argv, flag)
                self.assertIn("mod.py other.py extra.py", p)
                self.assertIn("test_mod.py", p)
                self.assertIn("Read ONLY the diff", p)
                self.assertNotIn("any file", p)
                if name == "antigravity_review.sh":
                    self.assertEqual(argv[argv.index("--print-timeout") + 1], "90s")
                else:
                    self.assertEqual(argv[0], "exec")  # ran through codex exec

    def test_stub_review_keeps_its_verdict_line_and_can_simulate_a_token_cap(self):
        r, _ = self.run_adapter("stub_review.sh", self.spec())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), '{"verdict":"pass"}')
        self.assertEqual(r.stderr, "")
        r, _ = self.run_adapter("stub_review.sh", self.spec(), ORCH_STUB_REVIEW_CAP="token")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(), ["review: stopped at token cap"])
        self.assertEqual(r.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
