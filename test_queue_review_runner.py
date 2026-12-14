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
if os.environ.get("FAKE_CLI_MODE") == "token_cap":
    print("working on it...")
    print("Stopped: token_limit")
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


class ReviewAdapterScriptTest(unittest.TestCase):
    """The review adapters (workers/*_review.sh) are bounded: the prompt names
    the touched paths and forbids repo-wide reading, the model call goes
    through the run_worker wrapper, the model CLI gets real cap flags where
    it supports them, the no-env default time cap is 600, and a token-cap
    stop prints one line on stderr."""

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

    def test_vibe_gets_real_cap_flags_and_env_overrides_change_them(self):
        # time cap chain: ORCH_REVIEW_TIMELIMIT -> ORCH_VIBE_TIMELIMIT ->
        # ORCH_WORK_LIMIT capped at 600 -> 600
        cases = [
            ({}, ("120000", "600")),
            ({"ORCH_REVIEW_MAXTOKENS": "5000", "ORCH_REVIEW_TIMELIMIT": "90"}, ("5000", "90")),
            ({"ORCH_VIBE_TIMELIMIT": "900"}, ("120000", "900")),
            ({"ORCH_WORK_LIMIT": "1740"}, ("120000", "600")),  # capped at 600
            ({"ORCH_WORK_LIMIT": "300"}, ("120000", "300")),    # below the cap is kept
            ({"ORCH_VIBE_TIMELIMIT": "900", "ORCH_WORK_LIMIT": "1740"}, ("120000", "900")),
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

    def test_model_call_goes_through_the_wrapper_in_every_adapter(self):
        # Grep the invocation in the adapter sources; no CLI is executed here.
        adapters = {"codex_review.sh": "codex", "antigravity_review.sh": "agy",
                    "vibe_review.sh": "vibe", "stub_review.sh": None}
        for name, cli in adapters.items():
            with self.subTest(adapter=name):
                src = (ROOT / "workers" / name).read_text(encoding="utf-8")
                lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
                if cli is None:
                    # the stub reviewer makes no model call at all
                    self.assertFalse(any(re.search(r"\b(codex|agy|vibe)\b", l) for l in lines),
                                     f"{name}: unexpected model CLI call")
                    continue
                # the wrapper is invoked with the CLI as its first argument
                self.assertTrue(any(re.search(r"run_(?:worker|vibe)\s+%s\b" % cli, l)
                                   for l in lines),
                                f"{name}: no run_worker/run_vibe invocation of {cli}")
                # and the bare CLI is never invoked, with or without timeout in front
                for l in lines:
                    self.assertIsNone(re.match(r"\s*(?:timeout\s+\S+\s+)?%s\b" % cli, l),
                                      f"{name}: bare CLI call not behind the wrapper: {l}")

    def test_token_cap_reaches_the_cli_argv_where_supported_and_is_live_elsewhere(self):
        # vibe supports a token flag: the cap must be in its argv
        r, argv = self.run_adapter("vibe_review.sh", self.spec(), ORCH_REVIEW_MAXTOKENS="5000")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "5000")
        self.log.unlink(missing_ok=True)
        r, argv = self.run_adapter("vibe_review.sh", self.spec())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "120000")
        # codex and agy have no token flag: they must not fake one in argv, and
        # their MAXTOKENS must actually bound the diff handed to the reviewer
        for name in ("codex_review.sh", "antigravity_review.sh"):
            with self.subTest(adapter=name):
                src = (ROOT / "workers" / name).read_text(encoding="utf-8")
                code_lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
                # no token flag is invented for a CLI that has none
                self.assertFalse(any("--max-tokens" in l for l in code_lines), name)
                # ... and the MAXTOKENS cap actually bounds the diff handed over
                self.assertTrue(any("MAXTOKENS * 4" in l for l in code_lines), name)
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter(name, self.spec(), ORCH_REVIEW_MAXTOKENS="5000")
                self.assertEqual(r.returncode, 0, r.stderr)
                prompt = argv[-1] if name == "codex_review.sh" else self.prompt_of(argv)
                self.assertIn("head -c 20000", prompt)  # 5000 tokens * 4 chars
                self.assertIn("about 5000 tokens", prompt)

    def test_no_env_default_time_cap_is_600_in_every_adapter(self):
        # no ORCH_* env var at all: the review time cap defaults to 600
        for name, flag, want in (("vibe_review.sh", "--time-limit", "600"),
                                 ("antigravity_review.sh", "--print-timeout", "600s")):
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
                self.assertEqual(caps[0][1], "600")  # timeout 600 ... run_worker codex ...
                clis = [l for l in lines if l and l[0] != "TIMEOUT"]
                self.assertEqual(len(clis), 1)
                self.assertEqual(clis[0][0], "exec")  # codex ran through the wrapper
            finally:
                shim.unlink(missing_ok=True)

    def test_time_cap_chain_order_in_every_adapter(self):
        # ORCH_REVIEW_TIMELIMIT -> ORCH_VIBE_TIMELIMIT -> ORCH_WORK_LIMIT
        # capped at 600 -> 600, observed in all three real adapters
        shim = self.bin / "timeout"
        shim.write_text(FAKE_TIMEOUT)
        shim.chmod(0o755)
        try:
            cases = [
                ({}, "600"),
                ({"ORCH_REVIEW_TIMELIMIT": "90"}, "90"),
                ({"ORCH_VIBE_TIMELIMIT": "900"}, "900"),
                ({"ORCH_WORK_LIMIT": "1740"}, "600"),  # capped at 600
                ({"ORCH_WORK_LIMIT": "300"}, "300"),
                ({"ORCH_VIBE_TIMELIMIT": "900", "ORCH_WORK_LIMIT": "1740"}, "900"),
                ({"ORCH_REVIEW_TIMELIMIT": "90", "ORCH_VIBE_TIMELIMIT": "900",
                  "ORCH_WORK_LIMIT": "1740"}, "90"),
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

    def test_token_cap_exit_prints_the_one_line_reason(self):
        r, argv = self.run_adapter("vibe_review.sh", self.spec(), FAKE_CLI_MODE="token_cap")
        self.assertEqual(r.returncode, 1)
        # the worktree is not a git repo here, so the patch has 0 changed lines
        # and the scaled budget sits at its 120000 floor
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["review: stopped at token cap 120000 (patch 0 lines)"])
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
                self.assertIn("not a prohibition", p)
                self.assertIn("callers and tests", p)
                self.assertNotIn("Read ONLY", p)
                self.assertNotIn("any file", p)
                # the diff handed to the reviewer is trimmed to the token cap
                # (default 120000 tokens * 4 chars)
                self.assertIn("git diff abc123 | head -c 480000", p)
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
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["review: stopped at token cap 120000 (patch 0 lines)"])
        self.assertEqual(r.stdout.strip(), "")


class ReviewTokenBudgetScalesWithPatchTest(unittest.TestCase):
    """The review token cap is a function of the patch under review:
    budget = min(600000, max(120000, 240 * changed lines in the diff the
    adapter builds, 'git diff <base>')), and ORCH_REVIEW_MAXTOKENS, when set,
    wins outright (no scaling). The one-line cap-hit reason on stderr names
    both numbers, so a big patch is distinguishable from a looping reviewer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="review-budget-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.bin = self.t / "bin"
        self.bin.mkdir()
        for cli in ("vibe", "codex", "agy"):
            p = self.bin / cli
            p.write_text(FAKE_CLI)
            p.chmod(0o755)
        self.log = self.t / "cli.jsonl"
        self.env = {"PATH": f"{self.bin}:{os.environ['PATH']}",
                    "HOME": str(self.t), "FAKE_LOG": str(self.log)}

    def make_repo(self, name, insertions, deletions):
        """A git worktree whose 'git diff <base>' has exactly
        insertions + deletions changed lines. Returns (worktree, base sha)."""
        wt = self.t / name
        wt.mkdir()
        kept = "".join("keep%d\n" % i for i in range(5))
        dropped = "".join("drop%d\n" % i for i in range(deletions))
        (wt / "f.py").write_text(kept + dropped, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=wt, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "add", "-A"], cwd=wt, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-qm", "init"], cwd=wt, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True,
                              capture_output=True, text=True).stdout.strip()
        added = "".join("add%d\n" % i for i in range(insertions))
        (wt / "f.py").write_text(kept + added, encoding="utf-8")
        return wt, base

    def run_adapter(self, name, wt, base, **extra_env):
        spec_path = self.t / "review_input.json"
        spec_path.write_text(json.dumps({"task": "Add widget()", "acceptance": "true",
                                         "paths": "f.py", "base": base}))
        env = dict(self.env)
        env.update(extra_env)
        r = subprocess.run(["bash", str(ROOT / "workers" / name), str(wt), str(spec_path)],
                           cwd=self.t, env=env, capture_output=True, text=True, timeout=60)
        argv = json.loads(self.log.read_text().splitlines()[-1]) if self.log.exists() else None
        return r, argv

    def prompt_of(self, argv, name):
        return argv[-1] if name == "codex_review.sh" else argv[argv.index("-p") + 1]

    def test_budget_scales_with_the_patch_size(self):
        # changed lines in 'git diff <base>': 200 -> floor 120000,
        # 1000 -> 240000, 3000 -> 600000 (capped at HARD_MAX)
        cases = [("small", 200, 0, "120000"),
                 ("mid", 700, 300, "240000"),    # 1000 changed lines
                 ("big", 3000, 0, "600000")]      # above HARD_MAX
        for name, ins, dele, want in cases:
            with self.subTest(name=name, changed_lines=ins + dele):
                wt, base = self.make_repo(name, ins, dele)
                self.log.unlink(missing_ok=True)
                r, argv = self.run_adapter("vibe_review.sh", wt, base)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(argv[argv.index("--max-tokens") + 1], want)
                # codex and agy have no token flag: the scaled budget bounds the
                # diff handed to the reviewer (about 4 chars per token)
                for adapter in ("codex_review.sh", "antigravity_review.sh"):
                    self.log.unlink(missing_ok=True)
                    r, argv = self.run_adapter(adapter, wt, base)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    p = self.prompt_of(argv, adapter)
                    self.assertIn("head -c %d" % (int(want) * 4), p)
                    self.assertIn("about %s tokens" % want, p)

    def test_env_override_wins_over_the_scaled_budget(self):
        wt, base = self.make_repo("big", 3000, 0)  # scaled budget would be 600000
        self.log.unlink(missing_ok=True)
        r, argv = self.run_adapter("vibe_review.sh", wt, base, ORCH_REVIEW_MAXTOKENS="5000")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "5000")
        self.log.unlink(missing_ok=True)
        r, argv = self.run_adapter("codex_review.sh", wt, base, ORCH_REVIEW_MAXTOKENS="5000")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("head -c 20000", self.prompt_of(argv, "codex_review.sh"))

    def test_cap_hit_line_names_both_the_cap_and_the_patch_lines(self):
        wt, base = self.make_repo("mid", 700, 300)  # 1000 changed lines -> 240000
        r, argv = self.run_adapter("vibe_review.sh", wt, base, FAKE_CLI_MODE="token_cap")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["review: stopped at token cap 240000 (patch 1000 lines)"])
        # the stub reviewer prints the same one line for a simulated cap stop
        r, _ = self.run_adapter("stub_review.sh", wt, base, ORCH_STUB_REVIEW_CAP="token")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["review: stopped at token cap 240000 (patch 1000 lines)"])
        self.assertEqual(r.stdout.strip(), "")
        # a patch above the hard max names the hard max and the real line count
        wt, base = self.make_repo("big", 3000, 0)
        r, _ = self.run_adapter("stub_review.sh", wt, base, ORCH_STUB_REVIEW_CAP="token")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["review: stopped at token cap 600000 (patch 3000 lines)"])


if __name__ == "__main__":
    unittest.main()
