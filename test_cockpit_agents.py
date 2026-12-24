"""Behavioral tests for the cockpit's live agents.

Two halves:

* the ``TurnBoard`` (``fleet_cockpit_chat``): the activity, step count,
  subagents and bounded sanitized log ring it keeps for the turn that is
  running, and the fade window a finished turn stays readable for;
* the composition of one conversation's agents (``cockpit_server``): its own
  turn plus any subagent, then the queued tasks and the worker/critic attempts
  of every task it submitted, each in the one field shape the panel reads --
  and the log of any one of them.

The engine runs on a scripted in-process runner (no network, no real vibe).
Run from the repo root: python3 -m unittest -q test_cockpit_agents
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cockpit_server
import fleet_cockpit_chat
import redact
from fleet_cockpit_chat import (AGENT_LOG_LINES, RECENT_AGENT_SECONDS,
                               SUBAGENTS_MAX, ChatConfig, ChatEngine,
                               TurnBoard, activity_of, agent_view,
                               local_machine, subagent_label, turn_agent_id)
from fleet_cockpit_store import CockpitStore
from fleet_cockpit_vibe import (ConfirmWaits, ProviderUnavailableError,
                                TurnResult)

# Synthetic secrets, built from pieces so the tree never carries a token-shaped
# string of its own.
FAKE_OPENAI = "".join(["sk", "-", "Q7" * 12])


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.calls = []

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


class StreamRunner:
    """A scripted runner: one TurnResult per run, its entries replayed live.

    ``script`` entries are ``(steps, entries)`` pairs per run: every step hands
    ``on_step(step, entry)`` the entry that produced it, exactly as the
    streaming readers do, so the board learns what the agent is doing.
    """

    provider = "vibe"

    def __init__(self, script, model="deepseek-v4-1-flash-1017", effort="high"):
        self.script = list(script)
        self.model = model
        self.effort = effort
        self.calls = []

    def _next(self, kind, session_id, prompt, output_dir, on_step, budget=None):
        self.calls.append({"kind": kind, "session": session_id, "prompt": prompt,
                           "output_dir": output_dir, "budget": dict(budget or {})})
        script = self.script.pop(0) if self.script else ([], TurnResult("done", False, None))
        if isinstance(script, tuple):
            entries, result = script
        else:
            entries, result = [], script
        for step, entry in enumerate(entries, start=1):
            if on_step is not None:
                on_step(step, entry)
        return result

    def create(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("create", session_id, prompt, output_dir, on_step, budget)

    def resume(self, session_id, workdir, prompt, output_dir, on_step=None,
               budget=None):
        return self._next("resume", session_id, prompt, output_dir, on_step, budget)


def reasoning(text="thinking it over"):
    return {"type": "reasoning", "text": text}


def effect(tool, name):
    return {"type": "effect", "tool": tool, "name": name}


def finished(reply="ok", steps=1):
    return TurnResult(reply, False, {"input_tokens": 5, "output_tokens": 5,
                                     "total_tokens": 10}, steps=steps)


class BoardFixture(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.board = TurnBoard(clock=self.clock)


class BoardActivityTest(BoardFixture):
    def test_a_streamed_entry_says_what_the_agent_is_doing(self):
        self.board.start("c1", role="chat", provider="vibe",
                         model="deepseek-v4-1-flash-1017", effort="high",
                         machine="vivobook")
        self.board.advance("c1", 1)
        self.board.note_entry("c1", effect("bash", "fleet-submit"))
        agent = self.board.agent("c1", turn_agent_id("c1"))
        self.assertEqual(agent["activity"], "bash: fleet-submit")
        self.assertEqual(agent["steps"], 1)
        self.assertEqual(agent["status"], "running")
        # a non-shell tool says what it ran on
        self.board.note_entry("c1", effect("read", "cockpit_server.py"))
        self.assertEqual(self.board.agent("c1", turn_agent_id("c1"))["activity"],
                         "tool: cockpit_server.py")
        # a tool with nothing to name is just the tool
        self.board.note_entry("c1", effect("bash", ""))
        self.assertEqual(self.board.agent("c1", turn_agent_id("c1"))["activity"],
                         "bash")
        # reasoning is thinking, and an entry with no tool at all is a tool step
        self.assertEqual(activity_of(reasoning()), "thinking")
        self.assertEqual(activity_of({"type": "effect"}), "tool")
        self.assertEqual(activity_of(None), "thinking")

    def test_the_identity_of_the_turn_is_kept_and_exposed(self):
        self.board.start("c1", role="boss", provider="antigravity",
                         model="Gemini Neon (High)", effort="high",
                         machine="vivobook")
        agent = self.board.agents("c1")[0]
        self.assertEqual(agent["id"], "turn:c1")
        self.assertEqual(agent["role"], "boss")
        self.assertEqual(agent["provider"], "antigravity")
        self.assertEqual(agent["model"], "Gemini Neon (High)")
        self.assertEqual(agent["effort"], "high")
        self.assertEqual(agent["machine"], "vivobook")
        self.assertEqual(agent["status"], "running")
        self.assertIsNone(agent["finished_at"])
        self.assertIsNone(agent["task_id"])
        self.assertIsInstance(agent["started_at"], float)

    def test_a_fallback_switch_corrects_the_identity(self):
        self.board.start("c1", role="chat", provider="antigravity", model="Neon")
        self.board.update_identity("c1", provider="vibe", model="deepseek")
        agent = self.board.agents("c1")[0]
        self.assertEqual((agent["provider"], agent["model"]), ("vibe", "deepseek"))
        self.assertIn("now running on vibe/deepseek",
                      "\n".join(self.board.agent_log("c1", "turn:c1")))

    def test_the_activity_can_be_set_from_outside(self):
        self.board.start("c1")
        self.board.set_activity("c1", "waiting for confirm")
        self.assertEqual(self.board.agents("c1")[0]["activity"],
                         "waiting for confirm")


    def test_a_step_records_a_brief_snippet_of_what_the_agent_wrote(self):
        """A live log line says more than "thinking" when it can."""
        self.board.start("c1", provider="vibe")
        self.board.note_step("c1", 1, {"type": "reasoning",
                                       "text": "I should read the queue "
                                               "first.\nThen submit."})
        line = self.board.agent_log("c1", "turn:c1")[-1]
        self.assertEqual(line,
                         "[step 1] thinking: I should read the queue first. "
                         "Then submit.")
        # a tool's own output travels with it, and a secret in it is redacted
        self.board.note_step("c1", 2, {"type": "effect", "tool": "bash",
                                       "name": "cat .env",
                                       "output": "API_KEY=%s" % FAKE_OPENAI})
        line = self.board.agent_log("c1", "turn:c1")[-1]
        self.assertTrue(line.startswith("[step 2] bash: cat .env"), line)
        self.assertNotIn(FAKE_OPENAI, line)

    def test_a_log_line_can_name_the_turn_itself(self):
        self.board.start("c1")
        self.board.add_log("c1", "a line for the turn", agent_id="turn:c1")
        self.assertIn("a line for the turn", self.board.agent_log("c1", "turn:c1"))
        # an agent id nobody has is still ignored, not raised
        self.board.add_log("c1", "for nobody", agent_id="turn:nope")
        self.assertNotIn("for nobody", self.board.agent_log("c1", "turn:c1"))

    def test_a_new_identity_clears_the_effort_that_belonged_to_the_old_one(self):
        self.board.start("c1", provider="antigravity", model="Neon", effort="high")
        self.board.update_identity("c1", provider="vibe", model="deepseek")
        self.assertEqual(self.board.agents("c1")[0]["effort"], "")
        self.board.update_identity("c1", effort="medium")
        self.assertEqual(self.board.agents("c1")[0]["effort"], "medium")


class SubagentTest(BoardFixture):
    def test_a_subagent_tool_call_becomes_its_own_agent(self):
        self.board.start("c1", role="boss", provider="antigravity",
                         model="Neon", machine="vivobook")
        self.board.advance("c1", 1)
        self.board.note_entry("c1", effect("subagent", "research the queue"))
        self.board.advance("c1", 2)
        self.board.note_entry("c1", effect("subagent", "research the queue"))
        agents = self.board.agents("c1")
        self.assertEqual([agent["role"] for agent in agents],
                         ["boss", "subagent"])
        sub = agents[1]
        self.assertEqual(sub["id"], "turn:c1:s1")
        self.assertEqual(sub["activity"], "subagent: research the queue")
        self.assertEqual(sub["steps"], 2)
        # its own log, so the turn and the subagent never read alike
        self.assertNotEqual(self.board.agent_log("c1", "turn:c1"),
                            self.board.agent_log("c1", sub["id"]))
        self.assertTrue(any("research the queue" in line
                            for line in self.board.agent_log("c1", sub["id"])))
        # a different subagent gets its own line
        self.board.note_entry("c1", effect("subagent", "write the patch"))
        self.assertEqual([agent["id"] for agent in self.board.agents("c1")],
                         ["turn:c1", "turn:c1:s1", "turn:c1:s2"])

    def test_an_ordinary_tool_is_not_a_subagent(self):
        self.board.start("c1")
        self.board.note_entry("c1", effect("bash", "git status"))
        self.assertIsNone(subagent_label(effect("bash", "git status")))
        self.assertEqual(len(self.board.agents("c1")), 1)

    def test_subagents_are_bounded(self):
        self.board.start("c1")
        for index in range(SUBAGENTS_MAX + 4):
            self.board.note_entry("c1", effect("subagent", "worker %d" % index))
        self.assertEqual(len(self.board.agents("c1")), 1 + SUBAGENTS_MAX)

    def test_a_finished_turn_finishes_its_subagents_too(self):
        self.board.start("c1")
        self.board.note_entry("c1", effect("subagent", "research"))
        self.board.finish("c1")
        agents = self.board.agents("c1")
        self.assertEqual([agent["status"] for agent in agents], ["done", "done"])
        self.assertTrue(all(agent["finished_at"] is not None for agent in agents))


    def test_an_ordinary_fleet_command_spawns_no_subagent(self):
        """A task queue's own vocabulary is not a subagent.

        ``task`` in a command or a path ('/v1/tasks/1', 'test_tasks.py',
        'fleet-tasks') is an ordinary argument of an ordinary tool: only a
        subagent's own tool name may add a row, or the panel would be crowded
        out by every second bash call.
        """
        self.board.start("c1")
        for tool, detail in (("bash", "curl /v1/tasks/1"),
                             ("read", "test_tasks.py"),
                             ("bash", "fleet-tasks list --all"),
                             ("grep", "task_ids")):
            with self.subTest(detail=detail):
                self.assertIsNone(subagent_label(effect(tool, detail)))
                self.board.note_entry("c1", effect(tool, detail))
                self.assertEqual(len(self.board.agents("c1")), 1)
        # a real subagent tool still is one, and so is an explicit marker
        self.assertEqual(subagent_label(effect("invoke_subagent", "research")),
                         "research")
        self.assertEqual(subagent_label({"type": "subagent", "text": "dig"}),
                         "dig")


class BoardLogTest(BoardFixture):
    def test_the_log_ring_is_bounded_and_sanitized(self):
        self.board.start("c1")
        for index in range(AGENT_LOG_LINES + 50):
            self.board.add_log("c1", "line %d" % index)
        lines = self.board.agent_log("c1", "turn:c1")
        # one "started" line plus the ring's own cap
        self.assertLessEqual(len(lines), AGENT_LOG_LINES)
        self.assertEqual(lines[-1], "line %d" % (AGENT_LOG_LINES + 49))
        # a secret written into the log never survives, and neither does a
        # terminal escape sequence
        self.board.add_log("c1", "token %s" % FAKE_OPENAI)
        self.board.add_log("c1", "coloured \x1b[31mred\x1b[0m")
        lines = self.board.agent_log("c1", "turn:c1")
        self.assertNotIn(FAKE_OPENAI, "\n".join(lines))
        self.assertIn("REDACTED", lines[-2])
        self.assertNotIn("\x1b", lines[-1])
        self.assertIn("coloured", lines[-1])

    def test_an_entry_that_arrives_after_the_turn_is_ignored(self):
        self.board.start("c1")
        self.board.finish("c1")
        before = self.board.agent_log("c1", "turn:c1")
        self.board.note_entry("c1", effect("bash", "late"))
        self.board.advance("c1", 9)
        self.assertEqual(self.board.agent_log("c1", "turn:c1"), before)

    def test_an_unknown_agent_has_no_log_and_no_view(self):
        self.board.start("c1")
        self.assertIsNone(self.board.agent("c1", "turn:other"))
        self.assertEqual(self.board.agent_log("c1", "turn:other"), [])
        self.assertEqual(self.board.agent_log("other", "turn:other"), [])
        self.assertIsNone(self.board.agent("other", "turn:other"))


class FadeWindowTest(BoardFixture):
    def test_a_finished_turn_stays_readable_for_the_fade_window(self):
        self.board.start("c1", role="chat", provider="vibe", model="deepseek")
        self.board.advance("c1", 4)
        self.board.finish("c1")
        agent = self.board.agents("c1")[0]
        self.assertEqual(agent["status"], "done")
        self.assertEqual(agent["activity"], "done")
        self.assertEqual(agent["steps"], 4)
        self.assertIsNotNone(agent["finished_at"])
        # the turn itself is idle, so the screen stops painting "thinking..."
        self.assertIsNone(self.board.view("c1"))
        self.assertEqual(self.board.snapshot(), {})
        self.assertIn("done", self.board.agent_log("c1", "turn:c1"))
        # still there just inside the window
        self.clock.advance(RECENT_AGENT_SECONDS - 0.5)
        self.assertEqual(len(self.board.agents("c1")), 1)
        # and gone once it has passed
        self.clock.advance(1.0)
        self.assertEqual(self.board.agents("c1"), [])
        self.assertEqual(self.board.agent_log("c1", "turn:c1"), [])

    def test_a_failed_turn_says_failed(self):
        self.board.start("c1")
        self.board.finish("c1", status="failed")
        agent = self.board.agents("c1")[0]
        self.assertEqual((agent["status"], agent["activity"]), ("failed", "failed"))

    def test_a_second_finish_does_not_overwrite_the_first(self):
        self.board.start("c1")
        self.board.finish("c1", status="failed")
        self.board.finish("c1")
        self.assertEqual(self.board.agents("c1")[0]["status"], "failed")

    def test_a_new_turn_replaces_the_faded_one(self):
        self.board.start("c1")
        self.board.finish("c1")
        self.board.start("c1", role="boss", provider="antigravity")
        agents = self.board.agents("c1")
        self.assertEqual(len(agents), 1)
        self.assertEqual(agents[0]["status"], "running")
        self.assertIsNone(agents[0]["finished_at"])

    def test_the_window_is_configurable(self):
        board = TurnBoard(clock=self.clock, recent_seconds=0.0)
        board.start("c1")
        board.finish("c1")
        self.assertEqual(board.agents("c1"), [])


class MirrorTest(unittest.TestCase):
    def test_the_mirror_keeps_the_agent_identity_but_never_the_log(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "active_turns.json"
        board = TurnBoard(path=path)
        board.start("c1", role="boss", provider="antigravity", model="Neon",
                    effort="high", machine="vivobook")
        board.add_log("c1", "a line that must not reach the disk")
        doc = json.loads(path.read_text())
        entry = doc["turns"]["c1"]
        self.assertEqual(entry["role"], "boss")
        self.assertEqual(entry["machine"], "vivobook")
        self.assertNotIn("log", entry)
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        # a restart reads the same identity back, with an empty log
        again = TurnBoard(path=path)
        agent = again.agents("c1")[0]
        self.assertEqual((agent["role"], agent["provider"], agent["model"]),
                         ("boss", "antigravity", "Neon"))
        self.assertEqual(again.agent_log("c1", "turn:c1"), [])


class SecretNeverReachesTheBoardTest(unittest.TestCase):
    """The activity field is answered by HTTP *and* mirrored to disk, so a
    token a child put on a command line must be redacted before it is stored.

    Both surfaces are checked: the agent view ``GET /v1/conversations/{id}``
    answers with, and the ``active_turns.json`` the board writes.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "active_turns.json"
        self.clock = FakeClock()
        self.board = TurnBoard(path=self.path, clock=self.clock)
        self.board.start("c1", role="chat", provider="vibe",
                         model="deepseek-v4-1-flash-1017")

    def test_a_token_in_a_tool_command_never_reaches_the_activity(self):
        self.board.note_step("c1", 1, effect("bash", "fleet-submit --token %s ."
                                             % FAKE_OPENAI))
        agent = self.board.agents("c1")[0]
        self.assertNotIn(FAKE_OPENAI, agent["activity"])
        self.assertTrue(agent["activity"].startswith("bash: fleet-submit"),
                        agent["activity"])
        self.assertIn("REDACTED", agent["activity"])
        self.assertEqual(agent["steps"], 1)
        # the on-disk mirror carries the same sanitized activity, never the token
        self.assertNotIn(FAKE_OPENAI, self.path.read_text())
        # the log ring is sanitized as well
        self.assertNotIn(FAKE_OPENAI,
                         "\n".join(self.board.agent_log("c1", "turn:c1")))

    def test_an_activity_set_from_outside_is_sanitized_too(self):
        self.board.set_activity("c1", "running %s" % FAKE_OPENAI)
        self.assertNotIn(FAKE_OPENAI, self.board.agents("c1")[0]["activity"])
        self.assertNotIn(FAKE_OPENAI, self.path.read_text())

    def test_a_subagent_label_is_sanitized_and_stays_out_of_the_mirror(self):
        self.board.note_step("c1", 1, effect("subagent",
                                             "run it with %s" % FAKE_OPENAI))
        agents = self.board.agents("c1")
        self.assertEqual([agent["role"] for agent in agents], ["chat", "subagent"])
        self.assertNotIn(FAKE_OPENAI, agents[1]["activity"])
        self.assertEqual(agents[1]["activity"],
                         "subagent: run it with [REDACTED:openai-key]")
        self.assertNotIn(FAKE_OPENAI, self.path.read_text())
        self.assertNotIn(FAKE_OPENAI,
                         "\n".join(self.board.agent_log("c1", agents[1]["id"])))


class MirrorWriteTest(unittest.TestCase):
    """One step rewrites ``active_turns.json`` once, and a log line never does."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.writes = []
        original = fleet_cockpit_chat.atomic_write_bytes

        def counting(path, data):
            self.writes.append(path)
            return original(path, data)

        fleet_cockpit_chat.atomic_write_bytes = counting
        self.addCleanup(setattr, fleet_cockpit_chat, "atomic_write_bytes", original)
        self.board = TurnBoard(path=self.tmp / "active_turns.json",
                               clock=FakeClock())

    def test_a_step_is_one_write_and_a_log_line_is_none(self):
        self.board.start("c1")
        del self.writes[:]
        self.board.note_step("c1", 1, effect("bash", "fleet-submit"))
        self.assertEqual(len(self.writes), 1)
        entry = json.loads((self.tmp / "active_turns.json").read_text())["turns"]["c1"]
        self.assertEqual(entry["step"], 1)
        self.assertEqual(entry["activity"], "bash: fleet-submit")
        # a log ring is memory only: appending a line does not rewrite the file
        self.board.add_log("c1", "another line")
        self.assertEqual(len(self.writes), 1)


class EngineWiringTest(unittest.TestCase):
    """The engine feeds the board without being asked: identity at the start,
    live activity and steps while it runs, done or failed at the end."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.store = CockpitStore(self.tmp / "home")
        self.store.add_project("proj", str(self.repo), None, "local")
        self.clock = FakeClock()
        self.board = TurnBoard(clock=self.clock)
        self.turns = self.tmp / "turns"

    def engine(self, runner, resolve=None, fallback=None):
        return ChatEngine(store=self.store, vibe=runner, turns_dir=str(self.turns),
                          board=self.board, clock=self.clock,
                          waits=ConfirmWaits(clock=self.clock),
                          resolve=resolve, fallback=fallback)

    def conversation(self, pinned=False):
        conversation = self.store.create_conversation("proj", "session-1")
        if pinned:
            conversation = self.store.pin_conversation(conversation["id"])
        return conversation

    def test_a_turn_is_live_on_the_board_while_it_runs_and_done_after(self):
        conversation = self.conversation()
        runner = StreamRunner([([reasoning(), effect("bash", "fleet-submit")],
                                finished("all done", steps=2))])
        engine = self.engine(runner)
        engine.run(conversation["id"], "hello")
        agent = self.board.agents(conversation["id"])[0]
        self.assertEqual(agent["role"], "chat")
        self.assertEqual(agent["provider"], "vibe")
        self.assertEqual(agent["model"], "deepseek-v4-1-flash-1017")
        self.assertEqual(agent["effort"], "high")
        self.assertEqual(agent["machine"], local_machine())
        self.assertEqual(agent["status"], "done")
        self.assertEqual(agent["steps"], 2)
        self.assertIsNotNone(agent["finished_at"])
        log = self.board.agent_log(conversation["id"], agent["id"])
        self.assertTrue(any("bash: fleet-submit" in line for line in log))

    def test_the_board_sees_the_activity_while_the_turn_is_still_running(self):
        conversation = self.conversation()
        seen = {}

        def look(record):
            agent = self.board.agents(conversation["id"])[0]
            seen["activity"] = agent["activity"]
            seen["steps"] = agent["steps"]
            seen["status"] = agent["status"]

        runner = StreamRunner([([reasoning(), effect("bash", "fleet-submit")],
                                finished())],)
        original = runner.create

        def create(session_id, workdir, prompt, output_dir, on_step=None,
                   budget=None):
            result = original(session_id, workdir, prompt, output_dir,
                              on_step=on_step, budget=budget)
            look(None)
            return result

        runner.create = create
        self.engine(runner).run(conversation["id"], "hello")
        # the entry that ran last is what the panel would have shown mid-turn
        self.assertEqual(seen["activity"], "bash: fleet-submit")
        self.assertEqual(seen["steps"], 2)
        self.assertEqual(seen["status"], "running")

    def test_a_boss_turn_is_labelled_boss(self):
        conversation = self.conversation(pinned=True)
        runner = StreamRunner([([], finished())])
        self.engine(runner).run(conversation["id"], "hello")
        self.assertEqual(self.board.agents(conversation["id"])[0]["role"], "boss")

    def test_a_resolved_role_names_the_provider_that_answers(self):
        conversation = self.conversation()
        runner = StreamRunner([([], finished())], model="Neon")
        runner.provider = "antigravity"
        runner.effort = "high"
        engine = self.engine(
            runner,
            resolve=lambda project: {"provider": "antigravity", "model": "Neon",
                                     "effort": "high"})
        engine.run(conversation["id"], "hello")
        agent = self.board.agents(conversation["id"])[0]
        self.assertEqual((agent["provider"], agent["model"], agent["effort"]),
                         ("antigravity", "Neon", "high"))

    def test_a_turn_that_raises_ends_failed(self):
        conversation = self.conversation()

        class Boom(StreamRunner):
            def create(self, *args, **kwargs):
                raise RuntimeError("the runner died")

        with self.assertRaises(RuntimeError):
            self.engine(Boom([])).run(conversation["id"], "hello")
        agent = self.board.agents(conversation["id"])[0]
        self.assertEqual(agent["status"], "failed")

    def test_a_fallback_turn_reports_the_provider_that_answered(self):
        conversation = self.conversation()

        class Refusing(StreamRunner):
            def create(self, *args, **kwargs):
                raise ProviderUnavailableError("antigravity", "signed out")

        fallback_runner = StreamRunner([([], finished("from the fallback"))],
                                       model="mistral-large-4-0")
        engine = ChatEngine(
            store=self.store, vibe=Refusing([]),
            turns_dir=str(self.turns), board=self.board, clock=self.clock,
            waits=ConfirmWaits(clock=self.clock),
            resolve=lambda project: {"provider": "antigravity", "model": "Neon",
                                     "effort": "high"},
            runner_factory=lambda role: (Refusing([]) if role["provider"] == "antigravity"
                                         else fallback_runner),
            fallback={"provider": "vibe", "model": "mistral-large-4-0",
                      "effort": "high"})
        engine.run(conversation["id"], "hello")
        agent = self.board.agents(conversation["id"])[0]
        self.assertEqual(agent["provider"], "vibe")
        self.assertEqual(agent["model"], "mistral-large-4-0")


class AgentViewTest(unittest.TestCase):
    def test_a_view_carries_every_field_the_panel_reads(self):
        view = agent_view({"id": "turn:c1", "role": "chat", "provider": "vibe",
                           "model": "deepseek", "effort": "high",
                           "machine": "vivobook", "status": "running",
                           "activity": "thinking", "steps": 3,
                           "started_at": 1.0, "finished_at": None})
        self.assertEqual(set(view), {"id", "role", "provider", "model", "effort",
                                     "machine", "status", "activity", "steps",
                                     "started_at", "finished_at", "task_id",
                                     "short_name"})
        self.assertEqual(view["steps"], 3)
        self.assertIsNone(view["task_id"])
        # a chat turn has no short task name: the field says so, empty
        self.assertEqual(view["short_name"], "")

    def test_a_view_never_invents_a_number(self):
        view = agent_view({"id": "task:1", "status": "queued"})
        self.assertIsNone(view["steps"])
        self.assertIsNone(view["started_at"])
        self.assertIsNone(view["finished_at"])
        self.assertEqual(view["role"], "chat")
        self.assertIsNone(agent_view(None))


class QueueAgentsTest(unittest.TestCase):
    """The agents a conversation's submitted tasks contribute."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        root = self.tmp
        self.store = CockpitStore(root / "home")
        self.store.add_project("p", str(root / "r"), None, "local")
        self.board = TurnBoard(clock=FakeClock())
        self.queue = StubQueue()
        self.state = cockpit_server.CockpitState(
            store=self.store, vibe=None, projects_root=str(root / "projects"),
            turns_dir=str(root / "turns"), queue_actions=self.queue)
        self.state.active_turns = self.board
        self.conversation = self.store.create_conversation("p", "sid")

    def agents(self):
        return cockpit_server.conversation_agents(
            self.state, self.store.get_conversation(self.conversation["id"]))

    def test_a_worker_and_a_critic_attempt_of_a_submitted_task(self):
        self.store.record_task(self.conversation["id"], "t1")
        self.queue.docs["t1"] = {
            "id": "t1", "status": "review_pending",
            "attempts": [
                {"id": "worker_abc", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "done", "started": 10.0,
                 "ended": 20.0, "exit_code": 0, "verdict": None},
                {"id": "review_def", "kind": "review", "runner": "vivobook",
                 "provider": "claude", "status": "launching", "started": 21.0,
                 "ended": None, "verdict": None},
            ],
        }
        agents = self.agents()
        self.assertEqual([agent["id"] for agent in agents],
                         ["attempt:worker_abc", "attempt:review_def"])
        worker, critic = agents
        self.assertEqual((worker["role"], worker["status"]), ("worker", "done"))
        self.assertEqual(worker["activity"], "patch ready")
        self.assertEqual(worker["machine"], "worker1")
        self.assertEqual(worker["provider"], "vibe")
        self.assertEqual(worker["task_id"], "t1")
        self.assertEqual((worker["started_at"], worker["finished_at"]),
                         (10.0, 20.0))
        self.assertEqual((critic["role"], critic["status"]),
                         ("critic", "running"))
        self.assertEqual(critic["activity"], "reviewing the patch")
        for agent in agents:
            self.assertEqual(set(agent), {"id", "role", "provider", "model",
                                          "effort", "machine", "status",
                                          "activity", "steps", "started_at",
                                          "finished_at", "task_id",
                                          "short_name"})

    def test_a_queued_task_is_an_agent_without_an_attempt(self):
        self.store.record_task(self.conversation["id"], "t2")
        self.queue.docs["t2"] = {"id": "t2", "status": "queued", "attempts": []}
        agent = self.agents()[0]
        self.assertEqual((agent["id"], agent["role"], agent["status"]),
                         ("task:t2", "worker", "queued"))
        self.assertEqual(agent["activity"], "queued")
        self.assertEqual(agent["machine"], "")

    def test_a_stopped_attempt_says_so_and_a_review_names_its_verdict(self):
        self.store.record_task(self.conversation["id"], "t3")
        self.queue.docs["t3"] = {
            "id": "t3", "status": "escalated",
            "attempts": [
                {"id": "worker_x", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "ambiguous", "started": 1.0,
                 "ended": 2.0},
                {"id": "review_y", "kind": "review", "runner": "vivobook",
                 "provider": "claude", "status": "done", "started": 3.0,
                 "ended": 4.0, "verdict": {"verdict": "reject"}},
            ],
        }
        worker, critic = self.agents()
        self.assertEqual(worker["status"], "failed")
        self.assertEqual(worker["activity"], "stopped (ambiguous)")
        self.assertEqual((critic["status"], critic["activity"]),
                         ("done", "verdict reject"))

    def test_the_live_turn_comes_first_and_a_pending_card_is_named(self):
        self.store.record_task(self.conversation["id"], "t1")
        self.queue.docs["t1"] = {"id": "t1", "status": "queued", "attempts": []}
        self.board.start(self.conversation["id"], role="chat", provider="vibe")
        self.conversation = self.store.pin_conversation(self.conversation["id"])
        agents = self.agents()
        self.assertEqual([agent["id"] for agent in agents],
                         ["turn:%s" % self.conversation["id"], "task:t1"])
        self.state.confirms.prepare(self.conversation["id"], "restart_cockpit",
                                    "restart the cockpit", {})
        self.assertEqual(self.agents()[0]["activity"], "waiting for confirm")

    def test_a_dead_queue_degrades_to_the_live_turn_only(self):
        self.store.record_task(self.conversation["id"], "t1")
        self.board.start(self.conversation["id"])
        self.queue.reject = cockpit_server.QueueUnreachable("down")
        agents = self.agents()
        self.assertEqual(len(agents), 1)
        self.assertEqual(agents[0]["role"], "chat")

    def test_a_dead_queue_keeps_the_recorded_tasks_as_unknown(self):
        """An unreachable queue means "unknown", never "the tasks are gone"."""
        self.store.record_task(self.conversation["id"], "t1")
        self.store.record_task(self.conversation["id"], "t2")
        self.queue.reject = cockpit_server.QueueUnreachable("down")
        conversation = self.store.get_conversation(self.conversation["id"])
        # the helper distinguishes "cannot answer" from "nothing recorded"
        docs = cockpit_server.conversation_task_docs(self.state, conversation)
        self.assertIsNone(docs)
        expected = [{"id": "t1", "status": "unknown"},
                    {"id": "t2", "status": "unknown"}]
        self.assertEqual(cockpit_server.conversation_tasks(
            self.state, conversation, docs=docs), expected)
        # and a caller that fetched nothing gets the same answer
        self.assertEqual(cockpit_server.conversation_tasks(
            self.state, conversation), expected)
        # a conversation that never recorded a task is still empty
        quiet = self.store.create_conversation("p", "sid-quiet")
        quiet = self.store.get_conversation(quiet["id"])
        self.assertEqual(cockpit_server.conversation_task_docs(
            self.state, quiet), [])
        self.assertEqual(cockpit_server.conversation_tasks(
            self.state, quiet, docs=[]), [])

    def test_a_queued_task_with_an_ai_block_names_its_role(self):
        """Every shape of ``ai`` is read safely: no crash, no 'None' string."""
        self.store.record_task(self.conversation["id"], "t4")
        cases = (
            ({}, ("", "", "")),
            ({"worker": None}, ("", "", "")),
            ({"worker": {}}, ("", "", "")),
            ({"critic": None}, ("", "", "")),
            ({"worker": {"provider": "vibe",
                         "model": "deepseek-v4-1-flash-1017",
                         "effort": "high"}},
             ("vibe", "deepseek-v4-1-flash-1017", "high")),
        )
        for ai, expected in cases:
            with self.subTest(ai=ai):
                self.queue.docs["t4"] = {"id": "t4", "status": "queued",
                                         "attempts": [], "ai": ai}
                agent = self.agents()[0]
                self.assertEqual((agent["provider"], agent["model"],
                                  agent["effort"]), expected)
                self.assertNotIn("None", (agent["provider"], agent["model"],
                                          agent["effort"]))
        # an ai block with a None role must not crash a task with attempts
        self.queue.docs["t5"] = {
            "id": "t5", "status": "running", "ai": {"worker": None},
            "attempts": [{"id": "w5", "kind": "worker", "runner": "worker1",
                          "provider": "vibe", "status": "running",
                          "started": 5.0, "ended": None}],
        }
        self.store.record_task(self.conversation["id"], "t5")
        agent = [item for item in self.agents()
                 if item["id"] == "attempt:w5"][0]
        self.assertEqual((agent["provider"], agent["model"], agent["effort"]),
                         ("vibe", "", ""))

    def test_a_running_attempt_is_running_and_carries_its_model(self):
        self.store.record_task(self.conversation["id"], "t6")
        self.queue.docs["t6"] = {
            "id": "t6", "status": "running",
            "ai": {"worker": {"provider": "vibe",
                              "model": "deepseek-v4-1-flash-1017",
                              "effort": "high"}},
            "attempts": [{"id": "w6", "kind": "worker", "runner": "worker1",
                          "provider": "vibe", "status": "running",
                          "started": 5.0, "ended": None}],
        }
        agent = self.agents()[0]
        self.assertEqual((agent["status"], agent["activity"]),
                         ("running", "writing the patch"))
        self.assertEqual((agent["model"], agent["effort"]),
                         ("deepseek-v4-1-flash-1017", "high"))

    def test_a_pending_card_never_hides_a_working_subagent(self):
        self.board.start(self.conversation["id"], role="boss", provider="vibe")
        self.board.note_step(self.conversation["id"], 1,
                             {"type": "effect", "tool": "subagent",
                              "name": "research the queue"})
        self.conversation = self.store.pin_conversation(self.conversation["id"])
        self.state.confirms.prepare(self.conversation["id"], "restart_cockpit",
                                    "restart the cockpit", {})
        agents = self.agents()
        self.assertEqual(agents[0]["activity"], "waiting for confirm")
        self.assertEqual(agents[1]["role"], "subagent")
        self.assertEqual(agents[1]["activity"],
                         "subagent: research the queue")

    def test_a_turn_log_is_read_from_the_board_without_the_queue(self):
        self.store.record_task(self.conversation["id"], "t7")
        self.queue.docs["t7"] = {"id": "t7", "status": "queued", "attempts": []}
        self.board.start(self.conversation["id"], role="chat", provider="vibe")
        conversation = self.store.get_conversation(self.conversation["id"])
        self.queue.calls.clear()
        answer = cockpit_server.agent_log_view(
            self.state, conversation, turn_agent_id(self.conversation["id"]))
        self.assertEqual(answer["agent_id"],
                         turn_agent_id(self.conversation["id"]))
        self.assertTrue(answer["running"])
        self.assertIn("started (vibe", "\n".join(answer["lines"]))
        # a local ring is read from the board: the queue was never asked
        self.assertEqual(self.queue.calls, [])
        # and a turn of another conversation is still a 404
        with self.assertRaises(cockpit_server.HttpError) as raised:
            cockpit_server.agent_log_view(self.state, conversation,
                                          "turn:elsewhere")
        self.assertEqual((raised.exception.status, raised.exception.message),
                         (404, "unknown agent"))

    def test_a_task_the_queue_forgot_is_skipped(self):
        self.store.record_task(self.conversation["id"], "gone")
        self.queue.reject = cockpit_server.QueueRejected(404, "unknown task")
        self.assertEqual(self.agents(), [])


class StubQueue:
    """In-process stand-in for cockpit_server.QueueActions."""

    def __init__(self):
        self.docs = {}
        self.logs = {}
        self.reject = None
        self.calls = []

    def task(self, task_id, timeout=None):
        self.calls.append(("task", task_id, timeout))
        if self.reject is not None:
            raise self.reject
        if task_id not in self.docs:
            raise cockpit_server.QueueRejected(404, "unknown task")
        return dict(self.docs[task_id])

    def task_log(self, task_id, timeout=None):
        self.calls.append(("log", task_id, timeout))
        if self.reject is not None:
            raise self.reject
        return self.logs.get(task_id, ("log of %s" % task_id, False))


class ShortTaskNameAgentsTest(QueueAgentsTest):
    """The short name the boss queued a task under reaches the running agents."""

    def test_a_worker_and_a_critic_carry_the_tasks_short_name(self):
        self.store.record_task(self.conversation["id"], "t1")
        self.queue.docs["t1"] = {
            "id": "t1", "status": "reviewing", "short_name": "panel-wrap",
            "ai": {"worker": {"provider": "vibe",
                              "model": "mistral-large-4-0"},
                   "critic": {"provider": "claude",
                              "model": "claude-sonnet-4-6"}},
            "attempts": [
                {"id": "worker_abc", "kind": "worker", "runner": "worker1",
                 "provider": "vibe", "status": "running", "started": 10.0,
                 "ended": None, "exit_code": 0, "verdict": None},
                {"id": "review_def", "kind": "review", "runner": "vivobook",
                 "provider": "claude", "status": "running", "started": 11.0,
                 "ended": None, "verdict": None},
            ],
        }
        worker, critic = self.agents()
        self.assertEqual(worker["short_name"], "panel-wrap")
        self.assertEqual(critic["short_name"], "panel-wrap (review)")
        # the real model is what the panel names, never the provider word
        self.assertEqual(worker["model"], "mistral-large-4-0")
        self.assertEqual(critic["model"], "claude-sonnet-4-6")
        model = __import__("fleet_tui_model")
        line = model.agent_line(worker, now=20.0)
        self.assertIn("mistral-large-4-0", line)
        self.assertIn("worker", line)
        self.assertIn("@worker1", line)
        self.assertIn("panel-wrap", line)
        self.assertIn("writing", line)
        self.assertIn("10s", line)
        self.assertNotIn("\n", line)
        review = model.agent_line(critic, now=20.0)
        self.assertIn("claude-sonnet-4-6", review)
        self.assertIn("critic", review)
        self.assertIn("reviewing", review)
        self.assertIn("panel-wrap", review)

    def test_a_queued_task_carries_it_too(self):
        self.store.record_task(self.conversation["id"], "t2")
        self.queue.docs["t2"] = {"id": "t2", "status": "queued",
                                 "short_name": "tidy the rows", "attempts": []}
        agent = self.agents()[0]
        self.assertEqual(agent["short_name"], "tidy the rows")
        model = __import__("fleet_tui_model")
        line = model.agent_line(agent)
        self.assertIn("tidy the rows", line)
        self.assertNotIn("\n", line)

    def test_a_task_without_a_name_says_so(self):
        self.store.record_task(self.conversation["id"], "t3")
        self.queue.docs["t3"] = {"id": "t3", "status": "queued", "attempts": []}
        self.assertEqual(self.agents()[0]["short_name"], "")


class ReadableMachineNameTest(unittest.TestCase):
    """``socket.gethostname()`` answers ``openclaw-server`` on worker1."""

    def test_the_host_names_fold_onto_the_readable_one(self):
        readable = fleet_cockpit_chat.readable_machine
        self.assertEqual(readable("openclaw-server"), "worker1")
        self.assertEqual(readable("oracle-worker-1"), "worker1")
        self.assertEqual(readable("oracle-main-fleet"), "oracle-main")
        self.assertEqual(readable("vivobook"), "vivobook")
        # a custom runner name is preserved
        self.assertEqual(readable("mini-mac"), "mini-mac")
        self.assertEqual(readable(None), "")

    def test_local_machine_prefers_the_cockpit_host_and_never_the_hostname(self):
        with mock.patch.object(fleet_cockpit_chat.socket, "gethostname",
                               lambda: "openclaw-server"):
            with mock.patch.dict(os.environ, {"FLEET_RUNNER": "",
                                              "FLEET_RUNNER_NAME": "",
                                              "HOSTNAME": ""}):
                self.assertEqual(fleet_cockpit_chat.local_machine(), "worker1")
                # the cockpit's own --cockpit-host wins, normalized
                self.assertEqual(
                    fleet_cockpit_chat.local_machine("oracle-worker-1"), "worker1")
                self.assertEqual(
                    fleet_cockpit_chat.local_machine("vivobook"), "vivobook")

    def test_a_board_remembers_the_cockpit_host(self):
        board = TurnBoard(clock=FakeClock(), machine="oracle-worker-1")
        self.assertEqual(board.machine, "worker1")
        board.start("c1", role="boss", provider="vibe", model="mistral-large-4-0")
        agent = board.agents("c1")[0]
        self.assertEqual(agent["machine"], "worker1")
        self.assertNotIn("openclaw-server", agent["machine"])


if __name__ == "__main__":
    unittest.main()
