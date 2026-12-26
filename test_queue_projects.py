"""Behavioral tests for the shared queue project registry and runner project filtering."""

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

import fleet_queue_cli
import queue_server
import queue_store
from queue_store import QueueStore

SHA = "a" * 40
TREE = "b" * 40
PATCH = b"diff --git a/f b/f\n"
DIGEST = hashlib.sha256(PATCH).hexdigest()
PATCH_B64 = base64.b64encode(PATCH).decode("ascii")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class _QuietHandler(queue_server.Handler):
    def _log(self, status):
        method = self.command if self.command in queue_server._METHODS else "-"
        self.server.recorded_logs.append("%s %s %d" % (method, self._pattern, status))


class QueueProjectsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.db_path = str(self.tmp / "queue.db")
        self.clock = _Clock()
        self.store = QueueStore(self.db_path, clock=self.clock)

        self.tok_submit = "sub-" + secrets.token_hex(16)
        self.tok_actions = "act-" + secrets.token_hex(16)
        self.tok_a = "runa-" + secrets.token_hex(16)
        self.tok_b = "runb-" + secrets.token_hex(16)
        tokens_path = self.tmp / "tokens.json"
        tokens_path.write_text(json.dumps({
            "submit": [_sha256(self.tok_submit)],
            "actions": [_sha256(self.tok_actions)],
            "runners": {
                "runner-a": _sha256(self.tok_a),
                "runner-b": _sha256(self.tok_b),
            },
        }), encoding="utf-8")
        os.chmod(tokens_path, 0o600)
        entries = queue_server.load_tokens(str(tokens_path))

        self.srv = queue_server.QueueHTTPServer(
            ("127.0.0.1", 0), _QuietHandler, self.store, entries,
            lease_seconds=120, client_timeout=10.0, request_deadline=20.0,
        )
        self.srv.recorded_logs = []
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.thread = threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)
        logs = "\n".join(self.srv.recorded_logs)
        for tok in (self.tok_submit, self.tok_actions, self.tok_a, self.tok_b):
            self.assertNotIn(tok, logs)

    def call(self, method, path, token=None, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if token is not None:
            req.add_header("Authorization", "Bearer " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw

    def submit_task(self, task_id, project="p", priority=0):
        code, body = self.call("POST", "/v1/tasks", self.tok_submit, {
            "id": task_id,
            "project": project,
            "base_sha": SHA,
            "task": "work on " + project,
            "priority": priority,
        })
        self.assertEqual(code, 201)
        return body["id"]

    def get_task(self, task_id):
        code, body = self.call("GET", "/v1/tasks/" + task_id, self.tok_submit)
        self.assertEqual(code, 200)
        return body

    def complete_work(self, attempt_id, token):
        code, body = self.call("POST", "/v1/attempts/%s/result" % attempt_id, token, {
            "exit_code": 0,
            "patch_b64": PATCH_B64,
            "digest": DIGEST,
            "tree_id": TREE,
        })
        self.assertEqual(code, 200)
        return body["status"]

    def complete_review(self, attempt_id, token, verdict="pass", reason="ok"):
        code, body = self.call("POST", "/v1/attempts/%s/review" % attempt_id, token, {
            "verdict": verdict,
            "reason": reason,
            "tree_id": TREE,
            "digest": DIGEST,
        })
        self.assertEqual(code, 200)
        return body["status"]

    def test_1_schema_and_migration(self):
        old_db = str(self.tmp / "legacy.db")
        old_schema = """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY NOT NULL,
            project TEXT NOT NULL,
            base_sha TEXT NOT NULL,
            task TEXT NOT NULL,
            paths TEXT NOT NULL,
            acceptance TEXT NOT NULL,
            work_limit INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            revisions INTEGER NOT NULL DEFAULT 0,
            priority BLOB NOT NULL,
            created REAL NOT NULL,
            last_feedback TEXT NOT NULL DEFAULT '',
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            interruptions INTEGER NOT NULL DEFAULT 0,
            cancel_confirmed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE attempts (
            id TEXT PRIMARY KEY NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            kind TEXT NOT NULL,
            runner TEXT NOT NULL,
            provider TEXT NOT NULL,
            status TEXT NOT NULL,
            started REAL NOT NULL,
            ended REAL,
            lease_expires REAL NOT NULL,
            exit_code INTEGER,
            tree_id TEXT,
            digest TEXT,
            verdict TEXT,
            self_review INTEGER
        );
        CREATE TABLE patches (
            attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES attempts(id),
            task_id TEXT NOT NULL REFERENCES tasks(id),
            base_sha TEXT NOT NULL,
            tree_id TEXT NOT NULL,
            digest TEXT NOT NULL,
            patch BLOB NOT NULL
        );
        CREATE TABLE provider_benches (
            provider TEXT PRIMARY KEY NOT NULL,
            bench_until REAL NOT NULL
        );
        CREATE TABLE paused_runners (
            runner TEXT PRIMARY KEY NOT NULL
        );
        CREATE TABLE runners (
            runner TEXT PRIMARY KEY NOT NULL,
            last_seen REAL
        );
        CREATE TABLE placement_failures (
            task_id TEXT NOT NULL REFERENCES tasks(id),
            runner TEXT NOT NULL,
            reason TEXT NOT NULL,
            PRIMARY KEY (task_id, runner)
        );
        """
        with closing(sqlite3.connect(old_db)) as conn, conn:
            conn.executescript(old_schema)
            conn.execute(
                """
                INSERT INTO tasks (id, project, base_sha, task, paths, acceptance,
                                   work_limit, priority, created)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("t1", "alpha", SHA, "first", "", "", 1800,
                 queue_store._encode_priority(0), 100.0),
            )
            conn.execute(
                """
                INSERT INTO tasks (id, project, base_sha, task, paths, acceptance,
                                   work_limit, priority, created)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("t2", "beta", SHA, "second", "a.py", "true", 600,
                 queue_store._encode_priority(5), 101.0),
            )
            conn.execute("INSERT INTO runners (runner, last_seen) VALUES (?, ?)",
                         ("legacy-vm", 99.0))

        migrated = QueueStore(old_db, clock=_Clock(200.0))
        with closing(sqlite3.connect(old_db)) as conn:
            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            self.assertIn("projects", tables)
            proj_cols = {row[1]: row for row in conn.execute("PRAGMA table_info(projects)")}
            self.assertEqual(set(proj_cols), {"name", "url", "created"})
            self.assertEqual(proj_cols["name"][5], 1)  # primary key
            self.assertEqual(proj_cols["url"][3], 1)   # NOT NULL
            self.assertEqual(proj_cols["created"][3], 1)  # NOT NULL
            runner_cols = {row[1] for row in conn.execute("PRAGMA table_info(runners)")}
            self.assertIn("projects", runner_cols)

        tasks = migrated.list_tasks()
        self.assertEqual([t["id"] for t in tasks], ["t1", "t2"])
        self.assertEqual(migrated.get_task("t1")["task"], "first")
        self.assertEqual(migrated.get_task("t2")["priority"], 5)
        self.assertEqual(migrated.list_runners(), [{
            "runner": "legacy-vm",
            "last_seen": 99.0,
            "online": False,
            "paused": False,
            "attempt_id": None,
            "task_id": None,
            "active_attempts": [],
            "projects": None,
            "arch": None,
            "tags": None,
            "opt_in_tags": None,
            "providers": None,
            "roles": None,
            "health": None,
            "health_ts": None,
        }])
        proj, created = migrated.register_project("alpha", "https://github.com/org/alpha")
        self.assertTrue(created)
        self.assertEqual(proj, {"name": "alpha", "url": "https://github.com/org/alpha"})
        self.assertEqual(migrated.list_projects(), [proj])

    def test_2_post_projects_auth_and_validation(self):
        valid = {"name": "proj", "url": "https://github.com/org/proj"}
        self.assertEqual(self.call("POST", "/v1/projects", body=valid)[0], 401)
        self.assertEqual(self.call("POST", "/v1/projects", self.tok_actions, valid)[0], 403)
        self.assertEqual(self.call("POST", "/v1/projects", self.tok_a, valid)[0], 403)

        for bad_body in (
            {},
            {"name": "proj"},
            {"url": "https://github.com/org/proj"},
            {"name": "proj", "url": "https://github.com/org/proj", "extra": 1},
        ):
            with self.subTest(body=bad_body):
                code, resp = self.call("POST", "/v1/projects", self.tok_submit, bad_body)
                self.assertEqual(code, 400)
                self.assertIsInstance(resp.get("error"), str)
                self.assertTrue(resp["error"])

        for bad_name in ("", "-bad", ".bad", "_bad", "Upper", "a" * 65, "a/b", "a b", "a\n",
                         123, None):
            with self.subTest(name=bad_name):
                code, resp = self.call("POST", "/v1/projects", self.tok_submit,
                                       {"name": bad_name, "url": "https://github.com/org/repo"})
                self.assertEqual(code, 400)
                self.assertIsInstance(resp.get("error"), str)
                self.assertTrue(resp["error"])

        for bad_url in (
            "http://github.com/org/repo",
            "HTTPS://github.com/org/repo",
            "ssh://github.com/org/repo",
            "git@github.com:org/repo.git",
            "-https://github.com/org/repo",
            "--upload-pack=sh",
            "https://user@github.com/org/repo",
            "https://user:pass@github.com/org/repo",
            "https://github.com:443/org/repo",
            "https://github.com/org/repo?k=v",
            "https://github.com/org/repo?",
            "https://github.com/org/repo#main",
            "https://github.com/org/repo#",
            "https://GitHub.com/org/repo",
            "https:///org/repo",
            "https://" + "a" * 254 + "/x",
            "https://github.com",
            "https://github.com/",
            "https://github.com/org/repo name",
            "https://github.com/org/repo%20x",
            "https://github.com/org/../repo",
            "https://github.com/..",
            "https://github.com//org/repo",
            "https://github.com/org//repo",
            "https://a/" + "x" * 291,
            None,
            123,
        ):
            with self.subTest(url=bad_url):
                code, resp = self.call("POST", "/v1/projects", self.tok_submit,
                                       {"name": "ok", "url": bad_url})
                self.assertEqual(code, 400)
                self.assertIsInstance(resp.get("error"), str)
                self.assertTrue(resp["error"])

        self.assertEqual(self.call("GET", "/v1/projects", self.tok_submit),
                         (200, {"projects": []}))

        for ok_name, ok_url in (
            ("a", "https://github.com/Org/Repo_1-2.git"),
            ("0", "https://a/" + "x" * 290),
            ("a" + "b" * 63, "https://" + "a" * 253 + "/x"),
        ):
            with self.subTest(name=ok_name):
                code, resp = self.call("POST", "/v1/projects", self.tok_submit,
                                       {"name": ok_name, "url": ok_url})
                self.assertEqual((code, resp), (201, {"name": ok_name, "url": ok_url}))

    def test_3_post_projects_idempotent_and_conflict(self):
        url1 = "https://github.com/org/p"
        url2 = "https://github.com/org/other"
        self.assertEqual(
            self.call("POST", "/v1/projects", self.tok_submit, {"name": "p", "url": url1}),
            (201, {"name": "p", "url": url1}),
        )
        self.assertEqual(
            self.call("POST", "/v1/projects", self.tok_submit, {"name": "p", "url": url1}),
            (200, {"name": "p", "url": url1}),
        )
        code, resp = self.call("POST", "/v1/projects", self.tok_submit, {"name": "p", "url": url2})
        self.assertEqual(code, 409)
        self.assertIsInstance(resp.get("error"), str)
        self.assertEqual(
            self.call("GET", "/v1/projects", self.tok_submit),
            (200, {"projects": [{"name": "p", "url": url1}]}),
        )

    def test_4_get_projects_roles_and_sorting(self):
        entries = [
            ("zeta", "https://github.com/org/zeta"),
            ("alpha", "https://github.com/org/alpha"),
            ("mid", "https://github.com/org/mid"),
        ]
        for name, url in entries:
            code, _ = self.call("POST", "/v1/projects", self.tok_submit,
                                {"name": name, "url": url})
            self.assertEqual(code, 201)

        expected = {"projects": [
            {"name": "alpha", "url": "https://github.com/org/alpha"},
            {"name": "mid", "url": "https://github.com/org/mid"},
            {"name": "zeta", "url": "https://github.com/org/zeta"},
        ]}
        self.assertEqual(self.call("GET", "/v1/projects")[0], 401)
        for token in (self.tok_submit, self.tok_actions, self.tok_a):
            self.assertEqual(self.call("GET", "/v1/projects", token), (200, expected))

    def test_5_lease_projects_validation(self):
        self.submit_task("t1", project="p")
        bad_bodies = (
            {"providers": ["codex"], "projects": None},
            {"providers": ["codex"], "projects": ["p"]},
            {"providers": ["codex"], "projects": "p"},
            {"providers": ["codex"], "projects": 1},
            {"providers": ["codex"], "projects": {"p": "work"}},
            {"providers": ["codex"], "projects": {"p": ["work", "work"]}},
            {"providers": ["codex"], "projects": {"p": ["review", "review"]}},
            {"providers": ["codex"], "projects": {"p": ["admin"]}},
            {"providers": ["codex"], "projects": {"p": [1]}},
            {"providers": ["codex"], "projects": {"": ["work"]}},
            {"providers": ["codex"], "projects": {"../p": ["work"]}},
            {"providers": ["codex"], "projects": {"p": ["work"]}, "extra": 1},
        )
        for bad in bad_bodies:
            with self.subTest(body=bad):
                code, resp = self.call("POST", "/v1/lease", self.tok_a, bad)
                self.assertEqual(code, 400)
                self.assertIsInstance(resp.get("error"), str)
        task = self.get_task("t1")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["attempts"], [])
        self.assertEqual(self.call("GET", "/v1/runners", self.tok_submit), (200, []))

    def test_6_lease_project_role_filtering(self):
        self.submit_task("tq", project="q", priority=10)
        self.submit_task("tp", project="p", priority=0)

        for filt in ({}, {"p": []}, {"p": ["review"]}):
            code, _ = self.call("POST", "/v1/lease", self.tok_a,
                                {"providers": ["codex"], "projects": filt})
            self.assertEqual(code, 204)
        self.assertEqual(self.get_task("tp")["status"], "queued")
        self.assertEqual(self.get_task("tq")["status"], "queued")

        code, lease = self.call("POST", "/v1/lease", self.tok_a,
                                {"providers": ["codex"], "projects": {"p": ["work"]}})
        self.assertEqual((code, lease["kind"], lease["task_id"]), (200, "worker", "tp"))
        self.assertEqual(self.get_task("tq")["status"], "queued")
        self.assertEqual(self.complete_work(lease["attempt_id"], self.tok_a), "review_pending")

        for filt in ({}, {"p": ["work"]}, {"q": ["review"]}):
            code, _ = self.call("POST", "/v1/lease", self.tok_b,
                                {"providers": ["vibe"], "projects": filt})
            self.assertEqual(code, 204)
        self.assertEqual(self.get_task("tp")["status"], "review_pending")
        self.assertEqual(self.get_task("tq")["status"], "queued")

        code, rev = self.call("POST", "/v1/lease", self.tok_b,
                              {"providers": ["vibe"], "projects": {"p": ["review"]}})
        self.assertEqual((code, rev["kind"], rev["task_id"]), (200, "review", "tp"))

        with closing(sqlite3.connect(self.db_path)) as conn:
            pf_count = conn.execute("SELECT COUNT(*) FROM placement_failures").fetchone()[0]
        self.assertEqual(pf_count, 0)

    def test_7_runners_records_latest_projects(self):
        self.submit_task("t1", project="p")
        code, lease = self.call("POST", "/v1/lease", self.tok_a,
                                {"providers": ["codex"], "projects": {"p": ["work"]}})
        self.assertEqual(code, 200)

        code, runners = self.call("GET", "/v1/runners", self.tok_actions)
        self.assertEqual(code, 200)
        by_name = {r["runner"]: r for r in runners}
        self.assertEqual(by_name["runner-a"]["projects"], {"p": ["work"]})

        # Heartbeat must not clear the latest lease's projects.
        self.clock.t += 10
        code, _ = self.call("POST", "/v1/attempts/%s/heartbeat" % lease["attempt_id"],
                            self.tok_a, {})
        self.assertEqual(code, 200)
        _, runners = self.call("GET", "/v1/runners", self.tok_submit)
        self.assertEqual(runners[0]["projects"], {"p": ["work"]})

        self.complete_work(lease["attempt_id"], self.tok_a)

        # Updating to {} records {}, not null.
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_a, {"providers": ["codex"], "projects": {}})[0],
            204,
        )
        _, runners = self.call("GET", "/v1/runners", self.tok_submit)
        self.assertEqual({r["runner"]: r["projects"] for r in runners}, {"runner-a": {}})

        # Omitting "projects" resets recorded projects to NULL / null.
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_a, {"providers": ["codex"]})[0],
            204,
        )
        # Runner B leases with both roles; runner-c is paused without ever leasing.
        code, _ = self.call("POST", "/v1/lease", self.tok_b,
                            {"providers": ["vibe"], "projects": {"p": ["work", "review"]}})
        self.assertEqual(code, 200)
        self.assertEqual(
            self.call("POST", "/v1/actions", self.tok_actions,
                      {"action": "pause_runner", "runner": "runner-c"})[0],
            200,
        )
        _, runners = self.call("GET", "/v1/runners", self.tok_submit)
        self.assertEqual(
            {r["runner"]: r["projects"] for r in runners},
            {"runner-a": None, "runner-b": {"p": ["work", "review"]}, "runner-c": None},
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = dict(conn.execute("SELECT runner, projects FROM runners").fetchall())
        self.assertIsNone(rows["runner-a"])
        self.assertEqual(json.loads(rows["runner-b"]), {"p": ["work", "review"]})

    def test_8_submit_does_not_require_registered_project(self):
        self.assertEqual(self.call("GET", "/v1/projects", self.tok_submit),
                         (200, {"projects": []}))
        self.submit_task("tu", project="unregistered-proj")
        task = self.get_task("tu")
        self.assertEqual((task["project"], task["status"]), ("unregistered-proj", "queued"))
        code, lease = self.call("POST", "/v1/lease", self.tok_a,
                                {"providers": ["codex"], "projects": {"unregistered-proj": ["work"]}})
        self.assertEqual((code, lease["task_id"]), (200, "tu"))

    def test_9_end_to_end_work_review_split(self):
        self.submit_task("tp", project="p")
        self.submit_task("tq", project="q")

        # B only reviews p -> never gets work lease of p or q.
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_b,
                      {"providers": ["vibe"], "projects": {"p": ["review"]}})[0],
            204,
        )
        # A works p -> gets work lease of p, not q.
        code, work = self.call("POST", "/v1/lease", self.tok_a,
                               {"providers": ["codex"], "projects": {"p": ["work"]}})
        self.assertEqual((code, work["kind"], work["task_id"], work["provider"]),
                         (200, "worker", "tp", "codex"))
        self.assertEqual(self.complete_work(work["attempt_id"], self.tok_a), "review_pending")

        # A only works p -> never gets review lease of p, even with another provider.
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_a,
                      {"providers": ["vibe"], "projects": {"p": ["work"]}})[0],
            204,
        )
        # Provider cross-model rule still applies for B.
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_b,
                      {"providers": ["codex"], "projects": {"p": ["review"]}})[0],
            204,
        )
        # B with another provider gets review lease of p.
        code, rev = self.call("POST", "/v1/lease", self.tok_b,
                              {"providers": ["vibe"], "projects": {"p": ["review"]}})
        self.assertEqual((code, rev["kind"], rev["task_id"], rev["provider"]),
                         (200, "review", "tp", "vibe"))
        self.assertEqual(self.complete_review(rev["attempt_id"], self.tok_b), "ready")

        # Task in q (listed by neither runner) is never leased while "projects" is sent.
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_a,
                      {"providers": ["codex"], "projects": {"p": ["work"]}})[0],
            204,
        )
        self.assertEqual(
            self.call("POST", "/v1/lease", self.tok_b,
                      {"providers": ["vibe"], "projects": {"p": ["review"]}})[0],
            204,
        )
        tq = self.get_task("tq")
        self.assertEqual((tq["status"], tq["attempts"]), ("queued", []))

    def test_10_lease_without_projects_is_backward_compatible(self):
        self.submit_task("tbc", project="p")

        code, work = self.call("POST", "/v1/lease", self.tok_a, {"providers": ["codex"]})
        self.assertEqual((code, work["kind"], work["task_id"], work["provider"]),
                         (200, "worker", "tbc", "codex"))
        self.assertEqual(self.complete_work(work["attempt_id"], self.tok_a), "review_pending")

        code, rev = self.call("POST", "/v1/lease", self.tok_b, {"providers": ["vibe"]})
        self.assertEqual((code, rev["kind"], rev["task_id"], rev["provider"]),
                         (200, "review", "tbc", "vibe"))
        self.assertEqual(self.complete_review(rev["attempt_id"], self.tok_b), "ready")

        code, runners = self.call("GET", "/v1/runners", self.tok_submit)
        self.assertEqual(code, 200)
        by_name = {r["runner"]: r for r in runners}
        self.assertIn("runner-a", by_name)
        self.assertIsNone(by_name["runner-a"]["projects"])

    def deletion_rows(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute("SELECT COUNT(*) FROM project_deletions").fetchone()[0]

    def known_offline_runner(self):
        """Record runner-a as known but not leasing right now: a deletion
        tombstone written for a project would name it, so its absence from
        ``project_deletions`` is a real check, not a vacuous one."""
        self.store.lease_work("runner-a", ["codex"])
        self.assertEqual(self.call("GET", "/v1/runners", self.tok_submit)[0], 200)

    def test_11_unregister_unused_project_drops_the_row_without_a_deletion(self):
        self.known_offline_runner()
        url = "https://github.com/org/throwaway"
        self.assertEqual(
            self.call("POST", "/v1/projects", self.tok_submit, {"name": "throwaway", "url": url}),
            (201, {"name": "throwaway", "url": url}),
        )
        self.assertEqual(
            self.call("POST", "/v1/projects/unregister", self.tok_actions, {"name": "throwaway"}),
            (200, {"name": "throwaway", "unregistered": True}),
        )
        self.assertEqual(self.call("GET", "/v1/projects", self.tok_submit),
                         (200, {"projects": []}))
        self.assertEqual(self.store.list_project_deletions(), [])
        self.assertEqual(self.deletion_rows(), 0)

        # idempotent: the row is gone, so the second call drops nothing
        self.assertEqual(
            self.call("POST", "/v1/projects/unregister", self.tok_submit,
                      {"name": "throwaway"}),
            (200, {"name": "throwaway", "unregistered": False}),
        )
        self.assertEqual(self.deletion_rows(), 0)

        # control: the real delete path does leave a tombstone naming the runner
        self.assertEqual(
            self.call("POST", "/v1/projects", self.tok_submit,
                      {"name": "control", "url": "https://github.com/org/control"})[0],
            201,
        )
        self.store.delete_project("control")
        self.assertEqual(self.deletion_rows(), 1)
        self.assertIn("runner-a", self.store.list_project_deletions()[0]["machines"])

    def test_12_unregister_refuses_a_project_any_task_still_names(self):
        self.known_offline_runner()
        self.assertEqual(
            self.call("POST", "/v1/projects", self.tok_submit,
                      {"name": "busy", "url": "https://github.com/org/busy"})[0],
            201,
        )
        self.submit_task("t-busy", project="busy")
        code, resp = self.call("POST", "/v1/projects/unregister", self.tok_actions,
                               {"name": "busy"})
        self.assertEqual(code, 409)
        self.assertIsInstance(resp.get("error"), str)
        self.assertEqual([p["name"] for p in self.store.list_projects()], ["busy"])
        self.assertEqual(self.deletion_rows(), 0)

        # a finished task counts too: the row must not vanish from under it
        self.store.cancel("t-busy")
        self.assertEqual(self.get_task("t-busy")["status"], "cancelled")
        self.assertEqual(
            self.call("POST", "/v1/projects/unregister", self.tok_actions,
                      {"name": "busy"})[0],
            409,
        )
        self.assertEqual([p["name"] for p in self.store.list_projects()], ["busy"])

    def test_13_unregister_validates_input_names_and_roles(self):
        self.assertEqual(
            self.call("POST", "/v1/projects/unregister", body={"name": "x"})[0], 401)
        self.assertEqual(
            self.call("POST", "/v1/projects/unregister", self.tok_a, {"name": "x"})[0], 403)
        for token in (self.tok_submit, self.tok_actions):
            self.assertEqual(
                self.call("POST", "/v1/projects/unregister", token, {"name": "x"}),
                (200, {"name": "x", "unregistered": False}),
            )
        for bad_body in ({}, {"name": "x", "url": "https://github.com/org/x"}):
            with self.subTest(body=bad_body):
                code, resp = self.call("POST", "/v1/projects/unregister",
                                       self.tok_submit, bad_body)
                self.assertEqual(code, 400)
                self.assertIsInstance(resp.get("error"), str)
        for bad_name in ("", "Upper", "-bad", "a/b", "a b", 123, None,
                         "agent-orchestrator"):
            with self.subTest(name=bad_name):
                code, resp = self.call("POST", "/v1/projects/unregister",
                                       self.tok_submit, {"name": bad_name})
                self.assertEqual(code, 400)
                self.assertIsInstance(resp.get("error"), str)
        with self.assertRaises(ValueError):
            self.store.unregister_unused_project("agent-orchestrator")
        with self.assertRaises(ValueError):
            self.store.unregister_unused_project("Upper")
        self.assertEqual(self.store.list_projects(), [])


def _git(cwd, *args, home=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if home is not None:
        env["HOME"] = str(home)
    env.update(
        GIT_AUTHOR_NAME="Test User",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="Test User",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        GIT_TERMINAL_PROMPT="0",
    )
    proc = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=60)
    if proc.returncode != 0:
        raise AssertionError("git %s failed: %s"
                             % (" ".join(args), proc.stderr.decode("utf-8", "replace")))
    return proc.stdout


def make_git_repo(path, remote_url, home):
    """A real work tree with an https origin: what `project add PATH` expects."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main", home=home)
    _git(path, "config", "user.name", "Test User", home=home)
    _git(path, "config", "user.email", "test@example.invalid", home=home)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "-A", home=home)
    _git(path, "commit", "-qm", "init", home=home)
    _git(path, "remote", "add", "origin", remote_url, home=home)
    return path


class _RecordingProjectClient:
    """Stands in for QueueClient: records every call it is asked to make."""

    def __init__(self):
        self.calls = []

    def add_project(self, name, url):
        self.calls.append((name, url))
        return {"name": name, "url": url}


class ProjectAddLocalConflictTest(unittest.TestCase):
    """`project add /path/to/local/repo --name existing` must fail on the local
    mapping conflict *before* it registers anything on the queue (issue #54)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.git_home = self.tmp / "git-home"
        self.git_home.mkdir()
        self.repo = make_git_repo(self.tmp / "repo", "https://example.invalid/org/repo.git",
                                  home=self.git_home)
        self.other = self.tmp / "other-folder"
        self.other.mkdir()
        self.projects_file = self.tmp / "projects.json"
        self.existing = {"projects": [{"name": "existing", "path": str(self.other)}]}
        self.projects_file.write_text(json.dumps(self.existing), encoding="utf-8")

    def args(self, *extra):
        return fleet_queue_cli.build_parser().parse_args(
            ["project", "add", str(self.repo), *extra, "--no-wait"])

    def test_a_conflicting_local_name_fails_before_registering_anything(self):
        client = _RecordingProjectClient()
        with self.assertRaises(ValueError) as caught:
            fleet_queue_cli._cmd_project_add(self.args("--name", "existing"), client,
                                             str(self.projects_file), None)
        self.assertIn("already mapped", str(caught.exception))
        self.assertEqual(client.calls, [])  # zero add_project calls
        self.assertEqual(json.loads(self.projects_file.read_text(encoding="utf-8")),
                         self.existing)

    def test_the_same_local_add_is_registered_when_the_name_is_free(self):
        client = _RecordingProjectClient()
        code = fleet_queue_cli._cmd_project_add(self.args("--name", "fresh"), client,
                                                str(self.projects_file), None)
        self.assertEqual(code, 0)
        self.assertEqual(client.calls, [("fresh", "https://example.invalid/org/repo.git")])
        doc = json.loads(self.projects_file.read_text(encoding="utf-8"))
        self.assertIn({"name": "fresh", "path": os.path.realpath(self.repo)},
                      doc["projects"])


if __name__ == "__main__":
    unittest.main()
