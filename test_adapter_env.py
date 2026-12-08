"""Behavioral acceptance test: worker and review adapters run their CLI in the checkout,
with stdin from /dev/null and an environment scrubbed of credentials that are not
the provider's own. Real CLIs are replaced by recording shims on PATH.
Run from the repo root: python3 -m unittest -v test_adapter_env
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(os.getcwd())
SCRUBBED = ["SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS", "GIT_ASKPASS", "GH_TOKEN", "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN", "NPM_TOKEN", "NODE_AUTH_TOKEN", "PYPI_TOKEN", "TWINE_PASSWORD", "HF_TOKEN",
            "DOCKER_AUTH_CONFIG", "FLEET_TOKEN", "FLEET_NTFY_URL", "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN", "GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_PARAMETERS"]
KEPT = ["OPENAI_API_KEY", "MISTRAL_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "HOME", "PATH",
        "ORCH_VIBE_MODEL", "ORCH_VIBE_TIMELIMIT", "ORCH_AGY_EFFORT", "ORCH_AGY_MODEL", "ORCH_CODEX_EFFORT",
        "LANG", "LC_ALL", "LC_CTYPE", "TERM", "VIBE_HOME"]
SHIM = r'''#!/usr/bin/env python3
import datetime, json, os, sys, uuid
rec = {"cli": os.path.basename(sys.argv[0]), "argv": sys.argv[1:], "cwd": os.getcwd(),
       "stdin": os.readlink("/proc/self/fd/0"),
       "env": {k: os.environ.get(k) for k in WATCH}}
with open(os.environ["SHIM_LOG"], "a") as f:
    f.write(json.dumps(rec) + "\n")
if rec["cli"] == "vibe" and os.environ.get("VIBE_HOME"):
    # like real Vibe: a session record naming the model that ran in this directory
    d = os.path.join(os.environ["VIBE_HOME"], "logs", "session", "unified", str(uuid.uuid4()))
    os.makedirs(d)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    model = os.environ.get("ORCH_VIBE_MODEL") or "default-model"
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump({"start_time": now, "environment": {"working_directory": os.getcwd()},
                   "config": {"active_model": model, "model_name": model}}, f)
print("shim output line")
print('{"verdict":"pass"}')
sys.exit(int(os.environ.get("SHIM_EXIT", "0")))
'''
WORKERS = {"codex.sh": "codex", "vibe.sh": "vibe", "antigravity.sh": "agy"}
REVIEWS = {"codex_review.sh": "codex", "vibe_review.sh": "vibe", "antigravity_review.sh": "agy"}


class AdapterEnvTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="adapters-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        shims = self.t / "shims"
        shims.mkdir()
        for cli in ("codex", "vibe", "agy", "gemini", "claude"):
            p = shims / cli
            p.write_text(SHIM.replace("WATCH", repr(SCRUBBED + KEPT + ["GIT_TERMINAL_PROMPT"])))
            p.chmod(0o755)
        self.wt = self.t / "checkout"
        self.wt.mkdir()
        subprocess.run(["git", "init", "-q", str(self.wt)], check=True)
        self.log = self.t / "shim.jsonl"
        self.prompt = self.t / "prompt.txt"
        self.prompt.write_text("PROMPT-MARKER do the thing\n")
        self.spec = self.t / "review_input.json"
        self.spec.write_text(json.dumps({"task": "TASK-MARKER review this", "acceptance": "true",
                                         "paths": "", "base": "HEAD"}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update({k: f"secret-{k}" for k in SCRUBBED})
        self.env.update(OPENAI_API_KEY="keep-openai", MISTRAL_API_KEY="keep-mistral",
                        GEMINI_API_KEY="keep-gemini", GOOGLE_API_KEY="keep-google",
                        ORCH_VIBE_MODEL="test-vibe-model", ORCH_VIBE_TIMELIMIT="900", ORCH_AGY_EFFORT="medium",
                        ORCH_AGY_MODEL="test-agy-model", ORCH_CODEX_EFFORT="medium",
                        LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8", LC_CTYPE="en_US.UTF-8", TERM="xterm-256color",
                        GIT_DIR="/nonexistent/.git", PATH=f"{shims}:{os.environ['PATH']}",
                        SHIM_LOG=str(self.log), VIBE_HOME=str(self.t / "vibe-home"))

    def run_adapter(self, name, arg2, shim_exit=0):
        env = {**self.env, "SHIM_EXIT": str(shim_exit)}
        r = subprocess.run(["bash", str(ROOT / "workers" / name), str(self.wt), str(arg2)],
                           cwd=self.t, env=env, input="stdin-data-must-not-reach-cli\n",
                           capture_output=True, text=True, timeout=60)
        recs = [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        self.assertEqual(len(recs), 1, f"{name}: expected one CLI call, got {recs}\n{r.stderr}")
        return r, recs[0]

    def check_common(self, name, cli, rec):
        self.assertEqual(rec["cli"], cli)
        for k in SCRUBBED:
            self.assertIsNone(rec["env"][k], f"{name} leaks {k}")
        for k in KEPT:
            self.assertIsNotNone(rec["env"][k], f"{name} dropped {k}")
        self.assertEqual(rec["env"]["GIT_TERMINAL_PROMPT"], "0", name)
        self.assertEqual(os.path.realpath(rec["cwd"]), str(self.wt), f"{name} did not run in the checkout")
        self.assertEqual(rec["stdin"], "/dev/null", f"{name} passes stdin to the CLI")

    def test_worker_adapters(self):
        for name, cli in WORKERS.items():
            with self.subTest(adapter=name):
                r, rec = self.run_adapter(name, self.prompt)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.check_common(name, cli, rec)
                argv = " ".join(rec["argv"])
                self.assertTrue("PROMPT-MARKER" in argv or str(self.prompt) in argv,
                                f"{name} did not pass the prompt: {argv}")

    def test_review_adapters(self):
        for name, cli in REVIEWS.items():
            with self.subTest(adapter=name):
                r, rec = self.run_adapter(name, self.spec)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.check_common(name, cli, rec)
                self.assertIn("TASK-MARKER", " ".join(rec["argv"]))
                self.assertEqual(r.stdout.strip().splitlines()[-1], '{"verdict":"pass"}')

    def test_orch_settings_reach_the_cli(self):
        _, rec = self.run_adapter("vibe.sh", self.prompt)
        self.assertEqual(rec["env"]["ORCH_VIBE_MODEL"], "test-vibe-model")
        argv = rec["argv"]
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "test-vibe-model")
        self.assertEqual(argv[argv.index("--time-limit") + 1], "900")
        _, rec = self.run_adapter("antigravity.sh", self.prompt)
        self.assertEqual(rec["argv"][rec["argv"].index("--model") + 1], "test-agy-model")
        self.assertEqual(rec["argv"][rec["argv"].index("--effort") + 1], "medium")
        _, rec = self.run_adapter("codex.sh", self.prompt)
        self.assertIn("model_reasoning_effort=medium", rec["argv"])

    def test_exit_code_propagates(self):
        for name in [*WORKERS, *REVIEWS]:
            with self.subTest(adapter=name):
                arg = self.prompt if name in WORKERS else self.spec
                r, _ = self.run_adapter(name, arg, shim_exit=7)
                self.assertEqual(r.returncode, 7, f"{name}: {r.stderr}")

    def test_bad_checkout_exits_3_without_calling_cli(self):
        for name in [*WORKERS, *REVIEWS]:
            with self.subTest(adapter=name):
                arg = self.prompt if name in WORKERS else self.spec
                self.log.unlink(missing_ok=True)
                r = subprocess.run(["bash", str(ROOT / "workers" / name), str(self.t / "missing"), str(arg)],
                                   cwd=self.t, env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 3, f"{name}: {r.stderr}")
                self.assertFalse(self.log.exists(), f"{name} called the CLI without a checkout")


if __name__ == "__main__":
    unittest.main()
