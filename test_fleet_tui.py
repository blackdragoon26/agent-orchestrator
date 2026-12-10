import asyncio
import unittest
from unittest import mock

import fleet_tui


def _sample_snapshot(now=2000.0):
    runners = [
        {
            "runner": "vivobook",
            "arch": "amd64",
            "online": True,
            "paused": False,
            "providers": ["antigravity"],
            "roles": ["work", "review"],
            "health": {"ok": True},
            "task_id": "t-rev",
            "attempt_id": "review_111111111111",
            "projects": {"agent-orchestrator": ["work", "review"], "Myprod": ["work", "review"]},
        },
        {
            "runner": "worker1",
            "arch": "arm64",
            "online": True,
            "paused": False,
            "providers": ["vibe"],
            "roles": ["work", "review"],
            "health": {"ok": True},
            "task_id": "t-write",
            "attempt_id": "worker_222222222222",
            "projects": {"agent-orchestrator": ["work", "review"], "fleet-src": ["work", "review"]},
        },
        {
            "runner": "mac",
            "arch": "arm64",
            "online": False,
            "paused": False,
            "providers": ["claude"],
            "roles": ["review"],
            "health": {"ok": False},
            "task_id": None,
            "attempt_id": None,
            "projects": {"sandbox": ["review"]},
        },
    ]
    tasks = [
        {
            "id": "t-write",
            "project": "agent-orchestrator",
            "status": "running",
            "task": "Implement multi-slot runner pool",
            "paths": "runner.py",
            "acceptance": "python3 -m unittest test_runner",
            "revisions": 0,
            "last_feedback": "",
            "attempts": [
                {
                    "id": "worker_222222222222",
                    "kind": "worker",
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "launching",
                    "started": now - 40.0,
                    "ended": None,
                    "verdict": None,
                }
            ],
        },
        {
            "id": "t-rev",
            "project": "agent-orchestrator",
            "status": "reviewing",
            "task": "Harden preflight memory check",
            "paths": "preflight.py",
            "acceptance": "python3 -m unittest test_preflight",
            "revisions": 0,
            "last_feedback": "",
            "attempts": [
                {
                    "id": "worker_aaaaaaaaaaaa",
                    "kind": "worker",
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "done",
                    "started": now - 160.0,
                    "ended": now - 70.0,
                    "verdict": None,
                },
                {
                    "id": "review_111111111111",
                    "kind": "review",
                    "runner": "vivobook",
                    "provider": "antigravity",
                    "status": "launching",
                    "started": now - 60.0,
                    "ended": None,
                    "verdict": None,
                },
            ],
        },
        {
            "id": "t-ready",
            "project": "fleet-src",
            "status": "ready",
            "task": "Add cost guard counters to agent.py",
            "paths": "agent.py",
            "acceptance": "python3 -m unittest test_agent_cost_guard",
            "revisions": 0,
            "last_feedback": "",
            "attempts": [
                {
                    "id": "worker_bbbbbbbbbbbb",
                    "kind": "worker",
                    "runner": "vivobook",
                    "provider": "antigravity",
                    "status": "done",
                    "started": now - 300.0,
                    "ended": now - 200.0,
                    "verdict": None,
                },
                {
                    "id": "review_cccccccccccc",
                    "kind": "review",
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "done",
                    "started": now - 190.0,
                    "ended": now - 140.0,
                    "verdict": {"verdict": "pass", "reason": "verified clean"},
                },
            ],
        },
    ]
    projects = [{"name": "agent-orchestrator"}, {"name": "fleet-src"}, {"name": "Myprod"}]
    return tasks, runners, projects


class _FakeClient:
    def __init__(self, now=2000.0):
        self._tasks, self._runners, self._projects = _sample_snapshot(now)

    def status(self):
        return list(self._tasks)

    def list_runners(self):
        return list(self._runners)

    def list_projects(self):
        return list(self._projects)


class TestFleetTuiPilot(unittest.TestCase):
    def test_pilot_clicks_tabs_agents_arrows_tasks_and_keys(self):
        async def _run():
            applied = []
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                ascii_only=False,
                apply_fn=lambda tid: (applied.append(tid) or (0, f"applied {tid}")),
                log_reader=lambda tid, aid=None: [f"log line 1 for {tid}", f"log line 2 for {tid}"],
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)

                # 1. Click a project tab -> switches active project and filters tasks
                tab_ao = app.query_one("#tab-agent-orchestrator")
                await pilot.click(tab_ao)
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, "agent-orchestrator")
                # t-ready (fleet-src) should not be shown on agent-orchestrator tab
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertGreaterEqual(len(app.query("#task-t-rev")), 1)

                # Switch back to "all" tab via click
                await pilot.click(app.query_one("#tab-all"))
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, "all")
                self.assertGreaterEqual(len(app.query("#task-t-ready")), 1)

                # 2. Click an agent box -> opens side detail panel with agent/task details
                agent_node = app.query_one("#agent-vivobook-antigravity")
                await pilot.click(agent_node)
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-rev", detail)
                self.assertIn("Harden preflight memory check", detail)
                self.assertIn("log line 1 for t-rev", detail)

                # 3. Click an arrow widget -> opens side detail panel for that edge's task
                arrow_widget = app.query_one("#arrow-t-write")
                await pilot.click(arrow_widget)
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-write", detail)
                self.assertIn("Implement multi-slot runner pool", detail)

                # 4. Click a task chip -> opens side detail panel with verdict + timing
                task_chip = app.query_one("#task-t-ready")
                await pilot.click(task_chip)
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-ready", detail)
                self.assertIn("pass", detail.lower())
                self.assertIn("verified clean", detail)

                # 5. A single 'a' on a ready task only ARMS the apply: apply_fn
                #    must not be called yet and the status bar shows the hint.
                await pilot.press("a")
                await pilot.pause(0.05)
                self.assertEqual(applied, [])
                self.assertIsNotNone(app._armed_apply)
                self.assertEqual(app._armed_apply[0], "t-ready")
                self.assertIn("press a again to apply t-ready", app._status_text)

                # 6. A second 'a' on the same armed task performs the apply
                #    exactly once (off the event loop) and reports the result.
                await pilot.press("a")
                await pilot.pause(0.1)
                self.assertEqual(applied, ["t-ready"])
                self.assertIn("rc=0", app._status_text)
                self.assertIn("rc=0", app.detail_text())

                # 7. After a successful apply the arming is cleared, so another
                #    'a' must not apply again.
                await pilot.press("a")
                await pilot.pause(0.1)
                self.assertEqual(applied, ["t-ready"])

                # 8. Press 'p' to cycle project tab and 'f' to cycle state filter
                before_proj = app.active_project
                await pilot.press("p")
                await pilot.pause(0.05)
                self.assertNotEqual(app.active_project, before_proj)

                before_filter = app.state_filter
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertNotEqual(app.state_filter, before_filter)

                # 9. Mouse scroll inside scrollable containers works without error
                await pilot.click(app.query_one("#tab-all"))
                await pilot.pause(0.05)
                detail_scroll = app.query_one("#detail-scroll")
                await pilot.mouse_down(detail_scroll)
                await pilot.mouse_up(detail_scroll)
                # Scroll down event on task list and detail log
                detail_scroll.scroll_down(animate=False)

                # 10. Press 'q' to quit cleanly
                await pilot.press("q")
                await pilot.pause(0.05)

        asyncio.run(_run())

    def test_keyboard_enter_on_focused_task_opens_detail_panel(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                ascii_only=True,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                chip = app.query_one("#task-t-rev")
                chip.focus()
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertIn("t-rev", app.detail_text())

        asyncio.run(_run())


class TestFleetTuiHardening(unittest.TestCase):
    def test_clean_helper_strips_terminal_control_characters(self):
        self.assertEqual(fleet_tui._clean(None), "")
        self.assertEqual(fleet_tui._clean("plain text 123"), "plain text 123")
        self.assertEqual(fleet_tui._clean(123), "123")
        self.assertEqual(fleet_tui._clean("a\x1bb\x07c\x08d\x7f"), "abcd")
        self.assertEqual(fleet_tui._clean("\x1b]52;c;ZXZpbA==\x07"), "]52;c;ZXZpbA==")
        self.assertEqual(fleet_tui._clean("\x1b[2J"), "[2J")
        self.assertEqual(fleet_tui._clean("\x1b]0;window title\x07"), "]0;window title")

    def test_control_characters_never_reach_the_screen(self):
        async def _run():
            osc = "\x1b]52;c;ZXZpbA==\x07"
            csi = "\x1b[2J"
            tasks, runners, projects = _sample_snapshot(2000.0)
            for task in tasks:
                if task.get("id") == "t-ready":
                    task["task"] = "Guard %s counters %s ok" % (osc, csi)
                    task["last_feedback"] = "fb %s tail" % osc
                    for attempt in task.get("attempts") or []:
                        verdict = attempt.get("verdict")
                        if isinstance(verdict, dict):
                            verdict["reason"] = "verified %s and %s clean" % (osc, csi)
            tasks.append(
                {
                    "id": "t-evil%s" % osc,
                    "project": "fleet-src",
                    "status": "running",
                    "task": "evil %s task" % csi,
                    "paths": "x.py",
                    "acceptance": "",
                    "revisions": 0,
                    "last_feedback": "",
                    "attempts": [
                        {
                            "id": "worker_evil",
                            "kind": "worker",
                            "runner": "worker1",
                            "provider": "vibe",
                            "status": "launching",
                            "started": 1999.0,
                            "ended": None,
                            "verdict": None,
                        }
                    ],
                }
            )
            client = _FakeClient()
            client._tasks = tasks
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                ascii_only=False,
                apply_fn=lambda tid: (0, "ok"),
                log_reader=lambda tid, aid=None: [
                    "live %s log line" % osc,
                    "plain log line",
                ],
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # Open the poisoned task's detail panel.
                await pilot.click(app.query_one("#task-t-ready"))
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertNotIn("\x1b", detail)
                self.assertNotIn("\x07", detail)
                # The clean text around the payload is still shown.
                self.assertIn("Guard ]52;c;ZXZpbA== counters [2J ok", detail)
                self.assertIn("verified ]52;c;ZXZpbA== and [2J clean", detail)
                self.assertIn("fb ]52;c;ZXZpbA== tail", detail)
                self.assertIn("live ]52;c;ZXZpbA== log line", detail)
                self.assertIn("plain log line", detail)
                # No rendered widget (chips, arrows, machine headers, tabs,
                # status bar, detail panel) may contain a control character.
                for widget in app.query(fleet_tui.Static):
                    renderable = getattr(widget, "renderable", None)
                    plain = getattr(renderable, "plain", renderable)
                    if plain is None:
                        continue
                    self.assertNotIn("\x1b", str(plain))
                    self.assertNotIn("\x07", str(plain))
                self.assertNotIn("\x1b", app._status_text)
                self.assertNotIn("\x1b", app.detail_text())

        asyncio.run(_run())

    def test_app_refresh_stays_callable_and_interval_is_stored(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(), refresh=3.5, clock=lambda: 2000.0
            )
            self.assertTrue(callable(app.refresh))
            self.assertEqual(app.refresh_interval, 3.5)

            zero = fleet_tui.FleetTuiApp(
                client=_FakeClient(), refresh=0, clock=lambda: 2000.0
            )
            self.assertTrue(callable(zero.refresh))
            self.assertEqual(zero.refresh_interval, 2.0)

            nan = fleet_tui.FleetTuiApp(
                client=_FakeClient(), refresh=float("nan"), clock=lambda: 2000.0
            )
            self.assertTrue(callable(nan.refresh))
            self.assertEqual(nan.refresh_interval, 2.0)

            bad = fleet_tui.FleetTuiApp(
                client=_FakeClient(), refresh="nope", clock=lambda: 2000.0
            )
            self.assertTrue(callable(bad.refresh))
            self.assertEqual(bad.refresh_interval, 2.0)

        asyncio.run(_run())

    def test_apply_runs_off_event_loop_and_never_twice(self):
        async def _run():
            import threading

            started = threading.Event()
            release = threading.Event()
            calls = []

            def blocking_apply(tid):
                calls.append(tid)
                started.set()
                release.wait(10.0)
                return (0, "applied %s" % tid)

            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                apply_fn=blocking_apply,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app.select_task("t-ready")
                await pilot.pause(0.05)
                # First press: arms only, apply_fn is not called.
                await app.action_apply_ready()
                self.assertEqual(calls, [])
                self.assertEqual(app._armed_apply[0], "t-ready")
                # Second press: confirmed, runs in a worker thread.
                apply_task = asyncio.create_task(app.action_apply_ready())
                for _ in range(100):
                    if started.is_set():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(started.is_set())
                self.assertEqual(calls, ["t-ready"])
                self.assertTrue(app._apply_in_flight)
                # Extra press while the apply is in flight: no-op, no 2nd call.
                await app.action_apply_ready()
                self.assertEqual(calls, ["t-ready"])
                release.set()
                await asyncio.wait_for(apply_task, timeout=5.0)
                self.assertEqual(calls, ["t-ready"])
                self.assertFalse(app._apply_in_flight)
                self.assertIsNone(app._armed_apply)
                self.assertIn("rc=0", app._status_text)
                self.assertIn("applied t-ready", app._status_text)

        asyncio.run(_run())

    def test_apply_arm_expires_after_five_seconds(self):
        async def _run():
            now = [2000.0]
            applied = []
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                apply_fn=lambda tid: (applied.append(tid) or (0, "applied %s" % tid)),
                clock=lambda: now[0],
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.click(app.query_one("#task-t-ready"))
                await pilot.pause(0.05)
                await pilot.press("a")  # arm at t=2000
                await pilot.pause(0.05)
                self.assertEqual(applied, [])
                self.assertEqual(app._armed_apply[0], "t-ready")
                now[0] = 2006.0  # past the 5s arming window
                await pilot.press("a")  # expired: arms again, must NOT apply
                await pilot.pause(0.05)
                self.assertEqual(applied, [])
                self.assertEqual(app._armed_apply[0], "t-ready")
                await pilot.press("a")  # second press inside the window: applies
                await pilot.pause(0.1)
                self.assertEqual(applied, ["t-ready"])

        asyncio.run(_run())

    def test_apply_arm_cleared_when_selection_changes(self):
        async def _run():
            tasks, _runners, _projects = _sample_snapshot(2000.0)
            extra = dict(tasks[2])
            extra["id"] = "t-ready2"
            extra["task"] = "Second ready task"
            tasks.append(extra)
            client = _FakeClient()
            client._tasks = tasks
            applied = []
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                apply_fn=lambda tid: (applied.append(tid) or (0, "applied %s" % tid)),
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.click(app.query_one("#task-t-ready"))
                await pilot.pause(0.05)
                await pilot.press("a")  # arm t-ready
                await pilot.pause(0.05)
                self.assertEqual(applied, [])
                self.assertEqual(app._armed_apply[0], "t-ready")
                # Changing the selection clears the pending arm.
                await pilot.click(app.query_one("#task-t-ready2"))
                await pilot.pause(0.05)
                self.assertIsNone(app._armed_apply)
                await pilot.press("a")  # arms the new task, does not apply
                await pilot.pause(0.05)
                self.assertEqual(applied, [])
                await pilot.press("a")  # confirms the new task only
                await pilot.pause(0.1)
                self.assertEqual(applied, ["t-ready2"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
