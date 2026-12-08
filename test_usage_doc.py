"""Behavioral acceptance test: USAGE.md matches the CLIs that exist in this checkout.
Only runs `--help`; never runs a command that changes state.
Run from the repo root: python3 -m unittest -v test_usage_doc
"""
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(os.getcwd())
ARGPARSE_TOOLS = ("fleet.py", "gc.py", "metrics.py", "status_page.py")
FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")


def help_text(*args):
    r = subprocess.run([sys.executable, *args, "--help"], cwd=ROOT, capture_output=True, text=True, timeout=30)
    return r.stdout


def flags(*args):
    return set(FLAG.findall(help_text(*args))) - {"--help"}


def fleet_subcommands():
    m = re.search(r"\{([a-z,-]+)\}", help_text("fleet.py"))
    return m.group(1).split(",")


class UsageDocTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = (ROOT / "USAGE.md").read_text()

    def test_every_fleet_subcommand_and_flag_documented(self):
        subs = fleet_subcommands()
        self.assertIn("burn", subs)
        for sub in subs:
            with self.subTest(sub=sub):
                self.assertIn(f"fleet.py {sub}", self.doc)
                for f in flags("fleet.py", sub):
                    self.assertIn(f, self.doc, f"fleet.py {sub} {f} undocumented")

    def test_tool_flags_documented(self):
        for tool in ARGPARSE_TOOLS[1:]:
            with self.subTest(tool=tool):
                self.assertIn(tool, self.doc)
                for f in flags(tool):
                    self.assertIn(f, self.doc, f"{tool} {f} undocumented")

    def test_phase2_pieces_mentioned(self):
        for name in ("budget.py", "config_validate.py", "preflight.py", "guardrails.py", "memory.py",
                     "events.py", "config/workers.json", "config/exclusions.json", "drain", "est_calls",
                     "window_hours", "burn.log", "fallback", "budget.py calibrate", "lessons.md", "brief.md"):
            with self.subTest(name=name):
                self.assertIn(name, self.doc)

    def test_env_vars_documented(self):
        for var in ("FLEET_HOME", "FLEET_CONFIG", "ORCH_WORKER_CMD", "ORCH_REVIEW_CMD", "FLEET_COOLDOWN",
                    "FLEET_EXCLUSIONS", "FLEET_MEMORY_DIR"):
            with self.subTest(var=var):
                self.assertIn(var, self.doc)

    def test_no_stale_claims(self):
        for stale in ("unavailable in this checkout", "Unused by this checkout"):
            self.assertNotIn(stale, self.doc)

    def test_examples_use_real_flags(self):
        blocks = re.findall(r"```(?:sh|bash|shell|console)?\n(.*?)```", self.doc, re.S)
        lines = "\n".join(blocks).replace("\\\n", " ").splitlines()
        checked = 0
        for line in lines:
            toks = line.strip().lstrip("$ ").split()
            if len(toks) < 2 or toks[0] not in ("python3", "python") or toks[1] not in ARGPARSE_TOOLS:
                continue
            cmd = [toks[1]]
            if toks[1] == "fleet.py" and len(toks) > 2 and not toks[2].startswith("-"):
                cmd.append(toks[2])
            known = flags(*cmd)
            for f in FLAG.findall(line):
                with self.subTest(line=line.strip(), flag=f):
                    self.assertIn(f, known)
            checked += 1
        self.assertGreaterEqual(checked, 8, "too few runnable examples")


if __name__ == "__main__":
    unittest.main()
