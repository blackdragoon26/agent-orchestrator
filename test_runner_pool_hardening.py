import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import runner


def _make_runner(tmp, **overrides):
    work = Path(tmp) / "work"
    attempts = Path(tmp) / "attempts"
    work.mkdir(exist_ok=True)
    attempts.mkdir(exist_ok=True)
    args = SimpleNamespace(
        queue="http://127.0.0.1:8787",
        token="tok",
        providers=overrides.pop("providers", ["vibe"]),
        projects_path=str(Path(tmp) / "projects.json"),
        projects=overrides.pop("projects", {"demo": {"path": tmp, "roles": ["work", "review"], "acceptance_prefix": None}}),
        _defer_auto_load=True,
        allowed_remotes=None,
        clone_dir=str(Path(tmp) / "clones"),
        home=tmp,
        heartbeat=15,
        idle=1,
        adapters=overrides.pop("adapters", {"vibe": Path(tmp) / "vibe.sh"}),
        reviews=overrides.pop("reviews", {"vibe": Path(tmp) / "vibe_review.sh"}),
        arch=overrides.pop("arch", "arm64"),
        tags=overrides.pop("tags", ["always-on"]),
        opt_in_tags=overrides.pop("opt_in_tags", []),
        roles=overrides.pop("roles", ["work", "review"]),
        auth_checks=overrides.pop("auth_checks", {}),
    )
    for k, v in overrides.items():
        setattr(args, k, v)
    r = runner.Runner(args)
    r.sleep = lambda _s: None
    return r


class TestRunnerPoolHardening(unittest.TestCase):
    def test_report_retries_network_and_5xx_only_not_4xx(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(tmp)
            sleeps = []
            r.sleep = sleeps.append

            # Network error, then 503, then 200 -> succeeds after 2 retries
            seq = iter([(None, None), (503, {"error": "busy"}), (200, {"status": "review_pending"})])
            calls = []
            def fake_post(path, payload):
                calls.append(path)
                return next(seq)
            r.post = fake_post
            self.assertTrue(r.report("/v1/attempts/worker_1234567890ab/result", {"exit_code": 0}))
            self.assertEqual(len(calls), 3)
            self.assertEqual(sleeps, [2, 4])

            # 409 StaleAttempt -> NEVER retried
            sleeps.clear()
            calls.clear()
            r.post = lambda p, pl: (calls.append(p) or (409, {"error": "stale"}))
            self.assertFalse(r.report("/v1/attempts/worker_1234567890ab/result", {"exit_code": 0}))
            self.assertEqual(len(calls), 1)
            self.assertEqual(sleeps, [])

    def test_load_adapters_allows_review_only_provider_without_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "workers.json"
            cfg.write_text(json.dumps({
                "workers": [
                    {"name": "claude", "worker": None, "review": "workers/claude_review.sh"},
                ]
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"FLEET_CONFIG": str(cfg)}):
                # Rejected if work role requested
                self.assertIsNone(runner._load_adapters(["claude"], roles=["work", "review"]))
                # Allowed if review-only
                loaded = runner._load_adapters(["claude"], roles=["review"])
                self.assertIsNotNone(loaded)
                adapters, reviews = loaded
                self.assertIsNone(adapters["claude"])
                self.assertTrue(str(reviews["claude"]).endswith("workers/claude_review.sh"))

    def test_capacity_short_reports_unhealthy_instead_of_going_dark(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(tmp, tags=["on-demand"], opt_in_tags=["on-demand"], roles=["review"])
            posted = []
            r.post = lambda path, payload: (posted.append((path, payload)) or (200, {"ok": True}))
            with mock.patch.object(runner.preflight, "check_capacity", return_value={
                "ok": False, "disk_free_mb": 200, "min_disk_mb": 4096,
                "mem_available_mb": 8000, "min_mem_mb": 512, "path": tmp,
            }):
                code = r.run(once=True)
            self.assertEqual(code, 1)
            self.assertEqual(len(posted), 1)
            path, payload = posted[0]
            self.assertEqual(path, "/v1/runners/health")
            self.assertIs(payload["health"]["ok"], False)
            self.assertEqual(payload["arch"], "arm64")
            self.assertEqual(payload["opt_in_tags"], ["on-demand"])
            self.assertEqual(payload["roles"], ["review"])

    def test_lease_sends_arch_tags_opt_in_roles_and_health_and_falls_back_on_legacy_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(tmp, arch="amd64", tags=["always-on"], opt_in_tags=[], roles=["work", "review"])
            r.reload_projects = lambda: None
            seen = []
            def fake_post(path, payload):
                seen.append((path, payload))
                return (204, None)
            r.post = fake_post
            with mock.patch.object(runner.preflight, "check_capacity", return_value={
                "ok": True, "disk_free_mb": 50000, "min_disk_mb": 1024,
                "mem_available_mb": 4000, "min_mem_mb": 512, "path": tmp,
            }):
                lease, err = r.lease()
            self.assertIsNone(lease)
            self.assertIsNone(err)
            self.assertEqual(seen[0][0], "/v1/lease")
            pl = seen[0][1]
            self.assertEqual(pl["arch"], "amd64")
            self.assertEqual(pl["tags"], ["always-on"])
            self.assertEqual(pl["roles"], ["work", "review"])
            self.assertIs(pl["health"]["ok"], True)

    def test_release_attempt_and_report_offline_hit_expected_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(tmp)
            posted = []
            r.post = lambda path, payload: (posted.append((path, payload)) or (200, {"ok": True}))
            self.assertTrue(r.release_attempt("worker_aabbccddeeff"))
            self.assertTrue(r.report_offline())
            self.assertEqual(posted[0], ("/v1/attempts/worker_aabbccddeeff/release", {}))
            self.assertEqual(posted[1][0], "/v1/runners/health")
            self.assertIs(posted[1][1]["health"]["ok"], False)
            self.assertEqual(posted[1][1]["health"]["state"], "offline")

    def test_auth_check_ttl_cache_filters_signed_out_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(
                tmp,
                providers=["antigravity", "vibe"],
                adapters={"antigravity": Path(tmp) / "a.sh", "vibe": Path(tmp) / "v.sh"},
                reviews={"antigravity": Path(tmp) / "ar.sh", "vibe": Path(tmp) / "vr.sh"},
                auth_checks={"antigravity": ["agy", "usage", "--json"]},
            )
            r.reload_projects = lambda: None
            now = [1000.0]
            r.clock = lambda: now[0]
            auth_calls = []
            def fake_auth(entry):
                auth_calls.append(entry)
                return {"ok": False, "checked": True, "reason": "signed out"}
            seen = []
            r.post = lambda path, payload: (seen.append((path, payload)) or (204, None))
            with mock.patch.object(runner.preflight, "check_auth", side_effect=fake_auth), \
                 mock.patch.object(runner.preflight, "check_capacity", return_value={
                     "ok": True, "disk_free_mb": 50000, "min_disk_mb": 1024,
                     "mem_available_mb": 4000, "min_mem_mb": 512, "path": tmp,
                 }):
                r.lease()
                r.lease()  # cached within TTL -> no second auth_check call
            self.assertEqual(len(auth_calls), 1)
            self.assertEqual(seen[0][1]["providers"], ["vibe"])

    def test_adapter_env_includes_orch_work_limit_with_safety_margin(self):
        self.assertEqual(runner._adapter_work_limit(1800), 1740)
        self.assertEqual(runner._adapter_work_limit(120), 120)
        self.assertEqual(runner._adapter_work_limit(60), 60)

    def test_opt_in_runner_refuses_legacy_downgrade_and_review_only_intersects_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(tmp, tags=["on-demand"], opt_in_tags=["on-demand"], roles=["review"])
            r.reload_projects = lambda: None
            r._is_git_work_tree = lambda _p: True
            posts = []
            def fake_post(path, payload):
                posts.append((path, payload))
                return (400, {"error": "unknown keys"})
            r.post = fake_post
            with mock.patch.object(runner.preflight, "check_capacity", return_value={
                "ok": True, "disk_free_mb": 50000, "min_disk_mb": 1024,
                "mem_available_mb": 4000, "min_mem_mb": 512, "path": tmp,
            }):
                lease, err = r.lease()
            self.assertIsNone(lease)
            self.assertIn("opt_in_tags", err)
            # Must NOT have sent a second downgraded request without opt_in_tags
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0][1]["projects"]["demo"], ["review"])

    def test_auth_check_exception_is_caught_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _make_runner(tmp, providers=["vibe"], auth_checks={"vibe": ["missing-bin"]})
            r.reload_projects = lambda: None
            r.post = lambda p, pl: (204, None)
            with mock.patch.object(runner.preflight, "check_auth", side_effect=OSError("boom")), \
                 mock.patch.object(runner.preflight, "check_capacity", return_value={
                     "ok": True, "disk_free_mb": 50000, "min_disk_mb": 1024,
                     "mem_available_mb": 4000, "min_mem_mb": 512, "path": tmp,
                 }):
                lease, err = r.lease()
            self.assertIsNone(lease)
            self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()
