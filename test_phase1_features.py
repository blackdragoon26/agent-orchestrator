"""Unit tests for Phase 1 features (items 1-5):
1. Activation restarts every fleet service running our code and verifies version.
2. Boss chat is unpinned from other projects and only shows in agent-orchestrator.
3. Real short names everywhere instead of weird IDs, with (redo)/(review), dedup
   numbering, and name-based task lookup.
4. Real live chat activity (plain words, target machine over ssh, since-when) and
   background-build guidance.
5. Plain-words chat reply rule (<= 8 short lines, no file links or function names).
"""

import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import cockpit_server
import fleet_cockpit_admin as admin
import fleet_cockpit_agy as agy
import fleet_cockpit_chat as chat
import fleet_cockpit_claude as claude
try:
    import fleet_tui
except ImportError:  # pragma: no cover - CI without textual/rich
    fleet_tui = None
import fleet_tui_model as model
import queue_notify
from fleet_cockpit_store import CockpitStore
from queue_store import QueueStore, UnknownTask


SHA = "a" * 40
PREV = "b" * 40


class Item1ActivationServicesAndVersionTest(unittest.TestCase):
    def test_companion_services_are_allowed_and_restarted_in_activation(self):
        self.assertIn("fleet-notify", admin.SERVICES)
        self.assertIn("fleet-report", admin.SERVICES)
        steps = admin.activation_steps(SHA, "/home/op", "oracle-worker-1")
        whats = [s.what for s in steps]
        self.assertTrue(any("companion fleet services" in w for w in whats), whats)
        verify_steps = [s for s in steps if "verify fleet services run" in s.what]
        self.assertEqual(len(verify_steps), len(admin.ACTIVATION_HOSTS))
        wait_step = next(s for s in steps if s.deferred.get("do") == "wait_active")
        self.assertEqual(wait_step.deferred.get("sha"), SHA)
        self.assertEqual(wait_step.deferred.get("tree"), "/home/op/fleet-run")

    def test_verify_service_version_rejects_stale_process_and_wrong_sha(self):
        script = admin.deferred_script([{"do": "wait_active", "service": "fleet-cockpit"}])
        ns = {}
        exec(compile(script, "<deferred>", "exec"), ns)
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "fleet-run"
            (tree / ".git").mkdir(parents=True)
            head_file = tree / ".git" / "HEAD"
            head_file.write_text(SHA + "\n")
            mono_now_usec = int(time.clock_gettime(time.CLOCK_MONOTONIC) * 1_000_000)

            def fake_run(argv, timeout=120):
                if "--git-path" in argv:
                    return 0, ".git/HEAD\n"
                return 0, SHA + "\n"

            ns["run"] = fake_run

            class _Proc:
                def __init__(self, stdout):
                    self.returncode = 0
                    self.stdout = stdout
                    self.stderr = ""

            # Fresh process started right now (after swap) -> passes
            ns["systemctl"] = lambda *args: _Proc(
                f"ActiveState=active\nMainPID=4242\n"
                f"ExecMainStartTimestampMonotonic={mono_now_usec}\n"
            )
            ns["verify_service_version"]("fleet-cockpit", SHA, str(tree))

            # Stale process started 60s before swap -> raises SystemExit
            ns["systemctl"] = lambda *args: _Proc(
                f"ActiveState=active\nMainPID=1358\n"
                f"ExecMainStartTimestampMonotonic={max(1, mono_now_usec - 60_000_000)}\n"
            )
            with self.assertRaises(SystemExit) as ctx:
                ns["verify_service_version"]("fleet-cockpit", SHA, str(tree))
            self.assertIn("started before swap", str(ctx.exception))

            # Wrong commit checked out -> raises SystemExit
            ns["run"] = lambda argv, timeout=120: (
                (0, ".git/HEAD\n") if "--git-path" in argv else (0, PREV + "\n")
            )
            with self.assertRaises(SystemExit) as ctx2:
                ns["verify_service_version"]("fleet-cockpit", SHA, str(tree))
            self.assertIn("expected", str(ctx2.exception))


class Item2UnpinnedBossTest(unittest.TestCase):
    def test_boss_only_shows_inside_agent_orchestrator(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CockpitStore(Path(tmp) / "home")
            store.add_project("bpfilter", str(Path(tmp) / "bp"), None, "local")
            store.add_project("agent-orchestrator", str(Path(tmp) / "ao"), None, "local")
            boss = store.ensure_boss_conversation()
            self.assertIsNotNone(boss)
            self.assertEqual(boss["project"], "agent-orchestrator")
            bp_chat = store.create_conversation("bpfilter", "sid-bp", title="bpfilter work")

            bp_list = store.list_conversations("bpfilter")
            self.assertEqual([c["id"] for c in bp_list], [bp_chat["id"]])

            ao_list = store.list_conversations("agent-orchestrator")
            self.assertEqual([c["id"] for c in ao_list], [boss["id"]])

    def test_existing_used_boss_migrates_and_clears_provider_for_clean_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CockpitStore(Path(tmp) / "home")
            store.add_project("bpfilter", str(Path(tmp) / "bp"), None, "local")
            boss = store.create_conversation(
                "bpfilter", "sid-old", pinned=True, title="boss",
                model="gemini-3-pro", provider="antigravity",
            )
            store.append_message(boss["id"], "user", "hi")
            store.add_project("agent-orchestrator", str(Path(tmp) / "ao"), None, "local")
            store.ensure_boss_conversation()
            moved = store.get_conversation(boss["id"])
            self.assertEqual(moved["project"], "agent-orchestrator")
            self.assertEqual(moved["model"], "")
            self.assertNotEqual(moved["session_id"], "sid-old")


class Item3RealNamesEverywhereTest(unittest.TestCase):
    def test_auto_name_dedupe_and_name_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(str(Path(tmp) / "queue.db"), require_known_project=False)
            t1 = store.submit("bpfilter", SHA, "Fix number parsing in lexer.l\nMore details.")
            self.assertEqual(store.get_task(t1)["short_name"],
                             "bpfilter: Fix number parsing in lexer.l")

            t2 = store.submit("bpfilter", SHA, "something",
                              short_name="bpfilter: fix number parsing")
            t3 = store.submit("bpfilter", SHA, "something else",
                              short_name="bpfilter: fix number parsing")
            self.assertEqual(store.get_task(t2)["short_name"],
                             "bpfilter: fix number parsing")
            self.assertEqual(store.get_task(t3)["short_name"],
                             "bpfilter: fix number parsing (2)")

            # Lookup by exact name, case-insensitive, and with (redo)/(review) suffix
            self.assertEqual(store.get_task("bpfilter: fix number parsing")["id"], t2)
            self.assertEqual(store.get_task("BPFILTER: FIX NUMBER PARSING (review)")["id"], t2)
            self.assertEqual(store.get_task("bpfilter: fix number parsing (2) (redo)")["id"], t3)
            # Unique substring lookup works for reads...
            self.assertEqual(store.get_task("lexer.l")["id"], t1)
            # ...but writes refuse partial substrings so cancel never hits the wrong task!
            with self.assertRaises(UnknownTask):
                store.cancel("lexer.l")
            store.cancel("bpfilter: fix number parsing")
            self.assertEqual(store.get_task(t2)["status"], "cancelled")
            # Auto-derived names strip secrets and URLs but preserve words like task_queue
            t4 = store.submit("bpfilter", SHA,
                              "Fix task_queue Bearer secret123 https://secret.example/tok sk-abc1234567890")
            name4 = store.get_task(t4)["short_name"]
            self.assertIn("task_queue", name4)
            self.assertNotIn("secret123", name4)
            self.assertNotIn("secret.example", name4)
            self.assertNotIn("sk-abc1234567890", name4)
            # Unknown raises UnknownTask
            with self.assertRaises(UnknownTask):
                store.get_task("nonexistent task name")

    def test_phone_alert_uses_short_name(self):
        body, _headers = queue_notify.build_notification(
            "t_abcdef123456", "bpfilter", "ready",
            short_name="bpfilter: fix number parsing",
        )
        text = body.decode("utf-8")
        self.assertIn("bpfilter: fix number parsing", text)
        self.assertIn("ready", text)
        self.assertNotIn("t_abcdef123456", text)

    def test_redo_and_review_keep_name_in_agents_and_task_list(self):
        task = {
            "id": "t_abcdef123456",
            "project": "bpfilter",
            "status": "reviewing",
            "revisions": 1,
            "short_name": "bpfilter: fix number parsing",
            "attempts": [
                {"id": "w1", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "done", "started": 1.0, "ended": 2.0},
                {"id": "r1", "kind": "review", "runner": "oracle-main",
                 "provider": "claude", "status": "done", "started": 2.0, "ended": 3.0},
                {"id": "w2", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "done", "started": 3.0, "ended": 4.0},
                {"id": "r2", "kind": "review", "runner": "oracle-main",
                 "provider": "claude", "status": "running", "started": 4.0},
            ],
        }
        entries = cockpit_server._task_agent_entries(task)
        names = [e["short_name"] for e in entries]
        self.assertEqual(names, [
            "bpfilter: fix number parsing",
            "bpfilter: fix number parsing (review)",
            "bpfilter: fix number parsing (redo)",
            "bpfilter: fix number parsing (review 2)",
        ])
        # Task list display name
        self.assertEqual(model.task_display_name(task),
                         "bpfilter: fix number parsing (review)")
        if fleet_tui is not None:
            chip = object.__new__(fleet_tui.TaskChip)
            chip.summary = {
                "id": "t_abcdef123456", "number": 1, "status": "reviewing",
                "revisions": 1, "short_name": "bpfilter: fix number parsing",
                "reviewer_runner": "oracle-main", "age_s": 5.0,
            }
            chip.ascii_only = True
            line = chip._render_line(100, 1, 40, 10, 12)
            self.assertIn("bpfilter: fix number parsing (review)", line)
            self.assertNotIn("t_abcdef123456", line)

    def test_admin_accepts_human_task_name_and_blocks_traversal(self):
        self.assertTrue(admin._valid_task_ref("bpfilter: fix number parsing"))
        self.assertTrue(admin._valid_task_ref("bpfilter: fix number parsing (2)"))
        self.assertTrue(admin._valid_task_ref("bpfilter: fix café? [v2]!"))
        self.assertFalse(admin._valid_task_ref("../etc/passwd"))
        self.assertFalse(admin._valid_task_ref("a;id"))
        self.assertFalse(admin._valid_task_ref("a/b"))
        # _matches_exact_task_ref rejects partial substrings for apply
        detail = {"id": "t_abcdef123456", "short_name": "bpfilter: fix number parsing"}
        self.assertTrue(admin._matches_exact_task_ref("t_abcdef123456", detail))
        self.assertTrue(admin._matches_exact_task_ref("bpfilter: fix number parsing", detail))
        self.assertTrue(admin._matches_exact_task_ref("bpfilter: fix number parsing (review)", detail))
        self.assertFalse(admin._matches_exact_task_ref("number", detail))

    def test_http_client_fetches_task_by_human_name(self):
        import hashlib
        import threading
        import queue_client
        import queue_server

        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(str(Path(tmp) / "queue.db"), require_known_project=False)
            tid = store.submit("bpfilter", SHA, "fix parser",
                               short_name="bpfilter: fix number parsing")
            tok = "act-tok-1234567890"
            tok_file = Path(tmp) / "act.token"
            tok_file.write_text(tok + "\n", encoding="utf-8")
            tok_file.chmod(0o600)
            entries = [(hashlib.sha256(tok.encode("utf-8")).hexdigest(), "actions", None)]
            srv = queue_server.QueueHTTPServer(
                ("127.0.0.1", 0), queue_server.Handler,
                store, entries, 120, 10.0, 30.0,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                cli = queue_client.QueueClient(f"http://127.0.0.1:{port}", str(tok_file))
                got = cli.status("bpfilter: fix number parsing")
                self.assertEqual(got["id"], tid)
                self.assertEqual(got["short_name"], "bpfilter: fix number parsing")
            finally:
                srv.shutdown()
                srv.server_close()


class Item4LiveActivityTest(unittest.TestCase):
    def test_ssh_build_detects_machine_plain_words_and_since(self):
        now = [1700000000.0]
        board = chat.TurnBoard(clock=lambda: now[0], machine="worker1")
        board.start("c1", role="chat", provider="antigravity",
                    model="gemini-3-pro", short_name="p4lang: build p4c")
        now[0] += 30.0
        board.note_step("c1", 25, entry={
            "type": "effect",
            "tool": "run_command",
            "command": "ssh vivobook 'cd ~/p4c/build && cmake --build . -j4'",
        })
        view = board.view("c1")
        self.assertEqual(view["activity"], "building p4c")
        self.assertEqual(view["machine"], "vivobook")
        self.assertEqual(view["activity_since"], 1700000030.0)

        line = model.thinking_line(view, now=1700000090.0, index=0, ascii_only=True)
        self.assertIn("building p4c on vivobook", line)
        self.assertIn("since ", line)
        self.assertIn("1m", line)

        agents = board.agents("c1")
        self.assertEqual(agents[0]["machine"], "vivobook")
        self.assertEqual(agents[0]["short_name"], "p4lang: build p4c")

        # ssh flags (-t) and make test wording, plus non-ssh grep ssh
        plain, mach = chat.describe_activity_plain(
            {"type": "effect", "tool": "bash", "command": "ssh -t vivobook 'make test'"},
            default_machine="worker1",
        )
        self.assertEqual((plain, mach), ("running tests", "vivobook"))
        plain2, mach2 = chat.describe_activity_plain(
            {"type": "effect", "tool": "bash", "command": "grep ssh foo.py"},
            default_machine="worker1",
        )
        self.assertEqual((plain2, mach2), ("searching files", "worker1"))

    def test_agy_and_claude_stream_readers_emit_tool_details(self):
        got_agy = []
        agy_stream = io.StringIO(
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "step_type": "run_command",
                    "tool_call": {"name": "run_command", "command": "ssh vivobook 'ninja -C build p4c'"},
                },
            }) + "\n"
        )
        reader = agy._AgyStreamReader(agy_stream, on_step=lambda s, e: got_agy.append((s, e)))
        reader.run()
        self.assertEqual(len(got_agy), 1)
        self.assertIn("ninja", got_agy[0][1].get("command", ""))

        got_claude = []
        claude_stream = io.StringIO(
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Read",
                         "input": {"file_path": "/repo/matcher.c"}},
                    ]
                },
            }) + "\n"
        )
        creader = claude._ClaudeStreamReader(
            claude_stream, on_step=lambda s, e: got_claude.append((s, e)))
        creader.run()
        self.assertEqual(len(got_claude), 1)
        self.assertEqual(got_claude[0][1].get("tool"), "Read")
        self.assertEqual(got_claude[0][1].get("path"), "/repo/matcher.c")


class Item5PlainWordsPreamblesTest(unittest.TestCase):
    def test_all_preambles_include_plain_words_and_background_rules_within_caps(self):
        coding = cockpit_server.build_preamble("bpfilter", "")
        boss = cockpit_server.build_preamble("agent-orchestrator", "", is_boss=True)
        plan = cockpit_server.build_plan_preamble("bpfilter", "")
        self.assertLessEqual(len(coding.splitlines()), 15)
        self.assertLessEqual(len(boss.splitlines()), 15)
        self.assertLessEqual(len(plan.splitlines()), 10)
        for text in (coding, boss, plan, claude.READ_ONLY_PREAMBLE):
            self.assertIn("8 short lines", text)
            self.assertIn("plain words", text)
        for text in (coding, boss):
            self.assertIn("background", text)


if __name__ == "__main__":
    unittest.main()
