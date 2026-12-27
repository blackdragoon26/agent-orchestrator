"""Behavioral tests for fleet_cockpit_chat.py: one user message may take many
vibe runs (silent auto-continue), the single hidden runaway guard, transparent
session rollover and the live turn board.

The vibe subprocess is a fake in-process runner (no network, no real vibe, no
sleeps); the store is a real CockpitStore in a tempfile.mkdtemp().
Run from the repo root: python3 -m unittest -q test_cockpit_chat
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fleet_cockpit_chat
from fleet_cockpit_chat import (
    ACTIVE_TURNS_NAME,
    ChatConfig,
    ChatEngine,
    ChatError,
    NO_PROGRESS_NOTE,
    ROLLOVER_MARKER,
    STEP_TIMEOUT_NOTE,
    SWITCH_MARKER,
    GUARD_NOTE,
    TurnBoard,
    build_summary,
    turn_view,
)
import cockpit_server
import fleet_ai_config
import fleet_cockpit_admin
import fleet_notes
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import ProviderUnavailableError, TurnResult, VibeFailure


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


class FakeVibe:
    """The VibeRunner interface, scripted: one TurnResult per run.

    Each scripted result may be a callable taking the call record, so a test
    can look at the prompt (or move the clock) from inside the run. The steps
    of a result are replayed to ``on_step``, exactly as streaming stdout would.
    """

    def __init__(self, results, on_call=None):
        self.results = list(results)
        self.calls = []
        self.on_call = on_call

    def _next(self, kind, session_id, workdir, prompt, output_dir, on_step,
              budget=None):
        record = {"kind": kind, "session": session_id, "prompt": prompt,
                  "workdir": workdir, "output_dir": output_dir,
                  "budget": dict(budget or {})}
        self.calls.append(record)
        if self.on_call is not None:
            self.on_call(record)
        script = self.results.pop(0) if self.results else TurnResult("", False, None)
        if callable(script):
            script = script(record)
        for step in range(1, int(script.steps) + 1):
            if on_step is not None:
                on_step(step, {"type": "reasoning"})
        return script

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("create", session_id, workdir, prompt, output_dir,
                          on_step, budget=budget)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("resume", session_id, workdir, prompt, output_dir,
                          on_step, budget=budget)


def usage(total, spent_input=None):
    spent_input = total if spent_input is None else spent_input
    return {"input_tokens": spent_input, "output_tokens": 0, "total_tokens": total}


def warm_usage(prompt, cached, output=0):
    """A usage block from a provider that counts the cached part INSIDE the
    prompt count (OpenAI/Mistral's shape, and Vibe's own normalised one)."""
    return {"input_tokens": prompt, "output_tokens": output,
            "total_tokens": prompt + output,
            "prompt_tokens_details": {"cached_tokens": cached}}


def separate_cache_usage(prompt, cache_read, output=0):
    """A usage block from a provider that reports the cache read BESIDE an
    already-uncached input count (Anthropic's shape)."""
    return {"input_tokens": prompt, "output_tokens": output,
            "total_tokens": prompt + cache_read + output,
            "cache_read_input_tokens": cache_read}


def stopped(reply, reason, total=100, steps=1, context=False):
    return TurnResult(reply, True, usage(total), stop_reason=reason,
                      context_too_long=context, steps=steps)


def finished(reply, total=100, steps=1):
    return TurnResult(reply, False, usage(total), steps=steps)


def init_git_repo(path):
    """A one-commit git repository, so the review gate has a real baseline."""
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@e.invalid"],
                   check=True)
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)


def editing_run(text, reply, total=120):
    """A scripted run that edits ``app.py`` in its workdir and then answers."""
    def script(record):
        (Path(record["workdir"]) / "app.py").write_text(text, encoding="utf-8")
        return finished(reply, total=total, steps=1)
    return script


def failing_run(error):
    """A scripted run that cannot start: nothing is produced."""
    def script(record):
        raise error
    return script


class EngineFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.turns = self.tmp / "turns"
        self.clock = FakeClock()
        self.board = TurnBoard(clock=self.clock)

    def engine(self, results, on_call=None, config=None, preamble=True):
        vibe = FakeVibe(results, on_call=on_call)
        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            preamble=(lambda name, repo, is_boss=False: "PREAMBLE %s" % name)
            if preamble else None,
            config=config or ChatConfig(), board=self.board, clock=self.clock)
        return engine, vibe

    def conversation(self, session="session-1"):
        return self.store.create_conversation("proj", session)

    def messages(self, conversation):
        return self.store.read_messages(conversation["id"])

    def roles(self, conversation):
        return [message["role"] for message in self.messages(conversation)]


class MultiRepoHeaderTest(EngineFixture):
    """A project's first-message header knows every repository it holds."""

    def engine_with_build_preamble(self, results):
        """An engine using cockpit_server's real header builder."""
        vibe = FakeVibe(results)
        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            preamble=cockpit_server.build_preamble,
            config=ChatConfig(), board=self.board, clock=self.clock)
        return engine, vibe

    def test_the_header_names_every_repository_path_and_remotes(self):
        p4c = self.tmp / "p4c"
        p4c.mkdir()
        bm = self.tmp / "behavioral-model"
        bm.mkdir()
        self.store.add_project(
            "p4lang", str(p4c), "https://github.com/p4lang/p4c", "remote",
            repos=[{"name": "p4lang-p4c", "path": str(p4c),
                    "url": "https://github.com/p4lang/p4c",
                    "origin": "https://github.com/me/p4c",
                    "upstream": "https://github.com/p4lang/p4c"}])
        self.store.add_project_repo(
            "p4lang", str(bm), "https://github.com/p4lang/behavioral-model",
            "https://github.com/me/behavioral-model",
            "https://github.com/p4lang/behavioral-model")
        conversation = self.store.create_conversation("p4lang", "session-multi")
        engine, vibe = self.engine_with_build_preamble([finished("ok")])
        engine.run(conversation["id"], "queue it")

        prompt = vibe.calls[0]["prompt"]
        self.assertIn("Project: p4lang", prompt)
        self.assertIn("Repositories in this project", prompt)
        self.assertIn("p4lang-p4c %s origin=https://github.com/me/p4c "
                      "upstream=https://github.com/p4lang/p4c"
                      % os.path.realpath(str(p4c)), prompt)
        self.assertIn("p4lang-behavioral-model %s origin=https://github.com/me/"
                      "behavioral-model upstream=https://github.com/p4lang/"
                      "behavioral-model" % os.path.realpath(str(bm)), prompt)
        # the queue template names one repository of the project, so the task
        # still runs in exactly one work tree
        self.assertIn('fleet-submit --repo p4lang-p4c --task-file -', prompt)
        # the turn itself runs in the project's own (first) repository
        self.assertEqual(vibe.calls[0]["workdir"], os.path.realpath(str(p4c)))

    def test_a_single_repo_project_keeps_the_one_repository_header(self):
        conversation = self.conversation()
        engine, vibe = self.engine_with_build_preamble([finished("ok")])
        engine.run(conversation["id"], "queue it")
        prompt = vibe.calls[0]["prompt"]
        self.assertIn("Project: proj", prompt)
        self.assertIn("Repository: %s" % os.path.realpath(str(self.repo)), prompt)
        self.assertIn("Branch: ", prompt)
        self.assertNotIn("Repositories in this project", prompt)
        self.assertLessEqual(len(prompt.split("\n\nqueue it")[0].splitlines()), 15)


class AutoContinueTest(EngineFixture):
    def test_chunk_limit_stops_are_continued_silently(self):
        """A turn_limit stop under the guard resumes the same session: no
        synthetic user row and no limit wording anywhere."""
        conversation = self.conversation()
        engine, vibe = self.engine([
            stopped("first part", "turn_limit", total=100, steps=2),
            stopped("still going", "token_limit", total=100, steps=1),
            finished("and done", total=100, steps=1),
        ])
        run = engine.run(conversation["id"], "do the thing")

        # three subprocess runs of one user message: create then two resumes
        self.assertEqual([call["kind"] for call in vibe.calls],
                         ["create", "resume", "resume"])
        self.assertEqual([call["prompt"] for call in vibe.calls[1:]],
                         ["continue", "continue"])
        self.assertEqual(run.iterations, 3)
        self.assertFalse(run.message["stopped"])
        self.assertEqual(run.message["text"], "first part\n\nstill going\n\nand done")
        self.assertEqual(run.message["usage"], usage(300))
        # one user row, one assistant row: the nudges are never stored
        self.assertEqual(self.roles(conversation), ["user", "assistant"])
        self.assertEqual([m["text"] for m in self.messages(conversation)],
                         ["do the thing", "first part\n\nstill going\n\nand done"])
        for raw in ("turn_limit", "token_limit", "stopped:", "length"):
            self.assertNotIn(raw, run.message["text"])
        # the second message of the conversation resumes, it does not create
        reply, _entry = self.store.append_message(conversation["id"], "assistant", "x")
        self.assertFalse(reply["stopped"])

    def test_a_second_user_message_resumes_the_session(self):
        conversation = self.conversation()
        engine, vibe = self.engine([finished("one"), finished("two")])
        engine.run(conversation["id"], "first")
        engine.run(conversation["id"], "second")
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "resume"])
        # the preamble is injected once, on the first message only
        self.assertIn("PREAMBLE proj", vibe.calls[0]["prompt"])
        self.assertEqual(vibe.calls[1]["prompt"], "second")

    def test_usage_accumulates_on_the_conversation_counters(self):
        conversation = self.conversation()
        engine, _vibe = self.engine([finished("one", total=120),
                                     stopped("two", "turn_limit", total=80),
                                     finished("three", total=70)])
        engine.run(conversation["id"], "first")
        engine.run(conversation["id"], "second")
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_tokens"], 270)
        self.assertEqual(entry["total_tokens"], 270)
        self.assertEqual(entry["user_turns"], 2)

    def test_consecutive_empty_continues_stop_with_a_plain_english_note(self):
        """A broken subprocess cannot loop forever: two chunk stops that
        produced nothing end the message."""
        conversation = self.conversation()
        config = ChatConfig(empty_continue_cap=2)
        engine, vibe = self.engine(
            [stopped("", "limit", total=10, steps=0),
             stopped("", "limit", total=10, steps=0),
             finished("never reached")], config=config)
        run = engine.run(conversation["id"], "go")
        self.assertEqual(len(vibe.calls), 2)
        self.assertTrue(run.message["stopped"])
        self.assertIn(NO_PROGRESS_NOTE % {"count": 2}, run.message["text"])
        self.assertNotIn("never reached", run.message["text"])

    def test_a_refusal_stops_with_a_plain_english_note(self):
        conversation = self.conversation()
        engine, vibe = self.engine([stopped("", "refusal", total=10)])
        run = engine.run(conversation["id"], "go")
        self.assertEqual(len(vibe.calls), 1)
        self.assertTrue(run.message["stopped"])
        self.assertIn("refusal", run.message["text"])
        self.assertNotIn("stopped:", run.message["text"])

    def test_our_own_timeout_is_continued_only_when_the_run_had_progress(self):
        conversation = self.conversation()
        engine, vibe = self.engine([
            TurnResult("worked a while", True, usage(50), stop_reason="timeout",
                       steps=3),
            finished("finished after all"),
        ])
        run = engine.run(conversation["id"], "long job")
        self.assertEqual(len(vibe.calls), 2)
        self.assertEqual(run.message["text"], "worked a while\n\nfinished after all")

        conversation2 = self.conversation("session-2")
        engine2, vibe2 = self.engine([TurnResult("", True, None, stop_reason="timeout",
                                                 steps=0)])
        run2 = engine2.run(conversation2["id"], "hung job")
        self.assertEqual(len(vibe2.calls), 1)
        self.assertTrue(run2.message["stopped"])
        self.assertIn(STEP_TIMEOUT_NOTE, run2.message["text"])


class RunawayGuardTest(EngineFixture):
    def test_the_token_guard_stops_the_message_cleanly(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=1000)
        engine, vibe = self.engine(
            [stopped("one third", "turn_limit", total=600),
             stopped("two thirds", "turn_limit", total=600),
             finished("never reached")], config=config)
        run = engine.run(conversation["id"], "run away")
        self.assertEqual(len(vibe.calls), 2)
        self.assertTrue(run.message["stopped"])
        text = run.message["text"]
        self.assertIn("one third", text)
        self.assertIn("safety guard", text)
        self.assertIn("1,200 tokens", text)
        self.assertIn('say "continue"', text)
        for raw in ("turn_limit", "token_limit", "stopped:"):
            self.assertNotIn(raw, text)
        self.assertNotIn("never reached", text)

    def test_the_guard_note_names_the_limit_and_what_it_counts(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=1000)
        engine, _vibe = self.engine([stopped("part", "turn_limit", total=1000)],
                                    config=config)
        run = engine.run(conversation["id"], "run away")
        self.assertTrue(run.message["stopped"])
        self.assertIn("The limit is 1,000 new tokens", run.message["text"])
        self.assertIn("uncached input plus output", run.message["text"])
        self.assertIn("prompt-cache hit is never charged", run.message["text"])

    def test_heavy_cached_prompt_tokens_never_trip_the_guard(self):
        """The bug this guards against: twenty-one turns that each re-send a 200k
        prompt over a warm cache are 4.2M prompt tokens -- twice the old flat
        guard -- but only 126k new ones, so the message keeps going."""
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=200_000, runaway_seconds=600.0)
        results = [TurnResult("part %d" % n, True, warm_usage(200_000, 195_000, 1_000),
                              stop_reason="turn_limit", steps=1)
                   for n in range(20)]
        results.append(TurnResult("done", False, warm_usage(200_000, 195_000, 1_000),
                                  steps=1))
        engine, vibe = self.engine(results, config=config)
        run = engine.run(conversation["id"], "read the world")
        self.assertEqual(len(vibe.calls), 21)
        self.assertFalse(run.message["stopped"])
        self.assertNotIn("safety guard", run.message["text"])
        # the guard only ever charged the new tokens: 5k uncached + 1k output
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["total_tokens"], 21 * 6_000)
        self.assertEqual(entry["session_tokens"], 21 * 6_000)
        # and the cached reads are still reported, never charged
        self.assertEqual(run.message["usage"]["cached_tokens"], 21 * 195_000)
        self.assertEqual(run.message["usage"]["total_tokens"], 21 * 201_000)

    def test_the_same_volume_of_uncached_tokens_does_trip_the_guard(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=200_000, runaway_seconds=600.0)
        engine, vibe = self.engine(
            [TurnResult("spend it", True, warm_usage(200_000, 0, 5_000),
                        stop_reason="turn_limit", steps=1),
             finished("never reached")], config=config)
        run = engine.run(conversation["id"], "read the world")
        self.assertEqual(len(vibe.calls), 1)
        self.assertTrue(run.message["stopped"])
        self.assertIn("205,000 tokens", run.message["text"])
        self.assertIn("safety guard", run.message["text"])

    def test_both_cache_shapes_are_discounted_and_never_go_negative(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=50_000, runaway_seconds=600.0)
        engine, vibe = self.engine(
            [# OpenAI/Mistral shape: the prompt count includes the cached part
             TurnResult("a", True, warm_usage(200_000, 190_000, 4_000),
                        stop_reason="turn_limit", steps=1),
             # Anthropic shape: input_tokens is already the uncached part, and
             # cache_read_input_tokens is reported beside it
             TurnResult("b", True, separate_cache_usage(10_000, 190_000, 4_000),
                        stop_reason="turn_limit", steps=1),
             # a provider whose two figures do not agree: clamped to 0, never
             # a negative charge
             TurnResult("c", True, warm_usage(1_000, 500_000, 4_000),
                        stop_reason="turn_limit", steps=1),
             finished("done")], config=config)
        run = engine.run(conversation["id"], "read it")
        self.assertEqual(len(vibe.calls), 4)
        self.assertFalse(run.message["stopped"])
        # 14k + 14k + 4k + whatever the final scripted turn spent
        self.assertEqual(self.store.get_conversation(
            conversation["id"])["total_tokens"], 14_000 + 14_000 + 4_000 + 100)

    def test_the_default_guard_scales_with_the_answering_model(self):
        """A 1M-context model gets 4 x its window of new tokens, so a 2.5M-token
        message that the flat 2M guard would have killed runs to the end."""
        conversation = self.conversation()
        role = {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                "effort": "high"}
        vibe = FakeVibe([stopped("a", "turn_limit", total=2_500_000),
                         finished("b", total=10)])
        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            config=ChatConfig(runaway_seconds=600.0), board=self.board,
            clock=self.clock, resolve=lambda name: dict(role))
        run = engine.run(conversation["id"], "a big job")
        self.assertEqual(vibe.calls[0]["budget"]["max_tokens"], 4_194_304)
        self.assertFalse(run.message["stopped"])
        self.assertEqual(run.message["text"], "a\n\nb")

    def test_an_unknown_model_gets_the_floor_and_an_explicit_pin_still_wins(self):
        # no role resolved at all: the safe default window, i.e. the floor
        conversation = self.conversation()
        engine, vibe = self.engine(
            [stopped("a", "turn_limit", total=2_000_000), finished("never")],
            config=ChatConfig(runaway_seconds=600.0))
        run = engine.run(conversation["id"], "a big job")
        self.assertEqual(vibe.calls[0]["budget"]["max_tokens"], 2_000_000)
        self.assertTrue(run.message["stopped"])
        self.assertIn("The limit is 2,000,000 new tokens", run.message["text"])

        # an operator pin wins over any model's scaling
        conversation2 = self.conversation("session-2")
        role = {"provider": "vibe", "model": "deepseek-v4-1-flash-1017",
                "effort": "high"}
        vibe2 = FakeVibe([finished("ok", total=10)])
        engine2 = ChatEngine(
            store=self.store, vibe=vibe2, turns_dir=str(self.turns),
            config=ChatConfig(runaway_tokens=1234, runaway_seconds=600.0),
            board=self.board, clock=self.clock, resolve=lambda name: dict(role))
        engine2.run(conversation2["id"], "small")
        self.assertEqual(vibe2.calls[0]["budget"]["max_tokens"], 1234)

    def test_a_small_context_model_keeps_the_floor(self):
        # claude's 200k window is under the floor: 4 x 200k would be less, so
        # the answer is the old flat budget
        self.assertEqual(ChatConfig().guard_tokens(
            {"provider": "claude", "model": "sonnet"}), 2_000_000)
        self.assertEqual(ChatConfig().guard_tokens(
            {"provider": "vibe", "model": "mistral-medium-latest"}), 2_000_000)
        self.assertEqual(ChatConfig().guard_tokens(
            {"provider": "vibe", "model": "nope"}), 2_000_000)
        self.assertEqual(ChatConfig().guard_tokens(None), 2_000_000)
        self.assertEqual(ChatConfig(runaway_tokens=99).guard_tokens(
            {"provider": "vibe", "model": "deepseek-v4-1-flash-1017"}), 99)

    def test_the_time_guard_stops_the_message_cleanly(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_seconds=60.0)

        def slow(record):
            self.clock.advance(90.0)
            return stopped("slow part", "deadline", total=10)

        engine, vibe = self.engine([slow, finished("never reached")], config=config)
        run = engine.run(conversation["id"], "take forever")
        self.assertEqual(len(vibe.calls), 1)
        self.assertTrue(run.message["stopped"])
        self.assertIn(GUARD_NOTE.split("after")[0].strip(), run.message["text"])
        self.assertIn("2 minutes", run.message["text"])
        self.assertNotIn("never reached", run.message["text"])

    def test_a_message_under_the_guard_is_not_stopped(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=10_000, runaway_seconds=600.0)
        engine, _vibe = self.engine(
            [stopped("a", "turn_limit", total=100), finished("b", total=100)],
            config=config)
        run = engine.run(conversation["id"], "small")
        self.assertFalse(run.message["stopped"])
        self.assertEqual(run.message["text"], "a\n\nb")


class RolloverTest(EngineFixture):
    def test_a_session_over_the_threshold_rolls_over_with_its_summary(self):
        conversation = self.conversation()
        # an earlier exchange this session already carried
        self.store.append_message(conversation["id"], "user", "we picked the queue design")
        self.store.append_message(conversation["id"], "assistant",
                                  "the design is recorded in docs/queue.md")
        self.store.add_usage(conversation["id"], 150)
        config = ChatConfig(rollover_tokens=140)
        engine, vibe = self.engine([finished("fresh answer")], config=config)
        run = engine.run(conversation["id"], "now do the next part")

        # the message started a brand new session, not the old one
        self.assertEqual(vibe.calls[0]["kind"], "create")
        self.assertNotEqual(vibe.calls[0]["session"], "session-1")
        prompt = vibe.calls[0]["prompt"]
        self.assertIn("PREAMBLE proj", prompt)
        self.assertIn("summary carried over", prompt)
        self.assertIn("we picked the queue design", prompt)
        self.assertIn("now do the next part", prompt)

        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_id"], vibe.calls[0]["session"])
        # the marker row is there, and the totals kept the earlier spend
        self.assertIn("system", self.roles(conversation))
        self.assertTrue(any(message["text"] == ROLLOVER_MARKER
                            for message in self.messages(conversation)))
        self.assertEqual(entry["session_tokens"], 100)  # only the new session
        self.assertEqual(entry["total_tokens"], 250)    # 150 + 100
        self.assertEqual(run.message["text"], "fresh answer")
        self.assertEqual(run.rollovers, 1)

    def test_the_default_threshold_follows_the_models_context_window(self):
        """A session far from filling its model's window is kept: 300k tokens
        of spend is not a full context on a 1M model. A small or unknown window
        keeps the old flat threshold."""
        big = {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"}
        window = fleet_ai_config.context_window(
            fleet_ai_config.load_catalog(), big["provider"], big["model"])
        self.assertGreaterEqual(window, 1_000_000)
        unknown = {"provider": "vibe", "model": "no-such-model", "effort": "high"}
        for role, spent, kind in ((big, 300_000, "resume"),
                                  (big, window, "create"),
                                  (unknown, 139_999, "resume"),
                                  (unknown, 140_000, "create")):
            with self.subTest(model=role["model"], spent=spent):
                conversation = self.conversation()
                self.store.set_session_provider(
                    conversation["id"], role["provider"], model=role["model"],
                    effort=role["effort"])
                # an earlier exchange, so there is a session to resume
                self.store.append_message(conversation["id"], "user", "hi")
                self.store.append_message(conversation["id"], "assistant", "hello")
                self.store.add_usage(conversation["id"], spent)
                vibe = FakeVibe([finished("answer")])
                engine = ChatEngine(
                    store=self.store, vibe=vibe, turns_dir=str(self.turns),
                    config=ChatConfig(), board=self.board, clock=self.clock,
                    resolve=lambda project, role=role: dict(role),
                    runner_factory=lambda role, vibe=vibe: vibe)
                engine.run(conversation["id"], "next question")
                self.assertEqual([call["kind"] for call in vibe.calls], [kind])

    def test_an_operator_threshold_wins_over_the_window(self):
        role = {"provider": "vibe", "model": "mistral-large-4-0"}
        self.assertEqual(ChatConfig(rollover_tokens=140).rollover_at(role), 140)
        self.assertGreater(ChatConfig().rollover_at(role), 140_000)
        self.assertEqual(ChatConfig().rollover_at(None), 140_000)

    def test_a_context_length_error_rolls_over_and_answers_seamlessly(self):
        conversation = self.conversation()
        self.store.append_message(conversation["id"], "user", "earlier question")
        self.store.append_message(conversation["id"], "assistant", "earlier answer")
        engine, vibe = self.engine([
            stopped("", "context_too_long", total=50, steps=0, context=True),
            finished("the answer, from a fresh session"),
        ])
        run = engine.run(conversation["id"], "the long one")
        self.assertEqual([call["kind"] for call in vibe.calls], ["resume", "create"])
        self.assertNotEqual(vibe.calls[1]["session"], vibe.calls[0]["session"])
        self.assertIn("the long one", vibe.calls[1]["prompt"])
        self.assertIn("earlier question", vibe.calls[1]["prompt"])
        self.assertEqual(run.message["text"], "the answer, from a fresh session")
        self.assertFalse(run.message["stopped"])
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["total_tokens"], 150)  # 50 + the new session's 100
        # one user row for the message, one system marker, one answer. The
        # message is stored when its turn starts (so it is never lost), which
        # puts it ahead of the marker the rollover writes while answering it.
        self.assertEqual(self.roles(conversation),
                         ["user", "assistant", "user", "system", "assistant"])

    def test_rollovers_are_bounded(self):
        conversation = self.conversation()
        config = ChatConfig(max_rollovers=1)
        engine, vibe = self.engine([
            stopped("", "context_too_long", total=10, steps=0, context=True),
            stopped("", "context_too_long", total=10, steps=0, context=True),
        ], config=config)
        run = engine.run(conversation["id"], "never fits")
        self.assertEqual(len(vibe.calls), 2)  # resume, then one fresh session
        self.assertTrue(run.message["stopped"])
        self.assertIn("context window", run.message["text"])

    def test_the_fresh_session_is_not_charged_with_the_old_session_spend(self):
        """A rollover leaves the brand new session's session_tokens holding
        only its own spend, so the next message does not roll over again."""
        conversation = self.conversation()
        self.store.add_usage(conversation["id"], 150)
        config = ChatConfig(rollover_tokens=140)
        engine, vibe = self.engine([finished("first answer", total=100),
                                    finished("second answer", total=60)],
                                   config=config)
        engine.run(conversation["id"], "first message")
        self.assertEqual(vibe.calls[0]["kind"], "create")
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_tokens"], 100)   # the new session only
        self.assertEqual(entry["total_tokens"], 250)     # 150 + 100

        conversation_engine, vibe2 = self.engine([finished("third answer", total=50)],
                                                 config=config)
        conversation_engine.run(conversation["id"], "second message")
        # no spurious rollover: the same session is resumed, no preamble again
        self.assertEqual([call["kind"] for call in vibe2.calls], ["resume"])
        self.assertEqual(vibe2.calls[0]["session"], vibe.calls[0]["session"])
        self.assertNotIn("PREAMBLE", vibe2.calls[0]["prompt"])
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_tokens"], 150)

    def test_a_mid_turn_rollover_carries_the_message_not_continue(self):
        """A rollover in the middle of auto-continue must send the user's own
        message (with the partial answer so far) to the fresh session, never a
        bare "continue"."""
        conversation = self.conversation()
        config = ChatConfig(rollover_tokens=50)
        engine, vibe = self.engine([
            stopped("part one", "turn_limit", total=100, steps=2),
            finished("part two", total=100, steps=1),
        ], config=config)
        run = engine.run(conversation["id"], "build the whole thing")

        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        self.assertNotEqual(vibe.calls[1]["session"], vibe.calls[0]["session"])
        prompt = vibe.calls[1]["prompt"]
        self.assertNotEqual(prompt.strip(), "continue")
        self.assertEqual(prompt.count("build the whole thing"), 1)
        self.assertEqual(prompt.count("PREAMBLE proj"), 1)
        self.assertIn("part one", prompt)          # the partial answer came along
        self.assertEqual(run.message["text"], "part one\n\npart two")
        self.assertEqual(run.rollovers, 1)
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_id"], vibe.calls[1]["session"])
        self.assertIn("system", self.roles(conversation))

    def test_a_first_message_rollover_wraps_the_preamble_once(self):
        """Rolling over on the very first message must not stack the preamble
        and the message on top of an already-wrapped prompt."""
        conversation = self.conversation()
        engine, vibe = self.engine([
            stopped("", "context_too_long", total=10, steps=0, context=True),
            finished("answered", total=10),
        ])
        run = engine.run(conversation["id"], "the very first message")
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        first, second = vibe.calls[0]["prompt"], vibe.calls[1]["prompt"]
        self.assertEqual(first.count("PREAMBLE proj"), 1)
        self.assertEqual(second.count("PREAMBLE proj"), 1)
        self.assertEqual(second.count("the very first message"), 1)
        self.assertEqual(run.message["text"], "answered")
        self.assertFalse(run.message["stopped"])

    def test_a_second_rollover_still_wraps_the_preamble_once(self):
        conversation = self.conversation()
        config = ChatConfig(rollover_tokens=50)
        engine, vibe = self.engine([
            stopped("", "context_too_long", total=60, steps=0, context=True),
            stopped("", "context_too_long", total=60, steps=0, context=True),
            finished("done", total=10),
        ], config=config)
        run = engine.run(conversation["id"], "one long request")
        self.assertEqual(len(vibe.calls), 3)
        for call in vibe.calls:
            self.assertEqual(call["prompt"].count("PREAMBLE proj"), 1, call["prompt"])
            self.assertEqual(call["prompt"].count("one long request"), 1, call["prompt"])
        self.assertFalse(run.message["stopped"])
        self.assertEqual(run.rollovers, 2)

    def test_a_failed_rollover_leaves_the_session_and_the_marker_alone(self):
        """A rollover whose fresh session fails must not have swapped the
        session or written its marker row into the transcript.

        What the human said is still there: the user row is stored when the
        turn starts, so a failure never erases the message it was answering.
        """
        conversation = self.conversation()

        def boom(record):
            raise VibeFailure("vibe output unreadable", raw="raw tail")

        engine, vibe = self.engine([
            stopped("", "context_too_long", total=10, steps=0, context=True),
            boom,
        ])
        with self.assertRaises(VibeFailure):
            engine.run(conversation["id"], "the long one")
        self.assertEqual(len(vibe.calls), 2)
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_id"], "session-1")
        self.assertEqual(entry["session_generation"], 0)
        self.assertEqual(self.roles(conversation), ["user"])
        self.assertEqual(self.messages(conversation)[0]["text"], "the long one")
        self.assertIsNone(self.board.get(conversation["id"]))


class OutputDirTest(EngineFixture):
    def test_every_subprocess_run_has_its_own_output_directory(self):
        """A run that dies without writing its export must never leave the
        previous run's export.json where the next run would read it."""
        conversation = self.conversation()
        engine, vibe = self.engine([
            stopped("one", "turn_limit", total=100),
            finished("two", total=100),
        ])
        engine.run(conversation["id"], "go")
        first, second = vibe.calls[0]["output_dir"], vibe.calls[1]["output_dir"]
        self.assertNotEqual(first, second)
        self.assertEqual(os.path.dirname(first), os.path.dirname(second))
        # turns/<conversation>/<turn>/<run>
        self.assertEqual(os.path.basename(os.path.dirname(first)), "1")


class RemainingBudgetTest(EngineFixture):
    def test_a_continued_run_only_gets_what_the_guard_has_left(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=1000, runaway_seconds=600.0)

        def slow(record):
            self.clock.advance(120.0)
            return stopped("a", "turn_limit", total=300)

        engine, vibe = self.engine([slow, finished("b", total=100)], config=config)
        run = engine.run(conversation["id"], "long job")
        self.assertFalse(run.message["stopped"])
        first, second = vibe.calls[0]["budget"], vibe.calls[1]["budget"]
        self.assertEqual(first["max_tokens"], 1000)
        self.assertEqual(first["time_limit"], 600)
        self.assertEqual(first["turn_timeout"], 600.0)
        # the continuation sees the remaining budget, not the full guard
        self.assertEqual(second["max_tokens"], 700)       # 1000 - 300 spent
        self.assertEqual(second["time_limit"], 480)       # 600 - 120 elapsed
        self.assertEqual(second["turn_timeout"], 480.0)   # capped by what is left
        self.assertEqual(run.message["usage"]["total_tokens"], 400)

    def test_the_hard_kill_is_capped_by_the_runner_timeout(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=1000, runaway_seconds=600.0)
        engine, vibe = self.engine([finished("ok", total=10)], config=config)
        vibe.turn_timeout = 30.0
        engine.run(conversation["id"], "go")
        self.assertEqual(vibe.calls[0]["budget"]["turn_timeout"], 30.0)


class PreambleTest(EngineFixture):
    def test_the_preamble_sends_the_agent_to_fleet_submit_first(self):
        conversation = self.conversation()
        engine, vibe = self.engine([finished("ok")])
        # the preamble the server really ships
        engine.preamble = cockpit_server.build_preamble
        engine.run(conversation["id"], "queue a review of the parser")
        prompt = vibe.calls[0]["prompt"]
        self.assertIn("fleet-submit", prompt)
        self.assertIn("very first tool call", prompt)
        self.assertIn("Do not run git, grep, cat, ls, ps or curl", prompt)
        self.assertIn("the fleet workers do the reading and the coding", prompt)
        self.assertIn("inside the BRIEF", prompt)
        # it is context, never part of the stored transcript
        self.assertEqual(self.messages(conversation)[0]["text"],
                         "queue a review of the parser")

    def test_the_prompt_without_a_preamble_is_the_raw_text(self):
        conversation = self.conversation()
        engine, vibe = self.engine([finished("ok")], preamble=False)
        engine.run(conversation["id"], "hello")
        self.assertEqual(vibe.calls[0]["prompt"], "hello")


class NotesHeaderTest(EngineFixture):
    """The fleet notes reach the header of every fresh session.

    ``notes_provider`` here is the server's real reader (``fleet_notes``), so a
    note written between two messages is exactly what a rollover's or a
    provider switch's fresh session is told: the header is rebuilt from disk on
    every fresh session, never cached from the first turn.
    """

    def notes_provider(self, project):
        return fleet_notes.format_notes_block(self.store.home, project)

    def engine_with_notes(self, results, notes_provider=None, config=None,
                          **kwargs):
        vibe = FakeVibe(results)
        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=config or ChatConfig(), board=self.board, clock=self.clock,
            notes_provider=(self.notes_provider if notes_provider is None
                            else notes_provider),
            **kwargs)
        return engine, vibe

    def test_the_first_turn_carries_the_global_and_the_project_notes(self):
        fleet_notes.write_notes(self.store.home, "global", "always sign off\n")
        fleet_notes.write_notes(self.store.home, "proj", "run one test file\n")
        conversation = self.conversation()
        engine, vibe = self.engine_with_notes([finished("ok")])
        engine.run(conversation["id"], "hello")

        prompt = vibe.calls[0]["prompt"]
        self.assertIn("PREAMBLE proj", prompt)
        self.assertIn("## Global Fleet Notes (all projects)", prompt)
        self.assertIn("always sign off", prompt)
        self.assertIn("## Project Notes (proj)", prompt)
        self.assertIn("run one test file", prompt)
        # the header comes first, the notes follow it, then the user's message
        self.assertLess(prompt.index("PREAMBLE proj"),
                        prompt.index("Global Fleet Notes"))
        self.assertLess(prompt.index("Global Fleet Notes"),
                        prompt.index("run one test file"))
        self.assertTrue(prompt.endswith("hello"))
        # the notes are context only: the transcript keeps what the human typed
        self.assertEqual(self.messages(conversation)[0]["text"], "hello")
        self.assertNotIn("Fleet Notes",
                         "".join(row["text"] for row in self.messages(conversation)))

    def test_a_rollover_reads_the_notes_again(self):
        fleet_notes.write_notes(self.store.home, "proj", "FIRST VERSION\n")
        conversation = self.conversation()
        engine, vibe = self.engine_with_notes(
            [finished("one", total=100), finished("two", total=10)],
            config=ChatConfig(rollover_tokens=100))
        engine.run(conversation["id"], "one")
        self.assertIn("FIRST VERSION", vibe.calls[0]["prompt"])

        fleet_notes.write_notes(self.store.home, "proj", "SECOND VERSION\n")
        engine.run(conversation["id"], "two")

        # the second message really is a fresh session ...
        self.assertEqual([call["kind"] for call in vibe.calls],
                         ["create", "create"])
        self.assertNotEqual(vibe.calls[0]["session"], vibe.calls[1]["session"])
        # ... and it carries the notes as they read now, not the ones it had
        self.assertIn("SECOND VERSION", vibe.calls[1]["prompt"])
        self.assertNotIn("FIRST VERSION", vibe.calls[1]["prompt"])

    def test_a_provider_switch_reads_the_notes_again(self):
        fleet_notes.write_notes(self.store.home, "proj", "BEFORE SWITCH\n")
        current = {"provider": "vibe", "model": "mistral-large-4-0",
                   "effort": "high"}
        vibe = FakeVibe([finished("one"), finished("two")])
        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=lambda project: dict(current),
            runner_factory=lambda role: vibe,
            notes_provider=self.notes_provider)
        conversation = self.store.create_conversation(
            "proj", "session-1", model="mistral-large-4-0", provider="vibe")
        engine.run(conversation["id"], "one")
        self.assertIn("BEFORE SWITCH", vibe.calls[0]["prompt"])

        current.update({"provider": "antigravity", "model": "Gemini Neon (High)"})
        fleet_notes.write_notes(self.store.home, "proj", "AFTER SWITCH\n")
        engine.run(conversation["id"], "two")

        self.assertEqual([call["kind"] for call in vibe.calls],
                         ["create", "create"])
        self.assertIn("AFTER SWITCH", vibe.calls[1]["prompt"])
        self.assertNotIn("BEFORE SWITCH", vibe.calls[1]["prompt"])

    def test_a_broken_notes_lookup_never_kills_chat(self):
        def boom(project):
            raise OSError("the notes directory vanished")

        conversation = self.conversation()
        engine, vibe = self.engine_with_notes([finished("answered")],
                                              notes_provider=boom)
        run = engine.run(conversation["id"], "hello")

        self.assertEqual(run.message["text"], "answered")
        self.assertIn("PREAMBLE proj", vibe.calls[0]["prompt"])
        self.assertNotIn("Fleet Notes", vibe.calls[0]["prompt"])
        self.assertTrue(vibe.calls[0]["prompt"].endswith("hello"))

    def test_no_notes_leaves_the_header_exactly_as_it_was(self):
        conversation = self.conversation()
        engine, vibe = self.engine_with_notes([finished("ok")])
        engine.run(conversation["id"], "hello")
        self.assertEqual(vibe.calls[0]["prompt"], "PREAMBLE proj\n\nhello")


class LiveTurnTest(EngineFixture):
    def test_the_step_counter_is_live_while_the_turn_runs(self):
        conversation = self.conversation()
        seen = []

        def observe(record):
            seen.append(self.board.get(conversation["id"]))

        def three_steps(record):
            return finished("done", steps=3)

        engine, _vibe = self.engine([three_steps], on_call=observe)
        run = engine.run(conversation["id"], "count the steps")
        self.assertFalse(run.message["stopped"])
        self.assertEqual(seen[0]["step"], 0)
        self.assertTrue(seen[0]["thinking"])
        self.assertIsNone(self.board.get(conversation["id"]))

    def test_the_board_is_persisted_at_0600_and_survives_a_restart(self):
        path = self.tmp / "home" / ACTIVE_TURNS_NAME
        board = TurnBoard(path, clock=self.clock, stale_after=600.0)
        board.start("c1")
        board.advance("c1", 3, phase="tool")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
        self.assertEqual(doc["turns"]["c1"]["step"], 3)
        self.assertEqual(doc["turns"]["c1"]["phase"], "tool")
        # a server restart reads it back: the TUI still sees a live turn
        reopened = TurnBoard(path, clock=self.clock, stale_after=600.0)
        entry = reopened.get("c1")
        self.assertIsNotNone(entry)
        self.assertTrue(entry["thinking"])
        self.assertEqual(entry["step"], 3)
        self.assertEqual(turn_view(entry)["step"], 3)
        reopened.finish("c1")
        self.assertIsNone(reopened.get("c1"))
        self.assertEqual(json.loads(path.read_text())["turns"], {})

    def test_stale_entries_are_dropped_on_load(self):
        path = self.tmp / "active_turns.json"
        path.write_text(json.dumps({"turns": {
            "old": {"thinking": True, "step": 4, "started_at": 10.0, "updated": 10.0,
                    "pid": os.getpid()},
            "fresh": {"thinking": True, "step": 1, "started_at": 999.0,
                      "updated": 999.0, "pid": os.getpid()},
        }}))
        board = TurnBoard(path, clock=FakeClock(1000.0), stale_after=60.0)
        self.assertIsNone(board.get("old"))
        self.assertEqual(board.get("fresh")["step"], 1)
        # the orphan is gone from the file too
        self.assertNotIn("old", json.loads(path.read_text())["turns"])

    def test_entries_from_a_dead_server_are_dropped_on_load(self):
        """A crashed server leaves its live turns in active_turns.json; its
        worker threads died with it, so those entries can never finish."""
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        path = self.tmp / "active_turns.json"
        path.write_text(json.dumps({"turns": {
            "orphan": {"thinking": True, "step": 2, "started_at": 999.0,
                       "updated": 999.0, "pid": dead.pid},
            "unowned": {"thinking": True, "step": 1, "started_at": 999.0,
                        "updated": 999.0},
            "mine": {"thinking": True, "step": 1, "started_at": 999.0,
                     "updated": 999.0, "pid": os.getpid()},
        }}))
        board = TurnBoard(path, clock=FakeClock(1000.0), stale_after=600.0)
        self.assertIsNone(board.get("orphan"))
        self.assertIsNone(board.get("unowned"))
        self.assertEqual(board.get("mine")["step"], 1)
        self.assertEqual(sorted(json.loads(path.read_text())["turns"]), ["mine"])

    def test_an_entry_expires_at_read_time(self):
        board = TurnBoard(clock=self.clock, stale_after=60.0)
        board.start("c1")
        board.advance("c1", 2)
        self.assertEqual(board.get("c1")["step"], 2)
        self.clock.advance(61.0)
        self.assertIsNone(board.get("c1"))
        self.assertIsNone(board.view("c1"))
        self.assertNotIn("c1", board)
        self.assertEqual(board.snapshot(), {})

    def test_the_board_ignores_a_missing_or_corrupt_file(self):
        broken = self.tmp / "broken.json"
        broken.write_text("{not json")
        board = TurnBoard(broken, clock=self.clock)
        self.assertEqual(board.snapshot(), {})
        self.assertIsNone(TurnBoard(self.tmp / "missing.json").get("x"))


class FailureTest(EngineFixture):
    def test_a_missing_repository_is_a_409_chat_error(self):
        conversation = self.conversation()
        shutil.rmtree(self.repo)
        engine, _vibe = self.engine([finished("ok")])
        with self.assertRaises(ChatError) as context:
            engine.run(conversation["id"], "go")
        self.assertEqual(context.exception.status, 409)
        self.assertEqual(self.messages(conversation), [])
        self.assertIsNone(self.board.get(conversation["id"]))

    def test_a_failure_before_the_first_answer_keeps_the_users_message(self):
        """The message the human sent is stored at turn start and stays there,
        even when the very first subprocess run fails."""
        conversation = self.conversation()

        def boom(record):
            raise VibeFailure("vibe output unreadable", raw="raw tail")

        engine, _vibe = self.engine([boom])
        with self.assertRaises(VibeFailure):
            engine.run(conversation["id"], "go")
        self.assertEqual(self.roles(conversation), ["user"])
        self.assertEqual(self.messages(conversation)[0]["text"], "go")
        self.assertEqual(self.store.get_conversation(conversation["id"])["user_turns"], 1)


class HelpersTest(unittest.TestCase):
    def test_build_summary_is_bounded_and_keeps_the_recent_context(self):
        messages = [{"role": "user", "text": "u%d" % n} for n in range(20)]
        messages.append({"role": "system", "text": "not part of a summary"})
        summary = build_summary(messages, max_messages=3, max_chars=1000)
        self.assertIn("u17", summary)
        self.assertIn("u19", summary)
        self.assertNotIn("u14", summary)
        self.assertNotIn("not part of a summary", summary)
        long_messages = [{"role": "user", "text": "x" * 5000}]
        self.assertLessEqual(len(build_summary(long_messages, max_chars=100)), 100)

    def test_turn_view_is_none_when_idle(self):
        self.assertIsNone(turn_view(None))
        self.assertEqual(turn_view({"thinking": True, "step": 2})["step"], 2)

    def test_a_config_refuses_nonsense(self):
        for kwargs in ({"runaway_tokens": 0}, {"runaway_tokens": -5},
                       {"runaway_seconds": 0},
                       {"rollover_tokens": 0}, {"empty_continue_cap": 0},
                       {"max_iterations": 0}, {"max_rollovers": -1}):
            with self.assertRaises(ValueError):
                ChatConfig(**kwargs)

    def test_no_runaway_tokens_means_the_guard_scales_with_the_model(self):
        # None is not "no guard": it is "scale the default with the answering
        # model's context window", which the engine resolves per message
        self.assertIsNone(ChatConfig().runaway_tokens)
        self.assertEqual(ChatConfig().guard_tokens(None), 2_000_000)


class ConfirmWaitTest(EngineFixture):
    """A message waiting on the human's y/n is not a runaway message.

    The boss's admin actions park the turn on a plain-words card for up to 600
    seconds. That is the human thinking, so the hidden guard must not count it
    and the runner's hard kill must not fire while the card is pending.
    """

    def test_confirm_wait_time_does_not_trip_the_time_guard(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=10_000, runaway_seconds=60.0)
        engine, vibe = self.engine([finished("done waiting", total=10)],
                                   config=config)
        waits = engine.waits

        def waiting_on_the_human(record):
            # The turn blocks on the card for five minutes, then answers.
            waits.begin(conversation["id"])
            try:
                self.clock.advance(300.0)
                # The runner's own hard kill asks this every poll.
                self.assertTrue(record["budget"]["waiting"]())
            finally:
                waits.end(conversation["id"])
            return finished("done waiting", total=10)

        vibe.results[0] = waiting_on_the_human
        run = engine.run(conversation["id"], "restart the cockpit")
        self.assertFalse(run.message["stopped"])
        self.assertNotIn(GUARD_NOTE.split("after")[0].strip(),
                         run.message["text"])
        self.assertEqual(run.message["text"], "done waiting")
        self.assertEqual(waits.paused(conversation["id"]), 300.0)

    def test_the_same_silence_without_a_card_still_trips_the_guard(self):
        conversation = self.conversation()
        config = ChatConfig(runaway_tokens=10_000, runaway_seconds=60.0)

        def just_slow(record):
            self.clock.advance(300.0)
            return stopped("slow", "turn_limit", total=10)

        engine, _vibe = self.engine([just_slow, finished("never")], config=config)
        run = engine.run(conversation["id"], "take forever")
        self.assertTrue(run.message["stopped"])
        self.assertEqual(engine.waits.paused(conversation["id"]), 0.0)

    def test_the_budget_carries_the_turn_and_its_waiting_flag(self):
        conversation = self.conversation()
        engine, vibe = self.engine([finished("ok", total=5)])
        engine.run(conversation["id"], "hello")
        budget = vibe.calls[0]["budget"]
        self.assertEqual(budget["conversation"], conversation["id"])
        self.assertIs(budget["boss"], False)
        self.assertTrue(callable(budget["waiting"]))
        self.assertFalse(budget["waiting"]())
        engine.waits.begin(conversation["id"])
        self.assertTrue(budget["waiting"]())
        engine.waits.end(conversation["id"])

    def test_a_boss_turn_carries_its_flag_through_a_rollover(self):
        conversation = self.store.create_conversation("proj", "session-boss",
                                                      pinned=True)
        self.store.add_usage(conversation["id"], 150)
        config = ChatConfig(rollover_tokens=140)
        engine, vibe = self.engine([finished("fresh", total=5)], config=config)
        engine.run(conversation["id"], "next part")
        self.assertEqual(vibe.calls[0]["kind"], "create")
        self.assertIs(vibe.calls[0]["budget"]["boss"], True)
        self.assertEqual(vibe.calls[0]["budget"]["conversation"],
                         conversation["id"])


if __name__ == "__main__":
    unittest.main()


class RoleTripleSwitchTest(EngineFixture):
    """A live settings change reaches an existing conversation.

    The session on file belongs to the (provider, model, effort) it was created
    with, so switching any part of the triple -- not just the provider -- starts
    a fresh session with the summary carried over. Otherwise `s` could save
    vibe/deepseek while the conversation kept answering on vibe/mistral-large-4-0
    and the header claimed the new model.
    """

    def setUp(self):
        super().setUp()
        self.current = {"provider": "vibe", "model": "mistral-large-4-0",
                        "effort": "high"}
        self.asked = []

    def engine_with_roles(self, results, fallback=None):
        vibe = FakeVibe(results)
        self.factory = []

        def resolve(project):
            return dict(self.current)

        def runner_factory(role):
            self.factory.append(dict(role))
            return vibe

        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=resolve, runner_factory=runner_factory, fallback=fallback)
        return engine, vibe

    def test_an_intra_provider_model_switch_starts_a_fresh_session(self):
        engine, vibe = self.engine_with_roles([finished("first"), finished("second")])
        conversation = self.store.create_conversation(
            "proj", "session-1", model="mistral-large-4-0", provider="vibe")
        engine.run(conversation["id"], "one")
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual((stored["provider"], stored["model"], stored["effort"]),
                         ("vibe", "mistral-large-4-0", "high"))
        # the settings screen now saves another model on the same provider
        self.current["model"] = "deepseek-v4-1-flash-1017"
        engine.run(conversation["id"], "two")
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        self.assertNotEqual(vibe.calls[0]["session"], vibe.calls[1]["session"])
        # the conversation points at the fresh session, and the transcript says
        # why (one plain-words row, before the answer it explains)
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual(stored["session_id"], vibe.calls[1]["session"])
        self.assertEqual(stored["model"], "deepseek-v4-1-flash-1017")
        self.assertIn(SWITCH_MARKER, [m["text"] for m in
                                      self.messages(conversation)])

    def test_an_effort_switch_starts_a_fresh_session(self):
        engine, vibe = self.engine_with_roles([finished("first"), finished("second")])
        conversation = self.store.create_conversation(
            "proj", "session-1", model="mistral-large-4-0", provider="vibe")
        engine.run(conversation["id"], "one")
        self.current["effort"] = "xhigh"
        engine.run(conversation["id"], "two")
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        self.assertEqual(self.store.get_conversation(conversation["id"])["effort"],
                         "xhigh")

    def test_an_unchanged_triple_resumes_the_same_session(self):
        engine, vibe = self.engine_with_roles([finished("first"), finished("second")])
        conversation = self.store.create_conversation(
            "proj", "session-1", model="mistral-large-4-0", provider="vibe")
        engine.run(conversation["id"], "one")
        engine.run(conversation["id"], "two")
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "resume"])
        self.assertEqual(vibe.calls[0]["session"], vibe.calls[1]["session"])
        self.assertNotIn(SWITCH_MARKER, [m["text"] for m in
                                         self.messages(conversation)])

    def test_a_provider_switch_still_starts_a_fresh_session(self):
        self.current = {"provider": "antigravity",
                        "model": "Gemini Neon (High)", "effort": "high"}
        engine, vibe = self.engine_with_roles([finished("first"), finished("second")])
        conversation = self.store.create_conversation(
            "proj", "session-1", model="Gemini Neon (High)",
            provider="antigravity")
        engine.run(conversation["id"], "one")
        self.current = {"provider": "vibe", "model": "mistral-large-4-0",
                        "effort": "high"}
        engine.run(conversation["id"], "two")
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        self.assertEqual(self.store.get_conversation(conversation["id"])["model"],
                         "mistral-large-4-0")

    def test_a_fallback_is_recorded_on_the_conversation(self):
        def boom(record):
            raise VibeFailure("vibe is unavailable or out of quota")

        engine, vibe = self.engine_with_roles(
            [boom, finished("answered")],
            fallback={"provider": "vibe", "model": "mistral-large-4-0",
                      "effort": "high"})
        conversation = self.store.create_conversation(
            "proj", "session-1", model="deepseek-v4-1-flash-1017", provider="vibe")
        engine.run(conversation["id"], "one")
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual((stored["provider"], stored["model"]),
                         ("vibe", "mistral-large-4-0"))
        self.assertIs(stored["fallback"], True)
        self.assertIn("Mistral", [m["text"] for m in self.messages(conversation)][1])


class ReadOnlyPlannerTest(unittest.TestCase):
    """The header a project's boss gets, and the one the admin boss always gets.

    Every AI serves every role now (``READ_ONLY_PLANNER_PROVIDERS`` is empty),
    so a project boss on Claude is a boss like any other: it answers on Claude
    and gets the coding header. The ``plan_preamble`` hook is still reachable
    for a provider the catalog marks read-only, which these tests mark
    themselves rather than relying on a shipped one.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="planner-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("sandbox", str(self.repo), None, "local")
        self.store.add_project("agent-orchestrator", str(self.repo), None, "local")
        self.mistral = FakeVibe([finished("from mistral"), finished("from mistral")])
        self.claude = FakeVibe([finished("planned it"), finished("planned it")])
        self.claude.provider = "claude"
        self.claude.read_only = True

    def engine(self, roles, fallback=None):
        """A chat whose boss role comes from ``roles`` per project."""

        def factory(chosen):
            return self.claude if chosen["provider"] == "claude" else self.mistral

        return ChatEngine(
            store=self.store, vibe=self.mistral,
            turns_dir=str(self.tmp / "turns"),
            preamble=lambda name, repo, is_boss=False: "CODING %s" % name,
            plan_preamble=lambda name, repo: "PLANNING %s" % name,
            config=ChatConfig(), board=TurnBoard(), clock=FakeClock(),
            resolve=lambda project: roles.get(project),
            runner_factory=factory, fallback=fallback)

    def conversation(self, project="sandbox", pinned=False):
        return self.store.create_conversation(project, "session-1", pinned=pinned)

    def test_a_claude_project_conversation_runs_on_claude_with_the_coding_header(
            self):
        conversation = self.conversation()
        self.engine({"sandbox": {"provider": "claude", "model": "sonnet",
                                 "effort": "medium"}}).run(conversation["id"], "plan")
        # Claude is no more read-only than the other two: the coding header,
        # and Claude itself answering rather than a Mistral fallback.
        prompt = self.claude.calls[0]["prompt"]
        self.assertIn("CODING sandbox", prompt)
        self.assertNotIn("PLANNING", prompt)
        self.assertEqual([call["kind"] for call in self.claude.calls], ["create"])
        self.assertEqual(self.mistral.calls, [])
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual((stored["provider"], stored["model"]), ("claude", "sonnet"))

    def test_any_other_provider_keeps_the_coding_header(self):
        conversation = self.conversation()
        self.engine({"sandbox": {"provider": "antigravity",
                                 "model": "Gemini Neon (High)",
                                 "effort": "high"}}).run(conversation["id"], "queue")
        self.assertIn("CODING sandbox", self.mistral.calls[0]["prompt"])
        self.assertEqual(self.claude.calls, [])

    def test_the_pinned_admin_boss_follows_the_settings_onto_claude(self):
        conversation = self.conversation(project="agent-orchestrator", pinned=True)
        boss = {"provider": "claude", "model": "opus", "effort": "high"}
        self.engine({"agent-orchestrator": dict(boss)}).run(
            conversation["id"], "admin work")
        # the admin boss runs on what settings name, on the coding header: the
        # admin preamble is not a planner's
        self.assertEqual(self.mistral.calls, [])
        self.assertEqual(len(self.claude.calls), 1)
        self.assertIn("CODING agent-orchestrator", self.claude.calls[0]["prompt"])
        stored = self.store.get_conversation(conversation["id"])
        self.assertEqual((stored["provider"], stored["model"]), ("claude", "opus"))

    def test_the_header_chooser_ignores_the_planner_for_the_admin_boss(self):
        engine = self.engine({})
        planner = {"provider": "claude", "model": "sonnet", "effort": "medium"}
        # no shipped provider is a read-only planner, so a project boss on
        # Claude keeps the coding header
        self.assertEqual(engine._header("p", "/repo", False, planner), "CODING p")
        # the hook itself still frames a provider the catalog marks read-only
        with mock.patch.object(fleet_cockpit_chat, "is_read_only_planner",
                               lambda provider: provider == "claude"):
            self.assertEqual(engine._header("p", "/repo", False, planner), "PLANNING p")
            # ... and never the pinned admin boss, whose turn has admin powers
            self.assertEqual(engine._header("p", "/repo", True, planner), "CODING p")
        self.assertEqual(engine._header("p", "/repo", False, None), "CODING p")

    def test_without_a_plan_header_a_planner_keeps_the_coding_one(self):
        engine = self.engine({"sandbox": {"provider": "claude", "model": "sonnet",
                                          "effort": "medium"}})
        engine.plan_preamble = None
        conversation = self.conversation()
        with mock.patch.object(fleet_cockpit_chat, "is_read_only_planner",
                               lambda provider: provider == "claude"):
            engine.run(conversation["id"], "plan")
        self.assertIn("CODING sandbox", self.claude.calls[0]["prompt"])


# A broken reject example printed next to a valid pass: the pass is only what a
# fixed answer would look like, so none of these may be read as a pass.
MALFORMED_REJECT_WITH_PASS = (
    '{"verdict": "reject", "reason": "line1\nline2"}\n{"verdict": "pass"}',
    '{"verdict": "reject", "reason": "bad "quote""}\n{"verdict": "pass"}',
    '{"verdict": "reject", "reason": "bad"\n{"verdict": "pass"}',
    "{'verdict': 'reject', 'reason': 'bad'}\n{\"verdict\": \"pass\"}",
    '{"verdict": "reject", "reason": "bad",}\n{"verdict": "pass"}',
)
# A verdict value outside pass/reject, next to a pass, is not a pass either.
NON_CANONICAL_WITH_PASS = (
    '{"verdict": "rejected", "reason": "x"}\n{"verdict": "pass"}',
    '{"verdict": "fail"}\n{"verdict": "pass"}',
    '{"verdict": "failed"}\n{"verdict": "pass"}',
    '{"verdict": "no"}\n{"verdict": "pass"}',
    '{"verdict": "error"}\n{"verdict": "pass"}',
    '{"verdict": "retry"}\n{"verdict": "pass"}',
    '{"verdict": "maybe"}\n{"verdict": "pass"}',
    '{"verdict": "escalate", "reason": "cannot judge"}\n{"verdict": "pass"}',
)
# A pass that carries another verdict inside itself, however deeply: in a list
# of dicts, in a list of lists, and under a sibling key a duplicate overwrites.
NESTED_PASS_OBJECTS = (
    '{"verdict":"pass","findings":[{"detail":{"verdict":"reject"}}]}',
    '{"verdict":"pass","x":[[{"verdict":"reject"}]]}',
    '{"verdict":"pass","findings":{"verdict":"reject"},"findings":[]}',
)
# An agreeing marker in the prose says exactly what the JSON says, so it must
# not stop a pass -- in every shape a reviewer writes one.
AGREEING_MARKERS_WITH_PASS = (
    'Verdict: pass\n{"verdict": "pass", "reason": "ok"}',
    '**Verdict:** pass\n{"verdict": "pass"}',
    'verdict = "pass"\n{"verdict": "pass"}',
    'Summary: "verdict": "pass"\n{"verdict": "pass"}',
    'Verdict: **pass**\n{"verdict": "pass"}',
    'Verdict: pass\n{"verdict": "pass"}\n{"verdict": "pass"}',
    'Verdict: **Pass**\n{"verdict": "pass"}',
    '**Verdict:** Pass\n{"verdict": "pass"}',
    '| Verdict | Pass |\n{"verdict": "pass"}',
    'Verdict: \u201cpass\u201d\n{"verdict": "pass"}',
    # A passing review's own prose says "rejected" and "error" about the code it
    # read, never about the verdict, so it keeps the pass.
    'Verdict: pass\nVerified invalid input is rejected and returns error cleanly\n'
    '{"verdict": "pass"}',
)
# A negative or non-pass marker outside the JSON still means the reviewer did
# not simply pass, however clean the JSON object is.
NEGATIVE_MARKERS_WITH_PASS = (
    'Verdict: reject\n{"verdict": "pass"}',
    '**Verdict:** reject\n{"verdict": "pass"}',
    'Verdict: fail\n{"verdict": "pass"}',
    'Verdict: no\n{"verdict": "pass"}',
    'Verdict: not pass\n{"verdict": "pass"}',
    'Verdict: escalate\n{"verdict": "pass"}',
    '"verdict": "reject"\n{"verdict": "pass"}',
    "{'verdict': 'reject'}\n{\"verdict\": \"pass\"}",
    '"verdict": "rejected"\n{"verdict": "pass"}',
    '"verdict": "fail"\n{"verdict": "pass"}',
    '"verdict": "maybe"\n{"verdict": "pass"}',
    '"verdict": "escalate"\n{"verdict": "pass"}',
    '"verdict": "retry"\n{"verdict": "pass"}',
    '"verdict": "error"\n{"verdict": "pass"}',
    '"verdict": "no"\n{"verdict": "pass"}',
    # However a reviewer spells it, quotes it or lays it out -- with markdown
    # emphasis, curly quotes, backticks, another separator, or as a bare line of
    # its own -- a negative verdict beside the pass JSON is never a pass.
    '**Verdict:** Reject\n{"verdict": "pass"}',
    '**Verdict**: Reject\n{"verdict": "pass"}',
    'Verdict: **Reject**\n{"verdict": "pass"}',
    '**Verdict:**\nReject\n{"verdict": "pass"}',
    # Underscore emphasis counts exactly like asterisks, around the label as
    # well as the value: '_' is a word character, so the label may not demand a
    # word boundary next to it.
    '__Verdict__: Reject\n{"verdict": "pass"}',
    '__Verdict:__ Reject\n{"verdict": "pass"}',
    '_Verdict_: Reject\n{"verdict": "pass"}',
    'Verdict__: reject\n{"verdict": "pass"}',
    '\u201cverdict\u201d: \u201creject\u201d\n{"verdict": "pass"}',
    '{\u201cverdict\u201d: \u201creject\u201d, \u201creason\u201d: \u201cbad\u201d}\n{"verdict": "pass"}',
    '\u2018verdict\u2019: \u2018reject\u2019\n{"verdict": "pass"}',
    'Verdict: \u201creject\u201d\n{"verdict": "pass"}',
    '`verdict`: reject\n{"verdict": "pass"}',
    'Verdict - Reject\n{"verdict": "pass"}',
    'Verdict \u2014 Reject\n{"verdict": "pass"}',
    'Verdict -> Reject\n{"verdict": "pass"}',
    'Verdict is reject\n{"verdict": "pass"}',
    'Verdict: changes requested\n{"verdict": "pass"}',
    'Verdict: needs work\n{"verdict": "pass"}',
    '| Verdict | Reject |\n{"verdict": "pass"}',
    'Decision: reject\n{"verdict": "pass"}',
    '**REJECT**\n{"verdict": "pass"}',
    '### REJECTED\n{"verdict": "pass"}',
    'Verdict: \u274c\n{"verdict": "pass"}',
)


class ReviewVerdictParseTest(unittest.TestCase):
    """A reviewer's verdict is only read from top-level JSON, and a reject wins.

    A ``{"verdict": "pass"}`` nested inside an already-parsed object, or a
    second conflicting top-level verdict after a reject, must never turn a
    rejection into a pass.
    """

    def test_a_nested_pass_does_not_override_the_outer_reject(self):
        verdict, reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict":"reject","reason":"x","example":{"verdict":"pass"}}')
        self.assertEqual(verdict, "reject")
        self.assertEqual(reason, "x")

    def test_a_second_conflicting_top_level_pass_does_not_override_a_reject(self):
        verdict, reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict":"reject","reason":"bad"}\nIf fixed I would answer {"verdict":"pass"}')
        self.assertNotEqual(verdict, "pass")
        self.assertEqual(verdict, "reject")
        self.assertEqual(reason, "bad")

    def test_a_pass_nested_in_a_non_verdict_wrapper_is_not_a_top_level_verdict(self):
        verdict, _reason = fleet_cockpit_chat._parse_review_verdict(
            '{"note":"example","inner":{"verdict":"pass"}}')
        self.assertEqual(verdict, "error")

    def test_conflicting_verdicts_without_a_reason_still_reject(self):
        verdict, reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict":"reject"}\n{"verdict":"pass","reason":""}')
        self.assertEqual(verdict, "reject")
        self.assertEqual(reason, "conflicting verdicts in reviewer output")

    def test_verdict_is_normalized_before_being_returned(self):
        verdict, reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict":" Reject ","reason":"x"}')
        self.assertEqual((verdict, reason), ("reject", "x"))
        verdict, _reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict":"PASS "}')
        self.assertEqual(verdict, "pass")

    def test_a_single_verdict_still_parses(self):
        pass_cases = [
            '{"verdict":"pass"}',
            '```json\n{"verdict": "pass", "reason": ""}\n```',
            'thinking...\n{"verdict":"pass"}\nDone.\n',
            '{"verdict":"pass"}\n{"tokens": 1234, "cost": {"usd": 0.4}}\n',
        ]
        for text in pass_cases:
            with self.subTest(text=text[:40]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "pass")
        reject_cases = [
            ('{"verdict": "reject", "reason": "bad {x} in line 3"}', "bad {x} in line 3"),
            ('```json\n{"verdict": "reject", "reason": "x } y"}\n```', "x } y"),
            ('{"verdict":"reject","reason":"first"}\nthen\n{"verdict":"reject","reason":"second"}',
             "second"),
        ]
        for text, reason in reject_cases:
            with self.subTest(text=text[:40]):
                verdict, got = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual((verdict, got), ("reject", reason))

    def test_prose_without_a_verdict_is_an_error(self):
        for text in ("", "I cannot say LGTM because of a bug.", '{"verdict": "maybe"}',
                     '{"note": "no verdict here"}'):
            with self.subTest(text=text[:30]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "error")

    def test_a_broken_reject_beside_a_pass_is_an_error(self):
        for text in MALFORMED_REJECT_WITH_PASS + NON_CANONICAL_WITH_PASS:
            with self.subTest(text=text[:50]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "error")

    def test_a_duplicated_verdict_key_never_passes(self):
        verdict, _reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict": "reject", "reason": "bad", "verdict": "pass"}')
        self.assertEqual(verdict, "error")
        verdict, _reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict": "pass", "verdict": "reject"}')
        self.assertNotEqual(verdict, "pass")

    def test_a_verdict_nested_inside_the_pass_object_is_an_error(self):
        for text in NESTED_PASS_OBJECTS:
            with self.subTest(text=text[:50]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "error")

    def test_two_agreeing_passes_still_pass(self):
        verdict, _reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict": "pass"}\n{"verdict": "pass"}')
        self.assertEqual(verdict, "pass")

    def test_an_agreeing_marker_outside_the_json_still_passes(self):
        for text in AGREEING_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "pass")

    def test_a_non_pass_marker_outside_the_json_is_an_error(self):
        for text in NEGATIVE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "error")

    def test_a_clean_lone_pass_keeps_parsing(self):
        for text in ('thinking...\n{"verdict":"pass"}\nDone.\n',
                     '{"verdict":"pass"}\n{"tokens": 1234}'):
            with self.subTest(text=text[:40]):
                verdict, _reason = fleet_cockpit_chat._parse_review_verdict(text)
                self.assertEqual(verdict, "pass")

    def test_a_clean_lone_reject_keeps_its_empty_reason(self):
        verdict, reason = fleet_cockpit_chat._parse_review_verdict('{"verdict": "reject"}')
        self.assertEqual((verdict, reason), ("reject", ""))

    def test_a_real_conflict_still_names_the_conflict(self):
        verdict, reason = fleet_cockpit_chat._parse_review_verdict(
            '{"verdict": "reject"}\n{"verdict": "pass"}')
        self.assertEqual((verdict, reason), ("reject", "conflicting verdicts in reviewer output"))


class MachineNameTest(EngineFixture):
    """A turn says the readable machine name, never the kernel's host name."""

    def test_the_host_names_fold_onto_the_runner_names(self):
        import fleet_cockpit_chat
        readable = fleet_cockpit_chat.readable_machine
        self.assertEqual(readable("openclaw-server"), "worker1")
        self.assertEqual(readable("oracle-worker-1"), "worker1")
        self.assertEqual(readable("oracle-main-fleet"), "oracle-main")
        self.assertEqual(readable("vivobook"), "vivobook")
        self.assertEqual(readable("mini-mac"), "mini-mac")
        self.assertEqual(readable(None), "")

    def test_a_board_built_for_a_cockpit_host_reports_it_readably(self):
        board = TurnBoard(clock=self.clock, machine="oracle-worker-1")
        self.assertEqual(board.machine, "worker1")
        board.start("c1", role="boss", provider="vibe",
                    model="mistral-large-4-0")
        self.assertEqual(board.agents("c1")[0]["machine"], "worker1")

    def test_a_turn_started_by_the_engine_uses_the_board_machine(self):
        board = TurnBoard(clock=self.clock, machine="oracle-main-fleet")
        self.board = board
        conversation = self.conversation()
        engine, _vibe = self.engine([finished("done")])
        engine.run(conversation["id"], "hello")
        agent = board.agents(conversation["id"])[0]
        self.assertEqual(agent["machine"], "oracle-main")
        self.assertNotIn("oracle-main-fleet", agent["machine"])


class ReviewFixRoundFailureTest(unittest.TestCase):
    """Issue #47: the review gate's single fix round runs before the first
    answer is stored, so a fix round that cannot start used to take the reply
    the model had already produced -- and the usage it spent -- with it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo)
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.turns = self.tmp / "turns"
        self.board = TurnBoard(clock=FakeClock())

    def engine(self, results, reviewer):
        vibe = FakeVibe(results)
        engine = ChatEngine(
            store=self.store, vibe=vibe, turns_dir=str(self.turns),
            config=ChatConfig(), board=self.board, code_reviewer=reviewer)
        return engine, vibe

    def conversation(self):
        return self.store.create_conversation("proj", "session-1")

    def messages(self, conversation):
        return self.store.read_messages(conversation["id"])

    def test_a_fix_round_that_cannot_start_keeps_the_first_answer_and_usage(self):
        conversation = self.conversation()
        error = ProviderUnavailableError("antigravity", "signed out")
        engine, vibe = self.engine(
            [editing_run("x = 2\n", "Updated app.py, all done."),
             failing_run(error)],
            lambda **kwargs: {"verdict": "reject",
                              "reason": "missing bounds check",
                              "reviewer": "claude/sonnet"})

        with self.assertRaises(ProviderUnavailableError) as caught:
            engine.run(conversation["id"], "change x to 2")

        # The fix round really was attempted on the conversation's session...
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "resume"])
        # ... and its failure still surfaces, naming the provider that died.
        self.assertEqual(caught.exception.provider, "antigravity")

        # The answer the model already gave is not lost, and neither is its
        # usage: both are in the transcript a reread shows. The review did not
        # pass, though, so the transcript does not end in the model's "done":
        # the notice every other unpassed exit writes goes in front of the
        # answer, with the reviewer's own reason and the round that never
        # began.
        messages = self.messages(conversation)
        self.assertEqual([message["role"] for message in messages],
                         ["user", "system", "assistant"])
        notice = messages[1]["text"]
        self.assertTrue(notice.startswith("Not done yet"), notice)
        self.assertIn("claude/sonnet: missing bounds check", notice)
        self.assertIn("fix round could not start", notice)
        self.assertTrue(messages[2]["text"].startswith(notice), messages[2]["text"])
        self.assertIn("Updated app.py, all done.", messages[2]["text"])
        self.assertEqual(messages[2]["usage"]["total_tokens"], 120)
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["total_tokens"], 120)
        self.assertEqual(entry["session_tokens"], 120)

        # The code was never reviewed: the baseline stays on file, so a later
        # turn still cannot claim done.
        self.assertTrue(engine._pending_reviews.get(conversation["id"]))

    def test_a_fix_round_that_succeeds_stores_one_answer_and_one_spend(self):
        conversation = self.conversation()
        verdicts = [
            {"verdict": "reject", "reason": "missing bounds check",
             "reviewer": "claude/sonnet"},
            {"verdict": "pass", "reason": "", "reviewer": "claude/sonnet"},
        ]
        engine, vibe = self.engine(
            [editing_run("x = 2\n", "Updated app.py, all done.", total=120),
             editing_run("x = max(0, 2)\n", "Fixed the bounds check.", total=80)],
            lambda **kwargs: verdicts.pop(0))

        run = engine.run(conversation["id"], "change x to 2")

        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "resume"])
        # One user row, one assistant row: the fix round extends the answer
        # instead of appending a second copy of it.
        messages = self.messages(conversation)
        self.assertEqual([message["role"] for message in messages],
                         ["user", "assistant"])
        self.assertIn("Fixed the bounds check.", messages[1]["text"])
        self.assertIn("Reviewed by claude/sonnet: passed.", messages[1]["text"])
        self.assertFalse(run.review_failed)
        # Both rounds were charged, once each.
        self.assertEqual(
            self.store.get_conversation(conversation["id"])["total_tokens"], 200)

    def test_a_store_error_on_notice_never_hides_fix_round_failure(self):
        conversation = self.conversation()
        error = ProviderUnavailableError("antigravity", "signed out")
        engine, _vibe = self.engine(
            [editing_run("x = 2\n", "Updated app.py, all done."),
             failing_run(error)],
            lambda **kwargs: {"verdict": "reject",
                              "reason": "missing bounds check",
                              "reviewer": "claude/sonnet"})

        real_append = self.store.append_message

        def append(conversation_id, role, text, *args, **kwargs):
            if role == "system":
                raise OSError("disk full")
            return real_append(conversation_id, role, text, *args, **kwargs)

        self.store.append_message = append

        # The store blowing up on the notice cannot swallow the provider's
        # failure, which is the error the human has to see.
        with self.assertRaises(ProviderUnavailableError) as caught:
            engine.run(conversation["id"], "change x to 2")
        self.assertEqual(caught.exception.provider, "antigravity")

        # Nor can it cost the first answer: the notice is folded into it, so
        # the transcript has one user row and one assistant row carrying both.
        messages = self.messages(conversation)
        self.assertEqual([message["role"] for message in messages],
                         ["user", "assistant"])
        self.assertIn("Not done yet", messages[1]["text"])
        self.assertIn("Updated app.py, all done.", messages[1]["text"])
        self.assertEqual(
            self.store.get_conversation(conversation["id"])["total_tokens"], 120)


class RepoCodeSignatureTest(unittest.TestCase):
    """The review gate's snapshot sees an edit anywhere in an untracked file.

    ``repo_code_signature`` used to hash only the first 256 KiB of an untracked
    file and to leave its size out of the snapshot, so an edit past that cut
    left the signature -- and the review gate -- thinking nothing had changed.
    """

    #: Comfortably past the old 262144-byte cut.
    BODY = 400 * 1024

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="signature-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"],
                       check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email",
                        "t@e.invalid"], check=True)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"],
                       check=True)

    def untracked(self, name="notes.txt"):
        """A fresh untracked file of ``BODY`` bytes, all of them identical."""
        path = self.repo / name
        path.write_bytes(b"a" * self.BODY)
        return path

    @staticmethod
    def edit_past_the_cut(path):
        """One byte, 300 KiB in: the file keeps its size, only its tail moves."""
        with open(path, "r+b") as handle:
            handle.seek(300 * 1024)
            handle.write(b"Z")

    def test_an_edit_past_the_first_256_kib_changes_the_signature(self):
        path = self.untracked()
        before = fleet_cockpit_chat.repo_code_signature(str(self.repo))
        self.assertIsNotNone(before)

        self.edit_past_the_cut(path)
        self.assertEqual(path.stat().st_size, self.BODY)

        after = fleet_cockpit_chat.repo_code_signature(str(self.repo))
        self.assertNotEqual(before["sig"], after["sig"])
        self.assertNotEqual(before["untracked_hashes"]["notes.txt"],
                            after["untracked_hashes"]["notes.txt"])

    def test_the_untracked_digest_covers_the_whole_file(self):
        path = self.untracked()
        snapshot = fleet_cockpit_chat.repo_code_signature(str(self.repo))
        self.assertEqual(snapshot["untracked_hashes"]["notes.txt"],
                         hashlib.sha256(path.read_bytes()).hexdigest())

    def test_a_preexisting_large_untracked_file_is_not_reviewed_until_edited(self):
        path = self.untracked()
        before = fleet_cockpit_chat.repo_code_signature(str(self.repo))

        entries, error = fleet_cockpit_chat.repo_diff_files_for_review(
            str(self.repo), before)
        self.assertEqual(error, "")
        self.assertEqual([rel for rel, _text in entries], [])

        self.edit_past_the_cut(path)
        entries, error = fleet_cockpit_chat.repo_diff_files_for_review(
            str(self.repo), before)
        self.assertEqual(error, "")
        self.assertEqual([rel for rel, _text in entries], ["notes.txt"])


def git_in(repo, *args):
    """Run one git argv in ``repo`` and return its stripped stdout."""
    proc = subprocess.run(["git", "-C", str(repo)] + list(args),
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def commit_file(repo, name, body, message):
    """Commit one new file in ``repo`` with the test's own identity."""
    path = Path(repo) / name
    path.write_text(body, encoding="utf-8")
    git_in(repo, "add", name)
    git_in(repo, "-c", "user.name=Me", "-c", "user.email=me@e.invalid",
           "commit", "-q", "-m", message)
    return git_in(repo, "rev-parse", "HEAD")


def fork_checkout(root):
    """A fork checkout: a stale ``origin/main``, a newer ``upstream/main``.

    Mirrors a real fork (``hami`` and friends): ``origin`` is the user's own
    fork, so ``origin/main`` sits three upstream commits behind
    ``upstream/main``. ``upstream`` is fetched, so both are remote tracking
    refs of the checkout.
    """
    root = Path(root)
    seed = root / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    git_in(seed, "config", "user.name", "Seed")
    git_in(seed, "config", "user.email", "seed@e.invalid")
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    git_in(seed, "add", "app.py")
    git_in(seed, "commit", "-q", "-m", "init")

    origin = root / "origin.git"
    upstream = root / "upstream.git"
    for bare in (origin, upstream):
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)],
                       check=True, capture_output=True)
    pusher = root / "upstream-work"
    subprocess.run(["git", "clone", "-q", str(upstream), str(pusher)],
                   check=True, capture_output=True)
    for index in (1, 2, 3):
        commit_file(pusher, "upstream%d.txt" % index, "u%d\n" % index,
                    "upstream change %d" % index)
    git_in(pusher, "push", "-q", "origin", "main")

    repo = root / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)],
                   check=True, capture_output=True)
    git_in(repo, "config", "user.name", "Me")
    git_in(repo, "config", "user.email", "me@e.invalid")
    git_in(repo, "remote", "add", "upstream", str(upstream))
    git_in(repo, "fetch", "-q", "upstream")
    return repo


def trunk_checkout(root):
    """A checkout whose remote's default branch is neither main nor master.

    ``origin``'s only branch is ``trunk``, so neither ``origin/main`` nor
    ``origin/master`` exists and only ``refs/remotes/origin/HEAD`` names the
    integration branch.
    """
    root = Path(root)
    seed = root / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(seed)], check=True)
    git_in(seed, "config", "user.name", "Seed")
    git_in(seed, "config", "user.email", "seed@e.invalid")
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    git_in(seed, "add", "app.py")
    git_in(seed, "commit", "-q", "-m", "init")

    origin = root / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)],
                   check=True, capture_output=True)
    repo = root / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)],
                   check=True, capture_output=True)
    git_in(repo, "config", "user.name", "Me")
    git_in(repo, "config", "user.email", "me@e.invalid")
    return repo


class ForkReviewBaseTest(unittest.TestCase):
    """A fork's ``origin/main`` is the user's own fork, often far behind
    ``upstream/main``: a review must be based on the closest remote tracking
    ref, never on the stale fork tip that would drag other people's upstream
    commits into the job's diff."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = fork_checkout(self.tmp)
        self.upstream = git_in(self.repo, "rev-parse", "upstream/main")
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.turns = self.tmp / "turns"
        self.reviews = fleet_cockpit_admin.CodeReviewStore(
            self.tmp / "code-reviews.json")

    # -- fixtures ----------------------------------------------------------

    def job_commit(self, name="job.py", body="print('job')\n", message="job work"):
        """One commit of the job's own, on top of a fresh ``upstream/main``."""
        git_in(self.repo, "checkout", "-q", "-b", "job", "upstream/main")
        return commit_file(self.repo, name, body, message)

    def engine(self, script, reviewer):
        engine = ChatEngine(
            store=self.store, vibe=FakeVibe([script]), turns_dir=str(self.turns),
            config=ChatConfig(), board=TurnBoard(clock=FakeClock()),
            code_reviewer=reviewer, review_store=self.reviews)
        return engine

    def conversation(self, session="session-1"):
        return self.store.create_conversation("proj", session)

    def transcript(self, conversation):
        return "\n".join(message["text"]
                         for message in self.store.read_messages(conversation["id"]))

    def reviewing_critic(self, seen):
        """A critic that records exactly what it was asked to review."""
        def reviewer(**kwargs):
            entries, error = fleet_cockpit_chat.repo_diff_files_for_review(
                kwargs["repo"], kwargs["before_head"])
            seen.append({"paths": [rel for rel, _text in entries],
                         "error": error,
                         "diff": "\n".join(text for _rel, text in entries)})
            return {"verdict": "pass", "reason": "", "reviewer": "claude/sonnet",
                    "chunks": 1, "integrated": False}
        return reviewer

    # -- the closest remote-ref base --------------------------------------

    def test_the_review_base_is_the_closest_remote_ref_not_the_stale_fork(self):
        sha = self.job_commit()
        self.assertEqual(
            fleet_cockpit_chat.resolve_commit_review_base(str(self.repo), sha),
            self.upstream)

    def test_cross_model_review_commit_diffs_only_the_job_commit(self):
        sha = self.job_commit()
        prompts = []

        def run_cmd(argv, **kwargs):
            prompts.append(kwargs.get("input") or "")
            return mock.Mock(returncode=0, stderr="",
                             stdout='{"verdict": "pass", "reason": ""}\n')

        result = fleet_cockpit_chat.cross_model_review_commit(
            str(self.repo), sha=sha,
            writer_role={"provider": "vibe", "model": "mistral-large-4-0"},
            run_cmd=run_cmd, max_chars=1000000)

        self.assertEqual(result["verdict"], "pass")
        # The base is upstream/main: diffing from the stale origin/main would
        # put every upstream commit in front of the reviewer.
        self.assertEqual(result["base"], self.upstream)
        reviewed = "\n".join(prompts)
        self.assertIn("job.py", reviewed)
        self.assertNotIn("upstream1.txt", reviewed)
        self.assertNotIn("upstream2.txt", reviewed)

    # -- a commit already on an integration ref has no base ---------------

    def test_a_commit_already_on_upstream_has_no_review_base(self):
        # upstream/main is itself an integration ref, so the base is empty:
        # falling through to the stale origin/main would put every earlier
        # upstream commit in front of the reviewer.
        self.assertEqual(
            fleet_cockpit_chat.resolve_commit_review_base(
                str(self.repo), self.upstream), "")
        prompts = []

        def run_cmd(argv, **kwargs):
            prompts.append(kwargs.get("input") or "")
            return mock.Mock(returncode=0, stderr="",
                             stdout='{"verdict": "pass", "reason": ""}\n')

        result = fleet_cockpit_chat.cross_model_review_commit(
            str(self.repo), sha=self.upstream,
            writer_role={"provider": "vibe", "model": "mistral-large-4-0"},
            run_cmd=run_cmd, max_chars=1000000)

        self.assertEqual(result["verdict"], "pass")
        # The caller falls back to upstream/main^: exactly one upstream commit.
        self.assertEqual(result["base"],
                         git_in(self.repo, "rev-parse", "upstream/main^"))
        reviewed = "\n".join(prompts)
        self.assertIn("upstream3.txt", reviewed)
        self.assertNotIn("upstream1.txt", reviewed)
        self.assertNotIn("upstream2.txt", reviewed)

    def test_a_pushed_commit_with_a_stale_master_has_no_review_base(self):
        # Two commits of the job's own, both already on origin/main.
        first = commit_file(self.repo, "pushed1.py", "print('one')\n",
                            "pushed one")
        pushed = commit_file(self.repo, "pushed2.py", "print('two')\n",
                             "pushed two")
        git_in(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        git_in(self.repo, "fetch", "-q", "origin")
        self.assertEqual(git_in(self.repo, "rev-parse", "origin/main"), pushed)
        # A stale origin/master an older fetch may have left behind, pointing
        # at an ancestor of the pushed work. Its merge-base with `pushed` is
        # that ancestor rather than `pushed^`, so falling through to it would
        # widen the review to both pushed commits.
        stale = git_in(self.repo, "rev-parse", "origin/main~2")
        git_in(self.repo, "update-ref", "refs/remotes/origin/master", stale)
        self.assertIn(
            stale,
            fleet_cockpit_chat.integration_remote_commit_shas(str(self.repo)))
        self.assertEqual(git_in(self.repo, "merge-base", stale, pushed), stale)
        self.assertEqual(git_in(self.repo, "rev-parse", pushed + "^"), first)

        self.assertEqual(
            fleet_cockpit_chat.resolve_commit_review_base(str(self.repo), pushed),
            "")
        prompts = []

        def run_cmd(argv, **kwargs):
            prompts.append(kwargs.get("input") or "")
            return mock.Mock(returncode=0, stderr="",
                             stdout='{"verdict": "pass", "reason": ""}\n')

        result = fleet_cockpit_chat.cross_model_review_commit(
            str(self.repo), sha=pushed,
            writer_role={"provider": "vibe", "model": "mistral-large-4-0"},
            run_cmd=run_cmd, max_chars=1000000)

        self.assertEqual(result["verdict"], "pass")
        # The caller falls back to the commit's first parent, never the stale
        # origin/master merge-base that would pull the earlier push in.
        self.assertEqual(result["base"], first)
        reviewed = "\n".join(prompts)
        self.assertIn("pushed2.py", reviewed)
        self.assertNotIn("pushed1.py", reviewed)
        self.assertNotIn("upstream3.txt", reviewed)

    # -- a pushed feature branch is never a base --------------------------

    def test_a_pushed_feature_branch_never_becomes_the_review_base(self):
        first = self.job_commit()
        git_in(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature")
        git_in(self.repo, "fetch", "-q", "origin")
        # A stray remote tracking ref of the job's own first commit, written
        # the way a fetch or a push of a throwaway branch would.
        git_in(self.repo, "update-ref", "refs/remotes/origin/x", first)
        second = commit_file(self.repo, "later.py", "print('later')\n",
                             "later work")

        # A pushed feature-branch commit is not an integration base, so both
        # commits are still reviewed against upstream/main.
        self.assertEqual(
            fleet_cockpit_chat.resolve_commit_review_base(str(self.repo), second),
            self.upstream)
        self.assertEqual(
            fleet_cockpit_chat.resolve_commit_review_base(str(self.repo), first),
            self.upstream)
        self.assertEqual(
            fleet_cockpit_chat.integration_remote_commit_shas(str(self.repo)),
            [git_in(self.repo, "rev-parse", "origin/main"), self.upstream])

    def test_a_commit_after_a_pushed_one_is_reviewed_from_upstream(self):
        self.job_commit()
        git_in(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature")
        git_in(self.repo, "fetch", "-q", "origin")
        second = commit_file(self.repo, "later.py", "print('later')\n",
                             "later work")
        prompts = []

        def run_cmd(argv, **kwargs):
            prompts.append(kwargs.get("input") or "")
            return mock.Mock(returncode=0, stderr="",
                             stdout='{"verdict": "pass", "reason": ""}\n')

        result = fleet_cockpit_chat.cross_model_review_commit(
            str(self.repo), sha=second,
            writer_role={"provider": "vibe", "model": "mistral-large-4-0"},
            run_cmd=run_cmd, max_chars=1000000)

        self.assertEqual(result["verdict"], "pass")
        # Basing the review on the pushed feature-branch commit would hide the
        # commit behind it from the reviewer.
        self.assertEqual(result["base"], self.upstream)
        reviewed = "\n".join(prompts)
        self.assertIn("job.py", reviewed)
        self.assertIn("later.py", reviewed)

    def test_a_remote_default_branch_that_is_not_main_still_works(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        repo = trunk_checkout(root)
        for missing in ("main", "master"):
            proc = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                 "refs/remotes/origin/%s" % missing],
                capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0,
                                "origin/%s must not exist" % missing)
        tip = git_in(repo, "rev-parse", "origin/trunk")
        job = commit_file(repo, "job.py", "print('job')\n", "job work")

        # With no main and no master, the branch refs/remotes/origin/HEAD
        # points at is the integration branch.
        self.assertEqual(
            fleet_cockpit_chat.integration_remote_commit_shas(str(repo)), [tip])
        self.assertEqual(
            fleet_cockpit_chat.resolve_commit_review_base(str(repo), job), tip)

    # -- a chat turn ------------------------------------------------------

    def test_a_turn_branching_from_upstream_reviews_only_its_own_commit(self):
        conversation = self.conversation()
        seen = []

        def script(record):
            workdir = record["workdir"]
            git_in(workdir, "checkout", "-q", "-b", "job", "upstream/main")
            commit_file(workdir, "job.py", "print('job')\n", "job work")
            return finished("Branched from upstream, added job.py.")

        self.engine(script, self.reviewing_critic(seen)).run(
            conversation["id"], "add job.py on top of upstream")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error"], "")
        self.assertEqual(seen[0]["paths"], ["job.py"])
        self.assertNotIn("upstream1.txt", seen[0]["diff"])
        # The pass receipt records the base the diff was really taken against.
        self.assertEqual(self.receipt_bases(), [self.upstream])

    def receipt_bases(self):
        with open(self.reviews.path, "r", encoding="utf-8") as handle:
            return [entry["base"] for entry in json.load(handle)["reviews"]]

    def test_a_clean_fast_forward_to_upstream_is_not_reviewed(self):
        conversation = self.conversation()
        calls = []

        def script(record):
            git_in(record["workdir"], "merge", "-q", "--ff-only", "upstream/main")
            return finished("Fast-forwarded onto upstream/main.")

        def reviewer(**kwargs):
            calls.append(kwargs["repo"])
            return {"verdict": "reject", "reason": "should not be asked",
                    "reviewer": "claude/sonnet"}

        engine = self.engine(script, reviewer)
        run = engine.run(conversation["id"], "pull from upstream")

        self.assertEqual(calls, [])
        self.assertFalse(run.review_failed)
        self.assertNotIn("Not done yet", self.transcript(conversation))
        # No pending review is left behind: the repo has nothing of the job's.
        self.assertIsNone(engine._pending_reviews.get(conversation["id"]))

    def test_a_clean_fast_forward_to_the_fork_tip_is_not_reviewed(self):
        # The user's own fork advanced: a plain `pull --ff-only` must not be
        # mistaken for edits of the job's.
        pusher = self.tmp / "fork-work"
        subprocess.run(["git", "clone", "-q", str(self.tmp / "origin.git"),
                        str(pusher)], check=True, capture_output=True)
        git_in(pusher, "config", "user.name", "Me")
        git_in(pusher, "config", "user.email", "me@e.invalid")
        commit_file(pusher, "fork.txt", "fork\n", "fork change")
        git_in(pusher, "push", "-q", "origin", "main")
        # Fetched BEFORE the turn: the new fork tip is a remote commit the
        # baseline already knows about, and the turn only moves onto it.
        git_in(self.repo, "fetch", "-q", "origin")

        conversation = self.conversation()
        calls = []

        def script(record):
            git_in(record["workdir"], "merge", "-q", "--ff-only", "origin/main")
            return finished("Fast-forwarded onto origin/main.")

        def reviewer(**kwargs):
            calls.append(kwargs["repo"])
            return {"verdict": "reject", "reason": "should not be asked",
                    "reviewer": "claude/sonnet"}

        engine = self.engine(script, reviewer)
        run = engine.run(conversation["id"], "pull from origin")

        self.assertEqual(calls, [])
        self.assertFalse(run.review_failed)
        self.assertNotIn("Not done yet", self.transcript(conversation))
        self.assertIsNone(engine._pending_reviews.get(conversation["id"]))

    def test_a_pushed_commit_is_not_mistaken_for_a_remote_only_move(self):
        # The turn commits and pushes: refs/remotes/origin/main now holds its
        # own commit, but the pre-turn baseline did not, so it must be
        # reviewed instead of skipped as a clean fast-forward.
        baseline = git_in(self.repo, "rev-parse", "HEAD")
        conversation = self.conversation()
        seen = []

        def script(record):
            workdir = record["workdir"]
            commit_file(workdir, "a.py", "a = 1\n", "job change a")
            git_in(workdir, "push", "-q", "origin", "main")
            return finished("Committed and pushed a.py.")

        self.engine(script, self.reviewing_critic(seen)).run(
            conversation["id"], "commit and push a.py")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error"], "")
        self.assertEqual(seen[0]["paths"], ["a.py"])
        # The receipt's base is the turn's own baseline, never the commit the
        # turn pushed.
        self.assertEqual(self.receipt_bases(), [baseline])

    def test_a_commit_written_to_a_remote_ref_is_still_reviewed(self):
        baseline = git_in(self.repo, "rev-parse", "HEAD")
        conversation = self.conversation()
        seen = []

        def script(record):
            workdir = record["workdir"]
            commit_file(workdir, "a.py", "a = 1\n", "job change a")
            git_in(workdir, "update-ref", "refs/remotes/origin/fake", "HEAD")
            return finished("Committed a.py and pointed a remote ref at it.")

        self.engine(script, self.reviewing_critic(seen)).run(
            conversation["id"], "commit a.py, move a remote ref")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error"], "")
        self.assertEqual(seen[0]["paths"], ["a.py"])
        self.assertEqual(self.receipt_bases(), [baseline])

    def test_a_pushed_commit_followed_by_a_second_commit_reviews_both(self):
        baseline = git_in(self.repo, "rev-parse", "HEAD")
        conversation = self.conversation()
        seen = []

        def script(record):
            workdir = record["workdir"]
            commit_file(workdir, "a.py", "a = 1\n", "job change a")
            git_in(workdir, "push", "-q", "origin", "main")
            commit_file(workdir, "b.py", "b = 1\n", "job change b")
            return finished("Pushed a.py, then committed b.py.")

        self.engine(script, self.reviewing_critic(seen)).run(
            conversation["id"], "commit a.py, push, commit b.py")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error"], "")
        # A pushed intermediate commit must not become the base: it would
        # hide a.py from the reviewer.
        self.assertEqual(seen[0]["paths"], ["a.py", "b.py"])
        self.assertEqual(self.receipt_bases(), [baseline])

    def test_a_turn_on_upstream_that_moves_a_remote_ref_reviews_its_commits(self):
        conversation = self.conversation()
        seen = []

        def script(record):
            workdir = record["workdir"]
            git_in(workdir, "checkout", "-q", "upstream/main")
            commit_file(workdir, "a.py", "a = 1\n", "job change a")
            git_in(workdir, "update-ref", "refs/remotes/origin/fake", "HEAD")
            commit_file(workdir, "b.py", "b = 1\n", "job change b")
            return finished("Checked out upstream, then two commits.")

        self.engine(script, self.reviewing_critic(seen)).run(
            conversation["id"], "two commits on top of upstream")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error"], "")
        self.assertEqual(seen[0]["paths"], ["a.py", "b.py"])
        self.assertNotIn("upstream1.txt", seen[0]["diff"])
        self.assertNotIn("upstream2.txt", seen[0]["diff"])
        # The base is the pre-turn remote tip, not the commit the turn made.
        self.assertEqual(self.receipt_bases(), [self.upstream])

    def test_an_edit_on_top_of_a_clean_fast_forward_is_still_reviewed(self):
        conversation = self.conversation()
        seen = []

        def script(record):
            workdir = record["workdir"]
            git_in(workdir, "merge", "-q", "--ff-only", "upstream/main")
            (Path(workdir) / "notes.txt").write_text("job notes\n", encoding="utf-8")
            return finished("Fast-forwarded, then wrote notes.txt.")

        self.engine(script, self.reviewing_critic(seen)).run(
            conversation["id"], "pull from upstream and add notes")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["paths"], ["notes.txt"])
        self.assertNotIn("upstream1.txt", seen[0]["diff"])

    def test_all_local_commits_since_the_turn_start_are_reviewed(self):
        conversation = self.conversation()
        seen = []
        git_in(self.repo, "branch", "side")

        def script(record):
            workdir = record["workdir"]
            commit_file(workdir, "a.py", "a = 1\n", "local change a")
            # A local branch parked on the job's own first commit must never
            # become the base: that would hide a.py from the reviewer.
            git_in(workdir, "branch", "-f", "side", "HEAD")
            commit_file(workdir, "b.py", "b = 1\n", "local change b")
            return finished("Two local commits on top of origin/main.")

        engine = self.engine(script, self.reviewing_critic(seen))
        run = engine.run(conversation["id"], "two local changes")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["paths"], ["a.py", "b.py"])
        self.assertFalse(run.review_failed)


if __name__ == "__main__":
    unittest.main()
