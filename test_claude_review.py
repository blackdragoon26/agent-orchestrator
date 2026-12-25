"""Tests for the Claude critic adapter and the ORCH_MODEL/ORCH_EFFORT passthrough.

workers/claude_review.sh is the critic and nothing else: it runs `claude` with a
read-only tool set, the shared review prompt, and the guard's wall clock. The
Vibe adapters take the worker/critic role's model and effort through ORCH_MODEL
and ORCH_EFFORT. Everything here runs against stub CLIs, so nothing calls out.

Run from the repo root: python3 -m unittest -v test_claude_review
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORKERS = ROOT / "workers"

FAKE_CLAUDE = r'''#!/usr/bin/env python3
"""A stand-in for the claude CLI: records its argv and env, prints a verdict."""
import json
import os
import sys

with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:],
                             "program": os.path.basename(sys.argv[0]),
                             "has_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
                             "has_gh": "GH_TOKEN" in os.environ,
                             "cwd": os.getcwd()}) + "\n")
sys.stdout.write('{"verdict":"pass"}\n')
'''

FAKE_VIBE = r'''#!/usr/bin/env python3
"""A stand-in for the vibe CLI: records one argv line and exits quietly."""
import json
import os
import sys

with open(os.environ["FAKE_VIBE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\n")
sys.exit(0)
'''

SPEC = {
    "task": "add a widget",
    "acceptance": "test -f widget.txt",
    "paths": "widget.py",
    "base": "b" * 40,
    "acceptance_result": {"code": 0, "output_tail": "ok"},
}


def write_exec(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


class AdapterFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="claad-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "claude.jsonl"
        write_exec(self.bin / "claude", FAKE_CLAUDE)
        self.worktree = self.tmp / "wt"
        self.worktree.mkdir()
        subprocess.run(["git", "init", "-q", str(self.worktree)], check=True)
        self.spec = self.tmp / "review_input.json"
        self.spec.write_text(json.dumps(SPEC), encoding="utf-8")

    def env(self, **extra):
        env = {"PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": str(self.tmp), "FAKE_CLAUDE_LOG": str(self.log)}
        env.update(extra)
        return env

    def run_adapter(self, script, env):
        return subprocess.run(["bash", str(WORKERS / script), str(self.worktree),
                               str(self.spec)], capture_output=True, text=True,
                              env=env, timeout=120)

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in
                self.log.read_text(encoding="utf-8").splitlines() if line.strip()]


class ClaudeReviewTest(AdapterFixture):
    def test_the_critic_runs_read_only_with_the_roles_model_and_effort(self):
        result = self.run_adapter("claude_review.sh", self.env(
            ORCH_MODEL="sonnet", ORCH_EFFORT="medium", ORCH_REVIEW_TIMELIMIT="900"))
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.records()[0]
        argv = record["argv"]
        self.assertEqual(record["program"], "claude")
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "text")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        # nothing may prompt a human who is not there, and nothing may write
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        allowed = [argv[index + 1] for index, item in enumerate(argv)
                   if item == "--allowedTools"]
        self.assertEqual(allowed, ["Read"])
        for tool in ("Grep", "Glob", "Bash(git diff:*)", "Bash(git log:*)",
                     "Bash(git show:*)"):
            self.assertIn(tool, argv)
        for tool in ("Edit", "Write", "NotebookEdit", "Bash(git commit:*)",
                     "Bash(git push:*)"):
            self.assertIn(tool, argv)
            self.assertLess(argv.index(tool), argv.index("--model"))
        # the prompt is the one shared builder's, and it is the -p argument
        prompt = argv[argv.index("-p") + 1]
        self.assertIn("add a widget", prompt)
        self.assertIn("test -f widget.txt", prompt)
        self.assertIn("git diff " + "b" * 40, prompt)
        self.assertIn('{"verdict":"pass"}', prompt)
        self.assertIn("Do not explore the rest of the repo", prompt)

    def test_the_critic_defaults_to_sonnet_medium(self):
        self.run_adapter("claude_review.sh", self.env())
        argv = self.records()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")

    def test_the_guard_clock_is_the_only_limit(self):
        # 1800 s by default, an explicit review time limit wins
        self.run_adapter("claude_review.sh", self.env(ORCH_REVIEW_TIMELIMIT="120"))
        # timeout(1) is the outer bound; the claude child is what the stub sees
        src = (WORKERS / "claude_review.sh").read_text(encoding="utf-8")
        self.assertIn('run_worker timeout "$LIMIT" claude', src)
        self.assertIn("ORCH_REVIEW_TIMELIMIT", src)
        self.assertIn("ORCH_VIBE_TIMELIMIT", src)
        self.assertIn("time_limit", src)
        # the flags are absent from the argv it builds (the comments may name
        # them while explaining why they are not passed)
        self.assertNotIn('"--max-turns"', src)
        self.assertNotIn('"--max-tokens"', src)

    def test_claudes_own_credentials_pass_but_other_secrets_do_not(self):
        # The value is built here, never written down: the scan must stay clean.
        own = "sk-ant-" + "0" * 8
        other = "".join(["gh", "p_", "1" * 20])
        result = self.run_adapter("claude_review.sh", self.env(
            ANTHROPIC_API_KEY=own, GH_TOKEN=other))
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.records()[0]
        self.assertTrue(record["has_key"])
        self.assertFalse(record["has_gh"])
        self.assertNotIn(own, result.stdout + result.stderr)

    def test_the_verdict_is_what_stdout_carries(self):
        result = self.run_adapter("claude_review.sh", self.env())
        self.assertEqual(json.loads(result.stdout.strip()), {"verdict": "pass"})


class RegistryTest(AdapterFixture):
    def write_config(self, entries):
        path = self.tmp / "workers.json"
        path.write_text(json.dumps({"workers": entries}), encoding="utf-8")
        return path

    def test_claude_serves_work_and_review_in_the_shipped_registry(self):
        doc = json.loads((ROOT / "config" / "workers.json").read_text(encoding="utf-8"))
        entry = next(item for item in doc["workers"] if item["name"] == "claude")
        self.assertNotIn("roles", entry)
        self.assertEqual(entry["worker"], "workers/claude.sh")
        self.assertEqual(entry["review"], "workers/claude_review.sh")
        self.assertEqual(entry["bin"], "claude")
        self.assertEqual(entry["auth_check"], ["claude", "auth", "status"])

    def test_claude_worker_adapter_scrubs_and_blocks_commit_and_push(self):
        prompt = self.tmp / "prompt.txt"
        prompt.write_text("edit file x safely", encoding="utf-8")
        own = "sk-ant-" + "0" * 8
        other = "".join(["gh", "p_", "1" * 20])
        result = subprocess.run(
            ["bash", str(WORKERS / "claude.sh"), str(self.worktree), str(prompt)],
            capture_output=True, text=True,
            env=self.env(ORCH_MODEL="opus", ORCH_EFFORT="high",
                         ANTHROPIC_API_KEY=own, GH_TOKEN=other),
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.records()[0]
        argv = record["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertIn("Bash(git commit:*)", argv)
        self.assertIn("Bash(git push:*)", argv)
        self.assertIn("WebFetch", argv)
        self.assertTrue(record["has_key"])
        self.assertFalse(record["has_gh"])
        self.assertNotIn(own, result.stdout + result.stderr)

    def test_a_runner_advertises_claude_only_when_it_is_installed(self):
        import runner
        config = self.write_config([
            {"name": "vibe", "worker": str(WORKERS / "vibe.sh"),
             "review": str(WORKERS / "vibe_review.sh")},
            {"name": "claude", "roles": ["review"], "bin": "claude",
             "review": str(WORKERS / "claude_review.sh")},
        ])
        previous = os.environ.get("FLEET_CONFIG")
        os.environ["FLEET_CONFIG"] = str(config)
        self.addCleanup(lambda: os.environ.__setitem__("FLEET_CONFIG", previous)
                        if previous is not None else os.environ.pop("FLEET_CONFIG", None))
        original_path = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", original_path)

        os.environ["PATH"] = "/usr/bin:/bin"
        adapters, reviews = runner._load_adapters(["vibe"], roles=("work", "review"))
        self.assertNotIn("claude", reviews)
        self.assertEqual(list(adapters), ["vibe"])

        os.environ["PATH"] = str(self.bin) + os.pathsep + "/usr/bin:/bin"
        adapters, reviews = runner._load_adapters(["vibe"], roles=("work", "review"))
        self.assertIsNone(adapters["claude"])
        self.assertEqual(reviews["claude"], WORKERS / "claude_review.sh")
        self.assertIsNotNone(reviews["vibe"])

        # a review-only runner keeps it out of the work list
        work_only, _ = runner._load_adapters(["vibe"], roles=("work",))
        self.assertNotIn("claude", work_only)

    def test_a_review_only_entry_never_blocks_a_work_registry(self):
        import runner
        config = self.write_config([
            {"name": "vibe", "worker": str(WORKERS / "vibe.sh"),
             "review": str(WORKERS / "vibe_review.sh")},
        ])
        previous = os.environ.get("FLEET_CONFIG")
        os.environ["FLEET_CONFIG"] = str(config)
        self.addCleanup(lambda: os.environ.__setitem__("FLEET_CONFIG", previous)
                        if previous is not None else os.environ.pop("FLEET_CONFIG", None))
        adapters, reviews = runner._load_adapters(["vibe"], roles=("work", "review"))
        self.assertEqual(list(reviews), ["vibe"])
        self.assertIsNotNone(adapters["vibe"])


class RoleEnvTest(AdapterFixture):
    """ORCH_MODEL / ORCH_EFFORT reach the Vibe worker and review argv."""

    def setUp(self):
        super().setUp()
        self.vibe_log = self.tmp / "vibe.jsonl"
        write_exec(self.bin / "vibe", FAKE_VIBE)

    def run_vibe_adapter(self, script, env):
        self.spec.write_text(json.dumps(SPEC), encoding="utf-8")
        prompt = self.tmp / "prompt.txt"
        prompt.write_text("do the thing", encoding="utf-8")
        arguments = [str(self.worktree), str(prompt)] if script == "vibe.sh" \
            else [str(self.worktree), str(self.spec)]
        return subprocess.run(["bash", str(WORKERS / script)] + arguments,
                              capture_output=True, text=True, env=env, timeout=120)

    def test_the_worker_role_reaches_the_vibe_argv(self):
        env = self.env(FAKE_VIBE_LOG=str(self.vibe_log), ORCH_MODEL="deepseek-x",
                       ORCH_EFFORT="low", ORCH_VIBE_TIMELIMIT="60")
        self.run_vibe_adapter("vibe.sh", env)
        lines = self.vibe_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines, "the vibe worker never ran")
        argv = json.loads(lines[0])
        self.assertEqual(argv[argv.index("--model") + 1], "deepseek-x")
        self.assertEqual(argv[argv.index("--thinking") + 1], "low")

    def test_the_critic_role_reaches_the_vibe_review_argv(self):
        env = self.env(FAKE_VIBE_LOG=str(self.vibe_log), ORCH_MODEL="mistral-large-4-0",
                       ORCH_EFFORT="max", ORCH_REVIEW_TIMELIMIT="60")
        self.run_vibe_adapter("vibe_review.sh", env)
        lines = self.vibe_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines, "the vibe reviewer never ran")
        argv = json.loads(lines[0])
        self.assertEqual(argv[argv.index("--model") + 1], "mistral-large-4-0")
        self.assertEqual(argv[argv.index("--thinking") + 1], "max")

    def test_without_a_role_model_the_adapter_keeps_its_own_default(self):
        env = self.env(FAKE_VIBE_LOG=str(self.vibe_log), ORCH_VIBE_TIMELIMIT="60")
        self.run_vibe_adapter("vibe.sh", env)
        argv = json.loads(self.vibe_log.read_text(encoding="utf-8").splitlines()[0])
        # the loop's own default thinking level, and no --model at all
        self.assertEqual(argv[argv.index("--thinking") + 1], "high")
        self.assertNotIn("--model", argv)


if __name__ == "__main__":
    unittest.main()


CLAUDE_BIN = shutil.which("claude")


@unittest.skipUnless(CLAUDE_BIN, "the claude CLI is not installed here")
class RealClaudeFlagsTest(unittest.TestCase):
    """Every flag the adapter passes exists on the installed Claude Code CLI.

    The stub tests above pin the argv the script builds; this one checks that
    argv against the real ``claude --help`` (2.1.339 when written), so a flag
    the CLI does not have -- ``--permission-prompts none`` was suspected of
    being one -- cannot reach a real review.
    """

    @classmethod
    def setUpClass(cls):
        cls.help = subprocess.run([CLAUDE_BIN, "--help"], capture_output=True,
                                  text=True, timeout=120).stdout
        cls.script = (WORKERS / "claude_review.sh").read_text(encoding="utf-8")

    def adapter_flags(self):
        """Every long flag the adapter's ARGS array passes to claude."""
        block = self.script.split("ARGS=(", 1)[1].split(")\n", 1)[0]
        return sorted(set(re.findall(r"--[A-Za-z][A-Za-z-]*", block)))

    def test_the_help_is_the_cli_we_are_checking(self):
        self.assertIn("Usage: claude", self.help)
        self.assertIn("--print", self.help)

    def test_every_flag_the_adapter_passes_exists_on_the_installed_cli(self):
        flags = self.adapter_flags()
        self.assertIn("--permission-prompts", flags)
        missing = [flag for flag in flags if flag not in self.help]
        self.assertEqual(missing, [], "flags the installed claude CLI does not know")

    def test_permission_prompts_none_is_a_documented_choice(self):
        # "host" (an SDK host or --permission-prompt-tool) or "none" (anything
        # that would prompt is denied): the adapter wants "none", there is no
        # human to answer a card.
        self.assertRegex(self.help, r"--permission-prompts <target>[\s\S]{0,400}\"none\"")
        self.assertIn("--permission-prompts none", self.script)

    def test_the_credentials_are_exported_only_after_the_prompt_is_built(self):
        # _scrub.sh strips both keys from the adapter's environment; they are
        # exported again for the claude child alone, after review_prompt ran,
        # so nothing that builds or reads the prompt ever sees them.
        prompt_at = self.script.index('PROMPT="$(review_prompt')
        export_at = self.script.index("export ANTHROPIC_API_KEY")
        self.assertLess(prompt_at, export_at)
