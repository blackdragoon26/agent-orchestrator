"""The GPU machine's state on the dashboard: on, off or busy.

The pure helpers decide the words from the runner rows alone, so they are
tested without a screen.  The pilot test then reads the *mounted* ``#status``
widget: the line has to reach the screen on the refresh that brings the
change in, not on some later unrelated repaint, and it has to stay absent
when no GPU machine is registered at all.
"""

import asyncio
import shutil
import tempfile
import unittest

import fleet_tui_model

import test_fleet_tui as base

fleet_tui = base.fleet_tui
HAVE_TEXTUAL = base.HAVE_TEXTUAL


def _gpu_runner(online=True, **extra):
    """The GPU box's row as the queue sends it, with ``extra`` on top."""
    runner = {
        "runner": "gpu-laptop",
        "arch": "amd64",
        "online": online,
        "paused": False,
        "providers": ["vibe"],
        "roles": ["work"],
        "tags": ["gpu"],
        "opt_in_tags": ["gpu"],
        "health": {"ok": True},
        "task_id": None,
        "attempt_id": None,
        "projects": {"agent-orchestrator": ["work"]},
        "load1": 0.0,
        "cpu_count": 8,
        "mem_available_mb": 8192,
        "mem_total_mb": 16384,
    }
    runner.update(extra)
    return runner


def _cpu_runner():
    return {
        "runner": "worker1",
        "arch": "arm64",
        "online": True,
        "paused": False,
        "providers": ["vibe"],
        "roles": ["work", "review"],
        "tags": [],
        "opt_in_tags": [],
        "health": {"ok": True},
        "task_id": None,
        "attempt_id": None,
        "projects": {"agent-orchestrator": ["work", "review"]},
        "load1": 0.5,
        "cpu_count": 4,
        "mem_available_mb": 12288,
        "mem_total_mb": 16384,
    }


def _running_task(task_id="t-gpu", project="agent-orchestrator", **extra):
    task = {
        "id": task_id,
        "project": project,
        "status": "running",
        "task": "train the thing",
        "paths": "train.py",
        "acceptance": "",
        "revisions": 0,
        "last_feedback": "",
        "attempts": [],
    }
    task.update(extra)
    return task


class TestGpuStatus(unittest.TestCase):
    """``gpu_status`` / ``gpu_status_line``: pure, from the runner rows."""

    def test_no_gpu_runner_says_nothing(self):
        # A fleet without a GPU machine must read exactly as it did before
        # this line existed: no runner tagged, no provider named ``gpu``.
        runners = [_cpu_runner()]
        self.assertEqual(fleet_tui_model.gpu_status(runners), "")
        self.assertEqual(fleet_tui_model.gpu_status_line(runners), "")
        self.assertEqual(fleet_tui_model.gpu_status([]), "")
        self.assertEqual(fleet_tui_model.gpu_status_line(None), "")
        self.assertEqual(fleet_tui_model.gpu_status_line([], tasks=[]), "")

    def test_an_offline_gpu_runner_is_off(self):
        runners = [_cpu_runner(), _gpu_runner(online=False)]
        self.assertEqual(fleet_tui_model.gpu_status(runners), "off")
        self.assertEqual(fleet_tui_model.gpu_status_line(runners), "GPU: off")

    def test_an_online_idle_gpu_runner_is_on(self):
        runners = [_cpu_runner(), _gpu_runner(online=True)]
        self.assertEqual(fleet_tui_model.gpu_status(runners), "on")
        self.assertEqual(fleet_tui_model.gpu_status_line(runners), "GPU: on")

    def test_an_online_gpu_runner_with_a_current_task_is_busy(self):
        runner = _gpu_runner(online=True, current_task="t_1")
        self.assertEqual(fleet_tui_model.gpu_status([runner]), "busy")
        line = fleet_tui_model.gpu_status_line([runner])
        self.assertTrue(line.startswith("GPU: busy"), line)

    def test_an_idle_word_on_the_runner_is_not_busy(self):
        # ``task`` may carry the word the runner uses for "nothing running".
        runner = _gpu_runner(online=True, task="idle")
        self.assertEqual(fleet_tui_model.gpu_status([runner]), "on")

    def test_a_running_task_on_the_gpu_runner_is_busy(self):
        runner = _gpu_runner(online=True)
        tasks = [_running_task(worker_runner="gpu-laptop")]
        self.assertEqual(fleet_tui_model.gpu_status([runner], tasks), "busy")
        # one running GPU task: its project is worth naming
        self.assertEqual(
            fleet_tui_model.gpu_status_line([runner], tasks),
            "GPU: busy (agent-orchestrator)")

    def test_a_running_task_pinned_to_the_gpu_tag_is_busy(self):
        runner = _gpu_runner(online=True)
        tasks = [_running_task(require_tags=["gpu"])]
        self.assertEqual(fleet_tui_model.gpu_status([runner], tasks), "busy")
        self.assertTrue(
            fleet_tui_model.gpu_status_line([runner], tasks).startswith("GPU: busy"))

    def test_a_finished_task_on_the_gpu_runner_is_not_busy(self):
        runner = _gpu_runner(online=True)
        tasks = [_running_task(status="reviewing", worker_runner="gpu-laptop")]
        self.assertEqual(fleet_tui_model.gpu_status([runner], tasks), "on")
        self.assertEqual(fleet_tui_model.gpu_status_line([runner], tasks), "GPU: on")

    def test_a_running_task_on_another_machine_is_not_busy(self):
        runner = _gpu_runner(online=True)
        tasks = [_running_task(worker_runner="worker1")]
        self.assertEqual(fleet_tui_model.gpu_status([runner], tasks), "on")

    def test_the_gpu_tag_is_found_through_any_of_its_fields(self):
        for field in ("tags", "opt_in_tags", "providers"):
            runner = _cpu_runner()
            runner[field] = ["GPU"]
            self.assertEqual(
                fleet_tui_model.gpu_status_line([runner]), "GPU: on", field)

    def test_the_tag_is_read_from_json_text_and_plain_text_too(self):
        # The same row arrives as raw JSON text from an older server and from
        # the snapshot cache, and as a bare word from a hand-built dict.
        for value in ('["gpu", "big"]', "gpu", "gpu,big", "GPU big"):
            runner = _cpu_runner()
            runner["tags"] = value
            self.assertEqual(
                fleet_tui_model.gpu_status_line([runner]), "GPU: on", value)
        # nothing readable is simply no tag, never an exception
        for value in ("", "{oops", None, 7, {"x": 1}, ["nope"]):
            runner = _cpu_runner()
            runner["tags"] = value
            self.assertEqual(fleet_tui_model.gpu_status_line([runner]), "", value)

    def test_status_and_state_stand_in_for_a_missing_online_flag(self):
        runner = _gpu_runner()
        del runner["online"]
        runner["status"] = "offline"
        self.assertEqual(fleet_tui_model.gpu_status([runner]), "off")
        runner["status"] = "dead"
        self.assertEqual(fleet_tui_model.gpu_status([runner]), "off")
        del runner["status"]
        runner["state"] = "ready"
        self.assertEqual(fleet_tui_model.gpu_status([runner]), "on")

    def test_one_online_gpu_runner_is_enough_to_be_on(self):
        runners = [_gpu_runner(online=False),
                   dict(_gpu_runner(online=True, runner="gpu-desktop"))]
        self.assertEqual(fleet_tui_model.gpu_status(runners), "on")


class _GpuClient(base._FakeClient):
    """The fake queue client with a programmable GPU runner row."""

    def __init__(self, gpu_runner=None, now=2000.0):
        super().__init__(now=now)
        self.gpu_runner = gpu_runner

    def list_runners(self):
        runners = [dict(row) for row in self._runners
                   if row.get("runner") != "gpu-laptop"]
        if self.gpu_runner is not None:
            runners.append(dict(self.gpu_runner))
        return runners


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestGpuStatusOnTheDashboard(unittest.TestCase):
    """The GPU state on the mounted ``#status`` line."""

    NOW = 2000.0

    def _app(self, client):
        cache_dir = tempfile.mkdtemp(prefix="gpu-tui-cache-")
        self.addCleanup(shutil.rmtree, cache_dir, True)
        return fleet_tui.FleetTuiApp(
            client=client,
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: self.NOW,
            cache_dir=cache_dir,
        )

    @staticmethod
    def _status(app):
        return base._widget_plain(app.query_one("#status"))

    def test_off_then_on_then_busy_is_painted_as_it_changes(self):
        async def _run():
            client = _GpuClient(_gpu_runner(online=False), now=self.NOW)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("GPU: off", self._status(app))
                self.assertEqual(app._gpu_status_rendered, "GPU: off")

                # the box boots: the next refresh repaints the line
                client.gpu_runner = _gpu_runner(online=True)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("GPU: on", self._status(app))
                self.assertNotIn("GPU: off", self._status(app))
                self.assertEqual(app._gpu_status_rendered, "GPU: on")

                # it picks up a task: the line says busy, not just on
                client.gpu_runner = _gpu_runner(online=True, current_task="t_1")
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("GPU: busy", self._status(app))
                self.assertNotIn("GPU: on", self._status(app))
                self.assertEqual(app._gpu_status_rendered, "GPU: busy")

                # and it goes away again
                client.gpu_runner = _gpu_runner(online=False)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("GPU: off", self._status(app))

        asyncio.run(_run())

    def test_a_running_task_on_the_gpu_runner_paints_busy(self):
        async def _run():
            client = _GpuClient(_gpu_runner(online=True), now=self.NOW)
            client._tasks = list(client._tasks) + [
                _running_task(worker_runner="gpu-laptop")]
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertIn("GPU: busy", self._status(app))

        asyncio.run(_run())

    def test_no_gpu_runner_leaves_the_line_exactly_as_it_was(self):
        async def _run():
            client = _GpuClient(None, now=self.NOW)
            app = self._app(client)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                await app._rebuild()
                await pilot.pause(0.05)
                self.assertNotIn("GPU", self._status(app))
                self.assertEqual(app._gpu_status_rendered, "")
                self.assertEqual(
                    fleet_tui_model.gpu_status_line(
                        app._runners_raw, app._tasks_raw), "")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
