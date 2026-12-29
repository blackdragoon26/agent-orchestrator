"""The cockpit's provider fallback, end to end.

Four related outages are covered here:

* a conversation from before swappable AI recorded no provider, so its session
  belongs to nobody the engine may resume: it must start a fresh session on the
  provider that is active now (agy's ``resume`` would raise "no agy
  conversation is recorded for this session" without ever spawning its CLI);
* the store records which provider such a conversation really ran on, once, and
  never overwrites a provider that is already known;
* a provider that cannot serve a turn logs its real error (redacted) to stderr
  and puts the real reason in the chat's plain-words note instead of a generic
  "unavailable or out of quota" line;
* only a *transient* agy failure -- a network error or an unknown model -- is
  retried on the same session before the fallback answers; a signed-out or
  out-of-quota agy fails over on its very first attempt.

Everything runs in a tempfile.mkdtemp() with a fake in-process runner: no
network, no real vibe, no agy, no sleeps.
Run from the repo root: python3 -m unittest -v test_cockpit_provider_fallback
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import cockpit_server
import fleet_cockpit_store
from fleet_ai_config import fallback_note
from fleet_cockpit_chat import SWITCH_MARKER, ChatConfig, ChatEngine, TurnBoard
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import ProviderUnavailableError, TurnResult, VibeFailure

BOSS_ROLE = {"provider": "antigravity", "model": "Gemini Neon (High)",
             "effort": "high"}
FALLBACK_ROLE = {"provider": "vibe", "model": "mistral-large-4-0",
                 "effort": "high"}
GENERIC_NOTE = ("Boss provider %s is unavailable or out of quota - switched to "
                "Mistral (mistral-large-4-0) for this %s.")


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


def finished(reply, total=100, steps=1):
    usage = {"input_tokens": total, "output_tokens": 0, "total_tokens": total}
    return TurnResult(reply, False, usage, steps=steps)


class FakeVibe:
    """The VibeRunner interface, scripted: one result (or exception) per run."""

    provider = "vibe"
    model = "mistral-large-4-0"
    effort = "high"

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def _next(self, kind, session_id, workdir, prompt, output_dir, on_step):
        self.calls.append({"kind": kind, "session": session_id,
                           "prompt": prompt, "output_dir": output_dir})
        script = self.results.pop(0) if self.results else finished("")
        if isinstance(script, BaseException):
            raise script
        for step in range(1, int(script.steps or 0) + 1):
            if on_step is not None:
                on_step(step, {"type": "reasoning"})
        return script

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("create", session_id, workdir, prompt, output_dir,
                          on_step)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("resume", session_id, workdir, prompt, output_dir,
                          on_step)


class NoProviderStore(CockpitStore):
    """A store whose record names no provider at all.

    The load-time migration covers a real legacy file; this double pins the
    engine's own guard, which must roll a provider-less record over even when
    the record reaches it with an empty provider.
    """

    def get_conversation(self, conversation_id):
        entry = super().get_conversation(conversation_id)
        entry["provider"] = ""
        return entry


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="provider-fallback-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.home = self.tmp / "home"
        self.store = CockpitStore(self.home)
        self.store.add_project("proj", str(self.repo), None, "local")
        self.clock = FakeClock()
        self.board = TurnBoard(clock=self.clock)
        self.turns = self.tmp / "turns"

    # -- fixtures ---------------------------------------------------------

    def legacy_conversation(self, session="session-legacy"):
        """A conversation from before swappable AI: two messages, no provider."""
        conversation = self.store.create_conversation("proj", session)
        self.store.append_message(conversation["id"], "user", "the older question")
        self.store.append_message(conversation["id"], "assistant",
                                  "the older answer")
        self.edit_record(conversation["id"], pop=("provider", "model", "effort"))
        return conversation

    def edit_record(self, conversation_id, pop=(), set_fields=None):
        """Rewrite one on-disk record the way an older file had it."""
        path = self.home / "conversations.json"
        doc = json.loads(path.read_text())
        for entry in doc["conversations"]:
            if entry.get("id") != conversation_id:
                continue
            for key in pop:
                entry.pop(key, None)
            entry.update(set_fields or {})
        path.write_text(json.dumps(doc))

    def record(self, conversation_id):
        doc = json.loads((self.home / "conversations.json").read_text())
        return [c for c in doc["conversations"] if c.get("id") == conversation_id][0]

    def messages(self, conversation):
        return self.store.read_messages(conversation["id"])

    def texts(self, conversation):
        return [message["text"] for message in self.messages(conversation)]

    def engine(self, runner, role=None, fallback=None, store=None, sleep=None):
        def resolve(project):
            return dict(role)

        return ChatEngine(
            store=self.store if store is None else store,
            vibe=runner, turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=(None if role is None else resolve),
            runner_factory=(None if role is None else (lambda chosen: runner)),
            fallback=fallback, sleep=sleep)

    def count_writes(self):
        """Record every atomic write the store makes from here on."""
        writes = []
        original = fleet_cockpit_store.atomic_write_bytes

        def counting(path, data):
            writes.append(os.path.basename(str(path)))
            return original(path, data)

        fleet_cockpit_store.atomic_write_bytes = counting
        self.addCleanup(setattr, fleet_cockpit_store, "atomic_write_bytes",
                        original)
        return writes


class LegacyConversationTest(EngineCase):
    """A conversation with no recorded provider must not be resumed."""

    def test_a_legacy_conversation_opens_a_fresh_session(self):
        conversation = self.legacy_conversation()
        runner = FakeVibe([finished("the new answer")])
        self.engine(runner, role=BOSS_ROLE).run(conversation["id"],
                                                "the new question")

        # a fresh session on the active provider, never a resume of the old one
        self.assertEqual([call["kind"] for call in runner.calls], ["create"])
        self.assertNotEqual(runner.calls[0]["session"], "session-legacy")
        # the fresh session carries the conversation on from a summary
        prompt = runner.calls[0]["prompt"]
        self.assertIn("the older question", prompt)
        self.assertIn("the new question", prompt)
        # the store points at it, and says why in one plain-words row
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual(stored["session_id"], runner.calls[0]["session"])
        self.assertEqual(stored["provider"], "antigravity")
        self.assertIn(SWITCH_MARKER, self.texts(conversation))
        self.assertEqual([m["role"] for m in self.messages(conversation)],
                         ["user", "assistant", "system", "user", "assistant"])

    def test_an_empty_recorded_provider_rolls_over_just_the_same(self):
        conversation = self.store.create_conversation("proj", "session-1")
        self.store.append_message(conversation["id"], "user", "the older question")
        self.store.append_message(conversation["id"], "assistant",
                                  "the older answer")
        runner = FakeVibe([finished("the new answer")])
        legacy = NoProviderStore(self.home)
        self.engine(runner, role=BOSS_ROLE, store=legacy).run(
            conversation["id"], "the new question")

        self.assertEqual([call["kind"] for call in runner.calls], ["create"])
        self.assertNotEqual(runner.calls[0]["session"], "session-1")
        self.assertIn(SWITCH_MARKER, self.texts(conversation))

    def test_a_matching_triple_still_resumes(self):
        conversation = self.store.create_conversation(
            "proj", "session-1", provider="antigravity",
            model="Gemini Neon (High)")
        self.store.append_message(conversation["id"], "user", "hello")
        self.store.set_session_provider(conversation["id"], "antigravity",
                                        model="Gemini Neon (High)",
                                        effort="high")
        runner = FakeVibe([finished("still here")])
        self.engine(runner, role=BOSS_ROLE).run(conversation["id"], "again")
        self.assertEqual([call["kind"] for call in runner.calls], ["resume"])
        self.assertEqual(runner.calls[0]["session"], "session-1")
        self.assertNotIn(SWITCH_MARKER, self.texts(conversation))

    def test_single_runner_mode_still_resumes(self):
        """No resolver (role None): the engine keeps its own runner and session."""
        conversation = self.legacy_conversation()
        runner = FakeVibe([finished("more")])
        self.engine(runner).run(conversation["id"], "follow up")
        self.assertEqual([call["kind"] for call in runner.calls], ["resume"])
        self.assertEqual(runner.calls[0]["session"], "session-legacy")
        self.assertNotIn(SWITCH_MARKER, self.texts(conversation))


class StoreMigrationTest(EngineCase):
    """CockpitStore records the provider a legacy conversation really ran on."""

    def test_a_legacy_conversation_is_given_vibe_once(self):
        conversation = self.legacy_conversation()
        self.assertNotIn("provider", self.record(conversation["id"]))
        writes = self.count_writes()

        loaded = self.store.get_conversation(conversation["id"])
        self.assertEqual(loaded["provider"], "vibe")
        # persisted atomically, once
        self.assertEqual(writes, ["conversations.json"])
        self.assertEqual(self.record(conversation["id"])["provider"], "vibe")
        self.assertEqual([path.name for path in self.home.glob("*.tmp.*")], [])

        # idempotent: every later load finds nothing to write
        self.assertEqual(self.store.get_conversation(conversation["id"])["provider"],
                         "vibe")
        self.assertEqual(self.store.list_conversations()[0]["provider"], "vibe")
        self.assertEqual(writes, ["conversations.json"])

    def test_a_null_or_blank_provider_is_backfilled_too(self):
        conversation = self.legacy_conversation()
        for value in (None, "", "   "):
            with self.subTest(provider=value):
                self.edit_record(conversation["id"], set_fields={"provider": value})
                self.assertEqual(
                    self.store.get_conversation(conversation["id"])["provider"],
                    "vibe")
                self.assertEqual(self.record(conversation["id"])["provider"], "vibe")

    def test_a_known_provider_is_never_overwritten(self):
        conversation = self.store.create_conversation(
            "proj", "session-1", provider="antigravity",
            model="Gemini Neon (High)")
        self.store.append_message(conversation["id"], "user", "hi")
        before = (self.home / "conversations.json").read_text()
        writes = self.count_writes()

        loaded = self.store.get_conversation(conversation["id"])
        self.assertEqual(loaded["provider"], "antigravity")
        self.assertEqual(loaded["model"], "Gemini Neon (High)")
        self.assertEqual(writes, [])
        self.assertEqual((self.home / "conversations.json").read_text(), before)

    def test_a_brand_new_empty_conversation_stays_unrecorded(self):
        conversation = self.store.create_conversation("proj", "session-1")
        writes = self.count_writes()
        loaded = self.store.get_conversation(conversation["id"])
        self.assertEqual(loaded["provider"], "")
        self.assertEqual(writes, [])

    def test_a_missing_file_is_clean_and_stays_missing(self):
        writes = self.count_writes()
        self.assertEqual(self.store.list_conversations(), [])
        self.assertFalse((self.home / "conversations.json").exists())
        self.assertEqual(writes, [])

    def test_a_legacy_record_is_never_guessed_a_model_or_effort(self):
        conversation = self.legacy_conversation()
        loaded = self.store.get_conversation(conversation["id"])
        self.assertEqual(loaded["provider"], "vibe")
        self.assertNotIn("model", loaded)
        self.assertNotIn("effort", loaded)


class ProviderFailureTest(EngineCase):
    """A real provider failure is logged and shown in the chat note."""

    SECRET = "sk-" + "a1b2c3d4e5f6" * 3

    def failure(self, message=None, raw=None):
        return ProviderUnavailableError(
            "antigravity",
            "no agy conversation is recorded for this session"
            if message is None else message,
            raw=raw)

    def conversation(self):
        return self.store.create_conversation(
            "proj", "session-1", provider="antigravity",
            model="Gemini Neon (High)")

    def test_the_real_reason_reaches_the_log_redacted_and_the_note(self):
        conversation = self.conversation()
        raw = "agy: auth failed (api_key=%s)" % self.SECRET
        runner = FakeVibe([self.failure(raw=raw), finished("answered by mistral")])
        engine = self.engine(runner, role=BOSS_ROLE, fallback=FALLBACK_ROLE)

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            engine.run(conversation["id"], "hello")
        log = stderr.getvalue()

        # the operator's log says what really broke, in one redacted line
        self.assertIn(conversation["id"], log)
        self.assertIn("antigravity", log)
        self.assertIn("no agy conversation is recorded for this session", log)
        self.assertIn("[REDACTED", log)
        self.assertNotIn(self.SECRET, log)
        self.assertNotIn("\n\n", log)

        # the user's row says the same thing, calmly, and the fallback answered
        messages = self.messages(conversation)
        self.assertEqual([m["role"] for m in messages],
                         ["user", "system", "assistant"])
        note = messages[1]["text"]
        self.assertIn("no agy conversation is recorded for this session", note)
        self.assertIn("Mistral (mistral-large-4-0)", note)
        self.assertIn("failed", note)
        self.assertNotIn("out of quota", note)
        self.assertNotIn("\n", note)
        self.assertNotIn(self.SECRET, note)
        self.assertEqual(messages[2]["text"], "answered by mistral")

    def test_a_logged_raw_tail_is_bounded(self):
        conversation = self.conversation()
        runner = FakeVibe([self.failure(raw="x" * 5000),
                           finished("answered by mistral")])
        engine = self.engine(runner, role=BOSS_ROLE, fallback=FALLBACK_ROLE)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            engine.run(conversation["id"], "hello")
        log = stderr.getvalue()
        self.assertEqual(len(log.splitlines()), 1)
        self.assertLess(len(log), 1000)

    def test_no_error_is_logged_when_the_provider_answers(self):
        conversation = self.conversation()
        runner = FakeVibe([finished("straight answer")])
        engine = self.engine(runner, role=BOSS_ROLE, fallback=FALLBACK_ROLE)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            engine.run(conversation["id"], "hello")
        self.assertEqual(stderr.getvalue(), "")


class FallbackNoteTest(unittest.TestCase):
    """fallback_note(): the old words without a reason, the real one with it."""

    def test_without_a_reason_the_wording_is_unchanged(self):
        self.assertEqual(fallback_note("boss", "agy", "mistral-large-4-0"),
                         GENERIC_NOTE % ("agy", "reply"))
        for empty in (None, "", "   ", "\n\t "):
            with self.subTest(reason=empty):
                self.assertEqual(
                    fallback_note("boss", "agy", "mistral-large-4-0",
                                  reason=empty),
                    GENERIC_NOTE % ("agy", "reply"))

    def test_a_real_reason_replaces_the_quota_wording(self):
        note = fallback_note(
            "boss", "antigravity", "mistral-large-4-0",
            reason="no agy conversation is recorded for this session")
        self.assertIn("no agy conversation is recorded for this session", note)
        self.assertIn("antigravity failed", note)
        self.assertIn("Mistral (mistral-large-4-0)", note)
        self.assertTrue(note.endswith("reply."))
        self.assertNotIn("out of quota", note)

    def test_a_reason_is_sanitized_to_one_calm_line(self):
        note = fallback_note(
            "boss", "vibe", "mistral-large-4-0",
            reason="vibe exited with status 2: bad \x1b[31mflag\x07\n\nUsage: vibe\n")
        self.assertNotIn("\n", note)
        self.assertNotIn("\x1b", note)
        self.assertNotIn("\x07", note)
        self.assertIn("vibe exited with status 2", note)
        self.assertIn("Usage: vibe", note)
        self.assertTrue(note.endswith("reply."))

    def test_a_long_reason_is_capped(self):
        note = fallback_note("boss", "vibe", "mistral-large-4-0",
                             reason="a very long stderr tail " * 200)
        self.assertLess(len(note), 400)
        self.assertTrue(note.endswith("reply."))

    def test_a_secret_in_a_reason_is_redacted(self):
        note = fallback_note("boss", "vibe", "mistral-large-4-0",
                             reason="auth failed token=ghp_" + "a" * 40)
        self.assertNotIn("a" * 40, note)
        self.assertIn("[REDACTED", note)

    def test_the_other_roles_keep_their_own_wording(self):
        note = fallback_note("worker", "claude", "mistral-large-4-0",
                             reason="signed out")
        self.assertIn("signed out", note)
        self.assertIn("Worker provider claude failed", note)
        self.assertTrue(note.endswith("worker."))



class ClaudePlannerFallbackTest(EngineCase):
    """Claude as a project's planner: switching to it and falling back from it."""

    CLAUDE_ROLE = {"provider": "claude", "model": "opus", "effort": "high"}

    def planner(self, results, provider="claude", model="opus"):
        runner = FakeVibe(results)
        runner.provider = provider
        runner.model = model
        return runner

    def engine_for(self, runners, role, fallback=None):
        def factory(chosen):
            return runners[chosen["provider"]]

        return ChatEngine(
            store=self.store, vibe=runners.get("vibe"), turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=lambda project: dict(role),
            runner_factory=factory, fallback=fallback)

    def test_a_project_on_claude_runs_on_claude(self):
        conversation = self.store.create_conversation("proj", "session-1")
        claude = self.planner([finished("planned it")])
        vibe = self.planner([finished("from mistral")], provider="vibe",
                            model="mistral-large-4-0")
        self.engine_for({"claude": claude, "vibe": vibe},
                        self.CLAUDE_ROLE).run(conversation["id"], "design it")
        self.assertEqual([call["kind"] for call in claude.calls], ["create"])
        self.assertEqual(vibe.calls, [])
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual((stored["provider"], stored["model"], stored["effort"]),
                         ("claude", "opus", "high"))
        self.assertNotIn(SWITCH_MARKER, self.texts(conversation))

    def test_an_unavailable_planner_falls_back_to_mistral_with_the_real_reason(self):
        conversation = self.store.create_conversation("proj", "session-1")
        claude = self.planner([ProviderUnavailableError("claude", "signed out",
                                                        raw="auth failed")])
        vibe = self.planner([finished("answered by mistral")], provider="vibe",
                            model="mistral-large-4-0")
        self.engine_for({"claude": claude, "vibe": vibe}, self.CLAUDE_ROLE,
                        fallback=FALLBACK_ROLE).run(conversation["id"], "design it")
        self.assertEqual([message["role"] for message in self.messages(conversation)],
                         ["user", "system", "assistant"])
        note = self.messages(conversation)[1]["text"]
        self.assertIn("claude", note)
        self.assertIn("signed out", note)
        self.assertIn("Mistral", note)
        self.assertEqual(self.messages(conversation)[2]["text"], "answered by mistral")
        # the fallback answers from a fresh session of its own
        self.assertEqual([call["kind"] for call in vibe.calls], ["create"])
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual(stored["provider"], "vibe")
        self.assertIs(stored.get("fallback"), True)

    def test_switching_a_project_from_neon_to_claude_starts_a_fresh_session(self):
        conversation = self.store.create_conversation("proj", "session-1")
        agy = self.planner([finished("from gemini")], provider="antigravity",
                           model="Gemini Neon (High)")
        claude = self.planner([finished("planned it")])
        vibe = self.planner([finished("from mistral")], provider="vibe",
                            model="mistral-large-4-0")
        runners = {"antigravity": agy, "claude": claude, "vibe": vibe}
        self.engine_for(runners, {"provider": "antigravity",
                                  "model": "Gemini Neon (High)",
                                  "effort": "high"}).run(conversation["id"], "first")
        self.engine_for(runners, self.CLAUDE_ROLE).run(conversation["id"], "second")
        # the agy session is left behind; Claude opens its own and carries on
        self.assertEqual([call["kind"] for call in agy.calls], ["create"])
        self.assertEqual([call["kind"] for call in claude.calls], ["create"])
        self.assertIn("second", claude.calls[0]["prompt"])
        self.assertIn("first", claude.calls[0]["prompt"])  # the carried summary
        # the switch notice is written ahead of the user row it explains
        roles = [message["role"] for message in self.messages(conversation)]
        self.assertEqual(roles, ["user", "assistant", "system", "user", "assistant"])
        self.assertEqual(self.messages(conversation)[2]["text"], SWITCH_MARKER)
        self.assertEqual(self.messages(conversation)[3]["text"], "second")
        self.assertEqual(self.store.get_conversation(conversation["id"])["provider"],
                         "claude")

    def test_a_planner_that_is_down_and_a_fallback_that_is_down_is_an_error(self):
        from fleet_cockpit_vibe import VibeFailure
        conversation = self.store.create_conversation("proj", "session-1")
        claude = self.planner([ProviderUnavailableError("claude", "down")])
        vibe = self.planner([VibeFailure("mistral is down too")], provider="vibe",
                            model="mistral-large-4-0")
        with self.assertRaises(VibeFailure):
            self.engine_for({"claude": claude, "vibe": vibe}, self.CLAUDE_ROLE,
                            fallback=FALLBACK_ROLE).run(conversation["id"], "hello")
        self.assertEqual(len(claude.calls) + len(vibe.calls), 2)
        # nothing was answered, but what the human said is never dropped
        self.assertEqual([message["role"] for message in self.messages(conversation)],
                         ["user"])


class ProviderRetryTest(EngineCase):
    """Only a transient agy failure is retried before the fallback answers.

    ``sleep`` is a recorder, so the backoff is asserted instead of endured: a
    retried turn must really wait ``agy_retry_delay`` between two attempts, and
    a permanent refusal must not wait at all.
    """

    CLAUDE_ROLE = {"provider": "claude", "model": "opus", "effort": "high"}
    VIBE_ROLE = {"provider": "vibe", "model": "mistral-large-4-0",
                 "effort": "high"}

    def setUp(self):
        super().setUp()
        self.sleeps = []

    def sleeper(self, stop=None):
        """A fake sleep: records the delay, and can stop the turn mid-backoff."""
        def sleep(seconds):
            self.sleeps.append(seconds)
            if stop is not None:
                stop.set()
        return sleep

    def planner(self, results, provider="antigravity",
                model="Gemini Neon (High)"):
        runner = FakeVibe(results)
        runner.provider = provider
        runner.model = model
        return runner

    def engine_for(self, runners, role, fallback=None, stop=None):
        def factory(chosen):
            return runners[chosen["provider"]]

        return ChatEngine(
            store=self.store, vibe=runners.get("vibe"), turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=lambda project: dict(role),
            runner_factory=factory, fallback=fallback,
            sleep=self.sleeper(stop))

    def attempt(self, session, results, fallback=(), stop=None):
        """Run one message on a scripted agy runner and its Mistral fallback."""
        conversation = self.store.create_conversation("proj", session)
        agy = self.planner(list(results))
        vibe = self.planner(list(fallback) or [finished("answered by mistral")],
                            provider="vibe", model="mistral-large-4-0")
        self.engine_for({"antigravity": agy, "vibe": vibe}, BOSS_ROLE,
                        fallback=FALLBACK_ROLE, stop=stop).run(
                            conversation["id"], "hello", stop=stop)
        return conversation, agy, vibe

    # -- permanent refusals: one attempt, no backoff -------------------------

    def assert_failed_over_at_once(self, message, session):
        self.sleeps.clear()
        conversation, agy, vibe = self.attempt(
            session, [ProviderUnavailableError("antigravity", message)])
        self.assertEqual(len(agy.calls), 1)          # one attempt, no retry
        self.assertEqual(self.sleeps, [])            # and no backoff at all
        self.assertEqual([call["kind"] for call in vibe.calls], ["create"])
        messages = self.messages(conversation)
        self.assertEqual([item["role"] for item in messages],
                         ["user", "system", "assistant"])
        self.assertIn(message, messages[1]["text"])
        self.assertIn("Mistral (mistral-large-4-0)", messages[1]["text"])
        self.assertEqual(messages[2]["text"], "answered by mistral")

    def test_signed_out_switches_to_mistral_immediately(self):
        self.assert_failed_over_at_once("signed out", "session-signed-out")

    def test_out_of_quota_switches_to_mistral_immediately(self):
        self.assert_failed_over_at_once("out of quota", "session-quota")

    def test_a_generic_down_error_switches_to_mistral_immediately(self):
        self.assert_failed_over_at_once("down", "session-down")

    def test_every_other_permanent_refusal_switches_immediately(self):
        for index, message in enumerate((
                "the agy CLI is not installed",
                "agy could not be started",
                "no agy conversation is recorded for this session")):
            with self.subTest(message=message):
                self.assert_failed_over_at_once(message,
                                               "session-permanent-%d" % index)

    # -- transient failures: retried on the same session ---------------------

    def test_transient_network_errors_are_retried_until_they_heal(self):
        for index, message in enumerate((
                "temporary failure in name resolution",
                "connection reset by peer",
                "network timeout while contacting the provider")):
            with self.subTest(message=message):
                self.sleeps.clear()
                conversation, agy, vibe = self.attempt(
                    "session-net-%d" % index,
                    [ProviderUnavailableError("antigravity", message)] * 2
                    + [finished("answered on the third attempt")])
                # three attempts on the very same session and prompt, two waits
                self.assertEqual([call["kind"] for call in agy.calls],
                                 ["create", "create", "create"])
                self.assertEqual({call["session"] for call in agy.calls},
                                 {conversation["session_id"]})
                # the same prompt goes out again: nothing was said to the user
                self.assertEqual(len({call["prompt"] for call in agy.calls}), 1)
                self.assertEqual(self.sleeps, [2.0, 2.0])
                self.assertEqual(vibe.calls, [])
                messages = self.messages(conversation)
                self.assertEqual([item["role"] for item in messages],
                                 ["user", "assistant"])
                self.assertEqual(messages[1]["text"],
                                 "answered on the third attempt")

    def test_a_transient_failure_that_heals_on_the_second_attempt(self):
        conversation, agy, vibe = self.attempt(
            "session-heal", [ProviderUnavailableError("antigravity",
                                                      "connection refused"),
                             finished("answered on the retry")])
        self.assertEqual(len(agy.calls), 2)
        self.assertEqual(self.sleeps, [2.0])
        self.assertEqual(vibe.calls, [])
        self.assertEqual(self.messages(conversation)[-1]["text"],
                         "answered on the retry")

    def test_three_transient_failures_fall_back_to_mistral(self):
        conversation, agy, vibe = self.attempt(
            "session-exhausted",
            [ProviderUnavailableError("antigravity", "service unavailable")] * 4)
        self.assertEqual(len(agy.calls), 3)          # 1 attempt + 2 retries
        self.assertEqual(self.sleeps, [2.0, 2.0])
        self.assertEqual([call["kind"] for call in vibe.calls], ["create"])
        messages = self.messages(conversation)
        self.assertEqual([item["role"] for item in messages],
                         ["user", "system", "assistant"])
        self.assertIn("service unavailable", messages[1]["text"])
        self.assertEqual(messages[2]["text"], "answered by mistral")

    def test_an_unknown_model_error_is_retried_and_can_heal(self):
        conversation, agy, vibe = self.attempt(
            "session-model", [ProviderUnavailableError(
                "antigravity", "unknown model: Gemini Neon (High)"),
                finished("answered once the model resolved")])
        self.assertEqual(len(agy.calls), 2)
        self.assertEqual(self.sleeps, [2.0])
        self.assertEqual(vibe.calls, [])
        self.assertEqual(self.messages(conversation)[-1]["text"],
                         "answered once the model resolved")

    def test_an_unknown_model_error_that_never_resolves_falls_back(self):
        conversation, agy, vibe = self.attempt(
            "session-model-gone", [ProviderUnavailableError(
                "antigravity", "unknown model: Gemini Neon (High)")] * 3)
        self.assertEqual(len(agy.calls), 3)
        self.assertEqual(self.sleeps, [2.0, 2.0])
        self.assertEqual([call["kind"] for call in vibe.calls], ["create"])
        self.assertIn("unknown model",
                      self.messages(conversation)[1]["text"])

    def test_a_stop_during_the_backoff_ends_the_turn_without_falling_back(self):
        stop = threading.Event()
        conversation, agy, vibe = self.attempt(
            "session-stop", [ProviderUnavailableError("antigravity",
                                                      "connection reset")],
            stop=stop)
        self.assertEqual(len(agy.calls), 1)      # the retry never happened
        self.assertEqual(self.sleeps, [2.0])     # the backoff had started
        self.assertEqual(vibe.calls, [])         # and nothing fell over
        messages = self.messages(conversation)
        self.assertEqual([item["role"] for item in messages],
                         ["user", "assistant"])
        self.assertIn("stopped by you", messages[1]["text"])
        self.assertIn("continue", messages[1]["text"])
        self.assertIs(messages[1]["stopped"], True)

    # -- providers that are never retried -----------------------------------

    def non_retryable(self, provider, message):
        """One transient-looking error on a provider that is never retried."""
        if provider == "vibe":
            role, fallback, other = self.VIBE_ROLE, self.CLAUDE_ROLE, "claude"
        else:
            role, fallback, other = self.CLAUDE_ROLE, FALLBACK_ROLE, "vibe"
        conversation = self.store.create_conversation("proj",
                                                      "session-%s" % provider)
        primary = self.planner([ProviderUnavailableError(provider, message)],
                               provider=provider, model=role["model"])
        backup = self.planner([finished("answered by the other provider")],
                             provider=other, model=fallback["model"])
        self.engine_for({provider: primary, other: backup}, role,
                        fallback=fallback).run(conversation["id"], "hello")
        return conversation, primary, backup

    def test_a_non_retryable_provider_is_never_retried(self):
        for provider, message in (
                ("vibe", "connection reset by peer"),
                ("claude", "unknown model: opus")):
            with self.subTest(provider=provider):
                self.sleeps.clear()
                conversation, primary, backup = self.non_retryable(provider,
                                                                   message)
                self.assertEqual(len(primary.calls), 1)
                self.assertEqual(self.sleeps, [])
                self.assertEqual([call["kind"] for call in backup.calls],
                                 ["create"])
                self.assertEqual(self.messages(conversation)[-1]["text"],
                                 "answered by the other provider")


class _BenchesQueue:
    """Minimal QueueActions stand-in with configurable provider benches."""

    def __init__(self, benches=None):
        self._benches = dict(benches or {})

    def benches(self):
        return dict(self._benches)


class QuotaResumeCalculationTest(unittest.TestCase):
    """Quota/outage reset parsing (.raw + primary/fallback + filtered benches)
    and non-quota VibeFailure isolation."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="quota-resume-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.home = self.tmp / "home"
        self.now = [1714521600.0]  # fixed epoch
        self.store = CockpitStore(self.home, clock=lambda: self.now[0])
        self.store.add_project("proj", str(self.repo), None, "local")
        self.conv = self.store.create_conversation("proj", "sid-quota-1")
        self.cid = self.conv["id"]
        self._states = []

    def tearDown(self):
        for state in reversed(self._states):
            try:
                state.queue_dispatcher.stop(timeout=5.0)
            except Exception:
                pass
            try:
                state.boss_auto.stop(timeout=5.0)
            except Exception:
                pass
            try:
                state.join_turns(timeout=5.0)
            except Exception:
                pass
        self._tmp.cleanup()

    def _make_state(self, runners, primary_role, fallback_role=None,
                    queue_actions=None, quota_cooldown=None):
        state = cockpit_server.CockpitState(
            store=self.store,
            vibe=runners.get("vibe") or next(iter(runners.values())),
            projects_root=str(self.tmp),
            turns_dir=str(self.tmp / "turns"),
            queue_actions=queue_actions,
            runners={name: (lambda _p, _m, _e, r=runner: r)
                     for name, runner in runners.items()},
            fallback_role=fallback_role,
            clock=lambda: self.now[0],
            quota_cooldown=quota_cooldown,
        )
        # Pin boss role directly so tests do not depend on on-disk ai_settings.
        state.chat = ChatEngine(
            store=self.store,
            vibe=state.vibe,
            turns_dir=str(self.tmp / "turns"),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(),
            board=state.active_turns,
            clock=lambda: self.now[0],
            resolve=lambda _project: dict(primary_role),
            runner_factory=lambda chosen: runners[chosen["provider"]],
            fallback=fallback_role,
        )
        self._states.append(state)
        return state

    def test_raw_reset_across_primary_and_fallback_picks_earliest_plus_60s(self):
        secret = "sk-" + "a1b2c3d4e5f6" * 3
        agy = FakeVibe([ProviderUnavailableError(
            "antigravity", "quota exhausted",
            raw="stderr token=%s; try again in 2h" % secret)])
        agy.provider = "antigravity"
        vibe = FakeVibe([ProviderUnavailableError(
            "vibe", "rate limited",
            raw="HTTP 429; resets in 30m (key=%s)" % secret)])
        vibe.provider = "vibe"
        # Unrelated provider bench (claude at +5m) MUST be ignored!
        queue = _BenchesQueue({"claude": self.now[0] + 300.0})
        state = self._make_state(
            {"antigravity": agy, "vibe": vibe},
            primary_role=BOSS_ROLE,
            fallback_role=FALLBACK_ROLE,
            queue_actions=queue,
        )
        cockpit_server.start_async_turn(state, self.cid, "run job")
        state.join_turns(timeout=5.0)

        job = self.store.get_job_state(self.cid)
        self.assertFalse(job["stuck_paused"])
        self.assertEqual(job["continue_attempts"], 0)
        self.assertTrue(job["needs_continue"])
        self.assertEqual(job["continue_reason"], "quota")
        # Earliest future reset across primary (2h) and fallback (30m) is +1800s,
        # plus 60s margin -> +1860s; unrelated claude bench (+300s) ignored.
        self.assertAlmostEqual(job["resume_at"], self.now[0] + 1800.0 + 60.0,
                               delta=1.0)
        # Pause note never leaks secrets from .raw.
        for msg in self.store.read_messages(self.cid):
            self.assertNotIn(secret, msg["text"])

    def test_primary_earlier_raw_reset_wins_over_later_fallback_and_ignores_unrelated_bench(self):
        agy = FakeVibe([ProviderUnavailableError(
            "antigravity", "out of quota",
            raw="quota resets in 15m")])
        agy.provider = "antigravity"
        vibe = FakeVibe([ProviderUnavailableError(
            "vibe", "out of quota",
            raw="quota resets in 3h")])
        vibe.provider = "vibe"
        # Unrelated claude bench is earlier (+60s) and MUST be ignored;
        # matching agy bench (+1200s) is later than primary's 15m (+900s).
        queue = _BenchesQueue({
            "claude": self.now[0] + 60.0,
            "agy": self.now[0] + 1200.0,
        })
        state = self._make_state(
            {"antigravity": agy, "vibe": vibe},
            primary_role=BOSS_ROLE,
            fallback_role=FALLBACK_ROLE,
            queue_actions=queue,
        )
        cockpit_server.start_async_turn(state, self.cid, "run job")
        state.join_turns(timeout=5.0)

        job = self.store.get_job_state(self.cid)
        self.assertAlmostEqual(job["resume_at"], self.now[0] + 900.0 + 60.0,
                               delta=1.0)

    def test_matching_provider_bench_is_used_when_errors_have_no_reset_time(self):
        agy = FakeVibe([ProviderUnavailableError("antigravity", "429")])
        agy.provider = "antigravity"
        vibe = FakeVibe([ProviderUnavailableError("vibe", "429")])
        vibe.provider = "vibe"
        queue = _BenchesQueue({
            "claude": self.now[0] + 120.0,       # unrelated -> ignored
            "agy": self.now[0] + 1000.0,         # canonical antigravity -> used!
        })
        state = self._make_state(
            {"antigravity": agy, "vibe": vibe},
            primary_role=BOSS_ROLE,
            fallback_role=FALLBACK_ROLE,
            queue_actions=queue,
        )
        cockpit_server.start_async_turn(state, self.cid, "run job")
        state.join_turns(timeout=5.0)

        job = self.store.get_job_state(self.cid)
        self.assertAlmostEqual(job["resume_at"], self.now[0] + 1000.0 + 60.0,
                               delta=1.0)

    def test_default_cooldown_fallback_when_no_reset_or_matching_bench(self):
        vibe = FakeVibe([ProviderUnavailableError("vibe", "provider outage")])
        vibe.provider = "vibe"
        queue = _BenchesQueue({"claude": self.now[0] + 100.0})
        state = self._make_state(
            {"vibe": vibe},
            primary_role=FALLBACK_ROLE,
            fallback_role=None,
            queue_actions=queue,
        )
        old_env = os.environ.pop("FLEET_COOLDOWN", None)
        try:
            cockpit_server.start_async_turn(state, self.cid, "run job")
            state.join_turns(timeout=5.0)
        finally:
            if old_env is not None:
                os.environ["FLEET_COOLDOWN"] = old_env

        job = self.store.get_job_state(self.cid)
        self.assertAlmostEqual(job["resume_at"], self.now[0] + 3600.0, delta=1.0)

    def test_non_quota_vibe_failure_uses_normal_failure_path_and_never_loops(self):
        vibe = FakeVibe([VibeFailure("vibe output unreadable",
                                     raw="bad json; resets in 5m")])
        vibe.provider = "vibe"
        state = self._make_state(
            {"vibe": vibe},
            primary_role=FALLBACK_ROLE,
            fallback_role=None,
        )
        cockpit_server.start_async_turn(state, self.cid, "run job")
        state.join_turns(timeout=5.0)

        job = self.store.get_job_state(self.cid)
        self.assertTrue(job["stuck_paused"])
        self.assertEqual(job["resume_at"], 0.0)
        self.assertFalse(job["needs_continue"])
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "paused")
        self.assertEqual(len(vibe.calls), 1)

    def test_queue_actions_benches_delegates_to_queue_client(self):
        payload = {"benches": {"antigravity": 2500.0, "vibe": 3000.0}}
        mode = ["ok"]

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/benches" and mode[0] == "ok":
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = json.dumps({"error": "not found"}).encode("utf-8")
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        qa = cockpit_server.QueueActions(
            "http://127.0.0.1:%d" % srv.server_address[1],
            actions_token="tok-actions",
        )
        self.assertEqual(qa.benches(), {"antigravity": 2500.0, "vibe": 3000.0})
        mode[0] = "404"
        self.assertEqual(qa.benches(), {})

    def test_first_turn_quota_twice_preserves_pending_text_and_replays_once(self):
        vibe = FakeVibe([
            ProviderUnavailableError("vibe", "quota hit 1", raw="resets in 5m"),
            ProviderUnavailableError("vibe", "quota hit 2", raw="resets in 5m"),
            finished("handled original request"),
        ])
        vibe.provider = "vibe"
        state = self._make_state(
            {"vibe": vibe},
            primary_role=FALLBACK_ROLE,
            fallback_role=None,
        )

        # Turn 1 (first turn of conversation) hits quota -> saves pending_user_text.
        cockpit_server.start_async_turn(state, self.cid, "please deploy the fix")
        state.join_turns(timeout=5.0)
        job1 = self.store.get_job_state(self.cid)
        self.assertTrue(job1["needs_continue"])
        self.assertEqual(job1["continue_reason"], "quota")
        self.assertEqual(job1["pending_user_text"], "please deploy the fix")
        self.assertIn(self.cid, self.store.conversations_with_pending_work())
        view1 = state.queue_dispatcher.job_status_view(self.cid)
        self.assertTrue(view1["needs_continue"])
        self.assertEqual(view1["continue_reason"], "quota")

        # Retry 1 hits quota again -> original pending_user_text is preserved.
        self.now[0] = job1["resume_at"] + 1.0
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "continued")
        state.join_turns(timeout=5.0)
        job2 = self.store.get_job_state(self.cid)
        self.assertTrue(job2["needs_continue"])
        self.assertEqual(job2["continue_reason"], "quota")
        self.assertEqual(job2["pending_user_text"], "please deploy the fix")
        self.assertIn(cockpit_server.QUOTA_CONTINUE_PROMPT, vibe.calls[1]["prompt"])
        self.assertIn("please deploy the fix", vibe.calls[1]["prompt"])

        # Retry 2 succeeds -> clears pending_user_text, no duplicate [auto] rows.
        self.now[0] = job2["resume_at"] + 1.0
        self.assertEqual(state.queue_dispatcher.maybe_dispatch(self.cid), "continued")
        state.join_turns(timeout=5.0)
        job3 = self.store.get_job_state(self.cid)
        self.assertFalse(job3["needs_continue"])
        self.assertEqual(job3["resume_at"], 0.0)
        self.assertEqual(job3["pending_user_text"], "")
        self.assertFalse(job3["stuck_paused"])
        self.assertEqual(len(vibe.calls), 3)
        self.assertIn(cockpit_server.QUOTA_CONTINUE_PROMPT, vibe.calls[2]["prompt"])
        self.assertIn("please deploy the fix", vibe.calls[2]["prompt"])

        msgs = self.store.read_messages(self.cid)
        user_rows = [m["text"] for m in msgs if m["role"] == "user"]
        auto_rows = [t for t in user_rows if t.startswith("[auto]")]
        self.assertEqual(user_rows[0], "please deploy the fix")
        self.assertEqual(len(auto_rows), 1)
        self.assertEqual(msgs[-1]["role"], "assistant")
        self.assertEqual(msgs[-1]["text"], "handled original request")

    def test_subprocess_import_cockpit_server_with_invalid_fleet_env_vars(self):
        env = dict(os.environ)
        env["FLEET_COOLDOWN"] = "not-an-int"
        env["FLEET_MISMATCH_BENCH"] = "also-invalid"
        script = (
            "import cockpit_server\n"
            "from fleet_cockpit_vibe import ProviderUnavailableError\n"
            "class _S:\n"
            "    clock = staticmethod(lambda: 1000.0)\n"
            "    quota_cooldown = None\n"
            "    chat = None\n"
            "    queue_actions = None\n"
            "    runners = {}\n"
            "    fallback_role = None\n"
            "err = ProviderUnavailableError('vibe', 'quota', raw='resets in 5m')\n"
            "until = cockpit_server._compute_quota_resume_at(_S(), {}, err)\n"
            "assert until == 1000.0 + cockpit_server.DEFAULT_QUOTA_COOLDOWN, until\n"
        )
        repo_dir = str(Path(__file__).resolve().parent)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
