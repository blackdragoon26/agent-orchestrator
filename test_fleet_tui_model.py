import json
import os
import tempfile
import unittest
from pathlib import Path

import fleet_tui_model as model


def _sample_data(now=2000.0):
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
            "task": "Add runner pool support",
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
                    "started": now - 45.0,
                    "ended": None,
                    "verdict": None,
                }
            ],
        },
        {
            "id": "t-rev",
            "project": "agent-orchestrator",
            "status": "reviewing",
            "task": "Fix preflight cgroup memory",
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
                    "started": now - 180.0,
                    "ended": now - 60.0,
                    "verdict": None,
                },
                {
                    "id": "review_111111111111",
                    "kind": "review",
                    "runner": "vivobook",
                    "provider": "antigravity",
                    "status": "launching",
                    "started": now - 55.0,
                    "ended": None,
                    "verdict": None,
                },
            ],
        },
        {
            "id": "t-ready",
            "project": "fleet-src",
            "status": "ready",
            "task": "Add cost guard counters",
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
                    "ended": now - 150.0,
                    "verdict": {"verdict": "pass", "reason": "clean"},
                },
            ],
        },
    ]
    return tasks, runners


class TestFleetTuiModel(unittest.TestCase):
    def test_provider_info_icons_and_ascii_fallback(self):
        for raw, brand in (("claude", "anthropic"), ("vibe", "mistral"), ("antigravity", "gemini")):
            nerd = model.provider_info(raw, ascii_only=False)
            plain = model.provider_info(raw, ascii_only=True)
            self.assertEqual(nerd["brand"], brand)
            self.assertEqual(plain["brand"], brand)
            self.assertTrue(nerd["color"].startswith("#"))
            self.assertTrue(all(ord(ch) < 128 for ch in plain["icon"]), plain)
            self.assertNotEqual(nerd["icon"], "")

    def test_provider_info_badge_glyphs(self):
        # single-cell badge glyphs: ◆ mistral, ✦ gemini, ✳ claude, ? unknown
        badges = {
            "vibe": "◆",
            "mistral": "◆",
            "antigravity": "✦",
            "gemini": "✦",
            "claude": "✳",
            "anthropic": "✳",
            "something-else": "?",
            None: "?",
        }
        for raw, badge in badges.items():
            info = model.provider_info(raw, ascii_only=False)
            self.assertEqual(info["badge"], badge, raw)
            self.assertEqual(len(info["badge"]), 1, raw)
            plain = model.provider_info(raw, ascii_only=True)
            self.assertTrue(all(ord(ch) < 128 for ch in plain["badge"]), plain)
            self.assertEqual(len(plain["badge"]), 1, plain)

    def test_provider_info_tags(self):
        # the readable tag: canonical short name per brand, else the raw
        # provider lowercased and clipped to 6 chars
        tags = {
            "vibe": "vibe",
            "mistral": "vibe",
            "antigravity": "gemini",
            "agy": "gemini",
            "gemini": "gemini",
            "claude": "claude",
            "anthropic": "claude",
            "Something-Else": "someth",
            "zed": "zed",
            None: "?",
            "": "?",
        }
        for raw, expected in tags.items():
            info = model.provider_info(raw, ascii_only=False)
            self.assertEqual(info["tag"], expected, raw)
            self.assertLessEqual(len(info["tag"]), 6, raw)
            self.assertTrue(all(ord(ch) < 128 for ch in info["tag"]), raw)
            plain = model.provider_info(raw, ascii_only=True)
            self.assertEqual(plain["tag"], expected, raw)
            # the pre-existing keys are untouched
            for key in ("brand", "label", "color", "icon", "badge"):
                self.assertIn(key, info)

    def test_machine_state_words(self):
        self.assertEqual(model.machine_state_words(None), ["offline"])
        self.assertEqual(model.machine_state_words({"online": False}), ["offline"])
        self.assertEqual(
            model.machine_state_words({"online": True, "health_ok": True}),
            ["online", "healthy", "idle"],
        )
        self.assertEqual(
            model.machine_state_words({"online": True, "health_ok": False, "paused": True}),
            ["online", "degraded", "paused"],
        )
        machine = {
            "online": True,
            "health_ok": True,
            "slots": [{"role": "idle"}, {"role": "worker"}],
        }
        self.assertEqual(model.machine_state_words(machine), ["online", "healthy", "writing"])
        machine2 = {"online": True, "health_ok": True, "slots": [{"role": "review"}]}
        self.assertEqual(model.machine_state_words(machine2), ["online", "healthy", "reviewing"])
        # an explicit slot picks that slot's role
        self.assertEqual(
            model.machine_state_words(machine2, slot={"role": "worker"}),
            ["online", "healthy", "writing"],
        )
        self.assertEqual(
            model.machine_state_words(machine2, slot={"role": "idle"}),
            ["online", "healthy", "idle"],
        )

    def test_last_finished_newest_first_and_limited(self):
        def summary(tid, status, age):
            return {"id": tid, "status": status, "age_s": age}

        summaries = [
            summary("a", "running", 10),
            summary("b", "cancelled", 700),
            summary("c", "applied", 300),
            summary("d", "ready", 100),
            summary("e", "dropped", 50),
            summary("f", "rejected", 200),
            summary("g", "done", 400),
            summary("h", "queued", 5),
            summary("i", "cancelled", None),
        ]
        got = model.last_finished(summaries, 5)
        self.assertEqual([t["id"] for t in got], ["e", "d", "f", "c", "g"])
        self.assertEqual([t["id"] for t in model.last_finished(summaries, 3)], ["e", "d", "f"])
        self.assertEqual(model.last_finished(summaries, 0), [])
        self.assertEqual(model.last_finished([], 5), [])
        self.assertEqual(model.last_finished(None), [])
        # tasks without an age sort last
        self.assertEqual(model.last_finished(summaries, 99)[-1]["id"], "i")
        # active states are never "finished"
        self.assertNotIn("a", [t["id"] for t in model.last_finished(summaries, 99)])
        self.assertNotIn("h", [t["id"] for t in model.last_finished(summaries, 99)])

    def test_state_dots_and_words(self):
        self.assertEqual(model.state_dot("running"), "●")
        self.assertEqual(model.state_dot("ready"), "●")
        self.assertEqual(model.state_dot("reviewing"), "◐")
        self.assertEqual(model.state_dot("queued"), "◐")
        self.assertEqual(model.state_dot("review_pending"), "◐")
        self.assertEqual(model.state_dot("escalated"), "!")
        self.assertEqual(model.state_dot("rejected"), "!")
        self.assertEqual(model.state_dot("cancelled"), "○")
        self.assertEqual(model.state_dot("running", ascii_only=True), "*")
        self.assertEqual(model.state_dot("reviewing", ascii_only=True), "%")
        self.assertEqual(model.state_dot("escalated", ascii_only=True), "!")
        self.assertEqual(model.state_dot("nope"), "?")
        self.assertEqual(model.state_word("running"), "writing")
        self.assertEqual(model.state_word("reviewing"), "reviewing")
        self.assertEqual(model.state_word("review_pending"), "pending")
        self.assertEqual(model.state_word("escalated"), "escalated")
        self.assertEqual(model.state_word("weird"), "weird")

    def test_metrics_bars_from_runner_metrics(self):
        machine = {
            "runner": "vivobook",
            "load1": 2.0,
            "cpu_count": 8,
            "mem_available_mb": 2048,
            "mem_total_mb": 16384,
        }
        bars = model.metrics_bars(machine, cells=5)
        # load 2/8 = 0.25 -> 1 of 5 filled; mem used 14336/16384 = 0.875 -> 4 of 5
        self.assertEqual(bars["load"], {"filled": 1, "cells": 5, "frac": 0.25})
        self.assertEqual(bars["mem"]["filled"], 4)
        self.assertEqual(bars["mem"]["cells"], 5)
        self.assertAlmostEqual(bars["mem"]["frac"], 0.875)

    def test_metrics_bars_missing_or_partial_metrics(self):
        self.assertEqual(
            model.metrics_bars({}), {"load": None, "mem": None, "disk": None}
        )
        self.assertEqual(
            model.metrics_bars(None), {"load": None, "mem": None, "disk": None}
        )
        # load without cpu_count -> unknown load bar, mem still works
        bars = model.metrics_bars({"load1": 3.0, "mem_total_mb": 1000, "mem_available_mb": 250})
        self.assertIsNone(bars["load"])
        self.assertEqual(bars["mem"]["filled"], 4)  # 750/1000 = 0.75 -> 3.75 -> 4
        # health-dict fallback (older runners only sent it inside health)
        bars = model.metrics_bars({"health": {"load1": 4.0, "cpu_count": 4}})
        self.assertEqual(bars["load"]["filled"], 5)
        self.assertIsNone(bars["mem"])

    def test_machines_carry_runner_metrics(self):
        tasks, runners = _sample_data()
        runners[0]["load1"] = 1.5
        runners[0]["cpu_count"] = 8
        runners[0]["mem_available_mb"] = 4096
        runners[0]["mem_total_mb"] = 32768
        state = model.build_graph_state(tasks, runners, now=2000.0)
        machine = [m for m in state["machines"] if m["runner"] == "vivobook"][0]
        self.assertEqual(machine["load1"], 1.5)
        self.assertEqual(machine["cpu_count"], 8)
        self.assertEqual(machine["mem_available_mb"], 4096)
        self.assertEqual(machine["mem_total_mb"], 32768)
        bars = model.metrics_bars(machine)
        self.assertEqual(bars["load"]["filled"], 1)  # 1.5/8 = 0.1875 -> 0.94 -> 1
        self.assertEqual(bars["mem"]["filled"], 4)  # 28672/32768 = 0.875 -> 4.375 -> 4
        # a runner without metrics has no keys and grey bars
        machine2 = [m for m in state["machines"] if m["runner"] == "mac"][0]
        self.assertNotIn("load1", machine2)
        self.assertEqual(
            model.metrics_bars(machine2), {"load": None, "mem": None, "disk": None}
        )

    def test_visible_tasks_are_numbered_and_arrows_carry_labels(self):
        tasks, runners = _sample_data()
        state = model.build_graph_state(tasks, runners, project="all", now=2000.0)
        self.assertEqual([t["number"] for t in state["tasks"]], [1, 2, 3])
        arrows = {a["task_id"]: a for a in state["arrows"]}
        # short ids label the arrow with the id itself; long ids with the number
        self.assertEqual(arrows["t-write"]["number"], 1)
        self.assertEqual(arrows["t-write"]["label"], "t-write")
        self.assertEqual(arrows["t-rev"]["number"], 2)
        self.assertEqual(arrows["t-rev"]["label"], "t-rev")
        long_id = "t-" + "x" * 40
        extra = dict(tasks[0])
        extra["id"] = long_id
        state2 = model.build_graph_state(tasks + [extra], runners, project="all", now=2000.0)
        arrow = [a for a in state2["arrows"] if a["task_id"] == long_id][0]
        self.assertEqual(arrow["number"], 4)
        self.assertEqual(arrow["label"], "4")  # never a truncated id (…liad)

    def test_project_tabs_and_filtering(self):
        tasks, runners = _sample_data()
        projects = model.extract_projects(tasks, runners, [{"name": "alpha"}])
        self.assertEqual(projects[0], "all")
        for expected in ("agent-orchestrator", "fleet-src", "Myprod", "alpha", "sandbox"):
            self.assertIn(expected, projects)

        ao_state = model.build_graph_state(tasks, runners, project="agent-orchestrator", now=2000.0)
        self.assertEqual([t["id"] for t in ao_state["tasks"]], ["t-write", "t-rev"])
        self.assertEqual(ao_state["counts"]["running"], 1)
        self.assertEqual(ao_state["counts"]["reviewing"], 1)
        self.assertEqual(ao_state["counts"].get("ready", 0), 0)

        ready_only = model.build_graph_state(tasks, runners, project="all", state_filter="ready", now=2000.0)
        self.assertEqual([t["id"] for t in ready_only["tasks"]], ["t-ready"])

    def test_a_multi_repo_project_is_one_sidebar_tab(self):
        """Every repository of one project folds into that project's one line."""
        projects = [{
            "name": "p4lang", "repo": "/r/p4lang", "url": None,
            "kind": "remote", "ready": True, "conversations": 0,
            "repos": [{"name": "p4lang", "path": "/r/p4lang"},
                      {"name": "p4lang-p4c", "path": "/r/p4lang-p4c"}],
        }]
        tasks = [
            {"id": "t-a", "project": "p4lang", "status": "running"},
            {"id": "t-b", "project": "p4lang-p4c", "status": "reviewing"},
        ]
        runners = [{"runner": "vivobook", "projects": {"p4lang-p4c": ["work"]}}]
        self.assertEqual(model.project_groups(projects),
                         {"p4lang": "p4lang", "p4lang-p4c": "p4lang"})
        names = model.extract_projects(tasks, runners, projects)
        self.assertEqual(names, ["all", "p4lang"])
        state = model.build_graph_state(tasks, runners, projects, project="p4lang",
                                        now=2000.0)
        self.assertEqual([t["id"] for t in state["tasks"]], ["t-a", "t-b"])
        self.assertEqual(state["counts"]["running"], 1)
        self.assertEqual(state["counts"]["reviewing"], 1)
        # a single-repo project still maps to itself, with no repos list at all
        single = [{"name": "fleet-src", "repo": "/r/fleet"}]
        self.assertEqual(model.project_groups(single), {"fleet-src": "fleet-src"})
        self.assertEqual(model.group_project("fleet-src",
                                             model.project_groups(single)),
                         "fleet-src")
        self.assertEqual(model.group_project("p4lang-p4c", None), "p4lang-p4c")

    def test_cockpit_records_merge_into_the_queue_registry(self):
        queue = [{"name": "p4lang-p4c", "path": "/r/p4c"}, {"name": "solo", "path": "/r/solo"}]
        cockpit = [{"name": "p4lang", "repos": [{"name": "p4lang-p4c", "path": "/r/p4c"}]},
                   {"name": "solo", "repos": None}]
        merged = model.merge_projects(queue, cockpit)
        self.assertEqual([entry["name"] for entry in merged], ["p4lang-p4c", "solo", "p4lang"])
        self.assertEqual(merged[2]["repos"][0]["name"], "p4lang-p4c")
        # a queue entry and a cockpit record of the same name stay one entry
        self.assertEqual([entry["name"] for entry in merged].count("solo"), 1)

    def test_split_urls_accepts_newlines_commas_and_spaces(self):
        text = ("https://github.com/p4lang/p4c\n"
                "https://github.com/p4lang/behavioral-model, "
                "https://github.com/p4lang/PI  https://github.com/p4lang/p4c")
        self.assertEqual(model.split_urls(text),
                         ["https://github.com/p4lang/p4c",
                          "https://github.com/p4lang/behavioral-model",
                          "https://github.com/p4lang/PI"])
        self.assertEqual(model.split_urls(""), [])
        self.assertEqual(model.split_urls("  \n "), [])

    def test_step_durations_verdict_and_animated_arrows(self):
        tasks, runners = _sample_data(now=2000.0)
        state = model.build_graph_state(tasks, runners, project="all", now=2000.0)
        by_id = {t["id"]: t for t in state["tasks"]}
        self.assertAlmostEqual(by_id["t-rev"]["worker_duration_s"], 120.0, places=1)
        self.assertAlmostEqual(by_id["t-rev"]["review_duration_s"], 55.0, places=1)
        self.assertEqual(by_id["t-ready"]["verdict"], "pass")
        self.assertEqual(by_id["t-ready"]["verdict_reason"], "clean")

        arrows = {a["task_id"]: a for a in state["arrows"]}
        self.assertEqual(arrows["t-write"]["kind"], "writing")
        self.assertEqual(arrows["t-rev"]["kind"], "reviewing")
        self.assertTrue(arrows["t-rev"]["cross_model"])

        # Animation frames visibly advance for writing and reviewing arrows
        rev_frames = {model.animate_arrow_text(arrows["t-rev"], f, ascii_only=False) for f in range(6)}
        write_frames = {model.animate_arrow_text(arrows["t-write"], f, ascii_only=False) for f in range(4)}
        self.assertGreaterEqual(len(rev_frames), 3)
        self.assertGreaterEqual(len(write_frames), 2)
        plain_frame = model.animate_arrow_text(arrows["t-rev"], 1, ascii_only=True)
        self.assertTrue(all(ord(ch) < 128 for ch in plain_frame), plain_frame)

    def test_read_live_log_tail_reads_local_attempt_log_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            att = Path(tmp) / "attempts" / "worker_222222222222"
            att.mkdir(parents=True)
            (att / "output.log").write_text("\n".join(f"line {i}" for i in range(100)), encoding="utf-8")
            tail = model.read_live_log_tail("t-write", "worker_222222222222", home_dirs=[tmp], max_lines=10)
            self.assertEqual(len(tail), 10)
            self.assertEqual(tail[-1], "line 99")


class TestStateAge(unittest.TestCase):
    """``state_since`` / ``age_s``: the relative age of the task's current state.

    ``state_since`` is the first set value in preference order: the last
    attempt's ``ended``, the last attempt's ``started``, the task's
    ``last_activity``, the task's ``created`` (missing/zero are skipped);
    ``age_s = now - state_since`` is never negative.
    """

    NOW = 2000.0

    def _summary(self, task, now=None):
        state = model.build_graph_state(
            [task], [], project="all", state_filter="all",
            now=self.NOW if now is None else now,
        )
        return state["tasks"][0]

    def test_ended_wins_over_started_last_activity_and_created(self):
        task = {
            "id": "t1", "status": "ready", "created": 100.0, "last_activity": 150.0,
            "attempts": [
                {"id": "w", "kind": "worker", "started": 1800.0, "ended": 1900.0},
                {"id": "r", "kind": "review", "started": 1950.0, "ended": 1990.0},
            ],
        }
        summary = self._summary(task)
        self.assertEqual(summary["state_since"], 1990.0)
        self.assertEqual(summary["age_s"], 10.0)

    def test_started_used_when_last_attempt_has_no_ended(self):
        task = {
            "id": "t2", "status": "running", "created": 100.0, "last_activity": 150.0,
            "attempts": [{"id": "w", "kind": "worker", "started": 1960.0, "ended": None}],
        }
        summary = self._summary(task)
        self.assertEqual(summary["state_since"], 1960.0)
        self.assertEqual(summary["age_s"], 40.0)

    def test_zero_ended_is_skipped_for_started(self):
        task = {
            "id": "t3", "status": "running", "created": 100.0, "last_activity": 150.0,
            "attempts": [{"id": "w", "kind": "worker", "started": 1700.0, "ended": 0}],
        }
        summary = self._summary(task)
        self.assertEqual(summary["state_since"], 1700.0)
        self.assertEqual(summary["age_s"], 300.0)

    def test_last_activity_used_when_attempt_timestamps_are_zero(self):
        task = {
            "id": "t4", "status": "queued", "created": 100.0, "last_activity": 1800.0,
            "attempts": [{"id": "w", "kind": "worker", "started": 0, "ended": 0}],
        }
        summary = self._summary(task)
        self.assertEqual(summary["state_since"], 1800.0)
        self.assertEqual(summary["age_s"], 200.0)

    def test_created_alone_still_yields_an_age(self):
        task = {"id": "t5", "status": "queued", "created": 1000.0, "attempts": []}
        summary = self._summary(task)
        self.assertEqual(summary["state_since"], 1000.0)
        self.assertEqual(summary["age_s"], 1000.0)

    def test_no_timestamp_at_all_yields_no_age(self):
        summary = self._summary({"id": "t6", "status": "queued"})
        self.assertIsNone(summary["state_since"])
        self.assertIsNone(summary["age_s"])

    def test_age_s_is_never_negative(self):
        task = {
            "id": "t7", "status": "running", "created": 100.0,
            "attempts": [{"id": "w", "kind": "worker", "started": 2100.0, "ended": None}],
        }
        summary = self._summary(task)
        self.assertEqual(summary["state_since"], 2100.0)
        self.assertEqual(summary["age_s"], 0.0)

    def test_attempt_durations_are_still_reported(self):
        task = {
            "id": "t8", "status": "reviewing", "created": 100.0,
            "attempts": [
                {"id": "w", "kind": "worker", "started": 1820.0, "ended": 1940.0},
                {"id": "r", "kind": "review", "started": 1945.0, "ended": None},
            ],
        }
        summary = self._summary(task)
        self.assertEqual(summary["worker_duration_s"], 120.0)
        self.assertEqual(summary["review_duration_s"], 55.0)
        # the reviewing state began when the review attempt started
        self.assertEqual(summary["state_since"], 1945.0)
        self.assertEqual(summary["age_s"], 55.0)


class TestAppliedLedger(unittest.TestCase):
    """The applied ledger: ``state_word`` flips a ledgered cancelled task to
    ``done``, and ``read_applied_ids`` never breaks on a missing/corrupt file."""

    def test_state_word_done_for_ledgered_cancelled_task(self):
        self.assertEqual(model.state_word("cancelled"), "cancelled")
        self.assertEqual(model.state_word("cancelled", "t-1"), "cancelled")
        self.assertEqual(model.state_word("cancelled", "t-2", {"t-1"}), "cancelled")
        self.assertEqual(model.state_word("cancelled", "t-1", {"t-1"}), "done")
        self.assertEqual(model.state_word("cancelled", "t-1", {"t-1", "t-2"}), "done")
        # every other status keeps its current word, ledgered or not
        for status in ("running", "reviewing", "queued", "ready", "escalated",
                       "rejected", "dropped", "done", "applied", "weird"):
            self.assertEqual(
                model.state_word(status, "t-1", {"t-1"}),
                model.state_word(status),
            )
        self.assertEqual(model.state_word("running", "t-1", {"t-1"}), "writing")

    def test_read_applied_ids_missing_corrupt_and_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.json"
            self.assertEqual(model.read_applied_ids(missing), set())
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not json", encoding="utf-8")
            self.assertEqual(model.read_applied_ids(corrupt), set())
            wrong = Path(tmp) / "wrong.json"
            wrong.write_text('{"applied": [1, 2]}', encoding="utf-8")
            self.assertEqual(model.read_applied_ids(wrong), set())
            good = Path(tmp) / "applied.json"
            good.write_text(
                json.dumps({"applied": {"t-1": {"task_id": "t-1", "at": 1.0, "rc": 0,
                                                "repo": "/x"}}}),
                encoding="utf-8",
            )
            self.assertEqual(model.read_applied_ids(good), {"t-1"})

    def test_applied_ledger_path_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom-ledger.json"
            with _patch_env({model.APPLIED_LEDGER_ENV: str(custom)}):
                self.assertEqual(model.applied_ledger_path(), str(custom))
            with _patch_env({model.APPLIED_LEDGER_ENV: ""}):
                self.assertTrue(
                    model.applied_ledger_path().endswith("applied.json")
                )

    def test_build_graph_state_stamps_applied(self):
        tasks, runners = _sample_data()
        cancelled = dict(tasks[0])
        cancelled["id"] = "t-cancelled"
        cancelled["status"] = "cancelled"
        state = model.build_graph_state(
            tasks + [cancelled], runners, now=2000.0, applied_ids={"t-cancelled"}
        )
        by_id = {t["id"]: t for t in state["tasks"]}
        self.assertTrue(by_id["t-cancelled"]["applied"])
        self.assertFalse(by_id["t-write"]["applied"])
        state2 = model.build_graph_state(tasks + [cancelled], runners, now=2000.0)
        by_id2 = {t["id"]: t for t in state2["tasks"]}
        self.assertFalse(by_id2["t-cancelled"]["applied"])


class TestUsageStrip(unittest.TestCase):
    """The chat usage strip helpers: bar width math, percentage rounding and
    clamping, ASCII vs unicode bars, the exact "not available" quota wording,
    the width-aware composition and the real-source readers (cockpit usage
    fields, current-session context, vibe session files, model catalog cache).
    Pure: no network, no real vibe home."""

    def test_an_unknown_quota_renders_nothing_at_all(self):
        """A quota no source knows is left out, never spelled "not available"."""
        self.assertEqual(model.QUOTA_UNAVAILABLE, "not available")
        self.assertEqual(model.quota_cell("vibe", None), "")
        self.assertEqual(model.quota_cell("vibe", ""), "")
        self.assertEqual(model.quota_cell("vibe", "not-a-number"),
                         "vibe not-a-number")
        self.assertEqual(model.quota_segments({"agy": None, "vibe": None}), [])
        strip = model.usage_strip(1, 1, 100, {"agy": None})
        self.assertNotIn("not available", strip)
        self.assertNotIn("quota", strip)
        self.assertEqual(strip, model.usage_head(1, 1, 100))

    def test_bar_width_is_fixed_and_filled_cells_follow_the_fraction(self):
        self.assertEqual(model.render_bar(42, 100, width=10), "\u2588" * 4 + "\u2591" * 6)
        self.assertEqual(model.render_bar(0, 100, width=10), "\u2591" * 10)
        self.assertEqual(model.render_bar(100, 100, width=10), "\u2588" * 10)
        self.assertEqual(model.render_bar(1, 3, width=10), "\u2588" * 3 + "\u2591" * 7)
        self.assertEqual(model.render_bar(2, 3, width=10), "\u2588" * 7 + "\u2591" * 3)
        self.assertEqual(model.render_bar(5, 100, width=1), "\u2591")
        self.assertEqual(model.render_bar(5, 100, width=0), "")
        for width in (1, 5, 10, 23):
            self.assertEqual(len(model.render_bar(7, 9, width=width)), width)

    def test_bar_clamps_overfull_and_negative_to_the_width(self):
        self.assertEqual(model.render_bar(150, 100, width=10), "\u2588" * 10)
        self.assertEqual(model.render_bar(-5, 100, width=10), "\u2591" * 10)
        self.assertEqual(model.render_bar(10, 10, width=7), "\u2588" * 7)

    def test_bar_renders_unknown_instead_of_guessing(self):
        self.assertEqual(model.render_bar(10, None, width=10), "?" * 10)
        self.assertEqual(model.render_bar(None, 100, width=10), "?" * 10)
        self.assertEqual(model.render_bar(10, 0, width=10), "?" * 10)
        self.assertEqual(model.render_bar(10, -3, width=10), "?" * 10)
        self.assertEqual(model.render_bar(10, "nope", width=4), "?" * 4)

    def test_ascii_bars_use_hash_and_dash_and_stay_ascii(self):
        self.assertEqual(
            model.render_bar(5, 10, width=10, ascii_only=True), "#" * 5 + "-" * 5
        )
        self.assertEqual(model.render_bar(10, None, width=4, ascii_only=True), "?" * 4)
        strip = model.usage_strip(12400, 12400, 200000, {"agy": None},
                                  "agy", ascii_only=True)
        self.assertTrue(strip.isascii())
        self.assertNotIn("\u2588", strip)
        self.assertNotIn("\u2591", strip)

    def test_percent_rounds_to_a_whole_number_and_clamps_0_100(self):
        self.assertEqual(model.percent(42, 100), 42)
        self.assertEqual(model.percent(0, 100), 0)
        self.assertEqual(model.percent(1, 3), 33)
        self.assertEqual(model.percent(2, 3), 67)
        self.assertEqual(model.percent(999, 1000), 100)
        self.assertEqual(model.percent(-5, 100), 0)
        self.assertEqual(model.percent(500, 100), 100)
        self.assertIsNone(model.percent(10, None))
        self.assertIsNone(model.percent(None, 100))
        self.assertIsNone(model.percent(10, 0))
        self.assertIsNone(model.percent("x", 100))

    def test_format_tokens_short_human_form(self):
        self.assertEqual(model.format_tokens(0), "0")
        self.assertEqual(model.format_tokens(999), "999")
        self.assertEqual(model.format_tokens(1000), "1.0k")
        self.assertEqual(model.format_tokens(12400), "12.4k")
        self.assertEqual(model.format_tokens(2500000), "2.5M")
        self.assertEqual(model.format_tokens(None), "?")
        self.assertEqual(model.format_tokens("nope"), "?")
        self.assertEqual(model.format_tokens(-3), "?")

    def test_usage_strip_composes_tokens_ctx_bar_and_quotas(self):
        # only the provider that really reports a figure has a cell
        strip = model.usage_strip(12400, 12400, 200000,
                                  {"agy": "68%", "vibe": None, "claude": None})
        self.assertEqual(
            strip,
            "tokens: 12.4k  ctx [\u2588\u2591\u2591\u2591\u2591\u2591\u2591\u2591\u2591\u2591] 6%"
            "  quota: agy 68%",
        )
        # and a strip with no known quota is just tokens and ctx
        self.assertEqual(
            model.usage_strip(12400, 12400, 200000,
                              {"agy": None, "vibe": None, "claude": None}),
            "tokens: 12.4k  ctx [\u2588\u2591\u2591\u2591\u2591\u2591\u2591\u2591\u2591\u2591] 6%",
        )

    def test_usage_strip_ascii_variant(self):
        strip = model.usage_strip(12400, 12400, 200000, {"agy": "68%"}, "agy",
                                  ascii_only=True)
        self.assertEqual(
            strip, "tokens: 12.4k  ctx [#---------] 6%  quota: agy 68%"
        )
        self.assertTrue(strip.isascii())
        self.assertEqual(
            model.usage_strip(12400, 12400, 200000, {"agy": None}, "agy",
                              ascii_only=True),
            "tokens: 12.4k  ctx [#---------] 6%",
        )

    def test_usage_strip_unknown_window_keeps_tokens_and_marks_bar_unknown(self):
        strip = model.usage_strip(12400, None, None)
        self.assertEqual(strip, "tokens: 12.4k  ctx [??????????] ?%")

    def test_usage_strip_known_window_without_a_context_figure_is_still_unknown(self):
        # the window is known but the current session's usage is not: "?%" is
        # the honest answer -- neither 0% nor 100% would be true
        self.assertEqual(
            model.usage_strip(12400, None, 1048576, {"agy": None}),
            "tokens: 12.4k  ctx [??????????] ?%",
        )

    def test_usage_strip_clamps_an_overfull_context_to_100(self):
        self.assertIn("ctx [" + "\u2588" * 10 + "] 100%",
                      model.usage_strip(10, 5000000, 1000000, {"agy": None}))

    def test_usage_strip_fits_each_tested_terminal_width_on_one_line(self):
        quotas = {"agy": "68%", "vibe": None, "claude": None}
        for line_width in (58, 78, 98, 138):
            with self.subTest(line_width=line_width):
                for tokens, context, window in ((28400, 1000, 1048576),
                                                (None, None, None),
                                                (28400000, 199999, 200000)):
                    line = model.usage_strip(tokens, context, window, quotas,
                                             "agy", line_width=line_width)
                    self.assertLessEqual(len(line), line_width, line)
                    self.assertIn("tokens: ", line)
                    self.assertIn("ctx [", line)
                    self.assertIn("quota: agy", line)
                    self.assertNotIn("not available", line)
                    self.assertNotIn("\n", line)

    def test_usage_strip_keeps_the_active_provider_when_a_provider_exposes_one(self):
        quotas = {"agy": "68%", "vibe": None, "claude": None}
        narrow = model.usage_strip(28400, 1000, 1048576, quotas, "agy",
                                   line_width=58)
        self.assertEqual(narrow, "tokens: 28.4k  ctx [\u2591\u2591\u2591\u2591\u2591"
                                 "\u2591\u2591\u2591\u2591\u2591] 0%  quota: agy 68%")

    def test_quota_segments_degrade_from_every_provider_to_one_word(self):
        # only providers that report a figure appear, so the active provider
        # (vibe, which reports none) is simply absent from every variant
        segments = model.quota_segments({"agy": "68%", "vibe": None,
                                         "claude": "12 left"}, "vibe")
        self.assertEqual(segments[0],
                         "quota: agy 68% \u00b7 claude 12 left")
        self.assertEqual(segments[1], "quota: agy 68%")
        self.assertIn("quota: claude 12 left", segments)
        # with the active provider reporting a figure, the narrow form counts
        # the others instead of naming them
        segments = model.quota_segments({"agy": "68%", "vibe": None,
                                         "claude": "12 left"}, "agy")
        self.assertEqual(segments[1], "quota: agy 68% +1 more")
        self.assertNotIn("quota: not available", segments)
        self.assertNotIn("quota: n/a", segments)
        # every provider unavailable: no quota text at all, at any width
        self.assertEqual(model.quota_segments({"agy": None, "vibe": None},
                                              "vibe"), [])
        self.assertEqual(model.quota_segments({}, "agy"), [])

    def test_quota_segments_match_an_antigravity_key_to_the_active_agy(self):
        # the server may key its map by the long provider name
        self.assertEqual(
            model.quota_segments({"antigravity": "68%", "vibe": None}, "agy")[0],
            "quota: agy 68%",
        )
        self.assertEqual(
            model.quota_segments({"antigravity": "68%"}, "agy")[0],
            "quota: agy 68%",
        )

    def test_a_narrow_strip_shortens_a_real_quota_instead_of_denying_it(self):
        # 60x24 is the narrowest terminal the screen is tested at (58 cells).
        # A real "68% left" must still reach the line: falling through to
        # "not available" would contradict the server.
        quotas = {"agy": "68% left", "vibe": None, "claude": None}
        line = model.usage_strip(28400, 1000, 1048576, quotas, "agy",
                                 line_width=58)
        self.assertLessEqual(len(line), 58, line)
        self.assertIn("68%", line)
        self.assertNotIn("not available", line)
        self.assertNotIn("n/a", line)
        # a long real figure is clipped, never swapped for "not available"
        quotas = {"agy": None, "vibe": "12 requests left", "claude": None}
        line = model.usage_strip(28400, 1000, 1048576, quotas, "vibe",
                                 line_width=58)
        self.assertLessEqual(len(line), 58, line)
        self.assertIn("quota: ", line)
        self.assertNotIn("not available", line)
        self.assertTrue("12" in line or "requests" in line, line)

    def test_quota_cell_renders_a_fraction_as_a_percentage(self):
        self.assertEqual(model.quota_cell("agy", 0.68), "agy 68%")
        self.assertEqual(model.quota_cell("agy", 1), "agy 100%")
        self.assertEqual(model.quota_cell("agy", 0), "agy 0%")
        # not a figure: out of range, a bool, a NaN -> no cell at all
        self.assertEqual(model.quota_cell("agy", 5), "")
        self.assertEqual(model.quota_cell("agy", True), "")
        self.assertEqual(model.quota_cell("agy", float("nan")), "")

    def test_the_thinking_line_is_alive_and_keeps_its_elapsed_time(self):
        """Spinner, elapsed time and step count: the line never looks frozen."""
        turn = {"thinking": True, "started_at": 100.0, "step": 3}
        first = model.thinking_line(turn, now=112.0, index=0)
        self.assertEqual(first, "thinking... (step 3) %s 12s"
                         % model.SPINNER_FRAMES[0])
        # the next tick moves the spinner, not the clock or the step count
        second = model.thinking_line(turn, now=112.0, index=1)
        self.assertNotEqual(first, second)
        self.assertEqual(second, "thinking... (step 3) %s 12s"
                         % model.SPINNER_FRAMES[1])
        # a later repaint counts on, and the step count is the server's
        later = model.thinking_line({"started_at": 100.0, "step": 7},
                                    now=145.0, index=2)
        self.assertEqual(later, "thinking... (step 7) %s 45s"
                         % model.SPINNER_FRAMES[2])
        # before the first step there is no step word at all
        self.assertEqual(
            model.thinking_line({"started_at": 100.0}, now=101.0, index=0),
            "thinking... %s 1s" % model.SPINNER_FRAMES[0])

    def test_the_spinner_wraps_and_has_an_ascii_variant(self):
        self.assertEqual(len(model.SPINNER_FRAMES), 10)
        self.assertEqual(model.spinner_frame(0), model.SPINNER_FRAMES[0])
        self.assertEqual(model.spinner_frame(len(model.SPINNER_FRAMES)),
                         model.SPINNER_FRAMES[0])
        self.assertEqual(model.spinner_frame(-1), model.SPINNER_FRAMES[-1])
        self.assertEqual(model.spinner_frame("nope"), model.SPINNER_FRAMES[0])
        self.assertEqual(model.spinner_frame(0, ascii_only=True), "|")
        line = model.thinking_line({"started_at": 100.0, "step": 2}, now=103.0,
                                   index=1, ascii_only=True)
        self.assertTrue(line.isascii(), line)
        self.assertIn("thinking... (step 2)", line)

    def test_turn_elapsed_prefers_the_servers_own_figure(self):
        self.assertEqual(model.turn_elapsed({"elapsed": 5}, now=100.0), 5.0)
        self.assertEqual(model.turn_elapsed({"started_at": 90.0}, now=100.0), 10.0)
        # a clock that ran backwards is 0, never a negative age
        self.assertEqual(model.turn_elapsed({"started_at": 200.0}, now=100.0), 0.0)
        self.assertIsNone(model.turn_elapsed({}, now=100.0))
        self.assertEqual(model.format_elapsed(8), "8s")
        self.assertEqual(model.format_elapsed(192), "3m12s")
        self.assertEqual(model.format_elapsed(3840), "1h04m")
        self.assertEqual(model.format_elapsed(None), "")

    def test_short_provider_name(self):
        self.assertEqual(model.short_provider_name("antigravity"), "agy")
        self.assertEqual(model.short_provider_name("agy"), "agy")
        self.assertEqual(model.short_provider_name("claude"), "claude")
        self.assertEqual(model.short_provider_name(None), "")

    def test_conversation_tokens_sums_the_message_usage_dicts(self):
        messages = [
            {"role": "you", "text": "hi", "usage": None},
            {"role": "assistant", "text": "a",
             "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}},
            {"role": "assistant", "text": "b",
             "usage": {"input_tokens": 20, "output_tokens": 7, "total_tokens": 27}},
        ]
        self.assertEqual(model.conversation_tokens({}, messages), 42)

    def test_conversation_tokens_prefers_the_record_field_and_falls_back_to_io(self):
        conv = {"id": "c1", "usage": {"input_tokens": 100, "output_tokens": 23}}
        self.assertEqual(model.conversation_tokens(conv, []), 123)
        self.assertEqual(
            model.conversation_tokens({"tokens_used": 9}, [{"usage": {"total_tokens": 5}}]), 9
        )
        self.assertIsNone(model.conversation_tokens({}, []))
        self.assertIsNone(model.conversation_tokens({}, [{"usage": None}]))
        self.assertIsNone(model.conversation_tokens(None, None))
        self.assertIsNone(model.conversation_tokens({"usage": "junk"}, []))
        # the cockpit writes total_tokens 0 for "missing or unusable" too, so a
        # zero falls through instead of masking the transcript's real figures
        self.assertEqual(
            model.conversation_tokens({"total_tokens": 0}, [{"usage": {"total_tokens": 5}}]), 5
        )
        self.assertIsNone(model.conversation_tokens({"total_tokens": 0}, []))

    def test_current_session_messages_starts_after_the_last_marker(self):
        messages = [
            {"role": "user", "text": "one"},
            {"role": "assistant", "text": "a", "usage": {"input_tokens": 900}},
            {"role": "system", "text": "started a fresh session"},
            {"role": "user", "text": "two"},
            {"role": "assistant", "text": "b", "usage": {"input_tokens": 50}},
        ]
        self.assertEqual([m["text"] for m in model.current_session_messages(messages)],
                         ["two", "b"])
        # a rollover that left no marker row we can see: which rows are the
        # current session is unknowable, so none of them is used
        self.assertEqual(model.current_session_messages(messages[:2], generation=1), [])
        self.assertEqual(len(model.current_session_messages(messages[:2])), 2)

    def test_a_mid_session_system_notice_is_not_a_session_boundary(self):
        # A fallback notice ("agy is out of quota, switched to Mistral") is a
        # system row inside the current session. Cutting there would throw the
        # session's own turns away and report no context at all.
        messages = [
            {"role": "assistant", "text": "old", "usage": {"input_tokens": 40000}},
            {"role": "system", "text": "started a fresh session"},
            {"role": "assistant", "text": "new", "usage": {"input_tokens": 900}},
            {"role": "system", "text": "provider agy is unavailable - switched"},
            {"role": "assistant", "text": "again", "usage": {"input_tokens": 950}},
        ]
        self.assertEqual([m["text"] for m in model.current_session_messages(messages)],
                         ["new", "provider agy is unavailable - switched", "again"])
        self.assertEqual(model.latest_input_tokens(messages), 950)
        self.assertEqual(model.session_context_tokens({}, messages), 950)

    def test_latest_input_tokens_is_the_current_session_only(self):
        messages = [
            {"role": "assistant", "text": "old", "usage": {"input_tokens": 90000}},
            {"role": "system", "text": "started a fresh session"},
            {"role": "assistant", "text": "new", "usage": {"input_tokens": 700}},
        ]
        self.assertEqual(model.latest_input_tokens(messages), 700)
        # the rolled-over session's 90000 is never the answer, and a tail with
        # no marker row of its own says nothing after a rollover
        self.assertIsNone(model.latest_input_tokens(messages[2:], generation=1))
        self.assertEqual(model.latest_input_tokens(messages, generation=1), 700)
        self.assertIsNone(model.latest_input_tokens(messages[:1], generation=1))
        self.assertIsNone(model.latest_input_tokens([{"role": "assistant", "usage": None}]))
        self.assertIsNone(model.latest_input_tokens(None))

    def test_session_context_tokens_uses_the_current_session_never_the_total(self):
        messages = [
            {"role": "assistant", "text": "old", "usage": {"input_tokens": 90000}},
            {"role": "system", "text": "started a fresh session"},
            {"role": "assistant", "text": "new", "usage": {"input_tokens": 700}},
        ]
        conv = {"id": "c1", "total_tokens": 999000, "session_tokens": 700}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(model.session_context_tokens(conv, messages, vibe_home=tmp),
                             700)
            # no turn of the current session yet: its own spend answers
            self.assertEqual(
                model.session_context_tokens({"id": "c2", "session_tokens": 4000},
                                             [], vibe_home=tmp), 4000)
            # neither: the vibe session meta of the conversation's own session
            # id, when this host has one. The files are keyed by SESSION id, not
            # by conversation id.
            session = Path(tmp, "logs", "session", "unified", "sess-9")
            session.mkdir(parents=True)
            (session / "meta.json").write_text(json.dumps({"context_tokens": 12345}))
            self.assertEqual(
                model.session_context_tokens({"id": "c3", "session_id": "sess-9"},
                                             [], vibe_home=tmp), 12345)
            # a record with no session id never reads a file named by its id
            self.assertIsNone(
                model.session_context_tokens({"id": "sess-9"}, [], vibe_home=tmp))
            # after a rollover those files describe a session that is gone
            self.assertIsNone(
                model.session_context_tokens({"id": "c3", "session_id": "sess-9",
                                              "session_generation": 1},
                                             [], vibe_home=tmp))
            # nothing real anywhere: unknown, never the total
            self.assertIsNone(model.session_context_tokens({"id": "c4",
                                                             "total_tokens": 999000},
                                                            [], vibe_home=tmp))

    def test_read_model_context_window_from_the_catalog_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = {"abc": {"payload": {"models": [
                {"id": "mistral-large-4-0", "aliases": ["mistral-large-4"],
                 "max_context_length": 1048576},
                {"id": "other-model", "aliases": [], "max_context_length": 262144},
            ]}}}
            Path(tmp, "model_catalog_cache.json").write_text(json.dumps(cache))
            self.assertEqual(
                model.read_model_context_window("mistral-large-4-0", vibe_home=tmp), 1048576
            )
            # alias match, case-insensitive
            self.assertEqual(
                model.read_model_context_window("Mistral-Large-4", vibe_home=tmp), 1048576
            )
            self.assertEqual(model.read_model_context_window("other-model", vibe_home=tmp), 262144)
            self.assertIsNone(model.read_model_context_window("nope", vibe_home=tmp))
            self.assertIsNone(model.read_model_context_window("", vibe_home=tmp))
            # a home without a cache is unknown, never a guess
            empty = os.path.join(tmp, "empty")
            os.mkdir(empty)
            self.assertIsNone(
                model.read_model_context_window("mistral-large-4-0", vibe_home=empty)
            )

    def test_read_vibe_session_tokens_and_model_for_a_conversation_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp, "logs", "session", "unified", "c1")
            session.mkdir(parents=True)
            (session / "meta.json").write_text(json.dumps({
                "session_id": "c1",
                "context_tokens": 94537,
                "config": {"active_model": "mistral-large-4-0"},
            }))
            self.assertEqual(model.read_vibe_session_tokens("c1", vibe_home=tmp), 94537)
            self.assertEqual(
                model.read_vibe_session_model("c1", vibe_home=tmp), "mistral-large-4-0"
            )
            self.assertIsNone(model.read_vibe_session_tokens("c-missing", vibe_home=tmp))
            self.assertIsNone(model.read_vibe_session_model("c-missing", vibe_home=tmp))
            self.assertIsNone(model.read_vibe_session_tokens("", vibe_home=tmp))
            # a path escape attempt is refused
            self.assertIsNone(model.read_vibe_session_tokens("../escape", vibe_home=tmp))
            self.assertIsNone(model.read_vibe_session_tokens("a/b", vibe_home=tmp))

    def test_session_model_resolves_the_window_through_the_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp, "logs", "session", "unified", "c1")
            session.mkdir(parents=True)
            (session / "meta.json").write_text(json.dumps(
                {"config": {"model_name": "mistral-large-4"}}
            ))
            Path(tmp, "model_catalog_cache.json").write_text(json.dumps(
                {"h": {"payload": {"models": [
                    {"id": "mistral-large-4-0", "aliases": ["mistral-large-4"],
                     "max_context_length": 1048576},
                ]}}}
            ))
            model_name = model.read_vibe_session_model("c1", vibe_home=tmp)
            self.assertEqual(model_name, "mistral-large-4")
            self.assertEqual(
                model.read_model_context_window(model_name, vibe_home=tmp), 1048576
            )


class _patch_env:
    """Minimal os.environ patcher (unittest.mock is imported lazily above)."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.saved = {}

    def __enter__(self):
        for key, value in self.mapping.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key in self.mapping:
            if self.saved[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = self.saved[key]
        return False


class TestPooledAttempts(unittest.TestCase):
    """Item 1: a pooled runner shows one slot row per live attempt."""

    NOW = 2000.0

    def _runner(self, providers=("vibe",)):
        return {
            "runner": "worker1",
            "arch": "arm64",
            "online": True,
            "paused": False,
            "providers": list(providers),
            "roles": ["work", "review"],
            "health": {"ok": True},
        }

    def _task(self, task_id, attempt_id, started, status="running", kind="worker"):
        return {
            "id": task_id,
            "project": "agent-orchestrator",
            "status": status,
            "attempts": [
                {
                    "id": attempt_id,
                    "kind": kind,
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "launching",
                    "started": started,
                    "ended": None,
                }
            ],
        }

    def test_two_live_attempts_of_one_runner_and_provider_keep_two_rows(self):
        tasks = [
            self._task("t-second", "worker_22223333aaaa", self.NOW - 30.0),
            self._task("t-first", "worker_11114444bbbb", self.NOW - 90.0),
        ]
        state = model.build_graph_state(
            tasks, [self._runner()], project="all", now=self.NOW
        )
        machine = state["machines"][0]
        self.assertEqual(len(machine["slots"]), 2)
        self.assertEqual(
            [slot["task_id"] for slot in machine["slots"]], ["t-first", "t-second"]
        )
        # both rows are the same provider, told apart by the attempt suffix
        self.assertEqual({slot["provider"] for slot in machine["slots"]}, {"vibe"})
        labels = [slot["attempt_label"] for slot in machine["slots"]]
        self.assertEqual(labels, ["bbbb", "aaaa"])
        self.assertEqual(len({slot["agent_id"] for slot in machine["slots"]}), 2)
        self.assertEqual(
            [slot["role"] for slot in machine["slots"]], ["worker", "worker"]
        )

    def test_attempt_suffixes_grow_until_they_differ(self):
        self.assertEqual(
            model._attempt_labels(["worker_aa11", "worker_bb11"]), ["aa11", "bb11"]
        )
        # the last four characters collide: the suffix grows, never repeats
        self.assertEqual(
            model._attempt_labels(["worker_99991111", "review_00001111"]),
            ["91111", "01111"],
        )
        self.assertEqual(
            model._attempt_labels(["aaa_1111", "bbb_1111"]), ["a_1111", "b_1111"]
        )
        self.assertEqual(model._attempt_labels(["worker_1111"]), ["1111"])
        self.assertEqual(model._attempt_labels(["", ""]), ["1", "2"])
        # a fallback ordinal that a tail already uses must not collide with
        # it: the rows of one pool always carry distinct labels
        self.assertEqual(model._attempt_labels(["2", ""]), ["2", "#2"])
        self.assertEqual(model._attempt_labels(["2", "2"]), ["2", "#2"])
        self.assertEqual(model._attempt_labels(["", "2"]), ["1", "2"])
        for case in (["2", ""], ["2", "2"], ["", ""], ["", "1"]):
            labels = model._attempt_labels(case)
            self.assertEqual(len(set(labels)), len(labels), (case, labels))

    def test_arrows_name_the_exact_pooled_slot(self):
        tasks = [
            self._task("t-second", "worker_22223333aaaa", self.NOW - 30.0),
            self._task("t-first", "worker_11114444bbbb", self.NOW - 90.0),
        ]
        state = model.build_graph_state(
            tasks, [self._runner()], project="all", now=self.NOW
        )
        slot_ids = {slot["agent_id"] for slot in state["machines"][0]["slots"]}
        self.assertEqual(slot_ids, {"worker1:vibe:bbbb", "worker1:vibe:aaaa"})
        arrows = {arrow["task_id"]: arrow for arrow in state["arrows"]}
        self.assertEqual(arrows["t-first"]["from_agent"], "worker1:vibe:bbbb")
        self.assertEqual(arrows["t-second"]["from_agent"], "worker1:vibe:aaaa")
        # every arrow points at a row that really exists on the machine box
        for arrow in state["arrows"]:
            self.assertIn(arrow["from_agent"], slot_ids)

    def test_review_arrows_name_the_exact_pooled_slot(self):
        """A pooled reviewer row is the arrow's target, not ``runner:provider``."""

        def reviewing(task_id, worker_id, review_id, started):
            return {
                "id": task_id,
                "project": "agent-orchestrator",
                "status": "reviewing",
                "attempts": [
                    {
                        "id": worker_id,
                        "kind": "worker",
                        "runner": "worker1",
                        "provider": "vibe",
                        "status": "done",
                        "started": started - 60.0,
                        "ended": started - 10.0,
                    },
                    {
                        "id": review_id,
                        "kind": "review",
                        "runner": "worker1",
                        "provider": "vibe",
                        "status": "launching",
                        "started": started,
                        "ended": None,
                    },
                ],
            }

        tasks = [
            reviewing("t-one", "worker_one11111", "review_one14444", self.NOW - 30.0),
            reviewing("t-two", "worker_two22222", "review_two23333", self.NOW - 20.0),
        ]
        state = model.build_graph_state(
            tasks, [self._runner()], project="all", now=self.NOW
        )
        slot_ids = {slot["agent_id"] for slot in state["machines"][0]["slots"]}
        # one live row per reviewing attempt, both of them reviewers
        self.assertEqual(len(slot_ids), 2)
        arrows = {arrow["task_id"]: arrow for arrow in state["arrows"]}
        self.assertEqual(len(arrows), 2)
        self.assertNotEqual(arrows["t-one"]["to_agent"], arrows["t-two"]["to_agent"])
        for arrow in state["arrows"]:
            self.assertIn(arrow["to_agent"], slot_ids)
            self.assertTrue(arrow["to_agent"].startswith("worker1:vibe:"))
            # the writer attempt has already ended: no live writer row, so the
            # arrow keeps the plain id and the canvas attaches it to the first
            # row of that pool (a prefix match, never a dropped arrow)
            self.assertEqual(arrow["from_agent"], "worker1:vibe")
            self.assertTrue(
                any(slot_id.startswith("worker1:vibe:") for slot_id in slot_ids)
            )

    def test_runner_active_attempts_payload_is_not_a_second_source(self):
        """The task list owns the rows; the runner's own payload never adds one."""
        runner = self._runner()
        runner["active_attempts"] = [
            {"attempt_id": "worker_11114444", "task_id": "t-first",
             "kind": "worker", "provider": "vibe", "started": self.NOW - 90.0},
            # a stale/unknown attempt the queue does not show as live
            {"attempt_id": "worker_99990000", "task_id": "t-gone",
             "kind": "worker", "provider": "vibe", "started": self.NOW - 5.0},
        ]
        tasks = [
            self._task("t-first", "worker_11114444", self.NOW - 90.0),
            self._task("t-second", "worker_22223333", self.NOW - 30.0),
        ]
        state = model.build_graph_state(tasks, [runner], project="all", now=self.NOW)
        slots = state["machines"][0]["slots"]
        # exactly one row per live attempt of the visible tasks, no duplicates
        self.assertEqual([slot["task_id"] for slot in slots], ["t-first", "t-second"])
        self.assertEqual(len({slot["agent_id"] for slot in slots}), 2)

    def test_single_attempt_per_runner_is_unchanged(self):
        single = model.build_graph_state(
            [self._task("t-one", "worker_77778888", self.NOW - 10.0)],
            [self._runner(("vibe", "antigravity"))],
            project="all",
            now=self.NOW,
        )
        slots = single["machines"][0]["slots"]
        # provider order is kept, one row each, exactly as before pooling
        self.assertEqual(
            [(slot["provider"], slot["role"]) for slot in slots],
            [("vibe", "worker"), ("antigravity", "idle")],
        )
        self.assertNotIn("attempt_label", slots[0])
        self.assertEqual(slots[0]["agent_id"], "worker1:vibe")
        # the plain shape (no live attempt at all) is untouched too
        idle = model.build_graph_state(
            [], [self._runner(("vibe",))], project="all", now=self.NOW
        )
        self.assertEqual(
            [slot["role"] for slot in idle["machines"][0]["slots"]], ["idle"]
        )
        self.assertNotIn("attempt_label", idle["machines"][0]["slots"][0])

    def test_pooled_attempts_never_hide_the_last_finished_task(self):
        finished = {
            "id": "t-done",
            "project": "agent-orchestrator",
            "status": "done",
            "attempts": [
                {
                    "id": "worker_5555ffff",
                    "kind": "worker",
                    "runner": "worker1",
                    "provider": "vibe",
                    "status": "done",
                    "started": self.NOW - 400.0,
                    "ended": self.NOW - 300.0,
                }
            ],
        }
        tasks = [
            self._task("t-first", "worker_11114444", self.NOW - 90.0),
            self._task("t-second", "worker_22223333", self.NOW - 30.0),
            finished,
        ]
        state = model.build_graph_state(
            tasks, [self._runner()], project="all", now=self.NOW
        )
        self.assertEqual(len(state["machines"][0]["slots"]), 2)
        # the finished attempt is not a live slot; it is the last-finished row
        finished_rows = model.last_finished(
            [model._task_summary(task, self.NOW) for task in tasks], 5
        )
        self.assertEqual([row["id"] for row in finished_rows], ["t-done"])


class TestTaskWorkFolder(unittest.TestCase):
    """Blocking 2: a task's own ``workdir`` / ``repo`` reach the summary."""

    NOW = 2000.0

    def _task(self):
        return {
            "id": "t-wd",
            "project": "unregistered-project",
            "status": "reviewing",
            "created": 100.0,
            "workdir": "/home/me/worktrees/part2a",
            "attempts": [
                {"id": "w1", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "done",
                 "started": self.NOW - 200.0, "ended": self.NOW - 100.0},
                {"id": "r1", "kind": "review", "runner": "vivobook",
                 "provider": "vibe", "status": "done",
                 "started": self.NOW - 90.0, "ended": self.NOW - 60.0,
                 "repo": "~/checkouts/other"},
            ],
        }

    def test_the_payload_field_wins_and_an_attempt_fills_the_gap(self):
        summary = model._task_summary(self._task(), self.NOW)
        # the task payload's workdir, and the review attempt's repo
        self.assertEqual(summary["workdir"], "/home/me/worktrees/part2a")
        self.assertEqual(summary["repo"], "~/checkouts/other")

    def test_the_task_payload_beats_any_attempt_and_blanks_are_ignored(self):
        task = self._task()
        task["repo"] = "  spaced-repo  "
        summary = model._task_summary(task, self.NOW)
        self.assertEqual(summary["repo"], "spaced-repo")
        task["workdir"] = "   "
        task["attempts"][0]["workdir"] = "/from/the/attempt"
        summary = model._task_summary(task, self.NOW)
        self.assertEqual(summary["workdir"], "/from/the/attempt")

    def test_nothing_recorded_stays_none(self):
        summary = model._task_summary({"id": "t-nil", "attempts": []}, self.NOW)
        self.assertIsNone(summary["workdir"])
        self.assertIsNone(summary["repo"])


class TestReservedAllProject(unittest.TestCase):
    """Item 2: a project named ``all`` never collides with the all tab."""

    def _tasks(self):
        return [
            {"id": "t-every", "project": "myprod", "status": "running",
             "attempts": []},
            {"id": "t-all", "project": "all", "status": "running",
             "attempts": []},
            {"id": "t-all-done", "project": "all", "status": "ready",
             "attempts": []},
        ]

    def test_the_two_tabs_are_distinguishable_and_filter_their_own_rows(self):
        tasks = self._tasks()
        projects = model.extract_projects(tasks, [])
        self.assertEqual(projects, ["all", "all (project)", "myprod"])
        self.assertEqual(model.project_label("all"), model.ALL_PROJECT_LABEL)
        self.assertEqual(model.project_label("myprod"), "myprod")
        self.assertEqual(model.project_name("all (project)"), "all")

        every = model.build_graph_state(tasks, [], project="all", now=2000.0)
        self.assertEqual(
            [task["id"] for task in every["tasks"]], ["t-every", "t-all", "t-all-done"]
        )
        self.assertEqual(every["active_project"], "all")

        real = model.build_graph_state(
            tasks, [], project="all (project)", now=2000.0
        )
        self.assertEqual([task["id"] for task in real["tasks"]], ["t-all", "t-all-done"])
        self.assertEqual(real["counts"]["running"], 1)
        self.assertEqual(real["counts"]["ready"], 1)
        self.assertEqual(real["active_project"], "all (project)")
        self.assertEqual(real["projects"], projects)

        other = model.build_graph_state(tasks, [], project="myprod", now=2000.0)
        self.assertEqual([task["id"] for task in other["tasks"]], ["t-every"])

    def test_filter_tasks_resolves_the_reserved_label(self):
        tasks = self._tasks()
        self.assertEqual(
            [t["id"] for t in model.filter_tasks(tasks, project="all")],
            ["t-every", "t-all", "t-all-done"],
        )
        self.assertEqual(
            [t["id"] for t in model.filter_tasks(tasks, project="all (project)")],
            ["t-all", "t-all-done"],
        )
        # the label never leaks into the task filter itself
        self.assertEqual(model.project_name("all"), "all")
        self.assertEqual(
            model.project_name(model.ALL_PROJECT_LABEL), model.ALL_PROJECT
        )

    def test_the_running_tab_and_its_old_active_name_select_the_same_rows(self):
        """The visible tabs are running/recent/all; ``active`` still works."""
        tasks = [
            {"id": "q", "project": "p", "status": "queued"},
            {"id": "r", "project": "p", "status": "running"},
            {"id": "rev", "project": "p", "status": "reviewing"},
            {"id": "pend", "project": "p", "status": "review_pending"},
            {"id": "esc", "project": "p", "status": "escalated"},
            {"id": "ready", "project": "p", "status": "ready"},
            {"id": "done", "project": "p", "status": "done"},
        ]
        for name in ("running", "active"):
            self.assertEqual(
                [t["id"] for t in model.filter_tasks(tasks, state_filter=name)],
                ["q", "r", "rev", "pend"],
                name,
            )
        # one definition only: the tab and the badge set are the same set, and
        # a task the fleet stopped working on is never in it
        self.assertNotIn("escalated", model.ACTIVE_STATES)
        self.assertEqual(
            model.ACTIVE_STATES,
            frozenset({"queued", "running", "reviewing", "review_pending"}),
        )
        for finished in ("escalated", "rejected", "failed", "applied", "cancelled"):
            self.assertNotIn(finished, model.ACTIVE_STATES)
        # the ``status:`` form is the way to one exact status, ``running`` too
        self.assertEqual(
            [t["id"] for t in model.filter_tasks(tasks, state_filter="status:running")],
            ["r"],
        )
        self.assertEqual(
            [t["id"] for t in model.filter_tasks(tasks, state_filter="status:escalated")],
            ["esc"],
        )
        # an explicit status filter still selects a finished task
        self.assertEqual(
            [t["id"] for t in model.filter_tasks(tasks, state_filter="escalated")],
            ["esc"],
        )
        self.assertEqual(model.exact_status_filter("status:running"), "running")
        self.assertIsNone(model.exact_status_filter("running"))
        self.assertIsNone(model.exact_status_filter("status:"))
        self.assertEqual(model.STATE_TABS, ("running", "recent", "all"))
        self.assertEqual(model.normalize_state_filter("active"), "running")
        self.assertEqual(model.normalize_state_filter("ACTIVE"), "running")
        self.assertEqual(model.normalize_state_filter(""), "all")
        self.assertEqual(model.normalize_state_filter("ready"), "ready")

    def test_finished_states_are_never_active(self):
        """escalated/rejected/failed/applied/cancelled are excluded from the
        ``running`` tab (and its ``active`` alias), still selectable by their
        own status filter, and ``applied`` is counted like every other state."""
        tasks = [
            {"id": "q", "project": "p", "status": "queued"},
            {"id": "r", "project": "p", "status": "running"},
            {"id": "rev", "project": "p", "status": "reviewing"},
            {"id": "pend", "project": "p", "status": "review_pending"},
            {"id": "esc", "project": "p", "status": "escalated"},
            {"id": "rej", "project": "p", "status": "rejected"},
            {"id": "fail", "project": "p", "status": "failed"},
            {"id": "app", "project": "p", "status": "applied"},
            {"id": "canc", "project": "p", "status": "cancelled"},
        ]
        finished = ["esc", "rej", "fail", "app", "canc"]
        for name in ("running", "active"):
            visible = [t["id"] for t in model.filter_tasks(tasks, state_filter=name)]
            self.assertEqual(visible, ["q", "r", "rev", "pend"], name)
            for task_id in finished:
                self.assertNotIn(task_id, visible)
        # "all" still shows everything, and each status filter picks its own row
        self.assertEqual(len(model.filter_tasks(tasks, state_filter="all")), 9)
        for status in ("escalated", "rejected", "failed", "applied", "cancelled"):
            self.assertEqual(
                [t["id"] for t in model.filter_tasks(tasks, state_filter=status)],
                [t["id"] for t in tasks if t["status"] == status],
            )
            self.assertEqual(
                [t["id"] for t in model.filter_tasks(tasks, state_filter="status:" + status)],
                [t["id"] for t in tasks if t["status"] == status],
            )
            self.assertIn(status, model.STATE_FILTERS)
        self.assertIn("applied", model.COUNTED_STATUSES)
        # the per-status counts cover applied, and only the active states count
        # towards the badge
        counts = model.build_graph_state(tasks, [], now=2000.0)["counts"]
        self.assertEqual(counts["applied"], 1)
        self.assertEqual(counts["escalated"], 1)
        self.assertEqual(sum(counts[status] for status in model.ACTIVE_STATES),
                         4)


class TestAgentsPanel(unittest.TestCase):
    """The chat's live agents panel: one compact line per agent, the
    always-present idle line, the fade window for what finished, and the width
    clipping that keeps every line inside the terminal."""

    NOW = 2000.0

    @staticmethod
    def _agent(agent_id="turn:c1", **kwargs):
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
            "started_at": TestAgentsPanel.NOW - 5.0,
            "finished_at": None,
            "task_id": None,
        }
        agent.update(kwargs)
        return agent

    def test_one_line_carries_every_field(self):
        """Symbol, real model, job, machine, short name, activity, elapsed."""
        line = model.agent_line(self._agent(
            role="boss", provider="antigravity", model="gemini-3-pro",
            short_name="panel-wrap", activity="bash: fleet-submit"),
            now=self.NOW)
        self.assertEqual(
            line, "\u25cf gemini-3-pro boss @vivobook panel-wrap "
                  "bash: fleet-submit 5s")
        # ... and every field of that line is really there, in that order
        parts = line.split(" ")
        self.assertEqual(parts[0], "\u25cf")
        self.assertEqual(parts[1], "gemini-3-pro")
        self.assertEqual(parts[2], "boss")
        self.assertEqual(parts[3], "@vivobook")
        self.assertLess(line.index("panel-wrap"), line.index("bash: fleet-submit"))
        self.assertTrue(line.endswith(" 5s"), line)
        self.assertEqual(line.count("\n"), 0)

    def test_the_model_is_the_real_one_not_the_provider_word(self):
        for provider, name in (("vibe", "mistral-large-4-0"),
                               ("claude", "claude-sonnet-4-6"),
                               ("antigravity", "gemini-3-pro")):
            line = model.agent_line({"role": "worker", "provider": provider,
                                     "model": name}, now=self.NOW)
            self.assertIn(name, line)
            self.assertNotIn(provider + " ", line)
        # a title is accepted as the other spelling of the short name
        self.assertEqual(
            model.agent_line({"role": "chat", "title": "tidy the rows"},
                             now=self.NOW),
            "\u25cf chat tidy the rows")

    def test_the_elapsed_comes_from_the_start_or_the_server(self):
        for now in (None, self.NOW):
            self.assertIsNone(model.agent_elapsed({}, now=now))
        self.assertEqual(model.agent_elapsed({"started_at": self.NOW - 12.0},
                                             now=self.NOW), 12.0)
        # the server's own figure wins, and a clock skew never goes negative
        self.assertEqual(model.agent_elapsed({"elapsed": 4.0,
                                              "started_at": self.NOW},
                                             now=self.NOW), 4.0)
        self.assertEqual(model.agent_elapsed({"started_at": self.NOW + 60.0},
                                             now=self.NOW), 0.0)
        self.assertEqual(model.agent_line({"role": "chat",
                                           "started_at": self.NOW - 245.0},
                                          now=self.NOW), "\u25cf chat 4m05s")

    def test_unknown_parts_are_absent_not_empty_slashes(self):
        self.assertEqual(model.agent_line({"id": "x", "role": "worker",
                                           "status": "queued"}), "\u25cb worker")
        self.assertEqual(model.agent_line({"role": "chat", "provider": "agy",
                                           "model": "Neon", "effort": "",
                                           "machine": "", "activity": ""},
                                          now=self.NOW),
                         "\u25cf Neon chat")
        self.assertEqual(model.agent_triple({"provider": "agy", "model": "Neon"}),
                         "agy/Neon")

    def test_step_count_is_a_positive_int_or_absent(self):
        for value in (None, 0, -2, True, "4", 3.5):
            self.assertIsNone(model.agent_step_count({"steps": value}), value)
        self.assertEqual(model.agent_step_count({"steps": 4}), 4)
        self.assertNotIn("step", model.agent_line({"role": "chat", "steps": None}))

    def test_short_names_compact_the_provider_and_the_model(self):
        self.assertEqual(model.short_provider("antigravity"), "agy")
        self.assertEqual(model.short_provider("Vibe"), "vibe")
        self.assertEqual(model.short_provider("something-long"), "someth")
        self.assertEqual(model.short_provider(None), "")
        # the family, not the vendor: 'Neon', and 'sonnet' out of a claude id
        self.assertEqual(model.short_model("Gemini Neon (High)"), "Neon")
        self.assertEqual(model.short_model("claude-sonnet-4-6"), "sonnet")
        self.assertEqual(model.short_model("deepseek-v4-1-flash-1017"), "deepseek")
        self.assertEqual(model.short_model("mistral-large-4-0"), "mistral")
        self.assertEqual(model.short_model(None), "")

    def test_status_dots_unicode_and_ascii(self):
        cases = {"running": ("\u25cf", "*"), "queued": ("\u25cb", "o"),
                 "done": ("\u2713", "+"), "failed": ("\u2715", "x")}
        for status, (dot, ascii_dot) in cases.items():
            line = model.agent_line({"role": "chat", "status": status})
            self.assertTrue(line.startswith(dot + " chat"), line)
            ascii_line = model.agent_line({"role": "chat", "status": status},
                                          ascii_only=True)
            self.assertTrue(ascii_line.startswith(ascii_dot + " chat"), ascii_line)
            self.assertTrue(ascii_line.isascii())
        self.assertTrue(model.agent_line({"role": "chat",
                                          "status": "weird"}).startswith("? chat"))

    def test_visible_agents_keeps_everything_still_working_or_fading(self):
        agents = [
            self._agent("a", status="running"),
            self._agent("b", status="queued", steps=None),
            self._agent("c", status="done", finished_at=self.NOW - 5.0),
            self._agent("d", status="failed", finished_at=self.NOW - 40.0),
            self._agent("e", status="done", finished_at=None),
            "not-an-agent",
        ]
        self.assertEqual([agent["id"] for agent in
                          model.visible_agents(agents, now=self.NOW)],
                         ["a", "b", "c", "e"])

    def test_a_finished_agent_without_a_time_expires_from_when_it_was_seen(self):
        """A server that never stamps ``finished_at`` cannot pin the panel (and
        the chat's polling) forever: the screen's own memory expires it."""
        agents = [self._agent("e", status="done", finished_at=None)]
        seen = {}
        self.assertEqual([agent["id"] for agent in model.visible_agents(
            agents, now=self.NOW, seen=seen)], ["e"])
        self.assertEqual(seen, {"e": self.NOW})
        later = self.NOW + model.AGENT_FADE_SECONDS + 1.0
        self.assertEqual(model.visible_agents(agents, now=later, seen=seen), [])
        self.assertEqual(model.agents_panel(agents, now=later, seen=seen)[0]["text"],
                         model.AGENTS_IDLE_LINE)
        # a running agent is never expired by that memory
        running = [self._agent("r", status="running")]
        self.assertEqual(len(model.visible_agents(running, now=self.NOW + 99.0,
                                                 seen={"r": self.NOW})), 1)

    def test_a_panel_line_never_exceeds_its_width(self):
        agents = [self._agent("turn:x", role="boss", provider="antigravity",
                              model="Gemini Neon (High)",
                              activity="bash: fleet-submit --all --to main")]
        for ascii_only in (False, True):
            for width in range(1, 13):
                with self.subTest(width=width, ascii=ascii_only):
                    rows = model.agents_panel(agents, now=self.NOW, width=width,
                                              ascii_only=ascii_only)
                    self.assertEqual(len(rows), 1)
                    self.assertLessEqual(len(rows[0]["text"]), width,
                                         (width, ascii_only, rows[0]["text"]))

    def test_the_fade_window_is_configurable_and_survives_bad_values(self):
        agents = [self._agent("c", status="done", finished_at=self.NOW - 5.0)]
        self.assertEqual(model.visible_agents(agents, now=self.NOW,
                                              fade_seconds=1.0), [])
        self.assertEqual(len(model.visible_agents(agents, now=self.NOW,
                                                 fade_seconds="nope")), 1)
        self.assertEqual(model.visible_agents(agents, now=self.NOW,
                                              fade_seconds=-5.0), [])
        # a finished_at in the future (clock skew) must not hide the agent
        skewed = [self._agent("f", status="done",
                              finished_at=self.NOW + 30.0)]
        self.assertEqual(len(model.visible_agents(skewed, now=self.NOW)), 1)

    def test_the_panel_is_the_idle_line_when_nothing_shows(self):
        rows = model.agents_panel([], now=self.NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], model.AGENTS_IDLE_LINE)
        self.assertTrue(rows[0]["dim"])
        self.assertIsNone(rows[0]["agent"])
        expired = [self._agent("c", status="done", finished_at=self.NOW - 99.0)]
        self.assertEqual(model.agents_panel(expired, now=self.NOW)[0]["text"],
                         "agents: idle")

    def test_running_first_then_queued_then_what_fades(self):
        rows = model.agents_panel(
            [self._agent("done", status="done", finished_at=self.NOW - 2.0),
             self._agent("queued", status="queued", steps=None),
             self._agent("run", status="running")],
            now=self.NOW)
        self.assertEqual([row["id"] for row in rows], ["run", "queued", "done"])
        self.assertEqual([row["dim"] for row in rows], [False, False, True])

    def test_the_panel_never_grows_past_four_lines(self):
        four = [self._agent("a%d" % index) for index in range(4)]
        self.assertEqual(len(model.agents_panel(four, now=self.NOW)), 4)
        seven = [self._agent("a%d" % index) for index in range(7)]
        rows = model.agents_panel(seven, now=self.NOW)
        self.assertEqual(len(rows), model.AGENT_PANEL_MAX)
        # three spelled out, the four that did not fit collapse into one line
        self.assertEqual([row["id"] for row in rows[:3]],
                         ["a0", "a1", "a2"])
        self.assertEqual(rows[-1]["text"], "agents: +4 more")
        self.assertIsNone(rows[-1]["agent"])
        self.assertTrue(rows[-1]["dim"])

    def test_every_line_fits_eighty_columns_and_narrow_widths(self):
        agents = [self._agent(
            "a", role="boss", provider="antigravity",
            model="Gemini Neon (High)", machine="oracle-main",
            activity="bash: fleet-submit --project neon-boss --role review",
            steps=123)]
        for width in (78, 38, 20):
            rows = model.agents_panel(agents, now=self.NOW, width=width)
            for row in rows:
                self.assertLessEqual(len(row["text"]), width, (width, row["text"]))
                self.assertNotIn("\n", row["text"])
        wide = model.agents_panel(agents, now=self.NOW, width=140)[0]["text"]
        self.assertNotIn("\u2026", wide)
        # the full one-line view survives a wide panel: real model, job,
        # readable machine, activity and how long
        self.assertIn("Gemini Neon (High)", wide)
        self.assertIn("boss", wide)
        self.assertIn("@oracle-main", wide)
        self.assertIn("bash: fleet-submit", wide)
        clipped = model.agents_panel(agents, now=self.NOW, width=30,
                                     ascii_only=True)[0]["text"]
        self.assertTrue(clipped.endswith("..."), clipped)
        self.assertTrue(clipped.isascii())

    def test_the_log_header_names_the_agent(self):
        header = model.agent_log_header(self._agent(
            role="worker", provider="vibe", model="deepseek-v4-1-flash-1017",
            effort="high", machine="worker1", status="running"))
        self.assertEqual(
            header, "worker \u00b7 vibe/deepseek/high @worker1 \u00b7 running")
        self.assertEqual(model.agent_log_header(
            {"role": "chat", "status": "done"}, ascii_only=True), "chat | done")
        self.assertEqual(model.agent_log_header({}), "agent")


class TestReadableMachineNames(unittest.TestCase):
    """No screen says ``openclaw-server``: the host name is not a runner name."""

    def test_the_host_names_map_onto_the_runner_names(self):
        self.assertEqual(model.readable_machine("openclaw-server"), "worker1")
        self.assertEqual(model.readable_machine("oracle-worker-1"), "worker1")
        self.assertEqual(model.readable_machine("oracle-main-fleet"), "oracle-main")
        self.assertEqual(model.readable_machine("vivobook"), "vivobook")
        # a custom runner name the fleet was told about is never rewritten
        self.assertEqual(model.readable_machine("mini-mac"), "mini-mac")
        self.assertEqual(model.readable_machine(None), "")
        self.assertEqual(model.readable_machine("  openclaw-server  "), "worker1")

    def test_neither_the_agent_line_nor_the_log_header_leaks_it(self):
        agent = {"role": "worker", "status": "running",
                 "machine": "openclaw-server"}
        self.assertNotIn("openclaw-server", model.agent_line(agent))
        self.assertIn("@worker1", model.agent_line(agent))
        self.assertNotIn("openclaw-server", model.agent_log_header(agent))

    def test_the_machine_row_of_a_slot_is_readable_too(self):
        runners = [{"runner": "oracle-worker-1", "online": True, "paused": False,
                    "providers": ["vibe"]}]
        tasks = [{"id": "t1", "status": "running", "short_name": "panel-wrap",
                  "ai": {"worker": {"provider": "vibe",
                                    "model": "mistral-large-4-0"}},
                  "attempts": [{"id": "a1", "kind": "worker",
                                "runner": "oracle-worker-1", "provider": "vibe",
                                "status": "running", "started": 990.0}]}]
        state = model.build_graph_state(tasks, runners, now=1000.0)
        machine = state["machines"][0]
        slot = machine["slots"][0]
        # the identity stay the runner's own (arrows, clicks, logos)
        self.assertEqual(machine["runner"], "oracle-worker-1")
        self.assertEqual(slot["agent_id"], "oracle-worker-1:vibe")
        # ... while every displayed name is the readable one
        self.assertEqual(slot["model"], "mistral-large-4-0")
        self.assertEqual(slot["short_name"], "panel-wrap")
        self.assertEqual(model.agent_line({
            "status": slot["status"], "model": slot["model"],
            "role": slot["role"], "machine": machine["runner"],
            "short_name": slot["short_name"], "activity": "writing",
            "elapsed": slot["elapsed_s"],
        }, now=1000.0),
            "\u25cf mistral-large-4-0 worker @worker1 panel-wrap writing 10s")

    def test_a_task_summary_carries_its_short_name(self):
        tasks = [{"id": "t1", "status": "queued", "short_name": "panel-wrap",
                  "attempts": [], "created": 990.0}]
        summary = model.build_graph_state(tasks, [], now=1000.0)["tasks"][0]
        self.assertEqual(summary["short_name"], "panel-wrap")
        # a task queued without one says so instead of inventing a name
        bare = model.build_graph_state(
            [{"id": "t2", "status": "queued", "attempts": [], "created": 990.0}],
            [], now=1000.0)["tasks"][0]
        self.assertEqual(bare["short_name"], "")


class TestActivationWaitLabel(unittest.TestCase):
    """A fleet update that only waits for a busy runner says so in the chat."""

    def test_the_label_names_the_runner_the_update_waits_for(self):
        self.assertEqual(model.activation_wait_label(["worker1"]),
                         "waiting for worker1")
        self.assertEqual(model.activation_wait_label(["worker1", "vivobook"]),
                         "waiting for worker1, vivobook")
        self.assertEqual(model.activation_wait_label([]), "")
        self.assertEqual(model.activation_wait_label(None), "")
        self.assertEqual(model.activation_wait_label(["", "worker1"]),
                         "waiting for worker1")

    def test_the_queue_note_says_waiting_for_the_runner(self):
        self.assertEqual(
            model.chat_queue_wait_note({"activation_waiting_for": ["worker1"]}),
            "waiting for worker1")
        self.assertEqual(model.chat_queue_wait_note({}), "")
        self.assertEqual(
            model.chat_queue_wait_note({"activation_waiting_for": []}), "")

    def test_real_work_in_the_queue_wins_over_the_waiting_update(self):
        waiting = {"activation_waiting_for": ["worker1"]}
        self.assertEqual(model.chat_queue_wait_note(dict(waiting, updating=True)),
                         "fleet is updating")
        self.assertEqual(model.chat_queue_wait_note(dict(waiting, stuck_paused=True)),
                         "paused - step in")
        self.assertEqual(model.chat_queue_wait_note(dict(waiting, needs_continue=True)),
                         "continuing current job first")
        self.assertEqual(model.chat_queue_wait_note(dict(waiting,
                                                         waiting_tasks=["t_1"])),
                         "waiting for worker task")


class TestBossAutoDailyCap(unittest.TestCase):
    """The day's auto-turn cap, said in plain words instead of a bare figure."""

    def test_the_notice_appears_only_once_the_cap_is_reached(self):
        self.assertEqual(model.boss_auto_cap_line(
            {"quiet": False, "daily_count": 199, "daily_cap": 200}), "")
        self.assertEqual(model.boss_auto_cap_line(
            {"quiet": False, "daily_count": 200, "daily_cap": 200}),
            "auto-wake paused: daily limit reached (200/200)")
        # and it stays up while the counter cannot grow any further
        self.assertEqual(model.boss_auto_cap_line(
            {"quiet": False, "daily_count": 201, "daily_cap": 200}),
            "auto-wake paused: daily limit reached (201/200)")

    def test_the_predicate_reads_the_two_figures_the_server_sends(self):
        self.assertFalse(model.boss_auto_cap_reached(
            {"daily_count": 0, "daily_cap": 200}))
        self.assertTrue(model.boss_auto_cap_reached(
            {"daily_count": 200, "daily_cap": 200}))
        self.assertTrue(model.boss_auto_cap_reached(
            {"daily_count": "200", "daily_cap": "200"}))

    def test_an_unknown_or_unreadable_status_never_claims_a_pause(self):
        for doc in (None, {}, {"daily_count": 200}, {"daily_cap": 200},
                    {"daily_count": None, "daily_cap": None},
                    {"daily_count": "lots", "daily_cap": 200},
                    {"daily_count": 200, "daily_cap": 0}):
            self.assertFalse(model.boss_auto_cap_reached(doc), doc)
            self.assertEqual(model.boss_auto_cap_line(doc), "", doc)

    def test_the_ascii_only_screen_gets_the_same_words(self):
        line = model.boss_auto_cap_line({"daily_count": 200, "daily_cap": 200})
        self.assertEqual(line, "%s (200/200)" % model.BOSS_AUTO_CAP_NOTICE)
        self.assertTrue(line.isascii())


if __name__ == "__main__":
    unittest.main()
