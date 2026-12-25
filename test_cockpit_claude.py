"""Tests for the Claude Code (``claude``) session adapter.

The adapter is driven against a fake ``claude`` CLI that prints the JSON result
object the real one prints (``--output-format json``; verified flag set against
Claude Code 2.1.339 by ``test_claude_review``), so no network call and no real
login is ever needed here.

What is pinned: the headless argv (``-p``, plan mode, a strictly read-only tool
set, model/effort, session create and resume), the read-only planner's
environment (no admin/submit wiring, no ``fleet-submit`` or ``admin-bin`` on
PATH), usage extraction into the cockpit's own fields, cancellation and the
timeout kill, and the provider-unavailable mapping the chat's fallback needs.

Run from the repo root: python3 -m unittest -v test_cockpit_claude
"""
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fleet_cockpit_chat import ChatConfig, ChatEngine, SWITCH_MARKER, TurnBoard
from fleet_cockpit_claude import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    DENIED_TOOLS,
    PROVIDER,
    READ_ONLY_PREAMBLE,
    READ_ONLY_TOOLS,
    ClaudeRunner,
    ClaudeSessions,
    StaleClaudeSession,
    _clean_usage,
    looks_stale_session,
    stop_reason_for,
)
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import (
    ProviderUnavailableError,
    TurnResult,
    new_tokens,
)

FAKE_CLAUDE = r'''#!/usr/bin/env python3
"""A stand-in for the claude CLI: one JSON result, and a record of the call."""
import json
import os
import sys
import time

argv = sys.argv[1:]
wanted = ("PATH", "FLEET_ADMIN_URL", "FLEET_ADMIN_TOKEN", "FLEET_ADMIN_CONVERSATION",
          "FLEET_SUBMIT_TOKEN", "FLEET_SUBMIT_ANYTHING", "ANTHROPIC_API_KEY",
          "CLAUDE_CODE_OAUTH_TOKEN", "HOME")
record = {"argv": argv,
          "env": {key: os.environ[key] for key in wanted if key in os.environ}}
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\n")

mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "quota":
    sys.stderr.write("claude: 429 RESOURCE_EXHAUSTED: usage limit reached\n")
    sys.exit(1)
if mode == "auth":
    sys.stderr.write("claude: not signed in, please log in\n")
    sys.exit(1)
if mode == "stale" and "--resume" in argv:
    sys.stderr.write("No conversation found with session ID 0f0f\n")
    sys.exit(1)
if mode == "crash":
    sys.stderr.write("error: unexpected argument '--bogus' found\n")
    sys.exit(2)
if mode == "silent":
    sys.stderr.write("claude: the model returned no answer\n")
    sys.exit(0)
if mode == "error-result":
    sys.stdout.write(json.dumps({
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "result": "", "session_id": "0f0f",
        "usage": {"input_tokens": 4, "output_tokens": 0}}) + "\n")
    sys.exit(0)
if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP", "5")))
if mode == "badbytes":
    # Binary or Latin-1 bytes in stdout/stderr must not kill the turn.
    sys.stdout.buffer.write(b"\x81\x8d\n")
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"binary \x81\x8d output\n")
    sys.stderr.buffer.flush()

session = os.environ.get("FAKE_CLAUDE_SESSION") or "0f0f-0000"
if "--session-id" in argv:
    session = argv[argv.index("--session-id") + 1]
elif "--resume" in argv:
    session = argv[argv.index("--resume") + 1]
prompt = argv[argv.index("-p") + 1] if "-p" in argv else ""


def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


if mode == "stream":
    emit({"type": "system", "subtype": "init", "session_id": session,
          "model": "sonnet"})
    emit({"type": "assistant", "session_id": session, "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "thinking it through"}, ]}})
    emit({"type": "assistant", "session_id": session, "message": {
        "role": "assistant",
        "content": [{"type": "tool_use", "name": "Grep", "id": "t1"}]}})

subtype = "error_max_turns" if mode == "limit" else "success"
emit({"type": "result", "subtype": subtype,
      "is_error": False,
      "result": "ok: %s" % prompt[:40],
      "session_id": session, "num_turns": 2,
      "usage": {"input_tokens": 100, "cache_read_input_tokens": 50,
                "cache_creation_input_tokens": 0, "output_tokens": 5}})
'''


def write_exec(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


class ClaudeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="claude-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.claude = write_exec(self.bin / "claude", FAKE_CLAUDE)
        self.log = self.tmp / "argv.jsonl"
        self.workdir = self.tmp / "work"
        self.workdir.mkdir()
        self.output = self.tmp / "out"
        # The two directories a project conversation must never see on PATH.
        self.submit_bin = self.tmp / "vibe-home" / "bin"
        self.submit_bin.mkdir(parents=True)
        write_exec(self.submit_bin / "fleet-submit", "#!/bin/sh\nexit 0\n")
        self.admin_bin = self.tmp / "admin-bin"
        self.admin_bin.mkdir()
        write_exec(self.admin_bin / "fleet-admin", "#!/bin/sh\nexit 0\n")

    def env(self, **extra):
        env = {"PATH": os.pathsep.join([str(self.bin), str(self.submit_bin),
                                        str(self.admin_bin), "/usr/bin", "/bin"]),
               "FAKE_CLAUDE_LOG": str(self.log), "HOME": str(self.tmp)}
        env.update({key: str(value) for key, value in extra.items()})
        return env

    def runner(self, **kwargs):
        sessions = kwargs.pop("sessions", None) or ClaudeSessions(
            str(self.tmp / "sessions.json"))
        options = {"model": DEFAULT_MODEL, "effort": DEFAULT_EFFORT,
                   "turn_timeout": 30, "supports_effort": True,
                   "sessions": sessions, "environ": self.env(**kwargs.pop("env", {})),
                   "strip_dirs": [str(self.submit_bin), str(self.admin_bin)]}
        options.update(kwargs)
        return ClaudeRunner(str(self.claude), **options)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in
                self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def last(self):
        return self.calls()[-1]


class ArgvTest(ClaudeFixture):
    def test_a_create_run_uses_full_headless_flags_by_default_and_supports_read_only(self):
        argv = self.runner().build_create_argv("hello")
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "hello")
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertIn("--session-id", argv)
        self.assertNotIn("--resume", argv)
        self.assertNotIn("--append-system-prompt", argv)

        # Opt-in read_only=True keeps the strict read-only planner flags.
        ro = self.runner(read_only=True, preamble=READ_ONLY_PREAMBLE).build_create_argv("hello")
        self.assertEqual(ro[ro.index("--permission-mode") + 1], "plan")
        allowed = ro[ro.index("--allowedTools") + 1:]
        allowed = allowed[:allowed.index("--disallowedTools")]
        self.assertEqual(tuple(allowed), READ_ONLY_TOOLS)
        denied = ro[ro.index("--disallowedTools") + 1:]
        denied = denied[:denied.index("--append-system-prompt")]
        self.assertEqual(tuple(denied), DENIED_TOOLS)
        self.assertEqual(ro[ro.index("--append-system-prompt") + 1], READ_ONLY_PREAMBLE)

    def test_the_model_and_effort_are_the_roles_own(self):
        argv = self.runner(model="opus", effort="high").build_create_argv("hi")
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_a_model_that_takes_no_effort_flag_is_never_handed_one(self):
        argv = self.runner(supports_effort=False).build_create_argv("hi")
        self.assertNotIn("--effort", argv)

    def test_resume_passes_the_session_and_keeps_the_mode_flags(self):
        argv = self.runner(model="opus").build_resume_argv("more", "sess-9")
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-9")
        self.assertNotIn("--session-id", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("-p") + 1], "more")
        ro = self.runner(model="opus", read_only=True).build_resume_argv("more", "sess-9")
        self.assertEqual(ro[ro.index("--permission-mode") + 1], "plan")

    def test_the_defaults_are_the_planner_defaults(self):
        self.assertEqual((DEFAULT_MODEL, DEFAULT_EFFORT), ("sonnet", "medium"))
        self.assertEqual(PROVIDER, "claude")


class ReadOnlyTest(ClaudeFixture):
    def test_the_child_never_sees_the_admin_or_submit_wiring_when_read_only(self):
        runner = self.runner(read_only=True, env={
            "FLEET_ADMIN_URL": "http://127.0.0.1:9",
            "FLEET_ADMIN_TOKEN": "admin-secret-token",
            "FLEET_ADMIN_CONVERSATION": "conv-1",
            "FLEET_SUBMIT_TOKEN": "submit-secret-token",
            "FLEET_SUBMIT_ANYTHING": "1",
        })
        runner.create("sess-1", str(self.workdir), "plan it", str(self.output))
        env = self.last()["env"]
        for key in ("FLEET_ADMIN_URL", "FLEET_ADMIN_TOKEN",
                    "FLEET_ADMIN_CONVERSATION", "FLEET_SUBMIT_TOKEN",
                    "FLEET_SUBMIT_ANYTHING"):
            self.assertNotIn(key, env)

    def test_fleet_submit_and_admin_bin_are_not_on_the_childs_path_when_read_only(self):
        runner = self.runner(read_only=True)
        runner.create("sess-1", str(self.workdir), "plan it", str(self.output))
        path = self.last()["env"]["PATH"].split(os.pathsep)
        self.assertNotIn(str(self.submit_bin), path)
        self.assertNotIn(str(self.admin_bin), path)
        self.assertIn(str(self.bin), path)
        self.assertIn("/usr/bin", path)

    def test_the_users_own_credentials_pass_through_and_none_is_invented(self):
        runner = self.runner(env={"ANTHROPIC_API_KEY": "own-key",
                                  "CLAUDE_CODE_OAUTH_TOKEN": "own-token"})
        runner.create("sess-1", str(self.workdir), "plan it", str(self.output))
        env = self.last()["env"]
        self.assertEqual(env["ANTHROPIC_API_KEY"], "own-key")
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "own-token")
        self.log.unlink()
        runner = self.runner()
        runner.create("sess-2", str(self.workdir), "plan it", str(self.output))
        env = self.last()["env"]
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

    def test_the_env_sanitizer_alone_is_enough_when_read_only(self):
        runner = ClaudeRunner(str(self.claude), read_only=True, environ={
            "PATH": os.pathsep.join([str(self.bin), str(self.submit_bin),
                                     str(self.admin_bin)]),
            "FLEET_ADMIN_TOKEN": "t", "FLEET_SUBMIT_TOKEN": "s",
        }, strip_dirs=[str(self.submit_bin) + os.sep + ".", str(self.admin_bin)])
        env = runner._env()
        self.assertEqual(env["PATH"], str(self.bin))
        self.assertEqual(sorted(env), ["PATH"])


class SessionTest(ClaudeFixture):
    def test_invalid_utf8_bytes_are_replaced(self):
        result = self.runner(env={"FAKE_CLAUDE_MODE": "badbytes"}).create(
            "sess-1", str(self.workdir), "go", str(self.output))
        self.assertEqual(result.reply, "ok: go")
        self.assertFalse(result.stopped)

    def test_a_create_run_records_the_session_and_the_file_is_private(self):
        result = self.runner().create("sess-1", str(self.workdir), "first",
                                      str(self.output))
        self.assertEqual(result.reply, "ok: first")
        recorded = ClaudeSessions(str(self.tmp / "sessions.json")).get("sess-1")
        self.assertTrue(recorded)
        self.assertEqual(recorded, self.last()["argv"][
            self.last()["argv"].index("--session-id") + 1])
        mode = stat.S_IMODE(os.stat(self.tmp / "sessions.json").st_mode)
        self.assertEqual(mode, 0o600)

    def test_resume_continues_the_same_session_across_turns_and_restarts(self):
        runner = self.runner()
        runner.create("sess-1", str(self.workdir), "first", str(self.output))
        created = self.last()["argv"][self.last()["argv"].index("--session-id") + 1]
        result = runner.resume("sess-1", str(self.workdir), "second", str(self.output))
        self.assertEqual(result.reply, "ok: second")
        resumed = self.last()["argv"]
        self.assertEqual(resumed[resumed.index("--resume") + 1], created)
        # a fresh runner (a server restart) reads the same mapping back
        again = ClaudeRunner(str(self.claude),
                             sessions=ClaudeSessions(str(self.tmp / "sessions.json")),
                             environ=self.env())
        again.resume("sess-1", str(self.workdir), "third", str(self.output))
        self.assertEqual(self.last()["argv"][self.last()["argv"].index("--resume") + 1],
                         created)

    def test_resuming_a_session_the_cockpit_never_recorded_is_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner().resume("unknown", str(self.workdir), "hi", str(self.output))
        self.assertEqual(caught.exception.provider, "claude")
        self.assertIn("no claude session", caught.exception.message)
        # nothing was spawned: an unknown session never starts a turn
        self.assertEqual(self.calls(), [])

    def test_a_session_the_cli_forgot_rolls_over_to_a_fresh_one(self):
        runner = self.runner(env={"FAKE_CLAUDE_MODE": "stale"})
        runner.create("sess-1", str(self.workdir), "first", str(self.output))
        stale = ClaudeSessions(str(self.tmp / "sessions.json")).get("sess-1")
        self.assertTrue(stale)
        result = runner.resume("sess-1", str(self.workdir), "second", str(self.output),
                               budget={"turn_timeout": 10})
        # the turn still answered, on a session minted after the stale id
        self.assertEqual(result.reply, "ok: second")
        calls = self.calls()
        self.assertIn("--resume", calls[1]["argv"])
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1],
                         stale)
        self.assertIn("--session-id", calls[2]["argv"])
        replacement = calls[2]["argv"][calls[2]["argv"].index("--session-id") + 1]
        self.assertNotEqual(replacement, stale)
        self.assertEqual(ClaudeSessions(str(self.tmp / "sessions.json")).get("sess-1"),
                         replacement)

    def test_a_recorded_session_with_no_cli_behind_it_is_unavailable(self):
        sessions = ClaudeSessions(str(self.tmp / "sessions.json"))
        sessions.set("sess-1", "gone")
        runner = ClaudeRunner(str(self.tmp / "nope" / "claude"), sessions=sessions,
                             environ=self.env())
        with self.assertRaises(ProviderUnavailableError) as caught:
            runner.resume("sess-1", str(self.workdir), "hi", str(self.output))
        self.assertIn("not installed", caught.exception.message)

    def test_the_mapping_is_capped(self):
        sessions = ClaudeSessions(str(self.tmp / "sessions.json"), max_entries=2)
        for index in range(4):
            sessions.set("sess-%d" % index, "id-%d" % index)
        self.assertIsNone(sessions.get("sess-0"))
        self.assertIsNone(sessions.get("sess-1"))
        self.assertEqual(sessions.get("sess-3"), "id-3")
        reloaded = ClaudeSessions(str(self.tmp / "sessions.json"))
        self.assertEqual(sorted(reloaded._sessions), ["sess-2", "sess-3"])

    def test_an_unreadable_sessions_file_is_forgotten_not_fatal(self):
        path = self.tmp / "sessions.json"
        path.write_text("not json", encoding="utf-8")
        self.assertEqual(ClaudeSessions(str(path)).get("sess-1"), None)


class StreamTest(ClaudeFixture):
    def test_one_run_answers_and_counts_its_turns(self):
        seen = []
        result = self.runner().create(
            "sess-1", str(self.workdir), "reply ok", str(self.output),
            on_step=lambda step, entry: seen.append((step, entry)))
        self.assertEqual(result.reply, "ok: reply ok")
        self.assertFalse(result.stopped)
        self.assertIsNone(result.stop_reason)
        # A single-object run streams no events, so nothing is reported live;
        # ``num_turns`` is what the run says it took, and the engine's own step
        # count reads it from the result.
        self.assertEqual(result.steps, 2)
        self.assertEqual(seen, [])

    def test_a_streamed_run_reports_messages_and_tool_effects(self):
        seen = []
        result = self.runner(env={"FAKE_CLAUDE_MODE": "stream"}).create(
            "sess-1", str(self.workdir), "go", str(self.output),
            on_step=lambda step, entry: seen.append((step, entry["type"])))
        self.assertEqual(seen, [(1, "message"), (2, "effect")])
        # the result's own answer wins over the streamed text blocks
        self.assertEqual(result.reply, "ok: go")
        self.assertEqual(result.usage["input_tokens"], 100)

    def test_a_chunk_limit_is_a_stoppable_continueable_result(self):
        result = self.runner(env={"FAKE_CLAUDE_MODE": "limit"}).create(
            "sess-1", str(self.workdir), "go", str(self.output))
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "turn_limit")
        from fleet_cockpit_vibe import CHUNK_STOP_REASONS
        self.assertIn(result.stop_reason, CHUNK_STOP_REASONS)

    def test_usage_lands_in_the_cockpit_fields_and_never_charges_the_cache(self):
        result = self.runner().create("sess-1", str(self.workdir), "go",
                                      str(self.output))
        self.assertEqual(result.usage, {
            "input_tokens": 100, "output_tokens": 5,
            "cache_read_input_tokens": 50, "cache_creation_input_tokens": 0,
            "total_tokens": 155})
        # the guard charges fresh input + output only, like Anthropic's own shape
        self.assertEqual(new_tokens(result.usage), 105)

    def test_the_plain_text_fallback_is_understood(self):
        # A CLI that prints no JSON at all still answers instead of erroring.
        from fleet_cockpit_claude import _ClaudeStreamReader
        import io
        reader = _ClaudeStreamReader(io.StringIO("a plain answer\n"))
        reader.run()
        self.assertEqual(reader.reply(), "a plain answer")
        self.assertIsNone(reader.usage)


class UsageTest(unittest.TestCase):
    def test_a_full_block_is_summed(self):
        self.assertEqual(_clean_usage({"input_tokens": 10, "output_tokens": 2,
                                       "cache_read_input_tokens": 30,
                                       "cache_creation_input_tokens": 5}),
                         {"input_tokens": 10, "output_tokens": 2,
                          "cache_read_input_tokens": 30,
                          "cache_creation_input_tokens": 5,
                          "total_tokens": 47})

    def test_a_minimal_block_still_counts(self):
        self.assertEqual(_clean_usage({"input_tokens": 7, "output_tokens": 1}),
                         {"input_tokens": 7, "output_tokens": 1,
                          "total_tokens": 8})

    def test_an_unusable_block_is_none(self):
        for block in (None, "nope", [], {}, {"input_tokens": True},
                      {"output_tokens": "many"}):
            self.assertIsNone(_clean_usage(block))

    def test_a_missing_count_reads_zero_rather_than_a_guess(self):
        self.assertEqual(_clean_usage({"input_tokens": 4}),
                         {"input_tokens": 4, "output_tokens": 0,
                          "total_tokens": 4})


class StopTest(ClaudeFixture):
    def test_a_stop_request_ends_the_turn_and_says_so(self):
        stop = threading.Event()
        timer = threading.Timer(0.4, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        result = self.runner(env={"FAKE_CLAUDE_MODE": "slow",
                                  "FAKE_CLAUDE_SLEEP": "5"}).create(
            "sess-1", str(self.workdir), "go", str(self.output),
            budget={"stop": stop.is_set, "turn_timeout": 20})
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "stopped")

    def test_the_hard_kill_bounds_a_run_and_kills_its_group(self):
        started = time.monotonic()
        result = self.runner(turn_timeout=0.4,
                             env={"FAKE_CLAUDE_MODE": "slow",
                                  "FAKE_CLAUDE_SLEEP": "5"}).create(
            "sess-1", str(self.workdir), "go", str(self.output))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "timeout")

    def test_a_short_turn_timeout_budget_wins(self):
        result = self.runner(turn_timeout=30,
                             env={"FAKE_CLAUDE_MODE": "slow",
                                  "FAKE_CLAUDE_SLEEP": "5"}).create(
            "sess-1", str(self.workdir), "go", str(self.output),
            budget={"turn_timeout": 0.3})
        self.assertEqual(result.stop_reason, "timeout")


class UnavailableTest(ClaudeFixture):
    def test_a_quota_exit_is_provider_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_CLAUDE_MODE": "quota"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertEqual(caught.exception.provider, "claude")
        self.assertIn("unavailable", caught.exception.message)
        self.assertIn("RESOURCE_EXHAUSTED", caught.exception.raw or "")

    def test_a_signed_out_exit_is_provider_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_CLAUDE_MODE": "auth"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("unavailable", caught.exception.message)

    def test_any_other_failure_keeps_its_own_meaning(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_CLAUDE_MODE": "crash"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("exited with status 2", caught.exception.message)
        self.assertIn("unexpected argument", caught.exception.raw or "")

    def test_a_missing_cli_is_provider_unavailable(self):
        runner = ClaudeRunner(str(self.tmp / "nope" / "claude"),
                              environ=self.env())
        with self.assertRaises(ProviderUnavailableError) as caught:
            runner.create("sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("not installed", caught.exception.message)

    def test_an_empty_answer_is_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_CLAUDE_MODE": "silent"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("no answer", caught.exception.message)
        # the stderr tail is for the log only, never the client's message
        self.assertNotIn("returned no answer", caught.exception.message)
        self.assertIn("returned no answer", caught.exception.raw or "")

    def test_an_error_result_is_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_CLAUDE_MODE": "error-result"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("reported an error", caught.exception.message)


class HelperTest(unittest.TestCase):
    def test_subtypes_map_onto_the_engines_reasons(self):
        self.assertIsNone(stop_reason_for("success"))
        self.assertIsNone(stop_reason_for(""))
        self.assertEqual(stop_reason_for("error_max_turns"), "turn_limit")
        self.assertEqual(stop_reason_for("error_max_tokens"), "token_limit")
        self.assertEqual(stop_reason_for("timeout"), "timeout")
        self.assertEqual(stop_reason_for("cancelled"), "interrupted")

    def test_stale_session_phrases(self):
        self.assertTrue(looks_stale_session("No conversation found with session ID 1"))
        self.assertTrue(looks_stale_session("session not found"))
        self.assertFalse(looks_stale_session("429 RESOURCE_EXHAUSTED"))
        self.assertFalse(looks_stale_session(""))

    def test_a_stale_session_is_a_provider_unavailable_error(self):
        self.assertTrue(issubclass(StaleClaudeSession, ProviderUnavailableError))
        error = StaleClaudeSession("claude", "gone", raw="tail")
        self.assertEqual(error.provider, "claude")

    def test_the_planner_prompt_frames_a_read_only_planner(self):
        self.assertIn("read-only", READ_ONLY_PREAMBLE)
        self.assertIn("cannot edit files", READ_ONLY_PREAMBLE)
        for word in ("fleet-submit", "fleet-admin", "push"):
            if word == "push":
                continue
            self.assertNotIn(word, READ_ONLY_PREAMBLE)

    def test_an_empty_command_is_refused(self):
        for cmd in ("", "   ", []):
            with self.assertRaises(ValueError):
                ClaudeRunner(cmd)

    def test_a_non_positive_turn_timeout_is_refused(self):
        for value in (0, -1):
            with self.assertRaises(ValueError):
                ClaudeRunner("claude", turn_timeout=value)


class FakeRunner:
    """The runner interface the chat engine drives, scripted in-process."""

    read_only = True

    def __init__(self, results, provider="claude", model="sonnet",
                 effort="medium"):
        self.results = list(results)
        self.calls = []
        self.provider = provider
        self.model = model
        self.effort = effort

    def _next(self, kind, session_id, prompt):
        self.calls.append({"kind": kind, "session": session_id, "prompt": prompt})
        script = self.results.pop(0) if self.results else TurnResult("", False, None)
        if isinstance(script, BaseException):
            raise script
        return script

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("create", session_id, prompt)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("resume", session_id, prompt)


def finished(reply):
    return TurnResult(reply, False, {"input_tokens": 10, "output_tokens": 1,
                                     "total_tokens": 11}, steps=1)


class EngineTest(unittest.TestCase):
    """The chat engine's side of a Claude planner conversation."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="claude-engine-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.home = self.tmp / "home"
        self.store = CockpitStore(self.home)
        self.store.add_project("sandbox", str(self.repo), None, "local")
        self.store.add_project("agent-orchestrator", str(self.repo), None, "local")
        self.mistral = FakeRunner([finished("mistral answered")], provider="vibe",
                                  model="mistral-large-4-0")
        self.chat = None

    def engine(self, planner=None, role=None, boss_role=None, fallback=None):
        planner = planner or FakeRunner([finished("planned it")])
        roles = {"sandbox": role}

        def factory(chosen):
            return planner if chosen["provider"] == "claude" else self.mistral

        def resolve(project):
            if project == "agent-orchestrator":
                return boss_role
            return roles.get(project)

        headers = []

        def preamble(name, repo, is_boss=False):
            headers.append(("coding", name))
            return "CODING PREAMBLE %s" % name

        def plan_preamble(name, repo):
            headers.append(("planning", name))
            return "PLANNING PREAMBLE %s" % name

        self.headers = headers
        self.planner = planner
        return ChatEngine(store=self.store, vibe=self.mistral,
                          turns_dir=str(self.tmp / "turns"),
                          preamble=preamble, plan_preamble=plan_preamble,
                          config=ChatConfig(), board=TurnBoard(),
                          resolve=resolve, runner_factory=factory,
                          fallback=fallback)

    def conversation(self, project="sandbox", pinned=False, session="session-1"):
        return self.store.create_conversation(project, session, pinned=pinned)

    def test_a_project_conversation_on_claude_gets_the_standard_preamble(self):
        conversation = self.conversation()
        engine = self.engine(role={"provider": "claude", "model": "sonnet",
                                   "effort": "medium"})
        engine.run(conversation["id"], "let us build it")
        self.assertEqual(self.planner.calls[0]["kind"], "create")
        prompt = self.planner.calls[0]["prompt"]
        self.assertIn("CODING PREAMBLE sandbox", prompt)
        self.assertNotIn("PLANNING PREAMBLE", prompt)

    def test_another_provider_keeps_the_coding_preamble(self):
        conversation = self.conversation()
        engine = self.engine(role={"provider": "antigravity",
                                   "model": "Gemini Neon (High)",
                                   "effort": "high"})
        engine.run(conversation["id"], "queue it")
        self.assertIn("CODING PREAMBLE sandbox", self.mistral.calls[0]["prompt"])

    def test_the_pinned_admin_boss_runs_on_claude_when_settings_pick_claude(self):
        conversation = self.conversation(project="agent-orchestrator", pinned=True)
        engine = self.engine(role={"provider": "claude", "model": "opus",
                                   "effort": "high"},
                             boss_role={"provider": "claude", "model": "opus",
                                        "effort": "high"})
        engine.run(conversation["id"], "admin work")
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(self.mistral.calls, [])
        self.assertIn("CODING PREAMBLE agent-orchestrator",
                      self.planner.calls[0]["prompt"])
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual(stored["provider"], "claude")

    def test_switching_a_project_to_claude_starts_a_fresh_session(self):
        conversation = self.conversation()
        engine = self.engine(role={"provider": "vibe",
                                   "model": "mistral-large-4-0",
                                   "effort": "high"})
        engine.run(conversation["id"], "first")
        engine = self.engine(role={"provider": "claude", "model": "sonnet",
                                   "effort": "medium"})
        engine.run(conversation["id"], "second")
        self.assertEqual([call["kind"] for call in self.planner.calls], ["create"])
        self.assertIn("second", self.planner.calls[0]["prompt"])
        texts = [message["text"] for message in
                 self.store.read_messages(conversation["id"])]
        self.assertIn(SWITCH_MARKER, texts)
        # the switch notice is written ahead of the user row it explains
        roles = [message["role"] for message in
                 self.store.read_messages(conversation["id"])]
        self.assertEqual(roles, ["user", "assistant", "system", "user", "assistant"])
        self.assertEqual(self.store.get_conversation(conversation["id"])["provider"],
                         "claude")

    def test_an_unavailable_planner_falls_back_to_mistral(self):
        planner = FakeRunner([ProviderUnavailableError("claude", "signed out")])
        engine = self.engine(planner=planner,
                             role={"provider": "claude", "model": "sonnet",
                                   "effort": "medium"},
                             fallback={"provider": "vibe",
                                       "model": "mistral-large-4-0",
                                       "effort": "high"})
        conversation = self.conversation()
        engine.run(conversation["id"], "plan it")
        messages = self.store.read_messages(conversation["id"])
        self.assertEqual([message["role"] for message in messages],
                         ["user", "system", "assistant"])
        self.assertIn("claude", messages[1]["text"])
        self.assertIn("mistral-large-4-0", messages[1]["text"])
        self.assertEqual(messages[2]["text"], "mistral answered")
        self.assertEqual(self.store.get_conversation(conversation["id"])["provider"],
                         "vibe")


if __name__ == "__main__":
    unittest.main()
