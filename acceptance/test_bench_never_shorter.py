"""Behavioral acceptance test: a new usage limit never shortens an active bench.
Run from the repo root: python3 -m unittest -v test_bench_never_shorter
"""
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(os.getcwd())
H = 3600


class NeverShorterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("FLEET_HOME", "FLEET_COOLDOWN")}
        os.environ["FLEET_HOME"] = self.tmp.name
        os.environ["FLEET_COOLDOWN"] = "60"
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)
        self.f.budget.record_limit = lambda *a, **k: None   # keep the ledger out of this test

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def until(self):
        return json.loads((Path(self.tmp.name) / "limit.codex.flag").read_text())["until"]

    def test_cooldown_does_not_replace_a_longer_reset(self):
        self.f._set_limited("codex", "usage limit, try again in 2 hours")
        first = self.until()
        self.f._set_limited("codex", "usage limit reached")          # no time: 60 s cooldown
        self.assertAlmostEqual(self.until(), first, delta=1)
        self.assertTrue(self.f._limited("codex"))

    def test_later_reset_extends(self):
        self.f._set_limited("codex", "try again in 1 hours")
        self.f._set_limited("codex", "try again in 3 hours")
        self.assertAlmostEqual(self.until(), time.time() + 3 * H + 60, delta=5)

    def test_earlier_reset_does_not_shorten(self):
        self.f._set_limited("codex", "try again in 3 hours")
        first = self.until()
        self.f._set_limited("codex", "try again in 1 hours")
        self.assertAlmostEqual(self.until(), first, delta=1)

    def test_expired_bench_is_replaced(self):
        flag = Path(self.tmp.name) / "limit.codex.flag"
        flag.write_text(json.dumps({"until": time.time() - 10, "source": "reset"}))
        self.f._set_limited("codex", "usage limit reached")
        self.assertAlmostEqual(self.until(), time.time() + 60, delta=5)

    def test_old_format_flag_is_replaced(self):
        flag = Path(self.tmp.name) / "limit.codex.flag"
        flag.write_text(str(time.time()))
        self.f._set_limited("codex", "try again in 2 hours")
        self.assertAlmostEqual(self.until(), time.time() + 2 * H + 60, delta=5)

    def test_concurrent_limits_keep_the_longest(self):
        texts = ["usage limit reached", "try again in 4 hours", "usage limit reached", "try again in 1 hours"] * 5
        threads = [threading.Thread(target=self.f._set_limited, args=("codex", t)) for t in texts]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertAlmostEqual(self.until(), time.time() + 4 * H + 60, delta=10)

    def test_other_providers_independent(self):
        self.f._set_limited("codex", "try again in 2 hours")
        self.f._set_limited("vibe", "usage limit reached")
        self.assertAlmostEqual(self.until(), time.time() + 2 * H + 60, delta=5)
        vibe = json.loads((Path(self.tmp.name) / "limit.vibe.flag").read_text())["until"]
        self.assertAlmostEqual(vibe, time.time() + 60, delta=5)


if __name__ == "__main__":
    unittest.main()
