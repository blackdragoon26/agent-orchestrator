#!/usr/bin/env python3
"""The chat's queue: messages typed while a turn is already running.

Enter in the chat input never interrupts a running turn and never drops what
was typed: the message joins that conversation's FIFO line, the ``queued``
strip under the transcript shows it in the order it will run, and the oldest
message starts as its own turn the moment the running one ends. Everything
here is driven through real Textual pilots (the same fakes and the same helper
machinery as ``test_fleet_tui``), plus the pure queue helpers of
``fleet_tui_model`` on their own.
"""

import asyncio
import threading
import unittest

# test_fleet_tui goes first: without Textual it puts stand-ins in place.
from test_fleet_tui import (
    HAVE_TEXTUAL,
    _FakeClient,
    _FakeCockpit,
    _chat_lines,
    _cockpit_conversation,
    _until,
    _widget_plain,
)
import fleet_tui
import fleet_tui_model


class _OrderedCockpit(_FakeCockpit):
    """A cockpit that also records whether a turn was live when it was asked.

    A message accepted while another turn of the same conversation was still
    running is exactly the concurrency the queue must never produce, so the
    test can assert it directly instead of inferring it from the transcript.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.live_at_send = []

    def send_message(self, conversation_id, text, async_=False):
        self.live_at_send.append(bool(self.turns.get(str(conversation_id))))
        return super().send_message(conversation_id, text, async_=async_)


class _WaitingCockpit(_OrderedCockpit):
    """A cockpit whose conversation answer also reports a waiting activation.

    ``activation_waiting_for`` is what the real server puts on the conversation
    and queue payloads next to ``updating``: the runners an activation that
    stood down for them is waiting for.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.activation_waiting_for = []

    def get_conversation(self, conversation_id):
        doc = super().get_conversation(conversation_id)
        doc["activation_waiting_for"] = list(self.activation_waiting_for)
        return doc


class _ServerQueueCockpit(_OrderedCockpit):
    """A cockpit that keeps the queue on worker1 while a turn and tasks run.

    Its conversation answer carries the same ``queued_messages`` and
    ``job_state`` the real server publishes, so every poll exercises the
    server-side queue path exactly as a live chat does.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.server_queues = {}

    def get_conversation(self, conversation_id):
        doc = super().get_conversation(conversation_id)
        cid = str(conversation_id)
        doc["queued_messages"] = [dict(item)
                                  for item in self.server_queues.get(cid) or []]
        doc["job_state"] = {
            "waiting_tasks": [], "needs_continue": False, "continue_reason": "",
            "stuck_paused": False, "stuck_reason": "", "updating": False,
            "busy": True,
        }
        return doc

    def enqueue_message(self, cid, text, front=False, client_id=""):
        self._record("enqueue_message", (cid, text, front, client_id))
        cid = str(cid)
        queue = self.server_queues.setdefault(cid, [])
        item = {"id": "mq_%d" % (len(queue) + 1), "text": str(text),
                "created_at": self.now}
        if front:
            queue.insert(0, item)
        else:
            queue.append(item)
        return {"item": dict(item),
                "queued_messages": [dict(entry) for entry in queue],
                "started": False, "turn": None, "updating": False}


class TestChatQueueModel(unittest.TestCase):
    """The pure queue: order, slots, the edit pause and the panel's words."""

    def test_messages_keep_the_order_they_were_queued_in(self):
        queue = []
        fleet_tui_model.chat_queue_add(queue, "first", 1)
        fleet_tui_model.chat_queue_add(queue, "second", 2)
        fleet_tui_model.chat_queue_add(queue, "third", 3)
        self.assertEqual([item["text"] for item in queue],
                         ["first", "second", "third"])
        self.assertEqual(fleet_tui_model.chat_queue_head(queue)["text"], "first")

    def test_dispatch_takes_one_message_at_a_time_oldest_first(self):
        queue = []
        fleet_tui_model.chat_queue_add(queue, "first", 1)
        fleet_tui_model.chat_queue_add(queue, "second", 2)
        self.assertEqual(fleet_tui_model.chat_queue_take(queue)["text"], "first")
        self.assertEqual([item["text"] for item in queue], ["second"])
        self.assertEqual(fleet_tui_model.chat_queue_take(queue)["text"], "second")
        self.assertIsNone(fleet_tui_model.chat_queue_take(queue))
        self.assertEqual(queue, [])

    def test_editing_the_oldest_message_pauses_the_whole_line(self):
        queue = []
        fleet_tui_model.chat_queue_add(queue, "first", 1)
        fleet_tui_model.chat_queue_add(queue, "second", 2)
        fleet_tui_model.chat_queue_begin_edit(queue, 1)
        self.assertTrue(fleet_tui_model.chat_queue_paused(queue))
        self.assertIsNone(fleet_tui_model.chat_queue_next(queue))
        # nothing overtakes the message being edited
        self.assertIsNone(fleet_tui_model.chat_queue_take(queue))
        self.assertEqual([item["text"] for item in queue], ["first", "second"])
        # saving unpauses it, with the text the user typed
        self.assertEqual(
            fleet_tui_model.chat_queue_save_edit(queue, 1, "first, edited")["text"],
            "first, edited")
        self.assertFalse(fleet_tui_model.chat_queue_paused(queue))
        self.assertEqual(fleet_tui_model.chat_queue_take(queue)["text"],
                         "first, edited")

    def test_an_emptied_slot_is_a_removal_not_a_blank_message(self):
        queue = []
        fleet_tui_model.chat_queue_add(queue, "first", 1)
        fleet_tui_model.chat_queue_begin_edit(queue, 1)
        self.assertIsNone(fleet_tui_model.chat_queue_save_edit(queue, 1, "   "))
        self.assertEqual(queue, [])

    def test_cancelling_an_edit_keeps_the_text_it_started_with(self):
        queue = []
        fleet_tui_model.chat_queue_add(queue, "first", 1)
        fleet_tui_model.chat_queue_begin_edit(queue, 1)
        item = fleet_tui_model.chat_queue_cancel_edit(queue, 1)
        self.assertFalse(item["editing"])
        self.assertEqual(item["text"], "first")
        self.assertEqual(fleet_tui_model.chat_queue_take(queue)["text"], "first")

    def test_a_stale_edit_or_cancel_names_nothing_and_changes_nothing(self):
        queue = []
        fleet_tui_model.chat_queue_add(queue, "first", 1)
        fleet_tui_model.chat_queue_take(queue)
        self.assertIsNone(fleet_tui_model.chat_queue_find(queue, 1))
        self.assertIsNone(fleet_tui_model.chat_queue_begin_edit(queue, 1))
        self.assertIsNone(fleet_tui_model.chat_queue_save_edit(queue, 1, "late"))
        self.assertIsNone(fleet_tui_model.chat_queue_cancel_edit(queue, 1))
        self.assertIsNone(fleet_tui_model.chat_queue_remove(queue, 1))
        self.assertEqual(queue, [])

    def test_the_panel_is_labelled_queued_numbered_and_empty_when_idle(self):
        self.assertEqual(fleet_tui_model.chat_queue_lines([]), [])
        self.assertEqual(fleet_tui_model.chat_queue_heading([]), "")
        queue = []
        fleet_tui_model.chat_queue_add(queue, "second ask", 1)
        fleet_tui_model.chat_queue_add(queue, "third ask\nmore", 2)
        lines = fleet_tui_model.chat_queue_lines(queue)
        self.assertTrue(lines[0].startswith("queued"), lines[0])
        self.assertIn("2 messages", lines[0])
        self.assertEqual(lines[1], "1. second ask")
        # one message per row, its own first line only, in order
        self.assertEqual(lines[2], "2. third ask")
        fleet_tui_model.chat_queue_begin_edit(queue, 1)
        self.assertIn("editing", fleet_tui_model.chat_queue_lines(queue)[1])
        # a narrow panel clips instead of overflowing
        for line in fleet_tui_model.chat_queue_lines(queue, width=24):
            self.assertLessEqual(len(line), 24, line)

    def test_the_status_line_counts_what_waits(self):
        queue = []
        self.assertEqual(fleet_tui_model.chat_queue_status(queue), "")
        fleet_tui_model.chat_queue_add(queue, "one", 1)
        self.assertEqual(fleet_tui_model.chat_queue_status(queue),
                         "queued, runs next")
        fleet_tui_model.chat_queue_add(queue, "two", 2)
        self.assertEqual(fleet_tui_model.chat_queue_status(queue),
                         "queued, 2 waiting, run in order")


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiChatQueue(unittest.TestCase):
    """The chat screen's queue: Enter mid-turn, the strip, edit/cancel, dispatch."""

    NOW = 2000.0

    def _app(self, cockpit, ascii_only=False):
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            ascii_only=ascii_only,
            clock=lambda: self.NOW,
            cockpit_client=cockpit,
        )

    def _cockpit(self, *conversation_ids):
        """A cockpit with one conversation per id (``c1`` when none is given)."""
        cockpit = _OrderedCockpit(now=self.NOW)
        conversations = []
        for cid in conversation_ids or ("c1",):
            conv = _cockpit_conversation(cid, "alpha", "chat %s" % cid, 30.0)
            cockpit.add_conversation(conv, messages=[])
            conversations.append(conv)
        return cockpit, conversations

    async def _open(self, pilot, app, conversation):
        """Push one chat screen with the app's own queue store, and wait for it."""
        screen = fleet_tui.ChatScreen(
            conversation=conversation,
            vibe_home="/tmp",
            agent_clock=lambda: self.NOW,
            queues=app._chat_queues,
        )
        screen._poll_delay = 0.02
        screen._retry_delay = 0
        app.push_screen(screen)
        self.assertTrue(await _until(pilot, lambda: app.screen is screen))
        return screen

    async def _busy_chat(self, pilot, cockpit, screen, text="first ask"):
        """Start one live turn that stays live until ``turn_gate`` is set."""
        cockpit.turn_gate = threading.Event()
        await screen._send(text)
        self.assertTrue(await _until(
            pilot,
            lambda: any(line.startswith("thinking...") for line in _chat_lines(pilot.app))))

    @staticmethod
    def _panel(screen):
        return screen.query_one("#chat-queue")

    def _panel_lines(self, screen):
        """The strip's own words: its heading, then one row per waiting message."""
        panel = self._panel(screen)
        lines = [_widget_plain(panel.query_one(".chat-queued-heading")).strip()]
        for row in panel.query(".chat-queued-row"):
            lines.append(_widget_plain(row.query_one(".chat-queued-text")).strip())
        return [line for line in lines if line]

    def _panel_buttons(self, screen, kind):
        return list(self._panel(screen).query(".chat-queued-%s" % kind))

    def test_enter_mid_turn_queues_the_message_and_shows_it_as_queued(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                # an idle chat has no strip at all: nothing is painted over
                self.assertFalse(self._panel(screen).display)
                await self._busy_chat(pilot, cockpit, screen)
                await pilot.press(*list("second ask"))
                await pilot.press("enter")
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 1))
                # queued, not sent: the running turn is untouched and continues
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                self.assertEqual(screen._queue[0]["text"], "second ask")
                self.assertTrue(any(line.startswith("thinking...")
                                    for line in _chat_lines(app)))
                # the input is empty again, ready for the next message
                self.assertEqual(screen.query_one("#chat-input").text, "")
                # the strip says queued, numbers the message and offers actions
                self.assertTrue(await _until(
                    pilot, lambda: self._panel(screen).display))
                lines = self._panel_lines(screen)
                self.assertTrue(lines[0].startswith("queued"), lines)
                self.assertIn("1. second ask", lines)
                self.assertEqual(len(self._panel_buttons(screen, "edit")), 1)
                self.assertEqual(len(self._panel_buttons(screen, "cancel")), 1)
                # the transcript says nothing about the queue: the strip above
                # the input is the only place a waiting message appears
                self.assertFalse([line for line in _chat_lines(app)
                                  if "queued" in line or "second ask" in line],
                                 _chat_lines(app))
                # the turn ends and the queued message runs next, by itself
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 2))
                self.assertEqual(
                    cockpit.calls_of("send_message")[1][1],
                    ("c1", "second ask", True))
                self.assertTrue(await _until(
                    pilot, lambda: not self._panel(screen).display))
                self.assertEqual(screen._queue, [])

        asyncio.run(_run())

    def test_an_idle_chat_sends_at_once_and_blank_input_is_still_ignored(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                # whitespace only: nothing is queued and nothing is sent
                await pilot.press(*list("    "))
                await pilot.press("enter")
                await pilot.pause(0.1)
                self.assertEqual(cockpit.calls_of("send_message"), [])
                self.assertEqual(screen._queue, [])
                self.assertFalse(self._panel(screen).display)
                # an idle chat (no turn, no queued message) sends immediately
                await pilot.press(*list("hello there"))
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 1))
                self.assertEqual(cockpit.calls_of("send_message")[0][1],
                                 ("c1", "hello there", True))
                self.assertEqual(screen._queue, [])

        asyncio.run(_run())

    def test_queued_messages_run_in_order_one_turn_each(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                await self._busy_chat(pilot, cockpit, screen, text="first ask")
                await screen._send("second ask")
                await screen._send("third ask")
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 2))
                self.assertEqual([item["text"] for item in screen._queue],
                                 ["second ask", "third ask"])
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 3))
                sends = [call[1] for call in cockpit.calls_of("send_message")]
                # strictly FIFO, one message per turn, never merged
                self.assertEqual(sends, [("c1", "first ask", True),
                                         ("c1", "second ask", True),
                                         ("c1", "third ask", True)])
                # and never dispatched while another turn was still running
                self.assertEqual(cockpit.live_at_send, [False, False, False])
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("pong: third ask" in line for line in _chat_lines(app))))
                self.assertEqual(screen._queue, [])
                self.assertFalse(self._panel(screen).display)

        asyncio.run(_run())

    def test_a_waiting_message_can_be_edited_and_saves_back_into_its_slot(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                await self._busy_chat(pilot, cockpit, screen)
                await screen._send("second ask")
                await screen._send("third ask")
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 2))
                # ctrl+o loads the oldest waiting message into the input
                await pilot.press("ctrl+o")
                self.assertTrue(await _until(
                    pilot, lambda: screen._queue_edit_id is not None))
                self.assertEqual(screen.query_one("#chat-input").text, "second ask")
                self.assertTrue(screen._queue[0]["editing"])
                self.assertIn("editing", self._panel_lines(screen)[1])
                # enter saves it back into that same slot, and sends nothing
                screen.query_one("#chat-input").text = "second ask, edited"
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot,
                    lambda: screen._queue
                    and screen._queue[0]["text"] == "second ask, edited"))
                self.assertIsNone(screen._queue_edit_id)
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                self.assertEqual([item["text"] for item in screen._queue],
                                 ["second ask, edited", "third ask"])
                self.assertFalse(screen._queue[0]["editing"])
                # the row's own button edits the message that row stands for
                await pilot.click(self._panel_buttons(screen, "edit")[1])
                self.assertTrue(await _until(
                    pilot, lambda: screen._queue_edit_id == screen._queue[1]["id"]))
                self.assertEqual(screen.query_one("#chat-input").text, "third ask")
                # ctrl+g throws the edit away, leaving the message queued
                await pilot.press("ctrl+g")
                self.assertTrue(await _until(
                    pilot, lambda: screen._queue_edit_id is None))
                self.assertFalse(any(item["editing"] for item in screen._queue))
                self.assertEqual(len(screen._queue), 2)
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)

        asyncio.run(_run())

    def test_a_waiting_message_can_be_cancelled_and_the_strip_disappears(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                await self._busy_chat(pilot, cockpit, screen)
                await screen._send("second ask")
                await screen._send("third ask")
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 2))
                self.assertTrue(await _until(
                    pilot, lambda: len(self._panel_buttons(screen, "cancel")) == 2))
                # the first row's cancel button drops exactly that message
                await pilot.click(self._panel_buttons(screen, "cancel")[0])
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 1))
                self.assertEqual([item["text"] for item in screen._queue],
                                 ["third ask"])
                # what still waits renumbers, still under the same label
                lines = self._panel_lines(screen)
                self.assertIn("queued (1 message)", lines[0])
                self.assertIn("1. third ask", lines)
                # and ctrl+g drops the oldest waiting message too
                await pilot.press("ctrl+g")
                self.assertTrue(await _until(pilot, lambda: screen._queue == []))
                self.assertFalse(self._panel(screen).display)
                self.assertEqual(self._panel_lines(screen), [])
                # the running turn was never interrupted or duplicated
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)

        asyncio.run(_run())

    def test_an_edit_pauses_dispatch_until_it_is_saved(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                await self._busy_chat(pilot, cockpit, screen)
                await screen._send("second ask")
                await screen._send("third ask")
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 2))
                # the oldest message is open in the editor when the turn ends
                await pilot.press("ctrl+o")
                self.assertTrue(await _until(
                    pilot, lambda: screen._queue_edit_id is not None))
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot,
                    lambda: any("pong: first ask" in line for line in _chat_lines(app))))
                await pilot.pause(0.2)
                # nothing was sent out from under the half-finished edit
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                self.assertEqual(len(screen._queue), 2)
                self.assertIn("editing", self._panel_lines(screen)[1])
                # saving it releases the line, and it goes out as its own turn
                screen.query_one("#chat-input").text = "second ask, edited"
                await pilot.press("enter")
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) >= 2))
                self.assertEqual(cockpit.calls_of("send_message")[1][1],
                                 ("c1", "second ask, edited", True))
                # the message behind it follows once this turn ends
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 3))
                self.assertEqual(
                    [call[1] for call in cockpit.calls_of("send_message")],
                    [("c1", "first ask", True),
                     ("c1", "second ask, edited", True),
                     ("c1", "third ask", True)])
                self.assertEqual(cockpit.live_at_send, [False, False, False])
                self.assertEqual(screen._queue, [])

        asyncio.run(_run())

    def test_an_edit_or_cancel_that_arrives_after_the_send_is_a_clean_noop(self):
        async def _run():
            cockpit, (conv,) = self._cockpit()
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                await self._busy_chat(pilot, cockpit, screen)
                await screen._send("second ask")
                self.assertTrue(await _until(pilot, lambda: len(screen._queue) == 1))
                stale_id = screen._queue[0]["id"]
                # the turn ends and that message goes out before the press lands
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: not cockpit.turns.get("c1")))
                self.assertTrue(await _until(pilot, lambda: screen._queue == []))
                sends = len(cockpit.calls_of("send_message"))
                # a late edit opens nothing; a late cancel removes nothing;
                # neither crashes and neither sends the message a second time
                screen._begin_queue_edit(stale_id)
                self.assertIsNone(screen._queue_edit_id)
                screen._cancel_queued(stale_id)
                self.assertEqual(screen._queue, [])
                await pilot.pause(0.1)
                self.assertEqual(len(cockpit.calls_of("send_message")), sends)
                self.assertEqual(sends, 2)

        asyncio.run(_run())

    def test_queues_are_per_conversation_and_survive_leaving_the_chat(self):
        async def _run():
            cockpit, (conv_one, conv_two) = self._cockpit("c1", "c2")
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                # c1: one live turn and one message waiting behind it
                screen_one = await self._open(pilot, app, conv_one)
                await self._busy_chat(pilot, cockpit, screen_one, text="c1 first")
                await screen_one._send("c1 second")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen_one._queue) == 1))
                app.pop_screen()
                self.assertTrue(await _until(pilot, lambda: app.screen is not screen_one))
                # c2 shows its own empty line, never c1's
                screen_two = await self._open(pilot, app, conv_two)
                self.assertFalse(self._panel(screen_two).display)
                self.assertEqual(self._panel_lines(screen_two), [])
                self.assertEqual(screen_two._queue, [])
                self.assertIsNot(screen_two._queue, screen_one._queue)
                self.assertEqual([item["text"] for item in app._chat_queues["c1"]],
                                 ["c1 second"])
                self.assertEqual(app._chat_queues.get("c2"), [])
                # coming back to c1 finds its line still waiting, on screen,
                # and its still-live turn is never overtaken by that line
                app.pop_screen()
                self.assertTrue(await _until(pilot, lambda: app.screen is not screen_two))
                screen_again = await self._open(pilot, app, conv_one)
                self.assertTrue(await _until(
                    pilot, lambda: len(screen_again._queue) == 1))
                self.assertIn("1. c1 second", self._panel_lines(screen_again))
                await pilot.pause(0.1)
                self.assertEqual(len(cockpit.calls_of("send_message")), 1)
                # the turn ends: c1's own message goes out, as its own turn
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 2))
                self.assertEqual(cockpit.calls_of("send_message")[1][1],
                                 ("c1", "c1 second", True))
                # and c2 keeps its own line: queueing there dispatches for c2
                cockpit.turn_gate = threading.Event()
                app.pop_screen()
                self.assertTrue(await _until(
                    pilot, lambda: app.screen is not screen_again))
                screen_two = await self._open(pilot, app, conv_two)
                await screen_two._send("c2 first")
                await screen_two._send("c2 second")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen_two._queue) == 1))
                self.assertEqual([item["text"] for item in screen_two._queue],
                                 ["c2 second"])
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: len(cockpit.calls_of("send_message")) == 4))
                sends = [call[1] for call in cockpit.calls_of("send_message")]
                self.assertEqual(sends, [("c1", "c1 first", True),
                                         ("c1", "c1 second", True),
                                         ("c2", "c2 first", True),
                                         ("c2", "c2 second", True)])
                # no message ever went out while another turn of its own chat ran
                self.assertEqual(cockpit.live_at_send, [False, False, False, False])
                self.assertEqual(screen_two._queue, [])

        asyncio.run(_run())


    def test_a_queued_message_never_flickers_the_transcript(self):
        """Queued + running turn + running workers: ten calm refreshes.

        The queue lives in the strip above the input and nowhere else: the
        transcript never grows a ``queued, runs next`` echo that the next poll
        takes away again. And a refresh that finds the same conversation must
        reconcile in place -- no chat row and no live agent row is removed and
        re-added, and nothing jumps by a line while a turn, two worker tasks,
        two running workers, a pending card and a follow-up are all live at the
        same time.
        """

        async def _run():
            cockpit = _ServerQueueCockpit(now=self.NOW)
            conv = _cockpit_conversation("c1", "alpha", "chat c1", 30.0)
            cockpit.add_conversation(
                conv,
                messages=[
                    {"role": "you", "text": "first ask", "ts": self.NOW - 10},
                    {"role": "assistant", "text": "pong: first ask",
                     "ts": self.NOW - 5},
                ],
                tasks=[
                    {"id": "t-write", "project": "alpha", "status": "writing"},
                    {"id": "t-review", "project": "beta", "status": "reviewing"},
                ],
            )
            cockpit.add_confirm("c1", "merge the alpha branch")
            # Two workers really run: their lines count the seconds up, so
            # every refresh below has something new to say about them while the
            # rows themselves must stay exactly where they are.
            cockpit.add_agents("c1", [
                {"id": "attempt:worker_1", "role": "worker", "provider": "vibe",
                 "model": "deepseek", "machine": "worker1",
                 "status": "running", "activity": "patching alpha.py",
                 "started_at": self.NOW - 5.0},
                {"id": "attempt:worker_2", "role": "worker", "provider": "vibe",
                 "model": "deepseek", "machine": "worker2",
                 "status": "running", "activity": "reviewing beta.py",
                 "started_at": self.NOW - 5.0},
            ])
            app = self._app(cockpit)
            clock = {"value": self.NOW}
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                # The ten polls below are the only refreshes this test drives,
                # and the live agents' own clock ticks with each of them.
                screen._poll_delay = 60.0
                screen._agent_clock = lambda: clock["value"]
                await self._busy_chat(pilot, cockpit, screen, text="second ask")
                self.assertTrue(await _until(
                    pilot, lambda: len(screen.query("#confirm-card")) == 1,
                    timeout=5.0))
                # a follow-up typed mid-turn waits on worker1, not in the log
                await screen._send("third ask")
                self.assertTrue(await _until(
                    pilot,
                    lambda: [item.get("text") for item in screen._queue]
                    == ["third ask"], timeout=5.0))
                self.assertTrue(await _until(
                    pilot, lambda: self._panel(screen).display, timeout=5.0))
                self.assertIn("1. third ask", self._panel_lines(screen))
                # one refresh settles the tasks row and the live worker rows
                # before the snapshot: a busy host needs more than one pause
                # for that repaint, so wait for it instead of guessing.
                await screen._poll_once()
                log = screen.query_one("#chat-log")
                box = screen.query_one("#chat-agents")
                panel = screen.query_one("#agents-lines")
                self.assertTrue(await _until(
                    pilot,
                    lambda: any(line.startswith("tasks: ")
                                for line in _chat_lines(app))
                    and len(list(panel.children)) == 2
                    and all(_widget_plain(row).strip()
                            for row in panel.children),
                    timeout=5.0), _chat_lines(app))
                self.assertTrue(any(line.startswith("tasks: ")
                                    for line in _chat_lines(app)), _chat_lines(app))
                self.assertEqual(len(list(panel.children)), 2)
                children = []
                lines = []
                scrolls = []
                agent_rows = []
                agent_ids = []
                agent_texts = []
                for _ in range(10):
                    clock["value"] += 1.0
                    prev_agent_texts = [_widget_plain(row)
                                        for row in panel.children]
                    await screen._poll_once()
                    # A fixed pause can expire before Textual repaints the new
                    # elapsed second under CPU load; wait for the repaint, then
                    # let the frame it queued settle.
                    self.assertTrue(await _until(
                        pilot,
                        lambda: [_widget_plain(row)
                                 for row in panel.children] != prev_agent_texts,
                        timeout=5.0), "a refresh did not tick the worker's clock")
                    await pilot.pause()
                    children.append(list(log.children))
                    lines.append([_widget_plain(row)
                                  for row in log.query(".chat-msg")])
                    scrolls.append((log.scroll_y, log.max_scroll_y,
                                    log.size.height, log.region.y))
                    agent_rows.append(list(panel.children))
                    agent_ids.append([row.id for row in panel.children])
                    agent_texts.append([_widget_plain(row)
                                        for row in panel.children])
                    scrolls[-1] += (box.size.height, box.region.y)
                # never a queued echo inside the transcript ...
                for index, rows in enumerate(lines):
                    self.assertFalse(
                        [row for row in rows if "queued, runs next" in row],
                        "refresh %d echoed the queue into the transcript: %r"
                        % (index, rows))
                    self.assertFalse([row for row in rows if "third ask" in row],
                                     "refresh %d echoed the queued message: %r"
                                     % (index, rows))
                # ... while the strip above the input still shows it
                self.assertTrue(self._panel(screen).display)
                self.assertIn("1. third ask", self._panel_lines(screen))
                # the working line kept running through every refresh
                self.assertTrue(screen.query_one("#chat-thinking").display)
                # no chat child was ever removed and re-added: same objects,
                # same order, same number of lines, same scroll position
                first = children[0]
                self.assertTrue(first)
                for index, snapshot in enumerate(children[1:], start=1):
                    self.assertEqual(
                        len(snapshot), len(first),
                        "refresh %d changed the chat's line count" % index)
                    for before, after in zip(first, snapshot):
                        self.assertIs(
                            before, after,
                            "refresh %d removed and re-added a chat child" % index)
                self.assertEqual(lines[0], lines[-1])
                self.assertEqual(scrolls[0], scrolls[-1])
                self.assertEqual(scrolls[0][0], 0)
                # the live worker rows above the transcript are reconciled in
                # place too: the same two widgets, in the same order, at the
                # same height -- their ticking clock repaints them, never
                # remounts them
                self.assertTrue(box.display)
                self.assertEqual(agent_ids[0], ["agent-0", "agent-1"])
                for index in range(1, 10):
                    self.assertEqual(
                        agent_ids[index], agent_ids[0],
                        "refresh %d renumbered the live worker rows" % index)
                    self.assertEqual(
                        len(agent_rows[index]), 2,
                        "refresh %d changed the live worker line count" % index)
                    for before, after in zip(agent_rows[0], agent_rows[index]):
                        self.assertIs(
                            before, after,
                            "refresh %d removed and re-added a live worker row"
                            % index)
                # those repaints did happen: the same widgets said new things
                self.assertNotEqual(agent_texts[0], agent_texts[-1])
                for index in range(9):
                    self.assertNotEqual(
                        agent_texts[index][0], agent_texts[index + 1][0],
                        "refresh %d did not tick the worker's clock" % index)
                self.assertTrue(agent_texts[-1][0].endswith("15s"),
                                agent_texts[-1][0])

        asyncio.run(_run())


    def test_the_badge_says_waiting_for_the_busy_runner_not_working(self):
        async def _run():
            cockpit = _WaitingCockpit(now=self.NOW)
            conv = _cockpit_conversation("c1", "alpha", "chat c1", 30.0)
            cockpit.add_conversation(conv, messages=[])
            cockpit.activation_waiting_for = ["worker1"]
            app = self._app(cockpit)
            async with app.run_test(size=(110, 36)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app, conv)
                # nothing is running, only the update waits: the badge says so
                self.assertTrue(await _until(
                    pilot, lambda: screen._badge_text()[0] == "waiting for worker1"))
                self.assertEqual(screen._badge_text()[1], "waiting")
                self.assertEqual(
                    _widget_plain(screen.query_one("#chat-badge")).strip(),
                    "waiting for worker1")
                # a chat that waits for the activation keeps polling for it
                self.assertTrue(screen._should_keep_polling())
                # a turn that really runs still says working
                await self._busy_chat(pilot, cockpit, screen)
                self.assertEqual(screen._badge_text(), ("working", "working"))
                # and with the activation landed and the turn over: idle again
                cockpit.activation_waiting_for = []
                cockpit.turn_gate.set()
                self.assertTrue(await _until(
                    pilot, lambda: screen._badge_text()[0] == "idle"))
                self.assertEqual(screen._badge_text()[1], "idle")
                self.assertEqual(
                    _widget_plain(screen.query_one("#chat-badge")).strip(), "idle")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
