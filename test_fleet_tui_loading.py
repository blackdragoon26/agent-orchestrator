"""Every network wait says so: a spinner or "Loading..." line, never a blank pane.

The TUI's screens are painted from answers that arrive over the network: the
dashboard's first status/runners/projects fetch, a chat's history, the POST that
starts a turn, the conversation list, a task's log.  A round trip is slower than
a frame, so a screen that shows nothing while it waits reads as a screen that
failed.  Each of those waits therefore paints one explicit, moving line, and
clears it when the answer lands -- with the data, with an explicit empty state,
or with an error.

The pure half of that line lives in ``fleet_tui_model`` (``loading_line``) and is
tested without Textual; the screen half is a Textual pilot run, because the only
honest check is what the compositor paints and what those widgets do on their
own tick.  The client calls are held open with events (each call runs in a
worker thread, so a gate really is a call in flight), which is what makes "while
it is waiting" an observable state instead of a race.

Run from the repo root: ``python3 -m unittest test_fleet_tui_loading`` (with
``FLEET_REQUIRE_TEXTUAL=1`` the pilot tests are a hard requirement).

Import order matters here for the same reason it does in
``test_fleet_tui_code_copy``: importing ``test_fleet_tui_markdown`` first is what
puts the documented TUI venv on ``sys.path`` before ``fleet_tui`` and
``test_fleet_tui`` decide, at import time, whether Textual is visible.
"""
import asyncio
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Imported for its import-time side effect (the TUI venv on ``sys.path``) as
# well as for the helpers it documents.
import test_fleet_tui_markdown as markdown_tests  # noqa: E402,F401
import fleet_tui  # noqa: E402
import fleet_tui_model  # noqa: E402
import test_fleet_tui as base  # noqa: E402

HAVE_TEXTUAL = base.HAVE_TEXTUAL


# ---------------------------------------------------------------------------
# The pure half: what a waiting line is made of
# ---------------------------------------------------------------------------


class LoadingLineTest(unittest.TestCase):
    """``loading_line`` names the wait and carries a real spinner frame."""

    def test_the_default_line_is_the_loading_word_and_a_frame(self):
        line = fleet_tui_model.loading_line()
        self.assertTrue(line.startswith("loading..."), line)
        self.assertIn(line.split()[-1], fleet_tui_model.SPINNER_FRAMES)

    def test_the_label_says_what_is_being_waited_on(self):
        self.assertTrue(
            fleet_tui_model.loading_line("loading chat").startswith("loading chat..."))
        self.assertTrue(fleet_tui_model.loading_line("sending").startswith("sending..."))

    def test_a_label_is_normalised_to_one_line_ending_in_an_ellipsis(self):
        # A label that already ends in an ellipsis is not given a second one,
        # and a label with whitespace in it never breaks the one-line widget.
        self.assertEqual(fleet_tui_model.loading_line("loading chat...", index=0),
                         "loading chat... %s" % fleet_tui_model.spinner_frame(0))
        self.assertTrue(fleet_tui_model.loading_line(" loading\n  chat ").startswith(
            "loading chat..."))
        self.assertTrue(fleet_tui_model.loading_line("").startswith("loading..."))
        self.assertTrue(fleet_tui_model.loading_line(None).startswith("loading..."))

    def test_the_frame_moves_with_the_index_and_wraps(self):
        frames = fleet_tui_model.SPINNER_FRAMES
        seen = [fleet_tui_model.loading_line("loading", index=i).split()[-1]
                for i in range(len(frames))]
        self.assertEqual(seen, list(frames))
        # One full turn of the spinner comes back to the first frame.
        self.assertEqual(fleet_tui_model.loading_line("loading", index=len(frames)),
                         fleet_tui_model.loading_line("loading", index=0))

    def test_an_ascii_terminal_gets_ascii_frames(self):
        frames = fleet_tui_model.SPINNER_ASCII_FRAMES
        seen = [fleet_tui_model.loading_line("loading", index=i, ascii_only=True)
                .split()[-1] for i in range(len(frames))]
        self.assertEqual(seen, list(frames))
        for line in seen:
            self.assertTrue(all(ord(char) < 128 for char in line), line)

    def test_an_odd_index_or_label_never_raises(self):
        for index in (None, "3", -7, 4.9, object()):
            line = fleet_tui_model.loading_line("loading", index=index)
            self.assertTrue(line.startswith("loading..."), line)
        for label in (None, "", "   ", 17, object()):
            line = fleet_tui_model.loading_line(label)
            self.assertTrue(line.split()[-1] in
                            fleet_tui_model.SPINNER_FRAMES + fleet_tui_model.SPINNER_ASCII_FRAMES,
                            line)


# ---------------------------------------------------------------------------
# Pilot helpers
# ---------------------------------------------------------------------------


def _app(cockpit, cache_dir=None, client=None):
    """The dashboard app pointed at one fake cockpit, with a fixed clock."""
    return fleet_tui.FleetTuiApp(
        client=client if client is not None else base._FakeClient(),
        projects_file="/tmp/projects.json",
        refresh=60.0,
        clock=lambda: 2000.0,
        cockpit_client=cockpit,
        project="all",
        cache_dir=cache_dir,
    )


async def _open_chat(pilot, app, rows=1):
    """Fleet view -> ``v`` -> the conversation list -> Enter -> ChatScreen."""
    await pilot.press("v")
    assert await base._until(
        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen))
    assert await base._until(
        pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == rows)
    await pilot.press("enter")
    assert await base._until(
        pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen))


def _chat_message(role, text, **extra):
    message = {"role": role, "text": text, "ts": 1999.0, "stopped": None}
    message.update(extra)
    return message


class _GatedCockpit(base._FakeCockpit):
    """A cockpit whose reads and message POSTs the test can hold open.

    Every chat call runs through ``asyncio.to_thread``, so a ``threading.Event``
    the test clears really is a request in flight: the screen is painted, the
    spinner ticks, and the answer has not arrived yet.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Cleared: the next read/post waits. ``None``: never held.
        self.read_gate = None
        self.post_gate = None
        self.settings_gate = None
        self.reads = 0
        self.posts = 0

    def get_conversation(self, conversation_id):
        self.reads += 1
        gate = self.read_gate
        if gate is not None:
            gate.wait(5.0)
        return super().get_conversation(conversation_id)

    def send_message(self, conversation_id, text, async_=False):
        self.posts += 1
        gate = self.post_gate
        if gate is not None:
            gate.wait(5.0)
        return super().send_message(conversation_id, text, async_)

    def get_ai_settings(self):
        gate = self.settings_gate
        if gate is not None:
            gate.wait(5.0)
        return super().get_ai_settings()


class _GatedClient(base._FakeClient):
    """The fleet-status client whose first call the test can hold open."""

    def __init__(self, now=2000.0):
        super().__init__(now)
        self.gate = threading.Event()      # cleared: the fetch is in flight
        self.entered = threading.Event()   # set once the fetch really started
        self.fail = None

    def status(self):
        self.entered.set()
        self.gate.wait(5.0)
        if self.fail is not None:
            raise self.fail
        return super().status()


def _conversation_with(messages, cid="c-load", **kwargs):
    cockpit = _GatedCockpit(now=2000.0)
    cockpit.add_conversation(
        base._cockpit_conversation(cid, "alpha", "chat", 30.0), messages=messages,
        **kwargs)
    return cockpit


# ---------------------------------------------------------------------------
# The screen half: what the compositor paints while a call is in flight
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class LoadingPilotTest(unittest.TestCase):
    """Every network wait paints a visible indicator and then clears it."""

    @classmethod
    def setUpClass(cls):
        cls._cache = tempfile.TemporaryDirectory(prefix="fleet-loading-cache-")

    @classmethod
    def tearDownClass(cls):
        cls._cache.cleanup()

    def _app(self, cockpit, client=None):
        return _app(cockpit, cache_dir=self._cache.name, client=client)

    def _blocks(self, screen):
        """The waiting lines the chat's log is painting right now."""
        try:
            return list(screen.query(".%s" % fleet_tui.ChatScreen.LOADING_CLASS))
        except Exception:
            return []

    # -- 2. opening a chat ------------------------------------------------

    def test_opening_a_chat_says_loading_until_the_history_lands(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with(
                [_chat_message("assistant", "a stored answer")])
            gate = threading.Event()
            cockpit.read_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                screen = app.screen
                # The history is in flight: the pane is not blank, it says so.
                self.assertTrue(await base._until(
                    pilot, lambda: "loading chat" in painted(app)))
                self.assertTrue(await base._until(pilot, lambda: bool(self._blocks(screen))))
                row = self._blocks(screen)[0]
                self.assertIn("loading chat", base._widget_plain(row))
                # A waiting line is its own row: it is not one of the messages
                # this pane is about to paint.
                self.assertFalse(row.has_class("chat-msg"))
                self.assertIn("loading chat", screen._chat_status_text)
                # The answer lands: the history is painted and the line goes.
                gate.set()
                self.assertTrue(await base._until(
                    pilot, lambda: "a stored answer" in painted(app)))
                self.assertTrue(await base._until(
                    pilot, lambda: self._blocks(screen) == []))
                self.assertTrue(await base._until(
                    pilot, lambda: "loading" not in screen._chat_status_text))
                self.assertIsNone(screen._loading_label)
                self.assertIsNone(screen._loading_timer)

        asyncio.run(_run())

    def test_the_loading_line_moves_and_never_repaints_the_transcript(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with(
                [_chat_message("assistant", "a stored answer")])
            gate = threading.Event()
            cockpit.read_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                screen = app.screen
                self.assertTrue(await base._until(
                    pilot, lambda: "loading chat" in painted(app)))
                # Spying on every path that would repaint the view, the rows or
                # the logos: a spinner tick must never take one of them.
                applied = mock.Mock(wraps=app._apply_view)
                synced = mock.Mock(wraps=app._sync_logos)
                app._apply_view = applied
                app._sync_logos = synced
                logo_run = getattr(app, "_logo_run", None)
                first = self._blocks(screen)[0]
                texts = [base._widget_plain(first)]
                for _ in range(4):
                    screen._advance_loading()
                    await pilot.pause(0.02)
                    texts.append(base._widget_plain(self._blocks(screen)[0]))
                # One row, rewritten in place, and it really moves: four frames
                # are four different lines.
                self.assertEqual(len(self._blocks(screen)), 1)
                self.assertEqual(len(set(texts)), len(texts), texts)
                self.assertIn("loading chat", texts[-1])
                self.assertEqual(applied.call_args_list, [])
                self.assertEqual(synced.call_args_list, [])
                self.assertEqual(getattr(app, "_logo_run", None), logo_run)
                gate.set()
                self.assertTrue(await base._until(
                    pilot, lambda: "a stored answer" in painted(app)))

        asyncio.run(_run())

    def test_a_chat_that_fails_to_load_says_so_and_stops_loading(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with([_chat_message("assistant", "unused")])
            cockpit.errors["get_conversation"] = fleet_tui.CockpitError(
                500, "cannot reach the cockpit")
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                screen = app.screen
                # The failure is painted where the history would have been, and
                # the waiting line is gone: a failure never looks like waiting.
                self.assertTrue(await base._until(
                    pilot, lambda: "cannot reach the cockpit" in painted(app)))
                self.assertTrue(await base._until(
                    pilot, lambda: self._blocks(screen) == []))
                self.assertTrue(await base._until(
                    pilot, lambda: "could not load this chat" in screen._chat_status_text))
                self.assertIn("could not load this chat", painted(app))
                self.assertNotIn("loading", screen._chat_status_text)
                self.assertIsNone(screen._loading_label)
                self.assertIsNone(screen._loading_timer)
                self.assertIn("cannot reach the cockpit", app._status_text)

        asyncio.run(_run())

    def test_an_empty_conversation_says_it_is_empty(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with([])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                screen = app.screen
                # Nothing to show is a fact, not a blank pane.
                self.assertTrue(await base._until(
                    pilot, lambda: "no messages yet" in painted(app)))
                self.assertTrue(await base._until(
                    pilot, lambda: self._blocks(screen) == []))
                # The empty state is not a message: the transcript is still empty.
                self.assertEqual(list(screen.query(".chat-msg")), [])

        asyncio.run(_run())

    # -- 1. sending a message ---------------------------------------------

    def test_sending_shows_sending_until_the_turn_is_accepted(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with([_chat_message("assistant", "hello")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                screen = app.screen
                self.assertTrue(await base._until(
                    pilot, lambda: "hello" in painted(app)))
                gate = threading.Event()
                cockpit.post_gate = gate
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                # The POST is in flight: the message the human typed is on
                # screen, and the status line says the send is on its way.
                self.assertTrue(await base._until(pilot, lambda: cockpit.posts == 1))
                self.assertTrue(await base._until(
                    pilot, lambda: "sending" in screen._chat_status_text))
                self.assertIn("sending", painted(app))
                self.assertIn("You: ping", painted(app))
                # The turn is accepted and answered: the wait is over.
                gate.set()
                self.assertTrue(await base._until(
                    pilot, lambda: "pong: ping" in painted(app)))
                self.assertTrue(await base._until(
                    pilot, lambda: "sending" not in screen._chat_status_text))
                self.assertIsNone(screen._loading_label)
                self.assertIsNone(screen._loading_timer)

        asyncio.run(_run())

    def test_a_failed_send_says_so_and_stops_sending(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with([_chat_message("assistant", "hello")])
            cockpit.errors["send_message"] = fleet_tui.CockpitError(
                500, "cannot reach the cockpit")
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                screen = app.screen
                self.assertTrue(await base._until(
                    pilot, lambda: "hello" in painted(app)))
                await pilot.press(*list("ping"))
                await pilot.press("enter")
                # The error is what is left on screen, and the waiting word is
                # not: the send is over, badly.
                self.assertTrue(await base._until(
                    pilot, lambda: "cannot reach the cockpit" in painted(app)))
                self.assertTrue(await base._until(
                    pilot, lambda: "sending" not in screen._chat_status_text))
                self.assertIsNone(screen._loading_label)
                self.assertIsNone(screen._loading_timer)
                # The message the human typed is kept, ready to be retried.
                self.assertEqual(screen.query_one("#chat-input").text, "ping")

        asyncio.run(_run())

    # -- 3. the conversation list, and the dashboard's own fetch -----------

    def test_the_conversation_list_says_loading_before_its_rows(self):
        async def _run():
            painted = base._painted_text
            cockpit = _conversation_with([_chat_message("assistant", "hello")])
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("v")
                self.assertTrue(await base._until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen)))
                self.assertTrue(await base._until(
                    pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1))
                # ``r`` while the list is slow: the body says it is loading
                # instead of keeping rows that no longer answer for the server.
                gate = threading.Event()
                original = cockpit.list_conversations
                cockpit.list_conversations = mock.Mock(
                    side_effect=lambda project=None: (gate.wait(5.0),
                                                      original(project))[1])
                pressed = asyncio.create_task(pilot.press("r"))
                self.assertTrue(await base._until_sleep(
                    lambda: "loading conversations" in self._body(app)))
                self.assertEqual(list(app.screen.query(fleet_tui.ConversationRow)), [])
                gate.set()
                await asyncio.wait_for(pressed, timeout=5.0)
                self.assertTrue(await base._until(
                    pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == 1))
                self.assertTrue(await base._until(
                    pilot, lambda: "loading" not in self._body(app)))
                self.assertIn("chat", painted(app))

        asyncio.run(_run())

    @staticmethod
    def _body(app):
        """What the conversation list's body is showing right now."""
        try:
            screen = app.screen
            notice = list(screen.query("#conv-notice"))
        except Exception:
            return ""
        if notice:
            return base._widget_plain(notice[0])
        try:
            rows = list(screen.query(fleet_tui.ConversationRow))
        except Exception:
            return ""
        return "\n".join(base._widget_plain(row) for row in rows)

    def test_the_dashboard_says_loading_when_it_has_nothing_to_show_yet(self):
        async def _run():
            painted = base._painted_text
            client = _GatedClient()
            cockpit = _conversation_with([])
            with tempfile.TemporaryDirectory(prefix="fleet-loading-empty-") as cache:
                app = _app(cockpit, cache_dir=cache, client=client)
                async with app.run_test(size=(120, 34)) as pilot:
                    await pilot.pause(0.1)
                    # The first fetch is in flight and the cache was empty: the
                    # status line is what says the app is working.
                    self.assertTrue(await base._until(pilot, client.entered.is_set))
                    self.assertTrue(await base._until(
                        pilot, lambda: "loading" in painted(app)))
                    self.assertIn("nothing running", painted(app))
                    # Its own tick moves the spinner and touches nothing else.
                    applied = mock.Mock(wraps=app._apply_view)
                    synced = mock.Mock(wraps=app._sync_logos)
                    app._apply_view = applied
                    app._sync_logos = synced
                    logo_run = getattr(app, "_logo_run", None)
                    frames = set()
                    for _ in range(4):
                        app._on_animation_timer()
                        await pilot.pause(0.02)
                        frames.add(base._plain(app.query_one("#status")))
                    self.assertEqual(len(frames), 4, frames)
                    self.assertEqual(applied.call_args_list, [])
                    self.assertEqual(synced.call_args_list, [])
                    self.assertEqual(getattr(app, "_logo_run", None), logo_run)
                    # The answer lands: the rows are painted, the line goes.
                    client.gate.set()
                    self.assertTrue(await base._until(
                        pilot, lambda: bool(app._all_summaries)))
                    self.assertTrue(await base._until(
                        pilot, lambda: "loading" not in painted(app)))
                    self.assertIsNone(app._loading_label)

        asyncio.run(_run())

    def test_a_failed_first_fetch_reports_it_and_stops_loading(self):
        async def _run():
            painted = base._painted_text
            client = _GatedClient()
            client.gate.set()
            client.fail = RuntimeError("boom")
            cockpit = _conversation_with([])
            with tempfile.TemporaryDirectory(prefix="fleet-loading-fail-") as cache:
                app = _app(cockpit, cache_dir=cache, client=client)
                async with app.run_test(size=(120, 34)) as pilot:
                    await pilot.pause(0.1)
                    self.assertTrue(await base._until(
                        pilot, lambda: "refresh error" in app._status_text))
                    self.assertTrue(await base._until(
                        pilot, lambda: "refresh error" in painted(app)))
                    self.assertTrue(await base._until(
                        pilot, lambda: "loading" not in painted(app)))
                    self.assertIsNone(app._loading_label)

        asyncio.run(_run())

    def test_the_settings_panel_says_loading_until_its_rows_arrive(self):
        async def _run():
            cockpit = _conversation_with([])
            gate = threading.Event()
            cockpit.settings_gate = gate
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0.1)
                await pilot.press("s")
                self.assertTrue(await base._until(
                    pilot, lambda: isinstance(app.screen, fleet_tui.SettingsScreen)))
                screen = app.screen
                # The rows are a network answer: the status line names the wait
                # instead of the panel looking like it has nothing to show.
                self.assertTrue(await base._until(
                    pilot, lambda: "loading settings" in screen.status_text()))
                gate.set()
                self.assertTrue(await base._until(
                    pilot, lambda: "loading" not in screen.status_text()))
                body = base._widget_plain(screen.query_one("#settings-body"))
                self.assertIn("boss", body)
                self.assertIn("worker", body)

        asyncio.run(_run())

    # -- the waiting line never displaces news the user asked for ----------

    def test_an_explicit_status_message_wins_over_the_loading_word(self):
        async def _run():
            painted = base._painted_text
            client = _GatedClient()
            cockpit = _conversation_with([])
            with tempfile.TemporaryDirectory(prefix="fleet-loading-msg-") as cache:
                app = _app(cockpit, cache_dir=cache, client=client)
                async with app.run_test(size=(120, 34)) as pilot:
                    await pilot.pause(0.1)
                    self.assertTrue(await base._until(pilot, client.entered.is_set))
                    self.assertTrue(await base._until(
                        pilot, lambda: "loading" in painted(app)))
                    app._set_status("press a again to cancel t-ready")
                    await pilot.pause(0.05)
                    self.assertIsNone(app._loading_label)
                    plain = base._plain(app.query_one("#status"))
                    self.assertIn("press a again", plain)
                    self.assertNotIn("loading", plain)
                    # A later refresh never takes the line back from a message
                    # the human is reading.
                    app._begin_loading("loading")
                    self.assertIsNone(app._loading_label)
                    client.gate.set()
                    self.assertTrue(await base._until(
                        pilot, lambda: bool(app._all_summaries)))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
