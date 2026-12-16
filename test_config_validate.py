"""Behavioral acceptance test for config_validate.py against the current schemas.
Run from the repo root: python3 -m unittest -v test_config_validate
"""
import copy
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())

WORKERS = {
    "workers": [
        {"name": "a", "enabled": True, "weight": 1.0, "drain": True,
         "worker": "workers/a.sh", "review": "workers/a_review.sh",
         "reset": {"type": "rolling", "window_hours": 5, "est_calls": 40, "note": "n"}},
        {"name": "b", "enabled": False, "weight": 1, "bin": "bb",
         "worker": "workers/b.sh",
         "reset": {"type": "credits", "note": "n"}},
        {"name": "c", "enabled": True, "worker": "workers/b.sh", "reset": {"type": "plan"}},
    ],
    "claude": {"cmd": "claude", "note": "n"},
}
EXCL = {
    "paths": ["/etc", "~/.ssh", "~/Job"],
    "processes": ["qemu-*"],
    "placeholders": [{"label": "L", "path": "REPLACE_ME/x", "note": "n"}],
}


class ValidateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "config").mkdir()
        (self.root / "workers").mkdir()
        for f in ("a.sh", "a_review.sh", "b.sh"):
            (self.root / "workers" / f).write_text("#!/bin/bash\n")
        import config_validate
        self.v = importlib.reload(config_validate)

    def write(self, workers=None, excl=None, raw_workers=None):
        (self.root / "config" / "workers.json").write_text(
            raw_workers if raw_workers is not None else json.dumps(workers or WORKERS))
        (self.root / "config" / "exclusions.json").write_text(json.dumps(excl or EXCL))
        return self.v.validate(self.root)

    def bad_worker(self, mutate):
        w = copy.deepcopy(WORKERS)
        mutate(w)
        problems = self.write(workers=w)
        self.assertTrue(problems, "expected a problem")
        return problems

    def bad_excl(self, mutate):
        e = copy.deepcopy(EXCL)
        mutate(e)
        problems = self.write(excl=e)
        self.assertTrue(problems, "expected a problem")
        return problems

    def test_valid_config_passes(self):
        self.assertEqual(self.write(), [])

    def test_worker_errors(self):
        self.bad_worker(lambda w: w["workers"][0].pop("worker"))
        self.bad_worker(lambda w: w["workers"][0].pop("name"))
        self.bad_worker(lambda w: w["workers"][0].pop("reset"))
        self.bad_worker(lambda w: w["workers"][0].update(worker="workers/missing.sh"))
        self.bad_worker(lambda w: w["workers"][0].update(review="workers/missing_review.sh"))
        self.bad_worker(lambda w: w["workers"][1].update(name="a"))
        self.bad_worker(lambda w: w["workers"][0].update(enabled="yes"))
        self.bad_worker(lambda w: w["workers"][0].update(adpater="typo"))
        self.bad_worker(lambda w: w["workers"][0]["reset"].pop("window_hours"))
        self.bad_worker(lambda w: w["workers"][0]["reset"].update(window_hours=0))
        self.bad_worker(lambda w: w["workers"][0]["reset"].update(est_calls=-1))
        self.bad_worker(lambda w: w["workers"][0]["reset"].update(type="weekly-ish"))
        self.bad_worker(lambda w: w.pop("workers"))

    def test_problem_names_location(self):
        problems = self.bad_worker(lambda w: w["workers"][1].pop("worker"))
        self.assertTrue(any("workers[1]" in p for p in problems), problems)

    def test_review_only_worker_needs_no_worker_adapter(self):
        """A provider marked roles: ["review"] writes no code (claude is the
        critic), so the registry gives it a review adapter and no worker one."""
        def review_only(workers):
            entry = workers["workers"][2]
            entry.pop("worker")
            entry.update(roles=["review"], review="workers/a_review.sh")
            return entry

        w = copy.deepcopy(WORKERS)
        review_only(w)
        self.assertEqual(self.write(workers=w), [])

        # it still needs the review adapter it exists for
        w = copy.deepcopy(WORKERS)
        review_only(w).pop("review")
        self.assertTrue(any(".review: required key is missing" in p
                            for p in self.write(workers=w)))

        # and it may neither keep a worker adapter nor drain work it cannot take
        for flag in ({"worker": "workers/a.sh"}, {"drain": True}):
            w = copy.deepcopy(WORKERS)
            review_only(w).update(flag)
            problems = self.write(workers=w)
            self.assertTrue(any("review-only" in p for p in problems), problems)

        # a role outside work/review is refused
        w = copy.deepcopy(WORKERS)
        review_only(w).update(roles=["reviews"])
        self.assertTrue(any(".roles[0]" in p for p in self.write(workers=w)))

    def test_exclusion_errors(self):
        self.bad_excl(lambda e: e.update(paths=["etc"]))
        self.bad_excl(lambda e: e.update(paths="/etc"))
        self.bad_excl(lambda e: e.update(processes=[1]))
        self.bad_excl(lambda e: e["placeholders"][0].pop("label"))
        self.bad_excl(lambda e: e.pop("paths"))

    def test_invalid_json_and_missing_file(self):
        problems = self.write(raw_workers="{nope")
        self.assertTrue(any("workers.json" in p for p in problems), problems)
        (self.root / "config" / "exclusions.json").unlink()
        problems = self.v.validate(self.root)
        self.assertTrue(any("exclusions.json" in p for p in problems), problems)

    def test_shipped_config_passes(self):
        self.assertEqual(self.v.validate(), [])
        r = subprocess.run([sys.executable, "config_validate.py"], cwd=os.getcwd(),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_cli_fails_on_bad_config(self):
        self.write(workers={"workers": "nope"})
        code = ("import sys, config_validate; from pathlib import Path; "
                f"sys.exit(config_validate.main(Path({str(self.root)!r})))")
        r = subprocess.run([sys.executable, "-c", code], cwd=os.getcwd(), capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(r.stdout.strip() or r.stderr.strip())


if __name__ == "__main__":
    unittest.main()
