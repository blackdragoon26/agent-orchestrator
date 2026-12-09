import json
import os
import subprocess
import tempfile
import unittest

import queue_client


class TestQueueClientFields(unittest.TestCase):
    def _init_repo(self, path):
        os.makedirs(path, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        })
        subprocess.run(["git", "init", "-q"], cwd=path, check=True, env=env)
        with open(os.path.join(path, "a.txt"), "w", encoding="utf-8") as handle:
            handle.write("hello\n")
        subprocess.run(["git", "add", "a.txt"], cwd=path, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True, env=env)

    def _write_projects(self, path, name, repo_path):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"projects": [{"name": name, "path": repo_path}]}, handle)

    def test_task_from_fleet_forwards_work_limit_writer_and_routing_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            self._init_repo(repo)
            projects = os.path.join(tmp, "projects.json")
            self._write_projects(projects, "demo", repo)

            line = json.dumps({
                "id": "t1",
                "task": "do work",
                "paths": "a.txt",
                "acceptance": "test -f a.txt",
                "priority": 5,
                "work_limit": 2400,
                "writer": "vibe",
                "require_arch": "amd64",
                "require_tags": ["on-demand", "gpu"],
            })
            mapped = queue_client.task_from_fleet(line, repo, projects)
            self.assertEqual(mapped["id"], "t1")
            self.assertEqual(mapped["work_limit"], 2400)
            self.assertEqual(mapped["writer"], "vibe")
            self.assertEqual(mapped["require_arch"], "amd64")
            self.assertEqual(mapped["require_tags"], ["on-demand", "gpu"])

    def test_task_from_fleet_omits_optional_fields_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            self._init_repo(repo)
            projects = os.path.join(tmp, "projects.json")
            self._write_projects(projects, "demo", repo)

            mapped = queue_client.task_from_fleet({"task": "minimal"}, repo, projects)
            for key in ("work_limit", "writer", "require_arch", "require_tags"):
                self.assertNotIn(key, mapped)


if __name__ == "__main__":
    unittest.main()
