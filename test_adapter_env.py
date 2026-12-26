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
LINUX = sys.platform.startswith("linux")
# Runs one acceptance check from a process whose own environment holds a secret
# only procfs could leak: the secret is in the runner (this process), never in
# the allowlisted environment the acceptance command gets.
ACCEPTANCE_PROBE = r'''
import json, os, sys
from types import SimpleNamespace
sys.path.insert(0, __ROOT__)
import runner
home = os.environ["PROBE_HOME"]
args = SimpleNamespace(
    queue="http://127.0.0.1:9", token="tok", providers=["vibe"],
    adapters={"vibe": "vibe.sh"}, reviews={}, home=home, heartbeat=30.0,
    idle=1.0, pool=1, arch=None, tags=[], opt_in_tags=[], roles=None,
    auth_checks={}, projects={}, projects_path=None, allowed_remotes=None,
    clone_dir=home, _defer_auto_load=True)
r = runner.Runner(args)
out = {"before": runner._get_dumpable()}
for name, command in (("ppid", "cat /proc/$PPID/environ"),
                      ("self", "cat /proc/self/environ")):
    _proc, _state, code, output = r._run_acceptance(
        "worker_" + "1" * 12, home, command, 60)
    out[name] = {"code": code, "output": output}
out["after"] = runner._get_dumpable()
print(json.dumps(out))
'''
# The startup hardening on its own: the runner process is non-dumpable, so a
# child cannot read its environ, while the child keeps its own.
HARDEN_PROBE = r'''
import json, os, subprocess, sys
sys.path.insert(0, __ROOT__)
import runner
made = runner._harden_process_procfs()
mine = subprocess.run(["cat", "/proc/%d/environ" % os.getpid()],
                      capture_output=True, text=True)
own = subprocess.run(["cat", "/proc/self/environ"], capture_output=True, text=True)
print(json.dumps({"made": made, "dumpable": runner._get_dumpable(),
                  "code": mine.returncode, "output": mine.stdout + mine.stderr,
                  "self_code": own.returncode, "self_output": own.stdout}))
'''
# The namespaced case: with a PID namespace of its own the acceptance command
# gets a fresh /proc, so a sibling process the runner spawned outside the run is
# not in it at all -- its environment is unreachable even though that sibling is
# dumpable and readable from outside. The command keeps its own /proc/self/environ.
ISOLATION_PROBE = r'''
import json, os, subprocess, sys, time
from types import SimpleNamespace
sys.path.insert(0, __ROOT__)
import runner
home = os.environ["PROBE_HOME"]
sibling = subprocess.Popen(["sleep", "60"],
                           env=dict(os.environ, SIBLING_MARK="sibling-secret-value"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    # Outside the acceptance run the sibling's environ IS readable: the marker is
    # there to be found, so only the namespace can be what hides it.
    readable, deadline = False, time.time() + 10
    while not readable and time.time() < deadline:
        outside = subprocess.run(["cat", "/proc/%d/environ" % sibling.pid],
                                 capture_output=True)
        readable = b"sibling-secret-value" in outside.stdout
        if not readable:
            time.sleep(0.05)
    args = SimpleNamespace(
        queue="http://127.0.0.1:9", token="tok", providers=["vibe"],
        adapters={"vibe": "vibe.sh"}, reviews={}, home=home, heartbeat=30.0,
        idle=1.0, pool=1, arch=None, tags=[], opt_in_tags=[], roles=None,
        auth_checks={}, projects={}, projects_path=None, allowed_remotes=None,
        clone_dir=home, _defer_auto_load=True)
    r = runner.Runner(args)
    out = {"prefix": runner._acceptance_isolation_prefix(),
           "sibling_readable": readable}
    for name, command in (("direct", "cat /proc/%d/environ" % sibling.pid),
                          ("scan", "cat /proc/[0-9]*/environ"),
                          ("self", "cat /proc/self/environ")):
        _proc, _state, code, output = r._run_acceptance(
            "worker_" + "1" * 12, home, command, 60)
        out[name] = {"code": code, "output": output}
    print(json.dumps(out))
finally:
    sibling.kill()
    sibling.wait(timeout=10)
'''
# A host without user/PID namespaces: the prefix is empty, and the run must still
# succeed with _non_dumpable() alone hiding the runner's environ from the command.
FALLBACK_PROBE = r'''
import json, os, sys
from types import SimpleNamespace
sys.path.insert(0, __ROOT__)
import runner
runner._acceptance_isolation_prefix = lambda: []
home = os.environ["PROBE_HOME"]
args = SimpleNamespace(
    queue="http://127.0.0.1:9", token="tok", providers=["vibe"],
    adapters={"vibe": "vibe.sh"}, reviews={}, home=home, heartbeat=30.0,
    idle=1.0, pool=1, arch=None, tags=[], opt_in_tags=[], roles=None,
    auth_checks={}, projects={}, projects_path=None, allowed_remotes=None,
    clone_dir=home, _defer_auto_load=True)
r = runner.Runner(args)
out = {"prefix": runner._acceptance_isolation_prefix(), "before": runner._get_dumpable()}
for name, command in (("ok", 'echo FALLBACK_OK && test -n "$PATH"'),
                      ("ppid", "cat /proc/$PPID/environ"),
                      ("self", "cat /proc/self/environ")):
    _proc, _state, code, output = r._run_acceptance(
        "worker_" + "1" * 12, home, command, 60)
    out[name] = {"code": code, "output": output}
out["after"] = runner._get_dumpable()
print(json.dumps(out))
'''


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


@unittest.skipUnless(LINUX, "procfs dumpability is Linux only")
class AcceptanceProcfsTest(unittest.TestCase):
    """The acceptance command runs code from an unreviewed patch as the same
    user as the runner, so an allowlisted environment is not enough: procfs
    would still hand it /proc/$PPID/environ, and the environ of any other
    same-uid process on the host. The runner is non-dumpable while the command
    runs, which makes the runner's own files unreadable, and on a Linux host
    that allows user namespaces the command also gets a PID namespace of its own,
    which is what hides every other process. Either way the command keeps a
    readable /proc/self/environ of its own because execve resets the flag in the
    child."""

    def run_probe(self, script):
        tmp = tempfile.TemporaryDirectory(prefix="procfs-")
        self.addCleanup(tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({("FAKE_API_" + "KEY"): "super-secret-value"}, PROBE_HOME=tmp.name,
                   PYTHONPATH=str(ROOT))
        r = subprocess.run(
            [sys.executable, "-c", script.replace("__ROOT__", repr(str(ROOT)))],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_acceptance_command_cannot_read_the_runner_environment(self):
        out = self.run_probe(ACCEPTANCE_PROBE)
        self.assertEqual(out["before"], 1, "the probe process started non-dumpable")
        self.assertNotEqual(out["ppid"]["code"], 0,
                            "the acceptance command read /proc/$PPID/environ")
        self.assertNotIn("super-secret-value", out["ppid"]["output"])
        self.assertEqual(out["self"]["code"], 0, out["self"]["output"])
        self.assertIn("PATH=", out["self"]["output"],
                      "the acceptance command lost its own environment")
        self.assertNotIn("super-secret-value", out["self"]["output"])
        self.assertEqual(out["after"], 1,
                         "the acceptance run left the runner non-dumpable")

    def test_startup_hardening_hides_the_runner_environment(self):
        out = self.run_probe(HARDEN_PROBE)
        self.assertTrue(out["made"])
        self.assertEqual(out["dumpable"], 0)
        self.assertNotEqual(out["code"], 0,
                            "a child read /proc/<runner_pid>/environ")
        self.assertNotIn("super-secret-value", out["output"])
        self.assertEqual(out["self_code"], 0,
                         "hardening broke the child's own /proc/self/environ")
        self.assertIn("super-secret-value", out["self_output"])

    def test_acceptance_namespace_hides_a_sibling_environment(self):
        import runner
        if not runner._acceptance_isolation_prefix():
            self.skipTest("this host cannot give an acceptance run its own PID namespace")
        out = self.run_probe(ISOLATION_PROBE)
        self.assertTrue(out["sibling_readable"],
                        "the probe's sibling was not readable even from outside")
        self.assertNotIn("sibling-secret-value", out["direct"]["output"],
                         "the acceptance command read a sibling's /proc/<pid>/environ")
        self.assertNotIn("sibling-secret-value", out["scan"]["output"],
                         "scanning /proc/<pid>/environ found a sibling")
        self.assertEqual(out["self"]["code"], 0, out["self"]["output"])
        self.assertIn("PATH=", out["self"]["output"],
                      "the acceptance command lost its own environment")

    def test_fallback_without_namespaces_still_hides_the_runner_environment(self):
        out = self.run_probe(FALLBACK_PROBE)
        self.assertEqual(out["prefix"], [])
        self.assertEqual(out["ok"]["code"], 0, out["ok"]["output"])
        self.assertIn("FALLBACK_OK", out["ok"]["output"])
        self.assertNotEqual(out["ppid"]["code"], 0,
                            "the acceptance command read /proc/$PPID/environ")
        self.assertNotIn("super-secret-value", out["ppid"]["output"])
        self.assertEqual(out["self"]["code"], 0, out["self"]["output"])
        self.assertIn("PATH=", out["self"]["output"],
                      "the acceptance command lost its own environment")
        self.assertEqual(out["after"], 1,
                         "the fallback run left the runner non-dumpable")


if __name__ == "__main__":
    unittest.main()
