import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(os.getcwd())


def _make_stub_cli(bin_dir, name, dump_file, stdout_line='{"verdict":"pass"}'):
    script = Path(bin_dir) / name
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(dump_file)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
        f"print({stdout_line!r})\n",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    return script


class TestAdapterHardening(unittest.TestCase):
    def _base_env(self, bin_dir, extra=None):
        env = {
            "PATH": str(bin_dir) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
        }
        if extra:
            env.update(extra)
        return env

    def test_antigravity_review_ignores_worktree_json_py_handles_rel_spec_and_acceptance_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            # Poisoned json.py inside untrusted worktree: must NOT be imported!
            (wt / "json.py").write_text("raise SystemExit('HIJACKED_JSON_PY')\n", encoding="utf-8")

            caller_dir = tmp_path / "caller"
            caller_dir.mkdir()
            spec_rel = "review_input.json"
            (caller_dir / spec_rel).write_text(json.dumps({
                "task": "Fix foo widget",
                "acceptance": "python3 -m unittest test_foo",
                "paths": "foo.py",
                "base": "a" * 40,
                "acceptance_result": {
                    "code": 0,
                    "output_tail": "Ran 7 tests in 0.01s\nOK\n",
                },
            }), encoding="utf-8")

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            dump = tmp_path / "argv.json"
            _make_stub_cli(bin_dir, "agy", dump)

            proc = subprocess.run(
                ["bash", str(ROOT / "workers" / "antigravity_review.sh"), str(wt), spec_rel],
                cwd=str(caller_dir),
                env=self._base_env(bin_dir, {"ORCH_AGY_MODEL": "gemini-test-model"}),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            argv = json.loads(dump.read_text(encoding="utf-8"))
            self.assertIn("--model", argv)
            self.assertEqual(argv[argv.index("--model") + 1], "gemini-test-model")
            prompt = argv[argv.index("-p") + 1]
            self.assertIn("Fix foo widget", prompt)
            self.assertIn("PASSED (exit 0)", prompt)
            self.assertIn("Ran 7 tests in 0.01s", prompt)

    def test_antigravity_review_omits_model_when_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            spec = tmp_path / "spec.json"
            spec.write_text(json.dumps({
                "task": "Check bar",
                "acceptance": "true",
                "paths": "bar.py",
                "base": "b" * 40,
            }), encoding="utf-8")

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            dump = tmp_path / "argv.json"
            _make_stub_cli(bin_dir, "agy", dump)

            proc = subprocess.run(
                ["bash", str(ROOT / "workers" / "antigravity_review.sh"), str(wt), str(spec)],
                env=self._base_env(bin_dir),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            argv = json.loads(dump.read_text(encoding="utf-8"))
            self.assertNotIn("--model", argv)

    def test_work_limit_propagates_to_all_four_adapters_and_explicit_timeout_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            prompt_file = tmp_path / "prompt.txt"
            prompt_file.write_text("Edit hello.py\n", encoding="utf-8")
            spec = tmp_path / "spec.json"
            spec.write_text(json.dumps({
                "task": "Edit hello.py",
                "acceptance": "true",
                "paths": "hello.py",
                "base": "c" * 40,
            }), encoding="utf-8")
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            dump = tmp_path / "argv.json"
            _make_stub_cli(bin_dir, "agy", dump)
            _make_stub_cli(bin_dir, "vibe", dump)

            # Writers (antigravity.sh, vibe.sh) take ORCH_WORK_LIMIT uncapped
            # (default 1400 s) and their own explicit timeout wins. Reviewers
            # cap it: the review time limit is min(ORCH_WORK_LIMIT, 600) unless
            # an explicit ORCH_REVIEW_TIMELIMIT / ORCH_VIBE_TIMELIMIT wins (the
            # runner sets ORCH_REVIEW_TIMELIMIT = min(work_limit, 600) for
            # review leases).
            cases = [
                ("antigravity.sh", [str(wt), str(prompt_file)], {}, "--print-timeout", "1400s"),
                ("antigravity.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "0"}, "--print-timeout", "1400s"),
                ("antigravity.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "300"}, "--print-timeout", "300s"),
                ("antigravity.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "2400"}, "--print-timeout", "2400s"),
                ("antigravity.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "2400", "ORCH_AGY_TIMEOUT": "900s"}, "--print-timeout", "900s"),
                ("antigravity_review.sh", [str(wt), str(spec)], {}, "--print-timeout", "600s"),
                ("antigravity_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "0"}, "--print-timeout", "600s"),
                ("antigravity_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "300"}, "--print-timeout", "300s"),
                ("antigravity_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "1900"}, "--print-timeout", "600s"),
                ("antigravity_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "1900", "ORCH_VIBE_TIMELIMIT": "800"}, "--print-timeout", "800s"),
                ("antigravity_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "1900", "ORCH_REVIEW_TIMELIMIT": "450"}, "--print-timeout", "450s"),
                ("vibe.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "0"}, "--time-limit", "1400"),
                ("vibe.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "300"}, "--time-limit", "300"),
                ("vibe.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "2400"}, "--time-limit", "2400"),
                ("vibe.sh", [str(wt), str(prompt_file)], {"ORCH_WORK_LIMIT": "2400", "ORCH_VIBE_TIMELIMIT": "900"}, "--time-limit", "900"),
                ("vibe_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "0"}, "--time-limit", "600"),
                ("vibe_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "300"}, "--time-limit", "300"),
                ("vibe_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "1900"}, "--time-limit", "600"),
                ("vibe_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "1900", "ORCH_VIBE_TIMELIMIT": "800"}, "--time-limit", "800"),
                ("vibe_review.sh", [str(wt), str(spec)], {"ORCH_WORK_LIMIT": "1900", "ORCH_REVIEW_TIMELIMIT": "450"}, "--time-limit", "450"),
            ]
            for adapter in ("antigravity.sh", "antigravity_review.sh", "vibe.sh", "vibe_review.sh"):
                self.assertTrue(os.access(ROOT / "workers" / adapter, os.X_OK), msg=f"{adapter} lost +x")
            for adapter, args, extra_env, flag, expected in cases:
                with self.subTest(adapter=adapter, extra_env=extra_env):
                    if dump.exists():
                        dump.unlink()
                    proc = subprocess.run(
                        ["bash", str(ROOT / "workers" / adapter), *args],
                        env=self._base_env(bin_dir, extra_env),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, msg=f"{adapter}: {proc.stderr}")
                    argv = json.loads(dump.read_text(encoding="utf-8"))
                    self.assertIn(flag, argv, msg=f"{adapter}: {argv}")
                    self.assertEqual(argv[argv.index(flag) + 1], expected)

    def test_review_adapter_sources_share_the_outside_paths_story(self):
        # P1-b at source level: no review adapter declares the touched paths a
        # prohibition or forbids reading beyond them; all three prompt builders
        # carry the same outside-paths rule and caller/test read scope, and
        # the caps are untouched. The stub reviewer has no prompt but keeps the
        # one-JSON-verdict output contract.
        for name in ("vibe_review.sh", "codex_review.sh", "antigravity_review.sh"):
            src = (ROOT / "workers" / name).read_text(encoding="utf-8")
            self.assertNotIn("may only touch these", src, name)
            self.assertNotIn("Read ONLY the diff", src, name)
            self.assertNotIn("Stop reading as soon as you can decide", src, name)
            self.assertIn("expected to touch these", src, name)
            self.assertIn("prohibition", src, name)
            self.assertIn("must be justified by the", src, name)
            self.assertIn("only when it is unrelated to the task", src, name)
            self.assertIn("callers and tests", src, name)
            self.assertIn("only as far as you need to decide", src, name)
            self.assertIn("Do not explore the rest of the repo", src, name)
            # the token/time caps are still in the sources
            self.assertIn("ORCH_REVIEW_MAXTOKENS", src, name)
            self.assertIn("ORCH_REVIEW_TIMELIMIT", src, name)
        stub = (ROOT / "workers" / "stub_review.sh").read_text(encoding="utf-8")
        self.assertIn('{"verdict":"pass"}', stub)
        self.assertNotIn("may only touch", stub)

    def _helper(self, code, extra_env=None):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(
            ["bash", "-c", "source '%s'\n%s" % (ROOT / "workers" / "_scrub.sh", code)],
            env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_shared_review_token_budget_helper_scales_with_patch_lines(self):
        # One shared helper in _scrub.sh computes the cap for every review
        # adapter: budget = min(600000, max(120000, 240 * lines)), so
        # 200 -> 120000, 1000 -> 240000, 3000 -> 600000 (capped at HARD_MAX).
        code = "; ".join('echo "%s $(review_token_budget %s)"' % (n, n)
                        for n in (0, 200, 500, 1000, 2000, 2500, 3000))
        out = self._helper(code).split()
        self.assertEqual(out, ["0", "120000", "200", "120000", "500", "120000",
                               "1000", "240000", "2000", "480000", "2500", "600000",
                               "3000", "600000"])

    def test_shared_review_token_budget_env_override_wins_outright(self):
        # ORCH_REVIEW_MAXTOKENS, when set, wins with no scaling at all
        out = self._helper('echo "$(review_token_budget 3000)"',
                           {"ORCH_REVIEW_MAXTOKENS": "5000"})
        self.assertEqual(out.strip(), "5000")
        out = self._helper('echo "$(review_token_budget 0)"',
                           {"ORCH_REVIEW_MAXTOKENS": "5000"})
        self.assertEqual(out.strip(), "5000")
        # not a positive integer -> ignored, the scaling applies
        out = self._helper('echo "$(review_token_budget 3000)"',
                           {"ORCH_REVIEW_MAXTOKENS": "0"})
        self.assertEqual(out.strip(), "600000")
        out = self._helper('echo "$(review_token_budget 3000)"',
                           {"ORCH_REVIEW_MAXTOKENS": "lots"})
        self.assertEqual(out.strip(), "600000")

    def test_shared_review_token_cap_line_names_both_numbers(self):
        out = self._helper("review_token_cap_line 480000 1980")
        self.assertEqual(out, "review: stopped at token cap 480000 (patch 1980 lines)\n")

    def test_every_review_adapter_uses_the_shared_helpers(self):
        # The arithmetic lives once, in _scrub.sh; no review adapter keeps its
        # own copy of it or a flat default.
        for name in ("vibe_review.sh", "codex_review.sh", "antigravity_review.sh",
                     "stub_review.sh"):
            with self.subTest(adapter=name):
                src = (ROOT / "workers" / name).read_text(encoding="utf-8")
                code_lines = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
                self.assertTrue(any("_scrub.sh" in l for l in code_lines), name)
                for helper in ("review_patch_lines", "review_token_budget",
                               "review_token_cap_line"):
                    self.assertTrue(any(helper in l for l in code_lines),
                                    "%s: no call to %s" % (name, helper))
                self.assertNotIn('MAXTOKENS="120000"', src, name)
                self.assertIsNone(
                    re.search(r"^\s*REVIEW_TOKEN_(BASE|PERLINE|HARD_MAX)=", src, re.M),
                    name)
        scrub = (ROOT / "workers" / "_scrub.sh").read_text(encoding="utf-8")
        for const in ("REVIEW_TOKEN_BASE=120000", "REVIEW_TOKEN_PERLINE=240",
                      "REVIEW_TOKEN_HARD_MAX=600000"):
            self.assertIn(const, scrub)


if __name__ == "__main__":
    unittest.main()
