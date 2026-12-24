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


class CodeReviewHolesEnforcementTest(unittest.TestCase):
    """Tests for Hole 1 (context-window budget, >2m timeout, whole-first +
    file-chunked + integration review, cross-provider fallback) and Hole 2
    (push and activate enforce a passed review for exact commit/tree SHA)."""

    def test_budget_scales_with_model_window_and_timeout_exceeds_two_minutes(self):
        self.assertGreater(chat.CHAT_REVIEW_TIMEOUT, 120)
        claude_budget = chat.review_diff_budget({"provider": "claude", "model": "opus"})
        vibe_budget = chat.review_diff_budget({"provider": "vibe", "model": "mistral-large-4-0"})
        agy_budget = chat.review_diff_budget({"provider": "antigravity", "model": "Gemini Neon (High)"})
        self.assertGreaterEqual(claude_budget, 400000)
        self.assertGreater(vibe_budget, claude_budget)
        self.assertLessEqual(agy_budget, chat.AGY_REVIEW_MAX_CHARS)

    def test_large_diff_over_128k_sent_whole_in_one_go(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            before = chat.repo_code_signature(str(repo))
            # 180,000-char diff (> old 128k cap, < Claude 400k budget)
            (repo / "big.py").write_text("# line\n" * 26000, encoding="utf-8")
            calls = []

            class _Proc:
                returncode = 0
                stdout = '{"verdict": "pass", "reason": ""}'
                stderr = ""

            def fake_run(argv, **kw):
                calls.append((argv, kw))
                return _Proc()

            res = chat.cross_model_review_diff(
                str(repo), before,
                writer_role={"provider": "antigravity", "model": "Gemini Neon (High)"},
                critic_role={"provider": "claude", "model": "opus"},
                run_cmd=fake_run,
            )
            self.assertEqual(res["verdict"], "pass")
            self.assertEqual(res["chunks"], 1)
            self.assertFalse(res["integrated"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["timeout"], chat.CHAT_REVIEW_TIMEOUT)
            self.assertGreater(len(calls[0][1]["input"]), 170000)

    def test_oversized_diff_splits_by_files_then_runs_integration_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            before = chat.repo_code_signature(str(repo))
            (repo / "mod_a.py").write_text("A = " + repr("x" * 10000) + "\n", encoding="utf-8")
            (repo / "mod_b.py").write_text("B = " + repr("y" * 10000) + "\n", encoding="utf-8")
            prompts = []

            class _Proc:
                def __init__(self, out):
                    self.returncode = 0
                    self.stdout = out
                    self.stderr = ""

            def fake_run(argv, **kw):
                prompts.append(kw.get("input", ""))
                if len(prompts) == 1:
                    return _Proc('{"verdict": "pass", "reason": "", "summary": "mod_a defines A"}')
                if len(prompts) == 2:
                    return _Proc('{"verdict": "pass", "reason": "", "summary": "mod_b defines B"}')
                return _Proc('{"verdict": "pass", "reason": ""}')

            res = chat.cross_model_review_diff(
                str(repo), before,
                writer_role={"provider": "antigravity", "model": "Gemini Neon (High)"},
                critic_role={"provider": "claude", "model": "opus"},
                run_cmd=fake_run,
                max_chars=16000,
            )
            self.assertEqual(res["verdict"], "pass")
            self.assertEqual(res["chunks"], 2)
            self.assertTrue(res["integrated"])
            # 2 file chunks + 1 final integration pass
            self.assertEqual(len(prompts), 3)
            self.assertIn("chunk 1 of 2", prompts[0].lower())
            self.assertIn("chunk 2 of 2", prompts[1].lower())
            self.assertIn("integration review", prompts[2].lower())
            self.assertIn("mod_a defines A", prompts[2])
            self.assertIn("mod_b defines B", prompts[2])

    def test_claude_out_of_limit_falls_back_to_other_non_writer_model_never_on_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            before = chat.repo_code_signature(str(repo))
            (repo / "app.py").write_text("x = 42\n", encoding="utf-8")
            tried = []

            class _Proc:
                def __init__(self, rc, out, err=""):
                    self.returncode = rc
                    self.stdout = out
                    self.stderr = err

            def fake_run_quota(argv, **kw):
                tried.append(argv[0])
                if argv[0] == "claude":
                    return _Proc(1, "", "usage limit reached")
                if argv[0] == "vibe":
                    # Must be strictly tool-free with --disabled-tools * and --prompt-file
                    self.assertIn("--disabled-tools", argv)
                    self.assertEqual(argv[argv.index("--disabled-tools") + 1], "*")
                    self.assertIn("--prompt-file", argv)
                    return _Proc(0, '{"verdict": "pass", "reason": ""}')
                return _Proc(1, "", "unexpected")

            # Writer is Gemini -> Claude hits limit -> falls back to vibe/mistral-large-4-0
            res = chat.cross_model_review_diff(
                str(repo), before,
                writer_role={"provider": "antigravity", "model": "Gemini Neon (High)"},
                critic_role={"provider": "claude", "model": "opus"},
                run_cmd=fake_run_quota,
            )
            self.assertEqual(res["verdict"], "pass")
            self.assertEqual(res["reviewer"], "vibe/mistral-large-4-0")
            self.assertEqual(tried[:2], ["claude", "claude"])
            self.assertEqual(tried[-1], "vibe")

            # Writer is Mistral -> must NEVER pick mistral-large-4-0 as fallback!
            reviewers_for_mistral = chat.pick_reviewers(
                {"provider": "vibe", "model": "mistral-large-4-0"},
                {"provider": "claude", "model": "opus"},
            )
            for cand in reviewers_for_mistral:
                self.assertNotIn("mistral", cand["model"].lower())

            # Explicit reject from Claude must NEVER fall back to another model!
            tried2 = []

            def fake_run_reject(argv, **kw):
                tried2.append(argv[0])
                return _Proc(0, '{"verdict": "reject", "reason": "real bug"}')

            res2 = chat.cross_model_review_diff(
                str(repo), before,
                writer_role={"provider": "antigravity", "model": "Gemini Neon (High)"},
                critic_role={"provider": "claude", "model": "opus"},
                run_cmd=fake_run_reject,
            )
            self.assertEqual(res2["verdict"], "reject")
            self.assertEqual(tried2, ["claude"])

    def test_push_and_activate_refuse_unreviewed_or_edited_commits_and_pass_exact_reviewed_tree(self):
        import fleet_cockpit_admin as admin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "agent-orchestrator"
            _init_git_repo(repo)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", admin.COMMIT_NAME], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", admin.COMMIT_EMAIL], check=True)
            init_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", init_sha], check=True)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-s", "-m", "feat: update x"], check=True)
            head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()

            store = admin.CodeReviewStore(root / "code_reviews.json")
            worker = admin.AdminExecutor(
                ops=admin.AdminOps(),
                repo_root=str(root),
                home=str(root / "home"),
                privacy_scan="/bin/true",
                review_store=store,
                require_review=True,
            )
            # 1. Unreviewed commit is refused by BOTH push and activate
            with self.assertRaises(admin.AdminDenied) as p_err:
                worker.run_risky("push", {"repo": "agent-orchestrator"})
            self.assertIn("no passed cross-model code review", p_err.exception.message)

            with self.assertRaises(admin.AdminDenied) as a_err:
                worker.run_risky("activate", {"sha": head})
            self.assertIn("no passed cross-model code review", a_err.exception.message)

            # 2. Self-review by same model family is refused by CodeReviewStore
            with self.assertRaises(admin.AdminDenied):
                store.record_pass(
                    tree=tree, commit=head,
                    reviewer="antigravity/Gemini Neon (High)",
                    writer="antigravity/Gemini Neon (XHigh)",
                )

            # 3. Record a valid cross-model pass for the exact tree
            store.record_pass(
                tree=tree, commit=head,
                reviewer="claude/opus",
                writer="antigravity/Gemini Neon (High)",
                repo="agent-orchestrator",
                source="admin-review",
            )
            self.assertIsNotNone(store.find_pass(tree=tree, commit=head))

            # 4. A 1-byte edit after review changes tree -> refused again!
            (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-s", "-m", "feat: sneaky edit"], check=True)
            head2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            with self.assertRaises(admin.AdminDenied):
                worker.run_risky("push", {"repo": "agent-orchestrator"})
            with self.assertRaises(admin.AdminDenied):
                worker.run_risky("activate", {"sha": head2})

    def test_chat_engine_records_exact_tree_receipt_and_cockpit_wires_enforcement(self):
        import fleet_cockpit_admin as admin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            cstore = CockpitStore(root / "home")
            cstore.add_project("proj", str(repo), None, "local")
            conv = cstore.create_conversation("proj", "sid-1")
            rstore = admin.CodeReviewStore(root / "code_reviews.json")

            runner = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = 77\n", encoding="utf-8"),
                 "Updated x to 77."),
            ])
            engine = chat.ChatEngine(
                store=cstore, vibe=runner, turns_dir=root / "turns",
                code_reviewer=lambda **kw: {"verdict": "pass", "reason": "", "reviewer": "claude/opus", "chunks": 1},
                review_store=rstore,
            )
            res = engine.run(conv["id"], "set x to 77")
            self.assertIn("Reviewed by claude/opus: passed.", res.message["text"])

            # Now committing that exact working tree matches the recorded tree SHA!
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "set x to 77"], check=True)
            head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()
            found = rstore.find_pass(tree=tree, commit=head)
            self.assertIsNotNone(found)
            self.assertEqual(found["reviewer"], "claude/opus")

        # Verify cockpit_server.main wires require_review=True into AdminExecutor
        source = Path(cockpit_server.__file__).read_text(encoding="utf-8")
        self.assertIn("admin_executor.configure_review(", source)
        self.assertIn("require_review=True", source)

    def test_partial_base_review_mid_review_edit_dirty_baseline_and_apply_guards(self):
        import fleet_cockpit_admin as admin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "agent-orchestrator"
            _init_git_repo(repo)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", admin.COMMIT_NAME], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", admin.COMMIT_EMAIL], check=True)
            base0 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", base0], check=True)

            # Create TWO unpushed commits: base0 -> c1 -> c2
            (repo / "app.py").write_text("x = 10\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-s", "-m", "c1"], check=True)
            c1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            t1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()

            (repo / "app.py").write_text("x = 20\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-s", "-m", "c2"], check=True)
            c2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            t2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()

            rstore = admin.CodeReviewStore(root / "code_reviews.json")
            worker = admin.AdminExecutor(
                ops=admin.AdminOps(),
                repo_root=str(root),
                home=str(root / "home"),
                privacy_scan="/bin/true",
                review_store=rstore,
                require_review=True,
            )

            # (1) Reviewing ONLY c1..c2 (HEAD~1) must NOT let push ship unreviewed c1!
            rstore.record_pass(
                tree=t2, commit=c2, base=c1,
                reviewer="claude/opus", writer="antigravity/Gemini Neon (High)",
                repo="agent-orchestrator", source="admin-review",
            )
            with self.assertRaises(admin.AdminDenied):
                worker._require_reviewed_range(str(repo), "origin/main", c2)

            # Once c1 is also reviewed (base0..c1), the full chain base0..c2 passes!
            rstore.record_pass(
                tree=t1, commit=c1, base=base0,
                reviewer="claude/opus", writer="antigravity/Gemini Neon (High)",
                repo="agent-orchestrator", source="admin-review",
            )
            rec = worker._require_reviewed_range(str(repo), "origin/main", c2)
            self.assertIsNotNone(rec)

            # (2) Mid-review edit in ChatEngine must NOT pass or record a receipt
            cstore = CockpitStore(root / "chome")
            cstore.add_project("proj", str(repo), None, "local")
            conv = cstore.create_conversation("proj", "sid-mid")
            rstore2 = admin.CodeReviewStore(root / "code_reviews_mid.json")

            def mid_edit_reviewer(repo, before_head, writer_role, project):
                # Mutate file WHILE review is running!
                (Path(repo) / "app.py").write_text("x = 999\n", encoding="utf-8")
                return {"verdict": "pass", "reason": "", "reviewer": "claude/opus"}

            runner = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = 30\n", encoding="utf-8"), "Done."),
            ])
            engine = chat.ChatEngine(
                store=cstore, vibe=runner, turns_dir=root / "turns-mid",
                code_reviewer=mid_edit_reviewer, review_store=rstore2,
            )
            res = engine.run(conv["id"], "edit app")
            self.assertIn("Not done yet", res.message["text"])
            self.assertIn("changed while code review was running", res.message["text"])
            _, post_tree, _ = chat.repo_head_and_tree(str(repo))
            self.assertIsNone(rstore2.find_pass(tree=post_tree))

            # (3) Pre-existing dirty work excluded from diff must NOT bless tree in review_store
            (repo / "app.py").write_text("x = 40\n", encoding="utf-8")  # dirty BEFORE turn!
            conv2 = cstore.create_conversation("proj", "sid-dirty")
            runner2 = _EditingFakeRunner([
                (lambda d: (d / "extra.py").write_text("z = 1\n", encoding="utf-8"), "Added extra."),
            ])
            engine2 = chat.ChatEngine(
                store=cstore, vibe=runner2, turns_dir=root / "turns-dirty",
                code_reviewer=lambda **kw: {"verdict": "pass", "reason": "", "reviewer": "claude/opus"},
                review_store=rstore2,
            )
            res2 = engine2.run(conv2["id"], "add extra")
            self.assertIn("Reviewed by claude/opus: passed.", res2.message["text"])
            _, dirty_tree, _ = chat.repo_head_and_tree(str(repo))
            self.assertIsNone(rstore2.find_pass(tree=dirty_tree))

            # (4) apply refuses same-family or missing review BEFORE git commit (HEAD unchanged)
            subprocess.run(["git", "-C", str(repo), "checkout", "--", "app.py"], check=True)
            (repo / "extra.py").unlink()
            patch_bytes = (
                b"diff --git a/app.py b/app.py\n"
                b"--- a/app.py\n"
                b"+++ b/app.py\n"
                b"@@ -1 +1 @@\n"
                b"-x = 20\n"
                b"+x = 21\n"
            )
            import hashlib as _hl

            class _BadTaskOps(admin.AdminOps):
                def __init__(self, attempts):
                    self._attempts = attempts

                def task(self, ref):
                    return {"id": "t_bad", "status": "ready", "base_sha": c2,
                            "attempts": self._attempts}

                def export(self, ref):
                    return {"patch": patch_bytes,
                            "digest": _hl.sha256(patch_bytes).hexdigest()}

            # Same-family reviewer -> refused BEFORE git commit!
            worker_same = admin.AdminExecutor(
                ops=_BadTaskOps([
                    {"kind": "worker", "provider": "vibe", "model": "mistral-large-4-0"},
                    {"kind": "review", "provider": "vibe", "model": "mistral-medium-latest", "verdict": "pass"},
                ]),
                repo_root=str(root), home=str(root / "home"),
                review_store=rstore2, require_review=True,
            )
            with self.assertRaises(admin.AdminDenied):
                worker_same.run_risky("apply", {"repo": "agent-orchestrator", "task": "t_bad"})
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip(),
                c2,
            )
            # Missing passing review attempt -> refused BEFORE git commit!
            worker_none = admin.AdminExecutor(
                ops=_BadTaskOps([{"kind": "worker", "provider": "vibe", "model": "deepseek-v4-1-flash-1017"}]),
                repo_root=str(root), home=str(root / "home"),
                review_store=rstore2, require_review=True,
            )
            with self.assertRaises(admin.AdminDenied):
                worker_none.run_risky("apply", {"repo": "agent-orchestrator", "task": "t_bad"})
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip(),
                c2,
            )

    def test_commit_reviewer_excludes_recorded_writers_across_boss_switch_and_rebase(self):
        import fleet_cockpit_admin as admin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "agent-orchestrator"
            _init_git_repo(repo)
            base0 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", base0], check=True)
            (repo / "app.py").write_text("x = 55\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "opus-written"], check=True)
            c1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            t1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()

            rstore = admin.CodeReviewStore(root / "code_reviews.json")
            # Suppose claude/opus wrote c1, and boss has since switched to Gemini!
            rstore.record_writer(tree=t1, commit=c1, writer="claude/opus")

            chosen_models = []

            class _Proc:
                returncode = 0
                stdout = '{"verdict": "pass", "reason": ""}'
                stderr = ""

            def fake_run(argv, **kw):
                if argv[0] == "claude":
                    chosen_models.append("claude/" + argv[argv.index("--model") + 1])
                elif argv[0] == "vibe":
                    chosen_models.append("vibe/" + argv[argv.index("--model") + 1])
                return _Proc()

            cstore = CockpitStore(root / "home")
            cstore.add_project("agent-orchestrator", str(repo), None, "local")
            state = cockpit_server.CockpitState(
                store=cstore, vibe=None, projects_root=str(root),
                turns_dir=str(root / "turns"), ai_home=str(root / "ai"),
            )
            reviewer_fn = cockpit_server.make_commit_reviewer(state, run_cmd=fake_run)
            worker = admin.AdminExecutor(
                ops=admin.AdminOps(), repo_root=str(root), home=str(root / "home"),
                review_store=rstore, require_review=True, commit_reviewer=reviewer_fn,
            )
            out = worker.run_safe("review", {"repo": "agent-orchestrator", "sha": c1})
            self.assertIn("review: pass", out)
            # Must NEVER select claude/opus to review opus-written code!
            self.assertNotIn("claude/opus", chosen_models)
            rec = rstore.find_pass(tree=t1, commit=c1, required_base=base0)
            self.assertIsNotNone(rec)
            self.assertIn("claude/opus", rec["writers"])
            # Recording a pass with ANY writer's model family is refused
            with self.assertRaises(admin.AdminDenied):
                rstore.record_pass(
                    tree=t1, commit=c1, base=base0,
                    reviewer="claude/opus",
                    writers=["antigravity/Gemini Neon (High)", "claude/opus"],
                )

    def test_pending_review_carries_earlier_writers_across_boss_switch_and_evicts_oldest(self):
        import fleet_cockpit_admin as admin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            cstore = CockpitStore(root / "home")
            cstore.add_project("proj", str(repo), None, "local")
            conv = cstore.create_conversation("proj", "sid-sw")
            rstore = admin.CodeReviewStore(root / "code_reviews.json")

            seen_extra = []
            verdicts = [
                {"verdict": "error", "reason": "transient outage", "reviewer": "claude/sonnet"},
                {"verdict": "pass", "reason": "", "reviewer": "vibe/mistral-large-4-0"},
            ]

            def reviewer(repo, before_head, writer_role, project, extra_writers=None):
                seen_extra.append(list(extra_writers or ()))
                return verdicts.pop(0)

            roles = [
                {"provider": "claude", "model": "opus", "effort": "high"},
                {"provider": "antigravity", "model": "Gemini Neon (High)", "effort": "high"},
            ]
            runner = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = 10\n", encoding="utf-8"), "Edited."),
                (lambda d: (d / "app.py").write_text("x = 11\n", encoding="utf-8"), "Tweaked."),
            ])
            engine = chat.ChatEngine(
                store=cstore, vibe=runner, turns_dir=root / "turns",
                resolve=lambda _proj: roles.pop(0),
                runner_factory=lambda _r: runner,
                code_reviewer=reviewer, review_store=rstore,
            )
            r1 = engine.run(conv["id"], "turn 1")
            self.assertIn("Not done yet", r1.message["text"])
            r2 = engine.run(conv["id"], "turn 2")
            self.assertIn("Reviewed by vibe/mistral-large-4-0: passed.", r2.message["text"])
            # Turn 2 review MUST exclude BOTH turn 1's writer (claude/opus) AND turn 2's writer!
            self.assertIn("claude/opus", seen_extra[1])
            self.assertIn("antigravity/Gemini Neon (High)", seen_extra[1])

            # Timestamp-based writer eviction: a low SHA recorded NEWEST must survive eviction!
            orig_max = admin.CODE_REVIEWS_MAX_ENTRIES
            try:
                admin.CODE_REVIEWS_MAX_ENTRIES = 2  # max_writers = 4
                rstore2 = admin.CodeReviewStore(root / "evict.json")
                for i in range(1, 6):
                    # High SHAs written first (older), low SHA '0000...' written LAST (newest!)
                    sha = ("f" * 39 + str(i)) if i < 5 else ("0" * 40)
                    rstore2.record_writer(tree=sha, writer="claude/opus")
                self.assertIn("claude/opus", rstore2.writers_for(["0" * 40]))
            finally:
                admin.CODE_REVIEWS_MAX_ENTRIES = orig_max

            # Uncommitted Turn 1 (claude/opus, passes) + boss switch to Gemini in Turn 2
            # -> Turn 2's tree MUST inherit claude/opus so opus cannot approve it later!
            repo2 = root / "agent-orchestrator"
            _init_git_repo(repo2)
            base_m = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD"], text=True).strip()
            cstore2 = CockpitStore(root / "home2")
            cstore2.add_project("agent-orchestrator", str(repo2), None, "local")
            conv2 = cstore2.create_conversation("agent-orchestrator", "sid-inherit")
            rstore3 = admin.CodeReviewStore(root / "inherit.json")
            roles2 = [
                {"provider": "claude", "model": "opus", "effort": "high"},
                {"provider": "antigravity", "model": "Gemini Neon (High)", "effort": "high"},
            ]
            runner2 = _EditingFakeRunner([
                (lambda d: (d / "app.py").write_text("x = 100\n", encoding="utf-8"), "T1."),
                (lambda d: (d / "app.py").write_text("x = 200\n", encoding="utf-8"), "T2."),
            ])
            engine2 = chat.ChatEngine(
                store=cstore2, vibe=runner2, turns_dir=root / "turns2",
                resolve=lambda _proj: roles2.pop(0),
                runner_factory=lambda _r: runner2,
                code_reviewer=lambda **kw: {"verdict": "pass", "reason": "", "reviewer": "vibe/mistral-large-4-0"},
                review_store=rstore3,
            )
            engine2.run(conv2["id"], "turn 1")
            engine2.run(conv2["id"], "turn 2")
            subprocess.run(["git", "-C", str(repo2), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo2), "commit", "-q", "-m", "both turns"], check=True)
            both_tree = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD^{tree}"], text=True).strip()
            inherited = rstore3.writers_for([both_tree])
            self.assertIn("claude/opus", inherited)
            self.assertIn("antigravity/Gemini Neon (High)", inherited)

            # Activate checks FULL range from live fleet-run commit (not just sha^!)
            live_home = root / "live_home"
            fleet_run = live_home / "fleet-run"
            subprocess.run(["git", "clone", "-q", str(repo2), str(fleet_run)], check=True)
            subprocess.run(["git", "-C", str(fleet_run), "checkout", "-q", base_m], check=True)
            # Add a second commit c2 on top of unreviewed c1 (both on origin/main!)
            c1 = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD"], text=True).strip()
            (repo2 / "app.py").write_text("x = 300\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo2), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo2), "commit", "-q", "-m", "c2"], check=True)
            c2 = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD"], text=True).strip()
            t2 = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD^{tree}"], text=True).strip()
            subprocess.run(["git", "-C", str(repo2), "update-ref", "refs/remotes/origin/main", c2], check=True)
            # Only c1..c2 is reviewed, NOT base_m..c1 -> activate MUST refuse!
            rstore3.record_pass(
                tree=t2, commit=c2, base=c1,
                reviewer="claude/sonnet", writer="antigravity/Gemini Neon (High)",
                repo="agent-orchestrator", source="admin-review",
            )
            act_worker = admin.AdminExecutor(
                ops=admin.AdminOps(), repo_root=str(root), home=str(live_home),
                review_store=rstore3, require_review=True,
            )
            with self.assertRaises(admin.AdminDenied):
                act_worker.run_risky("activate", {"sha": c2})

            # Chained adjacent range receipts (base_m..c2 + c2..c3) cover base_m..c3!
            (repo2 / "app.py").write_text("x = 400\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo2), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo2), "commit", "-q", "-m", "c3"], check=True)
            c3 = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD"], text=True).strip()
            t3 = subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD^{tree}"], text=True).strip()
            rstore3.record_pass(
                tree=t2, commit=c2, base=base_m,
                reviewer="claude/sonnet", writer="antigravity/Gemini Neon (High)",
                repo="agent-orchestrator", source="admin-review",
            )
            rstore3.record_pass(
                tree=t3, commit=c3, base=c2,
                reviewer="claude/opus", writer="antigravity/Gemini Neon (High)",
                repo="agent-orchestrator", source="admin-review",
            )
            chained = act_worker._require_reviewed_range(str(repo2), base_m, c3)
            self.assertIsNotNone(chained)
            self.assertEqual(chained["commit"], c3)

            # Multi-worker task: earlier worker model A cannot approve retry by model B!
            rev_lbl, w_lbls = admin.AdminExecutor._extract_task_reviewers({
                "attempts": [
                    {"kind": "worker", "provider": "claude", "model": "opus"},
                    {"kind": "worker", "provider": "vibe", "model": "deepseek-v4-1-flash-1017"},
                    {"kind": "review", "provider": "claude", "model": "opus", "verdict": "pass"},
                ]
            })
            self.assertEqual(rev_lbl, "claude/opus")
            self.assertEqual(w_lbls, ["claude/opus", "vibe/deepseek-v4-1-flash-1017"])

            # Service version verifier accepts short 7-char SHA prefix as well as full 40-char SHA
            self.assertIn("not actual.startswith(sha)", admin._VERIFY_HOST_SERVICES_SCRIPT)
            self.assertIn("len(sha) < 7", admin._VERIFY_HOST_SERVICES_SCRIPT)


if __name__ == "__main__":
    unittest.main()
