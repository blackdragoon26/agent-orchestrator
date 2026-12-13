import asyncio
import importlib.util
import sys
import types
import unittest
from unittest import mock


def _module_missing(name):
    if name in sys.modules:
        return False
    try:
        return importlib.util.find_spec(name) is None
    except (ImportError, ValueError):
        return True


def _stub_module(name):
    """A module whose every attribute is a permissive stub class."""
    mod = types.ModuleType(name)
    mod.__path__ = []

    def __getattr__(attr, _mod=mod):
        cls = type(attr, (), {"__init__": lambda self, *args, **kwargs: None})
        setattr(_mod, attr, cls)
        return cls

    mod.__getattr__ = __getattr__
    return mod


def _install_stub_package(name, submodules):
    package = _stub_module(name)
    for sub in submodules:
        full = "%s.%s" % (name, sub)
        mod = _stub_module(full)
        sys.modules[full] = mod
        setattr(package, sub, mod)
    sys.modules[name] = package
    return package


# The dashboard widgets need textual (and rich); the pure rendering helpers
# exercised below do not.  When the real package is absent, register a
# stand-in module so this test module imports either way and a plain
# ``import textual`` still succeeds for the CLI-level tests in
# test_fleet_queue_cli / test_fleet_tui_cli.
if _module_missing("rich"):
    _install_stub_package("rich", ("text",))
HAVE_TEXTUAL = not _module_missing("textual")
if not HAVE_TEXTUAL:
    _install_stub_package(
        "textual",
        ("events", "app", "binding", "containers", "widgets", "geometry"),
    )

if HAVE_TEXTUAL:
    from textual.geometry import Offset
else:
    Offset = sys.modules["textual.geometry"].Offset

import fleet_tui
import fleet_tui_model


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


def _client_with(extra_tasks):
    client = _FakeClient()
    client._tasks = list(client._tasks) + list(extra_tasks)
    return client


def _escalated_task():
    return {
        "id": "t-esc",
        "project": "agent-orchestrator",
        "status": "escalated",
        "task": "needs the operator",
        "paths": "x.py",
        "acceptance": "",
        "revisions": 2,
        "last_feedback": "stuck",
        "attempts": [
            {
                "id": "worker_esc",
                "kind": "worker",
                "runner": "worker1",
                "provider": "vibe",
                "status": "done",
                "started": 1990.0,
                "ended": 1995.0,
                "verdict": None,
            }
        ],
    }


async def _mouse_pair(pilot, canvas, cx, cy):
    """mouse_down + mouse_up at an offset (Textual synthesizes the Click)."""
    await pilot.mouse_down(canvas, offset=Offset(cx, cy))
    await pilot.mouse_up(canvas, offset=Offset(cx, cy))


async def _synthetic_click(canvas, cx, cy):
    """Last resort: post a Click event straight to the canvas widget."""
    from textual import events as tui_events

    canvas.post_message(
        tui_events.Click(canvas, cx, cy, 0, 0, 1, False, False, False, cx, cy, None)
    )


async def _click_canvas_for(pilot, app, point, expect):
    """Click the graph canvas at a canvas-local cell until ``expect(app)`` holds.

    Tries the pilot click forms so the click lands on the exact cell no
    matter how the installed Textual version interprets offsets.
    """
    canvas = app.query_one("#graph")
    x, y = point
    w, h = canvas.canvas_size()
    for cx, cy in ((x, y), (x - w // 2, y - h // 2)):
        attempts = (
            lambda cx=cx, cy=cy: pilot.click(canvas, offset=Offset(cx, cy)),
            lambda cx=cx, cy=cy: pilot.click(canvas, x=cx, y=cy),
            lambda cx=cx, cy=cy: _mouse_pair(pilot, canvas, cx, cy),
            lambda cx=cx, cy=cy: _synthetic_click(canvas, cx, cy),
        )
        for attempt in attempts:
            try:
                await attempt()
            except Exception:
                # unsupported kwarg or out-of-range offset in this Textual
                # version: try the next click form
                continue
            await pilot.pause(0.05)
            if expect(app):
                return True
    return False


async def _cycle_filter_to_all(pilot, app):
    """The default filter is ``active``; cycle f -> recent -> all."""
    await pilot.press("f")
    await pilot.pause(0.05)
    await pilot.press("f")
    await pilot.pause(0.05)
    assert app.state_filter == "all", app.state_filter


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiPilot(unittest.TestCase):
    def test_pilot_clicks_tabs_boxes_arrows_tasks_and_keys(self):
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
                # t-ready (fleet-src, ready) is not shown on the agent-orchestrator tab
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertGreaterEqual(len(app.query("#task-t-rev")), 1)

                # Switch back to "all" tab via click
                await pilot.click(app.query_one("#tab-all"))
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, "all")
                # The default filter is "active", so a ready task is hidden
                # until the filter is cycled to "all".
                await _cycle_filter_to_all(pilot, app)
                self.assertGreaterEqual(len(app.query("#task-t-ready")), 1)

                # 2. Click a machine box (the box border itself, not a child)
                #    -> opens the side detail panel with the runner's active task
                canvas = app.query_one("#graph")
                point = canvas.box_point("vivobook")
                self.assertIsNotNone(point)
                ok = await _click_canvas_for(
                    pilot, app, point,
                    lambda a: (a.selected or {}).get("kind") == "runner"
                    and (a.selected or {}).get("runner") == "vivobook",
                )
                self.assertTrue(ok, "clicking the vivobook box did not select the runner")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-rev", detail)
                self.assertIn("Harden preflight memory check", detail)
                self.assertIn("log line 1 for t-rev", detail)

                # 3. Click a drawn arrow -> opens the side detail panel for that edge's task
                point = canvas.arrow_point("t-write")
                self.assertIsNotNone(point)
                ok = await _click_canvas_for(
                    pilot, app, point,
                    lambda a: (a.selected or {}).get("kind") == "task"
                    and (a.selected or {}).get("task_id") == "t-write",
                )
                self.assertTrue(ok, "clicking the t-write arrow did not select the task")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-write", detail)
                self.assertIn("Implement multi-slot runner pool", detail)

                # 4. Click a task row -> opens side detail panel with verdict + timing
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


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiLayout(unittest.TestCase):
    """The redesigned screen: graph canvas hit-testing, task rows, filters."""

    def test_click_machine_box_selects_runner_and_fills_details(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                canvas = app.query_one("#graph")
                point = canvas.box_point("worker1")
                self.assertIsNotNone(point)
                ok = await _click_canvas_for(
                    pilot, app, point,
                    lambda a: (a.selected or {}).get("kind") == "runner"
                    and (a.selected or {}).get("runner") == "worker1",
                )
                self.assertTrue(ok, "click on the machine box border did not select the runner")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("worker1", detail)
                self.assertIn("arch", detail)
                self.assertIn("arm64", detail)
                self.assertIn("t-write", detail)

        asyncio.run(_run())

    def test_click_agent_line_selects_agent(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                canvas = app.query_one("#graph")
                point = canvas.agent_point("vivobook", "antigravity")
                self.assertIsNotNone(point)
                ok = await _click_canvas_for(
                    pilot, app, point,
                    lambda a: (a.selected or {}).get("kind") == "agent"
                    and (a.selected or {}).get("runner") == "vivobook"
                    and (a.selected or {}).get("provider") == "antigravity",
                )
                self.assertTrue(ok, "click on the agent line did not select the agent")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("vivobook:antigravity", detail)
                self.assertIn("t-rev", detail)

        asyncio.run(_run())

    def test_click_drawn_arrow_selects_its_task(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                log_reader=lambda tid, aid=None: ["tail of %s" % tid],
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                canvas = app.query_one("#graph")
                point = canvas.arrow_point("t-rev")
                self.assertIsNotNone(point, "no drawn arrow for t-rev")
                ok = await _click_canvas_for(
                    pilot, app, point,
                    lambda a: (a.selected or {}).get("kind") == "task"
                    and (a.selected or {}).get("task_id") == "t-rev",
                )
                self.assertTrue(ok, "click on the arrow line did not select its task")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-rev", detail)
                self.assertIn("Harden preflight memory check", detail)
                self.assertIn("tail of t-rev", detail)

        asyncio.run(_run())

    def test_click_task_row_selects_that_task(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await _cycle_filter_to_all(pilot, app)
                row = app.query_one("#task-t-ready")
                await pilot.click(row)
                await pilot.pause(0.05)
                self.assertEqual((app.selected or {}).get("kind"), "task")
                self.assertEqual((app.selected or {}).get("task_id"), "t-ready")
                self.assertIn("t-ready", app.detail_text())
                self.assertIn("verified clean", app.detail_text())

        asyncio.run(_run())

    def test_filter_key_cycles_active_recent_all_and_changes_visible_rows(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_client_with([_escalated_task()]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # Default filter is "active": escalated shows, ready does not.
                self.assertEqual(app.state_filter, "active")
                self.assertEqual(len(app.query("#task-t-esc")), 1)
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                header = app.query_one("#task-header")
                # Textual 8's Static has no ``renderable`` attribute: use the
                # public rendering API instead.
                header_render = header.render()
                header_text = getattr(header_render, "plain", str(header_render))
                self.assertIn("ACTIVE", header_text)

                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")

                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "all")
                # "all" shows the ready task too ...
                self.assertGreaterEqual(len(app.query("#task-t-ready")), 1)
                self.assertEqual(len(app.query("#task-t-esc")), 1)
                header = app.query_one("#task-header")
                header_render = header.render()
                header_text = getattr(header_render, "plain", str(header_render))
                self.assertIn("ALL", header_text)

                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "active")
                # ... and cycling back hides it again while escalated stays.
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertEqual(len(app.query("#task-t-esc")), 1)

        asyncio.run(_run())

    def test_long_task_id_renders_into_one_truncated_line(self):
        async def _run():
            long_id = "t-" + "x" * 200
            extra = {
                "id": long_id,
                "project": "fleet-src",
                "status": "running",
                "task": "very long task id",
                "paths": "x.py",
                "acceptance": "",
                "revisions": 0,
                "last_feedback": "",
                "attempts": [
                    {
                        "id": "worker_long",
                        "kind": "worker",
                        "runner": "worker1",
                        "provider": "vibe",
                        "status": "launching",
                        "started": 1990.0,
                        "ended": None,
                        "verdict": None,
                    }
                ],
            }
            app = fleet_tui.FleetTuiApp(
                client=_client_with([extra]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                row = app.query_one("#task-" + fleet_tui.sanitize_id(long_id))
                # Textual 8's Static has no ``renderable`` attribute: use the
                # public rendering API instead.
                row_render = row.render()
                plain = getattr(row_render, "plain", str(row_render))
                # exactly one line, never wider than the row, ellipsis at the end
                self.assertNotIn("\n", plain)
                self.assertEqual(len(plain.splitlines()), 1)
                width = app.task_row_width()
                self.assertLessEqual(len(plain), width)
                self.assertTrue(plain.endswith("…"), repr(plain[-8:]))

        asyncio.run(_run())

    def test_selection_survives_data_refresh(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                log_reader=lambda tid, aid=None: ["tail line for %s" % tid],
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.click(app.query_one("#task-t-rev"))
                await pilot.pause(0.05)
                self.assertIn("t-rev", app.detail_text())
                # run the refresh path (the 2 s timer does exactly this)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual((app.selected or {}).get("kind"), "task")
                self.assertEqual((app.selected or {}).get("task_id"), "t-rev")
                detail = app.detail_text()
                self.assertIn("t-rev", detail)
                self.assertIn("tail line for t-rev", detail)

        asyncio.run(_run())

    def test_task_list_stays_visible_and_clickable_at_80x24(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                # the bottom list must not be collapsed away at small sizes
                self.assertGreaterEqual(len(app.query(fleet_tui.TaskChip)), 1)
                self.assertGreaterEqual(app.task_row_width(), 20)
                row = app.query_one("#task-t-rev")
                await pilot.click(row)
                await pilot.pause(0.05)
                self.assertEqual((app.selected or {}).get("task_id"), "t-rev")
                self.assertIn("t-rev", app.detail_text())

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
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
                # ready tasks are hidden under the default "active" filter
                await _cycle_filter_to_all(pilot, app)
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
                # No rendered widget (graph canvas, tabs, task rows, header,
                # summary, footer, detail panel) may contain a control character.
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
                await _cycle_filter_to_all(pilot, app)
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
                await _cycle_filter_to_all(pilot, app)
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


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiPolish(unittest.TestCase):
    """The polished dashboard: deterministic filter cycle, refresh-safe
    interaction, one-line-per-field details, corridor-only arrows and
    ellipsis truncation for long ids."""

    def test_filter_key_cycles_deterministically_under_rapid_presses(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_client_with([_escalated_task()]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                self.assertEqual(app.state_filter, "active")
                labels = {"active": "ACTIVE", "recent": "RECENT", "all": "ALL"}
                # Pressed back to back (no waiting for a refresh): the cycle
                # active -> recent -> all -> active must be deterministic.
                expected = ["recent", "all", "active", "recent"]
                for want in expected:
                    await pilot.press("f")
                    await pilot.pause(0.05)
                    self.assertEqual(app.state_filter, want)
                    header = app.query_one("#task-header")
                    header_render = header.render()
                    header_text = getattr(header_render, "plain", str(header_render))
                    self.assertIn("%s (" % labels[want], header_text)

        asyncio.run(_run())

    def test_interaction_survives_a_refresh_tick(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                log_reader=lambda tid, aid=None: ["tail line for %s" % tid],
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.click(app.query_one("#task-t-rev"))
                await pilot.pause(0.05)
                self.assertEqual((app.selected or {}).get("kind"), "task")
                self.assertEqual((app.selected or {}).get("task_id"), "t-rev")
                self.assertIn("t-rev", app.detail_text())
                # Run one refresh exactly the way the interval timer does.
                app._on_refresh_timer()
                await pilot.pause(0.3)
                self.assertEqual((app.selected or {}).get("kind"), "task")
                self.assertEqual((app.selected or {}).get("task_id"), "t-rev")
                detail = app.detail_text()
                self.assertIn("t-rev", detail)
                self.assertIn("tail line for t-rev", detail)
                # A key press right after the refresh still advances the filter.
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")

        asyncio.run(_run())

    def test_details_panel_is_one_line_per_field_within_panel_width(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                log_reader=lambda tid, aid=None: ["log line for %s" % tid],
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app.select_task("t-rev")
                await pilot.pause(0.05)
                detail = app.detail_text()
                width = app.detail_panel_width()
                self.assertGreater(width, 0)
                for line in detail.splitlines():
                    self.assertLessEqual(len(line), width, repr(line))
                for label in ("project", "writer", "reviewer", "state", "age"):
                    self.assertIn(label, detail)
                # The key hints stay visible at the bottom of the panel.
                hints = app.query_one("#detail-hints")
                hints_render = hints.render()
                hints_text = getattr(hints_render, "plain", str(hints_render))
                self.assertIn("enter: logs", hints_text)
                self.assertIn("a: apply", hints_text)

        asyncio.run(_run())

    def test_arrow_geometry_stays_in_the_free_corridor(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                canvas = app.query_one("#graph")
                geometries = canvas.arrow_geometries()
                self.assertTrue(geometries, "no arrows were drawn")
                rects = list(canvas.box_rects().values())
                self.assertTrue(rects)

                def inside(x, y, rect):
                    bx, by, bw, bh = rect
                    return bx <= x < bx + bw and by <= y < by + bh

                for geometry in geometries:
                    cells = list(geometry["path"]) + [
                        geometry["start"],
                        geometry["end"],
                    ]
                    # No drawn cell may ever overlap a machine box.
                    for (x, y) in cells:
                        for rect in rects:
                            self.assertFalse(
                                inside(x, y, rect),
                                "arrow cell (%d,%d) overlaps box %r"
                                % (x, y, rect),
                            )
                    fr = geometry["from_rect"]
                    tr = geometry["to_rect"]
                    sx, _sy = geometry["start"]
                    ex, _ey = geometry["end"]
                    if tr is None:
                        # Queue stub: leaves the writer box to the right.
                        self.assertGreaterEqual(sx, fr[0] + fr[2])
                        continue
                    if fr[0] + fr[2] <= tr[0]:
                        # Writer left of reviewer: start/end x strictly
                        # between the two box rectangles.
                        self.assertGreaterEqual(sx, fr[0] + fr[2])
                        self.assertLessEqual(ex, tr[0] - 1)
                        self.assertLessEqual(sx, ex)
                    elif tr[0] + tr[2] <= fr[0]:
                        # Reviewer genuinely to the left of the writer.
                        self.assertLessEqual(sx, fr[0] - 1)
                        self.assertGreaterEqual(ex, tr[0] + tr[2])
                        self.assertGreaterEqual(sx, ex)

        asyncio.run(_run())

    def test_long_task_id_truncates_with_ellipsis_in_details_and_row(self):
        async def _run():
            long_id = "t-" + "x" * 200
            extra = {
                "id": long_id,
                "project": "fleet-src",
                "status": "running",
                "task": "very long task id",
                "paths": "x.py",
                "acceptance": "",
                "revisions": 0,
                "last_feedback": "",
                "attempts": [
                    {
                        "id": "worker_long",
                        "kind": "worker",
                        "runner": "worker1",
                        "provider": "vibe",
                        "status": "launching",
                        "started": 1990.0,
                        "ended": None,
                        "verdict": None,
                    }
                ],
            }
            app = fleet_tui.FleetTuiApp(
                client=_client_with([extra]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await app.select_task(long_id)
                await pilot.pause(0.05)
                # Details panel: the task id line is truncated with an ellipsis.
                detail = app.detail_text()
                first_line = detail.splitlines()[0]
                width = app.detail_panel_width()
                self.assertLessEqual(len(first_line), width)
                self.assertTrue(first_line.endswith("…"), repr(first_line[-8:]))
                # Task row: exactly one line, never wider than the row, with
                # the ellipsis at the end.
                row = app.query_one("#task-" + fleet_tui.sanitize_id(long_id))
                row_render = row.render()
                plain = getattr(row_render, "plain", str(row_render))
                self.assertNotIn("\n", plain)
                self.assertEqual(len(plain.splitlines()), 1)
                self.assertLessEqual(len(plain), app.task_row_width())
                self.assertTrue(plain.endswith("…"), repr(plain[-8:]))

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiFooterAndSelfReviewArrows(unittest.TestCase):
    """The two last defects of the redesigned dashboard.

    - the footer key-help line must be rendered at startup, after a filter
      change and after a resize, and never be wider than the screen;
    - a self-review arrow (``worker_runner == reviewer_runner``) must never
      leave the graph canvas or reach into the details panel.
    """

    @staticmethod
    def _plain(widget):
        renderable = widget.render()
        plain = getattr(renderable, "plain", None)
        return plain if isinstance(plain, str) else str(renderable)

    @staticmethod
    async def _resize(pilot, app, width, height):
        """Simulate a terminal resize (pilot first, raw Resize event else)."""
        from textual import events as tui_events
        from textual.geometry import Size

        resize = getattr(pilot, "resize_terminal", None)
        if callable(resize):
            try:
                result = resize(width, height)
                if result is not None:
                    await result
                return
            except Exception:
                pass
        for args in (
            (Size(width, height), Size(width, height), Size(width, height)),
            (Size(width, height), Size(width, height)),
        ):
            try:
                app.post_message(tui_events.Resize(*args))
                return
            except TypeError:
                continue

    def test_footer_is_rendered_at_startup_after_filter_and_after_resize(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                footer = app.query_one("#footer")
                plain = self._plain(footer)
                self.assertTrue(plain.strip(), "footer is empty at startup")
                self.assertIn("f: filter [active]", plain)
                self.assertIn("p: project", plain)
                self.assertIn("q: quit", plain)

                # one press of "f" cycles the filter to "recent": the footer
                # must show the new filter
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")
                plain = self._plain(app.query_one("#footer"))
                self.assertIn("f: filter [recent]", plain)
                self.assertIn("q: quit", plain)

                # resize to (100, 30): still non-empty, never wider than the screen
                await self._resize(pilot, app, 100, 30)
                await pilot.pause(0.2)
                plain = self._plain(app.query_one("#footer"))
                screen_w = app.screen.size.width
                self.assertGreater(screen_w, 0)
                self.assertTrue(plain.strip(), "footer is empty after the resize")
                self.assertLessEqual(len(plain), screen_w)

                # and to a narrow screen: the line is re-truncated to the new width
                await self._resize(pilot, app, 60, 20)
                await pilot.pause(0.2)
                plain = self._plain(app.query_one("#footer"))
                screen_w = app.screen.size.width
                self.assertTrue(plain.strip(), "footer is empty after the narrow resize")
                self.assertLessEqual(len(plain), screen_w)

        asyncio.run(_run())

    def test_self_review_arrow_stays_inside_the_graph_canvas(self):
        async def _run():
            # The only active task was written AND reviewed by worker1.
            tasks = [
                {
                    "id": "t-self",
                    "project": "agent-orchestrator",
                    "status": "reviewing",
                    "task": "written and reviewed by the same runner",
                    "paths": "x.py",
                    "acceptance": "",
                    "revisions": 0,
                    "last_feedback": "",
                    "attempts": [
                        {
                            "id": "worker_self",
                            "kind": "worker",
                            "runner": "worker1",
                            "provider": "vibe",
                            "status": "done",
                            "started": 1990.0,
                            "ended": 1995.0,
                            "verdict": None,
                        },
                        {
                            "id": "review_self",
                            "kind": "review",
                            "runner": "worker1",
                            "provider": "vibe",
                            "status": "launching",
                            "started": 1996.0,
                            "ended": None,
                            "verdict": None,
                        },
                    ],
                }
            ]
            client = _FakeClient()
            client._tasks = tasks
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                canvas = app.query_one("#graph")
                w, h = canvas.canvas_size()
                self.assertGreater(w, 0)
                self.assertGreater(h, 0)
                geometries = canvas.arrow_geometries()
                self.assertTrue(
                    geometries, "no arrow was drawn for the self-review task"
                )
                rects = canvas.arrow_rects()
                self.assertTrue(rects, "no arrow rectangles were exposed")
                details = app.query_one("#details")
                panel_x = details.region.x  # left edge of the details panel
                canvas_x = canvas.region.x
                self.assertLess(canvas_x + w, panel_x + 1)
                for geometry in geometries:
                    cells = (
                        list(geometry["path"])
                        + [geometry["start"], geometry["end"]]
                    )
                    for (x, y) in cells:
                        self.assertGreaterEqual(x, 0)
                        self.assertLess(
                            x, w,
                            "arrow cell x=%d is outside the graph canvas width %d"
                            % (x, w),
                        )
                        self.assertGreaterEqual(y, 0)
                        self.assertLess(
                            y, h,
                            "arrow cell y=%d is outside the graph canvas height %d"
                            % (y, h),
                        )
                for task_id, rect in rects.items():
                    x, y, rw, rh = rect
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(
                        x + rw, w,
                        "arrow rect %r leaves the graph canvas width %d" % (rect, w),
                    )
                    # In screen coordinates the arrow's x range must not reach
                    # into the details panel's x range.
                    arrow_right = canvas_x + x + rw
                    self.assertLessEqual(
                        arrow_right,
                        panel_x,
                        "arrow rect %r reaches into the details panel (x >= %d)"
                        % (rect, panel_x),
                    )
                # The self-review loop stays on its own box (it does not run
                # off to the right across the corridor).
                for geometry in geometries:
                    fr = geometry["from_rect"]
                    rect = geometry["rect"]
                    self.assertGreaterEqual(rect[0], fr[0])
                    self.assertLessEqual(rect[0] + rect[2], fr[0] + fr[2])
                # ... and it is drawn and clickable: clicking it selects the task.
                point = canvas.arrow_point("t-self")
                self.assertIsNotNone(
                    point, "the self-review arrow has no hit-testable cell"
                )
                ok = await _click_canvas_for(
                    pilot,
                    app,
                    point,
                    lambda a: (a.selected or {}).get("kind") == "task"
                    and (a.selected or {}).get("task_id") == "t-self",
                )
                self.assertTrue(ok, "clicking the self-review arrow did not select it")
                await pilot.pause(0.05)
                self.assertIn("t-self", app.detail_text())

        asyncio.run(_run())


class TestFmtAgo(unittest.TestCase):
    """``_fmt_ago``: the exact relative-age table, never wider than 8 cells."""

    def test_exact_table_and_boundaries(self):
        table = [
            (None, "just now"),
            (0, "just now"),
            (9, "just now"),
            (9.9, "just now"),
            (10, "10s ago"),
            (59, "59s ago"),
            (59.9, "59s ago"),
            (60, "1m ago"),
            (3599, "59m ago"),
            (3599.9, "59m ago"),
            (3600, "1h ago"),
            (86399, "23h ago"),
            (86400, "1d ago"),
            (2 * 86400, "2d ago"),
            (30 * 86400, "30d ago"),
        ]
        for value, want in table:
            self.assertEqual(fleet_tui._fmt_ago(value), want, repr(value))

    def test_never_wider_than_eight_cells(self):
        for value in (None, 0, 5, 10, 45, 300, 5400, 86399, 86400,
                      10 ** 6, 10 ** 9, 10 ** 12):
            text = fleet_tui._fmt_ago(value)
            self.assertLessEqual(len(text), 8, (value, text))


class TestTaskRowAge(unittest.TestCase):
    """The row's right-aligned 8-cell age column says when the state began."""

    NOW = 2000.0

    @staticmethod
    def _summary(task, now):
        state = fleet_tui_model.build_graph_state(
            [task], [], project="all", state_filter="all", now=now
        )
        return state["tasks"][0]

    def _row_line(self, summary, width):
        chip = object.__new__(fleet_tui.TaskChip)
        chip.summary = summary
        chip.ascii_only = False
        columns = types.SimpleNamespace(ascii_only=False)
        id_w, state_w, route_w = fleet_tui.FleetTuiApp._column_widths(
            columns, [summary], width
        )
        return chip._render_line(width, id_w, state_w, route_w)

    def test_row_shows_relative_age_at_80x24_without_wrapping(self):
        now = self.NOW
        task = {
            "id": "t-write",
            "project": "agent-orchestrator",
            "status": "running",
            "task": "Implement multi-slot runner pool",
            "paths": "runner.py",
            "acceptance": "python3 -m unittest test_runner",
            "revisions": 0,
            "last_feedback": "",
            "created": 100.0,
            "attempts": [
                {
                    "id": "worker_222222222222",
                    "kind": "worker",
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "launching",
                    "started": now - 300.0,
                    "ended": None,
                    "verdict": None,
                }
            ],
        }
        summary = self._summary(task, now)
        self.assertEqual(summary["age_s"], 300.0)
        # the row width the app uses on an 80-column screen: the bottom task
        # list is full width, task_row_width subtracts 2 padding cells
        width = max(10, 80 - 2)
        line = self._row_line(summary, width)
        self.assertNotIn("\n", line)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertLessEqual(len(line), width)
        # the attempt duration used to sit in this column; now the relative
        # age of the running state does
        self.assertIn("5m ago", line)
        self.assertEqual(line[-8:], "  5m ago", repr(line))

    def test_row_age_of_finished_task_uses_the_attempt_end(self):
        now = self.NOW
        task = {
            "id": "t-ready",
            "project": "fleet-src",
            "status": "ready",
            "task": "Add cost guard counters to agent.py",
            "paths": "agent.py",
            "acceptance": "",
            "revisions": 0,
            "last_feedback": "",
            "created": 100.0,
            "last_activity": 150.0,
            "attempts": [
                {"id": "worker_b", "kind": "worker", "runner": "vivobook",
                 "provider": "antigravity", "started": 1000.0, "ended": 1300.0},
                {"id": "review_c", "kind": "review", "runner": "worker1",
                 "provider": "vibe", "started": 1400.0, "ended": 1900.0,
                 "verdict": {"verdict": "pass", "reason": "verified clean"}},
            ],
        }
        summary = self._summary(task, now)
        self.assertEqual(summary["state_since"], 1900.0)
        width = max(10, 80 - 2)
        line = self._row_line(summary, width)
        self.assertNotIn("\n", line)
        self.assertLessEqual(len(line), width)
        self.assertIn("1m ago", line)
        self.assertEqual(line[-8:], "  1m ago", repr(line))


class TestDetailsAgeLines(unittest.TestCase):
    """DETAILS: ``age`` is the state age; ``running`` only for a live attempt."""

    NOW = 2000.0

    def _lines(self, task, now=None):
        now = self.NOW if now is None else now
        state = fleet_tui_model.build_graph_state(
            [task], [], project="all", state_filter="all", now=now
        )
        summary = state["tasks"][0]
        fake = types.SimpleNamespace(
            _all_summaries={summary["id"]: summary},
            _tasks_raw=[],
            _runners_raw=[],
            _projects_raw=[],
            _now=lambda: now,
            detail_panel_width=lambda: fleet_tui.DETAILS_WIDTH - 2,
            ascii_only=False,
            _apply_result=None,
            log_reader=None,
            _log_lines=lambda task_id, attempt_id=None: [],
        )
        return fleet_tui.FleetTuiApp._task_lines(fake, summary["id"])

    def test_live_worker_attempt_shows_age_and_running(self):
        now = self.NOW
        task = {
            "id": "t-write",
            "project": "agent-orchestrator",
            "status": "running",
            "task": "Implement multi-slot runner pool",
            "paths": "runner.py",
            "acceptance": "",
            "revisions": 0,
            "last_feedback": "",
            "created": 100.0,
            "attempts": [
                {"id": "worker_222222222222", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "launching",
                 "started": now - 240.0, "ended": None, "verdict": None},
            ],
        }
        lines = self._lines(task)
        age = [line for line in lines if line.startswith("age")]
        running = [line for line in lines if line.startswith("running")]
        self.assertEqual(age, [fleet_tui._kv("age", "4m ago")], age)
        self.assertEqual(running, [fleet_tui._kv("running", "4m")], running)

    def test_live_review_attempt_uses_the_review_duration(self):
        now = self.NOW
        task = {
            "id": "t-rev",
            "project": "agent-orchestrator",
            "status": "reviewing",
            "task": "Harden preflight memory check",
            "paths": "preflight.py",
            "acceptance": "",
            "revisions": 0,
            "last_feedback": "",
            "created": 100.0,
            "attempts": [
                {"id": "worker_a", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "done",
                 "started": now - 400.0, "ended": now - 310.0, "verdict": None},
                {"id": "review_1", "kind": "review", "runner": "vivobook",
                 "provider": "antigravity", "status": "launching",
                 "started": now - 300.0, "ended": None, "verdict": None},
            ],
        }
        lines = self._lines(task)
        age = [line for line in lines if line.startswith("age")]
        running = [line for line in lines if line.startswith("running")]
        self.assertEqual(age, [fleet_tui._kv("age", "5m ago")], age)
        self.assertEqual(running, [fleet_tui._kv("running", "5m")], running)

    def test_finished_task_omits_the_running_line(self):
        now = self.NOW
        task = {
            "id": "t-ready",
            "project": "fleet-src",
            "status": "ready",
            "task": "Add cost guard counters to agent.py",
            "paths": "agent.py",
            "acceptance": "",
            "revisions": 0,
            "last_feedback": "",
            "created": 100.0,
            "last_activity": 150.0,
            "attempts": [
                {"id": "worker_b", "kind": "worker", "runner": "vivobook",
                 "provider": "antigravity", "started": 1000.0, "ended": 1300.0},
                {"id": "review_c", "kind": "review", "runner": "worker1",
                 "provider": "vibe", "started": 1400.0, "ended": 1900.0,
                 "verdict": {"verdict": "pass", "reason": "verified clean"}},
            ],
        }
        lines = self._lines(task)
        age = [line for line in lines if line.startswith("age")]
        running = [line for line in lines if line.startswith("running")]
        self.assertEqual(age, [fleet_tui._kv("age", "1m ago")], age)
        self.assertEqual(running, [])

    def test_queued_task_without_attempts_shows_only_the_state_age(self):
        now = self.NOW
        task = {
            "id": "t-queued",
            "project": "fleet-src",
            "status": "queued",
            "task": "waiting for a worker",
            "paths": "x.py",
            "acceptance": "",
            "revisions": 0,
            "last_feedback": "",
            "created": 100.0,
            "attempts": [],
        }
        lines = self._lines(task)
        age = [line for line in lines if line.startswith("age")]
        running = [line for line in lines if line.startswith("running")]
        self.assertEqual(age, [fleet_tui._kv("age", "31m ago")], age)
        self.assertEqual(running, [])


if __name__ == "__main__":
    unittest.main()
