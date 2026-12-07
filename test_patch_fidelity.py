import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fleet import capture_patch, git, verify_patch


class PatchFidelityTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(workspace.cleanup)
        self.repo = Path(workspace.name) / "repo"
        self.repo.mkdir()

        # Keep verify_patch's fresh worktrees inside the test workspace.
        tempdir = mock.patch.object(tempfile, "tempdir", workspace.name)
        tempdir.start()
        self.addCleanup(tempdir.stop)

        git_config = mock.patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        })
        git_config.start()
        self.addCleanup(git_config.stop)

        git(self.repo, "init", "--quiet", "--template=")
        git(self.repo, "config", "user.name", "Patch Fidelity Test")
        git(self.repo, "config", "user.email", "patch-fidelity@example.invalid")
        tracked = self.repo / "tracked.txt"
        removed = self.repo / "removed.txt"
        tracked.write_text("original text\n", encoding="utf-8")
        removed.write_text("remove this file\n", encoding="utf-8")
        git(self.repo, "add", "--all")
        self.base_tree = git(self.repo, "write-tree").stdout.strip()
        self.base_sha = git(self.repo, "commit-tree", self.base_tree,
                            "-m", "Base fixture").stdout.strip()

        tracked.write_text("updated text\n", encoding="utf-8")
        removed.unlink()
        (self.repo / "added.bin").write_bytes(b"\x00\xff\x01\x02")

    def test_captured_patch_reproduces_tree(self):
        patch, tree = capture_patch(self.repo, self.base_sha)
        self.assertNotEqual(tree, self.base_tree)
        self.assertIn(b"GIT binary patch", patch)

        verified, actual_tree = verify_patch(self.repo, self.base_sha, patch, tree)

        self.assertTrue(verified, actual_tree)
        self.assertEqual(actual_tree, tree)

    def test_corrupted_patch_fails_verification(self):
        patch, tree = capture_patch(self.repo, self.base_sha)
        original_line = b"\n+updated text\n"
        self.assertIn(original_line, patch)
        corrupted_patch = patch.replace(original_line, b"\n+altered text\n", 1)

        verified, actual_tree = verify_patch(self.repo, self.base_sha,
                                             corrupted_patch, tree)

        self.assertFalse(verified)
        self.assertNotEqual(actual_tree, tree)
        self.assertEqual(git(self.repo, "cat-file", "-t", actual_tree).stdout.strip(),
                         "tree")


if __name__ == "__main__":
    unittest.main()
