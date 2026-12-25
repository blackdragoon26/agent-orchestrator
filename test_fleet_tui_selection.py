"""Legibility of the TUI list rows: real WCAG contrast of selected rows.

The selected conversation row, task chip and project row all used to paint the
theme's bright ``$accent`` (``#ffa62b`` in ``textual-dark``) behind default,
``dim`` and status-coloured text, which left the selected line at ~1.2:1-1.6:1
contrast -- effectively unreadable.  These tests read the foreground colours
the widgets actually paint (from the ``Text`` each row keeps) and the
backgrounds the stylesheets actually apply, and check the contrast ratio.

The module imports cleanly without textual/rich: the tests are skipped there.
"""

import re
import unittest

try:  # the styling under test lives in the TUI, which needs textual/rich
    import fleet_tui
    from rich.text import Text  # noqa: F401

    HAVE_TEXTUAL = True
except Exception:  # pragma: no cover - exercised where textual is absent
    fleet_tui = None
    HAVE_TEXTUAL = False

NEEDS_TEXTUAL = unittest.skipUnless(HAVE_TEXTUAL, "needs textual/rich for the TUI styling")

# ``textual-dark`` (the app's theme): the background an unselected row inherits.
APP_BACKGROUND = "#121212"

# WCAG AA for normal text; the floor for the secondary text -- ``dim`` token
# counts (the attribute roughly halves their brightness, so they can never reach
# the undimmed ratio) and the deliberately recessive finished-task grey.
MIN_MAIN_CONTRAST = 4.5
MIN_SECONDARY_CONTRAST = 3.0

# Statuses a task chip can carry; every one of them has to stay readable.
TASK_STATUSES = (
    "running",
    "ready",
    "reviewing",
    "review_pending",
    "queued",
    "escalated",
    "rejected",
    "cancelled",
    "applied",
    "dropped",
    "done",
)


def _to_rgb(color):
    """``#rgb``/``#rrggbb``/``#rrggbbaa`` -> (r, g, b); the alpha is dropped."""
    value = str(color).strip()
    if value.startswith("#"):
        value = value[1:]
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) not in (6, 8):
        raise AssertionError("not a hex colour: %r" % (color,))
    return tuple(int(value[index:index + 2], 16) for index in (0, 2, 4))


def relative_luminance(color):
    """WCAG 2 relative luminance of a colour (0 = black, 1 = white)."""

    def channel(value):
        value = value / 255.0
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(value) for value in _to_rgb(color))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(foreground, background):
    """WCAG contrast ratio between two colours (1:1 .. 21:1)."""
    first = relative_luminance(foreground)
    second = relative_luminance(background)
    lighter, darker = max(first, second), min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


def dimmed(color, background):
    """``dim`` rendered over ``background``.

    ``dim`` is a terminal attribute (SGR 2), not a colour: the conservative end
    of what terminals do with it is half brightness, i.e. half-way between the
    colour and the background it sits on.
    """
    return "#%02x%02x%02x" % tuple(
        int(round((front + back) / 2.0))
        for front, back in zip(_to_rgb(color), _to_rgb(background))
    )


_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")


def css_rules(*sheets):
    """Flatten stylesheet text into ``[(selector, {declaration: value})]``."""
    rules = []
    for sheet in sheets:
        for selectors, body in _RULE.findall(sheet or ""):
            declarations = {}
            for chunk in body.split(";"):
                if ":" not in chunk:
                    continue
                name, _, value = chunk.partition(":")
                declarations[name.strip().lower()] = value.strip()
            for selector in selectors.split(","):
                selector = selector.strip()
                if selector:
                    rules.append((selector, declarations))
    return rules


def declared(rules, selectors, name):
    """The winning value of ``name`` for a state, from its chain of selectors.

    ``selectors`` lists every selector that applies to that state, least
    specific first; the last rule that declares the property wins, and the
    stylesheets put the more specific state rules last.
    """
    wanted = set(selectors)
    value = None
    for selector, declarations in rules:
        if selector in wanted and name in declarations:
            value = declarations[name]
    return value


def span_color(style):
    """The colour out of a style string such as ``"bold #facc15"``."""
    match = _HEX.search(str(style or ""))
    return match.group(0) if match else None


class SelectionCase(unittest.TestCase):
    """Shared helpers: the stylesheets and the background of a state."""

    def setUp(self):
        self.rules = css_rules(
            fleet_tui.FleetTuiApp.CSS,
            fleet_tui.ConversationsScreen.CSS,
        )

    def background(self, selectors):
        value = declared(self.rules, selectors, "background")
        self.assertIsNotNone(value, "no background declared for %s" % (selectors,))
        self.assertNotIn(
            "$accent",
            value,
            "the bright $accent must not back a selected row (%s)" % (selectors,),
        )
        self.assertNotIn(
            "$primary",
            value,
            "the blue $primary must not back a selected row (%s)" % (selectors,),
        )
        self.assertNotEqual(
            _to_rgb(value),
            (0xFF, 0xA6, 0x2B),
            "the bright orange accent must not back a selected row",
        )
        return value

    def assert_readable(self, foreground, background, minimum, message):
        self.assertIsNotNone(foreground, message)
        self.assertNotEqual(str(foreground).strip(), "", message)
        self.assertNotIn("$", str(foreground), "unresolved theme token: %r" % (foreground,))
        ratio = contrast_ratio(foreground, background)
        self.assertGreaterEqual(
            round(ratio, 2),
            minimum,
            "%s: %s on %s is %.2f:1 (< %s:1)" % (message, foreground, background, ratio, minimum),
        )
        return ratio


@NEEDS_TEXTUAL
class ConversationRowSelectionTest(SelectionCase):
    """The conversation list rows: normal, selected, hover, pinned, tokens."""

    CONVERSATION = {
        "id": "c-1",
        "title": "a conversation with a deliberately long title",
        "project": "agent-orchestrator",
        "created": 1980.0,
        "last_activity": 1990.0,
        "total_tokens": 999900,
        "pinned": False,
    }

    SELECTED = ("ConversationRow", "ConversationRow.selected")
    SELECTED_HOVER = SELECTED + ("ConversationRow:hover", "ConversationRow.selected:hover")
    SELECTED_FOCUS = SELECTED + ("ConversationRow:focus", "ConversationRow.selected:focus")

    def _row(self, selected, pinned=False):
        conversation = dict(self.CONVERSATION)
        conversation["pinned"] = pinned
        row = fleet_tui.ConversationRow(conversation, width=80)
        row.render_row(80, selected, now=2000.0)
        return row

    def _token_span(self, row):
        spans = [span for span in row._row_text.spans if span.style == "dim"]
        self.assertEqual(len(spans), 1, "the token count keeps its single dim span")
        start, end = spans[0].start, spans[0].end
        return row._row_text.plain[start:end]

    def test_unselected_row_is_readable(self):
        row = self._row(False)
        self.assert_readable(
            row._row_text.style,
            APP_BACKGROUND,
            MIN_MAIN_CONTRAST,
            "unselected conversation row",
        )

    def test_selected_row_is_readable(self):
        for label, selectors in (
            ("selected", self.SELECTED),
            ("selected+hover", self.SELECTED_HOVER),
            ("selected+focus", self.SELECTED_FOCUS),
        ):
            row = self._row(True)
            background = self.background(selectors)
            self.assert_readable(
                row._row_text.style,
                background,
                MIN_MAIN_CONTRAST,
                "conversation row (%s)" % label,
            )

    def test_selected_background_stands_out(self):
        for label, selectors in (
            ("selected", self.SELECTED),
            ("selected+hover", self.SELECTED_HOVER),
        ):
            background = self.background(selectors)
            self.assertGreater(
                abs(relative_luminance(background) - relative_luminance(APP_BACKGROUND)),
                0.02,
                "the %s row must stand out from the app background (%s)" % (label, background),
            )

    def test_palette_matches_the_row_styles(self):
        self.assertEqual(
            _to_rgb(self.background(self.SELECTED)), _to_rgb(fleet_tui.SELECTION_BG)
        )
        self.assertEqual(
            _to_rgb(self.background(self.SELECTED_HOVER)),
            _to_rgb(fleet_tui.SELECTION_BG_ACTIVE),
        )
        self.assertEqual(
            _to_rgb(declared(self.rules, self.SELECTED, "color")),
            _to_rgb(fleet_tui.SELECTION_TEXT),
        )
        self.assertEqual(
            _to_rgb(self._row(True)._row_text.style), _to_rgb(fleet_tui.SELECTION_TEXT)
        )
        self.assertEqual(_to_rgb(self._row(False)._row_text.style), _to_rgb(fleet_tui.ROW_TEXT))

    def test_selected_pinned_row_is_readable(self):
        row = self._row(True, pinned=True)
        self.assertTrue(row._row_text.plain.startswith("\u2605"), row._row_text.plain)
        for selectors in (self.SELECTED, self.SELECTED_HOVER):
            self.assert_readable(
                row._row_text.style,
                self.background(selectors),
                MIN_MAIN_CONTRAST,
                "pinned+selected conversation row",
            )

    def test_token_count_is_readable(self):
        for selected, selectors in (
            (False, None),
            (True, self.SELECTED),
            (True, self.SELECTED_HOVER),
        ):
            row = self._row(selected)
            cells = self._token_span(row)
            self.assertTrue(cells.endswith("tok"), cells)
            background = APP_BACKGROUND if selectors is None else self.background(selectors)
            foreground = row._row_text.style
            self.assert_readable(
                foreground,
                background,
                MIN_MAIN_CONTRAST,
                "token count (%s)" % ("selected" if selected else "unselected"),
            )
            self.assert_readable(
                dimmed(foreground, background),
                background,
                MIN_SECONDARY_CONTRAST,
                "dim token count (%s)" % ("selected" if selected else "unselected"),
            )


@NEEDS_TEXTUAL
class TaskChipSelectionTest(SelectionCase):
    """Every task status, selected and not, on the row's real background."""

    SELECTED = ("TaskChip", "TaskChip.selected")
    SELECTED_HOVER = SELECTED + ("TaskChip:hover", "TaskChip.selected:hover")

    def test_state_colors_are_all_covered(self):
        self.assertEqual(set(TASK_STATUSES) - set(fleet_tui.STATE_COLORS), set())
        for status in TASK_STATUSES:
            self.assertIn(status, fleet_tui.STATE_COLORS)

    def _chip(self, status):
        return fleet_tui.TaskChip(
            {
                "id": "t-1",
                "number": 1,
                "status": status,
                "worker_runner": "worker1",
                "age_s": 61,
            },
            width=80,
        )

    def _statuses(self):
        return list(TASK_STATUSES) + ["unknown", None]

    def test_selected_chip_is_readable_for_every_status(self):
        background = self.background(self.SELECTED)
        for status in self._statuses():
            with self.subTest(status=status):
                chip = self._chip(status)
                chip.set_class(True, "selected")
                selected = chip._row_text.style
                self.assertIn("selected", chip.classes)
                self.assert_readable(
                    selected,
                    background,
                    MIN_MAIN_CONTRAST,
                    "selected task chip, status %r" % (status,),
                )

    def test_unselected_chip_stays_readable(self):
        for status in self._statuses():
            with self.subTest(status=status):
                chip = self._chip(status)
                self.assertNotIn("selected", chip.classes)
                self.assert_readable(
                    chip._row_text.style,
                    APP_BACKGROUND,
                    MIN_SECONDARY_CONTRAST,
                    "unselected task chip, status %r" % (status,),
                )

    def test_selection_repaints_lifted_statuses(self):
        for status in ("cancelled", "applied", "dropped", "done", "escalated", "rejected"):
            with self.subTest(status=status):
                chip = self._chip(status)
                chip.set_class(False, "selected")
                unselected = chip._row_text.style
                chip.set_class(True, "selected")
                selected = chip._row_text.style
                self.assertNotEqual(
                    selected,
                    unselected,
                    "a selected chip must repaint its text (%r)" % (status,),
                )
                chip.set_class(False, "selected")
                self.assertEqual(chip._row_text.style, unselected, "deselecting restores the colour")

    def test_selected_chip_hover_is_readable(self):
        background = self.background(self.SELECTED_HOVER)
        for status in self._statuses():
            with self.subTest(status=status):
                chip = self._chip(status)
                chip.set_class(True, "selected")
                self.assert_readable(
                    chip._row_text.style,
                    background,
                    MIN_MAIN_CONTRAST,
                    "selected+hover task chip, status %r" % (status,),
                )

    def test_palette_matches_the_chip_styles(self):
        self.assertEqual(
            _to_rgb(self.background(self.SELECTED)), _to_rgb(fleet_tui.SELECTION_BG)
        )
        self.assertEqual(
            _to_rgb(self.background(self.SELECTED_HOVER)),
            _to_rgb(fleet_tui.SELECTION_BG_ACTIVE),
        )


@NEEDS_TEXTUAL
class ProjectRowSelectionTest(SelectionCase):
    """The active (selected) project row: name and active-task badge."""

    ACTIVE = ("ProjectRow", "ProjectRow.active")
    ACTIVE_HOVER = ACTIVE + ("ProjectRow:hover", "ProjectRow.active:hover")
    ACTIVE_FOCUS = ACTIVE + ("ProjectRow:focus", "ProjectRow.active:focus")

    def _row(self, count):
        return fleet_tui.ProjectRow("agent-orchestrator", count=count, active=True, width=16)

    def test_palette_matches_the_project_styles(self):
        self.assertEqual(
            _to_rgb(self.background(self.ACTIVE)), _to_rgb(fleet_tui.SELECTION_BG)
        )
        self.assertEqual(
            _to_rgb(self.background(self.ACTIVE_HOVER)),
            _to_rgb(fleet_tui.SELECTION_BG_ACTIVE),
        )
        self.assertEqual(
            _to_rgb(declared(self.rules, self.ACTIVE, "color")),
            _to_rgb(fleet_tui.SELECTION_TEXT),
        )

    def test_active_project_name_is_readable(self):
        for label, selectors in (
            ("active", self.ACTIVE),
            ("active+hover", self.ACTIVE_HOVER),
            ("active+focus", self.ACTIVE_FOCUS),
        ):
            row = self._row(3)
            self.assertIn("active", row.classes)
            background = self.background(selectors)
            foreground = declared(self.rules, selectors, "color")
            self.assert_readable(
                foreground,
                background,
                MIN_MAIN_CONTRAST,
                "project name (%s)" % label,
            )

    def test_active_project_badge_is_readable(self):
        for label, selectors in (
            ("active", self.ACTIVE),
            ("active+hover", self.ACTIVE_HOVER),
        ):
            background = self.background(selectors)
            badges = [
                colour
                for colour in (span_color(span.style) for span in self._row(3)._row_text.spans)
                if colour is not None
            ]
            self.assertEqual(len(badges), 1, "the active-task badge carries its own colour")
            self.assert_readable(
                badges[0],
                background,
                MIN_MAIN_CONTRAST,
                "active-task badge (%s)" % label,
            )

    def test_no_badge_without_active_tasks(self):
        row = self._row(0)
        self.assertEqual(
            [span_color(span.style) for span in row._row_text.spans if span_color(span.style)],
            [],
            "a project with no active tasks paints no badge",
        )
        background = self.background(self.ACTIVE)
        self.assert_readable(
            declared(self.rules, self.ACTIVE, "color"),
            background,
            MIN_MAIN_CONTRAST,
            "project name without a badge",
        )


if __name__ == "__main__":
    unittest.main()
