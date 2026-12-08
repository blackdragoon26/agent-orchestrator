"""Behavioral acceptance test: preflight checks free disk and available memory.
Run from the repo root: python3 -m unittest -v test_preflight_capacity
"""
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())
CLEAN = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and not k.startswith("FLEET_MIN_")}
CLEAN.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
              "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


class CapacityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        self.repo = self.t / "repo"
        self.repo.mkdir()
        for a in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "c"]):
            subprocess.run(["git", *a], cwd=self.repo, env=CLEAN, check=True, capture_output=True)
        self.saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("FLEET_MIN_")}
        self.addCleanup(os.environ.update, self.saved)
        import preflight
        self.p = importlib.reload(preflight)

    def meminfo(self, kb):
        f = self.t / "meminfo"
        f.write_text(f"MemTotal:        5900000 kB\nMemFree:          100000 kB\nMemAvailable:   {kb} kB\n")
        return str(f)

    def test_capacity_reports_numbers(self):
        c = self.p.check_capacity(path=str(self.t), meminfo_path=self.meminfo(2048000))
        self.assertTrue(c["ok"], c)
        self.assertGreater(c["disk_free_mb"], 0)
        self.assertEqual(c["mem_available_mb"], 2000)
        self.assertEqual((c["min_disk_mb"], c["min_mem_mb"]), (1024, 512))

    def test_low_memory_fails(self):
        c = self.p.check_capacity(path=str(self.t), meminfo_path=self.meminfo(100 * 1024))
        self.assertFalse(c["ok"])
        self.assertEqual(c["mem_available_mb"], 100)

    def test_thresholds_from_env(self):
        os.environ["FLEET_MIN_DISK_MB"] = str(10 ** 12)
        self.addCleanup(os.environ.pop, "FLEET_MIN_DISK_MB", None)
        c = self.p.check_capacity(path=str(self.t), meminfo_path=self.meminfo(2048000))
        self.assertFalse(c["ok"])
        os.environ["FLEET_MIN_DISK_MB"] = "1"
        os.environ["FLEET_MIN_MEM_MB"] = "4000"
        c = self.p.check_capacity(path=str(self.t), meminfo_path=self.meminfo(2048000))
        self.assertFalse(c["ok"])

    def test_bad_threshold_uses_default(self):
        os.environ["FLEET_MIN_MEM_MB"] = "lots"
        c = self.p.check_capacity(path=str(self.t), meminfo_path=self.meminfo(2048000))
        self.assertEqual(c["min_mem_mb"], 512)
        self.assertTrue(c["ok"], c)

    def test_missing_meminfo_skips_memory_check(self):
        c = self.p.check_capacity(path=str(self.t), meminfo_path=str(self.t / "nope"))
        self.assertIsNone(c["mem_available_mb"])
        self.assertTrue(c["ok"], c)

    def test_preflight_includes_capacity(self):
        os.environ["FLEET_MIN_DISK_MB"] = str(10 ** 12)
        self.addCleanup(os.environ.pop, "FLEET_MIN_DISK_MB", None)
        r = self.p.preflight("git", str(self.repo), "HEAD")
        self.assertIn("capacity", r["checks"])
        self.assertFalse(r["ok"])
        self.assertTrue(any("disk" in reason for reason in r["reasons"]), r["reasons"])

    def test_cli_exit_code(self):
        env = {**CLEAN, "FLEET_MIN_MEM_MB": "1", "FLEET_MIN_DISK_MB": "1"}
        ok = subprocess.run([sys.executable, "preflight.py", "git", str(self.repo), "HEAD"], cwd=os.getcwd(),
                            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        env["FLEET_MIN_DISK_MB"] = str(10 ** 12)
        bad = subprocess.run([sys.executable, "preflight.py", "git", str(self.repo), "HEAD"], cwd=os.getcwd(),
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("disk", (bad.stdout + bad.stderr).lower())


if __name__ == "__main__":
    unittest.main()
