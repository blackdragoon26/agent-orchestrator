import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Goes first: without Textual it puts stand-ins in place.
from test_fleet_tui import HAVE_TEXTUAL
import cockpit_server
import fleet_cockpit_store
import fleet_tui
import fleet_tui_model
import queue_server
import runner as runner_mod
from queue_store import QueueStore


SHA = "a" * 40


class TestReportModeAndMachinePinStore(unittest.TestCase):
    def test_report_mode_done_and_failure_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(os.path.join(tmp, "queue.db"))
            # 1. Clean report task -> done with report text saved.
            t_ok = store.submit("p4c", SHA, "inspect PR", mode="report",
                                source_conversation="c_p4")
            lease = store.lease_work("vivobook", ["vibe"])
            self.assertEqual(lease["task_id"], t_ok)
            self.assertEqual(lease["mode"], "report")
            status = store.complete_work(lease["attempt_id"], "vivobook", 0,
                                         report="Findings: PR #5995 still needed.")
            self.assertEqual(status, "done")
            doc = store.get_task(t_ok)
            self.assertEqual(doc["status"], "done")
            self.assertEqual(doc["mode"], "report")
            self.assertEqual(doc["source_conversation"], "c_p4")
            self.assertIn("PR #5995 still needed", doc["report"])

            # 2. Failed report task (exit_code != 0) -> NEVER marked done.
            t_fail = store.submit("p4c", SHA, "failing report", mode="report")
            lease = store.lease_work("vivobook", ["vibe"])
            status = store.complete_work(lease["attempt_id"], "vivobook", 1,
                                         report="build crashed")
            self.assertEqual(status, "rejected")
            self.assertEqual(store.get_task(t_fail)["status"], "rejected")
            self.assertIn("build crashed", store.get_task(t_fail)["last_feedback"])

            # 3. Empty report output -> NEVER marked done.
            t_empty = store.submit("p4c", SHA, "empty report", mode="report")
            lease = store.lease_work("vivobook", ["vibe"])
            status = store.complete_work(lease["attempt_id"], "vivobook", 0,
                                         report="   \n")
            self.assertEqual(status, "rejected")
            self.assertEqual(store.get_task(t_empty)["status"], "rejected")

            # 4. Report task that edited repo files -> NEVER marked done.
            t_dirty = store.submit("p4c", SHA, "dirty report", mode="report")
            lease = store.lease_work("vivobook", ["vibe"])
            status = store.complete_work(lease["attempt_id"], "vivobook", 0,
                                         patch=b"diff --git a/x b/x\n",
                                         tree_id="b" * 40,
                                         report="oops edited file")
            self.assertEqual(status, "rejected")
            self.assertIn("modified repository files",
                          store.get_task(t_dirty)["last_feedback"])

            # 5. Normal code task with no changes -> STILL rejected as before.
            t_code = store.submit("p4c", SHA, "code change", paths="a.cpp")
            lease = store.lease_work("vivobook", ["vibe"])
            self.assertEqual(lease["mode"], "code")
            status = store.complete_work(lease["attempt_id"], "vivobook", 0,
                                         patch=b"", tree_id="")
            self.assertEqual(status, "rejected")
            self.assertEqual(store.get_task(t_code)["last_feedback"],
                             "worker produced no changes")

    def test_machine_pin_routes_only_to_named_machine_and_reports_offline(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(os.path.join(tmp, "queue.db"), clock=lambda: now[0])
            store.report_health("oracle-main", {"ok": True}, arch="arm64")
            store.report_health("worker1", {"ok": True}, arch="arm64")

            tid = store.submit("p4c", SHA, "big build", paths="midend",
                               require_machine="vivobook")
            # vivobook has never checked in -> offline waiting reason.
            doc = store.get_task(tid)
            self.assertEqual(doc["require_machine"], "vivobook")
            self.assertEqual(doc["waiting_reason"], "waiting for vivobook (offline)")

            # Neither oracle-main nor worker1 may lease it.
            self.assertIsNone(store.lease_work("oracle-main", ["vibe"], arch="arm64"))
            self.assertIsNone(store.lease_work("worker1", ["vibe"], arch="arm64"))

            # vivobook comes online but is paused -> waiting (paused).
            store.report_health("vivobook", {"ok": True}, arch="amd64")
            store.pause_runner("vivobook")
            self.assertEqual(store.get_task(tid)["waiting_reason"],
                             "waiting for vivobook (paused)")
            self.assertIsNone(store.lease_work("vivobook", ["vibe"], arch="amd64"))

            # Unpaused -> waiting_reason clears and vivobook leases it.
            store.resume_runner("vivobook")
            self.assertEqual(store.get_task(tid)["waiting_reason"], "")
            lease = store.lease_work("vivobook", ["vibe"], arch="amd64")
            self.assertIsNotNone(lease)
            self.assertEqual(lease["task_id"], tid)

            # A queued task whose pinned machine later goes offline says so.
            tid2 = store.submit("p4c", SHA, "second build", paths="midend",
                                require_machine="vivobook")
            now[0] += 500.0
            self.assertEqual(store.get_task(tid2)["waiting_reason"],
                             "waiting for vivobook (offline)")


class _InMemoryQueueActions:
    def __init__(self, tasks):
        self.tasks = tasks

    def list_tasks(self):
        return [dict(t) for t in self.tasks]

    def task(self, task_id, timeout=None):
        for t in self.tasks:
            if t["id"] == task_id:
                return dict(t)
        raise cockpit_server.QueueRejected(404, "unknown task")


class _NoConfirms:
    def pending(self, conversation_id):
        return None

    def has_pending(self, kind=None):
        return False


class _MiniState:
    def __init__(self, store, queue_actions):
        self.store = store
        self.queue_actions = queue_actions
        self.active_turns = cockpit_server.TurnBoard()
        self.confirms = _NoConfirms()
        self.chat_notify = None
        self.spool_lock = cockpit_server.threading.Lock()


class TestWakeOriginatingChatAndReportDelivery(unittest.TestCase):
    def _make_store_and_convs(self, tmp):
        store = fleet_cockpit_store.CockpitStore(tmp)
        repo_ao = os.path.join(tmp, "ao")
        repo_p4 = os.path.join(tmp, "p4")
        os.makedirs(repo_ao)
        os.makedirs(repo_p4)
        store.add_project("agent-orchestrator", repo_ao, "", "local")
        store.add_project("p4lang", repo_p4, "", "local")
        boss = store.create_conversation("agent-orchestrator", "s_boss", title="boss")
        boss = store.pin_conversation(boss["id"])
        p4_chat = store.create_conversation("p4lang", "s_p4", title="p4lang chat")
        return store, boss, p4_chat

    def test_wakes_originating_chat_with_report_and_falls_back_when_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, boss, p4_chat = self._make_store_and_convs(tmp)
            tasks = [
                {"id": "t_rep1", "project": "p4lang", "status": "running",
                 "created": 10.0, "mode": "report", "report": "",
                 "source_conversation": p4_chat["id"]},
                {"id": "t_ao1", "project": "agent-orchestrator", "status": "running",
                 "created": 20.0, "mode": "code",
                 "source_conversation": p4_chat["id"]},
                {"id": "t_gone1", "project": "p4lang", "status": "running",
                 "created": 30.0, "mode": "code",
                 "source_conversation": "c_deleted_chat"},
            ]
            queue = _InMemoryQueueActions(tasks)
            state = _MiniState(store, queue)
            dispatched = []

            def dispatch(conv, task_id, status, text):
                dispatched.append((conv["id"], task_id, status, text))
                return True

            watcher = cockpit_server.BossAutoWatcher(
                state, interval=1.0, daily_cap=30, dispatch=dispatch)
            # First tick seeds existing tasks.
            self.assertIsNone(watcher.tick())

            # 1. p4lang report task finishes -> wakes p4_chat with report text!
            tasks[0]["status"] = "done"
            tasks[0]["report"] = "All checks green on vivobook."
            self.assertEqual(watcher.tick(), "t_rep1")
            watcher.finish_turn({"conversation": p4_chat["id"],
                                 "task_id": "t_rep1", "status": "done"},
                                {"text": "Got it"})
            self.assertEqual(dispatched[-1][0], p4_chat["id"])
            self.assertEqual(dispatched[-1][2], "done")
            self.assertIn("All checks green on vivobook.", dispatched[-1][3])

            # 2. agent-orchestrator task finishes -> ALWAYS wakes boss!
            tasks[1]["status"] = "ready"
            self.assertEqual(watcher.tick(), "t_ao1")
            watcher.finish_turn({"conversation": boss["id"],
                                 "task_id": "t_ao1", "status": "ready"},
                                {"text": "Applied"})
            self.assertEqual(dispatched[-1][0], boss["id"])
            self.assertIn("agent-orchestrator", dispatched[-1][3])

            # 3. Task whose originating chat is gone -> falls back to boss!
            tasks[2]["status"] = "rejected"
            self.assertEqual(watcher.tick(), "t_gone1")
            watcher.finish_turn({"conversation": boss["id"],
                                 "task_id": "t_gone1", "status": "rejected"},
                                {"text": "Checked"})
            self.assertEqual(dispatched[-1][0], boss["id"])

    def test_daily_cap_shared_across_chats_and_busy_chat_does_not_block_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, boss, p4_chat = self._make_store_and_convs(tmp)
            tasks = [
                {"id": "t_p4a", "project": "p4lang", "status": "running",
                 "created": 10.0, "source_conversation": p4_chat["id"]},
                {"id": "t_ao2", "project": "agent-orchestrator", "status": "running",
                 "created": 20.0},
                {"id": "t_ao3", "project": "agent-orchestrator", "status": "running",
                 "created": 30.0},
            ]
            queue = _InMemoryQueueActions(tasks)
            state = _MiniState(store, queue)
            dispatched = []
            watcher = cockpit_server.BossAutoWatcher(
                state, interval=1.0, daily_cap=2,
                dispatch=lambda c, tid, st, txt: (dispatched.append((c["id"], tid)), True)[1])
            watcher.tick()  # seed

            # Mark p4_chat busy while BOTH tasks finish: boss's task still runs!
            state.active_turns.start(p4_chat["id"], "vibe", "m")
            tasks[0]["status"] = "done"
            tasks[0]["report"] = "report body"
            tasks[1]["status"] = "ready"
            self.assertEqual(watcher.tick(), "t_ao2")
            watcher.finish_turn({"conversation": boss["id"], "task_id": "t_ao2",
                                 "status": "ready"}, {"text": "ok"})
            self.assertEqual(dispatched[-1], (boss["id"], "t_ao2"))

            # p4_chat finishes its turn -> now t_p4a wakes p4_chat (2/2 cap).
            state.active_turns.finish(p4_chat["id"])
            self.assertEqual(watcher.tick(), "t_p4a")
            watcher.finish_turn({"conversation": p4_chat["id"], "task_id": "t_p4a",
                                 "status": "done"}, {"text": "ok"})
            self.assertEqual(dispatched[-1], (p4_chat["id"], "t_p4a"))

            # 3rd transition hits the shared daily cap (2/2) -> stands down.
            tasks[2]["status"] = "ready"
            self.assertIsNone(watcher.tick())
            self.assertEqual(len(dispatched), 2)


class TestMidTurnSpoolAndPreamble(unittest.TestCase):
    def test_sync_conversation_tasks_drains_mid_turn_by_conversation_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = fleet_cockpit_store.CockpitStore(tmp)
            repo = os.path.join(tmp, "p4")
            os.makedirs(repo)
            store.add_project("p4lang", repo, "", "local")
            conv = store.create_conversation("p4lang", "s_build", title="build")
            tasks = [
                {"id": "t_vivo1", "project": "p4lang", "status": "running",
                 "short_name": "p4c build",
                 "attempts": [{"id": "worker_1", "kind": "worker",
                               "runner": "vivobook", "provider": "vibe",
                               "status": "launching", "started": 100.0}]},
            ]
            state = _MiniState(store, _InMemoryQueueActions(tasks))

            # Simulate fleet-submit appending mid-turn with conversation id.
            spool = os.path.join(tmp, cockpit_server.SUBMIT_SPOOL_NAME)
            with open(spool, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "conversation": conv["id"],
                    "session": "mid-turn-rolled-session",
                    "task_id": "t_vivo1",
                }) + "\n")

            updated = cockpit_server.sync_conversation_tasks(state, conv)
            self.assertIn("t_vivo1", updated.get("tasks") or [])
            docs = cockpit_server.conversation_task_docs(state, updated)
            agents = cockpit_server.conversation_agents(state, updated, docs=docs)
            self.assertTrue(any(a["machine"] == "vivobook" and a["status"] == "running"
                                for a in agents))

    def test_preambles_explain_long_jobs_machine_and_report_within_cap(self):
        for is_boss in (False, True):
            text = cockpit_server.build_preamble("p4lang", "", is_boss=is_boss)
            self.assertLessEqual(len(text.splitlines()), 15)
            self.assertIn("--machine", text)
            self.assertIn("--report", text)
            self.assertIn("Long jobs:", text)
            self.assertIn("stop immediately", text)
            self.assertIn("never sit waiting", text)

    def test_preambles_agree_with_the_worker_about_tests(self):
        for is_boss in (False, True):
            text = cockpit_server.build_preamble("p4lang", "", is_boss=is_boss)
            self.assertIn("paste the real last line of its output", text)
            self.assertIn("never the whole suite", text)


class TestTuiLiveTasksLineDuringTurn(unittest.TestCase):
    def test_poll_updates_tasks_line_and_agents_while_chat_is_working(self):
        if not HAVE_TEXTUAL:
            self.skipTest("textual not installed")

        async def run():
            polls = [
                # Initial load: old task was "running" ("writing"), chat idle.
                {
                    "conversation": {"id": "c1", "project": "p4lang", "title": "p4"},
                    "messages": [{"role": "user", "text": "go"}],
                    "tasks": [{"id": "t_old", "status": "running"}],
                    "agents": [],
                    "turn": None,
                },
                # While a new turn is STILL working: old task finished (done)
                # AND a new vivobook build started (running), plus an offline
                # pinned task waiting for vivobook!
                {
                    "conversation": {"id": "c1", "project": "p4lang", "title": "p4"},
                    "messages": [{"role": "user", "text": "go"}],
                    "tasks": [
                        {"id": "t_old", "status": "done"},
                        {"id": "t_vivo", "status": "running"},
                        {"id": "t_pin", "status": "queued",
                         "waiting_reason": "waiting for vivobook (offline)"},
                    ],
                    "agents": [
                        {"id": "attempt:w1", "role": "worker", "provider": "vibe",
                         "model": "m", "effort": "", "machine": "vivobook",
                         "status": "running", "activity": "writing the patch",
                         "task_id": "t_vivo", "short_name": "p4c build"},
                    ],
                    "turn": {"thinking": True, "steps": 2, "started_at": 100.0},
                },
            ]

            class FakeCockpit:
                def __init__(self):
                    self.idx = 0

                def get_conversation(self, cid):
                    data = polls[min(self.idx, len(polls) - 1)]
                    self.idx += 1
                    return data

            class HostApp(fleet_tui.App):
                def __init__(self):
                    super().__init__()
                    self._cockpit = FakeCockpit()
                    self._applied_ids = set()
                    self.ascii_only = True

                def cockpit(self):
                    return self._cockpit

                def _set_status(self, text):
                    pass

            app = HostApp()
            screen = fleet_tui.ChatScreen(
                {"id": "c1", "project": "p4lang", "title": "p4"},
                agent_fade_seconds=30.0,
            )
            async with app.run_test() as pilot:
                await app.push_screen(screen)
                await pilot.pause()
                self.assertIn("t_old writing", screen._tasks_line_text)

                # Trigger one live poll while the turn is still working.
                await screen._poll_once()
                await pilot.pause()
                self.assertIn("t_old done", screen._tasks_line_text)
                self.assertNotIn("t_old writing", screen._tasks_line_text)
                self.assertIn("t_vivo writing", screen._tasks_line_text)
                self.assertIn("t_pin waiting for vivobook (offline)",
                              screen._tasks_line_text)
                self.assertTrue(any(a.get("machine") == "vivobook"
                                    for a in screen._agents))

        asyncio.run(run())


class TestFleetSubmitReportAndMachine(unittest.TestCase):
    def test_fleet_submit_accepts_report_without_paths_and_machine_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "t"], check=True)
            Path(repo, "README").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", repo, "add", "README"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "init"], check=True)

            vibe_home = os.path.join(tmp, "vibe")
            os.makedirs(vibe_home)
            helper = cockpit_server.install_fleet_submit(vibe_home)

            projects_path = os.path.join(tmp, "projects.json")
            Path(projects_path).write_text(json.dumps({
                "projects": [{"name": "demo", "repo": repo}]
            }), encoding="utf-8")
            token_path = os.path.join(tmp, "submit.token")
            Path(token_path).write_text("tok\n", encoding="utf-8")
            os.chmod(token_path, 0o600)
            spool_path = os.path.join(tmp, "submit.spool")

            received = []
            from http.server import BaseHTTPRequestHandler, HTTPServer
            import threading

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    received.append(body)
                    out = json.dumps({"id": "t_rep99"}).encode("utf-8")
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            srv = HTTPServer(("127.0.0.1", 0), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                env = dict(os.environ)
                env.update({
                    "FLEET_QUEUE_URL": "http://127.0.0.1:%d" % srv.server_port,
                    "FLEET_QUEUE_SUBMIT_TOKEN_FILE": token_path,
                    "FLEET_COCKPIT_PROJECTS": projects_path,
                    "FLEET_COCKPIT_SPOOL": spool_path,
                    "FLEET_COCKPIT_SESSION": "sess_1",
                    "FLEET_COCKPIT_CONVERSATION": "conv_42",
                })
                proc = subprocess.run(
                    [helper, "--repo", "demo", "--task-file", "-",
                     "--report", "--machine", "vivobook", "--title", "Check PR"],
                    input="inspect branch", text=True, capture_output=True, env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "t_rep99")
                self.assertEqual(received[-1]["mode"], "report")
                self.assertEqual(received[-1]["require_machine"], "vivobook")
                self.assertEqual(received[-1]["source_conversation"], "conv_42")
                self.assertEqual(received[-1]["paths"], "")

                spool_rec = json.loads(Path(spool_path).read_text(encoding="utf-8").strip())
                self.assertEqual(spool_rec["conversation"], "conv_42")
                self.assertEqual(spool_rec["task_id"], "t_rep99")

                # Normal code task without --paths is still refused.
                proc2 = subprocess.run(
                    [helper, "--repo", "demo", "--task-file", "-"],
                    input="edit something", text=True, capture_output=True, env=env,
                )
                self.assertNotEqual(proc2.returncode, 0)
            finally:
                srv.shutdown()
                srv.server_close()


class TestRunnerReportModeEndToEnd(unittest.TestCase):
    def _init_repo(self, path):
        os.makedirs(path)
        subprocess.run(["git", "-C", path, "init", "-q"], check=True)
        subprocess.run(["git", "-C", path, "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", path, "config", "user.name", "t"], check=True)
        Path(path, "README").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", path, "add", "README"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-q", "-m", "init"], check=True)
        return subprocess.check_output(
            ["git", "-C", path, "rev-parse", "HEAD"], text=True
        ).strip()

    def _run_report_worker(self, tmp, adapter_body, acceptance=""):
        repo = os.path.join(tmp, "repo")
        sha = self._init_repo(repo)
        adapter = os.path.join(tmp, "adapter.sh")
        Path(adapter).write_text(adapter_body, encoding="utf-8")
        os.chmod(adapter, 0o755)
        store = QueueStore(os.path.join(tmp, "queue.db"))
        tid = store.submit("demo", sha, "investigate", acceptance=acceptance,
                           mode="report", require_machine="vivobook")
        lease = store.lease_work("vivobook", ["stub"])
        self.assertIsNotNone(lease)

        posted = []

        class LocalRunner(runner_mod.Runner):
            # Every report ends here, the finished result included: it goes
            # through _deliver_attempt_report, which posts rather than calls
            # report(), so the queue is stubbed at post().
            def post(self, path, payload):
                posted.append((path, payload))
                if path.endswith("/result"):
                    import base64
                    patch = base64.b64decode(payload["patch_b64"])
                    store.complete_work(
                        lease["attempt_id"], "vivobook", payload["exit_code"],
                        patch=patch, tree_id=payload["tree_id"],
                        refused=payload.get("refused"),
                        cancel_confirmed=payload.get("cancel_confirmed", False),
                        dropped_files=payload.get("dropped_files"),
                        report=payload.get("report"),
                    )
                return 200, {"cancel": False}

            def _heartbeat_loop(self, proc, attempt_id, state):
                return

        home = os.path.join(tmp, "runner-home")
        os.makedirs(home)
        from types import SimpleNamespace
        args = SimpleNamespace(
            queue="http://127.0.0.1:1",
            token="t",
            providers=["stub"],
            adapters={"stub": Path(adapter)},
            reviews={},
            home=home,
            heartbeat=30.0,
            idle=1.0,
            projects={"demo": repo},
            acceptance_prefix="",
        )
        r = LocalRunner(args)
        rc = r.handle(lease)
        self.assertEqual(rc, 0)
        return store.get_task(tid)

    def test_runner_report_succeeds_as_done_with_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = self._run_report_worker(
                tmp,
                "#!/usr/bin/env bash\necho 'Snapshot: 16 cores, clean build.'\nexit 0\n",
                acceptance='test -z "$(git status --porcelain)"',
            )
            self.assertEqual(doc["status"], "done")
            self.assertIn("Snapshot: 16 cores, clean build.", doc["report"])

    def test_runner_report_rejects_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = self._run_report_worker(
                tmp,
                "#!/usr/bin/env bash\necho 'fatal: build failed' >&2\nexit 2\n",
            )
            self.assertEqual(doc["status"], "rejected")
            self.assertIn("build failed", doc["last_feedback"])

    def test_runner_report_rejects_on_acceptance_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = self._run_report_worker(
                tmp,
                "#!/usr/bin/env bash\necho 'looks fine'\nexit 0\n",
                acceptance="exit 1",
            )
            self.assertEqual(doc["status"], "rejected")
            self.assertIn("acceptance failed", doc["last_feedback"])


if __name__ == "__main__":
    unittest.main()
