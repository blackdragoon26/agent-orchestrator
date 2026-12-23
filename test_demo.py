"""The demo in the README works from start to end, and leaves nothing behind."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class DemoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.bin = Path(tmp.name) / "bin"
        self.home.mkdir()
        self.bin.mkdir()

    def stub(self, name, body):
        (self.bin / name).write_text("#!/bin/bash\n" + body)
        (self.bin / name).chmod(0o755)

    def demo(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GIT_", "FLEET_", "ORCH_", "XDG_"))}
        env.update(HOME=str(self.home), TMPDIR=str(self.home),
                   REAL_PATH=env["PATH"], PATH="%s:%s" % (self.bin, env["PATH"]), **extra)
        return subprocess.run(["bash", str(ROOT / "demo.sh")], env=env, cwd=self.home,
                              stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=120)

    def left(self):
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))

    def test_the_demo_ends_with_an_applied_patch_and_leaves_nothing(self):
        r = self.demo()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("+stub worker edit", r.stdout)
        self.assertEqual(self.left(), [])
        self.assertIn("demo.sh", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_an_old_git_does_not_get_a_new_identity(self):
        # git before 2.32 does not know GIT_CONFIG_GLOBAL
        self.stub("git", 'unset GIT_CONFIG_GLOBAL\nPATH="$REAL_PATH" exec git "$@"\n')
        config = self.home / ".gitconfig"
        config.write_text("[user]\n\tname = Real Person\n\temail = real@example.com\n")
        before = config.read_text()
        self.demo()
        self.assertEqual(config.read_text(), before)

    def test_it_never_touches_the_repo_of_a_git_hook(self):
        repo = self.bin.parent / "mine"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        r = self.demo(GIT_DIR=str(repo / ".git"), GIT_INDEX_FILE=str(repo / ".git" / "index"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = subprocess.run(["git", "-C", str(repo), "log", "--all", "--oneline"],
                             capture_output=True, text=True)
        self.assertEqual(log.stdout, "")

    def test_it_does_not_read_the_fleet_settings_of_the_user(self):
        config = self.home / ".fleet-client" / "config.json"
        config.parent.mkdir()
        config.write_text("not json")
        r = self.demo(FLEET_EXCLUSIONS=str(self.home / "missing.json"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_server_that_dies_ends_the_demo_and_leaves_nothing(self):
        self.stub("python3", 'case "$1" in */queue_server.py) echo no server >&2; exit 1;; esac\n'
                             'PATH="$REAL_PATH" exec python3 "$@"\n')
        r = self.demo()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no server", r.stderr)
        self.assertEqual(self.left(), [])


if __name__ == "__main__":
    unittest.main()
