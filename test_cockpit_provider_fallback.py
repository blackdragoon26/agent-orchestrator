"""The cockpit's provider fallback, end to end.

Three related outages are covered here:

* a conversation from before swappable AI recorded no provider, so its session
  belongs to nobody the engine may resume: it must start a fresh session on the
  provider that is active now (agy's ``resume`` would raise "no agy
  conversation is recorded for this session" without ever spawning its CLI);
* the store records which provider such a conversation really ran on, once, and
  never overwrites a provider that is already known;
* a provider that cannot serve a turn logs its real error (redacted) to stderr
  and puts the real reason in the chat's plain-words note instead of a generic
  "unavailable or out of quota" line.

Everything runs in a tempfile.mkdtemp() with a fake in-process runner: no
network, no real vibe, no agy, no sleeps.
Run from the repo root: python3 -m unittest -v test_cockpit_provider_fallback
"""
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

import fleet_cockpit_store
from fleet_ai_config import fallback_note
from fleet_cockpit_chat import SWITCH_MARKER, ChatConfig, ChatEngine, TurnBoard
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import ProviderUnavailableError, TurnResult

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

    def engine(self, runner, role=None, fallback=None, store=None):
        def resolve(project):
            return dict(role)

        return ChatEngine(
            store=self.store if store is None else store,
            vibe=runner, turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=(None if role is None else resolve),
            runner_factory=(None if role is None else (lambda chosen: runner)),
            fallback=fallback)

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


if __name__ == "__main__":
    unittest.main()
