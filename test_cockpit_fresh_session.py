"""Regression tests for the turn that seemed to die right after
"started a fresh session - the earlier conversation was summarized and carried
over": no reply in the chat, ``ctx ?%`` in the strip, and the screen idle for
good.

Four things had to hold at once, and each has its own tests here:

* the chat engine stores everything a message produced -- the reply, the usage
  counters, the session the conversation now points at -- BEFORE the turn
  leaves the live board, so "no live turn" always means "the transcript is
  final" (``ChatEngine.run`` and ``cockpit_server._async_turn``);
* ``GET /v1/conversations/{id}`` reads that live turn FIRST, so a turn that
  ends while the queue reads are in flight can never answer stale pre-reply
  messages with ``turn`` null;
* a fresh session's real ``0`` context is a figure, not an unknown one: the
  strip paints ``0%`` over an empty bar instead of ``?%``
  (``fleet_tui._non_negative_int`` and
  ``fleet_tui_model.session_context_tokens``);
* the TUI repaints both the reply and the new session's real ``ctx %`` through
  a poll cycle that crosses a rollover, including after a confirmation card is
  approved.

Every rollover the engine can make -- the pre-turn threshold, the mid-turn
threshold and the mid-turn ``context_too_long`` -- is driven here against a
real ``CockpitStore`` in a temp dir and a scripted in-process runner: no
network, no real vibe, no sleeps.

Run from the repo root: python3 -m unittest -q test_cockpit_fresh_session
"""
import asyncio
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cockpit_server
import fleet_cockpit_chat
import fleet_tui_model
from fleet_cockpit_chat import (
    ROLLOVER_MARKER,
    ChatConfig,
    ChatEngine,
    TurnBoard,
)
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import TurnResult, VibeFailure

#: The TUI needs ``textual`` (and ``rich``) to be importable. The acceptance
#: run installs it and demands it (``FLEET_REQUIRE_TEXTUAL=1``); a bare checkout
#: without it skips these tests instead of failing to import this module. No
#: stub module is ever registered here: ``sys.modules`` is left untouched.
try:
    import fleet_tui
    from textual.app import App

    HAVE_TEXTUAL = True
except Exception:  # pragma: no cover - the acceptance run has textual
    fleet_tui = None
    App = object
    HAVE_TEXTUAL = False

#: Set by the acceptance runner: a missing Textual must then fail loudly
#: instead of skipping the pilot tests.
REQUIRE_TEXTUAL = str(os.environ.get("FLEET_REQUIRE_TEXTUAL", "")).strip().casefold() in (
    "1", "true", "yes")


class FakeClock:
    """A clock the tests move by hand (the engine's guard reads it)."""

    def __init__(self, now=1000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


class ScriptedRunner:
    """The runner interface, scripted: one ``TurnResult`` per run.

    A scripted entry may be a callable taking the call record (to look at the
    prompt or to raise), exactly like the scripted runner in
    ``test_cockpit_chat``.
    """

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def _next(self, kind, session_id, prompt, output_dir, on_step, budget=None):
        record = {"kind": kind, "session": session_id, "prompt": prompt,
                  "output_dir": output_dir, "budget": dict(budget or {})}
        self.calls.append(record)
        script = self.results.pop(0) if self.results else TurnResult("", False, None)
        if callable(script):
            script = script(record)
        for step in range(1, int(script.steps) + 1):
            if on_step is not None:
                on_step(step, {"type": "reasoning"})
        return script

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("create", session_id, prompt, output_dir, on_step,
                          budget=budget)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("resume", session_id, prompt, output_dir, on_step,
                          budget=budget)


def usage(total, spent_input=None):
    spent_input = total if spent_input is None else spent_input
    return {"input_tokens": spent_input, "output_tokens": 0, "total_tokens": total}


def stopped(reply, reason, total=100, steps=1, context=False):
    return TurnResult(reply, True, usage(total), stop_reason=reason,
                      context_too_long=context, steps=steps)


def finished(reply, total=100, steps=1):
    return TurnResult(reply, False, usage(total), steps=steps)


def boom(record=None):
    raise VibeFailure("vibe output unreadable", raw="raw tail")


class RecordingBoard(TurnBoard):
    """A board that records what the store held the moment a turn ended.

    ``probe`` is the test's own question, asked inside ``finish()``: it is the
    one place where a reader (a polling TUI, an HTTP GET) can first see the
    turn as over, so it is exactly where the transcript has to be final.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []
        self.probe = None

    def finish(self, conversation_id, status="done"):
        if self.probe is not None:
            self.records.append(self.probe(conversation_id, status))
        return super().finish(conversation_id, status=status)


class EngineFixture(unittest.TestCase):
    """A real store, a real board and a scripted runner in a temp dir."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.turns = self.tmp / "turns"
        self.clock = FakeClock()
        self.board = RecordingBoard(clock=self.clock)

    def engine(self, results, config=None, board=None):
        runner = ScriptedRunner(results)
        engine = ChatEngine(
            store=self.store, vibe=runner, turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=config or ChatConfig(),
            board=board if board is not None else self.board, clock=self.clock)
        return engine, runner

    def conversation(self, session="session-1", **kwargs):
        return self.store.create_conversation("proj", session, **kwargs)

    def messages(self, conversation):
        return self.store.read_messages(conversation["id"])

    def roles(self, conversation):
        return [message["role"] for message in self.messages(conversation)]

    def assert_marker_answered(self, conversation):
        """The transcript's fresh-session marker is followed by a real reply."""
        messages = self.messages(conversation)
        index = None
        for position, message in enumerate(messages):
            if message.get("role") == "system" and message.get("text") == ROLLOVER_MARKER:
                index = position
        self.assertIsNotNone(index, "no fresh-session marker in %r" % (messages,))
        self.assertLess(index, len(messages) - 1,
                        "the marker is the transcript's last row: %r" % (messages,))
        answer = messages[index + 1]
        self.assertEqual(answer["role"], "assistant")
        self.assertTrue(str(answer.get("text") or "").strip())
        self.assertIsInstance(answer.get("usage"), dict)
        return answer


class FreshSessionRolloverTest(EngineFixture):
    """Every rollover answers the message that triggered it, in its new
    session, with that session's own usage."""

    def test_a_mid_turn_threshold_rollover_answers_the_message(self):
        conversation = self.conversation()
        config = ChatConfig(rollover_tokens=50)
        engine, vibe = self.engine([
            stopped("part one", "turn_limit", total=100, steps=2),
            finished("part two", total=120, steps=1),
        ], config=config)

        run = engine.run(conversation["id"], "build the whole thing")

        # the message crossed the threshold and was carried into a fresh
        # session, which really answered it
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        self.assertNotEqual(vibe.calls[1]["session"], vibe.calls[0]["session"])
        self.assertEqual(run.rollovers, 1)

        answer = self.assert_marker_answered(conversation)
        self.assertIn("part two", answer["text"])
        # the reply carries the whole message's spend (both sessions' runs),
        # and it really is the row the engine returned
        self.assertEqual(answer["usage"], usage(220))
        self.assertEqual(run.message["text"], "part one\n\npart two")

        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_id"], vibe.calls[1]["session"])
        # the fresh session is charged only with what it spent itself
        self.assertEqual(entry["session_tokens"], 120)
        self.assertEqual(entry["total_tokens"], 220)

    def test_a_mid_turn_context_too_long_rollover_answers_the_message(self):
        conversation = self.conversation()
        engine, vibe = self.engine([
            stopped("", "context_too_long", total=50, steps=0, context=True),
            finished("the answer, from a fresh session", total=90),
        ])

        run = engine.run(conversation["id"], "the long one")

        # the conversation's first message creates its session, and the
        # prompt-too-long answer replaces it with a fresh one
        self.assertEqual([call["kind"] for call in vibe.calls], ["create", "create"])
        answer = self.assert_marker_answered(conversation)
        self.assertIn("the answer, from a fresh session", answer["text"])
        self.assertEqual(answer["usage"], usage(140))
        self.assertEqual(run.message["text"], "the answer, from a fresh session")

        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_id"], vibe.calls[1]["session"])
        self.assertEqual(entry["session_tokens"], 90)     # the new session only
        self.assertEqual(entry["total_tokens"], 140)
        # one user row for the message, the marker, then the answer
        self.assertEqual(self.roles(conversation), ["user", "system", "assistant"])

    def test_a_pre_turn_threshold_rollover_answers_the_message(self):
        conversation = self.conversation()
        self.store.append_message(conversation["id"], "user", "earlier question")
        self.store.append_message(conversation["id"], "assistant", "earlier answer")
        self.store.add_usage(conversation["id"], 150)
        config = ChatConfig(rollover_tokens=140)
        engine, vibe = self.engine([finished("fresh answer", total=100)],
                                   config=config)

        engine.run(conversation["id"], "now do the next part")

        # the message started a brand new session and that session answered it
        self.assertEqual(vibe.calls[0]["kind"], "create")
        self.assertIn("summary carried over", vibe.calls[0]["prompt"])
        answer = self.assert_marker_answered(conversation)
        self.assertEqual(answer["text"], "fresh answer")
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_tokens"], 100)
        self.assertEqual(entry["total_tokens"], 250)

    def reset_prompt(self, rows):
        """The prompt a fresh session gets after ``rows`` of (role, text)."""
        conversation = self.conversation()
        for role, text in rows:
            self.store.append_message(conversation["id"], role, text)
        self.store.add_usage(conversation["id"], 150)
        engine, runner = self.engine([finished("ok", total=10)],
                                     config=ChatConfig(rollover_tokens=140))
        engine.run(conversation["id"], "go on")
        return runner.calls[0]["prompt"], conversation

    def test_a_reset_keeps_the_owners_last_messages_whole(self):
        jobs = "do these jobs:\n" + "\n".join("%d. job %s" % (n, "x" * 300)
                                              for n in range(1, 7))
        prompt, conversation = self.reset_prompt(
            [("user", "too old"), ("user", "second"), ("user", jobs),
             ("assistant", "a" * 3000), ("user", "and use plain words")]
            + [("user", "[auto] t-%d is ready, handle it" % n) for n in range(9)]
            + [("assistant", "b" * 3000), ("user", "fourth"), ("user", "fifth")])
        # every line of the long one, line breaks too, not just its start
        self.assertIn(jobs, prompt)
        for text in ("second", "and use plain words", "fourth", "fifth"):
            self.assertIn("\n" + text, prompt)
        self.assertNotIn("too old", prompt)
        self.assertTrue(prompt.endswith("go on"))
        # and it knows where the rest is
        self.assertIn(self.store.transcript_path(conversation["id"]), prompt)

    def test_a_reset_stays_bounded_and_drops_the_oldest_first(self):
        limit = fleet_cockpit_chat.OWN_MESSAGES_BYTES
        # Linux limits one command argument in bytes, and the last letters
        # here take three each
        for letters in ("pqr", "\u0915\u0916\u0917"):
            big = limit // 2 // len(letters[0].encode("utf-8"))
            prompt, _ = self.reset_prompt(
                [("user", letter * big) for letter in letters] + [("user", "newest")])
            self.assertIn("newest", prompt)
            self.assertIn(letters[2] * big, prompt)
            self.assertNotIn(letters[0] * 1000, prompt)
            self.assertLess(len(prompt.encode("utf-8")), limit + 10000)

    def test_a_newest_message_over_the_limit_is_cut_not_dropped(self):
        limit = fleet_cockpit_chat.OWN_MESSAGES_BYTES
        prompt, _ = self.reset_prompt([("user", "older"), ("user", "\u0915" * limit)])
        self.assertIn("\u0915" * (limit // 3), prompt)
        self.assertIn("[cut here", prompt)
        self.assertLess(len(prompt.encode("utf-8")), limit + 10000)

    def test_a_running_total_is_not_added_up_every_turn(self):
        # agy reports what the whole session used so far, not this turn's share
        def running(text, total, stop=None):
            result = TurnResult(text, stop is not None, usage(total),
                                stop_reason=stop, steps=1)
            result.running_total = True
            return result

        conversation = self.conversation()
        engine, runner = self.engine(
            [running("one", 100), running("two", 130),
             running("three", 150, stop="turn_limit"), running("more", 170),
             running("fresh", 90), running("next", 95)],
            config=ChatConfig(rollover_tokens=170))

        def turn(text):
            run = engine.run(conversation["id"], text)
            entry = self.store.get_conversation(conversation["id"])
            return entry["session_tokens"], entry["total_tokens"], run.rollovers

        self.assertEqual(turn("a"), (100, 100, 0))
        self.assertEqual(turn("b"), (130, 130, 0))
        self.assertEqual(turn("c"), (170, 170, 0))
        # now the session really is full: its successor counts from zero
        self.assertEqual(turn("d"), (90, 260, 1))
        self.assertEqual(turn("e"), (95, 265, 0))

    def test_a_switch_to_a_running_total_starts_from_zero(self):
        conversation = self.conversation(provider="vibe", model="old-model")
        self.store.append_message(conversation["id"], "user", "earlier question")
        self.store.append_message(conversation["id"], "assistant", "earlier answer")
        self.store.add_usage(conversation["id"], 70)
        result = finished("hello from agy", total=100)
        result.running_total = True
        switched = ScriptedRunner([result])
        engine = ChatEngine(
            store=self.store, vibe=ScriptedRunner([finished("never used")]),
            turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=lambda name: {"provider": "claude", "model": "sonnet", "effort": ""},
            runner_factory=lambda wanted: switched)
        engine.run(conversation["id"], "carry on")
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_tokens"], 100)
        self.assertEqual(entry["total_tokens"], 170)

    def test_a_provider_and_model_switch_answers_the_message(self):
        """The other fresh-session path: a new boss role, not a full session."""
        conversation = self.conversation(provider="vibe", model="old-model")
        self.store.append_message(conversation["id"], "user", "earlier question")
        self.store.append_message(conversation["id"], "assistant", "earlier answer")
        role = {"provider": "claude", "model": "sonnet", "effort": ""}
        switched = ScriptedRunner([finished("answered on the new role", total=80)])
        engine = ChatEngine(
            store=self.store,
            vibe=ScriptedRunner([finished("never used")]),
            turns_dir=str(self.turns),
            preamble=lambda name, repo, is_boss=False: "PREAMBLE %s" % name,
            config=ChatConfig(), board=self.board, clock=self.clock,
            resolve=lambda name: dict(role),
            runner_factory=lambda wanted: switched)

        run = engine.run(conversation["id"], "carry on")

        # the switch notice is stored ahead of the message it explains, and the
        # fresh session on the new role really answered it
        self.assertEqual([call["kind"] for call in switched.calls], ["create"])
        self.assertIn("carry on", switched.calls[0]["prompt"])
        self.assertEqual(run.message["text"], "answered on the new role")
        self.assertEqual(self.roles(conversation),
                         ["user", "assistant", "system", "user", "assistant"])
        messages = self.messages(conversation)
        self.assertEqual(messages[2]["text"], fleet_cockpit_chat.SWITCH_MARKER)
        self.assertEqual(messages[3]["text"], "carry on")
        self.assertEqual(messages[4]["text"], "answered on the new role")
        entry = self.store.get_conversation(conversation["id"])
        self.assertEqual(entry["session_generation"], 1)
        self.assertEqual(entry["session_id"], switched.calls[0]["session"])
        self.assertEqual(entry["provider"], "claude")
        self.assertEqual(entry["model"], "sonnet")
        self.assertEqual(entry["session_tokens"], 80)

    def test_a_rollover_whose_fresh_session_answers_nothing_still_answers(self):
        conversation = self.conversation()
        engine, _runner = self.engine([
            stopped("", "context_too_long", total=10, steps=0, context=True),
            finished("", total=10),
        ])

        engine.run(conversation["id"], "the long one")

        # a marker row must never be the last word: the message that started
        # the fresh session is answered even when that session said nothing
        answer = self.assert_marker_answered(conversation)
        self.assertIn("could not finish", answer["text"])
        self.assertEqual(self.roles(conversation), ["user", "system", "assistant"])

    def test_the_reply_is_stored_before_the_turn_leaves_the_board(self):
        """The exact window that used to paint a pre-reply screen."""
        conversation = self.conversation()
        seen = []

        def probe(conversation_id, status):
            entry = self.store.get_conversation(conversation_id)
            seen.append({
                "status": status,
                "roles": [message["role"]
                          for message in self.store.read_messages(conversation_id)],
                "session_tokens": entry["session_tokens"],
                "total_tokens": entry["total_tokens"],
            })

        self.board.probe = probe
        config = ChatConfig(rollover_tokens=50)
        engine, _runner = self.engine([
            stopped("part one", "turn_limit", total=100, steps=2),
            finished("part two", total=120, steps=1),
        ], config=config)

        engine.run(conversation["id"], "build the whole thing")

        self.assertEqual(len(seen), 1, seen)
        state = seen[0]
        self.assertEqual(state["status"], "done")
        # everything the message produced is already in the store
        self.assertEqual(state["roles"], ["user", "system", "assistant"])
        self.assertEqual(state["session_tokens"], 120)
        self.assertEqual(state["total_tokens"], 220)

    def test_a_failed_turn_still_ends_the_board_as_failed(self):
        conversation = self.conversation()
        engine, _runner = self.engine([boom])

        with self.assertRaises(VibeFailure):
            engine.run(conversation["id"], "the long one")

        self.assertIsNone(self.board.get(conversation["id"]))
        self.assertEqual(self.roles(conversation), ["user"])

    def test_finish_board_false_keeps_the_turn_live_for_its_caller(self):
        """The asynchronous turn ends the board itself, after its own writes."""
        conversation = self.conversation()
        engine, _runner = self.engine([finished("the answer")])

        run = engine.run(conversation["id"], "ask", finish_board=False)

        # the engine has stored the reply but deliberately left the turn live
        self.assertEqual(run.message["text"], "the answer")
        view = self.board.view(conversation["id"])
        self.assertIsInstance(view, dict)
        self.assertTrue(view.get("thinking", True))
        self.store.append_message(conversation["id"], "system", "a late write")
        self.board.finish(conversation["id"])
        self.assertIsNone(self.board.view(conversation["id"]))
        self.assertEqual(self.roles(conversation),
                         ["user", "assistant", "system"])


# -- the server side: reading a finished turn --------------------------------


class SlowQueue:
    """A queue whose one task read blocks until the test lets it go.

    That is the read ``GET /v1/conversations/{id}`` makes between the store
    and the live turn: while it is held open, the turn can finish -- which is
    exactly the race that used to answer stale messages with ``turn`` null.
    """

    def __init__(self, gate=None, doc=None):
        self.gate = gate
        self.doc = dict(doc or {"id": "t-queue1", "status": "queued"})
        self.calls = []
        self.entered = threading.Event()

    def task(self, task_id, timeout=None):
        self.calls.append(task_id)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(15.0)
        return dict(self.doc)


class ServerHarness:
    """A server state, a handler and a queue: enough for one conversation.

    The route functions are called directly (as the admin route tests do), so a
    test can hold the queue read open and let the turn finish underneath it.
    """

    def __init__(self, results, config=None, gate=None):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.clock = FakeClock()
        self.board = TurnBoard(clock=self.clock)
        self.queue = SlowQueue(gate=gate)
        self.conversation = self.store.create_conversation(
            "proj", "session-1", model="mistral-large-4", provider="vibe")
        self.conversation_id = self.conversation["id"]
        state = SimpleNamespace()
        state.store = self.store
        state.active_turns = self.board
        state.queue_actions = self.queue
        state.confirms = cockpit_server.ConfirmBoard()
        state.vibe = SimpleNamespace(model="mistral-large-4", vibe_home="")
        state.vibe_home = ""
        state.spool_lock = threading.Lock()
        state.provider_quotas = lambda: {"agy": None}
        state.ai_catalog = lambda: {}
        state.role_for = lambda name, project=None: {
            "provider": "vibe", "model": "mistral-large-4", "effort": ""}
        state.activation_draining = lambda: False
        state._locks = {}

        def lock_for(conversation_id, _locks=state._locks):
            return _locks.setdefault(conversation_id, threading.Lock())

        state.conversation_lock = lock_for
        state.begin_stop_signal = lambda conversation_id: threading.Event()
        state.end_stop_signal = lambda conversation_id: None
        self.runner = ScriptedRunner(results)
        engine = ChatEngine(
            store=self.store, vibe=self.runner,
            turns_dir=str(self.tmp / "turns"),
            config=config or ChatConfig(), board=self.board, clock=self.clock)
        state.chat_engine = lambda: engine
        self.state = state
        self.engine = engine

    def record_task(self, task_id="t-queue1"):
        """One recorded task, so the route really reads the queue."""
        self.store.record_task(self.conversation_id, task_id)

    def get(self):
        """One ``GET /v1/conversations/{id}``, on a handler of its own."""
        handler = SimpleNamespace()
        handler.server = SimpleNamespace(state=self.state)
        # The route reads the request line it was reached on: ``?limit=`` and
        # ``?before=`` come from there, so the fake handler carries the path the
        # real one would.
        handler.path = "/v1/conversations/%s" % self.conversation_id
        handler.replies = []
        handler._reply = lambda status, doc: handler.replies.append((status, doc))
        cockpit_server.get_conversation(handler, None, "chat",
                                        (self.conversation_id,))
        status, payload = handler.replies[-1]
        assert status == 200, (status, payload)
        return payload

    def start_turn(self, text="do the next part"):
        conversation, turn = cockpit_server.start_async_turn(
            self.state, self.conversation_id, text)
        assert isinstance(turn, dict), turn
        return turn

    def wait_idle(self, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.board.view(self.conversation_id) is None:
                return True
            time.sleep(0.005)
        return False

    def cleanup(self):
        shutil.rmtree(self.tmp, True)


def ended_without_its_answer(payload, require_usage=True):
    """What one poll must never answer: "over" with no reply stored.

    ``None`` means the answer is honest (the turn is still live, or the
    transcript and its usage already hold what the turn produced). Anything
    else is the bug this module is about.
    """
    turn = payload.get("turn")
    if isinstance(turn, dict) and turn.get("thinking", True):
        return None                                  # still live: keep polling
    messages = payload.get("messages") or []
    if not messages:
        return "no transcript at all"
    last = messages[-1]
    if last.get("role") != "assistant" or not str(last.get("text") or "").strip():
        return "the transcript still ends at %r" % (last.get("role"),)
    usage = payload.get("usage") or {}
    if require_usage and not usage.get("session_tokens"):
        return "session_tokens is still %r" % (usage.get("session_tokens"),)
    return None


def repos_preamble(name, repo, is_boss=False, repos=None):
    """A header that records the repository list it was handed.

    The real one (``cockpit_server.build_preamble``) names every repository of a
    multi-repo project; this one prints their paths so a test can see whether
    the list reached the new session at all.
    """
    listed = ",".join(sorted(os.path.realpath(str(entry.get("path") or ""))
                             for entry in (repos or [])))
    return "PREAMBLE %s repos=%s" % (name, listed or "none")


class RolloverRepoListTest(EngineFixture):
    """A fresh session still knows the project's repositories (#46).

    ``_rollover_prompt`` rebuilt the session header without ``repos``, so after
    a context rollover or a provider switch the conversation went on being told
    about one repository where the first message had listed them all.
    """

    def multi_repo_project(self, name="multi"):
        """A project holding two repositories; returns their real paths."""
        first = self.tmp / "alpha"
        second = self.tmp / "beta"
        first.mkdir()
        second.mkdir()
        self.store.add_project(name, str(first), None, "local")
        self.store.add_project_repo(name, str(second), None)
        return os.path.realpath(str(first)), os.path.realpath(str(second))

    def engine_with_repos_header(self, results, config=None):
        runner = ScriptedRunner(results)
        engine = ChatEngine(
            store=self.store, vibe=runner, turns_dir=str(self.turns),
            preamble=repos_preamble, config=config or ChatConfig(),
            board=self.board, clock=self.clock)
        return engine, runner

    def assert_lists_both(self, prompt, alpha, beta):
        self.assertIn("repos=%s,%s" % (alpha, beta), prompt)

    def test_a_pre_turn_rollover_keeps_the_projects_repositories(self):
        alpha, beta = self.multi_repo_project()
        conversation = self.store.create_conversation("multi", "session-1")
        self.store.append_message(conversation["id"], "user", "earlier question")
        self.store.append_message(conversation["id"], "assistant", "earlier answer")
        self.store.add_usage(conversation["id"], 150)
        engine, runner = self.engine_with_repos_header(
            [finished("fresh answer")], config=ChatConfig(rollover_tokens=140))

        engine.run(conversation["id"], "now the next part")

        self.assertEqual(runner.calls[0]["kind"], "create")
        prompt = runner.calls[0]["prompt"]
        self.assertIn("summary carried over", prompt)
        self.assert_lists_both(prompt, alpha, beta)

    def test_a_mid_turn_rollover_keeps_the_projects_repositories(self):
        alpha, beta = self.multi_repo_project()
        conversation = self.store.create_conversation("multi", "session-1")
        engine, runner = self.engine_with_repos_header(
            [stopped("part one", "turn_limit", total=100, steps=2),
             finished("part two", total=120, steps=1)],
            config=ChatConfig(rollover_tokens=50))

        engine.run(conversation["id"], "build the whole thing")

        self.assertEqual([call["kind"] for call in runner.calls],
                         ["create", "create"])
        # the first message's header listed both, and so does the rollover's
        self.assert_lists_both(runner.calls[0]["prompt"], alpha, beta)
        self.assert_lists_both(runner.calls[1]["prompt"], alpha, beta)

    def test_a_context_too_long_rollover_keeps_the_projects_repositories(self):
        alpha, beta = self.multi_repo_project()
        conversation = self.store.create_conversation("multi", "session-1")
        engine, runner = self.engine_with_repos_header(
            [stopped("", "context_too_long", total=50, steps=0, context=True),
             finished("the answer, from a fresh session", total=90)])

        engine.run(conversation["id"], "the long one")

        self.assertEqual([call["kind"] for call in runner.calls],
                         ["create", "create"])
        self.assert_lists_both(runner.calls[1]["prompt"], alpha, beta)

    def test_a_provider_switch_keeps_the_projects_repositories(self):
        alpha, beta = self.multi_repo_project()
        current = {"provider": "vibe", "model": "mistral-large-4-0",
                   "effort": "high"}
        runner = ScriptedRunner([finished("first"), finished("second")])
        engine = ChatEngine(
            store=self.store, vibe=runner, turns_dir=str(self.turns),
            preamble=repos_preamble, config=ChatConfig(), board=self.board,
            clock=self.clock, resolve=lambda project: dict(current),
            runner_factory=lambda role: runner)
        conversation = self.store.create_conversation(
            "multi", "session-1", model="mistral-large-4-0", provider="vibe")
        engine.run(conversation["id"], "one")
        # the settings screen now names another provider: the next message
        # starts a fresh session on it
        current.update({"provider": "antigravity", "model": "gemini-3-pro"})

        engine.run(conversation["id"], "two")

        self.assertEqual([call["kind"] for call in runner.calls],
                         ["create", "create"])
        self.assert_lists_both(runner.calls[1]["prompt"], alpha, beta)

    def test_a_single_repo_project_still_has_no_repository_list(self):
        conversation = self.conversation()
        self.store.append_message(conversation["id"], "user", "earlier question")
        self.store.add_usage(conversation["id"], 150)
        engine, runner = self.engine_with_repos_header(
            [finished("fresh answer")], config=ChatConfig(rollover_tokens=140))

        engine.run(conversation["id"], "go on")

        self.assertIn("repos=none", runner.calls[0]["prompt"])


class ConversationReadOrderTest(unittest.TestCase):
    """The live turn is read before the store, and a turn that ends while the
    queue reads are in flight never answers a pre-reply transcript."""

    def setUp(self):
        self.harnesses = []
        patcher = mock.patch.object(cockpit_server, "announce_chat_reply",
                                    lambda *args, **kwargs: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def harness(self, results, config=None, gate=None):
        harness = ServerHarness(results, config=config, gate=gate)
        self.harnesses.append(harness)
        self.addCleanup(harness.cleanup)
        return harness

    def test_the_live_turn_is_read_before_the_transcript(self):
        harness = self.harness([finished("the answer")])
        order = []
        real_read = harness.store.read_messages
        real_view = harness.board.view

        def read_messages(conversation_id):
            order.append("messages")
            return real_read(conversation_id)

        def view(conversation_id):
            order.append("turn")
            return real_view(conversation_id)

        harness.store.read_messages = read_messages
        harness.board.view = view
        try:
            harness.get()
        finally:
            harness.store.read_messages = real_read
            harness.board.view = real_view

        self.assertEqual(order[:2], ["turn", "messages"], order)

    def test_a_finished_turn_never_reads_as_over_without_its_reply(self):
        gate = threading.Event()
        harness = self.harness(
            [stopped("", "context_too_long", total=50, steps=0, context=True),
             finished("the answer, from a fresh session", total=90)],
            gate=gate)
        harness.record_task()
        harness.start_turn()

        # one poll, held open inside the queue read, while the turn is live
        early = {}
        holding = threading.Event()

        def poll_once():
            holding.set()
            early["payload"] = harness.get()

        poller = threading.Thread(target=poll_once)
        poller.start()
        self.assertTrue(harness.queue.entered.wait(15.0))
        # the turn finishes underneath that poll: reply, usage, fresh session
        self.assertTrue(harness.wait_idle(), "the turn never finished")
        gate.set()
        poller.join(15.0)
        self.assertFalse(poller.is_alive())

        late = []
        for _ in range(3):
            late.append(harness.get())

        payloads = [early["payload"]] + late
        problems = [problem for problem in
                    (ended_without_its_answer(payload) for payload in payloads)
                    if problem is not None]
        self.assertEqual(problems, [], payloads)
        # a poll that landed after the turn ended really did see it end, with
        # the fresh session's reply and its own usage
        finished_polls = [payload for payload in payloads
                          if not isinstance(payload.get("turn"), dict)]
        self.assertTrue(finished_polls, payloads)
        for payload in finished_polls:
            self.assertEqual(payload["messages"][-1]["text"],
                             "the answer, from a fresh session")
            self.assertEqual(payload["usage"]["session_tokens"], 90)
            # the new session's real context: the reply's own input tokens
            self.assertEqual(payload["usage"]["context_tokens"], 140)
            self.assertTrue(any(message.get("text") == ROLLOVER_MARKER
                                for message in payload["messages"]))

    def test_a_failed_turn_never_reads_as_over_without_its_failure_note(self):
        gate = threading.Event()
        harness = self.harness([boom], gate=gate)
        harness.record_task()
        harness.start_turn()

        early = {}
        poller = threading.Thread(target=lambda: early.update(
            payload=harness.get()))
        poller.start()
        self.assertTrue(harness.queue.entered.wait(15.0))
        self.assertTrue(harness.wait_idle(), "the failed turn never finished")
        gate.set()
        poller.join(15.0)
        self.assertFalse(poller.is_alive())

        payloads = [early["payload"]] + [harness.get() for _ in range(3)]
        problems = [problem for problem in
                    (ended_without_its_answer(payload, require_usage=False)
                     for payload in payloads)
                    if problem is not None]
        self.assertEqual(problems, [], payloads)
        finished_polls = [payload for payload in payloads
                          if not isinstance(payload.get("turn"), dict)]
        self.assertTrue(finished_polls, payloads)
        for payload in finished_polls:
            answer = payload["messages"][-1]
            self.assertEqual(answer["role"], "assistant")
            self.assertIn("could not finish", answer["text"])
        # the failure note is what the panel's own turn ended on
        self.assertIsNone(harness.board.view(harness.conversation_id))


# -- the TUI side: a real 0% and the reply after a rollover ------------------


class FreshSessionFiguresTest(unittest.TestCase):
    """``0`` is a fresh session's real context size, never "unknown"."""

    def test_percent_and_bar_report_an_empty_window_as_zero(self):
        self.assertEqual(fleet_tui_model.percent(0, 200000), 0)
        self.assertEqual(fleet_tui_model.render_bar(0, 200000), "\u2591" * 10)
        self.assertIsNone(fleet_tui_model.percent(None, 200000))
        self.assertIsNone(fleet_tui_model.percent(0, None))

    def test_the_strip_paints_zero_percent_over_an_empty_bar(self):
        head = fleet_tui_model.usage_head(91000, 0, 200000)
        self.assertIn("ctx [", head)
        self.assertIn("0%", head)
        self.assertNotIn("?%", head)
        self.assertIn("\u2591", head)
        self.assertNotIn("\u2588", head)

    def test_session_context_tokens_answers_zero_after_a_fresh_session_marker(self):
        marker = {"role": "system", "text": ROLLOVER_MARKER, "usage": None}
        old = {"role": "assistant", "text": "old",
               "usage": {"input_tokens": 90000}}
        conv = {"id": "c1", "session_id": "sess-new", "session_generation": 1,
                "session_tokens": 0, "total_tokens": 90000}
        with tempfile.TemporaryDirectory() as tmp:
            # the fresh session has not spent anything yet: 0, not "unknown"
            self.assertEqual(
                fleet_tui_model.session_context_tokens(conv, [old, marker],
                                                       vibe_home=tmp), 0)
            # the new session's own turn answers as soon as there is one
            answer = {"role": "assistant", "text": "new",
                      "usage": {"input_tokens": 1200}}
            self.assertEqual(
                fleet_tui_model.session_context_tokens(conv, [old, marker, answer],
                                                       vibe_home=tmp), 1200)
            # with no marker and no source, the figure stays unknown
            self.assertIsNone(fleet_tui_model.session_context_tokens(
                {"id": "c2", "total_tokens": 90000}, [], vibe_home=tmp))
            self.assertIsNone(fleet_tui_model.session_context_tokens(
                {"id": "c3", "session_generation": 1}, [], vibe_home=tmp))


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class NonNegativeIntTest(unittest.TestCase):
    """``fleet_tui._non_negative_int`` keeps a real 0 and refuses the rest."""

    def test_zero_is_a_figure_and_everything_else_that_is_not_is_refused(self):
        self.assertEqual(fleet_tui._non_negative_int(0), 0)
        self.assertEqual(fleet_tui._non_negative_int("0"), 0)
        self.assertEqual(fleet_tui._non_negative_int(1200), 1200)
        self.assertEqual(fleet_tui._non_negative_int(12.7), 12)
        for value in (None, True, False, -1, float("nan"), float("inf"),
                      float("-inf"), "nonsense", {}):
            self.assertIsNone(fleet_tui._non_negative_int(value), value)
        # the positive-only helper it deliberately differs from
        self.assertIsNone(fleet_tui._positive_int(0))


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class ChatApp(App):
    """A bare app with only what ``ChatScreen`` asks of its app."""

    def __init__(self, cockpit, ascii_only=False):
        super().__init__()
        self._cockpit = cockpit
        self.ascii_only = ascii_only
        self._applied_ids = None
        self.statuses = []

    def cockpit(self):
        return self._cockpit

    def _set_status(self, message, error=False):
        self.statuses.append((str(message), bool(error)))


class FakeChatClient:
    """The cockpit client's chat surface, answering one payload at a time."""

    def __init__(self, payload, conversation_id="c-fresh"):
        self.payload = dict(payload)
        self.conversation_id = conversation_id
        self.get_calls = 0
        self.sends = []
        self.viewing = []
        self.confirm_calls = []
        self.stop_calls = []

    def get_conversation(self, conversation_id):
        self.get_calls += 1
        return dict(self.payload)

    def send_message(self, conversation_id, text, async_=True):
        self.sends.append((conversation_id, text, async_))
        return {"pending": True, "turn": {"thinking": True, "step": 1},
                "conversation": self.payload.get("conversation")}

    def set_viewing(self, conversation_id, watching):
        self.viewing.append((conversation_id, bool(watching)))
        return {}

    def resolve_confirm(self, conversation_id, confirm_id, decision):
        self.confirm_calls.append((conversation_id, confirm_id, decision))
        return {"confirm_id": confirm_id, "status": "approved"}

    def stop_turn(self, conversation_id):
        self.stop_calls.append(conversation_id)
        return {"stopped": True}

    def agent_log(self, conversation_id, agent_id):
        return {"lines": []}


def widget_plain(widget):
    renderable = widget.render()
    plain = getattr(renderable, "plain", None)
    return plain if isinstance(plain, str) else str(renderable)


def usage_strip(app):
    try:
        return widget_plain(app.screen.query_one("#chat-usage"))
    except Exception:
        return ""


def transcript_blocks(app):
    """Every transcript block's own raw text, top to bottom."""
    try:
        log = app.screen.query_one("#chat-log")
        widgets = list(log.query(".chat-block"))
    except Exception:
        return []
    return [str(getattr(widget, "copy_text", "") or "") for widget in widgets]


async def until(pilot, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while True:
        await pilot.pause(0.02)
        try:
            if predicate():
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            try:
                return bool(predicate())
            except Exception:
                return False


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class ChatScreenFreshSessionTest(unittest.TestCase):
    """The chat screen paints the reply and the new session's real ``ctx %``."""

    #: The conversation as the server answers it right after a rollover: the
    #: session is fresh, so its spend and its context are both really 0.
    CONVERSATION = {
        "id": "c-fresh",
        "project": "proj",
        "title": "after the rollover",
        "model": "mistral-large-4",
        "provider": "vibe",
        "pinned": False,
        "total_tokens": 91000,
        "session_tokens": 0,
        "session_id": "sess-new",
        "session_generation": 1,
    }
    MARKER = {"role": "system", "text": ROLLOVER_MARKER, "ts": 1.0,
              "stopped": False, "usage": None}
    QUESTION = {"role": "user", "text": "do the next part", "ts": 2.0,
                "stopped": False, "usage": None}
    REPLY = {"role": "assistant", "text": "the answer, from a fresh session",
             "ts": 3.0, "stopped": False,
             "usage": {"input_tokens": 20000, "output_tokens": 40,
                       "total_tokens": 20040}}
    LIVE_TURN = {"thinking": True, "step": 2, "role": "boss",
                 "provider": "vibe", "model": "mistral-large-4",
                 "started_at": 2.0}
    CONFIRM = {"id": "cf-1", "kind": "restart", "status": "pending",
               "summary": "Restart fleet-cockpit on vivobook",
               "details": {"service": "fleet-cockpit"}}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def payload(self, messages, turn, usage, confirm=None):
        return {"conversation": dict(self.CONVERSATION),
                "messages": [dict(message) for message in messages],
                "usage": dict(usage),
                "tasks": [], "agents": [],
                "turn": turn, "confirm": confirm}

    @staticmethod
    def fresh_usage(total=91000, session_tokens=0, context_tokens=0):
        return {"total_tokens": total, "session_tokens": session_tokens,
                "context_tokens": context_tokens, "context_window": 200000,
                "provider": "vibe", "model": "mistral-large-4",
                "quotas": {"agy": None}}

    async def open_screen(self, pilot, client):
        app = pilot.app
        screen = fleet_tui.ChatScreen(conversation=dict(self.CONVERSATION),
                                      vibe_home=str(self.tmp))
        # this screen is driven poll by poll: its own interval must never fire
        screen._poll_delay = 60.0
        app.push_screen(screen)
        self.assertTrue(await until(pilot, lambda: app.screen is screen
                                    and "ctx [" in usage_strip(app)))
        return screen

    def test_a_fresh_session_payload_paints_zero_percent_not_unknown(self):
        async def _run():
            client = FakeChatClient(self.payload(
                [self.QUESTION, self.MARKER], None,
                self.fresh_usage()))
            app = ChatApp(client)
            async with app.run_test(size=(120, 34)) as pilot:
                await pilot.pause(0.1)
                await self.open_screen(pilot, client)
                await pilot.pause(0.1)
                strip = usage_strip(app)
                self.assertIn("ctx [", strip)
                self.assertIn("0%", strip)
                self.assertNotIn("?%", strip)

        asyncio.run(_run())

    def test_a_poll_cycle_through_a_rollover_paints_the_reply_and_the_new_ctx(self):
        async def _run():
            client = FakeChatClient(self.payload(
                [self.QUESTION, self.MARKER], dict(self.LIVE_TURN),
                self.fresh_usage()))
            app = ChatApp(client)
            async with app.run_test(size=(120, 34)) as pilot:
                await pilot.pause(0.1)
                screen = await self.open_screen(pilot, client)
                # 1. the live turn: the strip already says a real 0%
                self.assertTrue(screen._turn_running())
                self.assertIn("0%", usage_strip(app))
                self.assertNotIn("?%", usage_strip(app))

                # 2. the turn ends: the reply is stored, the fresh session has
                #    really spent 20000 of its 200000-token window, and a card
                #    is waiting for the human
                client.payload = self.payload(
                    [self.QUESTION, self.MARKER, self.REPLY], None,
                    self.fresh_usage(total=110040, session_tokens=20040,
                                     context_tokens=20000),
                    confirm=dict(self.CONFIRM))
                await screen._poll_once()
                self.assertTrue(await until(
                    pilot, lambda: "the answer, from a fresh session"
                    in transcript_blocks(app)))
                strip = usage_strip(app)
                self.assertIn("10%", strip)          # 20000 of 200000
                self.assertNotIn("?%", strip)
                self.assertIn("the answer, from a fresh session",
                              transcript_blocks(app))
                self.assertTrue(list(screen.query("#confirm-card")))

                # 3. approving the card still leaves the reply and the real
                #    ctx % on screen
                await screen._resolve_confirm("approve")
                self.assertEqual(client.confirm_calls,
                                 [("c-fresh", "cf-1", "approve")])
                client.payload = self.payload(
                    [self.QUESTION, self.MARKER, self.REPLY], None,
                    self.fresh_usage(total=110040, session_tokens=20040,
                                     context_tokens=20000))
                await screen._poll_once()
                self.assertTrue(await until(
                    pilot, lambda: not list(screen.query("#confirm-card"))))
                await pilot.pause(0.05)
                self.assertIn("the answer, from a fresh session",
                              transcript_blocks(app))
                strip = usage_strip(app)
                self.assertIn("10%", strip)
                self.assertNotIn("?%", strip)

        asyncio.run(_run())


class TextualRequirementTest(unittest.TestCase):
    """With ``FLEET_REQUIRE_TEXTUAL=1`` a missing Textual must fail, not skip."""

    def test_textual_is_available_when_the_run_demands_it(self):
        if not REQUIRE_TEXTUAL:
            return
        self.assertTrue(
            HAVE_TEXTUAL,
            "the run requires Textual (FLEET_REQUIRE_TEXTUAL=%r) but the "
            "package is missing: run the suite with "
            "$HOME/.local/share/fleet-tui-venv/bin/python"
            % os.environ.get("FLEET_REQUIRE_TEXTUAL"))


if __name__ == "__main__":
    unittest.main()
