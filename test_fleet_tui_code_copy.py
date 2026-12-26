"""Every fenced code block of a chat reply carries its own copy button.

A boss reply painted as Markdown can hold one snippet or five, tagged with a
language or bare, mixed in with a table and a list.  Each of those blocks has
to offer its own ``copy`` button, and that button has to put *that block's*
code -- the lines between the fences, never the fences or the language tag --
on the clipboard.  The message-level ``copy`` button keeps copying the whole
reply, so the two affordances have to stay distinct.

The pure half of the decision lives in ``fleet_tui_model``
(``fenced_code_blocks``) and is tested without Textual; the screen half is a
Textual pilot run, because the only honest checks are what the compositor
paints and what a press really hands to the clipboard (mocked here, so no test
depends on a terminal's OSC 52 support).

Run from the repo root: ``python3 -m unittest test_fleet_tui_code_copy``
(with ``FLEET_REQUIRE_TEXTUAL=1`` the pilot tests are a hard requirement).

This module is listed first in the acceptance command, so it is imported before
anything else has decided whether Textual is visible: importing
``test_fleet_tui_markdown`` first is what puts the documented TUI venv on
``sys.path`` (its module-level job), and every import below then sees the real
packages.
"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Imported for its import-time side effect (the TUI venv on ``sys.path``) as
# well as for the ``_app``/``_open_chat`` style helpers it documents.
import test_fleet_tui_markdown as markdown_tests  # noqa: E402,F401
import fleet_tui  # noqa: E402
import fleet_tui_model  # noqa: E402
import test_fleet_tui as base  # noqa: E402

HAVE_TEXTUAL = base.HAVE_TEXTUAL

#: One reply with a language-tagged block, a tilde-fenced block and a bare one,
#: each holding two lines, so a mix-up between buttons would be visible.
THREE_BLOCKS_REPLY = """Here is the plan.

```python
print(1)
print(2)
```

Then the shell:

~~~bash
ls -l
echo done
~~~

And a bare one:

```
plain line
more plain
```
"""

#: A reply that is a document first and a snippet second: the Markdown around
#: the code has to keep rendering as Markdown.
MIXED_REPLY = """## Fleet report

Some **bold** text with `inline code`:

| step | state |
|------|-------|
| build | ok |

```python
for step in steps:
    run(step)
```

- first item
- second item

> a quoted line
"""

#: The exact code of each block above, in the order they appear.
MIXED_CODE = ["for step in steps:\n    run(step)"]


def _button_label(button):
    """The button's label as plain text (Textual stores it as ``Content``)."""
    label = getattr(button, "label", "")
    return getattr(label, "plain", label)


def _mock_clipboard(app):
    """Stand in for the terminal's clipboard: every copy lands in a ``Mock``."""
    clipboard = mock.Mock(name="clipboard")
    app.copy_to_clipboard = clipboard
    return clipboard


class FencedCodeBlocksTest(unittest.TestCase):
    """``fenced_code_blocks``: what one block's button must copy."""

    def test_a_tagged_block_reports_its_language_and_its_code(self):
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks(
                "intro\n\n```python\nprint(1)\nprint(2)\n```\n"),
            [{"language": "python", "code": "print(1)\nprint(2)"}])

    def test_an_untagged_block_reports_no_language(self):
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("```\nplain\n```\n"),
            [{"language": "", "code": "plain"}])

    def test_a_tilde_fence_is_a_block_too(self):
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("~~~bash\nls -l\n~~~\n"),
            [{"language": "bash", "code": "ls -l"}])

    def test_every_block_of_one_reply_is_reported_in_order(self):
        blocks = fleet_tui_model.fenced_code_blocks(THREE_BLOCKS_REPLY)
        self.assertEqual(
            blocks,
            [{"language": "python", "code": "print(1)\nprint(2)"},
             {"language": "bash", "code": "ls -l\necho done"},
             {"language": "", "code": "plain line\nmore plain"}])

    def test_the_fence_lines_and_the_language_tag_are_not_part_of_the_code(self):
        for text in ("```python\nx = 1\n```\n", "~~~python\nx = 1\n~~~\n",
                     "````python\nx = 1\n````\n"):
            with self.subTest(text=text):
                code = fleet_tui_model.fenced_code_blocks(text)[0]["code"]
                self.assertEqual(code, "x = 1")
                for marker in ("```", "~~~", "python"):
                    self.assertNotIn(marker, code)

    def test_a_reply_without_a_fence_reports_no_block(self):
        for text in ("", None, "   ", "pong: ping", "a **bold** line",
                     "| a | b |\n|---|---|\n| 1 | 2 |"):
            with self.subTest(text=text):
                self.assertEqual(fleet_tui_model.fenced_code_blocks(text), [])

    def test_an_unclosed_fence_still_reports_the_code_it_has(self):
        # A reply that is still arriving: the block runs to the end instead of
        # being dropped, so a partial reply already offers a usable button.
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("here\n\n```python\nprint(1)"),
            [{"language": "python", "code": "print(1)"}])
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("```\nfirst\nsecond"),
            [{"language": "", "code": "first\nsecond"}])

    def test_a_stray_closer_does_not_swallow_the_rest_of_the_reply(self):
        # A fence marker inside a block (a nested example) is content, not the
        # end of the block: only a bare run of the same marker closes it.
        text = ("````markdown\n```python\nprint(1)\n```\n````\n\nafter\n")
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks(text),
            [{"language": "markdown", "code": "```python\nprint(1)\n```"}])

    def test_blank_lines_and_indentation_inside_the_code_are_kept(self):
        text = "```\ndef a():\n    return 1\n\ndef b():\n    return 2\n```\n"
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks(text)[0]["code"],
            "def a():\n    return 1\n\ndef b():\n    return 2")

    def test_trailing_blank_space_after_the_code_is_dropped(self):
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("```\nx = 1\n\n\n```\n")[0]["code"],
            "x = 1")

    def test_an_indented_fence_is_dedented_by_its_own_indent(self):
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("  ```sh\n  ls -l\n  ```\n"),
            [{"language": "sh", "code": "ls -l"}])

    def test_windows_line_endings_are_normalised(self):
        self.assertEqual(
            fleet_tui_model.fenced_code_blocks("```py\r\nx = 1\r\n```\r\n"),
            [{"language": "py", "code": "x = 1"}])

    def test_the_snippet_is_what_the_renderer_paints(self):
        # The helper exists to agree with the widget: the source it reads is the
        # one ChatMarkdown parses, so both halves quote the same code.
        source = fleet_tui_model.stabilize_markdown(THREE_BLOCKS_REPLY)
        self.assertEqual(
            [block["code"] for block in fleet_tui_model.fenced_code_blocks(source)],
            ["print(1)\nprint(2)", "ls -l\necho done", "plain line\nmore plain"])


class TextualDemandTest(unittest.TestCase):
    """A run that demands Textual must not skip the pilot tests instead."""

    def test_a_demanding_run_really_has_textual(self):
        if not base.REQUIRE_TEXTUAL:
            self.skipTest("only a run with FLEET_REQUIRE_TEXTUAL checks this")
        self.assertTrue(
            HAVE_TEXTUAL,
            "FLEET_REQUIRE_TEXTUAL is set but Textual is missing: run this "
            "suite with $HOME/.local/share/fleet-tui-venv/bin/python")


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class CodeCopyButtonShapeTest(unittest.TestCase):
    """The block button is its own widget, not the message's ``copy`` one."""

    def test_it_carries_the_code_and_the_language(self):
        button = fleet_tui.CodeCopyButton("print(1)", "python")
        self.assertEqual(button.code_text, "print(1)")
        self.assertEqual(button.language, "python")
        self.assertEqual(_button_label(button), "copy")
        self.assertTrue(button.has_class("code-copy"))

    def test_it_is_focusable_so_a_block_can_be_copied_from_the_keyboard(self):
        # The message-level button deliberately never takes focus; a block's
        # button may, so its snippet is reachable without a mouse.
        self.assertTrue(fleet_tui.CodeCopyButton("x").can_focus)
        self.assertFalse(fleet_tui.CopyButton("x").can_focus)

    def test_it_is_never_mistaken_for_the_message_button(self):
        # ``test_fleet_tui_markdown`` clicks ``CopyButton`` by class: a block
        # button must not join that query.
        self.assertFalse(issubclass(fleet_tui.CodeCopyButton, fleet_tui.CopyButton))

    def test_a_markdown_reply_builds_its_fences_with_the_button_block(self):
        widget = fleet_tui.ChatMarkdown("```python\nx = 1\n```\n")
        self.assertIs(widget.get_block_class("fence"), fleet_tui.ChatCodeFence)
        self.assertIs(widget.get_block_class("code_block"),
                      fleet_tui.ChatCodeFence)
        # Everything that is not code is still the stock Textual block.
        for name in ("paragraph_open", "table_open", "bullet_list_open",
                     "blockquote_open", "h1", "hr"):
            with self.subTest(name=name):
                self.assertIsNot(widget.get_block_class(name),
                                 fleet_tui.ChatCodeFence)

    def test_an_empty_block_copies_an_empty_snippet(self):
        button = fleet_tui.CodeCopyButton("", "")
        self.assertEqual(button.code_text, "")
        self.assertEqual(button.language, "")


def _app(cockpit, cache_dir=None):
    """The dashboard app pointed at one fake cockpit, with a fixed clock."""
    return fleet_tui.FleetTuiApp(
        client=base._FakeClient(),
        projects_file="/tmp/projects.json",
        refresh=60.0,
        clock=lambda: 2000.0,
        cockpit_client=cockpit,
        project="all",
        cache_dir=cache_dir,
    )


async def _open_chat(pilot, app, rows=1, timeout=3.0):
    """Fleet view -> ``v`` -> the conversation list -> Enter -> ChatScreen."""
    await pilot.press("v")
    assert await base._until(
        pilot, lambda: isinstance(app.screen, fleet_tui.ConversationsScreen),
        timeout=timeout)
    assert await base._until(
        pilot, lambda: len(app.screen.query(fleet_tui.ConversationRow)) == rows,
        timeout=timeout)
    await pilot.press("enter")
    assert await base._until(
        pilot, lambda: isinstance(app.screen, fleet_tui.ChatScreen),
        timeout=timeout)


def _chat_message(role, text, **extra):
    message = {"role": role, "text": text, "ts": 1999.0, "stopped": None}
    message.update(extra)
    return message


def _conversation_with(messages, cid="c-code"):
    cockpit = base._FakeCockpit(now=2000.0)
    cockpit.add_conversation(
        base._cockpit_conversation(cid, "alpha", "chat", 30.0), messages=messages)
    return cockpit


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class ChatCodeCopyPilotTest(unittest.TestCase):
    """The chat transcript offers one copy button per fenced code block."""

    @classmethod
    def setUpClass(cls):
        cls._cache = tempfile.TemporaryDirectory(prefix="fleet-code-copy-cache-")

    @classmethod
    def tearDownClass(cls):
        cls._cache.cleanup()

    def _app(self, cockpit):
        """The app for one test, with this class's own snapshot cache."""
        return _app(cockpit, cache_dir=self._cache.name)

    async def _open(self, pilot, app, blocks, timeout=3.0):
        """Wait for the reply's ``blocks`` code buttons to be painted."""
        self.assertTrue(await base._until(
            pilot, lambda: len(app.screen.query(fleet_tui.CodeCopyButton))
            >= blocks, timeout=timeout))
        await pilot.pause(0.1)
        return list(app.screen.query(fleet_tui.CodeCopyButton))

    def test_a_single_block_gets_its_own_button_under_its_own_fence(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "here it is\n\n```python\nprint(1)\n```\n")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 1)
                fences = list(app.screen.query(fleet_tui.ChatCodeFence))
                self.assertEqual(len(fences), 1)
                self.assertEqual(len(buttons), 1)
                button = buttons[0]
                # The button belongs to that fence, so the row reads as one
                # snippet with its own affordance.
                self.assertIs(button.parent, fences[0])
                self.assertEqual(button.code_text, "print(1)")
                self.assertEqual(button.language, "python")
                # The message-level button is still there, untouched.
                self.assertEqual(len(app.screen.query(fleet_tui.CopyButton)), 1)

        asyncio.run(_run())

    def test_clicking_a_block_button_copies_only_that_block_and_confirms(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MIXED_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 1)
                clipboard = _mock_clipboard(app)
                await pilot.click(buttons[0])
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                # The snippet only: no fences, no language tag, no prose.
                self.assertEqual(clipboard.call_args_list, [mock.call(MIXED_CODE[0])])
                # The press confirms itself on the button...
                self.assertEqual(_button_label(buttons[0]), "Copied!")
                # ...and in the chat's own status line, which the user can see.
                self.assertEqual(app.screen._chat_status_text,
                                 "copied python code block")
                self.assertIn("copied python code block", base._painted_text(app))
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_each_of_several_blocks_copies_its_own_code(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", THREE_BLOCKS_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 50)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 3)
                self.assertEqual(len(buttons), 3)
                # The widget's buttons agree with the pure reader about what
                # each block is, in document order.
                self.assertEqual(
                    [button.code_text for button in buttons],
                    [block["code"] for block in
                     fleet_tui_model.fenced_code_blocks(THREE_BLOCKS_REPLY)])
                self.assertEqual([button.language for button in buttons],
                                 ["python", "bash", ""])
                clipboard = _mock_clipboard(app)
                expected = ["print(1)\nprint(2)", "ls -l\necho done",
                            "plain line\nmore plain"]
                # No button starts out claiming a press it never got.
                self.assertEqual([_button_label(button) for button in buttons],
                                 ["copy", "copy", "copy"])
                for index, button in enumerate(buttons):
                    await pilot.click(button)
                    self.assertTrue(await base._until(
                        pilot, lambda: clipboard.call_count == index + 1))
                    # Exactly one press, exactly this block's code.
                    self.assertEqual(clipboard.call_args_list[-1],
                                     mock.call(expected[index]))
                    self.assertEqual(_button_label(button), "Copied!")
                self.assertEqual(clipboard.call_args_list,
                                 [mock.call(code) for code in expected])
                # The status line names the block last copied: a bare fence has
                # no language to name.
                self.assertEqual(app.screen._chat_status_text, "copied code block")

        asyncio.run(_run())

    def test_a_tagged_block_names_its_language_in_the_status_line(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "```bash\nls -l\n```\n")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 1)
                clipboard = _mock_clipboard(app)
                await pilot.click(buttons[0])
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                self.assertEqual(app.screen._chat_status_text,
                                 "copied bash code block")

        asyncio.run(_run())

    def test_a_block_button_is_reachable_from_the_keyboard(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "```python\nprint(7)\n```\n")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 1)
                clipboard = _mock_clipboard(app)
                buttons[0].focus()
                await pilot.pause(0.05)
                await pilot.press("enter")
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                self.assertEqual(clipboard.call_args_list,
                                 [mock.call("print(7)")])

        asyncio.run(_run())

    def test_the_message_button_still_copies_the_whole_reply(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MIXED_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                await self._open(pilot, app, 1)
                clipboard = _mock_clipboard(app)
                await pilot.click(fleet_tui.CopyButton)
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                # What the server stored, fences and all, not one snippet.
                self.assertEqual(clipboard.call_args_list, [mock.call(MIXED_REPLY)])

        asyncio.run(_run())

    def test_non_code_markdown_keeps_rendering_as_markdown(self):
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", MIXED_REPLY)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                await self._open(pilot, app, 1)
                widget = app.screen.query_one(fleet_tui.ChatMarkdown)
                self.assertTrue(widget.has_class("chat-md"))
                # Still Textual's Markdown widget, still the reply's source.
                self.assertEqual(widget.source,
                                 fleet_tui_model.stabilize_markdown(MIXED_REPLY))
                painted = base._painted_text(app)
                for expected in ("Fleet report", "Some bold text with inline code",
                                 "build", "first item", "quoted line",
                                 "for step in steps:", "run(step)"):
                    self.assertIn(expected, painted)
                # The document's syntax is gone; the fence is not painted as
                # source and the table keeps its rows.
                for marker in ("## ", "**", "|---", "```", "> a quoted line"):
                    self.assertNotIn(marker, painted)

        asyncio.run(_run())

    def test_a_markdown_reply_without_code_offers_no_block_button(self):
        async def _run():
            cockpit = _conversation_with([_chat_message(
                "assistant", "| a | b |\n|---|---|\n| 1 | 2 |\n\n- one\n")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown))))
                await pilot.pause(0.2)
                self.assertFalse(app.screen.query(fleet_tui.ChatCodeFence))
                self.assertFalse(app.screen.query(fleet_tui.CodeCopyButton))

        asyncio.run(_run())

    def test_a_plain_row_still_carries_no_block_button(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "pong: ping")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                self.assertTrue(await base._until(
                    pilot, lambda: any("pong: ping" in line
                                       for line in base._chat_lines(app))))
                self.assertFalse(app.screen.query(fleet_tui.ChatMarkdown))
                self.assertFalse(app.screen.query(fleet_tui.CodeCopyButton))

        asyncio.run(_run())

    def test_a_streamed_reply_never_stacks_a_second_button(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "## Stream\n\n```python\nprint(1)\n```\n")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                # The dashboard is really up before ``v`` is pressed: a busy
                # host can take far longer than one pause to compose it.
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query("#graph")), timeout=5.0))
                await _open_chat(pilot, app, timeout=5.0)
                # The chat's own transcript has to be mounted before its
                # Markdown row can be driven chunk by chunk.
                self.assertTrue(await base._until(
                    pilot, lambda: bool(app.screen.query(fleet_tui.ChatMarkdown)),
                    timeout=5.0))
                widget = app.screen.query_one(fleet_tui.ChatMarkdown)
                await self._open(pilot, app, 1, timeout=5.0)
                # Chunk by chunk: a half-written block, an unclosed fence, then
                # a second block arrives.
                for partial in ("## Stream\n\n```python",
                                "## Stream\n\n```python\nprint(1)",
                                "## Stream\n\n```python\nprint(1)\nprint(2)",
                                "## Stream\n\n```python\nprint(1)\nprint(2)\n```\n"
                                "\n~~~bash\nls -l\n~~~\n"):
                    widget.set_markdown(partial)
                    expected = [block["code"] for block in
                                fleet_tui_model.fenced_code_blocks(partial)]
                    # The repaint lands with exactly the buttons the new text
                    # asks for: no stale button, no second one.
                    self.assertTrue(await base._until(
                        pilot, lambda: [button.code_text for button in
                                        app.screen.query(fleet_tui.CodeCopyButton)]
                        == expected, timeout=5.0))
                    self.assertTrue(app.is_running)
                    buttons = list(app.screen.query(fleet_tui.CodeCopyButton))
                    fences = list(app.screen.query(fleet_tui.ChatCodeFence))
                    self.assertEqual(len(buttons), len(fences))
                    for button, fence in zip(buttons, fences):
                        self.assertIs(button.parent, fence)
                # The last update is two blocks: two buttons, each its own code.
                buttons = list(app.screen.query(fleet_tui.CodeCopyButton))
                self.assertEqual([button.code_text for button in buttons],
                                 ["print(1)\nprint(2)", "ls -l"])
                clipboard = _mock_clipboard(app)
                # A click lands by screen coordinate, resolved against the
                # compositor's own map: on a busy host that map can still be a
                # frame behind the layout, so wait until the button is really
                # the widget under the point the click will use.
                button = buttons[1]
                self.assertTrue(await base._until(
                    pilot,
                    lambda: app.screen.get_widget_at(
                        button.region.x, button.region.y)[0] is button,
                    timeout=5.0))
                await pilot.click(button)
                self.assertTrue(await base._until(
                    pilot, lambda: clipboard.called, timeout=5.0))
                self.assertEqual(clipboard.call_args_list, [mock.call("ls -l")])
                # A reply that ends without any code takes the buttons with it,
                # and the new words are on screen: one wait for both, because a
                # busy compositor repaints the two in either order.
                widget.set_markdown("## Stream\n\ndone: **all** of it")
                self.assertTrue(await base._until(
                    pilot,
                    lambda: not app.screen.query(fleet_tui.CodeCopyButton)
                    and not app.screen.query(fleet_tui.ChatCodeFence)
                    and "done: all of it" in base._painted_text(app),
                    timeout=5.0))
                # Let the queued frame that repaint asked for settle.
                await pilot.pause()
                self.assertFalse(app.screen.query(fleet_tui.CodeCopyButton))
                self.assertFalse(app.screen.query(fleet_tui.ChatCodeFence))
                self.assertIn("done: all of it", base._painted_text(app))

        asyncio.run(_run())

    def test_an_unclosed_fence_offers_the_code_it_already_has(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "here it is\n\n```python\nprint(1)\nprint(2)")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 1)
                self.assertEqual(len(buttons), 1)
                self.assertEqual(buttons[0].code_text, "print(1)\nprint(2)")
                clipboard = _mock_clipboard(app)
                await pilot.click(buttons[0])
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                self.assertEqual(clipboard.call_args_list,
                                 [mock.call("print(1)\nprint(2)")])

        asyncio.run(_run())

    def test_a_fence_inside_a_list_or_a_quote_still_gets_a_button(self):
        reply = ("- item one\n\n  ```sh\n  ls\n  ```\n\n"
                 "> quoted:\n>\n> ```python\n> x = 1\n> ```\n")
        async def _run():
            cockpit = _conversation_with([_chat_message("assistant", reply)])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 2)
                self.assertEqual([button.code_text for button in buttons],
                                 ["ls", "x = 1"])
                clipboard = _mock_clipboard(app)
                await pilot.click(buttons[0])
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                self.assertEqual(clipboard.call_args_list, [mock.call("ls")])
                self.assertTrue(app.is_running)

        asyncio.run(_run())

    def test_a_missing_clipboard_is_reported_and_never_raises(self):
        async def _run():
            cockpit = _conversation_with(
                [_chat_message("assistant", "```python\nprint(1)\n```\n")])
            app = self._app(cockpit)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                await _open_chat(pilot, app)
                buttons = await self._open(pilot, app, 1)
                clipboard = mock.Mock(name="clipboard",
                                      side_effect=RuntimeError("no clipboard"))
                app.copy_to_clipboard = clipboard
                await pilot.click(buttons[0])
                self.assertTrue(await base._until(pilot, lambda: clipboard.called))
                await pilot.pause(0.1)
                self.assertTrue(app.screen._chat_status_text.startswith("copy: "))
                self.assertIn("clipboard", app.screen._chat_status_text)
                # A failed copy never claims to have confirmed one.
                self.assertEqual(_button_label(buttons[0]), "copy")
                self.assertTrue(app.is_running)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
