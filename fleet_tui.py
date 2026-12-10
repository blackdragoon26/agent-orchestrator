#!/usr/bin/env python3
"""Interactive Textual TUI for ``fleet tui``.

Renders the pure, side-effect-free data model from ``fleet_tui_model`` as a
clickable Textual app: a top project tab bar, machine boxes with provider
slots on the left, an animated queue hub with arrows in the center, a task
list, and a scrollable detail panel with live log tails on the right.

Public API:

- ``run_tui(client, projects_file=None, settings=None, project='all',
  refresh=2.0, ascii_only=False) -> int`` -- entry point used by
  ``fleet_queue_cli._cmd_tui``.
- ``FleetTuiApp`` -- the ``textual.app.App`` subclass.
"""

import asyncio
import io
import json
import re
import time

from rich.text import Text

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

import fleet_tui_model

__all__ = [
    "run_tui",
    "FleetTuiApp",
    "ProjectTabButton",
    "AgentNode",
    "ArrowChip",
    "TaskChip",
    "MachineBox",
    "sanitize_id",
]

# Per-status colors for arrows / task chips.
STATE_COLORS = {
    "queued": "#94a3b8",
    "running": "#38bdf8",
    "review_pending": "#facc15",
    "reviewing": "#a78bfa",
    "ready": "#4ade80",
    "escalated": "#fb923c",
    "rejected": "#f87171",
    "cancelled": "#64748b",
}
DEFAULT_COLOR = "#e2e8f0"

_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


def sanitize_id(value):
    """Replace every char outside ``[A-Za-z0-9_-]`` with ``-``."""
    return _ID_UNSAFE.sub("-", str("" if value is None else value))


# Control characters that can smuggle terminal escape sequences into the
# operator's terminal (ESC and friends).  Rich/Textual only strip
# BEL/BS/VT/FF/CR, so a raw ESC from a reviewer reason, task text, or live
# log line would reach the terminal as an OSC 52 clipboard write, a window
# title change, or a screen clear.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _clean(text):
    """Return ``str(text)`` with every control char in the ranges above removed.

    ``None`` becomes ``""``.  Clean text is returned unchanged, so stripping
    is invisible for normal content.
    """
    if text is None:
        return ""
    return _CONTROL_CHARS.sub("", str(text))


def _unique_id(base, used):
    """Return ``base`` (or ``base-N``) not already present in ``used``."""
    candidate = base if base else "widget"
    suffix = 2
    while candidate in used:
        candidate = "%s-%d" % (base, suffix)
        suffix += 1
    used.add(candidate)
    return candidate


def _fmt_duration(seconds):
    if seconds is None:
        return "-"
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if seconds < 60.0:
        return "%.0fs" % seconds
    minutes = int(seconds // 60)
    return "%dm%02ds" % (minutes, int(seconds % 60))


async def _remove_children(container) -> None:
    """Awaitably remove all children (works for coroutine or AwaitRemove)."""
    result = container.remove_children()
    if result is not None:
        await result


async def _mount(container, widgets) -> None:
    """Awaitably mount widgets (works for coroutine or AwaitMount)."""
    if not widgets:
        return
    result = container.mount(*widgets)
    if result is not None:
        await result


class ProjectTabButton(Static):
    """Clickable project tab in the top tab bar."""

    can_focus = True

    BINDINGS = [Binding("enter", "select", "Select", show=False)]

    def __init__(self, name, **kwargs):
        self.project_name = str(name)
        super().__init__(Text(_clean(self.project_name)), **kwargs)
        self.add_class("project-tab")

    async def on_click(self, event: events.Click) -> None:
        await self.app.set_project(self.project_name)

    async def action_select(self) -> None:
        await self.app.set_project(self.project_name)


class AgentNode(Static):
    """Clickable provider slot inside a machine box."""

    can_focus = True

    BINDINGS = [Binding("enter", "select", "Select", show=False)]

    def __init__(self, runner, provider, slot, ascii_only=False, **kwargs):
        self.runner = str(runner)
        self.provider = str(provider)
        self.slot = dict(slot or {})
        info = fleet_tui_model.provider_info(provider, ascii_only=ascii_only)
        role = self.slot.get("role") or "idle"
        label = "%s %s %s" % (info["icon"], self.provider, role)
        task_id = self.slot.get("task_id")
        if task_id:
            label = "%s %s" % (label, task_id)
        super().__init__(Text(_clean(label), style=info["color"]), **kwargs)
        self.add_class("selectable")

    async def on_click(self, event: events.Click) -> None:
        await self.app.select_agent(self.runner, self.provider, self.id)

    async def action_select(self) -> None:
        await self.app.select_agent(self.runner, self.provider, self.id)


class ArrowChip(Static):
    """Clickable animated arrow edge; animation updates it in place."""

    can_focus = True

    BINDINGS = [Binding("enter", "select", "Select", show=False)]

    def __init__(self, arrow, ascii_only=False, **kwargs):
        self.arrow = dict(arrow or {})
        self.ascii_only = bool(ascii_only)
        super().__init__(Text(""), **kwargs)
        self.add_class("selectable")
        self.render_frame(0)

    def render_frame(self, frame) -> None:
        """Render one animation frame into this chip via ``.update(...)``."""
        text = _clean(
            fleet_tui_model.animate_arrow_text(
                self.arrow, frame, ascii_only=self.ascii_only
            )
        )
        color = STATE_COLORS.get(self.arrow.get("status"), DEFAULT_COLOR)
        self.update(Text(text, style="bold %s" % color))

    async def on_click(self, event: events.Click) -> None:
        await self.app.select_task(self.arrow.get("task_id"), self.id)

    async def action_select(self) -> None:
        await self.app.select_task(self.arrow.get("task_id"), self.id)


class TaskChip(Static):
    """Clickable task row in the scrollable task list."""

    can_focus = True

    BINDINGS = [Binding("enter", "select", "Select", show=False)]

    def __init__(self, summary, ascii_only=False, **kwargs):
        self.summary = dict(summary or {})
        self.task_id = self.summary.get("id")
        status = str(self.summary.get("status") or "?")
        writer = self.summary.get("worker_provider") or "-"
        reviewer = self.summary.get("reviewer_provider") or "-"
        label = _clean(
            "[%s] %s %s %s->%s"
            % (
                status,
                self.task_id,
                self.summary.get("project") or "-",
                writer,
                reviewer,
            )
        )
        color = STATE_COLORS.get(status, DEFAULT_COLOR)
        super().__init__(Text(label, style=color), **kwargs)
        self.add_class("selectable")

    async def on_click(self, event: events.Click) -> None:
        await self.app.select_task(self.task_id, self.id)

    async def action_select(self) -> None:
        await self.app.select_task(self.task_id, self.id)


class MachineBox(Vertical):
    """One runner machine: header line plus one ``AgentNode`` per slot."""

    def __init__(self, machine, ascii_only=False, used=None, **kwargs):
        super().__init__(**kwargs)
        if used is None:
            used = set()
        self.machine = dict(machine or {})
        self.ascii_only = bool(ascii_only)
        runner = self.machine.get("runner")
        arch = self.machine.get("arch") or "?"
        if self.machine.get("paused"):
            badge = "paused"
        elif self.machine.get("online"):
            badge = "online" if self.machine.get("health_ok") else "unhealthy"
        else:
            badge = "offline"
        self._header = Static(
            Text(_clean("%s %s [%s]" % (runner, arch, badge))),
            classes="machine-header",
        )
        self._slot_widgets = []
        for slot in self.machine.get("slots") or []:
            provider = slot.get("provider")
            slot_id = _unique_id(
                "agent-%s-%s" % (sanitize_id(runner), sanitize_id(provider)), used
            )
            self._slot_widgets.append(
                AgentNode(runner, provider, slot, ascii_only=self.ascii_only, id=slot_id)
            )

    def compose(self) -> ComposeResult:
        yield self._header
        yield from self._slot_widgets


class FleetTuiApp(App):
    """Interactive fleet graph TUI on top of ``fleet_tui_model``."""

    CSS = """
#root { height: 1fr; }
#tab-bar { height: 3; }
#main { height: 1fr; }
#workspace { width: 1fr; height: 1fr; }
#graph-row { height: 1fr; }
#machines { width: 28; height: 1fr; }
#queue-hub { width: 36; height: 1fr; }
#tasks { width: 1fr; height: 1fr; }
#detail-scroll { width: 46; height: 1fr; border-left: solid $surface-lighten-2; }
#detail-content { width: 1fr; height: auto; padding: 0 1; }
#status-bar { height: 1; padding: 0 1; color: $text-muted; }

ProjectTabButton {
    width: auto;
    height: 3;
    min-width: 5;
    padding: 0 1;
    border: solid $surface-lighten-2;
    content-align: center middle;
}
ProjectTabButton:hover { background: $boost; border: solid $primary; }
ProjectTabButton:focus { background: $boost; border: solid $accent; }
ProjectTabButton.active { background: $primary; border: solid $accent; }

MachineBox {
    width: 1fr;
    height: auto;
    border: solid $surface-lighten-2;
    margin-bottom: 1;
}
.machine-header { width: 1fr; height: 1; color: $text-muted; }
AgentNode { width: 1fr; height: 1; }
AgentNode:hover { background: $boost; }
AgentNode:focus { background: $primary; }
AgentNode.selected { background: $accent; }

.col-header { width: 1fr; height: 1; color: $text-muted; }
.queue-counts { width: 1fr; height: auto; }
ArrowChip { width: 1fr; height: 1; }
ArrowChip:hover { background: $boost; }
ArrowChip:focus { background: $primary; }
ArrowChip.selected { background: $accent; }

TaskChip { width: 1fr; height: 2; padding: 0 1; }
TaskChip:hover { background: $boost; }
TaskChip:focus { background: $primary; }
TaskChip.selected { background: $accent; }
"""

    BINDINGS = [
        Binding("q", "quit", "Quit", show=False),
        Binding("p", "cycle_project", "Project", show=False),
        Binding("f", "cycle_filter", "Filter", show=False),
        Binding("a", "apply_ready", "Apply", show=False),
    ]

    def __init__(
        self,
        client,
        projects_file=None,
        settings=None,
        project="all",
        refresh=2.0,
        ascii_only=False,
        apply_fn=None,
        log_reader=None,
        clock=None,
    ):
        super().__init__()
        self.client = client
        self.projects_file = projects_file
        self.settings = settings
        self._active_project = str(project or "all")
        self._state_filter = "all"
        try:
            refresh_value = float(refresh)
        except (TypeError, ValueError):
            refresh_value = 2.0
        if not refresh_value > 0:
            refresh_value = 2.0
        # NOTE: keep this off ``self.refresh`` -- that name is Textual's
        # ``App.refresh()`` method and must stay callable.
        self.refresh_interval = refresh_value
        self.ascii_only = bool(ascii_only)
        self.apply_fn = apply_fn
        self.log_reader = log_reader
        self.clock = clock
        self.graph_state = {
            "projects": ["all"],
            "active_project": self._active_project,
            "state_filter": self._state_filter,
            "counts": {},
            "machines": [],
            "arrows": [],
            "tasks": [],
            "now": 0.0,
        }
        self.selected = None
        self._all_summaries = {}
        self._all_machines = []
        self._tasks_raw = []
        self._runners_raw = []
        self._projects_raw = []
        self._tab_names = None
        self._frame = 0
        self._apply_result = None
        # Two-step apply confirmation: (task_id, armed_at) or None, plus the
        # in-flight guard so a second apply can never be started from the UI.
        self._armed_apply = None
        self._apply_in_flight = False
        self._apply_in_flight_task = None
        self._detail_plain = ""
        self._status_text = ""
        self._rebuild_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public attributes
    # ------------------------------------------------------------------

    @property
    def active_project(self) -> str:
        return self._active_project

    @active_project.setter
    def active_project(self, value) -> None:
        self._active_project = str(value or "all")

    @property
    def state_filter(self) -> str:
        return self._state_filter

    @state_filter.setter
    def state_filter(self, value) -> None:
        self._state_filter = str(value or "all")

    def detail_text(self) -> str:
        """Plain text currently rendered in the side detail panel."""
        renderable = None
        try:
            renderable = self.query_one("#detail-content", Static).renderable
        except Exception:
            renderable = None
        if renderable is None:
            return self._detail_plain
        if isinstance(renderable, str):
            return renderable
        plain = getattr(renderable, "plain", None)
        if isinstance(plain, str):
            return plain
        try:
            return str(renderable)
        except Exception:
            return self._detail_plain

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="root"):
            yield Horizontal(id="tab-bar")
            with Horizontal(id="main"):
                with Vertical(id="workspace"):
                    with Horizontal(id="graph-row"):
                        yield VerticalScroll(id="machines")
                        yield Vertical(id="queue-hub")
                        yield VerticalScroll(id="tasks")
                with VerticalScroll(id="detail-scroll"):
                    yield Static(Text("Nothing selected."), id="detail-content")
            yield Static(Text(""), id="status-bar")

    async def on_mount(self) -> None:
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._on_refresh_timer)
        self.set_interval(0.25, self._on_animation_timer)
        # Insurance: make sure the first data load happens even if this
        # handler's awaited rebuild is somehow not observed by the test.
        # Never schedule a timer with a non-positive interval (ZeroDivisionError
        # inside textual's Timer); run the first load after the next refresh.
        self.call_after_refresh(self._on_refresh_timer)
        await self._rebuild()

    # ------------------------------------------------------------------
    # Timers
    # ------------------------------------------------------------------

    def _on_refresh_timer(self) -> None:
        # Schedule the async data refresh; safe whether or not Textual
        # awaits coroutine timer callbacks.
        try:
            asyncio.get_running_loop().create_task(self._rebuild())
        except RuntimeError:
            pass

    def _on_animation_timer(self) -> None:
        # Update existing ArrowChip widgets in place; never remount here.
        self._frame += 1
        for chip in self.query(ArrowChip):
            try:
                chip.render_frame(self._frame)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Data refresh / rebuild (single guarded async path)
    # ------------------------------------------------------------------

    def _now(self) -> float:
        if self.clock is not None:
            try:
                return float(self.clock())
            except Exception:
                pass
        return time.time()

    def _set_status(self, text) -> None:
        self._status_text = _clean(text)
        try:
            self.query_one("#status-bar", Static).update(Text(self._status_text))
        except Exception:
            pass

    async def _rebuild(self) -> None:
        async with self._rebuild_lock:
            try:
                await self._do_rebuild()
            except Exception as exc:
                self._set_status("rebuild error: %s" % (exc,))

    async def _do_rebuild(self) -> None:
        now = self._now()
        tasks, runners, projects = [], [], []
        errors = []
        client = self.client
        if client is not None:
            calls = (
                ("status", getattr(client, "status", None), "tasks"),
                ("runners", getattr(client, "list_runners", None), "runners"),
                ("projects", getattr(client, "list_projects", None), "projects"),
            )
            for label, fn, target in calls:
                if not callable(fn):
                    continue
                try:
                    value = await asyncio.to_thread(fn)
                except Exception as exc:
                    errors.append("%s failed: %s" % (label, exc))
                    continue
                if target == "tasks":
                    tasks = list(value or [])
                elif target == "runners":
                    runners = list(value or [])
                else:
                    projects = list(value or [])
        if not projects:
            projects = self._read_projects_file()
        self._tasks_raw = tasks
        self._runners_raw = runners
        self._projects_raw = projects
        self.graph_state = fleet_tui_model.build_graph_state(
            tasks,
            runners,
            projects,
            project=self._active_project,
            state_filter=self._state_filter,
            now=now,
        )
        all_state = fleet_tui_model.build_graph_state(
            tasks, runners, projects, project="all", state_filter="all", now=now
        )
        self._all_summaries = {
            summary.get("id"): summary for summary in all_state.get("tasks") or []
        }
        self._all_machines = list(all_state.get("machines") or [])

        used = set()
        names = list(self.graph_state.get("projects") or ["all"])
        try:
            tab_bar = self.query_one("#tab-bar")
        except Exception:
            tab_bar = None
        if tab_bar is not None:
            if names != self._tab_names:
                # Rebuild the tab bar only when the project set changes.
                self._tab_names = names
                tabs = [
                    ProjectTabButton(
                        name, id=_unique_id("tab-" + sanitize_id(name), used)
                    )
                    for name in names
                ]
                await _remove_children(tab_bar)
                await _mount(tab_bar, tabs)
            for tab in self.query(ProjectTabButton):
                tab.set_class(tab.project_name == self._active_project, "active")

        await self._rebuild_container("#machines", self._build_machines(used))
        await self._rebuild_container("#queue-hub", self._build_queue(used))
        await self._rebuild_container("#tasks", self._build_tasks(used))

        if errors:
            self._set_status("refresh error: " + "; ".join(errors))
        else:
            state = self.graph_state
            self._set_status(
                "project=%s filter=%s tasks=%d arrows=%d runners=%d refresh=%.1fs%s"
                % (
                    self._active_project,
                    self._state_filter,
                    len(state.get("tasks") or []),
                    len(state.get("arrows") or []),
                    len(state.get("machines") or []),
                    self.refresh_interval,
                    " ascii" if self.ascii_only else "",
                )
            )
        self._highlight_selection()
        await self._render_detail()

    async def _rebuild_container(self, selector, widgets) -> None:
        try:
            container = self.query_one(selector)
        except Exception:
            return
        await _remove_children(container)
        await _mount(container, widgets)

    def _build_machines(self, used):
        widgets = []
        for machine in self.graph_state.get("machines") or []:
            box_id = _unique_id("machine-" + sanitize_id(machine.get("runner")), used)
            widgets.append(
                MachineBox(machine, ascii_only=self.ascii_only, used=used, id=box_id)
            )
        return widgets

    def _build_queue(self, used):
        counts = self.graph_state.get("counts") or {}
        lines = ["QUEUE"]
        for status in fleet_tui_model.COUNTED_STATUSES:
            lines.append("%-15s %d" % (status, int(counts.get(status, 0) or 0)))
        widgets = [Static(Text("\n".join(lines)), classes="queue-counts")]
        widgets.append(Static(Text("ARROWS"), classes="col-header"))
        for arrow in self.graph_state.get("arrows") or []:
            chip_id = _unique_id("arrow-" + sanitize_id(arrow.get("task_id")), used)
            widgets.append(ArrowChip(arrow, ascii_only=self.ascii_only, id=chip_id))
        return widgets

    def _build_tasks(self, used):
        summaries = self.graph_state.get("tasks") or []
        widgets = [Static(Text("TASKS (%d)" % len(summaries)), classes="col-header")]
        for summary in summaries:
            chip_id = _unique_id("task-" + sanitize_id(summary.get("id")), used)
            widgets.append(TaskChip(summary, ascii_only=self.ascii_only, id=chip_id))
        return widgets

    def _highlight_selection(self) -> None:
        for chip in self.query(".selectable"):
            chip.set_class(False, "selected")
        widget_id = (self.selected or {}).get("widget_id")
        if widget_id:
            try:
                self.query_one("#" + widget_id).set_class(True, "selected")
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Selection + detail panel
    # ------------------------------------------------------------------

    async def set_project(self, name) -> None:
        self._active_project = str(name or "all")
        await self._rebuild()

    async def select_task(self, task_id, widget_id=None) -> None:
        selection = {"kind": "task", "task_id": task_id, "widget_id": widget_id}
        if selection != self.selected:
            self._disarm_apply()
        self.selected = selection
        self._highlight_selection()
        await self._render_detail()

    async def select_agent(self, runner, provider, widget_id=None) -> None:
        selection = {
            "kind": "agent",
            "runner": runner,
            "provider": provider,
            "widget_id": widget_id,
        }
        if selection != self.selected:
            self._disarm_apply()
        self.selected = selection
        self._highlight_selection()
        await self._render_detail()

    async def _render_detail(self) -> None:
        text = "\n".join(self._detail_lines())
        self._detail_plain = text
        try:
            content = self.query_one("#detail-content", Static)
        except Exception:
            return
        content.update(Text(text))

    def _detail_lines(self):
        selected = self.selected
        if not selected:
            lines = [
                "Nothing selected.",
                "",
                "Click a project tab, agent slot, arrow, or task chip.",
                "Keys: p project, f filter, a apply ready, q quit.",
            ]
        elif selected.get("kind") == "agent":
            lines = self._agent_lines(selected.get("runner"), selected.get("provider"))
        else:
            lines = self._task_lines(selected.get("task_id"))
        # Every line can carry submitter-controlled text (task spec,
        # verdict_reason, last_feedback, live log lines, task ids, runner
        # names): strip terminal control characters before rendering.
        return [_clean(line) for line in lines]

    def _agent_lines(self, runner, provider):
        machine = None
        slot = None
        for candidate in self._all_machines:
            if candidate.get("runner") == runner:
                machine = candidate
                for candidate_slot in candidate.get("slots") or []:
                    if candidate_slot.get("provider") == provider:
                        slot = candidate_slot
        info = fleet_tui_model.provider_info(provider, ascii_only=self.ascii_only)
        machine = machine or {}
        slot = slot or {}
        lines = [
            "agent: %s:%s" % (runner, provider),
            "model: %s (%s) %s" % (info["label"], info["brand"], info["color"]),
            "arch: %s" % (machine.get("arch") or "?"),
            "online: %s paused: %s health_ok: %s"
            % (
                bool(machine.get("online")),
                bool(machine.get("paused")),
                bool(machine.get("health_ok")),
            ),
            "role: %s" % (slot.get("role") or "idle"),
            "slot status: %s" % (slot.get("status") or "-"),
            "task: %s" % (slot.get("task_id") or "-"),
            "attempt: %s" % (slot.get("attempt_id") or "-"),
            "elapsed: %s" % _fmt_duration(slot.get("elapsed_s")),
        ]
        task_id = slot.get("task_id")
        if task_id:
            lines.append("")
            lines.extend(
                self._task_lines(task_id, attempt_id=slot.get("attempt_id"))
            )
        return lines

    def _task_lines(self, task_id, attempt_id=None):
        summary = self._all_summaries.get(task_id)
        if summary is None:
            raw = None
            for task in self._tasks_raw:
                if (task or {}).get("id") == task_id:
                    raw = task
                    break
            if raw is None:
                return ["task %s: not found" % (task_id,)]
            state = fleet_tui_model.build_graph_state(
                [raw],
                self._runners_raw,
                self._projects_raw,
                project="all",
                state_filter="all",
                now=self._now(),
            )
            summaries = state.get("tasks") or []
            summary = summaries[0] if summaries else {}
        lines = [
            "task: %s" % summary.get("id"),
            "project: %s" % summary.get("project"),
            "status: %s" % summary.get("status"),
            "spec: %s" % (summary.get("task") or ""),
            "paths: %s" % (summary.get("paths") or ""),
            "acceptance: %s" % (summary.get("acceptance") or ""),
            "revisions: %s" % summary.get("revisions"),
        ]
        for role in ("worker", "reviewer"):
            runner = summary.get("%s_runner" % role)
            provider = summary.get("%s_provider" % role)
            duration = _fmt_duration(summary.get("%s_duration_s" % role))
            if provider:
                info = fleet_tui_model.provider_info(
                    provider, ascii_only=self.ascii_only
                )
                model = " %s[%s]" % (info["label"], info["color"])
            else:
                model = ""
            lines.append(
                "%s: %s / %s%s (%s)"
                % (role, runner or "-", provider or "-", model, duration)
            )
        verdict = summary.get("verdict")
        reason = summary.get("verdict_reason")
        verdict_line = "verdict: %s" % (verdict or "-")
        if reason:
            verdict_line = "%s - %s" % (verdict_line, reason)
        lines.append(verdict_line)
        lines.append("last_feedback: %s" % (summary.get("last_feedback") or "-"))
        if self._apply_result and self._apply_result[0] == task_id:
            _, rc, output = self._apply_result
            output_text = str(output or "").strip()
            last_line = output_text.splitlines()[-1] if output_text else ""
            lines.append("apply: rc=%s %s" % (rc, last_line))
        if attempt_id is None:
            attempts = summary.get("attempts") or []
            if attempts:
                latest = max(
                    attempts,
                    key=lambda attempt: float((attempt or {}).get("started") or 0.0),
                )
                attempt_id = latest.get("id")
        lines.append("log tail (attempt %s):" % (attempt_id or "-"))
        log_lines = self._log_lines(task_id, attempt_id)
        if log_lines:
            lines.extend(log_lines[-40:])
        else:
            lines.append("(no log output)")
        return lines

    def _log_lines(self, task_id, attempt_id):
        if self.log_reader is not None:
            try:
                lines = self.log_reader(task_id, attempt_id)
                return [str(line) for line in (lines or [])]
            except Exception:
                pass
        try:
            return [
                str(line)
                for line in fleet_tui_model.read_live_log_tail(task_id, attempt_id)
            ]
        except Exception:
            return []

    # ------------------------------------------------------------------
    # Keyboard actions
    # ------------------------------------------------------------------

    def action_quit(self) -> None:
        self.exit(0)

    async def action_cycle_project(self) -> None:
        projects = list((self.graph_state or {}).get("projects") or ["all"])
        if not projects:
            projects = ["all"]
        if self._active_project not in projects:
            projects.insert(0, self._active_project)
        index = projects.index(self._active_project)
        self._active_project = projects[(index + 1) % len(projects)]
        await self._rebuild()

    async def action_cycle_filter(self) -> None:
        filters = list(fleet_tui_model.STATE_FILTERS)
        if self._state_filter in filters:
            index = filters.index(self._state_filter)
        else:
            index = -1
        self._state_filter = filters[(index + 1) % len(filters)]
        await self._rebuild()

    def _disarm_apply(self) -> None:
        """Clear any pending (unconfirmed) apply arming."""
        self._armed_apply = None

    def _armed_apply_task(self):
        """The armed task id, or ``None`` when not armed (or expired after 5s)."""
        armed = self._armed_apply
        if armed is None:
            return None
        task_id, armed_at = armed
        if self._now() - armed_at >= 5.0:
            self._disarm_apply()
            return None
        return task_id

    async def action_apply_ready(self) -> None:
        if self._apply_in_flight:
            # An apply is already running off the event loop; extra keystrokes
            # must not start a second one.
            self._set_status(
                "apply: already applying %s" % (self._apply_in_flight_task,)
            )
            return
        task_id = None
        selected = self.selected or {}
        if selected.get("kind") == "task":
            task_id = selected.get("task_id")
        elif selected.get("kind") == "agent":
            for machine in self._all_machines:
                if machine.get("runner") == selected.get("runner"):
                    for slot in machine.get("slots") or []:
                        if slot.get("provider") == selected.get("provider") and slot.get(
                            "task_id"
                        ):
                            task_id = slot.get("task_id")
        summary = self._all_summaries.get(task_id) if task_id else None
        if summary is None:
            self._disarm_apply()
            self._set_status("apply: no task selected")
            return
        if summary.get("status") != "ready":
            self._disarm_apply()
            self._set_status(
                "apply: %s is %s (not ready)" % (task_id, summary.get("status"))
            )
            return
        if self._armed_apply_task() == task_id:
            # Second press on the same armed task: confirmed, run the apply.
            self._disarm_apply()
            await self._run_apply(task_id)
            return
        # First press only arms the apply and shows what would be applied.
        self._armed_apply = (task_id, self._now())
        project = summary.get("project") or "-"
        self._set_status(
            "armed apply: project %s task %s - press a again to apply %s"
            % (project, task_id, task_id)
        )

    async def _run_apply(self, task_id) -> None:
        """Run the (confirmed) apply off the event loop, then report the result."""
        self._apply_in_flight = True
        self._apply_in_flight_task = task_id
        self._set_status("applying %s ..." % (task_id,))
        fn = self.apply_fn if self.apply_fn is not None else self._default_apply
        try:
            result = await asyncio.to_thread(fn, task_id)
        except Exception as exc:
            rc, output = 1, "apply error: %s" % (exc,)
        else:
            if isinstance(result, tuple) and len(result) == 2:
                rc, output = result
            else:
                rc, output = 0, "" if result is None else str(result)
        finally:
            self._apply_in_flight = False
            self._apply_in_flight_task = None
        self._apply_result = (task_id, rc, output)
        output_text = str(output or "").strip()
        short = output_text.splitlines()[-1] if output_text else ""
        if len(short) > 60:
            short = short[:57] + "..."
        self._set_status("apply %s -> rc=%s %s" % (task_id, rc, short))
        await self._render_detail()

    def _default_apply(self, task_id):
        """Apply a ready task via ``queue_apply.apply`` without real stdio."""
        import queue_apply

        settings = self.settings
        queue = getattr(settings, "url", None) if settings is not None else None
        token_file = (
            getattr(settings, "token_file", None) if settings is not None else None
        )
        projects = self.projects_file or (
            getattr(settings, "projects_file", None) if settings is not None else None
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = queue_apply.apply(
            task_id,
            queue=queue,
            token_file=token_file,
            projects=projects,
            stdout=stdout,
            stderr=stderr,
        )
        output = stdout.getvalue()
        err = stderr.getvalue()
        if err:
            output = (output + "\n" + err).strip() if output else err
        return (rc, output)

    # ------------------------------------------------------------------
    # Misc helpers
    # ------------------------------------------------------------------

    def _read_projects_file(self):
        path = self.projects_file
        if not path and self.settings is not None:
            path = getattr(self.settings, "projects_file", None)
        if not path:
            return []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            return []
        if isinstance(data, dict):
            data = data.get("projects") or []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, (dict, str))]


def run_tui(
    client,
    projects_file=None,
    settings=None,
    project="all",
    refresh=2.0,
    ascii_only=False,
) -> int:
    """Run the interactive fleet TUI; returns 0 once the app exits."""
    app = FleetTuiApp(
        client=client,
        projects_file=projects_file,
        settings=settings,
        project=project,
        refresh=refresh,
        ascii_only=ascii_only,
    )
    app.run()
    return 0
