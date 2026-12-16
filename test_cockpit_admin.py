"""The boss conversation's guarded admin actions (``fleet_cockpit_admin``).

Everything here runs without a server and without touching a real host: the
executor's command runner and the queue-facing ops are injected fakes, so the
tests assert the argv that would run, the order it would run in, and -- above
all -- that a hard safety rule is refused in code before anything is prepared.
"""

import os
import unittest

import fleet_cockpit_admin as admin

SHA = "c7dfa73315f2b3871ef9e39362a4c333a451e2ec"


class FakeRunner:
    """Records every argv; answers from a scripted list, then a default."""

    def __init__(self, results=None, default=None):
        self.calls = []
        self.results = list(results or [])
        self.default = default or admin.CommandResult(0, "ok")

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        if self.results:
            return self.results.pop(0)
        return self.default

    def argv(self):
        return [" ".join(call) for call in self.calls]


class FakeOps(admin.AdminOps):
    """A queue stand-in: known runners, recorded pause/resume/preflight."""

    def __init__(self, runners=None):
        self.calls = []
        self._runners = runners if runners is not None else [
            {"runner": "vivobook", "online": True, "paused": False,
             "health": {"ok": True}, "roles": ["work", "review"],
             "providers": ["vibe"], "arch": "amd64", "task_id": None},
            {"runner": "worker1", "online": True, "paused": False,
             "health": {"ok": True}, "roles": ["work"], "providers": ["claude"],
             "arch": "arm64", "task_id": None},
        ]

    def status(self):
        self.calls.append(("status",))
        return "2 machine(s): 2 online, 0 paused; 0 live turn(s) here"

    def runners(self):
        self.calls.append(("runners",))
        return "\n".join("%s online health=ok task=idle"
                         % runner["runner"] for runner in self._runners)

    def machines(self):
        self.calls.append(("machines",))
        return "vivobook amd64 online provider=vibe health=ok paused=no"

    def logs(self, task_id):
        self.calls.append(("logs", task_id))
        return "log for %s" % task_id

    def pause(self, runner):
        self.calls.append(("pause", runner))

    def resume(self, runner):
        self.calls.append(("resume", runner))

    def preflight(self):
        self.calls.append(("preflight",))
        return True


def executor(ops=None, run=None, **kwargs):
    return admin.AdminExecutor(ops=ops if ops is not None else FakeOps(),
                               run=run if run is not None else FakeRunner(),
                               repo_root="/repos", **kwargs)


class TestHardRules(unittest.TestCase):
    """The rules that no prompt and no confirmation can talk past."""

    def refuse(self, action, detail):
        with self.assertRaises(admin.AdminDenied) as caught:
            admin.check_action(action, detail)
        self.assertEqual(caught.exception.status, 403)
        return caught.exception.message

    def test_myprod_is_refused_everywhere(self):
        self.assertIn("Myprod", self.refuse("remote", {
            "host": "oracle-worker-1", "command": "ls ~/Myprod"}))
        self.assertIn("Myprod", self.refuse("apply", {"repo": "myprod"}))
        self.assertIn("Myprod", self.refuse("remote", {
            "host": "oracle-worker-1", "command": "git -C /home/x/Myprod status"}))

    def test_only_agent_orchestrator_is_pushed(self):
        for name in ("bpfilter", "hami", "some-other-repo"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("push", {"repo": name})
        self.assertEqual(admin.check_action("push", {"repo": "agent-orchestrator"}),
                         ("risky", {"repo": "agent-orchestrator"}))
        # A remote command that pushes another repo is refused too.
        self.assertIn("hami", self.refuse("remote", {
            "host": "oracle-worker-1",
            "command": "git push git@github.com:me/hami main"}))

    def test_force_push_and_history_rewrites_are_refused(self):
        for command in ("git push --force origin main",
                        "git push -f origin main",
                        "git push origin main --force-with-lease",
                        "git reset --hard origin/main",
                        "git filter-branch --all"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("remote", {"host": "oracle-worker-1",
                                              "command": command})

    def test_oracle_main_is_only_ever_reached_as_fleet(self):
        for command in ("ssh ubuntu@oracle-main-fleet ls",
                        "ssh root@oracle-main-fleet ls"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("remote", {"host": "oracle-worker-1",
                                              "command": command})
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("remote", {"host": "oracle-main-fleet",
                                          "user": "ubuntu", "command": "ls"})
        self.assertEqual(admin.check_action("remote", {
            "host": "oracle-main-fleet", "command": "ls"}),
            ("risky", {"host": "oracle-main-fleet", "command": "ls"}))

    def test_sudo_destructive_deletes_and_secrets_are_refused(self):
        for command in ("sudo systemctl restart fleet-queue",
                        "rm -rf /",
                        "rm -fr ~/fleet-run",
                        "cat ~/.ssh/id_ed25519",
                        "sed -i x /etc/hosts",
                        "cp x /boot/vmlinuz",
                        "rm -rf /mnt/backup"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("remote", {"host": "oracle-worker-1",
                                              "command": command})

    def test_worktree_and_temp_cleanup_is_allowed(self):
        for command in ("rm -rf /tmp/gate-1234",
                        "rm -rf ~/neon-boss/scratch/gate-r2-part1/build"):
            admin.check_action("remote", {"host": "oracle-worker-1",
                                          "command": command})

    def test_ai_attribution_is_refused(self):
        for message in ("feat: x\n\nGenerated with Claude Code",
                        "fix: y\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
                        "docs: z (copilot)"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("apply", {"task": "t-1", "message": message})

    def test_the_fleet_config_corner_of_dot_config_is_allowed(self):
        # ~/.config itself is refused, the fleet tool's own folder is not.
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("remote", {"host": "oracle-worker-1",
                                          "command": "cat ~/.config/gh/hosts.yml"})
        admin.check_action("remote", {"host": "oracle-worker-1",
                                      "command": "ls ~/.config/fleet-client"})

    def test_unknown_actions_and_detail_keys_are_refused(self):
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("deploy_everything", {})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(admin.AdminError):
            admin.check_action("status", {"sneaky": "x"})
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("push", {"host": "nowhere"})
        self.assertEqual(caught.exception.status, 400)

    def test_restart_is_limited_to_the_three_fleet_services_on_vivobook(self):
        with self.assertRaises(admin.AdminError):
            admin.check_action("restart", {"service": "sshd"})
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("restart", {"service": "fleet-queue",
                                           "host": "oracle-worker-1"})
        self.assertEqual(admin.check_action("restart", {"service": "fleet-cockpit"}),
                         ("risky", {"service": "fleet-cockpit"}))

    def test_apply_needs_a_task_or_a_sha(self):
        with self.assertRaises(admin.AdminError):
            admin.check_action("apply", {})
        with self.assertRaises(admin.AdminError):
            admin.check_action("apply", {"task": "bad id/with/slashes"})
        self.assertEqual(admin.check_action("apply", {"task": "t-1"}),
                         ("risky", {"task": "t-1"}))

    def test_activate_needs_a_sha(self):
        with self.assertRaises(admin.AdminError):
            admin.check_action("activate", {})
        self.assertEqual(admin.check_action("activate", {"sha": SHA}),
                         ("risky", {"sha": SHA}))


class TestPlainWords(unittest.TestCase):
    """The card must read like a sentence, not like a shell command."""

    def test_every_risky_action_has_a_plain_sentence(self):
        self.assertEqual(admin.plain_summary("restart", {"service": "fleet-cockpit"}),
                         "Restart fleet-cockpit on vivobook")
        self.assertEqual(admin.plain_summary("push"),
                         "Push agent-orchestrator commits to main via worker-1 "
                         "after the privacy scan")
        self.assertIn("Activate c7dfa73 across vivobook, worker1, oracle-main",
                      admin.plain_summary("activate", {"sha": SHA}))
        self.assertIn("Apply the finished patch for t-9 to agent-orchestrator",
                      admin.plain_summary("apply", {"task": "t-9"}))
        self.assertEqual(
            admin.plain_summary("remote", {"host": "oracle-main-fleet",
                                           "command": "systemctl --user status fleet-runner"}),
            "Run a command on oracle-main as fleet: "
            "systemctl --user status fleet-runner")

    def test_a_safe_action_has_no_card(self):
        with self.assertRaises(admin.AdminError):
            admin.plain_summary("status", {})


class TestConfirmBoard(unittest.TestCase):
    """One pending card per conversation, single-use, time-limited."""

    def setUp(self):
        self.now = 1000.0
        self.board = admin.ConfirmBoard(ttl=600.0, clock=lambda: self.now)

    def prepare(self, conversation="c1"):
        return self.board.prepare(conversation, "restart",
                                  "Restart fleet-cockpit on vivobook",
                                  {"service": "fleet-cockpit"})

    def test_a_prepared_card_is_what_the_api_publishes(self):
        view = self.prepare()
        self.assertEqual(view["status"], "pending")
        self.assertEqual(view["kind"], "restart")
        self.assertEqual(view["summary"], "Restart fleet-cockpit on vivobook")
        self.assertEqual(view["expires_in"], 600)
        self.assertNotIn("token", " ".join(view))
        self.assertEqual(self.board.pending("c1")["id"], view["id"])
        self.assertIsNone(self.board.pending("c2"))

    def test_only_one_card_per_conversation(self):
        self.prepare()
        with self.assertRaises(admin.AdminError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.status, 409)

    def test_approve_and_cancel_are_single_use(self):
        view = self.prepare()
        resolved = self.board.resolve("c1", view["id"], "approve")
        self.assertEqual(resolved["status"], "approved")
        self.assertIsNone(self.board.pending("c1"))
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", view["id"], "approve")
        self.assertEqual(caught.exception.status, 409)
        other = self.prepare()
        self.assertEqual(self.board.resolve("c1", other["id"], "cancel")["status"],
                         "cancelled")

    def test_an_unknown_or_foreign_id_is_a_404(self):
        view = self.prepare("c1")
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c2", view["id"], "approve")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", "0" * 32, "approve")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", view["id"], "maybe")
        self.assertEqual(caught.exception.status, 400)

    def test_an_expired_card_cancels_itself(self):
        view = self.prepare()
        self.now += 601
        self.assertIsNone(self.board.pending("c1"))
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", view["id"], "approve")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.board.status("c1", view["id"])["status"], "expired")

    def test_claim_runs_an_approved_card_exactly_once(self):
        view = self.prepare()
        self.board.resolve("c1", view["id"], "approve")
        entry, mine = self.board.claim("c1", view["id"])
        self.assertTrue(mine)
        self.assertEqual(entry["kind"], "restart")
        _, again = self.board.claim("c1", view["id"])
        self.assertFalse(again)
        done = self.board.finish("c1", view["id"], "done", "fleet-cockpit: active")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["output"], "fleet-cockpit: active")

    def test_a_cancelled_card_is_never_executed(self):
        view = self.prepare()
        self.board.resolve("c1", view["id"], "cancel")
        entry, mine = self.board.claim("c1", view["id"])
        self.assertFalse(mine)
        self.assertEqual(entry["status"], "cancelled")


class TestAdminTokens(unittest.TestCase):
    def test_a_token_is_stable_per_conversation_and_digest_lookup(self):
        tokens = admin.AdminTokens()
        first = tokens.token_for("c1")
        self.assertEqual(first, tokens.token_for("c1"))
        second = tokens.token_for("c2")
        self.assertNotEqual(first, second)
        self.assertEqual(tokens.conversation_for(tokens.digest(first)), "c1")
        self.assertEqual(tokens.conversation_for(tokens.digest(second)), "c2")
        self.assertIsNone(tokens.conversation_for(tokens.digest("nope")))
        # 32 random bytes of hex, never a guessable value.
        self.assertEqual(len(first), 64)
        self.assertNotIn(first, (second,))


class TestSafeActions(unittest.TestCase):
    """Read-only answers never need a card."""

    def test_read_only_actions_answer_immediately(self):
        ops = FakeOps()
        run = FakeRunner()
        worker = executor(ops=ops, run=run)
        self.assertIn("2 machine(s)", worker.run_safe("status"))
        self.assertIn("vivobook online", worker.run_safe("runners"))
        self.assertIn("provider=vibe", worker.run_safe("machines"))
        self.assertEqual(worker.run_safe("logs", {"task": "t-1"}), "log for t-1")
        self.assertEqual(run.calls, [])  # a safe action runs no command

    def test_a_risky_action_is_not_a_safe_one(self):
        worker = executor()
        with self.assertRaises(admin.AdminError):
            worker.run_safe("push", {})
        with self.assertRaises(admin.AdminError):
            worker.run_risky("status", {})

    def test_logs_needs_a_task(self):
        with self.assertRaises(admin.AdminError):
            executor().run_safe("logs", {})


class TestRiskyExecution(unittest.TestCase):
    """The exact argv an approved action runs, and what it refuses."""

    def test_apply_commits_as_the_human_with_sign_off(self):
        run = FakeRunner([
            admin.CommandResult(0, ""),
            admin.CommandResult(0, "[main abc1234] chore: apply t-1"),
            admin.CommandResult(0, "blackdragoon26 <sankalp.jha9643@gmail.com>\n"
                                   "chore: apply t-1\n\n"
                                   "Signed-off-by: blackdragoon26 <sankalp.jha9643@gmail.com>"),
        ])
        out = executor(run=run).run_risky("apply", {"task": "t-1"})
        commit = [call for call in run.calls if "commit" in call][0]
        self.assertEqual(commit[:2], ["git", "-C"])
        self.assertIn("-s", commit)
        self.assertIn("user.name=blackdragoon26", commit)
        self.assertIn("user.email=sankalp.jha9643@gmail.com", commit)
        self.assertIn("Signed-off-by", out)

    def test_apply_refuses_a_commit_by_anybody_else(self):
        run = FakeRunner([
            admin.CommandResult(0, ""),
            admin.CommandResult(0, "ok"),
            admin.CommandResult(0, "someone <someone@example.com>\nchore: x\n"
                                   "Signed-off-by: someone <someone@example.com>"),
        ])
        with self.assertRaises(admin.AdminError) as caught:
            executor(run=run).run_risky("apply", {"task": "t-1"})
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("blackdragoon26", caught.exception.message)

    def test_apply_refuses_a_commit_without_sign_off(self):
        run = FakeRunner([
            admin.CommandResult(0, ""),
            admin.CommandResult(0, "ok"),
            admin.CommandResult(0, "blackdragoon26 <sankalp.jha9643@gmail.com>\n"
                                   "chore: x"),
        ])
        with self.assertRaises(admin.AdminError) as caught:
            executor(run=run).run_risky("apply", {"task": "t-1"})
        self.assertIn("Signed-off-by", caught.exception.message)

    def test_push_runs_the_privacy_scan_first_and_never_forces(self):
        run = FakeRunner([
            admin.CommandResult(0, "privacy scan: 0 new hits"),
            admin.CommandResult(0, "blackdragoon26 <sankalp.jha9643@gmail.com>\n"
                                   "Signed-off-by: blackdragoon26 <sankalp.jha9643@gmail.com>\n"
                                   "feat: x"),
            admin.CommandResult(0, "pushed"),
        ])
        out = executor(run=run, privacy_scan="/scan.sh",
                       base_sha="c7dfa73").run_risky("push", {})
        self.assertEqual(run.calls[0], ["bash", "/scan.sh", "/repos/agent-orchestrator",
                                        "c7dfa73"])
        remote = run.calls[-1]
        self.assertEqual(remote[0], "ssh")
        self.assertEqual(remote[1], "fleet@oracle-worker-1")
        self.assertIn("git push origin HEAD:main", remote[2])
        self.assertNotIn("--force", remote[2])
        self.assertNotIn("-f", remote[2].split())
        self.assertIn("privacy scan: clean", out)

    def test_a_failing_privacy_scan_blocks_the_push(self):
        run = FakeRunner([admin.CommandResult(1, "1 new hit: secrets-audit")])
        with self.assertRaises(admin.AdminDenied) as caught:
            executor(run=run, privacy_scan="/scan.sh").run_risky("push", {})
        self.assertIn("privacy scan", caught.exception.message)
        self.assertEqual(len(run.calls), 1)  # nothing was pushed

    def test_push_without_a_configured_scan_is_refused(self):
        run = FakeRunner()
        with self.assertRaises(admin.AdminDenied):
            executor(run=run).run_risky("push", {})
        self.assertEqual(run.calls, [])

    def test_push_refuses_a_commit_without_sign_off(self):
        run = FakeRunner([
            admin.CommandResult(0, "clean"),
            admin.CommandResult(0, "blackdragoon26 <sankalp.jha9643@gmail.com>\n"
                                   "feat: x"),
        ])
        with self.assertRaises(admin.AdminDenied) as caught:
            executor(run=run, privacy_scan="/scan.sh").run_risky("push", {})
        self.assertIn("Signed-off-by", caught.exception.message)

    def test_restart_goes_through_systemctl_user(self):
        run = FakeRunner([admin.CommandResult(0, ""),
                          admin.CommandResult(0, "active")])
        out = executor(run=run).run_risky("restart", {"service": "fleet-cockpit"})
        self.assertEqual(run.calls[0], ["systemctl", "--user", "restart",
                                        "fleet-cockpit.service"])
        self.assertIn("fleet-cockpit: active", out)

    def test_remote_uses_an_ssh_argv_and_the_fleet_user(self):
        run = FakeRunner([admin.CommandResult(0, "ok")])
        executor(run=run).run_risky("remote", {"host": "oracle-main-fleet",
                                               "command": "systemctl --user is-active fleet-runner"})
        self.assertEqual(run.calls[0][:2],
                         ["ssh", "fleet@oracle-main-fleet"])
        self.assertEqual(run.calls[0][2], "systemctl --user is-active fleet-runner")


class TestActivation(unittest.TestCase):
    """The careful order: pause, backups, queue first, runners, cockpit, resume."""

    def test_the_plan_pauses_before_swapping_and_resumes_last(self):
        steps = admin.activation_steps(SHA)
        phases = [step.phase for step in steps]
        self.assertEqual(phases, sorted(phases))
        self.assertEqual(phases[0], 0)
        self.assertEqual(phases[-1], 8)
        pause = [step for step in steps if step.ops_action == "pause"]
        resume = [step for step in steps if step.ops_action == "resume"]
        self.assertEqual([step.runner for step in pause],
                         ["vivobook", "worker1", "oracle-main"])
        self.assertEqual([step.runner for step in resume],
                         ["vivobook", "worker1", "oracle-main"])
        self.assertEqual([step.host for step in steps if step.phase == 2].count(
            "oracle-worker-1"), 2)  # tree backup + the sqlite queue.db backup

    def test_the_restarts_are_in_the_required_order(self):
        run = FakeRunner()
        ops = FakeOps()
        executor(ops=ops, run=run).run_risky("activate", {"sha": SHA})
        argv = run.argv()
        queue = next(index for index, line in enumerate(argv)
                     if "restart fleet-queue.service" in line)
        runners = next(index for index, line in enumerate(argv)
                       if "restart fleet-runner.service" in line)
        cockpit = next(index for index, line in enumerate(argv)
                       if "restart fleet-cockpit.service" in line)
        self.assertLess(queue, runners)
        self.assertLess(runners, cockpit)
        # every pause happened before the first swap, every resume after.
        first_swap = next(index for index, line in enumerate(argv)
                          if "checkout" in line)
        paused = [index for index, call in enumerate(ops.calls) if call[0] == "pause"]
        self.assertEqual(len(paused), 3)
        self.assertEqual(ops.calls[0], ("preflight",))
        # every pause is before anything was swapped
        self.assertEqual([call for call in ops.calls
                          if call[0] in ("preflight", "pause", "resume")],
                         [("preflight",), ("pause", "vivobook"),
                          ("pause", "worker1"), ("pause", "oracle-main"),
                          ("resume", "vivobook"), ("resume", "worker1"),
                          ("resume", "oracle-main"), ("preflight",)])
        self.assertEqual(ops.calls[-5:], [("resume", "vivobook"),
                                          ("resume", "worker1"),
                                          ("resume", "oracle-main"),
                                          ("preflight",), ("runners",)])
        self.assertGreater(first_swap, 0)

    def test_a_failed_step_stops_the_activation_without_resuming(self):
        # The queue restart fails: no runner, cockpit or resume step runs.
        results = [admin.CommandResult(0, "ok")] * 8
        results.append(admin.CommandResult(1, "Job for fleet-queue.service failed"))
        run = FakeRunner(results)
        ops = FakeOps()
        with self.assertRaises(admin.AdminError) as caught:
            executor(ops=ops, run=run).run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("fleet-queue", caught.exception.message)
        self.assertFalse([call for call in ops.calls if call[0] == "resume"])
        self.assertFalse([line for line in run.argv() if "fleet-cockpit" in line])

    def test_preflight_refuses_a_busy_fleet(self):
        ops = FakeOps(runners=[{"runner": "vivobook", "online": True,
                                "paused": False, "health": {"ok": True},
                                "task_id": "t-busy"}])

        class Busy(admin.AdminOps):
            def __init__(self, inner):
                self.inner = inner
                self.calls = []

            def runners(self):
                return self.inner.runners()

            def preflight(self):
                self.paused = True
                raise admin.AdminError(409, "pre-flight failed: vivobook still "
                                            "has task t-busy")

            def pause(self, runner):
                raise AssertionError("nothing may pause after a failed preflight")

        with self.assertRaises(admin.AdminError) as caught:
            executor(ops=Busy(ops), run=FakeRunner()).run_risky(
                "activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("t-busy", caught.exception.message)

    def test_no_activation_command_touches_a_forbidden_place(self):
        run = FakeRunner()
        executor(run=run).run_risky("activate", {"sha": SHA})
        for line in run.argv():
            lowered = line.casefold()
            self.assertNotIn("myprod", lowered)
            self.assertNotIn("--force", lowered)
            self.assertNotIn("sudo", lowered)
            self.assertNotIn("rm -rf", lowered)


class TestDryRun(unittest.TestCase):
    """The diagnostics mode reports the command and runs nothing."""

    def test_a_dry_run_executor_runs_no_subprocess(self):
        worker = admin.AdminExecutor(ops=FakeOps(), dry_run=True,
                                     repo_root="/repos",
                                     privacy_scan="/scan.sh")
        out = worker.run_risky("restart", {"service": "fleet-cockpit"})
        self.assertIn("fleet-cockpit:", out)
        self.assertIn("would run:", out)

    def test_a_dry_run_activation_walks_the_whole_plan(self):
        worker = admin.AdminExecutor(ops=FakeOps(), dry_run=True,
                                     repo_root="/repos")
        out = worker.run_risky("activate", {"sha": SHA})
        self.assertIn("== 4: restart fleet-queue first (worker1)", out)
        self.assertIn("fleet-queue.service", out)
        self.assertIn("== 8: verify: every runner back and healthy", out)


class TestInstalledHelper(unittest.TestCase):
    """The helper text the server deploys (never a secret in it)."""

    def test_the_helper_reads_its_wiring_from_the_environment(self):
        script = admin.FLEET_ADMIN_SCRIPT
        for name in ("FLEET_ADMIN_URL", "FLEET_ADMIN_TOKEN",
                     "FLEET_ADMIN_CONVERSATION"):
            self.assertIn(name, script)
        self.assertIn("/v1/admin/run", script)
        self.assertIn("/v1/admin/pending/", script)
        self.assertIn("Cancelled by user", script)
        # It never prints the token, and it exits non-zero on a cancel.
        self.assertNotIn("print(token", script)
        self.assertNotIn("sys.stdout.write(token", script)

    def test_the_helper_is_a_valid_python_script(self):
        compile(admin.FLEET_ADMIN_SCRIPT, "fleet-admin", "exec")


if __name__ == "__main__":
    unittest.main()
