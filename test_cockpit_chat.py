"""Behavioral tests for fleet_cockpit_chat.py: one user message may take many
vibe runs (silent auto-continue), the single hidden runaway guard, transparent
session rollover and the live turn board.

The vibe subprocess is a fake in-process runner (no network, no real vibe, no
sleeps); the store is a real CockpitStore in a tempfile.mkdtemp().
Run from the repo root: python3 -m unittest -q test_cockpit_chat
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import TurnResult, VibeFailure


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


def stopped(reply, reason, total=100, steps=1, context=False):
    return TurnResult(reply, True, usage(total), stop_reason=reason,
                      context_too_long=context, steps=steps)


def finished(reply, total=100, steps=1):
    return TurnResult(reply, False, usage(total), steps=steps)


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
        # one user row for the message, one system marker, one answer
        self.assertEqual(self.roles(conversation),
                         ["user", "assistant", "system", "user", "assistant"])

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
        session or written its marker row into the transcript."""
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
        self.assertEqual(self.messages(conversation), [])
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

    def test_a_failure_before_the_first_answer_stores_nothing(self):
        conversation = self.conversation()

        def boom(record):
            raise VibeFailure("vibe output unreadable", raw="raw tail")

        engine, _vibe = self.engine([boom])
        with self.assertRaises(VibeFailure):
            engine.run(conversation["id"], "go")
        self.assertEqual(self.messages(conversation), [])
        self.assertEqual(self.store.get_conversation(conversation["id"])["user_turns"], 0)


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
        for kwargs in ({"runaway_tokens": 0}, {"runaway_seconds": 0},
                       {"rollover_tokens": 0}, {"empty_continue_cap": 0},
                       {"max_iterations": 0}, {"max_rollovers": -1}):
            with self.assertRaises(ValueError):
                ChatConfig(**kwargs)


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
                        "model": "Gemini 4 Neon (High)", "effort": "high"}
        engine, vibe = self.engine_with_roles([finished("first"), finished("second")])
        conversation = self.store.create_conversation(
            "proj", "session-1", model="Gemini 4 Neon (High)",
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
