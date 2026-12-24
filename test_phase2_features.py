"""Unit tests for Phase 2 features (items 6-7):
6. Code written directly by a chat must be reviewed by another model before
   the chat may say done (including new dirs, symlinks, follow-up turns after
   rejection, strict JSON parsing, and never reviewing with the writer's model).
7. Changing settings mid-project asks whether waiting (queued) tasks should
   switch to the new settings too, merges only changed roles, refuses empty
   projects, and never touches running/finished tasks.
"""

import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import cockpit_server
import fleet_cockpit_chat as chat
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import TurnResult
from queue_store import QueueStore

try:
    import fleet_tui
except ImportError:  # pragma: no cover - CI without textual/rich
    fleet_tui = None


SHA = "c" * 40


def _init_git_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@e.invalid"], check=True)
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)


class _EditingFakeRunner:
    provider = "antigravity"
    model = "gemini-3-pro"
    effort = "high"

    def __init__(self, edits):
        self._edits = list(edits)
        self.calls = []

    def _step(self, workdir, prompt):
        self.calls.append(prompt)
        fn, reply = self._edits.pop(0)
        if fn is not None:
            fn(Path(workdir))
        return TurnResult(
            reply=reply,
            usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            steps=1, stopped=False, stop_reason=None,
        )

    def create(self, session_id, workdir, prompt, output_dir, on_step=None, budget=None):
        return self._step(workdir, prompt)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None, budget=None):
        return self._step(workdir, prompt)


class Item6ChatCodeReviewTest(unittest.TestCase):
    def test_pick_other_reviewer_normalizes_aliases_and_rejects_unrunnable(self):
        # Sonnet alias vs full sonnet id (even across providers) count as the same family
        r = chat.pick_other_reviewer(
            {"provider": "antigravity", "model": "claude-sonnet-4-6"},
            {"provider": "claude", "model": "sonnet"},
        )
        self.assertEqual(r, {"provider": "claude", "model": "opus"})
        # Non-claude critic (e.g. codex or vibe) falls back to strictly tool-free claude
        r2 = chat.pick_other_reviewer(
            {"provider": "antigravity", "model": "gemini-3-pro"},
            {"provider": "codex", "model": "gpt-5-codex"},
        )
        self.assertEqual(r2, {"provider": "claude", "model": "sonnet"})
        # Opus writer gets sonnet reviewer
        r3 = chat.pick_other_reviewer(
            {"provider": "claude", "model": "opus"},
            {"provider": "claude", "model": "opus"},
        )
        self.assertEqual(r3, {"provider": "claude", "model": "sonnet"})

    def test_cross_model_review_diff_uses_strict_tool_free_argv_and_excludes_preexisting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            # Pre-existing uncommitted edits and a 200 KB untracked file BEFORE the turn
            (repo / "app.py").write_text("x = 100\n", encoding="utf-8")
            (repo / "preexisting.txt").write_text("USER PREEXISTING\n" * 12500, encoding="utf-8")
            before = chat.repo_code_signature(str(repo))

            # Chat turn adds its own edit + new file
            (repo / "app.py").write_text("x = 101\n", encoding="utf-8")
            (repo / "chat_added.py").write_text("y = 2\n", encoding="utf-8")

            captured = {}

            class _Proc:
                returncode = 0
                stdout = '{"verdict": "pass", "reason": ""}'
                stderr = ""

            def fake_run(argv, **kw):
                captured["argv"] = argv
                captured["kw"] = kw
                return _Proc()

            # Test through cockpit_server.make_code_reviewer (the real wiring)
            store = CockpitStore(root / "home")
            store.add_project("proj", str(repo), None, "local")
            state = cockpit_server.CockpitState(
                store=store, vibe=None, projects_root=str(root),
                turns_dir=str(root / "turns"), ai_home=str(root / "ai"),
            )
            live_reviewer = cockpit_server.make_code_reviewer(state, run_cmd=fake_run)
            res = live_reviewer(
                repo=str(repo), before_head=before,
                writer_role={"provider": "antigravity", "model": "gemini-3-pro"},
                project="proj",
            )
            self.assertEqual(res["verdict"], "pass")
            argv = captured["argv"]
            self.assertEqual(argv[0], "claude")
            self.assertIn("--tools", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            self.assertIn("--strict-mcp-config", argv)
            self.assertNotEqual(captured["kw"]["cwd"], str(repo))
            prompt = captured["kw"]["input"]
            self.assertIn("chat_added.py", prompt)
            self.assertIn("x = 101", prompt)
            self.assertNotIn("USER PREEXISTING", prompt)

    def test_verdict_parser_handles_fenced_json_braces_and_rejects_prose_lgtm(self):
        v1, r1 = chat._parse_review_verdict('```json\n{"verdict": "pass", "reason": ""}\n```')
        self.assertEqual((v1, r1), ("pass", ""))
        v2, r2 = chat._parse_review_verdict('{"verdict": "reject", "reason": "bad {x} in line 3"}')
        self.assertEqual((v2, r2), ("reject", "bad {x} in line 3"))
        v3, _r3 = chat._parse_review_verdict("I cannot say LGTM because of a bug.")
        self.assertEqual(v3, "error")

    def test_new_directories_are_hashed_and_symlinks_outside_repo_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            secret = root / "outside.txt"
            secret.write_text("TOP SECRET OUTSIDE\n", encoding="utf-8")

            before = chat.repo_code_signature(str(repo))
            (repo / "pkg").mkdir()
            (repo / "pkg" / "new_mod.py").write_text("def f(): return 1\n", encoding="utf-8")
            os.symlink(str(secret), str(repo / "leak_link.txt"))

            after = chat.repo_code_signature(str(repo))
            self.assertNotEqual(before["sig"], after["sig"])

            diff_text, truncated, err = chat.repo_diff_for_review(str(repo), before["head"])
            self.assertEqual(err, "")
            self.assertFalse(truncated)
            self.assertIn("pkg/new_mod.py", diff_text)
            self.assertIn("def f(): return 1", diff_text)
            self.assertNotIn("TOP SECRET OUTSIDE", diff_text)

            # Modifying a file inside the new directory changes the signature
            (repo / "pkg" / "new_mod.py").write_text("def f(): return 2\n", encoding="utf-8")
            after2 = chat.repo_code_signature(str(repo))
            self.assertNotEqual(after["sig"], after2["sig"])

    def test_chat_code_edit_passes_review_and_records_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            store = CockpitStore(root / "home")
            store.add_project("proj", str(repo), None, "local")
            conv = store.create_conversation("proj", "sid-1")

            seen = []

            def reviewer(repo, before_head, writer_role, project):
                seen.append((repo, before_head, writer_role, project))
                return {"verdict": "pass", "reason": "", "reviewer": "claude/sonnet"}

            runner = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = 2\n", encoding="utf-8"),
                 "Updated app.py, all done."),
            ])
            engine = chat.ChatEngine(
                store=store, vibe=runner, turns_dir=root / "turns",
                code_reviewer=reviewer,
            )
            res = engine.run(conv["id"], "change x to 2")
            self.assertEqual(len(seen), 1)
            self.assertIn("Reviewed by claude/sonnet: passed.", res.message["text"])

    def test_chat_code_edit_rejected_then_fixed_then_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            store = CockpitStore(root / "home")
            store.add_project("proj", str(repo), None, "local")
            conv = store.create_conversation("proj", "sid-1")

            verdicts = [
                {"verdict": "reject", "reason": "missing bounds check", "reviewer": "claude/sonnet"},
                {"verdict": "pass", "reason": "", "reviewer": "claude/sonnet"},
            ]

            runner = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = -1\n", encoding="utf-8"), "Done."),
                (lambda d: (d / "app.py").write_text("x = max(0, 1)\n", encoding="utf-8"), "Fixed bounds check, done."),
            ])
            engine = chat.ChatEngine(
                store=store, vibe=runner, turns_dir=root / "turns",
                code_reviewer=lambda **kw: verdicts.pop(0),
            )
            res = engine.run(conv["id"], "update x")
            self.assertEqual(len(runner.calls), 2)
            self.assertIn("missing bounds check", runner.calls[1])
            self.assertIn("Reviewed by claude/sonnet: passed.", res.message["text"])
            self.assertEqual(res.iterations, 2)

    def test_rejected_review_persists_into_followup_turn_until_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            store = CockpitStore(root / "home")
            store.add_project("proj", str(repo), None, "local")
            conv = store.create_conversation("proj", "sid-1")

            review_calls = []

            def reviewer(**kw):
                review_calls.append(kw)
                return {"verdict": "reject", "reason": "still broken", "reviewer": "claude/sonnet"}

            runner = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = 2\n", encoding="utf-8"), "All done!"),
                (lambda d: (d / "app.py").write_text("x = 3\n", encoding="utf-8"), "Fixed!"),
                # Follow-up turn makes NO edits, just claims done: must STILL be blocked!
                (None, "Yes, all done."),
                (None, "Really done."),
            ])
            engine = chat.ChatEngine(
                store=store, vibe=runner, turns_dir=root / "turns",
                code_reviewer=reviewer,
            )
            res1 = engine.run(conv["id"], "update x")
            self.assertIn("Not done yet", res1.message["text"])
            self.assertIn("still broken", res1.message["text"])
            self.assertFalse(res1.message.get("stopped"))

            res2 = engine.run(conv["id"], "are you done?")
            self.assertIn("Not done yet", res2.message["text"])
            self.assertGreaterEqual(len(review_calls), 3)

    def test_read_only_chat_turn_skips_code_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            store = CockpitStore(root / "home")
            store.add_project("proj", str(repo), None, "local")
            conv = store.create_conversation("proj", "sid-1")

            called = []
            runner = _EditingFakeRunner([(None, "Looks good.")])
            engine = chat.ChatEngine(
                store=store, vibe=runner, turns_dir=root / "turns",
                code_reviewer=lambda **kw: called.append(kw) or {"verdict": "pass"},
            )
            engine.run(conv["id"], "just explain app.py")
            self.assertEqual(called, [])


class Item7MidProjectSettingsSwitchTest(unittest.TestCase):
    def test_queue_store_merges_only_changed_roles_and_rejects_empty_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(str(Path(tmp) / "queue.db"), require_known_project=False)
            old_ai = {
                "worker": {"provider": "vibe", "model": "mistral-large-4-0"},
                "critic": {"provider": "claude", "model": "sonnet"},
            }
            t_q1 = store.submit("bpfilter", SHA, "task one", ai=old_ai)
            t_q2 = store.submit("bpfilter", SHA, "task two", ai=old_ai)
            t_other = store.submit("sandbox", SHA, "other proj", ai=old_ai)
            lease = store.lease_work("worker1", ["vibe"])
            running_id = lease["task_id"]
            still_queued_id = t_q2 if running_id == t_q1 else t_q1

            # Empty project is refused (never overwrites other projects)
            with self.assertRaises(ValueError):
                store.update_queued_ai("", {"critic": {"provider": "claude", "model": "opus"}})

            # Updating only critic preserves the task's worker setting
            updated = store.update_queued_ai(
                project="bpfilter",
                ai={"critic": {"provider": "claude", "model": "opus"}},
            )
            self.assertEqual(updated, 1)
            q_ai = store.get_task(still_queued_id)["ai"]
            self.assertEqual(q_ai["worker"], old_ai["worker"])
            self.assertEqual(q_ai["critic"], {"provider": "claude", "model": "opus"})
            self.assertEqual(store.get_task(running_id)["ai"], old_ai)
            self.assertEqual(store.get_task(t_other)["ai"], old_ai)

    def test_cockpit_state_ignores_empty_project_tasks_and_switches_changed_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = CockpitStore(root / "home")
            store.add_project("bpfilter", str(root / "bp"), None, "local")
            store.add_project("sandbox", str(root / "sb"), None, "local")

            switched = []

            class _FakeQueueActions:
                def list_tasks(self):
                    return [
                        {"id": "t1", "project": "bpfilter", "status": "queued"},
                        {"id": "t2", "project": "bpfilter", "status": "running"},
                        {"id": "t3", "project": "", "status": "queued"},
                    ]

                def update_queued_ai(self, project, ai):
                    switched.append((project, ai))
                    return 1

            state = cockpit_server.CockpitState(
                store=store, vibe=None, projects_root=str(root),
                turns_dir=str(root / "turns"), ai_home=str(root / "ai"),
                queue_actions=_FakeQueueActions(),
            )
            with self.assertRaises(cockpit_server.HttpError):
                state.queued_tasks_for_scope("project", "")

            info = state.queued_tasks_for_scope("global", None, roles=["critic"])
            self.assertEqual(info, {"count": 1, "projects": ["bpfilter"]})
            res = state.switch_queued_tasks("global", None, roles=["critic"])
            self.assertEqual(res, {"ok": True, "updated": 1})
            self.assertEqual(len(switched), 1)
            self.assertEqual(switched[0][0], "bpfilter")
            self.assertEqual(set(switched[0][1].keys()), {"critic"})

    @unittest.skipIf(fleet_tui is None, "textual/rich not installed")
    def test_settings_screen_prompts_and_switches_waiting_tasks_on_y(self):
        from test_fleet_tui import _FakeClient, _FakeCockpit, _until

        async def _run():
            cockpit = _FakeCockpit(now=2000.0)
            switched_calls = []
            cockpit.queued_tasks_for_settings = lambda scope="global", project=None, roles=None: {
                "count": 2, "projects": [project or "alpha"],
            }

            def _switch(scope="global", project=None, roles=None):
                switched_calls.append((scope, project, roles))
                return {"ok": True, "updated": 2}

            cockpit.switch_queued_tasks = _switch
            with tempfile.TemporaryDirectory() as cache_dir:
                app = fleet_tui.FleetTuiApp(
                    client=_FakeClient(),
                    cockpit_client=cockpit,
                    clock=lambda: 2000.0,
                    refresh=60.0,
                    ascii_only=True,
                    splash=False,
                    cache_dir=cache_dir,
                )
                async with app.run_test(size=(140, 44)) as pilot:
                    await pilot.pause(0.1)
                    await pilot.press("s")
                    self.assertTrue(
                        await _until(pilot, lambda: isinstance(app.screen, fleet_tui.SettingsScreen))
                    )
                    screen = app.screen
                    self.assertTrue(await _until(pilot, lambda: screen._view is not None))
                    await pilot.press("t")  # project scope (alpha)
                    await pilot.press("down")  # worker row
                    await pilot.press("tab")   # model column
                    await pilot.press("right")  # change worker model
                    await pilot.press("enter")  # save
                    self.assertTrue(
                        await _until(pilot, lambda: "switch 2 waiting task(s)" in screen.status_text()),
                        screen.status_text(),
                    )
                    await pilot.press("y")
                    self.assertTrue(
                        await _until(pilot, lambda: "switched 2 waiting task(s)" in screen.status_text()),
                        screen.status_text(),
                    )
                    self.assertEqual(switched_calls, [("project", "alpha", ["worker"])])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
