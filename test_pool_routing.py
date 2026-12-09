import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from queue_store import QueueStore, StaleAttempt

ROOT = Path(os.getcwd())
SHA = "a" * 40
TREE = "b" * 40
PATCH = b"diff --git a/x b/x\n"
DIGEST = hashlib.sha256(PATCH).hexdigest()
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _http(base, method, path, token, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": "Bearer " + token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode()) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read()
        err.close()
        return err.code, (json.loads(raw.decode()) if raw else None)


class TestPoolRoutingStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1000.0
        self.db_path = os.path.join(self.tmp.name, "queue.db")
        self.store = QueueStore(self.db_path, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_migrates_legacy_db_idempotently(self):
        legacy_path = os.path.join(self.tmp.name, "legacy.db")
        con = sqlite3.connect(legacy_path)
        con.executescript("""
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY NOT NULL, project TEXT NOT NULL, base_sha TEXT NOT NULL,
                task TEXT NOT NULL, paths TEXT NOT NULL, acceptance TEXT NOT NULL,
                work_limit INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                revisions INTEGER NOT NULL DEFAULT 0, priority BLOB NOT NULL,
                created REAL NOT NULL, last_feedback TEXT NOT NULL DEFAULT '',
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                interruptions INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE runners (
                runner TEXT PRIMARY KEY NOT NULL, last_seen REAL
            );
        """)
        con.close()
        store = QueueStore(legacy_path, clock=lambda: self.now)
        tid = store.submit("demo", SHA, "hello", writer="vibe", require_arch="arm64", require_tags=["on-demand"])
        task = store.get_task(tid)
        self.assertEqual(task["writer"], "vibe")
        self.assertEqual(task["require_arch"], "arm64")
        self.assertEqual(task["require_tags"], ["on-demand"])

    def test_writer_pin_restricts_worker_provider(self):
        tid = self.store.submit("demo", SHA, "pinned", task_id="t-pin", writer="vibe")
        self.assertIsNone(self.store.lease_work("vivobook", ["antigravity"]))
        lease = self.store.lease_work("worker1", ["antigravity", "vibe"])
        self.assertIsNotNone(lease)
        self.assertEqual(lease["task_id"], tid)
        self.assertEqual(lease["provider"], "vibe")

    def test_require_arch_routes_amd64_and_arm64(self):
        self.store.submit("demo", SHA, "x86 only", task_id="t-x86", require_arch="amd64")
        with self.assertRaises(ValueError):
            self.store.submit("demo", SHA, "bad arch", require_arch="mips")
        self.assertIsNone(self.store.lease_work("worker1", ["vibe"], arch="arm64"))
        self.assertIsNone(self.store.lease_work("unknown-arch", ["vibe"]))
        lease = self.store.lease_work("vivobook", ["antigravity"], arch="amd64")
        self.assertIsNotNone(lease)
        self.assertEqual(lease["task_id"], "t-x86")
        # Arch aliases x86_64 -> amd64 and aarch64 -> arm64 normalize cleanly
        self.store.submit("demo", SHA, "arm task", task_id="t-arm", require_arch="aarch64")
        arm_lease = self.store.lease_work("worker1", ["vibe"], arch="aarch64")
        self.assertIsNotNone(arm_lease)
        self.assertEqual(arm_lease["task_id"], "t-arm")

    def test_server_runner_policy_floor_cannot_be_stripped_by_client(self):
        policy_store = QueueStore(
            os.path.join(self.tmp.name, "policy.db"),
            clock=lambda: self.now,
            runner_policy={"mac": {"opt_in_tags": ["on-demand"], "roles": ["review"]}},
        )
        policy_store.submit("demo", SHA, "private default", task_id="t-priv")
        policy_store.submit("demo", SHA, "public on-demand", task_id="t-pub", require_tags=["on-demand"])
        # Even if client sends opt_in_tags=[] and roles=["work", "review"], server floor blocks work & private tasks
        self.assertIsNone(policy_store.lease_work(
            "mac", ["claude"], opt_in_tags=[], roles=["work", "review"], tags=["on-demand"],
        ))
        w = policy_store.lease_work("worker1", ["vibe"])
        policy_store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH, tree_id=TREE)
        # Private review is still blocked for mac because server floor enforces opt_in_tags=["on-demand"]
        self.assertIsNone(policy_store.lease_review(
            "mac", ["claude"], opt_in_tags=[], roles=["review"], tags=["on-demand"],
        ))
        # Public on-demand review IS allowed for mac
        w2 = policy_store.lease_work("worker1", ["vibe"], tags=["on-demand"])
        self.assertIsNotNone(w2)
        self.assertEqual(w2["task_id"], "t-pub")
        policy_store.complete_work(w2["attempt_id"], "worker1", 0, patch=PATCH, tree_id=TREE)
        rev = policy_store.lease_review("mac", ["claude"], tags=["on-demand"])
        self.assertIsNotNone(rev)
        self.assertEqual(rev["task_id"], "t-pub")

    def test_fail_closed_opt_in_tags_protects_mac(self):
        self.store.submit("demo", SHA, "private default", task_id="t-priv")
        self.store.submit("demo", SHA, "public on-demand", task_id="t-pub", require_tags=["on-demand"])
        # Mac declares opt_in_tags=["on-demand"]: MUST NOT receive t-priv!
        lease = self.store.lease_work(
            "mac", ["vibe"], arch="arm64",
            tags=["on-demand", "opus-gate"], opt_in_tags=["on-demand"],
        )
        self.assertIsNotNone(lease)
        self.assertEqual(lease["task_id"], "t-pub")
        # Next lease must return None (t-priv cannot leak to Mac)
        self.assertIsNone(self.store.lease_work(
            "mac", ["vibe"], arch="arm64",
            tags=["on-demand", "opus-gate"], opt_in_tags=["on-demand"],
        ))
        # Normal runner picks up t-priv
        lease2 = self.store.lease_work("worker1", ["vibe"], arch="arm64")
        self.assertEqual(lease2["task_id"], "t-priv")

    def test_roles_enforces_review_only_runner(self):
        self.store.submit("demo", SHA, "code", task_id="t-work")
        self.assertIsNone(self.store.lease_work("mac", ["claude"], roles=["review"]))
        w = self.store.lease_work("worker1", ["vibe"])
        self.store.complete_work(w["attempt_id"], "worker1", 0, patch=PATCH, tree_id=TREE)
        rev = self.store.lease_review("mac", ["claude"], roles=["review"])
        self.assertIsNotNone(rev)
        self.assertEqual(rev["task_id"], "t-work")
        self.assertEqual(rev["provider"], "claude")

    def test_health_gating_and_list_runners_metadata(self):
        self.store.submit("demo", SHA, "task", task_id="t-h")
        self.store.report_health(
            "worker1", {"ok": False, "reason": "low disk"},
            arch="arm64", tags=["always-on"], providers=["vibe"], roles=["work", "review"],
        )
        self.assertIsNone(self.store.lease_work("worker1", ["vibe"], arch="arm64"))

        self.store.report_health(
            "worker1", {"ok": True, "mem_mb": 16000, "disk_mb": 80000},
            arch="arm64", tags=["always-on"], providers=["vibe"], roles=["work", "review"],
        )
        # Advance clock past 90s stale health window -> blocked without fresh health
        self.now += 95.0
        self.assertIsNone(self.store.lease_work("worker1", ["vibe"], arch="arm64"))

        # Fresh health passed on lease resumes leasing
        lease = self.store.lease_work(
            "worker1", ["vibe"], arch="arm64",
            tags=["always-on"], health={"ok": True, "mem_mb": 16000},
        )
        self.assertIsNotNone(lease)
        runners = {r["runner"]: r for r in self.store.list_runners()}
        w = runners["worker1"]
        self.assertTrue(w["online"])
        self.assertEqual(w["arch"], "arm64")
        self.assertEqual(w["tags"], ["always-on"])
        self.assertEqual(w["providers"], ["vibe"])
        self.assertEqual(w["roles"], ["work", "review"])
        self.assertEqual(w["health"]["ok"], True)

        self.now += 100.0
        runners = {r["runner"]: r for r in self.store.list_runners()}
        self.assertFalse(runners["worker1"]["online"])

    def test_release_attempt_does_not_increment_interruptions(self):
        self.store.submit("demo", SHA, "task", task_id="t-rel")
        for _ in range(3):
            lease = self.store.lease_work("worker1", ["vibe"])
            self.assertIsNotNone(lease)
            with self.assertRaises(StaleAttempt):
                self.store.release_attempt(lease["attempt_id"], "vivobook")
            self.store.release_attempt(lease["attempt_id"], "worker1")
            task = self.store.get_task("t-rel")
            self.assertEqual(task["status"], "queued")
        # Also works for review attempts -> review_pending
        lease = self.store.lease_work("worker1", ["vibe"])
        self.store.complete_work(lease["attempt_id"], "worker1", 0, patch=PATCH, tree_id=TREE)
        rev = self.store.lease_review("vivobook", ["antigravity"])
        self.store.release_attempt(rev["attempt_id"], "vivobook")
        self.assertEqual(self.store.get_task("t-rel")["status"], "review_pending")

    def test_duplicate_placement_failure_is_idempotent(self):
        self.store.submit("demo", SHA, "task", task_id="t-pf")
        a1 = self.store.lease_work("worker1", ["vibe"])
        self.store.report_placement_failure(a1["attempt_id"], "worker1", "first")
        # Re-insert directly via a forced requeue-like state: simulate retry on same runner
        # by deleting and re-testing or checking SQL ON CONFLICT works cleanly
        with self.store._transaction() as db:
            db.execute("DELETE FROM placement_failures WHERE task_id = 't-pf'")
        a2 = self.store.lease_work("worker1", ["vibe"])
        with self.store._transaction() as db:
            db.execute(
                "INSERT INTO placement_failures (task_id, runner, reason) VALUES ('t-pf', 'worker1', 'prior')"
            )
        # Must NOT raise sqlite3.IntegrityError!
        self.store.report_placement_failure(a2["attempt_id"], "worker1", "updated")
        self.assertEqual(self.store.get_task("t-pf")["status"], "queued")


class TestPoolRoutingHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmp.name)
        self.submit_tok = "submit-tok-1"
        self.runner_tok = "runner-tok-1"
        tokens = tmp_path / "tokens.json"
        tokens.write_text(json.dumps({
            "submit": [_hash(self.submit_tok)],
            "actions": [],
            "runners": {"mac": _hash(self.runner_tok)},
        }), encoding="utf-8")
        os.chmod(tokens, 0o600)
        self.out = tmp_path / "out.log"
        self.err = tmp_path / "err.log"
        env = {k: v for k, v in os.environ.items() if not k.endswith(("_PROXY", "_proxy"))}
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "queue_server.py"),
             "--host", "127.0.0.1", "--port", "0",
             "--home", str(tmp_path / "home"), "--tokens", str(tokens)],
            stdout=self.out.open("w"), stderr=self.err.open("w"),
            stdin=subprocess.DEVNULL, env=env,
        )
        self.base = None
        deadline = time.time() + 15
        while time.time() < deadline:
            m = re.search(r"listening on (http://127\.0\.0\.1:\d+)", self.out.read_text())
            if m:
                self.base = m.group(1)
                break
            if self.proc.poll() is not None:
                raise AssertionError("server died: " + self.err.read_text())
            time.sleep(0.05)
        self.assertIsNotNone(self.base)

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.tmp.cleanup()

    def test_http_health_routing_and_release_endpoints(self):
        # Submit token cannot post runner health (403)
        code, _ = _http(self.base, "POST", "/v1/runners/health", self.submit_tok,
                        {"health": {"ok": True}})
        self.assertEqual(code, 403)

        # Runner posts unhealthy -> lease returns 204
        code, body = _http(self.base, "POST", "/v1/runners/health", self.runner_tok, {
            "health": {"ok": False, "reason": "disk short"},
            "arch": "arm64",
            "tags": ["on-demand"],
            "opt_in_tags": ["on-demand"],
            "providers": ["vibe"],
            "roles": ["work", "review"],
        })
        self.assertEqual(code, 200, msg=body)

        code, body = _http(self.base, "POST", "/v1/tasks", self.submit_tok, {
            "id": "t1", "project": "demo", "base_sha": SHA, "task": "hello",
            "writer": "vibe", "require_arch": "arm64", "require_tags": ["on-demand"],
        })
        self.assertEqual(code, 201, msg=body)

        code, _ = _http(self.base, "POST", "/v1/lease", self.runner_tok, {
            "providers": ["vibe"], "arch": "arm64",
            "tags": ["on-demand"], "opt_in_tags": ["on-demand"], "roles": ["work", "review"],
        })
        self.assertEqual(code, 204)

        # Runner posts healthy -> lease succeeds -> release returns task to queued
        code, _ = _http(self.base, "POST", "/v1/runners/health", self.runner_tok, {
            "health": {"ok": True, "mem_mb": 8192},
        })
        self.assertEqual(code, 200)

        code, lease = _http(self.base, "POST", "/v1/lease", self.runner_tok, {
            "providers": ["vibe"], "arch": "arm64",
            "tags": ["on-demand"], "opt_in_tags": ["on-demand"], "roles": ["work", "review"],
        })
        self.assertEqual(code, 200, msg=lease)
        self.assertEqual(lease["task_id"], "t1")

        code, rel = _http(self.base, "POST", f"/v1/attempts/{lease['attempt_id']}/release",
                          self.runner_tok, {})
        self.assertEqual(code, 200, msg=rel)

        code, task = _http(self.base, "GET", "/v1/tasks/t1", self.submit_tok)
        self.assertEqual(code, 200)
        self.assertEqual(task["status"], "queued")

        code, runners = _http(self.base, "GET", "/v1/runners", self.submit_tok)
        self.assertEqual(code, 200)
        self.assertEqual(runners[0]["arch"], "arm64")
        self.assertEqual(runners[0]["opt_in_tags"], ["on-demand"])
        self.assertTrue(runners[0]["online"])


if __name__ == "__main__":
    unittest.main()
