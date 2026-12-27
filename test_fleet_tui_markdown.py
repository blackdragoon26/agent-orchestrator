"""Chat replies are painted as Markdown, not as the raw syntax behind them.

A boss reply that carries a GFM table, a heading, bold/italic text, a list, a
quote, inline code or a fenced code block is handed to a Markdown renderer, so
the transcript shows the document instead of the ``**``/``|``/``#`` characters
that produced it.  The pure half of that decision lives in
``fleet_tui_model`` (``is_markdown``, ``stabilize_markdown``) and is tested
without Textual; the screen half is a Textual pilot run, because the only
honest check is what the compositor would paint.

Run from the repo root: ``python3 -m unittest test_fleet_tui_markdown``
(with ``FLEET_REQUIRE_TEXTUAL=1`` the pilot tests are a hard requirement).

This module is also what lets a bare ``python3`` run the chat screen at all:
``USAGE.md`` installs Textual into ``~/.local/share/fleet-tui-venv`` and
``bin/fleet`` runs the TUI with that interpreter, while a plain ``python3 -m
unittest`` sees neither package.  So the venv is put on ``sys.path`` here, at
import time, before ``fleet_tui``/``test_fleet_tui`` decide what they have.
Unittest imports every named module before it runs any test, so listing this
module first is what makes the rest of the run see Textual -- which is exactly
the order of the acceptance command.
"""
import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def _venv_site_packages(root, needed):
    """``root``'s ``lib/python*/site-packages``, when it holds every ``needed``.

    The documented venv may be built by any interpreter, so the version
    directory is globbed rather than assumed. A directory only counts when
    every package the caller needs is really in it: half a venv must never
    be put on the path.
    """
    try:
        sites = sorted(Path(root).glob("lib/python*/site-packages"))
    except OSError:
        return None
    for site in sites:
        if all((site / name).is_dir() for name in needed):
            return site
    return None


def _tui_venv_roots(share):
    """The candidate venv roots under ``share``, the configured one first."""
    roots = []
    configured = os.environ.get("FLEET_TUI_VENV")
    if configured:
        roots.append(Path(configured))
    roots.append(Path(share) / "fleet-tui-venv")
    try:
        roots.extend(sorted(Path(share).glob("*venv*")))
    except OSError:
        pass
    return roots


def _expose_fleet_tui_venv(share=None):
    """Put the TUI's documented venv on ``sys.path`` when it is not visible.

    Textual and rich are optional and live in ``~/.local/share/fleet-tui-venv``
    (``USAGE.md``), which ``bin/fleet`` uses for the TUI itself. A bare
    ``python3 -m unittest`` does not, so ``test_fleet_tui`` would fail its own
    "this run demands Textual" guard instead of exercising the chat screen.
    The site-packages is appended -- appended, never inserted, so a real
    installation always wins -- and only when this interpreter genuinely cannot
    import the packages itself.

    Returns the paths it added, so a run can report what it borrowed.
    """
    # A package already in sys.modules (test_fleet_tui's stand-in included)
    # is settled: a new path would not change it.
    missing = [name for name in ("rich", "textual")
               if name not in sys.modules and importlib.util.find_spec(name) is None]
    if not missing:
        return []
    if share is None:
        share = Path.home() / ".local" / "share"
    added = []
    for root in _tui_venv_roots(share):
        site = _venv_site_packages(root, missing)
        if site is None or str(site) in sys.path or site in added:
            continue
        sys.path.append(str(site))
        added.append(site)
    return added


# Before fleet_tui and test_fleet_tui are imported: both decide at import time
# whether Textual is there, and that decision must be the real one.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
EXPOSED_VENV_PATHS = _expose_fleet_tui_venv()

# test_fleet_tui goes first: without Textual it puts stand-ins in place.
import test_fleet_tui as base  # noqa: E402
import fleet_tui  # noqa: E402
import fleet_tui_model  # noqa: E402

HAVE_TEXTUAL = base.HAVE_TEXTUAL
REQUIRE_TEXTUAL = base.REQUIRE_TEXTUAL
if HAVE_TEXTUAL:
    from textual.widgets import Markdown  # noqa: E402
else:  # the fakes below still import: the pilot tests are skipped, not broken
    Markdown = None

#: A reply that exercises every construct the chat has to paint.
MARKDOWN_REPLY = """## Fleet report

Some **bold** and *italic* text with `inline code` and a [link](https://example.com).

| step | state |
|------|-------|
| build | ok |
| test | ok |

- first item
- second item

1. one
2. two

> a quoted line

```python
print("hi")
```
"""


class TuiVenvExposureTest(unittest.TestCase):
    """A bare ``python3`` run finds the venv the TUI is documented to live in."""

    def test_a_venv_holding_the_packages_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "lib" / "python3.12" / "site-packages"
            for name in ("rich", "textual"):
                (site / name).mkdir(parents=True)
            self.assertEqual(_venv_site_packages(tmp, ("rich", "textual")), site)
            # Half a venv is not a venv: an incomplete one never joins the path.
            self.assertIsNone(
                _venv_site_packages(tmp, ("rich", "textual", "markdown_it")))

    def test_the_documented_name_and_any_venv_are_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "fleet-tui-venv").mkdir()
            (Path(tmp) / "fleet-tui-venv2").mkdir()
            roots = _tui_venv_roots(tmp)
            self.assertIn(Path(tmp) / "fleet-tui-venv", roots)
            self.assertIn(Path(tmp) / "fleet-tui-venv2", roots)

    def test_a_configured_venv_is_tried_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ,
                                 {"FLEET_TUI_VENV": str(Path(tmp) / "custom")}):
                roots = _tui_venv_roots(tmp)
            self.assertEqual(roots[0], Path(tmp) / "custom")

    def test_an_empty_share_directory_adds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_expose_fleet_tui_venv(tmp), [])

    def test_a_venv_root_without_the_packages_adds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "fleet-tui-venv" / "lib" / "python3.12"
             / "site-packages").mkdir(parents=True)
            added = [str(path) for path in _expose_fleet_tui_venv(tmp)]
            self.assertEqual([path for path in added if path.startswith(tmp)], [])


class TextualDemandTest(unittest.TestCase):
    """A run that demands Textual must not skip the pilot tests instead."""

    def test_a_demanding_run_really_has_textual(self):
        if not REQUIRE_TEXTUAL:
            self.skipTest("only a run with FLEET_REQUIRE_TEXTUAL checks this")
        self.assertTrue(
            HAVE_TEXTUAL,
            "FLEET_REQUIRE_TEXTUAL is set but Textual is still missing: this "
            "module exposed %r from the documented venv" % (
                [str(path) for path in EXPOSED_VENV_PATHS],))


class MarkdownDetectionTest(unittest.TestCase):
    """``is_markdown``: the reply is a document, or it is a plain sentence."""

    def test_block_constructs_are_markdown(self):
        for text in ("# Heading", "###### Heading", "```python\nx = 1\n```",
                     "~~~\nx\n~~~", "> quoted", "- a bullet", "* a bullet",
                     "+ a bullet", "1. first", "2) second", "---", "***",
                     "| a | b |\n|---|---|\n| 1 | 2 |",
                     "| a | b |\n|:--|--:|\n| 1 | 2 |"):
            with self.subTest(text=text):
                self.assertTrue(fleet_tui_model.is_markdown(text))

    def test_inline_constructs_are_markdown(self):
        for text in ("some **bold** words", "some __bold__ words",
                     "some *italic* words", "some _italic_ words",
                     "struck ~~out~~ here", "run `fleet tui` now",
                     "see [the docs](https://example.com/x)"):
            with self.subTest(text=text):
                self.assertTrue(fleet_tui_model.is_markdown(text))

    def test_a_heading_inside_a_reply_is_markdown(self):
        self.assertTrue(fleet_tui_model.is_markdown(
            "here is what I did\n\n### Details\n\nthe rest"))

    def test_plain_chat_lines_are_not_markdown(self):
        for text in ("", None, "   ", "pong: ping", "hi", "the answer",
                     "reply to: hello there", "stopped: token_limit",
                     "tasks: t-abc ready, t-def reviewing",
                     "error: cannot reach cockpit",
                     "You: restart the cockpit", "two\nlines",
                     "2 * 3 = 6", "cost is 5*3*2", "fleet_tui_model.py",
                     "snake_case_name", "step 1. do it", "1..2 is a range",
                     "-5 degrees outside", "a | b are separate columns"):
            with self.subTest(text=text):
                self.assertFalse(fleet_tui_model.is_markdown(text))

    def test_a_pipe_row_without_a_delimiter_is_not_a_table(self):
        self.assertFalse(fleet_tui_model.is_markdown("| a | b |\n| 1 | 2 |"))

    def test_windows_line_endings_still_detect_blocks(self):
        self.assertTrue(fleet_tui_model.is_markdown("# Heading\r\n\r\nbody"))
        self.assertTrue(fleet_tui_model.is_markdown("- one\r\n- two"))

    def test_a_single_row_table_missing_its_delimiter_never_raises(self):
        self.assertFalse(fleet_tui_model.is_markdown("| a |"))
        self.assertFalse(fleet_tui_model.is_markdown("| a |\n| b |\n"))


class StabilizeMarkdownTest(unittest.TestCase):
    """``stabilize_markdown``: a half-arrived reply is still safe to parse."""

    def test_an_open_fence_is_closed(self):
        self.assertEqual(
            fleet_tui_model.stabilize_markdown("intro\n\n```python\nprint(1)"),
            "intro\n\n```python\nprint(1)\n```\n")

    def test_a_closed_fence_is_left_alone(self):
        text = "intro\n\n```python\nprint(1)\n```\n"
        self.assertEqual(fleet_tui_model.stabilize_markdown(text), text)

    def test_a_tilde_fence_closes_with_its_own_marker(self):
        self.assertEqual(fleet_tui_model.stabilize_markdown("~~~\nx = 1"),
                         "~~~\nx = 1\n~~~\n")

    def test_blank_text_stays_blank(self):
        for text in ("", None, "   ", "\n\n"):
            with self.subTest(text=text):
                self.assertEqual(fleet_tui_model.stabilize_markdown(text), "")

    def test_the_result_always_ends_with_a_newline(self):
        self.assertTrue(
            fleet_tui_model.stabilize_markdown("no trailing newline").endswith("\n"))
        self.assertTrue(
            fleet_tui_model.stabilize_markdown("line\n").endswith("\n"))

    def test_it_is_idempotent(self):
        once = fleet_tui_model.stabilize_markdown(MARKDOWN_REPLY)
        self.assertEqual(fleet_tui_model.stabilize_markdown(once), once)
        partial = "half\n\n```\ncode"
        self.assertEqual(fleet_tui_model.stabilize_markdown(
            fleet_tui_model.stabilize_markdown(partial)),
            fleet_tui_model.stabilize_markdown(partial))

    def test_crlf_is_normalised(self):
        self.assertEqual(fleet_tui_model.stabilize_markdown("a\r\nb"),
                         "a\nb\n")

    def test_every_prefix_of_a_reply_leaves_fences_balanced(self):
        text = MARKDOWN_REPLY
        for end in range(len(text) + 1):
            source = fleet_tui_model.stabilize_markdown(text[:end])
            fences = [line for line in source.split("\n")
                      if line.lstrip().startswith("```")]
            with self.subTest(end=end):
                self.assertEqual(len(fences) % 2, 0, source)

    def test_quoted_fences_do_not_confuse_the_count(self):
        self.assertEqual(
            fleet_tui_model.stabilize_markdown("```\na\n```\n\ntext"),
            "```\na\n```\n\ntext\n")


class OneLineFenceTest(unittest.TestCase):
    """A one-line ```` ```code``` ```` is an inline span, not a code block.

    CommonMark forbids a backtick in a backtick fence's info string, so the
    line below opens nothing at all.  Reading it as an opener made the whole
    rest of the reply paint as a code block -- ``stabilize_markdown`` closed
    the "block" it thought it saw -- and handed the copy button a snippet made
    of the prose that followed it (issue #57).
    """

    def test_a_one_line_fence_leaves_the_text_after_it_as_prose(self):
        text = "```code```\nthe text after it is prose."
        self.assertEqual(fleet_tui_model.stabilize_markdown(text), text + "\n")
        self.assertEqual(fleet_tui_model.fenced_code_blocks(text), [])

    def test_a_wider_inline_span_is_not_a_block_either(self):
        for marker in ("````", "`````"):
            text = "%scode%s\nstill prose." % (marker, marker)
            with self.subTest(marker=marker):
                self.assertEqual(
                    fleet_tui_model.stabilize_markdown(text), text + "\n")
                self.assertEqual(fleet_tui_model.fenced_code_blocks(text), [])

    def test_a_backtick_in_the_info_string_never_opens_a_block(self):
        text = "  ```py`thon\nnot code either."
        self.assertEqual(fleet_tui_model.stabilize_markdown(text), text + "\n")
        self.assertEqual(fleet_tui_model.fenced_code_blocks(text), [])

    def test_a_tilde_fence_info_string_may_hold_a_backtick(self):
        # Only a backtick fence forbids it, so this one is a real block.
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("~~~js`x\nrun()\n~~~\n"),
            [{"language": "js`x", "code": "run()"}])

    def test_a_real_multiline_block_still_opens(self):
        for text, language, code in (
                ("```python\nprint(1)\n```\n", "python", "print(1)"),
                ("```\nplain\nlines\n```\n", "", "plain\nlines"),
                ("  ````md\n  x = 1\n  ````\n", "md", "x = 1"),
                ("~~~sh\nls -l\n~~~\n", "sh", "ls -l")):
            with self.subTest(text=text):
                self.assertEqual(fleet_tui_model.fenced_code_blocks(text),
                                 [{"language": language, "code": code}])

    def test_a_real_block_after_a_one_line_span_is_still_found(self):
        text = "```code```\nthen:\n\n```python\nprint(1)\n```\n"
        self.assertEqual(fleet_tui_model.fenced_code_blocks(text),
                         [{"language": "python", "code": "print(1)"}])
        self.assertEqual(fleet_tui_model.stabilize_markdown(text), text)


def _app(cockpit, cache_dir=None):
    """The dashboard app pointed at one fake cockpit, with a fixed clock.

    ``cache_dir`` keeps the snapshot cache out of ``~/.cache/fleet-tui``: this
    module must not seed the cache the rest of the suite starts from.
    """
    return fleet_tui.FleetTuiApp(
        client=base._FakeClient(),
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


def _conversation_with(messages, cid="c-md"):
    cockpit = base._FakeCockpit(now=2000.0)
    cockpit.add_conversation(
        base._cockpit_conversation(cid, "alpha", "chat", 30.0), messages=messages)
    return cockpit


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class ChatMarkdownRenderTest(unittest.TestCase):
    """The chat transcript paints a Markdown reply as a document."""

    @classmethod
    def setUpClass(cls):
        cls._cache = tempfile.TemporaryDirectory(prefix="fleet-md-cache-")

    @classmethod
    def tearDownClass(cls):
        cls._cache.cleanup()

    def _app(self, cockpit):
        """The app for one test, with this class's own snapshot cache."""
        return _app(cockpit, cache_dir=self._cache.name)

    def test_a_markdown_reply_is_painted_by_the_markdown_widget(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MARKDOWN_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                widget = app.screen.query_one(fleet_tui.ChatMarkdown)
                # It really is Textual's Markdown widget, inside the transcript.
                self.assertIsInstance(widget, Markdown)
                self.assertTrue(widget.has_class("chat-msg"))
                self.assertIs(widget.parent.parent, app.screen.query_one("#chat-log"))
                # And it carries the reply itself, so a copy or a probe reads it.
                self.assertEqual(widget.source,
                                 fleet_tui_model.stabilize_markdown(MARKDOWN_REPLY))
                # A reply is a label, never text selection to trip over.
                self.assertFalse(widget.allow_select)

        asyncio.run(_run())

    def test_tables_bold_headings_and_lists_lose_their_raw_syntax(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MARKDOWN_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                await pilot.pause(0.2)
                painted = base._painted_text(app)
                # The text of every block is there...
                for expected in ("Fleet report", "Some bold and italic text",
                                 "inline code", "first item", "second item",
                                 "build", "one", "quoted line"):
                    self.assertIn(expected, painted)
                # ...and none of the syntax that produced it is. An ordered
                # list keeps its numbers (that is what it renders as), so its
                # marker is the bullet dash of the unordered one and the
                # heading/table/fence/quote markers around it.
                for marker in ("**", "## ", "|---", "```", "`inline code`",
                               "- first item", "> a quoted line"):
                    self.assertNotIn(marker, painted)

        asyncio.run(_run())

    def test_a_reply_that_ends_inside_a_fence_paints_as_code(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "here it is\n\n```python\nprint(1)")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                await pilot.pause(0.2)
                painted = base._painted_text(app)
                self.assertIn("print(1)", painted)
                self.assertNotIn("```", painted)

        asyncio.run(_run())

    def test_a_plain_reply_keeps_the_plain_row(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", "pong: ping")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: any("pong: ping" in line
                                       for line in base._chat_lines(app))))
                # A one-line answer is not a document: no parser, no rewrapping.
                self.assertFalse(app.screen.query(fleet_tui.ChatMarkdown))
                self.assertTrue(any("pong: ping" in line
                                    for line in base._chat_lines(app)))

        asyncio.run(_run())

    def test_the_humans_own_row_stays_plain_even_with_markdown_syntax(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("user", "**not** my list:\n- one\n- two")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: any(line.startswith("You: **not**")
                                       for line in base._chat_lines(app))))
                # The human's message keeps its own row wording and styling.
                self.assertFalse(app.screen.query(fleet_tui.ChatMarkdown))
                self.assertIn("You: **not** my list:", base._chat_lines(app)[0])
                self.assertIn("**not**", base._painted_text(app))

        asyncio.run(_run())

    def test_a_system_notice_stays_a_plain_dim_row(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("system", "started a fresh session")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: any("started a fresh session" in line
                                       for line in base._chat_lines(app))))
                self.assertFalse(app.screen.query(fleet_tui.ChatMarkdown))

        asyncio.run(_run())

    def test_streaming_updates_repaint_the_reply_without_crashing(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MARKDOWN_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                widget = app.screen.query_one(fleet_tui.ChatMarkdown)
                # A half-written table and an unclosed fence, chunk by chunk.
                for partial in ("## Stream", "## Stream\n\n| a | b |",
                                "## Stream\n\n| a | b |\n|---|---|",
                                "## Stream\n\n| a | b |\n|---|---|\n| 1 | 2 |",
                                "## Stream\n\n```python\nprint(1)"):
                    widget.set_markdown(partial)
                    await pilot.pause(0.05)
                    self.assertTrue(app.is_running)
                self.assertTrue(widget.source.endswith("```\n"))
                painted = base._painted_text(app)
                self.assertIn("Stream", painted)
                self.assertIn("print(1)", painted)
                self.assertIn("1", painted)
                self.assertNotIn("```", painted)
                # The finished reply replaces the partial one in place.
                widget.set_markdown("## Stream\n\ndone: **all** of it")
                await pilot.pause(0.2)
                painted = base._painted_text(app)
                self.assertIn("done: all of it", painted)
                self.assertNotIn("print(1)", painted)
                self.assertNotIn("**", painted)
                self.assertIs(app.screen.query_one(fleet_tui.ChatMarkdown), widget)

        asyncio.run(_run())

    def test_a_message_repaints_from_growing_text_for_both_kinds_of_row(self):
        async def _run():
            cockpit = _conversation_with([
                _chat_message("user", "hello"),
                _chat_message("assistant", "one"),
                _chat_message("assistant", "## a report"),
            ])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: len(app.screen.query(fleet_tui.ChatMessage)) == 3))
                rows = list(app.screen.query(fleet_tui.ChatMessage))
                # The plain row grows as plain text...
                rows[1].set_text("one, two")
                self.assertTrue(await base._until(
                    pilot, lambda: "one, two" in base._painted_text(app)))
                self.assertFalse(list(rows[1].query(fleet_tui.ChatMarkdown)))
                # ...and the Markdown row grows as Markdown.
                rows[2].set_text("## a report\n\n| k | v |\n|---|---|\n| a | 1 |")
                self.assertTrue(await base._until(
                    pilot, lambda: "a report" in base._painted_text(app)))
                painted = base._painted_text(app)
                self.assertIn("a report", painted)
                self.assertNotIn("## ", painted)
                self.assertEqual(len(list(rows[2].query(fleet_tui.ChatMarkdown))), 1)

        asyncio.run(_run())

    def test_a_wide_table_stays_inside_the_transcript(self):
        wide = ("| runner | provider | task | status |\n"
                "|--------|----------|------|--------|\n"
                "| vivobook | antigravity | t-verylongtaskid | running |\n"
                "| worker1 | vibe | t-other-long-id | reviewing |\n")

        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", wide)])
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                await pilot.pause(0.2)
                log = app.screen.query_one("#chat-log")
                widget = app.screen.query_one(fleet_tui.ChatMarkdown)
                self.assertLessEqual(widget.size.width, log.size.width)
                self.assertLessEqual(widget.region.right, log.region.right)
                for line in base._painted_text(app).split("\n"):
                    self.assertLessEqual(len(line), 80)
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_repainting_the_transcript_replaces_the_markdown_reply(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MARKDOWN_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                screen = app.screen
                # The whole transcript is re-fetched and repainted: the old
                # Markdown block is taken down, never stacked under a new one.
                await screen._load_transcript()
                await pilot.pause(0.1)
                await screen._load_transcript()
                await pilot.pause(0.2)
                self.assertEqual(len(app.screen.query(fleet_tui.ChatMarkdown)), 1)
                self.assertEqual(len(app.screen.query(fleet_tui.CopyButton)), 1)
                self.assertIn("Fleet report", base._painted_text(app))
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_an_escape_sequence_never_reaches_the_markdown_source(self):
        async def _run():
            hostile = "# Heading\x1b[31m red"
            cockpit = _conversation_with([_chat_message("assistant", hostile)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                widget = app.screen.query_one(fleet_tui.ChatMarkdown)
                self.assertNotIn("\x1b", widget.source)
                self.assertNotIn("\x1b", base._painted_text(app))

        asyncio.run(_run())

    def test_the_copy_button_still_copies_the_raw_markdown(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MARKDOWN_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                copied = []
                app.copy_to_clipboard = copied.append
                await pilot.click(fleet_tui.CopyButton)
                self.assertTrue(await base._until(pilot, lambda: bool(copied)))
                # What the server stored, not the rendered document.
                self.assertEqual(copied, [MARKDOWN_REPLY])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
