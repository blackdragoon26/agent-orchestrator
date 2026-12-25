"""Tests for the agy (Antigravity) session adapter and the chat's fallback.

The adapter is driven against a fake `agy` CLI that prints the stream-json
lines the real one prints (verified against agy 1.5.31 on vivobook), so no
network call is ever made here.

Run from the repo root: python3 -m unittest -v test_cockpit_agy
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fleet_cockpit_agy import (
    AgyRunner,
    AgySessions,
    is_tool_step,
    stop_reason_for,
)
from fleet_cockpit_chat import SWITCH_MARKER, ChatConfig, ChatEngine, TurnBoard
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import ProviderUnavailableError, TurnResult, looks_provider_unavailable

FAKE_AGY = r'''#!/usr/bin/env python3
"""A stand-in for the agy CLI: prints one stream-json run and records argv."""
import json
import os
import sys
import time

argv = sys.argv[1:]
with open(os.environ["FAKE_AGY_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\n")

mode = os.environ.get("FAKE_AGY_MODE", "ok")
if mode == "missing":
    sys.exit(0)
if mode == "quota":
    sys.stderr.write("agy: 429 RESOURCE_EXHAUSTED: quota exhausted\n")
    sys.exit(1)
if mode == "silent":
    # Exit 0, no stream at all, a warning on stderr: the run served nothing.
    sys.stderr.write("agy: the model returned no answer\n")
    sys.exit(0)
conversation = os.environ.get("FAKE_AGY_CONVERSATION") or "conv-0001"
if "--conversation" in argv:
    conversation = argv[argv.index("--conversation") + 1]
status = {"ok": "SUCCESS", "limit": "MAX_TURNS_REACHED",
          "status-quota": "RESOURCE_EXHAUSTED", "empty": "SUCCESS"}.get(mode, "SUCCESS")


def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


emit({"event": "init", "conversation_id": conversation,
      "init": {"model": "Gemini Neon (High)"}})
emit({"event": "step_update", "step_update": {
    "conversation_id": conversation, "step_index": 0, "state": "DONE",
    "step_type": "user_input"}})
emit({"event": "step_update", "step_update": {
    "conversation_id": conversation, "step_index": 1, "state": "DONE",
    "step_type": "agent_response", "text_delta": "ok"}})
if mode == "tool":
    emit({"event": "step_update", "step_update": {
        "conversation_id": conversation, "step_index": 2, "state": "DONE",
        "step_type": "tool_call"}})
    emit({"event": "step_update", "step_update": {
        "conversation_id": conversation, "step_index": 3, "state": "DONE",
        "step_type": "agent_response", "text_delta": "done"}})
if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_AGY_SLEEP", "2")))
if mode == "badbytes":
    # Binary or Latin-1 bytes in stdout/stderr must not kill the turn.
    sys.stdout.buffer.write(b"\x81\x8d\n")
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"binary \x81\x8d output\n")
    sys.stderr.buffer.flush()
emit({"event": "result", "result": {
    "conversation_id": conversation, "status": status,
    "response": "" if mode == "empty" else "ok\n", "num_turns": 1,
    "usage": {"input_tokens": 100, "output_tokens": 5,
              "thinking_tokens": 2, "cache_read_tokens": 0,
              "total_tokens": 105}}})
'''


def write_exec(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


class AgyFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.agy = write_exec(self.bin / "agy", FAKE_AGY)
        self.log = self.tmp / "argv.jsonl"
        self.workdir = self.tmp / "work"
        self.workdir.mkdir()
        self.output = self.tmp / "out"

    def env(self, **extra):
        env = {"PATH": str(self.bin) + os.pathsep + "/usr/bin:/bin",
               "FAKE_AGY_LOG": str(self.log), "HOME": str(self.tmp)}
        env.update({key: str(value) for key, value in extra.items()})
        return env

    def runner(self, **kwargs):
        sessions = kwargs.pop("sessions", None) or AgySessions(
            str(self.tmp / "sessions.json"))
        options = {"model": "Gemini Neon (High)", "effort": "high",
                   "turn_timeout": 30, "supports_effort": False,
                   "sessions": sessions, "environ": self.env(**kwargs.pop("env", {}))}
        options.update(kwargs)
        return AgyRunner(str(self.agy), **options)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in
                self.log.read_text(encoding="utf-8").splitlines() if line.strip()]


class ArgvTest(AgyFixture):
    def test_a_gemini_model_is_never_handed_an_effort_flag(self):
        argv = self.runner().build_create_argv("hello", time_limit=90)
        self.assertNotIn("--effort", argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIn("--output-format", argv)
        self.assertIn("stream-json", argv)
        self.assertIn("--model", argv)
        self.assertIn("Gemini Neon (High)", argv)
        self.assertIn("--print=hello", argv)
        self.assertIn("--print-timeout", argv)
        self.assertIn("90s", argv)
        self.assertNotIn("--conversation", argv)

    def test_a_model_that_takes_an_effort_gets_one(self):
        argv = self.runner(supports_effort=True, effort="xhigh").build_create_argv("hi")
        self.assertIn("--effort", argv)
        self.assertIn("xhigh", argv[argv.index("--effort") + 1])

    def test_resume_passes_the_conversation_and_keeps_the_model(self):
        argv = self.runner(supports_effort=True).build_resume_argv("more", "conv-9")
        self.assertEqual(argv[argv.index("--conversation") + 1], "conv-9")
        self.assertEqual(argv[argv.index("--model") + 1], "Gemini Neon (High)")
        self.assertIn("--print=more", argv)

    def test_a_sub_second_time_limit_is_never_zero_seconds(self):
        for argv in (self.runner().build_create_argv("hi", time_limit=0.4),
                     self.runner().build_resume_argv("hi", "conv-1", time_limit=0.9)):
            self.assertEqual(argv[argv.index("--print-timeout") + 1], "1s")

    def test_no_deadline_is_asked_for_without_a_positive_limit(self):
        for limit in (None, 0, -30, "nope"):
            self.assertNotIn("--print-timeout",
                             self.runner().build_create_argv("hi", time_limit=limit))


class StreamTest(AgyFixture):
    def test_one_run_answers_and_counts_steps(self):
        seen = []
        result = self.runner().create("sess-1", str(self.workdir), "reply ok",
                                      str(self.output),
                                      on_step=lambda step, entry: seen.append((step, entry)))
        self.assertEqual(result.reply, "ok\n")
        self.assertFalse(result.stopped)
        self.assertIsNone(result.stop_reason)
        self.assertEqual(result.steps, 1)
        self.assertEqual(result.usage, {"input_tokens": 100, "output_tokens": 5,
                                        "total_tokens": 105})
        self.assertTrue(result.running_total)
        # the user's own message is not a step; the answer is, with its phase
        self.assertEqual(seen, [(1, {"type": "message", "role": "assistant"})])
        # the conversation id was captured as this session's handle
        sessions = AgySessions(str(self.tmp / "sessions.json"))
        self.assertEqual(sessions.get("sess-1"), "conv-0001")
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp / "sessions.json").st_mode),
                         0o600)

    def test_tool_steps_are_counted_and_reported_as_effects(self):
        seen = []
        result = self.runner(env={"FAKE_AGY_MODE": "tool"}).create(
            "sess-1", str(self.workdir), "go", str(self.output),
            on_step=lambda step, entry: seen.append((step, entry["type"])))
        self.assertEqual(result.steps, 3)
        self.assertEqual(seen, [(1, "message"), (2, "effect"), (3, "message")])

    def test_invalid_utf8_bytes_are_replaced(self):
        result = self.runner(env={"FAKE_AGY_MODE": "badbytes"}).create(
            "sess-1", str(self.workdir), "go", str(self.output))
        self.assertEqual(result.reply, "ok\n")
        self.assertFalse(result.stopped)

    def test_resume_continues_the_same_conversation(self):
        runner = self.runner()
        runner.create("sess-1", str(self.workdir), "first", str(self.output))
        result = runner.resume("sess-1", str(self.workdir), "second", str(self.output))
        self.assertEqual(result.reply, "ok\n")
        second = self.calls()[-1]
        self.assertIn("--conversation", second)
        self.assertEqual(second[second.index("--conversation") + 1], "conv-0001")
        self.assertIn("--print=second", second)
        # the mapping survives a restart: a fresh runner reads the same file
        again = AgyRunner(str(self.agy), "Gemini Neon (High)",
                          sessions=AgySessions(str(self.tmp / "sessions.json")),
                          environ=self.env())
        again.resume("sess-1", str(self.workdir), "third", str(self.output))
        self.assertIn("--conversation", self.calls()[-1])

    def test_resuming_a_session_the_provider_never_saw_is_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner().resume("unknown", str(self.workdir), "hi", str(self.output))
        self.assertEqual(caught.exception.provider, "antigravity")

    def test_a_chunk_stop_is_stoppable_and_continueable(self):
        result = self.runner(env={"FAKE_AGY_MODE": "limit"}).create(
            "sess-1", str(self.workdir), "go", str(self.output))
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "turn_limit")
        self.assertIn(result.stop_reason,
                      __import__("fleet_cockpit_vibe").CHUNK_STOP_REASONS)

    def test_a_quota_exit_is_provider_unavailable(self):
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_AGY_MODE": "quota"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("unavailable", caught.exception.message)

    def test_a_quota_status_is_provider_unavailable(self):
        with self.assertRaises(ProviderUnavailableError):
            self.runner(env={"FAKE_AGY_MODE": "status-quota"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))

    def test_a_missing_cli_is_provider_unavailable(self):
        runner = AgyRunner(str(self.tmp / "nope" / "agy"), "Gemini Neon (High)",
                           environ=self.env())
        with self.assertRaises(ProviderUnavailableError) as caught:
            runner.create("sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("not installed", caught.exception.message)

    def test_an_empty_answer_is_unavailable(self):
        with self.assertRaises(ProviderUnavailableError):
            self.runner(env={"FAKE_AGY_MODE": "empty"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))

    def test_an_empty_answer_is_unavailable_even_with_stderr_noise(self):
        # Exit 0, no reply, a warning on stderr: the turn was not served, so it
        # is the provider being unavailable -- not an empty assistant message.
        with self.assertRaises(ProviderUnavailableError) as caught:
            self.runner(env={"FAKE_AGY_MODE": "silent"}).create(
                "sess-1", str(self.workdir), "go", str(self.output))
        self.assertIn("no answer", caught.exception.message)
        # the stderr tail is for the log only, never in the message
        self.assertNotIn("returned no answer", caught.exception.message)
        self.assertIn("returned no answer", caught.exception.raw or "")

    def test_a_sub_second_budget_asks_agy_for_one_second(self):
        self.runner().create("sess-1", str(self.workdir), "go", str(self.output),
                             budget={"time_limit": 0.2})
        argv = self.calls()[-1]
        self.assertEqual(argv[argv.index("--print-timeout") + 1], "1s")

    def test_the_hard_kill_bounds_a_run(self):
        runner = self.runner(turn_timeout=0.4, env={"FAKE_AGY_MODE": "slow",
                                                    "FAKE_AGY_SLEEP": "5"})
        result = runner.create("sess-1", str(self.workdir), "go", str(self.output))
        self.assertTrue(result.stopped)
        self.assertEqual(result.stop_reason, "timeout")

    def test_a_pending_confirmation_does_not_count_against_the_kill(self):
        # The human thinking on a plain-words y/n is not the agent working: the
        # same slow run finishes when waiting() says a card is pending.
        runner = self.runner(turn_timeout=0.4, env={"FAKE_AGY_MODE": "slow",
                                                    "FAKE_AGY_SLEEP": "1.5"})
        result = runner.create("sess-1", str(self.workdir), "go", str(self.output),
                               budget={"waiting": lambda: True})
        self.assertFalse(result.stopped)
        self.assertEqual(result.reply, "ok\n")

    def test_a_pending_card_pushes_the_kill_deadline_out(self):
        # The card is up for its first 1.2 s only: the deadline moves out by
        # exactly that wait, so a 0.3 s kill does not fire while the human is
        # still deciding, and the run finishes once the answer is in.
        started = time.monotonic()

        def waiting():
            return time.monotonic() - started < 1.2

        runner = self.runner(turn_timeout=0.3, env={"FAKE_AGY_MODE": "slow",
                                                    "FAKE_AGY_SLEEP": "1"})
        result = runner.create("sess-1", str(self.workdir), "go", str(self.output),
                               budget={"waiting": waiting})
        self.assertFalse(result.stopped)
        self.assertEqual(result.reply, "ok\n")


class HelperTest(unittest.TestCase):
    def test_statuses_map_onto_the_engines_reasons(self):
        self.assertIsNone(stop_reason_for("SUCCESS"))
        self.assertEqual(stop_reason_for("RESOURCE_EXHAUSTED"), "resource_exhausted")
        self.assertEqual(stop_reason_for("MAX_TURNS_REACHED"), "turn_limit")
        self.assertEqual(stop_reason_for("TOKEN_LIMIT"), "token_limit")
        self.assertEqual(stop_reason_for("TIMEOUT"), "timeout")
        self.assertEqual(stop_reason_for("CANCELLED"), "interrupted")

    def test_tool_steps_are_told_apart_from_model_steps(self):
        self.assertFalse(is_tool_step("agent_response"))
        self.assertTrue(is_tool_step("tool_call"))
        self.assertTrue(is_tool_step("run_command"))

    def test_quota_and_auth_phrases_are_recognised(self):
        for text in ("429 Too Many Requests", "RESOURCE_EXHAUSTED",
                     "quota exhausted", "rate limited", "please log in",
                     "unauthenticated"):
            self.assertTrue(looks_provider_unavailable(text), text)
        for text in ("", "SUCCESS", "file not found"):
            self.assertFalse(looks_provider_unavailable(text), text)

    def test_the_sessions_file_is_bounded_and_private(self):
        tmp = Path(tempfile.mkdtemp(prefix="agysess-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        path = str(tmp / "sessions.json")
        sessions = AgySessions(path, max_entries=3)
        for index in range(5):
            sessions.set("s%d" % index, "conv-%d" % index)
        stored = json.loads(Path(path).read_text(encoding="utf-8"))["sessions"]
        self.assertEqual(sorted(stored), ["s2", "s3", "s4"])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(sessions.get("s4"), "conv-4")
        self.assertIsNone(sessions.get("s0"))
        sessions.forget("s4")
        self.assertIsNone(sessions.get("s4"))


class SessionsFileTest(unittest.TestCase):
    """The sessions map is one private, atomically replaced file: no umask
    window on the temp file, no stray temp file either way."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agyhome-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        # An existing parent with loose permissions must be tightened, not
        # trusted: the file beside it is a private one.
        self.home.chmod(0o755)
        self.path = self.home / "sessions.json"

    def contents(self):
        return self.path.read_text(encoding="utf-8")

    def test_the_file_is_private_in_a_private_directory(self):
        AgySessions(str(self.path)).set("s1", "conv-1")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.home).st_mode), 0o700)
        # the format is the same map the loader reads, and nothing else is here
        self.assertEqual(self.contents(), '{"sessions": {"s1": "conv-1"}}')
        self.assertEqual(sorted(os.listdir(self.home)), ["sessions.json"])

    def test_the_temp_file_is_private_from_the_start(self):
        seen = []
        real_replace = os.replace

        def replace(src, dst):
            seen.append(stat.S_IMODE(os.stat(src).st_mode))
            return real_replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=replace):
            AgySessions(str(self.path)).set("s1", "conv-1")
        self.assertEqual(seen, [0o600])

    def test_a_failed_write_leaves_no_temp_file_behind(self):
        sessions = AgySessions(str(self.path))
        sessions.set("s1", "conv-1")
        with mock.patch.object(os, "replace", side_effect=OSError("disk is full")):
            with self.assertRaises(OSError):
                sessions.set("s2", "conv-2")
        self.assertEqual(sorted(os.listdir(self.home)), ["sessions.json"])
        self.assertEqual(self.contents(), '{"sessions": {"s1": "conv-1"}}')


class FakeRunner:
    """A session runner the engine can drive: scripted results or an error."""

    def __init__(self, results=None, error=None, provider="agy", model="m"):
        self.results = list(results or [])
        self.error = error
        self.provider = provider
        self.model = model
        self.calls = []
        self.turn_timeout = 300

    def _run(self, kind, session_id, prompt):
        self.calls.append({"kind": kind, "session": session_id, "prompt": prompt})
        if self.error is not None:
            raise self.error
        return self.results.pop(0) if self.results else TurnResult("done", False,
                                                                  None, steps=1)

    def create(self, session_id, workdir, prompt, output_dir, on_step=None, budget=None):
        return self._run("create", session_id, prompt)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None, budget=None):
        return self._run("resume", session_id, prompt)


def usage(total=100):
    return {"input_tokens": total, "output_tokens": 0, "total_tokens": total}


class EngineFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agyeng-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.conversation = self.store.create_conversation(
            "proj", "session-1", provider="agy", model="Gemini Neon (High)")

    def engine(self, runners, role, fallback=None, config=None):
        def factory(chosen):
            return runners[chosen["provider"]]
        return ChatEngine(store=self.store, vibe=runners.get("vibe"),
                          turns_dir=str(self.tmp / "turns"),
                          preamble=lambda name, repo, is_boss=False: "PRE %s" % name,
                          config=config or ChatConfig(), board=TurnBoard(),
                          resolve=lambda project: dict(role),
                          runner_factory=factory, fallback=fallback,
                          sleep=lambda _seconds: None)

    def messages(self):
        return self.store.read_messages(self.conversation["id"])

    def roles(self):
        return [message["role"] for message in self.messages()]


class FallbackTest(EngineFixture):
    def test_an_unavailable_provider_falls_back_to_mistral_with_a_note(self):
        agy = FakeRunner(error=ProviderUnavailableError("agy", "out of quota"))
        vibe = FakeRunner(results=[TurnResult("answered by mistral", False,
                                              usage(), steps=1)], provider="vibe")
        engine = self.engine({"agy": agy, "vibe": vibe},
                             {"provider": "agy", "model": "Gemini Neon (High)",
                              "effort": "high"},
                             fallback={"provider": "vibe",
                                       "model": "mistral-large-4-0",
                                       "effort": "high"})
        engine.run(self.conversation["id"], "hello")
        self.assertEqual([message["role"] for message in self.messages()],
                         ["user", "system", "assistant"])
        note = self.messages()[1]["text"]
        self.assertIn("agy", note)
        self.assertIn("Mistral", note)
        self.assertIn("mistral-large-4-0", note)
        self.assertIn("switched", note)
        self.assertEqual(self.messages()[2]["text"], "answered by mistral")
        # the fallback carries the message on from a fresh session on vibe
        self.assertEqual([call["kind"] for call in agy.calls], ["create"])
        self.assertEqual([call["kind"] for call in vibe.calls], ["create"])
        self.assertIn("hello", vibe.calls[0]["prompt"])
        # and the conversation now says what really answered
        updated = self.store.get_conversation(self.conversation["id"])
        self.assertEqual(updated["provider"], "vibe")
        self.assertEqual(updated["model"], "mistral-large-4-0")

    def test_a_second_unavailable_provider_is_an_error_not_a_loop(self):
        from fleet_cockpit_vibe import VibeFailure
        agy = FakeRunner(error=ProviderUnavailableError("agy", "down"))
        vibe = FakeRunner(error=VibeFailure("mistral is down too"))
        engine = self.engine({"agy": agy, "vibe": vibe},
                             {"provider": "agy", "model": "Gemini Neon (High)",
                              "effort": "high"},
                             fallback={"provider": "vibe",
                                       "model": "mistral-large-4-0",
                                       "effort": "high"})
        with self.assertRaises(VibeFailure):
            engine.run(self.conversation["id"], "hello")
        self.assertEqual(len(agy.calls) + len(vibe.calls), 2)
        # nothing was answered, but what the human said is never dropped
        self.assertEqual([message["role"] for message in self.messages()],
                         ["user"])
        self.assertEqual(self.messages()[0]["text"], "hello")

    def test_without_a_fallback_the_error_stands(self):
        agy = FakeRunner(error=ProviderUnavailableError("agy", "down"))
        engine = self.engine({"agy": agy}, {"provider": "agy",
                                            "model": "Gemini Neon (High)",
                                            "effort": "high"})
        with self.assertRaises(ProviderUnavailableError):
            engine.run(self.conversation["id"], "hello")


class DispatchTest(EngineFixture):
    def test_a_settings_change_starts_a_session_on_the_new_provider(self):
        agy = FakeRunner(results=[TurnResult("from gemini", False, usage(), steps=1)])
        vibe = FakeRunner(results=[TurnResult("from mistral", False, usage(), steps=1)],
                          provider="vibe")
        engine = self.engine({"agy": agy, "vibe": vibe},
                             {"provider": "agy", "model": "Gemini Neon (High)",
                              "effort": "high"})
        engine.run(self.conversation["id"], "first")
        # the boss now runs on vibe: the next message starts a fresh session
        engine.resolve = lambda project: {"provider": "vibe",
                                          "model": "mistral-large-4-0",
                                          "effort": "high"}
        engine.run(self.conversation["id"], "second")
        # the agy session is left behind (never resumed with another provider's
        # prompt) and vibe starts one of its own, carrying the message over
        self.assertEqual([call["kind"] for call in agy.calls], ["create"])
        self.assertEqual([call["kind"] for call in vibe.calls], ["create"])
        self.assertIn("second", vibe.calls[0]["prompt"])
        # the switch notice is written when the turn starts, ahead of the user
        # row it explains
        self.assertEqual([message["role"] for message in self.messages()],
                         ["user", "assistant", "system", "user", "assistant"])
        self.assertEqual(self.messages()[2]["text"], SWITCH_MARKER)
        self.assertEqual(self.store.get_conversation(self.conversation["id"])["provider"],
                         "vibe")

    def test_the_same_provider_keeps_resuming(self):
        agy = FakeRunner(results=[TurnResult("one", False, usage(), steps=1),
                                  TurnResult("two", False, usage(), steps=1)])
        engine = self.engine({"agy": agy}, {"provider": "agy",
                                            "model": "Gemini Neon (High)",
                                            "effort": "high"})
        engine.run(self.conversation["id"], "first")
        engine.run(self.conversation["id"], "second")
        self.assertEqual([call["kind"] for call in agy.calls], ["create", "resume"])
        self.assertEqual(agy.calls[1]["session"], agy.calls[0]["session"])

    def test_a_chunk_stop_is_continued_silently(self):
        agy = FakeRunner(results=[
            TurnResult("part one ", True, usage(50), stop_reason="turn_limit", steps=2),
            TurnResult("part two", False, usage(50), steps=1),
        ])
        engine = self.engine({"agy": agy}, {"provider": "agy",
                                            "model": "Gemini Neon (High)",
                                            "effort": "high"})
        engine.run(self.conversation["id"], "a long job")
        self.assertEqual([call["kind"] for call in agy.calls], ["create", "resume"])
        self.assertEqual(agy.calls[1]["prompt"], "continue")
        text = self.messages()[-1]["text"]
        self.assertIn("part one", text)
        self.assertIn("part two", text)
        self.assertNotIn("limit", text.lower())
        self.assertEqual(len(self.messages()), 2)

    def test_the_one_hidden_guard_still_stops_a_runaway(self):
        agy = FakeRunner(results=[
            TurnResult("spend", True, usage(80), stop_reason="turn_limit", steps=1)
            for _ in range(20)])
        config = ChatConfig(runaway_tokens=100, runaway_seconds=3600)
        engine = self.engine({"agy": agy}, {"provider": "agy",
                                            "model": "Gemini Neon (High)",
                                            "effort": "high"}, config=config)
        engine.run(self.conversation["id"], "run away")
        self.assertLessEqual(len(agy.calls), 3)
        text = self.messages()[-1]["text"]
        self.assertIn("safety guard", text)
        self.assertNotIn("token_limit", text)


if __name__ == "__main__":
    unittest.main()
