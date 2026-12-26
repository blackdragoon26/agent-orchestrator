#!/usr/bin/env python3
"""Chat scrolling, lazy pagination, incremental refresh, and 300-message speed tests.

Covers the four chat responsiveness guarantees:
1. The working/thinking line lives in its own fixed 1-row widget outside
   ``#chat-log``, ticks at most twice a second, and updates without triggering
   any layout pass.
2. Long chats mount only the latest 50 messages and prepend older batches on
   scroll-up without jumping the visible anchor row.
3. Refreshes reconcile messages incrementally (adding/updating only what
   changed) instead of tearing down and rebuilding ``#chat-log``.
4. Scrolling up to read disables auto-follow so ticks, polls, and incoming
   messages never pull the user back to the bottom.
5. A 300-message speed regression test keeps open, tick, scroll, and
   incremental refresh fast.
"""

import asyncio
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Import markdown tests first so the documented TUI venv lands on sys.path.
import test_fleet_tui_markdown as _markdown_tests  # noqa: E402,F401
import fleet_tui  # noqa: E402
import test_fleet_tui as base  # noqa: E402

HAVE_TEXTUAL = base.HAVE_TEXTUAL


def _make_messages(count=300):
    """Build ``count`` realistic alternating user + Markdown assistant rows."""
    msgs = []
    for i in range(count):
        if i % 2 == 0:
            msgs.append({
                "role": "user",
                "text": "Question %d: check the handler and explain step %d." % (i, i),
                "ts": 1000.0 + i,
            })
        else:
            msgs.append({
                "role": "assistant",
                "text": (
                    "Answer %d: checked the handler.\n\n"
                    "- step `%d` verified\n"
                    "- status: ok\n"
                ) % (i, i),
                "ts": 1000.0 + i,
            })
    return msgs


class _PaginatedCockpit(base._FakeCockpit):
    """Fake cockpit implementing ``limit`` / ``before`` transcript slicing."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.get_calls = []

    def get_conversation(self, conversation_id, limit=None, before=None):
        self.get_calls.append((str(conversation_id), limit, before))
        doc = super().get_conversation(conversation_id)
        all_msgs = list(doc.get("messages") or [])
        total = len(all_msgs)
        if limit is not None or before is not None:
            end = total if before is None else min(total, int(before))
            start = 0 if limit is None else max(0, end - int(limit))
            sliced = all_msgs[start:end]
        else:
            start = 0
            sliced = all_msgs
        doc["messages"] = sliced
        doc["messages_total"] = total
        doc["messages_offset"] = start
        doc["has_older_messages"] = start > 0
        return doc


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class TestFleetTuiChatPerformance(unittest.TestCase):
    """End-to-end Textual tests for fast chat rendering and scrolling."""

    NOW = 2000.0

    @staticmethod
    def _app(cockpit):
        return base.TestFleetTuiCockpit._app(cockpit)

    @staticmethod
    def _screen(conv):
        screen = fleet_tui.ChatScreen(conversation=conv, vibe_home="/tmp")
        screen._poll_delay = 60.0
        return screen

    def test_working_line_is_fixed_outside_log_and_ticks_without_layout(self):
        async def _run():
            cockpit = _PaginatedCockpit(now=self.NOW)
            conv = base._cockpit_conversation("c-work", "alpha", "work chat", 30.0)
            cockpit.add_conversation(conv, messages=_make_messages(80))
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen is screen and screen._transcript_loaded,
                    timeout=10.0,
                ))
                await pilot.pause(0)

                log = screen.query_one("#chat-log")
                thinking = screen.query_one("#chat-thinking")
                # Outside #chat-log, placed directly beneath it.
                self.assertIs(thinking.parent, screen)
                self.assertNotIn(thinking, list(log.children))
                child_ids = [getattr(c, "id", None) for c in screen.children]
                self.assertLess(child_ids.index("chat-log"),
                                child_ids.index("chat-thinking"))
                self.assertLess(child_ids.index("chat-thinking"),
                                child_ids.index("chat-queue"))
                # Collapsed while idle.
                self.assertFalse(thinking.display)
                # Tick rate is at most twice a second (>= 0.5s).
                self.assertGreaterEqual(screen.SPINNER_INTERVAL, 0.5)

                # Attach a live turn: thinking bar appears with fixed 1-row height.
                screen._attach_turn({"thinking": True, "step": 3, "started_at": 1995.0})
                screen._stop_spinner()
                screen._stop_polling()
                await pilot.pause(0)
                self.assertTrue(thinking.display)
                self.assertEqual(thinking.size.height, 1)
                self.assertIn("thinking... (step 3)", base._widget_plain(thinking))

                # Spy on compositor reflows: ticks must never trigger layout!
                reflows = [0]
                orig_reflow = screen._compositor.reflow

                def _count_reflow(*args, **kwargs):
                    reflows[0] += 1
                    return orig_reflow(*args, **kwargs)

                screen._compositor.reflow = _count_reflow
                seen = set()
                for _ in range(10):
                    screen._advance_spinner()
                    self.assertFalse(screen._layout_required)
                    await asyncio.sleep(0)
                    screen._on_timer_update()
                    seen.add(base._widget_plain(thinking))
                self.assertEqual(reflows[0], 0)
                self.assertGreater(len(seen), 1)

                # Clearing hides it again.
                screen._clear_thinking()
                await pilot.pause(0)
                self.assertFalse(thinking.display)

        asyncio.run(_run())

    def test_loads_last_50_and_prepends_older_on_scroll_up_without_jumping(self):
        for paginated in (True, False):
            with self.subTest(paginated=paginated):
                async def _run(use_paginated=paginated):
                    cockpit = (_PaginatedCockpit(now=self.NOW) if use_paginated
                               else base._FakeCockpit(now=self.NOW))
                    conv = base._cockpit_conversation("c-page", "alpha", "long", 30.0)
                    cockpit.add_conversation(conv, messages=_make_messages(300))
                    app = self._app(cockpit)
                    async with app.run_test(size=(110, 34)) as pilot:
                        await pilot.pause(0)
                        screen = self._screen(conv)
                        app.push_screen(screen)
                        self.assertTrue(await base._until(
                            pilot,
                            lambda: app.screen is screen and screen._transcript_loaded,
                            timeout=10.0,
                        ))
                        await pilot.pause(0)
                        log = screen.query_one("#chat-log")
                        self.assertTrue(await base._until(
                            pilot,
                            lambda: log.max_scroll_y > 0
                            and log.scroll_y >= log.max_scroll_y - 2.0,
                            timeout=5.0,
                        ))
                        mounted = list(log.query(fleet_tui.ChatMessage))
                        self.assertEqual(len(mounted), 50)
                        self.assertEqual(screen._loaded_offset, 250)
                        self.assertTrue(screen._has_older_messages)
                        self.assertIn("Question 250:", mounted[0].copy_text)
                        self.assertIn("Answer 299:", mounted[-1].copy_text)
                        if use_paginated:
                            self.assertEqual(cockpit.get_calls[0], ("c-page", 50, None))

                        # Scroll near the top (y=5, still > threshold so we
                        # capture exact anchor position before triggering load).
                        log.scroll_to(y=5, animate=False, immediate=True)
                        await pilot.pause(0)
                        anchor = mounted[0]
                        old_offset = anchor.virtual_region.y - log.scroll_y

                        # Scroll to top (y=0) -> triggers lazy prepend of 50 older rows.
                        log.scroll_to(y=0, animate=False, immediate=True)
                        self.assertTrue(await base._until(
                            pilot,
                            lambda: len(list(log.query(fleet_tui.ChatMessage))) == 100
                            and not screen._loading_older,
                            timeout=10.0,
                        ))
                        await pilot.pause(0)
                        mounted_after = list(log.query(fleet_tui.ChatMessage))
                        self.assertEqual(len(mounted_after), 100)
                        self.assertEqual(screen._loaded_offset, 200)
                        self.assertIn("Question 200:", mounted_after[0].copy_text)
                        self.assertIs(mounted_after[50], anchor)
                        # Viewport stayed pinned to the anchor (zero jump: old scroll_y was 0).
                        self.assertAlmostEqual(
                            anchor.virtual_region.y - log.scroll_y, 0.0, delta=1.0
                        )
                        self.assertGreater(log.scroll_y, 50.0)
                        self.assertFalse(screen._follow_bottom)
                        # Sanity check old_offset was captured properly.
                        self.assertAlmostEqual(old_offset, -5.0, delta=1.0)
                        if use_paginated:
                            self.assertIn(("c-page", 50, 250), cockpit.get_calls)

                asyncio.run(_run())

    def test_refresh_updates_incrementally_without_rebuilding_chat_log(self):
        async def _run():
            cockpit = _PaginatedCockpit(now=self.NOW)
            conv = base._cockpit_conversation("c-inc", "alpha", "inc chat", 30.0)
            msgs = _make_messages(120)
            cockpit.add_conversation(conv, messages=list(msgs))
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen is screen and screen._transcript_loaded,
                    timeout=10.0,
                ))
                await pilot.pause(0)
                log = screen.query_one("#chat-log")
                self.assertTrue(await base._until(
                    pilot,
                    lambda: log.max_scroll_y > 0
                    and log.scroll_y >= log.max_scroll_y - 2.0,
                    timeout=5.0,
                ))
                before = list(log.query(fleet_tui.ChatMessage))
                self.assertEqual(len(before), 50)

                # Load 50 older messages first so 100 are mounted (offset=20).
                log.scroll_to(y=0, animate=False, immediate=True)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: len(list(log.query(fleet_tui.ChatMessage))) == 100
                    and not screen._loading_older,
                    timeout=10.0,
                ))
                await pilot.pause(0)
                before_100 = list(log.query(fleet_tui.ChatMessage))

                # Append 1 new message on the server and refresh with paginated limit=50.
                cockpit.messages["c-inc"].append({
                    "role": "assistant",
                    "text": "Fresh incremental reply 120",
                    "ts": 2120.0,
                })
                data = cockpit.get_conversation("c-inc", limit=50)
                await screen._render_data(data)
                await pilot.pause(0)
                after = list(log.query(fleet_tui.ChatMessage))
                self.assertEqual(len(after), 101)
                # Every previously mounted widget is the exact same object.
                self.assertEqual(after[:100], before_100)
                self.assertIn("Fresh incremental reply 120", after[-1].copy_text)

                # Mutating the last message's text updates it in place (no rebuild).
                last_widget = after[-1]
                cockpit.messages["c-inc"][-1]["text"] = "Fresh incremental reply 120 (edited)"
                data2 = cockpit.get_conversation("c-inc", limit=50)
                await screen._render_data(data2)
                await pilot.pause(0)
                after2 = list(log.query(fleet_tui.ChatMessage))
                self.assertEqual(after2, after)
                self.assertIs(after2[-1], last_widget)
                self.assertIn("(edited)", last_widget.copy_text)

                # Calling ChatMessage.set_text(text) WITHOUT raw on a Markdown
                # reply must still update the rendered Markdown and copy_text.
                md_widget = [w for w in after2 if getattr(w, "markdown", False)][-1]
                md_widget.set_text("## Updated heading\n\n- updated item")
                await pilot.pause(0)
                md_child = md_widget.query_one(fleet_tui.ChatMarkdown)
                self.assertIn("Updated heading", md_child.raw_source)
                self.assertIn("Updated heading", md_widget.copy_text)

        asyncio.run(_run())

    def test_tall_terminal_without_overflow_still_loads_older_on_scroll_up(self):
        async def _run():
            cockpit = _PaginatedCockpit(now=self.NOW)
            conv = base._cockpit_conversation("c-tall", "alpha", "tall", 30.0)
            short_msgs = [
                {"role": "user", "text": "short %d" % i, "ts": 1000.0 + i}
                for i in range(80)
            ]
            cockpit.add_conversation(conv, messages=short_msgs)
            app = self._app(cockpit)
            # 70-row terminal: 50 one-line messages fit with max_scroll_y == 0.
            async with app.run_test(size=(110, 70)) as pilot:
                await pilot.pause(0)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen is screen and screen._transcript_loaded,
                    timeout=10.0,
                ))
                await pilot.pause(0)
                log = screen.query_one("#chat-log")
                self.assertEqual(len(list(log.query(fleet_tui.ChatMessage))), 50)
                self.assertEqual(log.max_scroll_y, 0)
                self.assertTrue(screen._has_older_messages)

                # Scrolling up at top loads the remaining 30 older messages.
                log.action_scroll_up()
                self.assertTrue(await base._until(
                    pilot,
                    lambda: len(list(log.query(fleet_tui.ChatMessage))) == 80
                    and not screen._loading_older,
                    timeout=10.0,
                ))
                mounted = list(log.query(fleet_tui.ChatMessage))
                self.assertEqual(len(mounted), 80)
                self.assertIn("short 0", mounted[0].copy_text)
                self.assertFalse(screen._has_older_messages)

        asyncio.run(_run())

    def test_scrolled_up_user_is_not_pulled_back_to_bottom(self):
        async def _run():
            cockpit = _PaginatedCockpit(now=self.NOW)
            conv = base._cockpit_conversation("c-scroll", "alpha", "scroll chat", 30.0)
            cockpit.add_conversation(conv, messages=_make_messages(60))
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0)
                screen = self._screen(conv)
                app.push_screen(screen)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen is screen and screen._transcript_loaded,
                    timeout=10.0,
                ))
                await pilot.pause(0)
                log = screen.query_one("#chat-log")
                self.assertTrue(await base._until(
                    pilot,
                    lambda: log.max_scroll_y > 30
                    and log.scroll_y >= log.max_scroll_y - 2.0,
                    timeout=5.0,
                ))

                # 0. Even if a deferred _scroll_end is still queued for the next
                # refresh, scrolling up immediately must cancel it instead of
                # getting yanked back to the bottom on the next paint.
                read_y = max(10.0, log.max_scroll_y / 3.0)
                screen._scroll_end(force=True)
                log.scroll_to(y=read_y, animate=False, immediate=True)
                await pilot.pause(0.05)
                self.assertFalse(screen._follow_bottom)
                pinned_y = log.scroll_y
                self.assertAlmostEqual(pinned_y, read_y, delta=1.0)

                # 1. Attaching a live turn + ticking must not pull to bottom.
                screen._attach_turn({"thinking": True, "step": 1, "started_at": 1995.0})
                screen._stop_spinner()
                screen._stop_polling()
                screen._advance_spinner()
                await pilot.pause(0)
                self.assertAlmostEqual(log.scroll_y, pinned_y, delta=1.0)

                # 2. New messages arriving via refresh must not pull to bottom.
                cockpit.messages["c-scroll"].append({
                    "role": "assistant",
                    "text": "Incoming message while reading older text",
                    "ts": 2200.0,
                })
                data = cockpit.get_conversation("c-scroll", limit=50)
                await screen._render_data(data)
                await pilot.pause(0)
                self.assertAlmostEqual(log.scroll_y, pinned_y, delta=1.0)
                self.assertLess(log.scroll_y, log.max_scroll_y - 10)

                # 3. Scrolling back to bottom re-enables auto-follow even for tall replies.
                log.scroll_end(animate=False, immediate=True)
                await pilot.pause(0)
                self.assertTrue(screen._follow_bottom)
                cockpit.messages["c-scroll"].append({
                    "role": "assistant",
                    "text": "\n".join("Line %d of tall follow-up" % i for i in range(15)),
                    "ts": 2201.0,
                })
                data2 = cockpit.get_conversation("c-scroll", limit=50)
                await screen._render_data(data2)
                await pilot.pause(0.05)
                self.assertGreaterEqual(log.scroll_y, log.max_scroll_y - 2.0)

                # 4. If the agents panel expands and shrinks #chat-log (growing
                # max_scroll_y while scroll_y stays put), the user never
                # scrolled up so auto-follow stays True and a new reply still
                # scrolls to the bottom.
                prev_h = log.size.height
                await screen._apply_agents([
                    {"id": "a1", "role": "boss", "provider": "antigravity",
                     "model": "Gemini Neon (High)", "status": "running",
                     "activity": "thinking", "started_at": self.NOW - 5},
                    {"id": "a2", "role": "worker", "provider": "vibe",
                     "model": "deepseek-v4-1-flash-1017", "status": "running",
                     "activity": "writing", "started_at": self.NOW - 3},
                ])
                await pilot.pause(0.05)
                self.assertLess(log.size.height, prev_h)
                self.assertTrue(screen._follow_bottom)
                cockpit.messages["c-scroll"].append({
                    "role": "assistant",
                    "text": "Reply after agents panel shrank chat-log",
                    "ts": 2202.0,
                })
                data3 = cockpit.get_conversation("c-scroll", limit=50)
                await screen._render_data(data3)
                await pilot.pause(0.05)
                self.assertGreaterEqual(log.scroll_y, log.max_scroll_y - 2.0)

        asyncio.run(_run())

    def test_failed_send_followed_by_retry_leaves_no_orphan_optimistic_row(self):
        async def _run():
            cockpit = _PaginatedCockpit(now=self.NOW)
            conv = base._cockpit_conversation("c-opt", "alpha", "opt chat", 30.0)
            cockpit.add_conversation(conv, messages=[
                {"role": "assistant", "text": "initial", "ts": 1000.0},
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0)
                screen = self._screen(conv)
                screen._poll_delay = 0.02
                app.push_screen(screen)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen is screen and screen._transcript_loaded,
                    timeout=10.0,
                ))
                await pilot.pause(0)
                # First send fails with a 500 error.
                cockpit.errors["send_message"] = fleet_tui.CockpitError(500, "boom")
                await screen._send("first attempt")
                self.assertTrue(await base._until(
                    pilot, lambda: not screen._sending, timeout=5.0))
                await pilot.pause(0.05)
                # Second send clears the failed attempt/error immediately (no
                # out-of-order rows even before the next _render_data).
                cockpit.errors.pop("send_message", None)
                cockpit.turn_gate = base.threading.Event()
                await screen._send("second attempt")
                await pilot.pause(0.05)
                log = screen.query_one("#chat-log")
                in_flight_lines = [base._widget_plain(r) for r in log.query(".chat-msg")]
                self.assertEqual(in_flight_lines, ["initial", "You: second attempt"])
                cockpit.turn_gate.set()
                self.assertTrue(await base._until(
                    pilot, lambda: len(cockpit.messages["c-opt"]) >= 3, timeout=5.0))
                data = cockpit.get_conversation("c-opt", limit=50)
                await screen._render_data(data)
                await pilot.pause(0.05)
                copies = [w.copy_text for w in log.query(fleet_tui.ChatMessage)]
                self.assertEqual(copies, ["initial", "second attempt", "pong: second attempt"])

        asyncio.run(_run())

    def test_300_message_chat_speed_regression(self):
        """300-message speed gate: open, working tick, scroll, and refresh stay fast."""
        async def _run():
            cockpit = _PaginatedCockpit(now=self.NOW)
            conv = base._cockpit_conversation("c-300", "alpha", "300-msg chat", 30.0)
            cockpit.add_conversation(conv, messages=_make_messages(300))
            app = self._app(cockpit)
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause(0)
                screen = self._screen(conv)
                t0 = time.perf_counter()
                app.push_screen(screen)
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen is screen and screen._transcript_loaded,
                    timeout=15.0,
                ))
                await pilot.pause(0)
                open_ms = (time.perf_counter() - t0) * 1000.0

                log = screen.query_one("#chat-log")
                mounted = list(log.query(fleet_tui.ChatMessage))
                self.assertEqual(len(mounted), 50)

                screen._attach_turn({"thinking": True, "step": 2, "started_at": 1995.0})
                screen._stop_spinner()
                screen._stop_polling()
                await pilot.pause(0)

                # Working-line tick: zero layout passes and fast paint.
                tick_times = []
                for _ in range(10):
                    t1 = time.perf_counter()
                    screen._advance_spinner()
                    self.assertFalse(screen._layout_required)
                    await asyncio.sleep(0)
                    screen._on_timer_update()
                    tick_times.append((time.perf_counter() - t1) * 1000.0)
                tick_avg = sum(tick_times) / len(tick_times)

                # Scroll steps: fast viewport movement.
                scroll_times = []
                for _ in range(10):
                    t1 = time.perf_counter()
                    log.scroll_to(y=max(0.0, log.scroll_y - 3.0),
                                  animate=False, immediate=True)
                    await asyncio.sleep(0)
                    screen._on_timer_update()
                    scroll_times.append((time.perf_counter() - t1) * 1000.0)
                scroll_avg = sum(scroll_times) / len(scroll_times)

                # Incremental refresh (+1 message): mounts only the new message.
                cockpit.messages["c-300"].append({
                    "role": "assistant",
                    "text": "New message 300!",
                    "ts": 2300.0,
                })
                data = cockpit.get_conversation("c-300", limit=50)
                t1 = time.perf_counter()
                await screen._render_data(data)
                await asyncio.sleep(0)
                screen._on_timer_update()
                refresh_ms = (time.perf_counter() - t1) * 1000.0

                self.assertEqual(len(list(log.query(fleet_tui.ChatMessage))), 51)
                self.assertLess(open_ms, 15000.0, "open_ms=%.1f" % open_ms)
                self.assertLess(tick_avg, 100.0, "tick_avg=%.2f" % tick_avg)
                self.assertLess(scroll_avg, 200.0, "scroll_avg=%.2f" % scroll_avg)
                self.assertLess(refresh_ms, 1500.0, "refresh_ms=%.1f" % refresh_ms)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
