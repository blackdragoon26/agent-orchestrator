import hashlib
import json
import os
import re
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
if os.environ.get("FAKE_CLI_MODE") == "guard":
    print("working on it...")
    print("stopped at runaway safety guard (5000 tokens / 60s)", file=sys.stderr)
    sys.exit(1)
print('{"verdict":"pass"}')
'''

# Records its own argv, then really runs what it wraps after the duration
# (used to observe the wall-clock cap codex gets, since codex has no time flag
# of its own): timeout <seconds> <cmd> <args...>
FAKE_TIMEOUT = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["TIMEOUT"] + sys.argv[1:]) + "\n")
os.execvp(sys.argv[2], sys.argv[2:])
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


class ReviewOnlyProviderLeaseTest(unittest.TestCase):
    """A runner that advertises a review-only provider (claude) takes the
    claude review lease it advertised, and a runner that already failed to place
    that task never keeps the others waiting for a critic it cannot run."""

    AI = {"worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017"},
          "critic": {"provider": "claude", "model": "sonnet"}}

    def _store(self, tmp):
        return QueueStore(os.path.join(tmp, "queue.db"))

    def _review_pending(self, store):
        """A task written on vibe, waiting for its claude review."""
        store.submit("demo", SHA, "task", task_id="t1", ai=dict(self.AI))
        w = store.lease_work("writer-box", ["vibe"])
        self.assertEqual(w["provider"], "vibe")
        status = store.complete_work(w["attempt_id"], "writer-box", 0,
                                     patch=PATCH1, tree_id=TREE1)
        self.assertEqual(status, "review_pending")

    def test_the_review_only_provider_takes_its_own_review_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self._review_pending(store)
            rev = store.lease_review("claude-box", ["vibe", "claude"])
            self.assertIsNotNone(rev)
            self.assertEqual((rev["kind"], rev["provider"]), ("review", "claude"))
            self.assertEqual(rev["fallback_note"], "")

    def test_a_review_only_provider_is_never_a_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.submit("demo", SHA, "task", task_id="t1",
                         ai={"worker": {"provider": "claude", "model": "sonnet"}})
            # a runner that can only review on claude does not work on it: the
            # task runs on the fallback provider with the plain-words note.
            lease = store.lease_work("claude-box", ["vibe"])
            self.assertIsNotNone(lease)
            self.assertEqual(lease["provider"], "vibe")
            self.assertIn("claude", lease["fallback_note"])

    def test_a_placement_failed_runner_does_not_block_the_mistral_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self._review_pending(store)
            # the only online reviewer of claude takes the review and cannot
            # place it: it will never see this task again, so mistral reviews it.
            first = store.lease_review("claude-box", ["claude"])
            self.assertEqual(first["provider"], "claude")
            store.report_placement_failure(first["attempt_id"], "claude-box",
                                           "claude is not signed in")
            self.assertEqual(store.get_task("t1")["status"], "review_pending")
            rev = store.lease_review("vivo", ["vibe"])
            self.assertIsNotNone(rev, "the review deadlocked in review_pending")
            self.assertEqual(rev["provider"], "vibe")
            self.assertIn("claude", rev["fallback_note"])
            self.assertIn("Mistral", rev["fallback_note"])

    def test_a_placement_failed_runner_does_not_block_the_mistral_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.submit("demo", SHA, "task", task_id="t1",
                         ai={"worker": {"provider": "antigravity",
                                        "model": "Gemini Neon (High)"}})
            first = store.lease_work("gpu", ["antigravity"])
            self.assertEqual(first["provider"], "antigravity")
            store.report_placement_failure(first["attempt_id"], "gpu",
                                           "base commit missing")
            lease = store.lease_work("vivo", ["vibe"])
            self.assertIsNotNone(lease, "the task stayed queued for a dead runner")
            self.assertEqual(lease["provider"], "vibe")
            self.assertIn("antigravity", lease["fallback_note"])
            self.assertIn("Mistral", lease["fallback_note"])


class ReviewAdapterScriptTest(unittest.TestCase):
    """The review adapters (workers/*_review.sh) are bounded in what they read,
    not in tokens: the prompt names the touched paths and forbids repo-wide
    reading, the model call goes through the shared wrapper, one hidden runaway
    guard (ORCH_RUNAWAY_TOKENS / ORCH_RUNAWAY_SECONDS) is the only limit, and a
    guard stop is forwarded as one plain-words line."""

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
        # the declared paths are what the change is expected to touch, not a
        # prohibition; an outside edit must be justified by the task
        self.assertIn("not a prohibition", p)
        self.assertIn("must be justified by the task", p)
        self.assertIn("only when it is unrelated to the task", p)
        # callers/tests may be read only as far as needed to decide
        self.assertIn("callers and tests", p)
        self.assertIn("only as far as you need to decide", p)
        # still no repo-wide exploration, no "read any file"
        self.assertIn("Do not explore the rest of the repo", p)
        self.assertNotIn("Read ONLY", p)
        self.assertNotIn("may only touch", p)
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

    def test_vibe_review_gets_the_one_guard_not_a_small_cap(self):
        # ONE guard: ORCH_RUNAWAY_TOKENS (default 2000000 NEW tokens: uncached
        # input + output) and ORCH_RUNAWAY_SECONDS (default 1800) seconds for
        # the whole review, an explicit override wins, and the lease's
        # ORCH_WORK_LIMIT is the ceiling when it is smaller. There is no
        # 120000/600000 patch-scaled cap and no 600 s review cap left.
        cases = [
            ({}, ("2000000", "1800")),
            ({"ORCH_RUNAWAY_TOKENS": "5000"}, ("5000", "1800")),
            ({"ORCH_RUNAWAY_SECONDS": "600"}, ("2000000", "600")),
            ({"ORCH_REVIEW_TIMELIMIT": "90"}, ("2000000", "90")),
            ({"ORCH_VIBE_TIMELIMIT": "900"}, ("2000000", "900")),
            ({"ORCH_WORK_LIMIT": "1740"}, ("2000000", "1740")),
            ({"ORCH_WORK_LIMIT": "300"}, ("2000000", "300")),
            ({"ORCH_WORK_LIMIT": "1740", "ORCH_REVIEW_TIMELIMIT": "90"},
             ("2000000", "90")),
            # the runner names the critic model's context window: the budget
            # scales with it (4 x the window) unless the operator pinned one
            ({"ORCH_CONTEXT_TOKENS": "1048576"}, ("4194304", "1800")),
            ({"ORCH_CONTEXT_TOKENS": "262144"}, ("2000000", "1800")),
            ({"ORCH_CONTEXT_TOKENS": "1048576", "ORCH_RUNAWAY_TOKENS": "5000"},
             ("5000", "1800")),
        ]
        for extra_env, (tokens, limit) in cases:
            with self.subTest(extra_env=extra_env):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter("vibe_review.sh", self.spec(), **extra_env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(argv[argv.index("--max-tokens") + 1], tokens)
                self.assertEqual(argv[argv.index("--time-limit") + 1], limit)
                self.assertNotIn("--max-turns", argv)

    def test_model_call_goes_through_the_wrapper_in_every_adapter(self):
        # Grep the invocation in the adapter sources; no CLI is executed here.
        # The Vibe adapters hand the run to workers/_vibe_loop.py, which itself
        # calls the CLI through run_vibe; the others call run_worker directly.
        adapters = {"codex_review.sh": "codex", "antigravity_review.sh": "agy"}
        for name, cli in adapters.items():
            with self.subTest(adapter=name):
                src = (ROOT / "workers" / name).read_text(encoding="utf-8")
                lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
                # the wrapper is invoked with the CLI as its first argument
                self.assertTrue(any(re.search(r"run_worker\s+%s\b" % cli, l)
                                   for l in lines),
                                f"{name}: no run_worker invocation of {cli}")
                # and the bare CLI is never invoked, with or without timeout in front
                for l in lines:
                    self.assertIsNone(re.match(r"\s*(?:timeout\s+\S+\s+)?%s\b" % cli, l),
                                      f"{name}: bare CLI call not behind the wrapper: {l}")
        with self.subTest(adapter="vibe_review.sh"):
            src = (ROOT / "workers" / "vibe_review.sh").read_text(encoding="utf-8")
            lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
            self.assertTrue(any("run_vibe python3 -I \"$VIBE_LOOP\"" in l for l in lines))
            for l in lines:
                self.assertIsNone(re.match(r"\s*(?:timeout\s+\S+\s+)?vibe\b", l),
                                  f"vibe_review.sh: bare CLI call: {l}")
        with self.subTest(adapter="stub_review.sh"):
            src = (ROOT / "workers" / "stub_review.sh").read_text(encoding="utf-8")
            lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
            self.assertFalse(any(re.search(r"\b(codex|agy|vibe)\b", l) for l in lines))

    def test_no_token_cap_reaches_any_adapter(self):
        # vibe gets the guard's whole token budget; codex and agy have no token
        # flag at all, and neither trims the diff handed to the reviewer
        r, argv = self.run_adapter("vibe_review.sh", self.spec())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "2000000")
        for name in ("codex_review.sh", "antigravity_review.sh"):
            with self.subTest(adapter=name):
                src = (ROOT / "workers" / name).read_text(encoding="utf-8")
                code_lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
                self.assertFalse(any("--max-tokens" in l for l in code_lines), name)
                self.assertFalse(any("head -c" in l for l in code_lines), name)
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, self.spec())
                self.assertEqual(r.returncode, 0, r.stderr)
                prompt = argv[-1] if name == "codex_review.sh" else self.prompt_of(argv)
                self.assertIn("git diff abc123", prompt)
                self.assertNotIn("head -c", prompt)
                self.assertNotIn("capped at", prompt)

    def test_no_env_default_time_limit_is_the_guard_in_every_adapter(self):
        # no ORCH_* env var at all: every review runs under the guard's 1800 s,
        # never the old 600 s cap
        for name, flag, want in (("vibe_review.sh", "--time-limit", "1800"),
                                 ("antigravity_review.sh", "--print-timeout", "1800s")):
            with self.subTest(adapter=name):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, self.spec())
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(argv[argv.index(flag) + 1], want)
        # codex has no time flag: observe the wall-clock cap with a recording
        # timeout shim in front of PATH (it execs what it wraps)
        with self.subTest(adapter="codex_review.sh"):
            shim = self.bin / "timeout"
            shim.write_text(FAKE_TIMEOUT)
            shim.chmod(0o755)
            try:
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter("codex_review.sh", self.spec())
                self.assertEqual(r.returncode, 0, r.stderr)
                lines = [json.loads(l) for l in self.log.read_text().splitlines()]
                caps = [l for l in lines if l and l[0] == "TIMEOUT"]
                self.assertEqual(len(caps), 1, lines)
                self.assertEqual(caps[0][1], "1800")  # timeout 1800 ... run_worker codex ...
                clis = [l for l in lines if l and l[0] != "TIMEOUT"]
                self.assertEqual(len(clis), 1)
                self.assertEqual(clis[0][0], "exec")  # codex ran through the wrapper
            finally:
                shim.unlink(missing_ok=True)

    def test_time_limit_overrides_in_every_adapter(self):
        # guard seconds first, then the explicit per-adapter overrides, then the
        # lease's ORCH_WORK_LIMIT as the ceiling
        shim = self.bin / "timeout"
        shim.write_text(FAKE_TIMEOUT)
        shim.chmod(0o755)
        try:
            cases = [
                ({}, "1800"),
                ({"ORCH_RUNAWAY_SECONDS": "600"}, "600"),
                ({"ORCH_WORK_LIMIT": "1740"}, "1740"),
                ({"ORCH_WORK_LIMIT": "300"}, "300"),
                ({"ORCH_VIBE_TIMELIMIT": "900"}, "900"),
                ({"ORCH_REVIEW_TIMELIMIT": "90"}, "90"),
            ]
            for extra_env, want in cases:
                with self.subTest(extra_env=extra_env):
                    self.log.unlink(missing_ok=True)
                    r, argv = self.run_adapter("vibe_review.sh", self.spec(), **extra_env)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(argv[argv.index("--time-limit") + 1], want)
                    self.log.unlink(missing_ok=True)
                    r, argv = self.run_adapter("antigravity_review.sh", self.spec(), **extra_env)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(argv[argv.index("--print-timeout") + 1], want + "s")
                    self.log.unlink(missing_ok=True)
                    r, argv = self.run_adapter("codex_review.sh", self.spec(), **extra_env)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    lines = [json.loads(l) for l in self.log.read_text().splitlines()]
                    caps = [l for l in lines if l and l[0] == "TIMEOUT"]
                    self.assertEqual(len(caps), 1, lines)
                    self.assertEqual(caps[0][1], want)
        finally:
            shim.unlink(missing_ok=True)

    def test_a_guard_stop_is_forwarded_once_without_a_cap_line(self):
        r, argv = self.run_adapter("vibe_review.sh", self.spec(), FAKE_CLI_MODE="guard")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["stopped at runaway safety guard (5000 tokens / 60s)"])
        self.assertIn("working on it...", r.stdout)
        for gone in ("token cap", "120000", "600000"):
            self.assertNotIn(gone, r.stdout + r.stderr)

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

    def test_no_review_adapter_forbids_reading_callers_or_outside_edits(self):
        # P1-b: every review adapter tells one consistent story: the declared
        # paths are what the change is expected to touch (not a prohibition), an
        # edit outside them is allowed but must be justified by the task and is
        # grounds for a reject only when unrelated, and the reviewer may read
        # the diff, the declared files, what they touch and their callers and
        # tests only as far as needed to decide - then stop. The JSON output
        # contract is identical in all four adapters.
        for name, flag in (("vibe_review.sh", "-p"), ("codex_review.sh", None),
                           ("antigravity_review.sh", "-p")):
            with self.subTest(adapter=name):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, self.spec())
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')
                p = argv[-1] if flag is None else self.prompt_of(argv, flag)
                self.assertIn("expected to touch these", p)
                self.assertIn("not a prohibition", p)
                self.assertIn("must be justified by the task", p)
                self.assertIn("only when it is unrelated to the task", p)
                self.assertIn("callers and tests", p)
                self.assertIn("only as far as you need to decide", p)
                self.assertIn("Do not explore the rest of the repo", p)
                self.assertNotIn("Read ONLY", p)
                self.assertNotIn("may only touch", p)
                self.assertNotIn("any file", p)
        # the stub reviewer has no prompt but keeps the same output contract
        r, _ = self.run_adapter("stub_review.sh", self.spec())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), '{"verdict":"pass"}')

    def test_inconclusive_acceptance_failure_is_shown_to_the_reviewer(self):
        # P1-a: when the local acceptance failed on a reviewer that does not
        # satisfy the task's pin, every adapter's prompt shows the failure and
        # its output and says the result is inconclusive (not a reject), so the
        # reviewer can decide from the diff.
        spec = self.spec(
            acceptance="python3 -m unittest test_mod",
            acceptance_result={"code": 3, "reason": "acceptance failed (exit 3): NOPE",
                               "output_tail": "NOPE\nFAILED"},
            acceptance_inconclusive=True,
            acceptance_inconclusive_reason="arch_mismatch",
            arch_pin={"require_arch": "amd64", "runner_arch": "arm64"})
        for name, flag in (("vibe_review.sh", "-p"), ("codex_review.sh", None),
                           ("antigravity_review.sh", "-p")):
            with self.subTest(adapter=name):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, spec)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')
                p = argv[-1] if flag is None else self.prompt_of(argv, flag)
                self.assertIn("FAILED (exit 3)", p)
                self.assertIn("INCONCLUSIVE (arch_mismatch)", p)
                self.assertIn("not a reject here", p)
                self.assertIn("NOPE", p)
                self.assertIn("produced on arm64 for a task pinned to amd64", p)
                self.assertNotIn("PASSED", p)

    def test_every_prompt_tells_of_a_first_failure_and_names_the_changed_files(self):
        spec = self.spec(acceptance="run-it", changed_files=["mod.py", "test_new.py"],
                         acceptance_result={"code": 0, "output_tail": "OK",
                                            "first_failure": "FAIL: test_race"})
        for name in ("vibe_review.sh", "codex_review.sh", "antigravity_review.sh"):
            with self.subTest(adapter=name):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, spec)
                self.assertEqual(r.returncode, 0, r.stderr)
                p = argv[-1] if name == "codex_review.sh" else self.prompt_of(argv)
                self.assertIn("test_race", p)
                self.assertIn("Changed files (2): mod.py test_new.py", p)

    def test_tags_pin_note_is_in_the_prompt(self):
        r, argv = self.run_adapter("vibe_review.sh", self.spec(
            tags_pin={"require_tags": ["venv"], "runner_tags": ["gpu"]}))
        self.assertEqual(r.returncode, 0, r.stderr)
        p = self.prompt_of(argv)
        self.assertIn("do not cover the task's required tags", p)
        self.assertIn("venv", p)
        self.assertIn("gpu", p)
        # no tags_pin in the spec -> no note
        self.log.unlink(missing_ok=True)
        r, argv = self.run_adapter("vibe_review.sh", self.spec())
        self.assertNotIn("required tags", self.prompt_of(argv))

    def test_codex_and_agy_prompts_name_touched_paths_and_are_not_trimmed(self):
        for name, flag in (("codex_review.sh", None), ("antigravity_review.sh", "-p")):
            with self.subTest(adapter=name):
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, self.spec(), ORCH_REVIEW_TIMELIMIT="90")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')
                p = argv[-1] if flag is None else self.prompt_of(argv, flag)
                self.assertIn("mod.py other.py extra.py", p)
                self.assertIn("test_mod.py", p)
                self.assertIn("not a prohibition", p)
                self.assertIn("callers and tests", p)
                self.assertNotIn("Read ONLY", p)
                self.assertNotIn("any file", p)
                # the whole diff is handed to the reviewer: no token-budget trim
                self.assertIn("git diff abc123", p)
                self.assertNotIn("head -c", p)
                if name == "antigravity_review.sh":
                    self.assertEqual(argv[argv.index("--print-timeout") + 1], "90s")
                else:
                    self.assertEqual(argv[0], "exec")  # ran through codex exec

    def test_stub_review_keeps_its_verdict_line_and_can_simulate_the_guard(self):
        r, _ = self.run_adapter("stub_review.sh", self.spec())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), '{"verdict":"pass"}')
        self.assertEqual(r.stderr, "")
        r, _ = self.run_adapter("stub_review.sh", self.spec(), ORCH_STUB_REVIEW_CAP="guard")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["stopped at runaway safety guard (2000000 tokens / 1800s)"])
        self.assertEqual(r.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
