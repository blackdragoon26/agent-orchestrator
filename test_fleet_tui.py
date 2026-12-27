import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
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
#: Set by the acceptance runner (``FLEET_REQUIRE_TEXTUAL=1``): the pilot tests
#: are then a hard requirement, so a missing Textual must fail loudly instead of
#: skipping the whole chat screen.
REQUIRE_TEXTUAL = str(os.environ.get("FLEET_REQUIRE_TEXTUAL", "")).strip().casefold() in (
    "1", "true", "yes")
if not HAVE_TEXTUAL:
    _install_stub_package(
        "textual",
        ("events", "app", "binding", "containers", "widgets", "geometry",
         "screen", "message"),
    )

if HAVE_TEXTUAL:
    from textual import events
    from textual.geometry import Offset
else:
    events = sys.modules["textual.events"]
    Offset = sys.modules["textual.geometry"].Offset

#: ``PIL.Image.Image`` when Pillow is installed, else ``None``: the logo tests
#: patch ``_pil_available`` to say what the code may assume, so the real class
#: has to be resolved here, once, without that patch.
try:
    from PIL import Image as _PIL_MODULE

    PIL_IMAGE = _PIL_MODULE.Image
except Exception:
    PIL_IMAGE = None

import fleet_ai_config
import fleet_tui
import fleet_tui_cache
import fleet_tui_map
import fleet_tui_model


class TextualRequirementTest(unittest.TestCase):
    """Textual is optional for a casual run and mandatory when it is demanded.

    ``FLEET_REQUIRE_TEXTUAL`` is what the acceptance runner sets: with it, the
    pilot tests above must really run, so a missing package fails here with the
    command that installs one instead of quietly skipping every chat test.
    """

    def test_textual_is_available_when_the_run_demands_it(self):
        if not REQUIRE_TEXTUAL:
            # Nothing is demanded: the ``skipUnless`` decorators are the right
            # answer for a checkout without Textual, and this guard is silent.
            return
        self.assertTrue(
            HAVE_TEXTUAL,
            "the run requires Textual (FLEET_REQUIRE_TEXTUAL=%r) but the "
            "package is missing: run the suite with "
            "$HOME/.local/share/fleet-tui-venv/bin/python"
            % os.environ.get("FLEET_REQUIRE_TEXTUAL"),
        )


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
            "load1": 3.2,
            "cpu_count": 8,
            "mem_available_mb": 8192,
            "mem_total_mb": 32768,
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
            "load1": 0.5,
            "cpu_count": 4,
            "mem_available_mb": 12288,
            "mem_total_mb": 16384,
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


def _long_id_task(now=2000.0, task_id=None):
    """A running task with an id too long for the arrow label (-> number)."""
    return {
        "id": task_id or ("t-" + "verylongtaskid" * 4),
        "project": "agent-orchestrator",
        "status": "running",
        "task": "a task with a very long id",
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
                "started": now - 30.0,
                "ended": None,
                "verdict": None,
            }
        ],
    }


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


def _active_task():
    """An in-flight task: the ``running`` tab shows it.

    Same shape as :func:`_escalated_task`, one active status: a finished task
    (escalated/rejected/failed/applied) is never visible on that tab.
    """
    task = _escalated_task()
    task["id"] = "t-act"
    task["status"] = "reviewing"
    task["task"] = "in flight"
    task["last_feedback"] = ""
    return task


def _finished_task_of(status, task_id):
    """The escalated fixture's shape in another status (id ``task_id``)."""
    task = _escalated_task()
    task["id"] = task_id
    task["status"] = status
    return task


def _finished_task(tid, status="cancelled", age_s=100.0, project="agent-orchestrator", now=2000.0):
    """A finished task whose current state began ``age_s`` ago."""
    return {
        "id": tid,
        "project": project,
        "status": status,
        "task": "finished thing %s" % tid,
        "paths": "x.py",
        "acceptance": "",
        "revisions": 0,
        "last_feedback": "",
        "attempts": [
            {
                "id": "worker_%s" % sanitize(tid),
                "kind": "worker",
                "runner": "worker1",
                "provider": "vibe",
                "status": "done",
                "started": now - age_s - 60.0,
                "ended": now - age_s,
                "verdict": None,
            }
        ],
    }


def sanitize(tid):
    return "".join(ch if ch.isalnum() or ch in "_-" else "-" for ch in str(tid))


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
    """The default filter is ``running``; cycle f -> recent -> all."""
    await pilot.press("f")
    await pilot.pause(0.05)
    await pilot.press("f")
    await pilot.pause(0.05)
    assert app.state_filter == "all", app.state_filter


async def _wait_until(pilot, predicate, timeout=5.0):
    """Pump the message loop until ``predicate()`` holds (bounded, no sleep)."""
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return True
        await pilot.pause(0.02)
    return bool(predicate())


def _plain(widget):
    """The plain text a Static currently renders."""
    renderable = widget.render()
    return getattr(renderable, "plain", str(renderable))


def _pooled_client(now=2000.0):
    """``worker1``/``vibe`` runs two live attempts; a third task finished there."""
    client = _FakeClient(now)
    client._runners = [
        {
            "runner": "worker1",
            "arch": "arm64",
            "online": True,
            "paused": False,
            "providers": ["vibe"],
            "roles": ["work", "review"],
            "health": {"ok": True},
            "active_attempts": [
                {"attempt_id": "worker_22223333", "task_id": "t-second",
                 "kind": "worker", "provider": "vibe", "started": now - 30.0},
                {"attempt_id": "worker_11114444", "task_id": "t-first",
                 "kind": "worker", "provider": "vibe", "started": now - 90.0},
            ],
        }
    ]

    def task(task_id, attempt_id, started, status):
        return {
            "id": task_id,
            "project": "agent-orchestrator",
            "status": status,
            "task": "pooled %s" % task_id,
            "attempts": [
                {
                    "id": attempt_id,
                    "kind": "worker",
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "launching" if status == "running" else "done",
                    "started": started,
                    "ended": None if status == "running" else started + 60.0,
                }
            ],
        }

    client._tasks = [
        task("t-first", "worker_11114444", now - 90.0, "running"),
        task("t-second", "worker_22223333", now - 30.0, "running"),
        task("t-finished", "worker_5555ffff", now - 400.0, "done"),
    ]
    # A registered project with no tasks: the public way to reach the empty
    # visible list (and its "last finished" panel).
    client._projects = [{"name": "agent-orchestrator"}, {"name": "empty-proj"}]
    return client


async def _press_help_key(pilot):
    """Press ``?`` (the test falls back to the key name form if needed)."""
    await pilot.press("?")
    await pilot.pause(0.05)


def _help_open(app):
    return bool(app.screen.query(fleet_tui.HelpPanel))


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiPilot(unittest.TestCase):
    def test_pilot_sidebar_boxes_arrows_rows_help_filter_and_keys(self):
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

                # 1. Click a sidebar project row -> switches the active project
                row = app.query_one("#proj-agent-orchestrator")
                await pilot.click(row)
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, "agent-orchestrator")
                # t-ready (fleet-src, ready) is not shown on this project
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertGreaterEqual(len(app.query("#task-t-rev")), 1)
                # the sidebar row is highlighted
                self.assertTrue(row.has_class("active"))
                # the badge counts the project's active tasks
                self.assertEqual(app._badge_counts.get("agent-orchestrator"), 2)

                # Switch back to "all" via the sidebar
                await pilot.click(app.query_one("#proj-all"))
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, "all")
                # The default filter is "running", so a ready task is hidden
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
                self.assertIn("Harden preflight memory", detail)
                self.assertIn("log line 1 for t-rev", detail)
                # machine metrics are fields in DETAILS
                self.assertIn("load", detail)

                # 3. Click a drawn arrow -> opens the side detail panel for that
                #    edge's task; the arrow badge number matches DETAILS #N
                long_task = _long_id_task()
                app.client._tasks = list(app.client._tasks) + [long_task]
                await app._rebuild()
                await pilot.pause(0.05)
                geometries = {g["task_id"]: g for g in canvas.arrow_geometries()}
                self.assertIn(long_task["id"], geometries)
                label = geometries[long_task["id"]]["label"]
                # long id -> the label is the 1-based number, never a cut id
                # (filter "all", newest first: long, t-write, t-rev, t-ready)
                self.assertEqual(label, "1")
                self.assertNotIn("…", label)
                point = canvas.arrow_point(long_task["id"])
                self.assertIsNotNone(point)
                ok = await _click_canvas_for(
                    pilot, app, point,
                    lambda a: (a.selected or {}).get("kind") == "task"
                    and (a.selected or {}).get("task_id") == long_task["id"],
                )
                self.assertTrue(ok, "clicking the arrow did not select the task")
                await pilot.pause(0.05)
                detail = app.detail_text()
                first_line = detail.splitlines()[0]
                self.assertTrue(first_line.startswith("#1 "), repr(first_line))
                self.assertIn(long_task["id"][:20], first_line)

                # 4. Click a task row -> opens side detail panel with verdict + timing
                task_chip = app.query_one("#task-t-ready")
                await pilot.click(task_chip)
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertIn("t-ready", detail)
                self.assertIn("pass", detail.lower())
                self.assertIn("verified clean", detail)
                self.assertTrue(detail.splitlines()[0].startswith("#"))

                # 5. A single 'a' on a ready task only ARMS the apply
                await pilot.press("a")
                await pilot.pause(0.05)
                self.assertEqual(applied, [])
                self.assertIsNotNone(app._armed_apply)
                self.assertEqual(app._armed_apply[0], "t-ready")
                self.assertIn("press a again to apply t-ready", app._status_text)

                # 6. A second 'a' on the same armed task performs the apply
                await pilot.press("a")
                await pilot.pause(0.1)
                self.assertEqual(applied, ["t-ready"])
                self.assertIn("rc=0", app._status_text)
                self.assertIn("rc=0", app.detail_text())

                # 7. After a successful apply the arming is cleared
                await pilot.press("a")
                await pilot.pause(0.1)
                self.assertEqual(applied, ["t-ready"])

                # 8. '?' toggles the help panel and the task list keeps its
                #    filter state and rows across the toggle
                rows_before = sorted(r.task_id for r in app.query(fleet_tui.TaskChip))
                filter_before = app.state_filter
                await _press_help_key(pilot)
                if not _help_open(app):
                    await pilot.press("question_mark")
                    await pilot.pause(0.05)
                self.assertTrue(_help_open(app), "? did not open the help panel")
                help_render = app.query_one("#help-content", fleet_tui.Static).render()
                help_plain = getattr(help_render, "plain", str(help_render))
                self.assertIn("keys", help_plain)
                self.assertIn("dots", help_plain)
                self.assertIn("providers", help_plain)
                self.assertIn("images:", help_plain)
                # close with '?'
                await _press_help_key(pilot)
                if _help_open(app):
                    await pilot.press("question_mark")
                    await pilot.pause(0.05)
                self.assertFalse(_help_open(app), "? did not close the help panel")
                # open again, close with Esc
                await _press_help_key(pilot)
                if not _help_open(app):
                    await pilot.press("question_mark")
                    await pilot.pause(0.05)
                self.assertTrue(_help_open(app))
                await pilot.press("escape")
                await pilot.pause(0.05)
                self.assertFalse(_help_open(app), "Esc did not close the help panel")
                # the task list is untouched by the toggles
                self.assertEqual(app.state_filter, filter_before)
                self.assertEqual(
                    sorted(r.task_id for r in app.query(fleet_tui.TaskChip)),
                    rows_before,
                )

                # 9. Press 'p' to cycle the project and 'f' x4 to cycle the
                #    filter and wrap back to running
                before_proj = app.active_project
                await pilot.press("p")
                await pilot.pause(0.05)
                self.assertNotEqual(app.active_project, before_proj)
                self.assertEqual(app.state_filter, "all")
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "running")
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "all")
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "running")

                # 10. Mouse scroll inside scrollable containers works without error
                detail_scroll = app.query_one("#detail-scroll")
                await pilot.mouse_down(detail_scroll)
                await pilot.mouse_up(detail_scroll)
                detail_scroll.scroll_down(animate=False)

                # 11. Press 'q' to quit cleanly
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
    """The visual pass: sidebar, machine boxes with dots/badges/bars, numbered
    arrows, dense rows, help overlay, footer."""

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

    def test_click_drawn_arrow_selects_its_task_and_number_matches(self):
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
                self.assertIn("Harden preflight memory", detail)
                self.assertIn("tail of t-rev", detail)
                # the arrow label (short id here) and the DETAILS #N line match
                geometry = [g for g in canvas.arrow_geometries() if g["task_id"] == "t-rev"][0]
                self.assertEqual(geometry["label"], "t-rev")
                self.assertTrue(detail.splitlines()[0].startswith("#2 "), repr(detail))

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

    def test_sidebar_click_selects_project_and_p_key_cycles(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.click(app.query_one("#proj-fleet-src"))
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, "fleet-src")
                # only fleet-src tasks are listed (t-ready is ready -> hidden
                # under the default active filter; cycle to all to see it)
                self.assertEqual(len(app.query("#task-t-write")), 0)
                await _cycle_filter_to_all(pilot, app)
                self.assertEqual(len(app.query("#task-t-ready")), 1)
                # p cycles projects (the sidebar is primary, p still works)
                await pilot.press("p")
                await pilot.pause(0.05)
                self.assertNotEqual(app.active_project, "fleet-src")

        asyncio.run(_run())

    def test_sidebar_scroll_reveals_the_last_project(self):
        async def _run():
            client = _FakeClient()
            client._projects = [{"name": "proj-%02d" % i} for i in range(40)]
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(80, 24)) as pilot:
                # The sidebar mounts its rows across a few event-loop turns
                # (the startup paint never blocks on one long mount), so wait
                # for the whole list before sampling it.
                sidebar = app.query_one("#sidebar", fleet_tui.Sidebar)
                deadline = time.monotonic() + 5.0
                rows = []
                while time.monotonic() < deadline:
                    rows = list(sidebar.query(fleet_tui.ProjectRow))
                    if len(rows) >= 45:
                        break
                    await pilot.pause(0.02)
                self.assertGreater(len(rows), 20)
                # focus the sidebar (clicking a row focuses it) and scroll to
                # the end with the End key
                await pilot.click(app.query_one("#proj-all"))
                await pilot.pause(0.05)
                await pilot.press("end")
                await pilot.pause(0.3)
                self.assertGreater(
                    sidebar.scroll_offset.y, 0, "End did not scroll the sidebar"
                )
                # the last project is now revealed and clickable
                last = rows[-1]
                await pilot.click(last)
                await pilot.pause(0.05)
                self.assertEqual(app.active_project, last.project_name)
                # Home scrolls back to the top
                await pilot.press("home")
                await pilot.pause(0.1)
                self.assertEqual(sidebar.scroll_offset.y, 0)

        asyncio.run(_run())

    def test_filter_key_cycles_active_recent_all_and_changes_visible_rows(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_client_with([_active_task(), _escalated_task()]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # Default filter is "running": the in-flight task shows; the
                # escalated and the ready one do not.
                self.assertEqual(app.state_filter, "running")
                self.assertEqual(len(app.query("#task-t-act")), 1)
                self.assertEqual(len(app.query("#task-t-esc")), 0)
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                footer = app.query_one("#footer")
                footer_render = footer.render()
                footer_text = getattr(footer_render, "plain", str(footer_render))
                self.assertIn("f: filter [running]", footer_text)

                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")
                footer_text = getattr(app.query_one("#footer").render(), "plain", "")
                self.assertIn("f: filter [recent]", footer_text)
                # a finished task that moved recently is on the "recent" tab
                self.assertEqual(len(app.query("#task-t-esc")), 1)
                self.assertEqual(len(app.query("#task-t-act")), 1)

                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "all")
                # "all" shows the ready and the escalated task too ...
                self.assertGreaterEqual(len(app.query("#task-t-ready")), 1)
                self.assertEqual(len(app.query("#task-t-esc")), 1)
                self.assertEqual(len(app.query("#task-t-act")), 1)

                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "running")
                # ... and cycling back hides both while the active one stays.
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertEqual(len(app.query("#task-t-esc")), 0)
                self.assertEqual(len(app.query("#task-t-act")), 1)

        asyncio.run(_run())

    def test_a_task_that_gave_up_is_row_one_when_nothing_runs(self):
        tasks = [_finished_task("t-old", "applied", age_s=500.0),
                 _finished_task("t-gave-up", "escalated", age_s=50.0)]

        async def _run():
            client = _client_with([])
            client._tasks = list(tasks)
            app = fleet_tui.FleetTuiApp(
                client=client, projects_file="/tmp/projects.json",
                refresh=60.0, clock=lambda: 2000.0)
            async with app.run_test(size=(140, 44)) as pilot:
                # the rows only hold these two tasks once the async refresh has
                # run: a fixed pause is too short on a loaded machine, and the
                # cache-first paint can show the previous snapshot's rows, so
                # wait for the fetch itself to be over
                self.assertTrue(await _until(
                    pilot,
                    lambda: _fetch_idle(app)
                    and len(app.query(fleet_tui.TaskChip)) == 2,
                    timeout=5.0))
                self.assertEqual(app.state_filter, "running")
                self.assertEqual([row.task_id for row in app.query(fleet_tui.TaskChip)],
                                 ["t-gave-up", "t-old"])

        asyncio.run(_run())

    def test_recent_and_all_list_the_newest_first(self):
        # The queue answers oldest first. t-run is on every tab, so its row is
        # already mounted when the filter changes and has to move.
        running = dict(_active_task(), id="t-run")
        running["attempts"] = [dict(running["attempts"][0], started=1960.0, ended=None)]
        waiting = {"id": "t-wait", "project": "agent-orchestrator",
                   "status": "queued", "created": 1950.0, "attempts": []}
        tasks = [_finished_task("t-old", "applied", age_s=500.0), waiting, running,
                 _finished_task("t-gave-up", "escalated", age_s=10.0)]

        async def _run():
            client = _client_with([])
            client._tasks = list(tasks)
            app = fleet_tui.FleetTuiApp(
                client=client, projects_file="/tmp/projects.json",
                refresh=60.0, clock=lambda: 2000.0)

            def rows():
                return [row.task_id for row in app.query(fleet_tui.TaskChip)]

            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                self.assertEqual(rows(), ["t-wait", "t-run"])
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")
                self.assertEqual(rows(), ["t-gave-up", "t-run", "t-old"])
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(rows(), ["t-gave-up", "t-run", "t-wait", "t-old"])
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(rows(), ["t-wait", "t-run"])

        asyncio.run(_run())

    def test_failed_escalated_rejected_and_applied_are_not_on_the_running_tab(self):
        """A task the fleet stopped working on is never "running": it is not in
        the tab, not in the per-project badge, but still reachable through
        "all" and through its own explicit status filter."""
        finished = [_finished_task_of(status, "t-" + status)
                    for status in ("escalated", "rejected", "failed", "applied")]
        active_states = ("queued", "running", "reviewing", "review_pending")
        active = [_finished_task_of(status, "t-" + status.replace("_", "-"))
                  for status in active_states]

        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_client_with(active + finished),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                self.assertEqual(app.state_filter, "running")
                for status in active_states:
                    self.assertEqual(
                        len(app.query("#task-t-%s" % status.replace("_", "-"))), 1,
                        status)
                for status in ("escalated", "rejected", "failed", "applied"):
                    self.assertEqual(len(app.query("#task-t-%s" % status)), 0, status)
                # the badge counts only the four active states: the sample's own
                # t-write/t-rev plus these four -- the four finished tasks add
                # nothing (counting them would make it 10).
                self.assertEqual(app._badge_counts.get("agent-orchestrator"), 6)

                # each finished task is still reachable: "all", then its own
                # status filter
                await pilot.press("f")
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "all")
                for status in ("escalated", "rejected", "failed", "applied"):
                    self.assertEqual(len(app.query("#task-t-%s" % status)), 1, status)
                for status in ("escalated", "rejected", "applied"):
                    await app.set_state_filter(status)
                    await pilot.pause(0.05)
                    self.assertEqual(len(app.query("#task-t-%s" % status)), 1, status)
                    for other in ("escalated", "rejected", "failed", "applied"):
                        if other != status:
                            self.assertEqual(
                                len(app.query("#task-t-%s" % other)), 0, other)
                await app.set_state_filter("status:escalated")
                await pilot.pause(0.05)
                self.assertEqual(len(app.query("#task-t-escalated")), 1)
                self.assertEqual(len(app.query("#task-t-applied")), 0)

        asyncio.run(_run())

    def test_long_task_id_truncates_at_a_whole_word_in_row(self):
        async def _run():
            long_id = "alpha-beta-gamma-delta-epsilon-zeta"
            extra = _long_id_task(task_id=long_id)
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
                row_render = row.render()
                plain = getattr(row_render, "plain", str(row_render))
                # exactly one line, never wider than the row
                self.assertNotIn("\n", plain)
                self.assertEqual(len(plain.splitlines()), 1)
                width = app.task_row_width()
                self.assertLessEqual(len(plain), width)
                # the id is cut at a whole word with an ellipsis, never mid-name
                self.assertIn("…", plain)
                head = plain.partition("…")[0]
                self.assertTrue(head.rstrip().endswith("-"), repr(plain))
                self.assertNotIn("…liad", plain)
                # the age column is still the last column
                self.assertTrue(plain[-8:].strip().endswith("ago"), repr(plain[-8:]))

        asyncio.run(_run())

    def test_row_without_a_reviewer_still_aligns(self):
        async def _run():
            no_reviewer = {
                "id": "t-queueless",
                "project": "fleet-src",
                "status": "running",
                "task": "running without any reviewer",
                "paths": "x.py",
                "acceptance": "",
                "revisions": 0,
                "last_feedback": "",
                "attempts": [
                    {
                        "id": "worker_q",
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
                client=_client_with([no_reviewer]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                lines = []
                for row in app.query(fleet_tui.TaskChip):
                    renderable = row.render()
                    lines.append(getattr(renderable, "plain", str(renderable)))
                self.assertGreaterEqual(len(lines), 3)
                # every row is exactly one line of the same length, so the
                # age column lines up even for the row without a reviewer
                for line in lines:
                    self.assertNotIn("\n", line)
                self.assertEqual(len({len(line) for line in lines}), 1, lines)
                for line in lines:
                    self.assertRegex(line[-8:], r"^\s*\S.*ago$|^\s*just now$")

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

    def test_machine_boxes_show_dot_tag_and_labelled_bars(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # the bars are hidden by default: ``m`` shows them
                await pilot.press("m")
                await pilot.pause(0.05)
                canvas = app.query_one("#graph")
                renderable = canvas.render()
                plain = getattr(renderable, "plain", str(renderable))
                # runner names in the box titles
                self.assertIn("vivobook", plain)
                self.assertIn("worker1", plain)
                # provider tags (coloured words), not bare badge glyphs
                self.assertIn("vibe", plain)     # vibe/mistral slot
                self.assertIn("gemini", plain)   # antigravity -> gemini tag
                self.assertIn("claude", plain)
                self.assertNotIn("◆", plain)
                self.assertNotIn("✦", plain)
                self.assertNotIn("✳", plain)
                # state dots and the one word
                self.assertIn("◐", plain)
                self.assertIn("●", plain)
                self.assertIn("writing", plain)
                self.assertIn("reviewing", plain)
                # labelled cpu/mem bars, one line, <= 22 columns:
                # worker1 load 0.5/4 -> 1 filled, mem 4096/16384 -> 1 filled;
                # mac reports no metrics -> grey empty bars with their labels
                self.assertIn("cpu ■□□□□  mem ■□□□□", plain)
                self.assertIn("cpu □□□□□  mem □□□□□", plain)
                # the visible label+bar text is 20 cells (21 with the pad
                # cell) -- within the 22-column budget
                self.assertEqual(len("cpu ■□□□□  mem ■□□□□"), 20)
                self.assertEqual(
                    len(fleet_tui._bar_cells(fleet_tui_model.metrics_bars({}))), 21
                )
                self.assertIn("■", plain)
                self.assertIn("□", plain)
                # each box's bar segment (between its borders) fits 22 columns
                for segment in plain.split("│"):
                    if "cpu" in segment and "mem" in segment:
                        self.assertLessEqual(len(segment.strip()), 22, repr(segment))
                # the arrow carries its short label
                geometries = canvas.arrow_geometries()
                self.assertTrue(geometries)
                for geometry in geometries:
                    self.assertTrue(geometry["label"], geometry)
                    self.assertNotIn("…", geometry["label"])

        asyncio.run(_run())

    def test_machine_boxes_bars_split_on_two_lines_when_narrow(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            # 78 cols -> graph canvas ~20 wide: wide enough for a box, too
            # narrow for the single 21-cell bars line
            async with app.run_test(size=(78, 30)) as pilot:
                await pilot.pause(0.15)
                # the bars are hidden by default: ``m`` shows them
                await pilot.press("m")
                await pilot.pause(0.05)
                canvas = app.query_one("#graph")
                w, _h = canvas.canvas_size()
                self.assertGreaterEqual(w, 14)
                self.assertLess(w, 24)
                plain = getattr(canvas.render(), "plain", "")
                self.assertIn("cpu", plain)
                self.assertIn("mem", plain)
                # cpu and mem are on separate lines (no line carries both)
                for line in plain.splitlines():
                    self.assertFalse("cpu" in line and "mem" in line, repr(line))
                # no box is wider than the narrow canvas allows
                for rect in canvas.box_rects().values():
                    self.assertLessEqual(rect[2], w)

        asyncio.run(_run())

    def test_bar_labels_in_ascii_mode(self):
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
                # the bars are hidden by default: ``m`` shows them
                await pilot.press("m")
                await pilot.pause(0.05)
                canvas = app.query_one("#graph")
                plain = getattr(canvas.render(), "plain", "")
                self.assertIn("cpu", plain)
                self.assertIn("mem", plain)
                self.assertIn("cpu #", plain)   # ascii filled cell
                self.assertIn("mem .", plain)   # ascii empty cell
                # tags are ascii-safe too
                self.assertIn("vibe", plain)
                self.assertTrue(all(ord(ch) < 128 for ch in plain), plain)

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
                # ready tasks are hidden under the default "running" filter
                await _cycle_filter_to_all(pilot, app)
                # Open the poisoned task's detail panel.
                await pilot.click(app.query_one("#task-t-ready"))
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertNotIn("\x1b", detail)
                self.assertNotIn("\x07", detail)
                # The clean text around the payload is still shown.
                self.assertIn("Guard ]52;c;ZXZpbA==", detail)
                self.assertIn("verified ]52;c;ZXZpbA==", detail)
                self.assertIn("fb ]52;c;ZXZpbA== tail", detail)
                self.assertIn("live ]52;c;ZXZpbA== log line", detail)
                self.assertIn("plain log line", detail)
                # No rendered widget (graph canvas, sidebar, task rows,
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
    """Deterministic filter cycle, refresh-safe interaction, one-line-per-field
    details, corridor-only arrows with whole labels."""

    def test_filter_key_cycles_deterministically_under_rapid_presses(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_client_with([_active_task()]),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                self.assertEqual(app.state_filter, "running")
                # Pressed back to back (no waiting for a refresh): the cycle
                # running -> recent -> all -> running must be deterministic.
                expected = ["recent", "all", "running", "recent"]
                for want in expected:
                    await pilot.press("f")
                    await pilot.pause(0.05)
                    self.assertEqual(app.state_filter, want)
                    footer = app.query_one("#footer")
                    footer_render = footer.render()
                    footer_text = getattr(footer_render, "plain", str(footer_render))
                    self.assertIn("f: filter [%s]" % want, footer_text)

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
                # the first line is ``#N <id>`` (the arrow badge number)
                self.assertTrue(detail.splitlines()[0].startswith("#2 "), repr(detail))
                for label in ("project", "writer", "reviewer", "state", "age"):
                    self.assertIn(label, detail)
                # the state word appears (once, in DETAILS only)
                self.assertIn("reviewing", detail)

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
            extra = _long_id_task(task_id=long_id)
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
                # Details panel: the ``#N <id>`` line is truncated with an ellipsis.
                # (running filter: t-write, t-rev, long -> the long id is #3)
                detail = app.detail_text()
                first_line = detail.splitlines()[0]
                width = app.detail_panel_width()
                self.assertLessEqual(len(first_line), width)
                self.assertTrue(first_line.startswith("#3 "), repr(first_line))
                self.assertTrue(first_line.endswith("…"), repr(first_line[-8:]))
                # Task row: exactly one line, never wider than the row.
                row = app.query_one("#task-" + fleet_tui.sanitize_id(long_id))
                row_render = row.render()
                plain = getattr(row_render, "plain", str(row_render))
                self.assertNotIn("\n", plain)
                self.assertEqual(len(plain.splitlines()), 1)
                self.assertLessEqual(len(plain), app.task_row_width())
                self.assertIn("…", plain)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiFooterAndSelfReviewArrows(unittest.TestCase):
    """The footer is exactly one key-help line (rendered at startup, after a
    filter change and after a resize), and a self-review arrow never leaves
    the graph canvas."""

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

    def test_footer_is_one_line_rendered_at_startup_after_filter_and_resize(self):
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
                self.assertNotIn("\n", plain, "footer must be exactly one line")
                self.assertIn("?: help", plain)
                self.assertIn("f: filter [running]", plain)
                self.assertIn("p: project", plain)
                self.assertIn("q: quit", plain)

                # one press of "f" cycles the filter to "recent": the footer
                # must show the new filter
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")
                plain = self._plain(app.query_one("#footer"))
                self.assertIn("f: filter [recent]", plain)
                self.assertNotIn("\n", plain)

                # resize to (100, 30): still one line, never wider than the screen
                await self._resize(pilot, app, 100, 30)
                await pilot.pause(0.2)
                plain = self._plain(app.query_one("#footer"))
                screen_w = app.screen.size.width
                self.assertGreater(screen_w, 0)
                self.assertTrue(plain.strip(), "footer is empty after the resize")
                self.assertNotIn("\n", plain)
                self.assertLessEqual(len(plain), screen_w)

                # and to a narrow screen: the line is re-truncated to the new width
                await self._resize(pilot, app, 60, 20)
                await pilot.pause(0.2)
                plain = self._plain(app.query_one("#footer"))
                screen_w = app.screen.size.width
                self.assertTrue(plain.strip(), "footer is empty after the narrow resize")
                self.assertNotIn("\n", plain)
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
                self.assertTrue(app.detail_text().splitlines()[0].startswith("#1 "))

        asyncio.run(_run())


class TestBarLinesAndValues(unittest.TestCase):
    """The labelled bars line and the precise load/mem values (no textual)."""

    def test_bar_cells_are_labelled_and_within_22_columns(self):
        bars = {"load": {"filled": 2, "cells": 5, "frac": 0.4}, "mem": None}
        line = fleet_tui._bar_cells(bars)
        text = "".join(ch for ch, _style in line)
        self.assertEqual(text, " cpu ■■□□□  mem □□□□□")
        self.assertEqual(len(text), 21)
        self.assertLessEqual(len(text), 22)
        # ascii mode: #/. cells, same labels
        text = "".join(ch for ch, _style in fleet_tui._bar_cells(bars, ascii_only=True))
        self.assertEqual(text, " cpu ##...  mem .....")
        # a runner without metrics keeps the grey empty bars and labels
        text = "".join(ch for ch, _style in fleet_tui._bar_cells({"load": None, "mem": None}))
        self.assertEqual(text, " cpu □□□□□  mem □□□□□")

    def test_bar_lines_split_when_the_box_is_narrow(self):
        bars = {"load": {"filled": 1, "cells": 5, "frac": 0.2}, "mem": {"filled": 4, "cells": 5, "frac": 0.8}}
        self.assertEqual(len(fleet_tui._bar_lines(bars, inner_width=21)), 1)
        self.assertEqual(len(fleet_tui._bar_lines(bars, inner_width=22)), 1)
        lines = fleet_tui._bar_lines(bars, inner_width=12)
        self.assertEqual(len(lines), 2)
        self.assertEqual("".join(ch for ch, _ in lines[0]), " cpu ■□□□□")
        self.assertEqual("".join(ch for ch, _ in lines[1]), " mem ■■■■□")

    def test_load_and_mem_values(self):
        machine = {
            "load1": 3.2, "cpu_count": 8,
            "mem_total_mb": 32768, "mem_available_mb": 8192,
        }
        self.assertEqual(fleet_tui._load_value(machine, {}), "3.20/8 (40%)")
        self.assertEqual(fleet_tui._mem_value(machine, {}), "24.0/32.0 GB (75%)")
        # unknown values keep "?" and skip the percentage
        self.assertEqual(fleet_tui._load_value({}, {}), "?/?")
        self.assertEqual(fleet_tui._load_value({"load1": 3.0}, {}), "3.00/?")
        self.assertEqual(fleet_tui._load_value({"cpu_count": 4}, {}), "?/4")
        self.assertEqual(fleet_tui._mem_value({}, {}), "?")
        self.assertEqual(
            fleet_tui._mem_value({"mem_total_mb": 5836.8, "mem_available_mb": None}, {}),
            "?/5.7 GB",
        )
        # raw runner fallback when the machine carries no metrics
        self.assertEqual(
            fleet_tui._load_value({}, {"load1": 0.5, "cpu_count": 4}), "0.50/4 (12%)"
        )


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestReadablePolish(unittest.TestCase):
    """The readability pass: sidebar sized from the data, provider tags without
    textual-image, the empty state with the last five finished tasks, and
    DETAILS in human words (no booleans)."""

    def _app(self, client, **kwargs):
        kwargs.setdefault("projects_file", "/tmp/projects.json")
        kwargs.setdefault("refresh", 60.0)
        kwargs.setdefault("clock", lambda: 2000.0)
        # Hermetic: a shared ``~/.cache/fleet-tui`` snapshot from another test
        # must never be painted here before the first fetch lands.
        if kwargs.get("cache_dir") is None:
            cache_dir = tempfile.mkdtemp(prefix="p2tui-cache-")
            self.addCleanup(shutil.rmtree, cache_dir, True)
            kwargs["cache_dir"] = cache_dir
        return fleet_tui.FleetTuiApp(client=client, **kwargs)

    def test_sidebar_sized_from_the_longest_project_name(self):
        async def _run():
            client = _FakeClient()
            client._projects = (
                [{"name": "abcdefghijklmnopqrst"}]
                + list(client._projects)
            )
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.15)
                sidebar = app.query_one("#sidebar", fleet_tui.Sidebar)
                # 20-char name -> inner 23 -> css 27 (border + padding)
                self.assertEqual(int(sidebar.styles.width.value), 27)
                row = app.query_one("#proj-abcdefghijklmnopqrst")
                plain = getattr(row.render(), "plain", str(row.render()))
                # the full name fits: no truncation, badge column intact
                self.assertIn("abcdefghijklmnopqrst", plain)
                self.assertNotIn("…", plain)
                # a filter change never resizes the sidebar
                width_before = int(sidebar.styles.width.value)
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(int(sidebar.styles.width.value), width_before)
                # and neither does a data refresh (same list -> no jitter)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(int(sidebar.styles.width.value), width_before)

        asyncio.run(_run())

    def test_sidebar_at_80x24_does_not_eat_the_graph(self):
        async def _run():
            client = _FakeClient()
            client._projects = [{"name": "abcdefghijklmnopqrst"}] + list(client._projects)
            app = self._app(client)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.15)
                sidebar = app.query_one("#sidebar", fleet_tui.Sidebar)
                # capped at the default so the graph keeps its columns
                self.assertEqual(int(sidebar.styles.width.value), fleet_tui.SIDEBAR_WIDTH)
                canvas = app.query_one("#graph")
                w, _h = canvas.canvas_size()
                self.assertGreaterEqual(w, 20, "graph canvas width %d" % w)

        asyncio.run(_run())

    def test_empty_state_nothing_running_and_last_five_finished(self):
        async def _run():
            client = _FakeClient()
            client._tasks = [
                _finished_task("f-old7", "dropped", 700.0, project="fleet-src"),
                _finished_task("f-old6", "applied", 600.0, project="Myprod"),
                _finished_task("f-old5", "cancelled", 500.0),
                _finished_task("f-old4", "rejected", 400.0),
                _finished_task("f-old3", "done", 300.0, project="fleet-src"),
                _finished_task("f-old2", "ready", 200.0),
                _finished_task("f-new1", "cancelled", 50.0, project="Myprod"),
            ]
            app = self._app(client, log_reader=lambda tid, aid=None: ["tail of %s" % tid])
            async with app.run_test(size=(140, 44)) as pilot:
                # Wait for the first fetch rather than a fixed pause: the
                # finished rows only exist once the data has landed.
                self.assertTrue(
                    await _wait_until(
                        pilot,
                        lambda: len(app.query(fleet_tui.TaskChip)) == 5,
                    ),
                    "the last-finished rows never appeared",
                )
                # default filter "running" matches nothing -> empty state
                self.assertEqual(app.state_filter, "running")
                canvas = app.query_one("#graph")
                plain = getattr(canvas.render(), "plain", "")
                self.assertIn("nothing running", plain)
                self.assertIn("filter: running", plain)
                # the bottom panel shows the heading and exactly the last 5
                # finished tasks, newest first, from the full list
                heading = app.query_one("#last-finished")
                self.assertIn("last finished", getattr(heading.render(), "plain", ""))
                rows = list(app.query(fleet_tui.TaskChip))
                self.assertEqual(len(rows), 5)
                self.assertEqual(
                    [row.task_id for row in rows],
                    ["f-new1", "f-old2", "f-old3", "f-old4", "f-old5"],
                )
                first = getattr(rows[0].render(), "plain", "")
                self.assertTrue(first.startswith("○ 1 f-new1"), repr(first))
                self.assertIn("cancelled", first)
                self.assertIn("ago", first[-8:])
                # clicking a finished row still selects it
                await pilot.click(rows[0])
                await pilot.pause(0.05)
                self.assertEqual((app.selected or {}).get("task_id"), "f-new1")
                self.assertIn("f-new1", app.detail_text())
                # the project filter is ignored for "what happened last":
                # switching to a project with only finished tasks keeps them
                await pilot.click(app.query_one("#proj-Myprod"))
                await pilot.pause(0.1)
                self.assertEqual(app.active_project, "Myprod")
                rows = list(app.query(fleet_tui.TaskChip))
                self.assertEqual(len(rows), 5)
                self.assertEqual(rows[0].task_id, "f-new1")
                # with rows visible again neither the empty line nor the
                # heading appears
                await pilot.click(app.query_one("#proj-all"))
                await pilot.pause(0.05)
                await _cycle_filter_to_all(pilot, app)
                await pilot.pause(0.1)
                self.assertEqual(len(app.query(fleet_tui.TaskChip)), 7)
                self.assertEqual(len(app.query("#last-finished")), 0)
                plain = getattr(canvas.render(), "plain", "")
                self.assertNotIn("nothing running", plain)

        asyncio.run(_run())

    def test_no_tasks_at_all_shows_nothing_running_without_filter_hint(self):
        async def _run():
            client = _FakeClient()
            client._tasks = []
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.15)
                canvas = app.query_one("#graph")
                plain = getattr(canvas.render(), "plain", "")
                self.assertIn("nothing running", plain)
                self.assertNotIn("filter:", plain)
                self.assertEqual(len(app.query(fleet_tui.TaskChip)), 0)
                self.assertEqual(len(app.query("#last-finished")), 0)

        asyncio.run(_run())

    def test_details_use_human_words_and_never_booleans(self):
        async def _run():
            app = self._app(
                _FakeClient(),
                log_reader=lambda tid, aid=None: ["tail of %s" % tid],
            )

            def assert_clean(detail):
                for line in detail.splitlines():
                    self.assertNotIn("True", line, repr(line))
                    self.assertNotIn("False", line, repr(line))
                    self.assertNotIn("None", line, repr(line))
                    self.assertLessEqual(len(line), app.detail_panel_width(), repr(line))

            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.15)
                # machine selection: words, plus the precise numbers
                await app.select_runner("vivobook")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertRegex(detail, r"(?m)^state\s+online · healthy · reviewing$")
                self.assertRegex(detail, r"(?m)^load\s+3\.20/8 \(40%\)$")
                self.assertRegex(detail, r"(?m)^mem\s+24\.0/32\.0 GB \(75%\)$")
                assert_clean(detail)
                # offline machine: just the word, ? for unknown numbers
                await app.select_runner("mac")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertRegex(detail, r"(?m)^state\s+offline$")
                self.assertRegex(detail, r"(?m)^load\s+\?/\?$")
                self.assertRegex(detail, r"(?m)^mem\s+\?$")
                assert_clean(detail)
                # paused + degraded machine
                for runner in app._runners_raw:
                    if runner.get("runner") == "mac":
                        runner["online"] = True
                        runner["paused"] = True
                        runner["health"] = {"ok": False}
                await app._refresh_local()
                await pilot.pause(0.05)
                await app.select_runner("mac")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertRegex(detail, r"(?m)^state\s+online · degraded · paused$")
                assert_clean(detail)
                # agent selection: same vocabulary
                await app.select_agent("worker1", "vibe")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertRegex(detail, r"(?m)^state\s+online · healthy · writing$")
                assert_clean(detail)
                # task selection keeps its one-word state and the age
                await app.select_task("t-rev")
                await pilot.pause(0.05)
                detail = app.detail_text()
                self.assertRegex(detail, r"(?m)^state\s+reviewing$")
                self.assertRegex(detail, r"(?m)^age\s+1m ago$")
                assert_clean(detail)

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


class TestTruncateWord(unittest.TestCase):
    """``_truncate_word``: ellipsis at a whole word, never mid-name."""

    def test_fits_unchanged(self):
        self.assertEqual(fleet_tui._truncate_word("short", 10), "short")
        self.assertEqual(fleet_tui._truncate_word("exact8ch", 8), "exact8ch")

    def test_cuts_at_a_word_boundary(self):
        self.assertEqual(fleet_tui._truncate_word("alpha-beta-gamma", 8), "alpha-…")
        self.assertEqual(fleet_tui._truncate_word("alpha-beta-gamma", 12), "alpha-beta-…")
        self.assertEqual(fleet_tui._truncate_word("some_long_name", 10), "some_…")
        self.assertNotIn("…liad", fleet_tui._truncate_word("unpaid-liability", 8))

    def test_single_long_word_cuts_mid_word_only_as_last_resort(self):
        text = fleet_tui._truncate_word("x" * 50, 10)
        self.assertEqual(len(text), 10)
        self.assertTrue(text.endswith("…"))

    def test_ascii_and_degenerate_widths(self):
        self.assertEqual(fleet_tui._truncate_word("alpha-beta", 6, ascii_only=True), "alp...")
        self.assertEqual(fleet_tui._truncate_word("abc", 0), "")
        self.assertEqual(fleet_tui._truncate_word("abc", 1), "…")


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
        num_w, id_w, state_w, route_w = fleet_tui.FleetTuiApp._column_widths(
            columns, [summary], width
        )
        return chip._render_line(width, num_w, id_w, state_w, route_w)

    def test_row_shows_dot_number_word_actor_and_age_without_wrapping(self):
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
        self.assertEqual(summary["number"], 1)
        width = max(10, 80 - 2)
        line = self._row_line(summary, width)
        self.assertNotIn("\n", line)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertLessEqual(len(line), width)
        # dot, 1-based number, id, state word, actor, right-aligned age
        self.assertTrue(line.startswith("● 1 t-write writing worker1"), repr(line))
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
        self.assertTrue(line.startswith("● 1 t-ready ready"), repr(line))
        self.assertIn("1m ago", line)
        self.assertEqual(line[-8:], "  1m ago", repr(line))

    def test_row_without_reviewer_keeps_the_columns_aligned(self):
        now = self.NOW
        with_rev = {
            "id": "t-rev",
            "project": "p",
            "status": "reviewing",
            "created": 100.0,
            "attempts": [
                {"id": "w", "kind": "worker", "runner": "worker1", "provider": "vibe",
                 "started": 1900.0, "ended": 1950.0},
                {"id": "r", "kind": "review", "runner": "vivobook", "provider": "antigravity",
                 "started": 1960.0, "ended": None},
            ],
        }
        without_rev = {
            "id": "t-write",
            "project": "p",
            "status": "running",
            "created": 100.0,
            "attempts": [
                {"id": "w2", "kind": "worker", "runner": "worker1", "provider": "vibe",
                 "started": 1990.0, "ended": None},
            ],
        }
        width = 78
        summaries = [self._summary(with_rev, now), self._summary(without_rev, now)]
        # one shared column layout, exactly like the app renders the list
        columns = types.SimpleNamespace(ascii_only=False)
        num_w, id_w, state_w, route_w = fleet_tui.FleetTuiApp._column_widths(
            columns, summaries, width
        )

        def render(summary):
            chip = object.__new__(fleet_tui.TaskChip)
            chip.summary = summary
            chip.ascii_only = False
            return chip._render_line(width, num_w, id_w, state_w, route_w)

        line_rev = render(summaries[0])
        line_write = render(summaries[1])
        # both rows are one line of the same length; the reviewing row shows
        # the reviewer as the current actor, the writing row the writer
        self.assertEqual(len(line_rev), len(line_write))
        self.assertIn("vivobook", line_rev)
        self.assertIn("worker1", line_write)
        for line in (line_rev, line_write):
            self.assertNotIn("\n", line)
            self.assertRegex(line[-8:], r"^\s+\S.*ago$")


class TestDetailsAgeLines(unittest.TestCase):
    """DETAILS: ``#N <id>`` first line, ``age`` is the state age; ``running``
    only for a live attempt."""

    NOW = 2000.0

    def _lines(self, task, now=None, number=1):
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
            _number_by_task={summary["id"]: number},
            detail_panel_width=lambda: fleet_tui.DETAILS_WIDTH - 2,
            ascii_only=False,
            _apply_result=None,
            log_reader=None,
            _log_lines=lambda task_id, attempt_id=None: [],
            # the compact info line is pure formatting: no app state needed
            _task_info_line=lambda summary: fleet_tui._task_info_line(
                summary, "-", fleet_tui.DETAILS_WIDTH - 2
            ),
        )
        return fleet_tui.FleetTuiApp._task_lines(fake, summary["id"])

    def test_first_line_is_number_plus_id(self):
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
        lines = self._lines(task, number=3)
        self.assertEqual(lines[0], "#3 t-write", repr(lines[0]))
        state = [line for line in lines if line.startswith("state")]
        self.assertEqual(state, [fleet_tui._kv("state", "writing")], state)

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


class TestImagesFallback(unittest.TestCase):
    """The optional textual-image path: env override, terminal detection, and
    nothing ever raising when the package is missing."""

    def test_fleet_tui_images_env_forces_badge_path(self):
        with mock.patch.dict(os.environ, {"FLEET_TUI_IMAGES": "0"}):
            self.assertTrue(fleet_tui._images_env_forced_off())
        with mock.patch.dict(os.environ, {"FLEET_TUI_IMAGES": "1"}):
            self.assertFalse(fleet_tui._images_env_forced_off())
        with mock.patch.dict(os.environ):
            os.environ.pop("FLEET_TUI_IMAGES", None)
            self.assertFalse(fleet_tui._images_env_forced_off())

    #: A terminal that draws no images, with every variable that could name one
    #: cleared, so an inherited environment never decides what is asserted.
    CLEAN_GRAPHICS_ENV = {"TERM": "xterm", "TERM_PROGRAM": "", "LC_TERMINAL": "",
                          "KITTY_WINDOW_ID": "", "ITERM_SESSION_ID": "",
                          "ITERM_PROFILE": ""}

    def _detects(self, **extra):
        env = dict(self.CLEAN_GRAPHICS_ENV)
        env.update(extra)
        with mock.patch.dict(os.environ, env):
            return fleet_tui._terminal_reports_graphics()

    def _protocol(self, **extra):
        env = dict(self.CLEAN_GRAPHICS_ENV)
        env.update(extra)
        with mock.patch.dict(os.environ, env):
            return fleet_tui._terminal_graphics_protocol()

    def test_terminal_graphics_detection(self):
        self.assertTrue(self._detects(TERM="xterm-kitty"))
        self.assertTrue(self._detects(KITTY_WINDOW_ID="1"))
        self.assertFalse(self._detects(TERM_PROGRAM="vscode"))
        self.assertFalse(self._detects(TERM="xterm-256color"))

    def test_iterm2_is_detected_locally_and_over_ssh_and_tmux(self):
        """The iTerm2 bug: only TF_PROGRAM was asked, and ssh/tmux drops it."""
        self.assertTrue(self._detects(TERM_PROGRAM="iTerm.app"))
        self.assertTrue(self._detects(TERM_PROGRAM="iTerm2"))
        # over ssh or tmux TERM_PROGRAM is often gone; these survive
        self.assertTrue(self._detects(LC_TERMINAL="iTerm2"))
        self.assertTrue(self._detects(ITERM_SESSION_ID="w0t0p0:ABC-123"))
        self.assertTrue(self._detects(ITERM_PROFILE="Default"))
        self.assertEqual(self._protocol(LC_TERMINAL="iTerm2"), "iterm")
        self.assertEqual(self._protocol(TERM="xterm-kitty"), "kitty")
        self.assertEqual(self._protocol(), "")
        # a plain terminal is still badges, however it is spelled
        self.assertFalse(self._detects(TERM="screen-256color",
                                       TERM_PROGRAM="tmux"))

    def test_the_images_env_can_force_either_path(self):
        with mock.patch.dict(os.environ, {"FLEET_TUI_IMAGES": "1"}):
            self.assertTrue(fleet_tui._images_env_forced_on())
            self.assertFalse(fleet_tui._images_env_forced_off())
        with mock.patch.dict(os.environ, {"FLEET_TUI_IMAGES": "0"}):
            self.assertFalse(fleet_tui._images_env_forced_on())
            self.assertTrue(fleet_tui._images_env_forced_off())

    def test_a_forced_on_env_skips_an_undetected_terminal(self):
        """``FLEET_TUI_IMAGES=1`` is the fix for a terminal nothing detects."""
        clean = dict(self.CLEAN_GRAPHICS_ENV)
        clean.update({"FLEET_TUI_IMAGES": "1"})
        with mock.patch.dict(os.environ, clean):
            with mock.patch.object(fleet_tui, "textual_image", object()):
                with mock.patch.object(fleet_tui, "_logo_widget_class",
                                       lambda: object):
                    with mock.patch.object(fleet_tui, "_pil_available",
                                           lambda: True):
                        self.assertTrue(fleet_tui._images_supported())
        # ... and ``=0`` wins even on a graphics terminal
        forced_off = {"TERM": "xterm-kitty", "FLEET_TUI_IMAGES": "0"}
        with mock.patch.dict(os.environ, forced_off):
            with mock.patch.object(fleet_tui, "textual_image", object()):
                with mock.patch.object(fleet_tui, "_logo_widget_class",
                                       lambda: object):
                    with mock.patch.object(fleet_tui, "_pil_available",
                                           lambda: True):
                        self.assertFalse(fleet_tui._images_supported())

    def test_the_logo_widget_uses_the_real_textual_image_api(self):
        """``AutoImage`` first, then the per-protocol widgets of this terminal."""
        class AutoImage:
            pass

        class SixelImage:
            pass

        module = types.SimpleNamespace(AutoImage=AutoImage)
        with mock.patch.object(fleet_tui, "textual_image",
                               types.SimpleNamespace(widget=module)):
            self.assertIs(fleet_tui._logo_widget_base(), AutoImage)
            module.SixelImage = SixelImage
            del module.AutoImage
            # an iTerm2 release without the auto widget falls back to sixel,
            # which is the protocol iTerm2 actually draws
            with mock.patch.dict(os.environ, {"TERM": "xterm",
                                              "TERM_PROGRAM": "iTerm.app"}):
                self.assertIs(fleet_tui._logo_widget_base(), SixelImage)
            # a package with none of them is badges, never a bare glyph
            with mock.patch.object(fleet_tui, "textual_image",
                                   types.SimpleNamespace(widget=types.SimpleNamespace())):
                self.assertIsNone(fleet_tui._logo_widget_base())
                self.assertIsNone(fleet_tui._logo_widget_class())

    def test_a_placed_logo_has_an_explicit_non_zero_size(self):
        """A 0x0 widget renders nothing at all: the size is always set.

        ``offset_x``/``offset_y`` is the stub/legacy shape of a style object;
        the real Textual one (a single ``offset`` pair) is covered by the
        running-app test below.
        """

        class Styles:
            position = None
            width = 0
            height = 0
            offset_x = None
            offset_y = None

        widget = types.SimpleNamespace(styles=Styles())
        self.assertTrue(fleet_tui._place_logo(widget, 3, 7))
        self.assertEqual((widget.styles.width, widget.styles.height),
                         (fleet_tui.LOGO_WIDTH, fleet_tui.LOGO_HEIGHT))
        self.assertGreater(widget.styles.width, 0)
        self.assertGreater(widget.styles.height, 0)
        self.assertEqual((widget.styles.offset_x, widget.styles.offset_y), (3, 7))
        self.assertEqual(widget.styles.position, "absolute")
        # a style object with neither shape says so instead of guessing: the
        # caller keeps the text badge, so a bare glyph is never exposed
        class NoOffsets:
            position = None
            width = 0
            height = 0

        self.assertFalse(fleet_tui._place_logo(
            types.SimpleNamespace(styles=NoOffsets()), 0, 0))
        self.assertFalse(fleet_tui._place_logo(types.SimpleNamespace(), 0, 0))

    @unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
    def test_a_placed_logo_lands_on_the_real_textual_styles(self):
        """Real ``RenderStyles`` carries ``offset``/``position``/``overlay``.

        Asking for ``offset_x``/``offset_y`` -- attributes no real Textual has
        -- made ``_place_logo`` answer False on every terminal, which is why
        the logos never replaced the text badges on iTerm2 or kitty.
        """

        class LogoApp(fleet_tui.App):
            def compose(self):
                yield fleet_tui.Static(fleet_tui.Text("logo"), id="logo")

        async def _run():
            app = LogoApp()
            async with app.run_test(size=(40, 12)) as pilot:
                widget = app.query_one("#logo", fleet_tui.Static)
                # the real style object, with nothing monkey-patched onto it
                self.assertFalse(hasattr(widget.styles, "offset_x"))
                self.assertTrue(fleet_tui._place_logo(widget, 5, 3))
                await pilot.pause(0.02)
                self.assertEqual(
                    (float(widget.styles.offset.x.value),
                     float(widget.styles.offset.y.value)),
                    (5.0, 3.0),
                )
                self.assertEqual(str(widget.styles.position), "absolute")
                self.assertEqual(str(widget.styles.overlay), "screen")
                self.assertEqual(
                    (float(widget.styles.width.value),
                     float(widget.styles.height.value)),
                    (float(fleet_tui.LOGO_WIDTH), float(fleet_tui.LOGO_HEIGHT)),
                )
                # ... and the cells it claims are the cells it lands on
                region = widget.region
                self.assertEqual(
                    (region.x, region.y, region.width, region.height),
                    (5, 3, fleet_tui.LOGO_WIDTH, fleet_tui.LOGO_HEIGHT),
                )

        asyncio.run(_run())

    def test_the_tty_check_needs_both_streams(self):
        for stdin_tty, stdout_tty, expected in ((True, True, True),
                                                (True, False, False),
                                                (False, True, False)):
            with mock.patch.object(
                sys, "stdin",
                types.SimpleNamespace(isatty=lambda tty=stdin_tty: tty),
            ):
                with mock.patch.object(
                    sys, "stdout",
                    types.SimpleNamespace(isatty=lambda tty=stdout_tty: tty),
                ):
                    self.assertIs(fleet_tui._stdio_is_a_tty(), expected)
        # a stream without ``isatty`` is not a terminal either
        with mock.patch.object(sys, "stdin", types.SimpleNamespace()):
            self.assertFalse(fleet_tui._stdio_is_a_tty())

    def _prime(self, env=None, ascii_only=False, tty=True):
        """Run ``_prime_textual_image`` with a recorded widget-module import."""
        base = dict(self.CLEAN_GRAPHICS_ENV)
        base["FLEET_TUI_IMAGES"] = ""
        base.update(env or {})
        calls = []

        def fake_import():
            calls.append("widget")
            return types.SimpleNamespace(AutoImage=object)

        with mock.patch.dict(os.environ, base):
            with mock.patch.object(fleet_tui, "textual_image", object()):
                with mock.patch.object(fleet_tui, "_import_textual_image_widget",
                                       fake_import):
                    with mock.patch.object(fleet_tui, "_stdio_is_a_tty",
                                           lambda: tty):
                        primed = fleet_tui._prime_textual_image(
                            ascii_only=ascii_only)
        return primed, calls

    def test_textual_image_is_primed_before_the_app_runs(self):
        """``textual_image.widget`` must be imported before Textual owns the tty.

        The import probes the terminal for a graphics protocol; done later --
        from inside the running app, which is what the first logo sync does --
        the probe never gets its answer and every logo renders as text.
        """
        for env in ({"TERM": "xterm-kitty"}, {"TERM_PROGRAM": "iTerm.app"},
                    {"FLEET_TUI_IMAGES": "1"}):
            self.assertEqual(self._prime(env), (True, ["widget"]), env)

    def test_no_terminal_probe_where_none_can_work(self):
        # a pipe, CI, a unit test: never write an escape query to stdout
        self.assertEqual(self._prime({"TERM": "xterm-kitty"}, tty=False),
                         (False, []))
        # ``--ascii`` is a promise about the output: no images, no probe
        self.assertEqual(self._prime({"TERM": "xterm-kitty"}, ascii_only=True),
                         (False, []))
        # FLEET_TUI_IMAGES=0 forces the badge path, probe included
        self.assertEqual(
            self._prime({"TERM": "xterm-kitty", "FLEET_TUI_IMAGES": "0"}),
            (False, []))
        # a terminal that reports no graphics protocol
        self.assertEqual(self._prime({"TERM": "screen-256color"}), (False, []))
        # no textual-image at all
        with mock.patch.dict(os.environ, {"TERM": "xterm-kitty"}):
            with mock.patch.object(fleet_tui, "textual_image", None):
                with mock.patch.object(fleet_tui, "_stdio_is_a_tty",
                                       lambda: True):
                    self.assertFalse(fleet_tui._prime_textual_image())
        # an import that fails is still not fatal
        with mock.patch.dict(os.environ, {"TERM": "xterm-kitty"}):
            with mock.patch.object(fleet_tui, "textual_image", object()):
                with mock.patch.object(fleet_tui, "_stdio_is_a_tty",
                                       lambda: True):
                    with mock.patch.object(
                        fleet_tui, "_import_textual_image_widget",
                        mock.Mock(side_effect=ImportError("no widget")),
                    ):
                        self.assertFalse(fleet_tui._prime_textual_image())

    @unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
    def test_run_tui_primes_textual_image_before_app_run(self):
        """The prime happens on the real entry point, right before ``app.run``."""
        order = []

        def fake_prime(ascii_only=False):
            order.append(("prime", bool(ascii_only)))
            return True

        def fake_run(self):
            order.append(("run", bool(self.ascii_only)))

        with mock.patch.object(fleet_tui, "_prime_textual_image", fake_prime):
            with mock.patch.object(fleet_tui.FleetTuiApp, "run", fake_run):
                self.assertEqual(
                    fleet_tui.run_tui(_FakeClient(), projects_file=None,
                                      ascii_only=False,
                                      cache_dir=tempfile.mkdtemp(
                                          prefix="prime-cache-")),
                    0,
                )
        self.assertEqual(order, [("prime", False), ("run", False)])

    def test_logo_helpers_return_none_when_textual_image_missing(self):
        with mock.patch.object(fleet_tui, "textual_image", None):
            self.assertIsNone(fleet_tui._logo_widget_class())
            self.assertIsNone(fleet_tui._logo_renderable(object()))
            self.assertIsNone(fleet_tui._logo_renderable(None))

    def test_a_logo_image_is_the_image_itself(self):
        """``textual_image.widget`` takes the image, not a renderable wrapper.

        Wrapping it in ``textual_image.renderable.Image`` is what made the real
        widget constructor raise, and the badge fallback then hid it.
        """
        sentinel = object()
        wrapper = mock.Mock(side_effect=AssertionError("wrapped in a renderable"))
        with mock.patch.object(fleet_tui, "_logo_renderable", wrapper):
            with mock.patch.object(fleet_tui, "_provider_pil_image",
                                   lambda info, size=64: sentinel):
                self.assertIs(fleet_tui._logo_image("vibe"), sentinel)
                self.assertFalse(wrapper.called,
                                 "the logo image must not be wrapped")
            # a provider with no image stays no image (the badges stay on)
            with mock.patch.object(fleet_tui, "_provider_pil_image",
                                   lambda info, size=64: None):
                self.assertIsNone(fleet_tui._logo_image("vibe"))
        if PIL_IMAGE is not None:
            image = fleet_tui._logo_image("vibe")
            self.assertIsNotNone(image)
            self.assertIsInstance(image, PIL_IMAGE)
            # ... while the renderable wrapper is still a different object, for
            # a caller that really wants one
            renderable = fleet_tui._logo_renderable(image)
            if renderable is not None:
                self.assertIsNot(renderable, image)

    @unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
    def test_images_mode_and_sync_logos_never_raise(self):
        async def _run():
            with mock.patch.dict(os.environ, {"FLEET_TUI_IMAGES": "0"}):
                app = fleet_tui.FleetTuiApp(
                    client=_FakeClient(),
                    projects_file="/tmp/projects.json",
                    refresh=60.0,
                    clock=lambda: 2000.0,
                )
                async with app.run_test(size=(140, 44)) as pilot:
                    await pilot.pause(0.1)
                    # FLEET_TUI_IMAGES=0 forces the badge path
                    self.assertEqual(app._images_mode(), "badges")
                    await app._sync_logos()
                    await pilot.pause(0.05)
                    self.assertEqual(app._logo_widgets, {})
                    # the help panel documents the image fallback
                    help_text = app._help_text()
                    self.assertIn("images:", help_text)
                    self.assertIn("FLEET_TUI_IMAGES=0", help_text)
                    # badges are not drawn in the tag path: the provider's
                    # short coloured text tag is there instead
                    canvas = app.query_one("#graph")
                    plain = getattr(canvas.render(), "plain", "")
                    self.assertIn("vibe", plain)
                    self.assertIn("gemini", plain)
                    self.assertNotIn("◆", plain)
                    self.assertNotIn("✦", plain)

            # even with a graphics terminal, a missing textual_image is badges
            with mock.patch.dict(os.environ, {"TERM": "xterm-kitty"}):
                with mock.patch.object(fleet_tui, "textual_image", None):
                    app2 = fleet_tui.FleetTuiApp(
                        client=_FakeClient(),
                        projects_file="/tmp/projects.json",
                        refresh=60.0,
                        clock=lambda: 2000.0,
                    )
                    async with app2.run_test(size=(140, 44)) as pilot:
                        await pilot.pause(0.1)
                        self.assertEqual(app2._images_mode(), "badges")
                        await app2._sync_logos()
                        await pilot.pause(0.05)
                        self.assertEqual(app2._logo_widgets, {})
                        # even on a graphics terminal, a missing textual_image
                        # means the readable tag, not a bare glyph
                        plain = getattr(app2.query_one("#graph").render(), "plain", "")
                        self.assertIn("vibe", plain)
                        self.assertIn("gemini", plain)
                        self.assertNotIn("◆", plain)

        asyncio.run(_run())


class _SlowClient:
    """A fake queue client whose calls sleep ~``delay`` seconds and count
    every call (per method), so tests can see exactly what the background
    fetcher did and when."""

    def __init__(self, now=2000.0, delay=0.5):
        self._tasks, self._runners, self._projects = _sample_snapshot(now)
        self.delay = float(delay)
        self.fail = False
        self._lock = threading.Lock()
        self.calls = []

    def _record(self, label):
        with self._lock:
            self.calls.append(label)
        if self.fail:
            raise RuntimeError("slow client failure: %s" % label)
        time.sleep(self.delay)

    def status(self):
        self._record("status")
        return list(self._tasks)

    def list_runners(self):
        self._record("runners")
        return list(self._runners)

    def list_projects(self):
        self._record("projects")
        return list(self._projects)

    def count(self, label=None):
        with self._lock:
            if label is None:
                return len(self.calls)
            return list(self.calls).count(label)


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiBackgroundRefresh(unittest.TestCase):
    """The UI thread never waits on the network: cache-first paint, one
    single-flight background fetcher, local ``f``/``p``, no pileup, and a
    ``stale`` age after a failed refresh."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_dir = self._tmp.name
        self._env = mock.patch.dict(
            os.environ, {"FLEET_TUI_CACHE_DIR": self.cache_dir}
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _seed_cache(self, fetched_at=1988.0, now=2000.0):
        tasks, runners, projects = _sample_snapshot(now)
        self.assertTrue(
            fleet_tui_cache.save_snapshot(
                self.cache_dir, tasks, runners, projects, fetched_at
            )
        )
        return tasks, runners, projects

    def _summary_plain(self, app):
        renderable = app.query_one("#summary").render()
        return getattr(renderable, "plain", str(renderable))

    def _app(self, client, **kwargs):
        kwargs.setdefault("projects_file", "/tmp/projects.json")
        kwargs.setdefault("refresh", 60.0)
        kwargs.setdefault("clock", lambda: 2000.0)
        kwargs.setdefault(
            "log_reader", lambda tid, aid=None: ["tail line for %s" % tid]
        )
        return fleet_tui.FleetTuiApp(client=client, **kwargs)

    async def _wait_until(self, pilot, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
            await pilot.pause(0.01)
        return predicate()

    def test_paints_from_cache_before_the_client_returns(self):
        async def _run():
            self._seed_cache(fetched_at=1988.0)
            client = _SlowClient(delay=0.5)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.05)
                # the first client call has started but is still sleeping
                self.assertTrue(
                    await self._wait_until(pilot, lambda: client.count("status") == 1)
                )
                # the cache paint happened in on_mount, before any network
                # call returned
                self.assertGreaterEqual(len(app.query(fleet_tui.TaskChip)), 1)
                self.assertEqual(app._updated_ts, 1988.0)
                self.assertIn("updated 12s ago", self._summary_plain(app))
                self.assertLess(client.count(), 3)
                await pilot.pause(2.5)
                # the background fetch finished and replaced the cache view
                self.assertEqual(client.count(), 3)
                self.assertEqual(app._updated_ts, 2000.0)
                self.assertGreaterEqual(len(app.query(fleet_tui.TaskChip)), 1)
                self.assertIn("updated 0s ago", self._summary_plain(app))
                # ... and the snapshot was rewritten with the fresh data
                snapshot = fleet_tui_cache.load_snapshot(self.cache_dir)
                self.assertIsNotNone(snapshot)
                self.assertEqual(snapshot["fetched_at"], 2000.0)
                self.assertEqual(len(snapshot["tasks"]), 3)

        asyncio.run(_run())

    def test_empty_cache_paints_empty_state_and_shows_updated_dash(self):
        async def _run():
            client = _SlowClient(delay=0.5)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.05)
                # empty state painted immediately, before the first load
                self.assertEqual(len(app.query(fleet_tui.TaskChip)), 0)
                self.assertIsNone(app._updated_ts)
                self.assertIn("updated -", self._summary_plain(app))
                await pilot.pause(2.5)
                self.assertGreaterEqual(len(app.query(fleet_tui.TaskChip)), 1)
                self.assertEqual(app._updated_ts, 2000.0)
                self.assertIn("updated 0s ago", self._summary_plain(app))

        asyncio.run(_run())

    def test_click_during_in_flight_fetch_updates_details_without_waiting(self):
        async def _run():
            self._seed_cache(fetched_at=1990.0)
            client = _SlowClient(delay=0.5)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.05)
                # the first client call is still sleeping
                self.assertTrue(
                    await self._wait_until(pilot, lambda: client.count("status") == 1)
                )
                self.assertLess(client.count(), 3)
                row = app.query_one("#task-t-rev")
                started = time.monotonic()
                await pilot.click(row)
                await self._wait_until(pilot, lambda: "t-rev" in app.detail_text())
                elapsed = time.monotonic() - started
                self.assertIn("t-rev", app.detail_text())
                self.assertIn("tail line for t-rev", app.detail_text())
                # The point is that the click never waits for the (0.5 s)
                # fetch; 400 ms keeps that meaning while staying robust when
                # the box is busy with another suite.
                self.assertLess(elapsed, 0.40, "click-to-details took %.3fs" % elapsed)
                # the fake client was still in its first (sleeping) call
                self.assertLess(client.count(), 3)
                await pilot.pause(2.5)

        asyncio.run(_run())

    def test_f_and_p_rederive_locally_without_any_client_call(self):
        async def _run():
            client = _SlowClient(delay=0.05)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(1.0)
                self.assertEqual(client.count(), 3)  # the mount fetch finished
                self.assertEqual(app.state_filter, "running")
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertEqual(len(app.query(fleet_tui.TaskChip)), 2)

                await pilot.press("f")
                await pilot.pause(0.1)
                self.assertEqual(app.state_filter, "recent")
                self.assertEqual(client.count(), 3)  # no new client call

                await pilot.press("f")
                await pilot.pause(0.1)
                self.assertEqual(app.state_filter, "all")
                self.assertGreaterEqual(len(app.query("#task-t-ready")), 1)
                self.assertEqual(len(app.query(fleet_tui.TaskChip)), 3)
                self.assertEqual(client.count(), 3)

                await pilot.press("p")
                await pilot.pause(0.1)
                self.assertEqual(app.active_project, "agent-orchestrator")
                self.assertEqual(client.count(), 3)
                # the project change really re-derived the rows locally
                self.assertEqual(len(app.query("#task-t-ready")), 0)
                self.assertGreaterEqual(len(app.query("#task-t-rev")), 1)

        asyncio.run(_run())

    def test_two_ticks_during_one_slow_fetch_produce_one_client_call(self):
        async def _run():
            client = _SlowClient(delay=0.5)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.05)
                self.assertTrue(
                    await self._wait_until(pilot, lambda: client.count("status") == 1)
                )
                # the mount fetch is in flight: two refresh ticks now
                app._on_refresh_timer()
                app._on_refresh_timer()
                await pilot.pause(2.5)
                # both ticks were dropped: exactly one fetch cycle ran, so
                # status was called exactly once (no pileup)
                self.assertEqual(client.count("status"), 1)
                self.assertEqual(client.count(), 3)

        asyncio.run(_run())

    def test_failed_client_keeps_last_good_data_and_marks_age_stale(self):
        async def _run():
            client = _SlowClient(delay=0.05)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(1.0)
                self.assertEqual(client.count(), 3)
                self.assertEqual(app._updated_ts, 2000.0)
                self.assertFalse(app._updated_stale)
                rows_before = sorted(r.task_id for r in app.query(fleet_tui.TaskChip))

                client.fail = True
                await app._rebuild()
                await pilot.pause(0.2)
                # the last good data is still on screen ...
                self.assertEqual(
                    sorted(r.task_id for r in app.query(fleet_tui.TaskChip)),
                    rows_before,
                )
                # ... the old timestamp is kept and marked stale ...
                self.assertEqual(app._updated_ts, 2000.0)
                self.assertTrue(app._updated_stale)
                summary = self._summary_plain(app)
                self.assertIn("updated", summary)
                self.assertIn("stale", summary)
                self.assertIn("refresh error", app._status_text)
                # ... and the failed fetch ran exactly one cycle (all three
                # calls), never an extra one on top of it
                self.assertEqual(client.count(), 6)

                # a later good refresh clears the stale mark
                client.fail = False
                await app._rebuild()
                await pilot.pause(0.2)
                self.assertFalse(app._updated_stale)
                self.assertNotIn("stale", self._summary_plain(app))
                self.assertEqual(client.count(), 9)

        asyncio.run(_run())

    def test_updated_age_visible_at_100x30_and_80x24(self):
        async def _run():
            self._seed_cache(fetched_at=1988.0)
            client = _SlowClient(delay=0.5)
            for size in ((100, 30), (80, 24)):
                # the previous app's successful fetch rewrites the cache with
                # "now", so seed the old timestamp again for every size
                self._seed_cache(fetched_at=1988.0)
                app = self._app(client)
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.05)
                    plain = self._summary_plain(app)
                    self.assertIn("updated 12s ago", plain)
                    # the age is the tail of the line, never dropped
                    self.assertIn("12s ago", plain[-24:])
                    await pilot.pause(2.5)

        asyncio.run(_run())


# ----------------------------------------------------------------------
# Cockpit fakes and helpers (conversations + chat screens)
# ----------------------------------------------------------------------


class _FakeCockpit:
    """Programmable stand-in for ``fleet_cockpit_client.CockpitClient``.

    The same seven methods, a recorded call list (each entry is
    ``(name, args, thread_id)``), programmable errors per method, an optional
    gate that blocks ``send_message`` until an ``asyncio.Event`` is set, and
    canned replies.
    """

    def __init__(self, now=2000.0, projects=None):
        self.now = float(now)
        self.calls = []
        if projects is None:
            projects = [
                {"name": "alpha", "repo": "alpha", "url": None, "kind": "git",
                 "ready": True, "conversations": 0},
                {"name": "beta", "repo": "beta", "url": None, "kind": "git",
                 "ready": True, "conversations": 0},
            ]
        self.projects = [dict(p) for p in projects]
        self.conversations = {}
        self.messages = {}
        self.tasks = {}
        # The live agents panel: the agents each conversation answers with, and
        # the log each agent's own id answers with.
        self.agents = {}
        self.agent_logs = {}
        self.agent_log_errors = {}
        self.errors = {}
        self.send_gate = None
        self.create_gate = None
        self.turn_gate = None
        self.turns = {}
        self.send_replies = []
        # Presence: what the chat screen told the server it was looking at
        # (None means "not watching anything"), and the stop requests it made.
        self.viewing = None
        self.viewing_calls = []
        self.stop_calls = []
        # The usage dict the finished reply carries (an older server puts a
        # turn's figures on the message only) and whether this server answers
        # the turn inline instead of accepting it with a 202.
        self.reply_usage = None
        self.sync_send_reply = False
        self.pending_actions = {}
        self._next_pending = 0
        self._next_id = 1
        # machines (pause/resume)
        self.machines = [
            {"runner": "vivobook", "arch": "amd64", "online": True, "paused": False,
             "roles": ["work", "review"], "health": {"ok": True}, "provider": "vibe"},
            {"runner": "worker1", "arch": "arm64", "online": True, "paused": False,
             "roles": ["work"], "health": {"ok": True}, "provider": "claude"},
        ]
        self.machine_pendings = {}
        self._next_machine_pending = 0
        # The usage object each conversation's answer carries (the server's
        # honest spending/context/quota figures), by conversation id.
        self.usages = {}
        # The boss conversation's pending plain-words cards, by conversation.
        self.confirms = {}
        self._next_confirm = 0
        # The autonomous boss watcher's own status (None means "no such call
        # answered"), and a switch that makes the whole server unreachable, as
        # a restart does: every call then raises a status-0 CockpitError.
        self.boss_auto = None
        self.offline = False
        self.project_warning = None
        self.repo_warning = None
        # Which provider/model/effort each role runs on: the server's own
        # catalog plus the two scopes (global defaults, project overrides). A
        # save gate holds a PUT in flight, like a slow server.
        self.ai_catalog = fleet_ai_config.load_catalog()
        self.ai_defaults = fleet_ai_config.default_settings()["defaults"]
        self.ai_projects = {}
        self.save_gate = None

    def _record(self, name, args):
        self.calls.append((name, tuple(args), threading.get_ident()))

    def _maybe_raise(self, name):
        if self.offline:
            # A cockpit that is restarting: nothing answers at all (status 0),
            # exactly what a refused/reset connection looks like.
            raise fleet_tui.CockpitError(0, "connection refused (%s)" % name)
        error = self.errors.get(name)
        if not error:
            return
        if isinstance(error, list):
            if len(error) > 1:
                raise error.pop(0)
            raise error[0]
        raise error

    def boss_auto_status(self):
        """The autonomous boss watcher's status (None when not configured)."""
        self._record("boss_auto_status", ())
        self._maybe_raise("boss_auto_status")
        return dict(self.boss_auto) if isinstance(self.boss_auto, dict) else None

    def calls_of(self, name):
        return [call for call in self.calls if call[0] == name]

    def add_conversation(self, conversation, messages=None, tasks=None):
        cid = str(conversation.get("id"))
        self.conversations[cid] = dict(conversation)
        self.messages[cid] = [dict(m) for m in (messages or [])]
        self.tasks[cid] = list(tasks or [])

    def set_usage(self, conversation_id, usage):
        """The usage object this conversation's answer carries (as the server
        builds it: spent tokens, the current session's context, quotas)."""
        self.usages[str(conversation_id)] = dict(usage or {})

    def health(self):
        self._record("health", ())
        self._maybe_raise("health")
        return {"ok": True}

    def list_projects(self):
        self._record("list_projects", ())
        self._maybe_raise("list_projects")
        return [dict(p) for p in self.projects]

    def add_project(self, name, url=None):
        self._record("add_project", (name, url))
        self._maybe_raise("add_project")
        return self._new_project(name, url)

    def create_project(self, name, urls=None):
        """The TUI's create path: POST /v1/projects with the name and urls.

        ``urls`` is None (a local project), one url or a list of them (one
        project holding one repository per url).
        """
        self._record("create_project", (name, urls))
        self._maybe_raise("create_project")
        # A closed gate holds the POST in flight (a slow git-clone create).
        gate = self.create_gate
        if gate is not None:
            gate.wait(5.0)
        return self._new_project(name, urls)

    def _new_project(self, name, urls):
        project = {"name": str(name), "repo": str(name), "url": urls, "kind": "git",
                   "ready": True, "conversations": 0}
        self.projects.append(dict(project))
        result = dict(project)
        if self.project_warning:
            result["warning"] = self.project_warning
        return result

    def add_project_repo(self, project, url):
        """Add one repository to a project: POST /v1/projects/{name}/repos."""
        self._record("add_project_repo", (project, url))
        self._maybe_raise("add_project_repo")
        repo = {"name": "%s-extra" % project, "path": "/r/%s-extra" % project,
                "url": url, "origin": url, "upstream": url}
        for entry in self.projects:
            if entry.get("name") == project:
                entry["repos"] = list(entry.get("repos") or []) + [dict(repo)]
                result = {"project": dict(entry), "repo": dict(repo), "registered": True}
                if self.repo_warning:
                    result["warning"] = self.repo_warning
                return result
        result = {"project": {"name": str(project), "repos": [dict(repo)]},
                  "repo": dict(repo), "registered": True}
        if self.repo_warning:
            result["warning"] = self.repo_warning
        return result

    def remove_project_repo(self, project, repo):
        """Unlink one repository: the folder stays on the server's disk."""
        self._record("remove_project_repo", (project, repo))
        self._maybe_raise("remove_project_repo")
        for entry in self.projects:
            if entry.get("name") == project:
                entry["repos"] = [candidate for candidate in entry.get("repos") or []
                                  if candidate.get("name") != repo]
                return dict(entry)
        return {"name": str(project), "repos": []}

    def list_conversations(self, project=None):
        self._record("list_conversations", (project,))
        self._maybe_raise("list_conversations")
        return [
            dict(conv) for conv in self.conversations.values()
            if project is None or conv.get("project") == project
        ]

    def create_conversation(self, project, message=None, pinned=False, async_=False):
        """Create a conversation. ``async_`` is the server's 202 shape: the
        first turn is registered as live, so the chat screen opens onto
        ``thinking... (step N)`` and the reply lands when ``turn_gate`` is set
        (immediately when the test set no gate)."""
        self._record("create_conversation", (project, message, bool(async_)))
        self._maybe_raise("create_conversation")
        cid = "c%d" % self._next_id
        self._next_id += 1
        messages = []
        if message and not async_:
            messages = [
                {"role": "you", "text": str(message), "ts": self.now,
                 "stopped": None, "usage": None},
                {"role": "assistant", "text": "reply to: %s" % message,
                 "ts": self.now, "stopped": None, "usage": None},
            ]
        conv = {
            "id": cid,
            "project": str(project),
            "title": str(message or "new conversation")[:60],
            "created": self.now,
            "last_activity": self.now,
            "message_count": len(messages),
        }
        self.conversations[cid] = conv
        self.messages[cid] = messages
        self.tasks[cid] = []
        if message and async_:
            gate = self.turn_gate or threading.Event()
            if self.turn_gate is None:
                gate.set()
            self.turns[cid] = {"text": str(message), "step": 0, "gate": gate,
                               "reply": "reply to: %s" % message}
            return {"conversation": dict(conv), "reply": None, "pending": True,
                    "turn": self.turn_view(cid)}
        reply = dict(messages[-1]) if messages else None
        return {"conversation": dict(conv), "reply": reply}

    # -- the boss's plain-words confirm card -------------------------------

    def add_confirm(self, conversation_id, summary, kind="restart", details=None):
        """A pending card, as the server publishes it on the conversation."""
        self._next_confirm += 1
        card = {
            "id": "%032x" % self._next_confirm,
            "kind": kind,
            "summary": summary,
            "details": dict(details or {}),
            "status": "pending",
            "created": self.now,
            "expires_in": 600,
        }
        self.confirms[str(conversation_id)] = card
        return dict(card)

    def confirm_view(self, conversation_id):
        card = self.confirms.get(str(conversation_id))
        if card is None or card.get("status") != "pending":
            return None
        return dict(card)

    def resolve_confirm(self, conversation_id, confirm_id, decision):
        self._record("resolve_confirm", (conversation_id, confirm_id, decision))
        self._maybe_raise("resolve_confirm")
        cid = str(conversation_id)
        card = self.confirms.get(cid)
        if card is None or card.get("id") != str(confirm_id):
            raise fleet_tui.CockpitError(404, "unknown or expired confirmation")
        if card.get("status") != "pending":
            raise fleet_tui.CockpitError(409, "this confirmation is already resolved")
        if decision not in ("approve", "cancel"):
            raise fleet_tui.CockpitError(400, "decision must be approve or cancel")
        card["status"] = "approved" if decision == "approve" else "cancelled"
        return {"ok": True, "status": card["status"], "confirm": None}

    # -- AI settings (provider/model/effort per role) -------------------------

    def ai_settings_view(self):
        """The answer shape of GET/PUT /v1/settings/ai, from the live fake."""
        defaults = {role: dict(triple)
                    for role, triple in self.ai_defaults.items()}
        projects = {name: {role: dict(triple) for role, triple in overrides.items()}
                    for name, overrides in self.ai_projects.items()}
        effective = {"global": {role: dict(triple) for role, triple in defaults.items()}}
        names = [str(p.get("name")) for p in self.projects] + list(projects)
        for name in names:
            block = {}
            for role in fleet_ai_config.ROLES:
                block[role] = dict(projects.get(name, {}).get(role) or defaults[role])
            effective.setdefault(name, block)
        return {"catalog": self.ai_catalog, "defaults": defaults,
                "projects": projects, "effective": effective}

    def get_ai_settings(self):
        self._record("get_ai_settings", ())
        self._maybe_raise("get_ai_settings")
        return self.ai_settings_view()

    def put_ai_settings(self, roles, scope="global", project=None):
        self._record("put_ai_settings", (roles, scope, project))
        self._maybe_raise("put_ai_settings")
        gate = self.save_gate
        if gate is not None:
            gate.wait(5.0)
        if scope == "global":
            for role, triple in (roles or {}).items():
                if triple is not None:
                    self.ai_defaults[role] = dict(triple)
        else:
            overrides = self.ai_projects.setdefault(str(project), {})
            for role, triple in (roles or {}).items():
                if triple is None:
                    overrides.pop(role, None)
                else:
                    overrides[role] = dict(triple)
            if not overrides:
                self.ai_projects.pop(str(project), None)
        return self.ai_settings_view()

    def get_conversation(self, conversation_id):
        self._record("get_conversation", (conversation_id,))
        self._maybe_raise("get_conversation")
        cid = str(conversation_id)
        conv = self.conversations.get(cid)
        if conv is None:
            raise fleet_tui.CockpitError(404, "no such conversation: %s" % cid)
        entry = self.turns.get(cid)
        if entry is not None:
            if entry["gate"].is_set():
                conv = self._finish_turn(cid, entry["text"], conv,
                                         reply_text=entry.get("reply"))["conversation"]
            else:
                # one poll, one step: the live counter moves while it runs
                entry["step"] += 1
        return {
            "conversation": dict(conv),
            "messages": [dict(m) for m in self.messages.get(cid, [])],
            "tasks": [dict(t) for t in self.tasks.get(cid, [])],
            "agents": [dict(a) for a in self.agents.get(cid, [])],
            "turn": self.turn_view(cid),
            "confirm": self.confirm_view(cid),
            "usage": dict(self.usages.get(cid) or {}),
        }

    # -- the live agents panel ---------------------------------------------

    def add_agents(self, conversation_id, agents):
        """The agents this conversation's answer carries (as the server does)."""
        self.agents[str(conversation_id)] = [dict(agent) for agent in agents]

    def add_agent_log(self, conversation_id, agent_id, lines, running=False):
        self.agent_logs[(str(conversation_id), str(agent_id))] = {
            "lines": list(lines), "running": bool(running)}

    def agent_log(self, conversation_id, agent_id):
        """``agent_log`` as the client answers it: the canned log of that agent.

        A queued log may answer ``running`` and then stop being running, like a
        real agent finishing while its log modal is open.
        """
        self._record("agent_log", (conversation_id, agent_id))
        self._maybe_raise("agent_log")
        key = (str(conversation_id), str(agent_id))
        error = self.agent_log_errors.get(key)
        if error is not None:
            raise error
        entry = self.agent_logs.get(key)
        if entry is None:
            raise fleet_tui.CockpitError(404, "unknown agent")
        agent = next((a for a in self.agents.get(str(conversation_id), [])
                      if str(a.get("id")) == str(agent_id)), {})
        return {
            "agent_id": str(agent_id),
            "role": agent.get("role") or "chat",
            "provider": agent.get("provider") or "",
            "model": agent.get("model") or "",
            "effort": agent.get("effort") or "",
            "machine": agent.get("machine") or "",
            "status": agent.get("status") or "running",
            "running": entry["running"],
            "lines": list(entry["lines"]),
        }

    def set_viewing(self, conversation_id, watching=True):
        """The TUI's presence report: which chat is on screen right now."""
        self._record("set_viewing", (conversation_id, bool(watching)))
        self.viewing_calls.append((conversation_id, bool(watching)))
        self.viewing = str(conversation_id) if watching and conversation_id else None
        return {"ok": True, "watching": bool(watching)}

    def stop_turn(self, conversation_id):
        """POST /v1/conversations/{id}/stop: end the live turn, if any.

        The server stores the stopped turn's own transcript row, so the fake
        does too: the user's message stays exactly where it was, and the stop
        is visible as a stopped assistant row.
        """
        self._record("stop_turn", (conversation_id,))
        self._maybe_raise("stop_turn")
        cid = str(conversation_id)
        conv = self.conversations.get(cid)
        if conv is None:
            raise fleet_tui.CockpitError(404, "no such conversation: %s" % cid)
        entry = self.turns.pop(cid, None)
        self.stop_calls.append(cid)
        if entry is None:
            return {"stopped": False, "turn": None}
        self.messages.setdefault(cid, []).append(
            {"role": "assistant", "text": "stopped by you", "ts": self.now,
             "stopped": True, "usage": None})
        conv = dict(conv)
        conv["message_count"] = len(self.messages[cid])
        self.conversations[cid] = conv
        return {"stopped": True, "turn": None}

    def send_message(self, conversation_id, text, async_=False):
        """Submit a message. ``async_`` is the server's 202 shape: the turn is
        registered as live and every ``get_conversation`` poll advances its
        step counter until ``turn_gate`` is set, when the reply lands.

        Like the real server, the human's message is stored the moment the turn
        starts, so it survives a repaint, a poll and a stop.
        """
        self._record("send_message", (conversation_id, text, bool(async_)))
        self._maybe_raise("send_message")
        cid = str(conversation_id)
        conv = self.conversations.get(cid)
        if conv is None:
            raise fleet_tui.CockpitError(404, "no such conversation: %s" % cid)
        if async_ and not self.sync_send_reply:
            gate = self.turn_gate or threading.Event()
            if self.turn_gate is None:
                gate.set()
            # Persisted at turn start, exactly as the server does it.
            self.messages.setdefault(cid, []).append(
                {"role": "you", "text": str(text), "ts": self.now,
                 "stopped": None, "usage": None})
            self.turns[cid] = {"text": str(text), "step": 0, "gate": gate}
            return {"pending": True, "turn": self.turn_view(cid),
                    "conversation": dict(conv)}
        gate = self.send_gate
        if gate is not None:
            deadline = time.monotonic() + 5.0
            while not gate.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
        return self._finish_turn(cid, str(text), conv)

    def turn_view(self, conversation_id):
        entry = self.turns.get(str(conversation_id))
        if entry is None:
            return None
        view = {"thinking": True, "step": entry["step"], "started_at": self.now,
                "updated": self.now}
        started = entry.get("started_at")
        if started is not None:
            # A test that wants to watch the elapsed clock move pins the
            # turn's own start: the live line then counts from it, tick after
            # tick, exactly as it does against a real server's clock.
            view["started_at"] = started
            view["elapsed"] = max(0.0, self.now - started)
        return view

    def _finish_turn(self, cid, text, conv=None, reply_text=None):
        conv = self.conversations.get(cid) if conv is None else conv
        if reply_text is None and self.send_replies:
            reply_text = self.send_replies.pop(0)
        if reply_text is None:
            reply_text = "pong: %s" % text
        reply = {"role": "assistant", "text": reply_text, "ts": self.now,
                 "stopped": None,
                 "usage": dict(self.reply_usage)
                 if isinstance(self.reply_usage, dict) else None}
        rows = self.messages.setdefault(cid, [])
        # A message already stored at turn start is not stored again; a
        # synchronous send (which had no live turn) is stored here.
        if not any(row.get("role") == "you" and row.get("text") == text
                   for row in rows):
            rows.append({"role": "you", "text": text, "ts": self.now,
                         "stopped": None, "usage": None})
        rows.append(reply)
        conv = dict(conv)
        conv["message_count"] = len(self.messages[cid])
        conv["last_activity"] = self.now
        self.conversations[cid] = conv
        self.turns.pop(cid, None)
        return {"message": dict(reply), "conversation": conv,
                "usage": dict(self.usages.get(cid) or {})}

    # -- task actions (prepare / confirm / abort / log) -----------------------

    def prepare_action(self, task_id, action, note=None):
        self._record("prepare_action", (task_id, action, note))
        self._maybe_raise("prepare_action")
        self._next_pending += 1
        pending = "%064x" % self._next_pending
        if action == "note-requeue":
            summary = "note-requeue %s with note: %s" % (
                task_id, " ".join(str(note or "").split()))
        else:
            summary = "%s %s" % (action, task_id)
        self.pending_actions[pending] = (str(task_id), action, note)
        return {"pending": pending, "expires_in": 120, "summary": summary}

    def confirm_action(self, task_id, pending):
        self._record("confirm_action", (task_id, pending))
        self._maybe_raise("confirm_action")
        entry = self.pending_actions.get(pending)
        if entry is None or entry[0] != str(task_id):
            raise fleet_tui.CockpitError(409, "unknown or expired pending action")
        del self.pending_actions[pending]
        action = entry[1]
        result = ({"cancelled": task_id} if action == "cancel"
                  else {"requeued": task_id} if action == "requeue"
                  else {"submitted": "%s-r3" % task_id, "cancelled": task_id})
        return {"ok": True, "action": action, "task_id": task_id, "result": result}

    def abort_action(self, task_id, pending):
        self._record("abort_action", (task_id, pending))
        self._maybe_raise("abort_action")
        self.pending_actions.pop(pending, None)
        return {"ok": True}

    def task_log(self, task_id):
        self._record("task_log", (task_id,))
        self._maybe_raise("task_log")
        return {"log": "log line A for %s\nlog line B for %s" % (task_id, task_id),
                "truncated": False}

    # -- machines (pause / resume, same prepare/confirm handshake) -----------

    def _machine(self, runner):
        for machine in self.machines:
            if machine.get("runner") == runner:
                return machine
        return None

    def list_machines(self):
        self._record("list_machines", ())
        self._maybe_raise("list_machines")
        return [dict(m) for m in self.machines]

    def prepare_machine_action(self, runner, action):
        self._record("prepare_machine_action", (runner, action))
        self._maybe_raise("prepare_machine_action")
        self._next_machine_pending += 1
        pending = "%064x" % (1000 + self._next_machine_pending)
        if action == "pause":
            summary = "pause %s (no new work; a running attempt finishes)" % runner
        else:
            summary = "resume %s (takes new work again)" % runner
        self.machine_pendings[pending] = (str(runner), action)
        return {"pending": pending, "expires_in": 120, "summary": summary}

    def confirm_machine_action(self, runner, pending):
        self._record("confirm_machine_action", (runner, pending))
        self._maybe_raise("confirm_machine_action")
        entry = self.machine_pendings.get(pending)
        if entry is None or entry[0] != str(runner):
            raise fleet_tui.CockpitError(409, "unknown or expired pending action")
        del self.machine_pendings[pending]
        action = entry[1]
        machine = self._machine(runner)
        was_paused = bool((machine or {}).get("paused"))
        paused = action == "pause"
        if machine is not None:
            machine["paused"] = paused
        return {"ok": True, "action": action, "runner": runner,
                "paused": paused, "changed": paused != was_paused}

    def abort_machine_action(self, runner, pending):
        self._record("abort_machine_action", (runner, pending))
        self._maybe_raise("abort_machine_action")
        self.machine_pendings.pop(pending, None)
        return {"ok": True}


class _SyncReplyCockpit(_FakeCockpit):
    """A server that answers ``POST .../messages`` with the finished message.

    An older (synchronous) cockpit returns ``{"message": ...}`` and no live
    ``turn``; the chat screen must paint that reply as its own message block,
    copy button and all.
    """

    def send_message(self, conversation_id, text, async_=False):
        self._record("send_message", (conversation_id, text, bool(async_)))
        self._maybe_raise("send_message")
        cid = str(conversation_id)
        conv = self.conversations.get(cid)
        if conv is None:
            raise fleet_tui.CockpitError(404, "no such conversation: %s" % cid)
        return self._finish_turn(cid, str(text), conv)


def _cockpit_conversation(cid, project, title, age_s, now=2000.0, message_count=1,
                          total_tokens=0, model="mistral-large-4", ai=None):
    conversation = {
        "id": cid,
        "project": project,
        "title": title,
        "created": now - age_s,
        "last_activity": now - age_s,
        "message_count": message_count,
        "total_tokens": total_tokens,
        "model": model,
    }
    if ai is not None:
        # The boss triple in force, as the cockpit resolves it per answer.
        conversation["ai"] = dict(ai)
    return conversation


def _widget_plain(widget):
    renderable = widget.render()
    plain = getattr(renderable, "plain", None)
    return plain if isinstance(plain, str) else str(renderable)


async def _until(pilot, predicate, timeout=3.0):
    """Poll ``predicate`` with short pauses until it holds (or the timeout)."""
    deadline = time.monotonic() + timeout
    while True:
        await pilot.pause(0.02)
        try:
            if predicate():
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            try:
                return bool(predicate())
            except Exception:
                return False


def _fetch_idle(app):
    """True once the dashboard's single-flight background fetch has finished.

    ``FleetTuiApp`` never uses Textual workers: the one background fetch is an
    ``asyncio`` task (``app._fetch_task``) that makes the client calls in a
    thread and applies -- and paints -- the result on the UI loop.  The startup
    paint can come from the local snapshot cache instead, so a row count alone
    does not prove the startup client calls are over.
    """
    task = getattr(app, "_fetch_task", None)
    return task is not None and task.done()


async def _until_sleep(predicate, timeout=3.0):
    """Like ``_until``, but polls with plain sleeps.

    Used while a ``pilot.press`` task is still blocked in the screen's message
    queue (``pilot.pause`` would wait for that same queue and never return).
    """
    deadline = time.monotonic() + timeout
    while True:
        await asyncio.sleep(0.02)
        try:
            if predicate():
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            try:
                return bool(predicate())
            except Exception:
                return False


def _screen_plain(app):
    parts = []
    for widget in app.screen.query("*"):
        try:
            parts.append(_widget_plain(widget))
        except Exception:
            pass
    return "\n".join(parts)


def _chat_lines(app):
    try:
        log = app.screen.query_one("#chat-log")
    except Exception:
        return []
    try:
        lines = [_widget_plain(row) for row in log.query(".chat-msg")]
    except Exception:
        lines = []
    try:
        thinking = app.screen.query_one("#chat-thinking")
        if getattr(thinking, "display", False):
            text = _widget_plain(thinking).strip()
            if text:
                lines.append(text)
    except Exception:
        pass
    return lines


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
def _painted_text(app):
    """What the compositor would paint right now, not the widgets' own text."""
    strips = app.screen._compositor.render_strips()
    return "\n".join(strip.text for strip in strips)


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiCockpit(unittest.TestCase):
    """The cockpit half of the TUI: ``c`` conversations, chat, the status line."""

    @staticmethod
    def _app(cockpit=None, project="all", **kwargs):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
            project=project,
            **kwargs,
        )

    async def _open_chat(self, pilot, app, cockpit, rows=1):
        """Fleet view -> ``v`` -> the conversation list -> Enter -> ChatScreen."""
        await pilot.press("v")
        self.assertTrue(
            await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen))
        )
        self.assertTrue(
            await _until(
                pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == rows
            )
        )
        await pilot.press("enter")
        self.assertTrue(
            await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
        )

    def test_c_opens_conversations_rows_newest_first_with_ago(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c-old", "alpha", "older chat", 7200.0)
            )
            cockpit.add_conversation(
                _cockpit_conversation("c-new", "beta", "newer chat", 60.0)
            )
            long_title = "a very long conversation title that will not fit in one row " + "x" * 20
            cockpit.add_conversation(
                _cockpit_conversation("c-long", "beta", long_title, 30.0)
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 3
                    )
                )
                screen = app.screen
                self.assertIn("all projects", _widget_plain(screen.query_one("#conv-title")))
                keys = _widget_plain(screen.query_one("#conv-keys"))
                for fragment in ("n: new", "enter: open", "esc: back", "r: reload"):
                    self.assertIn(fragment, keys)
                rows = list(screen.query(fleet_tui.ConversationRow))
                lines = [_widget_plain(row) for row in rows]
                # newest first: title, project and an "ago" suffix on every row
                self.assertIn("a very long conversation title", lines[0])
                self.assertIn("beta", lines[0])
                self.assertIn("30s ago", lines[0])
                self.assertIn("newer chat", lines[1])
                self.assertIn("beta", lines[1])
                self.assertIn("1m ago", lines[1])
                self.assertIn("older chat", lines[2])
                self.assertIn("alpha", lines[2])
                self.assertIn("2h ago", lines[2])
                # the title column is capped at 60 columns at 140x44
                self.assertNotIn(long_title, lines[0])
                self.assertIn(long_title[:50], lines[0])
                # the selected row is highlighted
                self.assertTrue(rows[0].has_class("selected"))
                self.assertFalse(rows[1].has_class("selected"))
                # "all" passes project=None to the client
                lists = cockpit.calls_of("list_conversations")
                self.assertEqual(len(lists), 1)
                self.assertEqual(lists[0][1], (None,))
                # a specific project filter passes that project and filters rows
                await pilot.press("escape")
                await _until(
                    pilot, lambda: not isinstance(app.screen, fleet_tui.ConversationsScreen)
                )
                await app.set_project("alpha")
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1
                    )
                )
                self.assertEqual(cockpit.calls_of("list_conversations")[-1][1], ("alpha",))
                self.assertIn("alpha", _widget_plain(app.screen.query_one("#conv-title")))

        asyncio.run(_run())

    def test_n_creates_conversation_and_lands_in_chat(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot, lambda: "no conversations yet - press n" in _screen_plain(app)
                    )
                )
                await pilot.press("n")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.NewConversationScreen),
                    )
                )
                self.assertIn(
                    "project: alpha",
                    _widget_plain(app.screen.query_one("#newconv-project")),
                )
                await pilot.press("h", "e", "l", "l", "o", "space", "t", "h", "e", "r", "e")
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
                )
                creates = cockpit.calls_of("create_conversation")
                self.assertEqual(len(creates), 1)
                self.assertEqual(creates[0][1], ("alpha", "hello there", True))
                # the chat shows the user row and the reply row
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("reply to: hello there" in line for line in _chat_lines(app)),
                    )
                )
                lines = _chat_lines(app)
                self.assertTrue(any(line.startswith("You: hello there") for line in lines))
                self.assertTrue(any("reply to: hello there" in line for line in lines))

        asyncio.run(_run())

    def test_chat_send_shows_thinking_then_reply_and_reenables_input(self):
        async def _run():
            gate = threading.Event()
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0}],
            )
            cockpit.turn_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                self.assertTrue(
                    await _until(pilot, lambda: any("hi" in line for line in _chat_lines(app)))
                )
                chat = app.screen
                chat._retry_delay = 0
                chat._poll_delay = 0
                inp = chat.query_one("#chat-input")
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                # sent asynchronously: one call, accepted straight away
                self.assertTrue(
                    await _until(pilot, lambda: len(cockpit.calls_of("send_message")) == 1)
                )
                sends = cockpit.calls_of("send_message")
                self.assertEqual(sends[0][1], ("c1", "ping", True))
                # the user row is there, thinking... is visible, input disabled
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("thinking..." in line for line in _chat_lines(app)),
                    )
                )
                # the input stays usable while the turn runs: a follow-up
                # typed now is queued, never refused
                self.assertFalse(inp.disabled)
                self.assertTrue(
                    any(line.startswith("You: ping") for line in _chat_lines(app))
                )
                # the live turn is polled: the step counter climbs past 1
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("thinking... (step" in line for line in _chat_lines(app)),
                    )
                )
                gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("pong: ping" in line for line in _chat_lines(app)),
                    )
                )
                lines = _chat_lines(app)
                self.assertFalse(any("thinking..." in line for line in lines))
                self.assertTrue(any("pong: ping" in line for line in lines))
                self.assertFalse(inp.disabled)
                self.assertEqual(inp.text, "")
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                self.assertIsNone(chat._poll_timer)

        asyncio.run(_run())

    def test_chat_send_paints_thinking_before_the_reply(self):
        """The rows must reach the compositor while the turn is still running.

        A handler that awaits the turn keeps the screen's message pump from
        going idle, and Textual only composites on idle, so the frame froze
        until the reply landed (widget text alone does not catch that).
        """
        async def _run():
            gate = threading.Event()
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            cockpit.turn_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                app.screen._poll_delay = 0
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "You: ping" in _painted_text(app)
                        and "thinking..." in _painted_text(app),
                    ),
                    "rows never reached the compositor while the turn was in flight",
                )
                gate.set()
                self.assertTrue(
                    await _until(pilot, lambda: "pong: ping" in _painted_text(app))
                )

        asyncio.run(_run())

    def test_the_thinking_line_survives_leaving_and_re_entering_the_chat(self):
        """The server owns the live turn: leaving the screen and coming back
        must show ``thinking... (step N)`` again, not an idle conversation."""
        async def _run():
            gate = threading.Event()
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            cockpit.turn_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                app.screen._poll_delay = 0
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("thinking... (step" in line for line in _chat_lines(app)),
                    )
                )
                steps_before = [
                    line for line in _chat_lines(app) if "thinking... (step" in line
                ][-1]
                # leave the conversation, then come straight back
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.ChatScreen),
                    )
                )
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("thinking... (step" in line
                                    for line in _chat_lines(app)),
                    ),
                    "the live turn was lost on re-entry",
                )
                # still a live turn, and the input is still usable for a
                # follow-up that queues behind it
                self.assertFalse(app.screen.query_one("#chat-input").disabled)
                gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("pong: ping" in line for line in _chat_lines(app)),
                    )
                )
                self.assertTrue(steps_before)

        asyncio.run(_run())

    def test_a_long_message_is_not_cut_by_a_client_timeout(self):
        """The POST answers 202 at once, so the client never waits on the turn."""
        async def _run():
            gate = threading.Event()  # never set: the turn would block forever
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            cockpit.turn_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                app.screen._poll_delay = 0
                await pilot.press("h", "i")
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(cockpit.calls_of("send_message")) == 1
                        and len(cockpit.calls_of("get_conversation")) >= 2,
                    )
                )
                # still attached and polling, with no error row anywhere
                lines = _chat_lines(app)
                self.assertFalse(any("error:" in line for line in lines))
                self.assertTrue(any("thinking..." in line for line in lines))
                app.screen._stop_polling()

        asyncio.run(_run())

    def test_chat_input_keeps_every_pasted_line_and_enter_sends(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                inp = app.screen.query_one("#chat-input")
                self.assertIsInstance(inp, fleet_tui.ChatTextArea)
                pasted = "first line\nsecond line\nthird line"
                # a terminal paste arrives at the app and is forwarded once
                app.post_message(events.Paste(pasted))
                self.assertTrue(
                    await _until(pilot, lambda: inp.text == pasted),
                    "the paste did not keep every line: %r" % (inp.text,),
                )
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(cockpit.calls_of("send_message")) == 1)
                )
                sends = cockpit.calls_of("send_message")
                self.assertEqual(sends[0][1], ("c1", pasted, True))
                # Enter sent the message: no stray newline is left behind
                self.assertEqual(inp.text, "")

        asyncio.run(_run())

    def test_ctrl_j_inserts_a_newline_instead_of_sending(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                inp = app.screen.query_one("#chat-input")
                await pilot.press("a", "b")
                await pilot.press("ctrl+j")
                await pilot.press("c")
                self.assertTrue(
                    await _until(pilot, lambda: inp.text == "ab\nc"),
                    "ctrl+j did not insert a newline: %r" % (inp.text,),
                )
                self.assertEqual(len(cockpit.calls_of("send_message")), 0)
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(cockpit.calls_of("send_message")) == 1)
                )
                self.assertEqual(cockpit.calls_of("send_message")[0][1],
                                 ("c1", "ab\nc", True))

        asyncio.run(_run())

    def test_the_new_conversation_input_is_multi_line_too(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                await pilot.press("n")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.NewConversationScreen),
                    )
                )
                inp = app.screen.query_one("#newconv-input")
                self.assertIsInstance(inp, fleet_tui.ChatTextArea)
                pasted = "line one\nline two"
                app.post_message(events.Paste(pasted))
                self.assertTrue(await _until(pilot, lambda: inp.text == pasted))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(cockpit.calls_of("create_conversation")) == 1)
                )
                self.assertEqual(cockpit.calls_of("create_conversation")[0][1],
                                 ("alpha", pasted, True))
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
                )

        asyncio.run(_run())

    def test_the_new_conversation_input_inserts_newlines_with_ctrl_j(self):
        """The first-message input is the same multi-line widget: Ctrl+J makes
        a new line and Enter is what creates the conversation."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                await pilot.press("n")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.NewConversationScreen),
                    )
                )
                inp = app.screen.query_one("#newconv-input")
                await pilot.press("a", "b")
                await pilot.press("ctrl+j")
                await pilot.press("c")
                self.assertTrue(
                    await _until(pilot, lambda: inp.text == "ab\nc"),
                    "ctrl+j did not insert a newline: %r" % (inp.text,),
                )
                self.assertEqual(len(cockpit.calls_of("create_conversation")), 0)
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(cockpit.calls_of("create_conversation")) == 1)
                )
                self.assertEqual(cockpit.calls_of("create_conversation")[0][1],
                                 ("alpha", "ab\nc", True))

        asyncio.run(_run())

    def test_the_new_conversation_input_lays_out_cleanly_at_three_sizes(self):
        async def _run():
            for size in ((80, 24), (100, 30), (140, 44)):
                cockpit = _FakeCockpit(now=2000.0)
                app = self._app(cockpit, project="alpha")
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    await pilot.press("v")
                    self.assertTrue(
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, fleet_tui.ConversationsScreen),
                        )
                    )
                    await pilot.press("n")
                    self.assertTrue(
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, fleet_tui.NewConversationScreen),
                        )
                    )
                    inp = app.screen.query_one("#newconv-input")
                    self.assertGreaterEqual(inp.size.height, 1, size)
                    self.assertGreaterEqual(inp.size.width, 10, size)
                    self.assertLessEqual(inp.region.bottom, app.screen.size.height, size)
                    # the error line under it stays visible too
                    err = app.screen.query_one("#newconv-error")
                    self.assertLessEqual(err.region.bottom, app.screen.size.height, size)

        asyncio.run(_run())

    def test_the_first_message_is_sent_asynchronously_and_shows_the_live_turn(self):
        """The first turn must not sit on the client's HTTP timeout: it is
        submitted async and the chat opens straight onto the live line."""
        async def _run():
            gate = threading.Event()
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.turn_gate = gate
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                await pilot.press("n")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.NewConversationScreen),
                    )
                )
                await pilot.press(*list("long one"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
                )
                app.screen._poll_delay = 0
                self.assertEqual(cockpit.calls_of("create_conversation")[0][1],
                                 ("alpha", "long one", True))
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("thinking... (step" in line for line in _chat_lines(app)),
                    ),
                    "the live first turn was never painted",
                )
                # the input is never locked while the boss works
                self.assertFalse(app.screen.query_one("#chat-input").disabled)
                gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("reply to: long one" in line
                                    for line in _chat_lines(app)),
                    )
                )

        asyncio.run(_run())

    def test_the_multi_line_input_lays_out_cleanly_at_three_sizes(self):
        async def _run():
            for size in ((80, 24), (100, 30), (140, 44)):
                cockpit = _FakeCockpit(now=2000.0)
                cockpit.add_conversation(
                    _cockpit_conversation("c1", "alpha", "chat one", 30.0),
                    messages=[{"role": "assistant", "text": "hi", "ts": 1999.0}],
                )
                app = self._app(cockpit)
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    await self._open_chat(pilot, app, cockpit)
                    inp = app.screen.query_one("#chat-input")
                    self.assertGreaterEqual(inp.size.height, 1, size)
                    self.assertGreaterEqual(inp.size.width, 10, size)
                    # the send button stays visible next to it
                    send = app.screen.query_one("#chat-send")
                    self.assertGreaterEqual(send.size.width, 8, size)
                    self.assertLessEqual(inp.region.bottom, app.screen.size.height, size)

        asyncio.run(_run())

    def test_a_stopped_message_keeps_its_text_instead_of_showing_the_flag(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0),
                messages=[{"role": "assistant", "text": "stopped: token_limit",
                           "ts": 1999.0, "stopped": True}],
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("token_limit" in line for line in _chat_lines(app)),
                    )
                )
                lines = _chat_lines(app)
                self.assertFalse(any("stopped: True" in line for line in lines))

        asyncio.run(_run())

    def test_409_busy_retries_once_then_shows_busy(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            cockpit.errors["send_message"] = [
                fleet_tui.CockpitError(409, "busy"),
                fleet_tui.CockpitError(409, "busy"),
            ]
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                chat = app.screen
                chat._retry_delay = 0  # zero-delay retry in tests
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(cockpit.calls_of("send_message")) == 2)
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("busy: still working" in line for line in _chat_lines(app)),
                    )
                )
                lines = _chat_lines(app)
                self.assertTrue(any("busy: still working" in line for line in lines))
                self.assertFalse(any("thinking..." in line for line in lines))
                self.assertFalse(app.screen.query_one("#chat-input").disabled)

        asyncio.run(_run())

    def test_409_with_live_turn_queues_message_to_run_next(self):
        """A 409 carrying an already-running turn attaches and queues our text."""

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            auto_gate = threading.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                chat = app.screen
                chat._poll_delay = 0.02
                # Simulate an auto turn starting on the server after the chat
                # opened idle, right before the user hits Enter.
                cockpit.messages["c1"].append(
                    {"role": "you", "text": "[auto] task ready", "ts": 1999.0,
                     "stopped": None, "usage": None}
                )
                cockpit.turns["c1"] = {
                    "text": "[auto] task ready", "step": 1, "gate": auto_gate,
                }
                live_turn = cockpit.turn_view("c1")
                cockpit.errors["send_message"] = [
                    fleet_tui.CockpitError(
                        409, "a turn is already running", {"turn": live_turn}
                    ),
                ]
                await pilot.press(*list("follow up after auto"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: (
                            len(chat._queue) == 1
                            and chat._queue[0]["text"] == "follow up after auto"
                        ),
                    )
                )
                self.assertEqual(chat._chat_status_text, "queued, runs next")
                # The queue lives in the strip above the input alone: the
                # transcript never grows a queued echo the next poll removes.
                lines = _chat_lines(app)
                self.assertFalse(
                    [line for line in lines if "queued" in line],
                    lines,
                )
                panel = chat.query_one("#chat-queue")
                self.assertTrue(panel.display)
                heading = _widget_plain(panel.query_one(".chat-queued-heading"))
                self.assertTrue(heading.strip().startswith("queued"), heading)
                rows = [_widget_plain(row.query_one(".chat-queued-text"))
                        for row in panel.query(".chat-queued-row")]
                self.assertIn("1. follow up after auto",
                              [row.strip() for row in rows])
                # The live auto turn finishes; the queued message runs next.
                cockpit.errors.pop("send_message", None)
                auto_gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(cockpit.calls_of("send_message")) == 2,
                    )
                )
                self.assertEqual(
                    cockpit.calls_of("send_message")[1][1],
                    ("c1", "follow up after auto", True),
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any("pong: follow up after auto" in line
                                    for line in _chat_lines(app)),
                    )
                )
                lines = _chat_lines(app)
                self.assertTrue(
                    any("pong: [auto] task ready" in line for line in lines),
                    lines,
                )
                self.assertEqual(chat._queue, [])
                chat._stop_polling()

        asyncio.run(_run())

    def test_other_cockpit_error_keeps_typed_text_and_shows_error(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            # A real answer from a live cockpit (500), not a disconnect: the
            # message is reported and the typed text kept, exactly as before.
            cockpit.errors["send_message"] = fleet_tui.CockpitError(
                500, "cannot reach cockpit"
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                chat = app.screen
                chat._retry_delay = 0
                inp = chat.query_one("#chat-input")
                await pilot.press(*list("keep me"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: any(
                            "error: cannot reach cockpit" in line for line in _chat_lines(app)
                        ),
                    )
                )
                lines = _chat_lines(app)
                self.assertTrue(
                    any(
                        "error: cannot reach cockpit - keep typing to retry" in line
                        for line in lines
                    )
                )
                self.assertFalse(any("thinking..." in line for line in lines))
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                # the typed text is kept and the input is usable again
                self.assertEqual(inp.text, "keep me")
                self.assertFalse(inp.disabled)

        asyncio.run(_run())

    def test_escape_pops_chat_then_list_then_fleet(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0}],
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                self.assertTrue(
                    await _until(pilot, lambda: any("hi" in line for line in _chat_lines(app)))
                )
                lists_before = len(cockpit.calls_of("list_conversations"))
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                # the list reloaded when we returned to it
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(cockpit.calls_of("list_conversations")) > lists_before,
                    )
                )
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.ConversationsScreen),
                    )
                )
                # the chat input is gone and keys reach the fleet view again
                self.assertEqual(len(app.query("#chat-input")), 0)
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")

        asyncio.run(_run())

    def test_no_cockpit_url_shows_not_configured_and_fleet_still_refreshes(self):
        async def _run():
            # a missing or blank cockpit_url never raises
            blank = fleet_tui.FleetTuiApp(client=_FakeClient(), cockpit_url="   ")
            self.assertIsNone(blank.cockpit())
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
                cockpit_url=None,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                self.assertIsNone(app.cockpit())
                # the fleet view still refreshed from the queue client
                self.assertIsNotNone(app._updated_ts)
                self.assertTrue(app.graph_state.get("tasks"))
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: fleet_tui.COCKPIT_NOT_CONFIGURED in _screen_plain(app),
                    )
                )
                self.assertIn('add "cockpit_url"', _screen_plain(app))
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.ConversationsScreen),
                    )
                )
                # the fleet view still takes keys and reports status
                await pilot.press("a")
                await pilot.pause(0.05)
                self.assertIn("apply", app._status_text)
                self.assertIn("apply", _widget_plain(app.query_one("#status")))

        asyncio.run(_run())

    def test_cockpit_calls_run_off_the_event_loop(self):
        async def _run():
            main_tid = threading.get_ident()
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0}],
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                self.assertTrue(
                    await _until(pilot, lambda: any("hi" in line for line in _chat_lines(app)))
                )
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot, lambda: any("pong: ping" in line for line in _chat_lines(app))
                    )
                )
                self.assertTrue(cockpit.calls)
                for name, _args, tid in cockpit.calls:
                    self.assertNotEqual(
                        tid, main_tid, "%s ran on the event loop thread" % name
                    )

        asyncio.run(_run())

    def test_status_line_renders_at_80x24_and_140x44(self):
        async def _run():
            for size in ((80, 24), (140, 44)):
                app = self._app(_FakeCockpit())
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    app._set_status("status line works")
                    await pilot.pause(0.05)
                    plain = _widget_plain(app.query_one("#status"))
                    self.assertIn("status line works", plain)
                    self.assertNotIn("\n", plain)
                    footer = _widget_plain(app.query_one("#footer"))
                    self.assertNotIn("\n", footer)
                    self.assertIn("v: chat", footer)
                    self.assertIn("c/r/e: task", footer)
                    self.assertIn("P/U: machine", footer)
                    self.assertLessEqual(len(footer), app.screen.size.width)

        asyncio.run(_run())

    def test_chat_screen_lists_the_conversation_tasks_newest_last(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            tasks = [
                {"id": "t-old", "status": "running"},
                {"id": "t-mid", "status": "queued"},
                {"id": "t-new", "status": "escalated"},
                {"id": "t-done", "status": "applied"},
            ]
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0}],
                tasks=tasks,
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._open_chat(pilot, app, cockpit)
                self.assertTrue(
                    await _until(
                        pilot, lambda: any("tasks:" in line for line in _chat_lines(app))
                    )
                )
                lines = _chat_lines(app)
                task_lines = [line for line in lines if line.startswith("tasks:")]
                self.assertEqual(len(task_lines), 1)
                # "<id> <state word>" per task, fleet-status wording, newest last
                self.assertEqual(
                    task_lines[0],
                    "tasks: t-old writing, t-mid queued, t-new escalated, t-done applied",
                )
                # at most 5, newest last
                cockpit2 = _FakeCockpit(now=2000.0)
                many = [{"id": "task-%d" % i, "status": "queued"} for i in range(8)]
                cockpit2.add_conversation(
                    _cockpit_conversation("c2", "alpha", "chat two", 10.0),
                    messages=[], tasks=many,
                )
                app2 = self._app(cockpit2)
                async with app2.run_test(size=(140, 44)) as pilot2:
                    await pilot2.pause(0.1)
                    await self._open_chat(pilot2, app2, cockpit2)
                    self.assertTrue(
                        await _until(
                            pilot2,
                            lambda: any("tasks:" in line for line in _chat_lines(app2)),
                        )
                    )
                    line = [l for l in _chat_lines(app2) if l.startswith("tasks:")][0]
                    self.assertEqual(
                        line, "tasks: task-3 queued, task-4 queued, task-5 queued, "
                              "task-6 queued, task-7 queued")

        asyncio.run(_run())

    def test_pinned_conversation_is_first_in_every_project_with_a_star(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            boss = _cockpit_conversation("c-boss", "alpha", "boss", 9000.0)
            boss["pinned"] = True
            cockpit.add_conversation(boss)
            cockpit.add_conversation(
                _cockpit_conversation("c-new", "beta", "newer chat", 60.0)
            )
            cockpit.add_conversation(
                _cockpit_conversation("c-old", "beta", "older chat", 7200.0)
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 3
                    )
                )
                rows = list(app.screen.query(fleet_tui.ConversationRow))
                lines = [_widget_plain(row) for row in rows]
                # pinned first, marked with the star, before everything else
                self.assertTrue(lines[0].startswith("\u2605 boss"), lines[0])
                self.assertIn("alpha", lines[0])
                self.assertIn("newer chat", lines[1])
                self.assertIn("older chat", lines[2])
                # in its own project view the boss is on top; in another project
                # view it does not spill over
                await pilot.press("escape")
                await pilot.pause(0.05)
                await app.set_project("alpha")
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1,
                    )
                )
                rows = list(app.screen.query(fleet_tui.ConversationRow))
                self.assertTrue(_widget_plain(rows[0]).startswith("\u2605 boss"))
                await pilot.press("escape")
                await pilot.pause(0.05)
                await app.set_project("beta")
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 2,
                    )
                )
                beta_lines = [_widget_plain(r) for r in app.screen.query(fleet_tui.ConversationRow)]
                self.assertTrue(all("boss" not in line for line in beta_lines), beta_lines)

        asyncio.run(_run())

    def test_fleet_keys_still_work_and_screens_do_not_swallow_them_when_unmounted(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[]
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # enter / f / p / a / ? on the fleet view
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertIn("logs", app._status_text)
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "recent")
                await pilot.press("p")
                await pilot.pause(0.05)
                project_before = app.active_project
                self.assertNotEqual(project_before, "all")
                await pilot.press("a")
                await pilot.pause(0.05)
                self.assertIn("apply", app._status_text)
                await pilot.press("?")
                self.assertTrue(
                    await _until(pilot, lambda: len(app.screen.query(fleet_tui.HelpPanel)) == 1)
                )
                help_plain = _widget_plain(app.screen.query_one("#help-content"))
                self.assertIn("v      conversations", help_plain)
                await pilot.press("escape")
                self.assertTrue(
                    await _until(pilot, lambda: len(app.screen.query(fleet_tui.HelpPanel)) == 0)
                )
                # v mounts the list, esc pops back, and the fleet keys still work
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
                    )
                )
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.ConversationsScreen),
                    )
                )
                self.assertEqual(app.state_filter, "recent")  # untouched while away
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertEqual(app.state_filter, "all")
                await pilot.press("p")
                await pilot.pause(0.05)
                self.assertNotEqual(app.active_project, project_before)
                await pilot.press("?")
                self.assertTrue(
                    await _until(pilot, lambda: len(app.screen.query(fleet_tui.HelpPanel)) == 1)
                )
                await pilot.press("escape")
                self.assertTrue(
                    await _until(pilot, lambda: len(app.screen.query(fleet_tui.HelpPanel)) == 0)
                )
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertIn("logs", app._status_text)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiChatUsage(unittest.TestCase):
    """The usage strip under the chat header: ``#chat-usage``.

    It sits directly under ``#chat-header`` and above ``#chat-agents`` and the
    transcript, and it shows one slim line, each figure from a real source
    only: the conversation's own token spend, how full the active model's
    window is (the current session's real context as a bar and a percentage),
    and a provider's remaining quota -- only when a source really reports one,
    because a quota nobody knows renders nothing at all. The server's ``usage``
    object answers all three first, so a remote client with no ``$VIBE_HOME``
    of its own is exactly as accurate as the cockpit host; ``?`` appears only
    when a figure is genuinely unknown. The strip never uses a timer.
    """

    #: A server answer for one conversation, as the cockpit builds it.
    USAGE = {
        "total_tokens": 28400,
        "session_tokens": 9000,
        "context_tokens": 9000,
        "context_window": 262144,
        "provider": "vibe",
        "model": "mistral-medium-latest",
        "quotas": {"agy": None, "vibe": None, "claude": None},
    }

    @staticmethod
    def _app(cockpit, ascii_only=False, **kwargs):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            ascii_only=ascii_only,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
            **kwargs,
        )

    @staticmethod
    def _usage_strip_text(app):
        return _widget_plain(app.screen.query_one("#chat-usage"))

    def _vibe_home(self):
        """A throwaway vibe home, removed when the test ends."""
        path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def _cockpit(self, usage=None, conversation=None, messages=None):
        cockpit = _FakeCockpit(now=2000.0)
        conv = conversation or _cockpit_conversation("c1", "alpha", "chat one", 30.0)
        cockpit.add_conversation(conv, messages=messages or [])
        cockpit.set_usage(conv["id"], usage if usage is not None else self.USAGE)
        return cockpit, conv

    def test_strip_sits_under_the_header_and_paints_the_servers_figures(self):
        async def _run():
            tmp = self._vibe_home()
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 28.4k" in self._usage_strip_text(app)))
                # directly under the header, above the agents panel and the log
                ids = [getattr(w, "id", None) for w in app.screen.children]
                self.assertIn("chat-usage", ids)
                self.assertLess(ids.index("chat-header"), ids.index("chat-usage"))
                self.assertLess(ids.index("chat-usage"), ids.index("chat-agents"))
                self.assertLess(ids.index("chat-usage"), ids.index("chat-log"))
                # one thin muted line, no animation, no timer
                usage = app.screen.query_one("#chat-usage")
                self.assertEqual(int(usage.styles.height.value), 1)
                self.assertIsNone(screen._poll_timer)
                strip = self._usage_strip_text(app)
                # 28400 tokens; 9000 of 262144 is 3%; every provider of the
                # server's quota map is named and honest about having no figure
                self.assertIn("tokens: 28.4k", strip)
                self.assertIn("ctx [", strip)
                self.assertIn("3%", strip)
                # no provider of this map reports a figure: the strip says
                # nothing about quota instead of saying "not available"
                self.assertNotIn("quota", strip)
                self.assertNotIn("not available", strip)
                self.assertNotIn("?", strip)

        asyncio.run(_run())

    def test_a_remote_client_without_a_vibe_home_is_exactly_as_accurate(self):
        async def _run():
            # The Mac / Termux case: no session files, no model catalog cache,
            # nothing but the server's answer. The record carries no model, no
            # window and no context either.
            tmp = self._vibe_home()
            conversation = _cockpit_conversation("c8", "alpha", "remote", 30.0,
                                                 total_tokens=0, model="")
            usage = dict(self.USAGE, quotas={"agy": "68%", "vibe": None,
                                             "claude": None})
            cockpit, conv = self._cockpit(usage=usage, conversation=conversation)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, context_window=None,
                                              vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 28.4k" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                self.assertIn("tokens: 28.4k", strip)
                self.assertIn("ctx [", strip)
                self.assertIn("3%", strip)
                # the one provider that exposes a figure shows exactly it,
                # and the providers that expose none are left out entirely
                self.assertIn("quota: agy 68%", strip)
                self.assertNotIn("vibe", strip)
                self.assertNotIn("plan:", strip)
                self.assertNotIn("not available", strip)
                self.assertNotIn("?%", strip)

        asyncio.run(_run())

    def test_a_rolled_over_session_resets_the_bar_and_keeps_the_total(self):
        async def _run():
            tmp = self._vibe_home()
            usage = {
                "total_tokens": 59120,      # every session of the conversation
                "session_tokens": 9020,     # the fresh one only
                "context_tokens": 9000,     # the fresh one's real context
                "context_window": 200000,
                "provider": "claude",
                "model": "sonnet",
                "quotas": {"agy": None, "vibe": None, "claude": None},
            }
            # the transcript still holds the old session's big usage dict
            messages = [
                {"role": "assistant", "text": "old", "ts": 1990.0, "stopped": None,
                 "usage": {"input_tokens": 150000, "output_tokens": 100,
                           "total_tokens": 150100}},
                {"role": "system", "text": "started a fresh session",
                 "ts": 1995.0, "stopped": None, "usage": None},
            ]
            cockpit, conv = self._cockpit(usage=usage, messages=messages)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 59.1k" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                # cumulative spend keeps growing, the bar does not: 9000 of
                # 200000 is 4%, never the rolled-over session's 75%
                self.assertIn("tokens: 59.1k", strip)
                self.assertIn("ctx [", strip)
                self.assertIn("4%", strip)
                self.assertNotIn("75%", strip)

        asyncio.run(_run())

    def test_an_older_server_falls_back_to_real_local_figures(self):
        async def _run():
            # No usage object at all: the strip composes from the injected real
            # figures (the transcript's usage dicts work the same way).
            tmp = self._vibe_home()
            cockpit = _FakeCockpit(now=2000.0)
            conv = _cockpit_conversation("c3", "beta", "chat three", 30.0)
            cockpit.add_conversation(conv, messages=[
                {"role": "assistant", "text": "hi", "ts": 1999.0, "stopped": None,
                 "usage": {"input_tokens": 8000, "output_tokens": 4000,
                           "total_tokens": 12000}},
            ])
            app = self._app(cockpit, ascii_only=True)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(
                    conversation=conv, vibe_home=tmp,
                    usage={"total_tokens": 12400, "context_tokens": 12000},
                    context_window=200000,
                )
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 12.4k" in self._usage_strip_text(app)))
                await pilot.pause(0.2)
                strip = self._usage_strip_text(app)
                self.assertIn("tokens: 12.4k", strip)
                # 12000 / 200000 -> 6%, ascii bar (one filled cell of ten)
                self.assertIn("ctx [#---------] 6%", strip)
                self.assertNotIn("quota", strip)
                self.assertNotIn("not available", strip)
                self.assertTrue(strip.isascii())

        asyncio.run(_run())

    def test_strip_without_any_usage_source_shows_unknown_not_a_number(self):
        async def _run():
            tmp = self._vibe_home()
            cockpit = _FakeCockpit(now=2000.0)
            conv = _cockpit_conversation("c4", "beta", "chat four", 30.0,
                                         total_tokens=0, model="")
            cockpit.add_conversation(conv, messages=[
                {"role": "assistant", "text": "hi", "ts": 1999.0, "stopped": None,
                 "usage": None},
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen
                    and bool(self._usage_strip_text(app))))
                await pilot.pause(0.2)
                strip = self._usage_strip_text(app)
                self.assertIn("tokens: ?", strip)
                self.assertIn("ctx [??????????] ?%", strip)
                # an unknown quota is silence, never a word about itself
                self.assertNotIn("quota", strip)
                self.assertNotIn("not available", strip)

        asyncio.run(_run())

    def test_the_strip_fits_one_line_at_every_tested_terminal_width(self):
        cases = ((60, 24), (80, 24), (100, 30), (140, 44))
        for cols, rows in cases:
            with self.subTest(size="%dx%d" % (cols, rows)):
                async def _run(cols=cols, rows=rows):
                    tmp = self._vibe_home()
                    cockpit, conv = self._cockpit()
                    app = self._app(cockpit)
                    async with app.run_test(size=(cols, rows)) as pilot:
                        await pilot.pause(0.1)
                        screen = fleet_tui.ChatScreen(conversation=conv,
                                                      vibe_home=tmp)
                        app.push_screen(screen)
                        self.assertTrue(await _until(
                            pilot,
                            lambda: app.screen is screen
                            and "tokens: 28.4k" in self._usage_strip_text(app)))
                        strip = self._usage_strip_text(app)
                        # one line, inside the screen's own width (two cells of
                        # padding), with the header and the agents panel intact
                        self.assertNotIn("\n", strip)
                        self.assertLessEqual(len(strip), cols - 2)
                        self.assertIn("tokens: 28.4k", strip)
                        self.assertIn("ctx [", strip)
                        # this server reports no quota at all: no quota text
                        self.assertNotIn("quota", strip)
                        self.assertNotIn("not available", strip)
                        ids = [getattr(w, "id", None) for w in app.screen.children]
                        self.assertIn("chat-header", ids)
                        self.assertIn("chat-agents", ids)
                        self.assertIn("chat-log", ids)
                        self.assertEqual(
                            int(app.screen.query_one("#chat-usage").styles.height.value), 1)

                asyncio.run(_run())

    def test_a_narrow_60x24_strip_keeps_a_real_quota_and_never_denies_it(self):
        # 60x24 is the narrowest tested terminal: a real "68% left" must still
        # reach the line. Falling back to "not available" would contradict the
        # server, which really does report a figure.
        async def _run():
            tmp = self._vibe_home()
            usage = dict(self.USAGE, quotas={"agy": "68% left", "vibe": None,
                                             "claude": None})
            cockpit, conv = self._cockpit(usage=usage)
            app = self._app(cockpit)
            async with app.run_test(size=(60, 24)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 28.4k" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                self.assertNotIn("not available", strip)
                self.assertNotIn("n/a", strip)
                self.assertIn("68%", strip)
                self.assertLessEqual(len(strip), 58)
                self.assertNotIn("\n", strip)

        asyncio.run(_run())

    def test_a_boss_role_change_repaints_the_strip_from_the_server(self):
        async def _run():
            tmp = self._vibe_home()
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "3%" in self._usage_strip_text(app)))
                before = len(cockpit.calls_of("get_conversation"))
                # SettingsScreen saved a new boss role: the chat re-reads once,
                # so the bar follows the model that now answers (a 1M window)
                cockpit.set_usage(conv["id"], dict(self.USAGE, provider="agy",
                                                   model="Gemini Neon (High)",
                                                   context_window=1048576))
                app.boss_settings_changed()
                self.assertTrue(await _until(
                    pilot,
                    lambda: "0%" in self._usage_strip_text(app)
                    or "1%" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                # 9000 / 1048576 rounds to 1%, the old window's 3% is gone
                self.assertIn("1%", strip)
                self.assertNotIn("3%", strip)
                self.assertGreater(len(cockpit.calls_of("get_conversation")), before)
                # one extra read, not a timer: no poll was started
                self.assertIsNone(screen._poll_timer)

        asyncio.run(_run())

    def test_a_settings_save_repaints_an_open_chats_strip(self):
        # The same repaint, driven the way a human does it: `s` opens the
        # settings screen, a role is cycled, Enter saves it, and the chat
        # underneath follows the model that now answers.
        async def _run():
            tmp = self._vibe_home()
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                chat = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(chat)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is chat
                    and "3%" in self._usage_strip_text(app)))
                # the server will answer on agy, whose window is 1M
                cockpit.set_usage(conv["id"], dict(self.USAGE, provider="agy",
                                                   model="Gemini Neon (High)",
                                                   context_window=1048576))
                app.push_screen(fleet_tui.SettingsScreen())
                self.assertTrue(await _until(
                    pilot,
                    lambda: isinstance(app.screen, fleet_tui.SettingsScreen)
                    and "boss" in app.screen.body_text()))
                settings = app.screen
                await pilot.press("right")   # boss: the next provider
                await pilot.press("enter")   # save
                self.assertTrue(await _until(
                    pilot, lambda: "saved" in settings.status_text()))
                self.assertEqual(len(cockpit.calls_of("put_ai_settings")), 1)
                self.assertTrue(await _until(
                    pilot,
                    lambda: "1%" in _widget_plain(chat.query_one("#chat-usage"))))
                strip = _widget_plain(chat.query_one("#chat-usage"))
                # 9000 / 1048576 rounds to 1%: the old window's 3% is gone
                self.assertNotIn("3%", strip)
                self.assertIsNone(chat._poll_timer)

        asyncio.run(_run())

    def test_a_completed_turn_repaints_the_strip_from_the_servers_usage(self):
        # The turn finishes through the poll, not through the POST: the strip
        # must take the server's usage object the poll answered with.
        async def _run():
            tmp = self._vibe_home()
            gate = threading.Event()
            cockpit, conv = self._cockpit()
            cockpit.turn_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conv, vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 28.4k" in self._usage_strip_text(app)))
                screen._retry_delay = 0
                screen._poll_delay = 0
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 1))
                # the turn ran: the server's new figures answer the next poll
                cockpit.set_usage(conv["id"], {
                    "total_tokens": 59120, "session_tokens": 9020,
                    "context_tokens": 9000, "context_window": 200000,
                    "provider": "claude", "model": "sonnet",
                    "quotas": {"agy": None, "vibe": None, "claude": None},
                })
                gate.set()
                self.assertTrue(await _until(
                    pilot,
                    lambda: "tokens: 59.1k" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                self.assertIn("4%", strip)          # 9000 of 200000
                self.assertNotIn("75%", strip)

        asyncio.run(_run())

    def test_an_older_servers_reply_usage_reaches_the_strip(self):
        # An older server sends no top-level "usage" at all and answers the
        # turn inline: the only figures are the reply message's own usage dict,
        # which must reach #chat-usage when the turn completes.
        async def _run():
            tmp = self._vibe_home()
            conversation = _cockpit_conversation("c7", "alpha", "older", 30.0,
                                                total_tokens=0, model="")
            conversation["context_window"] = 200000
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(conversation, messages=[])
            cockpit.sync_send_reply = True
            cockpit.reply_usage = {"input_tokens": 12000, "output_tokens": 400,
                                   "total_tokens": 12400}
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conversation,
                                              vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: ?" in self._usage_strip_text(app)))
                screen._retry_delay = 0
                screen._poll_delay = 0
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot,
                    lambda: "tokens: 12.4k" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                self.assertIn("ctx [", strip)
                self.assertIn("6%", strip)          # 12000 of 200000
                self.assertNotIn("tokens: ?", strip)

        asyncio.run(_run())

    def test_the_servers_explicit_nulls_beat_the_local_session_files(self):
        # After a rollover the server says "context_tokens": null and, for an
        # unknown model, "context_window": null. This host still has the old
        # session's files and a catalog cache entry for the model; neither may
        # resurrect a figure the server itself calls unknown.
        async def _run():
            tmp = self._vibe_home()
            session = os.path.join(tmp, "logs", "session", "unified", "sess-null")
            os.makedirs(session)
            with open(os.path.join(session, "meta.json"), "w", encoding="utf-8") as fh:
                json.dump({"context_tokens": 9000}, fh)
            with open(os.path.join(tmp, "model_catalog_cache.json"), "w",
                      encoding="utf-8") as fh:
                json.dump({"h": {"payload": {"models": [
                    {"id": "mistral-large-4", "aliases": [],
                     "max_context_length": 1048576}]}}}, fh)
            conversation = _cockpit_conversation("c8", "alpha", "nulls", 30.0,
                                                 total_tokens=28400,
                                                 model="mistral-large-4")
            conversation["session_id"] = "sess-null"
            usage = {"total_tokens": 28400, "session_tokens": 0,
                     "context_tokens": None, "context_window": None,
                     "provider": "vibe", "model": "mistral-large-4",
                     "quotas": {"agy": None, "vibe": None, "claude": None}}
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(conversation, messages=[])
            cockpit.set_usage("c8", usage)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = fleet_tui.ChatScreen(conversation=conversation,
                                              vibe_home=tmp)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and "tokens: 28.4k" in self._usage_strip_text(app)))
                strip = self._usage_strip_text(app)
                # unknown stays unknown: the real spend is still shown, the bar
                # is not
                self.assertIn("ctx [??????????] ?%", strip)
                self.assertNotIn("1%", strip)
                self.assertNotIn("0%", strip)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiChatPolish(unittest.TestCase):
    """The chat screen's calm bits: header, badge, queue, thinking line, ctrl+x.

    Everything here is driven through real Textual pilots: the header carries
    the title, the model and one busy-state word; the slim second line carries
    tokens and the ctx bar and never a "not available"; a follow-up typed while
    the boss works is queued (the input stays usable) and runs next on its own;
    the thinking line keeps its spinner, elapsed time and step count across a
    repaint; and ctrl+x asks before it stops anything, is a calm no-op when
    nothing runs, and leaves the chat ready for the next message.
    """

    NOW = 2000.0

    @staticmethod
    def _app(cockpit, ascii_only=False):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            ascii_only=ascii_only,
            clock=lambda: TestFleetTuiChatPolish.NOW,
            cockpit_client=cockpit,
        )

    def _screen(self, conv, **kwargs):
        kwargs.setdefault("agent_clock", lambda: self.NOW)
        return fleet_tui.ChatScreen(conversation=conv, vibe_home="/tmp", **kwargs)

    def _cockpit(self, cid="c1", title="chat one"):
        cockpit = _FakeCockpit(now=self.NOW)
        conv = _cockpit_conversation(cid, "alpha", title, 30.0)
        cockpit.add_conversation(conv, messages=[])
        return cockpit, conv

    @staticmethod
    def _badge(app):
        return _widget_plain(app.screen.query_one("#chat-badge")).strip()

    @staticmethod
    def _thinking_rows(app):
        return [line for line in _chat_lines(app) if line.startswith("thinking...")]

    @staticmethod
    def _queue_box(screen):
        """The strip's own words: its heading, then one row per waiting message."""
        panel = screen.query_one("#chat-queue")
        if not panel.display:
            return []
        lines = [_widget_plain(panel.query_one(".chat-queued-heading")).strip()]
        for row in panel.query(".chat-queued-row"):
            lines.append(_widget_plain(row.query_one(".chat-queued-text")).strip())
        return [line for line in lines if line]

    async def _busy_chat(self, pilot, cockpit, screen, text="first ask"):
        """Open the screen and start one live turn that stays live."""
        cockpit.turn_gate = threading.Event()
        app = pilot.app
        self.assertTrue(await _until(pilot, lambda: app.screen is screen))
        await screen._send(text)
        self.assertTrue(await _until(
            pilot, lambda: self._thinking_rows(app) != []))

    def test_the_header_carries_the_title_the_model_and_the_busy_badge(self):
        async def _run():
            cockpit, conv = self._cockpit(title="polish one")
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                # line 1: the title, the model, and the word "idle"
                self.assertEqual(self._badge(app), "idle")
                self.assertIn("polish one",
                              _widget_plain(screen.query_one("#chat-title")))
                self.assertEqual(
                    _widget_plain(screen.query_one("#chat-model")).strip(),
                    "mistral-large-4")
                ids = [getattr(w, "id", None) for w in screen.children]
                self.assertLess(ids.index("chat-header"), ids.index("chat-usage"))
                # line 2: tokens and the ctx bar, and no "not available" text
                strip = _widget_plain(screen.query_one("#chat-usage"))
                self.assertIn("tokens: ", strip)
                self.assertIn("ctx [", strip)
                self.assertNotIn("not available", strip)
                self.assertNotIn("quota", strip)
                # the badge follows the turn: working, then idle again
                await self._busy_chat(pilot, cockpit, screen)
                self.assertEqual(self._badge(app), "working")
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: self._badge(app) == "idle"))
                self.assertEqual(self._thinking_rows(app), [])

        asyncio.run(_run())

    def test_a_message_sent_while_busy_is_queued_and_runs_next(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen)
                # the input is still usable, so a follow-up really types
                self.assertFalse(screen.query_one("#chat-input").disabled)
                await pilot.press(*list("second ask"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen._queue) == 1))
                self.assertTrue(await _until(
                    pilot, lambda: any("second ask" in line
                                       for line in self._queue_box(screen))))
                # the strip above the input names it; the transcript does not
                # echo the queue at all (a row there would flicker every poll)
                self.assertIn("1. second ask", self._queue_box(screen))
                self.assertFalse([line for line in _chat_lines(app)
                                  if "queued" in line or "second ask" in line],
                                 _chat_lines(app))
                # it is queued, not sent: the running turn is untouched
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                self.assertEqual(len(screen._queue), 1)
                cockpit.turn_gate.set()
                # the reply lands and the queued message runs next, by itself
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 2))
                sends = cockpit.calls_of("send_message")
                self.assertEqual(sends[1][1], ("c1", "second ask", True))
                self.assertTrue(await _until(
                    pilot, lambda: any("pong: second ask" in line
                                       for line in _chat_lines(app))))
                self.assertEqual(self._queue_box(screen), [])
                self.assertEqual(screen._queue, [])

        asyncio.run(_run())

    def test_a_queued_message_survives_a_repaint_and_a_poll(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen)
                await screen._send("queued one")
                self.assertTrue(await _until(
                    pilot, lambda: any("queued one" in line
                                       for line in self._queue_box(screen))))
                # several polls land while it waits: the strip keeps it, and
                # the transcript is never given a queued row to take away
                await pilot.pause(0.3)
                self.assertIn("1. queued one", self._queue_box(screen))
                self.assertFalse([line for line in _chat_lines(app)
                                  if "queued" in line or "queued one" in line],
                                 _chat_lines(app))
                # and a full repaint from the server's own answer keeps it too
                data = await asyncio.to_thread(cockpit.get_conversation, "c1")
                await screen._render_data(data)
                await pilot.pause(0.05)
                self.assertIn("1. queued one", self._queue_box(screen))
                self.assertFalse([line for line in _chat_lines(app)
                                  if "queued" in line or "queued one" in line],
                                 _chat_lines(app))

        asyncio.run(_run())

    def test_a_sent_message_survives_a_repaint_and_a_stop(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen, text="keep me")
                self.assertTrue(any("keep me" in line for line in _chat_lines(app)))
                # a repaint (what a rollover forces) does not lose it
                data = await asyncio.to_thread(cockpit.get_conversation, "c1")
                await screen._render_data(data)
                await pilot.pause(0.05)
                self.assertTrue(any("keep me" in line for line in _chat_lines(app)))
                # ctrl+x, confirmed: the turn stops and the message stays
                await pilot.press("ctrl+x")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query("#stop-confirm")) == 1))
                await pilot.click("#stop-yes")
                self.assertTrue(await _until(
                    pilot, lambda: cockpit.stop_calls == ["c1"]))
                self.assertTrue(await _until(
                    pilot, lambda: self._badge(app) == "idle"))
                await pilot.pause(0.1)
                lines = _chat_lines(app)
                self.assertTrue(any("keep me" in line for line in lines), lines)
                self.assertTrue(any("stopped" in line for line in lines), lines)
                self.assertEqual(self._thinking_rows(app), [])

        asyncio.run(_run())

    def test_ctrl_x_asks_first_and_cancelling_leaves_the_turn_running(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen)
                await pilot.press("ctrl+x")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query("#stop-confirm")) == 1))
                # cancelling from the row: nothing is stopped
                await pilot.click("#stop-no")
                self.assertEqual(list(screen.query("#stop-confirm")), [])
                self.assertEqual(cockpit.stop_calls, [])
                self.assertTrue(screen._turn_running())
                self.assertTrue(self._thinking_rows(app))
                # and the same answer from the keyboard, focus off the input
                screen.query_one("#chat-send").focus()
                await pilot.press("ctrl+x")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query("#stop-confirm")) == 1))
                await pilot.press("n")
                self.assertTrue(await _until(
                    pilot, lambda: list(screen.query("#stop-confirm")) == []))
                self.assertEqual(cockpit.stop_calls, [])
                self.assertTrue(screen._turn_running())
                # the turn really did keep running: its reply still lands
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: any("pong: first ask" in line
                                       for line in _chat_lines(app))))

        asyncio.run(_run())

    def test_ctrl_x_confirmed_stops_the_turn_and_the_chat_stays_usable(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen, text="long one")
                # the y answer, with the focus off the input
                screen.query_one("#chat-send").focus()
                await pilot.press("ctrl+x")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query("#stop-confirm")) == 1))
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: cockpit.stop_calls == ["c1"]))
                self.assertTrue(await _until(
                    pilot, lambda: self._badge(app) == "idle"))
                self.assertEqual(list(screen.query("#stop-confirm")), [])
                # no stale thinking line, no timer, an input that still works
                self.assertEqual(self._thinking_rows(app), [])
                self.assertIsNone(screen._poll_timer)
                self.assertFalse(screen.query_one("#chat-input").disabled)
                self.assertEqual(screen._stop_inflight, False)
                cockpit.turn_gate = None
                await screen._send("next one")
                self.assertTrue(await _until(
                    pilot, lambda: any("pong: next one" in line
                                       for line in _chat_lines(app))))
                self.assertEqual(len(cockpit.calls_of("send_message")), 2)
                self.assertEqual(self._badge(app), "idle")

        asyncio.run(_run())

    def test_ctrl_x_on_an_idle_chat_is_a_calm_no_op(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                await pilot.press("ctrl+x")
                await pilot.pause(0.1)
                # no confirmation row, no stop request, nothing broken
                self.assertEqual(list(screen.query("#stop-confirm")), [])
                self.assertEqual(cockpit.stop_calls, [])
                self.assertEqual(self._badge(app), "idle")
                self.assertEqual(
                    _widget_plain(screen.query_one("#chat-status")).strip(),
                    "nothing is running")
                # and the chat takes a message immediately afterwards
                await screen._send("still here")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 1))
                self.assertTrue(await _until(
                    pilot, lambda: any("pong: still here" in line
                                       for line in _chat_lines(app))))

        asyncio.run(_run())

    def test_the_thinking_line_keeps_ticking_and_survives_a_repaint(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen)
                # a step counter and a spinner frame, both really moving
                self.assertTrue(await _until(
                    pilot, lambda: any("(step " in line
                                       for line in self._thinking_rows(app))))
                first = self._thinking_rows(app)[0]
                frames = set(fleet_tui_model.SPINNER_FRAMES)
                self.assertTrue(frames & set(first), first)
                screen._advance_spinner()
                await pilot.pause(0.05)
                second = self._thinking_rows(app)[0]
                self.assertNotEqual(first, second)
                self.assertIn("(step ", second)
                # a repaint (what a session rollover forces) keeps the line,
                # its step counter and its elapsed clock
                data = await asyncio.to_thread(cockpit.get_conversation, "c1")
                await screen._render_data(data)
                await pilot.pause(0.05)
                after = self._thinking_rows(app)
                self.assertEqual(len(after), 1, after)
                self.assertIn("(step ", after[0])
                self.assertTrue(frames & set(after[0]), after[0])
                self.assertTrue(screen._spinner_timer is not None)
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: self._thinking_rows(app) == []))
                self.assertIsNone(screen._spinner_timer)

        asyncio.run(_run())

    def test_a_long_turn_keeps_one_thinking_line_and_takes_it_down_at_the_reply(
        self,
    ):
        """Minutes of ticks and steps keep ONE line, which really moves.

        The spinner timer, the one-second poll and every step the server
        reports all repaint the live line. Each of them must land on the same
        row: the log grows no new row, the one ``thinking...`` line shows the
        new step and the new elapsed time, and the line is gone the moment the
        reply arrives -- leaving no stale thinking row in the transcript.
        """
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                await self._busy_chat(pilot, cockpit, screen, text="long ask")
                self.assertTrue(await _until(
                    pilot, lambda: any("(step " in line
                                       for line in self._thinking_rows(app))))
                # The turn started at NOW: from here the fake's clock moves on,
                # so every tick is another minute of elapsed time on the line.
                cockpit.turns["c1"]["started_at"] = self.NOW
                rows = len(_chat_lines(app))
                first_row = screen._thinking_row
                self.assertIsNotNone(first_row)
                seen = []
                for minute in range(1, 7):
                    cockpit.now = self.NOW + minute * 60
                    # the spinner timer's own callback: one elapsed-time tick
                    screen._advance_spinner()
                    await pilot.pause(0.05)
                    expected = "%dm00s" % minute
                    self.assertTrue(await _until(
                        pilot, lambda: [line for line in self._thinking_rows(app)
                                        if expected in line] != [], timeout=1.0))
                    shown = self._thinking_rows(app)
                    self.assertEqual(len(shown), 1, shown)
                    line = shown[0]
                    seen.append(line)
                    # one line, in place: the log itself grew no row at all
                    self.assertEqual(len(_chat_lines(app)), rows, line)
                    self.assertIn("thinking...", line)
                    self.assertIn("(step ", line)
                # every tick rewrote the same row: six distinct contents, and
                # the very widget the turn started with is still the one shown
                self.assertEqual(len(set(seen)), len(seen), seen)
                self.assertIs(screen._thinking_row, first_row)
                self.assertEqual(len(self._thinking_rows(app)), 1)
                self.assertIn("6m00s", self._thinking_rows(app)[0])
                # the reply lands: the live line goes now, and only the
                # conversation stays
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot,
                    lambda: "pong: long ask" in "\n".join(_chat_lines(app))))
                self.assertEqual(self._thinking_rows(app), [])
                lines = _chat_lines(app)
                self.assertFalse(
                    any(line.startswith("thinking...") for line in lines), lines)
                self.assertIn("You: long ask", lines)
                self.assertIn("pong: long ask", lines)
                self.assertLess(lines.index("You: long ask"),
                                lines.index("pong: long ask"))
                self.assertIsNone(screen._thinking_row)
                self.assertIsNone(screen._spinner_timer)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiChatAgents(unittest.TestCase):
    """The chat's live agents panel and the log modal it opens.

    The panel is always there -- one dim ``agents: idle`` line when nothing is
    working, one clickable line per agent otherwise -- sits between the usage
    strip and the transcript, fits 80x24, dims what finished and drops it after
    the fade window, and a click opens that agent's own log, which polls while
    the agent runs and stops its timer when the modal closes.
    """

    NOW = 2000.0

    @staticmethod
    def _app(cockpit, ascii_only=False):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            ascii_only=ascii_only,
            clock=lambda: TestFleetTuiChatAgents.NOW,
            cockpit_client=cockpit,
        )

    @staticmethod
    def _agent(agent_id, **kwargs):
        agent = {
            "id": agent_id,
            "role": "chat",
            "provider": "vibe",
            "model": "deepseek-v4-1-flash-1017",
            "effort": "high",
            "machine": "vivobook",
            "status": "running",
            "activity": "thinking",
            "steps": 1,
            "started_at": TestFleetTuiChatAgents.NOW - 5.0,
            "finished_at": None,
            "task_id": None,
        }
        agent.update(kwargs)
        return agent

    def _screen(self, conv, **kwargs):
        kwargs.setdefault("agent_clock", lambda: self.NOW)
        return fleet_tui.ChatScreen(conversation=conv, vibe_home="/tmp", **kwargs)

    def test_the_panel_box_is_hidden_while_nothing_runs(self):
        """With no agent working, the whole box is gone: no heading, no lines."""
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c1", "alpha", "chat one", 30.0)
            cockpit.add_conversation(conv, messages=[])
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: app.screen is screen
                    and list(screen.query("#agents-lines")) != []
                    and list(screen.query("#chat-agents")) != []))
                # its own box, between the usage strip and the transcript
                ids = [getattr(w, "id", None) for w in screen.children]
                self.assertIn("chat-agents", ids)
                self.assertLess(ids.index("chat-usage"), ids.index("chat-agents"))
                self.assertLess(ids.index("chat-agents"), ids.index("chat-log"))
                box = screen.query_one("#chat-agents")
                # idle: the box, its heading and its lines take no room at all
                self.assertFalse(box.display)
                self.assertEqual(list(screen.query("#agents-lines")[0].children), [])
                self.assertEqual(len(screen.query(fleet_tui.AgentLine)), 0)
                # the heading is what the box is for, and it never says "idle"
                self.assertEqual(
                    _widget_plain(screen.query_one("#agents-heading")).strip(),
                    "Agents")
                # nothing is running, so the panel does not keep the poll alive
                self.assertIsNone(screen._poll_timer)

        asyncio.run(_run())

    def test_one_clickable_line_per_agent_with_its_identity(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c2", "alpha", "chat two", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c2", [
                self._agent("turn:c2", role="boss", provider="antigravity",
                            model="Gemini Neon (High)", activity="bash: fleet-submit",
                            steps=4),
                self._agent("attempt:worker_9", role="worker", provider="claude",
                            model="sonnet", effort="medium", machine="worker1",
                            status="queued", activity="queued", steps=None,
                            short_name="panel-wrap", started_at=None),
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen
                    and len(screen.query(fleet_tui.AgentLine)) == 2))
                lines = list(screen.query(fleet_tui.AgentLine))
                boss, worker = (_widget_plain(line) for line in lines)
                # symbol, real model, job, readable machine, short task name,
                # activity, elapsed -- one compact line, in that order
                self.assertTrue(
                    boss.startswith("\u25cf Gemini Neon (High) boss @vivobook"), boss)
                self.assertIn("bash: fleet-submit", boss)
                self.assertTrue(boss.endswith("5s"), boss)
                self.assertTrue(worker.startswith("\u25cb sonnet worker @worker1"), worker)
                self.assertIn("panel-wrap", worker)
                self.assertIn("queued", worker)
                # a queued agent has no clock yet: no duration is invented
                self.assertNotIn("0s", worker)
                # every line fits the 80-column terminal, no wrapping
                for line in lines:
                    self.assertLessEqual(len(_widget_plain(line)), 78)
                self.assertEqual(list(screen.query("#agents-note-0")), [])
                self.assertTrue(screen.query_one("#chat-agents").display)
                # the panel keeps polling while an agent is still working
                self.assertIsNotNone(screen._poll_timer)
                self.assertTrue(screen._agents_active())

        asyncio.run(_run())

    def test_a_finished_agent_is_dimmed_and_fades_after_the_window(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c3", "beta", "chat three", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c3", [
                self._agent("turn:c3", status="done", activity="done", steps=3,
                            started_at=self.NOW - 65.0,
                            finished_at=self.NOW - 5.0),
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen
                    and len(screen.query(fleet_tui.AgentLine)) == 1))
                line = screen.query(fleet_tui.AgentLine).first()
                self.assertIn("chat-agent-done", line.classes)
                self.assertIn("dim", str(line.styles.text_style))
                # done: the check symbol, the real model, the job ...
                self.assertIn("\u2713 deepseek-v4-1-flash-1017 chat",
                              _widget_plain(line))
                # ... and the clock stopped when the agent finished: 60 s
                # worked, even though the row is still fading out
                self.assertIn("@vivobook done 1m00s", _widget_plain(line))
                # past the fade window the same answer draws nothing
                screen._agent_clock = lambda: self.NOW + 60.0
                await screen._apply_agents(cockpit.agents["c3"])
                await pilot.pause(0.05)
                self.assertEqual(len(screen.query(fleet_tui.AgentLine)), 0)
                # nothing left to show: the box hides itself again
                self.assertFalse(screen.query_one("#chat-agents").display)
                self.assertEqual(
                    list(screen.query_one("#agents-lines").children), [])

        asyncio.run(_run())

    def test_clicking_an_agent_line_opens_its_log_and_the_modal_stops_polling(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c4", "alpha", "chat four", 30.0)
            cockpit.add_conversation(conv, messages=[])
            worker = self._agent("attempt:worker_5", role="worker", provider="vibe",
                                 model="deepseek", machine="worker1",
                                 activity="writing the patch", steps=None,
                                 task_id="t-1")
            cockpit.add_agents("c4", [worker])
            cockpit.add_agent_log("c4", "attempt:worker_5",
                                  ["worker: cloning t-1", "worker: editing a.py"],
                                  running=True)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen
                    and len(screen.query(fleet_tui.AgentLine)) == 1))
                await pilot.click("#agent-0")
                self.assertTrue(await _until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.AgentLogScreen)))
                modal = app.screen
                self.assertEqual(modal.conversation_id, "c4")
                self.assertEqual(modal.agent["id"], "attempt:worker_5")
                self.assertTrue(await _until(
                    pilot, lambda: "worker: cloning t-1"
                    in _widget_plain(modal.query_one("#agent-log-text"))))
                self.assertIn("worker", _widget_plain(modal.query_one("#agent-log-title")))
                self.assertIn("@worker1", _widget_plain(modal.query_one("#agent-log-title")))
                # it is polling while the agent runs, and it stops when the
                # agent is over
                self.assertIsNotNone(modal._poll_timer)
                cockpit.add_agent_log("c4", "attempt:worker_5",
                                      ["worker: cloning t-1", "worker: done"], running=False)
                self.assertTrue(await _until(
                    pilot, lambda: modal._poll_timer is None))
                self.assertIn("worker: done",
                              _widget_plain(modal.query_one("#agent-log-text")))
                self.assertIn("finished", _widget_plain(modal.query_one("#agent-log-status")))
                # closing with q pops back and leaves no timer behind
                await pilot.press("q")
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                self.assertIsNone(modal._poll_timer)

        asyncio.run(_run())

    def test_closing_the_log_while_a_poll_is_in_flight_is_safe(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            cockpit.add_conversation(
                _cockpit_conversation("c5", "alpha", "chat five", 30.0), messages=[])
            agent = self._agent("turn:c5", role="boss", activity="thinking", steps=2)
            cockpit.add_agents("c5", [agent])
            cockpit.add_agent_log("c5", "turn:c5", ["line one"], running=True)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                modal = fleet_tui.AgentLogScreen("c5", agent)
                app.push_screen(modal)
                self.assertTrue(await _until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.AgentLogScreen)))
                # a poll is in flight when the human hits escape
                gate = threading.Event()
                original = cockpit.agent_log

                def slow_log(conversation_id, agent_id):
                    gate.wait(5.0)
                    return original(conversation_id, agent_id)

                cockpit.agent_log = slow_log
                calls_before = len(cockpit.calls_of("agent_log"))
                task = asyncio.get_running_loop().create_task(modal._poll_once())
                await pilot.pause(0.05)
                await pilot.press("escape")
                gate.set()
                await task
                self.assertTrue(await _until(pilot, lambda: app.screen is not modal))
                self.assertIsNone(modal._poll_timer)
                self.assertGreater(len(cockpit.calls_of("agent_log")), calls_before)
                # the wait did not wedge the chat behind it
                self.assertTrue(app.screen is not modal)

        asyncio.run(_run())

    def test_a_404_log_is_reported_and_stops_the_timer(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            cockpit.add_conversation(
                _cockpit_conversation("c6", "alpha", "chat six", 30.0), messages=[])
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                modal = fleet_tui.AgentLogScreen("c6", self._agent("turn:c6"))
                app.push_screen(modal)
                self.assertTrue(await _until(
                    pilot, lambda: "unknown agent"
                    in _widget_plain(modal.query_one("#agent-log-status"))))
                self.assertIsNone(modal._poll_timer)

        asyncio.run(_run())

    def test_the_panel_fits_80x24_and_every_other_terminal(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c8", "alpha", "chat eight", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c8", [
                self._agent("turn:c8", role="boss", provider="antigravity",
                            model="Gemini Neon (High)",
                            activity="bash: fleet-submit --project neon-boss",
                            steps=12),
                self._agent("sub:1", role="subagent", provider="claude",
                            model="sonnet", effort="medium", machine="worker1",
                            activity="reading fleet_tui.py", steps=3),
                self._agent("attempt:worker_2", role="worker", provider="vibe",
                            model="deepseek", machine="worker1",
                            status="queued", activity="queued", steps=None,
                            started_at=None),
                self._agent("attempt:critic_2", role="critic", provider="vibe",
                            model="deepseek", status="done", activity="done",
                            finished_at=self.NOW - 1.0),
                self._agent("attempt:critic_1", role="critic", provider="vibe",
                            model="deepseek", status="failed",
                            activity="failed: exit 1",
                            finished_at=self.NOW - 2.0),
            ])
            # 80x24 is the contract; the wide sizes and a narrow Termux width
            # must clip, never wrap or push the transcript away.
            for size in ((80, 24), (100, 30), (140, 44), (46, 20)):
                app = self._app(cockpit)
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    screen = self._screen(conv)
                    app.push_screen(screen)
                    self.assertTrue(await _until(
                        pilot, lambda: app.screen is screen
                        and len(screen.query_one("#agents-lines").children) == 4),
                        size)
                    panel = screen.query_one("#chat-agents")
                    rows = list(screen.query_one("#agents-lines").children)
                    # three agents spelled out, the two that did not fit in
                    # one "+N more" note: four lines at most
                    self.assertEqual(len(screen.query(fleet_tui.AgentLine)), 3, size)
                    self.assertEqual(_widget_plain(rows[-1]).strip(),
                                     "agents: +2 more", size)
                    self.assertTrue(panel.display)
                    # the box holds the heading plus at most five rows
                    self.assertLessEqual(panel.size.height, 7, size)
                    for row in rows:
                        text = _widget_plain(row)
                        self.assertLessEqual(len(text), size[0] - 2, (size, text))
                        self.assertEqual(row.size.height, 1, (size, text))
                    # the transcript keeps the rest of the screen
                    self.assertGreaterEqual(
                        screen.query_one("#chat-log").size.height, 3, size)

        asyncio.run(_run())

    def test_a_send_while_an_agent_polls_keeps_the_optimistic_rows(self):
        """Blocking 5: a poll that lands before the server has the new turn.

        The panel keeps polling while a worker runs or fades, so a message sent
        in that window meets a poll whose answer has no turn yet. That silence
        must not be read as "the turn is over": the user's own row, the
        thinking row and the locked input all stay.
        """
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c20", "alpha", "chat twenty", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c20", [self._agent("attempt:worker_20",
                                                   role="worker",
                                                   machine="worker1",
                                                   activity="writing the patch")])
            posted = threading.Event()
            release = threading.Event()
            original = cockpit.send_message

            def slow_send(conversation_id, text, async_=False):
                posted.set()
                release.wait(5.0)
                return original(conversation_id, text, async_)

            cockpit.send_message = slow_send
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query(fleet_tui.AgentLine)) == 1))
                self.assertIsNotNone(screen._poll_timer)
                await screen._send("hello there")
                self.assertTrue(await _until_sleep(posted.is_set))
                # several polls land while the POST is still in flight
                await pilot.pause(0.25)
                self.assertTrue(screen._sending)
                self.assertTrue(screen._awaiting_send)
                self.assertFalse(screen.query_one("#chat-input").disabled)
                self.assertIsNotNone(screen._thinking_row)
                self.assertIn("hello there", "\n".join(_chat_lines(app)))
                self.assertEqual(len(screen.query(fleet_tui.AgentLine)), 1)
                # once the server answers, the turn is followed and finished
                release.set()
                self.assertTrue(await _until(
                    pilot, lambda: "pong: hello there"
                    in "\n".join(_chat_lines(app))))
                self.assertFalse(screen._sending)
                self.assertFalse(screen.query_one("#chat-input").disabled)

        asyncio.run(_run())

    def test_back_to_back_agent_payloads_are_coalesced_not_dropped(self):
        """Blocking 6: two paints at once must not lose the newer payload."""
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c21", "alpha", "chat twenty one", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c21", [self._agent("turn:c21", role="boss",
                                                   provider="antigravity",
                                                   model="Gemini Neon (High)",
                                                   activity="thinking")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen
                    and len(screen.query(fleet_tui.AgentLine)) == 1))
                first = [self._agent("turn:c21", role="chat", activity="thinking")]
                second = [self._agent("turn:c21", role="worker", machine="worker1",
                                      activity="writing the patch")]
                await asyncio.gather(screen._apply_agents(first),
                                     screen._apply_agents(second))
                await pilot.pause(0.05)
                # the newer payload won, exactly once and fully painted
                self.assertEqual(screen._agents[0]["role"], "worker")
                lines = list(screen.query(fleet_tui.AgentLine))
                self.assertEqual(len(lines), 1)
                text = _widget_plain(lines[0])
                self.assertIn("worker", text)
                self.assertIn("@worker1", text)
                self.assertEqual(
                    len(screen.query_one("#agents-lines").children), 1)

        asyncio.run(_run())

    def test_a_ticking_worker_line_is_repainted_where_it_stands(self):
        """A poll that only moves the clock on keeps the very same row.

        The line counts its seconds up, so every poll has new words for it; the
        row itself must never leave the box above the transcript (taking it
        down and mounting it again shrinks that box for a frame and moves the
        whole chat by a line).
        """
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c24", "alpha", "chat twenty four", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c24", [
                self._agent("attempt:worker_24", role="worker", machine="worker1",
                            activity="writing the patch"),
            ])
            now = {"value": self.NOW}
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv, agent_clock=lambda: now["value"])
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query(fleet_tui.AgentLine)) == 1))
                line = screen.query(fleet_tui.AgentLine).first()
                panel = screen.query_one("#agents-lines")
                height = screen.query_one("#chat-agents").size.height
                self.assertTrue(_widget_plain(line).endswith("5s"),
                                _widget_plain(line))
                seconds = []
                for _ in range(5):
                    now["value"] += 1.0
                    await screen._apply_agents(cockpit.agents["c24"])
                    await pilot.pause(0.02)
                    # same widget, same place, same box: new words only
                    self.assertEqual(len(list(panel.children)), 1)
                    self.assertIs(list(panel.children)[0], line)
                    self.assertEqual(screen.query_one("#chat-agents").size.height,
                                     height)
                    seconds.append(_widget_plain(line).split()[-1])
                self.assertEqual(seconds, ["6s", "7s", "8s", "9s", "10s"])

        asyncio.run(_run())

    def test_the_mount_never_clobbers_the_agents_it_loaded(self):
        """Blocking 6: the idle panel is painted before the transcript loads."""
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c22", "alpha", "chat twenty two", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c22", [self._agent("attempt:worker_22",
                                                   role="worker",
                                                   activity="writing the patch")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query(fleet_tui.AgentLine)) == 1))
                # the worker keeps the poll alive: no later idle paint may win
                await pilot.pause(0.2)
                self.assertEqual(len(screen.query(fleet_tui.AgentLine)), 1)
                self.assertEqual(list(screen.query("#agents-idle")), [])

        asyncio.run(_run())

    def test_a_fading_agent_expires_on_its_own_and_the_poll_stops(self):
        """The fade window ends the poll from the timer, not from a test call."""
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c23", "alpha", "chat twenty three", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c23", [self._agent("attempt:worker_23",
                                                   role="worker",
                                                   activity="writing the patch")])
            now = {"value": self.NOW}
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv, agent_clock=lambda: now["value"])
                screen._poll_delay = 0.02
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query(fleet_tui.AgentLine)) == 1))
                self.assertIsNotNone(screen._poll_timer)
                # the worker finishes: the panel keeps it, dimmed, and polls on
                cockpit.add_agents("c23", [self._agent("attempt:worker_23",
                                                       role="worker", status="done",
                                                       activity="done",
                                                       finished_at=self.NOW)])
                self.assertTrue(await _until(
                    pilot, lambda: "chat-agent-done" in
                    screen.query(fleet_tui.AgentLine).first().classes))
                self.assertIsNotNone(screen._poll_timer)
                # past the fade window the timer stops by itself
                now["value"] = self.NOW + 60.0
                self.assertTrue(await _until(pilot,
                                             lambda: screen._poll_timer is None))
                # the faded agent took the whole box with it
                self.assertFalse(screen.query_one("#chat-agents").display)

        asyncio.run(_run())

    def test_ascii_mode_uses_ascii_dots(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c7", "alpha", "chat seven", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.add_agents("c7", [self._agent("turn:c7", activity="thinking")])
            app = self._app(cockpit, ascii_only=True)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen
                    and len(screen.query(fleet_tui.AgentLine)) == 1))
                text = _widget_plain(screen.query(fleet_tui.AgentLine).first())
                # ascii symbol for a running agent, then the same fields
                self.assertTrue(
                    text.startswith("* deepseek-v4-1-flash-1017 chat @vivobook"),
                    text)
                self.assertIn("thinking", text)
                self.assertTrue(text.isascii())

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiTaskActions(unittest.TestCase):
    """Task actions on the main screen: ``c``/``r``/``e`` two-press, ``l`` log,
    and every abort path (other key, Esc, selection/filter change, 30 s idle)."""

    @staticmethod
    def _app(cockpit=None, clock=None):
        return fleet_tui.FleetTuiApp(
            client=_client_with([_active_task()]),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=clock or (lambda: 2000.0),
            cockpit_client=cockpit,
        )

    async def _select(self, pilot, app, task_id):
        if app.state_filter != "all":
            await _cycle_filter_to_all(pilot, app)
        selector = "#task-%s" % sanitize(task_id)
        # the chips only mount once the initial loaded snapshot has been
        # replaced by the finished fetch, which is slow on a busy machine
        assert await _until(
            pilot, lambda: _fetch_idle(app) and len(app.query(selector)) == 1,
            timeout=5.0
        ), selector
        chip = app.query_one(selector)
        await pilot.click(chip)
        assert await _until(
            pilot, lambda: (app.selected or {}).get("task_id") == task_id, timeout=5.0
        ), app.selected

    def test_one_press_prepares_only_and_the_second_press_confirms(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                await pilot.press("c")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                self.assertEqual(len(cockpit.calls_of("prepare_action")), 1)
                self.assertEqual(cockpit.calls_of("prepare_action")[0][1],
                                 ("t-ready", "cancel", None))
                # one press = no confirm call, ever
                self.assertEqual(cockpit.calls_of("confirm_action"), [])
                self.assertIn("c again to cancel t-ready", app._status_text)
                self.assertIn("(Esc cancels)", app._status_text)
                # second press on the same task confirms
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_action")) == 1))
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_action")[0][1][0], "t-ready")
                self.assertIn("cancel t-ready", app._status_text)
                # r works the same way
                await pilot.press("r")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("prepare_action")) == 2))
                self.assertEqual(cockpit.calls_of("prepare_action")[1][1],
                                 ("t-ready", "requeue", None))
                self.assertIn("r again to requeue t-ready", app._status_text)
                await pilot.press("r")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_action")) == 2))

        asyncio.run(_run())

    def test_esc_and_any_other_key_abort_the_pending_action(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                await pilot.press("c")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("escape")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_action")) == 1))
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_action"), [])
                # arm again, then any other key aborts
                await pilot.press("c")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_action")) == 2))
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_action"), [])

        asyncio.run(_run())

    def test_selection_change_and_filter_change_drop_the_pending_action(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                await pilot.press("c")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                # a selection change aborts (best-effort abort call)
                await pilot.click(app.query_one("#task-t-rev"))
                self.assertTrue(await _until(pilot, lambda: app._pending_action is None))
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_action")) == 1))
                self.assertEqual(cockpit.calls_of("confirm_action"), [])
                # arm for t-rev, then a filter change drops it
                await pilot.press("c")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("f")
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_action")) == 2))
                self.assertEqual(cockpit.calls_of("confirm_action"), [])

        asyncio.run(_run())

    def test_a_pending_action_never_survives_30s_of_idle(self):
        async def _run():
            state = {"t": 2000.0}
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit, clock=lambda: state["t"])
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                await pilot.press("c")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                self.assertEqual(app._pending_action["armed_at"], 2000.0)
                state["t"] = 2031.0  # 31 s idle: expired client-side
                self.assertTrue(await _until(pilot, lambda: app._pending_action is None,
                                             timeout=3.0))
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_action")) == 1))
                self.assertEqual(app._status_text, "")  # the status line is dropped
                self.assertEqual(cockpit.calls_of("confirm_action"), [])
                # and a later press starts a fresh prepare, not a confirm
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("prepare_action")) == 2))
                self.assertEqual(cockpit.calls_of("confirm_action"), [])

        asyncio.run(_run())

    def test_l_opens_the_log_screen_and_esc_returns(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                await pilot.press("l")
                self.assertTrue(await _until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.LogScreen)))
                self.assertEqual(len(cockpit.calls_of("task_log")), 1)
                self.assertEqual(cockpit.calls_of("task_log")[0][1], ("t-ready",))
                text = _widget_plain(app.screen.query_one("#log-text"))
                self.assertIn("log line A for t-ready", text)
                self.assertIn("log line B for t-ready", text)
                title = _widget_plain(app.screen.query_one("#log-title"))
                self.assertIn("t-ready", title)
                await pilot.press("escape")
                self.assertTrue(await _until(
                    pilot, lambda: not isinstance(app.screen, fleet_tui.LogScreen)))
                self.assertEqual(cockpit.calls_of("task_log")[0][1], ("t-ready",))

        asyncio.run(_run())

    def test_e_requires_a_note_then_prepares_and_a_second_e_confirms(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-act")
                await pilot.press("e")
                self.assertTrue(await _until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.NoteScreen)))
                # an empty note is refused: no prepare call
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertEqual(cockpit.calls_of("prepare_action"), [])
                error = _widget_plain(app.screen.query_one("#note-error"))
                self.assertIn("a note is required", error)
                # type the note and press enter: prepare note-requeue
                app.screen.query_one("#note-input").value = "more memory please"
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("prepare_action")) == 1))
                self.assertEqual(cockpit.calls_of("prepare_action")[0][1],
                                 ("t-act", "note-requeue", "more memory please"))
                self.assertTrue(await _until(
                    pilot, lambda: not isinstance(app.screen, fleet_tui.NoteScreen)))
                self.assertIsNotNone(app._pending_action)
                self.assertEqual(app._pending_action["key"], "e")
                # the returned summary is shown before confirming
                self.assertIn("e again to note-requeue t-act with note: more memory please",
                              app._status_text)
                self.assertEqual(cockpit.calls_of("confirm_action"), [])
                # a second e confirms
                await pilot.press("e")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_action")) == 1))
                self.assertEqual(cockpit.calls_of("confirm_action")[0][1][0], "t-act")
                self.assertIsNone(app._pending_action)
                self.assertIn("note-requeue t-act", app._status_text)

        asyncio.run(_run())

    def test_a_failed_action_keeps_the_detail_and_carries_the_error_in_the_status(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.errors["confirm_action"] = fleet_tui.CockpitError(
                409, "unknown or expired pending action")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                # the detail pane is fetched separately from the rows
                self.assertTrue(await _until(
                    pilot, lambda: "t-ready" in app.detail_text(), timeout=5.0))
                detail_before = app.detail_text()
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: app._pending_action is not None, timeout=5.0))
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_action")) == 1,
                    timeout=5.0))
                # the error is reported and the pending action dropped; wait for
                # both so neither assertion races the failing call's handling
                self.assertTrue(await _until(
                    pilot,
                    lambda: "unknown or expired pending action" in app._status_text
                    and app._pending_action is None,
                    timeout=5.0,
                ), app._status_text)
                self.assertIn("cockpit:", app._status_text)
                self.assertIsNone(app._pending_action)
                # the transcript/detail on screen was not lost
                self.assertIn("t-ready", app.detail_text())
                self.assertEqual(detail_before.splitlines()[0],
                                 app.detail_text().splitlines()[0])

        asyncio.run(_run())

    def test_a_failed_prepare_is_reported_in_the_status_line(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.errors["prepare_action"] = fleet_tui.CockpitError(400, "unknown action")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: "unknown action" in app._status_text))
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_action"), [])

        asyncio.run(_run())

    def test_task_keys_need_a_cockpit_and_stay_inert_off_the_main_screen(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app, "t-ready")
                # on a pushed screen the task keys do nothing
                await pilot.press("v")
                self.assertTrue(await _until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)))
                await pilot.press("c")
                await pilot.pause(0.1)
                self.assertEqual(cockpit.calls_of("prepare_action"), [])
                await pilot.press("escape")
                self.assertTrue(await _until(
                    pilot, lambda: not isinstance(app.screen, fleet_tui.ConversationsScreen)))
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("prepare_action")) == 1))
            # without a cockpit the key reports it instead of raising
            app2 = self._app(None)
            async with app2.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select(pilot, app2, "t-ready")
                await pilot.press("c")
                self.assertTrue(await _until(
                    pilot, lambda: "cockpit not configured" in app2._status_text))
                self.assertIsNone(app2._pending_action)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiMachines(unittest.TestCase):
    """Step 3: ``P``/``U`` on the selected machine box with the same
    two-press prepare/confirm flow as ``c``/``r``, Esc/selection aborts, the
    paused box word, and the status line on a failed confirm."""

    @staticmethod
    def _app(cockpit=None, clock=None, runners=None):
        client = _client_with([_active_task()])
        if runners is not None:
            client._runners = list(runners)
        return fleet_tui.FleetTuiApp(
            client=client,
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=clock or (lambda: 2000.0),
            cockpit_client=cockpit,
        )

    async def _select_machine(self, pilot, app, runner):
        await app.select_runner(runner)
        await pilot.pause(0.05)
        assert (app.selected or {}).get("runner") == runner, app.selected

    def test_p_twice_pauses_the_selected_machine(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select_machine(pilot, app, "vivobook")
                await pilot.press("P")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                self.assertEqual(len(cockpit.calls_of("prepare_machine_action")), 1)
                self.assertEqual(cockpit.calls_of("prepare_machine_action")[0][1],
                                 ("vivobook", "pause"))
                # one press = no confirm call, ever
                self.assertEqual(cockpit.calls_of("confirm_machine_action"), [])
                self.assertIn("P again to pause vivobook", app._status_text)
                self.assertIn("(Esc cancels)", app._status_text)
                # second press on the same machine confirms
                await pilot.press("P")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_machine_action")) == 1))
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_machine_action")[0][1][0],
                                 "vivobook")
                self.assertIn("pause vivobook -> ok (paused)", app._status_text)
                self.assertTrue(cockpit._machine("vivobook")["paused"])
                # U resumes the same way
                await pilot.press("U")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("prepare_machine_action")) == 2))
                self.assertEqual(cockpit.calls_of("prepare_machine_action")[1][1],
                                 ("vivobook", "resume"))
                self.assertIn("U again to resume vivobook", app._status_text)
                await pilot.press("U")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_machine_action")) == 2))
                self.assertIn("resume vivobook -> ok (resumed)", app._status_text)
                self.assertFalse(cockpit._machine("vivobook")["paused"])

        asyncio.run(_run())

    def test_esc_and_selection_change_abort_the_pending_machine_action(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select_machine(pilot, app, "vivobook")
                await pilot.press("P")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("escape")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_machine_action")) == 1))
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_machine_action"), [])
                # arm again, then a selection change aborts
                await pilot.press("P")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await self._select_machine(pilot, app, "worker1")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is None))
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("abort_machine_action")) == 2))
                self.assertEqual(cockpit.calls_of("confirm_machine_action"), [])
                # any other key aborts too
                await self._select_machine(pilot, app, "vivobook")
                await pilot.press("U")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("f")  # filter change: another key aborts first
                await pilot.pause(0.05)
                self.assertIsNone(app._pending_action)
                self.assertEqual(cockpit.calls_of("confirm_machine_action"), [])

        asyncio.run(_run())

    def test_pause_on_an_already_paused_machine_is_honest(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit._machine("vivobook")["paused"] = True
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select_machine(pilot, app, "vivobook")
                await pilot.press("P")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("P")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_machine_action")) == 1))
                await pilot.pause(0.05)
                self.assertIn("already paused", app._status_text)
                self.assertTrue(cockpit._machine("vivobook")["paused"])

        asyncio.run(_run())

    def test_a_failed_confirm_is_reported_in_the_status_line(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.errors["confirm_machine_action"] = fleet_tui.CockpitError(
                409, "unknown or expired pending action")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select_machine(pilot, app, "vivobook")
                await pilot.press("P")
                self.assertTrue(await _until(pilot, lambda: app._pending_action is not None))
                await pilot.press("P")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("confirm_machine_action")) == 1))
                self.assertTrue(await _until(
                    pilot, lambda: "unknown or expired pending action" in app._status_text))
                self.assertIn("cockpit:", app._status_text)
                self.assertIsNone(app._pending_action)
                # the machine was not paused
                self.assertFalse(cockpit._machine("vivobook")["paused"])

        asyncio.run(_run())

    def test_machine_keys_need_a_selection_and_a_cockpit(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # nothing selected: no prepare call, a status message
                await pilot.press("P")
                await pilot.pause(0.05)
                self.assertIn("P: no machine selected", app._status_text)
                self.assertEqual(cockpit.calls_of("prepare_machine_action"), [])
                # a task selection is not a machine
                chip = app.query_one("#task-t-act")
                await pilot.click(chip)
                await pilot.pause(0.05)
                await pilot.press("P")
                await pilot.pause(0.05)
                self.assertIn("P: no machine selected", app._status_text)
                self.assertEqual(cockpit.calls_of("prepare_machine_action"), [])
            # without a cockpit the key reports it instead of raising
            app2 = self._app(None)
            async with app2.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await self._select_machine(pilot, app2, "vivobook")
                await pilot.press("P")
                self.assertTrue(await _until(
                    pilot, lambda: "cockpit not configured" in app2._status_text))
                self.assertIsNone(app2._pending_action)

        asyncio.run(_run())

    def test_a_paused_machine_box_shows_the_state_word(self):
        async def _run():
            runners = _sample_snapshot(2000.0)[1]
            for runner in runners:
                if runner["runner"] == "vivobook":
                    runner["paused"] = True
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit, runners=runners)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.3)
                painted = _painted_text(app)
                # the box title carries the state word, not a new glyph
                self.assertIn("vivobook paused", painted)
                # the DETAILS state line says it too
                await app.select_runner("vivobook")
                await pilot.pause(0.1)
                self.assertRegex(app.detail_text(), r"(?m)^state\s+online · healthy · paused$")

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestStep1cFixes(unittest.TestCase):
    """The four "on the way" fixes: provider word wins the box space fight,
    the empty state never overlaps a box/arrow, a ledgered applied task reads
    "done", and an idle TUI stops repainting 4x a second."""

    # ------------------------------------------------------------------
    # Fix 1: the provider word (vibe/gemini/claude) must win the space fight
    # ------------------------------------------------------------------

    def _canvas(self):
        canvas = fleet_tui.GraphCanvas.__new__(fleet_tui.GraphCanvas)
        canvas._machines = []
        canvas._arrows = []
        canvas._ascii = False
        canvas._frame = 0
        canvas._canvas_size = (80, 24)
        canvas._boxes = {}
        canvas._arrow_layouts = []
        canvas._hit_arrows = {}
        canvas._selection = None
        canvas._empty_lines = []
        canvas._provider_tags = True
        # The box geometry this suite asserts (slot lines, widths) is the one
        # with the metrics bars shown: ``m`` enables them at runtime.
        canvas._show_metrics = True
        canvas._dirty = False
        return canvas

    def _machine(self, runner, provider, role):
        return {
            "runner": runner,
            "online": True,
            "health_ok": True,
            "paused": False,
            "slots": [{"provider": provider, "role": role, "status": role}],
            "load1": 0.5,
            "cpu_count": 4,
            "mem_available_mb": 12288,
            "mem_total_mb": 16384,
        }

    def test_box_slot_lines_keep_the_provider_word_and_fit_the_box(self):
        canvas = self._canvas()
        machines = [
            self._machine("oracle-main", "vibe", "idle"),
            self._machine("vivobook", "antigravity", "worker"),
            self._machine("worker1", "claude", "review"),
        ]
        badges = {"\u25c6", "\u2726", "\u2733", "?"}
        for width in (73, 40, 33, 24, 22, 20, 17, 16, 14):
            for machine in machines:
                bw, bh, lines = canvas._box_shape(machine, width)
                inner = bw - 2
                self.assertLessEqual(bw, max(width, 14))
                for line in lines:
                    if not line.get("port"):
                        continue  # bars line
                    text = "".join(ch for ch, _style in line["cells"])
                    width_cells = fleet_tui._cells_width(line["cells"])
                    # the line fits inside the box borders
                    self.assertLessEqual(
                        1 + width_cells, inner,
                        "slot line %r overflows a %d-wide box at width %d"
                        % (text, bw, width),
                    )
                    # the provider word is there, never a bare badge glyph:
                    # a marker-glyphs-only slot line is only allowed when the
                    # canvas cannot fit even the tag (asserted below to be
                    # impossible for every width >= 14 in tags mode).
                    info = fleet_tui_model.provider_info(line["port"])
                    self.assertIn(info["tag"], text, repr((text, width)))
                    self.assertFalse(
                        set(text) <= badges | {" "},
                        "marker-glyphs-only slot line %r at width %d" % (text, width),
                    )

    def test_box_word_trimmed_before_any_bare_glyph(self):
        canvas = self._canvas()
        machine = self._machine("vivobook", "antigravity", "review")  # gemini + reviewing
        # wide: full tag+word
        bw, _bh, lines = canvas._box_shape(machine, 73)
        slot = [l for l in lines if l.get("port")][0]
        self.assertEqual("".join(ch for ch, _ in slot["cells"]), "\u25d0 gemini reviewing")
        # tight: the trailing word is trimmed, the provider word stays
        bw, _bh, lines = canvas._box_shape(machine, 20)
        slot = [l for l in lines if l.get("port")][0]
        text = "".join(ch for ch, _ in slot["cells"])
        self.assertIn("gemini", text)
        self.assertLess(len(text), len("\u25d0 gemini reviewing"))
        self.assertLessEqual(1 + fleet_tui._cells_width(slot["cells"]), bw - 2)
        # narrowest real canvas (80x24 -> canvas >= 14): the tag still fits,
        # so a bare badge must never appear in tags mode
        for width in (22, 16, 14):
            bw, _bh, lines = canvas._box_shape(machine, width)
            slot = [l for l in lines if l.get("port")][0]
            text = "".join(ch for ch, _ in slot["cells"])
            self.assertIn("gemini", text, "width %d: %r" % (width, text))

    def test_box_slot_lines_never_marker_only_at_140x44_and_80x24(self):
        async def _run():
            for size in ((140, 44), (80, 24)):
                app = fleet_tui.FleetTuiApp(
                    client=_FakeClient(),
                    projects_file="/tmp/projects.json",
                    refresh=60.0,
                    clock=lambda: 2000.0,
                )
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.15)
                    canvas = app.query_one("#graph")
                    plain = getattr(canvas.render(), "plain", "")
                    # no badge glyphs at all in tags mode (the pty runs with
                    # FLEET_TUI_IMAGES unset but no graphics terminal -> tags)
                    for glyph in ("\u25c6", "\u2726", "\u2733"):
                        self.assertNotIn(glyph, plain)
                    # every slot line carries its provider word and fits its box
                    for runner, box in canvas._boxes.items():
                        bx, _by, bw, _bh = box["rect"]
                        for line in box["lines"]:
                            if not line.get("port"):
                                continue
                            text = "".join(ch for ch, _ in line["cells"])
                            info = fleet_tui_model.provider_info(line["port"])
                            self.assertIn(info["tag"], text, repr((size, runner, text)))
                            self.assertLessEqual(
                                fleet_tui._cells_width(line["cells"]) + 1, bw - 2,
                                repr((size, runner, text, bw)),
                            )
        asyncio.run(_run())

    # ------------------------------------------------------------------
    # Fix 2: the empty state sits in the free band below the boxes
    # ------------------------------------------------------------------

    def test_empty_state_below_boxes_never_overlapping(self):
        async def _run():
            client = _FakeClient()
            client._tasks = [
                _finished_task("f-new1", "cancelled", 50.0),
                _finished_task("f-old1", "done", 500.0),
            ]
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.2)
                canvas = app.query_one("#graph")
                plain = getattr(canvas.render(), "plain", "")
                self.assertIn("nothing running", plain)
                rows = plain.splitlines()
                empty_row = next(
                    i for i, line in enumerate(rows) if "nothing running" in line
                )
                # machine boxes exist: the text is below every box ...
                self.assertTrue(canvas._boxes)
                lowest = max(y + bh for (_x, y, _w, bh) in canvas.box_rects().values())
                self.assertGreaterEqual(empty_row, lowest)
                # ... and on no arrow cell (arrows are routed outside boxes,
                # the empty text must not touch them either)
                arrow_cells = set()
                for layout in canvas._arrow_layouts:
                    arrow_cells.update((c[0], c[1]) for c in layout["path"])
                    arrow_cells.update((c[0], c[1]) for c in layout["label_cells"])
                line = rows[empty_row]
                x0 = line.find("nothing running")
                for i in range(len("nothing running")):
                    self.assertNotIn((x0 + i, empty_row), arrow_cells)

            # no boxes at all: the old whole-canvas centred position is kept
            client2 = _FakeClient()
            client2._tasks = []
            client2._runners = []
            app2 = fleet_tui.FleetTuiApp(
                client=client2,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app2.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.2)
                canvas2 = app2.query_one("#graph")
                plain2 = getattr(canvas2.render(), "plain", "")
                self.assertIn("nothing running", plain2)
                self.assertEqual(canvas2._boxes, {})
                rows2 = plain2.splitlines()
                empty_row2 = next(
                    i for i, line in enumerate(rows2) if "nothing running" in line
                )
                h = len(rows2)
                self.assertEqual(empty_row2, (h - 1) // 2)
        asyncio.run(_run())

    # ------------------------------------------------------------------
    # Fix 3: a ledgered applied task reads "done" in the TUI
    # ------------------------------------------------------------------

    def test_ledgered_cancelled_task_shows_done(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                ledger = os.path.join(tmp, "applied.json")
                with open(ledger, "w", encoding="utf-8") as handle:
                    json.dump(
                        {"applied": {"f-new1": {"task_id": "f-new1", "at": 1.0,
                                               "rc": 0, "repo": "/tmp"}}},
                        handle,
                    )
                client = _FakeClient()
                client._tasks = [
                    _finished_task("f-new1", "cancelled", 50.0),
                    _finished_task("f-old1", "cancelled", 500.0),
                ]
                old_env = os.environ.get("FLEET_QUEUE_APPLIED_LEDGER")
                os.environ["FLEET_QUEUE_APPLIED_LEDGER"] = ledger
                try:
                    app = fleet_tui.FleetTuiApp(
                        client=client,
                        projects_file="/tmp/projects.json",
                        refresh=60.0,
                        clock=lambda: 2000.0,
                    )
                    async with app.run_test(size=(140, 44)) as pilot:
                        await pilot.pause(0.1)
                        await app._rebuild()  # one fetch cycle reads the ledger
                        await pilot.pause(0.1)
                        self.assertIn("f-new1", app._applied_ids)
                        # the task row reads "done", not "cancelled"
                        row = app.query_one("#task-f-new1", fleet_tui.TaskChip)
                        text = getattr(row.render(), "plain", "")
                        self.assertIn("done", text)
                        self.assertNotIn("cancelled", text)
                        # DETAILS says done <ago> (applied, cancelled in the queue)
                        await app.select_task("f-new1")
                        await pilot.pause(0.1)
                        detail = app.detail_text()
                        # the panel clips long values like every other field,
                        # but the visible prefix carries the honest label
                        self.assertIn("done", detail)
                        self.assertIn("(applied", detail)
                        # the full state line (before clipping) says exactly:
                        full_lines = app._task_lines("f-new1")
                        state_line = [
                            l for l in full_lines if l.startswith("state")
                        ][0]
                        self.assertIn(
                            "done 50s ago (applied, cancelled in the queue)",
                            state_line,
                            repr(state_line),
                        )
                        # the other cancelled task keeps its word
                        self.assertNotIn("f-old1", app._applied_ids)
                finally:
                    if old_env is None:
                        os.environ.pop("FLEET_QUEUE_APPLIED_LEDGER", None)
                    else:
                        os.environ["FLEET_QUEUE_APPLIED_LEDGER"] = old_env
        asyncio.run(_run())

    def test_corrupt_ledger_never_breaks_the_view(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                ledger = os.path.join(tmp, "applied.json")
                with open(ledger, "w", encoding="utf-8") as handle:
                    handle.write("{corrupt")
                client = _FakeClient()
                client._tasks = [_finished_task("f-new1", "cancelled", 50.0)]
                old_env = os.environ.get("FLEET_QUEUE_APPLIED_LEDGER")
                os.environ["FLEET_QUEUE_APPLIED_LEDGER"] = ledger
                try:
                    app = fleet_tui.FleetTuiApp(
                        client=client,
                        projects_file="/tmp/projects.json",
                        refresh=60.0,
                        clock=lambda: 2000.0,
                    )
                    async with app.run_test(size=(140, 44)) as pilot:
                        await pilot.pause(0.1)
                        await app._rebuild()
                        await pilot.pause(0.1)
                        self.assertEqual(app._applied_ids, set())
                        row = app.query_one("#task-f-new1", fleet_tui.TaskChip)
                        text = getattr(row.render(), "plain", "")
                        self.assertIn("cancelled", text)
                finally:
                    if old_env is None:
                        os.environ.pop("FLEET_QUEUE_APPLIED_LEDGER", None)
                    else:
                        os.environ["FLEET_QUEUE_APPLIED_LEDGER"] = old_env
        asyncio.run(_run())

    # ------------------------------------------------------------------
    # Fix 4: idle tick early-returns; one paint per view; memoized summary
    # ------------------------------------------------------------------

    def test_tick_early_returns_when_nothing_can_move(self):
        async def _run():
            client = _FakeClient()
            client._tasks = [_finished_task("f-1", "cancelled", 50.0)]
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.2)
                canvas = app.query_one("#graph")
                # no running/reviewing attempt -> no live arrow layouts
                self.assertFalse(canvas._has_live_arrows())
                frame0 = canvas._frame
                draws = []
                orig_draw = canvas._draw
                canvas._draw = lambda: (draws.append(1), orig_draw())[1]
                for _ in range(8):
                    canvas.tick()
                self.assertEqual(canvas._frame, frame0)  # frame did not advance
                self.assertEqual(draws, [])               # and nothing painted
                # a changed input (set_data with paint=False) makes the next
                # tick paint exactly once, then it settles again
                canvas.set_data(canvas._machines, canvas._arrows, paint=False)
                canvas.tick()
                self.assertEqual(len(draws), 1)
                self.assertGreater(canvas._frame, frame0)
                canvas.tick()
                self.assertEqual(len(draws), 1)  # already clean: early-return
        asyncio.run(_run())

    def test_tick_still_animates_for_a_running_task(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),  # t-write running, t-rev reviewing
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.2)
                canvas = app.query_one("#graph")
                self.assertTrue(canvas._has_live_arrows())
                frame0 = canvas._frame
                draws = []
                orig_draw = canvas._draw
                canvas._draw = lambda: (draws.append(1), orig_draw())[1]
                for _ in range(4):
                    canvas.tick()
                self.assertEqual(canvas._frame, frame0 + 4)
                self.assertEqual(len(draws), 4)  # animates exactly as before
        asyncio.run(_run())

    def test_apply_view_paints_the_canvas_once(self):
        async def _run():
            client = _FakeClient()
            # nothing running: the animation tick early-returns, so every
            # canvas paint counted here comes from the view itself
            client._tasks = [_finished_task("f-1", "cancelled", 50.0)]
            app = fleet_tui.FleetTuiApp(
                client=client,
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.2)
                canvas = app.query_one("#graph")
                draws = []
                orig_draw = canvas._draw
                canvas._draw = lambda: (draws.append(1), orig_draw())[1]
                # isolate _apply_view: resize paints are measured separately
                orig_resize = canvas.on_resize
                canvas.on_resize = lambda event: None
                await app._refresh_local()
                await pilot.pause(0.1)
                # one refresh view == one canvas paint (was four)
                self.assertEqual(len(draws), 1, draws)
                canvas.on_resize = orig_resize
                # a resize still paints immediately
                canvas.on_resize(None)
                self.assertEqual(len(draws), 2, draws)
                # selection changes still paint immediately
                await app.select_task("t-rev")
                await pilot.pause(0.1)
                self.assertGreaterEqual(len(draws), 3)
        asyncio.run(_run())

    def test_summary_update_is_memoized(self):
        async def _run():
            app = fleet_tui.FleetTuiApp(
                client=_FakeClient(),
                projects_file="/tmp/projects.json",
                refresh=60.0,
                clock=lambda: 2000.0,  # fixed clock: identical summary text
            )
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.2)
                summary = app.query_one("#summary", fleet_tui.Static)
                calls = []
                orig_update = summary.update
                summary.update = lambda *a, **k: (calls.append(1), orig_update(*a, **k))[1]
                app._summary_rendered = None  # force one fresh paint
                app._render_summary()
                self.assertEqual(len(calls), 1)
                app._render_summary()
                app._render_summary()
                # identical rendered text is not pushed again
                self.assertEqual(len(calls), 1)
                # a changed text (stale marker) is pushed again
                app._updated_stale = True
                app._render_summary()
                self.assertEqual(len(calls), 2)
        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestP2TuiBatch(unittest.TestCase):
    """The p2-tui batch: pooled attempts, a project named ``all``, the local
    filter repaint, and the untested ``_default_apply`` path."""

    NOW = 2000.0

    def _app(self, client, **kwargs):
        kwargs.setdefault("projects_file", "/tmp/projects.json")
        kwargs.setdefault("refresh", 600.0)
        kwargs.setdefault("clock", lambda: self.NOW)
        # Hermetic: never read or write the shared on-disk snapshot cache.
        if kwargs.get("cache_dir") is None:
            cache_dir = tempfile.mkdtemp(prefix="p2tui-cache-")
            self.addCleanup(shutil.rmtree, cache_dir, True)
            kwargs["cache_dir"] = cache_dir
        return fleet_tui.FleetTuiApp(client=client, **kwargs)

    # -- 1. pooled attempts ------------------------------------------------

    def _pool_client(self):
        return _pooled_client(self.NOW)

    async def _first_fetch_painted(self, pilot, app):
        """Wait until the first fetch has painted its rows and released the
        paint lock, instead of guessing at a fixed pause."""
        canvas = app.query_one("#graph")
        return await _wait_until(
            pilot,
            lambda: "worker1" in canvas._boxes and not app._paint_lock.locked(),
        )

    def test_pooled_runner_shows_one_row_per_live_attempt(self):
        async def _run():
            app = self._app(self._pool_client())
            async with app.run_test(size=(140, 44)) as pilot:
                self.assertTrue(await self._first_fetch_painted(pilot, app))
                canvas = app.query_one("#graph")
                lines = [
                    "".join(ch for ch, _style in line["cells"])
                    for line in canvas._boxes["worker1"]["lines"]
                    if line.get("port")
                ]
                self.assertEqual(len(lines), 2, lines)
                for text in lines:
                    self.assertIn("vibe", text)
                # two rows of the same provider, distinguishable by the
                # attempt suffix and nothing else
                self.assertNotEqual(lines[0], lines[1])
                self.assertIn("4444", lines[0])
                self.assertIn("3333", lines[1])
                # two live rows in the task list, the finished task is not one
                rows = [row.task_id for row in app.query(fleet_tui.TaskChip)]
                self.assertEqual(rows, ["t-first", "t-second"])
                # the finished attempt lives under "last finished": an empty
                # project tab (the public route) keeps the visible list empty
                await app.set_project("empty-proj")
                await pilot.pause(0.05)
                self.assertEqual(
                    [row.task_id for row in app.query(fleet_tui.TaskChip)],
                    ["t-finished"],
                )
                self.assertEqual(len(app.query("#last-finished")), 1)
                await app.set_project("all")
                await pilot.pause(0.05)
                self.assertEqual(rows, ["t-first", "t-second"])
                self.assertEqual(len(app.query("#last-finished")), 0)

        asyncio.run(_run())

    def test_pooled_arrows_and_clicks_name_their_own_row(self):
        """An arrow attaches to the row of its own attempt, not to the pool.

        Both rows share ``worker1:vibe`` as ``runner:provider``: the arrow and
        the click target must resolve through the slot's ``agent_id``, or two
        pooled attempts would draw/select one another's line.
        """

        async def _run():
            app = self._app(self._pool_client())
            async with app.run_test(size=(140, 44)) as pilot:
                self.assertTrue(await self._first_fetch_painted(pilot, app))
                canvas = app.query_one("#graph")
                ports = canvas._boxes["worker1"]["ports"]
                self.assertEqual(
                    sorted(ports), ["worker1:vibe:3333", "worker1:vibe:4444"]
                )
                slots = {
                    slot["task_id"]: slot["agent_id"]
                    for slot in app.graph_state["machines"][0]["slots"]
                }
                self.assertEqual(
                    slots, {"t-first": "worker1:vibe:4444",
                            "t-second": "worker1:vibe:3333"}
                )
                # the state's arrows name the exact pooled slot
                arrows = {a["task_id"]: a for a in app.graph_state["arrows"]}
                self.assertEqual(arrows["t-first"]["from_agent"], slots["t-first"])
                self.assertEqual(arrows["t-second"]["from_agent"], slots["t-second"])
                # and the drawn arrows start on those two different rows
                layouts = {l["task_id"]: l for l in canvas._arrow_layouts}
                self.assertEqual(set(layouts), {"t-first", "t-second"})
                box_y = canvas._boxes["worker1"]["rect"][1]
                for task_id, agent_id in slots.items():
                    self.assertEqual(
                        layouts[task_id]["start"][1],
                        box_y + ports[agent_id],
                        "arrow %s did not start on its own slot row" % task_id,
                    )
                self.assertNotEqual(
                    layouts["t-first"]["start"][1], layouts["t-second"]["start"][1]
                )
                # the geometry probe and the click hit-test resolve per slot
                for task_id, agent_id in slots.items():
                    point = canvas.agent_point("worker1", agent_id)
                    self.assertEqual(
                        canvas.hit_test(*point),
                        {"kind": "agent", "runner": "worker1",
                         "provider": "vibe", "agent_id": agent_id},
                    )
                # clicking the second pooled row selects that row, not the first
                target = slots["t-second"]
                point = canvas.agent_point("worker1", target)
                self.assertTrue(
                    await _click_canvas_for(
                        pilot, app, point,
                        lambda app: (app.selected or {}).get("agent_id") == target,
                    ),
                    app.selected,
                )
                self.assertEqual(app.selected["provider"], "vibe")
                self.assertIn(target, app.detail_text())
                self.assertIn("3333", app.detail_text())

        asyncio.run(_run())

    def test_clicking_a_pooled_row_uses_the_row_that_was_drawn(self):
        """A project tab can shrink a pool: the click still names its own row.

        On the project tab only one of the two attempts is visible, so the
        drawn row carries the plain ``worker1:vibe`` id while the full
        picture still labels it ``worker1:vibe:4444``.  The click has to
        resolve against the row that was drawn, not against the full view.
        """

        async def _run():
            client = self._pool_client()
            client._tasks[1]["project"] = "myprod"
            client._projects = client._projects + [{"name": "myprod"}]
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                self.assertTrue(await self._first_fetch_painted(pilot, app))
                await app.set_project("agent-orchestrator")
                await pilot.pause(0.05)
                canvas = app.query_one("#graph")
                self.assertEqual(
                    list(canvas._boxes["worker1"]["ports"]), ["worker1:vibe"]
                )
                point = canvas.agent_point("worker1", "worker1:vibe")
                self.assertTrue(
                    await _click_canvas_for(
                        pilot, app, point,
                        lambda app: (app.selected or {}).get("agent_id")
                        == "worker1:vibe",
                    ),
                    app.selected,
                )
                # the row that was drawn is t-first, the only visible attempt
                detail = app.detail_text()
                self.assertIn("t-first", detail)
                self.assertIn("worker1:vibe", detail)

        asyncio.run(_run())

    def test_default_apply_passes_task_id_and_repo_through(self):
        async def _run():
            import json
            import queue_apply
            import types

            tmp = tempfile.mkdtemp(prefix="p2tui-apply-")
            self.addCleanup(shutil.rmtree, tmp, True)
            # Two real project files with different repo paths: the app-level
            # file must win over the settings one, and the repo the boundary
            # resolves has to be the one that file names (not a hardcoded
            # name re-read from the same file the test just wrote).
            app_repo = os.path.join(tmp, "repo-app")
            settings_repo = os.path.join(tmp, "repo-settings")
            os.makedirs(app_repo)
            os.makedirs(settings_repo)
            app_projects = os.path.join(tmp, "projects-app.json")
            settings_projects = os.path.join(tmp, "projects-settings.json")
            for path, repo in ((app_projects, app_repo),
                               (settings_projects, settings_repo)):
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump({"projects": [{"name": "fleet-src", "path": repo}]}, handle)
            seen = {}

            def fake_apply(task_id, **kwargs):
                # The process boundary: everything queue_apply would have
                # done to the repo is stubbed, but its inputs are recorded.
                seen["task_id"] = task_id
                seen.update(kwargs)
                path = None
                with open(kwargs["projects"], "r", encoding="utf-8") as handle:
                    for entry in json.load(handle)["projects"]:
                        if entry["name"] == "fleet-src":
                            path = entry["path"]
                seen["repo"] = path
                kwargs["stderr"].write("refusing: base_sha is not present locally")
                return 3

            settings = types.SimpleNamespace(
                url="http://queue.invalid:8788",
                token_file="/tmp/token",
                projects_file=settings_projects,
            )
            original = queue_apply.apply
            queue_apply.apply = fake_apply
            try:
                app = self._app(
                    _FakeClient(), projects_file=app_projects, settings=settings
                )
                async with app.run_test(size=(140, 44)) as pilot:
                    await pilot.pause(0.15)
                    await _cycle_filter_to_all(pilot, app)
                    await app.select_task("t-ready")
                    await pilot.pause(0.05)
                    # two-press state: the first press only arms
                    await pilot.press("a")
                    await pilot.pause(0.05)
                    self.assertEqual(app._armed_apply[0], "t-ready")
                    self.assertEqual(seen, {})
                    # the second press runs the real _default_apply
                    await pilot.press("a")
                    await pilot.pause(0.2)
                    # task id, repo and the settings pass through unchanged
                    self.assertEqual(seen["task_id"], "t-ready")
                    self.assertEqual(seen["projects"], app_projects)
                    # the repo really named by that file, and it exists
                    self.assertEqual(seen["repo"], app_repo)
                    self.assertNotEqual(seen["repo"], settings_repo)
                    self.assertTrue(os.path.isdir(seen["repo"]))
                    self.assertEqual(seen["queue"], settings.url)
                    self.assertEqual(seen["token_file"], settings.token_file)
                    # a confirmed apply never stays armed
                    self.assertIsNone(app._armed_apply)
                    # the non-zero exit is reported and the selection is kept
                    self.assertEqual(app._apply_result[0], "t-ready")
                    self.assertEqual(app._apply_result[1], 3)
                    self.assertIn("rc=3", app._status_text)
                    self.assertIn("base_sha is not present", app._status_text)
                    self.assertEqual((app.selected or {}).get("task_id"), "t-ready")
                    self.assertIn("t-ready", app.detail_text())
                    # a third press only arms again (it never re-applies)
                    await pilot.press("a")
                    await pilot.pause(0.05)
                    self.assertEqual(seen["task_id"], "t-ready")
                    self.assertEqual(app._armed_apply[0], "t-ready")
            finally:
                queue_apply.apply = original

        asyncio.run(_run())

    def test_default_apply_reports_a_zero_exit_and_captured_output(self):
        async def _run():
            import queue_apply
            import types

            seen = {}

            def fake_apply(task_id, **kwargs):
                seen["task_id"] = task_id
                kwargs["stdout"].write("applied %s to /tmp/repo" % task_id)
                return 0

            settings = types.SimpleNamespace(
                url="http://queue.invalid:8788",
                token_file="/tmp/token",
                projects_file="/tmp/projects.json",
            )
            original = queue_apply.apply
            queue_apply.apply = fake_apply
            try:
                app = self._app(_FakeClient(), settings=settings)
                rc, output = app._default_apply("t-ready")
                self.assertEqual((rc, seen["task_id"]), (0, "t-ready"))
                self.assertIn("applied t-ready", output)
            finally:
                queue_apply.apply = original

        asyncio.run(_run())

    # -- 2. a project named ``all`` ---------------------------------------

    def test_project_named_all_renders_two_working_tabs(self):
        async def _run():
            client = _FakeClient()
            client._tasks = [
                {"id": "t-every", "project": "myprod", "status": "running",
                 "task": "myprod task", "attempts": []},
                {"id": "t-real-all", "project": "all", "status": "running",
                 "task": "the project actually named all", "attempts": []},
            ]
            client._runners = []
            client._projects = [{"name": "myprod"}, {"name": "all"}]
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.15)
                await _cycle_filter_to_all(pilot, app)
                sidebar = app.query_one("#sidebar", fleet_tui.Sidebar)
                rows = list(sidebar.query(fleet_tui.ProjectRow))
                names = [row.project_name for row in rows]
                self.assertEqual(names, ["all", "all (project)", "myprod"])
                self.assertEqual(len(set(names)), len(names))
                # each tab carries its own badge: the reserved tab counts
                # every project, the real ``all`` project only its own task
                badges = {
                    row.project_name: int(_plain(row).split()[-1]) for row in rows
                }
                self.assertEqual(
                    badges, {"all": 2, "all (project)": 1, "myprod": 1}
                )
                # the all tab shows both projects
                self.assertEqual(
                    [row.task_id for row in app.query(fleet_tui.TaskChip)],
                    ["t-every", "t-real-all"],
                )
                await pilot.click(list(sidebar.query(fleet_tui.ProjectRow))[1])
                await pilot.pause(0.1)
                self.assertEqual(app.active_project, "all (project)")
                self.assertEqual(
                    [row.task_id for row in app.query(fleet_tui.TaskChip)],
                    ["t-real-all"],
                )
                # the synthetic label never leaves the TUI as a real name:
                # the cockpit conversation list is opened for project "all"
                await pilot.press("v")
                await pilot.pause(0.1)
                self.assertEqual(getattr(app.screen, "project", None), "all")
                self.assertEqual(app.active_project, "all (project)")
                await pilot.press("escape")
                await pilot.pause(0.1)
                await pilot.click(app.query_one("#proj-myprod"))
                await pilot.pause(0.1)
                self.assertEqual(app.active_project, "myprod")
                self.assertEqual(
                    [row.task_id for row in app.query(fleet_tui.TaskChip)],
                    ["t-every"],
                )
                # every-project tab again: the whole list
                await pilot.click(app.query_one("#proj-all"))
                await pilot.pause(0.1)
                self.assertEqual(
                    [row.task_id for row in app.query(fleet_tui.TaskChip)],
                    ["t-every", "t-real-all"],
                )

        asyncio.run(_run())

    # -- 4. f repaints the rows, not only the header -----------------------

    def test_filter_key_repaints_rows_at_once_and_header_never_leads(self):
        """``f`` repaints the rows from memory while a fetch is in flight.

        The client is held inside a call for the whole test, so the rows can
        only come from the data already in memory: the key must never wait
        for (or start) a client call, every header/status/footer widget must
        agree with the rows at every paint, several rapid presses must not
        interleave, and the refresh that was in flight must still land and
        correct the rows afterwards.
        """

        class GatedClient(_FakeClient):
            """A slow client whose every call the test can hold open."""

            def __init__(self):
                super().__init__()
                self.calls = 0
                self.lock = threading.Lock()
                self.gate = threading.Event()
                self.gate.set()          # open: the startup fetch runs
                self.blocked = threading.Event()

            def calls_made(self):
                with self.lock:
                    return self.calls

            def _wait(self):
                with self.lock:
                    self.calls += 1
                if self.gate.is_set():
                    return
                # Held here: the fetch is in flight, the UI keeps running.
                self.blocked.set()
                self.gate.wait(5.0)
                self.blocked.clear()

            def status(self):
                self._wait()
                with self.lock:
                    return list(self._tasks)

            def list_runners(self):
                self._wait()
                with self.lock:
                    return list(self._runners)

            def list_projects(self):
                self._wait()
                with self.lock:
                    return list(self._projects)

        async def _run():
            client = GatedClient()
            app = self._app(client, refresh=0.4)
            expected = {
                "running": ["t-write", "t-rev"],
                "recent": ["t-write", "t-rev", "t-ready"],
                "all": ["t-write", "t-rev", "t-ready"],
            }
            paints = []
            marks = []
            seq = []
            real_footer = app._render_footer
            real_sync = app._sync_task_rows

            def rows_on_screen():
                return [row.task_id for row in app.query(fleet_tui.TaskChip)]

            def footer_spy():
                # ``_render_footer`` is the last paint of ``_apply_view``: the
                # rows and the header are already on screen here.
                real_footer()
                paints.append(
                    (
                        app._state_filter,
                        rows_on_screen(),
                        _plain(app.query_one("#footer")),
                        _plain(app.query_one("#summary")),
                        _plain(app.query_one("#status")),
                        app._summary_text(),
                        fleet_tui._truncate(
                            app._status_text,
                            int(app.screen.size.width) - 2,
                            app.ascii_only,
                        ),
                    )
                )
                seq.append("footer")

            async def sync_spy(summaries, finished=None):
                await real_sync(summaries, finished)
                marks.append(time.perf_counter())
                seq.append("rows")

            app._render_footer = footer_spy
            app._sync_task_rows = sync_spy

            def check(rows_by_filter):
                self.assertTrue(paints, "no paint was captured")
                for (state_filter, rows, footer, summary, status,
                     summary_text, status_text) in paints:
                    self.assertEqual(
                        rows,
                        rows_by_filter[state_filter],
                        "rows under [%s] were %r" % (state_filter, rows),
                    )
                    self.assertIn("filter [%s]" % state_filter, footer)
                    self.assertTrue(
                        summary.startswith(summary_text),
                        "the summary %r disagrees with the state %r"
                        % (summary, summary_text),
                    )
                    self.assertEqual(status, status_text)

            async with app.run_test(size=(140, 44)) as pilot:
                try:
                    # Startup: the first (slow) fetch lands and paints.
                    self.assertTrue(
                        await _wait_until(pilot, lambda: client.calls_made() >= 3)
                    )
                    self.assertTrue(
                        await _wait_until(pilot, lambda: rows_on_screen() == expected["running"])
                    )
                    # Shut the gate: the next fetch is now in flight.
                    client.gate.clear()
                    self.assertTrue(await _wait_until(pilot, client.blocked.is_set))
                    # Let any apply that was already queued finish first.
                    await pilot.pause(0.2)
                    calls_before = client.calls_made()
                    paints.clear()
                    marks.clear()
                    seq.clear()

                    # 1. one press, with a fetch in flight
                    began = time.perf_counter()
                    await pilot.press("f")
                    self.assertTrue(
                        await _wait_until(pilot, lambda: bool(marks)),
                        "f painted no rows at all",
                    )
                    # The in-flight fetch is held on a 5.0s gate; repainting
                    # from memory must finish well before that gate expires
                    # while tolerating busy-CPU widget-mount jitter.
                    self.assertLess(
                        marks[0] - began,
                        2.0,
                        "f took %.3fs to repaint the rows" % (marks[0] - began),
                    )
                    self.assertTrue(
                        client.blocked.is_set(),
                        "the fetch was not still in flight while f ran",
                    )
                    self.assertEqual(app.state_filter, "recent")
                    self.assertEqual(rows_on_screen(), expected["recent"])
                    # the key neither waited for nor started a client call
                    self.assertEqual(client.calls_made(), calls_before)
                    self.assertEqual(seq, ["rows", "footer"])
                    check(expected)

                    # 2. three rapid presses: one whole apply each
                    paints.clear()
                    marks.clear()
                    seq.clear()
                    for _ in range(3):
                        await pilot.press("f")
                    await pilot.pause(0.05)
                    self.assertEqual(app.state_filter, "recent")
                    self.assertEqual(rows_on_screen(), expected["recent"])
                    self.assertEqual(client.calls_made(), calls_before)
                    # rows always painted before the footer, never interleaved
                    self.assertEqual(seq, ["rows", "footer"] * 3)
                    check(expected)

                    # 3. the in-flight refresh carries new data: it lands and
                    #    corrects the rows (a key press never did that)
                    paints.clear()
                    marks.clear()
                    seq.clear()
                    with client.lock:
                        client._tasks = list(client._tasks) + [
                            {
                                "id": "t-new",
                                "project": "agent-orchestrator",
                                "status": "running",
                                "task": "arrived in the background",
                                "attempts": [
                                    {
                                        "id": "worker_99998888",
                                        "kind": "worker",
                                        "runner": "worker1",
                                        "provider": "vibe",
                                        "status": "launching",
                                        "started": self.NOW - 5.0,
                                        "ended": None,
                                    }
                                ],
                            }
                        ]
                    client.gate.set()
                    self.assertTrue(
                        await _wait_until(pilot, lambda: "t-new" in rows_on_screen())
                    )
                    self.assertGreater(client.calls_made(), calls_before)
                    self.assertIn("t-new", rows_on_screen())
                    # The row is queryable as soon as its mount completes, a
                    # turn or two before _sync_task_rows returns and records
                    # the paint, so wait for the mark instead of sampling it.
                    self.assertTrue(
                        await _wait_until(pilot, lambda: bool(marks)),
                        "the background apply painted no rows",
                    )
                    # the rows paint first: let the same apply paint the
                    # footer before the widgets are compared
                    self.assertTrue(
                        await _wait_until(pilot, lambda: bool(paints)),
                        "the background apply painted no footer",
                    )
                    check(
                        {
                            "running": ["t-write", "t-rev", "t-new"],
                            "recent": ["t-new", "t-write", "t-rev", "t-ready"],
                            "all": ["t-new", "t-write", "t-rev", "t-ready"],
                        }
                    )
                finally:
                    client.gate.set()

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestProviderTagsOnTheImagePath(unittest.TestCase):
    """A graphics terminal alone must never expose the bare badge glyph.

    The Mac bug: ``_images_mode()`` answered ``"logos"`` from a capability
    probe, the text tag was switched off on every data apply, and any silent
    bail-out of the logo mount left the bare ``◆`` on screen.
    """

    NOW = 2000.0
    BADGES = ("\u25c6", "\u2726", "\u2733")
    #: Stands in for a rendered provider logo: a widget holding this exact
    #: object got the image itself, while a ``textual_image.renderable.Image``
    #: wrapper (what ``_logo_renderable`` builds) would be a different object.
    LOGO_IMAGE = object()

    def _app(self, client=None, **kwargs):
        kwargs.setdefault("projects_file", "/tmp/projects.json")
        kwargs.setdefault("refresh", 600.0)
        kwargs.setdefault("clock", lambda: self.NOW)
        if kwargs.get("cache_dir") is None:
            cache_dir = tempfile.mkdtemp(prefix="p2tui-cache-")
            self.addCleanup(shutil.rmtree, cache_dir, True)
            kwargs["cache_dir"] = cache_dir
        return fleet_tui.FleetTuiApp(
            client=_FakeClient() if client is None else client, **kwargs
        )

    def _plain(self, app):
        return getattr(app.query_one("#graph").render(), "plain", "")

    def _logo_class(self, offsets=True):
        """A fake textual-image widget class.

        ``offsets=False`` is a stub widget whose style object carries neither
        ``offset`` nor ``offset_x``/``offset_y``: the mount must then keep the
        text badges (and never mounts the stub, so it needs only the two
        attributes the logo path touches).  Nothing is monkey-patched onto a
        real ``Static``: the style object is the installed Textual's own.
        """
        if not offsets:

            class NoOffsetLogo:
                def __init__(self, image=None, runner=None, provider=None,
                             **kwargs):
                    self.logo_image = image
                    self.logo_runner = runner
                    self.logo_provider = provider
                    self.is_mounted = False
                    self.styles = types.SimpleNamespace(
                        position=None, width=0, height=0)

            return NoOffsetLogo

        class Logo(fleet_tui.Static):
            def __init__(self, image=None, runner=None, provider=None, **kwargs):
                super().__init__(fleet_tui.Text("logo"))
                self.logo_runner = runner
                self.logo_provider = provider
                #: What textual-image was handed: the PIL image itself, or a
                #: renderable wrapper (which the real widget rejects).
                self.logo_image = image

        return Logo

    def _patches(self, widget_class, pil_image=None):
        """textual_image importable + a graphics terminal, plus the fakes."""
        return [
            mock.patch.object(fleet_tui, "textual_image", object()),
            # A graphics terminal, with ``FLEET_TUI_IMAGES`` pinned empty so
            # a value inherited from the ambient environment can never decide
            # which path this test exercises.
            mock.patch.dict(
                os.environ, {"TERM": "xterm-kitty", "FLEET_TUI_IMAGES": ""}
            ),
            mock.patch.object(fleet_tui, "_logo_widget_class", lambda: widget_class),
            mock.patch.object(fleet_tui, "_pil_available", lambda: True),
            mock.patch.object(
                fleet_tui, "_provider_pil_image",
                lambda info, size=64: pil_image,
            ),
            mock.patch.object(
                fleet_tui, "_logo_renderable",
                lambda image: None if image is None else ("renderable", image),
            ),
        ]

    def _snapshot_ready(self, app):
        """The graph has its first painted state: runner boxes carrying rows."""
        try:
            canvas = app.query_one("#graph")
        except Exception:
            return False
        boxes = getattr(canvas, "_boxes", None) or {}
        return any(box.get("lines") for box in boxes.values())

    def _logo_mount_pending(self, app):
        """True while a real logo image is still on its way to being mounted.

        Only when the path is usable end to end: logos mode, a logo widget
        class and an image that really renders. A failed image, or a widget
        that cannot carry per-widget offsets, mounts nothing at all, so waiting
        for it would only burn the timeout.
        """
        try:
            if app._images_mode() != "logos":
                return False
            if fleet_tui._logo_widget_class() is None:
                return False
            image = fleet_tui._provider_pil_image(
                fleet_tui_model.provider_info("vibe")
            )
            if fleet_tui._logo_renderable(image) is None:
                return False
            canvas = app.query_one("#graph")
            wanted = set()
            for box in (getattr(canvas, "_boxes", None) or {}).values():
                for line in box.get("lines") or []:
                    if line.get("agent_id"):
                        wanted.add(str(line["agent_id"]))
            if not wanted:
                return True
            return not wanted.issubset(set(app._logo_widgets))
        except Exception:
            return False

    async def _settled(self, pilot, app):
        """Wait for the first snapshot and, in logos mode, for its logos.

        The graph paints from an async refresh and, in logos mode, mounts its
        provider widgets after a worker-thread image pass; one fixed pause raced
        both on a loaded machine. This polls the app's own state instead, in
        0.05s steps and bounded at 2s, so a slow host only waits longer and a
        path that never mounts never hangs the test.
        """
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self._snapshot_ready(app) and not self._logo_mount_pending(app):
                return
            await pilot.pause(0.05)

    def _run_with(self, patches, check, client=None):
        async def _run():
            # Stop only the patches that really started: a ``start()`` that
            # raises must not leave the ones behind it unstopped.
            started = []
            try:
                for patch in patches:
                    patch.start()
                    started.append(patch)
                app = self._app(client=client)
                async with app.run_test(size=(140, 44)) as pilot:
                    await self._settled(pilot, app)
                    await check(app, pilot)
            finally:
                for patch in reversed(started):
                    patch.stop()

        asyncio.run(_run())

    def test_missing_pil_keeps_the_provider_tag(self):
        patches = self._patches(self._logo_class())
        patches[3] = mock.patch.object(fleet_tui, "_pil_available", lambda: False)

        async def check(app, pilot):
            self.assertEqual(app._images_mode(), "badges")
            plain = self._plain(app)
            self.assertIn("vibe", plain)
            self.assertIn("gemini", plain)
            for glyph in self.BADGES:
                self.assertNotIn(glyph, plain)
            self.assertEqual(app._logo_widgets, {})
            # a later data apply cannot switch the tag off either
            await app._refresh_local()
            await pilot.pause(0.05)
            self.assertIn("vibe", self._plain(app))
            self.assertNotIn("\u25c6", self._plain(app))

        self._run_with(patches, check)

    def test_missing_logo_widget_class_keeps_the_provider_tag(self):
        patches = self._patches(self._logo_class())
        patches[2] = mock.patch.object(fleet_tui, "_logo_widget_class", lambda: None)

        async def check(app, pilot):
            self.assertEqual(app._images_mode(), "badges")
            plain = self._plain(app)
            self.assertIn("vibe", plain)
            for glyph in self.BADGES:
                self.assertNotIn(glyph, plain)
            self.assertEqual(app._logo_widgets, {})

        self._run_with(patches, check)

    def test_no_per_widget_offsets_keep_the_provider_tag(self):
        patches = self._patches(
            self._logo_class(offsets=False), pil_image=self.LOGO_IMAGE
        )

        async def check(app, pilot):
            # the probe says logos (image path usable), the mount bails out
            self.assertEqual(app._images_mode(), "logos")
            canvas = app.query_one("#graph")
            self.assertTrue(canvas._provider_tags, "the tag was switched off")
            plain = self._plain(app)
            self.assertIn("vibe", plain)
            self.assertIn("gemini", plain)
            for glyph in self.BADGES:
                self.assertNotIn(glyph, plain)
            self.assertEqual(app._logo_widgets, {})

        self._run_with(patches, check)

    def test_a_failed_image_keeps_the_provider_tag(self):
        # textual_image + graphics terminal, but PIL renders nothing at all
        patches = self._patches(self._logo_class(), pil_image=None)

        async def check(app, pilot):
            self.assertEqual(app._images_mode(), "logos")
            canvas = app.query_one("#graph")
            self.assertTrue(canvas._provider_tags)
            plain = self._plain(app)
            self.assertIn("vibe", plain)
            for glyph in self.BADGES:
                self.assertNotIn(glyph, plain)

        self._run_with(patches, check)

    def test_a_clean_mount_suppresses_the_provider_tag(self):
        patches = self._patches(self._logo_class(), pil_image=self.LOGO_IMAGE)

        async def check(app, pilot):
            self.assertEqual(app._images_mode(), "logos")
            canvas = app.query_one("#graph")
            self.assertFalse(
                canvas._provider_tags,
                "a mounted logo must suppress the text tag it covers",
            )
            self.assertTrue(app._logo_widgets)
            for widget in app._logo_widgets.values():
                # the widget got the image itself, never a renderable wrapper
                self.assertIs(widget.logo_image, self.LOGO_IMAGE)
                # a zero-sized logo draws nothing at all
                self.assertGreater(widget.region.width, 0)
                self.assertGreater(widget.region.height, 0)
                self.assertEqual(widget.region.width, fleet_tui.LOGO_WIDTH)
                self.assertEqual(widget.region.height, fleet_tui.LOGO_HEIGHT)
            plain = self._plain(app)
            self.assertNotIn("vibe", plain)
            self.assertNotIn("gemini", plain)
            # a local re-derive keeps the same logos mounted and must not
            # switch the text tag back on behind them
            mounted = dict(app._logo_widgets)
            toggles = []
            real = canvas.set_provider_tags

            def spy(enabled, paint=True):
                toggles.append(bool(enabled))
                return real(enabled, paint=paint)

            canvas.set_provider_tags = spy
            try:
                await app._refresh_local()
                await pilot.pause(0.05)
            finally:
                canvas.set_provider_tags = real
            self.assertNotIn(
                True, toggles, "the text tag was re-enabled behind mounted logos"
            )
            self.assertEqual(app._logo_widgets, mounted)
            self.assertFalse(canvas._provider_tags)
            self.assertNotIn("vibe", self._plain(app))

        self._run_with(patches, check)

    def test_pooled_attempts_mount_one_logo_per_slot(self):
        """Two live attempts on one provider: one logo per row, none bare.

        The old key was ``(runner, provider)``, so a pooled runner mounted a
        single logo for its two rows and the uncovered row showed the bare
        badge glyph.  Every slot row must carry its own logo instead.
        """
        patches = self._patches(self._logo_class(), pil_image=self.LOGO_IMAGE)

        async def check(app, pilot):
            self.assertEqual(app._images_mode(), "logos")
            canvas = app.query_one("#graph")
            ports = canvas._boxes["worker1"]["ports"]
            self.assertEqual(
                sorted(ports), ["worker1:vibe:3333", "worker1:vibe:4444"]
            )
            # one mounted logo per pooled slot, keyed by the slot itself
            self.assertEqual(set(app._logo_widgets), set(ports))
            self.assertEqual(len(app._logo_widgets), len(ports))
            # ... each on its own row (a shared offset would cover one row)
            rows = [widget.region.y for widget in app._logo_widgets.values()]
            self.assertEqual(len(set(rows)), len(ports), rows)
            region = canvas.content_region
            box_y = canvas._boxes["worker1"]["rect"][1]
            for agent_id, y in ports.items():
                widget = app._logo_widgets[agent_id]
                self.assertTrue(widget.is_mounted)
                # the cells it claims (real Textual ``styles.offset``) are the
                # cells it really lands on
                self.assertEqual(widget.region.y, region.y + box_y + y)
                self.assertEqual(widget.region.width, fleet_tui.LOGO_WIDTH)
                self.assertGreater(widget.region.width, 0)
                self.assertGreater(widget.region.height, 0)
                self.assertIs(widget.logo_image, self.LOGO_IMAGE)
                self.assertEqual(widget.logo_provider, "vibe")
            # every badge glyph painted in the graph is covered by a logo
            badge = fleet_tui_model.provider_info("vibe")["badge"]
            self.assertEqual(self._plain(app).count(badge), len(app._logo_widgets))
            self.assertFalse(canvas._provider_tags)
            # a local re-derive keeps them all, still with the tags off
            await app._refresh_local()
            await pilot.pause(0.05)
            self.assertEqual(set(app._logo_widgets), set(ports))
            self.assertFalse(canvas._provider_tags)
            self.assertEqual(self._plain(app).count(badge), len(ports))

        self._run_with(patches, check, client=_pooled_client(self.NOW))


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestPart2aPanels(unittest.TestCase):
    """Part 2A on the running app: the ``m`` panel, info line and tokens."""

    def _app(self, client=None, **kwargs):
        if "projects_file" not in kwargs:
            # Never read the host's own projects file: an empty temp one keeps
            # every 2A test independent of this machine's state.
            folder = tempfile.mkdtemp(prefix="part2a-projects-")
            self.addCleanup(shutil.rmtree, folder, True)
            path = os.path.join(folder, "projects.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"projects": []}, handle)
            kwargs["projects_file"] = path
        kwargs.setdefault("refresh", 60.0)
        kwargs.setdefault("clock", lambda: 2000.0)
        if kwargs.get("cache_dir") is None:
            cache_dir = tempfile.mkdtemp(prefix="part2a-cache-")
            self.addCleanup(shutil.rmtree, cache_dir, True)
            kwargs["cache_dir"] = cache_dir
        return fleet_tui.FleetTuiApp(client=client or _FakeClient(), **kwargs)

    @staticmethod
    def _plain(widget):
        renderable = widget.render()
        plain = getattr(renderable, "plain", None)
        return plain if isinstance(plain, str) else str(renderable)

    # -- item 1: metrics hidden by default, ``m`` toggles the panel ----------

    def test_metrics_are_hidden_by_default_and_m_toggles_the_panel(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                plain = self._plain(app.query_one("#graph"))
                # default: no bars, no percentages, no panel
                self.assertNotIn("cpu", plain)
                self.assertNotIn("mem", plain)
                self.assertNotIn("\u25a0", plain)
                self.assertNotIn("\u25a1", plain)
                self.assertEqual(app.metrics_text(), "")
                self.assertTrue(app.query_one("#metrics").has_class("hidden"))
                # ``m`` shows the compact panel: one line per runner plus the
                # token totals, short bars and percentages
                await pilot.press("m")
                await pilot.pause(0.05)
                self.assertFalse(app.query_one("#metrics").has_class("hidden"))
                lines = app.metrics_text().splitlines()
                self.assertEqual(len(lines), 4, lines)
                # the token totals come first, so a screen with more runners
                # than the panel can hold never clips them
                self.assertTrue(lines[0].startswith("tok"), lines[0])
                self.assertIn("cockpit", lines[0])
                self.assertIn("tasks", lines[0])
                for fragment in ("cpu", "mem", "dsk"):
                    self.assertIn(fragment, lines[1])
                self.assertIn("%", lines[1])
                self.assertIn("\u25a0", lines[1])   # a filled bar cell
                self.assertIn("\u25a1", lines[1])   # an empty bar cell
                # the box bars come back with the panel
                self.assertIn("cpu", self._plain(app.query_one("#graph")))
                # ``m`` again hides everything again
                await pilot.press("m")
                await pilot.pause(0.05)
                self.assertEqual(app.metrics_text(), "")
                self.assertTrue(app.query_one("#metrics").has_class("hidden"))
                hidden = self._plain(app.query_one("#graph"))
                self.assertNotIn("cpu", hidden)
                self.assertNotIn("\u25a0", hidden)

        asyncio.run(_run())

    def test_metrics_panel_renders_cleanly_at_80x24_100x30_140x44(self):
        async def _run():
            for size in ((80, 24), (100, 30), (140, 44)):
                app = self._app()
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    await pilot.press("m")
                    await pilot.pause(0.05)
                    lines = app.metrics_text().splitlines()
                    self.assertEqual(len(lines), 4, (size, lines))
                    for line in lines:
                        self.assertLessEqual(len(line), size[0] - 2, (size, line))
                    self.assertTrue(lines[0].startswith("tok"), (size, lines[0]))
                    for fragment in ("cpu", "mem", "dsk", "%"):
                        self.assertIn(fragment, lines[1], size)
                    # the rest of the screen is untouched
                    self.assertGreaterEqual(len(app.query(fleet_tui.TaskChip)), 1, size)
                    self.assertTrue(self._plain(app.query_one("#footer")).strip(), size)
                    # the graph still draws its machine boxes beside the panel
                    self.assertIn("vivobook", self._plain(app.query_one("#graph")), size)

        asyncio.run(_run())

    def test_metrics_panel_shows_the_cockpit_token_total_when_known(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "one", 30.0, total_tokens=28400)
            )
            cockpit.add_conversation(
                _cockpit_conversation("c2", "alpha", "two", 60.0, total_tokens=1600)
            )
            app = self._app(cockpit_client=cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("m")
                self.assertTrue(
                    await _until(
                        pilot, lambda: "30k tok" in app.metrics_text(), timeout=3.0
                    ),
                    app.metrics_text(),
                )
                self.assertIn("cockpit 30k tok", app.metrics_text())

        asyncio.run(_run())

    def test_metrics_panel_sums_the_task_tokens_into_one_line(self):
        async def _run():
            client = _FakeClient()
            for task in client._tasks:
                if task["id"] == "t-write":
                    task["attempts"][0]["tokens"] = 14000
                elif task["id"] == "t-rev":
                    task["attempts"][0]["tokens"] = 200
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("m")
                await pilot.pause(0.05)
                totals = app.metrics_text().splitlines()[0]
                # the task totals are the sum of every summary's tokens, on the
                # first line, with one space either side of the separator
                self.assertTrue(totals.startswith("tok"), totals)
                self.assertIn("cockpit - \u00b7 tasks 14.2k tok", totals)
                self.assertNotIn("  tasks", totals, totals)

        asyncio.run(_run())

    def test_footer_and_help_document_the_metrics_toggle(self):
        async def _run():
            for size in ((80, 24), (100, 30)):
                app = self._app()
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    footer = self._plain(app.query_one("#footer"))
                    # ``m`` survives the clip at 80 columns: the footer is
                    # ordered so the panel toggle comes early
                    self.assertIn("m: metrics", footer, (size, footer))
                    self.assertLessEqual(len(footer), size[0], (size, footer))
                    await pilot.press("?")
                    await pilot.pause(0.05)
                    help_text = self._plain(app.screen.query_one("#help-content"))
                    self.assertIn("m      metrics panel", help_text, size)

        asyncio.run(_run())

    # -- item 2: one compact info line for the selected task ----------------

    def _projects_file(self, name, path):
        folder = tempfile.mkdtemp(prefix="part2a-projects-")
        self.addCleanup(shutil.rmtree, folder, True)
        target = os.path.join(folder, "projects.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump({"projects": [{"name": name, "path": path}]}, handle)
        return target

    def test_task_level_workdir_and_repo_beat_the_project_map(self):
        async def _run():
            client = _FakeClient()
            workdir = os.path.join(os.path.expanduser("~"), "wt", "fleet-part2a")
            for task in client._tasks:
                if task["id"] == "t-ready":
                    # an explicit worktree on a project the projects file does
                    # not know at all
                    task["workdir"] = workdir
                elif task["id"] == "t-write":
                    # the same field on the attempt that ran the task, given
                    # as a project *name* instead of a path
                    task["attempts"][0]["repo"] = "elsewhere-repo"
            projects = self._projects_file(
                "elsewhere-repo", "/srv/checkouts/elsewhere-repo"
            )
            app = self._app(client, projects_file=projects)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app.select_task("t-ready")
                await pilot.pause(0.05)
                self.assertIn(
                    "~/wt/fleet-part2a", app.task_info_text(), app.task_info_text()
                )
                await app.select_task("t-write")
                await pilot.pause(0.05)
                self.assertIn(
                    "/srv/checkouts/elsewhere-repo",
                    app.task_info_text(),
                    app.task_info_text(),
                )

        asyncio.run(_run())

    def test_selected_task_details_show_the_info_line(self):
        async def _run():
            client = _FakeClient()
            for task in client._tasks:
                if task["id"] != "t-rev":
                    continue
                task["attempts"][0].update({"model": "mistral-large", "tokens": 14000})
                task["attempts"][1].update({"model": "claude-3", "tokens": 200})
            projects = self._projects_file(
                "agent-orchestrator", "~/Documents/projects/agent-orchestrator"
            )
            app = self._app(client, projects_file=projects)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app.select_task("t-rev")
                await pilot.pause(0.05)
                # the info line lives on the full-width strip above the task
                # list, not crushed inside the 38-column details box
                info = app.task_info_text()
                self.assertLessEqual(len(info), app.task_info_width(), info)
                self.assertGreater(
                    app.task_info_width(), app.detail_panel_width(), info
                )
                self.assertNotIn("\u2026", info, info)   # nothing clipped away
                self.assertEqual(info.count("\u00b7"), 3, info)   # four fields
                # every field in full, models included: breaking the model
                # extraction in fleet_tui_model fails right here
                self.assertIn("writer worker1/vibe/mistral-large", info)
                self.assertIn("review vivobook/antigravity/claude-3", info)
                self.assertIn("14.2k tok", info)
                self.assertIn("~/Documents/projects/agent-orchestrator", info)
                # and it is not duplicated inside the details panel
                detail = app.detail_text().splitlines()
                self.assertNotIn(info, detail)
                self.assertEqual(detail[0], "#2 t-rev", detail[0])
                # the per-field lines stay in the panel, in full
                self.assertIn("writer     worker1 (vibe)", app.detail_text())
                self.assertIn("reviewer   vivobook (antigravity)", app.detail_text())

        asyncio.run(_run())

    def test_conversation_rows_end_with_the_token_total(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c1", "alpha", "big chat", 30.0, total_tokens=28400)
            )
            cockpit.add_conversation(
                _cockpit_conversation("c2", "alpha", "small chat", 60.0, total_tokens=850)
            )
            cockpit.add_conversation(
                _cockpit_conversation("c3", "alpha", "fresh chat", 90.0, total_tokens=0)
            )
            app = self._app(cockpit_client=cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 3,
                    )
                )
                rows = {
                    row.conversation_id(): self._plain(row)
                    for row in app.screen.query(fleet_tui.ConversationRow)
                }
                self.assertTrue(rows["c1"].endswith("28.4k tok"), rows["c1"])
                self.assertTrue(rows["c2"].endswith("850 tok"), rows["c2"])
                self.assertTrue(rows["c3"].endswith("0 tok"), rows["c3"])
                # the age still sits before the tokens
                self.assertIn("30s ago", rows["c1"])
                # and the tokens are dim, not part of the title
                self.assertIn("big chat", rows["c1"])

        asyncio.run(_run())

    def test_conversation_row_without_a_token_count_reads_a_dash(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            # an older server: the row carries no total_tokens key at all
            cockpit.add_conversation(
                {
                    "id": "c-legacy",
                    "project": "alpha",
                    "title": "legacy chat",
                    "created": 1900.0,
                    "last_activity": 1900.0,
                    "message_count": 2,
                }
            )
            app = self._app(cockpit_client=cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1,
                    )
                )
                plain = self._plain(app.screen.query(fleet_tui.ConversationRow)[0])
                self.assertIn("legacy chat", plain)
                self.assertTrue(plain.rstrip().endswith("-"), plain)

        asyncio.run(_run())

    def test_conversation_row_fits_narrow_widths_and_keeps_the_tokens(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation(
                    "c-wide",
                    "agent-orchestrator",
                    "a conversation with a deliberately long title",
                    30.0,
                    total_tokens=999900,
                )
            )
            for size in ((80, 24), (56, 24), (44, 20)):
                app = self._app(cockpit_client=cockpit)
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    await pilot.press("v")
                    self.assertTrue(
                        await _until(
                            pilot,
                            lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1,
                        )
                    )
                    row = app.screen.query(fleet_tui.ConversationRow)[0]
                    plain = self._plain(row)
                    # a ten-cell token count ("999.9k tok") never overflows the
                    # row, and it is never the column that gets clipped away
                    self.assertLessEqual(len(plain), size[0] - 2, (size, plain))
                    self.assertTrue(plain.endswith("999.9k tok"), (size, plain))
                    # the dim span covers exactly the count, nothing else
                    text = row._row_text
                    dims = [
                        (span.start, span.end)
                        for span in text.spans
                        if span.style == "dim"
                    ]
                    self.assertEqual(len(dims), 1, (size, dims))
                    start, end = dims[0]
                    self.assertEqual(text.plain[start:end], "999.9k tok", size)

        asyncio.run(_run())


class TestPart2aFormatting(unittest.TestCase):
    """Part 2A formatting helpers (no textual, so they run everywhere)."""

    def test_compact_metrics_line_shows_percentages_and_dashes(self):
        line = fleet_tui._machine_metrics_line(
            {
                "runner": "vivobook",
                "load1": 2.0,
                "cpu_count": 8,
                "mem_available_mb": 2048,
                "mem_total_mb": 16384,
                "disk_used_mb": 50,
                "disk_total_mb": 200,
            }
        )
        # load 2/8 -> 1 of 4 cells, mem used 14336/16384 -> 4 of 4, disk 50/200
        self.assertIn("cpu \u25a0\u25a1\u25a1\u25a1 25%", line)
        self.assertIn("mem \u25a0\u25a0\u25a0\u25a0 88%", line)
        self.assertIn("dsk \u25a0\u25a1\u25a1\u25a1 25%", line)
        self.assertTrue(line.startswith("vivobook"), line)
        # a runner that reports no metrics keeps empty bars and a dash
        bare = fleet_tui._machine_metrics_line({"runner": "mac"})
        self.assertIn("cpu \u25a1\u25a1\u25a1\u25a1 -", bare)
        self.assertIn("dsk \u25a1\u25a1\u25a1\u25a1 -", bare)
        # ascii mode uses # and . so the panel never needs unicode
        ascii_line = fleet_tui._machine_metrics_line(
            {"runner": "mac", "load1": 4.0, "cpu_count": 4}, ascii_only=True
        )
        self.assertIn("cpu #### 100%", ascii_line)
        self.assertTrue(all(ord(ch) < 128 for ch in ascii_line), ascii_line)

    def test_token_totals_format_compactly(self):
        self.assertEqual(fleet_tui._fmt_tokens(0), "0 tok")
        self.assertEqual(fleet_tui._fmt_tokens(850), "850 tok")
        self.assertEqual(fleet_tui._fmt_tokens(28400), "28.4k tok")
        self.assertEqual(fleet_tui._fmt_tokens(14000), "14k tok")
        self.assertEqual(fleet_tui._fmt_tokens(2500000), "2.5M tok")
        self.assertEqual(fleet_tui._fmt_tokens(None), "-")
        self.assertEqual(fleet_tui._fmt_tokens("nope"), "-")

    def test_actor_keeps_a_model_without_a_runner_or_provider(self):
        # an attempt that recorded a model but no machine still names it
        self.assertEqual(fleet_tui._actor(None, None, "mistral-large"),
                         "?/mistral-large")
        self.assertEqual(fleet_tui._actor("vivobook", None, "claude-3"),
                         "vivobook/claude-3")
        self.assertEqual(fleet_tui._actor(None, None, None), "-")

    def test_info_line_survives_a_bad_or_tiny_width(self):
        summary = {
            "worker_runner": "worker1",
            "worker_provider": "vibe",
            "tokens": 14000,
        }
        for width in (None, "wide", 0, 1, 5, 12, 20, 28):
            line = fleet_tui._task_info_line(summary, "~/Documents/projects/x", width)
            self.assertIsInstance(line, str)
            self.assertNotIn("\n", line)
            if isinstance(width, int) and width > 0:
                self.assertLessEqual(len(line), width, (width, line))

    def test_info_line_carries_writer_reviewer_tokens_and_work_folder(self):
        # a width that holds the labelled form: every field is on the one
        # line, with the machine/model words intact
        line = fleet_tui._task_info_line(
            {
                "worker_runner": "worker1",
                "worker_provider": "vibe",
                "worker_model": "mistral-large",
                "reviewer_runner": "vivobook",
                "reviewer_provider": "antigravity",
                "reviewer_model": "claude-3",
                "tokens": 14200,
            },
            "~/Documents/projects/agent-orchestrator",
            140,
        )
        self.assertNotIn("\n", line)
        self.assertIn("writer worker1/vibe/mistral-large", line)
        self.assertIn("review vivobook/antigravity/claude-3", line)
        self.assertIn("14.2k tok", line)
        self.assertIn("~/Documents/projects/agent-orchestrator", line)
        self.assertLessEqual(len(line), 140)

    def test_info_line_degrades_to_dashes_without_tokens_or_reviewer(self):
        line = fleet_tui._task_info_line(
            {"worker_runner": "mac", "worker_provider": "claude"}, "-", 38
        )
        self.assertNotIn("\n", line)
        self.assertIn("mac/claude", line)
        self.assertIn("- · -", line)     # reviewer, tokens and folder unknown
        self.assertLessEqual(len(line), 38)
        empty = fleet_tui._task_info_line({}, "-", 38)
        self.assertTrue(empty.strip(), "the info line must never be blank")
        self.assertLessEqual(len(empty), 38)

    def test_info_line_never_overflows_the_panel_at_any_width(self):
        summary = {
            "worker_runner": "oracle-main-fleet",
            "worker_provider": "antigravity",
            "worker_model": "gemini-2.5-pro",
            "reviewer_runner": "vivobook",
            "reviewer_provider": "vibe",
            "reviewer_model": "mistral-large",
            "tokens": 1234567,
        }
        folder = "~/Documents/projects/an-extremely-long-project-name-here"
        for width in range(30, 121):
            line = fleet_tui._task_info_line(summary, folder, width)
            self.assertNotIn("\n", line)
            self.assertLessEqual(len(line), width, (width, line))
            # every field keeps a placeholder, so no field silently vanishes
            self.assertEqual(line.count("\u00b7"), 3, (width, line))

@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestPart2bChatProjectsAndTabs(unittest.TestCase):
    """Part 2B: the chat model and copy buttons, the pinned-boss star, the
    ``+ new project`` modal and the three visible filter tabs."""

    @staticmethod
    def _app(cockpit=None, client=None, project="all", **kwargs):
        return fleet_tui.FleetTuiApp(
            client=client if client is not None else _FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
            project=project,
            **kwargs,
        )

    async def _open_chat(self, pilot, app, rows=1):
        await pilot.press("v")
        self.assertTrue(
            await _until(
                pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)
            )
        )
        self.assertTrue(
            await _until(
                pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == rows
            )
        )
        await pilot.press("enter")
        self.assertTrue(
            await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
        )

    async def _open_new_project(self, pilot, app):
        await pilot.press("plus")
        self.assertTrue(
            await _until(pilot, lambda: isinstance(app.screen, fleet_tui.NewProjectScreen))
        )
        return app.screen

    def _plain(self, widget):
        return _widget_plain(widget)

    def _error_text(self, app):
        """The modal's error line, or "" while the modal is not on screen."""
        try:
            return self._plain(app.screen.query_one("#newproj-error"))
        except Exception:
            return ""

    def _chat_status(self, app):
        """The chat screen's own status line (what the user actually sees)."""
        try:
            return self._plain(app.screen.query_one("#chat-status"))
        except Exception:
            return ""

    # -- item 1: the chat header's model and the per-message copy button ------

    def test_chat_header_shows_the_model_and_every_message_has_a_copy_button(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            raw = "first line\nsecond line\n\nfourth line"
            cockpit.add_conversation(
                _cockpit_conversation("c-model", "alpha", "boss", 30.0,
                                      model="mistral-large-4"),
                messages=[
                    {"role": "user", "text": raw, "ts": 1980.0, "stopped": None},
                    {"role": "assistant", "text": "the answer", "ts": 1981.0,
                     "stopped": None},
                ],
            )
            app = self._app(cockpit)
            copied = []
            async with app.run_test(size=(100, 30)) as pilot:
                await self._open_chat(pilot, app)
                self.assertTrue(
                    await _until(pilot, lambda: len(_chat_lines(app)) == 2),
                    _chat_lines(app),
                )
                # the model name sits small/dim in the header, beside the title
                model = self._plain(app.screen.query_one("#chat-model"))
                self.assertEqual(model, "mistral-large-4")
                header = self._plain(app.screen.query_one("#chat-title"))
                self.assertIn("chat", header)
                self.assertIn("alpha", header)
                self.assertIn("boss", header)
                # one copy button per message, each carrying the exact raw text
                buttons = list(app.screen.query(fleet_tui.CopyButton))
                self.assertEqual(len(buttons), 2, buttons)
                self.assertEqual([b.copy_text for b in buttons], [raw, "the answer"])
                self.assertEqual(self._plain(buttons[0]).strip(), "copy")
                # clicking one copies that message's exact text, newlines and all
                app.copy_to_clipboard = copied.append
                await pilot.click(buttons[0])
                self.assertTrue(await _until(pilot, lambda: bool(copied)))
                self.assertEqual(copied, [raw])
                # the confirmation is on THIS screen: the app's #status bar is
                # behind the full-screen chat, so it never showed anything
                self.assertTrue(
                    await _until(pilot, lambda: "copied" in self._chat_status(app)),
                    self._chat_status(app),
                )
                self.assertEqual(self._chat_status(app), "copied")
                self.assertIn("copied", _painted_text(app))
                # and the clicked row's own button says so too
                self.assertEqual(self._plain(buttons[0]).strip(), "copied")
                self.assertEqual(self._plain(buttons[1]).strip(), "copy")

        asyncio.run(_run())

    def test_a_message_block_copies_its_own_text_not_the_neighbours(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c-two", "alpha", "chat", 30.0),
                messages=[
                    {"role": "user", "text": "one", "ts": 1980.0, "stopped": None},
                    {"role": "assistant", "text": "two\nlines", "ts": 1981.0,
                     "stopped": None},
                ],
            )
            app = self._app(cockpit)
            copied = []
            async with app.run_test(size=(100, 30)) as pilot:
                await self._open_chat(pilot, app)
                self.assertTrue(await _until(pilot, lambda: len(_chat_lines(app)) == 2))
                app.copy_to_clipboard = copied.append
                buttons = list(app.screen.query(fleet_tui.CopyButton))
                await pilot.click(buttons[1])
                self.assertTrue(await _until(pilot, lambda: bool(copied)))
                self.assertEqual(copied, ["two\nlines"])

        asyncio.run(_run())

    # -- item 2: the pinned boss keeps its star and the top slot ---------------

    def test_the_pinned_boss_is_first_with_a_star_and_its_model(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            boss = _cockpit_conversation("c-boss", "alpha", "boss", 9000.0)
            boss["pinned"] = True
            cockpit.add_conversation(boss)
            cockpit.add_conversation(
                _cockpit_conversation("c-new", "alpha", "newer chat", 30.0)
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 2,
                    )
                )
                rows = list(app.screen.query(fleet_tui.ConversationRow))
                first = self._plain(rows[0])
                self.assertTrue(first.startswith("\u2605 boss"), first)
                self.assertIn("newer chat", self._plain(rows[1]))

        asyncio.run(_run())

    # -- item 3: the "+ new project" line and the modal ------------------------

    def test_new_project_line_is_at_the_bottom_of_the_sidebar(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                sidebar = app.query_one("#sidebar")
                row = app.query_one("#new-project", fleet_tui.NewProjectRow)
                self.assertIn("+ new project", self._plain(row))
                self.assertIs(sidebar.children[-1], row)
                # project rows are above it, never below
                names = [r.project_name for r in sidebar.query(fleet_tui.ProjectRow)]
                self.assertTrue(names, "no project rows at all")
                last_row_index = max(
                    sidebar.children.index(r)
                    for r in sidebar.query(fleet_tui.ProjectRow)
                )
                self.assertEqual(last_row_index, len(sidebar.children) - 2)

        asyncio.run(_run())

    def test_plus_key_and_the_sidebar_line_open_the_new_project_modal(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("plus")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.NewProjectScreen),
                    )
                )
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NewProjectScreen),
                    )
                )
                # clicking the sidebar line opens the same modal
                await pilot.click("#new-project")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.NewProjectScreen),
                    )
                )

        asyncio.run(_run())

    def test_new_project_modal_posts_name_and_url_then_selects_it(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            client = _SlowClient(delay=0.0)
            app = self._app(cockpit, client=client)
            url = "https://github.com/blackdragoon26/gamma"
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                screen.query_one("#newproj-name", fleet_tui.Input).value = "gamma"
                screen.query_one("#newproj-url", fleet_tui.Input).value = url
                await pilot.pause(0.05)
                calls_before = client.count()
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(pilot, lambda: cockpit.calls_of("create_project"),
                                 timeout=5.0),
                    "POST /v1/projects was never called",
                )
                name, sent_urls = cockpit.calls_of("create_project")[0][1]
                self.assertEqual((name, sent_urls), ("gamma", [url]))
                # the modal closes and the view is refreshed (a real fetch)
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NewProjectScreen),
                    )
                )
                self.assertTrue(
                    await _until(pilot, lambda: client.count() > calls_before, timeout=5.0),
                    "the project list was never refreshed",
                )
                self.assertTrue(
                    await _until(pilot, lambda: app.active_project == "gamma", timeout=5.0),
                    app.active_project,
                )
                self.assertIn("created", app._status_text)
                # once the queue reports the new project, a refresh paints its row
                client._projects = list(client._projects) + [
                    {"name": "gamma", "repo": "gamma", "ready": True}
                ]
                await app._rebuild()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "gamma" in [
                            r.project_name for r in app.query(fleet_tui.ProjectRow)
                        ],
                    ),
                    [r.project_name for r in app.query(fleet_tui.ProjectRow)],
                )

        asyncio.run(_run())

    def test_new_project_modal_without_a_url_sends_null(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                screen.query_one("#newproj-name", fleet_tui.Input).value = "delta"
                await pilot.pause(0.05)
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(pilot, lambda: cockpit.calls_of("create_project"),
                                 timeout=5.0)
                )
                self.assertEqual(cockpit.calls_of("create_project")[0][1],
                                 ("delta", None))

        asyncio.run(_run())

    def test_new_project_modal_creates_one_project_from_several_urls(self):
        """One name and several urls (newlines, commas or spaces) create one
        project holding one repository per url."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            urls = ["https://github.com/p4lang/p4c",
                    "https://github.com/p4lang/behavioral-model",
                    "https://github.com/p4lang/PI"]
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                screen.query_one("#newproj-name", fleet_tui.Input).value = "p4lang"
                screen.query_one("#newproj-url", fleet_tui.Input).value = (
                    "https://github.com/p4lang/p4c\n"
                    "https://github.com/p4lang/behavioral-model, "
                    "https://github.com/p4lang/PI")
                await pilot.pause(0.05)
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(pilot, lambda: cockpit.calls_of("create_project"),
                                 timeout=5.0),
                    "POST /v1/projects was never called",
                )
                self.assertEqual(cockpit.calls_of("create_project")[0][1],
                                 ("p4lang", urls))

        asyncio.run(_run())

    def test_sidebar_keeps_a_multi_repo_project_on_one_line(self):
        """The cockpit's grouping wins: two repositories of ``p4lang`` are one
        sidebar line, never two, and that line keeps both projects' tasks."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0, projects=[{
                "name": "p4lang", "repo": "/r/p4lang", "url": None, "kind": "git",
                "ready": True, "conversations": 0,
                "repos": [{"name": "p4lang-p4c", "path": "/r/p4lang-p4c"},
                          {"name": "p4lang-behavioral-model",
                           "path": "/r/p4lang-behavioral-model"}],
            }])
            client = _FakeClient()
            client._tasks = [
                {"id": "t-p4c", "project": "p4lang-p4c", "status": "running",
                 "task": "port the p4c frontend", "paths": "a.py",
                 "acceptance": "true", "revisions": 0, "last_feedback": "",
                 "attempts": []},
                {"id": "t-bm", "project": "p4lang-behavioral-model",
                 "status": "reviewing", "task": "fix the model", "paths": "b.py",
                 "acceptance": "true", "revisions": 0, "last_feedback": "",
                 "attempts": []},
            ]
            client._runners = [
                {"runner": "vivobook", "arch": "amd64", "online": True,
                 "paused": False, "providers": ["vibe"], "roles": ["work"],
                 "health": {"ok": True}, "projects": {"p4lang-p4c": ["work"]}},
            ]
            client._projects = [{"name": "p4lang-p4c", "path": "/r/p4lang-p4c"}]
            app = self._app(cockpit, client=client)
            async with app.run_test(size=(140, 44)) as pilot:
                # the cockpit's project list is fetched on its own thread: wait
                # until the refresh has painted the one project row
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "p4lang" in [row.project_name
                                             for row in app.query(fleet_tui.ProjectRow)],
                        timeout=5.0,
                    ),
                    [row.project_name for row in app.query(fleet_tui.ProjectRow)],
                )
                names = [row.project_name for row in app.query(fleet_tui.ProjectRow)]
                self.assertEqual(names.count("p4lang"), 1, names)
                self.assertNotIn("p4lang-p4c", names)
                self.assertNotIn("p4lang-behavioral-model", names)
                # both repositories' active tasks feed the one line's badge
                self.assertTrue(
                    await _until(pilot, lambda: app._badge_counts.get("p4lang") == 2,
                                 timeout=5.0),
                    app._badge_counts,
                )
                await app.set_project("p4lang")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: sorted(task["id"]
                                       for task in (app.graph_state or {})["tasks"]) ==
                                ["t-bm", "t-p4c"],
                        timeout=5.0,
                    ),
                    (app.graph_state or {}).get("tasks"),
                )

        asyncio.run(_run())

    def test_the_repos_screen_adds_a_repository(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0, projects=[{
                "name": "p4lang", "repo": "/r/p4lang", "url": None, "kind": "git",
                "ready": True, "conversations": 0,
                "repos": [{"name": "p4lang-p4c", "path": "/r/p4lang-p4c"}],
            }])
            url = "https://github.com/blackdragoon26/p4lang-extra"
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app.set_project("p4lang")
                await pilot.pause(0.05)
                await pilot.press("R")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen,
                                                           fleet_tui.RepoScreen))
                )
                screen = app.screen
                self.assertIn("p4lang-p4c", self._plain(screen.query_one("#repos-list")))
                field = screen.query_one("#repos-url", fleet_tui.Input)
                field.focus()
                field.value = url
                await pilot.pause(0.05)
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: cockpit.calls_of("add_project_repo"),
                                 timeout=5.0),
                    "POST /v1/projects/{name}/repos was never called",
                )
                self.assertEqual(cockpit.calls_of("add_project_repo")[0][1],
                                 ("p4lang", url))
                self.assertTrue(
                    await _until(pilot, lambda: "p4lang-extra" in
                                 self._plain(screen.query_one("#repos-list")))
                )
                self.assertTrue(await _until(pilot, lambda: "added to p4lang" in
                                             app._status_text),
                                app._status_text)

        asyncio.run(_run())

    def test_no_fork_warning_shows_on_new_project_and_added_repo(self):
        async def _run():
            warning = (
                "no fork yet (https://github.com/u/r); cloned original - "
                "pushing won't work until you fork it"
            )
            cockpit = _FakeCockpit(now=2000.0, projects=[{
                "name": "p4lang", "repo": "/r/p4lang", "url": None, "kind": "git",
                "ready": True, "conversations": 0,
                "repos": [{"name": "p4lang-p4c", "path": "/r/p4lang-p4c"}],
            }])
            cockpit.project_warning = warning
            cockpit.repo_warning = warning
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # New project with no fork shows the one-line warning in status.
                await pilot.press("+")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen,
                                                           fleet_tui.NewProjectScreen))
                )
                app.screen.query_one("#newproj-name", fleet_tui.Input).value = "unforked"
                app.screen.query_one("#newproj-url", fleet_tui.Input).value = (
                    "https://github.com/org/unforked"
                )
                await app.screen.action_submit()
                self.assertTrue(
                    await _until(pilot, lambda: "no fork yet" in app._status_text),
                    app._status_text,
                )
                self.assertIn("pushing won't work", app._status_text)

                # Adding a repo to an existing project shows the note on RepoScreen
                # and on the dashboard status line.
                await app.set_project("p4lang")
                await pilot.pause(0.05)
                await pilot.press("R")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen,
                                                           fleet_tui.RepoScreen))
                )
                screen = app.screen
                field = screen.query_one("#repos-url", fleet_tui.Input)
                field.focus()
                field.value = "https://github.com/org/extra"
                await pilot.pause(0.05)
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "no fork yet" in self._plain(
                            screen.query_one("#repos-error")),
                    )
                )
                self.assertIn(
                    "pushing won't work",
                    self._plain(screen.query_one("#repos-error")),
                )
                self.assertIn("no fork yet", app._status_text)

        asyncio.run(_run())

    def test_the_repos_screen_removes_a_repository_and_says_the_folder_stays(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0, projects=[{
                "name": "p4lang", "repo": "/r/p4lang", "url": None, "kind": "git",
                "ready": True, "conversations": 0,
                "repos": [{"name": "p4lang-p4c", "path": "/r/p4lang-p4c"},
                          {"name": "p4lang-behavioral-model",
                           "path": "/r/p4lang-behavioral-model"}],
            }])
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app.set_project("p4lang")
                await pilot.pause(0.05)
                await pilot.press("R")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen,
                                                           fleet_tui.RepoScreen))
                )
                screen = app.screen
                field = screen.query_one("#repos-remove", fleet_tui.Input)
                field.focus()
                field.value = "p4lang-p4c"
                await pilot.pause(0.05)
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: cockpit.calls_of("remove_project_repo"),
                                 timeout=5.0),
                    "the remove endpoint was never called",
                )
                self.assertEqual(cockpit.calls_of("remove_project_repo")[0][1],
                                 ("p4lang", "p4lang-p4c"))
                self.assertTrue(
                    await _until(pilot, lambda: "still on disk" in app._status_text),
                    app._status_text,
                )
                self.assertNotIn("p4lang-p4c", self._plain(screen.query_one("#repos-list")))
                self.assertIn("p4lang-behavioral-model",
                              self._plain(screen.query_one("#repos-list")))

        asyncio.run(_run())

    def test_new_project_modal_refuses_blank_and_all_without_calling_the_server(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                # a blank name never reaches the server
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(
                        pilot, lambda: "required" in self._error_text(app)
                    )
                )
                self.assertEqual(cockpit.calls_of("create_project"), [])
                # the reserved tab label is refused inline too, input kept
                name = screen.query_one("#newproj-name", fleet_tui.Input)
                name.value = "all"
                # a Textual button ignores a click inside its own active
                # effect, so re-click like a person would: after the flash
                await pilot.pause(0.25)
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(
                        pilot, lambda: "reserved" in self._error_text(app)
                    )
                )
                self.assertEqual(cockpit.calls_of("create_project"), [])
                self.assertIs(app.screen, screen)
                self.assertEqual(name.value, "all")

        asyncio.run(_run())

    def test_new_project_modal_shows_a_server_error_and_keeps_the_input(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.errors["create_project"] = fleet_tui.CockpitError(
                409, "project conflict"
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                field = screen.query_one("#newproj-name", fleet_tui.Input)
                field.value = "taken"
                await pilot.pause(0.05)
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "conflict" in self._error_text(app),
                        timeout=5.0,
                    ),
                    self._error_text(app),
                )
                self.assertIs(app.screen, screen)
                self.assertEqual(field.value, "taken")

        asyncio.run(_run())

    # -- item 4: the three visible, clickable filter tabs ---------------------

    def test_filter_tabs_are_visible_clickable_and_repaint_from_memory(self):
        async def _run():
            client = _SlowClient(delay=0.01)
            app = self._app(client=client)
            async with app.run_test(size=(100, 30)) as pilot:
                # The startup fetch (status, runners, projects) makes its client
                # calls in a thread and paints after them, while the first paint
                # may come from the local snapshot cache; a straggler finishing
                # after the first sample would look exactly like a call made by
                # a tab click. So wait for the fetch to be over (no Textual
                # workers are involved) and for the tabs to be mounted.
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: _fetch_idle(app)
                        and len(app.query(fleet_tui.TaskChip)) == 2
                        and len(app.query(fleet_tui.FilterTab)) == 3
                        and all(self._plain(tab).strip()
                                for tab in app.query(fleet_tui.FilterTab)),
                        timeout=6.0,
                    ),
                    (client.count(), app._fetch_task),
                )
                await pilot.pause()
                # all three tabs are visible, in cycle order
                tabs = list(app.query(fleet_tui.FilterTab))
                self.assertEqual([t.filter_name for t in tabs],
                                 ["running", "recent", "all"])
                for tab in tabs:
                    self.assertTrue(self._plain(tab).strip(), tab)
                # the default tab is bracketed and highlighted, footer agrees
                self.assertIn("running", self._plain(app.query_one("#ftab-running")))
                self.assertTrue(app.query_one("#ftab-running").has_class("active"))
                self.assertIn("f: filter [running]",
                              self._plain(app.query_one("#footer")))
                calls = client.count()
                # clicking "recent" switches the filter and repaints from memory
                await pilot.click("#ftab-recent")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: app.state_filter == "recent"
                        and app.query_one("#ftab-recent").has_class("active")
                        and "f: filter [recent]"
                        in self._plain(app.query_one("#footer")),
                        timeout=5.0,
                    )
                )
                self.assertEqual(client.count(), calls,
                                 "a tab click must never call the client")
                self.assertTrue(app.query_one("#ftab-recent").has_class("active"))
                self.assertFalse(app.query_one("#ftab-running").has_class("active"))
                self.assertIn("f: filter [recent]",
                              self._plain(app.query_one("#footer")))
                self.assertTrue(
                    await _until(pilot, lambda: len(app.query(fleet_tui.TaskChip)) == 3,
                                 timeout=5.0),
                    [r.task_id for r in app.query(fleet_tui.TaskChip)],
                )
                # "all" is its own tab
                await pilot.click("#ftab-all")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: app.state_filter == "all"
                        and app.query_one("#ftab-all").has_class("active")
                        and "f: filter [all]"
                        in self._plain(app.query_one("#footer")),
                        timeout=5.0,
                    )
                )
                self.assertTrue(app.query_one("#ftab-all").has_class("active"))
                self.assertEqual(client.count(), calls)
                # clicking back to "running" restores the first tab
                await pilot.click("#ftab-running")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: app.state_filter == "running"
                        and app.query_one("#ftab-running").has_class("active"),
                        timeout=5.0,
                    )
                )
                self.assertTrue(
                    await _until(pilot, lambda: len(app.query(fleet_tui.TaskChip)) == 2,
                                 timeout=5.0)
                )
                # ``f`` cycles those exact three tabs, still with no client call
                for want in ("recent", "all", "running"):
                    await pilot.press("f")
                    self.assertTrue(
                        await _until(
                            pilot,
                            lambda want=want: app.state_filter == want
                            and app.query_one("#ftab-" + want).has_class("active")
                            and ("f: filter [%s]" % want)
                            in self._plain(app.query_one("#footer")),
                            timeout=5.0,
                        ),
                        want,
                    )
                    self.assertTrue(app.query_one("#ftab-" + want).has_class("active"))
                self.assertEqual(client.count(), calls)

        asyncio.run(_run())

    def test_filter_tabs_still_work_at_80x24(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                for name in ("running", "recent", "all"):
                    tab = app.query_one("#ftab-" + name, fleet_tui.FilterTab)
                    self.assertTrue(self._plain(tab).strip(), (name, tab))
                await pilot.click("#ftab-all")
                self.assertTrue(await _until(pilot, lambda: app.state_filter == "all"))
                self.assertTrue(app.query_one("#ftab-all").has_class("active"))

        asyncio.run(_run())

    def test_an_old_active_filter_name_still_reads_as_running(self):
        """Backward compatibility: a caller that still passes ``active``."""
        async def _run():
            app = self._app()
            app.state_filter = "active"
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                self.assertEqual(app.state_filter, "running")
                self.assertTrue(app.query_one("#ftab-running").has_class("active"))

        asyncio.run(_run())

    # -- the fixed review findings: visible copy, safe Esc, header, tabs -------

    def test_a_long_conversation_title_keeps_the_model_and_keys_visible(self):
        """A long auto-generated title clips itself, never the header's ends."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            long_title = ("a summary of a long first message that keeps going "
                          "and going until it is far too wide for any header")
            cockpit.add_conversation(
                _cockpit_conversation("c-long", "alpha", long_title, 30.0,
                                      model="mistral-large-4"),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0,
                           "stopped": None}],
            )
            for size in ((80, 24), (100, 30), (140, 44)):
                app = self._app(cockpit)
                async with app.run_test(size=size) as pilot:
                    await self._open_chat(pilot, app)
                    self.assertTrue(
                        await _until(pilot, lambda: len(_chat_lines(app)) == 1)
                    )
                    title = self._plain(app.screen.query_one("#chat-title"))
                    # the model and the key hint survive every size
                    self.assertEqual(
                        self._plain(app.screen.query_one("#chat-model")),
                        "mistral-large-4", size,
                    )
                    self.assertEqual(
                        self._plain(app.screen.query_one("#chat-keys")),
                        "esc: back", size,
                    )
                    self.assertLessEqual(len(title), size[0] - 2, (size, title))
                    self.assertNotIn(long_title, title, size)
                    self.assertIn("\u2026", title, size)
                    # and the painted header line carries all three cells
                    header = _painted_text(app).splitlines()[0]
                    self.assertIn("mistral-large-4", header, size)
                    self.assertIn("esc: back", header, size)
                    self.assertLessEqual(len(header), size[0], (size, header))

        asyncio.run(_run())

    def test_a_clipboard_failure_is_reported_on_the_chat_screen(self):
        """No clipboard: the error is visible on the chat and nothing crashes."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c-clip", "alpha", "boss", 30.0),
                messages=[{"role": "assistant", "text": "the answer", "ts": 1999.0,
                           "stopped": None}],
            )
            app = self._app(cockpit)

            def refuse(text):
                raise RuntimeError("no clipboard backend")

            app.copy_to_clipboard = refuse
            async with app.run_test(size=(100, 30)) as pilot:
                await self._open_chat(pilot, app)
                self.assertTrue(
                    await _until(pilot, lambda: len(_chat_lines(app)) == 1)
                )
                button = app.screen.query_one(fleet_tui.CopyButton)
                await pilot.click(button)
                self.assertTrue(
                    await _until(
                        pilot, lambda: "clipboard" in self._chat_status(app)
                    ),
                    self._chat_status(app),
                )
                self.assertIn("not available", self._chat_status(app))
                self.assertIn("clipboard", _painted_text(app))
                # the screen is intact: transcript, button and app all still up
                self.assertEqual(_chat_lines(app), ["the answer"])
                self.assertEqual(self._plain(button).strip(), "copy")
                self.assertIsInstance(app.screen, fleet_tui.ChatScreen)
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_a_sent_message_and_its_reply_each_keep_a_copy_button(self):
        """Both the synchronous and the asynchronous reply get a CopyButton."""
        async def _run():
            # (a) the async server: the reply lands through a poll
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(
                _cockpit_conversation("c-async", "alpha", "chat", 30.0),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0,
                           "stopped": None}],
            )
            app = self._app(cockpit)
            async with app.run_test(size=(120, 36)) as pilot:
                await self._open_chat(pilot, app)
                self.assertTrue(
                    await _until(pilot, lambda: len(_chat_lines(app)) == 1)
                )
                chat = app.screen
                chat._poll_delay = 0
                chat._retry_delay = 0
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(_chat_lines(app)) == 3),
                    _chat_lines(app),
                )
                self.assertEqual(
                    [b.copy_text for b in chat.query(fleet_tui.CopyButton)],
                    ["hi", "ping", "pong: ping"],
                )

            # (b) an older, synchronous server answers with the finished message
            sync = _SyncReplyCockpit(now=2000.0)
            sync.add_conversation(
                _cockpit_conversation("c-sync", "alpha", "chat", 30.0),
                messages=[{"role": "assistant", "text": "hi", "ts": 1999.0,
                           "stopped": None}],
            )
            app = self._app(sync)
            async with app.run_test(size=(120, 36)) as pilot:
                await self._open_chat(pilot, app)
                self.assertTrue(
                    await _until(pilot, lambda: len(_chat_lines(app)) == 1)
                )
                chat = app.screen
                chat._retry_delay = 0
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: len(_chat_lines(app)) == 3),
                    _chat_lines(app),
                )
                texts = [b.copy_text for b in chat.query(fleet_tui.CopyButton)]
                self.assertEqual(texts, ["hi", "ping", "pong: ping"])
                self.assertFalse(any("thinking..." in line
                                     for line in _chat_lines(app)))

        asyncio.run(_run())

    def test_escape_while_the_project_create_is_in_flight_never_pops_again(self):
        """Esc mid-POST: the late answer refreshes, it never pops the user."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            gate = threading.Event()
            cockpit.create_gate = gate
            client = _SlowClient(delay=0.0)
            app = self._app(cockpit, client=client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                screen.query_one("#newproj-name", fleet_tui.Input).value = "gamma"
                await pilot.pause(0.05)
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(pilot, lambda: cockpit.calls_of("create_project")),
                    "POST /v1/projects was never called",
                )
                # the POST is still in flight: fields and button are disabled
                self.assertTrue(
                    screen.query_one("#newproj-create", fleet_tui.Button).disabled
                )
                # Esc leaves the modal while the create is still running
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NewProjectScreen),
                    )
                )
                # the user moves on to the conversation list
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.ConversationsScreen),
                    )
                )
                calls_before = client.count()
                # the create now completes: no second pop, no crash
                gate.set()
                self.assertTrue(
                    await _until(pilot, lambda: client.count() > calls_before,
                                 timeout=5.0),
                    "the project list was never refreshed",
                )
                self.assertIsInstance(app.screen, fleet_tui.ConversationsScreen)
                self.assertTrue(app.is_running)
                # the cancelled modal never stole the view it left behind
                self.assertEqual(app.active_project, "all")

        asyncio.run(_run())

    def test_the_new_project_line_is_never_clipped(self):
        """``+ new project`` fits whole at 80x24 and up (never ``+ new proje…``)."""
        async def _run():
            for size in ((80, 24), (100, 30), (140, 44)):
                app = self._app()
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    row = app.query_one("#new-project", fleet_tui.NewProjectRow)
                    self.assertEqual(self._plain(row), "+ new project", size)
                    self.assertNotIn("\u2026", self._plain(row), size)
                    self.assertIn("+ new project", _painted_text(app), size)

        asyncio.run(_run())

    def test_all_shows_a_task_older_than_a_day_that_recent_hides(self):
        """``recent`` is the last 24 h; ``all`` still reveals the older row."""
        async def _run():
            stale = _finished_task("t-stale", status="done", age_s=100000.0)
            fresh = _finished_task("t-fresh", status="done", age_s=100.0)
            app = self._app(client=_client_with([stale, fresh]))
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                self.assertTrue(
                    await _until(pilot, lambda: len(app.query(fleet_tui.TaskChip)) > 0)
                )
                self.assertNotIn(
                    "t-stale", [row.task_id for row in app.query(fleet_tui.TaskChip)]
                )
                # recent: the 24 h window hides it, the newer one stays
                await pilot.click("#ftab-recent")
                self.assertTrue(
                    await _until(pilot, lambda: app.state_filter == "recent")
                )
                await pilot.pause(0.05)
                visible = [row.task_id for row in app.query(fleet_tui.TaskChip)]
                self.assertIn("t-fresh", visible, visible)
                self.assertNotIn("t-stale", visible, visible)
                # all: the same row is there
                await pilot.click("#ftab-all")
                self.assertTrue(await _until(pilot, lambda: app.state_filter == "all"))
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "t-stale" in [row.task_id
                                              for row in app.query(fleet_tui.TaskChip)],
                    ),
                    [row.task_id for row in app.query(fleet_tui.TaskChip)],
                )

        asyncio.run(_run())

    def test_the_new_project_modal_wraps_a_long_error_and_refocuses_the_name(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            long_error = ("url must start with https://github.com/blackdragoon26/ "
                          "because that prefix is the only one this cockpit clones")
            cockpit.errors["create_project"] = fleet_tui.CockpitError(400, long_error)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_new_project(pilot, app)
                field = screen.query_one("#newproj-name", fleet_tui.Input)
                field.value = "eps"
                await pilot.pause(0.05)
                await pilot.click("#newproj-create")
                self.assertTrue(
                    await _until(pilot, lambda: "prefix" in self._error_text(app),
                                 timeout=5.0),
                    self._error_text(app),
                )
                # the whole server message is shown, wrapped, still on screen
                error = screen.query_one("#newproj-error")
                self.assertIn("only one this cockpit clones", self._plain(error))
                self.assertGreaterEqual(error.size.height, 2)
                self.assertLessEqual(error.region.bottom, app.screen.size.height)
                # the button is usable again and the cursor is back in the name
                self.assertFalse(field.disabled)
                self.assertFalse(
                    screen.query_one("#newproj-create", fleet_tui.Button).disabled
                )
                self.assertIs(app.screen.focused, field)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiMap(unittest.TestCase):
    """The text-only map screen (``g``) and the short launch splash."""

    def _app(self, splash=False, splash_seconds=2.0, cache_dir=None, client=None):
        return fleet_tui.FleetTuiApp(
            client=client if client is not None else _FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: 2000.0,
            splash=splash,
            splash_seconds=splash_seconds,
            cache_dir=cache_dir,
        )

    def test_g_opens_the_map_and_g_esc_q_close_it_again(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                main = app.screen
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                self.assertFalse(app.screen.splash)
                text = app.screen.map_text()
                # Every node of the topology, at 80x24.
                for token in ("you", "queue", "vivobook", "worker1", "mac",
                              "mistral", "gemini", "claude"):
                    self.assertIn(token, text)
                self.assertIn("\u2588", text, "no block-letter FLEET title")
                for line in text.split("\n"):
                    self.assertLessEqual(len(line), 80)
                self.assertLessEqual(len(text.split("\n")), 24)

                # `g` closes it and lands back on the same main screen.
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIs(app.screen, main)
                # Esc closes it.
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                await pilot.press("escape")
                await pilot.pause(0.05)
                self.assertIs(app.screen, main)
                # `q` closes the map -- it never quits the app.
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                await pilot.press("q")
                await pilot.pause(0.05)
                self.assertIs(app.screen, main)
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_the_open_map_animates_and_stops_its_timer_on_unmount(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("g")
                await pilot.pause(0.05)
                screen = app.screen
                self.assertIsInstance(screen, fleet_tui.MapScreen)
                self.assertIsNotNone(screen._timer, "no animation timer")
                timer = screen._timer
                first = screen.map_text()
                await pilot.pause(0.5)
                self.assertNotEqual(
                    first, screen.map_text(), "the running-task dots never moved"
                )
                await pilot.press("escape")
                await pilot.pause(0.05)
                self.assertNotIsInstance(app.screen, fleet_tui.MapScreen)
                # Unmount stopped the timer: no idle cpu is spent on a closed map.
                self.assertIsNone(screen._timer)
                self.assertIsNone(screen._splash_timer)
                self.assertTrue(screen._dismissed)
                if hasattr(timer, "_task"):
                    self.assertIsNone(timer._task, "the timer is still running")

        asyncio.run(_run())

    def test_splash_paints_from_the_cache_and_any_key_skips_it(self):
        class SlowClient(_FakeClient):
            """A client that answers far too late to paint a screen."""

            def status(self):
                time.sleep(5.0)
                return super().status()

            def list_runners(self):
                time.sleep(5.0)
                return super().list_runners()

        async def _run():
            cache = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, cache, True)
            tasks, runners, projects = _sample_snapshot(2000.0)
            self.assertTrue(
                fleet_tui_cache.save_snapshot(cache, tasks, runners, projects, 1999.0)
            )
            app = self._app(splash=True, cache_dir=cache, client=SlowClient())
            async with app.run_test(size=(80, 24)) as pilot:
                # No network answer can have arrived yet: this is the cache.
                await pilot.pause(0.05)
                screen = app.screen
                self.assertIsInstance(screen, fleet_tui.MapScreen)
                self.assertTrue(screen.splash)
                self.assertEqual(screen.splash_seconds, 2.0)
                text = screen.map_text()
                for token in ("you", "queue", "vivobook", "mistral",
                              "any key: skip"):
                    self.assertIn(token, text)
                self.assertIn("\u2588", text)
                # Any key skips it at once.
                began = time.perf_counter()
                await pilot.press("x")
                self.assertTrue(
                    await _wait_until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.MapScreen),
                        timeout=2.0,
                    ),
                    "no key press skipped the splash",
                )
                self.assertLess(time.perf_counter() - began, 1.0)
                self.assertIs(app.screen, app._main_screen)
                # A click skips it too.
                await pilot.press("escape")   # close nothing: the map is gone
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_splash_click_skips_it(self):
        async def _run():
            app = self._app(splash=True)
            async with app.run_test(size=(80, 24)) as pilot:
                # The splash must really be up: a click cannot skip a screen
                # that never opened, so this fails rather than skips.
                opened = await _wait_until(
                    pilot,
                    lambda: isinstance(app.screen, fleet_tui.MapScreen),
                    timeout=1.0,
                )
                self.assertTrue(opened, "the splash never opened MapScreen")
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                self.assertTrue(app.screen.splash)
                await pilot.click()
                self.assertTrue(
                    await _wait_until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.MapScreen),
                        timeout=2.0,
                    ),
                    "a click did not skip the splash",
                )
                self.assertIs(app.screen, app._main_screen)

        asyncio.run(_run())

    def test_splash_auto_dismisses_within_its_budget(self):
        async def _run():
            app = self._app(splash=True, splash_seconds=0.5)
            async with app.run_test(size=(80, 24)) as pilot:
                # It is really open first -- the absence below would otherwise
                # pass even if the splash never opened at all.
                opened = await _wait_until(
                    pilot,
                    lambda: isinstance(app.screen, fleet_tui.MapScreen),
                    timeout=1.0,
                )
                self.assertTrue(opened, "the splash never opened MapScreen")
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                self.assertTrue(app.screen.splash)
                self.assertEqual(app.screen.splash_seconds, 0.5)
                # Its whole budget is armed (Textual timers never fire early),
                # so a slow start on a loaded machine cannot be mistaken for
                # the splash dismissing itself ahead of time.
                self.assertIsNotNone(app.screen._splash_timer)
                began = time.perf_counter()
                self.assertTrue(
                    await _wait_until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.MapScreen),
                        timeout=2.0,
                    ),
                    "the splash never auto-dismissed",
                )
                # It goes on its own and never hangs around: the wall clock
                # here only bounds the wait, the armed timer above is what says
                # it waited for its budget.
                self.assertLess(time.perf_counter() - began, 2.0)
                self.assertIs(app.screen, app._main_screen)
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_animation_ticks_never_overwrite_the_cpu_history(self):
        # The 8-sample sparkline must hold 8 distinct readings taken on data
        # refreshes, not 8 copies of the frame a tick happened to paint.
        def _state():
            return fleet_tui_map.build_map_state(
                [], [{"runner": "vivobook", "online": True}], now=2000.0
            )

        history = fleet_tui_map.SparkHistory(size=8)
        for value in (0.05, 0.2, 0.45, 0.7):
            history.push(value)
        histories = {"vivobook": history}
        screen = fleet_tui.MapScreen(
            state_provider=_state, histories=histories, interval=0.01
        )
        for _tick in range(20):
            screen._tick()
        # Nothing sampled the same reading 20 times, and the map still paints
        # the history it was handed.
        self.assertEqual(screen._history, histories)
        self.assertIs(screen._history["vivobook"], history)
        self.assertEqual(history.values, [0.05, 0.2, 0.45, 0.7])
        self.assertIn(history.bars(), screen.map_text())
        self.assertIsNotNone(screen._frame_obj)
        self.assertGreater(screen._frame, 0)

    def test_reopening_the_map_keeps_the_cpu_history(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.2)
                self.assertTrue(app._map_history, "no cpu sample was recorded")
                history = app._map_history
                sampled = {name: list(entry.values)
                           for name, entry in history.items()}
                self.assertTrue(any(sampled.values()), sampled)
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                self.assertIs(app.screen._history, history,
                              "the map made its own history instead of the app's")
                # Animation ticks while the map is open record nothing.
                before = {name: list(entry.values)
                          for name, entry in history.items()}
                await pilot.pause(1.0)
                self.assertEqual(
                    before,
                    {name: list(entry.values) for name, entry in history.items()},
                    "an animation tick recorded a cpu sample",
                )
                await pilot.press("escape")
                await pilot.pause(0.05)
                self.assertIs(app.screen, app._main_screen)
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                # Reopening reuses the same histories: no reset to one sample.
                self.assertIs(app.screen._history, history)
                self.assertEqual(
                    {name: list(entry.values) for name, entry in history.items()},
                    before,
                    "reopening the map reset the cpu history",
                )
                await pilot.press("escape")
                await pilot.pause(0.05)

        asyncio.run(_run())

    def test_the_map_swallows_the_dashboard_keys(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                project, state_filter = app._active_project, app._state_filter
                metrics = app._show_metrics
                await pilot.press("g")
                await pilot.pause(0.05)
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                for key in ("p", "f", "m", "?", "enter", "a"):
                    await pilot.press(key)
                    await pilot.pause(0.02)
                # The dashboard underneath is untouched: no project/filter
                # cycle, no metrics toggle, no help panel, no action armed.
                self.assertIsInstance(app.screen, fleet_tui.MapScreen)
                self.assertEqual(app._active_project, project)
                self.assertEqual(app._state_filter, state_filter)
                self.assertEqual(app._show_metrics, metrics)
                self.assertIsNone(app._pending_action)
                self.assertEqual(list(app.screen.query(fleet_tui.HelpPanel)), [])
                # And the map still closes on its own keys.
                await pilot.press("q")
                await pilot.pause(0.05)
                self.assertIs(app.screen, app._main_screen)
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_splash_seconds_is_capped_at_two_seconds(self):
        # A config that asks for a long splash still gets at most 2 s.
        self.assertEqual(self._app(splash=True, splash_seconds=30.0).splash_seconds, 2.0)
        self.assertEqual(self._app(splash=True, splash_seconds=0).splash_seconds, 2.0)
        self.assertEqual(self._app(splash=True, splash_seconds=0.4).splash_seconds, 0.4)
        self.assertEqual(fleet_tui.MapScreen(splash=True, splash_seconds=9.0).splash_seconds, 2.0)

    def test_footer_and_help_document_the_map_key(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # The footer carries it on a wide terminal (a narrow one drops
                # it first, like every other low-priority segment).
                self.assertIn("g: map", _plain(app.query_one("#footer")))
                # The help panel always documents it.
                await _press_help_key(pilot)
                help_text = _plain(app.query_one("#help-content"))
                self.assertIn("g      map", help_text)
                self.assertIn("you -> queue -> machines -> providers", help_text)
                await pilot.press("escape")
                await pilot.pause(0.05)

        asyncio.run(_run())

    def test_default_launch_has_no_splash_unless_asked(self):
        # A harness (and tui_latency.py) builds the app directly: no splash.
        self.assertFalse(self._app().splash)


class TestSplashDefault(unittest.TestCase):
    """``run_tui``'s splash default: on a terminal, off when asked to be off."""

    class _Tty:
        def isatty(self):
            return True

    class _Pipe:
        def isatty(self):
            return False

    def _default(self, env, stdout):
        with mock.patch.object(fleet_tui.sys, "stdout", stdout):
            with mock.patch.dict(os.environ, env):
                return fleet_tui._splash_default()

    def test_interactive_terminal_gets_the_splash(self):
        self.assertTrue(self._default({}, self._Tty()))
        self.assertTrue(self._default({"FLEET_TUI_NO_SPLASH": "0"}, self._Tty()))

    def test_no_splash_env_wins(self):
        for value in ("1", "true", "YES", "on"):
            self.assertFalse(
                self._default({"FLEET_TUI_NO_SPLASH": value}, self._Tty()),
                value,
            )

    def test_piped_output_never_gets_the_splash(self):
        self.assertFalse(self._default({}, self._Pipe()))


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiConfirmCard(unittest.TestCase):
    """The boss conversation's plain-words confirm card in the chat view.

    The card is the server's (``GET /v1/conversations/{id}`` publishes a
    pending ``confirm``), so it must survive leaving the screen and coming
    back, answer to a bare ``y``/``n`` while the input is empty, keep typing
    intact when the input is not, and fit an 80x24 terminal as well as a wide
    one.
    """

    SUMMARY = "Restart fleet-cockpit on vivobook"

    @staticmethod
    def _app(cockpit, ascii_only=False):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            ascii_only=ascii_only,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
        )

    def _conversation(self, cockpit, cid="c1", pinned=True):
        conv = _cockpit_conversation(cid, "alpha", "boss", 30.0)
        conv["pinned"] = pinned
        cockpit.add_conversation(conv, messages=[
            {"role": "you", "text": "restart the cockpit", "ts": 1999.0,
             "stopped": None, "usage": None},
            {"role": "assistant", "text": "shall I?", "ts": 1999.5,
             "stopped": None, "usage": None},
        ])
        return conv

    def _mount(self, app, conv):
        vibe_home = tempfile.mkdtemp(prefix="confirm-card-")
        self.addCleanup(shutil.rmtree, vibe_home, ignore_errors=True)
        screen = fleet_tui.ChatScreen(conversation=conv,
                                      usage={"total_tokens": 1000},
                                      context_window=100000,
                                      vibe_home=vibe_home)
        app.push_screen(screen)
        return screen

    @staticmethod
    def _card(app):
        try:
            return app.screen.query_one("#confirm-card")
        except Exception:
            return None

    def _card_text(self, app):
        card = self._card(app)
        if card is None:
            return ""
        return _screen_plain(app)

    def _resolves(self, cockpit):
        return cockpit.calls_of("resolve_confirm")

    async def _click_laid_out(self, pilot, app, selector):
        """Click a chat button only once it really has a box to click.

        A freshly mounted widget keeps an empty region until the next layout
        pass, and Pilot.click derives its coordinates from that region: the
        early click aims at the screen origin, lands on nothing and reports
        False, so the button's handler never runs.
        """
        def laid_out():
            try:
                widget = app.screen.query_one(selector)
            except Exception:
                return False
            return widget.region.width > 0 and widget.region.height > 0

        self.assertTrue(
            await _until(pilot, laid_out),
            "%s was never laid out to be clicked" % selector,
        )
        self.assertTrue(
            await pilot.click(selector),
            "the click on %s did not land on it" % selector,
        )

    def test_the_card_shows_plain_words_and_both_buttons_at_every_size(self):
        for size in ((80, 24), (100, 30), (140, 44)):
            with self.subTest(size=size):
                async def _run():
                    cockpit = _FakeCockpit(now=2000.0)
                    conv = self._conversation(cockpit)
                    card_doc = cockpit.add_confirm(conv["id"], self.SUMMARY)
                    app = self._app(cockpit)
                    async with app.run_test(size=size) as pilot:
                        await pilot.pause(0.1)
                        screen = self._mount(app, conv)
                        self.assertTrue(await _until(
                            pilot, lambda: app.screen is screen
                            and self._card(app) is not None))
                        await pilot.pause(0.1)
                        card = self._card(app)
                        # it lives in the chat view, under the transcript
                        self.assertEqual(card.parent.id, "chat-log")
                        text = self._card_text(app)
                        self.assertIn("Restart fleet-cockpit", text)
                        summary = _widget_plain(
                            card.query_one(".chat-confirm-summary"))
                        self.assertIn(self.SUMMARY, summary)
                        labels = [str(card.query_one("#confirm-approve").label),
                                  str(card.query_one("#confirm-cancel").label)]
                        self.assertIn("[y] Go ahead", labels[0])
                        self.assertIn("[n] Cancel", labels[1])
                        # the hint line names the keys too
                        self.assertIn("[y]", _widget_plain(
                            card.query_one(".chat-confirm-hint")))
                        self.assertEqual(screen._confirm_id, card_doc["id"])

                asyncio.run(_run())

    def test_the_status_line_names_what_is_being_confirmed(self):
        """"y to go ahead" alone never says what goes ahead.

        The card and the chat's own status line both carry the server's plain
        words, and the answer's line still names the action it was about.
        """
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                status = _widget_plain(screen.query_one("#chat-status"))
                self.assertIn(self.SUMMARY, status)
                self.assertIn("y to go ahead", status)
                self.assertIn("n to cancel", status)
                self.assertNotEqual(status.strip(),
                                    "confirm: y to go ahead, n to cancel")
                # the card's own summary line says the same thing
                self.assertIn(self.SUMMARY, _widget_plain(
                    self._card(app).query_one(".chat-confirm-summary")))
                # ... and so does the line the answer leaves behind
                app.set_focus(None)
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: self._card(app) is None))
                status = _widget_plain(screen.query_one("#chat-status"))
                self.assertIn("approved", status)
                self.assertIn(self.SUMMARY, status)

        asyncio.run(_run())

    def test_a_card_without_a_summary_still_says_what_is_asked(self):
        """The fallback is for a summary that is genuinely missing."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            cockpit.add_confirm(conv["id"], "")
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                card_line = _widget_plain(
                    self._card(app).query_one(".chat-confirm-summary"))
                self.assertIn("an admin action", card_line)
                status = _widget_plain(screen.query_one("#chat-status"))
                self.assertIn("an admin action", status)
                self.assertNotEqual(status.strip(),
                                    "confirm: y to go ahead, n to cancel")

        asyncio.run(_run())

    def test_y_approves_and_n_cancels(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            first = cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: bool(self._resolves(cockpit))))
                self.assertEqual(self._resolves(cockpit)[0][1],
                                 (conv["id"], first["id"], "approve"))
                self.assertTrue(await _until(pilot, lambda: self._card(app) is None))
                self.assertIn("approved",
                              _widget_plain(screen.query_one("#chat-status")))
                # a second card: n cancels
                second = cockpit.add_confirm(conv["id"], "Push agent-orchestrator "
                                                         "commits to main")
                await screen._load_transcript()
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                await pilot.press("n")
                self.assertTrue(await _until(
                    pilot, lambda: len(self._resolves(cockpit)) == 2))
                self.assertEqual(self._resolves(cockpit)[1][1],
                                 (conv["id"], second["id"], "cancel"))
                self.assertTrue(await _until(pilot, lambda: self._card(app) is None))

        asyncio.run(_run())

    def test_clicking_the_buttons_resolves_too(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            card = cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause(0.1)
                self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                await self._click_laid_out(pilot, app, "#confirm-approve")
                self.assertTrue(await _until(
                    pilot, lambda: bool(self._resolves(cockpit))))
                self.assertEqual(self._resolves(cockpit)[0][1],
                                 (conv["id"], card["id"], "approve"))
                # and the cancel button on a fresh card
                card2 = cockpit.add_confirm(conv["id"], self.SUMMARY)
                await app.screen._load_transcript()
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                await self._click_laid_out(pilot, app, "#confirm-cancel")
                self.assertTrue(await _until(
                    pilot, lambda: len(self._resolves(cockpit)) == 2))
                self.assertEqual(self._resolves(cockpit)[1][1],
                                 (conv["id"], card2["id"], "cancel"))

        asyncio.run(_run())

    def test_typing_is_never_broken_by_the_card(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                field = screen.query_one("#chat-input", fleet_tui.ChatTextArea)
                # typing a message that contains y and n must just type: once
                # the input has anything in it, the keys are plain characters
                await pilot.press("m")
                self.assertTrue(await _until(pilot, lambda: field.text == "m"))
                await pilot.press("y", "e", "s")
                self.assertTrue(await _until(
                    pilot, lambda: field.text == "myes"))
                self.assertEqual(self._resolves(cockpit), [])
                await pilot.press("n")
                self.assertTrue(await _until(pilot, lambda: field.text == "myesn"))
                self.assertEqual(self._resolves(cockpit), [])
                # cleared, the keys answer again
                field.text = ""
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: bool(self._resolves(cockpit))))
                self.assertEqual(self._resolves(cockpit)[0][1][2], "approve")

        asyncio.run(_run())

    def test_a_bare_y_answers_even_when_the_input_is_not_focused(self):
        """The card answers from anywhere: no need to find the input first."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            card = cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                app.set_focus(None)
                await pilot.pause(0.05)
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: bool(self._resolves(cockpit))))
                self.assertEqual(self._resolves(cockpit)[0][1],
                                 (conv["id"], card["id"], "approve"))
                self.assertTrue(await _until(pilot, lambda: self._card(app) is None))

        asyncio.run(_run())

    def test_a_double_press_answers_once_and_never_shows_a_409(self):
        class SlowResolve(_FakeCockpit):
            """A cockpit whose answer takes a while, as the server's can."""

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.entered = threading.Event()
                self.release = threading.Event()

            def resolve_confirm(self, conversation_id, confirm_id, decision):
                self.entered.set()
                self.release.wait(5.0)
                return super().resolve_confirm(conversation_id, confirm_id,
                                               decision)

        async def _run():
            cockpit = SlowResolve(now=2000.0)
            conv = self._conversation(cockpit)
            card = cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                app.set_focus(None)
                first = asyncio.create_task(
                    screen._resolve_confirm("approve"))
                self.assertTrue(await _until_sleep(cockpit.entered.is_set))
                # a second press while the first is still in flight: dropped
                self.assertTrue(screen._confirm_inflight)
                await screen._resolve_confirm("approve")
                cockpit.release.set()
                await asyncio.wait_for(first, timeout=5.0)
                self.assertTrue(await _until(pilot, lambda: self._card(app) is None))
                self.assertFalse(screen._confirm_inflight)
                status = _widget_plain(screen.query_one("#chat-status"))
                self.assertIn("approved", status)
                self.assertNotIn("already resolved", status)
                self.assertEqual(len(self._resolves(cockpit)), 1)
                self.assertEqual(self._resolves(cockpit)[0][1],
                                 (conv["id"], card["id"], "approve"))

        asyncio.run(_run())

    def test_a_replaced_card_never_raises_duplicate_ids(self):
        """The old card must be gone before its replacement mounts.

        ``remove()`` resolves on the message pump, so a card removed without
        awaiting it is still in the log when the next poll mounts its
        replacement under the same id: Textual raises ``DuplicateIds`` and the
        boss gets a crash instead of a card.
        """
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            first = cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(
                    pilot, lambda: screen._confirm_id == first["id"]))
                # taken down means gone: nothing left holding the id
                await screen._clear_confirm_card()
                self.assertEqual(len(app.screen.query("#confirm-card")), 0)
                self.assertIsNone(screen._confirm_id)
                # the server hands out a fresh id per read; applying them back
                # to back keeps exactly one card and never a DuplicateIds crash
                last = None
                for summary in ("Push agent-orchestrator to main",
                                "Restart the fleet queue",
                                "Pause runner-2 on oracle"):
                    last = cockpit.add_confirm(conv["id"], summary)
                    await screen._apply_confirm(cockpit.confirm_view(conv["id"]))
                    cards = app.screen.query("#confirm-card")
                    self.assertEqual(len(cards), 1, summary)
                    self.assertEqual(screen._confirm_id, last["id"])
                # once the pump settles, the one card left is the newest one
                await pilot.pause()
                cards = app.screen.query("#confirm-card")
                self.assertEqual(len(cards), 1)
                self.assertIn("Pause runner-2 on oracle", _widget_plain(
                    cards.first().query_one(".chat-confirm-summary")))
                # the card left behind is the newest one, and it still answers
                app.set_focus(None)
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: bool(self._resolves(cockpit))))
                self.assertEqual(self._resolves(cockpit)[0][1],
                                 (conv["id"], last["id"], "approve"))
                self.assertTrue(await _until(
                    pilot, lambda: self._card(app) is None))

        asyncio.run(_run())

    def test_the_thinking_line_keeps_counting_through_a_confirm(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            cockpit.turn_gate = threading.Event()
            cockpit.send_message(conv["id"], "restart the cockpit", async_=True)
            cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(
                    pilot, lambda: self._card(app) is not None
                    and "thinking... (step" in _screen_plain(app)))
                await pilot.press("y")
                self.assertTrue(await _until(
                    pilot, lambda: bool(self._resolves(cockpit))))
                self.assertTrue(await _until(pilot, lambda: self._card(app) is None))
                # the live line is still there, and still counting steps
                self.assertTrue(screen._sending)
                self.assertIn("thinking...", _screen_plain(app))
                self.assertTrue(await _until(
                    pilot, lambda: screen._thinking_text(screen._turn)
                    != "thinking..." and "step" in
                    screen._thinking_text(screen._turn)))
                self.assertIn("thinking... (step", _screen_plain(app))
                # when the turn lands, the reply replaces the live line
                cockpit.turn_gate.set()
                self.assertTrue(await _until_sleep(lambda: not screen._polling))
                self.assertTrue(await _until(
                    pilot, lambda: "shall I?" in _screen_plain(app)))

        asyncio.run(_run())

    def test_leaving_and_re_entering_still_shows_the_card(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                first = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                # leave the chat
                app.pop_screen()
                self.assertTrue(await _until(pilot, lambda: app.screen is not first))
                # come back
                second = self._mount(app, conv)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is second
                    and self._card(app) is not None))
                self.assertIn("Restart fleet-cockpit", self._card_text(app))

        asyncio.run(_run())

    def test_a_card_answered_elsewhere_clears_on_the_next_poll(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            card = cockpit.add_confirm(conv["id"], self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount(app, conv)
                self.assertTrue(await _until(pilot, lambda: self._card(app)))
                # another client (or the fleet-admin helper) answers it
                cockpit.resolve_confirm(conv["id"], card["id"], "approve")
                outside = len(self._resolves(cockpit))
                await screen._poll_once()
                self.assertTrue(await _until(pilot, lambda: self._card(app) is None))
                # the screen only read the server's answer, it never sent one
                self.assertEqual(len(self._resolves(cockpit)), outside)

        asyncio.run(_run())

    def test_a_coding_only_conversation_shows_no_card(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit, pinned=False)
            # the server would refuse to create one; make sure a stray card
            # for another conversation never leaks into this screen
            cockpit.add_confirm("someone-else", self.SUMMARY)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                self._mount(app, conv)
                await pilot.pause(0.3)
                self.assertIsNone(self._card(app))
                self.assertNotIn("Restart fleet-cockpit", _screen_plain(app))

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestSettingsScreen(unittest.TestCase):
    """``s``: the screen that picks provider, model and effort per role.

    Everything the screen offers comes from the catalog the cockpit answers
    with, so these tests hold the TUI to the server's own rules: a role is only
    offered models that declare it, an effort only the levels the model takes,
    and nothing is written before Enter.
    """

    @staticmethod
    def _app(cockpit=None, **kwargs):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
            **kwargs,
        )

    async def _open(self, pilot, app):
        await pilot.press("s")
        self.assertTrue(
            await _until(pilot, lambda: isinstance(app.screen, fleet_tui.SettingsScreen))
        )
        self.assertTrue(
            await _until(pilot, lambda: "boss" in app.screen.body_text())
        )
        return app.screen

    @staticmethod
    def _text(screen, selector):
        return _widget_plain(screen.query_one(selector))

    def test_s_opens_settings_with_the_three_roles_and_the_shipped_defaults(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                body = screen.body_text()
                for role in ("boss", "worker", "critic"):
                    self.assertIn(role, body)
                # the shipped defaults, as the catalog names them (the
                # provider is "antigravity", the name runners advertise)
                self.assertIn("antigravity", body)
                self.assertIn("Gemini Neon (High)", body)
                self.assertIn("deepseek-v4-1-flash-1017", body)
                self.assertIn("sonnet", body)
                self.assertIn("global (default)", self._text(screen, "#settings-scope"))
                self.assertEqual(screen.selection(), ("boss", "provider"))
                self.assertTrue(cockpit.calls_of("get_ai_settings"))

        asyncio.run(_run())

    def test_cycling_a_role_and_enter_saves_it_globally(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                # boss: antigravity -> vibe (the next provider serving the boss)
                await pilot.press("right")
                self.assertEqual(screen._draft["boss"]["provider"], "vibe")
                self.assertEqual(screen._draft["boss"]["model"],
                                 "deepseek-v4-1-flash-1017")
                # Tab moves to the model column: vibe's next boss model
                await pilot.press("tab")
                self.assertEqual(screen.selection(), ("boss", "model"))
                await pilot.press("right")
                self.assertEqual(screen._draft["boss"]["model"], "mistral-large-4-0")
                # Tab again: the effort column cycles the model's own levels
                await pilot.press("tab")
                self.assertEqual(screen.selection(), ("boss", "effort"))
                self.assertEqual(screen._draft["boss"]["effort"], "high")
                await pilot.press("right")
                self.assertEqual(screen._draft["boss"]["effort"], "xhigh")
                # nothing is written before Enter
                self.assertEqual(cockpit.calls_of("put_ai_settings"), [])
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in screen.status_text()),
                    screen.status_text(),
                )
                calls = cockpit.calls_of("put_ai_settings")
                self.assertEqual(len(calls), 1)
                roles, scope, project = calls[0][1]
                self.assertEqual((scope, project), ("global", None))
                self.assertEqual(roles["boss"],
                                 {"provider": "vibe", "model": "mistral-large-4-0",
                                  "effort": "xhigh"})
                self.assertEqual(cockpit.ai_defaults["boss"]["provider"], "vibe")
                self.assertIn("applies on next message/task", screen.status_text())

        asyncio.run(_run())

    def test_claude_is_selectable_as_the_boss_with_models_and_effort(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                # boss: antigravity -> vibe -> claude (the catalog's own order)
                await pilot.press("right")
                await pilot.press("right")
                self.assertEqual(screen._draft["boss"]["provider"], "claude")
                self.assertEqual(screen._draft["boss"]["model"], "sonnet")
                self.assertIn("claude", screen.body_text())
                # the model column offers all Claude models: sonnet, haiku, opus
                await pilot.press("tab")
                self.assertEqual(screen.selection(), ("boss", "model"))
                await pilot.press("right")
                self.assertEqual(screen._draft["boss"]["model"], "haiku")
                await pilot.press("right")
                self.assertEqual(screen._draft["boss"]["model"], "opus")
                # the effort column offers the levels the CLI really takes
                await pilot.press("tab")
                self.assertEqual(screen.selection(), ("boss", "effort"))
                # the effort the row already had is one Claude takes, so it
                # survives the provider change and cycles the CLI's own levels
                self.assertEqual(screen._draft["boss"]["effort"], "high")
                for expected in ("max", "low"):
                    await pilot.press("right")
                    self.assertEqual(screen._draft["boss"]["effort"], expected)
                await pilot.press("left")
                await pilot.press("left")  # back to high, the one to save
                # nothing is written before Enter
                self.assertEqual(cockpit.calls_of("put_ai_settings"), [])
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in screen.status_text()),
                    screen.status_text(),
                )
                roles, scope, project = cockpit.calls_of("put_ai_settings")[0][1]
                self.assertEqual((scope, project), ("global", None))
                self.assertEqual(roles["boss"],
                                 {"provider": "claude", "model": "opus",
                                  "effort": "high"})
                self.assertEqual(cockpit.ai_defaults["boss"]["provider"], "claude")

        asyncio.run(_run())

    def test_a_project_puts_its_boss_on_claude_while_the_admin_boss_stays_on_neon(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0, projects=[
                {"name": "sandbox", "repo": "sandbox", "url": None, "kind": "git",
                 "ready": True, "conversations": 0},
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                await pilot.press("t")  # global -> sandbox (the only project)
                self.assertEqual(screen._scope, "sandbox")
                self.assertIn("sandbox (project)",
                              self._text(screen, "#settings-scope"))
                await pilot.press("right")
                await pilot.press("right")  # boss -> claude
                self.assertEqual(screen._draft["boss"]["provider"], "claude")
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in screen.status_text()),
                    screen.status_text(),
                )
                roles, scope, project = cockpit.calls_of("put_ai_settings")[-1][1]
                self.assertEqual((scope, project), ("project", "sandbox"))
                self.assertEqual(roles, {"boss": {"provider": "claude",
                                                 "model": "sonnet",
                                                 "effort": "high"}})
                self.assertEqual(cockpit.ai_projects["sandbox"]["boss"]["provider"],
                                 "claude")
                # the global boss -- the admin conversation's own role -- is Neon
                self.assertEqual(cockpit.ai_defaults["boss"]["provider"],
                                 "antigravity")
                self.assertEqual(
                    cockpit.ai_settings_view()["effective"]["global"]["boss"]["provider"],
                    "antigravity")
                self.assertEqual(
                    cockpit.ai_settings_view()["effective"]["sandbox"]["boss"]["provider"],
                    "claude")

        asyncio.run(_run())

    def test_every_provider_is_offered_for_worker_and_unavailable_warns_before_save(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            orig_get = cockpit.get_ai_settings

            def get_with_avail():
                doc = orig_get()
                doc["availability"] = {
                    "boss": {"antigravity": {"available": True}, "vibe": {"available": True}, "claude": {"available": True}},
                    "worker": {
                        "antigravity": {"available": True, "runners": ["worker1"]},
                        "vibe": {"available": True, "runners": ["worker1"]},
                        "claude": {"available": False, "runners": [], "reason": "no online runner has claude ready"},
                    },
                    "critic": {"antigravity": {"available": True}, "vibe": {"available": True}, "claude": {"available": True}},
                }
                return doc

            cockpit.get_ai_settings = get_with_avail
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                await pilot.press("down")  # worker row
                self.assertEqual(screen.selection(), ("worker", "provider"))
                providers = fleet_ai_config.providers_for(cockpit.ai_catalog, "worker")
                self.assertEqual(providers, ["antigravity", "vibe", "claude"])
                # Cycle from vibe -> claude: warning appears BEFORE pressing Enter.
                await pilot.press("right")
                self.assertEqual(screen._draft["worker"]["provider"], "claude")
                self.assertIn("not available for worker", screen.status_text())
                # Pressing Enter refuses to save an unavailable AI.
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertEqual(cockpit.calls_of("put_ai_settings"), [])
                self.assertIn("not available for worker", screen.status_text())

        asyncio.run(_run())

    def test_a_project_scope_edits_its_overrides_and_resets_to_global(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                await pilot.press("t")  # global -> the first project
                self.assertEqual(screen._scope, "alpha")
                self.assertIn("alpha (project)", self._text(screen, "#settings-scope"))
                await pilot.press("down")
                await pilot.press("down")  # critic row
                self.assertEqual(screen.selection()[0], "critic")
                await pilot.press("left")  # claude -> vibe (back one provider)
                self.assertEqual(screen._draft["critic"]["provider"], "vibe")
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in screen.status_text()),
                    screen.status_text(),
                )
                roles, scope, project = cockpit.calls_of("put_ai_settings")[-1][1]
                self.assertEqual((scope, project), ("project", "alpha"))
                self.assertEqual(cockpit.ai_projects["alpha"]["critic"]["provider"], "vibe")
                # the global defaults were not touched by a project save
                self.assertEqual(cockpit.ai_defaults["critic"]["provider"], "claude")
                # R drops the project's overrides: back to the global defaults
                await pilot.press("R")
                self.assertTrue(
                    await _until(pilot, lambda: "reset" in screen.status_text()),
                    screen.status_text(),
                )
                self.assertEqual(cockpit.ai_projects, {})
                self.assertEqual(screen._draft["critic"]["provider"], "claude")

        asyncio.run(_run())

    def test_a_project_save_posts_only_the_roles_edited_there(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                await pilot.press("t")  # global -> the first project
                self.assertEqual(screen._scope, "alpha")
                await pilot.press("down")
                await pilot.press("down")  # critic row
                await pilot.press("left")  # claude -> vibe (back one provider)
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in screen.status_text()),
                    screen.status_text(),
                )
                roles, scope, project = cockpit.calls_of("put_ai_settings")[-1][1]
                self.assertEqual((scope, project), ("project", "alpha"))
                # only the edited row travels: boss and worker keep following
                # the global defaults instead of being frozen into overrides
                self.assertEqual(sorted(roles), ["critic"])
                self.assertEqual(cockpit.ai_projects["alpha"]["critic"]["provider"],
                                 "vibe")
                self.assertEqual(sorted(cockpit.ai_projects["alpha"]), ["critic"])
                # and a project visit with no edit writes nothing at all
                await pilot.press("enter")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "nothing edited" in screen.status_text(),
                    ),
                    screen.status_text(),
                )
                self.assertEqual(len(cockpit.calls_of("put_ai_settings")), 1)

        asyncio.run(_run())

    def test_a_project_row_put_back_on_the_global_value_drops_its_override(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            # alpha already carries the critic override the globals name
            cockpit.ai_projects["alpha"] = {
                "critic": dict(cockpit.ai_defaults["critic"])}
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                await pilot.press("t")
                self.assertEqual(screen._scope, "alpha")
                await pilot.press("down")
                await pilot.press("down")  # critic row
                await pilot.press("left")  # claude -> vibe
                await pilot.press("right")  # and back onto the default provider
                await pilot.press("tab")
                await pilot.press("tab")  # effort column
                effort = cockpit.ai_defaults["critic"]["effort"]
                for _ in range(5):
                    if screen._draft["critic"]["effort"] == effort:
                        break
                    await pilot.press("right")
                self.assertEqual(screen._draft["critic"],
                                 cockpit.ai_defaults["critic"])
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in screen.status_text()),
                    screen.status_text(),
                )
                # the override is dropped rather than pinned as a copy of the
                # value it already resolves to
                roles = cockpit.calls_of("put_ai_settings")[-1][1][0]
                self.assertEqual(roles, {"critic": None})
                self.assertEqual(cockpit.ai_projects, {})

        asyncio.run(_run())

    def test_every_painted_line_fits_the_inner_width_and_the_head_lines_up(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                # one letter per cell, so where a value starts is where its
                # column starts whatever the widths come out as
                screen._draft = {role: {"provider": "Q", "model": "W",
                                        "effort": "E"}
                                 for role in fleet_tui.SETTINGS_ROLES}
                screen._repaint()
                head = self._text(screen, "#settings-head")
                body = screen.body_text().splitlines()
                self.assertEqual(len(body), 3)
                # 80 cells wide, and #settings-root pads one cell each side
                inner = 78
                lines = [self._text(screen, "#settings-scope"), head] + body
                lines += [self._text(screen, "#settings-hint"),
                          self._text(screen, "#settings-status")]
                for line in lines:
                    self.assertLessEqual(len(line), inner, line)
                for line in body:
                    self.assertEqual(len(line), inner, line)
                self.assertLessEqual(len(head), inner, head)
                # the head carries the same marker offset and the same single
                # space after every cell, so every label sits over its column
                self.assertEqual(head.index("role"), 2)
                for label, cell in (("provider", "Q"), ("model", "W"),
                                    ("effort", "E")):
                    start = head.index(label)
                    for line in body:
                        self.assertEqual(line.index(cell), start, (label, line))

        asyncio.run(_run())

    def test_the_hint_keeps_tab_and_esc_on_both_scopes_at_80x24(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                hint = self._text(screen, "#settings-hint")
                self.assertIn("tab", hint)
                self.assertIn("esc: close", hint)
                self.assertNotIn("\u2026", hint)
                await pilot.press("t")
                self.assertEqual(screen._scope, "alpha")
                hint = self._text(screen, "#settings-hint")
                self.assertIn("tab", hint)
                self.assertIn("esc: close", hint)
                self.assertNotIn("\u2026", hint)
                self.assertLessEqual(len(hint), 78, hint)

        asyncio.run(_run())

    def test_esc_during_a_save_closes_cleanly_and_paints_nothing_after(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            gate = threading.Event()
            cockpit.save_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                await pilot.press("enter")  # the PUT is in flight, held by the gate
                self.assertTrue(
                    await _until_sleep(lambda: "saving" in screen.status_text())
                )
                await pilot.press("escape")
                self.assertTrue(await _until(pilot, lambda: app.screen is not screen))
                self.assertTrue(screen._gone)
                gate.set()
                # the answer lands on a screen that is gone: no widget touched,
                # no exception raised, and the screen stays closed
                await pilot.pause(0.3)
                self.assertIsNot(app.screen, screen)
                self.assertEqual(len(cockpit.calls_of("put_ai_settings")), 1)

        asyncio.run(_run())

    def test_the_chat_header_follows_the_active_boss_model_and_a_fallback(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(_cockpit_conversation(
                "c-boss", "alpha", "boss", 60.0, model="mistral-large-4",
                ai={"provider": "antigravity",
                    "model": "Gemini Neon (High)", "effort": "high"}))
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.ConversationsScreen),
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1,
                    )
                )
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
                )
                self.assertTrue(
                    await _until(pilot, lambda: "Gemini" in self._text(
                        app.screen, "#chat-model"))
                )
                # a Mistral fallback on the server's side moves the header too
                conversation = dict(cockpit.conversations["c-boss"])
                conversation["ai"] = {"provider": "vibe",
                                      "model": "mistral-large-4-0", "effort": "high"}
                cockpit.conversations["c-boss"] = conversation
                await app.screen._load_transcript()
                await pilot.pause(0.1)
                header = self._text(app.screen, "#chat-model")
                self.assertIn("mistral-large-4-0", header)
                self.assertNotIn("Gemini", header)

        asyncio.run(_run())

    def test_it_reads_at_80x24_and_s_never_fires_behind_the_chat(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            cockpit.add_conversation(_cockpit_conversation("c1", "alpha", "chat", 60.0))
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                painted = _screen_plain(app)
                self.assertIn("scope: global (default)", painted)
                self.assertIn("enter: save", painted)
                self.assertIn("esc: close", painted)
                for role in ("boss", "worker", "critic"):
                    self.assertIn(role, painted)
                body = screen.body_text()
                self.assertIn("Gemini Neon (High)", body)
                self.assertIn("sonnet", body)
                for line in body.splitlines():
                    self.assertLessEqual(len(line), 80, line)
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.SettingsScreen),
                    )
                )
                # inside the chat the key is just a letter: no settings screen
                await pilot.press("v")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: isinstance(app.screen, fleet_tui.ConversationsScreen),
                    )
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1,
                    )
                )
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
                )
                await pilot.press("s")
                await pilot.pause(0.2)
                self.assertIsInstance(app.screen, fleet_tui.ChatScreen)

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiStaticClicks(unittest.TestCase):
    """A click on a label, a notice or a hint must never kill the dashboard.

    Under Textual 8.2.8 a mouse-down on a selectable ``Static`` starts a text
    selection, and ``Screen._forward_event`` then follows it into a widget
    whose region it cannot resolve: the click dies with ``AttributeError:
    'NoneType' object has no attribute 'region'`` instead of doing nothing.
    Every ``Static`` in this TUI paints a label, a banner, a hint or a click
    target -- never text the boss selects -- so ``NoSelectStatic`` keeps that
    path off. And if Textual fails anyway, ``FleetTuiApp.on_event`` logs the
    failure instead of taking the app down with it.
    """

    SUMMARY = "Restart fleet-cockpit on vivobook"

    @staticmethod
    def _app(cockpit=None):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            ascii_only=False,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
        )

    async def _open_conversations(self, pilot, app):
        await pilot.press("v")
        self.assertTrue(await _until(
            pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)))
        await pilot.pause(0.05)
        return app.screen

    def _mount_chat(self, app, cockpit, cid="c1"):
        conversation = _cockpit_conversation(cid, "alpha", "boss", 30.0)
        conversation["pinned"] = True
        cockpit.add_conversation(conversation, messages=[
            {"role": "you", "text": "restart the cockpit", "ts": 1999.0,
             "stopped": None, "usage": None},
            {"role": "assistant", "text": "shall I?", "ts": 1999.5,
             "stopped": None, "usage": None},
        ])
        vibe_home = tempfile.mkdtemp(prefix="static-click-")
        self.addCleanup(shutil.rmtree, vibe_home, ignore_errors=True)
        screen = fleet_tui.ChatScreen(conversation=conversation,
                                      usage={"total_tokens": 1000},
                                      context_window=100000,
                                      vibe_home=vibe_home)
        app.push_screen(screen)
        return screen

    @staticmethod
    def _card(screen):
        """The pending confirm card on this screen, or ``None``."""
        try:
            return screen.query_one("#confirm-card")
        except Exception:
            return None

    def test_no_notice_label_or_hint_is_selectable(self):
        """Every Static of this TUI is a label: none of them starts a select."""
        for cls in (fleet_tui.NoSelectStatic,
                    fleet_tui.NewProjectRow,
                    fleet_tui.ProjectRow,
                    fleet_tui.FilterTab,
                    fleet_tui.TaskChip,
                    fleet_tui.FooterBar,
                    fleet_tui.GraphCanvas,
                    fleet_tui.ConversationRow,
                    fleet_tui.AgentLine):
            self.assertFalse(cls.ALLOW_SELECT, cls.__name__)

    def test_clicking_the_conversations_notice_does_not_crash(self):
        async def _run():
            # no conversations at all: the list *is* the empty-state notice
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_conversations(pilot, app)
                self.assertTrue(await _until(
                    pilot, lambda: bool(screen.query("#conv-notice"))))
                notice = screen.query_one("#conv-notice")
                self.assertFalse(notice.allow_select)
                self.assertIn("no conversations", _widget_plain(notice))
                self.assertTrue(
                    await pilot.click("#conv-notice"),
                    "the click on the notice did not land on it")
                await pilot.pause(0.05)
                self.assertTrue(app.is_running)
                self.assertIs(app.screen, screen)
                self.assertFalse(getattr(screen, "_selecting", False))
                # the labels beside it are click targets too, not selections
                self.assertTrue(await pilot.click("#conv-title"))
                self.assertTrue(await pilot.click("#conv-keys"))
                await pilot.pause(0.05)
                self.assertTrue(app.is_running)
                # a repaint (r) and another click: still alive and unchanged
                await pilot.press("r")
                self.assertTrue(await _until(
                    pilot, lambda: bool(screen.query("#conv-notice"))))
                self.assertTrue(await pilot.click("#conv-notice"))
                await pilot.pause(0.05)
                self.assertTrue(app.is_running)
                # and it still answers keys: esc really leaves the list
                await pilot.press("escape")
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is not screen))

        asyncio.run(_run())

    def test_clicking_the_chat_status_and_confirm_hint_does_not_crash(self):
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause(0.1)
                screen = self._mount_chat(app, cockpit)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                cockpit.add_confirm("c1", self.SUMMARY)
                await screen._load_transcript()
                self.assertTrue(await _until(
                    pilot, lambda: bool(screen.query("#confirm-card"))))
                await pilot.pause(0.1)
                # (the agents box stays hidden while nothing runs, so its
                # heading is not on screen to be clicked)
                for selector in ("#chat-title", "#chat-model", "#chat-badge",
                                 "#chat-keys", "#chat-usage",
                                 ".chat-confirm-summary", ".chat-confirm-hint",
                                 "#chat-status"):
                    self.assertTrue(
                        await pilot.click(selector),
                        "the click on %s did not land on it" % selector)
                    await pilot.pause(0.02)
                    self.assertTrue(app.is_running, selector)
                self.assertIs(app.screen, screen)
                self.assertFalse(getattr(screen, "_selecting", False))
                # the pending card is untouched by all those clicks
                self.assertIsNotNone(self._card(screen))
                self.assertEqual(cockpit.calls_of("resolve_confirm"), [])

        asyncio.run(_run())

    def test_a_mouse_error_in_event_forwarding_is_logged_not_fatal(self):
        """Textual's own forwarding may raise: log it, never crash the TUI."""
        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            app = self._app(cockpit)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open_conversations(pilot, app)
                original = fleet_tui.App.on_event
                boom = [True]

                async def failing_on_event(app_self, event):
                    if boom[0] and isinstance(event, events.MouseEvent):
                        boom[0] = False
                        raise AttributeError(
                            "'NoneType' object has no attribute 'region'")
                    return await original(app_self, event)

                event = events.MouseDown(screen, 1, 1, 0, 0, 1,
                                         False, False, False,
                                         screen_x=1, screen_y=1)
                with mock.patch.object(fleet_tui.App, "on_event",
                                       failing_on_event):
                    with self.assertLogs("fleet_tui", level="ERROR") as caplog:
                        await app.on_event(event)
                self.assertTrue(
                    any("region" in line for line in caplog.output),
                    caplog.output)
                # recorded, and the app is exactly where it was
                self.assertEqual(app._mouse_errors[-1][0], "MouseDown")
                self.assertTrue(app.is_running)
                self.assertIs(app.screen, screen)
                # still responsive: a key still reaches the screen
                await pilot.press("r")
                await pilot.pause(0.1)
                self.assertTrue(await _until(
                    pilot, lambda: bool(screen.query("#conv-notice"))))
                await pilot.press("escape")
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is not screen))
                # a non-mouse failure is not swallowed: it still fails loudly
                async def failing_key(app_self, event):
                    raise RuntimeError("key dispatch broke")

                with mock.patch.object(fleet_tui.App, "on_event", failing_key):
                    with self.assertRaises(RuntimeError):
                        await app.on_event(events.Key("x", "x"))

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestChatInputBox(unittest.TestCase):
    """The chat input box: growth, wrapping, scrolling, counter, keys, drafts."""

    #: A paste of 50 real lines, short enough to never wrap at 80 columns.
    PASTE_50 = "\n".join("line %d" % number for number in range(1, 51))

    @staticmethod
    def _app(cockpit):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: 2000.0,
            cockpit_client=cockpit,
        )

    def _conversation(self, cockpit, cid="c1", title="chat one"):
        conv = _cockpit_conversation(cid, "alpha", title, 30.0)
        cockpit.add_conversation(conv, messages=[
            {"role": "you", "text": "restart the cockpit", "ts": 1999.0,
             "stopped": None, "usage": None},
            {"role": "assistant", "text": "shall I?", "ts": 1999.5,
             "stopped": None, "usage": None},
        ])
        return conv

    async def _open(self, pilot, app, conv):
        """Open one chat through the app, exactly as the list does."""
        app.open_chat(conv)
        self.assertTrue(
            await _until(pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))
        )
        await pilot.pause(0.05)
        return app.screen

    @staticmethod
    def _wheel(widget, down=True):
        event = events.MouseScrollDown if down else events.MouseScrollUp
        return event(widget, 5, 1, 0, 0, 1, False, False, False, False)

    def test_a_fifty_line_paste_in_a_small_terminal_never_sends(self):
        """80x24: the paste stays in the box, grows to ~40%, scrolls, shrinks."""

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                inp = screen.query_one("#chat-input", fleet_tui.ChatTextArea)
                # nothing typed yet: one row, no counter
                self.assertEqual(inp.height_lines, 1)
                self.assertEqual(inp.size.height, 1)
                self.assertEqual(inp.line_counter_text(), "")
                app.post_message(events.Paste(self.PASTE_50))
                # Wait for the paste, the grown layout, and the deferred
                # scroll-to-cursor to finish before calling scroll_home, so a
                # late post-paste scroll cannot undo scroll_home.
                self.assertTrue(await _until(
                    pilot,
                    lambda: (
                        inp.text == self.PASTE_50
                        and inp.height_lines == 9
                        and inp.size.height == 9
                        and inp.max_scroll_y > 0
                        and inp.scroll_y == inp.max_scroll_y
                    ),
                ))
                await pilot.pause()
                # every pasted line is text: not one of them sent anything
                self.assertEqual(cockpit.calls_of("send_message"), [])
                self.assertIs(app.screen, screen)
                # ~40% of 24 rows, with all 50 lines still in the box
                self.assertEqual(inp.max_height_lines(), 9)
                self.assertEqual(inp.height_lines, 9)
                self.assertEqual(inp.size.height, 9)
                self.assertEqual(inp.visual_line_count(), 50)
                # the corner counter says the whole paste is present
                self.assertEqual(inp.line_counter_text(), "50 lines")
                self.assertIn("50 lines", inp.render_line(0).text)
                # the transcript kept its room: the box never ate the log
                self.assertGreater(screen.query_one("#chat-log").size.height, 9)
                # the wheel scrolls inside the box, never the transcript
                logged = screen.query_one("#chat-log").scroll_y
                inp.scroll_home(animate=False)
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y == 0))
                inp.post_message(self._wheel(inp))
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y > 0))
                self.assertEqual(inp.scroll_y, float(inp.WHEEL_LINES))
                inp.post_message(self._wheel(inp, down=False))
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y == 0))
                # arrows move the cursor, and the view follows it down
                inp.move_cursor((0, 0))
                self.assertTrue(await _until(
                    pilot,
                    lambda: inp.cursor_location == (0, 0) and inp.scroll_y == 0,
                ))
                for _ in range(9):
                    await pilot.press("down")
                self.assertTrue(
                    await _until(pilot, lambda: inp.cursor_location[0] == 9))
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y > 0))
                self.assertEqual(screen.query_one("#chat-log").scroll_y, logged)
                # Enter sends what the box holds, and it drops back to one line
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.calls_of("send_message")))
                )
                self.assertEqual(cockpit.calls_of("send_message")[0][1],
                                 ("c1", self.PASTE_50, True))
                self.assertTrue(await _until(pilot, lambda: inp.text == ""))
                self.assertTrue(await _until(pilot, lambda: inp.height_lines == 1))
                self.assertEqual(inp.size.height, 1)
                self.assertEqual(inp.line_counter_text(), "")
                screen._stop_polling()

        asyncio.run(_run())

    def test_a_fifty_line_paste_in_a_big_terminal_wraps_and_scrolls(self):
        """160x60: the same paste grows to ~40% and long lines wrap instead."""

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            app = self._app(cockpit)
            async with app.run_test(size=(160, 60)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                inp = screen.query_one("#chat-input", fleet_tui.ChatTextArea)
                app.post_message(events.Paste(self.PASTE_50))
                self.assertTrue(await _until(
                    pilot,
                    lambda: (
                        inp.text == self.PASTE_50
                        and inp.height_lines == 24
                        and inp.size.height == 24
                        and inp.max_scroll_y > 0
                        and inp.scroll_y == inp.max_scroll_y
                    ),
                ))
                await pilot.pause()
                self.assertEqual(cockpit.calls_of("send_message"), [])
                # 40% of 60 rows is 24, so the whole paste is visible at once
                self.assertEqual(inp.max_height_lines(), 24)
                self.assertEqual(inp.height_lines, 24)
                self.assertEqual(inp.size.height, 24)
                self.assertEqual(inp.line_counter_text(), "50 lines")
                self.assertIn("50 lines", inp.render_line(0).text)
                # the wheel scrolls inside it, and the cursor stays visible
                inp.scroll_home(animate=False)
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y == 0))
                inp.post_message(self._wheel(inp))
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y > 0))
                self.assertEqual(inp.scroll_y, float(inp.WHEEL_LINES))
                inp.post_message(self._wheel(inp, down=False))
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y == 0))
                inp.move_cursor((0, 0))
                self.assertTrue(await _until(
                    pilot,
                    lambda: inp.cursor_location == (0, 0) and inp.scroll_y == 0,
                ))
                for _ in range(24):
                    await pilot.press("down")
                self.assertTrue(
                    await _until(pilot, lambda: inp.cursor_location[0] == 24))
                self.assertTrue(await _until(pilot, lambda: inp.scroll_y > 0))
                # a long single line wraps instead of clipping off the side
                inp.text = "y" * 700
                self.assertTrue(
                    await _until(pilot, lambda: inp.visual_line_count() > 1))
                self.assertTrue(inp.soft_wrap)
                self.assertEqual(inp.max_scroll_x, 0)
                self.assertEqual(inp.line_counter_text(),
                                 "%d lines" % inp.visual_line_count())
                self.assertGreaterEqual(inp.visual_line_count(), 4)
                # and Enter sends it, shrinking the box back to one line
                inp.text = self.PASTE_50
                self.assertTrue(await _until(pilot, lambda: inp.height_lines == 24))
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.calls_of("send_message")))
                )
                self.assertEqual(cockpit.calls_of("send_message")[0][1],
                                 ("c1", self.PASTE_50, True))
                self.assertTrue(await _until(pilot, lambda: inp.height_lines == 1))
                self.assertEqual(inp.size.height, 1)
                self.assertEqual(inp.line_counter_text(), "")
                screen._stop_polling()

        asyncio.run(_run())

    def test_enter_sends_while_every_newline_key_only_breaks_the_line(self):
        """Ctrl+J (the macOS-reliable key), Shift+Enter and Option+Enter."""

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                inp = screen.query_one("#chat-input", fleet_tui.ChatTextArea)
                # the placeholder advertises the shortcut that works on macOS
                placeholder = str(inp.placeholder)
                self.assertIn("enter to send", placeholder)
                self.assertIn("ctrl+j", placeholder)
                await pilot.press("a")
                await pilot.press("ctrl+j")
                await pilot.press("b")
                self.assertTrue(await _until(pilot, lambda: inp.text == "a\nb"))
                self.assertEqual(cockpit.calls_of("send_message"), [])
                # where the terminal reports them, these break the line too
                await pilot.press("shift+enter")
                await pilot.press("alt+enter")
                self.assertTrue(await _until(pilot, lambda: inp.text == "a\nb\n\n"))
                self.assertEqual(cockpit.calls_of("send_message"), [])
                self.assertIs(app.screen, screen)
                # four lines means four rows and a counter, still unsent
                self.assertTrue(await _until(pilot, lambda: inp.height_lines == 4))
                self.assertEqual(inp.line_counter_text(), "4 lines")
                # Enter is the send key, and only Enter
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.calls_of("send_message")))
                )
                self.assertEqual(cockpit.calls_of("send_message")[0][1],
                                 ("c1", "a\nb", True))
                self.assertTrue(await _until(pilot, lambda: inp.text == ""))
                screen._stop_polling()

        asyncio.run(_run())

    def test_esc_and_switching_chats_keep_a_draft_each(self):
        """Esc and another chat preserve each draft; sending clears that one."""

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            first = self._conversation(cockpit, "c1", "chat one")
            second = self._conversation(cockpit, "c2", "chat two")
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, first)
                inp = screen.query_one("#chat-input", fleet_tui.ChatTextArea)
                app.post_message(events.Paste(self.PASTE_50))
                self.assertTrue(await _until(pilot, lambda: inp.text == self.PASTE_50))
                # Esc is not a discard: the paste is this chat's draft now
                await pilot.press("escape")
                self.assertTrue(await _until(pilot, lambda: app.screen is app._main_screen))
                self.assertEqual(app._chat_drafts.get("c1"), self.PASTE_50)
                # another chat starts from nothing of its own
                other = await self._open(pilot, app, second)
                other_inp = other.query_one("#chat-input", fleet_tui.ChatTextArea)
                self.assertEqual(other_inp.text, "")
                self.assertEqual(other_inp.height_lines, 1)
                await pilot.press("d", "r", "a", "f", "t")
                self.assertTrue(await _until(pilot, lambda: other_inp.text == "draft"))
                await pilot.press("escape")
                self.assertTrue(await _until(pilot, lambda: app.screen is app._main_screen))
                # two drafts, each under its own chat
                self.assertEqual(app._chat_drafts.get("c1"), self.PASTE_50)
                self.assertEqual(app._chat_drafts.get("c2"), "draft")
                # coming back restores the paste, its height and its counter
                again = await self._open(pilot, app, first)
                again_inp = again.query_one("#chat-input", fleet_tui.ChatTextArea)
                self.assertEqual(again_inp.text, self.PASTE_50)
                self.assertTrue(
                    await _until(pilot, lambda: again_inp.height_lines == 9))
                self.assertEqual(again_inp.line_counter_text(), "50 lines")
                self.assertIn("50 lines", again_inp.render_line(0).text)
                # sending clears this chat's draft, and only this one's
                await pilot.press("enter")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.calls_of("send_message")))
                )
                self.assertEqual(cockpit.calls_of("send_message")[0][1],
                                 ("c1", self.PASTE_50, True))
                self.assertTrue(await _until(pilot, lambda: "c1" not in app._chat_drafts))
                self.assertEqual(app._chat_drafts.get("c2"), "draft")
                again._stop_polling()
                await pilot.press("escape")
                self.assertTrue(await _until(pilot, lambda: app.screen is app._main_screen))
                # reopening the sent chat finds an empty box again
                sent = await self._open(pilot, app, first)
                sent_inp = sent.query_one("#chat-input", fleet_tui.ChatTextArea)
                self.assertEqual(sent_inp.text, "")
                self.assertEqual(sent_inp.height_lines, 1)
                sent._stop_polling()

        asyncio.run(_run())

    def test_a_paste_normalizes_every_line_break_it_carries(self):
        """``\\r`` and ``\\r\\n`` pastes become real lines, never an Enter."""

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            conv = self._conversation(cockpit)
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                inp = screen.query_one("#chat-input", fleet_tui.ChatTextArea)
                app.post_message(events.Paste("one\r\ntwo\rthree\nfour"))
                self.assertTrue(await _until(pilot, lambda: inp.text == "one\ntwo\nthree\nfour"))
                self.assertEqual(cockpit.calls_of("send_message"), [])
                self.assertEqual(inp.line_counter_text(), "4 lines")
                # bracketed paste is asked for on mount, and asked for again by
                # the widget even where the framework already turned it on
                self.assertTrue(inp.bracketed_paste_ready)
                screen._stop_polling()

        asyncio.run(_run())

    def test_bracketed_paste_is_asked_of_the_driver(self):
        """The mode is requested through the driver hook, or written directly."""
        class RecordingDriver:
            def __init__(self):
                self.enabled = 0
                self.written = []

            def _enable_bracketed_paste(self):
                self.enabled += 1

            def write(self, data):
                self.written.append(data)

        class WritingDriver:
            def __init__(self):
                self.written = []

            def write(self, data):
                self.written.append(data)

        class FakeApp:
            def __init__(self, driver):
                self._driver = driver

        hook_driver = RecordingDriver()
        self.assertTrue(fleet_tui.enable_bracketed_paste(FakeApp(hook_driver)))
        self.assertEqual(hook_driver.enabled, 1)
        self.assertEqual(hook_driver.written, [])
        write_driver = WritingDriver()
        self.assertTrue(fleet_tui.enable_bracketed_paste(FakeApp(write_driver)))
        self.assertEqual(write_driver.written, ["\x1b[?2004h"])
        self.assertFalse(fleet_tui.enable_bracketed_paste(FakeApp(object())))

    def test_a_paste_of_broken_line_endings_normalizes(self):
        self.assertEqual(fleet_tui.normalize_paste("a\r\nb\rc\nd"), "a\nb\nc\nd")
        self.assertEqual(fleet_tui.normalize_paste(None), "")
        self.assertEqual(fleet_tui.normalize_paste("plain"), "plain")

    def test_the_box_counts_wrapped_lines_and_caps_its_height(self):
        """The metrics alone: no app, so a stub textual simply skips the pilot."""
        area = fleet_tui.ChatTextArea("one line")
        self.assertEqual(area.line_counter_text(), "")
        self.assertEqual(area.height_lines, 1)
        area.text = "a\nb\nc"
        self.assertEqual(area.line_counter_text(), "3 lines")
        # ~40% of the screen, but never taller than the screen allows
        self.assertEqual(area.max_height_lines(), 9)
        self.assertGreaterEqual(fleet_tui.ChatTextArea.MIN_LINES, 2)
        self.assertGreaterEqual(fleet_tui.ChatTextArea.MIN_HISTORY_LINES, 2)
        self.assertLessEqual(fleet_tui.ChatTextArea.MAX_SCREEN_SHARE, 0.5)


class TestReadableMachineNames(unittest.TestCase):
    """``openclaw-server`` is what the kernel answers, not a name to show."""

    def test_the_metrics_line_names_the_machine_readably(self):
        for runner, shown in (("openclaw-server", "worker1"),
                              ("oracle-worker-1", "worker1"),
                              ("oracle-main-fleet", "oracle-main"),
                              ("mini-mac", "mini-mac")):
            line = fleet_tui._machine_metrics_line(
                {"runner": runner, "load1": 1.0, "cpu_count": 4})
            self.assertIn(shown, line)
            self.assertNotIn("openclaw-server", line)
            self.assertNotIn("oracle-worker-1", line)

    def test_the_actor_names_the_machine_readably(self):
        self.assertEqual(fleet_tui._actor("openclaw-server", "vibe"),
                         "worker1/vibe")
        self.assertEqual(fleet_tui._actor("oracle-main-fleet", "claude",
                                          "claude-sonnet-4-6"),
                         "oracle-main/claude/claude-sonnet-4-6")

    def test_the_task_info_line_leads_with_the_short_name(self):
        summary = {"id": "t1", "short_name": "panel-wrap",
                   "worker_runner": "openclaw-server", "worker_provider": "vibe",
                   "worker_model": "mistral-large-4-0", "tokens": 14200}
        line = fleet_tui._task_info_line(summary, "~/src/fleet", 140)
        self.assertTrue(line.startswith("panel-wrap"), line)
        self.assertIn("writer worker1/vibe/mistral-large-4-0", line)
        self.assertIn("14.2k tok", line)
        self.assertNotIn("openclaw-server", line)
        # a task without a name spends no cells on one
        bare = fleet_tui._task_info_line({"worker_runner": "worker1"}, "-", 140)
        self.assertNotIn("panel-wrap", bare)
        self.assertTrue(bare.strip())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestUnifiedAgentRowInTheDashboard(unittest.TestCase):
    """The dashboard's running-agent rows are the same one compact line."""

    NOW = 2000.0

    def _app(self):
        cache_dir = tempfile.mkdtemp(prefix="agentrow-cache-")
        self.addCleanup(shutil.rmtree, cache_dir, True)
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(), projects_file="/tmp/projects.json",
            refresh=600.0, clock=lambda: self.NOW, cache_dir=cache_dir)

    def test_a_live_slot_is_one_line_with_every_field(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                line = app._slot_agent_line(
                    {"role": "worker", "task_id": "t1", "status": "running",
                     "model": "mistral-large-4-0", "short_name": "panel-wrap",
                     "elapsed_s": 12.0},
                    "openclaw-server")
                self.assertEqual(
                    line, "\u25cf mistral-large-4-0 worker @worker1 panel-wrap "
                          "writing 12s")
                self.assertNotIn("openclaw-server", line)
                # a review slot says reviewing, with its own model and clock
                review = app._slot_agent_line(
                    {"role": "review", "task_id": "t1", "status": "running",
                     "model": "claude-sonnet-4-6", "short_name": "panel-wrap",
                     "elapsed_s": 245.0}, "vivobook")
                self.assertIn("review", review)
                self.assertIn("reviewing", review)
                self.assertIn("claude-sonnet-4-6", review)
                self.assertIn("4m05s", review)
                # an idle slot invents neither a model nor a duration
                idle = app._slot_agent_line(
                    {"role": "idle", "task_id": None}, "vivobook")
                self.assertEqual(idle, "\u25cb idle @vivobook")
        asyncio.run(_run())

    def test_the_agent_details_start_with_that_line(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # a machine the fleet calls worker1, by its host name
                app._all_machines = [{
                    "runner": "openclaw-server", "arch": "arm64",
                    "online": True, "paused": False, "health_ok": True,
                    "slots": [{"agent_id": "openclaw-server:vibe",
                               "provider": "vibe", "role": "worker",
                               "task_id": "t1", "attempt_id": "a1",
                               "status": "running", "elapsed_s": 12.0,
                               "model": "mistral-large-4-0",
                               "short_name": "panel-wrap"}],
                }]
                app._drawn_machines = list(app._all_machines)
                lines = app._agent_lines("openclaw-server", "vibe")
                self.assertIn("mistral-large-4-0", lines[0])
                self.assertIn("@worker1", lines[0])
                self.assertIn("panel-wrap", lines[0])
                self.assertIn("writing", lines[0])
                self.assertIn("12s", lines[0])
                self.assertNotIn("\n", lines[0])
                self.assertNotIn("openclaw-server", "\n".join(lines))
                # the machine panel's running rows are the same one line
                runner = "\n".join(app._runner_lines("openclaw-server"))
                self.assertNotIn("openclaw-server", runner)
                self.assertIn("panel-wrap", runner)
                self.assertIn("mistral-large-4-0", runner)
        asyncio.run(_run())

    def test_the_graph_box_title_is_the_readable_name(self):
        async def _run():
            app = self._app()
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                canvas = app.query_one("#graph")
                canvas.set_data(
                    [{"runner": "openclaw-server", "online": True,
                      "health_ok": True, "paused": False,
                      "slots": [{"provider": "vibe", "role": "worker",
                                 "task_id": "t1",
                                 "agent_id": "openclaw-server:vibe"}]}],
                    [])
                await pilot.pause(0.05)
                plain = getattr(canvas.render(), "plain", "")
                self.assertIn("worker1", plain)
                self.assertNotIn("openclaw-server", plain)
                # the slot identity is still the runner's own: arrows, clicks
                # and logos keep naming the box and the row the fleet knows
                self.assertIn("openclaw-server", canvas._boxes)
                self.assertIn("openclaw-server:vibe",
                              canvas._boxes["openclaw-server"]["ports"])
        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestMapProviderLogos(unittest.TestCase):
    """The map's provider boxes carry real textual-image badges (iTerm2)."""

    NOW = 2000.0
    #: Stands in for a rendered logo when Pillow is not installed: a widget
    #: holding this exact object was handed the image itself, not a
    #: ``textual_image.renderable.Image`` wrapper.
    LOGO_IMAGE = object()

    def _app(self):
        cache_dir = tempfile.mkdtemp(prefix="maplogo-cache-")
        self.addCleanup(shutil.rmtree, cache_dir, True)
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(), projects_file="/tmp/projects.json",
            refresh=600.0, clock=lambda: self.NOW, cache_dir=cache_dir)

    @staticmethod
    def _logo_class():
        """A fake textual-image widget class (no protocol, no drawing).

        Nothing is monkey-patched onto its style object: it is the installed
        Textual's real ``RenderStyles``, which carries ``offset`` and has no
        ``offset_x``/``offset_y`` at all.
        """

        class Logo(fleet_tui.Static):
            def __init__(self, image=None, runner=None, provider=None,
                         **kwargs):
                super().__init__(fleet_tui.Text("logo"))
                self.logo_runner = runner
                self.logo_provider = provider
                #: What textual-image was handed by the app.
                self.logo_image = image

        return Logo

    @staticmethod
    def _cells(scalar):
        """A style length in cells (Textual keeps a width as a ``Scalar``)."""
        return float(getattr(scalar, "value", scalar))

    def _fake_logo_image(self, provider):
        """One logo image per provider: the real PIL image, or a sentinel.

        Real Pillow logos when Pillow is installed, so the mounted widget can
        be checked for receiving a ``PIL.Image.Image`` itself; a sentinel
        otherwise, which a wrapped image would not be either.
        """
        cache = getattr(self, "_logo_image_cache", None)
        if cache is None:
            cache = self._logo_image_cache = {}
        if provider not in cache:
            image = None
            if fleet_tui._pil_available():
                image = fleet_tui._provider_pil_image(
                    fleet_tui_model.provider_info(provider))
            cache[provider] = image if image is not None else self.LOGO_IMAGE
        return cache[provider]

    def _patches(self, env=None):
        """textual-image + a graphics terminal, all faked."""
        graphics = {"TERM": "xterm", "TERM_PROGRAM": "iTerm.app",
                    "LC_TERMINAL": "iTerm2", "FLEET_TUI_IMAGES": ""}
        graphics.update(env or {})
        return [
            mock.patch.object(fleet_tui, "textual_image", object()),
            mock.patch.dict(os.environ, graphics),
            mock.patch.object(fleet_tui, "_logo_widget_class", self._logo_class),
            mock.patch.object(fleet_tui, "_pil_available", lambda: True),
            mock.patch.object(fleet_tui, "_logo_image", self._fake_logo_image),
        ]

    def _run_with(self, patches, check, ascii_only=False):
        async def _run():
            started = []
            try:
                for patch in patches:
                    patch.start()
                    started.append(patch)
                app = self._app()
                async with app.run_test(size=(140, 44)) as pilot:
                    await pilot.pause(0.1)
                    app.push_screen(fleet_tui.MapScreen(
                        state_provider=app._map_state,
                        ascii_only=ascii_only,
                        histories=app._map_history))
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        screen = app.screen
                        if (isinstance(screen, fleet_tui.MapScreen)
                                and screen._frame_obj is not None
                                and not screen._logo_pending):
                            break
                        await pilot.pause(0.05)
                    await check(app, pilot)
            finally:
                for patch in reversed(started):
                    patch.stop()

        asyncio.run(_run())

    def test_the_map_mounts_a_logo_over_every_provider_box(self):
        async def check(app, pilot):
            screen = app.screen
            self.assertIsInstance(screen, fleet_tui.MapScreen)
            self.assertEqual(screen._images_mode(), "logos")
            deadline = time.monotonic() + 2.0
            while (time.monotonic() < deadline
                   and len(screen._logo_widgets) < len(fleet_tui_map.PROVIDER_ORDER)):
                await pilot.pause(0.05)
            providers = [box for box in screen._frame_obj.boxes
                         if box["kind"] == "provider"]
            self.assertEqual(sorted(box["key"] for box in providers),
                             sorted(fleet_tui_map.PROVIDER_ORDER))
            self.assertEqual(sorted(screen._logo_widgets),
                             sorted(fleet_tui_map.PROVIDER_ORDER))
            region = screen.query_one("#map-body").content_region
            for box in providers:
                widget = screen._logo_widgets[box["key"]]
                self.assertTrue(widget.is_mounted)
                self.assertEqual(widget.logo_provider, box["key"])
                # the widget got the image itself: handing the real
                # textual-image widget a renderable is what raised and left
                # the text badges in place (the iTerm2 report)
                self.assertIs(widget.logo_image,
                              self._logo_image_cache[box["key"]])
                if PIL_IMAGE is not None:
                    self.assertIsInstance(widget.logo_image, PIL_IMAGE)
                # the badge cells the map itself named -- not a guess: the
                # widget's real ``styles.offset`` pair is where it lands
                expected = (region.x + box["badge_x"],
                            region.y + box["badge_y"])
                self.assertEqual(
                    (float(widget.styles.offset.x.value),
                     float(widget.styles.offset.y.value)),
                    (float(expected[0]), float(expected[1])),
                )
                self.assertEqual(str(widget.styles.position), "absolute")
                self.assertEqual((widget.region.x, widget.region.y), expected)
                # a zero-sized widget renders nothing: the size is explicit
                self.assertGreater(self._cells(widget.styles.width), 0)
                self.assertGreater(self._cells(widget.styles.height), 0)
                self.assertGreater(widget.region.width, 0)
                self.assertGreater(widget.region.height, 0)
            # the coloured text badge is still painted underneath
            self.assertIn("mistral", screen.map_text())

        self._run_with(self._patches(), check)

    def test_the_images_env_still_forces_the_text_badges(self):
        async def check(app, pilot):
            screen = app.screen
            self.assertEqual(screen._images_mode(), "badges")
            await pilot.pause(0.1)
            self.assertEqual(screen._logo_widgets, {})
            # the picture keeps its own coloured badges
            self.assertIn("mistral", screen.map_text())
            self.assertIn("gemini", screen.map_text())

        self._run_with(self._patches({"FLEET_TUI_IMAGES": "0"}), check)

    def test_ascii_mode_keeps_the_text_badges(self):
        """``--ascii`` is a promise about the output: no images at all."""

        async def check(app, pilot):
            screen = app.screen
            self.assertEqual(screen._images_mode(), "badges")
            await pilot.pause(0.1)
            self.assertEqual(screen._logo_widgets, {})
            self.assertIn("mistral", screen.map_text())
            self.assertTrue(screen.map_text().isascii())

        self._run_with(self._patches(), check, ascii_only=True)

    def test_no_textual_image_keeps_the_text_badges(self):
        patches = self._patches()
        patches[0] = mock.patch.object(fleet_tui, "textual_image", None)

        async def check(app, pilot):
            screen = app.screen
            self.assertEqual(screen._images_mode(), "badges")
            await pilot.pause(0.1)
            self.assertEqual(screen._logo_widgets, {})
            self.assertIn("mistral", screen.map_text())

        self._run_with(patches, check)


class TestFleetTuiDisconnectErrors(unittest.TestCase):
    """``_is_disconnect_error``: a restart is transient, an app error is not.

    The TUI has to tell "the cockpit is being restarted" (retry: it will come
    back) from "the cockpit answered and said no" (404 gone, 401 unauthorized:
    retrying only repeats the same answer), because only the first one becomes
    the ``disconnected`` state.
    """

    def _queue_error(self, status):
        import queue_client

        return queue_client.QueueError(status, "queue is not answering")

    def test_a_cockpit_or_queue_that_cannot_be_reached_is_a_disconnect(self):
        cases = [
            fleet_tui.CockpitError(0, "connection refused"),
            fleet_tui.CockpitError(502, "bad gateway"),
            fleet_tui.CockpitError(503, "service unavailable"),
            fleet_tui.CockpitError(504, "gateway timeout"),
            self._queue_error(0),
            self._queue_error(502),
            self._queue_error(503),
            self._queue_error(504),
        ]
        for exc in cases:
            self.assertTrue(fleet_tui._is_disconnect_error(exc), exc)

    def test_a_raw_socket_failure_is_a_disconnect(self):
        cases = [
            OSError("connection refused"),
            ConnectionResetError("connection reset by peer"),
            TimeoutError("timed out"),
            urllib.error.URLError("name resolution failed"),
        ]
        for exc in cases:
            self.assertTrue(fleet_tui._is_disconnect_error(exc), exc)

    def test_application_errors_are_never_disconnects(self):
        for status in (400, 401, 403, 404, 409, 500):
            self.assertFalse(
                fleet_tui._is_disconnect_error(
                    fleet_tui.CockpitError(status, "a real answer")),
                status,
            )
            self.assertFalse(
                fleet_tui._is_disconnect_error(self._queue_error(status)), status)

    def test_nothing_and_a_plain_failure_are_not_disconnects(self):
        self.assertFalse(fleet_tui._is_disconnect_error(None))
        self.assertFalse(fleet_tui._is_disconnect_error(RuntimeError("boom")))
        self.assertFalse(fleet_tui._is_disconnect_error(
            fleet_tui.CockpitError(None, "no status at all")))


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiCockpitRestart(unittest.TestCase):
    """A cockpit restart: say ``disconnected``, then reload what was missed.

    Every case here is a real Textual run: the dashboard notices the outage on
    its refresh (and retries on its own), and an open chat -- loading, mid-turn
    or simply idle -- shows ``disconnected``, keeps its transcript, and paints
    the whole conversation again the moment the cockpit answers.
    """

    NOW = 2000.0

    def _app(self, cockpit, refresh=60.0):
        app = fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=refresh,
            clock=lambda: self.NOW,
            cockpit_client=cockpit,
        )
        # Fast and deterministic: the armed retry fires within a pause.
        app._reconnect_delay = 0.05
        return app

    def _cockpit(self, cid="c1", title="chat one", messages=None):
        cockpit = _FakeCockpit(now=self.NOW)
        conv = _cockpit_conversation(cid, "alpha", title, 30.0)
        cockpit.add_conversation(conv, messages=messages or [])
        return cockpit, conv

    def _screen(self, conv, **kwargs):
        kwargs.setdefault("vibe_home", "/tmp")
        screen = fleet_tui.ChatScreen(conversation=conv, **kwargs)
        screen._poll_delay = 0.02
        screen._reconnect_delay = 0.02
        return screen

    def test_the_dashboard_says_disconnected_and_reconnects_by_itself(self):
        async def _run():
            cockpit, _conv = self._cockpit()
            cockpit.boss_auto = {"quiet": False, "daily_count": 1, "daily_cap": 10}
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.1)
                self.assertFalse(app._cockpit_disconnected)
                self.assertEqual(app.boss_auto_badge_text(), "AUTO 1/10")
                self.assertNotIn("disconnected", app._status_line())
                rows_before = len(app.query(fleet_tui.ProjectRow))

                # the cockpit goes away (an activation, a service restart)
                cockpit.offline = True
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertTrue(app._cockpit_disconnected)
                self.assertIn("disconnected", app._status_line())
                self.assertIn("disconnected", app._summary_text())
                # the last good data stays on screen instead of blanking
                self.assertEqual(len(app.query(fleet_tui.ProjectRow)), rows_before)
                self.assertEqual(app.boss_auto_badge_text(), "AUTO 1/10")

                # it answers again, with news the outage hid
                cockpit.projects = [
                    {"name": "gamma", "repo": "gamma", "url": None, "kind": "git",
                     "ready": True, "conversations": 0},
                ]
                cockpit.boss_auto = {"quiet": True, "daily_count": 4, "daily_cap": 10}
                cockpit.offline = False
                # no manual refresh: the armed retry is what reconnects
                self.assertTrue(await _until(
                    pilot, lambda: not app._cockpit_disconnected))
                self.assertNotIn("disconnected", app._status_line())
                self.assertNotIn("disconnected", app._summary_text())
                self.assertEqual(app.boss_auto_badge_text(), "QUIET 4/10")
                self.assertTrue(await _until(
                    pilot,
                    lambda: any(p.get("name") == "gamma"
                                for p in app._projects_raw)))

        asyncio.run(_run())

    def test_an_application_error_is_not_a_disconnect(self):
        async def _run():
            cockpit, _conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                # a live cockpit that answers "no" is not an outage
                cockpit.errors["list_projects"] = fleet_tui.CockpitError(
                    401, "unauthorized")
                cockpit.errors["boss_auto_status"] = fleet_tui.CockpitError(
                    401, "unauthorized")
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertFalse(app._cockpit_disconnected)
                self.assertNotIn("disconnected", app._status_line())
                self.assertIsNone(app._reconnect_timer)

        asyncio.run(_run())

    def test_an_initial_load_during_a_restart_waits_and_then_loads(self):
        async def _run():
            cockpit, conv = self._cockpit(
                messages=[{"role": "assistant", "text": "before", "ts": self.NOW}])
            cockpit.offline = True
            app = self._app(cockpit)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                self.assertTrue(await _until(
                    pilot, lambda: "disconnected" in screen._chat_status_text))
                # it did not give up: a retry timer is armed, nothing is lost
                self.assertTrue(screen._disconnected)
                self.assertIsNotNone(screen._reconnect_timer)
                self.assertIn("disconnected",
                              "\n".join(_chat_lines(app)))

                # the cockpit comes back, with a reply that landed meanwhile
                cockpit.messages["c1"] = [
                    {"role": "assistant", "text": "before", "ts": self.NOW},
                    {"role": "assistant", "text": "while away", "ts": self.NOW},
                ]
                cockpit.offline = False
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("while away" in line for line in _chat_lines(app))))
                self.assertFalse(screen._disconnected)
                self.assertEqual(screen._chat_status_text, "")
                self.assertIsNone(screen._reconnect_timer)
                self.assertFalse(any("disconnected" in line
                                     for line in _chat_lines(app)))

        asyncio.run(_run())

    def test_screen_reconnect_timer_paints_without_dashboard_help(self):
        async def _run():
            cockpit, conv = self._cockpit(
                messages=[{"role": "assistant", "text": "before", "ts": self.NOW}])
            app = self._app(cockpit, refresh=60.0)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                self.assertFalse(app._cockpit_disconnected)
                self.assertIsNone(app._reconnect_timer)

                # Cockpit goes offline only as the chat opens; the dashboard's
                # 60s refresh will not fire, so only ChatScreen's own reconnect
                # timer can recover the transcript.
                cockpit.offline = True
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                self.assertTrue(await _until(
                    pilot, lambda: "disconnected" in screen._chat_status_text))
                self.assertTrue(screen._disconnected)
                self.assertIsNotNone(screen._reconnect_timer)
                self.assertFalse(app._cockpit_disconnected)

                cockpit.messages["c1"] = [
                    {"role": "assistant", "text": "before", "ts": self.NOW},
                    {"role": "assistant", "text": "while away", "ts": self.NOW},
                ]
                cockpit.offline = False
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("while away" in line for line in _chat_lines(app))))
                self.assertFalse(screen._disconnected)
                self.assertEqual(screen._chat_status_text, "")
                self.assertIsNone(screen._reconnect_timer)
                self.assertFalse(any("disconnected" in line
                                     for line in _chat_lines(app)))

        asyncio.run(_run())

    def test_a_turn_survives_a_restart_and_paints_what_it_missed(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.1)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                cockpit.turn_gate = threading.Event()
                await screen._send("first ask")
                self.assertTrue(await _until(
                    pilot,
                    lambda: any(line.startswith("thinking...")
                                for line in _chat_lines(app))))

                # the cockpit restarts in the middle of the turn
                cockpit.offline = True
                self.assertTrue(await _until(
                    pilot, lambda: "disconnected" in screen._chat_status_text))
                # the turn, and the message that started it, stay on screen
                self.assertTrue(any("first ask" in line for line in _chat_lines(app)))
                self.assertTrue(any(line.startswith("thinking...")
                                    for line in _chat_lines(app)))

                # while it was away: a message, a pending card, the reply
                cockpit.messages["c1"].append(
                    {"role": "assistant", "text": "a note while away",
                     "ts": self.NOW})
                cockpit.add_confirm("c1", "restart runner vivobook")
                cockpit.offline = False
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot,
                    lambda: not screen._disconnected
                    and any("pong: first ask" in line
                            for line in _chat_lines(app))))
                self.assertNotIn("disconnected", screen._chat_status_text)
                lines = _chat_lines(app)
                self.assertTrue(any("a note while away" in line for line in lines),
                                lines)
                # the pending confirm card that arrived meanwhile is painted
                def _has_card():
                    try:
                        screen.query_one("#confirm-card")
                        return True
                    except Exception:
                        return False

                self.assertTrue(await _until(pilot, _has_card))
                self.assertEqual(screen._confirm_summary,
                                 "restart runner vivobook")

        asyncio.run(_run())

    def test_an_idle_chat_follows_a_restart_and_loads_what_it_missed(self):
        async def _run():
            cockpit, conv = self._cockpit(
                messages=[{"role": "assistant", "text": "hi", "ts": self.NOW}])
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("hi" in line for line in _chat_lines(app))))
                self.assertIsNone(screen._poll_timer)

                # the cockpit restarts while the chat just sits there
                cockpit.offline = True
                await app._rebuild()
                self.assertTrue(await _until(
                    pilot, lambda: "disconnected" in screen._chat_status_text))
                self.assertTrue(screen._disconnected)

                # a reply lands during the outage
                cockpit.messages["c1"].append(
                    {"role": "assistant", "text": "reply while away",
                     "ts": self.NOW})
                cockpit.offline = False
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("reply while away" in line
                                for line in _chat_lines(app))))
                self.assertFalse(screen._disconnected)
                self.assertNotIn("disconnected", screen._chat_status_text)

        asyncio.run(_run())

    def test_a_message_sent_while_disconnected_runs_after_the_reconnect(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                cockpit.offline = True
                await app._rebuild()
                self.assertTrue(await _until(
                    pilot, lambda: "disconnected" in screen._chat_status_text))

                # the user types and sends anyway: nothing is dropped
                await pilot.press(*list("sent while away"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot,
                    lambda: [item.get("text") for item in screen._queue]
                    == ["sent while away"]))
                # the send could not land (one attempt, no reply), so the
                # message waits in this chat's queue instead of vanishing.
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                # The strip above the input shows it; the transcript never
                # echoes a waiting message (a row there would come and go on
                # every refresh). It is painted once it really runs.
                panel = screen.query_one("#chat-queue")
                self.assertTrue(panel.display)
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("sent while away" in line for line in
                                [_widget_plain(row.query_one(".chat-queued-text"))
                                 for row in panel.query(".chat-queued-row")])))
                self.assertFalse(any("sent while away" in line
                                     for line in _chat_lines(app)))
                self.assertIn("disconnected", screen._chat_status_text)
                self.assertFalse(any("pong: sent while away" in line
                                     for line in _chat_lines(app)))

                cockpit.offline = False
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 2))
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("pong: sent while away" in line
                                for line in _chat_lines(app))))
                self.assertEqual(screen._queue, [])

        asyncio.run(_run())

    def test_a_send_that_loses_its_answer_keeps_its_client_id(self):
        """#41: the direct send carries a stable id, and its fallback reuses it.

        A connection that drops after the cockpit accepted the 202 is
        indistinguishable from one that dropped before, so the message that
        falls back to the queue (and the retry that pushes it) must carry the
        very id its own send already used -- never a fresh one.
        """

        class _DroppingCockpit(_FakeCockpit):
            """The cockpit took the POST; its answer never came back."""

            def __init__(self, now):
                super().__init__(now=now)
                self.send_ids = []
                self.enqueue_ids = []
                self.queued_texts = []

            def send_message(self, conversation_id, text, async_=False,
                             client_id=None):
                self._record("send_message",
                             (conversation_id, text, bool(async_), client_id))
                self.send_ids.append(client_id)
                raise fleet_tui.CockpitError(0, "connection reset by peer")

            def enqueue_message(self, cid, text, front=False, client_id=""):
                self._record("enqueue_message", (cid, text, bool(front), client_id))
                self.enqueue_ids.append(client_id)
                self.queued_texts.append(text)
                return {"item": {"id": "mq_1", "text": text,
                                 "duplicate": bool(client_id
                                                   and client_id in self.send_ids)},
                        "queued_messages": [],
                        "started": False, "turn": None, "updating": False}

        async def _run():
            cockpit = _DroppingCockpit(now=self.NOW)
            conv = _cockpit_conversation("c1", "alpha", "chat one", 30.0)
            cockpit.add_conversation(conv, messages=[])
            # The cockpit stays away until this test lets it answer, so the
            # buffered message is still visible when it is inspected.
            cockpit.errors["get_conversation"] = fleet_tui.CockpitError(
                0, "connection reset by peer")
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.05)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(pilot, lambda: app.screen is screen))
                await pilot.press(*list("run me once"))
                await pilot.press("enter")
                self.assertTrue(await _until(pilot, lambda: bool(screen._queue)))
                self.assertEqual(len(cockpit.send_ids), 1)
                sent_id = cockpit.send_ids[0]
                self.assertTrue(sent_id)
                # The waiting message carries the id its own send used.
                self.assertEqual(
                    [item.get("client_id") for item in screen._queue], [sent_id])

                # The cockpit answers again: the queue is pushed under that
                # very same id, so a turn it already accepted never re-runs.
                cockpit.errors.pop("get_conversation", None)
                self.assertTrue(await _until(
                    pilot, lambda: cockpit.enqueue_ids == [sent_id]))
                self.assertEqual(cockpit.queued_texts, ["run me once"])
                self.assertEqual(len(cockpit.send_ids), 1)
                self.assertEqual(screen._queue, [])

        asyncio.run(_run())

    def test_a_404_is_not_a_disconnect_and_does_not_loop(self):
        async def _run():
            cockpit, conv = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause(0.1)
                cockpit.errors["get_conversation"] = fleet_tui.CockpitError(
                    404, "no such conversation")
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: "could not load this chat" in screen._chat_status_text))
                self.assertNotIn("disconnected", screen._chat_status_text)
                self.assertFalse(screen._disconnected)
                self.assertIsNone(screen._reconnect_timer)

                # a 401 on a send is a real answer too: reported, text kept
                cockpit.errors.pop("get_conversation", None)
                cockpit.errors["send_message"] = fleet_tui.CockpitError(
                    401, "unauthorized")
                await pilot.press(*list("keep me"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("error: unauthorized - keep typing to retry" in line
                                for line in _chat_lines(app))))
                self.assertNotIn("disconnected", screen._chat_status_text)
                self.assertFalse(screen._disconnected)
                self.assertIsNone(screen._reconnect_timer)
                self.assertEqual(
                    screen.query_one("#chat-input").text, "keep me")

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiBossDailyCap(unittest.TestCase):
    """The spent daily auto-turn cap, painted on ``#status`` in plain words.

    The assertions read the *mounted* ``#status`` widget, not
    ``_status_line()``: the notice has to survive the refresh that brings the
    figures in, the turn that spends the cap, and the daily reset that clears
    it -- a stale line that only the next unrelated repaint fixes would still
    pass a direct ``_status_line()`` check while the screen says the wrong
    thing.
    """

    NOW = 2000.0

    def _app(self, cockpit, refresh=60.0):
        app = fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=refresh,
            clock=lambda: self.NOW,
            cockpit_client=cockpit,
        )
        return app

    def _cockpit(self):
        cockpit = _FakeCockpit(now=self.NOW)
        conv = _cockpit_conversation("c1", "alpha", "chat one", 30.0)
        cockpit.add_conversation(conv, messages=[])
        return cockpit

    @staticmethod
    def _status(app):
        return _widget_plain(app.query_one("#status"))

    def test_the_cap_notice_is_painted_when_the_last_turn_is_used(self):
        async def _run():
            cockpit = self._cockpit()
            cockpit.boss_auto = {"quiet": False, "daily_count": 199,
                                 "daily_cap": 200, "updating": False}
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                # one turn of room left: no pause claimed on the widget
                self.assertEqual(app.boss_auto_badge_text(), "AUTO 199/200")
                self.assertNotIn("auto-wake paused", self._status(app))

                # the refresh that spends the day's last turn repaints #status
                cockpit.boss_auto = {"quiet": False, "daily_count": 200,
                                     "daily_cap": 200, "updating": False}
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app.boss_auto_badge_text(), "AUTO 200/200")
                self.assertIn("auto-wake paused: daily limit reached (200/200)",
                              self._status(app))

                # midnight: the counter resets and the notice leaves the line
                cockpit.boss_auto = {"quiet": False, "daily_count": 0,
                                     "daily_cap": 200, "updating": False}
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app.boss_auto_badge_text(), "AUTO 0/200")
                self.assertNotIn("auto-wake paused", self._status(app))
                self.assertNotIn("daily limit reached", self._status(app))

        asyncio.run(_run())

    def test_a_first_load_already_at_the_cap_paints_the_notice(self):
        async def _run():
            cockpit = self._cockpit()
            cockpit.boss_auto = {"quiet": False, "daily_count": 200,
                                 "daily_cap": 200, "updating": False}
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("auto-wake paused: daily limit reached (200/200)",
                              self._status(app))

        asyncio.run(_run())

    def test_the_notice_is_plain_ascii_on_a_narrow_screen(self):
        async def _run():
            cockpit = self._cockpit()
            cockpit.boss_auto = {"quiet": True, "daily_count": 200,
                                 "daily_cap": 200, "updating": False}
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                status = self._status(app)
                self.assertIn("auto-wake paused: daily limit reached (200/200)",
                              status)
                self.assertEqual(len(status.splitlines()), 1)
                self.assertLessEqual(len(status), app.screen.size.width)
                # quiet on top of the spent cap still says the pause first
                self.assertEqual(app.boss_auto_badge_text(), "QUIET 200/200")

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiProviderBench(unittest.TestCase):
    """A provider benched by the queue, painted on ``#status`` in plain words.

    The bench text has to reach the *mounted* widget on the refresh that brings
    it in, stay exactly as it was (no repaint, no flicker) while it is
    unchanged, and leave by itself on the first refresh after its reset time
    passes -- even when the server still lists the bench.
    """

    NOW = 2000.0

    class _BenchClient(_FakeClient):
        """The queue client with the benches call, programmable per test."""

        def __init__(self, now=2000.0):
            super().__init__(now=now)
            self.benches_doc = {}
            self.bench_error = None

        def benches(self):
            if self.bench_error is not None:
                raise self.bench_error
            return dict(self.benches_doc)

    def _app(self, cockpit, client=None):
        return fleet_tui.FleetTuiApp(
            client=client if client is not None else self._BenchClient(now=self.NOW),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: self.NOW,
            cockpit_client=cockpit,
        )

    def _cockpit(self):
        cockpit = _FakeCockpit(now=self.NOW)
        cockpit.add_conversation(
            _cockpit_conversation("c1", "alpha", "chat one", 30.0), messages=[])
        return cockpit

    @staticmethod
    def _status(app):
        return _widget_plain(app.query_one("#status"))

    def test_a_benched_provider_is_named_and_leaves_when_the_reset_passes(self):
        async def _run():
            client = self._BenchClient(now=self.NOW)
            app = self._app(self._cockpit(), client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app._provider_benches, {})
                self.assertNotIn("is out until", self._status(app))

                # the queue benches claude: the line says so, in plain words
                client.benches_doc = {"claude": time.time() + 1800}
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app._provider_benches, client.benches_doc)
                line = fleet_tui_model.provider_bench_line(client.benches_doc)
                self.assertTrue(line.startswith("claude is out until "), line)
                self.assertIn(line, self._status(app))

                # unchanged benches: the very same painted line, no repaint
                painted = self._status(app)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(self._status(app), painted)
                self.assertEqual(app._provider_bench_rendered, line)

                # the reset time passes while the server still lists the bench
                client.benches_doc = {"claude": time.time() - 1}
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app._provider_benches, client.benches_doc)
                self.assertNotIn("is out until", self._status(app))
                self.assertEqual(app._provider_bench_rendered, "")

        asyncio.run(_run())

    def test_the_bench_sits_beside_the_daily_cap_notice(self):
        async def _run():
            cockpit = self._cockpit()
            cockpit.boss_auto = {"quiet": False, "daily_count": 200,
                                 "daily_cap": 200, "updating": False}
            client = self._BenchClient(now=self.NOW)
            client.benches_doc = {"claude": time.time() + 1800}
            app = self._app(cockpit, client)
            async with app.run_test(size=(160, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                status = self._status(app)
                self.assertIn("claude is out until ", status)
                self.assertIn("auto-wake paused: daily limit reached (200/200)",
                              status)
                # the bench is what explains the idle queue: it leads the line
                self.assertTrue(status.startswith("claude is out until "), status)

        asyncio.run(_run())

    def test_a_client_without_benches_and_a_failing_call_never_break_the_refresh(self):
        async def _run():
            # an older client (no benches call at all) simply has no bench news
            app = self._app(self._cockpit(), _FakeClient())
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app._provider_benches, {})
                self.assertNotIn("is out until", self._status(app))

            client = self._BenchClient(now=self.NOW)
            until = time.time() + 1800
            client.benches_doc = {"claude": until}
            app = self._app(self._cockpit(), client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("claude is out until ", self._status(app))
                # a failed benches call (a hiccup, not a disconnect) keeps the
                # last known bench and never fails the dashboard's refresh
                client.bench_error = RuntimeError("benches hiccup")
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertEqual(app._provider_benches, {"claude": until})
                self.assertIn("claude is out until ", self._status(app))
                self.assertNotIn("refresh error", self._status(app))

        asyncio.run(_run())


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiUpdateRestart(unittest.TestCase):
    """Other chats with queued messages stay still during an update.

    During an activation drain and cockpit restart, other chats must say
    ``fleet is updating`` (never ``disconnected - reconnecting``), must never
    tear down/flash ``#chat-log`` black while messages are unchanged, and must
    deliver each queued message once after the update finishes.
    """

    NOW = 2500.0

    def _app(self, cockpit, client=None, refresh=60.0):
        app = fleet_tui.FleetTuiApp(
            client=client or _FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=refresh,
            clock=lambda: self.NOW,
            cockpit_client=cockpit,
        )
        app._reconnect_delay = 0.03
        return app

    def _screen(self, conv, **kwargs):
        kwargs.setdefault("vibe_home", "/tmp")
        screen = fleet_tui.ChatScreen(conversation=conv, **kwargs)
        screen._poll_delay = 0.02
        screen._reconnect_delay = 0.02
        return screen

    def test_queued_chat_says_fleet_is_updating_stays_still_and_sends_once(self):
        class _UpdatingQueueCockpit(_FakeCockpit):
            def __init__(self, now):
                super().__init__(now=now)
                self.updating = False
                self.server_queues = {}
                self.dispatched = []
                self._seen_cids = set()

            def boss_auto_status(self):
                doc = dict(super().boss_auto_status() or {})
                doc["updating"] = self.updating
                return doc

            def get_conversation(self, cid):
                doc = super().get_conversation(cid)
                doc["updating"] = self.updating
                doc["queued_messages"] = list(self.server_queues.get(cid) or [])
                doc["job_state"] = {
                    "waiting_tasks": [],
                    "needs_continue": False,
                    "continue_reason": "",
                    "stuck_paused": False,
                    "stuck_reason": "",
                    "updating": self.updating,
                    "busy": False,
                }
                return doc

            def enqueue_message(self, cid, text, front=False, client_id=""):
                self._record("enqueue_message", (cid, text, front, client_id))
                if self.offline:
                    raise fleet_tui.CockpitError(0, "connection refused")
                if client_id and client_id in self._seen_cids:
                    return {
                        "item": {"id": "mq_dup", "text": text, "duplicate": True},
                        "queued_messages": list(self.server_queues.get(cid) or []),
                        "started": False,
                        "turn": None,
                        "updating": self.updating,
                    }
                if client_id:
                    self._seen_cids.add(client_id)
                q = self.server_queues.setdefault(cid, [])
                item = {"id": "mq_%d" % (len(q) + 1), "text": text, "created_at": self.now}
                if front:
                    q.insert(0, item)
                else:
                    q.append(item)
                return {
                    "item": item,
                    "queued_messages": list(q),
                    "started": False,
                    "turn": None,
                    "updating": self.updating,
                }

            def finish_update_and_dispatch(self, cid):
                self.offline = False
                self.updating = False
                q = self.server_queues.get(cid) or []
                if q:
                    item = q.pop(0)
                    self.dispatched.append(item["text"])
                    self.messages[cid].append({"role": "you", "text": item["text"], "ts": self.now + 5})
                    self.messages[cid].append({"role": "assistant", "text": "done: %s" % item["text"], "ts": self.now + 6})

        async def _run():
            cockpit = _UpdatingQueueCockpit(now=self.NOW)
            conv = _cockpit_conversation("c_other", "alpha", "other chat", 30.0)
            cockpit.add_conversation(conv, messages=[
                {"role": "you", "text": "first prompt", "ts": self.NOW - 10},
                {"role": "assistant", "text": "first answer", "ts": self.NOW - 5},
            ])
            cockpit.server_queues["c_other"] = [
                {"id": "mq_1", "text": "queued follow-up", "created_at": self.NOW - 1}
            ]
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.05)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("first answer" in line for line in _chat_lines(app))))
                # Snapshot the exact mounted ChatMessage widget objects so we
                # verify they are NOT torn down (no black flash) across drain
                # and restart.
                msg_widgets_before = list(screen.query_one("#chat-log").query(fleet_tui.ChatMessage))
                self.assertEqual(len(msg_widgets_before), 2)

                # 1. Activation drain begins.
                cockpit.updating = True
                self.assertTrue(await _until(
                    pilot, lambda: screen._chat_status_text == "fleet is updating"))
                self.assertNotIn("disconnected", screen._chat_status_text)
                self.assertEqual(
                    list(screen.query_one("#chat-log").query(fleet_tui.ChatMessage)),
                    msg_widgets_before,
                )

                # 2. Cockpit restarts (briefly offline): stays on "fleet is
                #    updating", never flashes "disconnected - reconnecting".
                cockpit.offline = True
                await pilot.pause(0.1)
                self.assertEqual(screen._chat_status_text, "fleet is updating")
                self.assertNotIn("disconnected", screen._chat_status_text)
                self.assertEqual(
                    list(screen.query_one("#chat-log").query(fleet_tui.ChatMessage)),
                    msg_widgets_before,
                )

                # 3. Cockpit returns after update; worker1 dispatches queued
                #    message once and reply lands.
                cockpit.finish_update_and_dispatch("c_other")
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("done: queued follow-up" in line for line in _chat_lines(app))))
                self.assertNotIn("fleet is updating", screen._chat_status_text)
                self.assertNotIn("disconnected", screen._chat_status_text)
                self.assertEqual(cockpit.dispatched, ["queued follow-up"])
                # The TUI never re-sent the already server-queued item.
                self.assertEqual(cockpit.calls_of("send_message"), [])
                self.assertEqual(cockpit.calls_of("enqueue_message"), [])

        asyncio.run(_run())

    def test_send_hitting_draining_503_says_fleet_is_updating_and_sends_once(self):
        class _DrainingLegacyCockpit(_FakeCockpit):
            def __init__(self, now):
                super().__init__(now=now)
                self.updating = False

            def get_conversation(self, cid):
                doc = super().get_conversation(cid)
                doc["updating"] = self.updating
                return doc

            def send_message(self, cid, text, async_=False):
                if self.updating:
                    self._record("send_message", (cid, text, bool(async_)))
                    raise fleet_tui.CockpitError(
                        503,
                        "fleet update in progress — restarting once live chats finish; try again in a moment",
                        doc={"error": "fleet update in progress", "updating": True},
                    )
                return super().send_message(cid, text, async_=async_)

        async def _run():
            cockpit = _DrainingLegacyCockpit(now=self.NOW)
            conv = _cockpit_conversation("c_drain", "alpha", "drain chat", 30.0)
            cockpit.add_conversation(conv, messages=[
                {"role": "you", "text": "hello", "ts": self.NOW - 10},
                {"role": "assistant", "text": "hi", "ts": self.NOW - 5},
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.05)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: any("hi" in line for line in _chat_lines(app))))
                msg_widgets_before = list(screen.query_one("#chat-log").query(fleet_tui.ChatMessage))

                # Drain starts right as the user hits Enter (before a poll saw it).
                cockpit.updating = True
                await pilot.press(*list("after update"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: screen._chat_status_text == "fleet is updating"))
                # Stays completely still across several poll ticks: no
                # "disconnected - reconnecting", no retry storm, no log wipe.
                await pilot.pause(0.15)
                self.assertEqual(screen._chat_status_text, "fleet is updating")
                self.assertNotIn("disconnected", screen._chat_status_text)
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                self.assertEqual(
                    list(screen.query_one("#chat-log").query(fleet_tui.ChatMessage)),
                    msg_widgets_before,
                )

                # Update finishes: queued message sends exactly once.
                cockpit.updating = False
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("pong: after update" in line for line in _chat_lines(app))))
                self.assertEqual(len(cockpit.calls_of("send_message")), 2)
                self.assertEqual(screen._queue, [])
                self.assertNotIn("fleet is updating", screen._chat_status_text)
                self.assertNotIn("disconnected", screen._chat_status_text)

        asyncio.run(_run())

    def test_dashboard_queue_restart_while_cockpit_updating_stays_calm(self):
        class _FlakyQueueClient(_FakeClient):
            def __init__(self):
                super().__init__()
                self.offline = False

            def status(self):
                if self.offline:
                    raise fleet_tui.CockpitError(0, "connection refused")
                return super().status()

        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            conv = _cockpit_conversation("c_dash", "alpha", "dash chat", 30.0)
            cockpit.add_conversation(conv, messages=[
                {"role": "you", "text": "hi", "ts": self.NOW - 10},
                {"role": "assistant", "text": "hey", "ts": self.NOW - 5},
            ])
            cockpit.boss_auto = {
                "quiet": False, "daily_count": 0, "daily_cap": 10, "updating": True,
            }
            qclient = _FlakyQueueClient()
            app = self._app(cockpit, client=qclient)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.05)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: any("hey" in line for line in _chat_lines(app))))
                # fleet-queue restarts while fleet-cockpit is draining
                qclient.offline = True
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertTrue(app._cockpit_updating)
                self.assertIn("fleet is updating", app._status_line())
                self.assertNotIn("disconnected", app._status_line())
                self.assertEqual(screen._chat_status_text, "fleet is updating")
                self.assertNotIn("disconnected", screen._chat_status_text)

                # Now fleet-cockpit restarts too: stays "fleet is updating".
                cockpit.offline = True
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("fleet is updating", app._status_line())
                self.assertEqual(screen._chat_status_text, "fleet is updating")

                # Both come back with updating=False: clears cleanly.
                qclient.offline = False
                cockpit.offline = False
                cockpit.boss_auto = {
                    "quiet": False, "daily_count": 0, "daily_cap": 10, "updating": False,
                }
                self.assertTrue(await _until(
                    pilot, lambda: not app._cockpit_updating and not app._cockpit_disconnected))
                self.assertNotIn("fleet is updating", app._status_line())
                self.assertNotIn("disconnected", app._status_line())

        asyncio.run(_run())

    def test_chat_without_conversation_id_clears_updating_when_update_ends(self):
        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            cockpit.boss_auto = {
                "quiet": False, "daily_count": 0, "daily_cap": 10, "updating": True,
            }
            app = self._app(cockpit)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.05)
                await app._rebuild()
                self.assertTrue(app._cockpit_updating)
                self.assertIn(" · updating", app._summary_text())
                screen = fleet_tui.ChatScreen(conversation={}, vibe_home="/tmp")
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen and screen._updating))
                self.assertTrue(screen._busy())
                # Even if an update notification arrives after mount, it shows
                # "fleet is updating" (including the offline row when no
                # transcript is loaded) and clears both when the update ends.
                screen.note_cockpit_updating(True)
                self.assertEqual(screen._chat_status_text, "fleet is updating")
                self.assertIsNotNone(screen._disconnected_row)

                cockpit.boss_auto = {
                    "quiet": False, "daily_count": 0, "daily_cap": 10, "updating": False,
                }
                await app._rebuild()
                self.assertTrue(await _until(
                    pilot, lambda: not app._cockpit_updating and not screen._updating))
                self.assertNotIn("fleet is updating", screen._chat_status_text)
                self.assertIsNone(screen._disconnected_row)
                self.assertFalse(any("fleet is updating" in line
                                     for line in _chat_lines(app)))
                self.assertFalse(screen._busy())

        asyncio.run(_run())

    def test_explicit_updating_false_clears_even_while_queue_is_down(self):
        class _DownQueueClient(_FakeClient):
            def __init__(self):
                super().__init__()
                self.offline = False

            def status(self):
                if self.offline:
                    raise fleet_tui.CockpitError(0, "connection refused")
                return super().status()

        async def _run():
            cockpit = _FakeCockpit(now=self.NOW)
            cockpit.boss_auto = {
                "quiet": False, "daily_count": 0, "daily_cap": 10, "updating": True,
            }
            qclient = _DownQueueClient()
            app = self._app(cockpit, client=qclient)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause(0.05)
                qclient.offline = True
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertTrue(app._cockpit_updating)
                self.assertIn("fleet is updating", app._status_line())

                screen = fleet_tui.ChatScreen(conversation={}, vibe_home="/tmp")
                app.push_screen(screen)
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is screen and screen._updating))

                # Update ends on the healthy cockpit, while the queue service
                # stays down: updating MUST clear so the real outage is shown.
                cockpit.boss_auto = {
                    "quiet": False, "daily_count": 0, "daily_cap": 10, "updating": False,
                }
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertFalse(app._cockpit_updating)
                self.assertTrue(app._cockpit_disconnected)
                self.assertIn("disconnected", app._status_line())
                self.assertIn("refresh error", app._status_line())
                self.assertNotIn("fleet is updating", app._status_line())
                self.assertFalse(screen._updating)
                self.assertFalse(screen._busy())

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
