#!/usr/bin/env python3
"""Interactive Textual TUI for ``fleet tui``.

Renders the pure, side-effect-free data model from ``fleet_tui_model`` as a
clickable, dense Textual dashboard:

- a top line with the brand and one short summary (no counts block),
- a scrollable project sidebar (one line per project, with an active-task
  badge) replacing the old project tab row; its width is sized from the
  longest project name currently listed,
- a graph canvas (a single widget that owns the whole graph geometry) drawing
  one box per runner machine -- provider tag, state dot plus one word, and
  the labelled cpu/mem bars -- plus the numbered task arrows between the
  boxes, and hit-testing real click coordinates in its own ``on_click``; when
  no task is visible it shows a centred ``nothing running`` line,
- a fixed-width DETAILS panel (``#N <id>``, then one compact info line with the
  writer, the reviewer, the tokens used and the work folder, then one short
  line per field, in human words -- no booleans),
- a full-width bottom task list with one stable row widget per task (and, when
  the visible list is empty, a ``last finished`` heading with the last five
  finished tasks),
- a compact metrics panel (short cpu/mem/disk bars with percentages plus the
  cockpit and task token totals), hidden until ``m`` so the default screen
  stays clean,
- a one-line footer, and a ``?`` help overlay (keys, dot/colour legend,
  image fallback note),
- a text-only ``FLEET`` map screen (``fleet_tui_map``: ``you`` -> ``queue``
  -> machines -> providers, with running-task dots walking the edges), opened
  by ``g`` at any time and shown as the launch splash (at most 2 s from the
  local cache, skipped by any key press, ``FLEET_TUI_NO_SPLASH=1`` to skip),
- the AI settings screen (``s``): which provider, model and effort each of the
  three roles (``boss``, ``worker``, ``critic``) runs on, globally or per
  project, saved through the cockpit so it applies on the next message or task.
- the notes screen (``n``, once a cockpit is configured): one note per project
  scope plus the fleet-wide ``global`` one, read and edited on the cockpit, with
  unsaved text kept per scope the way the chat keeps an unsent message.

Provider logos are real images when ``textual-image`` and a graphics protocol
(kitty / iTerm2 inline images) are available; otherwise the boxes show the
provider's short coloured text tag (``vibe``/``gemini``/``claude``) -- a
rendered logo may replace the tag only when the image path genuinely
succeeded.  ``FLEET_TUI_IMAGES=0`` forces the tag path.

Because nothing in the hot path is destroyed and remounted on refresh, a
click whose press/release straddles a refresh still lands.

The UI thread never waits on the network: the app paints first from the local
snapshot cache (``fleet_tui_cache``, ``~/.cache/fleet-tui``), then a single
background fetcher performs the client calls and every derivation off the UI
thread and hands the finished payload back to the UI thread, which only
applies it to widgets.  A refresh tick while a fetch is in flight is dropped,
never queued, so the client is idle between cycles.  ``f``/``p`` re-derive
the visible rows from the raw data already in memory.  The top line carries
an ``updated Xs ago`` age recomputed by the 0.25 s animation timer.

Public API:

- ``run_tui(client, projects_file=None, settings=None, project='all',
  refresh=2.0, ascii_only=False, cockpit_url=None, cockpit_token_file=None,
  cockpit_client=None, splash=None, splash_seconds=2.0) -> int`` -- entry
  point used by ``fleet_queue_cli._cmd_tui``.
- ``MapScreen`` -- the text-only map (``g``, and the launch splash).
- ``SettingsScreen`` -- the AI settings (``s``): provider/model/effort per role.
- ``NoSelectStatic`` -- the label/notice/hint ``Static`` every widget here uses
  (``ALLOW_SELECT = False``, so clicking one never starts Textual's text
  selection and never trips its forwarding bug).
- ``ChatMarkdown`` -- one boss reply painted as Markdown (headings, emphasis,
  lists, quotes, tables, fenced code) instead of as raw ``**``/``|`` source;
  the human's own rows, system notices and plain one-line answers stay plain.
- ``ChatCodeFence`` / ``CodeCopyButton`` -- one fenced code block of such a
  reply and the ``copy`` button that carries only that block's own code, so a
  snippet is copied without its fences or its language tag.
- ``FleetTuiApp`` -- the ``textual.app.App`` subclass.
"""

import asyncio
import contextlib
import io
import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.error
from urllib.parse import urlparse
from uuid import uuid4

from rich.text import Text

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Input, Markdown, Static, TextArea

# The block that paints one fenced code block: its own copy button hangs off
# it (``ChatCodeFence``).  ``textual.widgets`` does not re-export the class, so
# it comes from the module that defines it.  A run whose textual is a stub (the
# pure tests, no TUI installed) has no such submodule; that run paints nothing,
# so the fallback only has to be importable.
try:
    from textual.widgets.markdown import MarkdownFence
except Exception:  # pragma: no cover - a stubbed textual never renders a fence
    MarkdownFence = Markdown

# The row the chat input's line counter is painted into: a muted segment joined
# onto the box's own row, so the counter never costs a layout row and never
# scrolls away with the text.  A stubbed rich/textual (the pure tests, no TUI
# installed) has neither module; those runs paint no counter at all.
try:
    from rich.segment import Segment
    from rich.style import Style
except Exception:  # pragma: no cover - rich is stubbed only in pure tests
    Segment = None
    Style = None
try:
    from textual.strip import Strip
except Exception:  # pragma: no cover - a stubbed textual has no such module
    Strip = None

import fleet_ai_config
import fleet_tui_cache
import fleet_tui_map
import fleet_tui_model

#: Where a swallowed-but-real TUI failure goes (mouse dispatch errors, above
#: all): a line the process keeps running in spite of, never a silent ``pass``.
logger = logging.getLogger("fleet_tui")
# Nothing here configures logging, and the default last-resort handler would
# print a caught mouse-error traceback over the dashboard. A null handler keeps
# the record in the logging tree (so anyone who configures logging, a test's
# ``assertLogs`` included, still sees it) and off the terminal.
logger.addHandler(logging.NullHandler())

# ``textual-image`` is strictly optional: when the package (or the terminal's
# graphics protocol) is missing, the badge path runs silently.  Nothing here
# may raise at import time.  ``FLEET_TUI_IMAGES=0`` forces the badge path.
try:
    import textual_image  # noqa: F401
except Exception:
    textual_image = None

# The cockpit client (``fleet_cockpit_client``) is provided by a separate
# task; an older checkout without the file must still run the fleet view, so
# the import is defensive and nothing below may require the module.
try:
    import fleet_cockpit_client
except Exception:
    fleet_cockpit_client = None

if fleet_cockpit_client is not None and getattr(
    fleet_cockpit_client, "CockpitError", None
) is not None:
    CockpitError = fleet_cockpit_client.CockpitError
else:
    class CockpitError(Exception):
        """Stand-in for ``fleet_cockpit_client.CockpitError``.

        Carries ``.status`` (HTTP-ish status, 0 when unknown) and ``.message``
        exactly like the real class, so ``except CockpitError`` and the fake
        clients in tests work whether or not the module is importable.
        """

        def __init__(self, status=0, message="", doc=None):
            super().__init__(message)
            self.status = status
            self.message = message
            self.doc = doc if isinstance(doc, dict) else None

        def payload(self, key, default=None):
            if not self.doc:
                return default
            return self.doc.get(key, default)


# Shown in the conversations screen when no cockpit url is configured.
COCKPIT_NOT_CONFIGURED = (
    'cockpit not configured: add "cockpit_url" to ~/.fleet-client/config.json'
)

__all__ = [
    "run_tui",
    "FleetTuiApp",
    "GraphCanvas",
    "ProjectRow",
    "Sidebar",
    "HelpPanel",
    "TaskChip",
    "ConversationRow",
    "ConversationsScreen",
    "NewConversationScreen",
    "ChatScreen",
    "LogScreen",
    "MapScreen",
    "NoteScreen",
    "NotesScreen",
    "ChatTextArea",
    "ConfirmCard",
    "CockpitError",
    "COCKPIT_NOT_CONFIGURED",
    "sanitize_id",
    "_is_disconnect_error",
]

# Per-status colors: green = ok, yellow = in progress, red = needs the
# operator, grey = finished/cancelled.
STATE_COLORS = {
    "running": "#4ade80",
    "ready": "#4ade80",
    "reviewing": "#facc15",
    "review_pending": "#facc15",
    "queued": "#facc15",
    "escalated": "#f87171",
    "rejected": "#f87171",
    "cancelled": "#64748b",
    "applied": "#64748b",
    "dropped": "#64748b",
    "done": "#64748b",
}
DEFAULT_COLOR = "#e2e8f0"

# Selection colours for the list rows.  The theme's ``$accent`` (``#ffa62b`` in
# ``textual-dark``) is far too light for a selected row: default text, ``dim``
# token counts and every status colour land at ~1.2:1-1.6:1 contrast on it.  A
# dark navy keeps the whole palette readable (>4.5:1) and still stands out from
# ``$surface``/``$boost``.
SELECTION_BG = "#1e3a5f"
SELECTION_BG_ACTIVE = "#264a78"  # hovered/focused selected row: lighter, still dark
SELECTION_TEXT = "#ffffff"
ROW_TEXT = "#e2e8f0"

# Status colours lifted for a *selected* ``TaskChip``: the muted slate used for
# finished tasks is ~2.4:1 on ``SELECTION_BG`` and the reds ~4.2:1, both too
# weak to read.  These clear 6:1 while keeping the colour's meaning.
SELECTED_STATE_COLORS = {
    "cancelled": "#e2e8f0",
    "applied": "#e2e8f0",
    "dropped": "#e2e8f0",
    "done": "#e2e8f0",
    "escalated": "#fca5a5",
    "rejected": "#fca5a5",
}

# Only a live task (writing/reviewing) draws an arrow between machine boxes.
LIVE_STATUSES = frozenset({"running", "reviewing"})

# Box/arrow glyphs.
_GLYPHS = {
    "tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│",
    "head_r": "▶", "head_l": "◀", "head_d": "▼", "head_u": "▲",
    "dot": "●", "arrow": "→",
}
_GLYPHS_ASCII = {
    "tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|",
    "head_r": ">", "head_l": "<", "head_d": "v", "head_u": "^",
    "dot": "o", "arrow": "->",
}

# The three visible filter tabs, in the order the ``f`` key cycles them; the
# default is the first one.  ``active`` -- the old internal name of
# ``running`` -- still reads as ``running`` (``fleet_tui_model.
# normalize_state_filter``), so an old caller or a remembered setting works.
FILTER_CYCLE = fleet_tui_model.STATE_TABS
# The active states behind the ``running`` tab and the per-project badge: one
# definition only (``fleet_tui_model.ACTIVE_STATES``), so a state can never be
# active in the tab and idle in the badge (or the reverse). A task the fleet
# stopped working on -- escalated, rejected, failed, applied, cancelled -- is
# not active: it is finished, and lives in the ``recent``/``all`` tabs.
ACTIVE_FILTER_STATES = fleet_tui_model.ACTIVE_STATES
RECENT_WINDOW_S = 24 * 3600.0

# The pinned (boss) conversation's marker in the conversation list: a star,
# or a plain asterisk when the terminal must stay ASCII.
PIN_MARK = "\u2605"
PIN_MARK_ASCII = "*"

# The sidebar's clickable "new project" line (the ``+`` key opens the same
# modal). The sidebar reserves room for it so it is not the row that clips.
NEW_PROJECT_LABEL = "+ new project"

# Width (columns) of the left project sidebar and of the right-hand details
# panel: bordered boxes, so the inner content widths are WIDTH - 2.
SIDEBAR_WIDTH = 16
DETAILS_WIDTH = 40

_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")

# Cells in one machine's rolling cpu sparkline on the map (and in the splash).
MAP_HISTORY_SIZE = 8


def sanitize_id(value):
    """Replace every char outside ``[A-Za-z0-9_-]`` with ``-``."""
    return _ID_UNSAFE.sub("-", str("" if value is None else value))


# Control characters that can smuggle terminal escape sequences into the
# operator's terminal (ESC and friends).  Rich/Textual only strip
# BEL/BS/VT/FF/CR, so a raw ESC from a reviewer reason, task text, or live
# log line would reach the terminal as an OSC 52 clipboard write, a window
# title change, or a screen clear.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _clean(text):
    """Return ``str(text)`` with every control char in the ranges above removed.

    ``None`` becomes ``""``.  Clean text is returned unchanged, so stripping
    is invisible for normal content.
    """
    if text is None:
        return ""
    return _CONTROL_CHARS.sub("", str(text))


def _positive_int(value):
    """``value`` as a positive ``int``, or ``None`` when it is not one.

    A token count, a context window or a session spend is either a real
    positive number or unknown: ``0``, a bool, a float NaN or a string of
    nonsense are all "unknown" here, never a figure.
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        return None
    return int(number)


def _non_negative_int(value):
    """``value`` as a non-negative ``int``, or ``None`` when it is not one.

    A session's context size really can be ``0``: a fresh session (a rollover,
    a switch of provider) starts holding nothing, and the strip must paint
    ``0%`` for it instead of ``?%`` -- an empty window is a figure, not an
    unknown one. So unlike :func:`_positive_int` this keeps ``0`` and rejects
    only what is not a figure at all: ``None``, a bool, a negative number, NaN
    and infinity.
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return None
    return int(number)


def _truncate(text, width, ascii_only=False):
    """Clip ``text`` to ``width`` cells, ending with an ellipsis when clipped."""
    text = str(text)
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = 0
    if width <= 0 or len(text) <= width:
        return text
    ellipsis = "..." if ascii_only else "…"
    return text[: max(0, width - len(ellipsis))] + ellipsis


_WORD_SEPARATORS = "-_./ "


def _truncate_word(text, width, ascii_only=False):
    """Clip ``text`` to ``width`` cells, cutting at a word boundary when possible.

    The ellipsis never lands inside a word: the visible part ends at the last
    separator that fits (``some-long-…``).  Only when even the first word is
    wider than the budget does the cut fall mid-word (unavoidable).
    """
    text = str(text)
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = 0
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    ellipsis = "..." if ascii_only else "…"
    if width <= len(ellipsis):
        return ellipsis[:width]
    head = text[: width - len(ellipsis)]
    cut = 0
    for index in range(len(head), 0, -1):
        if head[index - 1] in _WORD_SEPARATORS:
            cut = index
            break
    if cut:
        return head[:cut].rstrip() + ellipsis
    return head + ellipsis


def _bar_group(entry, ascii_only=False, cells=5):
    """The bar cells of one metric: ``■`` filled / ``□`` empty (``#``/``.`` in
    ascii mode), coloured by how full the bar is; grey empty cells when the
    runner reported no such metric.  ``cells`` sizes an empty bar (a reported
    metric carries its own width, see ``metrics_bars``)."""
    filled_ch = "#" if ascii_only else "■"
    empty_ch = "." if ascii_only else "□"
    try:
        cells = int(cells)
    except (TypeError, ValueError):
        cells = 5
    if cells <= 0:
        return []
    if entry is None:
        return [(empty_ch, "#64748b") for _ in range(cells)]
    frac = float(entry.get("frac") or 0.0)
    filled = int(entry.get("filled") or 0)
    count = int(entry.get("cells") or 5)
    if frac >= 1.0:
        color = "#f87171"
    elif frac >= 0.5:
        color = "#facc15"
    else:
        color = "#4ade80"
    cells = []
    for index in range(count):
        if index < filled:
            cells.append((filled_ch, color))
        else:
            cells.append((empty_ch, "#475569"))
    return cells


def _labelled_bar(entry, label, ascii_only=False):
    """``cpu ■■□□□`` -- the label, one space, then the bar cells."""
    cells = [(ch, None) for ch in label]
    cells.append((" ", None))
    cells.extend(_bar_group(entry, ascii_only))
    return cells


def _bar_cells(bars, ascii_only=False):
    """One labelled bars line of a machine box as ``(char, style)`` pairs.

    ``cpu ■■□□□  mem ■□□□□`` -- each bar carries its label, one space after
    the label, two spaces between the groups (21 cells, within the 22-column
    budget).  A runner that reports no metrics keeps the grey empty bar and
    its label.
    """
    bars = bars or {}
    cells = [(" ", None)]
    cells.extend(_labelled_bar(bars.get("load"), "cpu", ascii_only))
    cells.append((" ", None))
    cells.append((" ", None))
    cells.extend(_labelled_bar(bars.get("mem"), "mem", ascii_only))
    return cells


def _bar_lines(bars, inner_width=22, ascii_only=False):
    """The bars line(s) of a machine box, given the box's inner width.

    One line when the labelled ``cpu``/``mem`` line fits (``inner_width`` >=
    21 cells); otherwise ``cpu`` and ``mem`` go on two lines, each with its
    own label and bar.
    """
    bars = bars or {}
    single = _bar_cells(bars, ascii_only)
    try:
        inner_width = int(inner_width)
    except (TypeError, ValueError):
        inner_width = 22
    if inner_width >= _cells_width(single):
        return [single]
    return [
        [(" ", None)] + _labelled_bar(bars.get("load"), "cpu", ascii_only),
        [(" ", None)] + _labelled_bar(bars.get("mem"), "mem", ascii_only),
    ]


def _cells_width(cells):
    """Column width of a ``(char, style)`` cell list.

    A cell's char may be a multi-char word (the slot's state word), so the
    width is the sum of the char lengths, not the number of cells.
    """
    return sum(len(str(ch)) for ch, _style in (cells or []))


def _percent(entry):
    """``42%`` for one bar entry, ``-`` when the runner reported nothing."""
    if not entry:
        return "-"
    try:
        frac = float(entry.get("frac") or 0.0)
    except (TypeError, ValueError, AttributeError):
        return "-"
    if frac != frac:
        return "-"
    return "%d%%" % int(round(100.0 * max(0.0, min(1.0, frac))))


def _metric_pair(label, entry, ascii_only=False):
    """``cpu ██░░ 42%`` -- one short bar on the compact metrics panel."""
    cells = _bar_group(entry, ascii_only, cells=4)
    if not cells:
        return "%s -" % (label,)
    return "%s %s %s" % (
        label,
        "".join(str(ch) for ch, _style in cells),
        _percent(entry),
    )


def _machine_metrics_line(machine, ascii_only=False):
    """One compact metrics line for a machine: cpu, mem and disk short bars.

    ``vivobook  cpu ██░░ 42%  mem ███░ 61%  dsk ░░░░ -`` -- the disk metric is
    optional (no runner reports it yet), so its bar reads empty with a ``-``
    percentage instead of an invented number.
    """
    machine = machine or {}
    bars = fleet_tui_model.metrics_bars(machine, cells=4)
    name = _truncate(
        fleet_tui_model.readable_machine(machine.get("runner")) or "?", 12,
        ascii_only,
    )
    return "  ".join(
        [
            "%-12s" % (name,),
            _metric_pair("cpu", bars.get("load"), ascii_only),
            _metric_pair("mem", bars.get("mem"), ascii_only),
            _metric_pair("dsk", bars.get("disk"), ascii_only),
        ]
    )


# ----------------------------------------------------------------------
# Optional provider logos (textual-image + kitty / iTerm2 inline images)
# ----------------------------------------------------------------------

def _images_env_forced_off():
    """``FLEET_TUI_IMAGES=0`` forces the badge path (used by tests)."""
    return os.environ.get("FLEET_TUI_IMAGES", "").strip() == "0"


def _images_env_forced_on():
    """``FLEET_TUI_IMAGES=1`` asks for images even where detection cannot tell.

    A terminal the environment does not name -- tmux over ssh into a Mac, a
    wrapper that drops ``TERM_PROGRAM`` -- is exactly the case the variable is
    for: the human can say "this terminal draws images" when nothing else can.
    """
    return os.environ.get("FLEET_TUI_IMAGES", "").strip() == "1"


def _terminal_reports_graphics():
    """True when the terminal advertises kitty graphics or iTerm2 inline images.

    iTerm2 is asked by every name it answers with, because the most common way
    to run the dashboard is not a local shell: inside tmux or over ssh the
    ``TERM_PROGRAM`` variable iTerm2 sets locally is often gone, while
    ``LC_TERMINAL``, ``ITERM_SESSION_ID`` and ``ITERM_PROFILE`` survive (they
    are what the terminal itself exports into the session).  Kitty is the same
    idea from the other side: ``TERM=xterm-kitty`` locally, ``KITTY_WINDOW_ID``
    once a kitty window is really behind the session.
    """
    term = os.environ.get("TERM", "").lower()
    program = os.environ.get("TERM_PROGRAM", "").lower()
    lc_terminal = os.environ.get("LC_TERMINAL", "").lower()
    if "kitty" in term or os.environ.get("KITTY_WINDOW_ID"):
        return True
    if "iterm" in program or "iterm" in lc_terminal:
        return True
    if os.environ.get("ITERM_SESSION_ID") or os.environ.get("ITERM_PROFILE"):
        return True
    return False


def _terminal_graphics_protocol():
    """``"iterm"``, ``"kitty"`` or ``""``: what this terminal can draw."""
    term = os.environ.get("TERM", "").lower()
    if "kitty" in term or os.environ.get("KITTY_WINDOW_ID"):
        return "kitty"
    if _terminal_reports_graphics():
        return "iterm"
    return ""


def _pil_available():
    """True when Pillow is importable (the logo image itself needs it)."""
    try:
        import PIL.Image  # noqa: F401
    except Exception:
        return False
    return True


def _provider_pil_image(info, size=64):
    """A small brand-coloured logo (PIL image) for a provider, or None."""
    try:
        from PIL import Image as PILImage
        from PIL import ImageDraw as PILDraw
        from PIL import ImageFont as PILFont
    except Exception:
        return None
    try:
        image = PILImage.new("RGBA", (int(size), int(size)), (0, 0, 0, 0))
        draw = PILDraw.Draw(image)
        draw.rounded_rectangle(
            [0, 0, int(size) - 1, int(size) - 1],
            radius=max(2, int(size) // 5),
            fill=str(info.get("color") or "#94a3b8"),
        )
        glyph = str(info.get("badge") or "?")
        try:
            font = PILFont.load_default(size=max(8, int(size * 0.55)))
        except TypeError:
            font = PILFont.load_default()
        try:
            bbox = draw.textbbox((0, 0), glyph, font=font)
            width = bbox[2] - bbox[0]
            height = bbox[3] - bbox[1]
        except Exception:
            bbox = (0, 0, size // 2, size // 2)
            width = height = size // 2
        draw.text(
            ((int(size) - width) / 2 - bbox[0], (int(size) - height) / 2 - bbox[1]),
            glyph,
            fill="#0f172a",
            font=font,
        )
        return image
    except Exception:
        return None


def _logo_renderable(pil_image):
    """Wrap a PIL image for textual-image; ``None`` when the API differs."""
    if pil_image is None or textual_image is None:
        return None
    try:
        from textual_image.renderable import Image as _RenderableImage

        try:
            return _RenderableImage(pil_image)
        except TypeError:
            return _RenderableImage(image=pil_image)
    except Exception:
        pass
    try:
        return textual_image.renderable.Image(pil_image)
    except Exception:
        return None


#: The widget classes ``textual-image`` may ship, best first.  ``AutoImage``
#: renders through whatever protocol the terminal speaks (kitty's terminal
#: graphics protocol, sixel in iTerm2) and is what the package's own docs use;
#: ``Image`` is the older name of the auto widget, and the protocol-specific
#: classes are the fallback for a release that ships only those.
_LOGO_WIDGET_NAMES = ("AutoImage", "Image", "TGPImage", "SixelImage",
                      "HalfcellImage", "UnicodeImage")
#: iTerm2 draws sixel images (and has no terminal graphics protocol), so a
#: release without the auto widget is asked for the sixel one before kitty's.
_ITERM_WIDGET_NAMES = ("AutoImage", "Image", "SixelImage", "HalfcellImage",
                       "UnicodeImage", "TGPImage")


def _logo_widget_base():
    """The ``textual-image`` widget class to subclass here, or ``None``.

    Read off the real package (``textual_image.widget``): the auto class when
    it exists, else the one that speaks this terminal's protocol.
    """
    if textual_image is None:
        return None
    module = getattr(textual_image, "widget", None)
    if module is None:
        try:
            from textual_image import widget as module
        except Exception:
            return None
    names = _ITERM_WIDGET_NAMES if _terminal_graphics_protocol() == "iterm" \
        else _LOGO_WIDGET_NAMES
    for name in names:
        candidate = getattr(module, name, None)
        if isinstance(candidate, type):
            return candidate
    return None


def _logo_widget_class():
    """A textual-image ``Image`` widget subclass that forwards clicks, or None."""
    if textual_image is None:
        return None
    base = _logo_widget_base()
    if base is None:
        return None
    try:

        class ProviderLogo(base):
            def __init__(self, *args, runner=None, provider=None, **kwargs):
                self.logo_runner = runner
                self.logo_provider = provider
                super().__init__(*args, **kwargs)

            async def on_click(self, event) -> None:
                app = self.app
                select = getattr(app, "select_agent", None)
                if callable(select) and self.logo_runner:
                    await select(self.logo_runner, self.logo_provider)

        return ProviderLogo
    except Exception:
        return None


def _make_logo_widget(logo_cls, image, **kwargs):
    """A ``logo_cls`` widget for ``image`` (a PIL image), or raise.

    The real widget classes take the ``PIL.Image.Image`` itself, so that is
    always tried first; only a ``TypeError`` from that -- a release that wants a
    rendered object instead -- falls back to the ``textual_image.renderable``
    wrapper.  Any other failure reaches the caller, which keeps the badge.
    """
    try:
        return logo_cls(image, **kwargs)
    except TypeError:
        renderable = _logo_renderable(image)
        if renderable is None:
            raise
        return logo_cls(renderable, **kwargs)


#: The cells one provider logo covers.  Never zero: ``textual-image`` draws
#: nothing at all for a widget whose box is 0x0 cells, which is how a "working"
#: logo path ends up showing text only (the iTerm2 report).
LOGO_WIDTH = 2
LOGO_HEIGHT = 1


def _place_logo(widget, x, y, width=LOGO_WIDTH, height=LOGO_HEIGHT):
    """Place ``widget`` over cells ``(x, y)`` with an explicit cell size.

    Returns False when this Textual cannot offset a widget at all (the caller
    then keeps the coloured text badge instead of a logo it cannot position).
    The size is always set explicitly -- a logo left to layout collapses to
    nothing -- and the offset is what puts it exactly over the badge cell it
    replaces.

    Real Textual (``RenderStyles``) carries ``offset`` (a pair) plus
    ``position``/``overlay``; ``offset_x``/``offset_y`` never existed there, and
    checking for them was why every logo silently stayed a text badge.  The
    per-axis attributes are only the fallback for stub style objects.
    """
    styles = getattr(widget, "styles", None)
    if styles is None:
        return False
    try:
        if hasattr(styles, "offset"):
            styles.position = "absolute"
            if hasattr(styles, "overlay"):
                # Overlay on the screen layer: a logo is painted over text the
                # frame already drew, so no scrolling/clipping may push it away.
                styles.overlay = "screen"
            styles.width = max(1, int(width))
            styles.height = max(1, int(height))
            styles.offset = (int(x), int(y))
            return True
        if not (hasattr(styles, "offset_x") and hasattr(styles, "offset_y")):
            return False
        styles.position = "absolute"
        styles.width = max(1, int(width))
        styles.height = max(1, int(height))
        styles.offset_x = int(x)
        styles.offset_y = int(y)
    except Exception:
        return False
    return True


def _images_supported(ascii_only=False):
    """True when real provider logos can be drawn here (badges otherwise).

    A graphics terminal and an importable ``textual_image`` are not enough:
    the path must be usable end to end (a logo *widget* class and Pillow for
    the image), otherwise the coloured text tag stays -- a bare badge glyph
    must never be exposed by a probe that only guesses.  ``--ascii`` is a
    promise about the output, so it keeps the text badges too.
    """
    if ascii_only:
        return False
    if _images_env_forced_off():
        return False
    if textual_image is None:
        return False
    if not (_terminal_reports_graphics() or _images_env_forced_on()):
        return False
    if _logo_widget_class() is None:
        return False
    if not _pil_available():
        return False
    return True


def _stdio_is_a_tty():
    """True when both stdin and stdout are the human's terminal."""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def _import_textual_image_widget():
    """Import ``textual_image.widget``; the import itself is the terminal probe."""
    from textual_image import widget

    return widget


def _prime_textual_image(ascii_only=False):
    """Import ``textual_image.widget`` before Textual claims the terminal.

    ``textual-image`` asks the terminal which graphics protocol it speaks while
    its widget module is imported (a cursor-position query on stdin/stdout).
    Imported from inside the running app -- which is what the first logo sync
    would otherwise do -- the answer can no longer arrive, the package falls
    back to a text protocol and every logo renders as text.  Priming it here
    makes the probe run on a terminal that still answers.

    Never raises, and never touches a terminal that is not the human's: a
    non-tty stdin/stdout (a pipe, CI, a unit test), ``--ascii``,
    ``FLEET_TUI_IMAGES=0`` and a terminal that reports no graphics protocol all
    leave the module unimported.  Returns True when the module was primed.
    """
    if ascii_only or textual_image is None:
        return False
    if _images_env_forced_off():
        return False
    if not (_terminal_reports_graphics() or _images_env_forced_on()):
        return False
    if not _stdio_is_a_tty():
        return False
    try:
        _import_textual_image_widget()
    except Exception:
        return False
    return True


def _logo_image(provider):
    """The logo image of one provider, or ``None`` when it cannot render.

    A ``textual_image.widget`` class takes the ``PIL.Image.Image`` itself; the
    ``textual_image.renderable.Image`` wrapper (``_logo_renderable``) is what a
    plain ``Static`` would display, and handing it to the image widget raises on
    the real package -- which the badge fallback then swallowed, so no logo was
    ever mounted on iTerm2 or kitty.
    """
    try:
        info = fleet_tui_model.provider_info(provider)
        return _provider_pil_image(info)
    except Exception:
        return None


def _fmt_duration(seconds):
    if seconds is None:
        return "-"
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if seconds < 60.0:
        return "%.0fs" % seconds
    minutes = int(seconds // 60)
    return "%dm%02ds" % (minutes, int(seconds % 60))


def _fmt_ago(seconds):
    """Relative age of a state: "just now", "5s ago", "4m ago", "2h ago", "3d ago".

    Never wider than 8 cells, so the fixed 8-cell age column never wraps.
    """
    if seconds is None:
        return "just now"
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "just now"
    if seconds < 10.0:
        return "just now"
    if seconds < 60.0:
        return "%ds ago" % int(seconds)
    if seconds < 3600.0:
        return "%dm ago" % int(seconds // 60)
    if seconds < 86400.0:
        return "%dh ago" % int(seconds // 3600)
    days = int(seconds // 86400)
    text = "%dd ago" % days
    if len(text) > 8:
        text = "%dy ago" % (days // 365)
    if len(text) > 8:
        text = text[:8]
    return text


def _fmt_running(seconds):
    """Live attempt duration in DETAILS: "30s", "4m" (whole minutes)."""
    if seconds is None:
        return "-"
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if seconds < 60.0:
        return "%ds" % int(seconds)
    return "%dm" % int(seconds // 60)


def _fmt_updated_age(seconds):
    """The short age form used by the top line: "12s ago", "4m ago", "1h ago".

    Never wider than 8 cells, so the age never pushes the summary off screen.
    """
    if seconds is None:
        return "-"
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if seconds < 60.0:
        return "%ds ago" % int(seconds)
    if seconds < 3600.0:
        return "%dm ago" % int(seconds // 60)
    if seconds < 86400.0:
        return "%dh ago" % int(seconds // 3600)
    days = int(seconds // 86400)
    text = "%dd ago" % days
    if len(text) > 8:
        text = "%dy ago" % (days // 365)
    if len(text) > 8:
        text = text[:8]
    return text


def _kv(label, value):
    """One label/value line for the details panel (fixed left label column).

    The value is flattened to a single line: a field is one line by design, so
    a spec or verdict carrying newlines must never turn into prose in the panel.
    """
    flat = " ".join(str(value).split())
    return "%-11s%s" % (str(label), flat)


def _token_count(value):
    """A token count as a non-negative ``int``, or ``None`` when it is not one.

    A sum over payloads must never turn a missing, non-finite or negative
    count into a real number (``nan`` would poison the whole total).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return None
    return int(number)


def _fmt_tokens(value):
    """A token count for a row/info line: ``0 tok``, ``850 tok``, ``28.4k tok``.

    ``-`` when the count is unknown (never reported), so "no data" never
    reads as a real zero.
    """
    if value is None or isinstance(value, bool):
        return "-"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "-"
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        return "-"
    if value < 1000.0:
        scale, suffix = 1.0, ""
    elif value < 1000000.0:
        scale, suffix = 1000.0, "k"
    else:
        scale, suffix = 1000000.0, "M"
    text = "%.1f" % (value / scale)
    if text.endswith(".0"):
        text = text[:-2]
    return "%s%s tok" % (text, suffix)


def _clip(value, limit, ascii_only=False):
    """``value`` cut to at most ``limit`` cells, ending in an ellipsis.

    Unlike ``_truncate`` the result is exactly ``min(len(value), limit)``
    cells wide, so a caller can shrink a line one cell at a time.
    """
    value = str("" if value is None else value)
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = 0
    if len(value) <= limit:
        return value
    mark = "..." if ascii_only else "…"
    if limit <= len(mark):
        return value[:limit]
    return value[: limit - len(mark)] + mark


def _clip_path(value, limit, ascii_only=False):
    """Clip a path from the left, so its tail (the repo name) survives."""
    value = str(value or "")
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = 0
    if len(value) <= limit:
        return value
    mark = "..." if ascii_only else "…"
    if limit <= len(mark):
        return value[-limit:] if limit else ""
    return mark + value[-(limit - len(mark)):]


def _info_line(parts, width, ascii_only=False, keep=()):
    """One line carrying every ``(label, value)`` part of the task info.

    The parts are joined with ``·``; when the line is wider than ``width``
    the values are clipped one cell at a time -- never dropped -- so every
    field stays on the single line and the line never overflows the panel.
    Fields listed in ``keep`` (the tokens and the work folder) shrink last:
    the machine names the details panel also shows on their own lines are
    the cheap ones to lose.  A path-shaped value is clipped from the left, so
    the repo name survives.  An empty label still shows its value.
    """
    pairs = [
        (str(label or ""), str(value if value not in (None, "") else "-"))
        for label, value in (parts or [])
    ]
    if not pairs:
        return ""
    glue = " | " if ascii_only else " · "
    labels = ["%s " % label if label else "" for label, _value in pairs]
    values = [value for _label, value in pairs]
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = 0
    budget = width - sum(len(label) for label in labels) - len(glue) * (len(pairs) - 1)
    # A path is always clipped from the left (its tail is the repo name),
    # decided once so the clipping stays left-headed as the value shrinks.
    paths = [
        value.startswith(("/", "~")) and len(value) > 1 for value in values
    ]
    floors = [6 if index in keep else 4 for index in range(len(values))]
    while sum(len(value) for value in values) > budget:
        shrinkable = [
            index for index in range(len(values)) if len(values[index]) > floors[index]
        ]
        if not shrinkable:
            break
        index = min(
            shrinkable, key=lambda candidate: (
                candidate in keep,
                -len(values[candidate]),
            )
        )
        limit = len(values[index]) - 1
        if paths[index]:
            values[index] = _clip_path(values[index], limit, ascii_only)
        else:
            values[index] = _clip(values[index], limit, ascii_only)
    line = _clean(glue.join(
        label + value for label, value in zip(labels, values)
    ))
    # Below the sum of the per-field floors the line cannot hold every field;
    # clip it so a very narrow panel never gets a line that overflows.
    return _clip(line, width, ascii_only)


def _short_home(path):
    """``~/Documents/x`` for a path under the home directory, else itself."""
    path = str(path or "")
    if not path:
        return "-"
    home = os.path.expanduser("~")
    if home and home not in ("/", "~"):
        if path == home:
            return "~"
        if path.startswith(home + os.sep):
            return "~" + path[len(home):]
    return path


def _actor(runner, provider=None, model=None):
    """``vivobook/vibe`` (plus ``/model``) for one attempt's machine."""
    runner = fleet_tui_model.readable_machine(runner)
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    if not runner and not provider and not model:
        return "-"
    text = runner or "?"
    if provider:
        text = "%s/%s" % (text, provider)
    if model:
        # The model an attempt ran is a field of its own: it survives an
        # attempt the queue recorded without a runner or a provider.
        text = "%s/%s" % (text, model)
    return text


def _task_info_line(summary, work_folder="-", width=0, ascii_only=False):
    """The task's one compact info line: its fields, clipped to ``width``.

    ``panel-wrap · writer worker1/vibe/mistral-large-4-0 · review … · 14.2k tok
    · ~/…/fleet-run`` -- the short task name the boss gave the task leads, the
    writer and reviewer name the readable machine, the provider and the model
    the attempt recorded, the token count is the total across the task's
    attempts and the folder is the project's checkout path.  Every field stays
    on the line; one the queue never recorded reads ``-`` (or, for the short
    name, is absent: the queue has no name for that task).
    """
    summary = summary or {}
    try:
        width = max(0, int(width))
    except (TypeError, ValueError):
        width = 0
    parts = [
        (
            "writer",
            _actor(
                summary.get("worker_runner"),
                summary.get("worker_provider"),
                summary.get("worker_model"),
            ),
        ),
        (
            "review",
            _actor(
                summary.get("reviewer_runner"),
                summary.get("reviewer_provider"),
                summary.get("reviewer_model"),
            ),
        ),
        ("", _fmt_tokens(summary.get("tokens"))),
        ("", work_folder),
    ]
    short_name = fleet_tui_model.agent_short_name(summary)
    if short_name:
        # The short name the boss gave the task leads the line: it is the name
        # the human queued the work under, and a task without one simply does
        # not spend the cells.
        parts.insert(0, ("", short_name))
    wide = _info_line(parts, 1 << 16, ascii_only)
    if len(wide) <= width:
        return wide
    # The panel is narrow: the labels would eat the values, so they go first
    # and the fixed order (short name, writer, reviewer, tokens, folder)
    # speaks for itself.  The tokens and the folder shrink last.
    return _info_line(
        [("", value) for _label, value in parts], width, ascii_only,
        keep=(len(parts) - 2, len(parts) - 1),
    )


def _metric_number(machine, raw, key):
    """A runner metric as float, or None (machine first, raw runner second)."""
    value = (machine or {}).get(key)
    if value is None:
        value = (raw or {}).get(key)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _load_value(machine, raw):
    """``0.42/4 (11%)`` -- load1/cpu_count with its percentage when known."""
    load1 = _metric_number(machine, raw, "load1")
    cpu_count = _metric_number(machine, raw, "cpu_count")
    left = "%.2f" % load1 if load1 is not None else "?"
    right = "%d" % int(cpu_count) if cpu_count else "?"
    value = "%s/%s" % (left, right)
    if load1 is not None and cpu_count:
        value += " (%d%%)" % int(round(100.0 * load1 / cpu_count))
    return value


def _mem_value(machine, raw):
    """``1.2/5.7 GB (21%)`` -- used/total memory in GB with its percentage."""
    total = _metric_number(machine, raw, "mem_total_mb")
    available = _metric_number(machine, raw, "mem_available_mb")
    if total is None:
        return "?"
    used = total - available if available is not None else None
    left = "%.1f" % (used / 1024.0) if used is not None else "?"
    value = "%s/%.1f GB" % (left, total / 1024.0)
    if used is not None and total:
        value += " (%d%%)" % int(round(100.0 * used / total))
    return value


def _live_attempt_s(summary):
    """Duration (s) of the status-relevant attempt while it is still live.

    ``None`` when no attempt of that kind is running (not started, or
    already ended).
    """
    summary = summary or {}
    status = str(summary.get("status") or "?")
    kind = "review" if status == "reviewing" else "worker"
    attempts = [
        attempt for attempt in summary.get("attempts") or []
        if (attempt or {}).get("kind") == kind
    ]
    if not attempts:
        return None
    latest = max(attempts, key=lambda attempt: float((attempt or {}).get("started") or 0.0))
    if latest.get("started") and not latest.get("ended"):
        key = "review_duration_s" if kind == "review" else "worker_duration_s"
        return summary.get(key)
    return None


def _agent_runner(agent):
    """The runner part of a model agent string (``runner:provider``), or None."""
    text = str(agent or "")
    if ":" in text:
        head = text.split(":", 1)[0].strip()
        if head:
            return head
    return None


def _agent_provider(agent):
    """The provider part of a slot id (``runner:provider[:label]``), or None."""
    text = str(agent or "")
    parts = text.split(":")
    if len(parts) >= 2 and parts[1].strip():
        return parts[1].strip()
    return None


def _task_activity_ts(task):
    """Newest attempt timestamp of a task (started/ended), or None."""
    best = None
    for attempt in (task or {}).get("attempts") or []:
        for key in ("started", "ended"):
            value = (attempt or {}).get(key)
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if value and (best is None or value > best):
                best = value
    return best


def _newest_first(task):
    """Sort key: latest activity first; a task nobody started counts from its
    creation, one without any time goes last."""
    stamp = _task_activity_ts(task)
    if stamp is None:
        try:
            stamp = float((task or {}).get("created"))
        except (TypeError, ValueError):
            stamp = 0.0
    return -stamp


def _slot_keys(machines):
    """The unique slot id of every provider row in a machines payload.

    Mirrors what ``_box_shape`` names its rows: the slot's own ``agent_id``,
    falling back to ``runner:provider`` -- which is exactly the id a lone
    attempt carries -- so a caller can compare the rows a view draws with
    the rows that already have a logo mounted.
    """
    keys = []
    for machine in machines or []:
        machine = machine or {}
        runner = str(machine.get("runner") or "?")
        for slot in machine.get("slots") or []:
            slot = slot or {}
            provider = str(slot.get("provider") or "?")
            keys.append(str(slot.get("agent_id") or "%s:%s" % (runner, provider)))
    return keys


def _visible_tasks(tasks, project, state_filter, now, groups=None):
    """Tasks shown under one project tab and one state filter.

    ``running`` (the old name ``active`` still reads as it) = queued/running/
    reviewing/review_pending -- never escalated, rejected, failed or applied;
    ``recent`` = activity within the last 24 h, ``status:<name>`` = one exact
    status, ``all`` = everything. ``running`` keeps the queue's order, every
    other filter lists the newest activity first.
    ``project`` is a sidebar tab label: the reserved ``all`` tab shows every
    project, while a real project named ``all`` carries the disambiguated
    label from ``fleet_tui_model.project_label``. ``groups``
    (``fleet_tui_model.project_groups``) folds a multi-repo project's
    repositories into its one sidebar line, so that tab keeps their tasks.
    """
    name = fleet_tui_model.project_filter(project)
    state_filter = fleet_tui_model.normalize_state_filter(state_filter)
    exact = fleet_tui_model.exact_status_filter(state_filter)
    visible = []
    for task in tasks or []:
        task = task or {}
        if (name is not None
                and fleet_tui_model.group_project(task.get("project"), groups) != name):
            continue
        status = task.get("status")
        if exact is not None:
            if status != exact:
                continue
        elif state_filter == "running":
            if status not in ACTIVE_FILTER_STATES:
                continue
        elif state_filter == "recent":
            activity = _task_activity_ts(task)
            if activity is None or (now - activity) > RECENT_WINDOW_S:
                continue
        elif state_filter != "all":
            # any other value filters by exact status (model semantics)
            if status != state_filter:
                continue
        visible.append(task)
    if state_filter != "running":
        visible.sort(key=_newest_first)
    return visible


async def _remove_widget(widget) -> None:
    """Awaitably remove one widget (works for coroutine or AwaitRemove)."""
    result = widget.remove()
    if result is not None:
        await result


class NoSelectStatic(Static):
    """A ``Static`` that is a label, not text to select.

    Textual 8.2.8 starts a text selection on mouse-down over any widget whose
    ``allow_select`` is true and then, inside ``Screen._forward_event``, walks
    the selection into a widget whose region it cannot resolve: the click on a
    notice or label ends in ``AttributeError: 'NoneType' object has no
    attribute 'region'`` and the app dies.  Every ``Static`` here is a banner,
    a status line, a hint or a clickable row -- none of it is text the boss
    selects (messages carry their own ``copy`` button) -- so the selection path
    is turned off and a click stays a plain click.
    """

    ALLOW_SELECT = False


class ProjectRow(NoSelectStatic):
    """One project line in the left sidebar: the name plus an active-task badge.

    Rows are stable: a refresh updates them in place (never remounts), so a
    click is never lost mid-refresh.
    """

    can_focus = True

    BINDINGS = [Binding("enter", "select", "Select", show=False)]

    def __init__(self, name, count=0, active=False, width=12, ascii_only=False, **kwargs):
        self.project_name = str(name)
        self.ascii_only = bool(ascii_only)
        super().__init__(Text(""), **kwargs)
        self.add_class("project-row")
        self.update_row(count, active, width)

    def update_row(self, count, active, width=12) -> None:
        """Re-render this sidebar line in place from a fresh badge count."""
        try:
            count = int(count or 0)
        except (TypeError, ValueError):
            count = 0
        inner = max(4, int(width))
        name_w = max(3, inner - 3)
        name = _truncate_word(_clean(self.project_name), name_w, self.ascii_only)
        line = _truncate("%-*s %2d" % (name_w, name, count), inner, self.ascii_only)
        text = Text(line)
        if count > 0:
            text.stylize("bold #facc15", max(0, len(text) - 2), len(text))
        if active:
            text.stylize("bold", 0, len(text))
        # The exact Text this row painted, kept so a caller can inspect the
        # cells (the badge colour included) instead of the widget's visual.
        self._row_text = text
        try:
            self.update(text)
        except Exception:
            # Not mounted yet (constructor): keep the text under our own name.
            self._pending_text = text
        try:
            self.set_class(bool(active), "active")
        except Exception:
            # Not mounted yet: the class is set again on the first sync.
            pass

    async def on_click(self, event: events.Click) -> None:
        await self.app.set_project(self.project_name)

    async def action_select(self) -> None:
        await self.app.set_project(self.project_name)


class NewProjectRow(NoSelectStatic):
    """The clickable ``+ new project`` line at the bottom of the sidebar.

    A click opens the same modal the ``+`` key opens. It is not focusable:
    the sidebar's cursor stays on the project rows, and ``+`` is the keyboard
    route to the same screen.
    """

    can_focus = False

    def __init__(self, ascii_only=False, width=12, **kwargs):
        self.ascii_only = bool(ascii_only)
        super().__init__(Text(""), **kwargs)
        self.add_class("new-project-row")
        self.update_row(width)

    def update_row(self, width=12) -> None:
        """Re-render the line, clipped to the sidebar's inner width."""
        text = Text(_truncate(NEW_PROJECT_LABEL, max(4, int(width)), self.ascii_only))
        text.stylize("bold #22d3ee")
        try:
            self.update(text)
        except Exception:
            self._pending_text = text

    async def on_click(self, event: events.Click) -> None:
        self.app.action_new_project()


class FilterTab(NoSelectStatic):
    """One visible filter tab in the task pane: running, recent or all.

    A click switches the filter at once: the app re-derives the visible rows
    from the raw data already in memory (no client call), so the repaint stays
    instant. The active tab is bracketed and carries the ``active`` class, so
    the selection reads even in a terminal without colour.
    """

    can_focus = False

    def __init__(self, name, **kwargs):
        self.filter_name = str(name)
        super().__init__(Text(""), **kwargs)
        self.add_class("filter-tab")
        self.update_tab(False)

    def update_tab(self, active) -> None:
        """Paint the tab: bracketed and bold while it is the active filter."""
        label = "[%s]" % self.filter_name if active else " %s " % self.filter_name
        text = Text(label)
        if active:
            text.stylize("bold")
        try:
            self.update(text)
        except Exception:
            self._pending_text = text
        try:
            self.set_class(bool(active), "active")
        except Exception:
            pass

    async def on_click(self, event: events.Click) -> None:
        await self.app.set_state_filter(self.filter_name)


class Sidebar(VerticalScroll):
    """The scrollable project sidebar.

    Home/End/PgUp/PgDn scroll it (the mouse wheel works natively on a
    VerticalScroll); clicking a row selects that project.
    """

    can_focus = True

    BINDINGS = [
        Binding("home", "sb_home", show=False),
        Binding("end", "sb_end", show=False),
        Binding("pageup", "sb_page_up", show=False),
        Binding("pagedown", "sb_page_down", show=False),
    ]

    def action_sb_home(self) -> None:
        self.scroll_home(animate=False)

    def action_sb_end(self) -> None:
        self.scroll_end(animate=False)

    def action_sb_page_up(self) -> None:
        self.scroll_page_up(animate=False)

    def action_sb_page_down(self) -> None:
        self.scroll_page_down(animate=False)


class HelpPanel(Vertical):
    """The ``?`` help overlay: keys, dot/colour legend, image fallback note.

    Mounted into ``#root`` (absolutely positioned, so the layout below it is
    untouched); ``?`` or Esc removes it again, and the task list keeps its
    filter state across the toggle.
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="help-box"):
            yield NoSelectStatic(Text(""), id="help-content")


class TaskChip(NoSelectStatic):
    """One task row in the bottom list: a single line, never wrapped.

    Row layout: ``● 1 task-id  writing  worker1  5m ago`` -- state dot, the
    task's 1-based number (the same number the arrow badge carries), the id
    (truncated at a whole word with ``…``), the state word, the current
    actor (writer, or reviewer while reviewing; ``-`` keeps the column
    aligned when there is none) and the right-aligned age.

    Row widgets are stable: a refresh updates them in place instead of
    remounting them, so a click is never lost mid-refresh.
    """

    can_focus = True

    BINDINGS = [Binding("enter", "select", "Select", show=False)]

    def __init__(self, summary, width=80, ascii_only=False, **kwargs):
        self.summary = dict(summary or {})
        self.task_id = self.summary.get("id")
        self.ascii_only = bool(ascii_only)
        super().__init__(Text(""), **kwargs)
        self.add_class("selectable")
        self.update_summary(self.summary, width, 1, 12, 10, 12)

    def update_summary(self, summary, width, num_w=1, id_w=12, state_w=10, route_w=12) -> None:
        """Re-render this row in place from a fresh summary."""
        self.summary = dict(summary or {})
        if self.task_id is None:
            self.task_id = self.summary.get("id")
        status = str(self.summary.get("status") or "?")
        self._render_args = (width, num_w, id_w, state_w, route_w)
        text = Text(
            self._render_line(width, num_w, id_w, state_w, route_w),
            style=self._text_color(status),
        )
        # The exact Text this row painted, kept so a caller can inspect the
        # cells (colour included) instead of re-parsing the widget's visual.
        self._row_text = text
        try:
            self.update(text)
        except Exception:
            # Not mounted yet (constructor): just store the text under our
            # own name (``renderable`` is a Textual Static member, not ours).
            self._pending_text = text

    def _is_selected(self) -> bool:
        try:
            return "selected" in self.classes
        except Exception:
            return False

    def _text_color(self, status):
        """The row colour for a status, lifted when this row is selected.

        On the dark selection background the muted slate of the finished
        statuses and the darker reds fall below the readable range, so a
        selected chip uses ``SELECTED_STATE_COLORS`` instead.
        """
        if self._is_selected():
            return SELECTED_STATE_COLORS.get(status, STATE_COLORS.get(status, DEFAULT_COLOR))
        return STATE_COLORS.get(status, DEFAULT_COLOR)

    def set_class(self, add, *class_names, **kwargs):
        """Re-render the row when the ``selected`` class flips.

        The text colour depends on the selection state, so a class change has
        to repaint the text, not just the background.
        """
        selected_before = self._is_selected()
        result = super().set_class(add, *class_names, **kwargs)
        if selected_before != self._is_selected():
            self._rerender()
        return result

    def _rerender(self) -> None:
        """Repaint from the summary and width the last render used."""
        args = getattr(self, "_render_args", None)
        if args is not None:
            self.update_summary(self.summary, *args)

    def _render_line(self, width, num_w, id_w, state_w, route_w):
        """One fixed-column line: dot number id state actor age (right-aligned)."""
        s = self.summary
        status = str(s.get("status") or "?")
        dot = fleet_tui_model.state_dot(status, self.ascii_only)
        # A cancelled task whose patch was applied (the applied ledger) reads
        # "done", not "cancelled".
        applied_ids = {str(s.get("id"))} if s.get("applied") else None
        word = fleet_tui_model.state_word(status, s.get("id"), applied_ids)
        number = s.get("number")
        num = _clean(str(number)) if number is not None else ""
        label = fleet_tui_model.task_display_name(s)
        tid = _truncate_word(_clean(label), id_w, self.ascii_only)
        if status == "reviewing":
            actor = s.get("reviewer_runner") or "-"
        elif status == "queued" and s.get("waiting_reason"):
            actor = s.get("waiting_reason")
        elif status == "queued" and s.get("require_machine"):
            actor = s.get("require_machine")
        else:
            actor = s.get("worker_runner") or "-"
        actor = _truncate_word(_clean(str(actor)), route_w, self.ascii_only)
        age = _fmt_ago(s.get("age_s"))
        line = "%s %*s %-*s %-*s %-*s %*s" % (
            dot, max(1, num_w), num, id_w, tid, state_w, word, route_w, actor, 8, age,
        )
        return _truncate(_clean(line), width, self.ascii_only)

    async def on_click(self, event: events.Click) -> None:
        await self.app.select_task(self.task_id, self.id)

    async def action_select(self) -> None:
        await self.app.select_task(self.task_id, self.id)


class FooterBar(NoSelectStatic):
    """The bottom key-help line.

    Its content depends on the screen width (it is truncated to it), so it
    re-renders itself whenever its own width changes -- the same resize hook
    the graph canvas uses.
    """

    def on_resize(self, event) -> None:
        try:
            app = self.app
        except Exception:
            return
        render = getattr(app, "_render_footer", None)
        if callable(render):
            try:
                render()
            except Exception:
                pass


class GraphCanvas(NoSelectStatic):
    """The graph area: machine boxes plus task arrows, drawn as text.

    This one widget owns the whole graph geometry.  It is never remounted on
    refresh (only re-rendered in place), and its ``on_click`` hit-tests the
    real click position against the geometry it just drew, so clicking a
    machine box (border/title/empty area), an arrow line or an agent line all
    work by construction.
    """

    can_focus = True

    def __init__(self, **kwargs):
        super().__init__(Text(""), **kwargs)
        self._machines = []
        self._arrows = []
        self._ascii = False
        self._frame = 0
        # NOTE: our own name -- ``self._size`` is Textual's Widget attribute
        # (a ``Size``) and must never hold a plain tuple.
        self._canvas_size = (80, 24)
        self._boxes = {}
        self._arrow_layouts = []
        self._hit_arrows = {}
        self._selection = None
        # Centred empty-state lines ("nothing running" + optional filter hint),
        # drawn when the visible task list is empty.
        self._empty_lines = []
        # Whether provider slots draw the coloured text tag (default) or the
        # single-cell badge glyph (logos mode: the rendered logo replaces it).
        self._provider_tags = True
        # The cpu/mem bars under each box are hidden until ``m`` shows them.
        self._show_metrics = False
        # Paint scheduling: setters mark the canvas dirty (and paint
        # immediately unless told otherwise); ``tick`` only repaints when
        # something can actually move or an input changed.
        self._dirty = True

    # ------------------------------------------------------------------
    # Data in, drawing out (always in place)
    # ------------------------------------------------------------------

    def set_data(self, machines, arrows, ascii_only=False, provider_tags=None, paint=True) -> None:
        self._machines = list(machines or [])
        self._arrows = list(arrows or [])
        self._ascii = bool(ascii_only)
        if provider_tags is not None:
            self._provider_tags = bool(provider_tags)
        self._dirty = True
        if paint:
            self._draw()

    def set_provider_tags(self, enabled, paint=True) -> None:
        """Switch provider slot lines between the text tag and the badge glyph."""
        enabled = bool(enabled)
        if enabled != self._provider_tags:
            self._provider_tags = enabled
            self._dirty = True
            if paint:
                self._draw()

    def set_show_metrics(self, enabled, paint=True) -> None:
        """Show/hide the cpu/mem bars under each machine box (``m``)."""
        enabled = bool(enabled)
        if enabled != self._show_metrics:
            self._show_metrics = enabled
            self._dirty = True
            if paint:
                self._draw()

    def set_empty(self, lines, paint=True) -> None:
        """Set the empty-state lines (``[]``/None clears them)."""
        self._empty_lines = [str(line) for line in (lines or []) if str(line)]
        self._dirty = True
        if paint:
            self._draw()

    def set_selection(self, selection, paint=True) -> None:
        if selection == self._selection and not self._dirty:
            # Unchanged selection on a clean canvas: nothing to paint.
            return
        self._selection = selection
        self._dirty = True
        if paint:
            self._draw()

    def paint(self) -> None:
        """Draw once now (used to collapse several setters into one paint)."""
        self._draw()

    def tick(self) -> None:
        """Advance the traveling-dot animation and redraw in place.

        Early-returns without painting when nothing can move: no drawn
        running/reviewing arrow and no changed input since the last paint.
        """
        if not self._dirty and not self._has_live_arrows():
            return
        self._frame += 1
        self._draw()

    def _has_live_arrows(self):
        """True when a drawn arrow can animate (running/reviewing)."""
        return any(
            str(layout.get("status")) in LIVE_STATUSES
            for layout in self._arrow_layouts
        )

    def glyphs(self):
        return _GLYPHS_ASCII if self._ascii else _GLYPHS

    def canvas_size(self):
        """The (width, height) in cells the graph was last drawn with."""
        return self._canvas_size

    def on_resize(self, event) -> None:
        self._draw()

    def _measure(self):
        w, h = self._canvas_size
        try:
            region = self.content_region
            if region.width > 0 and region.height > 0:
                w, h = int(region.width), int(region.height)
        except Exception:
            pass
        self._canvas_size = (w, h)
        return w, h

    def _draw(self) -> None:
        w, h = self._measure()
        if w <= 0 or h <= 0:
            return
        boxes = self._layout_boxes(w)
        self._boxes = boxes
        cells = [[(" ", None) for _ in range(w)] for _ in range(h)]
        self._draw_arrows(cells, boxes, w, h)
        self._draw_boxes(cells, boxes)
        self._draw_dots(cells, boxes)
        self._draw_empty(cells)
        self.update(self._to_text(cells, w, h))
        self._dirty = False

    def _draw_empty(self, cells) -> None:
        """The empty-state lines, drawn where they cannot overlap anything.

        With machine boxes on the canvas the text goes into the free band
        below the boxes (centred in that band); with no boxes at all it keeps
        the whole-canvas centred position.  A line never paints over a box
        or an arrow cell.
        """
        lines = self._empty_lines
        if not lines:
            return
        h = len(cells)
        w = len(cells[0]) if h else 0
        if w <= 0 or h <= 0:
            return
        rects = [box["rect"] for box in self._boxes.values()]
        arrow_cells = set()
        for layout in self._arrow_layouts:
            for cell in layout.get("path") or []:
                arrow_cells.add((cell[0], cell[1]))
            for cell in layout.get("label_cells") or []:
                arrow_cells.add((cell[0], cell[1]))

        def inside_box(x, y):
            for (bx, by, bw, bh) in rects:
                if bx <= x < bx + bw and by <= y < by + bh:
                    return True
            return False

        span = len(lines)
        if rects:
            band_top = max(by + _bh for (_x, by, _bw, _bh) in rects)
        else:
            band_top = 0
        band_bottom = h
        # Candidate top rows: centred in the band first, then every row of
        # the band, so a free spot is found whenever one exists.
        candidates = []
        if band_bottom - band_top >= span:
            candidates.append(band_top + (band_bottom - band_top - span) // 2)
        for y0 in range(band_top, band_bottom - span + 1):
            if y0 not in candidates:
                candidates.append(y0)

        def placed_at(y0):
            placed = []
            for index, line in enumerate(lines):
                y = y0 + index
                if not (0 <= y < h):
                    return None
                x = max(0, (w - len(line)) // 2)
                placed.append((index, x, y, line))
            return placed

        def collides(placed):
            for (_index, x, y, line) in placed:
                for i in range(len(line)):
                    xx, yy = x + i, y
                    if (xx, yy) in arrow_cells or inside_box(xx, yy):
                        return True
            return False

        chosen = None
        for candidate in candidates:
            placed = placed_at(candidate)
            if placed is not None and not collides(placed):
                chosen = placed
                break
        if chosen is None:
            y0 = band_top + max(0, (band_bottom - band_top - span) // 2)
            chosen = placed_at(y0) or []
        for (index, x, y, line) in chosen:
            style = "bold #94a3b8" if index == 0 else "#64748b"
            for i, ch in enumerate(line):
                xx, yy = x + i, y
                if 0 <= xx < w and 0 <= yy < h:
                    if (xx, yy) in arrow_cells or inside_box(xx, yy):
                        # Never overlap a box or an arrow.
                        continue
                    cells[yy][xx] = (ch, style)

    def _put(self, cells, x, y, text, style) -> None:
        h = len(cells)
        w = len(cells[0]) if h else 0
        for i, ch in enumerate(str(text)):
            xx = x + i
            if 0 <= xx < w and 0 <= y < h:
                cells[y][xx] = (ch, style)

    def _to_text(self, cells, w, h):
        plain = []
        spans = []
        pos = 0
        for y in range(h):
            style = None
            run_start = None
            for x in range(w):
                ch, st = cells[y][x]
                plain.append(ch)
                if st != style:
                    if style is not None and run_start is not None:
                        spans.append((style, run_start, pos))
                    style = st
                    run_start = pos
                pos += 1
            if style is not None and run_start is not None:
                spans.append((style, run_start, pos))
            if y < h - 1:
                plain.append("\n")
                pos += 1
        text = Text("".join(plain))
        for style, start, end in spans:
            text.stylize(style, start, end)
        return text

    # ------------------------------------------------------------------
    # Machine box layout
    # ------------------------------------------------------------------

    def _box_shape(self, machine, width):
        """One machine box: title row, one line per provider slot, bars lines.

        Each slot line is ``<state dot> <provider tag> <one word at most>``
        as ``(char, style)`` cells.  The provider's short coloured text tag
        (``vibe``/``gemini``/``claude``) always wins the space fight over the
        bare badge glyph: the box widens up to the canvas limit, the bars
        line drops to its two-line form, and the trailing state word is
        trimmed, before a slot line ever degrades to a bare glyph -- which
        is only possible when the canvas cannot fit even the tag.  Only while
        the metrics panel is on (``m``) do the last line(s) carry the labelled
        cpu/mem bars (``cpu ■■□□□  mem ■□□□□`` on one line when the box is
        wide enough, else one bar per line).
        Returns ``(bw, bh, lines)`` where each line is
        ``{"cells": [(ch, style)], "port": provider-or-None, "y": None}``.
        """
        machine = machine or {}
        # ``runner`` is the machine's identity (arrows, clicks and logos name
        # it); the title is what a human calls the box: ``worker1``, never the
        # kernel's own ``openclaw-server``.
        runner = _clean(str(machine.get("runner") or "?"))
        name = fleet_tui_model.readable_machine(runner) or "?"
        # A paused machine's box says so with the state word in its title
        # (never a new glyph): "vivobook paused".
        title = name
        if machine.get("paused"):
            title = "%s %s" % (name, fleet_tui_model.state_word("paused"))
        try:
            width = int(width)
        except (TypeError, ValueError):
            width = 80
        slot_lines = []
        longest = len(title) + 2
        for slot in machine.get("slots") or []:
            slot = slot or {}
            provider = str(slot.get("provider") or "?")
            # The unique id of this row: ``runner:provider`` for a lone
            # attempt, ``runner:provider:label`` when the provider is pooled.
            # Arrows, clicks and logos all name it, so two rows of the same
            # provider are never confused for one another.
            agent_id = str(
                slot.get("agent_id") or "%s:%s" % (runner, provider)
            )
            info = fleet_tui_model.provider_info(provider, ascii_only=self._ascii)
            # What the slot is doing right now: a worker slot is "writing",
            # a review slot is "reviewing", anything else is idle (no word).
            role = _clean(str(slot.get("role") or "idle"))
            if role == "worker":
                status = "running"
                word = "writing"
            elif role == "review":
                status = "reviewing"
                word = "reviewing"
            else:
                status = "idle"
                word = ""
            # How long it has been at it: the same duration the one-line agent
            # view shows, so a glance at the box answers "since when" too.
            elapsed = _fmt_duration(slot.get("elapsed_s"))
            if word and elapsed != "-":
                word = "%s %s" % (word, elapsed)
            dot = fleet_tui_model.state_dot(status, self._ascii)
            if status == "running":
                color = "#4ade80"
            elif status == "reviewing":
                color = "#facc15"
            else:
                color = "#64748b"
            head = [(dot, "bold " + color), (" ", None)]
            tag_cells = [(ch, info["color"]) for ch in info["tag"]]
            badge_cells = [(info["badge"], info["color"])]
            # A pooled runner draws one row per live attempt; the attempt-id
            # suffix is what tells two rows of the same provider apart (a
            # word, not a new glyph).  A lone attempt carries no suffix, so
            # the pre-pool slot line is unchanged.
            label = _clean(str(slot.get("attempt_label") or ""))
            suffix = [(" ", None), (label, "#64748b")] if label else []
            # The provider word (tag) is the primary head; the single-cell
            # badge glyph is the fallback head (logos mode: the rendered logo
            # replaces it).
            primary = head + (tag_cells if self._provider_tags else badge_cells) + suffix
            secondary = head + badge_cells + suffix
            cells = primary + ([(" ", None), (word, color)] if word else [])
            slot_lines.append(
                {
                    "cells": cells,
                    "head": primary,
                    "alt_head": secondary if self._provider_tags else None,
                    "word": word,
                    "word_color": color,
                    "dot": dot,
                    "dot_style": "bold " + color,
                    "port": provider,
                    "agent_id": agent_id,
                    "y": None,
                }
            )
            longest = max(longest, 1 + _cells_width(cells))
        # Bars: hidden until ``m`` shows them (the default screen stays
        # clean).  When shown, size the box for the single labelled line when
        # the canvas allows it (21 content cells); the slot lines above drive
        # the width first and the bars fall back to two lines when narrow.
        bars = fleet_tui_model.metrics_bars(machine) if self._show_metrics else {}
        single = _bar_cells(bars, self._ascii) if self._show_metrics else []
        bw = min(max(max(longest, 1 + _cells_width(single)) + 2, 14), 30)
        bw = min(bw, max(width, 14))
        lines = list(slot_lines)
        if self._show_metrics:
            for bar_line in _bar_lines(bars, bw - 2, self._ascii):
                lines.append({"cells": bar_line, "port": None, "y": None})
                longest = max(longest, 1 + _cells_width(bar_line))
            bw = min(max(longest + 2, 14), 30)
            bw = min(bw, max(width, 14))
        inner = bw - 2
        # Fit each slot line into the final inner width (column widths, not
        # cell counts): tag+word, then tag with the trailing word trimmed,
        # then the tag alone, then the badge forms -- a bare glyph only when
        # even the tag cannot fit, and the bare dot as the very last resort.
        for line in slot_lines:
            line["cells"] = self._fit_slot_line(line, inner)
        bh = len(lines) + 2
        return bw, bh, lines

    def _fit_slot_line(self, line, inner):
        """Pick the widest variant of one slot line that fits ``inner`` columns.

        Ladder per head (the provider tag first, the badge glyph only when
        tags are off or the tag cannot fit): ``head+word``, ``head+trimmed
        word``, ``head``; the bare dot last.
        """
        heads = [line["head"]]
        if line.get("alt_head") is not None:
            heads.append(line["alt_head"])
        word = line.get("word") or ""
        for head in heads:
            if word:
                full = head + [(" ", None), (word, line["word_color"])]
                if 1 + _cells_width(full) <= inner:
                    return full
                # Trim the trailing word before dropping to a bare glyph.
                avail = inner - 1 - _cells_width(head) - 1
                if avail >= 1:
                    trimmed = _truncate(word, avail, self._ascii)
                    cand = head + [(" ", None), (trimmed, line["word_color"])]
                    if 1 + _cells_width(cand) <= inner:
                        return cand
            if 1 + _cells_width(head) <= inner:
                return head
        return [(line["dot"], line["dot_style"])]

    def _layout_boxes(self, width):
        boxes = {}
        gap = 8
        x = 0
        y = 0
        row_h = 0
        for machine in self._machines:
            machine = machine or {}
            runner = str(machine.get("runner") or "?")
            bw, bh, lines = self._box_shape(machine, width)
            if x > 0 and x + bw > width:
                x = 0
                y += row_h + 1
                row_h = 0
            ports = {}
            yy = y + 1
            for line in lines:
                line["y"] = yy
                if line.get("agent_id"):
                    # Keyed by the slot's unique id (never the provider, which
                    # a pooled runner repeats): one row per live attempt.
                    ports[str(line["agent_id"])] = yy
                yy += 1
            boxes[runner] = {
                "rect": (x, y, bw, bh),
                "ports": ports,
                "lines": lines,
                "machine": machine,
            }
            x += bw + gap
            row_h = max(row_h, bh)
        return boxes

    def _draw_boxes(self, cells, boxes) -> None:
        g = self.glyphs()
        sel = self._selection or {}
        for runner, box in boxes.items():
            x, y, bw, bh = box["rect"]
            machine = box.get("machine") or {}
            selected = (
                sel.get("kind") in ("runner", "agent") and sel.get("runner") == runner
            )
            if selected:
                border = "bold #c084fc"
            elif machine.get("paused"):
                border = "#94a3b8"
            elif machine.get("online") and machine.get("health_ok"):
                border = "#4ade80"
            elif machine.get("online"):
                border = "#facc15"
            else:
                border = "#64748b"
            # The box says what a human calls the machine -- ``worker1``, never
            # the kernel's own ``openclaw-server`` -- while ``runner`` stays the
            # box's identity for clicks, arrows and logos.
            title = fleet_tui_model.readable_machine(runner) or "?"
            if machine.get("paused"):
                # the state word, not a new glyph: "vivobook paused"
                title = "%s %s" % (title, fleet_tui_model.state_word("paused"))
            max_title = max(0, bw - 4)
            if len(title) > max_title:
                title = _truncate_word(title, max_title, self._ascii)
            top = (
                g["tl"]
                + " "
                + title
                + " "
                + g["h"] * max(0, bw - len(title) - 4)
                + g["tr"]
            )
            self._put(cells, x, y, top, border)
            for line in box.get("lines") or []:
                yy = line.get("y")
                if yy is None:
                    continue
                self._put(cells, x, yy, g["v"], border)
                self._put(cells, x + bw - 1, yy, g["v"], border)
                cx = x + 1
                for ch, style in line.get("cells") or []:
                    self._put(cells, cx, yy, ch, style)
                    cx += len(ch)
            bottom = g["bl"] + g["h"] * max(0, bw - 2) + g["br"]
            self._put(cells, x, y + bh - 1, bottom, border)

    # ------------------------------------------------------------------
    # Arrows (drawn lines from the writer box to the reviewer box)
    # ------------------------------------------------------------------

    def _path_cells(self, start, end, horizontal_first, head_char, g):
        cells = []
        x, y = start

        def step_x():
            nonlocal x
            cells.append((x, y, g["h"]))
            x += 1 if end[0] > x else -1

        def step_y():
            nonlocal y
            cells.append((x, y, g["v"]))
            y += 1 if end[1] > y else -1

        if horizontal_first:
            while x != end[0]:
                step_x()
            while y != end[1]:
                step_y()
        else:
            while y != end[1]:
                step_y()
            while x != end[0]:
                step_x()
        cells.append((end[0], end[1], head_char))
        return cells

    def _with_label(self, path, label, fallbacks=()):
        """Put a short label on the longest straight run of the path.

        The label is never cut mid-word (``…liad`` must never appear): it is
        placed only when it fits whole, trying the fallbacks (the task's
        1-based number) before giving up and drawing the line without a
        label.
        """
        body = path[:-1]
        if not body:
            return path, [], ""
        runs = []
        current = [body[0]]
        for cell in body[1:]:
            if cell[2] == current[-1][2]:
                current.append(cell)
            else:
                runs.append(current)
                current = [cell]
        runs.append(current)
        best = max(runs, key=len)
        # Keep the first cell of the run free for the start dot (●).
        avail = best[1:]
        for candidate in [label] + list(fallbacks):
            candidate = str(candidate or "")
            if candidate and len(candidate) <= len(avail):
                start_i = (len(avail) - len(candidate)) // 2
                label_cells = [
                    (avail[start_i + i][0], avail[start_i + i][1])
                    for i in range(len(candidate))
                ]
                return path, label_cells, candidate
        return path, [], ""

    def _path_blocked(self, path):
        """True when any path cell lies inside a machine box (no free corridor)."""
        for (px, py, _ch) in path:
            for box in self._boxes.values():
                bx, by, bw, bh = box["rect"]
                if bx <= px < bx + bw and by <= py < by + bh:
                    return True
        return False

    def _route(self, wb, rb, w, h, arrow, g):
        """Route one arrow through the free space between the two boxes.

        Returns ``(path, label_cells, label_text, start, end)`` or ``None``.
        The path never enters a box: it starts at the writer box's right
        border and ends at the reviewer box's left border (mirrored when the
        reviewer is genuinely to the left), or is an L-shaped path in free
        space when the two boxes are not on the same row.  A self-review pair
        (``rb is wb``) gets a short self-loop on the box instead (see
        :meth:`_self_loop`), never a line leaving the graph area.
        """
        wx, wy, ww, wh = wb["rect"]
        from_agent = str(arrow.get("from_agent") or "")
        sy = self._port_y(wb, from_agent) or wy + max(1, wh // 2)
        # The arrow carries a short label: the id when it is already short,
        # else the task's 1-based number in the list (matching ``#N`` in
        # DETAILS).  Never a truncated id.
        label = str(arrow.get("label") or "")
        fallbacks = [str(arrow.get("number") or ""), str(arrow.get("task_id") or "")]
        if not label:
            label = fallbacks[0] or "?"
        if rb is not None and rb is wb:
            # Self-review pair (worker_runner == reviewer_runner): there is
            # no corridor to route through, and a stub leaving the box to the
            # right would run across the empty graph and into the details
            # panel.  Draw a short self-loop attached to the same box, or
            # nothing at all when there is no room around it.
            return self._self_loop(wb, w, h, label, g, fallbacks)
        if rb is None:
            # No reviewer machine yet (e.g. writing into the queue): a short
            # stub leaving the writer box, right (or left when there is no
            # room), stopping before any other box in the same row.
            x0 = wx + ww
            right_limit = w - 1
            for other in self._boxes.values():
                obx, oby, _obw, obh = other["rect"]
                if obx >= x0 and oby <= sy < oby + obh:
                    right_limit = min(right_limit, obx - 1)
            if right_limit - x0 + 1 >= 3:
                n = min(24, right_limit - x0 + 1)
                path = [(x, sy, g["h"]) for x in range(x0, x0 + n - 1)]
                path.append((x0 + n - 1, sy, g["head_r"]))
                if self._path_blocked(path):
                    return None
                start, end = (x0, sy), (x0 + n - 1, sy)
                path, label_cells, label_text = self._with_label(path, label, fallbacks)
                return path, label_cells, label_text, start, end
            x0 = wx - 1
            left_limit = 0
            for other in self._boxes.values():
                obx, oby, obw, obh = other["rect"]
                if obx + obw <= wx and oby <= sy < oby + obh:
                    left_limit = max(left_limit, obx + obw)
            if x0 - left_limit >= 2:
                n = min(24, x0 - left_limit + 1)
                path = [(x, sy, g["h"]) for x in range(x0, x0 - n + 2, -1)]
                path.append((x0 - n + 1, sy, g["head_l"]))
                if self._path_blocked(path):
                    return None
                start, end = (x0, sy), (x0 - n + 1, sy)
                path, label_cells, label_text = self._with_label(path, label, fallbacks)
                return path, label_cells, label_text, start, end
            return None
        rx, ry, rw, rh = rb["rect"]
        to_agent = str(arrow.get("to_agent") or "")
        ty = self._port_y(rb, to_agent) or ry + max(1, rh // 2)
        same_band = (wy < ry + rh) and (ry < wy + wh)
        if same_band and rx >= wx + ww + 1:
            # Writer left of reviewer: right border -> left border.
            start = (wx + ww, sy)
            end = (rx - 1, ty)
            head, horizontal = g["head_r"], True
        elif same_band and rx + rw <= wx - 1:
            # Reviewer genuinely to the left: draw right-to-left (◀).
            start = (wx - 1, sy)
            end = (rx + rw, ty)
            head, horizontal = g["head_l"], True
        elif not same_band and ry >= wy + wh + 1:
            # Reviewer below: L-shaped path through the free rows between.
            start = (wx + ww // 2, wy + wh)
            end = (rx + rw // 2, ry - 1)
            head, horizontal = g["head_d"], False
        elif not same_band and ry + rh <= wy - 1:
            # Reviewer above: L-shaped path through the free rows between.
            start = (wx + ww // 2, wy - 1)
            end = (rx + rw // 2, ry + rh)
            head, horizontal = g["head_u"], False
        else:
            return None
        if start == end:
            return None
        path = self._path_cells(start, end, horizontal, head, g)
        if self._path_blocked(path):
            # No free corridor between the two boxes: draw no arrow at all
            # rather than a fragment crossing a machine box.
            return None
        path, label_cells, label_text = self._with_label(path, label, fallbacks)
        return path, label_cells, label_text, start, end

    def _self_loop(self, wb, w, h, label, g, fallbacks=()):
        """Route for a self-review pair (``rb is wb``): a short self-loop.

        The loop sits on the row directly under the box's bottom border (or
        on the row above the top border when there is no room below), centered
        on the box, so every one of its cells stays inside the graph canvas
        and outside every machine box -- it can never run off into the
        details panel.  Returns ``(path, label_cells, label_text, start, end)``
        or ``None`` when no such row exists (then no arrow is drawn at all).
        """
        wx, wy, ww, wh = wb["rect"]
        cx = wx + ww // 2
        for ly, left_glyph, head_glyph, right_glyph in (
            (wy + wh, g["bl"], g["head_l"], g["br"]),
            (wy - 1, g["tl"], g["head_u"], g["tr"]),
        ):
            if not (0 <= ly < h):
                continue
            cells = [(cx - 1, ly), (cx, ly), (cx + 1, ly)]
            if any(not (0 <= x < w) for (x, _y) in cells):
                continue
            if self._path_blocked([(x, y, g["h"]) for (x, y) in cells]):
                continue
            path = [
                (cx - 1, ly, left_glyph),
                (cx, ly, head_glyph),
                (cx + 1, ly, right_glyph),
            ]
            path, label_cells, label_text = self._with_label(path, label, fallbacks)
            return path, label_cells, label_text, (cx - 1, ly), (cx + 1, ly)
        return None

    def _draw_arrows(self, cells, boxes, w, h) -> None:
        g = self.glyphs()
        self._hit_arrows = {}
        self._arrow_layouts = []
        rects = [box["rect"] for box in boxes.values()]

        def inside_box(x, y):
            for (bx, by, bw, bh) in rects:
                if bx <= x < bx + bw and by <= y < by + bh:
                    return True
            return False

        sel = self._selection or {}
        for arrow in self._arrows:
            arrow = arrow or {}
            task_id = str(arrow.get("task_id") or "")
            status = str(arrow.get("status") or "")
            if status not in LIVE_STATUSES:
                # Only a live task (writing/reviewing) draws an arrow.
                continue
            wb = boxes.get(_agent_runner(arrow.get("from_agent")))
            if wb is None:
                continue
            to_agent = str(arrow.get("to_agent") or "")
            rb = (
                boxes.get(_agent_runner(to_agent))
                if to_agent and to_agent not in ("queue", "reviewer")
                else None
            )
            route = self._route(wb, rb, w, h, arrow, g)
            if route is None:
                continue
            path, label_cells, label_text, start, end = route
            if not (
                0 <= start[0] < w
                and 0 <= start[1] < h
                and 0 <= end[0] < w
                and 0 <= end[1] < h
            ):
                # No arrow may ever start or end outside the graph canvas.
                continue
            color = STATE_COLORS.get(status, DEFAULT_COLOR)
            selected = sel.get("kind") == "task" and sel.get("task_id") == task_id
            style = ("bold " if selected else "") + color
            for (x, y, ch) in path:
                if 0 <= x < w and 0 <= y < h and not inside_box(x, y):
                    cells[y][x] = (ch, style)
                    self._hit_arrows[(x, y)] = task_id
            if path:
                sx, sy = start
                if 0 <= sx < w and 0 <= sy < h and not inside_box(sx, sy):
                    cells[sy][sx] = (g["dot"], style)
                    self._hit_arrows[(sx, sy)] = task_id
            for (x, y), ch in zip(label_cells, label_text):
                if 0 <= x < w and 0 <= y < h and not inside_box(x, y):
                    cells[y][x] = (ch, style)
                    self._hit_arrows[(x, y)] = task_id
            self._arrow_layouts.append(
                {
                    "task_id": task_id,
                    "status": status,
                    "number": arrow.get("number"),
                    "label": label_text,
                    "start": start,
                    "end": end,
                    "path": path,
                    "label_cells": label_cells,
                    "from_rect": wb["rect"],
                    "to_rect": rb["rect"] if rb is not None else None,
                }
            )

    def _draw_dots(self, cells, boxes) -> None:
        g = self.glyphs()
        rects = [box["rect"] for box in boxes.values()]

        def inside_box(x, y):
            for (bx, by, bw, bh) in rects:
                if bx <= x < bx + bw and by <= y < by + bh:
                    return True
            return False

        h = len(cells)
        w = len(cells[0]) if h else 0
        for layout in self._arrow_layouts:
            if layout["status"] not in ("running", "reviewing"):
                continue
            label_set = set(layout["label_cells"])
            dot_path = [
                cell
                for cell in layout["path"][:-1]
                if (cell[0], cell[1]) not in label_set and not inside_box(cell[0], cell[1])
            ]
            if not dot_path:
                continue
            x, y, _ = dot_path[self._frame % len(dot_path)]
            if 0 <= x < w and 0 <= y < h:
                color = STATE_COLORS.get(layout["status"], DEFAULT_COLOR)
                cells[y][x] = (g["dot"], "bold " + color)

    # ------------------------------------------------------------------
    # Hit testing (the single owner of the graph geometry)
    # ------------------------------------------------------------------

    def _port_y(self, box, agent):
        """The y of the slot row an agent id names in a box, or None.

        The exact id wins: a pooled row is ``runner:provider:label``, so two
        rows of one provider keep their own lines.  A bare
        ``runner:provider`` -- an arrow whose attempt already ended -- falls
        back to the first row of that pool, so the arrow still attaches to
        the runner instead of being dropped.
        """
        ports = (box or {}).get("ports") or {}
        agent = str(agent or "")
        if not agent:
            return None
        if agent in ports:
            return ports[agent]
        prefix = agent + ":"
        for key, y in ports.items():
            if key.startswith(prefix):
                return y
        return None

    def hit_test(self, x, y):
        """What is at canvas-local cell (x, y): a box, an agent line or an arrow."""
        for runner, box in self._boxes.items():
            bx, by, bw, bh = box["rect"]
            if bx <= x < bx + bw and by <= y < by + bh:
                for agent_id, py in (box.get("ports") or {}).items():
                    if y == py:
                        return {
                            "kind": "agent",
                            "runner": runner,
                            "provider": _agent_provider(agent_id),
                            "agent_id": agent_id,
                        }
                return {"kind": "runner", "runner": runner}
        task_id = self._hit_arrows.get((x, y))
        if task_id is not None:
            return {"kind": "task", "task_id": task_id}
        return None

    def _candidate_points(self, event):
        """Canvas-local points for a click, from its real screen coordinates."""
        points = []
        screen_x = getattr(event, "screen_x", None)
        screen_y = getattr(event, "screen_y", None)
        if isinstance(screen_x, int) and isinstance(screen_y, int):
            try:
                region = self.content_region
                points.append((screen_x - region.x, screen_y - region.y))
            except Exception:
                pass
        points.append((int(event.x), int(event.y)))
        unique = []
        for point in points:
            if point not in unique:
                unique.append(point)
        return unique

    async def on_click(self, event: events.Click) -> None:
        for (x, y) in self._candidate_points(event):
            target = self.hit_test(x, y)
            if target is None:
                continue
            if target["kind"] == "task":
                await self.app.select_task(target["task_id"])
            elif target["kind"] == "agent":
                await self.app.select_agent(
                    target["runner"],
                    target["provider"],
                    agent_id=target.get("agent_id"),
                )
            else:
                await self.app.select_runner(target["runner"])
            return

    # ------------------------------------------------------------------
    # Geometry probes (used by tests to click exact cells)
    # ------------------------------------------------------------------

    def box_point(self, runner):
        """A cell on the machine box's own border (the title row)."""
        box = self._boxes.get(str(runner))
        if not box:
            return None
        x, y, _bw, _bh = box["rect"]
        return (x + 1, y)

    def agent_point(self, runner, agent):
        """A cell on an agent line inside a machine box.

        ``agent`` is a slot id (``runner:provider`` or, on a pooled runner,
        ``runner:provider:label``); a bare provider name still resolves to
        the first row of that provider's pool.
        """
        box = self._boxes.get(str(runner))
        if not box:
            return None
        agent = str(agent)
        if ":" in agent:
            y = self._port_y(box, agent)
        else:
            y = self._port_y(box, "%s:%s" % (runner, agent))
        if y is None:
            return None
        return (box["rect"][0] + 2, y)

    def arrow_point(self, task_id):
        """A drawn (hit-testable) cell on the arrow line of a task."""
        for layout in self._arrow_layouts:
            if layout["task_id"] == str(task_id):
                candidates = [
                    (cell[0], cell[1])
                    for cell in layout["label_cells"]
                    if (cell[0], cell[1]) in self._hit_arrows
                ]
                if not candidates:
                    candidates = [
                        (cell[0], cell[1])
                        for cell in layout["path"]
                        if (cell[0], cell[1]) in self._hit_arrows
                    ]
                if candidates:
                    return candidates[len(candidates) // 2]
        return None

    def arrow_geometries(self):
        """The computed geometry of every drawn arrow, for tests.

        Each entry has ``task_id``, ``status``, ``start``, ``end``, ``path``
        (list of ``(x, y)`` cells), ``rect`` (the ``(x, y, w, h)`` bounding
        rect of all of the arrow's cells), ``from_rect`` and ``to_rect`` (the
        two machine box rectangles, ``to_rect`` is None for a queue stub), so
        the "never overlaps a box / stays inside the graph canvas" rules can be
        asserted without parsing the screen.
        """
        geometries = []
        for layout in self._arrow_layouts:
            to_rect = layout.get("to_rect")
            geometries.append(
                {
                    "task_id": layout.get("task_id"),
                    "status": layout.get("status"),
                    "number": layout.get("number"),
                    "label": layout.get("label"),
                    "start": tuple(layout.get("start") or (0, 0)),
                    "end": tuple(layout.get("end") or (0, 0)),
                    "path": [tuple(cell[:2]) for cell in (layout.get("path") or [])],
                    "rect": self._layout_rect(layout),
                    "from_rect": tuple(layout.get("from_rect") or (0, 0, 0, 0)),
                    "to_rect": tuple(to_rect) if to_rect is not None else None,
                }
            )
        return geometries

    @staticmethod
    def _layout_rect(layout):
        """The ``(x, y, w, h)`` bounding rect of one arrow layout's cells."""
        cells = [tuple(cell[:2]) for cell in (layout.get("path") or [])]
        for key in ("start", "end"):
            point = layout.get(key)
            if point:
                cells.append(tuple(point))
        cells.extend(tuple(cell[:2]) for cell in (layout.get("label_cells") or []))
        if not cells:
            return (0, 0, 0, 0)
        xs = [cell[0] for cell in cells]
        ys = [cell[1] for cell in cells]
        x0, y0 = min(xs), min(ys)
        return (x0, y0, max(xs) - x0 + 1, max(ys) - y0 + 1)

    def arrow_rects(self):
        """``task_id -> (x, y, w, h)`` of every drawn arrow.

        Exposed the same way :meth:`box_rects` exposes the machine boxes, so
        tests can assert that no arrow's geometry leaves the graph canvas.
        """
        return {
            str(layout.get("task_id")): self._layout_rect(layout)
            for layout in self._arrow_layouts
        }

    def box_rects(self):
        """``runner -> (x, y, w, h)`` of every drawn machine box."""
        return {runner: tuple(box["rect"]) for runner, box in self._boxes.items()}


# ----------------------------------------------------------------------
# Cockpit: projects + conversations (``c`` from the fleet view)
# ----------------------------------------------------------------------


def _conversation_ts(conversation):
    """The newest timestamp of a conversation (``last_activity``, else ``created``)."""
    conversation = conversation or {}
    for key in ("last_activity", "created"):
        try:
            value = float(conversation.get(key))
        except (TypeError, ValueError):
            continue
        if value == value and value not in (float("inf"), float("-inf")):
            return value
    return 0.0


def _sorted_conversations(conversations):
    """Newest first (``last_activity``/``created`` descending, then id);
    the pinned boss conversation always comes first, before everything
    else, in every project view."""
    items = [dict(item or {}) for item in (conversations or [])]
    items.sort(
        key=lambda conv: (
            _conversation_ts(conv),
            _clean(str(conv.get("id") or "")),
        ),
        reverse=True,
    )
    # stable sort: keeps the newest-first order inside each group
    items.sort(key=lambda conv: bool(conv.get("pinned")), reverse=True)
    return items


def _cockpit_error_message(exc):
    """The human message of a ``CockpitError`` (or any exception)."""
    message = getattr(exc, "message", None)
    if message is None:
        message = str(exc)
    return _clean(str(message))


#: The HTTP-ish statuses that mean "the service is not answering right now"
#: rather than "the request was wrong": 0 is no response at all (refused,
#: reset, timed out, DNS/socket failure) and 502/503/504 are the answers a
#: proxy in front of a restarting cockpit gives.  Every application error
#: (400, 401, 403, 404, 409) is a real answer from a live cockpit and keeps
#: its own handling.
_TRANSIENT_STATUSES = frozenset({0, 502, 503, 504})


def _is_updating_error(exc):
    """True when ``exc`` says a fleet update/activation is draining turns."""
    if exc is None:
        return False
    payload = getattr(exc, "payload", None)
    if callable(payload):
        try:
            if bool(payload("updating")):
                return True
        except Exception:
            pass
    status = getattr(exc, "status", None)
    try:
        code = int(status) if status is not None and not isinstance(status, bool) else 0
    except (TypeError, ValueError):
        code = 0
    if code == 503:
        text = str(getattr(exc, "message", "") or exc).lower()
        if "fleet update in progress" in text or "fleet is updating" in text:
            return True
    return False


def _is_disconnect_error(exc):
    """True when ``exc`` means the cockpit/queue is away, not that we erred.

    A restart (an activation, a service restart) shows up either as a
    ``CockpitError``/``QueueError`` with status 0 (nothing answered) or a
    proxy's 502/503/504, or as a raw socket failure that never became an
    HTTP answer at all (``OSError``, ``TimeoutError``, ``urllib.error.URLError``
    and their subclasses).  Those are transient: the caller keeps retrying.
    An application error such as 404 (the conversation is gone) or 401 (the
    token is wrong) is *not* one of them -- retrying would never help.
    """
    if exc is None:
        return False
    status = getattr(exc, "status", None)
    if status is not None and not isinstance(status, bool):
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = None
        if code is not None:
            return code in _TRANSIENT_STATUSES
    try:
        return isinstance(exc, (OSError, TimeoutError, urllib.error.URLError))
    except Exception:  # pragma: no cover - defensive only
        return False


def _spawn(owner, coro):
    """Run a screen's network call as a task instead of awaiting it in a handler.

    A message handler that awaits keeps that screen's message pump from ever
    going idle, and Textual only composites a frame on idle: the whole screen
    would freeze until the call returned. The task is kept on ``owner`` so it
    cannot be collected while in flight, and its exception is consumed there
    (each coroutine already reports its own failures in the UI).
    """
    task = asyncio.get_running_loop().create_task(coro)
    pending = getattr(owner, "_pending_tasks", None)
    if pending is None:
        pending = set()
        owner._pending_tasks = pending
    pending.add(task)

    def _done(finished):
        pending.discard(finished)
        if not finished.cancelled():
            finished.exception()

    task.add_done_callback(_done)
    return task


class ConversationRow(NoSelectStatic):
    """One conversation row in the list: ``<title>  <project>  <ago>  <tokens>``.

    A pinned (boss) conversation carries a leading star (``*`` in ASCII)
    before its title. The conversation's total token spend sits dim at the
    end of the row.
    Rows are not focusable: the screen owns the cursor (up/down + enter),
    and a click opens the row directly.
    """

    can_focus = False

    def __init__(self, conversation, width=80, ascii_only=False, **kwargs):
        self.conversation = dict(conversation or {})
        self.ascii_only = bool(ascii_only)
        super().__init__(Text(""), **kwargs)
        self.render_row(width, False)

    def conversation_id(self):
        return str(self.conversation.get("id") or "")

    def render_row(self, width, selected, now=None) -> None:
        """Re-render this row in place (title clipped, project, age, tokens)."""
        conv = self.conversation
        title = _clean(str(conv.get("title") or conv.get("id") or "?"))
        if conv.get("pinned"):
            # A visible star (an asterisk in ASCII) marks the pinned boss.
            title = "%s %s" % (PIN_MARK_ASCII if self.ascii_only else PIN_MARK, title)
        project = _clean(str(conv.get("project") or "-"))
        if now is None:
            try:
                now = self.app._now()
            except Exception:
                now = time.time()
        try:
            ago = _fmt_ago(max(0.0, float(now) - _conversation_ts(conv)))
        except (TypeError, ValueError):
            ago = "just now"
        # The conversation's whole token spend, right-aligned at the row end
        # ("28.4k tok"); "-" when the server did not send a count.
        tokens = _fmt_tokens(conv.get("total_tokens"))
        try:
            width = int(width)
        except (TypeError, ValueError):
            width = 80
        width = max(16, width)
        gap = 2
        # Fixed-width right-hand columns; optional ones (age, then project)
        # are dropped whole when the row cannot hold them *and* a title, so
        # the token count is never the thing that falls off a narrow row.
        title_min = 10
        tok_w = len(tokens)
        room = width - tok_w - gap
        show_age = room - len(ago) - gap >= title_min
        if show_age:
            room -= len(ago) + gap
        proj_w = min(24, max(8, len(project)))
        show_project = room - proj_w - gap >= title_min
        if show_project:
            room -= proj_w + gap
        title_w = min(60, room)
        parts = [("%-*s" % (title_w, _truncate(title, title_w, self.ascii_only)))]
        if show_project:
            parts.append("%-*s" % (proj_w, _truncate(project, proj_w, self.ascii_only)))
        if show_age:
            parts.append("%*s" % (len(ago), ago))
        parts.append("%*s" % (tok_w, tokens))
        plain = _truncate(_clean("  ".join(parts)), width, self.ascii_only)
        # An explicit foreground: the selected row paints over a dark navy
        # background, where inheriting the theme text colour leaves the row
        # without a contrast guarantee (and ``dim`` only lowers it further).
        text = Text(plain, style=SELECTION_TEXT if selected else ROW_TEXT)
        if selected:
            text.stylize("bold")
        # The token total is context, not the point of the row: dim it -- but
        # only the cells it really occupies, and only when the count survived
        # the clip (a clipped tail is a fragment, not the count).
        start = len(plain) - tok_w
        if plain.endswith(tokens) and start >= 0:
            text.stylize("dim", start, len(plain))
        # The exact Text this row painted (spans included), kept so a caller
        # can inspect the cells instead of re-parsing the widget's visual.
        self._row_text = text
        try:
            self.update(text)
        except Exception:
            self._pending_text = text
        try:
            self.set_class(bool(selected), "selected")
        except Exception:
            pass

    async def on_click(self, event: events.Click) -> None:
        app = self.app
        open_chat = getattr(app, "open_chat", None)
        if callable(open_chat):
            open_chat(self.conversation)


class ConversationsScreen(Screen):
    """The conversation list (``c`` from the fleet view).

    Header: the project name (or ``all projects``) plus a right-aligned key
    line.  Body: one row per conversation, the pinned boss first (marked with
    a star), then newest first; ``n`` starts a new conversation, ``enter``/click
    opens one, ``r`` reloads, ``esc`` goes back.
    """

    CSS = """
    ConversationsScreen { layout: vertical; }
    #conv-header { height: 1; padding: 0 1; }
    #conv-title { width: auto; height: 1; text-style: bold; }
    #conv-keys { width: 1fr; height: 1; text-align: right; color: $text-muted; }
    #conv-list { height: 1fr; }
    ConversationRow { width: 1fr; height: 1; padding: 0 1; }
    ConversationRow:hover { background: $boost; }
    ConversationRow.selected { background: #1e3a5f; color: #ffffff; }
    ConversationRow.selected:hover { background: #264a78; color: #ffffff; }
    ConversationRow.selected:focus { background: #264a78; color: #ffffff; }
    #conv-notice { width: 1fr; height: 1fr; text-align: center; content-align: center middle; color: $text-muted; }
    """

    BINDINGS = [
        Binding("n", "new_conversation", "New", show=False),
        Binding("r", "reload", "Reload", show=False),
        Binding("enter", "open_selected", "Open", show=False),
        Binding("up", "cursor_up", "Up", show=False),
        Binding("down", "cursor_down", "Down", show=False),
        Binding("escape", "back", "Back", show=False),
    ]

    def __init__(self, project="all", **kwargs):
        super().__init__(**kwargs)
        self.project = str(project or "all")
        self._conversations = []
        self._selected = 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="conv-header"):
            yield NoSelectStatic(Text(""), id="conv-title")
            yield NoSelectStatic(Text(""), id="conv-keys")
        yield VerticalScroll(id="conv-list")

    async def on_mount(self) -> None:
        self._render_header()
        await self.reload()

    def on_resize(self, event) -> None:
        self._render_header()
        self._schedule_body_render()

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _render_header(self) -> None:
        title = self.project if self.project and self.project != "all" else "all projects"
        try:
            self.query_one("#conv-title", Static).update(Text(_clean(title)))
        except Exception:
            pass
        keys = _clean("n: new   enter: open   esc: back   r: reload")
        try:
            width = int(self.size.width) - 2
        except Exception:
            width = 0
        try:
            self.query_one("#conv-keys", Static).update(
                Text(_truncate(keys, width, getattr(self.app, "ascii_only", False)))
            )
        except Exception:
            pass

    def _row_width(self) -> int:
        width = 0
        try:
            width = int(self.query_one("#conv-list").content_region.width)
        except Exception:
            width = 0
        if width <= 0:
            try:
                width = int(self.size.width)
            except Exception:
                width = 80
        try:
            if getattr(self.query_one("#conv-list"), "show_vertical_scrollbar", False):
                width -= 2
        except Exception:
            pass
        return max(20, width - 2)

    def _schedule_body_render(self) -> None:
        """Re-render the body (rows or notice) on the next loop turn."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._render_body())
        except Exception:
            pass

    async def _clear_body(self) -> None:
        try:
            container = self.query_one("#conv-list")
        except Exception:
            return
        for child in list(container.children):
            await _remove_widget(child)

    async def _render_body(self) -> None:
        """Clear and re-mount the body: one row per conversation, or the notice."""
        await self._clear_body()
        conversations = self._conversations
        if not conversations:
            if self.app.cockpit() is None:
                await self._show_notice(COCKPIT_NOT_CONFIGURED)
            else:
                await self._show_notice("no conversations yet - press n")
            return
        width = self._row_width()
        ascii_only = bool(getattr(self.app, "ascii_only", False))
        now = self.app._now()
        container = self.query_one("#conv-list")
        for index, conv in enumerate(conversations):
            row = ConversationRow(
                conv,
                width=width,
                ascii_only=ascii_only,
                id="conv-%s" % sanitize_id(conv.get("id") or index),
            )
            row.render_row(width, index == self._selected, now=now)
            result = container.mount(row)
            if result is not None:
                await result

    async def _show_notice(self, text) -> None:
        try:
            container = self.query_one("#conv-list")
            notice = NoSelectStatic(Text(_clean(text), style="dim"),
                                    id="conv-notice")
            result = container.mount(notice)
            if result is not None:
                await result
        except Exception:
            pass

    async def _show_loading(self, label="loading") -> None:
        """Say the list is being fetched, in the space the rows will fill.

        The list is a network call: on the way in, and on every ``r``, the body
        says what it waits for instead of staying empty (or showing rows that
        no longer answer for the server). The notice is replaced by the rows --
        or by the empty state, or by the error -- as soon as the answer lands.
        """
        try:
            ascii_only = bool(getattr(self.app, "ascii_only", False))
        except Exception:
            ascii_only = False
        await self._clear_body()
        await self._show_notice(fleet_tui_model.loading_line(label,
                                                             ascii_only=ascii_only))

    def _sync_selection(self) -> None:
        now = self.app._now()
        for index, row in enumerate(self.query(ConversationRow)):
            row.render_row(self._row_width(), index == self._selected, now=now)

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------

    async def reload(self) -> None:
        """Re-fetch the conversation list from the cockpit (off the event loop).

        The call is a network round trip, so the body is told what it waits for
        before it starts: an empty list that is really "still loading" never
        reads as "you have no conversations".
        """
        await self._show_loading("loading conversations")
        client = self.app.cockpit()
        if client is None:
            self._conversations = []
            self._selected = 0
            self._render_header()
            await self._render_body()
            return
        project = None if self.project == "all" else self.project
        try:
            conversations = await asyncio.to_thread(
                client.list_conversations, project
            )
        except CockpitError as exc:
            message = _cockpit_error_message(exc)
            self.app._set_status("cockpit: %s" % message)
            self._conversations = []
            self._selected = 0
            await self._clear_body()
            await self._show_notice("error: %s" % message)
            return
        except Exception as exc:
            self.app._set_status("cockpit: %s" % (exc,))
            self._conversations = []
            self._selected = 0
            await self._clear_body()
            await self._show_notice("error: %s" % _clean(str(exc)))
            return
        self._conversations = _sorted_conversations(conversations)
        self._selected = 0
        await self._render_body()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_new_conversation(self) -> None:
        self.app.push_screen(NewConversationScreen(project=self.project))

    async def action_reload(self) -> None:
        await self.reload()

    def action_open_selected(self) -> None:
        if not self._conversations:
            return
        index = min(self._selected, len(self._conversations) - 1)
        self.app.open_chat(self._conversations[index])

    def action_cursor_up(self) -> None:
        if self._conversations:
            self._selected = max(0, self._selected - 1)
        self._sync_selection()

    def action_cursor_down(self) -> None:
        if self._conversations:
            self._selected = min(len(self._conversations) - 1, self._selected + 1)
        self._sync_selection()

    def action_back(self) -> None:
        # Fire-and-forget: awaiting pop_screen() from a handler that runs on
        # this screen's own pump would deadlock (the pop removes this screen).
        self.app.pop_screen()


#: The line breaks a paste can carry: Windows ``\r\n``, a classic Mac ``\r``,
#: and the bare ``\n`` everything else uses.
_PASTE_BREAKS = re.compile(r"\r\n|\r")


def normalize_paste(text) -> str:
    """One paste's text with every flavour of line break turned into ``\\n``.

    ``TextArea`` splits its document on ``\\n`` only, so a ``\\r`` left inside
    a line would be invisible but uneditable. Pasting therefore normalizes
    first: every pasted line becomes a real line of the draft.
    """
    if not text:
        return ""
    return _PASTE_BREAKS.sub("\n", str(text))


def enable_bracketed_paste(app) -> bool:
    """Ask the terminal for bracketed pastes; True when the ask was made.

    Textual's own drivers turn the mode on when a real terminal starts, and a
    bracketed paste then arrives as one ``Paste`` event instead of a burst of
    key presses -- which is what keeps a pasted line break from being read as
    the Enter that sends. Nothing here assumes the ask worked: a terminal that
    ignores the mode still pastes as plain text, which the input inserts as
    text too. A driver without the hook is written the sequence directly.
    """
    driver = getattr(app, "_driver", None)
    hook = getattr(driver, "_enable_bracketed_paste", None)
    if callable(hook):
        try:
            hook()
            return True
        except Exception:
            pass
    write = getattr(driver, "write", None)
    if callable(write):
        try:
            write("\x1b[?2004h")
            return True
        except Exception:
            pass
    return False


class ChatTextArea(TextArea):
    """The multi-line chat input: Enter sends, Ctrl+J (or Shift/Option+Enter) breaks the line.

    ``TextArea`` inserts a newline on Enter by default, which is exactly wrong
    here: Enter sends the message and every pasted line must survive intact.
    Ctrl+J (``newline``) is the newline key every terminal reports -- macOS
    Terminal.app, iTerm2, Ghostty and WezTerm, over SSH and tmux alike --
    where Shift+Enter is only reported by terminals that speak the kitty
    keyboard protocol, so it (and Option+Enter) is a bonus key, never the only
    one. A paste is inserted as text, line breaks and all, so a paste never
    sends the message it carried. Ctrl+X is the boss's stop key, so it is
    handed to the screen instead of cutting the text the way ``TextArea``
    would.

    The box grows with its text -- explicit lines and wrapped ones both count
    -- up to about 40% of the screen, then scrolls itself so the cursor stays
    in view; a small ``N lines`` counter in its top-right corner says that a
    long paste is all there. Sending puts it back to one line.
    """

    #: Share of the screen height the box grows to before it scrolls itself.
    MAX_SCREEN_SHARE = 0.4
    #: The fewest input lines kept, even on a very short terminal.
    MIN_LINES = 3
    #: The box never grows taller than this, however tall the screen is.
    MAX_LINES = 40
    #: Transcript rows that stay even in a very short terminal.
    MIN_HISTORY_LINES = 4
    #: The counter appears once the text needs this many visual lines.
    COUNTER_MIN_LINES = 2
    #: Rows one mouse-wheel notch scrolls inside the box.
    WHEEL_LINES = 3
    #: Keys that break the line instead of sending. Ctrl+J is the one every
    #: terminal reports; the others arrive where the terminal reports them
    #: (the ``shift+\r`` form is what xterm's modifyOtherKeys sends for it).
    NEWLINE_KEYS = ("ctrl+j", "newline", "shift+enter", "alt+enter", "shift+\r")

    class Submitted(Message):
        """The user pressed Enter: send this text."""

        def __init__(self, text):
            super().__init__()
            self.text = str(text or "")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The rows the box asks for right now: one until its text needs more.
        self._height_lines = 1
        # Whether this terminal was asked for bracketed pastes on mount.
        self.bracketed_paste_ready = False

    # -- growing, scrolling, counting --------------------------------------

    def visual_line_count(self) -> int:
        """How many rows the text needs once wrapped (never less than 1)."""
        try:
            return max(1, int(self.wrapped_document.height))
        except Exception:
            text = str(getattr(self, "text", "") or "")
            return max(1, text.count("\n") + 1)

    def max_height_lines(self) -> int:
        """The tallest the box may grow: ~40% of the screen, log intact.

        A minimum keeps a small terminal usable and the subtraction of
        ``MIN_HISTORY_LINES`` keeps the box from ever taking the room the
        request/answer history is read in.
        """
        height = 0
        for size_of in (lambda: self.app.size, lambda: self.screen.size):
            try:
                height = int(size_of().height)
            except Exception:
                height = 0
            if height > 0:
                break
        if height <= 0:
            # No layout yet (a pure test, or a widget before its first paint).
            height = 24
        cap = int(height * self.MAX_SCREEN_SHARE)
        cap = max(self.MIN_LINES, cap)
        cap = min(cap, max(1, height - self.MIN_HISTORY_LINES))
        return max(1, min(cap, self.MAX_LINES))

    @property
    def height_lines(self) -> int:
        """The rows the box currently asks for."""
        return self._height_lines

    def fit_height(self) -> None:
        """Grow to the text (capped), or shrink back when the text got shorter."""
        target = max(1, min(self.visual_line_count(), self.max_height_lines()))
        if target != self._height_lines:
            self._height_lines = target
            try:
                self.styles.height = target
            except Exception:
                pass
        self.keep_cursor_visible()

    def keep_cursor_visible(self) -> None:
        """Scroll inside the box so the cursor is never off its own view."""
        try:
            self.scroll_cursor_visible(animate=False)
        except Exception:
            pass

    def line_counter_text(self) -> str:
        """The corner counter (``"24 lines"``), or empty for a short message."""
        lines = self.visual_line_count()
        if lines < self.COUNTER_MIN_LINES:
            return ""
        return "%d lines" % lines

    def render_line(self, y):
        """One row of the box, with the counter painted in the top-right corner.

        The counter is painted into the row rather than mounted as a widget: a
        child of a scrolling box scrolls away with the text, while this one
        stays in the corner of what the user is looking at.
        """
        strip = super().render_line(y)
        counter = self.line_counter_text()
        if not counter or y != 0:
            return strip
        if Strip is None or Segment is None or Style is None:
            return strip
        label = " %s " % counter
        width = len(label)
        if strip.cell_length <= width + 1:
            return strip
        return Strip.join([
            strip.crop(0, strip.cell_length - width),
            Strip([Segment(label, Style(dim=True))], width),
        ])

    def on_mount(self) -> None:
        # The framework enables the mode for a real terminal; asking again here
        # keeps a driver that starts mid-session from pasting as keystrokes.
        self.bracketed_paste_ready = enable_bracketed_paste(self.app)
        self.fit_height()

    def on_resize(self) -> None:
        # A resized terminal changes both the cap and the wrapping: refit.
        self.fit_height()

    def on_text_area_changed(self, event) -> None:
        """Any text change -- typed, pasted or set by the screen -- refits."""
        self.fit_height()
        try:
            self.refresh()
        except Exception:
            pass

    # -- mouse wheel -------------------------------------------------------

    def _on_mouse_scroll_down(self, event) -> None:
        """A wheel notch scrolls inside the box, then passes on to the log."""
        if self.scroll_y < self.max_scroll_y:
            event.stop()
            event.prevent_default()
            self.scroll_relative(y=self.WHEEL_LINES, animate=False)
            return
        super()._on_mouse_scroll_down(event)

    def _on_mouse_scroll_up(self, event) -> None:
        if self.scroll_y > 0:
            event.stop()
            event.prevent_default()
            self.scroll_relative(y=-self.WHEEL_LINES, animate=False)
            return
        super()._on_mouse_scroll_up(event)

    # -- keys and paste ----------------------------------------------------

    def paste_text(self, text) -> bool:
        """Insert one paste as text at the cursor, refit, and keep the focus.

        The one place a paste enters the box, so every route into it (the
        input's own event handler and the screen's, which catches a paste that
        arrived while something else held the focus) lands the same way: as
        text, never as keystrokes, and never as the Enter that sends.
        Returns True when the text was inserted.
        """
        text = normalize_paste(text)
        if not text or self.read_only or self.disabled:
            return False
        result = None
        try:
            result = self._replace_via_keyboard(text, *self.selection)
        except Exception:
            result = None
        if result is not None:
            self.move_cursor(result.end_location)
        else:
            try:
                self.insert(text)
            except Exception:
                return False
        self.focus()
        self.fit_height()
        return True

    async def _on_paste(self, event) -> None:
        """A paste lands in the box, every line of it, and never sends."""
        text = normalize_paste(getattr(event, "text", "") or "")
        event.stop()
        event.prevent_default()
        if not text or self.read_only:
            return
        self.paste_text(text)

    async def _on_key(self, event) -> None:
        key = getattr(event, "key", "")
        if key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self.text))
            return
        if key in self.NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self.insert("\n")
            self.fit_height()
            return
        if key == "ctrl+x":
            # A stop request is a screen decision, not a text edit: hand it on
            # (and never let TextArea cut the input instead).
            stop = getattr(self.screen, "action_stop_turn", None)
            if callable(stop):
                event.stop()
                event.prevent_default()
                stop()
                return
        if event.key in ("ctrl+o", "ctrl+g"):
            # The queue keys are screen decisions too: editing or dropping a
            # waiting message must never depend on where the cursor sits.
            queue_key = getattr(self.screen, "handle_queue_key", None)
            if callable(queue_key):
                event.stop()
                event.prevent_default()
                queue_key(event.key)
                return
        # A pending confirm card takes a bare y/n, but only while this input is
        # empty: someone typing "yes, but move it to src/" must keep typing.
        screen = self.screen
        handle = getattr(screen, "handle_confirm_key", None)
        if callable(handle):
            try:
                consumed = bool(handle(event.key, self.text))
            except Exception:
                consumed = False
            if consumed:
                event.stop()
                event.prevent_default()
                return
        await super()._on_key(event)
        # Arrows (and typing at the end of a scrolled box) can move the cursor
        # out of view: the box follows it, never leaving it hidden.
        self.keep_cursor_visible()


class NewConversationScreen(Screen):
    """One input for the first message of a new conversation.

    Enter creates the conversation (and sends the message) and lands on the
    chat screen for it; Esc cancels back to the list.
    """

    CSS = """
    NewConversationScreen { layout: vertical; }
    #newconv-root { height: 1fr; padding: 1 2; }
    #newconv-project { height: 1; color: $text-muted; }
    #newconv-input { width: 1fr; height: 1; border: none; padding: 0 1; }
    #newconv-error { height: 1; color: $error; }
    """

    BINDINGS = [Binding("escape", "back", "Cancel", show=False)]

    def __init__(self, project="all", **kwargs):
        super().__init__(**kwargs)
        self.project = str(project or "all")
        self._create_project = self.project
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="newconv-root"):
            yield NoSelectStatic(Text(""), id="newconv-project")
            yield ChatTextArea(id="newconv-input",
                               placeholder="first message, enter to send, "
                                           "ctrl+j for a new line")
            yield NoSelectStatic(Text(""), id="newconv-error")

    async def on_mount(self) -> None:
        # The input takes the caret before the network lookup below: typing or
        # pasting the first message must never be swallowed because the screen
        # was still waiting on a project list.
        self._render_header()
        try:
            self.query_one("#newconv-input", ChatTextArea).focus()
        except Exception:
            pass
        client = self.app.cockpit()
        if self.project == "all" and client is not None:
            # "all projects" has no single project to create in: pick the first
            # project the cockpit knows (off the event loop).
            try:
                projects = await asyncio.to_thread(client.list_projects)
                names = sorted(
                    str(p.get("name"))
                    for p in (projects or [])
                    if isinstance(p, dict) and p.get("name")
                )
                if names:
                    self._create_project = names[0]
            except Exception:
                pass
        self._render_header()

    def _render_header(self) -> None:
        name = (
            self._create_project
            if self._create_project and self._create_project != "all"
            else "all projects"
        )
        try:
            self.query_one("#newconv-project", Static).update(
                Text("project: %s" % _clean(name))
            )
        except Exception:
            pass

    def _set_error(self, text) -> None:
        try:
            self.query_one("#newconv-error", Static).update(Text(_clean(text)))
        except Exception:
            pass

    async def on_chat_text_area_submitted(self, event) -> None:
        """Enter in the multi-line input: create the conversation."""
        # Same hygiene as ChatScreen._send: control characters out, outer
        # whitespace off, every real line kept.
        text = _clean(str(getattr(event, "text", "") or "")).strip()
        if not text or self._busy:
            return
        self._busy = True
        self._set_error("")
        self._set_busy(True)
        _spawn(self, self._create(self._create_project, text))

    def _set_busy(self, busy) -> None:
        """Disable the input while the create runs; re-enable it on failure."""
        try:
            self.query_one("#newconv-input", ChatTextArea).disabled = bool(busy)
        except Exception:
            pass

    async def _create(self, project, text) -> None:
        client = self.app.cockpit()
        if client is None:
            self._busy = False
            self._set_busy(False)
            self.app._set_status(COCKPIT_NOT_CONFIGURED)
            self._set_error(COCKPIT_NOT_CONFIGURED)
            return
        try:
            # The first turn is asynchronous too: the server answers 202 while
            # the message runs, so a long first message never sits on the
            # client's turn timeout. The chat screen opens at once and shows
            # the live "thinking... (step N)" line from the server's turn.
            result = await asyncio.to_thread(
                client.create_conversation, project, text, async_=True
            )
        except CockpitError as exc:
            self._busy = False
            self._set_busy(False)
            message = _cockpit_error_message(exc)
            self.app._set_status("cockpit: %s" % message)
            self._set_error("error: %s" % message)
            return
        except Exception as exc:
            self._busy = False
            self._set_busy(False)
            self.app._set_status("cockpit: %s" % (exc,))
            self._set_error("error: %s" % _clean(str(exc)))
            return
        conversation = dict((result or {}).get("conversation") or {})
        app = self.app
        # Pop this screen and land on the chat for the new conversation.  The
        # pop is fire-and-forget: awaiting it here would deadlock (the handler
        # runs on this screen's own message pump, and the pop removes it).
        app.pop_screen()
        app.open_chat(conversation)

    def action_back(self) -> None:
        self.app.pop_screen()


class NewProjectScreen(Screen):
    """The ``+`` modal: a project name plus its GitHub urls (none, one, many).

    Enter (in either field) or the create button calls ``POST /v1/projects``
    through ``asyncio.to_thread``, so the event loop never blocks; Esc
    cancels. The url field takes one or more GitHub urls separated by
    newlines, commas or spaces: several of them create one project holding
    one repository per url (see ``fleet_tui_model.split_urls``). A blank name
    and the reserved ``all`` are refused inline before any network call, and a
    server error (400/403/409/offline) is shown in the same line with
    everything typed still in place.
    """

    CSS = """
    NewProjectScreen { layout: vertical; }
    #newproj-root { height: 1fr; padding: 1 2; }
    #newproj-title { height: 1; text-style: bold; }
    #newproj-name { width: 1fr; height: 3; }
    #newproj-url { width: 1fr; height: 3; }
    #newproj-hint { height: 1; color: $text-muted; }
    #newproj-error { height: auto; max-height: 3; color: $error; }
    """

    BINDINGS = [Binding("escape", "back", "Cancel", show=False)]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="newproj-root"):
            yield NoSelectStatic(Text("new project"), id="newproj-title")
            yield Input(placeholder="project name (required)", id="newproj-name")
            yield Input(placeholder="github urls (optional, one or more)",
                        id="newproj-url")
            yield NoSelectStatic(Text("enter: create   esc: cancel"), id="newproj-hint")
            yield NoSelectStatic(Text(""), id="newproj-error")
            create = Button("create", id="newproj-create")
            # Never take focus: the name field keeps it, so Enter still submits
            # and a second click works after an inline error.
            create.can_focus = False
            yield create

    async def on_mount(self) -> None:
        try:
            self.query_one("#newproj-name", Input).focus()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Fields
    # ------------------------------------------------------------------

    def _value(self, widget_id):
        try:
            return str(self.query_one(widget_id, Input).value or "")
        except Exception:
            return ""

    def _set_error(self, text) -> None:
        try:
            self.query_one("#newproj-error", Static).update(Text(_clean(text)))
        except Exception:
            pass

    def _focus_name(self) -> None:
        """Put the cursor back in the name field after an inline error."""
        try:
            self.query_one("#newproj-name", Input).focus()
        except Exception:
            pass

    def _set_busy(self, busy) -> None:
        """Disable the fields and the create button while the create runs."""
        busy = bool(busy)
        for widget_id in ("#newproj-name", "#newproj-url"):
            try:
                self.query_one(widget_id, Input).disabled = busy
            except Exception:
                pass
        try:
            self.query_one("#newproj-create", Button).disabled = busy
        except Exception:
            pass

    @staticmethod
    def validate_name(name):
        """The inline error for a project name, or None when it is usable.

        Only the two rules the modal owns: the name may not be blank, and the
        sidebar reserves ``all`` for its "every project" tab. Everything else
        (the character set, a conflicting name, a bad url) is the server's
        call, and its 400/409 message is shown here verbatim.
        """
        if not name:
            return "error: a project name is required"
        if name == fleet_tui_model.ALL_PROJECT:
            return 'error: "%s" is reserved for the every-project tab' % name
        return None

    # ------------------------------------------------------------------
    # Submitting
    # ------------------------------------------------------------------

    async def on_input_submitted(self, event) -> None:
        await self.action_submit()

    async def on_button_pressed(self, event) -> None:
        if getattr(getattr(event, "button", None), "id", None) != "newproj-create":
            return
        await self.action_submit()

    async def action_submit(self) -> None:
        """Validate locally, then create the project off the event loop."""
        if self._busy:
            return
        name = self._value("#newproj-name").strip()
        urls = fleet_tui_model.split_urls(self._value("#newproj-url"))
        error = self.validate_name(name)
        if error:
            self._set_error(error)
            self._focus_name()
            return
        client = self.app.cockpit()
        if client is None:
            self._set_error(COCKPIT_NOT_CONFIGURED)
            self._focus_name()
            return
        self._set_error("")
        self._busy = True
        self._set_busy(True)
        _spawn(self, self._create(client, name, urls or None))

    async def _create(self, client, name, urls) -> None:
        # Capture the app before the await: Esc can pop this modal while the
        # POST is still in flight, and ``self.app`` raises once it is gone.
        app = self.app
        try:
            project = await asyncio.to_thread(client.create_project, name, urls)
        except CockpitError as exc:
            message = _cockpit_error_message(exc)
            if self.is_mounted:
                self._busy = False
                self._set_busy(False)
                self._set_error("error: %s" % message)
                self._focus_name()
            app._set_status("cockpit: %s" % message)
            return
        except Exception as exc:
            if self.is_mounted:
                self._busy = False
                self._set_busy(False)
                self._set_error("error: %s" % _clean(str(exc)))
                self._focus_name()
            app._set_status("cockpit: %s" % (exc,))
            return
        if not self.is_mounted or app.screen is not self:
            # Esc left this modal while the POST was in flight: the project
            # may still exist, so refresh the list behind the user -- but never
            # pop again (that would close whatever screen they are on now).
            created = str(project.get("name") or "") if isinstance(project, dict) else ""
            warning = (str(project.get("warning") or "").strip()
                       if isinstance(project, dict) else "")
            try:
                await app._rebuild()
            except Exception:
                pass
            try:
                status = ("project %s created" % created) if created else "project created"
                if warning:
                    status = "%s - %s" % (status, warning)
                app._set_status(status)
            except Exception:
                pass
            return
        self._busy = False
        self._set_busy(False)
        # Pop first (the pop must not be awaited from this screen's own pump),
        # then refresh the sidebar and select the new project.
        app.pop_screen()
        await app.new_project_created(project)

    def action_back(self) -> None:
        self.app.pop_screen()


class RepoScreen(Screen):
    """``R``: the repositories of the active project -- add one, remove one.

    Adding takes a GitHub url and runs ``POST /v1/projects/{name}/repos`` off
    the event loop; removing takes a repository name and runs the project's
    remove endpoint. Removing only unlinks the repository from the project:
    its folder -- every unpushed commit in it -- stays on the server's disk,
    and the hint line says so. Esc closes the screen.
    """

    CSS = """
    RepoScreen { layout: vertical; }
    #repos-root { height: 1fr; padding: 1 2; }
    #repos-title { height: 1; text-style: bold; }
    #repos-list { height: auto; max-height: 10; }
    #repos-url { width: 1fr; height: 3; }
    #repos-remove { width: 1fr; height: 3; }
    #repos-hint { height: 1; color: $text-muted; }
    #repos-error { height: auto; max-height: 3; color: $error; }
    """

    BINDINGS = [Binding("escape", "back", "Close", show=False)]

    def __init__(self, project, **kwargs):
        super().__init__(**kwargs)
        self.project = dict(project or {})
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="repos-root"):
            yield NoSelectStatic(
                Text("repositories of %s" % (self.project.get("name") or "?")),
                id="repos-title")
            yield NoSelectStatic(Text(self.repos_text()), id="repos-list")
            yield Input(placeholder="github url to add", id="repos-url")
            yield Input(placeholder="repository name to remove", id="repos-remove")
            yield NoSelectStatic(
                Text("enter: add / remove   removing keeps the folder on disk   "
                     "esc: close"),
                id="repos-hint")
            yield NoSelectStatic(Text(""), id="repos-error")

    def repos_text(self) -> str:
        """One line per repository: the name the queue knows it by, its path."""
        repos = self.project.get("repos")
        if not isinstance(repos, list) or not repos:
            return "%s  %s  (the project's own repository)" % (
                self.project.get("name") or "?",
                self.project.get("repo") or self.project.get("path") or "-")
        return "\n".join("%s  %s" % (repo.get("name") or "?", repo.get("path") or "-")
                         for repo in repos if isinstance(repo, dict))

    def _input_value(self, widget_id) -> str:
        try:
            return str(self.query_one(widget_id, Input).value or "").strip()
        except Exception:
            return ""

    def _set_error(self, text) -> None:
        try:
            self.query_one("#repos-error", Static).update(Text(_clean(text)))
        except Exception:
            pass

    def _set_note(self, text) -> None:
        try:
            self.query_one("#repos-error", Static).update(
                Text(_clean(text), style="yellow"))
        except Exception:
            pass

    def _set_list(self) -> None:
        try:
            self.query_one("#repos-list", Static).update(Text(self.repos_text()))
        except Exception:
            pass

    def _show_project(self, project) -> None:
        """Paint the project the server answered with, and confirm it."""
        project = dict(project or {})
        if project:
            self.project = project
            self._set_list()
        self._set_error("")
        self._busy = False

    async def on_input_submitted(self, event) -> None:
        input_id = getattr(getattr(event, "input", None), "id", None)
        if input_id == "repos-url":
            await self.action_add()
        elif input_id == "repos-remove":
            await self.action_remove()

    async def action_add(self) -> None:
        """Add the url typed in the add field to this project."""
        if self._busy:
            return
        url = self._input_value("#repos-url")
        if not url:
            self._set_error("error: a github url is required")
            return
        client = self.app.cockpit()
        if client is None:
            self._set_error(COCKPIT_NOT_CONFIGURED)
            return
        self._busy = True
        _spawn(self, self._add(client, url))

    async def action_remove(self) -> None:
        """Unlink the repository named in the remove field; keep its folder."""
        if self._busy:
            return
        repo = self._input_value("#repos-remove")
        if not repo:
            self._set_error("error: a repository name is required")
            return
        client = self.app.cockpit()
        if client is None:
            self._set_error(COCKPIT_NOT_CONFIGURED)
            return
        self._busy = True
        _spawn(self, self._remove(client, repo))

    async def _add(self, client, url) -> None:
        app = self.app
        name = str(self.project.get("name") or "")
        try:
            result = await asyncio.to_thread(client.add_project_repo, name, url)
        except CockpitError as exc:
            self._fail(app, _cockpit_error_message(exc))
            return
        except Exception as exc:
            self._fail(app, _clean(str(exc)))
            return
        done = dict((result or {}).get("project") or {})
        repo = dict((result or {}).get("repo") or {})
        warning = str((result or {}).get("warning") or "").strip()
        status = "repository %s added to %s" % (repo.get("name") or url, name)
        if warning:
            status = "%s - %s" % (status, warning)
        if not self.is_mounted or app.screen is not self:
            app._set_status(status)
            await self._refresh_app(app)
            return
        self._show_project(done)
        if warning:
            self._set_note("note: %s" % warning)
        app._set_status(status)
        await self._refresh_app(app)

    async def _remove(self, client, repo) -> None:
        app = self.app
        name = str(self.project.get("name") or "")
        try:
            done = await asyncio.to_thread(client.remove_project_repo, name, repo)
        except CockpitError as exc:
            self._fail(app, _cockpit_error_message(exc))
            return
        except Exception as exc:
            self._fail(app, _clean(str(exc)))
            return
        if not self.is_mounted or app.screen is not self:
            await self._refresh_app(app)
            return
        self._show_project(done)
        app._set_status("repository %s removed from %s (its folder is still on "
                        "disk)" % (repo, name))
        await self._refresh_app(app)

    async def _refresh_app(self, app) -> None:
        """Re-fetch the project list behind the screen (never pop it)."""
        try:
            await app._rebuild()
        except Exception:
            pass

    def _fail(self, app, message) -> None:
        self._busy = False
        if self.is_mounted:
            self._set_error("error: %s" % message)
        app._set_status("cockpit: %s" % message)

    def action_back(self) -> None:
        self.app.pop_screen()


def _format_delete_preview(preview) -> str:
    """Format a GET /v1/projects/{name}/delete-preview payload in plain words."""
    if not isinstance(preview, dict):
        return "could not load deletion preview"
    name = str(preview.get("project") or "?")
    local_host = str(preview.get("local_machine") or "this machine")
    will_del = preview.get("will_delete") or {}
    will_keep = preview.get("will_keep") or {}
    warnings = preview.get("warnings") or {}
    machines = preview.get("machines") or []

    lines = ["Delete project: %s" % _clean(name), ""]
    lines.append("WILL BE DELETED:")
    folders = will_del.get("folders") or []
    if folders:
        for f in folders:
            lines.append("  - folder: %s (%s)" % (
                _clean(f.get("name") or "?"), _clean(f.get("path") or "-")))
    else:
        lines.append("  - no fleet-owned folders on %s" % _clean(local_host))
    lines.append("  - fleet clones and work folders on every machine")
    q_entries = will_del.get("queue_entries") or []
    if q_entries:
        lines.append("  - queue registry: %s (no machine will download again)"
                     % _clean(", ".join(str(x) for x in q_entries)))
    conv_n = int(will_del.get("conversations") or 0)
    lines.append("  - chats: %d conversation(s)" % conv_n)
    if will_del.get("settings"):
        lines.append("  - per-project AI settings")

    lines.append("")
    lines.append("WILL NOT BE TOUCHED:")
    lines.append("  - GitHub remotes (never touched)")
    lines.append("  - your own folders outside fleet storage")
    for kf in (will_keep.get("folders") or []):
        lines.append("  - kept: %s (%s)" % (
            _clean(kf.get("name") or "?"), _clean(kf.get("reason") or "kept")))

    unpushed = warnings.get("unpushed_commits") or []
    unsaved = warnings.get("unsaved_changes") or []
    stashes = warnings.get("stashes") or []
    running = warnings.get("running_tasks") or []
    queued = warnings.get("queued_tasks") or []
    active_chats = warnings.get("active_chats") or []
    check_errors = warnings.get("check_errors") or []
    uninspected = warnings.get("uninspected_machines") or []
    lines.append("")
    if unpushed or unsaved or stashes or running or queued or active_chats or check_errors:
        lines.append("WARNINGS:")
        for cerr in check_errors:
            lines.append("  ! could not check: %s" % _clean(cerr))
        for u in unpushed:
            note = " (no remote)" if u.get("no_remote") else ""
            lines.append("  ! unpushed commits in %s: %d%s" % (
                _clean(u.get("repo") or "?"), int(u.get("count") or 0), note))
            for commit in (u.get("commits") or [])[:5]:
                lines.append("      %s" % _clean(commit))
        for s in unsaved:
            lines.append("  ! unsaved changes in %s: %d file(s)" % (
                _clean(s.get("repo") or "?"), int(s.get("count") or 0)))
            for f in (s.get("files") or [])[:5]:
                lines.append("      %s" % _clean(f))
        for st in stashes:
            lines.append("  ! git stashes in %s: %d" % (
                _clean(st.get("repo") or "?"), int(st.get("count") or 0)))
            for item in (st.get("stashes") or [])[:5]:
                lines.append("      %s" % _clean(item))
        if running:
            lines.append("  ! running tasks (%d):" % len(running))
            for t in running[:5]:
                lines.append("      %s [%s]" % (
                    _clean(t.get("name") or t.get("id") or "?"),
                    _clean(t.get("status") or "?")))
        if queued:
            lines.append("  ! queued tasks (%d): will be cancelled" % len(queued))
        if active_chats:
            lines.append("  ! active chats (%d): will be stopped" % len(active_chats))
    else:
        lines.append("WARNINGS: none on %s (no unpushed commits, unsaved changes, or running tasks)"
                     % _clean(local_host))
    if uninspected:
        lines.append("  note: local files on %s were not inspected for unpushed/unsaved work"
                     % _clean(", ".join(str(m) for m in uninspected)))

    lines.append("")
    lines.append("MACHINES:")
    if machines:
        for m in machines:
            mname = _clean(m.get("machine") or "?")
            if m.get("online"):
                lines.append("  - %s: online (will delete now)" % mname)
            else:
                lines.append("  - %s: offline (will delete when back online)" % mname)
    else:
        lines.append("  - local machine only")
    return "\n".join(lines)


def _format_deletion_result(result, deletion=None) -> str:
    """Format per-machine deletion status after confirming deletion."""
    doc = deletion if isinstance(deletion, dict) else (result or {}).get("deletion") or {}
    name = str(doc.get("project") or (result or {}).get("project") or "?")
    machines = doc.get("machines") or {}
    lines = ["Project %s deleted." % _clean(name), ""]
    if isinstance(result, dict):
        convs = result.get("deleted_conversations") or []
        removed = result.get("removed_folders") or []
        kept = result.get("kept_folders") or []
        lines.append("Cockpit: removed %d folder(s), %d chat(s)%s." % (
            len(removed),
            len(convs),
            ", settings" if result.get("removed_settings") else "",
        ))
        for kf in kept:
            lines.append("Kept: %s (%s)" % (
                _clean(kf.get("name") or "?"), _clean(kf.get("reason") or "kept")))
        lines.append("")
    lines.append("PER-MACHINE STATUS:")
    pending_count = 0
    error_count = 0
    for mname in sorted(machines):
        info = machines.get(mname) or {}
        st = str(info.get("status") or "pending")
        detail = str(info.get("detail") or "").strip()
        if st == "done":
            suffix = " (%s)" % _clean(detail) if detail else ""
            lines.append("  [done]    %s%s" % (_clean(mname), suffix))
        elif st == "error":
            error_count += 1
            suffix = " (%s)" % _clean(detail) if detail else ""
            lines.append("  [error]   %s%s" % (_clean(mname), suffix))
        else:
            pending_count += 1
            lines.append("  [pending] %s (waiting for machine to sync / come back online)"
                         % _clean(mname))
    if not machines:
        lines.append("  [done]    local machine")
    lines.append("")
    if error_count and pending_count:
        lines.append("%d machine(s) had errors and %d still pending."
                     % (error_count, pending_count))
    elif error_count:
        lines.append("%d machine(s) reported deletion errors (runners retry automatically)."
                     % error_count)
    elif pending_count:
        lines.append("%d machine(s) still pending. Offline machines delete automatically when back online."
                     % pending_count)
    else:
        lines.append("All machines confirmed gone.")
    return "\n".join(lines)


class DeleteProjectScreen(Screen):
    """``D``: preview and permanently delete a fleet project across every machine.

    Shows everything that will be removed, everything kept (GitHub, user
    folders, shared repos), and any unpushed commits, unsaved changes, or
    running tasks. Requires typing the exact project name to confirm, then
    shows per-machine completion status (and live-polls while any machine is
    still pending).
    """

    CSS = """
    DeleteProjectScreen { layout: vertical; }
    #delete-root { height: 1fr; padding: 1 2; }
    #delete-title { height: 1; text-style: bold; }
    #delete-scroll { height: 1fr; border: solid $surface-lighten-2; padding: 0 1; }
    #delete-body { height: auto; }
    #delete-confirm { width: 1fr; height: 3; }
    #delete-hint { height: 1; color: $text-muted; }
    #delete-error { height: auto; max-height: 3; color: $error; }
    """

    BINDINGS = [Binding("escape", "back", "Close", show=False)]

    def __init__(self, project_name=None, pending_deletions=None, **kwargs):
        super().__init__(**kwargs)
        self.project_name = str(project_name or "").strip()
        self.pending_deletions = list(pending_deletions or [])
        self._preview = None
        self._preview_loaded = False
        self._result = None
        self._deletion_id = None
        self._busy = False
        self._done = False
        self._poll_timer = None

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-root"):
            title = (
                "Delete project: %s" % _clean(self.project_name)
                if self.project_name
                else "Pending project deletions"
            )
            yield NoSelectStatic(Text(title), id="delete-title")
            with VerticalScroll(id="delete-scroll"):
                yield NoSelectStatic(Text("loading..."), id="delete-body")
            if self.project_name:
                yield Input(
                    placeholder="type %s to confirm delete" % self.project_name,
                    id="delete-confirm",
                    disabled=True,
                )
                yield NoSelectStatic(
                    Text("loading preview...   esc: cancel"),
                    id="delete-hint",
                )
            else:
                yield Input(
                    placeholder="machine to dismiss (or 'retry <machine>')",
                    id="delete-dismiss",
                )
                yield NoSelectStatic(
                    Text("type a retired/errored machine name + enter to dismiss (or 'retry <name>')   esc: close"),
                    id="delete-hint",
                )
            yield NoSelectStatic(Text(""), id="delete-error")

    async def on_mount(self) -> None:
        if not self.project_name:
            self._render_pending_list(self.pending_deletions)
            self._poll_timer = self.set_interval(2.0, self._poll_pending)
            return
        self._busy = True
        _spawn(self, self._load_preview())

    def on_unmount(self) -> None:
        if self._poll_timer is not None:
            try:
                self._poll_timer.stop()
            except Exception:
                pass
            self._poll_timer = None

    def _set_body(self, text) -> None:
        try:
            self.query_one("#delete-body", Static).update(Text(str(text or "")))
        except Exception:
            pass

    def _set_error(self, text) -> None:
        try:
            self.query_one("#delete-error", Static).update(Text(_clean(text)))
        except Exception:
            pass

    def _set_hint(self, text) -> None:
        try:
            self.query_one("#delete-hint", Static).update(Text(_clean(text)))
        except Exception:
            pass

    def _render_pending_list(self, deletions) -> None:
        pending = []
        for d in (deletions or ()):
            machines = (d or {}).get("machines") or {}
            if any((info or {}).get("status") in ("pending", "error") for info in machines.values()):
                pending.append(d)
        if not pending:
            self._set_body("No pending project deletions. All machines are up to date.")
            return
        lines = ["Projects waiting for offline or errored machines to finish deleting:", ""]
        for d in pending:
            lines.append(_format_deletion_result(None, deletion=d))
            lines.append("-" * 40)
        self._set_body("\n".join(lines))

    async def _load_preview(self) -> None:
        client = self.app.cockpit()
        if client is None or not hasattr(client, "preview_delete_project"):
            self._busy = False
            self._preview_loaded = False
            self._set_body("cockpit delete-project is not configured")
            self._set_error(COCKPIT_NOT_CONFIGURED)
            self._set_hint("preview failed — deletion is disabled   esc: close")
            return
        try:
            preview = await asyncio.to_thread(
                client.preview_delete_project, self.project_name
            )
        except CockpitError as exc:
            self._busy = False
            self._preview_loaded = False
            msg = _cockpit_error_message(exc)
            self._set_body("could not load preview: %s" % msg)
            self._set_error("error: %s" % msg)
            self._set_hint("preview failed — deletion is disabled   esc: close")
            return
        except Exception as exc:
            self._busy = False
            self._preview_loaded = False
            self._set_body("could not load preview: %s" % _clean(str(exc)))
            self._set_error("error: %s" % _clean(str(exc)))
            self._set_hint("preview failed — deletion is disabled   esc: close")
            return
        self._preview = preview if isinstance(preview, dict) else {}
        self._preview_loaded = True
        self._busy = False
        if not self.is_mounted:
            return
        self._set_body(_format_delete_preview(self._preview))
        self._set_hint("type the exact project name and press enter to delete   esc: cancel")
        try:
            inp = self.query_one("#delete-confirm", Input)
            inp.disabled = False
            inp.focus()
        except Exception:
            pass

    async def on_input_submitted(self, event) -> None:
        input_id = getattr(getattr(event, "input", None), "id", None)
        if input_id == "delete-dismiss":
            await self._submit_dismiss(str(getattr(event, "value", "") or "").strip())
            return
        if input_id != "delete-confirm":
            return
        if self._busy or self._done:
            return
        if not self._preview_loaded:
            self._set_error("cannot delete until the preview loads successfully")
            return
        typed = str(getattr(event, "value", "") or "").strip()
        if typed != self.project_name:
            self._set_error(
                "type the exact project name (%s) to confirm" % self.project_name
            )
            return
        client = self.app.cockpit()
        if client is None or not hasattr(client, "delete_project"):
            self._set_error(COCKPIT_NOT_CONFIGURED)
            return
        self._busy = True
        self._set_error("")
        self._set_hint("deleting %s across the fleet..." % self.project_name)
        try:
            self.query_one("#delete-confirm", Input).disabled = True
        except Exception:
            pass
        _spawn(self, self._run_delete(client, typed))

    async def _submit_dismiss(self, raw) -> None:
        if self._busy or not raw:
            return
        parts = raw.split()
        if len(parts) == 2 and parts[0].lower() == "retry":
            action, machine = "retry", parts[1]
        elif len(parts) == 1:
            action, machine = "dismiss", parts[0]
        else:
            self._set_error("enter a machine name or 'retry <machine>'")
            return
        client = self.app.cockpit()
        if client is None or not hasattr(client, "dismiss_project_deletion"):
            self._set_error(COCKPIT_NOT_CONFIGURED)
            return
        targets = []
        for d in (self.pending_deletions or ()):
            m = (d.get("machines") or {}).get(machine)
            if isinstance(m, dict) and m.get("status") in ("pending", "error"):
                targets.append(str(d.get("id") or ""))
        if not targets:
            self._set_error("no pending/error deletion found for machine %s" % machine)
            return
        self._busy = True
        self._set_error("")
        _spawn(self, self._run_dismiss(client, targets, machine, action))

    async def _run_dismiss(self, client, del_ids, machine, action) -> None:
        try:
            for did in del_ids:
                await asyncio.to_thread(
                    client.dismiss_project_deletion, did, machine, action=action
                )
            deletions = await asyncio.to_thread(client.project_deletions)
        except Exception as exc:
            self._busy = False
            if self.is_mounted:
                self._set_error("error: %s" % _clean(str(exc)))
            return
        self._busy = False
        self.pending_deletions = list(deletions or [])
        if self.is_mounted:
            self._render_pending_list(self.pending_deletions)
            try:
                self.query_one("#delete-dismiss", Input).value = ""
            except Exception:
                pass
        try:
            await self.app._rebuild()
        except Exception:
            pass

    async def _run_delete(self, client, typed) -> None:
        app = self.app
        try:
            result = await asyncio.to_thread(
                client.delete_project, self.project_name, typed
            )
        except CockpitError as exc:
            self._busy = False
            msg = _cockpit_error_message(exc)
            if self.is_mounted:
                try:
                    self.query_one("#delete-confirm", Input).disabled = False
                except Exception:
                    pass
                self._set_error("error: %s" % msg)
                self._set_hint("type the exact project name and press enter to delete   esc: cancel")
            app._set_status("delete failed: %s" % msg)
            return
        except Exception as exc:
            self._busy = False
            msg = _clean(str(exc))
            if self.is_mounted:
                try:
                    self.query_one("#delete-confirm", Input).disabled = False
                except Exception:
                    pass
                self._set_error("error: %s" % msg)
            app._set_status("delete failed: %s" % msg)
            return

        self._busy = False
        self._done = True
        self._result = result if isinstance(result, dict) else {}
        deletion = self._result.get("deletion") or {}
        self._deletion_id = str(deletion.get("id") or "") or None
        if self.is_mounted:
            self._set_body(_format_deletion_result(self._result, deletion=deletion))
            self._set_hint("esc: close")
            machines = deletion.get("machines") or {}
            if any((m or {}).get("status") in ("pending", "error") for m in machines.values()):
                self._poll_timer = self.set_interval(1.5, self._poll_deletion)
        app._set_status("deleted project %s" % self.project_name)
        try:
            if app._active_project == self.project_name:
                await app.set_project(fleet_tui_model.ALL_PROJECT)
            await app._rebuild()
        except Exception:
            pass

    def _poll_deletion(self) -> None:
        if not self._deletion_id or not self.is_mounted:
            return
        _spawn(self, self._refresh_deletion())

    async def _refresh_deletion(self) -> None:
        client = self.app.cockpit()
        if client is None or not hasattr(client, "project_deletions"):
            return
        try:
            deletions = await asyncio.to_thread(client.project_deletions)
        except Exception:
            return
        for entry in (deletions or ()):
            if isinstance(entry, dict) and str(entry.get("id") or "") == self._deletion_id:
                if self.is_mounted:
                    self._set_body(_format_deletion_result(self._result, deletion=entry))
                machines = entry.get("machines") or {}
                if not any((m or {}).get("status") in ("pending", "error") for m in machines.values()):
                    if self._poll_timer is not None:
                        try:
                            self._poll_timer.stop()
                        except Exception:
                            pass
                        self._poll_timer = None
                break

    def _poll_pending(self) -> None:
        if not self.is_mounted:
            return
        _spawn(self, self._refresh_pending_list())

    async def _refresh_pending_list(self) -> None:
        client = self.app.cockpit()
        if client is None or not hasattr(client, "project_deletions"):
            return
        try:
            deletions = await asyncio.to_thread(client.project_deletions)
        except Exception:
            return
        if self.is_mounted:
            self.pending_deletions = list(deletions or [])
            self._render_pending_list(self.pending_deletions)

    def action_back(self) -> None:
        self.app.pop_screen()


class CopyButton(Button):
    """The compact ``copy`` button of one transcript message.

    It carries the message's exact raw text (every newline intact) so a press
    copies what the server stored, not the display-cleaned row. It never takes
    focus: copying a message must not pull the cursor out of the chat input.
    """

    #: A copy is a mouse affordance: the input keeps the keyboard.
    can_focus = False

    def __init__(self, text, **kwargs):
        super().__init__("copy", **kwargs)
        self.copy_text = str(text or "")
        self.add_class("chat-copy")


class CodeCopyButton(Button):
    """The ``copy`` button of one fenced code block of a Markdown reply.

    It carries only that block's own code -- the lines between its fences, with
    neither the opening marker nor the language tag -- so a press copies the
    snippet and never the whole reply.  Unlike the message-level ``CopyButton``
    it takes focus, so one block can be copied from the keyboard as well as the
    mouse, and it reads ``Copied!`` for a beat so the press confirms itself in
    the row instead of only in the status line.
    """

    #: What the label reads right after a press.
    COPIED_LABEL = "Copied!"

    #: Seconds the confirmation stays before the button reads ``copy`` again.
    RESET_DELAY = 1.5

    def __init__(self, code, language="", **kwargs):
        super().__init__("copy", **kwargs)
        self.code_text = str(code or "")
        self.language = str(language or "").strip()
        self.add_class("code-copy")

    def mark_copied(self) -> None:
        """Confirm this press on the button, then go back to ``copy``."""
        try:
            self.label = self.COPIED_LABEL
        except Exception:
            return
        self.add_class("copied")
        try:
            self.set_timer(self.RESET_DELAY, self.clear_copied)
        except Exception:
            # No running app (or a stopped timer loop): the label simply stays.
            pass

    def clear_copied(self) -> None:
        """Put the label back; a button that already left the DOM stays gone."""
        if not self.is_mounted:
            return
        self.remove_class("copied")
        try:
            self.label = "copy"
        except Exception:
            pass


class ChatCodeFence(MarkdownFence):
    """One fenced code block of a Markdown reply, with its own copy button.

    Textual paints a fence as a ``Label`` holding the highlighted code; the
    button is painted under that label, so every block -- tagged with a language
    or bare, the first of a reply or the fifth -- owns exactly one button wired
    to its own ``code``.  A block still arriving is repainted by
    ``ChatMarkdown.set_markdown``, which takes every block down and mounts the
    new ones, so a streamed reply never keeps a stale button or grows a second
    one.
    """

    def compose(self) -> ComposeResult:
        yield from super().compose()
        yield CodeCopyButton(self.code, self.lexer)


class ChatMarkdown(Markdown):
    """One boss reply painted as Markdown instead of as its own source.

    Headings, bold and italic text, links, inline code, fenced code blocks,
    quotes, bullet and numbered lists and GFM tables are laid out by Textual's
    ``Markdown`` widget, so a reply reads as the document the model wrote
    rather than as the syntax that produced it. The reply travels with the
    widget (``raw_source`` as it arrived, ``source`` as it is parsed) and a
    reply that is still arriving is repainted in place with ``set_markdown``: a
    half-written table or an unclosed fence is made safe by
    ``fleet_tui_model.stabilize_markdown`` before it is parsed, so a partial
    update paints the rows it already has and never raises.

    Links are painted but never opened: the chat input keeps the keyboard and
    a press on a label must not launch a browser mid-conversation.

    A fenced code block is painted by ``ChatCodeFence`` instead of Textual's
    own fence, so each block carries its own copy button: a reply with three
    snippets offers three buttons, each wired to the code of its own block.
    Everything else -- headings, tables, lists, quotes, paragraphs -- is the
    stock block, so non-code Markdown renders exactly as before.
    """

    ALLOW_SELECT = False

    def get_block_class(self, block_name):
        """The block widget for one token: a fence gets a copy button.

        Textual builds every block through this hook, so overriding it is how a
        fenced code block (``fence``) and an indented code block
        (``code_block``) pick up ``ChatCodeFence`` without changing anything
        else about the document.
        """
        if block_name in ("fence", "code_block"):
            return ChatCodeFence
        return super().get_block_class(block_name)

    def __init__(self, text, **kwargs):
        source = fleet_tui_model.stabilize_markdown(_clean(text))
        super().__init__(source, open_links=False, **kwargs)
        #: The source the widget was built (or last repainted) from, so a
        #: repeated ``set_markdown`` of the same text is a no-op.
        self._painted = source
        self.raw_source = _clean(text)

    def set_markdown(self, text) -> None:
        """Repaint this reply from ``text``: the streaming update path.

        The text goes through ``_clean`` first, like every other row: a reply
        that carried an escape sequence must not hand one to the terminal
        through the parser instead of through ``Text``. A repaint that would
        parse to the same source is dropped, so a caller may hand over a
        growing string on every chunk. Before the widget is mounted ``update``
        has no app to ask for a theme: the exception is swallowed there and the
        source read at mount time is the one painted.
        """
        self.raw_source = _clean(text)
        source = fleet_tui_model.stabilize_markdown(self.raw_source)
        if source == self._painted:
            return
        self._painted = source
        try:
            self.update(source)
        except Exception:
            pass


class ChatMessage(Horizontal):
    """One transcript message: its text plus that message's own copy button.

    A boss reply whose text carries Markdown (a heading, a table, a list, an
    emphasis, a fenced block) is painted by ``ChatMarkdown``; everything else
    -- the human's own ``You: ...`` row, a system marker, a stopped turn, a
    plain one-line answer -- keeps the ``Static`` it always had, so those rows
    stay visually distinct and a plain sentence is never reformatted.
    """

    def __init__(self, text, style=None, raw="", markdown=False, **kwargs):
        super().__init__(**kwargs)
        self.row_text = str(text or "")
        self.row_style = style
        self.copy_text = str(raw or "")
        # A styled row is a role marker (the human's own line, a system
        # notice, a stopped turn): it is never the boss's Markdown reply.
        self.markdown = bool(markdown) and style is None
        self.add_class("chat-block")

    def compose(self) -> ComposeResult:
        if self.markdown:
            yield ChatMarkdown(self.copy_text or self.row_text,
                               classes="chat-msg chat-md")
        else:
            yield NoSelectStatic(
                Text(_clean(self.row_text), style=self.row_style),
                classes="chat-msg")
        yield CopyButton(self.copy_text)

    def set_text(self, text, style=None, raw=None) -> None:
        """Repaint this message from ``text``: the incremental update path.

        A reply that is still arriving grows here instead of being remounted,
        so the transcript keeps one block -- and one copy button -- per
        message. Partial Markdown is closed before it is parsed (see
        ``ChatMarkdown.set_markdown``), so an update mid-stream never raises.
        """
        self.row_text = str(text or "")
        if style is not None:
            self.row_style = style
        md_source = str(raw) if raw is not None else self.row_text
        if raw is not None:
            self.copy_text = str(raw)
        elif self.markdown:
            self.copy_text = self.row_text
        updated_body = False
        for child in list(self.children):
            if isinstance(child, CopyButton):
                if raw is not None or self.markdown:
                    child.copy_text = self.copy_text
                continue
            if updated_body:
                continue
            if isinstance(child, ChatMarkdown):
                child.set_markdown(md_source)
                updated_body = True
            elif isinstance(child, Static):
                try:
                    child.update(Text(_clean(self.row_text),
                                      style=self.row_style))
                except Exception:
                    pass
                updated_body = True


def _confirm_summary_text(confirm):
    """The plain-words action of a pending confirm, never an empty line.

    Every place that shows or announces a confirmation (the card, the chat
    status line, the answer's own line) reads it through here, so none of them
    can degrade into a bare ``y to go ahead, n to cancel`` that never says what
    is being asked. The fallback is only for a server answer that really
    carries no summary at all.
    """
    text = ""
    if isinstance(confirm, dict):
        text = _clean(str(confirm.get("summary") or "")).strip()
    return text or "an admin action"


class ConfirmCard(Vertical):
    """The plain-words card of one risky admin action (the boss conversation).

    It sits in the chat log, above the live ``thinking...`` line: one
    plain-words sentence, then ``[y] Go ahead`` and ``[n] Cancel`` as real
    buttons. The bare keys ``y``/``n`` work too, but only while the chat input
    is empty -- see ``ChatScreen.handle_confirm_key`` -- so typing a message
    that happens to start with "y" still types. Since the pending card lives on
    the server, leaving the chat and coming back shows the same card again.
    """

    def __init__(self, confirm, **kwargs):
        super().__init__(**kwargs)
        self.confirm = dict(confirm or {})
        self.add_class("chat-confirm")

    def summary(self):
        """The one plain-words line the human reads before deciding."""
        return _confirm_summary_text(self.confirm)

    def compose(self) -> ComposeResult:
        yield NoSelectStatic(
            Text("confirm: %s" % self.summary(), style="bold"),
            classes="chat-confirm-summary")
        with Horizontal(classes="chat-confirm-buttons"):
            # The brackets are escaped for Content's markup parser, so the
            # button really reads "[y] Go ahead" and not "Go ahead".
            go = Button("\\[y] Go ahead", id="confirm-approve")
            cancel = Button("\\[n] Cancel", id="confirm-cancel")
            # Never take focus: the chat input keeps the keyboard, so y/n and
            # typing keep working while the card is up.
            go.can_focus = False
            cancel.can_focus = False
            yield go
            yield cancel
        yield NoSelectStatic(Text("[y] go ahead   [n] cancel"), classes="chat-confirm-hint")


class AgentLine(NoSelectStatic):
    """One clickable line of the chat's live agents panel.

    It carries the agent dict the server answered with, so a press opens
    exactly that agent's log; a finished agent is dimmed (the row keeps its
    place for the fade window before the server drops it).
    """

    class Pressed(Message):
        """A click on one agent line (the agent it belongs to travels with it)."""

        def __init__(self, agent):
            self.agent = dict(agent or {})
            super().__init__()

    def __init__(self, text, agent, dim=False, **kwargs):
        super().__init__(Text(_clean(text), style="dim" if dim else ""), **kwargs)
        self.agent = dict(agent or {})
        self.add_class("chat-agent")
        if dim:
            self.add_class("chat-agent-done")

    def on_click(self, event) -> None:
        event.stop()
        self.post_message(self.Pressed(self.agent))


class StopConfirmRow(Vertical):
    """The ctrl+x confirmation: one calm question and two buttons.

    It is only ever mounted for a turn that is really running: an idle chat
    answers ctrl+x with nothing at all, so there is never a confirmation asking
    to stop work that does not exist. ``y``/``n`` and the two buttons are the
    same two answers.
    """

    def compose(self) -> ComposeResult:
        yield NoSelectStatic(Text("stop the boss's current turn?"),
                             classes="stop-confirm-text")
        with Horizontal(classes="stop-confirm-buttons"):
            yield Button("stop turn", id="stop-yes", variant="warning")
            yield Button("keep working", id="stop-no")


def _queue_int(value, fallback=0):
    """``value`` as an int, falling back instead of raising on bad input."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(fallback)


class QueuedMessageRow(Horizontal):
    """One waiting message: its place in the line, its text and two actions.

    ``edit`` loads the message into the chat input (and turns into ``save``
    while it is there); ``cancel`` drops it. Neither button takes focus: the
    chat input keeps the keyboard, so the ctrl+o/ctrl+g shortcuts and typing
    keep working while the strip is up. Both carry the message's slot id, so a
    press always names the one message it was painted for -- an edit or a
    cancel that arrives after that message went out is recognised as stale
    instead of hitting whichever message sits at that spot by then.
    """

    def __init__(self, item, position=1, width=0, ascii_only=False, **kwargs):
        super().__init__(**kwargs)
        self.item = dict(item or {})
        self.position = max(1, _queue_int(position, 1))
        self.width = max(0, _queue_int(width, 0))
        self.ascii_only = bool(ascii_only)
        self.signature = self._signature()
        self.add_class("chat-queued-row")
        if self.item.get("editing"):
            self.add_class("editing")

    def item_id(self):
        """The slot id of the message this row stands for."""
        return self.item.get("id")

    def _signature(self):
        """What this row currently paints (a repaint that changes nothing is free)."""
        return (self.position, bool(self.item.get("editing")),
                str(self.item.get("text") or ""), self.width)

    def _line_text(self):
        return fleet_tui_model.chat_queue_row_text(
            self.item, self.position, self.width, self.ascii_only)

    def compose(self) -> ComposeResult:
        yield NoSelectStatic(Text(self._line_text()), classes="chat-queued-text")
        editing = bool(self.item.get("editing"))
        edit = Button("save" if editing else "edit", classes="chat-queued-edit")
        edit.can_focus = False
        edit.queue_action = "edit"
        edit.queue_item_id = self.item.get("id")
        cancel = Button("cancel", classes="chat-queued-cancel")
        cancel.can_focus = False
        cancel.queue_action = "cancel"
        cancel.queue_item_id = self.item.get("id")
        yield edit
        yield cancel

    def update_row(self, item, position=1, width=0, ascii_only=False) -> None:
        """Repaint this row in place (never remounts, so the line keeps its order)."""
        self.item = dict(item or {})
        self.position = max(1, _queue_int(position, 1))
        self.width = max(0, _queue_int(width, 0))
        self.ascii_only = bool(ascii_only)
        editing = bool(self.item.get("editing"))
        try:
            self.set_class(editing, "editing")
        except Exception:
            pass
        signature = self._signature()
        if signature == self.signature:
            return
        try:
            self.query_one(".chat-queued-text", NoSelectStatic).update(
                Text(self._line_text()))
            for button in self.query(Button):
                button.queue_item_id = self.item.get("id")
                if "chat-queued-edit" in getattr(button, "classes", set()):
                    button.label = "save" if editing else "edit"
        except Exception:
            # Not composed yet: the compose above paints the same text, and the
            # next paint tries again.
            return
        self.signature = signature


class QueuedPanel(Vertical):
    """The ``queued`` strip between the transcript and the input.

    It says ``queued``, how many messages wait and, on each row, that
    message's place in the line, so what was typed mid-turn is visibly waiting
    rather than sent, dropped or reordered. It collapses to nothing the moment
    the queue is empty, so an idle chat keeps the transcript's room.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.add_class("chat-queued-panel")
        # Hidden until a message really is queued: no empty frame is painted.
        self.display = False

    def compose(self) -> ComposeResult:
        yield NoSelectStatic(Text(""), classes="chat-queued-heading")
        yield Vertical(classes="chat-queued-rows")


def _update_no_layout(widget, renderable) -> None:
    """Update a fixed-height Static without triggering a layout pass."""
    try:
        widget.update(renderable, layout=False)
    except TypeError:
        widget.update(renderable)


def _agent_row_key(row):
    """What makes one agents-panel row that row, apart from its ticking text.

    A running line says ``12s`` and a second later ``13s``: the words change on
    every poll while the row itself is the same row. The key names the row, so
    a paint can tell "this line said something new" from "this is another
    line", and repaint the first without ever unmounting it.
    """
    if row.get("agent") is None:
        return ("note", str(row.get("id") or ""), str(row.get("text") or ""))
    return ("agent", str(row.get("id") or ""))


def _agent_row(row, index):
    """One freshly mounted agents-panel row, in the place its index names."""
    if row["agent"] is None:
        line = NoSelectStatic(Text(row["text"]), classes="agents-note",
                              id="agents-note-%d" % index)
    else:
        line = AgentLine(row["text"], row["agent"], dim=row["dim"],
                         id="agent-%d" % index)
    line._agent_row_key = _agent_row_key(row)
    line._agent_row_text = row["text"]
    return line


def _repaint_agent_row(line, row) -> None:
    """Give a mounted panel row the words it says now, without remounting it.

    The row keeps its place, its widget identity (so a press landing during a
    refresh still opens the agent it was aimed at) and its single line, and
    the update asks for no layout pass: nothing above or below it moves.
    """
    line._agent_row_key = _agent_row_key(row)
    if getattr(line, "_agent_row_text", None) == row["text"]:
        return
    if isinstance(line, AgentLine):
        line.agent = dict(row["agent"] or {})
        try:
            line.set_class(bool(row["dim"]), "chat-agent-done")
        except Exception:
            pass
        text = Text(_clean(row["text"]), style="dim" if row["dim"] else "")
    else:
        text = Text(_clean(row["text"]))
    _update_no_layout(line, text)
    line._agent_row_text = row["text"]


class ChatLog(VerticalScroll):
    """Scrollable transcript container that notifies ``ChatScreen`` on scroll.

    Watching ``scroll_y`` keeps auto-follow accurate (scrolling up to read
    never snaps back to the bottom) and triggers lazy loading of older
    messages when the viewport reaches the top. Scroll-up gestures at the top
    (including when ``max_scroll_y == 0`` in a very tall terminal) also load
    older messages so history is always reachable.
    """

    def _notify_top_scroll_up(self) -> bool:
        screen = getattr(self, "screen", None)
        handler = getattr(screen, "_on_chat_log_scroll_up_at_top", None)
        if callable(handler):
            return bool(handler())
        return False

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        parent_watch = getattr(super(), "watch_scroll_y", None)
        if callable(parent_watch):
            parent_watch(old_value, new_value)
        screen = getattr(self, "screen", None)
        handler = getattr(screen, "_on_chat_log_scroll", None)
        if callable(handler):
            handler(old_value, new_value)

    def _on_mouse_scroll_up(self, event) -> None:
        if (float(getattr(self, "scroll_y", 0.0) or 0.0)
                <= ChatScreen.SCROLL_LOAD_THRESHOLD
                and self._notify_top_scroll_up()):
            try:
                event.stop()
            except Exception:
                pass
            return
        parent = getattr(super(), "_on_mouse_scroll_up", None)
        if callable(parent):
            parent(event)

    def action_scroll_up(self) -> None:
        if (float(getattr(self, "scroll_y", 0.0) or 0.0)
                <= ChatScreen.SCROLL_LOAD_THRESHOLD
                and self._notify_top_scroll_up()):
            return
        parent = getattr(super(), "action_scroll_up", None)
        if callable(parent):
            parent()

    def action_page_up(self) -> None:
        if (float(getattr(self, "scroll_y", 0.0) or 0.0)
                <= ChatScreen.SCROLL_LOAD_THRESHOLD
                and self._notify_top_scroll_up()):
            return
        parent = getattr(super(), "action_page_up", None)
        if callable(parent):
            parent()

    def action_scroll_home(self) -> None:
        if (float(getattr(self, "scroll_y", 0.0) or 0.0)
                <= ChatScreen.SCROLL_LOAD_THRESHOLD
                and self._notify_top_scroll_up()):
            return
        parent = getattr(super(), "action_scroll_home", None)
        if callable(parent):
            parent()


class ChatScreen(Screen):
    """One conversation: the transcript plus a multi-line input.

    Every ``CockpitClient`` call goes through ``asyncio.to_thread`` so the
    event loop never blocks.  ``esc`` pops back to the conversation list
    (which reloads); the transcript itself is always re-fetched on mount.

    A message is sent asynchronously (202) and the screen then polls
    ``GET /v1/conversations/{id}``: the server reports the live turn, so a
    ``thinking... (step N)`` line keeps counting even for a long multi-step
    answer, and it is still there when the user leaves the screen and comes
    back (the poll starts again from the server's own state).
    """

    CSS = """
    ChatScreen { layout: vertical; }
    #chat-header { height: 1; padding: 0 1; }
    #chat-title { width: 1fr; height: 1; text-style: bold; }
    #chat-model { width: auto; height: 1; padding: 0 2; color: $text-muted; text-style: dim; }
    #chat-badge { width: auto; height: 1; padding: 0 1; }
    #chat-badge.working { color: $warning; text-style: bold; }
    #chat-badge.waiting { color: $warning; text-style: bold; }
    #chat-badge.idle { color: $text-muted; text-style: dim; }
    #chat-keys { width: auto; height: 1; text-align: right; color: $text-muted; }
    #chat-usage { height: 1; padding: 0 1; color: $text-muted; }
    #chat-agents { height: auto; max-height: 6; padding: 0 1; margin: 0 1 1 1; border: round $panel; }
    #agents-heading { height: 1; color: $text-muted; text-style: bold; }
    #agents-lines { height: auto; }
    .agents-note { height: 1; color: $text-muted; text-style: dim; }
    .chat-agent { width: 1fr; height: 1; padding: 0; border: none; background: $surface; text-align: left; }
    .chat-agent:hover { background: $boost; }
    .chat-agent-done { color: $text-muted; text-style: dim; }
    #chat-log { height: 1fr; padding: 0 1; }
    #chat-thinking { height: 1; padding: 0 1; color: $text-muted; text-style: dim italic; }
    #chat-queue { height: auto; max-height: 8; padding: 0 1; margin: 0 1; border: round $panel; }
    .chat-queued-heading { height: 1; color: $text-muted; text-style: bold; }
    .chat-queued-rows { height: auto; }
    .chat-queued-row { height: 1; width: 1fr; }
    .chat-queued-text { width: 1fr; height: 1; }
    .chat-queued-edit, .chat-queued-cancel { width: auto; min-width: 6; height: 1; padding: 0 1; border: none; background: $surface; color: $text-muted; }
    .chat-queued-edit:hover, .chat-queued-cancel:hover { background: $boost; }
    .chat-queued-row.editing .chat-queued-text { color: $warning; }
    #chat-status { height: 1; padding: 0 1; color: $text-muted; }
    #stop-confirm { width: 1fr; height: auto; border: round $warning; padding: 0 1; margin: 0 0 1 0; }
    .stop-confirm-text { width: 1fr; height: auto; }
    .stop-confirm-buttons { height: 3; }
    .chat-block { width: 1fr; height: auto; }
    .chat-msg { width: 1fr; height: auto; }
    .chat-msg.queued { color: $text-muted; text-style: dim; }
    /* A Markdown reply: compact blocks, and headings that start at the left
       margin like the rest of the transcript instead of centred like a
       document's own title page. The child combinator keeps an item's own
       paragraph tight, so a list stays a list and not a stack of paragraphs. */
    .chat-md { width: 1fr; height: auto; }
    ChatMarkdown { padding: 0; }
    ChatMarkdown > MarkdownHeader { content-align: left top; margin: 0 0 1 0; }
    ChatMarkdown > MarkdownParagraph { margin: 0 0 1 0; }
    ChatMarkdown > MarkdownBlockQuote { margin: 0 0 1 0; }
    ChatMarkdown > MarkdownFence { margin: 0 0 1 0; }
    ChatMarkdown > MarkdownTable { margin: 0 0 1 0; }
    ChatMarkdown > MarkdownBulletList { margin: 0 0 1 0; }
    ChatMarkdown > MarkdownOrderedList { margin: 0 0 1 0; }
    ChatMarkdown MarkdownListItem { margin: 0; }
    ChatMarkdown MarkdownBlockQuote > BlockQuote { margin: 0 0 0 1; }
    ChatMarkdown MarkdownFence > Label { padding: 0 1; }
    .chat-copy { width: 8; min-width: 8; height: 1; padding: 0; border: none; color: $text-muted; background: $surface; }
    .chat-copy:hover { background: $boost; }
    /* A fenced code block's own copy button: under the block it belongs to,
       compact enough to sit inside the fence, and it confirms the press on
       itself ("Copied!") as well as in the status line. */
    ChatCodeFence > .code-copy { width: auto; min-width: 10; height: 1; padding: 0 1; border: none; background: $surface; color: $text-muted; }
    ChatCodeFence > .code-copy:hover { background: $boost; color: $text; }
    ChatCodeFence > .code-copy:focus { background: $boost; color: $text; }
    ChatCodeFence > .code-copy.copied { background: $boost; color: $success; text-style: bold; }
    #chat-bar { height: auto; padding: 0 1; }
    /* The input owns its own rows (the widget asks for as many as its text
       needs, up to ~40% of the screen), so it carries no border: one row is
       one line of the message, and the send button matches it. */
    #chat-input { width: 1fr; height: 1; border: none; padding: 0 1; }
    #chat-send { width: auto; min-width: 8; height: 1; }
    #confirm-card { width: 1fr; height: auto; border: round $warning; padding: 0 1; margin: 0 0 1 0; }
    .chat-confirm-summary { width: 1fr; height: auto; }
    .chat-confirm-buttons { height: 3; }
    .chat-confirm-hint { width: 1fr; height: 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "back", "Back", show=False),
                # Stop the boss's running turn, after asking first: the same
                # key is a calm no-op while nothing runs.
                Binding("ctrl+x", "stop_turn", "Stop turn", show=False),
                # The queue: ctrl+o edits the oldest waiting message (and saves
                # the one already open), ctrl+g abandons that edit or drops the
                # message. Both are calm no-ops while nothing is queued. The
                # input hands them here, so none of them ever edits the text.
                Binding("ctrl+o", "edit_queued", "Edit queued", show=False),
                Binding("ctrl+g", "cancel_queued", "Cancel queued", show=False)]

    #: How often the screen asks the server for the live turn. One second is
    #: the contract of the cockpit API; tests set ``_poll_delay`` to 0.
    POLL_INTERVAL = 1.0

    #: How often a disconnected screen retries the cockpit while it is away.
    #: Short enough that a restart is followed within a second or two; tests
    #: set ``_reconnect_delay`` to 0 for a deterministic run.
    RECONNECT_INTERVAL = 1.0

    #: How often the working line ticks its spinner and elapsed time (twice a
    #: second is plenty; updating its fixed line skips layout completely).
    SPINNER_INTERVAL = 0.5

    #: How often the ``loading chat...`` / ``sending...`` spinner ticks.
    LOADING_INTERVAL = 0.5

    #: How many latest messages open initially; older ones load on scroll up.
    INITIAL_MESSAGE_WINDOW = 50

    #: How many older messages each scroll-up batch prepends.
    OLDER_MESSAGE_BATCH = 50

    #: Vertical scroll offset (in rows from the top) that triggers loading older
    #: messages.
    SCROLL_LOAD_THRESHOLD = 2

    #: The class the live ``thinking...`` row carries. Every path that
    #: repaints it (a spinner tick, a poll, a step change) finds that one row
    #: through this class, so a long turn can never grow a second line.
    THINKING_CLASS = "chat-thinking"

    #: The class the ``loading chat...`` row carries while the history is in
    #: flight: its own line, so a repaint of the transcript it waits for can
    #: never be mistaken for it (and the message rows around it stay messages).
    LOADING_CLASS = "chat-loading"

    def __init__(self, conversation=None, usage=None, context_window=None,
                 quotas=None, vibe_home=None, agent_clock=None,
                 agent_fade_seconds=None, queues=None, drafts=None, **kwargs):
        super().__init__(**kwargs)
        self.conversation = dict(conversation or {})
        self.conversation_id = str(self.conversation.get("id") or "")
        self._sending = False
        # Delay before the single retry after a 409 (busy); tests set it to 0.
        self._retry_delay = 1.0
        # Polling for a live turn: the timer, the pace and the row that shows
        # "thinking... (step N)".
        self._poll_delay = self.POLL_INTERVAL
        self._poll_timer = None
        # One poll in flight at a time: a slow one is never stacked.
        self._polling = False
        # A cockpit that restarted (an activation, a service restart) does not
        # end this chat: the screen says ``disconnected``, keeps the
        # transcript and the draft it already has, and one reconnect timer
        # retries until the cockpit answers, then repaints the whole
        # conversation so nothing that happened during the outage is lost.
        self._disconnected = False
        self._updating = False
        # The runners an activation that stood down for a busy one waits for:
        # the header badge names them ("waiting for worker1") instead of saying
        # a vague "working", and the screen keeps polling while it waits.
        self._activation_waiting_for = []
        self._updating_from_error = False
        self._updating_error_at = 0.0
        self._updating_retry_delay = 5.0
        self._reconnect_delay = self.RECONNECT_INTERVAL
        self._reconnect_timer = None
        # One reconnect fetch in flight at a time, like ``_polling``.
        self._reconnecting = False
        # The transcript row that says the cockpit is away (one row only,
        # never one per failed retry), and whether a transcript was ever
        # painted (so a repaint never races the first one).
        self._disconnected_row = None
        self._transcript_loaded = False
        # One transcript repaint at a time (see ``_render_data``): a reconnect,
        # a finished turn and a stop may all ask for one at once.
        self._render_lock = asyncio.Lock()
        self._thinking_row = None
        self._turn = None
        # The chat's own one-line status (copy confirmations, clipboard
        # errors): the app's status bar is behind this full-screen screen.
        self._chat_status_text = ""
        # The thin usage strip under the header. Every figure comes from a real
        # source only: the server's ``usage`` object (authoritative, so a remote
        # client needs no $VIBE_HOME of its own), then the conversation record,
        # then the transcript, then the vibe session files on this host.
        # ``usage``/``context_window``/``quotas`` are injectable overrides for
        # tests, and ``vibe_home`` overrides $VIBE_HOME for the local reads.
        self._usage_override = usage if isinstance(usage, dict) else None
        self._context_window_override = context_window
        self._quotas_override = quotas if isinstance(quotas, dict) else None
        self._vibe_home = vibe_home
        # The last ``usage`` object the server answered with ({} until one lands).
        self._usage_data = {}
        # The boss conversation's pending plain-words card: the id the server
        # knows, the widget it is painted in, the (id, summary) signature
        # that keeps a re-render from stacking a second copy, and the plain
        # words it asks about (the status line repeats them).
        self._confirm_id = None
        self._confirm_card = None
        self._confirm_signature = None
        self._confirm_summary = ""
        self._confirm_inflight = False
        self._messages = []
        self._message_widgets = []
        self._buffered_older = []
        self._loaded_offset = 0
        self._total_messages = 0
        self._has_older_messages = False
        self._loading_older = False
        self._follow_bottom = True
        self._suppress_scroll_watch = False
        self._scroll_end_gen = 0
        self._optimistic_user_row = None
        self._optimistic_user_text = ""
        self._retired_rows = []
        # The chat's live ``tasks: ...`` line: updated in place on every poll
        # so newly submitted jobs appear while the chat is still working and
        # finished tasks never stay stuck on ``writing``.
        self._tasks_row = None
        self._tasks_line_text = ""
        # The live agents panel: the agents of the last answer, the signature
        # of what is painted (so an unchanged panel is never remounted), the
        # fade window and the clock that measures it (both injectable for
        # tests), and whether this turn's transcript was already painted.
        self._agents = []
        self._agent_signature = None
        self._agents_rendering = False
        # The payload a paint that was already running did not see: the paint
        # loop re-runs for it, so an update is coalesced, never dropped.
        self._pending_agents = False
        # When each agent without a server-side ``finished_at`` was first seen
        # finished, so it still expires instead of keeping the poll alive.
        self._agent_seen = {}
        self._agent_fade_seconds = (fleet_tui_model.AGENT_FADE_SECONDS
                                    if agent_fade_seconds is None
                                    else float(agent_fade_seconds))
        self._agent_clock = agent_clock if agent_clock is not None else time.time
        self._turn_painted = False
        # A send in flight: the server may not have recorded the new turn yet,
        # so a poll that sees no turn must not read that as "it is over".
        self._awaiting_send = False
        # The turn this screen is following was seen live at least once: a poll
        # that then finds no turn is looking at a turn that really finished.
        self._turn_seen = False
        # The alive thinking line: the spinner's frame and the timer that moves
        # it, so elapsed time and the step count keep ticking between polls.
        self._spinner_index = 0
        self._spinner_timer = None
        # What this screen is waiting on the network for (``loading chat``,
        # ``sending``): the words, the row that says it in the log, the text
        # the status line was given, and the timer that moves the spinner. It
        # is its own line and its own timer, so the transcript it waits for is
        # never painted by it.
        self._loading_label = None
        self._loading_row = None
        self._loading_status_text = ""
        self._loading_index = 0
        self._loading_timer = None
        # Messages typed while this conversation is already running a turn.
        # They are the user's, so they stay here until their turn really runs
        # (a poll, a repaint and a rollover all leave them alone), and their
        # rows say ``queued`` until then. ``queues`` is the app's own store,
        # keyed by conversation id: leaving the chat and coming back finds the
        # same line still waiting, and two chats never share one.
        self._queue_stores = queues if isinstance(queues, dict) else {}
        self._queue_key = self.conversation_id
        if self._queue_key:
            self._queue = self._queue_stores.setdefault(self._queue_key, [])
        else:
            self._queue = []
        # The next slot id (never reused, so a late edit or cancel names the
        # message it was meant for), the item open in the input editor, the
        # draft that editor took the input from, and the mounted strip rows.
        self._queue_seq = 0
        self._queue_edit_id = None
        self._queue_edit_draft = ""
        self._queue_panel_rows = {}
        self._queue_heading_text = None
        # Server-side message queue state (persisted on worker1): when the
        # server reports ``queued_messages`` (or supports /queue), worker1 owns
        # the queue and dispatch so queued messages keep flowing when the Mac
        # is off and only run after the previous job really finishes.
        self._server_queue = False
        self._server_queue_unsupported = False
        self._job_state = {}
        # Renews worker1's edit-pause lease while a queued message stays open
        # in the input editor so a >2 minute edit never gets sent unedited.
        self._edit_lease_timer = None
        self._edit_lease_interval = 45.0
        self._server_edit_saving = False
        self._flushing_pending = False
        # The unsent text of every chat, keyed by conversation id: owned by the
        # app (like the queues), so Esc or another chat never loses a draft and
        # coming back restores it -- with the box's height and its counter.
        # Sending clears the chat's own draft and nothing else.
        self._draft_stores = drafts if isinstance(drafts, dict) else {}
        self._draft_key = self.conversation_id
        self._draft_text = str(self._draft_stores.get(self._draft_key) or "")
        # The ``stop this turn?`` row behind ctrl+x: the widget and whether its
        # request is already in flight (one press is one request).
        self._stop_confirm = None
        self._stop_inflight = False
        # Whether this screen already told the server it is being watched, so
        # the clear on the way out is sent only when it makes sense.
        self._viewing_reported = False
        # A paste that arrived before the input box existed (or while it could
        # not take text): held here and put in the box the moment it can, so a
        # paste is never dropped because of where the focus happened to be.
        self._pending_paste = ""

    def compose(self) -> ComposeResult:
        with Horizontal(id="chat-header"):
            yield NoSelectStatic(Text(""), id="chat-title")
            # The model the conversation's session is pinned to, small and dim
            # beside the title (the server always answers a model name).
            yield NoSelectStatic(Text(""), id="chat-model")
            # ``working`` while a turn runs here, ``idle`` otherwise: the one
            # word that answers "is the boss busy?" without reading the log.
            yield NoSelectStatic(Text(""), id="chat-badge")
            yield NoSelectStatic(Text(""), id="chat-keys")
        yield NoSelectStatic(Text(""), id="chat-usage")
        # The live agents panel: its own box, with a small heading and one
        # clickable line per agent that is working (or just finished). The
        # whole box is hidden while nothing runs, so an idle chat keeps the
        # transcript's room.
        with Vertical(id="chat-agents"):
            yield NoSelectStatic(Text("Agents"), id="agents-heading")
            yield Vertical(id="agents-lines")
        yield ChatLog(id="chat-log")
        # Fixed 1-line working/thinking indicator outside the transcript log so
        # ticking it never triggers a layout pass on ``#chat-log``.
        yield NoSelectStatic(Text(""), id="chat-thinking",
                             classes=self.THINKING_CLASS)
        # What waits behind this turn: its own ``queued`` strip, right under
        # the transcript and just above the input, collapsed while empty.
        yield QueuedPanel(id="chat-queue")
        yield NoSelectStatic(Text(""), id="chat-status")
        with Horizontal(id="chat-bar"):
            yield ChatTextArea(
                id="chat-input",
                # Ctrl+J is the newline key every macOS terminal reports
                # (Shift+Enter only arrives where the terminal sends it), so
                # that is the one the box advertises.
                placeholder="message the agent, enter to send, "
                            "ctrl+j for a new line")
            yield Button("send", id="chat-send")

    async def on_mount(self) -> None:
        # Collapse the fixed working indicator while idle so it uses zero rows.
        try:
            self.query_one("#chat-thinking", Static).display = False
        except Exception:
            pass
        # The box takes the focus before anything on this screen can wait:
        # Textual focuses the first focusable widget it finds (the transcript),
        # and a paste that lands before the box has the caret reaches nothing.
        self._focus_input()
        self._render_header()
        self._render_usage()
        # The panel is there before the first answer arrives; with nothing
        # running the box keeps itself hidden, so no empty frame is painted.
        await self._apply_agents([])
        # A line that came back with this chat (messages queued before the
        # screen was closed) is painted before the transcript lands.
        if bool(getattr(self.app, "_cockpit_updating", False)):
            self._updating = True
            self._set_chat_status("fleet is updating")
        self._paint_queue_panel()
        # What was typed here before (and never sent) comes back exactly as it
        # was left, which the box's own change handler turns into the right
        # height and line counter.
        self._restore_draft()
        # A paste that arrived while this screen was still composing goes in
        # now, after the draft, in the order the boss typed it.
        self._flush_pending_paste()
        # The server must know this chat is the one on screen: that is what
        # keeps a finished reply from ringing the phone while a human reads it.
        self._note_viewing()
        # The history is a network call: until it lands the log says so, so
        # opening a chat never paints an empty pane that looks like a bug.
        self._begin_loading("loading chat", row=True)
        _spawn(self, self._load_transcript())

    def _focus_input(self) -> None:
        """Put the caret in the chat box; never raises."""
        try:
            self.query_one("#chat-input", ChatTextArea).focus()
        except Exception:
            pass

    def _flush_pending_paste(self) -> None:
        """Put a held-back paste into the box now that it exists."""
        text, self._pending_paste = self._pending_paste, ""
        if not text:
            return
        try:
            input_box = self.query_one("#chat-input", ChatTextArea)
        except Exception:
            self._pending_paste = text + self._pending_paste
            return
        if not input_box.paste_text(text):
            self._pending_paste = text + self._pending_paste

    async def _on_paste(self, event) -> None:
        """A paste that did not reach the box still lands in it.

        ``App.on_event`` hands a paste to whatever holds the focus, and on this
        screen that is not always the box: while the screen is still composing
        nothing is focused at all, and the transcript takes the focus as soon
        as it is there. A paste is the boss's message either way, so the event
        bubbles here and goes into the box -- held back for the moment the box
        is inserted if it does not exist yet.
        """
        text = normalize_paste(getattr(event, "text", "") or "")
        if not text:
            return
        event.stop()
        event.prevent_default()
        try:
            input_box = self.query_one("#chat-input", ChatTextArea)
        except Exception:
            self._pending_paste += text
            return
        if not input_box.paste_text(text):
            # Disabled or read-only this instant: keep it for the box.
            self._pending_paste += text
            self._focus_input()

    def on_unmount(self) -> None:
        # Leaving the screen (Esc, another chat, another tab) keeps what was
        # typed but not sent as this chat's draft. The input is already going
        # away, so the draft in hand comes from the last edit it reported.
        self._store_draft()
        self._stop_polling()
        self._stop_spinner()
        # The reconnect timer belongs to this screen too: a chat that is gone
        # must not keep asking the cockpit for a conversation nobody shows.
        self._stop_reconnect()
        # This screen's own waiting line goes with it: its timer must not tick
        # on a screen that is gone (nothing here touches another widget).
        self._stop_loading_timer()
        self._loading_row = None
        self._loading_label = None
        # The editor belonged to this screen: a message it had open is not
        # paused forever, and a line that is empty leaves no key behind.
        unmount_edit_id = self._queue_edit_id
        self._stop_edit_lease_timer()
        if (self._server_queue and unmount_edit_id is not None
                and self.conversation_id):
            self._release_server_edit_best_effort(unmount_edit_id)
        for item in self._queue:
            if isinstance(item, dict):
                item["editing"] = False
        if self._queue_key and not self._queue:
            self._queue_stores.pop(self._queue_key, None)
        self._queue_edit_id = None
        self._queue_edit_draft = ""
        # Back to the list (or another tab): this chat is no longer being
        # watched, so a reply that lands now is worth a ping again.
        self._clear_viewing()

    def on_resize(self, event) -> None:
        self._render_header()
        self._render_usage()
        # The panel's lines are clipped to the terminal width: a resize
        # repaints them from the agents already in hand.
        self._agent_signature = None
        # The strip's rows are clipped the same way, from the queue in hand.
        self._paint_queue_panel()
        _spawn(self, self._apply_agents(self._agents))

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _active_model(self):
        """The model answering this conversation, as the server resolved it.

        ``ai`` is the boss triple in force right now (the live settings, or the
        provider a fallback switched to), so the header follows a settings
        change and a Mistral fallback without a reload of its own; the stored
        ``model`` is what an older server sends.
        """
        conversation = self.conversation or {}
        ai = conversation.get("ai")
        if isinstance(ai, dict):
            model = _clean(str(ai.get("model") or ""))
            if model:
                return model
        return _clean(str(conversation.get("model") or ""))

    def _supports_server_queue(self) -> bool:
        """True when this cockpit keeps queued messages on worker1."""
        if self._server_queue_unsupported:
            return False
        if self._server_queue:
            return True
        try:
            client = self.app.cockpit()
        except Exception:
            client = None
        return client is not None and callable(getattr(client, "enqueue_message", None))

    def _job_waiting(self) -> bool:
        """True while the current job is waiting on worker tasks or auto-continue.

        When the job is ``stuck_paused``, the user is being asked to step in,
        so typing a message sends immediately instead of queueing behind a
        paused block.
        """
        st = self._job_state if isinstance(self._job_state, dict) else {}
        if st.get("stuck_paused"):
            return False
        return bool(st.get("waiting_tasks") or st.get("needs_continue"))

    def _job_stuck_paused(self) -> bool:
        st = self._job_state if isinstance(self._job_state, dict) else {}
        return bool(st.get("stuck_paused"))

    def _should_keep_polling(self) -> bool:
        """True while the screen must keep polling worker1 for live progress."""
        if self._updating:
            return True
        if self._activation_waiting_for:
            # An activation that waits for a busy runner lands by itself; the
            # badge has to stop saying ``waiting for ...`` on its own.
            return True
        if self._turn_running() or self._agents_active():
            return True
        if self._supports_server_queue() and (bool(self._queue) or self._job_waiting()):
            return True
        return False

    def _busy(self):
        """True while this conversation runs a turn or has an unfinished job.

        The screen's own send state, the live turn, an active fleet update,
        active worker tasks / auto-continue, and any non-paused queued
        messages all keep the chat busy so a follow-up queues behind them
        instead of colliding. When a job is ``stuck_paused`` and idle, the
        user stepping in sends at once.
        """
        if self._updating:
            return True
        if self._sending:
            return True
        turn = self._turn
        if isinstance(turn, dict) and bool(turn.get("thinking", True)):
            return True
        if self._job_waiting():
            return True
        if self._queue and not self._job_stuck_paused():
            return True
        return False

    def _badge_text(self):
        """The header badge's words and the class that paints them.

        A turn that is really running -- or a fleet update that is swapping
        trees -- is ``working``. An activation that merely waits for a busy
        runner says exactly that, naming it, so the chat never looks busy when
        it is only waiting for ``worker1`` to finish its task.
        """
        turn = self._turn
        if self._sending or (isinstance(turn, dict)
                             and bool(turn.get("thinking", True))):
            return ("working", "working")
        if self._updating:
            return ("working", "working")
        if self._activation_waiting_for:
            label = fleet_tui_model.activation_wait_label(
                self._activation_waiting_for)
            if label:
                return (label, "waiting")
        if self._busy():
            return ("working", "working")
        return ("idle", "idle")

    def _render_badge(self) -> None:
        """Paint the header badge (``working``, ``waiting for worker1``, ``idle``)."""
        text, css_class = self._badge_text()
        try:
            badge = self.query_one("#chat-badge", Static)
        except Exception:
            return
        try:
            badge.update(Text(text))
        except Exception:
            return
        try:
            badge.set_classes([css_class])
        except Exception:
            pass

    def _render_header(self) -> None:
        conv = self.conversation
        title = _clean(str(conv.get("title") or conv.get("id") or "conversation"))
        project = _clean(str(conv.get("project") or ""))
        model = self._active_model()
        ascii_only = bool(getattr(self.app, "ascii_only", False))
        sep = " | " if ascii_only else " \u00b7 "
        # ``chat · <project> · <title>``: the project only when it says
        # something the title does not.
        parts = ["chat"]
        if project and project != title:
            parts.append(project)
        parts.append(title)
        keys = _clean("esc: back")
        try:
            width = int(self.size.width) - 2
        except Exception:
            width = 0
        # The title is the only flexible cell of the header: it is clipped to
        # what the model (#chat-model carries two cells of padding either
        # side), the badge and the key hint leave, so a long auto-generated
        # title can never push them off an 80-column terminal.
        headline = sep.join(parts)
        title_width = 0
        if width > 0:
            title_width = (width - (len(model) + 4 if model else 0)
                           - len(keys) - len(self._badge_text()[0]) - 2)
            if title_width > 0:
                headline = _truncate(headline, title_width, ascii_only)
        try:
            self.query_one("#chat-title", Static).update(Text(headline))
        except Exception:
            pass
        try:
            self.query_one("#chat-model", Static).update(
                Text(model, style="dim") if model else Text("")
            )
        except Exception:
            pass
        try:
            self.query_one("#chat-keys", Static).update(
                Text(_truncate(keys, width, ascii_only))
            )
        except Exception:
            pass
        self._render_badge()

    def _render_usage(self) -> None:
        """Re-render the thin usage strip under the header.

        Called when the conversation loads, when a turn completes, when the
        screen resizes and when the boss role changes -- never on a timer, so
        the screen's idle CPU and its latency are unchanged. Pure rendering: it
        reads what is already in hand and never fetches anything.
        """
        try:
            ascii_only = bool(getattr(self.app, "ascii_only", False))
        except Exception:
            ascii_only = False
        try:
            width = int(self.size.width) - 2
        except Exception:
            width = 0
        tokens, context_tokens, window, quotas, provider = self._usage_figures()
        line = fleet_tui_model.usage_strip(
            tokens_used=tokens,
            context_tokens=context_tokens,
            context_window=window,
            quotas=quotas,
            active_provider=provider,
            ascii_only=ascii_only,
            line_width=width,
        )
        try:
            self.query_one("#chat-usage", Static).update(
                Text(_truncate(_clean(line), width, ascii_only))
            )
        except Exception:
            pass

    def usage_changed(self) -> None:
        """The boss role changed under an open chat: repaint, then re-read.

        The context window belongs to the model, so a switch of provider, model
        or effort has to come from the server (it resolves the role) rather
        than from the payload already in hand. Called by the app after a
        settings save; the reader runs off the UI thread like every other call.
        """
        self._render_usage()
        if not self.conversation_id:
            return
        try:
            client = self.app.cockpit()
        except Exception:
            client = None
        if client is not None:
            _spawn(self, self._refresh_usage())

    async def _refresh_usage(self) -> None:
        """Re-read this conversation's usage object from the server.

        Only the header and the strip are repainted (the transcript is already
        on screen), so a settings change costs one request and no flicker. A
        failed call keeps what is shown: a strip that cannot be refreshed says
        nothing new rather than something untrue.
        """
        try:
            client = self.app.cockpit()
        except Exception:
            client = None
        if client is None or not self.conversation_id:
            return
        try:
            data = await asyncio.to_thread(
                client.get_conversation, self.conversation_id
            )
        except Exception:
            return
        if not self.is_mounted:
            return
        data = data if isinstance(data, dict) else {}
        conversation = data.get("conversation")
        if isinstance(conversation, dict) and conversation:
            self.conversation = dict(conversation)
            self._render_header()
        self._usage_data = self._payload_usage(data)
        self._render_usage()

    @staticmethod
    def _payload_usage(data):
        """The ``usage`` object of one conversation answer ({} when absent).

        An older server sends none, which is what the fallbacks below are for.
        """
        usage = (data or {}).get("usage")
        return dict(usage) if isinstance(usage, dict) else {}

    def _usage_figures(self):
        """``(tokens, context_tokens, window, quotas, provider)``, all real.

        The server's ``usage`` object answers first, so a Mac or Termux client
        with no ``$VIBE_HOME`` of its own is exactly as accurate as the cockpit
        host. A key the server sends is authoritative even when its value is
        ``null`` -- a rollover's fresh ``context_tokens`` or an unknown model's
        ``context_window`` must not be replaced by a stale local figure. Only a
        key the server does not send falls back through the sources this client
        does have -- the injected test overrides, the conversation record, the
        loaded transcript, the vibe session files -- and finally to ``None``,
        which the strip paints as ``?`` / "not available". Nothing is estimated.
        """
        payload = self._usage_data if isinstance(self._usage_data, dict) else {}
        override = self._usage_override or {}
        conv = self.conversation or {}
        provider = (str(payload.get("provider") or "")
                    or str((conv.get("ai") or {}).get("provider") or "")
                    or str(conv.get("provider") or ""))
        if "total_tokens" in payload:
            tokens = _positive_int(payload.get("total_tokens"))
        else:
            tokens = _positive_int(override.get("total_tokens"))
            if tokens is None:
                tokens = self._usage_tokens(conv)
        if "context_tokens" in payload:
            # A fresh session's real context is 0, and 0 is a figure: the
            # strip paints "0%" over an empty bar instead of "?%" over a bar
            # nobody can read. Only a value that is not a figure at all (the
            # server's own null, a nonsense value) stays unknown.
            context_tokens = _non_negative_int(payload.get("context_tokens"))
        else:
            context_tokens = _non_negative_int(override.get("context_tokens"))
            if context_tokens is None:
                context_tokens = fleet_tui_model.session_context_tokens(
                    conv, self._messages, vibe_home=self._vibe_home
                )
        window = self._usage_context_window(conv, payload, override)
        quotas = payload.get("quotas")
        if not isinstance(quotas, dict) or not quotas:
            quotas = self._quotas_override or {}
        return tokens, context_tokens, window, quotas, provider

    def _usage_tokens(self, conv):
        """Tokens used in THIS conversation, real sources only: the injected
        override, else the conversation record's own usage field, else the
        per-message usage dicts of the loaded transcript, else the vibe
        session files under $VIBE_HOME for this conversation id.  ``None``
        when nothing real exists (rendered as ``tokens: ?``)."""
        override = self._usage_override
        if override is not None:
            tokens = fleet_tui_model.conversation_tokens({"usage": override}, None)
            if tokens is not None:
                return tokens
        tokens = fleet_tui_model.conversation_tokens(conv, self._messages)
        if tokens is not None:
            return tokens
        return fleet_tui_model.read_vibe_session_tokens(
            self.conversation_id, vibe_home=self._vibe_home
        )

    def _usage_context_window(self, conv, payload=None, override=None):
        """The context window of the conversation's model.

        The server's ``usage.context_window`` (the catalog's real figure for the
        active provider/model) first, and authoritative even when it is
        ``null``: an unknown model's window is unknown here too, never a figure
        read from this host's own catalog cache. Only when the server sends no
        such key does it fall back to the injected override, the record's own
        field, then the vibe model catalog cache under $VIBE_HOME for the
        conversation's model. ``None`` when it is genuinely unknown.
        """
        payload = payload if isinstance(payload, dict) else {}
        if "context_window" in payload:
            return _positive_int(payload.get("context_window"))
        override = override if isinstance(override, dict) else {}
        value = _positive_int(override.get("context_window"))
        if value is not None:
            return value
        if self._context_window_override is not None:
            value = _positive_int(self._context_window_override)
            if value is not None:
                return value
        for key in ("context_window", "context_length", "max_context_length"):
            value = _positive_int(conv.get(key))
            if value is not None:
                return value
        model = conv.get("model") or conv.get("model_name")
        if not model:
            model = fleet_tui_model.read_vibe_session_model(
                self.conversation_id, vibe_home=self._vibe_home
            )
        if model:
            return fleet_tui_model.read_model_context_window(
                model, vibe_home=self._vibe_home
            )
        return None

    @staticmethod
    def _message_style(message):
        """``(text, style)`` for one message row."""
        message = message or {}
        stopped = message.get("stopped")
        role = str(message.get("role") or "")
        text = str(message.get("text") or "")
        if stopped:
            # "stopped" is a flag, not text: the stored reply already carries
            # the plain-English reason, and a tool-only turn has none.
            return (_clean(text) or "(stopped)", "dim italic")
        if role in ("you", "user"):
            return ("You: %s" % text, "bold cyan")
        if role == "system":
            # A fresh-session marker: context, not part of the conversation.
            return (text, "dim italic")
        return (text, None)

    def _append_row(self, text, style=None, classes="chat-msg"):
        try:
            log = self.query_one("#chat-log")
        except Exception:
            return None
        row = NoSelectStatic(Text(_clean(text), style=style), classes=classes)
        result = log.mount(row)
        if result is not None:
            # fire-and-forget: the row paints on the next frame either way
            pass
        return row

    def _build_message_widget(self, message) -> "ChatMessage":
        """Build one unmounted ``ChatMessage`` widget for ``message``."""
        message = message or {}
        text, style = self._message_style(message)
        raw = str(message.get("text") or "")
        return ChatMessage(text, style, raw,
                           markdown=fleet_tui_model.is_markdown(raw))

    def _mount_message_widgets(self, log, widgets, after=None):
        """Mount ``widgets`` right after the existing messages, before trailers."""
        if not widgets:
            return None
        if after is not None and getattr(after, "is_mounted", False):
            try:
                return log.mount(*widgets, after=after)
            except Exception:
                pass
        for trailer in self._trailing_log_widgets():
            if getattr(trailer, "is_mounted", False):
                try:
                    return log.mount(*widgets, before=trailer)
                except Exception:
                    pass
        return log.mount(*widgets)

    def _trailing_log_widgets(self):
        """Non-message widgets that sit below the transcript inside ``#chat-log``."""
        trailers = []
        for widget in (self._tasks_row, self._confirm_card, self._stop_confirm,
                       self._disconnected_row):
            if widget is not None:
                trailers.append(widget)
        return trailers

    def _append_message(self, message, after=None) -> "ChatMessage | None":
        """Mount one message block: its row plus that message's copy button.

        The button carries the message's exact raw text (newlines intact) so a
        press copies what the server stored, never the display-cleaned row.
        """
        try:
            log = self.query_one("#chat-log")
        except Exception:
            return None
        block = self._build_message_widget(message)
        anchor = after
        if (anchor is None and self._optimistic_user_row is None
                and self._message_widgets
                and getattr(self._message_widgets[-1], "is_mounted", False)):
            anchor = self._message_widgets[-1]
        result = self._mount_message_widgets(log, [block], after=anchor)
        if result is not None:
            # fire-and-forget: the block paints on the next frame either way
            pass
        return block

    def _replace_with_message(self, row, message) -> None:
        """Clear the live thinking indicator and append a finished message."""
        self._clear_thinking()
        if not self._messages or self._messages[-1] is not message:
            self._messages.append(dict(message or {}))
        adopted_user = None
        if self._optimistic_user_row is not None:
            adopted_user = self._optimistic_user_row
            self._message_widgets.append(adopted_user)
            self._messages.insert(max(0, len(self._messages) - 1),
                                  {"role": "you", "text": self._optimistic_user_text})
            self._total_messages += 1
            self._optimistic_user_row = None
            self._optimistic_user_text = ""
        anchor = (adopted_user
                  if adopted_user is not None
                  and getattr(adopted_user, "is_mounted", False)
                  else None)
        if adopted_user is not None and anchor is None:
            # ``adopted_user`` is still finishing its fire-and-forget mount;
            # mounting before trailers (with after=None) keeps FIFO order so
            # the reply always lands after the user's message.
            try:
                log = self.query_one("#chat-log")
                block = self._build_message_widget(message)
                self._mount_message_widgets(log, [block], after=None)
            except Exception:
                block = None
        else:
            block = self._append_message(message, after=anchor)
        if block is not None:
            self._message_widgets.append(block)
            self._total_messages = max(self._total_messages,
                                       self._loaded_offset + len(self._message_widgets))
        self._scroll_end()

    def _set_chat_status(self, text, error=False) -> None:
        """Paint this screen's own status line: the confirmation the user sees.

        ``ChatScreen`` covers the whole terminal, so the app's ``#status`` bar
        is behind it -- a copy confirmation written there was invisible.
        """
        self._chat_status_text = _clean(str(text or ""))
        try:
            widget = self.query_one("#chat-status", Static)
        except Exception:
            return
        try:
            _update_no_layout(widget, Text(self._chat_status_text,
                                           style="bold red" if error else "dim"))
        except Exception:
            pass

    def _set_confirm_status(self, text, summary=None, error=False) -> None:
        """Announce a confirm outcome, still naming the action it was about.

        ``confirm: approved`` on its own never says what was approved, so the
        summary the card showed travels with the answer.
        """
        line = "confirm: %s" % _clean(str(text or ""))
        summary = _clean(str(summary or "")) or self._confirm_summary
        if summary:
            line = "%s - %s" % (line, summary)
        self._set_chat_status(line, error=error)

    def _copy_message(self, text, button=None) -> None:
        """Copy one message's raw text via OSC 52 and say so on this screen.

        A missing clipboard never crashes the screen: the failure is reported
        in the same visible line. The clicked button also keeps a ``copied``
        label, so the row itself confirms the press.
        """
        try:
            self.app.copy_to_clipboard(str(text or ""))
        except Exception:
            self._set_chat_status("copy: the clipboard is not available",
                                  error=True)
            return
        self._set_chat_status("copied")
        if button is not None:
            try:
                button.label = "copied"
            except Exception:
                pass

    def _copy_code_block(self, button) -> None:
        """Copy one fenced code block's own code, and say so on this screen.

        Only the snippet travels: the fences and the language tag that painted
        it are the document's syntax, not the code the user wants on their
        clipboard.  A clipboard that refuses the write never crashes the
        screen; the same visible line reports it, and the button's own
        ``Copied!`` label is what confirms a press that worked.
        """
        code = getattr(button, "code_text", "")
        try:
            self.app.copy_to_clipboard(str(code or ""))
        except Exception:
            self._set_chat_status("copy: the clipboard is not available",
                                  error=True)
            return
        # The language tag names what was copied when the block carried one; a
        # bare fence still says what happened.
        words = _clean(str(getattr(button, "language", "") or "")).split()
        if words:
            self._set_chat_status("copied %s code block" % words[0])
        else:
            self._set_chat_status("copied code block")
        try:
            button.mark_copied()
        except Exception:
            pass

    def _replace_row(self, row, text, style=None) -> None:
        if row is None:
            self._append_row(text, style)
            return
        try:
            row.update(Text(_clean(text), style=style))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # The one live thinking line (fixed row outside ``#chat-log``)
    # ------------------------------------------------------------------

    def _thinking_widget(self):
        """The fixed 1-line working indicator mounted beneath ``#chat-log``."""
        try:
            return self.query_one("#chat-thinking", Static)
        except Exception:
            return None

    def _thinking_rows(self):
        """Every live ``thinking...`` widget currently shown (0 or 1)."""
        widget = self._thinking_widget()
        if widget is None:
            return []
        try:
            if not getattr(widget, "display", False):
                return []
            if self._thinking_row is None:
                return []
            return [widget]
        except Exception:
            return []

    def _show_thinking(self, text, row=None) -> None:
        """Paint the live ``thinking...`` line outside ``#chat-log``.

        The widget has a fixed 1-row height and sits outside ``#chat-log``.
        Once visible, every tick repaints it with ``layout=False`` so Textual
        never re-lays out the transcript while the agent is working.
        """
        widget = self._thinking_widget()
        if widget is None:
            return
        renderable = Text(_clean(text), style="dim italic")
        was_visible = bool(getattr(widget, "display", False))
        try:
            _update_no_layout(widget, renderable)
            if not was_visible:
                widget.display = True
        except Exception:
            pass
        self._thinking_row = widget

    def _retire_thinking(self, text, style=None, row=None) -> None:
        """Clear the fixed working line and record the turn's outcome in the log."""
        self._clear_thinking()
        retired = self._append_row(text, style)
        if retired is not None:
            self._retired_rows.append(retired)

    def _clear_thinking(self) -> None:
        """Hide the fixed working line: the turn is over (or gone for good)."""
        self._thinking_row = None
        self._stop_spinner()
        widget = self._thinking_widget()
        if widget is None:
            return
        try:
            _update_no_layout(widget, Text(""))
            if getattr(widget, "display", False):
                widget.display = False
        except Exception:
            pass

    # ------------------------------------------------------------------
    # The one live loading line (a network call in flight)
    # ------------------------------------------------------------------

    def _loading_text(self, label=None) -> str:
        """The waiting line: ``loading chat... \u280b`` / ``sending... \u280b``.

        The words say what is being waited on and the frame moves, so the line
        is alive for as long as the call takes. It is the same spinner the
        live thinking line uses, so both read the same way, and the ASCII
        frames are chosen for a terminal without unicode.
        """
        words = self._loading_label if label is None else label
        try:
            ascii_only = bool(getattr(self.app, "ascii_only", False))
        except Exception:
            ascii_only = False
        return fleet_tui_model.loading_line(
            words, index=self._loading_index, ascii_only=ascii_only)

    def _begin_loading(self, label, row=False) -> None:
        """Say what this screen is waiting on, until ``_end_loading``.

        ``row`` paints the words as a line of the transcript (a chat whose
        history has not arrived yet has nothing else to show); every call also
        puts them on this screen's own status line, which is visible under the
        input. Only those two widgets are written: this timer never repaints
        the transcript, the canvas or the provider tags.
        """
        self._loading_label = _clean(str(label or "")) or "loading"
        self._loading_index = 0
        text = self._loading_text()
        if row:
            if self._loading_row is None:
                self._loading_row = self._append_row(
                    text, "dim italic", classes=self.LOADING_CLASS)
            else:
                self._replace_row(self._loading_row, text, "dim italic")
            self._scroll_end()
        self._loading_status_text = text
        self._set_chat_status(text)
        self._start_loading_timer()

    def _end_loading(self, clear_status=True) -> None:
        """The call is over: the waiting line goes, the status line with it.

        Only this screen's own line is cleared: a confirmation another path
        wrote while the call was in flight stays, because it is the newer news.
        """
        had = self._loading_label is not None
        self._loading_label = None
        self._loading_index = 0
        self._stop_loading_timer()
        row = self._loading_row
        self._loading_row = None
        if row is not None:
            try:
                row.remove()
            except Exception:
                pass
        if clear_status and had and self._chat_status_text == self._loading_status_text:
            self._loading_status_text = ""
            self._set_chat_status("")

    def _start_loading_timer(self) -> None:
        if self._loading_timer is not None:
            return
        try:
            self._loading_timer = self.set_interval(
                self.LOADING_INTERVAL, self._advance_loading)
        except Exception:
            self._loading_timer = None

    def _stop_loading_timer(self) -> None:
        timer = self._loading_timer
        self._loading_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    def _advance_loading(self) -> None:
        """One frame of the waiting line; nothing else is repainted here."""
        if self._loading_label is None:
            self._stop_loading_timer()
            return
        self._loading_index = (self._loading_index + 1) % len(
            fleet_tui_model.SPINNER_FRAMES)
        text = self._loading_text()
        if self._loading_row is not None:
            self._replace_row(self._loading_row, text, "dim italic")
        self._loading_status_text = text
        self._set_chat_status(text)

    def _is_at_bottom(self, log=None) -> bool:
        """True when ``#chat-log`` is already at (or within 2 lines of) bottom."""
        if log is None:
            try:
                log = self.query_one("#chat-log")
            except Exception:
                return True
        try:
            max_y = float(getattr(log, "max_scroll_y", 0) or 0)
            if max_y <= 0:
                return True
            cur_y = float(getattr(log, "scroll_y", 0) or 0)
            return cur_y >= max_y - 2.0
        except Exception:
            return True

    def _on_chat_log_scroll(self, old_value: float, new_value: float) -> None:
        """Track whether the user scrolled up to read, and lazy-load older rows."""
        if self._suppress_scroll_watch or not self._transcript_loaded:
            return
        self._follow_bottom = self._is_at_bottom()
        if not self._follow_bottom:
            self._scroll_end_gen += 1
        if (new_value < old_value
                and new_value <= self.SCROLL_LOAD_THRESHOLD
                and self._has_older_messages
                and not self._loading_older
                and self.is_mounted):
            _spawn(self, self._load_older_messages())

    def _on_chat_log_scroll_up_at_top(self) -> bool:
        """Load older messages on a scroll-up gesture even if ``max_scroll_y == 0``."""
        if (self._suppress_scroll_watch or not self._transcript_loaded
                or not self._has_older_messages or self._loading_older
                or not self.is_mounted):
            return False
        self._follow_bottom = False
        self._scroll_end_gen += 1
        _spawn(self, self._load_older_messages())
        return True

    def _scroll_end(self, force: bool = False) -> None:
        """Scroll ``#chat-log`` to the bottom unless the user scrolled up.

        Textual's ``scroll_end(animate=False)`` schedules an unguarded
        ``call_after_refresh`` callback that would yank the user back to the
        bottom if they scrolled up before that refresh ran.  Instead, guard
        both the immediate scroll and the post-refresh adjustment behind
        ``_follow_bottom`` and a monotonic generation counter.
        """
        try:
            log = self.query_one("#chat-log")
        except Exception:
            return
        if not force and not self._follow_bottom:
            return
        if force:
            self._follow_bottom = True
        self._scroll_end_gen += 1
        gen = self._scroll_end_gen

        def _apply_scroll_end() -> None:
            if gen != self._scroll_end_gen or not self._follow_bottom:
                return
            prev = self._suppress_scroll_watch
            self._suppress_scroll_watch = True
            try:
                log.scroll_end(animate=False, immediate=True)
            except TypeError:
                try:
                    log.scroll_end(animate=False)
                except Exception:
                    pass
            except Exception:
                pass
            finally:
                self._suppress_scroll_watch = prev

        _apply_scroll_end()
        caller = getattr(log, "call_after_refresh", None)
        if callable(caller):
            caller(_apply_scroll_end)

    # ------------------------------------------------------------------
    # The live agents panel
    # ------------------------------------------------------------------

    def _agents_now(self):
        """The clock the fade window is measured against (tests inject one)."""
        clock = self._agent_clock
        try:
            return float(clock())
        except Exception:
            return time.time()

    def _agents_active(self):
        """True while any agent is running, queued, or still fading out."""
        return bool(fleet_tui_model.visible_agents(
            self._agents, now=self._agents_now(),
            fade_seconds=self._agent_fade_seconds, seen=self._agent_seen))

    def _panel_width(self):
        """The cells one panel line may use (the terminal's, minus padding)."""
        try:
            return max(0, int(self.size.width) - 2)
        except Exception:
            return 0

    async def _apply_agents(self, agents):
        """Repaint the panel from the server's own answer, never from a guess.

        The lines are rebuilt only when what they would say changed, so a
        steady poll does not churn widgets (and a click never lands on a row
        that is being replaced for no reason). The whole box -- heading, border
        and lines -- is hidden while nothing runs: an idle chat says nothing
        about agents instead of saying they are idle.

        A call that arrives while a paint is in flight (a poll and a resize,
        say) is coalesced: the running paint re-reads ``self._agents`` and
        paints the newer payload itself, so no update is silently dropped and
        no two paints mount rows at the same time.
        """
        if isinstance(agents, list):
            self._agents = [agent for agent in agents if isinstance(agent, dict)]
        if self._agents_rendering:
            self._pending_agents = True
            return
        self._agents_rendering = True
        try:
            while True:
                self._pending_agents = False
                signature = await self._paint_agents()
                if signature is not None:
                    self._agent_signature = signature
                if not self._pending_agents:
                    return
        finally:
            self._agents_rendering = False

    async def _paint_agents(self):
        """Draw the panel's rows for the agents in hand; None when not painted.

        Rows are reconciled, not rebuilt: the same rows stay the same widgets,
        so a poll that only changed a running line's ticking duration repaints
        that line in place instead of emptying the box above the transcript
        and filling it again.
        """
        if not self.is_mounted:
            return None
        # Forget the finish memory of agents the server no longer lists, so it
        # cannot grow with every agent the conversation ever had.
        listed = {str(agent.get("id") or "") for agent in self._agents}
        for agent_id in [key for key in self._agent_seen if key not in listed]:
            self._agent_seen.pop(agent_id, None)
        rows = fleet_tui_model.agents_panel(
            self._agents, now=self._agents_now(),
            fade_seconds=self._agent_fade_seconds,
            ascii_only=bool(getattr(self.app, "ascii_only", False)),
            width=self._panel_width(), seen=self._agent_seen)
        signature = tuple((row["id"], row["text"], row["dim"]) for row in rows)
        try:
            box = self.query_one("#chat-agents", Vertical)
            panel = self.query_one("#agents-lines", Vertical)
        except Exception:
            # Not composed yet: the mount that follows paints it.
            return None
        # Nothing to show: the whole box goes away (and its heading with it),
        # so an idle conversation is only its transcript.
        visible = any(row["agent"] is not None for row in rows)
        try:
            if bool(box.display) != visible:
                box.display = visible
        except Exception:
            pass
        if signature == self._agent_signature:
            return signature
        # The mounted lines are the lines themselves, never a snapshot of the
        # previous words: a poll that only ticked a running line's ``12s`` to
        # ``13s`` repaints that line where it stands. Taking the box down and
        # mounting it again -- one row at a time, in a ``height: auto`` box
        # sitting directly above the transcript -- shrinks it for a frame and
        # moves the whole chat by a line and back on every poll, which is the
        # jump the user sees while workers run.
        drawn = rows if visible else []
        mounted = list(panel.children)
        keys = [_agent_row_key(row) for row in drawn]
        same_rows = (len(mounted) == len(drawn)
                     and all(getattr(line, "_agent_row_key", None) == key
                             for line, key in zip(mounted, keys)))
        if same_rows:
            for line, row in zip(mounted, drawn):
                _repaint_agent_row(line, row)
        elif mounted or drawn:
            with self._batch_update():
                for line in mounted:
                    await _remove_widget(line)
                for index, row in enumerate(drawn):
                    await panel.mount(_agent_row(row, index))
        return signature

    async def on_agent_line_pressed(self, message) -> None:
        """A click on one agent line opens that agent's own live log."""
        await self._open_agent_log(message.agent)

    async def _open_agent_log(self, agent) -> None:
        agent = dict(agent or {})
        if not agent.get("id"):
            return
        if self.app.cockpit() is None:
            self._set_chat_status(COCKPIT_NOT_CONFIGURED, error=True)
            return
        self.app.push_screen(AgentLogScreen(self.conversation_id, agent))

    # ------------------------------------------------------------------
    # A cockpit that went away, and the reconnect that follows it
    # ------------------------------------------------------------------

    def _batch_update(self):
        """Pause Textual repaints across a multi-widget update when supported."""
        app = getattr(self, "app", None)
        batch = getattr(app, "batch_update", None)
        if callable(batch):
            return batch()
        return contextlib.nullcontext()

    def _is_updating_context(self) -> bool:
        """True while either this screen or the app knows fleet is updating."""
        try:
            app_updating = bool(getattr(self.app, "_cockpit_updating", False))
        except Exception:
            app_updating = False
        return bool(self._updating or app_updating)

    def note_cockpit_updating(self, updating) -> None:
        """The dashboard learned whether a fleet update is in progress."""
        if updating:
            self._mark_updating(from_error=False)
            return
        if not self._updating:
            return
        if not self.conversation_id or not self.is_mounted:
            self._clear_updating()
            if self.is_mounted and not self._sending:
                self._resume_queue()
            return
        if self._polling or self._reconnecting:
            return
        _spawn(self, self._reconnect_once())

    def note_cockpit_disconnected(self) -> None:
        """The dashboard saw the cockpit go away: say so here too.

        Called by ``FleetTuiApp`` on the refresh cycle that found the cockpit
        unreachable, so an *idle* chat (no turn to poll) still shows
        ``disconnected`` (or ``fleet is updating`` during an update) and starts
        retrying instead of looking healthy until the user happens to send
        something.
        """
        if not self.conversation_id:
            return
        self._mark_disconnected()

    def note_cockpit_reconnected(self) -> None:
        """The dashboard saw the cockpit answer again: reload right now.

        The full transcript is re-fetched, not a step line: a reply, an
        auto-boss turn, a pending confirm card or a live agent that happened
        during the restart is painted as soon as the cockpit answers.
        """
        if not self.conversation_id or not self.is_mounted:
            return
        if self._polling or self._reconnecting:
            # A call of ours is already in flight; it repaints on reconnect.
            return
        _spawn(self, self._reconnect_once())

    def _mark_updating(self, from_error=False) -> None:
        """Show ``fleet is updating``, stay completely still, and poll gently."""
        already = self._updating and self._chat_status_text == "fleet is updating"
        self._updating = True
        if from_error:
            self._updating_from_error = True
            self._updating_error_at = time.monotonic()
        else:
            self._updating_from_error = False
        if not already:
            self._set_chat_status("fleet is updating")
            self._show_updating_row()
        self._paint_queue_panel()
        self._render_badge()
        if self._should_keep_polling():
            self._start_polling()

    def _clear_updating(self) -> None:
        """The fleet update finished: clear the calm update notice."""
        was = self._updating
        self._updating = False
        self._updating_from_error = False
        self._updating_error_at = 0.0
        if was and self._chat_status_text == "fleet is updating":
            if self._disconnected:
                self._set_chat_status("disconnected - reconnecting...", error=True)
            else:
                self._set_chat_status("")
        if self._disconnected_row is not None:
            if self._disconnected:
                try:
                    self._disconnected_row.update(
                        Text("disconnected - reconnecting...", style="yellow"))
                except Exception:
                    pass
            else:
                row = self._disconnected_row
                self._disconnected_row = None
                try:
                    row.remove()
                except Exception:
                    pass
        if was:
            self._paint_queue_panel()
            self._render_badge()

    def _sync_activation_waiting(self, data) -> None:
        """Apply the server's ``activation_waiting_for`` names from one answer.

        They ride on the conversation payload (top level, and inside
        ``job_state``) and on every queue answer, exactly like ``updating``. An
        answer that says nothing about them changes nothing, and a change
        repaints the header, the badge and the queue strip at once.
        """
        if not isinstance(data, dict):
            return
        names = None
        if isinstance(data.get("activation_waiting_for"), list):
            names = data["activation_waiting_for"]
        else:
            job_state = data.get("job_state")
            if isinstance(job_state, dict) and isinstance(
                    job_state.get("activation_waiting_for"), list):
                names = job_state["activation_waiting_for"]
        if names is None:
            return
        clean = []
        for name in names:
            text = str(name or "").strip()
            if text and text not in clean:
                clean.append(text)
        if clean == self._activation_waiting_for:
            return
        self._activation_waiting_for = clean
        self._render_header()
        self._paint_queue_panel()
        if self._should_keep_polling():
            self._start_polling()

    def _sync_updating_from_data(self, data, reconnected=False) -> bool:
        """Apply the server's ``updating`` state from a conversation payload."""
        self._sync_activation_waiting(data)
        has_flag = False
        server_updating = False
        if isinstance(data, dict):
            if "updating" in data:
                has_flag = True
                server_updating = bool(data.get("updating"))
            job_state = data.get("job_state")
            if isinstance(job_state, dict) and "updating" in job_state:
                has_flag = True
                server_updating = bool(server_updating or job_state.get("updating"))
        if server_updating:
            self._mark_updating(from_error=False)
            return True
        if has_flag:
            self._clear_updating()
            return False
        if self._updating:
            try:
                app_updating = bool(getattr(self.app, "_cockpit_updating", False))
            except Exception:
                app_updating = False
            if app_updating:
                return True
            if reconnected or not self._updating_from_error:
                self._clear_updating()
                return False
            if (time.monotonic() - float(self._updating_error_at or 0.0)
                    >= float(self._updating_retry_delay or 0.0)):
                self._clear_updating()
                return False
            return True
        return False

    def _mark_disconnected(self) -> None:
        """Say ``disconnected`` (or ``fleet is updating``) and keep retrying.

        The transcript, the pending card and whatever the user typed stay
        exactly as they are -- a restart of the cockpit is no reason to lose a
        draft or a reply -- and one timer retries until the cockpit answers.
        """
        if self._is_updating_context():
            self._updating = True
            self._disconnected = True
            if self._chat_status_text != "fleet is updating":
                self._set_chat_status("fleet is updating")
            self._show_updating_row()
            self._paint_queue_panel()
            self._render_badge()
            self._start_reconnect()
            return
        already = self._disconnected and "disconnected" in self._chat_status_text
        self._disconnected = True
        if not already:
            self._set_chat_status("disconnected - reconnecting...", error=True)
            self._show_disconnected_row()
        self._start_reconnect()

    def _clear_disconnected(self) -> None:
        """The cockpit answers again: drop the ``disconnected`` state."""
        was = self._disconnected
        self._disconnected = False
        self._stop_reconnect()
        if was and "disconnected" in self._chat_status_text:
            self._set_chat_status("")

    def _show_updating_row(self) -> None:
        """One calm transcript row when opening a chat during an update."""
        if self._transcript_loaded or self._messages:
            return
        if self._disconnected_row is not None:
            try:
                self._disconnected_row.update(Text("fleet is updating", style="yellow"))
            except Exception:
                pass
            return
        self._disconnected_row = self._append_row(
            "fleet is updating", "yellow",
            classes="chat-msg chat-offline")

    def _show_disconnected_row(self) -> None:
        """One yellow transcript row saying the cockpit is away.

        Only while there is no transcript to keep (a chat whose first load
        never landed): once messages are on screen the status line speaks for
        the outage and the log is left alone. One row only, never one per
        failed retry.
        """
        if self._disconnected_row is not None or self._transcript_loaded:
            return
        if self._messages:
            return
        self._disconnected_row = self._append_row(
            "disconnected - reconnecting...", "yellow",
            classes="chat-msg chat-offline")

    def _start_reconnect(self) -> None:
        """Start the one reconnect timer (idempotent: never two of them)."""
        if self._reconnect_timer is not None:
            return
        try:
            delay = float(getattr(self, "_reconnect_delay",
                                  self.RECONNECT_INTERVAL) or 0.0)
        except (TypeError, ValueError):
            delay = self.RECONNECT_INTERVAL
        try:
            # Spawn ``_reconnect_once`` outside the timer's own task: a
            # successful reconnect calls ``_stop_reconnect()`` (which cancels
            # the timer's task), so running inside the timer would cancel the
            # subsequent ``_render_data()`` repaint before new rows mount.
            self._reconnect_timer = self.set_interval(
                max(0.01, delay), self._on_reconnect_timer)
        except Exception:
            self._reconnect_timer = None

    def _on_reconnect_timer(self) -> None:
        """One reconnect tick: launch the async attempt outside the timer task."""
        if not self.is_mounted or self._reconnecting or self._polling:
            return
        _spawn(self, self._reconnect_once())

    def _stop_reconnect(self) -> None:
        timer = self._reconnect_timer
        self._reconnect_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    async def _reconnect_once(self) -> None:
        """One reconnect attempt: repaint the whole chat when it lands.

        Single-flight with the turn poll (each refuses to start while the
        other has a call in flight, and both run the call off the UI thread),
        so a restart can never stack two requests. A transient failure keeps
        the ``disconnected`` line and the timer; a real answer from a live
        cockpit (404 gone, 401 unauthorized) ends the retrying, because the
        same call would only fail the same way again.
        """
        if self._reconnecting or self._polling:
            return
        try:
            client = self.app.cockpit()
        except Exception:
            client = None
        if client is None or not self.conversation_id:
            self._stop_reconnect()
            return
        self._reconnecting = True
        try:
            try:
                data = await asyncio.to_thread(
                    self._fetch_conversation, client,
                    self.INITIAL_MESSAGE_WINDOW
                )
            except Exception as exc:
                if _is_disconnect_error(exc):
                    self._mark_disconnected()
                    return
                self._stop_reconnect()
                self._clear_disconnected()
                self._set_chat_status(
                    "could not load this chat: %s" % _cockpit_error_message(exc),
                    error=True,
                )
                return
            if not self.is_mounted:
                return
            was_disconnected = self._disconnected
            self._clear_disconnected()
            still_updating = self._sync_updating_from_data(
                data, reconnected=was_disconnected)
            if self._local_pending_items():
                await self._flush_pending_server_enqueues()
                try:
                    data = await asyncio.to_thread(
                        self._fetch_conversation, client,
                        self.INITIAL_MESSAGE_WINDOW
                    )
                except Exception as exc:
                    if _is_disconnect_error(exc):
                        self._mark_disconnected()
                        return
                still_updating = self._sync_updating_from_data(
                    data, reconnected=was_disconnected)
            if not self.is_mounted:
                return
            # Everything that happened while the cockpit was away is painted
            # smoothly (in place when messages did not change, incremental
            # when new rows arrived) so the log never flashes black.
            await self._render_data(data or {})
            if still_updating:
                self._start_polling()
            elif not self._sending:
                self._resume_queue()
        finally:
            # The flag is held through the repaint, so a second attempt can
            # never start while the rows of this one are still being mounted.
            self._reconnecting = False

    # ------------------------------------------------------------------
    # Transcript
    # ------------------------------------------------------------------

    def _fetch_conversation(self, client, limit=None, before=None):
        """Fetch one conversation window, falling back cleanly for old clients."""
        if limit is not None or before is not None:
            try:
                return client.get_conversation(
                    self.conversation_id, limit=limit, before=before
                )
            except TypeError:
                pass
        return client.get_conversation(self.conversation_id)

    async def _load_older_messages(self) -> None:
        """Prepend one batch of older messages without jumping the viewport."""
        if (self._loading_older or not self._has_older_messages
                or not self._transcript_loaded or not self.is_mounted):
            return
        self._loading_older = True
        try:
            async with self._render_lock:
                if (not self._has_older_messages or not self.is_mounted
                        or self._loaded_offset <= 0):
                    self._has_older_messages = False
                    return
                try:
                    log = self.query_one("#chat-log")
                except Exception:
                    return
                batch = []
                new_offset = self._loaded_offset
                has_older = self._has_older_messages
                if self._buffered_older:
                    take = min(self.OLDER_MESSAGE_BATCH, len(self._buffered_older))
                    batch = self._buffered_older[-take:]
                    self._buffered_older = self._buffered_older[:-take]
                    new_offset = max(0, self._loaded_offset - len(batch))
                    has_older = bool(self._buffered_older) or new_offset > 0
                else:
                    client = self.app.cockpit()
                    if client is None or not self.conversation_id:
                        return
                    try:
                        data = await asyncio.to_thread(
                            self._fetch_conversation, client,
                            self.OLDER_MESSAGE_BATCH, self._loaded_offset
                        )
                    except Exception:
                        return
                    if not self.is_mounted:
                        return
                    data = data or {}
                    raw_msgs = [dict(m) for m in (data.get("messages") or [])
                                if isinstance(m, dict)]
                    if "messages_offset" in data:
                        srv_offset = max(0, int(data.get("messages_offset") or 0))
                        # Clamp to messages strictly older than what is loaded.
                        keep_count = max(0, self._loaded_offset - srv_offset)
                        batch = raw_msgs[:keep_count]
                        new_offset = srv_offset
                        has_older = bool(data.get("has_older_messages",
                                                  new_offset > 0))
                    else:
                        # Unpaginated server/fake: slice the batch directly
                        # before ``_loaded_offset`` and buffer the rest.
                        end = min(len(raw_msgs), self._loaded_offset)
                        start = max(0, end - self.OLDER_MESSAGE_BATCH)
                        batch = raw_msgs[start:end]
                        self._buffered_older = raw_msgs[:start]
                        new_offset = start
                        has_older = start > 0
                if not batch:
                    self._has_older_messages = False
                    return
                anchor = (self._message_widgets[0]
                          if self._message_widgets
                          and getattr(self._message_widgets[0], "is_mounted", False)
                          else None)
                old_scroll_y = float(getattr(log, "scroll_y", 0.0) or 0.0)
                old_virtual_h = float(getattr(getattr(log, "virtual_size", None),
                                              "height", 0.0) or 0.0)
                old_anchor_y = (float(getattr(getattr(anchor, "virtual_region", None),
                                              "y", 0.0) or 0.0)
                                if anchor is not None else 0.0)
                new_widgets = [self._build_message_widget(m) for m in batch]
                self._suppress_scroll_watch = True
                restored = asyncio.Event()
                try:
                    with self._batch_update():
                        if anchor is not None:
                            res = log.mount(*new_widgets, before=anchor)
                        else:
                            res = log.mount(*new_widgets, before=0)
                        if res is not None:
                            await res
                    self._messages = list(batch) + self._messages
                    self._message_widgets = list(new_widgets) + self._message_widgets
                    self._loaded_offset = new_offset
                    self._has_older_messages = has_older

                    def _restore_scroll() -> None:
                        try:
                            delta = 0.0
                            if anchor is not None and getattr(anchor, "is_mounted", False):
                                new_anchor_y = float(
                                    getattr(getattr(anchor, "virtual_region", None),
                                            "y", 0.0) or 0.0)
                                delta = new_anchor_y - old_anchor_y
                            if delta <= 0.0:
                                new_vh = float(
                                    getattr(getattr(log, "virtual_size", None),
                                            "height", 0.0) or 0.0)
                                delta = max(0.0, new_vh - old_virtual_h)
                            target_y = max(0.0, old_scroll_y + delta)
                            log.scroll_to(y=target_y, animate=False, immediate=True)
                            self._follow_bottom = False
                            self._scroll_end_gen += 1
                        except Exception:
                            pass
                        finally:
                            restored.set()

                    caller = getattr(log, "call_after_refresh", None)
                    if callable(caller):
                        caller(_restore_scroll)
                        try:
                            await asyncio.wait_for(restored.wait(), timeout=1.0)
                        except asyncio.TimeoutError:
                            _restore_scroll()
                    else:
                        _restore_scroll()
                finally:
                    self._suppress_scroll_watch = False
                    self._follow_bottom = False
                    self._scroll_end_gen += 1
        finally:
            self._loading_older = False

    async def _load_transcript(self) -> None:
        """Fetch the latest window of the conversation and render it.

        The call is a network round trip, so the screen says ``loading chat``
        while it runs and clears that line whichever way it ends: the
        transcript on success, the already-painted empty state and an explicit
        error on failure.  A failed load never leaves the waiting line up.
        """
        client = self.app.cockpit()
        if client is None:
            self._end_loading()
            try:
                log = self.query_one("#chat-log")
                for child in list(log.children):
                    await _remove_widget(child)
            except Exception:
                pass
            self._append_row(COCKPIT_NOT_CONFIGURED, "dim")
            return
        try:
            data = await asyncio.to_thread(
                self._fetch_conversation, client, self.INITIAL_MESSAGE_WINDOW
            )
        except CockpitError as exc:
            if _is_disconnect_error(exc):
                # The cockpit restarted while this chat opened: say
                # ``disconnected``, keep the screen, and retry by itself.
                self._fail_disconnected_load()
                return
            self._fail_load(_cockpit_error_message(exc))
            return
        except Exception as exc:
            if _is_disconnect_error(exc):
                self._fail_disconnected_load()
                return
            self._fail_load(_clean(str(exc)))
            return
        self._end_loading()
        if (isinstance(data, dict) and isinstance(data.get("queued_messages"), list)
                and self._local_pending_items()):
            # Messages buffered while offline survived in app-owned self._queue:
            # push them to worker1 now and refresh before rendering.
            self._server_queue = True
            await self._flush_pending_server_enqueues()
            try:
                data = await asyncio.to_thread(
                    self._fetch_conversation, client, self.INITIAL_MESSAGE_WINDOW
                )
            except Exception as exc:
                if _is_disconnect_error(exc):
                    self._fail_disconnected_load()
                    return
        await self._render_data(data)
        # A line that came back with this chat (messages queued before the
        # screen was closed) runs now that the transcript is in place: queued
        # is never lost, and it is never sent to another conversation.
        self._resume_queue()

    def _fail_disconnected_load(self) -> None:
        """The history could not be read because the cockpit is away.

        Not a permanent failure: the waiting line comes down, the status line
        says ``disconnected`` and the reconnect timer keeps asking until the
        cockpit answers, then ``_render_data`` paints the whole transcript
        (including anything that happened during the restart).
        """
        self._end_loading()
        if self._transcript_loaded:
            # A reconnect attempt already painted the transcript while this
            # initial fetch was unwinding: keep the fresh state.
            return
        self._mark_disconnected()
        self._scroll_end()

    def _fail_load(self, message) -> None:
        """Say the history could not be read: stop waiting, then say why.

        The waiting line comes down first (nothing is in flight any more), then
        the reason is painted in the transcript -- where the history would have
        been -- and in this screen's own status line, styled as an error, so a
        failure never looks like an empty chat.
        """
        message = _clean(str(message or "")) or "unknown error"
        self._end_loading()
        self.app._set_status("cockpit: %s" % message)
        self._append_row("error: %s" % message, "red")
        self._set_chat_status("could not load this chat: %s" % message,
                              error=True)
        self._scroll_end()

    async def _render_data(self, data) -> None:
        """Paint one whole conversation answer, one repaint at a time.

        A reconnect, a turn's end and a stop can all want the transcript at
        the same moment. Painting is not idempotent when two runs interleave
        (each clears the log before mounting its rows), so the runs are
        serialized here: the last one to finish is a complete transcript,
        never half of two.
        """
        async with self._render_lock:
            await self._paint_data(data)

    @staticmethod
    def _message_sig(message):
        if not isinstance(message, dict):
            return ("", "", "", False)
        return (str(message.get("role") or ""),
                str(message.get("text") or ""),
                str(message.get("ts") or ""),
                bool(message.get("stopped")))

    @staticmethod
    def _messages_signature(messages):
        """Comparable fingerprint of the transcript rows for in-place updates."""
        return [ChatScreen._message_sig(m) for m in (messages or ())
                if isinstance(m, dict)]

    def _resolve_window_messages(self, data, raw_messages, was_loaded):
        """Compute ``(window_messages, new_offset, total, has_older, buffered_older, force_rebuild)``."""
        paginated = "messages_offset" in data
        if not paginated:
            total = len(raw_messages)
            if not was_loaded:
                start = max(0, total - self.INITIAL_MESSAGE_WINDOW)
                return (raw_messages[start:], start, total, start > 0,
                        raw_messages[:start], False)
            if total >= self._loaded_offset:
                start = self._loaded_offset
                return (raw_messages[start:], start, total, start > 0,
                        raw_messages[:start], False)
            start = max(0, total - self.INITIAL_MESSAGE_WINDOW)
            return (raw_messages[start:], start, total, start > 0,
                    raw_messages[:start], True)

        srv_offset = max(0, int(data.get("messages_offset") or 0))
        srv_total = max(srv_offset + len(raw_messages),
                        int(data.get("messages_total") or 0))
        srv_has_older = bool(data.get("has_older_messages", srv_offset > 0))
        if not was_loaded:
            if len(raw_messages) > self.INITIAL_MESSAGE_WINDOW:
                trim = len(raw_messages) - self.INITIAL_MESSAGE_WINDOW
                return (raw_messages[trim:], srv_offset + trim, srv_total,
                        True, raw_messages[:trim], False)
            return (raw_messages, srv_offset, srv_total, srv_has_older, [], False)

        cur_end = self._loaded_offset + len(self._messages)
        if srv_offset <= self._loaded_offset:
            drop = self._loaded_offset - srv_offset
            if drop <= len(raw_messages):
                return (raw_messages[drop:], self._loaded_offset, srv_total,
                        self._has_older_messages or srv_has_older or self._loaded_offset > 0,
                        self._buffered_older, False)
        elif srv_offset <= cur_end:
            keep = srv_offset - self._loaded_offset
            merged = list(self._messages[:keep]) + raw_messages
            return (merged, self._loaded_offset, srv_total,
                    self._has_older_messages or self._loaded_offset > 0,
                    self._buffered_older, False)
        # Disjoint jump (e.g. >50 messages arrived between polls): adopt the
        # returned tail cleanly.
        return (raw_messages, srv_offset, srv_total, srv_has_older, [], True)

    async def _clear_retired_rows(self) -> None:
        rows = self._retired_rows
        self._retired_rows = []
        for row in rows:
            try:
                await _remove_widget(row)
            except Exception:
                pass

    async def _clear_empty_placeholder(self, log) -> None:
        if log is None:
            return
        for child in list(log.children):
            try:
                if child.has_class("chat-empty"):
                    await _remove_widget(child)
            except Exception:
                pass

    async def _paint_data(self, data) -> None:
        """Paint one conversation answer incrementally without rebuilding.

        On initial load, mounts only the latest 50 messages in one batch.
        On refresh, reconciles mounted ``ChatMessage`` widgets in place:
        unchanged rows are untouched, changed rows update in place, and only
        newly arrived messages are mounted. Scroll position is preserved
        whenever the user has scrolled up to read.
        """
        data = data or {}
        raw_messages = [dict(m) for m in (data.get("messages") or [])
                        if isinstance(m, dict)]
        was_disconnected = self._disconnected
        was_loaded = self._transcript_loaded
        self._clear_disconnected()
        self._sync_updating_from_data(data, reconnected=was_disconnected)
        try:
            log = self.query_one("#chat-log")
        except Exception:
            log = None

        was_at_bottom = True if not was_loaded else bool(self._follow_bottom)

        (window_messages, new_offset, total_messages, has_older,
         buffered_older, force_rebuild) = self._resolve_window_messages(
            data, raw_messages, was_loaded
        )

        # Verify our cached widget list still matches the live DOM before
        # attempting an incremental update.
        can_incremental = (
            log is not None and was_loaded and not force_rebuild
            and len(self._message_widgets) == len(self._messages)
            and all(getattr(w, "is_mounted", False) for w in self._message_widgets)
        )

        new_messages_added = False
        if can_incremental:
            if self._disconnected_row is not None:
                try:
                    await _remove_widget(self._disconnected_row)
                except Exception:
                    pass
                self._disconnected_row = None
            if self._loading_row is not None:
                try:
                    await _remove_widget(self._loading_row)
                except Exception:
                    pass
                self._loading_row = None
            await self._clear_retired_rows()

            old_msgs = self._messages
            old_widgets = self._message_widgets
            old_len = len(old_msgs)
            new_len = len(window_messages)

            if new_len > 0:
                await self._clear_empty_placeholder(log)

            # Find common prefix of unchanged messages.
            common = 0
            limit = min(old_len, new_len)
            while (common < limit
                   and self._message_sig(old_msgs[common])
                       == self._message_sig(window_messages[common])):
                common += 1

            # Update overlapping changed slots [common .. limit) in place when
            # possible, replacing only individual slots whose rendering mode changed.
            for idx in range(common, limit):
                msg = window_messages[idx]
                widget = old_widgets[idx]
                text, style = self._message_style(msg)
                raw = str(msg.get("text") or "")
                want_md = bool(fleet_tui_model.is_markdown(raw)) and style is None
                if bool(getattr(widget, "markdown", False)) == want_md:
                    widget.set_text(text, style=style, raw=raw)
                else:
                    replacement = self._build_message_widget(msg)
                    try:
                        res = log.mount(replacement, before=widget)
                        if res is not None:
                            await res
                        await _remove_widget(widget)
                        old_widgets[idx] = replacement
                    except Exception:
                        pass

            # Remove excess trailing widgets if the window shrank.
            if new_len < old_len:
                for widget in old_widgets[new_len:]:
                    try:
                        await _remove_widget(widget)
                    except Exception:
                        pass
                del old_widgets[new_len:]

            # Mount only newly arrived messages [old_len .. new_len).
            if new_len > old_len:
                to_mount_msgs = window_messages[old_len:]
                adopted = 0
                if (self._optimistic_user_row is not None
                        and getattr(self._optimistic_user_row, "is_mounted", False)
                        and to_mount_msgs):
                    first_new = to_mount_msgs[0]
                    if (str(first_new.get("role") or "").lower() in ("you", "user")
                            and str(first_new.get("text") or "") == self._optimistic_user_text):
                        old_widgets.append(self._optimistic_user_row)
                        self._optimistic_user_row = None
                        self._optimistic_user_text = ""
                        adopted = 1
                remaining = to_mount_msgs[adopted:]
                if remaining:
                    anchor = (old_widgets[-1]
                              if old_widgets and getattr(old_widgets[-1], "is_mounted", False)
                              else None)
                    new_widgets = [self._build_message_widget(m) for m in remaining]
                    res = self._mount_message_widgets(log, new_widgets, after=anchor)
                    if res is not None:
                        await res
                    old_widgets.extend(new_widgets)
                new_messages_added = True

            # Drop any leftover unmatched optimistic row when no send is in flight.
            if (self._optimistic_user_row is not None
                    and not self._awaiting_send and not self._sending):
                try:
                    await _remove_widget(self._optimistic_user_row)
                except Exception:
                    pass
                self._optimistic_user_row = None
                self._optimistic_user_text = ""

            self._messages = window_messages
            self._message_widgets = old_widgets
            self._loaded_offset = new_offset
            self._total_messages = total_messages
            self._has_older_messages = has_older
            self._buffered_older = buffered_older
            self._usage_data = self._payload_usage(data)
            conversation = dict(data.get("conversation") or {})
            if conversation:
                self.conversation = conversation
                if not self.conversation_id:
                    self.conversation_id = str(conversation.get("id") or "")
                self._render_header()
            self._render_usage()
            self._apply_tasks(data.get("tasks") or [])
            await self._apply_confirm(data.get("confirm"))
            await self._apply_agents(data.get("agents"))
            self._apply_server_queue(data)
            turn = data.get("turn")
            live = isinstance(turn, dict) and turn.get("thinking", True)
            if live:
                self._attach_turn(turn)
            else:
                self._turn = None
                self._turn_painted = True
                self._clear_thinking()
                if self._sending:
                    self._finish_send()
                if self._should_keep_polling():
                    self._start_polling()
                else:
                    self._stop_polling()
            if not self._messages and not live and self._confirm_card is None:
                has_empty = any(
                    getattr(c, "has_class", lambda _x: False)("chat-empty")
                    for c in list(log.children)
                )
                if not has_empty:
                    self._append_row("no messages yet - type below to start", "dim",
                                     classes="chat-empty")
            if new_messages_added and was_at_bottom:
                self._scroll_end(force=True)
            return

        with self._batch_update():
            self._clear_thinking()
            self._disconnected_row = None
            self._transcript_loaded = True
            self._loading_row = None
            self._confirm_card = None
            self._confirm_signature = None
            self._confirm_id = None
            self._confirm_summary = ""
            self._stop_confirm = None
            self._tasks_row = None
            self._tasks_line_text = ""
            self._optimistic_user_row = None
            self._optimistic_user_text = ""
            self._retired_rows = []
            self._message_widgets = []
            if log is not None:
                removed_batch = False
                remover = getattr(log, "remove_children", None)
                if callable(remover):
                    try:
                        res = remover()
                        if res is not None:
                            await res
                        removed_batch = True
                    except Exception:
                        removed_batch = False
                if not removed_batch:
                    for child in list(log.children):
                        try:
                            await _remove_widget(child)
                        except Exception:
                            pass
            self._messages = window_messages
            self._loaded_offset = new_offset
            self._total_messages = total_messages
            self._has_older_messages = has_older
            self._buffered_older = buffered_older
            # The server's own usage object answers the strip; an older server
            # sends none and the strip falls back to what is on this host.
            self._usage_data = self._payload_usage(data)
            conversation = dict(data.get("conversation") or {})
            if conversation:
                self.conversation = conversation
                if not self.conversation_id:
                    self.conversation_id = str(conversation.get("id") or "")
                self._render_header()
            # Painted whether or not the answer carried a record: a turn's
            # usage is in ``data["usage"]`` alone on the send path.
            self._render_usage()
            if log is not None and window_messages:
                widgets = [self._build_message_widget(m) for m in window_messages]
                res = log.mount(*widgets)
                if res is not None:
                    await res
                self._message_widgets = widgets
            self._apply_tasks(data.get("tasks") or [])
            # The boss's pending plain-words card comes from the server too, so
            # it survives leaving this screen and coming back.
            await self._apply_confirm(data.get("confirm"))
            # Who is working on this conversation, as the server sees it.
            await self._apply_agents(data.get("agents"))
            # Follow-ups waiting on worker1 (or local queue for older servers).
            self._apply_server_queue(data)
            turn = data.get("turn")
            live = isinstance(turn, dict) and turn.get("thinking", True)
            if live:
                # Leaving the screen and coming back must not hide the turn:
                # the server is the source of truth for it.
                self._attach_turn(turn)
            else:
                # The server reports no live turn: the one this screen was
                # following is over, exactly as a poll without a turn means it.
                self._turn = None
                self._turn_painted = True
                if self._sending:
                    # The turn we were showing is gone and nothing replaced it.
                    self._finish_send()
                if self._should_keep_polling():
                    # Keep polling while agents, worker tasks, an active update
                    # or worker1's message queue are still active.
                    self._start_polling()
                else:
                    self._stop_polling()
            if not self._messages and not live and self._confirm_card is None:
                # A genuinely empty conversation is said out loud: the fetch
                # landed and there is nothing to show, which is a fact, not a
                # blank pane. Its own class keeps it out of the message rows.
                self._append_row("no messages yet - type below to start", "dim",
                                 classes="chat-empty")
            self._scroll_end(force=(not was_loaded or was_at_bottom))

    # ------------------------------------------------------------------
    # The boss's plain-words confirm card
    # ------------------------------------------------------------------

    async def on_key(self, event):
        """A bare ``y``/``n`` answers a pending card wherever the focus is.

        The card is the point of the boss conversation: a human should not have
        to find the input first. The input keeps its own handling (so a message
        that starts with y or n still types) and the buttons keep theirs. The
        ctrl+x confirmation answers the same two keys.
        """
        key = getattr(event, "key", "")
        if key not in ("y", "n"):
            return
        focused = getattr(self.app, "focused", None)
        in_input = getattr(focused, "id", "") == "chat-input"
        if self._stop_confirm is not None and not in_input:
            event.stop()
            event.prevent_default()
            await self._resolve_stop("stop" if key == "y" else "keep")
            return
        if self._confirm_id is None or self._confirm_card is None:
            return
        if in_input:
            return
        event.stop()
        event.prevent_default()
        await self._resolve_confirm("approve" if key == "y" else "cancel")

    def handle_confirm_key(self, key, current_text):
        """Consume a bare ``y``/``n`` for a pending card; True when consumed.

        Called by ``ChatTextArea`` before the key reaches the text: only a
        single ``y``/``n`` with an otherwise empty input answers the card, so
        typing "yesterday we agreed..." still types.
        """
        if self._confirm_id is None or self._confirm_card is None:
            return False
        if str(current_text or "").strip():
            return False
        if key == "y":
            _spawn(self, self._resolve_confirm("approve"))
            return True
        if key == "n":
            _spawn(self, self._resolve_confirm("cancel"))
            return True
        return False

    def _format_tasks_line(self, tasks):
        """Format the conversation's recent tasks (at most 5) as one line."""
        labels = []
        for task in tasks or []:
            if isinstance(task, dict):
                task_id = str(task.get("id") or "")
                if not task_id:
                    continue
                name = fleet_tui_model.task_display_name(task)
                waiting = str(task.get("waiting_reason") or "").strip()
                if waiting and str(task.get("status") or "") == "queued":
                    labels.append("%s %s" % (name, waiting))
                else:
                    status = fleet_tui_model.state_word(
                        str(task.get("status") or "?"), task_id,
                        getattr(self.app, "_applied_ids", None),
                    )
                    labels.append("%s %s" % (name, status))
            elif task:
                labels.append(str(task))
        labels = labels[-5:]
        return ("tasks: %s" % ", ".join(labels)) if labels else ""

    def _apply_tasks(self, tasks) -> None:
        """Keep the chat's ``tasks: ...`` row accurate on every poll.

        Updating in place ensures tasks queued mid-turn appear immediately and
        completed tasks stop showing ``writing`` even while a turn is active.
        """
        if tasks is None:
            return
        line = self._format_tasks_line(tasks)
        if line == self._tasks_line_text and (not line or self._tasks_row is not None):
            return
        self._tasks_line_text = line
        if not line:
            row = self._tasks_row
            self._tasks_row = None
            if row is not None:
                try:
                    row.remove()
                except Exception:
                    pass
            return
        if self._tasks_row is not None:
            try:
                self._tasks_row.update(Text(_clean(line), style="dim"))
                return
            except Exception:
                self._tasks_row = None
        self._tasks_row = self._append_row(line, "dim")

    async def _apply_confirm(self, confirm):
        """Paint (or clear) the pending card from the server's own answer."""
        if not isinstance(confirm, dict) or not confirm.get("id"):
            await self._clear_confirm_card()
            return
        if str(confirm.get("status") or "pending") != "pending":
            await self._clear_confirm_card()
            return
        signature = (str(confirm.get("id")), str(confirm.get("summary") or ""))
        if self._confirm_card is not None and self._confirm_signature == signature:
            return
        await self._clear_confirm_card()
        try:
            log = self.query_one("#chat-log")
        except Exception:
            return
        card = ConfirmCard(confirm, id="confirm-card")
        log.mount(card)
        self._confirm_card = card
        self._confirm_id = signature[0]
        self._confirm_signature = signature
        self._confirm_summary = card.summary()
        # The status line names the action too: "y to go ahead" alone never
        # tells the boss what they are agreeing to.
        self._set_chat_status("confirm: %s (y to go ahead, n to cancel)"
                              % self._confirm_summary)
        self._scroll_end()

    async def _clear_confirm_card(self):
        """Take the card down, awaiting the removal it returns.

        Removing without awaiting it lets the next poll mount a card with the
        same id in the same tick (a ``DuplicateIds`` error); awaiting the
        removal keeps the log consistent however fast the polls come.
        """
        card = self._confirm_card
        self._confirm_card = None
        self._confirm_id = None
        self._confirm_signature = None
        self._confirm_summary = ""
        if card is None:
            return
        try:
            await _remove_widget(card)
        except Exception:
            pass

    async def _resolve_confirm(self, decision):
        """Answer the pending card: ``approve`` (y) or ``cancel`` (n).

        One press is one request: a second press while the first is in flight
        is dropped here, not sent, so it can never come back as a 409 banner.
        """
        confirm_id = self._confirm_id
        # Captured before the card comes down: the answer's own line names the
        # action it was about, even though the card (and its summary) is gone.
        summary = self._confirm_summary
        if not confirm_id or self._confirm_inflight:
            return
        client = self.app.cockpit()
        if client is None:
            self._set_chat_status(COCKPIT_NOT_CONFIGURED, error=True)
            return
        self._confirm_inflight = True
        # The decision is a network call: the status line says it is on its way
        # until the server answers, so a press never looks unregistered.
        self._begin_loading("sending decision")
        try:
            await asyncio.to_thread(client.resolve_confirm, self.conversation_id,
                                    confirm_id, decision)
        except CockpitError as exc:
            status = 0
            try:
                status = int(getattr(exc, "status", 0) or 0)
            except (TypeError, ValueError):
                status = 0
            if status == 409:
                # Already answered (or expired): the card is stale, drop it.
                await self._clear_confirm_card()
            self._set_confirm_status(_cockpit_error_message(exc), summary=summary,
                                     error=True)
            return
        except Exception as exc:
            self._set_confirm_status(_clean(str(exc)), summary=summary, error=True)
            return
        finally:
            self._confirm_inflight = False
            # Whatever the server answered, the decision is no longer in
            # flight: the waiting word comes down here, once.
            self._end_loading()
        await self._clear_confirm_card()
        # The answer still names the action: "approved" alone would leave the
        # boss guessing what just went ahead.
        self._set_confirm_status(
            "approved" if decision == "approve" else "cancelled", summary=summary)
        # The turn is still running the action: keep the live step line going.
        self._start_polling()

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    async def on_chat_text_area_submitted(self, event) -> None:
        """Enter in the multi-line input sends the message."""
        await self._send(getattr(event, "text", "") or "")

    async def on_button_pressed(self, event) -> None:
        button = getattr(event, "button", None)
        widget_id = getattr(button, "id", None)
        queue_action = getattr(button, "queue_action", None)
        if queue_action == "edit":
            # `edit` (and `save` while the message is open) of one queued row.
            self._activate_queue_edit(getattr(button, "queue_item_id", None))
            return
        if queue_action == "cancel":
            self._cancel_queued(getattr(button, "queue_item_id", None))
            return
        if widget_id == "chat-send":
            try:
                value = self.query_one("#chat-input", ChatTextArea).text
            except Exception:
                value = ""
            await self._send(value)
            return
        if widget_id == "confirm-approve":
            await self._resolve_confirm("approve")
            return
        if widget_id == "confirm-cancel":
            await self._resolve_confirm("cancel")
            return
        if widget_id == "stop-yes":
            await self._resolve_stop("stop")
            return
        if widget_id == "stop-no":
            await self._resolve_stop("keep")
            return
        if isinstance(button, CodeCopyButton):
            # One snippet at a time: the button carries the exact code of the
            # block it was painted under, so which block was pressed is not a
            # question the handler has to answer.
            self._copy_code_block(button)
            return
        if isinstance(button, CopyButton):
            self._copy_message(button.copy_text, button)

    # Each user message keeps every line it was typed (or pasted) with: only
    # the outer whitespace and the control characters are dropped.
    async def _send(self, text) -> None:
        """Enter in the input: send it, or queue it behind the turn running now.

        An idle chat sends at once. A chat that is mid-turn (or that already
        has messages waiting) keeps the message instead: it is appended to this
        conversation's FIFO line and runs as its own turn when the running one
        ends. Nothing is interrupted, nothing is dropped, and an empty input is
        still ignored.
        """
        text = _clean(str(text or "")).strip()
        if not text:
            return
        if self._queue_edit_id is not None:
            # The input is a queued message's editor: Enter saves it back into
            # its own slot instead of sending a second message.
            self._save_queue_edit(text)
            return
        client = self.app.cockpit()
        if client is None:
            self.app._set_status(COCKPIT_NOT_CONFIGURED)
            self._append_row(COCKPIT_NOT_CONFIGURED, "dim")
            self._scroll_end()
            return
        # The input is never locked while the boss works: what the user typed
        # is either this conversation's next turn or a follow-up queued behind
        # the one running, and a queue is never a reason to refuse a message.
        # It is emptied here, so the next message starts from nothing (a send
        # that fails puts the text back).
        try:
            self.query_one("#chat-input", ChatTextArea).text = ""
        except Exception:
            pass
        # The message is on its way: this chat has no draft left to restore.
        self._save_draft()
        if self._busy():
            if self._supports_server_queue():
                _spawn(self, self._enqueue_on_server(text))
            else:
                self._enqueue(text)
            return
        self._start_turn(text)

    def _start_turn(self, text, client_id=None) -> None:
        """Send one message now, as this conversation's live turn.

        ``client_id`` is that message's stable id: the caller that already has
        one (a queued message, or a send being retried after a dropped
        connection) passes it so the cockpit can never run it twice.
        """
        self._sending = True
        # The POST has not been accepted yet: a poll that lands now cannot see
        # this turn, and must not take that silence for "the turn is over".
        self._awaiting_send = True
        self._turn_seen = False
        # When this turn really started, for the elapsed clock the optimistic
        # row shows before the server's own ``started_at`` arrives.
        self._send_started = time.time()
        # A new message replaces whatever the last copy said.
        self._set_chat_status("")
        # The POST is a network round trip of its own: until the server accepts
        # it, this screen says ``sending...`` under the input, so the wait is
        # never a chat that looks like it ignored the message.
        self._begin_loading("sending")
        # The user row appears immediately, then the fixed working line below.
        self._turn_painted = False
        try:
            log = self.query_one("#chat-log")
            for child in list(log.children):
                if getattr(child, "has_class", lambda _x: False)("chat-empty"):
                    child.remove()
        except Exception:
            pass
        if self._optimistic_user_row is not None:
            self._retired_rows.append(self._optimistic_user_row)
            self._optimistic_user_row = None
            self._optimistic_user_text = ""
        if self._retired_rows:
            retired = self._retired_rows
            self._retired_rows = []
            for old_row in retired:
                try:
                    old_row.remove()
                except Exception:
                    pass
        user_row = self._append_message({"role": "you", "text": text})
        self._optimistic_user_row = user_row
        self._optimistic_user_text = text
        self._show_thinking(self._thinking_text(None))
        thinking = self._thinking_row
        self._start_spinner()
        self._render_badge()
        self._scroll_end(force=True)
        _spawn(self, self._submit(text, thinking, allow_retry=True,
                                  user_row=user_row, client_id=client_id))

    # -- follow-ups typed while the boss is busy ---------------------------

    def _apply_server_queue(self, data) -> None:
        """Sync the visible queue and job state from worker1's response.

        The queue is painted in one place only -- the strip above the input --
        and that strip reconciles its own rows in place, so a poll that finds
        the same queue leaves the screen exactly as it was. The transcript is
        never given a queued echo to add and take away again.
        """
        if not isinstance(data, dict):
            return
        self._sync_activation_waiting(data)
        if isinstance(data.get("job_state"), dict):
            self._job_state = dict(data["job_state"])
        if not isinstance(data.get("queued_messages"), list):
            self._paint_queue_panel()
            return
        was_server_queue = self._server_queue
        self._server_queue = True
        self._server_queue_unsupported = False
        # If the server was just upgraded while this chat was open (previously
        # fell back to legacy integer-id _enqueue), promote those unsent local
        # items to ``local_`` ids so they are preserved and flushed to worker1
        # instead of being wiped by the server's empty list.
        promoted_local = False
        if not was_server_queue and self._queue:
            existing_ids = {str(it.get("id") or "") for it in self._queue if isinstance(it, dict)}
            for it in self._queue:
                if not isinstance(it, dict):
                    continue
                raw_id = it.get("id")
                if raw_id is not None and not str(raw_id).startswith(("local_", "mq_")):
                    while True:
                        self._queue_seq += 1
                        new_id = "local_%d" % self._queue_seq
                        if new_id not in existing_ids:
                            existing_ids.add(new_id)
                            break
                    if self._queue_edit_id == raw_id:
                        self._queue_edit_id = new_id
                    it["id"] = new_id
                    if not it.get("client_id"):
                        it["client_id"] = "c_" + uuid4().hex
                    promoted_local = True
        server_items = []
        for raw in data["queued_messages"]:
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            item_id = raw.get("id")
            server_items.append({
                "id": item_id,
                "text": str(raw.get("text") or ""),
                "created_at": raw.get("created_at", 0.0),
                "editing": bool(item_id == self._queue_edit_id or raw.get("editing")),
            })
        # Keep any locally buffered messages waiting for reconnect visible too
        # (stored right inside app-owned self._queue so they survive leaving
        # the chat and stay in sync with edits and cancellations).
        for pending in self._local_pending_items():
            server_items.append(pending)
        self._queue[:] = server_items
        if promoted_local and not self._disconnected:
            _spawn(self, self._flush_pending_server_enqueues())
        if (self._queue_edit_id is not None
                and fleet_tui_model.chat_queue_find(self._queue, self._queue_edit_id) is None):
            # The message we had open in the editor already went out on worker1.
            self._stop_edit_lease_timer()
            self._queue_edit_id = None
            self._queue_edit_draft = ""
            self._set_chat_status("that message already went out")
        self._paint_queue_panel()
        self._render_badge()

    @staticmethod
    def _call_enqueue(client, conversation_id, text, front=False, client_id=None):
        """Invoke client.enqueue_message with optional idempotency client_id."""
        if client_id:
            try:
                return client.enqueue_message(
                    conversation_id, text, bool(front), client_id=client_id)
            except TypeError:
                pass
        return client.enqueue_message(conversation_id, text, bool(front))

    @staticmethod
    def _call_send_message(client, conversation_id, text, client_id=None):
        """Invoke client.send_message carrying the message's own stable id.

        The id is what makes a retry after a dropped connection idempotent. A
        client too old to know the keyword, or a cockpit too old to accept it,
        still gets the plain call so the message is never refused for carrying
        its own name.
        """
        if client_id:
            try:
                return client.send_message(
                    conversation_id, text, True, client_id=client_id)
            except TypeError:
                pass
            except CockpitError as exc:
                status = int(getattr(exc, "status", 0) or 0)
                message = str(getattr(exc, "message", "") or "").casefold()
                if status != 400 or "unknown keys" not in message:
                    raise
        return client.send_message(conversation_id, text, True)

    async def _enqueue_on_server(self, text, front=False, client_id=None) -> None:
        """Persist a queued message on worker1, updating the queue strip.

        ``client_id`` is the message's stable id: a send that already carried
        one keeps it here, so worker1 can recognise the message it may have
        accepted before the connection dropped.
        """
        client = self.app.cockpit()
        if client is None or not self.conversation_id:
            self._enqueue(text, front=front, client_id=client_id)
            return
        client_id = client_id or ("c_" + uuid4().hex)
        try:
            result = await asyncio.to_thread(
                self._call_enqueue, client, self.conversation_id, text,
                bool(front), client_id
            )
        except CockpitError as exc:
            status = int(getattr(exc, "status", 0) or 0)
            if status in (404, 405):
                # Older server without /queue: fall back cleanly to local queue.
                self._server_queue = False
                self._server_queue_unsupported = True
                self._enqueue(text, front=front, client_id=client_id)
                return
            if _is_disconnect_error(exc):
                self._buffer_server_enqueue(text, front=front, client_id=client_id)
                return
            self._set_chat_status("queue: %s" % _cockpit_error_message(exc), error=True)
            self._keep_typed_text(text)
            return
        except Exception as exc:
            if _is_disconnect_error(exc):
                self._buffer_server_enqueue(text, front=front, client_id=client_id)
                return
            self._set_chat_status("queue: %s" % _clean(str(exc)), error=True)
            self._keep_typed_text(text)
            return
        if not self.is_mounted:
            return
        result = result or {}
        self._server_queue = True
        still_updating = self._sync_updating_from_data(result)
        self._apply_server_queue(result)
        if result.get("started") and isinstance(result.get("turn"), dict):
            self._attach_turn(result["turn"])
            _spawn(self, self._load_transcript())
            return
        if not still_updating:
            self._set_chat_status(fleet_tui_model.chat_queue_status(self._queue))
        self._scroll_end(force=True)
        if self._should_keep_polling():
            self._start_polling()

    def _local_pending_items(self):
        """Offline-buffered messages held in app-owned ``self._queue``."""
        return [item for item in self._queue
                if isinstance(item, dict)
                and str(item.get("id") or "").startswith("local_")]

    def _buffer_server_enqueue(self, text, front=False, client_id=None) -> None:
        """Hold a message in app-owned ``self._queue`` while worker1 is away."""
        existing = {str(it.get("id") or "") for it in self._queue if isinstance(it, dict)}
        while True:
            self._queue_seq += 1
            local_id = "local_%d" % self._queue_seq
            if local_id not in existing:
                break
        item = fleet_tui_model.chat_queue_item(text, local_id)
        item["front"] = bool(front)
        item["client_id"] = str(client_id or ("c_" + uuid4().hex))
        if front:
            self._queue.insert(0, item)
        else:
            self._queue.append(item)
        self._paint_queue_panel()
        self._mark_disconnected()
        self._scroll_end(force=True)

    async def _flush_pending_server_enqueues(self) -> None:
        """Push offline-buffered ``local_`` items from app-owned ``self._queue``.

        Each item stays in app-owned ``self._queue`` until its POST succeeds,
        so a task cancellation (e.g. leaving the chat mid-flush) never drops
        any unsent message.
        """
        if self._flushing_pending:
            return
        client = self.app.cockpit()
        if (self._queue_edit_id is not None
                and str(self._queue_edit_id).startswith("local_")):
            return
        pending = self._local_pending_items()
        if client is None or not self.conversation_id or not pending:
            return
        self._flushing_pending = True
        failed_items = []
        last_error = ""
        try:
            for item in pending:
                item_id = item.get("id")
                if item_id == self._queue_edit_id:
                    break
                text = str(item.get("text") or "").strip()
                if not text:
                    self._queue[:] = [it for it in self._queue
                                      if not (isinstance(it, dict) and it.get("id") == item_id)]
                    continue
                if not item.get("client_id"):
                    item["client_id"] = "c_" + uuid4().hex
                try:
                    await asyncio.to_thread(
                        self._call_enqueue,
                        client,
                        self.conversation_id,
                        text,
                        bool(item.get("front", False)),
                        item["client_id"],
                    )
                except Exception as exc:
                    if _is_disconnect_error(exc):
                        break
                    # Non-disconnect refusal (e.g. queue full, 5xx): either
                    # restore into an empty input box or keep in self._queue.
                    failed_items.append(item)
                    last_error = (_cockpit_error_message(exc)
                                  if isinstance(exc, CockpitError) else _clean(str(exc)))
                    continue
                # POST succeeded: remove only this delivered local_ item now.
                self._queue[:] = [it for it in self._queue
                                  if not (isinstance(it, dict) and it.get("id") == item_id)]
            if failed_items:
                if not self._queue_input_text().strip() and self._queue_edit_id is None:
                    failed_ids = {it.get("id") for it in failed_items}
                    self._queue[:] = [it for it in self._queue
                                      if not (isinstance(it, dict) and it.get("id") in failed_ids)]
                    self._keep_typed_text("\n".join(str(it.get("text") or "")
                                                    for it in failed_items))
                self._paint_queue_panel()
                self._set_chat_status(
                    "could not queue message: %s" % (last_error or "server error"),
                    error=True,
                )
        finally:
            self._flushing_pending = False

    def _start_edit_lease_timer(self) -> None:
        """Renew worker1's edit-pause lease periodically while editing."""
        self._stop_edit_lease_timer()
        if not self._server_queue or self._queue_edit_id is None:
            return
        try:
            delay = max(0.05, float(getattr(self, "_edit_lease_interval", 45.0) or 45.0))
            self._edit_lease_timer = self.set_interval(delay, self._renew_edit_lease)
        except Exception:
            self._edit_lease_timer = None

    def _stop_edit_lease_timer(self) -> None:
        timer = self._edit_lease_timer
        self._edit_lease_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    def _renew_edit_lease(self) -> None:
        if (not self.is_mounted or not self._server_queue
                or self._queue_edit_id is None
                or str(self._queue_edit_id).startswith("local_")):
            self._stop_edit_lease_timer()
            return
        _spawn(self, self._server_edit_request(self._queue_edit_id, editing=True))

    def _release_server_edit_best_effort(self, item_id) -> None:
        """Clear worker1's edit pause lock on unmount (server also has a TTL)."""
        try:
            client = self.app.cockpit()
        except Exception:
            return
        if client is None or not callable(getattr(client, "edit_queued_message", None)):
            return
        cid = self.conversation_id
        threading.Thread(
            target=lambda: self._safe_edit_call(client, cid, item_id, None, False),
            daemon=True,
        ).start()

    @staticmethod
    def _safe_edit_call(client, cid, item_id, text, editing):
        try:
            client.edit_queued_message(cid, item_id, text=text, editing=editing)
        except Exception:
            pass

    async def _server_edit_request(self, item_id, text=None, editing=None,
                                   success_status=None, close_editor=False) -> None:
        client = self.app.cockpit()
        if client is None or not self.conversation_id:
            if close_editor:
                self._server_edit_saving = False
            return
        try:
            result = await asyncio.to_thread(
                client.edit_queued_message, self.conversation_id, item_id,
                text=text, editing=editing,
            )
        except CockpitError as exc:
            status = int(getattr(exc, "status", 0) or 0)
            if close_editor:
                self._server_edit_saving = False
            if status == 404:
                if item_id == self._queue_edit_id:
                    self._stop_edit_lease_timer()
                    self._queue_edit_id = None
                    self._queue_edit_draft = ""
                fleet_tui_model.chat_queue_remove(self._queue, item_id)
                self._paint_queue_panel()
                self._set_chat_status("that message already went out")
                return
            if _is_disconnect_error(exc):
                self._mark_disconnected()
                if close_editor:
                    self._set_chat_status(
                        "could not save edit (disconnected) - press enter to retry",
                        error=True)
                return
            self._set_chat_status("queue: %s" % _cockpit_error_message(exc), error=True)
            return
        except Exception as exc:
            if close_editor:
                self._server_edit_saving = False
            if _is_disconnect_error(exc):
                self._mark_disconnected()
                if close_editor:
                    self._set_chat_status(
                        "could not save edit (disconnected) - press enter to retry",
                        error=True)
                return
            self._set_chat_status("queue: %s" % _clean(str(exc)), error=True)
            return
        if close_editor:
            self._server_edit_saving = False
        if not self.is_mounted:
            return
        if close_editor and item_id == self._queue_edit_id:
            self._end_queue_edit()
        if isinstance(result, dict):
            self._apply_server_queue(result)
        if success_status:
            self._set_chat_status(success_status)
        if self._should_keep_polling():
            self._start_polling()

    async def _server_cancel_request(self, item_id) -> None:
        client = self.app.cockpit()
        if client is None or not self.conversation_id:
            return
        try:
            result = await asyncio.to_thread(
                client.cancel_queued_message, self.conversation_id, item_id,
            )
        except CockpitError as exc:
            status = int(getattr(exc, "status", 0) or 0)
            if status == 404:
                fleet_tui_model.chat_queue_remove(self._queue, item_id)
                self._paint_queue_panel()
                self._set_chat_status("that message already went out")
                return
            self._set_chat_status("queue: %s" % _cockpit_error_message(exc), error=True)
            return
        except Exception as exc:
            self._set_chat_status("queue: %s" % _clean(str(exc)), error=True)
            return
        if not self.is_mounted:
            return
        if isinstance(result, dict):
            self._apply_server_queue(result)
        self._set_chat_status("dropped a queued message")
        if self._should_keep_polling():
            self._start_polling()

    def _enqueue(self, text, front=False, client_id=None) -> None:
        """Keep a follow-up typed while busy, and say that it is queued.

        A ``client_id`` rides along with the item, so the local FIFO keeps the
        same identity the failed direct send already used and the cockpit can
        recognise it if that send had in fact been accepted.
        """
        self._queue_seq += 1
        if front:
            item = fleet_tui_model.chat_queue_prepend(self._queue, text, self._queue_seq)
        else:
            item = fleet_tui_model.chat_queue_add(self._queue, text, self._queue_seq)
        if client_id and isinstance(item, dict):
            item["client_id"] = str(client_id)
        self._paint_queue_panel()
        if not self._updating:
            self._set_chat_status(fleet_tui_model.chat_queue_status(self._queue))
        self._render_badge()
        self._scroll_end(force=True)

    def _paint_queue_panel(self) -> None:
        """Paint the ``queued`` strip: one editable row per waiting message.

        Rows are reconciled, never rebuilt wholesale: a row that is still
        queued is repainted in place, so the line keeps the order it will run
        in and a click never lands on a widget that just vanished. Its heading
        is a fixed one-row line and is only rewritten when its words change, so
        a steady refresh poll never re-lays-out the chat for a strip that says
        exactly what it said a second ago.
        """
        try:
            panel = self.query_one("#chat-queue", QueuedPanel)
            rows = panel.query_one(".chat-queued-rows")
            heading = panel.query_one(".chat-queued-heading", Static)
        except Exception:
            return
        # The strip's own text cells: the terminal minus its margin, border
        # and padding, so a row never wraps under its own buttons.
        width = max(0, self._panel_width() - 4)
        ascii_only = bool(getattr(self.app, "ascii_only", False))
        # Nothing waiting means no strip at all: it collapses instead of
        # painting an empty frame over the transcript.
        try:
            panel.display = bool(self._queue)
        except Exception:
            pass
        note = ("fleet is updating" if self._updating
                else fleet_tui_model.chat_queue_wait_note(self._job_state))
        heading_text = fleet_tui_model.chat_queue_heading(
            self._queue, width, ascii_only, note=note)
        if heading_text != self._queue_heading_text:
            self._queue_heading_text = heading_text
            _update_no_layout(heading, Text(heading_text))
        wanted = {}
        for position, item in enumerate(self._queue, start=1):
            if isinstance(item, dict):
                wanted[item.get("id")] = (item, position)
        # Rows whose message was dispatched, cancelled or never existed go now.
        for key in list(self._queue_panel_rows):
            if key in wanted:
                continue
            row = self._queue_panel_rows.pop(key)
            try:
                row.remove()
            except Exception:
                pass
        for key, (item, position) in wanted.items():
            row = self._queue_panel_rows.get(key)
            if row is not None:
                row.update_row(item, position, width, ascii_only)
                continue
            row = QueuedMessageRow(item, position, width, ascii_only)
            self._queue_panel_rows[key] = row
            try:
                rows.mount(row)
            except Exception:
                self._queue_panel_rows.pop(key, None)

    def _dispatch_paused(self) -> bool:
        """True while the queue must not dispatch on its own.

        An open editor pauses the whole line, not just its own message: the
        input is that message's editor, so a turn starting behind it would
        send a second message while the user is in the middle of the first.
        """
        return self._queue_edit_id is not None

    def _run_next_queued(self) -> None:
        """Run the oldest queued follow-up, now that nothing else is running.

        When the cockpit runs the queue server-side on worker1, worker1 is the
        sole dispatcher (so queued messages run even when this TUI is closed,
        and never race the client). For legacy servers without /queue, the TUI
        keeps dispatching FIFO locally. Never sends while the fleet is updating
        or the cockpit is disconnected.
        """
        if self._updating or self._disconnected:
            if self._should_keep_polling():
                self._start_polling()
            return
        if self._server_queue:
            if self._should_keep_polling():
                self._start_polling()
            return
        if self._sending or self._dispatch_paused():
            return
        item = fleet_tui_model.chat_queue_take(self._queue)
        if item is None:
            return
        text = str(item.get("text") or "")
        # The item's own id goes with it: a message whose first send lost its
        # connection is never run twice by this retry.
        self._start_turn(text, client_id=item.get("client_id"))
        self._paint_queue_panel()

    def _resume_queue(self) -> None:
        """Repaint the line, then run the oldest message if nothing is in the way.

        A conversation that is still mid-turn keeps its line waiting: the
        running turn's own end is what releases it, never a repaint.
        """
        self._paint_queue_panel()
        self._render_badge()
        if self._turn_running():
            return
        self._run_next_queued()

    # -- the chat's unsent draft -------------------------------------------

    def _restore_draft(self) -> None:
        """Put this chat's unsent text back into the input."""
        if not self._draft_text:
            return
        self._set_queue_input_text(self._draft_text)

    def _save_draft(self) -> None:
        """Keep the input's text as this chat's draft (empty drops the key)."""
        if self._queue_edit_id is not None:
            # The input is a queued message's editor, not this chat's draft:
            # saving it here would hand the next visit that message's text.
            return
        self._remember_draft(self._queue_input_text())

    def _remember_draft(self, text) -> None:
        """Make ``text`` this chat's draft, and publish it in the app's store.

        Only this chat's own key is ever written, so two chats can never share
        or overwrite one another's draft, and an empty box leaves nothing
        behind to restore later.
        """
        self._draft_text = str(text or "")
        self._store_draft()

    def _store_draft(self) -> None:
        """Publish the draft this screen already knows, without the widget.

        Called on the way out: the input is already being torn down there, so
        reading it would produce an empty string and lose the draft. Every
        edit was mirrored by the change handler, so the text is in hand.
        """
        if not self._draft_key:
            return
        if self._draft_text.strip():
            self._draft_stores[self._draft_key] = self._draft_text
        else:
            self._draft_stores.pop(self._draft_key, None)

    def on_chat_text_area_changed(self, event) -> None:
        """Every edit of the input keeps this chat's draft current."""
        self._save_draft()

    # -- editing and cancelling a waiting message --------------------------

    def _queue_input_text(self) -> str:
        try:
            return str(self.query_one("#chat-input", ChatTextArea).text or "")
        except Exception:
            return ""

    def _set_queue_input_text(self, text) -> None:
        try:
            self.query_one("#chat-input", ChatTextArea).text = str(text or "")
        except Exception:
            pass

    def _begin_queue_edit(self, item_id=None) -> None:
        """Load one waiting message into the input, pausing its own dispatch.

        ``item_id`` is the slot a row's ``edit`` button was painted for; with
        no id the oldest waiting message is opened (the ctrl+o shortcut).
        """
        if self._queue_edit_id is not None:
            self._set_chat_status(
                "already editing a queued message: enter saves, ctrl+g cancels")
            return
        if item_id is None:
            head = fleet_tui_model.chat_queue_head(self._queue)
            item_id = head.get("id") if isinstance(head, dict) else None
        if item_id is None:
            self._set_chat_status("nothing is queued")
            return
        item = fleet_tui_model.chat_queue_begin_edit(self._queue, item_id)
        if item is None:
            # It went out (or was cancelled) while the press travelled: a slow
            # press is a calm no-op, never an edit of another message.
            self._set_chat_status("that message already went out")
            self._paint_queue_panel()
            return
        self._queue_edit_id = item.get("id")
        # The input becomes this message's editor: whatever was typed there
        # first is kept, and put back when the edit ends.
        self._queue_edit_draft = self._queue_input_text()
        self._set_queue_input_text(str(item.get("text") or ""))
        position = fleet_tui_model.chat_queue_index(self._queue, self._queue_edit_id) + 1
        self._paint_queue_panel()
        self._set_chat_status(
            "editing queued %d of %d: enter saves, ctrl+g cancels"
            % (max(1, position), len(self._queue)))
        if self._server_queue and not str(item_id).startswith("local_"):
            _spawn(self, self._server_edit_request(item_id, editing=True))
            self._start_edit_lease_timer()
        try:
            self.query_one("#chat-input", ChatTextArea).focus()
        except Exception:
            pass

    def _end_queue_edit(self) -> None:
        """Close the editor and hand the input back to the user's own draft."""
        self._stop_edit_lease_timer()
        self._queue_edit_id = None
        draft = self._queue_edit_draft
        self._queue_edit_draft = ""
        self._set_queue_input_text(draft)

    def _save_queue_edit(self, text) -> None:
        """Store the editor's text back into its queued slot.

        Enter in the editor (and ctrl+o again) saves; it never sends a second
        message while a queued one is open. For a server-queued message, keep
        the editor (and edit-pause lease) open until worker1 confirms the PUT
        so a transient error or disconnect can never lose the edit.
        """
        item_id = self._queue_edit_id
        if item_id is None:
            return
        value = _clean(str(text or "")).strip()
        if fleet_tui_model.chat_queue_find(self._queue, item_id) is None:
            # It went out while it was open: nothing to save. Its text is what
            # the user typed, so it stays in the input rather than vanishing.
            self._stop_edit_lease_timer()
            self._queue_edit_id = None
            self._queue_edit_draft = ""
            self._set_chat_status("that message already went out")
            self._resume_queue()
            return
        if self._server_queue and not str(item_id).startswith("local_"):
            if self._server_edit_saving:
                return
            self._server_edit_saving = True
            if not value:
                self._set_chat_status("dropping queued message...")
                _spawn(self, self._server_edit_request(
                    item_id, text="",
                    success_status="dropped an empty queued message",
                    close_editor=True))
            else:
                self._set_chat_status("saving queued message...")
                _spawn(self, self._server_edit_request(
                    item_id, text=value, editing=False,
                    success_status="saved the queued message",
                    close_editor=True))
            return
        if not value:
            # An emptied slot is a cancel, not a blank message.
            fleet_tui_model.chat_queue_remove(self._queue, item_id)
            self._end_queue_edit()
            self._set_chat_status("dropped an empty queued message")
            self._resume_queue()
            return
        fleet_tui_model.chat_queue_save_edit(self._queue, item_id, value)
        self._end_queue_edit()
        self._set_chat_status("saved the queued message")
        if self._server_queue and not self._disconnected and self._local_pending_items():
            _spawn(self, self._flush_pending_server_enqueues())
        self._resume_queue()

    def _cancel_queued(self, item_id=None) -> None:
        """Drop one waiting message (the ``cancel`` button, or ctrl+g)."""
        if item_id is None:
            head = fleet_tui_model.chat_queue_head(self._queue)
            item_id = head.get("id") if isinstance(head, dict) else None
        if item_id is None:
            self._set_chat_status("nothing is queued")
            return
        removed = fleet_tui_model.chat_queue_remove(self._queue, item_id)
        if removed is None:
            # A cancel that arrives after the message went out is a calm
            # no-op: it never crashes and never sends anything twice.
            self._set_chat_status("that message already went out")
            self._paint_queue_panel()
            return
        if item_id == self._queue_edit_id:
            self._end_queue_edit()
        if self._server_queue and not str(item_id).startswith("local_"):
            _spawn(self, self._server_cancel_request(item_id))
        self._set_chat_status("dropped a queued message")
        self._resume_queue()

    def action_edit_queued(self) -> None:
        """ctrl+o: edit the oldest waiting message, or save the one open."""
        if self._queue_edit_id is not None:
            self._save_queue_edit(self._queue_input_text())
            return
        self._begin_queue_edit()

    def _activate_queue_edit(self, item_id) -> None:
        """A row's ``edit``/``save`` button: open that message, or save it."""
        if item_id is not None and item_id == self._queue_edit_id:
            self._save_queue_edit(self._queue_input_text())
            return
        self._begin_queue_edit(item_id)

    def action_cancel_queued(self) -> None:
        """ctrl+g: abandon the open edit, else drop the oldest waiting message."""
        if self._queue_edit_id is not None:
            edit_id = self._queue_edit_id
            fleet_tui_model.chat_queue_cancel_edit(self._queue, edit_id)
            self._end_queue_edit()
            self._set_chat_status("edit cancelled, still queued")
            if self._server_queue and not str(edit_id).startswith("local_"):
                _spawn(self, self._server_edit_request(
                    edit_id, editing=False,
                    success_status="edit cancelled, still queued"))
            elif self._server_queue and not self._disconnected and self._local_pending_items():
                _spawn(self, self._flush_pending_server_enqueues())
            self._resume_queue()
            return
        self._cancel_queued()

    def handle_queue_key(self, key):
        """Consume a queue key typed in the input; True when it was consumed.

        The same two keys also exist as screen bindings, so they work when the
        focus sits on one of the strip's buttons instead.
        """
        if key == "ctrl+o":
            self.action_edit_queued()
            return True
        if key == "ctrl+g":
            self.action_cancel_queued()
            return True
        return False

    async def _submit(self, text, thinking, allow_retry, user_row=None,
                      client_id=None) -> None:
        """Ask the server to start the turn (202) and attach to it.

        The POST returns as soon as the turn is accepted, so a message that
        takes many minutes never trips a client timeout; the polling loop
        paints the live step counter and the reply.

        ``client_id`` is this message's own stable id, minted here on the first
        attempt: a connection that drops *after* the cockpit accepted the turn
        cannot be told apart from one that dropped before, so every fallback
        (the retry, the local queue, the server queue) carries this very id and
        the cockpit refuses to run the same message a second time.
        """
        client = self.app.cockpit()
        client_id = client_id or ("c_" + uuid4().hex)
        try:
            result = await asyncio.to_thread(
                self._call_send_message, client, self.conversation_id, text,
                client_id
            )
        except CockpitError as exc:
            status = 0
            try:
                status = int(getattr(exc, "status", 0) or 0)
            except (TypeError, ValueError):
                status = 0
            message = _cockpit_error_message(exc)
            if _is_updating_error(exc):
                # Fleet is installing an update: stay still, say
                # ``fleet is updating``, and queue the message to run once after.
                self._abandon_send_for_update(text, user_row=user_row,
                                              client_id=client_id)
                return
            if _is_disconnect_error(exc):
                # The cockpit restarted while this message was on its way: the
                # message is never dropped -- it goes to the front of this
                # chat's queue and runs as soon as the cockpit answers.
                self._abandon_send_for_disconnect(text, user_row=user_row,
                                                  client_id=client_id)
                return
            if status == 409:
                turn = None
                payload = getattr(exc, "payload", None)
                if callable(payload):
                    candidate = payload("turn")
                    if isinstance(candidate, dict):
                        turn = candidate
                if turn is not None:
                    # The server named its live turn (e.g. an auto turn that
                    # started between polls): attach to that turn and put the
                    # user's message at the front of the queue as "runs next"
                    # so it is never lost.
                    if user_row is not None:
                        try:
                            user_row.remove()
                        except Exception:
                            pass
                        if self._optimistic_user_row is user_row:
                            self._optimistic_user_row = None
                            self._optimistic_user_text = ""
                    self._end_loading()
                    self._attach_turn(turn, thinking)
                    if self._supports_server_queue():
                        _spawn(self, self._enqueue_on_server(
                            text, front=True, client_id=client_id))
                    else:
                        self._enqueue(text, front=True, client_id=client_id)
                    self.app._set_status("cockpit: %s" % message)
                    return
                if allow_retry:
                    # Busy: keep "thinking...", retry exactly once.
                    self._schedule_retry(text, thinking, user_row=user_row,
                                         client_id=client_id)
                    return
            self._finish_send()
            if user_row is not None and self._optimistic_user_row is user_row:
                self._retired_rows.append(user_row)
                self._optimistic_user_row = None
                self._optimistic_user_text = ""
            if status == 409:
                self._retire_thinking("busy: still working", "dim", row=thinking)
            else:
                self._retire_thinking(
                    "error: %s - keep typing to retry" % message, "red",
                    row=thinking
                )
                self._keep_typed_text(text)
            self.app._set_status("cockpit: %s" % message)
            self._scroll_end()
            return
        except Exception as exc:
            if _is_disconnect_error(exc):
                self._abandon_send_for_disconnect(text, user_row=user_row,
                                                  client_id=client_id)
                return
            self._finish_send()
            if user_row is not None and self._optimistic_user_row is user_row:
                self._retired_rows.append(user_row)
                self._optimistic_user_row = None
                self._optimistic_user_text = ""
            self._retire_thinking(
                "error: %s - keep typing to retry" % _clean(str(exc)), "red",
                row=thinking
            )
            self._keep_typed_text(text)
            self.app._set_status("cockpit: %s" % (exc,))
            self._scroll_end()
            return
        result = result or {}
        conversation = result.get("conversation")
        if conversation:
            self.conversation = dict(conversation)
            self._render_header()
        turn = result.get("turn")
        message = {} if isinstance(turn, dict) else dict(result.get("message") or {})
        if message:
            # The reply's own usage dict is part of this conversation's record.
            # An older server sends no top-level "usage" at all, so appending it
            # BEFORE the strip is repainted is what lets this completed turn's
            # figures reach #chat-usage.
            self._messages.append(message)
        # The answered turn's usage, straight from the server's own figures: the
        # strip is repainted once, whichever shape the answer took.
        usage = self._payload_usage(result)
        if usage:
            self._usage_data = usage
        self._render_usage()
        self._finish_send()
        if self._queue_edit_id is None:
            # The input is this send's own text unless another queued message
            # is open in the editor: that editor is never cleared from here.
            try:
                self.query_one("#chat-input", ChatTextArea).text = ""
            except Exception:
                pass
        if isinstance(turn, dict):
            self._attach_turn(turn, thinking)
            return
        if result.get("duplicate"):
            # This very message was already accepted (the connection dropped
            # after the cockpit took it), and no turn is live any more: it ran
            # once, so paint what the server already has instead of waiting
            # for a turn that is over.
            self._retire_thinking("already sent, not sent twice", "dim",
                                  row=thinking)
            _spawn(self, self._reload_and_resume())
            return
        if message:
            # A synchronous server answered with the finished message: the
            # transient "thinking..." row becomes the message block (with its
            # own copy button).
            self._replace_with_message(thinking, message)
            # That turn is already over, so the oldest queued follow-up runs
            # now, in order, as its own turn.
            self._resume_queue()
            return
        self._attach_turn({"thinking": True, "step": 0}, thinking)

    # -- the live turn ----------------------------------------------------

    def _thinking_text(self, turn):
        """The alive line: ``thinking... (step N) <spinner> 12s``.

        The step count is the server's, the elapsed time is measured from the
        turn's own ``started_at`` (or from the moment this screen sent the
        message, before the server's answer lands), and the spinner frame moves
        with every tick, so the line never looks frozen while the boss works.
        """
        try:
            ascii_only = bool(getattr(self.app, "ascii_only", False))
        except Exception:
            ascii_only = False
        if not isinstance(turn, dict):
            started = getattr(self, "_send_started", None)
            turn = {"started_at": started} if started else {}
        return fleet_tui_model.thinking_line(
            turn, now=time.time(), index=self._spinner_index,
            ascii_only=ascii_only)

    def _start_spinner(self) -> None:
        """Tick the working line's spinner at most twice a second."""
        if self._spinner_timer is not None:
            return
        try:
            self._spinner_timer = self.set_interval(
                self.SPINNER_INTERVAL, self._advance_spinner)
        except Exception:
            self._spinner_timer = None

    def _stop_spinner(self) -> None:
        timer = self._spinner_timer
        self._spinner_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    def _advance_spinner(self) -> None:
        """One spinner frame: the line re-reads the turn it is painting."""
        self._spinner_index = (self._spinner_index + 1) % len(
            fleet_tui_model.SPINNER_FRAMES)
        if self._thinking_row is None:
            # Nothing is running: the line is gone, so the clock can stop.
            self._stop_spinner()
            return
        self._show_thinking(self._thinking_text(self._turn))

    def _attach_turn(self, turn, thinking=None) -> None:
        """Show the live turn and start polling it (idempotent)."""
        self._turn = dict(turn or {})
        # Its reply is not painted yet: the poll that sees the turn end paints
        # the transcript, and only that one does.
        self._turn_painted = False
        # The send's own optimistic row is adopted, never duplicated: an
        # attached turn rewrites the one line already in the log.
        self._show_thinking(self._thinking_text(self._turn), row=thinking)
        self._sending = True
        # The server named this turn, so it exists: from here on a poll that
        # finds no turn is looking at a turn that really finished.
        self._awaiting_send = False
        self._turn_seen = True
        # The input stays usable: a follow-up typed now is queued, not refused.
        self._start_spinner()
        self._render_badge()
        self._note_viewing()
        self._scroll_end()
        self._start_polling()

    def _start_polling(self) -> None:
        if self._poll_timer is not None:
            return
        try:
            delay = float(getattr(self, "_poll_delay", self.POLL_INTERVAL) or 0.0)
        except (TypeError, ValueError):
            delay = self.POLL_INTERVAL
        # Spawn ``_poll_once`` outside the timer's own task so stopping the
        # poll timer (on turn end, 404, or reconnect repaint) cancels only the
        # timer and never aborts an in-flight repaint.
        self._poll_timer = self.set_interval(
            max(0.01, delay), self._on_poll_timer)

    def _on_poll_timer(self) -> None:
        """One poll tick: launch the async poll outside the timer task."""
        if not self.is_mounted or self._polling or self._reconnecting:
            return
        _spawn(self, self._poll_once())

    def _stop_polling(self) -> None:
        timer = self._poll_timer
        self._poll_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    async def _poll_once(self) -> None:
        """One poll of the conversation: update the step line or finish.

        The server's ``turn`` is the only source of truth, so a turn that is
        still running keeps painting after the user left and re-entered. A poll
        slower than the interval must not stack (that would spawn duplicate
        repaints), and a poll that lands after the screen is gone must not
        touch its widgets."""
        if self._polling or self._reconnecting:
            return
        client = self.app.cockpit()
        if client is None or not self.conversation_id:
            self._stop_polling()
            return
        self._polling = True
        try:
            data = await asyncio.to_thread(
                self._fetch_conversation, client, self.INITIAL_MESSAGE_WINDOW
            )
        except CockpitError as exc:
            status = 0
            try:
                status = int(getattr(exc, "status", 0) or 0)
            except (TypeError, ValueError):
                status = 0
            if status == 404:
                self._stop_polling()
                self._finish_send()
                self._retire_thinking("error: this conversation is gone", "red")
                return
            if _is_disconnect_error(exc):
                # The cockpit restarted mid-turn: never give up on the turn.
                # Say ``disconnected``, keep the transcript and the turn on
                # screen, and keep polling -- the answer that lands once the
                # cockpit is back is painted whole (below).
                self._mark_disconnected()
                self._start_polling()
            # Any other failure keeps the line as it is and retries.
            return
        except Exception as exc:
            if _is_disconnect_error(exc):
                self._mark_disconnected()
                self._start_polling()
            return
        finally:
            self._polling = False
        if not self.is_mounted:
            return
        data = data or {}
        if self._disconnected:
            # The cockpit answered again: nothing that happened during the
            # restart may be missed, so the transcript reconciles cleanly
            # (in place when unchanged, batched when new rows arrived).
            self._clear_disconnected()
            still_updating = self._sync_updating_from_data(data, reconnected=True)
            if self._local_pending_items():
                await self._flush_pending_server_enqueues()
                try:
                    data = await asyncio.to_thread(
                        self._fetch_conversation, client,
                        self.INITIAL_MESSAGE_WINDOW
                    )
                except Exception as exc:
                    if _is_disconnect_error(exc):
                        self._mark_disconnected()
                        self._start_polling()
                        return
                still_updating = self._sync_updating_from_data(data, reconnected=True)
            if not self.is_mounted:
                return
            await self._render_data(data or {})
            if still_updating:
                self._start_polling()
            elif not self._sending:
                self._resume_queue()
            return
        was_updating = self._updating
        still_updating = self._sync_updating_from_data(data, reconnected=False)
        if was_updating and not still_updating and self._local_pending_items():
            await self._flush_pending_server_enqueues()
            try:
                data = await asyncio.to_thread(
                    self._fetch_conversation, client,
                    self.INITIAL_MESSAGE_WINDOW
                )
            except Exception as exc:
                if _is_disconnect_error(exc):
                    self._mark_disconnected()
                    self._start_polling()
                    return
            still_updating = self._sync_updating_from_data(data, reconnected=False)
        if not self.is_mounted:
            return
        # A risky admin action parks the turn on the human's answer: the card
        # appears and clears here, while thinking... keeps counting.
        await self._apply_confirm(data.get("confirm"))
        # The panel, tasks line, and server-side message queue all follow the
        # server's answer every poll.
        await self._apply_agents(data.get("agents"))
        self._apply_tasks(data.get("tasks"))
        self._apply_server_queue(data)
        turn = data.get("turn")
        incoming_messages = data.get("messages")
        if isinstance(incoming_messages, list):
            incoming_total = (int(data.get("messages_total"))
                              if data.get("messages_total") is not None
                              else len(incoming_messages))
        else:
            incoming_total = self._total_messages
        if isinstance(turn, dict) and turn.get("thinking", True):
            expected = self._total_messages + (1 if self._sending else 0)
            if (self._server_queue
                    and isinstance(incoming_messages, list)
                    and incoming_total > expected):
                # Worker1 finished a previous turn and already started a new
                # turn (auto-continue, worker wake, or next queued message)
                # between polls: update the transcript incrementally.
                await self._render_data(data)
                return
            if not self._sending:
                self._attach_turn(turn)
                return
            self._turn = dict(turn)
            self._turn_seen = True
            self._show_thinking(self._thinking_text(self._turn))
            self._render_badge()
            self._note_viewing()
            return
        if self._sending and (self._awaiting_send or not self._turn_seen):
            # Our message is not on the server yet (or it answered before the
            # send it belongs to was accepted): no turn here means nothing.
            # The optimistic user/thinking rows stay, the input stays usable,
            # and only the POST's own answer or a turn seen live decides what
            # happens next -- an idle tick never finishes a send.
            return
        # The turn is over: paint the transcript it produced, once. The repaint
        # runs as its own task because removing widgets awaits the message
        # pump, which a timer callback must not block on.
        self._turn = None
        self._turn_seen = False
        # The reply has landed: the live line goes now, not one repaint later,
        # so no stale "thinking..." row is ever left over the transcript.
        self._clear_thinking()
        if self._sending:
            # The repaint below decides when the next queued follow-up starts:
            # it must not race the transcript it is repainting.
            self._finish_send()
        if not self._turn_painted:
            self._turn_painted = True
            _spawn(self, self._after_turn(data))
        else:
            tail_changed = (
                isinstance(incoming_messages, list)
                and bool(incoming_messages)
                and (not self._messages
                     or self._message_sig(incoming_messages[-1])
                         != self._message_sig(self._messages[-1]))
            )
            if (isinstance(incoming_messages, list)
                    and (incoming_total != self._total_messages or tail_changed)):
                _spawn(self, self._after_turn(data))
            else:
                self._run_next_queued()
        if self._should_keep_polling():
            # Keep polling while agents, worker tasks, or worker1's message
            # queue are still active.
            self._start_polling()
        else:
            self._stop_polling()

    async def _after_turn(self, data) -> None:
        """Paint the finished turn's transcript, then run what was queued."""
        await self._render_data(data)
        if not self._sending:
            self._run_next_queued()

    def _finish_send(self) -> None:
        """The send in flight is over: nothing is pending and the line waits.

        A queued follow-up is never released here. Only a turn's own end
        releases it (``_poll_once`` -> ``_after_turn`` -> ``_run_next_queued``,
        and the stop path), so posting a message can never start the next one
        while the turn it just started is still running: one turn at a time,
        strictly in FIFO order.
        """
        self._sending = False
        # The send is over, one way or another: no poll is waiting on it, and
        # the ``sending...`` line under the input goes with it (the live
        # ``thinking...`` row is what speaks for the turn from here).
        self._awaiting_send = False
        self._stop_spinner()
        self._end_loading()
        self._render_badge()

    # ------------------------------------------------------------------
    # Which chat the human is watching, and stopping its turn (ctrl+x)
    # ------------------------------------------------------------------

    async def _report_viewing(self, conversation_id, watching=True) -> None:
        """Tell the server which conversation is on screen (best effort).

        The answer decides whether a finished reply rings the phone: a chat
        the human is reading never does. An older client, an older server or a
        network hiccup simply means no such report, and the server then treats
        the reply as unwatched.
        """
        try:
            client = self.app.cockpit()
        except Exception:
            return
        if client is None:
            return
        setter = getattr(client, "set_viewing", None)
        if not callable(setter):
            return
        try:
            await asyncio.to_thread(setter, conversation_id, bool(watching))
        except Exception:
            pass

    def _note_viewing(self) -> None:
        if not self.conversation_id:
            return
        self._viewing_reported = True
        _spawn(self, self._report_viewing(self.conversation_id, True))

    def _clear_viewing(self) -> None:
        if not self._viewing_reported or not self.conversation_id:
            return
        self._viewing_reported = False
        _spawn(self, self._report_viewing(self.conversation_id, False))

    def _turn_running(self):
        """True while this conversation really runs a turn."""
        if self._sending:
            return True
        turn = self._turn
        return isinstance(turn, dict) and bool(turn.get("thinking", True))

    def action_stop_turn(self) -> None:
        """``ctrl+x``: stop the running turn, after one confirmation."""
        if not self._turn_running():
            # Idle: a calm no-op. Nothing is asked, nothing is stopped.
            self._set_chat_status("nothing is running")
            return
        self._show_stop_confirm()

    def _show_stop_confirm(self) -> None:
        if self._stop_confirm is not None:
            return
        try:
            log = self.query_one("#chat-log")
        except Exception:
            return
        card = StopConfirmRow(id="stop-confirm")
        log.mount(card)
        self._stop_confirm = card
        self._set_chat_status("stop this turn? y to stop, n to keep working")
        self._scroll_end(force=True)

    def _hide_stop_confirm(self) -> None:
        card = self._stop_confirm
        self._stop_confirm = None
        if card is None:
            return
        try:
            card.remove()
        except Exception:
            pass

    async def _resolve_stop(self, decision) -> None:
        """Answer the stop confirmation: ``stop`` or ``keep`` (cancel)."""
        if self._stop_confirm is None or self._stop_inflight:
            return
        if decision != "stop":
            # Cancelling leaves the turn exactly as it was.
            self._hide_stop_confirm()
            self._set_chat_status("still working")
            return
        client = self.app.cockpit()
        if client is None:
            self._hide_stop_confirm()
            self._set_chat_status(COCKPIT_NOT_CONFIGURED, error=True)
            return
        stop = getattr(client, "stop_turn", None)
        if not callable(stop):
            self._hide_stop_confirm()
            self._set_chat_status("stop: this server cannot stop a turn",
                                  error=True)
            return
        self._stop_inflight = True
        try:
            await asyncio.to_thread(stop, self.conversation_id)
        except CockpitError as exc:
            self._hide_stop_confirm()
            self._set_chat_status("stop: %s" % _cockpit_error_message(exc),
                                  error=True)
            return
        except Exception as exc:
            self._hide_stop_confirm()
            self._set_chat_status("stop: %s" % _clean(str(exc)), error=True)
            return
        finally:
            self._stop_inflight = False
        self._hide_stop_confirm()
        # The turn is over: no stale thinking line, an idle badge, and the
        # conversation ready for the next message.
        self._turn = None
        self._turn_seen = False
        self._turn_painted = True
        self._stop_spinner()
        self._stop_polling()
        self._retire_thinking("stopped", "dim italic")
        self._finish_send()
        self._render_badge()
        self._set_chat_status("stopped this turn")
        _spawn(self, self._reload_and_resume())

    async def _reload_and_resume(self) -> None:
        """Repaint the stopped turn's transcript, then run what was queued."""
        await self._load_transcript()
        if not self._sending:
            self._run_next_queued()

    def _keep_typed_text(self, text) -> None:
        if self._queue_edit_id is not None:
            # The input is a queued message's editor: a failed send of another
            # message never overwrites what is being edited there.
            return
        try:
            self.query_one("#chat-input", ChatTextArea).text = text
        except Exception:
            pass

    def _abandon_send_for_update(self, text, user_row=None, client_id=None) -> None:
        """Keep a message blocked by a fleet update; it runs once after.

        Unlike an unexpected disconnect, never shows ``disconnected`` and never
        wipes the log: shows ``fleet is updating`` and queues the message once,
        under the ``client_id`` the refused direct send already carried.
        """
        if user_row is not None:
            try:
                user_row.remove()
            except Exception:
                pass
            if self._optimistic_user_row is user_row:
                self._optimistic_user_row = None
                self._optimistic_user_text = ""
        self._end_loading()
        self._clear_thinking()
        self._finish_send()
        self._mark_updating(from_error=True)
        if self._supports_server_queue():
            _spawn(self, self._enqueue_on_server(text, front=True,
                                                 client_id=client_id))
        else:
            self._enqueue(text, front=True, client_id=client_id)
            self._scroll_end()

    def _abandon_send_for_disconnect(self, text, user_row=None, client_id=None) -> None:
        """Keep a message the disconnect interrupted; it runs after reconnect.

        The optimistic rows go (the queue paints its own), the message goes to
        the front of this conversation's queue, and the screen says
        ``disconnected``. Nothing the user typed is dropped, and the reconnect
        releases the queue the moment the cockpit answers again.

        ``client_id`` is that send's own id, carried into the queue: the cockpit
        may already have accepted the turn, and the same id is what stops the
        message from running twice.
        """
        if user_row is not None:
            try:
                user_row.remove()
            except Exception:
                pass
            if self._optimistic_user_row is user_row:
                self._optimistic_user_row = None
                self._optimistic_user_text = ""
        self._end_loading()
        self._clear_thinking()
        self._finish_send()
        if self._supports_server_queue():
            self._buffer_server_enqueue(text, front=True, client_id=client_id)
        else:
            self._enqueue(text, front=True, client_id=client_id)
            self._mark_disconnected()
            self._scroll_end()

    def _schedule_retry(self, text, thinking, user_row=None, client_id=None) -> None:
        """Retry a busy send exactly once, under the very same ``client_id``."""

        def fire():
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._submit(text, thinking, False,
                                              user_row=user_row,
                                              client_id=client_id))
            except Exception:
                pass

        try:
            delay = float(getattr(self, "_retry_delay", 1.0) or 0.0)
        except (TypeError, ValueError):
            delay = 1.0
        if delay > 0.0:
            # Never schedule a timer with a non-positive interval.
            self.set_timer(delay, fire)
        else:
            fire()

    def action_back(self) -> None:
        app = self.app
        # Esc is not a discard: what was typed but not sent stays this chat's
        # draft, and coming back to the chat restores it.
        self._save_draft()
        # Fire-and-forget pop (see NewConversationScreen.on_input_submitted).
        app.pop_screen()
        # The conversation list below reloads when we return to it.
        screen = app.screen
        reload = getattr(screen, "reload", None)
        if callable(reload):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(reload())
            except Exception:
                pass


class AgentLogScreen(Screen):
    """One agent's live log: a header, then that agent's own bounded lines.

    Opened by clicking an agent line of the chat's panel. While the agent is
    running (or queued) the screen re-reads ``agent_log`` every 1.5 s with one
    poll in flight at a time, and stops the timer the moment the agent is over
    or the screen closes. Closing while a poll is in flight is safe: the answer
    lands, sees ``is_mounted`` false, and touches nothing.
    """

    CSS = """
    AgentLogScreen { layout: vertical; }
    #agent-log-header { height: 1; padding: 0 1; }
    #agent-log-title { width: auto; height: 1; text-style: bold; }
    #agent-log-keys { width: 1fr; height: 1; text-align: right; color: $text-muted; }
    #agent-log-body { height: 1fr; padding: 0 1; }
    #agent-log-text { width: 1fr; height: auto; }
    #agent-log-status { height: 1; padding: 0 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "back", "Back", show=False),
                Binding("q", "back", "Close", show=False)]

    #: How often the screen asks the server for the log while the agent runs.
    POLL_INTERVAL = 1.5

    def __init__(self, conversation_id, agent, lines=None, **kwargs):
        super().__init__(**kwargs)
        self.conversation_id = str(conversation_id or "")
        self.agent = dict(agent or {})
        self._log_lines = [str(line) for line in (lines or []) if str(line)]
        # Tests set this to a tiny number; the contract is 1.5 s.
        self._poll_delay = self.POLL_INTERVAL
        self._poll_timer = None
        self._polling = False
        # Set once the modal is gone: a poll that lands afterwards must never
        # re-arm the timer it just lost.
        self._log_closed = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="agent-log-header"):
            yield NoSelectStatic(Text(""), id="agent-log-title")
            yield NoSelectStatic(Text(""), id="agent-log-keys")
        with VerticalScroll(id="agent-log-body"):
            yield NoSelectStatic(Text(""), id="agent-log-text")
        yield NoSelectStatic(Text(""), id="agent-log-status")

    def on_mount(self) -> None:
        self._render_header()
        self._render_lines()
        self._render_status("reading the log...")
        # One poll straight away: a click must show something, not wait a tick.
        _spawn(self, self._poll_once())
        if self._agent_running():
            self._start_timer()

    def on_unmount(self) -> None:
        self._log_closed = True
        self._stop_timer()

    def on_resize(self, event) -> None:
        # The title and the lines are clipped to the terminal width: a resize
        # repaints them from the lines already in hand.
        self._render_header()
        self._render_lines()

    def _agent_running(self) -> bool:
        return str(self.agent.get("status") or "") in ("running", "queued")

    def _start_timer(self) -> None:
        if self._poll_timer is not None or self._log_closed or not self.is_mounted:
            return
        try:
            delay = max(0.01, float(self._poll_delay))
        except (TypeError, ValueError):
            delay = self.POLL_INTERVAL
        self._poll_timer = self.set_interval(delay, self._poll_once)

    def _stop_timer(self) -> None:
        timer = self._poll_timer
        self._poll_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    async def _poll_once(self) -> None:
        """One read of this agent's log; the answer repaints and re-arms."""
        if self._polling or not self.conversation_id or not self.agent.get("id"):
            return
        if self._log_closed or not self.is_mounted:
            # The modal is gone (or going): never start a read for it.
            self._stop_timer()
            return
        client = self.app.cockpit()
        if client is None:
            self._stop_timer()
            return
        self._polling = True
        try:
            data = await asyncio.to_thread(client.agent_log, self.conversation_id,
                                           self.agent.get("id"))
        except CockpitError as exc:
            self._render_status("log: %s" % _cockpit_error_message(exc), error=True)
            if int(getattr(exc, "status", 0) or 0) == 404:
                # The agent is gone from the server: nothing more to read.
                self._stop_timer()
            return
        except Exception as exc:
            self._render_status("log: %s" % _clean(str(exc)), error=True)
            return
        finally:
            self._polling = False
        if not self.is_mounted:
            return
        data = data or {}
        for key in ("role", "provider", "model", "effort", "machine", "status"):
            if data.get(key) is not None:
                self.agent[key] = data[key]
        if isinstance(data.get("lines"), list):
            self._log_lines = [str(line) for line in data["lines"] if str(line)]
        self._render_header()
        self._render_lines()
        running = data.get("running")
        if running is None:
            running = self._agent_running()
        if running:
            try:
                pace = float(self._poll_delay)
            except (TypeError, ValueError):
                pace = self.POLL_INTERVAL
            self._render_status("live: refreshing every %.1fs" % pace)
            self._start_timer()
        else:
            self._stop_timer()
            self._render_status("finished: %s" % (self.agent.get("status") or "done"))

    def _render_header(self) -> None:
        try:
            ascii_only = bool(getattr(self.app, "ascii_only", False))
            width = max(0, int(self.size.width) - 2)
        except Exception:
            ascii_only, width = False, 0
        keys = _truncate(_clean("esc/q: close"), width, ascii_only)
        title = _clean(fleet_tui_model.agent_log_header(self.agent, ascii_only))
        if width:
            # The title never pushes the keys off the header line.
            title = _clip(title, max(0, width - len(keys) - 1), ascii_only)
        try:
            self.query_one("#agent-log-title", Static).update(
                Text(title, style="bold"))
        except Exception:
            pass
        try:
            self.query_one("#agent-log-keys", Static).update(Text(keys))
        except Exception:
            pass

    def _render_lines(self) -> None:
        body = "\n".join(self._log_lines) if self._log_lines else "(no log yet)"
        try:
            ascii_only = bool(getattr(self.app, "ascii_only", False))
            width = max(0, int(self.size.width) - 2)
        except Exception:
            ascii_only, width = False, 0
        if width:
            body = "\n".join(_clip(line, width, ascii_only)
                             for line in body.splitlines())
        # Read the scroll position before the new text changes it: a human who
        # scrolled up to read something keeps their place, and only a view that
        # was already at the end follows the log.
        scroller = None
        at_bottom = True
        try:
            scroller = self.query_one("#agent-log-body")
            at_bottom = scroller.scroll_offset.y >= scroller.max_scroll_y - 1
        except Exception:
            scroller = None
        try:
            self.query_one("#agent-log-text", Static).update(Text(_clean(body)))
        except Exception:
            pass
        if scroller is not None and at_bottom:
            try:
                scroller.scroll_end(animate=False)
            except Exception:
                pass

    def _render_status(self, text, error=False) -> None:
        try:
            self.query_one("#agent-log-status", Static).update(
                Text(_clean(str(text or "")), style="bold red" if error else "dim"))
        except Exception:
            pass

    def action_back(self) -> None:
        self._log_closed = True
        self._stop_timer()
        self.app.pop_screen()


class LogScreen(Screen):
    """The full log of one task (``l`` on the main screen).

    Wrapped, scrollable, Esc back. The log is fetched off the event loop
    (``_spawn``) before this screen is pushed, so no message handler ever
    awaits network I/O.
    """

    CSS = """
    LogScreen { layout: vertical; }
    #log-header { height: 1; padding: 0 1; }
    #log-title { width: auto; height: 1; text-style: bold; }
    #log-keys { width: 1fr; height: 1; text-align: right; color: $text-muted; }
    #log-body { height: 1fr; padding: 0 1; }
    #log-text { width: 1fr; height: auto; text-wrap: wrap; }
    """

    BINDINGS = [Binding("escape", "back", "Back", show=False)]

    def __init__(self, task_id, log_text="", truncated=False, **kwargs):
        super().__init__(**kwargs)
        self.task_id = str(task_id or "")
        self.log_text = str(log_text or "")
        self.truncated = bool(truncated)

    def compose(self) -> ComposeResult:
        with Horizontal(id="log-header"):
            yield NoSelectStatic(Text(""), id="log-title")
            yield NoSelectStatic(Text(""), id="log-keys")
        with VerticalScroll(id="log-body"):
            yield NoSelectStatic(Text(self.log_text or "(empty log)"), id="log-text")

    def on_mount(self) -> None:
        self._render_header()

    def on_resize(self, event) -> None:
        self._render_header()

    def _render_header(self) -> None:
        suffix = " (truncated)" if self.truncated else ""
        try:
            self.query_one("#log-title", Static).update(
                Text("log: %s%s" % (_clean(self.task_id), suffix))
            )
        except Exception:
            pass
        try:
            width = int(self.size.width) - 2
        except Exception:
            width = 0
        keys = _clean("esc: back")
        try:
            self.query_one("#log-keys", Static).update(
                Text(_truncate(keys, width, getattr(self.app, "ascii_only", False)))
            )
        except Exception:
            pass

    def action_back(self) -> None:
        self.app.pop_screen()


class NoteScreen(Screen):
    """The one-line note input for ``e`` (note + requeue a task).

    Enter prepares a ``note-requeue`` with the typed note: the prepare answer
    (pending id + summary) is armed on the app, this screen pops, and the
    main status line shows the summary before a second ``e`` confirms. Esc
    backs out without preparing anything. An empty note is refused.
    """

    CSS = """
    NoteScreen { layout: vertical; }
    #note-root { height: 1fr; padding: 1 2; }
    #note-task { height: 1; color: $text-muted; }
    #note-input { width: 1fr; }
    #note-error { height: 1; color: $error; }
    """

    BINDINGS = [Binding("escape", "back", "Cancel", show=False)]

    def __init__(self, task_id, **kwargs):
        super().__init__(**kwargs)
        self.task_id = str(task_id or "")
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="note-root"):
            yield NoSelectStatic(
                Text("note + requeue: %s" % _clean(self.task_id)),
                id="note-task")
            yield Input(
                placeholder="note for the requeued task, enter to prepare",
                id="note-input",
            )
            yield NoSelectStatic(Text(""), id="note-error")

    async def on_mount(self) -> None:
        try:
            self.query_one("#note-input", Input).focus()
        except Exception:
            pass

    def _set_error(self, text) -> None:
        try:
            self.query_one("#note-error", Static).update(Text(_clean(text)))
        except Exception:
            pass

    async def on_input_submitted(self, event) -> None:
        text = _clean(str(getattr(event, "value", "") or "")).strip()
        if not text:
            self._set_error("a note is required (esc to back out)")
            return
        if self._busy:
            return
        self._busy = True
        self._set_error("")
        try:
            self.query_one("#note-input", Input).disabled = True
        except Exception:
            pass
        _spawn(self, self._prepare(text))

    async def _prepare(self, note) -> None:
        app = self.app
        armed = await app._prepare_task_action("e", self.task_id, "note-requeue", note)
        self._busy = False
        if armed:
            # The summary is now in the main status line; a second ``e``
            # there confirms. Pop fire-and-forget (this screen's own pump
            # would deadlock if awaited here).
            app.pop_screen()
        else:
            try:
                self.query_one("#note-input", Input).disabled = False
            except Exception:
                pass
            self._set_error("prepare failed; see the status line")

    def action_back(self) -> None:
        self.app.pop_screen()


def _notes_scope_name(entry):
    """The scope name a ``list_notes()`` entry carries (``""`` when none)."""
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("scope") or "").strip()


def _notes_pending(entry):
    """The pending-suggestion count a ``list_notes()`` entry carries."""
    if not isinstance(entry, dict):
        return 0
    value = entry.get("pending_suggestions")
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


class NotesScreen(ModalScreen):
    """The notes viewer/editor (``n``): one note per scope, edited in place.

    The note itself lives on the cockpit (``GET``/``PUT /v1/notes/<scope>``),
    one scope per project plus the fleet-wide ``global`` one; this screen only
    reads it and writes it back.  Nothing here blocks the message pump: the
    mount spawns *one* task that lists the scopes and loads the one the
    dashboard opened on, so ``escape`` closes the screen even while a call is
    still in flight.  Every repaint of the scope row and every load is
    serialized and re-checked against the state it started from, so a call that
    lands late never paints over a scope the person has already left -- a
    superseded load never steals the cursor back either.

    Text typed but not saved is a *draft*: switching scope keeps it (the way
    the chat keeps an unsent message), coming back to that scope shows it
    again, reverting the text to what the server last sent drops it -- and
    ``escape`` keeps it too, because the dict holding the drafts belongs to the
    app, not to this screen.  A ``put_notes`` answering after that close still
    reports: on the dashboard's status line, through ``_report_status``.

    Saves are serialized on the app's own lock, so two quick ``ctrl+s`` presses
    queue instead of racing and the newer text always lands last; and the
    editor's document is only reloaded when the server really changed the text,
    which keeps the cursor and the undo history across the save.

    The scope row is ``HorizontalScroll`` of one-row borderless buttons: labels
    are truncated *before* the ``(N)`` badge is appended, so a long project name
    never pushes its pending-suggestion count out of view, and the button ids
    are index-based so ``foo.bar`` and ``foo-bar`` cannot collide.

    Below the editor sits the pending-suggestion pane (``#notes-suggestions``):
    one card per suggestion waiting for a person, each with Approve and Reject.
    A suggestion is only ever decided *here*, by hand, and the pane is repainted
    from the loaded scope's own list, so the buttons on screen always describe
    the note that is on screen -- switching scopes empties it before the next
    ``get_notes()`` is even awaited.  Approving writes the server's new text
    into the editor of the scope it belongs to (and drops that scope's draft),
    even when the person has moved to another scope meanwhile.
    """

    CSS = """
    NotesScreen { layout: vertical; }
    #notes-root { height: 1fr; padding: 0 1; }
    #notes-title { height: 1; color: $text-muted; }
    #notes-scopes { height: auto; min-height: 2; max-height: 3; border: none; padding: 0; }
    #notes-scopes Button { height: 1; min-width: 6; border: none; padding: 0 1; margin: 0 1 0 0; }
    #notes-scopes Button.active { background: $primary; color: $text; }
    #notes-editor { height: 1fr; }
    #notes-suggestions { height: auto; max-height: 12; border: none; padding: 0; }
    #notes-suggestions .notes-suggestion { height: auto; padding: 0; }
    #notes-suggestions Button { height: 1; min-width: 9; border: none; padding: 0 1; margin: 0 1 0 0; }
    #notes-actions { height: auto; }
    #notes-save { width: auto; min-width: 8; height: 1; border: none; padding: 0 1; }
    #notes-status { width: 1fr; height: 1; padding: 0 1; color: $text-muted; }
    """

    BINDINGS = [
        Binding("escape", "back", "Close", show=False, priority=True),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
        Binding("ctrl+left", "prev_scope", "Previous scope", show=False, priority=True),
        Binding("ctrl+right", "next_scope", "Next scope", show=False, priority=True),
    ]

    def __init__(self, cockpit, initial_scope="global", ascii_only=False,
                 drafts=None, save_lock=None, scope_gen=None, **kwargs):
        super().__init__(**kwargs)
        self.cockpit = cockpit
        scope = str(initial_scope or "").strip() or "global"
        #: The scope the dashboard opened this screen on; it always has a button.
        self._initial_scope = scope
        #: The scope the buttons and the status line describe.
        self._scope = scope
        #: The scope whose note is in the editor; ``None`` while loading/failed.
        self._loaded_scope = None
        #: The text the server last gave (or accepted) for ``_loaded_scope``.
        self._saved_text = ""
        #: Text typed and not saved, per scope, kept across scope switches -- and
        #: across a close/reopen: the app hands in its own dict, so a draft
        #: survives ``escape`` the way an unsent chat message does.  A bare
        #: screen (a test, a standalone harness) gets a fresh one.
        self._drafts = drafts if isinstance(drafts, dict) else {}
        #: One ``put_notes`` at a time (the app's own lock when it hands one in),
        #: so a second ``ctrl+s`` waits for the first write to answer and the
        #: newest text is always the one that lands last on the server.
        self._save_lock = save_lock if save_lock is not None else asyncio.Lock()
        #: Set by ``escape``: this screen is closing.  It has no status line to
        #: talk to any more, so a late answer reports on the dashboard instead.
        #: (Never ``_closed``: ``MessagePump`` owns that name.)
        self._notes_closed = False
        self.ascii_only = bool(ascii_only)
        #: ``[{"scope", "pending_suggestions"}, ...]``, ``global`` first.
        self._scopes = []
        #: Button id -> scope name (index-based ids: no two names can collide).
        self._scope_by_btn_id = {}
        #: Bumped by every load; a call carrying an older number is superseded.
        self._load_seq = 0
        #: Bumped by every successful save, per scope: a read that started
        #: before the save answered stale text and has to read again.
        self._scope_gen = scope_gen if isinstance(scope_gen, dict) else {}
        #: One repaint of the scope row at a time (see ``_render_scopes``).
        self._render_lock = asyncio.Lock()
        #: Why ``list_notes()`` failed, kept on the status line while it stays.
        self._list_error = ""
        #: The pending suggestions of the loaded scope, as the server sent them.
        self._suggestions = []
        #: Suggestion ids whose approve/reject is in flight (a double-click guard).
        self._inflight_suggestions = set()
        #: Button id -> suggestion id, one pair per card (index-based ids, so an
        #: arbitrary suggestion id never lands in a button id).
        self._approve_by_btn_id = {}
        self._reject_by_btn_id = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="notes-root"):
            yield NoSelectStatic(Text("notes"), id="notes-title")
            yield HorizontalScroll(id="notes-scopes")
            yield TextArea("", id="notes-editor", read_only=True)
            yield VerticalScroll(id="notes-suggestions")
            with Horizontal(id="notes-actions"):
                yield Button("save (ctrl+s)", id="notes-save")
                yield NoSelectStatic(Text(""), id="notes-status")

    def on_mount(self) -> None:
        """Paint on the first frame and fetch in the background, never inline.

        Awaiting the client here would keep this screen's message pump from
        going idle, and Textual only composites a frame on idle: the screen
        (and ``escape``) would freeze until the call returned.
        """
        self._focus_editor()
        self._spawn(self._bootstrap())

    def _spawn(self, coro):
        """Run ``coro`` as a task kept on this screen (see module ``_spawn``)."""
        return _spawn(self, coro)

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def _alive(self, seq=None, target=None) -> bool:
        """True while this screen still wants the answer that is coming back.

        ``is_mounted`` -- never ``app.screen is self`` -- is the liveness test:
        the command palette (``ctrl+p``) pushes another screen on top, and an
        answer landing under it must still reach this screen's editor.  A screen
        that ``escape`` has closed, on the other hand, wants nothing more.
        """
        if self._notes_closed or not self.is_mounted:
            return False
        if seq is not None and seq != self._load_seq:
            return False
        if target is not None and target != self._scope:
            return False
        return True

    def _editor(self):
        try:
            return self.query_one("#notes-editor", TextArea)
        except Exception:
            return None

    def _focus_editor(self) -> None:
        editor = self._editor()
        if editor is None:
            return
        try:
            editor.focus()
        except Exception:
            pass

    def _set_editor(self, text, read_only) -> None:
        editor = self._editor()
        if editor is None:
            return
        try:
            editor.read_only = bool(read_only)
        except Exception:
            pass
        try:
            editor.text = str(text or "")
        except Exception:
            pass

    def _apply_editor_lock(self) -> None:
        """Keep the editor writable only while it holds the scope's own note.

        The rule is one line -- read-only whenever ``_loaded_scope`` is not the
        scope on screen -- so a half-finished switch can never leave a stale
        note editable.
        """
        editor = self._editor()
        if editor is None:
            return
        locked = self._loaded_scope is None or self._loaded_scope != self._scope
        try:
            editor.read_only = bool(locked)
        except Exception:
            pass

    def _set_status(self, text) -> None:
        try:
            widget = self.query_one("#notes-status", Static)
        except Exception:
            return
        try:
            widget.update(Text(_clean(text)))
        except Exception:
            pass

    def _app_ref(self):
        """The app this screen belongs to, captured before an await.

        Once ``escape`` has popped the screen the widget tree is gone, so the
        reference has to be taken while it still resolves; a screen built off
        the app (a unit test) simply gets ``None``.
        """
        try:
            return self.app
        except Exception:
            return None

    def _report_status(self, app, text) -> None:
        """Say ``text`` on this screen's line, or on the dashboard once it's shut.

        A ``put_notes`` (or a decision) that answers *after* ``escape`` has no
        editable screen left to talk to, and the news still matters: the draft
        was either saved or is still local.  It goes to the app's own status
        line, on the reference captured when the call started.
        """
        if not self._notes_closed and self.is_mounted:
            self._set_status(text)
            return
        try:
            app._set_status(text)
        except Exception:
            pass

    def _restore_cursor(self, editor, cursor) -> None:
        """Put ``cursor`` back on ``editor``, clamped to the document it holds."""
        try:
            row, col = cursor
            row = int(row)
            col = int(col)
        except (TypeError, ValueError):
            return
        lines = str(editor.text or "").split("\n") or [""]
        row = max(0, min(row, len(lines) - 1))
        col = max(0, min(col, len(lines[row])))
        try:
            editor.cursor_location = (row, col)
        except Exception:
            pass

    def _scope_label(self, entry) -> str:
        """One scope button's label: ``name`` or ``name (N)``, badge never cut.

        A long project name is truncated *before* the count is appended, so the
        ``(N)`` badge always fits on the 80-column row.
        """
        scope = _notes_scope_name(entry)
        name = "Global" if scope == "global" else scope
        if len(name) > 20:
            name = _truncate(name, 20, self.ascii_only)
        pending = _notes_pending(entry)
        if pending > 0:
            return "%s (%d)" % (name, pending)
        return name

    def _stash_draft(self) -> None:
        """Keep the text typed into the scope being left, or drop a non-draft."""
        old = self._loaded_scope
        if old is None:
            return
        editor = self._editor()
        if editor is None:
            return
        text = str(editor.text or "")
        if text != self._saved_text:
            self._drafts[old] = text
        else:
            self._drafts.pop(old, None)

    def _sync_pending(self, target, count) -> None:
        """Put the server's pending-suggestion count on ``target``'s button."""
        try:
            number = int(count)
        except (TypeError, ValueError):
            number = 0
        if number < 0:
            number = 0
        for entry in self._scopes:
            if _notes_scope_name(entry) == target:
                entry["pending_suggestions"] = number
                return
        self._scopes.append({"scope": target, "pending_suggestions": number})

    def _decrement_pending(self, target) -> None:
        """Drop one pending suggestion from ``target``'s badge, never below 0."""
        for entry in self._scopes:
            if _notes_scope_name(entry) == target:
                entry["pending_suggestions"] = max(0, _notes_pending(entry) - 1)
                return

    # ------------------------------------------------------------------
    # The scope row
    # ------------------------------------------------------------------

    async def _fetch_scopes(self):
        """The scope list to paint, ``[global, ...]``, never raising.

        A real ``global`` entry from ``list_notes()`` is kept as it came (its
        ``pending_suggestions`` included) and only moved to index 0; a
        zero-count ``global`` is synthesized only when the answer omitted it.
        The scope this screen opened on is always present too, so the row can
        highlight it even when the server does not know it yet.
        """
        entries = None
        try:
            entries = await asyncio.to_thread(self.cockpit.list_notes)
            self._list_error = ""
        except Exception as exc:
            self._list_error = "could not list notes: %s" % (
                _clean(str(exc)) or "list_notes failed")
        scopes = []
        seen = set()
        if isinstance(entries, (list, tuple)):
            for entry in entries:
                scope = _notes_scope_name(entry)
                if not scope or scope in seen:
                    continue
                seen.add(scope)
                scopes.append({"scope": scope,
                               "pending_suggestions": _notes_pending(entry)})
        for index, entry in enumerate(scopes):
            if entry["scope"] == "global":
                scopes.insert(0, scopes.pop(index))
                break
        else:
            scopes.insert(0, {"scope": "global", "pending_suggestions": 0})
        seen.add("global")
        if self._initial_scope not in seen:
            scopes.append({"scope": self._initial_scope, "pending_suggestions": 0})
        return scopes

    async def _render_scopes(self) -> None:
        """Repaint the scope row from ``self._scopes``, one repaint at a time.

        Two repaints that start together would otherwise interleave their
        ``remove_children``/``mount`` pairs and mount a button id that the other
        one has not removed yet (``DuplicateIds``); the lock makes the last
        repaint started the last one painted.
        """
        if not self.is_mounted:
            return
        try:
            container = self.query_one("#notes-scopes", HorizontalScroll)
        except Exception:
            return
        buttons = []
        scope_by_btn_id = {}
        for index, entry in enumerate(self._scopes):
            scope = _notes_scope_name(entry)
            if not scope:
                continue
            btn_id = "notes-scope-%d" % index
            scope_by_btn_id[btn_id] = scope
            classes = "notes-scope active" if scope == self._scope else "notes-scope"
            buttons.append(
                Button(self._scope_label(entry), id=btn_id, classes=classes,
                       compact=True, flat=True)
            )
        async with self._render_lock:
            if not self.is_mounted:
                return
            await container.remove_children()
            if not self.is_mounted:
                return
            if buttons:
                await container.mount(*buttons)
            self._scope_by_btn_id = scope_by_btn_id
            # Remounting empties the row, which clamps its scroll back to the
            # left: the active scope goes back into view with it.
            self._paint_scope_highlight(self._scope, scroll=True)

    def _paint_scope_highlight(self, target, scroll=False) -> None:
        """Mark ``target``'s button active, optionally scrolling it into view.

        Called synchronously, before the load it announces is awaited: the
        highlight and the scroll position must describe the scope the person
        asked for, not whichever load happens to answer last.  The scroll goes
        through ``immediate=True`` -- Textual otherwise defers it to the next
        refresh, and the row would paint one frame (or one repaint) behind.
        """
        for btn_id, scope in list(self._scope_by_btn_id.items()):
            try:
                button = self.query_one("#" + btn_id, Button)
            except Exception:
                continue
            try:
                button.set_class(scope == target, "active")
            except Exception:
                pass
            if scroll and scope == target:
                try:
                    button.scroll_visible(animate=False, immediate=True)
                except Exception:
                    pass

    def _switch_scope(self, target) -> None:
        """Go to ``target``: highlight it now, load it in the background."""
        target = str(target or "global")
        if target == self._scope and self._loaded_scope == target:
            return
        self._scope = target
        self._apply_editor_lock()
        self._paint_scope_highlight(target, scroll=True)
        self._spawn(self._load_scope(target))

    def _cycle_scope(self, step) -> None:
        names = [scope for scope in (_notes_scope_name(entry) for entry in self._scopes)
                 if scope]
        if not names:
            return
        try:
            index = names.index(self._scope)
        except ValueError:
            index = 0
        self._switch_scope(names[(index + step) % len(names)])

    # ------------------------------------------------------------------
    # The pending-suggestion cards
    # ------------------------------------------------------------------

    def _suggestion_lines(self, entry) -> str:
        """One suggestion as the lines its card shows: who, why, how, what."""
        author = _clean(entry.get("author") or "") or "anonymous"
        mode = _clean(entry.get("mode") or "") or "append"
        reason = _clean(entry.get("reason") or "") or "none given"
        text = _clean(entry.get("text") or "")
        return "\n".join([
            "%s suggests %s" % (author, mode),
            "reason: %s" % reason,
            "text: %s" % text,
        ])

    async def _render_suggestions(self) -> None:
        """Repaint the suggestion pane from ``self._suggestions``.

        Built like the scope row: the widgets come from the state first, then
        the whole set is swapped in under the *same* ``_render_lock``, because
        two repaints that started together would otherwise interleave their
        ``remove_children``/``mount`` pairs and mount an id the other has not
        removed yet (``DuplicateIds``).  An empty list paints one plain notice
        and *no* button, so a card can never outlive the suggestion it belongs
        to -- that is what keeps a switch away from a scope with pending
        suggestions from leaving its Approve/Reject buttons behind.
        """
        if not self.is_mounted:
            return
        try:
            container = self.query_one("#notes-suggestions", VerticalScroll)
        except Exception:
            return
        cards = []
        approve_by_btn_id = {}
        reject_by_btn_id = {}
        for index, entry in enumerate(self._suggestions):
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("id") or "")
            approve_id = "notes-approve-%d" % index
            reject_id = "notes-reject-%d" % index
            busy = not sid or sid in self._inflight_suggestions
            if not busy:
                approve_by_btn_id[approve_id] = sid
                reject_by_btn_id[reject_id] = sid
            cards.append(
                Vertical(
                    NoSelectStatic(Text(self._suggestion_lines(entry))),
                    Horizontal(
                        Button("approve", id=approve_id, classes="notes-approve",
                               compact=True, flat=True, disabled=busy),
                        Button("reject", id=reject_id, classes="notes-reject",
                               compact=True, flat=True, disabled=busy),
                    ),
                    classes="notes-suggestion",
                )
            )
        if not cards:
            cards.append(NoSelectStatic(
                Text("No pending suggestions", style="dim"),
                classes="notes-suggestion-empty",
            ))
        async with self._render_lock:
            if not self.is_mounted:
                return
            await container.remove_children()
            if not self.is_mounted:
                return
            await container.mount(*cards)
            self._approve_by_btn_id = approve_by_btn_id
            self._reject_by_btn_id = reject_by_btn_id

    # ------------------------------------------------------------------
    # Loading and saving
    # ------------------------------------------------------------------

    async def _bootstrap(self) -> None:
        """The one task the mount spawns: scopes, the row, then the note."""
        self._scopes = await self._fetch_scopes()
        if not self.is_mounted:
            return
        await self._render_scopes()
        if not self.is_mounted:
            return
        await self._load_scope(self._scope)

    async def _load_scope(self, target) -> None:
        """Read ``target``'s note into the editor, safely.

        The previous scope's text, its suggestion cards and its highlight go
        away *before* the call is awaited, so the row never shows one scope
        while the editor (or the suggestion pane) shows another -- and a
        ``get_notes()`` that then fails leaves no card of the scope just left
        behind to approve.  The answer is applied only while it is still the
        newest load for the scope that is on screen; anything else is dropped
        without touching the cursor, the scroll position or the editor.
        """
        target = str(target or "global")
        self._stash_draft()
        self._scope = target
        self._loaded_scope = None
        self._saved_text = ""
        self._load_seq += 1
        seq = self._load_seq
        gen = self._scope_gen.get(target, 0)
        self._set_editor("", read_only=True)
        self._set_status("loading %s" % target)
        self._suggestions = []
        await self._render_suggestions()
        await self._render_scopes()
        if not self._alive(seq, target):
            return
        try:
            doc = await asyncio.to_thread(self.cockpit.get_notes, target)
        except Exception as exc:
            if not self._alive(seq, target):
                return
            self._loaded_scope = None
            self._saved_text = ""
            self._set_editor("", read_only=True)
            # Nothing loaded, so nothing to approve: the pane says so at once.
            self._suggestions = []
            await self._render_suggestions()
            await self._render_scopes()
            self._set_status("could not load %s: %s" % (
                target, _clean(str(exc)) or "get_notes failed"))
            return
        if not self._alive(seq, target):
            return
        if self._scope_gen.get(target, 0) != gen:
            # Saved while this read was in flight: what came back is stale.
            if self._scope == target:
                await self._load_scope(target)
            return
        content = doc.get("content") if isinstance(doc, dict) else ""
        if not isinstance(content, str):
            content = ""
        self._loaded_scope = target
        self._saved_text = content
        draft = self._drafts.pop(target, None)
        self._set_editor(content if draft is None else draft, read_only=False)
        self._suggestions = self._normalized_suggestions(doc)
        self._sync_pending(target, len(self._suggestions))
        self._set_status(self._list_error)
        await self._render_scopes()
        await self._render_suggestions()

    @staticmethod
    def _normalized_suggestions(doc):
        """The pending suggestions a ``get_notes()`` answer carries, as a list."""
        suggestions = doc.get("suggestions") if isinstance(doc, dict) else None
        if not isinstance(suggestions, list):
            return []
        return [dict(entry) for entry in suggestions if isinstance(entry, dict)]

    async def _save(self) -> None:
        """Write the editor's text back to the loaded scope.

        ``target`` and ``text`` are read *before* the lock is awaited, so the
        two quick ``ctrl+s`` presses of a keyboard repeat queue up: the second
        ``put_notes`` only leaves after the first has answered, and the newer
        text is therefore always the one that lands last on the server.  The
        lock belongs to the app, so a screen reopened mid-save queues behind it
        rather than racing it.

        The document is only reloaded when the server actually changed the text
        (a normalizing server adding a trailing newline): the ``TextArea.text``
        setter resets the cursor to the top and throws the undo history away, so
        an echo of the text that is already in the editor is left alone.  When
        the text really is replaced, the cursor is put back where it was.
        """
        app = self._app_ref()
        target = self._loaded_scope
        editor = self._editor()
        if target is None or target != self._scope or editor is None:
            self._set_status("nothing loaded to save")
            return
        text = str(editor.text or "")
        self._set_status("saving %s" % target)
        async with self._save_lock:
            try:
                res = await asyncio.to_thread(self.cockpit.put_notes, target, text)
            except Exception as exc:
                # The typed text stays exactly where it is (in the editor, or as
                # the scope's draft); a failed save never writes over it.  After
                # ``escape`` that draft is the app's, and the dashboard is the
                # line that can still say the save failed.
                self._report_status(app, "could not save %s: %s" % (
                    target, _clean(str(exc)) or "put_notes failed"))
                return
            self._scope_gen[target] = self._scope_gen.get(target, 0) + 1
            saved = text
            if isinstance(res, dict) and isinstance(res.get("content"), str):
                saved = res["content"]
            if (not self._notes_closed and self.is_mounted
                    and self._loaded_scope == target):
                self._saved_text = saved
                current = self._editor()
                if (current is not None and saved != text
                        and str(current.text or "") == text):
                    cursor = current.cursor_location
                    try:
                        current.text = saved
                    except Exception:
                        pass
                    else:
                        self._restore_cursor(current, cursor)
            elif self._drafts.get(target) == text:
                # The scope was left (or the screen closed) while the save ran:
                # the draft it came from is now on the server, so it is not a
                # draft any more.
                self._drafts.pop(target, None)
            self._report_status(app, "saved %s" % target)

    # ------------------------------------------------------------------
    # Deciding a suggestion
    # ------------------------------------------------------------------

    async def _approve(self, suggestion_id) -> None:
        """Accept one suggestion, then bring the scope it changed back in step.

        Every state change that follows the answer is made *synchronously*
        before the repaint is awaited, so a switch or a save that starts during
        that repaint can never see half of this decision.  The scope that was
        on screen when the button was pressed is kept in ``target``: the
        suggestion itself names the scope it belongs to (``mut_scope``), and the
        two can differ once the person has moved on -- in that case the active
        scope's editor and cards are left exactly as they are.
        """
        sid = str(suggestion_id or "")
        if not sid or sid in self._inflight_suggestions:
            return
        app = self._app_ref()
        self._inflight_suggestions.add(sid)
        target = self._scope
        res = None
        error = None
        try:
            res = await asyncio.to_thread(
                self.cockpit.approve_note_suggestion, sid)
        except Exception as exc:
            error = exc
        finally:
            self._inflight_suggestions.discard(sid)
        if error is not None:
            self._report_status(app, "could not approve: %s" % (
                _clean(str(error)) or "approve failed"))
            # The card was painted *disabled and unmapped* while this call was
            # in flight (a repaint that ran meanwhile, of another card or from
            # a scope switch, sees the id as busy).  The guard is released now,
            # so repaint: without this the card left on screen would keep dead
            # Approve/Reject buttons until the scope were reloaded.
            if not self._notes_closed and self.is_mounted:
                await self._render_suggestions()
            return
        doc = res if isinstance(res, dict) else {}
        suggestion = doc.get("suggestion")
        suggestion = suggestion if isinstance(suggestion, dict) else {}
        mut_scope = str(suggestion.get("scope") or target or self._scope)
        new_content = doc.get("content")
        # From here to the first ``await`` everything is applied at once.
        self._scope_gen[mut_scope] = self._scope_gen.get(mut_scope, 0) + 1
        self._decrement_pending(mut_scope)
        # The server's text is now the truth for that scope: a draft that was
        # typed against the pre-approval note would silently shadow it.  That
        # holds after ``escape`` too -- the draft is the app's, and it is stale
        # either way -- so the pop comes before the liveness check.
        self._drafts.pop(mut_scope, None)
        if self._notes_closed or not self.is_mounted:
            self._report_status(app, "approved %s in %s" % (sid, mut_scope))
            return
        need_reload = False
        if self._scope == mut_scope and self._loaded_scope == mut_scope:
            self._load_seq += 1
            if isinstance(new_content, str):
                self._saved_text = new_content
                editor = self._editor()
                if editor is not None:
                    try:
                        editor.text = new_content
                    except Exception:
                        pass
            self._suggestions = [item for item in self._suggestions
                                 if str(item.get("id") or "") != sid]
        elif self._scope == mut_scope:
            # The scope is on screen but its note is not: a read of it may be
            # in flight, and it started before this approval.  Superseding it
            # now means the pre-approval snapshot can never be painted, and the
            # reload below reads the approved text instead.
            self._load_seq += 1
            need_reload = True
        self._set_status("approved %s in %s" % (sid, mut_scope))
        await self._render_scopes()
        if self.is_mounted and self._scope == mut_scope and self._loaded_scope == mut_scope:
            await self._render_suggestions()
        if need_reload and self.is_mounted and self._scope == mut_scope:
            await self._load_scope(mut_scope)

    async def _reject(self, suggestion_id) -> None:
        """Refuse one suggestion: the note and the editor are left untouched."""
        sid = str(suggestion_id or "")
        if not sid or sid in self._inflight_suggestions:
            return
        app = self._app_ref()
        self._inflight_suggestions.add(sid)
        target = self._scope
        res = None
        error = None
        try:
            res = await asyncio.to_thread(
                self.cockpit.reject_note_suggestion, sid)
        except Exception as exc:
            error = exc
        finally:
            self._inflight_suggestions.discard(sid)
        if error is not None:
            self._report_status(app, "could not reject: %s" % (
                _clean(str(error)) or "reject failed"))
            # Same reason as ``_approve``: hand the card its buttons back.
            if not self._notes_closed and self.is_mounted:
                await self._render_suggestions()
            return
        doc = res if isinstance(res, dict) else {}
        suggestion = doc.get("suggestion")
        suggestion = suggestion if isinstance(suggestion, dict) else {}
        mut_scope = str(suggestion.get("scope") or target or self._scope)
        self._scope_gen[mut_scope] = self._scope_gen.get(mut_scope, 0) + 1
        self._decrement_pending(mut_scope)
        need_reload = False
        # A rejection changes no note, so neither the editor nor a draft moves.
        # The news still has somewhere to go after ``escape``: the dashboard.
        if self._notes_closed or not self.is_mounted:
            self._report_status(app, "rejected %s in %s" % (sid, mut_scope))
            return
        if self._scope == mut_scope and self._loaded_scope == mut_scope:
            self._suggestions = [item for item in self._suggestions
                                 if str(item.get("id") or "") != sid]
        elif self._scope == mut_scope:
            self._load_seq += 1
            need_reload = True
        self._set_status("rejected %s in %s" % (sid, mut_scope))
        await self._render_scopes()
        if self.is_mounted and self._scope == mut_scope and self._loaded_scope == mut_scope:
            await self._render_suggestions()
        if need_reload and self.is_mounted and self._scope == mut_scope:
            await self._load_scope(mut_scope)

    # ------------------------------------------------------------------
    # Messages and keys
    # ------------------------------------------------------------------

    def on_button_pressed(self, event) -> None:
        btn_id = str(getattr(getattr(event, "button", None), "id", "") or "")
        scope = self._scope_by_btn_id.get(btn_id)
        if scope is not None:
            event.stop()
            self._switch_scope(scope)
            return
        if btn_id == "notes-save":
            event.stop()
            self.action_save()
            return
        sid = self._approve_by_btn_id.get(btn_id)
        if sid is not None:
            event.stop()
            self.action_approve(sid)
            return
        sid = self._reject_by_btn_id.get(btn_id)
        if sid is not None:
            event.stop()
            self.action_reject(sid)

    def action_save(self) -> None:
        """``ctrl+s`` (or the save button): write the note back, not awaited."""
        self._spawn(self._save())

    def action_approve(self, suggestion_id) -> None:
        """A card's Approve button: accept that suggestion, not awaited."""
        self._spawn(self._approve(suggestion_id))

    def action_reject(self, suggestion_id) -> None:
        """A card's Reject button: refuse that suggestion, not awaited."""
        self._spawn(self._reject(suggestion_id))

    def action_next_scope(self) -> None:
        """``ctrl+right``: the next scope in the row."""
        self._cycle_scope(1)

    def action_prev_scope(self) -> None:
        """``ctrl+left``: the previous scope in the row."""
        self._cycle_scope(-1)

    def action_back(self) -> None:
        """``escape``: keep the draft, then close the screen, in-flight calls and all.

        Typed-but-unsaved text is stashed first, on the dict the app owns, so
        reopening the notes (``n``) shows it again -- and a call still in flight
        reports on the dashboard instead of a screen that no longer exists.
        ``_loaded_scope`` goes to ``None`` so nothing can mistake the closed
        screen for one that still holds a note.
        """
        self._stash_draft()
        self._notes_closed = True
        self._loaded_scope = None
        self.app.pop_screen()


def _map_text(frame):
    """A ``fleet_tui_map.MapFrame`` as a rich ``Text`` (colours from its spans)."""
    text = Text()
    for index, pieces in enumerate(frame.segments()):
        if index:
            text.append("\n")
        for chunk, color in pieces:
            if color:
                text.append(chunk, style=color)
            else:
                text.append(chunk)
    return text


class MapScreen(Screen):
    """The text-only fleet map: the launch splash, or ``g`` on the main screen.

    Draws ``fleet_tui_map``'s picture -- ``you`` on top, then ``queue``, the
    runner machines with their online dots and rolling cpu sparklines, then the
    provider boxes -- from the data the app already holds (the local snapshot
    cache on open, the last applied refresh afterwards).  Opening it never
    touches the network and never waits on a fetch.

    With ``splash=True`` it is the short launch splash: it paints at once from
    the cache, skips on any key press or click, and auto-dismisses after
    ``splash_seconds`` (2 s by default).  Opened with ``g`` it stays until
    ``g``, Esc or ``q``.  The animation timer stops on unmount, so a closed map
    costs no idle cpu.

    The cpu sparkline is fed by the *app* (``histories``), one sample per data
    refresh, so animation ticks never overwrite it and closing and reopening
    the map keeps the history it had built up.
    """

    CSS = """
    MapScreen { layout: vertical; }
    #map-body { width: 1fr; height: 1fr; }
    """

    BINDINGS = [
        Binding("g", "close", "Map", show=False),
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
    ]

    # The keys its own bindings close it with; every other key is swallowed
    # while the map is up (see ``on_key``).
    CLOSE_KEYS = ("g", "escape", "q")

    def __init__(
        self,
        state_provider=None,
        state=None,
        splash=False,
        splash_seconds=2.0,
        ascii_only=False,
        histories=None,
        interval=0.25,
        **kwargs
    ):
        super().__init__(**kwargs)
        # The app hands in a callable so the map follows live updates while it
        # is open; a plain ``state`` dict is the offline/splash path.
        self.state_provider = state_provider
        self._state = dict(state or {})
        self.splash = bool(splash)
        try:
            seconds = float(splash_seconds)
        except (TypeError, ValueError):
            seconds = 2.0
        # A splash never outlives the 2 s budget, and a zero/negative value
        # (a bad config) still shows the picture for a moment.
        self.splash_seconds = seconds if 0 < seconds <= 2.0 else 2.0
        self.ascii_only = bool(ascii_only)
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            interval = 0.25
        # A timer is never scheduled with a non-positive or infinite interval
        # (textual would divide by it).
        if not math.isfinite(interval) or interval <= 0:
            interval = 0.25
        self._interval = interval
        # One rolling cpu history per machine name.  The app owns the dict and
        # hands the same one to every map it opens (so the history survives a
        # close/reopen); a bare ``MapScreen`` gets its own empty one.
        self._history = histories if isinstance(histories, dict) else {}
        self._frame = 0
        self._timer = None
        self._splash_timer = None
        self._dismissed = False
        self._frame_obj = None
        # Real provider logos (``textual-image``) over the provider boxes, keyed
        # by the provider.  Empty is the normal state: the coloured text badge
        # the frame already drew is the fallback.
        self._logo_widgets = {}
        self._logo_images = {}
        self._logo_signature = None
        self._logo_pending = False
        self._logo_run = 0

    def compose(self) -> ComposeResult:
        yield NoSelectStatic(Text(""), id="map-body")

    def on_mount(self) -> None:
        self._paint()
        if self._dismissed:
            return
        try:
            self._timer = self.set_interval(self._interval, self._tick)
        except Exception:
            self._timer = None
        if self.splash:
            try:
                self._splash_timer = self.set_timer(
                    self.splash_seconds, self._splash_done
                )
            except Exception:
                self._splash_timer = None

    # ------------------------------------------------------------------
    # State + painting
    # ------------------------------------------------------------------

    def _state_now(self):
        """The current picture state (the app's live provider, else the seed)."""
        if self.state_provider is not None:
            try:
                state = self.state_provider() or {}
            except Exception:
                state = None
            if isinstance(state, dict) and state:
                self._state = state
        return self._state or {}

    def map_text(self) -> str:
        """Plain text of the map currently painted (one line per row)."""
        try:
            renderable = self.query_one("#map-body", Static).render()
        except Exception:
            renderable = None
        plain = getattr(renderable, "plain", None)
        if isinstance(plain, str):
            return plain
        if self._frame_obj is not None:
            return self._frame_obj.plain
        return ""

    def _paint(self, size=None) -> None:
        """Repaint for ``size`` (a ``(width, height)`` pair) or the current one."""
        state = self._state_now()
        if size is None:
            try:
                widget_size = self.size
                size = (int(widget_size.width), int(widget_size.height))
            except Exception:
                size = (80, 24)
        width, height = size
        frame = fleet_tui_map.render_map(
            state,
            width=width or 80,
            height=height or 24,
            frame=self._frame,
            ascii_only=self.ascii_only,
            histories=self._history,
            hint="any key: skip" if self.splash else None,
        )
        self._frame_obj = frame
        try:
            self.query_one("#map-body", Static).update(_map_text(frame))
        except Exception:
            pass
        # The provider badges are images when this terminal can draw them and
        # ``textual-image`` is usable; otherwise the frame's own coloured text
        # badge is already painted and stays.
        self._schedule_logos()

    def on_resize(self, event) -> None:
        """Repaint for the new viewport: the picture is drawn to exact cells."""
        size = getattr(event, "size", None)
        try:
            size = (int(size.width), int(size.height))
        except Exception:
            size = None
        self._paint(size)

    def _tick(self) -> None:
        if self._dismissed:
            return
        self._frame += 1
        self._paint()

    # ------------------------------------------------------------------
    # Optional provider logos (textual-image); text badges otherwise
    # ------------------------------------------------------------------

    def _images_mode(self):
        """``"logos"`` when real logos should render here, else ``"badges"``."""
        return "logos" if _images_supported(self.ascii_only) else "badges"

    def _schedule_logos(self) -> None:
        """Mount the frame's provider logos without blocking the paint.

        The map repaints on a timer, so this only ever hands the work to the
        app's own loop: a pass already on its way swallows the tick, and the
        pass itself does nothing when the boxes did not move (a mounted logo
        stays mounted, exactly where it is).
        """
        if self._logo_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._logo_pending = True
        self._logo_run += 1
        try:
            loop.create_task(self._sync_logos(self._logo_run))
        except Exception:
            self._logo_pending = False

    async def _sync_logos(self, run=None) -> None:
        """Put a real ``textual-image`` badge over every provider box.

        Best effort throughout: no ``textual-image``, no Pillow, a terminal
        that draws no images, ``FLEET_TUI_IMAGES=0`` or an image that will not
        render all leave the coloured text badge the frame already painted.
        The cells come from the frame itself (``MapFrame.boxes``), so a logo
        always lands exactly on the box it belongs to.
        """
        self._logo_pending = False
        try:
            if not _images_supported(self.ascii_only):
                await self._remove_logos()
                return
            body = self.query_one("#map-body")
            region = body.content_region
            boxes = [
                box for box in (getattr(self._frame_obj, "boxes", ()) or ())
                if box.get("kind") == "provider" and box.get("key")
            ]
            if not boxes:
                await self._remove_logos()
                return
            wanted = {}
            for box in boxes:
                key = str(box.get("key") or "")
                wanted[key] = (
                    int(region.x + int(box.get("badge_x", box.get("x", 0) + 1))),
                    int(region.y + int(box.get("badge_y", box.get("y", 0) + 1))),
                    max(1, int(box.get("badge_width", LOGO_WIDTH))),
                    max(1, int(box.get("badge_height", LOGO_HEIGHT))),
                )
            if (self._logo_signature == tuple(sorted(wanted.items()))
                    and set(self._logo_widgets) == set(wanted)):
                return
            logo_cls = _logo_widget_class()
            if logo_cls is None:
                await self._remove_logos()
                return
            for key in wanted:
                if not self._logo_images.get(key):
                    self._logo_images[key] = await asyncio.to_thread(
                        _logo_image, key
                    )
            if any(not self._logo_images.get(key) for key in wanted):
                # A provider with no usable logo: mounting the others would
                # replace three good badges with two, so all stay text.
                await self._remove_logos()
                return
            keep = set()
            for key, (x, y, width, height) in wanted.items():
                try:
                    widget = self._logo_widgets.get(key)
                    if widget is None or not widget.is_mounted:
                        widget = _make_logo_widget(
                            logo_cls, self._logo_images[key], provider=key
                        )
                        if not _place_logo(widget, x, y, width, height):
                            await self._remove_logos()
                            return
                        result = self.mount(widget)
                        if result is not None:
                            await result
                        self._logo_widgets[key] = widget
                    elif not _place_logo(widget, x, y, width, height):
                        await self._remove_logos()
                        return
                    keep.add(key)
                except Exception:
                    await self._remove_logos()
                    return
            for key in [k for k in self._logo_widgets if k not in keep]:
                try:
                    await _remove_widget(self._logo_widgets.pop(key))
                except Exception:
                    self._logo_widgets.pop(key, None)
            self._logo_signature = tuple(sorted(wanted.items()))
        except Exception:
            try:
                await self._remove_logos()
            except Exception:
                self._logo_widgets = {}

    async def _remove_logos(self) -> None:
        """Drop every mounted logo (the text badges are untouched beneath)."""
        for key, widget in list(getattr(self, "_logo_widgets", {}).items()):
            try:
                await _remove_widget(widget)
            except Exception:
                pass
        self._logo_widgets = {}
        self._logo_signature = None

    # ------------------------------------------------------------------
    # Dismissal (any key/click on the splash, ``g``/Esc/``q`` on the map)
    # ------------------------------------------------------------------

    def _stop_timers(self) -> None:
        for attr in ("_timer", "_splash_timer"):
            timer = getattr(self, attr, None)
            setattr(self, attr, None)
            if timer is not None:
                try:
                    timer.stop()
                except Exception:
                    pass

    def _pop(self) -> None:
        """Dismiss this screen once: stop the timers, then pop if on top."""
        if self._dismissed:
            return
        self._dismissed = True
        self._stop_timers()
        try:
            if self.app.screen is self:
                self.app.pop_screen()
        except Exception:
            pass

    def _splash_done(self) -> None:
        if self.splash:
            self._pop()

    def on_key(self, event) -> None:
        # The splash is skipped by ANY key: it is shown for a moment, never a
        # gate in front of the dashboard.
        if self.splash:
            self._swallow(event)
            self._pop()
            return
        key = str(getattr(event, "key", "") or "")
        if key in self.CLOSE_KEYS:
            # Its own bindings close it; let the binding dispatch them.
            return
        # Every other key (a task action, a filter, the help panel) acts on
        # the dashboard hidden underneath, so it is swallowed here instead.
        self._swallow(event)

    @staticmethod
    def _swallow(event) -> None:
        try:
            event.prevent_default()
            event.stop()
        except Exception:
            pass

    def on_click(self, event) -> None:
        if not self.splash:
            return
        try:
            event.stop()
        except Exception:
            pass
        self._pop()

    def action_close(self) -> None:
        self._pop()

    def on_unmount(self) -> None:
        self._dismissed = True
        self._stop_timers()
        # The screen's children go with it; the bookkeeping must not outlive
        # them, or a reopened map would reuse a widget that is already gone.
        self._logo_widgets = {}
        self._logo_signature = None


# The roles the settings screen edits, in display order, and the three columns
# each row cycles.  No provider or model name is written here: the catalog that
# ``GET /v1/settings/ai`` answers with is the one source, so adding a provider
# or a model stays ONE entry in ``fleet_ai_config`` with no change in the TUI.
SETTINGS_ROLES = ("boss", "worker", "critic")
SETTINGS_COLUMNS = ("provider", "model", "effort")
#: What a successful save says: no restart is involved, so the words say when
#: the change is picked up.
SETTINGS_SAVED = "saved - applies on next message/task"
#: What a project save with no edited row says: nothing was written, so every
#: row keeps following the global defaults.
SETTINGS_UNCHANGED = "nothing edited - the project is unchanged"


class SettingsScreen(Screen):
    """Which provider/model/effort each AI role runs on: the ``s`` screen.

    One scope at a time -- ``global (default)`` or one registered project --
    with three rows (``boss``, ``worker``, ``critic``).  Up/down picks the row,
    left/right cycles the value under the cursor, Tab moves between the
    provider, model and effort cells, and a model that cannot serve the role
    (a Claude model for the worker, say) is never offered: every list comes
    from the catalog, per role.  ``boss`` follows the same rule, so a project
    may put its own planner conversation on Claude (``sonnet``/``opus`` with
    their effort levels) without touching the global row -- the pinned admin
    boss keeps the global Neon role, and a planner is never offered to
    ``worker``.

    Nothing is written before ``enter``: the draft (never the stored settings)
    is put through ``PUT /v1/settings/ai`` off the UI thread, so the screen
    cannot freeze on the network, and the confirmation says the change applies
    on the next message or task -- no restart.  A global save carries all three
    roles; a project save carries only the roles edited while that project was
    on screen, so a row left alone keeps following the global default instead
    of being frozen into an override.  ``R`` drops a project's overrides, back
    to the global defaults.  Esc closes immediately, even while a save is in
    flight: the answer then lands on a screen that is no longer mounted, so it
    repaints nothing (the next visit reads the truth from the server anyway).

    Everything is drawn into five one-line Statics sized from the caller's
    width, so the screen reads at ``80x24`` as well as at ``140x44``.
    """

    CSS = """
    SettingsScreen { layout: vertical; }
    #settings-root { height: 1fr; padding: 1 1; }
    #settings-scope { height: 1; text-style: bold; }
    #settings-head { height: 1; color: $text-muted; }
    #settings-body { height: auto; }
    #settings-hint { height: 1; color: $text-muted; }
    #settings-status { height: 1; }
    #settings-status.error { color: $error; }
    """

    BINDINGS = [
        Binding("escape", "back", "Close", show=False),
        Binding("up", "cursor_up", "Role up", show=False),
        Binding("down", "cursor_down", "Role down", show=False),
        Binding("left", "value_left", "Previous", show=False),
        Binding("right", "value_right", "Next", show=False),
        Binding("tab", "next_column", "Column", show=False),
        Binding("enter", "save", "Save", show=False),
        Binding("t", "cycle_scope", "Scope", show=False),
        Binding("R", "reset_scope", "Reset", show=False),
        Binding("y", "confirm_switch", "Switch queued", show=False),
        Binding("n", "decline_switch", "Keep queued", show=False),
    ]

    def __init__(self, scope="global", **kwargs):
        super().__init__(**kwargs)
        # The last answer from GET /v1/settings/ai (None until it lands).
        self._view = None
        self._scope = str(scope or "global")
        # The rows being edited, never the stored document.
        self._draft = {}
        # The roles changed on this visit to the scope: a project save posts
        # only these, so the untouched rows keep following the global defaults.
        self._edited = set()
        # (role index, column index) of the cell the cursor is on.
        self._cursor = [0, 0]
        self._saving = False
        # The first ``GET /v1/settings/ai`` is in flight: the status line says
        # which wait this is instead of leaving the screen blank on the rows it
        # has not read yet. Cleared by the answer, whichever way it lands.
        self._loading = False
        # Set the moment the screen starts closing, so an answer that lands
        # after Esc paints nothing.
        self._gone = False
        self._pending_switch = None
        self._status = ""
        self._error = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="settings-root"):
            yield NoSelectStatic(Text(""), id="settings-scope")
            yield NoSelectStatic(Text(""), id="settings-head")
            yield NoSelectStatic(Text(""), id="settings-body")
            yield NoSelectStatic(Text(""), id="settings-hint")
            yield NoSelectStatic(Text(""), id="settings-status")

    async def on_mount(self) -> None:
        # The rows are a network answer: until they land the status line says
        # which wait this is, so the screen never looks like an empty one.
        self._loading = True
        self._repaint()
        _spawn(self, self._load())

    def on_unmount(self) -> None:
        self._gone = True

    # ------------------------------------------------------------------
    # The server side of the screen
    # ------------------------------------------------------------------

    def _client(self):
        """The cockpit client, or None when this app has no cockpit."""
        getter = getattr(self.app, "cockpit", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    async def _load(self) -> None:
        """``GET /v1/settings/ai`` off the UI thread, then paint the rows."""
        try:
            await self._read_settings()
        finally:
            # Whatever the server answered, the screen is no longer waiting:
            # the answer (or the error) is what the status line says from here.
            self._loading = False
            self._repaint()

    async def _read_settings(self) -> None:
        client = self._client()
        if client is None or not callable(getattr(client, "get_ai_settings", None)):
            self._error = COCKPIT_NOT_CONFIGURED
            self._repaint()
            return
        try:
            view = await asyncio.to_thread(client.get_ai_settings)
        except CockpitError as exc:
            self._error = _cockpit_error_message(exc)
            self._repaint()
            return
        except Exception as exc:
            self._error = _clean(str(exc))
            self._repaint()
            return
        self._apply_view(view)

    def _apply_view(self, view) -> None:
        """Adopt one answer from the server: the scopes, then the draft rows."""
        if not isinstance(view, dict) or not view:
            self._error = "the cockpit sent no settings"
            self._repaint()
            return
        self._view = view
        if self._scope not in self._scopes():
            self._scope = "global"
        self._draft = self._draft_for(self._scope)
        # A fresh answer is a fresh start: nothing counts as edited yet.
        self._edited = set()
        self._error = ""
        self._repaint()

    async def _save(self, roles=None, reset=False) -> None:
        """``PUT /v1/settings/ai`` off the UI thread for the current scope.

        Without an explicit ``roles`` the body is what this scope was edited
        to: every role on ``global``, only the edited ones on a project (see
        ``_roles_to_send``).  A project with nothing edited writes nothing.
        """
        if self._saving:
            return
        client = self._client()
        if client is None or not callable(getattr(client, "put_ai_settings", None)):
            self._error = COCKPIT_NOT_CONFIGURED
            self._repaint()
            return
        if roles is None:
            roles = self._roles_to_send()
            if not roles:
                self._status = SETTINGS_UNCHANGED
                self._repaint()
                return
            # Refuse saving an unavailable AI or same-model worker/critic up front.
            w = (self._draft or {}).get("worker") or {}
            c = (self._draft or {}).get("critic") or {}
            if (w.get("provider") and w.get("provider") == c.get("provider")
                    and w.get("model") and w.get("model") == c.get("model")):
                self._error = ("critic must use a different model than worker (%s / %s)"
                               % (w.get("provider"), w.get("model")))
                self._repaint()
                return
            prev_defaults = self._draft_for(self._scope) if self._view else {}
            for role_name, entry in roles.items():
                if not isinstance(entry, dict):
                    continue
                prov = str(entry.get("provider") or "")
                prev_entry = prev_defaults.get(role_name) or {}
                if (len(roles) > 1 and prev_entry == entry):
                    continue
                reason = self._provider_unavailable_reason(role_name, prov)
                if reason:
                    self._error = "%s is not available for %s: %s" % (prov, role_name, reason)
                    self._repaint()
                    return
        # The wire calls the two scopes "global" and "project": the project's
        # name travels beside it, never as the scope.
        scope = "global" if self._scope == "global" else "project"
        project = None if scope == "global" else self._scope
        self._saving = True
        self._error = ""
        self._status = "saving..."
        self._repaint()
        try:
            view = await asyncio.to_thread(
                client.put_ai_settings, roles, scope, project
            )
        except CockpitError as exc:
            self._saving = False
            self._error = _cockpit_error_message(exc)
            self._repaint()
            return
        except Exception as exc:
            self._saving = False
            self._error = _clean(str(exc))
            self._repaint()
            return
        self._saving = False
        if self._gone:
            # Esc while the PUT was in flight: the screen is gone and a save
            # that landed is reported by the next visit, not by a dead widget.
            return
        self._apply_view(view)
        self._pending_switch = None
        base_status = ("project reset to the global defaults" if reset
                       else SETTINGS_SAVED)
        # When worker or critic settings changed, check if waiting tasks exist
        # in the queue and ask the user whether to switch them too.
        changed_queue_roles = (
            ["worker", "critic"] if reset
            else [r for r in ("worker", "critic") if r in roles]
        )
        queued_count = 0
        if changed_queue_roles and callable(
                getattr(client, "queued_tasks_for_settings", None)):
            try:
                qinfo = await asyncio.to_thread(
                    client.queued_tasks_for_settings, scope, project,
                    changed_queue_roles,
                )
                queued_count = int((qinfo or {}).get("count") or 0)
            except TypeError:
                try:
                    qinfo = await asyncio.to_thread(
                        client.queued_tasks_for_settings, scope, project,
                    )
                    queued_count = int((qinfo or {}).get("count") or 0)
                except Exception:
                    queued_count = 0
            except Exception:
                queued_count = 0
        if self._gone:
            return
        if queued_count > 0:
            self._pending_switch = {
                "scope": scope, "project": project,
                "count": queued_count, "roles": changed_queue_roles,
            }
            self._status = (
                "%s -- switch %d waiting task(s) in queue too? (y/n)"
                % ("reset" if reset else "saved", queued_count)
            )
        else:
            self._status = base_status
        self._repaint()
        # A saved role changes which model answers the chat, so the usage strip
        # of any open chat is repainted (and re-read) against the new one.
        notify = getattr(self.app, "boss_settings_changed", None)
        if callable(notify):
            notify()

    async def _do_switch_queued(self, pending) -> None:
        client = self._client()
        if client is None or not callable(getattr(client, "switch_queued_tasks", None)):
            self._pending_switch = None
            self._repaint()
            return
        self._saving = True
        self._status = "switching waiting tasks..."
        self._repaint()
        try:
            try:
                res = await asyncio.to_thread(
                    client.switch_queued_tasks,
                    pending["scope"], pending.get("project"),
                    pending.get("roles"),
                )
            except TypeError:
                res = await asyncio.to_thread(
                    client.switch_queued_tasks,
                    pending["scope"], pending.get("project"),
                )
            updated = int((res or {}).get("updated") or 0)
        except Exception as exc:
            self._saving = False
            self._pending_switch = None
            self._error = _clean(str(exc))
            self._repaint()
            return
        self._saving = False
        self._pending_switch = None
        if self._gone:
            return
        self._status = "switched %d waiting task(s) to the new settings" % updated
        self._repaint()

    # ------------------------------------------------------------------
    # The catalog (one source: the server's answer)
    # ------------------------------------------------------------------

    def _availability(self):
        avail = (self._view or {}).get("availability")
        return avail if isinstance(avail, dict) else {}

    def _provider_unavailable_reason(self, role, provider):
        """Plain-words reason ``provider`` is unavailable for ``role``, or ''."""
        role_map = self._availability().get(role)
        if not isinstance(role_map, dict):
            return ""
        info = role_map.get(str(provider or ""))
        if isinstance(info, dict) and info.get("available") is False:
            return str(info.get("reason") or "not available")
        return ""

    def _draft_warning(self):
        """Warn before picking an unavailable AI or same-model worker+critic."""
        if not self._draft:
            return ""
        # Check the row the cursor is on first so cycling onto an unavailable
        # AI warns immediately.
        role = SETTINGS_ROLES[self._cursor[0]]
        triple = self._draft.get(role) or {}
        prov = str(triple.get("provider") or "")
        reason = self._provider_unavailable_reason(role, prov)
        if reason:
            return "%s is not available for %s: %s" % (prov, role, reason)
        w = self._draft.get("worker") or {}
        c = self._draft.get("critic") or {}
        if (w.get("provider") and w.get("provider") == c.get("provider")
                and w.get("model") and w.get("model") == c.get("model")):
            return ("critic must use a different model than worker (%s / %s)"
                    % (w.get("provider"), w.get("model")))
        for other in SETTINGS_ROLES:
            ot = self._draft.get(other) or {}
            op = str(ot.get("provider") or "")
            or_reason = self._provider_unavailable_reason(other, op)
            if or_reason:
                return "%s is not available for %s: %s" % (op, other, or_reason)
        return ""

    def _catalog(self):
        catalog = (self._view or {}).get("catalog")
        return catalog if isinstance(catalog, dict) else {}

    def _scopes(self):
        """``global`` first, then every project the server named, sorted."""
        names = ["global"]
        for block in ((self._view or {}).get("effective") or {},
                      (self._view or {}).get("projects") or {}):
            for name in block:
                name = str(name)
                if name != "global" and name not in names:
                    names.append(name)
        return [names[0]] + sorted(names[1:])

    def _draft_for(self, scope):
        """The three rows a scope starts editing from (its effective values)."""
        effective = (self._view or {}).get("effective") or {}
        block = effective.get(scope)
        if not isinstance(block, dict):
            block = (self._view or {}).get("defaults") or {}
        draft = {}
        for role in SETTINGS_ROLES:
            entry = block.get(role) if isinstance(block, dict) else None
            entry = entry if isinstance(entry, dict) else {}
            draft[role] = {
                "provider": str(entry.get("provider") or ""),
                "model": str(entry.get("model") or ""),
                "effort": str(entry.get("effort") or ""),
            }
        return draft

    def _project_overrides(self, scope):
        """The overrides ``scope`` stores, as the server last reported them."""
        projects = (self._view or {}).get("projects")
        block = projects.get(scope) if isinstance(projects, dict) else None
        return block if isinstance(block, dict) else {}

    def _roles_to_send(self):
        """The roles a plain ``enter`` carries for the scope on screen.

        ``global`` takes all three rows: the defaults are whole values, so a
        row the user left alone is still a value to store.  A project takes
        only the roles edited on this visit -- posting the rest would freeze
        today's global values into the project as overrides -- and a role put
        back on the value the global defaults name travels as ``None``, which
        drops the override the project already carried for it.
        """
        if self._scope == "global":
            return {role: dict(self._draft.get(role) or {})
                    for role in SETTINGS_ROLES}
        overrides = self._project_overrides(self._scope)
        defaults = self._draft_for("global")
        roles = {}
        for role in SETTINGS_ROLES:
            if role not in self._edited:
                continue
            triple = dict(self._draft.get(role) or {})
            had_override = isinstance(overrides.get(role), dict)
            if had_override and triple == defaults.get(role):
                roles[role] = None
            else:
                roles[role] = triple
        return roles

    def _settle(self, role, triple, changed_column=None):
        """One row made valid for ``role``: a provider that serves it, then a
        model it has, then an effort that model takes."""
        catalog = self._catalog()
        provider = str(triple.get("provider") or "")
        model = str(triple.get("model") or "")
        effort = str(triple.get("effort") or "")
        providers = fleet_ai_config.providers_for(catalog, role)
        if providers and provider not in providers:
            provider = providers[0]
        models = fleet_ai_config.models_for(catalog, provider, role)
        if models and model not in models:
            # When switching provider on critic/worker, prefer a model that
            # differs from the paired role if the provider offers one.
            picked = models[0]
            if changed_column == "provider" and role in ("worker", "critic"):
                other = (self._draft or {}).get("worker" if role == "critic" else "critic") or {}
                if other.get("provider") == provider:
                    other_model = str(other.get("model") or "")
                    for candidate in models:
                        if candidate != other_model:
                            picked = candidate
                            break
            model = picked
        efforts = fleet_ai_config.efforts_for(catalog, provider, model)
        if efforts and effort not in efforts:
            effort = efforts[0]
        return {"provider": provider, "model": model, "effort": effort}

    # ------------------------------------------------------------------
    # Editing (local only: nothing is written before ``enter``)
    # ------------------------------------------------------------------

    def _move_row(self, step) -> None:
        rows = len(SETTINGS_ROLES)
        self._cursor[0] = (self._cursor[0] + step) % rows
        self._repaint()

    def _cycle_value(self, step) -> None:
        if self._saving or not self._draft:
            return
        role = SETTINGS_ROLES[self._cursor[0]]
        column = SETTINGS_COLUMNS[self._cursor[1]]
        triple = dict(self._draft.get(role) or {})
        catalog = self._catalog()
        if column == "provider":
            values = fleet_ai_config.providers_for(catalog, role)
        elif column == "model":
            values = fleet_ai_config.models_for(catalog, triple.get("provider"), role)
        else:
            values = fleet_ai_config.efforts_for(
                catalog, triple.get("provider"), triple.get("model")
            )
        values = [str(value) for value in values]
        if not values:
            return
        current = str(triple.get(column) or "")
        index = values.index(current) if current in values else -1
        triple[column] = values[(index + step) % len(values)]
        self._draft[role] = self._settle(role, triple, changed_column=column)
        self._edited.add(role)
        self._pending_switch = None
        self._status = ""
        self._repaint()

    def action_cursor_up(self) -> None:
        self._move_row(-1)

    def action_cursor_down(self) -> None:
        self._move_row(1)

    def action_value_left(self) -> None:
        self._cycle_value(-1)

    def action_value_right(self) -> None:
        self._cycle_value(1)

    def action_next_column(self) -> None:
        self._cursor[1] = (self._cursor[1] + 1) % len(SETTINGS_COLUMNS)
        self._repaint()

    def action_cycle_scope(self) -> None:
        """``t``: global -> every registered project -> global again."""
        scopes = self._scopes()
        if not scopes:
            return
        index = scopes.index(self._scope) if self._scope in scopes else 0
        self._scope = scopes[(index + 1) % len(scopes)]
        if self._view is not None:
            self._draft = self._draft_for(self._scope)
        self._edited = set()
        self._pending_switch = None
        self._status = ""
        self._repaint()

    def action_confirm_switch(self) -> None:
        """``y``: switch waiting tasks in the queue to the newly saved settings."""
        if self._saving or not self._pending_switch:
            return
        _spawn(self, self._do_switch_queued(dict(self._pending_switch)))

    def action_decline_switch(self) -> None:
        """``n``: keep waiting tasks in the queue on their original settings."""
        if self._saving or not self._pending_switch:
            return
        self._pending_switch = None
        self._status = "saved -- waiting tasks kept their old settings"
        self._repaint()

    def action_reset_scope(self) -> None:
        """``R``: drop this project's overrides (null per role) and save."""
        if self._saving or self._scope == "global" or self._view is None:
            return
        _spawn(self, self._save({role: None for role in SETTINGS_ROLES}, reset=True))

    def action_save(self) -> None:
        """``enter``: save the draft for the scope being viewed."""
        if self._saving or self._view is None or not self._draft:
            return
        _spawn(self, self._save())

    def action_back(self) -> None:
        self._gone = True
        try:
            self.app.pop_screen()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _cell_size(self):
        try:
            return max(20, int(self.size.width)), max(6, int(self.size.height))
        except Exception:
            return 80, 24

    def _ascii_only(self):
        return bool(getattr(self.app, "ascii_only", False))

    def _provider_width(self):
        catalog = self._catalog()
        longest = max([len(str(name)) for name in catalog] or [8])
        return max(8, min(12, longest))

    def _effort_width(self):
        longest = 6
        for triple in (self._draft or {}).values():
            longest = max(longest, len(str(triple.get("effort") or "")))
        return max(6, min(8, longest))

    def _columns(self, width):
        """The four cell widths that fit ``width`` cells, role column first.

        A row is ``"> "`` + role + the three cells, each followed by one space,
        so the fixed cost is the marker (2), the role column and 3 separators.
        ``width`` is the inner width the padded root leaves (see ``_repaint``),
        so a painted row is exactly that wide and never wraps.
        """
        role_width = max([len(role) for role in SETTINGS_ROLES] + [4]) + 2
        provider_width = self._provider_width()
        effort_width = self._effort_width()
        model_width = width - role_width - provider_width - effort_width - 5
        return role_width, provider_width, max(6, model_width), effort_width

    def body_text(self) -> str:
        """The painted role rows as plain text (the cursor is not shown)."""
        return self._plain("#settings-body")

    def status_text(self) -> str:
        """The painted status line as plain text."""
        return self._plain("#settings-status")

    def selection(self):
        """The (role, column) the cursor is on."""
        return (SETTINGS_ROLES[self._cursor[0]],
                SETTINGS_COLUMNS[self._cursor[1]])

    def _plain(self, selector):
        try:
            renderable = self.query_one(selector, Static).render()
        except Exception:
            return ""
        plain = getattr(renderable, "plain", None)
        return plain if isinstance(plain, str) else str(renderable)

    def _repaint(self) -> None:
        if self._gone:
            return
        width, _height = self._cell_size()
        # #settings-root pads one cell on each side, so a line has only the
        # inner width: sizing to ``width`` would wrap every row at 80 cells.
        inner = max(8, width - 2)
        ascii_only = self._ascii_only()
        sep = " | " if ascii_only else " \u00b7 "
        scope_label = ("global (default)" if self._scope == "global"
                       else "%s (project)" % _clean(self._scope))
        title = sep.join(["settings", "AI", "scope: %s" % scope_label])
        role_width, provider_width, model_width, effort_width = self._columns(inner)
        head = "  " + "role".ljust(role_width) + "provider".ljust(provider_width) \
            + " " + "model".ljust(model_width) + " " \
            + "effort".ljust(effort_width) + " "
        rows = Text()
        for index, role in enumerate(SETTINGS_ROLES):
            triple = (self._draft or {}).get(role) or {}
            if index:
                rows.append("\n")
            marker = "> " if index == self._cursor[0] else "  "
            rows.append(marker)
            rows.append(role.ljust(role_width))
            unavail = bool(self._provider_unavailable_reason(
                role, triple.get("provider")))
            for column_index, column in enumerate(SETTINGS_COLUMNS):
                cell_width = (provider_width, model_width, effort_width)[column_index]
                raw_val = str(triple.get(column) or "-")
                if column == "effort" and unavail and cell_width >= 6:
                    raw_val = raw_val + "!"
                value = _truncate(raw_val, cell_width,
                                  ascii_only).ljust(cell_width)
                selected = (index == self._cursor[0]
                            and column_index == self._cursor[1])
                cell_style = "reverse" if selected else ("yellow" if unavail else "")
                rows.append(value, style=cell_style)
                rows.append(" ")
        hint = ("up/down  left/right  tab: column  enter: save  t: scope"
                "  esc: close")
        if self._scope != "global":
            # The project extra goes last, so the keys every scope shares stay
            # on screen at 80 cells.
            hint += "  R: reset"
        warning = self._draft_warning()
        status = self._error or self._status or warning
        is_error_style = bool(self._error or (not self._status and warning))
        if not status and self._loading:
            # Nothing to report yet and nothing read yet: the one word that
            # tells "still loading" apart from "there is nothing here".
            status = fleet_tui_model.loading_line("loading settings",
                                                 ascii_only=ascii_only)
        self._paint("#settings-scope", _truncate(title, inner, ascii_only),
                    style="bold")
        self._paint("#settings-head", _truncate(head, inner, ascii_only),
                    style="dim")
        self._paint_widget("#settings-body", rows)
        self._paint("#settings-hint", _truncate(hint, inner, ascii_only),
                    style="dim")
        self._paint("#settings-status", _truncate(status, inner, ascii_only),
                    style="bold" if is_error_style else "")
        try:
            self.query_one("#settings-status", Static).set_class(
                is_error_style, "error"
            )
        except Exception:
            pass

    def _paint(self, selector, text, style="") -> None:
        self._paint_widget(selector, Text(text, style=style or ""))

    def _paint_widget(self, selector, renderable) -> None:
        try:
            self.query_one(selector, Static).update(renderable)
        except Exception:
            pass


class FleetTuiApp(App):
    """Interactive fleet dashboard on top of ``fleet_tui_model``."""

    CSS = """
#root { height: 1fr; }
#top-bar { height: 1; }
#brand { width: auto; height: 1; padding: 0 1; color: $text-muted; }
#summary { width: 1fr; height: 1; color: $text-muted; }
#boss-auto { width: auto; height: 1; color: $text-muted; }
#frame { height: 1fr; min-height: 3; border: solid $surface-lighten-2; }
#mid { height: 1fr; min-height: 3; }
#metrics { height: auto; max-height: 8; padding: 0 1; color: $text-muted; }
#metrics.hidden { display: none; }
#sidebar { width: 16; height: 1fr; border-right: solid $surface-lighten-2; }
#graph { width: 1fr; height: 1fr; }
#details { width: 40; height: 1fr; border: solid $surface-lighten-2; }
#detail-scroll { width: 1fr; height: 1fr; }
#detail-content { width: 1fr; height: auto; text-wrap: nowrap; text-overflow: ellipsis; }
#task-info { width: 1fr; height: 1; padding: 0 1; color: $text-muted; }
#task-panel { height: 30%; min-height: 7; max-height: 17; border-top: solid $surface-lighten-2; }
#task-tabs { height: 1; padding: 0 1; }
#task-list { height: 1fr; }
#status { width: 1fr; height: 1; padding: 0 1; color: $text-muted; }
#footer { width: 1fr; height: 1; padding: 0 1; color: $text-muted; }

ProjectRow { width: 1fr; height: 1; padding: 0 1; }
ProjectRow:hover { background: $boost; }
ProjectRow:focus { background: $boost; }
ProjectRow.active { background: #1e3a5f; color: #ffffff; }
ProjectRow.active:hover { background: #264a78; color: #ffffff; }
ProjectRow.active:focus { background: #264a78; color: #ffffff; }

NewProjectRow { width: 1fr; height: 1; padding: 0 1; color: $text-muted; }
NewProjectRow:hover { background: $boost; }

FilterTab { width: auto; height: 1; margin: 0 1 0 0; color: $text-muted; }
FilterTab:hover { background: $boost; }
FilterTab.active { color: $text; background: $primary; }

GraphCanvas { width: 1fr; height: 1fr; overflow-x: hidden; overflow-y: hidden; }

TaskChip { width: 1fr; height: 1; padding: 0 1; }
TaskChip:hover { background: $boost; }
TaskChip:focus { background: $boost; }
TaskChip.selected { background: #1e3a5f; }
TaskChip.selected:hover { background: #264a78; }
TaskChip.selected:focus { background: #264a78; }

HelpPanel { position: absolute; width: 1fr; height: 1fr; align: center middle; }
#help-box {
    width: 62; height: auto; max-height: 90%;
    border: solid $accent; background: $surface; padding: 0 1;
}
"""

    BINDINGS = [
        Binding("q", "quit", "Quit", show=False),
        Binding("v", "open_conversations", "Conversations", show=False),
        Binding("plus", "new_project", "New project", show=False),
        Binding("c", "task_cancel", "Cancel task", show=False),
        Binding("r", "task_requeue", "Requeue task", show=False),
        Binding("e", "task_note_requeue", "Note+requeue", show=False),
        Binding("l", "task_log", "Task log", show=False),
        Binding("P", "machine_pause", "Pause machine", show=False),
        Binding("U", "machine_resume", "Resume machine", show=False),
        Binding("p", "cycle_project", "Project", show=False),
        Binding("f", "cycle_filter", "Filter", show=False),
        Binding("m", "toggle_metrics", "Metrics", show=False),
        Binding("g", "open_map", "Map", show=False),
        Binding("s", "open_settings", "Settings", show=False),
        Binding("n", "open_notes", "notes", show=False),
        # ``R`` (shift+r) edits the active project's repository list: ``r``
        # already requeues the selected task.
        Binding("R", "edit_project_repos", "Repositories", show=False),
        Binding("D", "delete_project", "Delete project", show=False),
        Binding("a", "apply_ready", "Apply", show=False),
        # The autonomous boss watcher's quiet switch: ``Q`` (shift+q) so ``q``
        # keeps quitting; the compact badge next to the top summary line shows
        # the state and today's spend.
        Binding("Q", "toggle_boss_quiet", "Auto quiet", show=False),
        Binding("enter", "show_logs", "Logs", show=False),
        Binding("?", "toggle_help", "Help", show=False),
        Binding("question_mark", "toggle_help", "Help", show=False),
        Binding("escape", "close_help", "Close help", show=False),
    ]

    def __init__(
        self,
        client,
        projects_file=None,
        settings=None,
        project="all",
        refresh=2.0,
        ascii_only=False,
        apply_fn=None,
        log_reader=None,
        clock=None,
        cache_dir=None,
        cockpit_client=None,
        cockpit_url=None,
        cockpit_token_file=None,
        splash=False,
        splash_seconds=2.0,
    ):
        super().__init__()
        self.client = client
        self.projects_file = projects_file
        self.settings = settings
        self._active_project = str(project or "all")
        self._state_filter = FILTER_CYCLE[0]
        try:
            refresh_value = float(refresh)
        except (TypeError, ValueError):
            refresh_value = 2.0
        if not refresh_value > 0:
            refresh_value = 2.0
        # NOTE: keep this off ``self.refresh`` -- that name is Textual's
        # ``App.refresh()`` method and must stay callable.
        self.refresh_interval = refresh_value
        self.ascii_only = bool(ascii_only)
        # The launch splash (``fleet_tui_map``'s picture, at most 2 s, skipped
        # by any key): on for an interactive ``fleet tui`` launch, off for a
        # headless run (a test harness builds the app directly).
        self.splash = bool(splash)
        try:
            splash_seconds = float(splash_seconds)
        except (TypeError, ValueError):
            splash_seconds = 2.0
        self.splash_seconds = splash_seconds if 0 < splash_seconds <= 2.0 else 2.0
        self.apply_fn = apply_fn
        self.log_reader = log_reader
        self.clock = clock
        # Mouse dispatches that failed inside Textual's own forwarding: each is
        # logged and the app keeps running (``on_event`` never lets one kill
        # the dashboard), and the pairs stay here for a postmortem.
        self._mouse_errors = []
        # Local snapshot cache (``fleet_tui_cache``): an explicit directory
        # wins, else ``$FLEET_TUI_CACHE_DIR``, else ``~/.cache/fleet-tui``.
        self._cache_dir_override = cache_dir
        # Epoch (in the app clock's terms) of the last successful load; None
        # before the first one.  ``_updated_stale`` marks a failed refresh,
        # which keeps the old timestamp.
        self._updated_ts = None
        self._updated_stale = False
        # Single-flight background fetch: the asyncio task currently fetching
        # + deriving off the UI thread (None when idle).
        self._fetch_task = None
        # Whether the cockpit (or the queue) could not be reached on the last
        # refresh -- an activation or a service restart, not an application
        # error.  While it is true the dashboard keeps the last good data on
        # screen, says ``disconnected``, and retries on its own timer until the
        # cockpit answers again (then it clears and every open chat reloads).
        self._cockpit_disconnected = False
        self._cockpit_updating = False
        # How often a one-shot retry is armed while disconnected, so a restart
        # is followed within a second or two even when ``refresh_interval`` is
        # long.  Tests set it small for a deterministic run.
        self._reconnect_delay = 0.5
        self._reconnect_timer = None
        # One repaint at a time.  Painting a view awaits a mount, so two
        # repaints that start together (a tab click and a background fetch
        # landing at the same moment) get interleaved: the older one then
        # finishes last and paints the rows of a filter the boss has already
        # left, while the active tab says otherwise.  Serializing them makes
        # the last repaint started the last one painted.
        self._paint_lock = asyncio.Lock()
        self.graph_state = {
            "projects": ["all"],
            "active_project": self._active_project,
            "state_filter": self._state_filter,
            "counts": {},
            "machines": [],
            "arrows": [],
            "tasks": [],
            "now": 0.0,
        }
        # Persistent, id-keyed selection: survives refreshes, filters and
        # remounts because the details panel is rendered from ids, not widgets.
        self.selected = None
        self._all_summaries = {}
        self._all_machines = []
        # The machines rows exactly as the graph canvas drew them (the visible
        # slice), so a click on a slot row resolves to that row's own slot.
        self._drawn_machines = []
        self._tasks_raw = []
        self._runners_raw = []
        self._projects_raw = []
        # The cockpit's own project records from the last refresh that could
        # read them: kept so a restart never shrinks the sidebar.
        self._cockpit_projects_raw = []
        self._project_deletions = []
        # One rolling cpu history per machine for the map's sparkline, owned
        # here (not by a screen) so it survives opening and closing the map.
        # Sampled only when new runner data is applied, never per animation
        # tick: 8 real readings, not 8 copies of one frame.
        self._map_history = {}
        # The chat queues, one FIFO line per conversation id: owned here (not
        # by a screen) so messages typed mid-turn survive leaving the chat and
        # coming back, and so two chats can never share or cross-dispatch one.
        self._chat_queues = {}
        # The unsent text of every chat, one draft per conversation id: owned
        # here for the same reason as the queues, so Esc, another chat or a
        # restart of the screen never loses a long paste that was not sent.
        self._chat_drafts = {}
        # The notes drafts, one per scope, and the clock of their saves: owned
        # here for the same reason as the chat's, so pressing escape -- or
        # reopening with ``n`` while a ``put_notes`` is still on the wire -- can
        # never lose text that was typed but not saved.
        self._notes_drafts = {}
        #: One ``put_notes`` at a time across every notes screen this app opens,
        #: so two quick ``ctrl+s`` presses can never land older text last.
        self._notes_save_lock = asyncio.Lock()
        #: Bumped per scope on every save (and approval), shared with each notes
        #: screen: a read that started before the write answered stale text.
        self._notes_scope_gen = {}
        self._frame = 0
        self._apply_result = None
        # Two-step apply confirmation: (task_id, armed_at) or None, plus the
        # in-flight guard so a second apply can never be started from the UI.
        self._armed_apply = None
        self._apply_in_flight = False
        self._apply_in_flight_task = None
        self._detail_plain = ""
        self._status_text = ""
        # What the dashboard is waiting on the network for, when it has nothing
        # else to show (the first status/runners/projects fetch of a session
        # that started with an empty cache): the words, and the spinner frame
        # the animation tick advances. Only the ``#status`` line is written
        # from these -- never the canvas, the logos or the rows.
        self._loading_label = None
        self._loading_index = 0
        # The selected task's info strip (writer, reviewer, tokens, folder) on
        # its own full-width line above the task list.
        self._task_info_plain = ""
        # The compact metrics panel (cpu/mem/disk bars + token totals) is
        # hidden until ``m``: the default screen stays clean.
        self._show_metrics = False
        self._metrics_plain = ""
        # The cockpit's token total (sum of every conversation's
        # ``total_tokens``): fetched once when the panel is first shown, None
        # while unknown ("no cockpit" and "-" render the same way).
        self._cockpit_tokens = None
        self._metrics_task = None
        # The runner's projects file entries ({name, path}), read once in the
        # detail worker thread and reused to resolve a task's work folder.
        self._projects_file_cache = None
        # Task ids whose patch was applied (the applied ledger, read once per
        # refresh off the UI thread): a cancelled task in this set is shown
        # as "done" instead of "cancelled".
        self._applied_ids = set()
        # Last summary line actually painted (memoized: identical text is
        # not pushed to the widget again).
        self._summary_rendered = None
        # Stable widget ids so rows/tabs are updated in place, never remounted.
        self._row_ids = {}
        self._proj_ids = {}
        self._taken_ids = set()
        # 1-based number of each visible task (the arrow badge / DETAILS #N).
        self._number_by_task = {}
        # Per-project active-task badge counts for the sidebar.
        self._badge_counts = {}
        # Project names the sidebar was last sized from (drives its width).
        self._sidebar_names = ["all"]
        # Best-effort provider logo widgets over the machine boxes (empty when
        # the badge path is active), keyed by the slot's unique ``agent_id``.
        self._logo_widgets = {}
        # Monotonic pass counter: a ``_sync_logos`` that resumes from its
        # worker thread after a newer view was applied drops its own work.
        self._logo_run = 0
        # Cockpit (conversations): an injected client (tests) wins; otherwise
        # the client is built lazily from cockpit_url, so a missing/blank url
        # never raises.
        self._cockpit_client = cockpit_client
        self._cockpit_client_ready = cockpit_client is not None
        self._cockpit_url = str(cockpit_url or "")
        self._cockpit_token_file = cockpit_token_file
        # The autonomous boss watcher's compact badge (`AUTO 2/10` /
        # `QUIET 2/10`): its last status dict, None while it is unknown (no
        # cockpit, an older server, or a client that cannot answer), plus the
        # text last painted so an unchanged badge is not repainted.
        self._boss_auto = None
        self._boss_auto_rendered = None
        # The queue's provider rate-limit benches (`{provider: bench_until}`,
        # epoch seconds) and the bench text last painted into `#status`: a
        # benched provider is the news ("claude is out until 19:30"), and the
        # repaint only happens when that text actually changes -- including
        # when a bench's reset time passes and it leaves the line by itself.
        self._provider_benches = {}
        self._provider_bench_rendered = ""
        # The GPU line last painted into `#status` ("" while no GPU runner is
        # registered): a machine that comes up, goes offline or starts a task
        # is news, so the refresh that sees the change repaints the line.
        self._gpu_status_rendered = ""
        # The two-press pending (c/r/e on a task, P/U on a machine):
        # {"kind": "task"|"machine", "key", "task_id"/"runner", "action",
        # "pending", "summary", "armed_at"} or None. Armed by a prepare
        # answer, confirmed only by a second press of the same key on the
        # same target; aborted by any other key, a selection/filter change,
        # Esc, or 30 s of idle (client-side expiry).
        self._pending_action = None
        # The default (main) screen, captured on mount: the task-action keys
        # only act there, never over a pushed screen.
        self._main_screen = None

    # ------------------------------------------------------------------
    # Public attributes
    # ------------------------------------------------------------------

    @property
    def active_project(self) -> str:
        return self._active_project

    @active_project.setter
    def active_project(self, value) -> None:
        self._active_project = str(value or "all")

    @property
    def state_filter(self) -> str:
        return self._state_filter

    @state_filter.setter
    def state_filter(self, value) -> None:
        # ``active`` is the old name of the ``running`` tab: it reads as it.
        self._state_filter = fleet_tui_model.normalize_state_filter(value)

    async def set_state_filter(self, name) -> None:
        """Switch the state filter (a tab click) and repaint from memory.

        The rows are re-derived from the raw data already in hand, so a tab
        click never waits for the client and the <200 ms repaint holds.
        """
        self._abort_pending_action()
        self._state_filter = fleet_tui_model.normalize_state_filter(name)
        await self._refresh_local()

    def detail_text(self) -> str:
        """Plain text currently rendered in the side detail panel."""
        renderable = None
        try:
            # Public rendering API: Static has no ``renderable`` attribute in
            # Textual 8, so ask the widget for what it renders instead.
            renderable = self.query_one("#detail-content", Static).render()
        except Exception:
            renderable = None
        if renderable is None:
            return self._detail_plain
        if isinstance(renderable, str):
            return renderable
        plain = getattr(renderable, "plain", None)
        if isinstance(plain, str):
            return plain
        try:
            return str(renderable)
        except Exception:
            return self._detail_plain

    def task_info_text(self) -> str:
        """Plain text currently rendered in the full-width task info strip."""
        renderable = None
        try:
            renderable = self.query_one("#task-info", Static).render()
        except Exception:
            renderable = None
        if renderable is None:
            return self._task_info_plain
        if isinstance(renderable, str):
            return renderable
        plain = getattr(renderable, "plain", None)
        if isinstance(plain, str):
            return plain
        try:
            return str(renderable)
        except Exception:
            return self._task_info_plain

    def task_row_width(self) -> int:
        """Usable width (cells) of one task row line (the list is full width)."""
        width = 0
        try:
            width = int(self.query_one("#task-list").content_region.width)
        except Exception:
            width = 0
        if width <= 0:
            try:
                width = int(self.screen.size.width) - 2
            except Exception:
                width = 78
        try:
            if getattr(self.query_one("#task-list"), "show_vertical_scrollbar", False):
                width -= 2
        except Exception:
            pass
        return max(10, width - 2)

    def detail_panel_width(self) -> int:
        """Usable width (cells) of one line inside the details panel.

        The panel is a bordered box of ``DETAILS_WIDTH`` columns, so the
        content lines fit in ``DETAILS_WIDTH - 2`` cells; every line of
        ``detail_text()`` is clipped to this width and never wraps mid-value.
        """
        return max(10, DETAILS_WIDTH - 2)

    def task_info_width(self) -> int:
        """Usable width (cells) of the full-width task info strip.

        The strip spans the main pane, so the four task fields have roughly
        three times the room the details panel gives them; the fallback is the
        screen width less the frame border and the strip's own padding.
        """
        width = 0
        try:
            width = int(self.query_one("#task-info").content_region.width)
        except Exception:
            width = 0
        if width <= 0:
            try:
                width = int(self.screen.size.width) - 4
            except Exception:
                width = 76
        return max(10, width)

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="root"):
            with Horizontal(id="top-bar"):
                yield NoSelectStatic(Text(" fleet "), id="brand")
                yield NoSelectStatic(Text(""), id="summary")
                # The auto boss badge: `AUTO 2/10` / `QUIET 2/10` while the
                # cockpit answers; empty (zero cells) otherwise.
                yield NoSelectStatic(Text(""), id="boss-auto")
            with Vertical(id="frame"):
                with Horizontal(id="mid"):
                    yield Sidebar(id="sidebar")
                    yield GraphCanvas(id="graph")
                    with Vertical(id="details"):
                        with VerticalScroll(id="detail-scroll"):
                            yield NoSelectStatic(Text(""), id="detail-content")
                # The selected task's one info line, on its own full-width
                # strip: writer, reviewer, tokens and work folder stay readable
                # instead of being clipped inside the 38-column details box.
                yield NoSelectStatic(Text(""), id="task-info")
                with Vertical(id="task-panel"):
                    # The three visible state-filter tabs: a click (or ``f``)
                    # switches the filter and repaints the rows at once.
                    with Horizontal(id="task-tabs"):
                        for name in FILTER_CYCLE:
                            yield FilterTab(name, id="ftab-" + name)
                    yield VerticalScroll(id="task-list")
            yield NoSelectStatic(Text(""), id="metrics", classes="hidden")
            yield NoSelectStatic(Text(""), id="status")
            yield FooterBar(Text(""), id="footer")

    async def on_mount(self) -> None:
        self._main_screen = self.screen
        try:
            self.query_one("#sidebar").border_title = "PROJECTS"
        except Exception:
            pass
        try:
            self.query_one("#details").border_title = "DETAILS"
        except Exception:
            pass
        try:
            # The sidebar is the primary project control: focus it so
            # Home/End/PgUp/PgDn scroll it immediately.
            self.query_one("#sidebar").focus()
        except Exception:
            pass
        # The clickable "new project" line is mounted once, before any row,
        # so every project row that follows is mounted *before* it and it
        # stays at the bottom of the sidebar.
        try:
            sidebar = self.query_one("#sidebar", Sidebar)
            result = sidebar.mount(NewProjectRow(self.ascii_only, id="new-project"))
            if result is not None:
                await result
        except Exception:
            pass
        # Startup paint from the local snapshot cache: a local file read plus a
        # local derivation, before any network call starts.  With an empty
        # cache this paints the empty state; the first fetch fills it in.
        self._load_cached_snapshot()
        await self._refresh_local()
        # The launch splash: the map picture painted from the snapshot that
        # was just loaded, before any network call starts.  It is a screen on
        # top of the dashboard, so skipping it only pops back to a main screen
        # that is already built.
        if self.splash:
            self._push_map_splash()
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._on_refresh_timer)
        self.set_interval(0.25, self._on_animation_timer)
        # First background fetch -- never awaited here, so a slow queue can
        # never delay the first paint.  Never schedule a timer with a
        # non-positive interval (ZeroDivisionError inside textual's Timer).
        self._on_refresh_timer()
        # The footer depends on the state filter and the screen width, both
        # only known once the first view has been rendered: render the key help
        # line here so it is never empty at startup.
        self._render_footer()

    async def on_resize(self, event) -> None:
        # The footer line is truncated to the current screen width, so it
        # must be re-rendered whenever the width changes.
        base = getattr(super(), "on_resize", None)
        if callable(base):
            try:
                result = base(event)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                pass
        self._render_footer()
        # The sidebar width depends on the screen width too (it must never
        # eat the graph on a small terminal), so re-apply it on resize.
        self._resize_sidebar()
        self._render_status()
        # The info strip's width follows the window too, so re-clip it here.
        self._render_task_info()

    async def on_event(self, event) -> None:
        # Any key other than the armed one aborts a pending task action
        # before the key is dispatched (Esc included: key "escape" != the
        # armed key), so no other keystroke can ever confirm by accident.
        # The armed key itself passes through to its action, which confirms.
        if (isinstance(event, events.Key)
                and not getattr(event, "is_forwarded", False)
                and self._pending_action is not None
                and self._is_main_screen()):
            if getattr(event, "key", "") != self._pending_action.get("key"):
                try:
                    self._abort_pending_action()
                except Exception:
                    self._pending_action = None
        try:
            await super().on_event(event)
        except Exception as exc:
            # Textual 8.2.8's own mouse forwarding can fail inside code that
            # knows nothing about this app (``Screen._forward_event`` walking a
            # selection into a widget whose region is already gone raises
            # ``AttributeError: 'NoneType' object has no attribute 'region'``).
            # A mouse event must never kill the dashboard: it is logged with its
            # traceback and the app keeps running. Everything else (a key, a
            # message) still fails loudly, as it should.
            if not isinstance(event, events.MouseEvent):
                raise
            self._log_mouse_error(event, exc)

    def _log_mouse_error(self, event, exc) -> None:
        """Log one failed mouse dispatch and drop the selection that broke it.

        The selection Textual had mid-flight when the dispatch failed is what
        keeps failing, so it is cleared here: the next click starts from a
        clean state instead of repeating the same traceback. The app and the
        current screen stay exactly as they were.
        """
        name = type(event).__name__
        try:
            self._mouse_errors.append((name, str(exc)))
        except Exception:
            pass
        logger.error("fleet tui: %s dispatch failed: %s", name, exc,
                     exc_info=True)
        try:
            screen = self.screen
        except Exception:
            return
        if getattr(screen, "_selecting", False):
            try:
                screen._selecting = False
                screen._select_state = None
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Cockpit (conversations, ``c``)
    # ------------------------------------------------------------------

    def cockpit(self):
        """The ``CockpitClient``, built lazily; ``None`` when not configured.

        A missing/blank ``cockpit_url`` (or a missing ``fleet_cockpit_client``
        module, or a failing constructor) simply means "no cockpit" -- this
        never raises.
        """
        if not self._cockpit_client_ready:
            self._cockpit_client_ready = True
            client = None
            url = str(self._cockpit_url or "").strip()
            if url and fleet_cockpit_client is not None:
                factory = getattr(fleet_cockpit_client, "CockpitClient", None)
                if callable(factory):
                    try:
                        client = factory(url, token_file=self._cockpit_token_file)
                    except TypeError:
                        try:
                            client = factory(url, self._cockpit_token_file)
                        except Exception:
                            client = None
                    except Exception:
                        client = None
            self._cockpit_client = client
        return self._cockpit_client

    def action_open_conversations(self) -> None:
        """``v``: push the conversation list for the current project filter.

        The sidebar holds *labels* (a real project named ``all`` shows as
        ``all (project)``); the cockpit takes real project names, so the
        synthetic label is mapped back here -- it never leaks out as a name.
        """
        self.push_screen(
            ConversationsScreen(
                project=fleet_tui_model.project_name(self._active_project)
            )
        )

    def open_chat(self, conversation) -> None:
        """Push the chat screen for one conversation.

        The screen gets the app's queue and draft stores, so a follow-up queued
        behind a running turn is still waiting and a message typed but not sent
        is still in the input when the chat is opened again.
        """
        self.push_screen(ChatScreen(conversation=conversation,
                                    queues=self._chat_queues,
                                    drafts=self._chat_drafts))

    def _map_state(self):
        """The map picture's data, from the raw payloads already in hand.

        Never calls the client: the last applied refresh (or the snapshot the
        app opened on) is the source, so both the splash and ``g`` paint
        without waiting on the queue.
        """
        return fleet_tui_map.build_map_state(
            self._tasks_raw, self._runners_raw, now=self._now()
        )

    def _push_map_splash(self) -> None:
        """Push the launch splash: the map, from cache, at most 2 seconds."""
        self.push_screen(
            MapScreen(
                state_provider=self._map_state,
                splash=True,
                splash_seconds=self.splash_seconds,
                ascii_only=self.ascii_only,
                histories=self._map_history,
            )
        )

    def action_open_map(self) -> None:
        """``g``: open the text map; ``g``/Esc/``q`` closes it again."""
        if not self._is_main_screen():
            return
        self.push_screen(
            MapScreen(
                state_provider=self._map_state,
                ascii_only=self.ascii_only,
                histories=self._map_history,
            )
        )

    def action_open_settings(self) -> None:
        """``s``: the AI settings -- provider, model and effort per role.

        Pushed on the main screen only: a modal or a full-screen chat already
        owns the keyboard, so the key never fires behind it.
        """
        if not self._is_main_screen():
            return
        self.push_screen(SettingsScreen())

    def action_open_notes(self) -> None:
        """``n``: view and edit the notes -- one per project, plus ``global``.

        A note lives on the cockpit, so without one there is nothing to show and
        the status line says so.  Pushed on the main screen only (a modal or the
        chat already owns the keyboard), and it opens on the selected project's
        scope -- ``global`` while every project is selected.
        """
        cockpit = self.cockpit()
        if cockpit is None:
            self._set_status(COCKPIT_NOT_CONFIGURED)
            return
        if not self._is_main_screen():
            return
        name = fleet_tui_model.project_name(self._active_project)
        scope = name if name and name != fleet_tui_model.ALL_PROJECT else "global"
        self.push_screen(
            NotesScreen(
                cockpit,
                initial_scope=scope,
                ascii_only=self.ascii_only,
                drafts=self._notes_drafts,
                save_lock=self._notes_save_lock,
                scope_gen=self._notes_scope_gen,
            )
        )

    def action_new_project(self) -> None:
        """``+`` (or the sidebar's ``+ new project`` line): open the modal.

        A modal has focus while it is open, so the key never fires behind it;
        the app-level binding only acts on the fleet view.
        """
        if not self._is_main_screen():
            return
        self.push_screen(NewProjectScreen())

    def action_edit_project_repos(self) -> None:
        """``R``: add or remove a repository of the active project.

        The project's own record (name, repository list) comes from the last
        refresh, so the screen opens without another fetch; it pushes only from
        the main screen and only for a real project.
        """
        if not self._is_main_screen():
            return
        name = fleet_tui_model.project_name(self._active_project)
        if not name or name == fleet_tui_model.ALL_PROJECT:
            self._set_status("select a project to edit its repositories")
            return
        project = None
        for entry in self._projects_raw or []:
            if isinstance(entry, dict) and entry.get("name") == name:
                project = entry
                break
        if project is None:
            self._set_status("project %s is not on the cockpit" % name)
            return
        self.push_screen(RepoScreen(project))

    def action_delete_project(self) -> None:
        """``D``: preview and delete the active project across every machine.

        When ``all`` is selected and offline machines still have pending
        deletions, opens the pending-deletions status screen instead.
        """
        if not self._is_main_screen():
            return
        name = fleet_tui_model.project_name(self._active_project)
        if not name or name == fleet_tui_model.ALL_PROJECT:
            pending = self._pending_deletions()
            if pending:
                self.push_screen(DeleteProjectScreen(pending_deletions=pending))
            else:
                self._set_status("select a project to delete")
            return
        if name == "agent-orchestrator":
            self._set_status("cannot delete agent-orchestrator")
            return
        self.push_screen(DeleteProjectScreen(project_name=name))

    async def new_project_created(self, project) -> None:
        """Refresh the project list and select a project just created.

        Called by ``NewProjectScreen`` once ``POST /v1/projects`` answered:
        the sidebar is re-fetched from the server, the new project is
        selected (its rows are re-derived from memory) and a one-line status
        confirms it.
        """
        name = str(project.get("name") or "") if isinstance(project, dict) else ""
        warning = (str(project.get("warning") or "").strip()
                   if isinstance(project, dict) else "")
        await self._rebuild()
        if name:
            await self.set_project(name)
            status = "project %s created" % name
        else:
            status = "project created"
        if warning:
            status = "%s - %s" % (status, warning)
        self._set_status(status)

    def boss_settings_changed(self) -> None:
        """The provider/model/effort behind the chat may have changed.

        Called by ``SettingsScreen`` after a save lands, so an open chat repaints
        its usage strip against the model that now answers it (the context
        window is the model's, not the old one's). Nothing is fetched while no
        chat is open, and no timer is involved: the screen re-reads once, on
        this event.
        """
        for screen in list(getattr(self, "screen_stack", ()) or ()):
            if isinstance(screen, ChatScreen):
                screen.usage_changed()

    # ------------------------------------------------------------------
    # Timers
    # ------------------------------------------------------------------

    def _on_refresh_timer(self) -> None:
        # Single-flight: while a fetch is in flight a tick is dropped, never
        # queued, so the request rate can never exceed the interval and the
        # client is idle between cycles.
        if self._fetch_task is not None and not self._fetch_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._fetch_task = loop.create_task(self._fetch_and_apply())
        # A session whose first paint had nothing to show says what it waits
        # for, on the status line only, until the answer is applied.
        self._begin_loading("loading fleet status")

    def _on_animation_timer(self) -> None:
        # Redraw the graph canvas in place; never remount anything here.
        canvas = self._canvas()
        if canvas is not None:
            canvas.tick()
        # The "updated Xs ago" age on the top line is recomputed from
        # self._updated_ts here -- never a network call.
        self._render_summary()
        # The waiting line's spinner moves here too: one frame of the status
        # line, and nothing else is touched (no canvas, no logo, no rows).
        if self._loading_label is not None:
            self._loading_index = (self._loading_index + 1) % len(
                fleet_tui_model.SPINNER_FRAMES)
            self._render_status()
        # A pending task action never survives a 30 s idle: expire it
        # client-side too (best-effort abort) and drop the status line.
        if self._pending_action is not None and not self._pending_fresh():
            try:
                self._abort_pending_action(drop_status=True)
            except Exception:
                self._pending_action = None

    def _canvas(self):
        try:
            return self.query_one("#graph", GraphCanvas)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Data refresh (one background fetcher; the UI thread only applies)
    # ------------------------------------------------------------------

    def _now(self) -> float:
        if self.clock is not None:
            try:
                return float(self.clock())
            except Exception:
                pass
        return time.time()

    def _cache_dir(self):
        """The snapshot cache directory (explicit arg, else env, else default)."""
        if self._cache_dir_override:
            return str(self._cache_dir_override)
        return fleet_tui_cache.cache_dir()

    def _load_cached_snapshot(self) -> None:
        """Load the last snapshot synchronously (a local file; never raises)."""
        snapshot = fleet_tui_cache.load_snapshot(self._cache_dir())
        if snapshot is None:
            return
        self._tasks_raw = list(snapshot.get("tasks") or [])
        self._runners_raw = list(snapshot.get("runners") or [])
        self._projects_raw = list(snapshot.get("projects") or [])
        self._project_deletions = list(snapshot.get("deletions") or [])
        try:
            self._updated_ts = float(snapshot.get("fetched_at"))
        except (TypeError, ValueError):
            self._updated_ts = None
        self._updated_stale = False
        self._record_map_history()

    def _record_map_history(self) -> None:
        """Record one cpu sample per machine from the runner data in hand.

        Called when new runner data is applied (the startup cache load and
        every finished refresh) -- never from the 0.25 s animation tick -- so
        the map's rolling history holds distinct readings and the sparkline
        shows a real trend instead of one reading copied eight times.
        """
        try:
            machines = fleet_tui_map.build_map_state(
                self._tasks_raw, self._runners_raw, now=self._now()
            ).get("machines") or []
        except Exception:
            return
        for machine in machines:
            if not isinstance(machine, dict):
                continue
            name = str(machine.get("name") or "")
            if not name:
                continue
            history = self._map_history.get(name)
            if history is None:
                history = fleet_tui_map.SparkHistory(size=MAP_HISTORY_SIZE)
                self._map_history[name] = history
            history.push(machine.get("cpu"))

    def _set_status(self, text) -> None:
        # A real message is the newer news: it takes the line back from the
        # generic waiting word (which only ever stands in for "nothing yet").
        if _clean(text):
            self._loading_label = None
        self._status_text = _clean(text)
        self._render_status()
        self._render_footer()

    def _has_view_data(self) -> bool:
        """True when the dashboard already has rows or machines to look at."""
        try:
            return bool(self._all_summaries) or bool(self._drawn_machines)
        except Exception:
            return False

    def _begin_loading(self, label="loading") -> None:
        """Say ``loading...`` on the status line while a fetch has nothing yet.

        Only armed when the dashboard has nothing to show: with rows (or a
        cached snapshot) already on screen the fetch is a refresh, and the
        "updated Xs ago" age is what tells the human it is moving. An explicit
        message already on the line (a confirmation, an error) wins over the
        generic word, and the line it writes is a fixed one-line widget that
        already exists, so this can never change the layout, the canvas or a
        mounted logo.
        """
        if self._has_view_data() or self._status_text:
            return
        self._loading_label = _clean(str(label or "")) or "loading"
        self._loading_index = 0
        self._render_status()

    def _end_loading(self) -> None:
        """The fetch landed: the waiting word leaves the status line."""
        if self._loading_label is None:
            return
        self._loading_label = None
        self._loading_index = 0
        self._render_status()

    # ------------------------------------------------------------------
    # A cockpit (or queue) that went away: ``disconnected`` and the reconnect
    # ------------------------------------------------------------------

    def _set_cockpit_updating(self, updating) -> None:
        """Track whether a fleet update is actively draining or restarting."""
        updating = bool(updating)
        if updating == self._cockpit_updating:
            return
        self._cockpit_updating = updating
        for screen in self._chat_screens():
            handler = getattr(screen, "note_cockpit_updating", None)
            if not callable(handler):
                continue
            try:
                handler(updating)
            except Exception:
                logger.debug("chat updating notify failed", exc_info=True)
        self._render_summary()
        self._render_status()
        self._render_footer()

    def _set_cockpit_disconnected(self, disconnected) -> None:
        """Record the cockpit's reachability and follow the transition.

        True -> the last good data stays on screen, ``disconnected`` (or
        ``fleet is updating`` during an activation) is painted on the status
        line and the summary, a retry is armed at ``_reconnect_delay`` pace,
        and every open chat is told so an idle one shows it too. False after a
        True -> the state clears, the cycle that just answered has already
        refreshed projects / boss-auto / tasks / runners, and the open chats
        are told to reload their transcripts so nothing that happened during
        the restart is lost.
        """
        disconnected = bool(disconnected)
        if disconnected == self._cockpit_disconnected:
            if disconnected:
                # Still away: keep the next retry armed (the transition armed
                # the first one; this keeps the loop going until it answers).
                self._arm_reconnect()
            return
        self._cockpit_disconnected = disconnected
        if disconnected:
            self._arm_reconnect()
        else:
            self._disarm_reconnect()
            if not self._cockpit_updating:
                self._set_status("cockpit reconnected")
        for screen in self._chat_screens():
            if self._cockpit_updating:
                handler = getattr(screen, "note_cockpit_updating", None)
                if callable(handler):
                    try:
                        handler(True)
                    except Exception:
                        logger.debug("chat updating notify failed", exc_info=True)
                continue
            handler = getattr(
                screen,
                "note_cockpit_disconnected" if disconnected
                else "note_cockpit_reconnected",
                None,
            )
            if not callable(handler):
                continue
            try:
                handler()
            except Exception:
                logger.debug("chat reconnect notify failed", exc_info=True)
        self._render_summary()
        self._render_status()
        self._render_footer()

    def _chat_screens(self):
        """Every ``ChatScreen`` currently on the stack (never raises)."""
        try:
            stack = list(getattr(self, "screen_stack", None) or [])
        except Exception:
            return []
        return [screen for screen in stack if isinstance(screen, ChatScreen)]

    def _arm_reconnect(self) -> None:
        """Arm one retry of the whole refresh while the cockpit is away.

        The regular refresh timer keeps running too; this only makes the
        reconnect prompt when ``refresh_interval`` is long. One timer, never a
        second one stacked on top of it.
        """
        if self._reconnect_timer is not None:
            return
        try:
            delay = float(getattr(self, "_reconnect_delay", 0.5) or 0.0)
        except (TypeError, ValueError):
            delay = 0.5
        try:
            self._reconnect_timer = self.set_timer(
                max(0.01, delay), self._reconnect_tick)
        except Exception:
            self._reconnect_timer = None

    def _disarm_reconnect(self) -> None:
        timer = self._reconnect_timer
        self._reconnect_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:
            pass

    def _reconnect_tick(self) -> None:
        """One armed retry: run a refresh now (single-flight, never stacked)."""
        self._reconnect_timer = None
        if not self._cockpit_disconnected:
            return
        self._on_refresh_timer()

    def _status_line(self) -> str:
        """What ``#status`` says right now: the news, or what we wait for."""
        if self._loading_label is not None:
            line = fleet_tui_model.loading_line(
                self._loading_label, index=self._loading_index,
                ascii_only=self.ascii_only)
        else:
            line = self._status_text
        sep = "|" if self.ascii_only else "·"
        cap_line = fleet_tui_model.boss_auto_cap_line(self._boss_auto)
        if cap_line:
            # The day's auto turns are spent: the pause is the news, so it goes
            # first and in plain words -- the badge's ``200/200`` alone asks the
            # human to remember what the second number was.
            line = ("%s %s %s" % (cap_line, sep, line)) if line else cap_line
        bench_line = fleet_tui_model.provider_bench_line(self._provider_benches)
        if bench_line:
            # A benched provider explains at a glance why no work is starting
            # ("claude is out until 19:30"), and it clears itself once the
            # reset time passes: the line is rebuilt from the benches on every
            # paint, never kept as stale text.
            line = ("%s %s %s" % (bench_line, sep, line)) if line else bench_line
        gpu_line = fleet_tui_model.gpu_status_line(
            self._runners_raw, self._tasks_raw)
        if gpu_line:
            # Whether the one expensive machine is up, and whether it is
            # already working, sits beside the rest of the news.  With no GPU
            # runner registered this is "" and the line is unchanged.
            line = ("%s %s %s" % (gpu_line, sep, line)) if line else gpu_line
        if self._cockpit_updating:
            note = "fleet is updating"
            line = ("%s %s %s" % (note, sep, line)) if line else note
        elif self._cockpit_disconnected:
            # The outage is the news while it lasts: whatever else the line
            # says, it also says ``disconnected`` (the dashboard keeps its
            # last good data instead of blanking). The note goes first, so a
            # long error beside it can never push it off a narrow line.
            note = "disconnected - reconnecting..."
            line = ("%s %s %s" % (note, sep, line)) if line else note
        return line

    def _render_status(self) -> None:
        """Paint the stored status text into ``#status`` (one dim line)."""
        try:
            status = self.query_one("#status", Static)
        except Exception:
            return
        try:
            width = int(self.screen.size.width) - 2
        except Exception:
            width = 0
        status.update(Text(_truncate(self._status_line(), width, self.ascii_only)))
        # What this paint said about the benches, so the next refresh only
        # repaints when the bench text itself changes (it does when a reset
        # time passes, even though the fetched figures did not move).
        self._provider_bench_rendered = fleet_tui_model.provider_bench_line(
            self._provider_benches)
        # ...and what it said about the GPU, so a machine that comes up, goes
        # away or picks up a task repaints the line on the refresh that says so.
        self._gpu_status_rendered = fleet_tui_model.gpu_status_line(
            self._runners_raw, self._tasks_raw)

    # ------------------------------------------------------------------
    # The autonomous boss watcher's badge and quiet switch
    # ------------------------------------------------------------------

    def boss_auto_badge_text(self) -> str:
        """The compact badge text: ``AUTO 2/10`` / ``QUIET 2/10`` (or "").

        Empty while the status is unknown -- no cockpit configured, an older
        server, or a client whose call failed -- so the badge never claims a
        state it was not told.
        """
        doc = self._boss_auto
        if not isinstance(doc, dict):
            return ""
        label = "QUIET" if doc.get("quiet") else "AUTO"
        try:
            count = int(doc.get("daily_count") or 0)
            cap = int(doc.get("daily_cap") or 0)
        except (TypeError, ValueError):
            return label
        return "%s %d/%d" % (label, count, cap) if cap > 0 else label

    def _render_boss_auto(self) -> None:
        """Paint the badge into ``#boss-auto`` (memoized: no repaint spam)."""
        try:
            widget = self.query_one("#boss-auto", Static)
        except Exception:
            return
        text = self.boss_auto_badge_text()
        if text == self._boss_auto_rendered:
            return
        self._boss_auto_rendered = text
        try:
            widget.update(Text(text))
        except Exception:
            self._boss_auto_rendered = None

    def action_toggle_boss_quiet(self) -> None:
        """``Q``: turn the watcher's quiet mode on or off, with a status line.

        The switch is the server's (persisted there), so this only asks, off
        the UI thread like every other cockpit call; a client without the call,
        or one that refuses it, says so on the status line and changes nothing.
        """
        doc = self._boss_auto if isinstance(self._boss_auto, dict) else {}
        want = not bool(doc.get("quiet"))
        _spawn(self, self._toggle_boss_quiet(want, doc))

    async def _toggle_boss_quiet(self, want, doc) -> None:
        client = self.cockpit()
        setter = getattr(client, "set_boss_auto_quiet", None)
        if not callable(setter):
            self._set_status("auto quiet: no cockpit")
            return
        try:
            result = await asyncio.to_thread(setter, want)
        except Exception as exc:
            self._set_status("auto quiet: %s" % _cockpit_error_message(exc))
            return
        self._boss_auto = result if isinstance(result, dict) else dict(doc, quiet=want)
        self._render_boss_auto()
        # Quiet is not the daily cap, but the status line reads the same dict.
        self._render_status()
        self._set_status("auto boss quiet: %s" % ("on" if want else "off"))

    async def _rebuild(self) -> None:
        """Await one full refresh (fetch + apply) that started at or after this
        call, so a caller that just changed the client data sees fresh data.

        Still single-flight: an already in-flight background fetch is awaited
        first, never queued behind or run next to another one.
        """
        task = self._fetch_task
        if task is not None and not task.done():
            try:
                await task
            except Exception:
                pass
        self._on_refresh_timer()
        task = self._fetch_task
        if task is not None:
            try:
                await task
            except Exception:
                pass

    async def _fetch_and_apply(self) -> None:
        """UI-loop task: fetch + derive in a worker thread, then apply here."""
        try:
            payload = await asyncio.to_thread(self._fetch_and_derive)
        except Exception as exc:
            payload = {"errors": ["fetch error: %s" % (exc,)], "cache_ok": True}
        try:
            await self._apply_payload(payload)
        except Exception as exc:
            self._set_status("rebuild error: %s" % (exc,))

    def _fetch_and_derive(self):
        """One fetch cycle -- runs in a worker thread, never on the UI thread.

        Performs the three client calls (in order: status, list_runners,
        list_projects), the derivation (full picture and visible slice,
        badge counts, visible task slice, ``_number_by_task``) and the
        snapshot write.  Returns the payload the UI thread applies.
        """
        now = self._now()
        project = self._active_project
        state_filter = self._state_filter
        tasks, runners, projects = [], [], []
        errors = []
        # The first transient failure of this cycle (a restarted cockpit or a
        # queue that is momentarily gone): the UI thread turns it into the
        # ``disconnected`` state instead of just a refresh error.
        probe = {}
        client = self.client
        if client is not None:
            calls = (
                ("status", getattr(client, "status", None), "tasks"),
                ("runners", getattr(client, "list_runners", None), "runners"),
                ("projects", getattr(client, "list_projects", None), "projects"),
            )
            for label, fn, target in calls:
                if not callable(fn):
                    continue
                try:
                    value = fn()
                except Exception as exc:
                    errors.append("%s failed: %s" % (label, exc))
                    if "disconnect" not in probe and _is_disconnect_error(exc):
                        probe["disconnect"] = exc
                    continue
                if target == "tasks":
                    tasks = list(value or [])
                elif target == "runners":
                    runners = list(value or [])
                else:
                    projects = list(value or [])
        if errors:
            # A failed client call leaves the last good data (and the last
            # good snapshot) untouched; the UI marks the age stale.  The auto
            # boss badge is read here too: it is the cockpit's own status, so
            # a broken queue client never blanks it.
            boss_auto = self._fetch_boss_auto(probe)
            updating = (bool(boss_auto.get("updating"))
                        if isinstance(boss_auto, dict) and "updating" in boss_auto
                        else None)
            return {"errors": errors, "cache_ok": True,
                    "boss_auto": boss_auto,
                    "updating": updating,
                    "benches": self._fetch_benches(probe),
                    "disconnected": "disconnect" in probe}
        # The cockpit's own project records carry the repository list that
        # keeps a multi-repo project on one sidebar line; they are folded into
        # the queue's registry, never fetched in place of it.
        cockpit_projects = self._fetch_cockpit_projects(probe)
        if not cockpit_projects and "disconnect" in probe:
            # A cockpit that is restarting has no records to answer with: the
            # last good ones stay merged, so the sidebar (and everything else
            # on screen) does not shrink while the outage lasts.
            cockpit_projects = list(self._cockpit_projects_raw)
        # Prefer the queue directly for deletion tombstones so a cockpit-to-
        # queue hiccup never clears them; fall back to cockpit, and keep the
        # last known list on any failure rather than resurrecting deleted tabs.
        queue_deletions = self._fetch_queue_project_deletions(probe)
        if queue_deletions is not None:
            project_deletions = queue_deletions
            effective_deletions = list(queue_deletions)
        else:
            cockpit_deletions = self._fetch_project_deletions(probe)
            if cockpit_deletions is not None:
                project_deletions = cockpit_deletions
                effective_deletions = list(cockpit_deletions)
            else:
                project_deletions = None
                effective_deletions = list(self._project_deletions)
        if not projects:
            file_projects = self._read_projects_file()
            if effective_deletions:
                deleted_map = fleet_tui_model._deleted_project_timestamps(effective_deletions)
                pf_path = self._projects_file_path()
                try:
                    pf_mtime = float(os.stat(pf_path).st_mtime) if pf_path else None
                except OSError:
                    pf_mtime = None
                filtered_file = []
                for item in file_projects:
                    fname = item.get("name") if isinstance(item, dict) else item
                    if fname in deleted_map:
                        del_ts = deleted_map[fname]
                        if del_ts is None or pf_mtime is None or pf_mtime <= del_ts:
                            continue
                    filtered_file.append(item)
                file_projects = filtered_file
            projects = file_projects
        projects = fleet_tui_model.merge_projects(projects, cockpit_projects)
        if cockpit_projects:
            self._cockpit_projects_raw = [
                dict(entry) for entry in cockpit_projects if isinstance(entry, dict)
            ]
        # The applied ledger is read once per refresh, here in the worker
        # thread (same thread rules as the detail lines), never on the UI
        # thread; a missing/corrupt ledger reads as empty.
        applied_ids = fleet_tui_model.read_applied_ids()
        full = self._derive_full(
            tasks, runners, projects, now, applied_ids,
            deletions=effective_deletions,
        )
        view = dict(full)
        active_for_view = project
        if (active_for_view != fleet_tui_model.ALL_PROJECT
                and active_for_view not in (full["names"] or [fleet_tui_model.ALL_PROJECT])):
            active_name = fleet_tui_model.project_name(active_for_view)
            if active_name in fleet_tui_model._deleted_project_timestamps(effective_deletions):
                active_for_view = fleet_tui_model.ALL_PROJECT
        view.update(
            self._derive_visible(
                tasks, runners, projects, full["names"], active_for_view,
                state_filter, now, applied_ids,
            )
        )
        cache_ok = fleet_tui_cache.save_snapshot(
            self._cache_dir(), tasks, runners, projects, now,
            deletions=effective_deletions,
        )
        boss_auto = self._fetch_boss_auto(probe)
        updating = (bool(boss_auto.get("updating"))
                    if isinstance(boss_auto, dict) and "updating" in boss_auto
                    else None)
        return {
            "tasks": tasks,
            "runners": runners,
            "projects": projects,
            "fetched_at": now,
            "view": view,
            "project": active_for_view,
            "state_filter": state_filter,
            "errors": [],
            "cache_ok": cache_ok,
            "applied_ids": applied_ids,
            "boss_auto": boss_auto,
            "updating": updating,
            "project_deletions": project_deletions,
            "benches": self._fetch_benches(probe),
            "disconnected": "disconnect" in probe,
        }

    def _fetch_benches(self, probe=None):
        """The queue's active provider benches, best effort (never raises).

        ``{provider: bench_until}`` when the queue answers, ``None`` when it
        could not be asked at all -- no client, a client without the call (an
        older server, a test double), or a failed call. The UI then keeps the
        last known benches, so the line never invents a bench and never drops
        one just because a refresh hiccuped. A transient failure is recorded in
        ``probe`` (see ``_fetch_cockpit_projects``).
        """
        client = self.client
        benches = getattr(client, "benches", None)
        if not callable(benches):
            return None
        try:
            value = benches()
        except Exception as exc:
            if isinstance(probe, dict) and "disconnect" not in probe:
                if _is_disconnect_error(exc):
                    probe["disconnect"] = exc
            return None
        return dict(value) if isinstance(value, dict) else None

    def _fetch_cockpit_projects(self, probe=None):
        """The cockpit's project records, best effort (never raises).

        Runs in the worker thread like every other network call. No cockpit, a
        client without the call (an older server, a test double) or a failed
        call simply leaves the queue's registry alone: the dashboard's own
        refresh is never failed by it. A *transient* failure (the cockpit
        restarting: status 0 or a 502/503/504) is recorded in ``probe`` so the
        UI thread can say ``disconnected`` instead of ignoring it.
        """
        client = self.cockpit()
        lister = getattr(client, "list_projects", None)
        if not callable(lister):
            return []
        try:
            projects = lister()
        except Exception as exc:
            if isinstance(probe, dict) and "disconnect" not in probe:
                if _is_disconnect_error(exc):
                    probe["disconnect"] = exc
            return []
        return [dict(entry) for entry in projects or [] if isinstance(entry, dict)]

    def _fetch_boss_auto(self, probe=None):
        """The autonomous boss watcher's status, best effort (never raises).

        Runs in the worker thread like every other network call. A client
        without the call (an older server, a test double) or one that fails
        simply means the badge stays dark: the dashboard's own refresh is never
        failed by it. A transient failure is recorded in ``probe`` (see
        ``_fetch_cockpit_projects``).
        """
        client = self.cockpit()
        status = getattr(client, "boss_auto_status", None)
        if not callable(status):
            return None
        try:
            doc = status()
        except Exception as exc:
            if isinstance(probe, dict) and "disconnect" not in probe:
                if _is_disconnect_error(exc):
                    probe["disconnect"] = exc
            return None
        return doc if isinstance(doc, dict) else None

    def _fetch_project_deletions(self, probe=None):
        """Pending/recent project deletions from the cockpit, best effort."""
        client = self.cockpit()
        lister = getattr(client, "project_deletions", None)
        if not callable(lister):
            return None
        try:
            items = lister()
        except Exception as exc:
            if isinstance(probe, dict) and "disconnect" not in probe:
                if _is_disconnect_error(exc):
                    probe["disconnect"] = exc
            return None
        return [dict(item) for item in (items or []) if isinstance(item, dict)]

    def _fetch_queue_project_deletions(self, probe=None):
        """Fallback: project deletions straight from the queue client, best effort."""
        client = self.client
        lister = getattr(client, "list_project_deletions", None)
        if not callable(lister):
            return None
        try:
            items = lister()
        except Exception as exc:
            if isinstance(probe, dict) and "disconnect" not in probe:
                if _is_disconnect_error(exc):
                    probe["disconnect"] = exc
            return None
        return [dict(item) for item in (items or []) if isinstance(item, dict)]

    def _pending_deletions(self):
        """Return project deletion entries that still have a pending or errored machine."""
        out = []
        for entry in (self._project_deletions or ()):
            machines = (entry or {}).get("machines") or {}
            if any((m or {}).get("status") in ("pending", "error") for m in machines.values()):
                out.append(entry)
        return out

    async def _apply_payload(self, payload) -> None:
        """UI thread: apply a finished fetch payload to the widgets."""
        # The fetch is over whichever way it ended: the waiting line comes down
        # before anything is painted, so the answer (or the error) is what the
        # status line says from here.
        self._end_loading()
        boss_auto = payload.get("boss_auto")
        disconnected = bool(payload.get("disconnected"))
        updating_flag = payload.get("updating")
        if updating_flag is True:
            new_updating = True
        elif updating_flag is False:
            new_updating = False
        elif disconnected:
            new_updating = self._cockpit_updating
        else:
            new_updating = False
        if (boss_auto is not None or "boss_auto" in payload) and not (
            boss_auto is None and disconnected
        ):
            # A None while the cockpit is away is not an answer: the last good
            # badge stays up with the rest of the last good data instead of
            # blanking while the restart lasts.
            new_boss_auto = boss_auto if isinstance(boss_auto, dict) else None
            if new_boss_auto != self._boss_auto:
                # The status line reads the watcher's figures (the daily-limit
                # notice is prefixed from them), so every real change repaints
                # it at once -- the 199->200 turn that spends the cap, and the
                # daily reset back to 0 that clears the notice.
                self._boss_auto = new_boss_auto
                self._render_status()
        benches = payload.get("benches")
        if isinstance(benches, dict):
            # Only a real answer (a dict) replaces what we know; a failed or
            # unsupported call carries None and keeps the last known benches
            # with the rest of the last good data. The status line names
            # whichever are still in force at paint time, so the repaint is
            # driven by that text -- a bench that was already there is not
            # repainted, and one whose reset time has just passed leaves the
            # line on this very refresh.
            self._provider_benches = dict(benches)
            if (fleet_tui_model.provider_bench_line(self._provider_benches)
                    != self._provider_bench_rendered):
                self._render_status()
        deletions = payload.get("project_deletions")
        if deletions is not None:
            self._project_deletions = list(deletions)
        self._set_cockpit_updating(new_updating)
        # A transient failure (the cockpit or the queue is away: a restart)
        # is not the same news as a broken call. It sets the dashboard's
        # ``disconnected`` state -- the last good data stays on screen, the
        # status line and the summary say so, a retry is armed, and every open
        # chat is told (so an idle one shows it too). A cycle that answers
        # again clears the state, refreshes what it just fetched, and tells
        # the open chats to reload the transcript they missed.
        self._set_cockpit_disconnected(disconnected)
        errors = payload.get("errors") or []
        if errors:
            # Keep the last good data and the old timestamp; only the age
            # goes stale.
            self._updated_stale = True
            if self._cockpit_updating and disconnected:
                self._set_status("")
            else:
                self._set_status("refresh error: " + "; ".join(errors))
            self._render_summary()
            self._render_boss_auto()
            self._render_footer()
            return
        self._tasks_raw = list(payload.get("tasks") or [])
        self._runners_raw = list(payload.get("runners") or [])
        self._projects_raw = list(payload.get("projects") or [])
        # The GPU line reads the fresh runners and tasks: a machine that just
        # came up, went away or picked up a task is news, so the line repaints
        # on the refresh that sees it (and only then -- an unchanged state is
        # not repainted).
        if (fleet_tui_model.gpu_status_line(self._runners_raw, self._tasks_raw)
                != self._gpu_status_rendered):
            self._render_status()
        # New runner data: one fresh cpu reading for the map's sparkline (the
        # animation tick never samples).
        self._record_map_history()
        applied = payload.get("applied_ids")
        if applied is not None:
            try:
                self._applied_ids = {str(task_id) for task_id in applied}
            except TypeError:
                pass
        try:
            self._updated_ts = float(payload.get("fetched_at"))
        except (TypeError, ValueError):
            self._updated_ts = self._now()
        self._updated_stale = False
        view = dict(payload.get("view") or {})
        async with self._paint_lock:
            valid_names = view.get("names") or [fleet_tui_model.ALL_PROJECT]
            if (self._active_project != fleet_tui_model.ALL_PROJECT
                    and self._active_project not in valid_names):
                active_name = fleet_tui_model.project_name(self._active_project)
                if active_name in fleet_tui_model._deleted_project_timestamps(self._project_deletions):
                    self._active_project = fleet_tui_model.ALL_PROJECT
            if (self._active_project, self._state_filter) != (
                payload.get("project"),
                payload.get("state_filter"),
            ):
                # The filter changed while the fetch was in flight (or while
                # this apply waited its turn to paint): re-derive the visible
                # slice locally from the fresh raw data, so the paint is never
                # for a filter the boss has already left.
                view.update(
                    self._derive_visible(
                        self._tasks_raw,
                        self._runners_raw,
                        self._projects_raw,
                        view.get("names") or ["all"],
                        self._active_project,
                        self._state_filter,
                        self._now(),
                        self._applied_ids,
                    )
                )
            await self._paint_view(view)
        if not payload.get("cache_ok", True):
            self._set_status("cache write failed (snapshot not updated)")

    # ------------------------------------------------------------------
    # Derivation (pure; runs in the fetch thread or locally on the UI thread)
    # ------------------------------------------------------------------

    def _derive_full(self, tasks, runners, projects, now, applied_ids=None,
                     deletions=None):
        """The filter-independent picture: summaries, machines, names, badges."""
        all_state = fleet_tui_model.build_graph_state(
            tasks, runners, projects, project="all", state_filter="all", now=now,
            applied_ids=applied_ids, deletions=deletions,
        )
        all_summaries = {
            summary.get("id"): summary for summary in all_state.get("tasks") or []
        }
        all_machines = list(all_state.get("machines") or [])
        names = list(all_state.get("projects") or ["all"])
        # Per-project badge: the count of its active tasks (queued/running/
        # reviewing/review_pending -- not escalated/rejected/failed/applied)
        # over all tasks, not just the visible slice. Keyed by the sidebar
        # label, so a real project named ``all`` keeps its own badge next to
        # the every-project total.
        groups = fleet_tui_model.project_groups(projects)
        badges = {}
        for summary in all_summaries.values():
            if summary.get("status") in ACTIVE_FILTER_STATES:
                project = fleet_tui_model.project_label(
                    fleet_tui_model.group_project(
                        str(summary.get("project") or "?"), groups)
                )
                badges[project] = badges.get(project, 0) + 1
        badges[fleet_tui_model.ALL_PROJECT] = sum(badges.values())
        return {
            "all_summaries": all_summaries,
            "all_machines": all_machines,
            "names": names,
            "badges": badges,
        }

    def _derive_visible(self, tasks, runners, projects, names, project, state_filter, now,
                        applied_ids=None):
        """The currently visible slice (project + state filter) and its numbers."""
        visible = _visible_tasks(tasks, project, state_filter, now,
                                 fleet_tui_model.project_groups(projects))
        state = fleet_tui_model.build_graph_state(
            visible, runners, projects, project="all", state_filter="all", now=now,
            applied_ids=applied_ids,
        )
        state["projects"] = names
        state["active_project"] = project
        state["state_filter"] = state_filter
        # The 1-based numbers of the visible list: the arrow badges and the
        # DETAILS ``#N`` both come from here.
        number_by_task = {
            str(summary.get("id")): summary.get("number")
            for summary in state.get("tasks") or []
        }
        return {"state": state, "number_by_task": number_by_task}

    async def _refresh_local(self) -> None:
        """Re-derive the view from the raw data already in memory (no client
        call) and repaint immediately -- used at startup (cache paint) and by
        the ``f``/``p``/sidebar project changes."""
        now = self._now()
        tasks, runners, projects = (
            self._tasks_raw,
            self._runners_raw,
            self._projects_raw,
        )
        # Local re-derive (filter/project change): no client call, and the
        # applied ledger is not re-read here -- it is read once per refresh.
        full = self._derive_full(
            tasks, runners, projects, now, self._applied_ids,
            deletions=self._project_deletions,
        )
        # Only reset an active project locally when it was actually deleted
        # (never during startup with an empty cache before the first fetch,
        # which would clobber ``fleet tui --project X``).
        if (self._active_project != fleet_tui_model.ALL_PROJECT
                and self._active_project not in (full["names"] or [fleet_tui_model.ALL_PROJECT])):
            active_name = fleet_tui_model.project_name(self._active_project)
            if active_name in fleet_tui_model._deleted_project_timestamps(self._project_deletions):
                self._active_project = fleet_tui_model.ALL_PROJECT
        view = dict(full)
        view.update(
            self._derive_visible(
                tasks, runners, projects, full["names"],
                self._active_project, self._state_filter, now,
                self._applied_ids,
            )
        )
        await self._apply_view(view)

    async def _apply_view(self, view) -> None:
        """UI thread: paint one derived view, one repaint at a time.

        Every repaint of the main screen comes through here (a local
        re-derive from a filter/project change, and a finished background
        fetch), so it is the one place that can keep two of them from
        interleaving: the paint awaits mounts, and an older paint that resumes
        after a newer one would leave the rows of a filter the boss already
        left behind -- a click that visibly did nothing.
        """
        async with self._paint_lock:
            await self._paint_view(view)

    async def _paint_view(self, view) -> None:
        """UI thread: apply a derived view to the widgets (in place, no remount)."""
        self._all_summaries = view.get("all_summaries") or {}
        self._all_machines = list(view.get("all_machines") or [])
        self._badge_counts = view.get("badges") or {}
        state = view.get("state") or {}
        self.graph_state = state
        # The rows the canvas is about to draw (the visible slice).
        self._drawn_machines = list(state.get("machines") or [])
        self._number_by_task = view.get("number_by_task") or {}
        await self._sync_sidebar(view.get("names") or ["all"])
        self._render_summary()
        canvas = self._canvas()
        visible = list(state.get("tasks") or [])
        # Empty state: with no visible rows the bottom panel shows the last
        # finished tasks (from the full list, ignoring the project filter)
        # and the graph shows a centred "nothing running" line.
        finished = (
            [] if visible else fleet_tui_model.last_finished(self._all_summaries.values(), 5)
        )
        if canvas is not None:
            # The text tag is the default; _sync_logos drops it below, and
            # only once a logo is really mounted over the slot (a probe that
            # merely guesses must never expose the bare badge glyph).  One
            # paint for the whole view: the setters only mark dirty here,
            # then paint() draws exactly once.
            if set(self._logo_widgets) != set(_slot_keys(state.get("machines"))):
                # Mounted logos do not cover exactly these rows (badges mode,
                # or a row appeared): show the tag this paint, _sync_logos
                # below either mounts the missing logos or leaves the tags on.
                canvas.set_provider_tags(True, paint=False)
            canvas.set_data(
                state.get("machines"), state.get("arrows"), self.ascii_only, paint=False
            )
            canvas.set_selection(self.selected, paint=False)
            canvas.set_empty(self._empty_lines_for(visible), paint=False)
            canvas.paint()
        await self._sync_task_rows(visible, finished)
        self._highlight_selection()
        await self._render_detail()
        await self._sync_logos()
        # The metrics panel (when shown) follows the same fresh data.
        self._render_metrics()
        # The active tab is part of the same paint as the rows it filters.
        self._render_filter_tabs()
        # The auto boss badge reads today's spend, so it repaints with the rows.
        self._render_boss_auto()
        # Every input of the footer (filter, screen width) can change here.
        self._render_footer()

    def _render_filter_tabs(self) -> None:
        """Highlight the tab matching the current filter (in place)."""
        for name in FILTER_CYCLE:
            try:
                tab = self.query_one("#ftab-" + name, FilterTab)
            except Exception:
                continue
            tab.update_tab(name == self._state_filter)

    def _empty_lines_for(self, visible):
        """The centred graph lines when the visible task list is empty."""
        if visible:
            return []
        lines = ["nothing running"]
        if self._all_summaries and (
            self._state_filter != "all" or self._active_project != "all"
        ):
            # A filter (or the project tab) is hiding the rows that exist.
            if self._state_filter != "all":
                lines.append("filter: %s" % self._state_filter)
            else:
                lines.append("project: %s" % self._active_project)
        return lines

    # ------------------------------------------------------------------
    # Stable widget syncing (update in place; mount/remove only the diff)
    # ------------------------------------------------------------------

    def _proj_widget_id(self, name):
        key = str(name)
        if key in self._proj_ids:
            return self._proj_ids[key]
        base = "proj-" + sanitize_id(key)
        candidate = base
        n = 2
        while candidate in self._taken_ids:
            candidate = "%s-%d" % (base, n)
            n += 1
        self._proj_ids[key] = candidate
        self._taken_ids.add(candidate)
        return candidate

    def _row_widget_id(self, task_id):
        key = str(task_id)
        if key in self._row_ids:
            return self._row_ids[key]
        base = "task-" + sanitize_id(key)
        candidate = base
        n = 2
        while candidate in self._taken_ids:
            candidate = "%s-%d" % (base, n)
            n += 1
        self._row_ids[key] = candidate
        self._taken_ids.add(candidate)
        return candidate

    def _sidebar_metrics(self, names=None):
        """``(css_width, inner)`` of the sidebar for the given project names.

        The inner width is the longest project name plus the badge column,
        clamped to ``[12, 30]``; the CSS width adds the border and padding the
        default ``SIDEBAR_WIDTH`` (16) assumes.  On a narrow screen the CSS
        width is capped so the graph keeps its columns (at 80x24 the sidebar
        stays at the default and never eats the graph).  The result is a pure
        function of the name list and the screen width: the same list never
        jitters between refreshes, and a filter change never resizes it.
        """
        if names is None:
            names = self._sidebar_names or ["all"]
        longest = 0
        for name in names:
            longest = max(longest, len(str(name)))
        # The "new project" line is a fixed label: reserve room for it so the
        # sidebar's widest terminal never clips it for lack of a long name.
        longest = max(longest, len(NEW_PROJECT_LABEL))
        inner = max(SIDEBAR_WIDTH - 4, min(longest + 3, 30))
        css = inner + 4
        try:
            screen_w = int(self.screen.size.width)
        except Exception:
            screen_w = 0
        if screen_w > 0:
            cap = screen_w - 2 - DETAILS_WIDTH - 24
            css = min(css, max(SIDEBAR_WIDTH, cap))
        return css, max(4, css - 4)

    @staticmethod
    def _new_project_width(css_width, inner):
        """The label width of the sidebar's ``+ new project`` line.

        Project rows clip to ``inner`` (name plus badge column), but this label
        is a fixed 13 cells: it gets the sidebar's real content width (its CSS
        width minus the right border and one spare cell) whenever that is
        wider, so ``+ new project`` never renders as ``+ new proje…``.
        """
        try:
            css_width = int(css_width)
        except (TypeError, ValueError):
            css_width = SIDEBAR_WIDTH
        return max(int(inner), min(css_width - 2, len(NEW_PROJECT_LABEL)))

    def _resize_sidebar(self) -> None:
        """Re-apply the sidebar width (and row widths) after a screen resize."""
        try:
            sidebar = self.query_one("#sidebar", Sidebar)
        except Exception:
            return
        css_width, inner = self._sidebar_metrics()
        try:
            sidebar.styles.width = css_width
        except Exception:
            pass
        for row in sidebar.query(ProjectRow):
            row.update_row(
                self._badge_counts.get(row.project_name, 0),
                row.project_name == self._active_project,
                inner,
            )
        new_project = self._new_project_widget()
        if new_project is not None:
            new_project.update_row(self._new_project_width(css_width, inner))

    async def _sync_sidebar(self, names) -> None:
        """Update the project sidebar rows in place (mount/remove only the diff)."""
        try:
            sidebar = self.query_one("#sidebar", Sidebar)
        except Exception:
            return
        names = [str(name) for name in (names or ["all"])]
        self._sidebar_names = names
        css_width, inner = self._sidebar_metrics(names)
        try:
            sidebar.styles.width = css_width
        except Exception:
            pass
        existing = {row.project_name: row for row in sidebar.query(ProjectRow)}
        name_set = set(names)
        doomed = [row for name, row in existing.items() if name not in name_set]
        if doomed:
            # Never unmount the focused widget while it has focus.
            self._move_focus_before_remove(
                doomed,
                [row for name, row in existing.items() if name in name_set],
            )
        for row in doomed:
            await _remove_widget(row)
            existing.pop(row.project_name, None)
        for name in names:
            row = existing.get(name)
            if row is None:
                row = ProjectRow(
                    name,
                    id=self._proj_widget_id(name),
                    width=inner,
                    ascii_only=self.ascii_only,
                )
                # Mount every project row *before* the "new project" line, so
                # that line always stays at the bottom of the sidebar.
                result = sidebar.mount(row, before=self._new_project_widget())
                if result is not None:
                    await result
                existing[name] = row
            row.update_row(
                self._badge_counts.get(name, 0),
                row.project_name == self._active_project,
                inner,
            )
        try:
            self.query_one("#new-project", NewProjectRow).update_row(
                self._new_project_width(css_width, inner)
            )
        except Exception:
            pass

    def _new_project_widget(self):
        """The sidebar's clickable "new project" line, or None before mount."""
        try:
            return self.query_one("#new-project", NewProjectRow)
        except Exception:
            return None

    def _focused_widget(self):
        """The widget that currently has focus, or None."""
        try:
            return self.screen.focused
        except Exception:
            return None

    def _move_focus_before_remove(self, doomed, survivors):
        """Focus a neighbour before unmounting the focused widget."""
        focused = self._focused_widget()
        if focused is None:
            return
        if not any(focused is widget for widget in doomed):
            return
        for widget in survivors:
            try:
                widget.focus()
                return
            except Exception:
                continue
        canvas = self._canvas()
        if canvas is not None:
            try:
                canvas.focus()
            except Exception:
                pass

    def _column_widths(self, summaries, width):
        """Fixed row columns: number, id, state word, actor (age is fixed 8).

        The id column takes whatever width is left, so the state, actor and
        age columns always stay visible and aligned.
        """
        num_w = 1
        id_w = 6
        state_w = 4
        route_w = 1
        for summary in summaries:
            summary = summary or {}
            number = summary.get("number")
            num_w = max(num_w, len(str(number)) if number is not None else 0)
            id_w = max(id_w, len(fleet_tui_model.task_display_name(summary)))
            status = str(summary.get("status") or "?")
            state_w = max(
                state_w,
                len(
                    fleet_tui_model.state_word(
                        status, summary.get("id"), getattr(self, "_applied_ids", None)
                    )
                ),
            )
            if status == "reviewing":
                actor = summary.get("reviewer_runner") or "-"
            else:
                actor = summary.get("worker_runner") or "-"
            route_w = max(route_w, len(str(actor)))
        num_w = min(num_w, 3)
        state_w = min(state_w, 10)
        route_w = min(max(route_w, 1), 16)
        # dot + space + num + space + id + space + state + space + actor + space + age
        fixed = 1 + 1 + num_w + 1 + state_w + 1 + route_w + 1 + 8
        id_w = min(id_w, 28, max(6, width - fixed))
        return num_w, id_w, state_w, route_w

    async def _sync_task_rows(self, summaries, finished=None) -> None:
        try:
            container = self.query_one("#task-list")
        except Exception:
            return
        summaries = list(summaries or [])
        if summaries:
            wanted = summaries
            finished = []
        else:
            # Empty visible list: show the last finished tasks (already taken
            # from the full list, ignoring the project filter) newest first.
            finished = list(finished or [])
            wanted = []
            for index, summary in enumerate(finished):
                summary = dict(summary or {})
                summary["number"] = index + 1
                wanted.append(summary)
        rows = {}
        for row in list(container.query(TaskChip)):
            rows[row.task_id] = row
        wanted_set = set(str((s or {}).get("id")) for s in wanted)
        doomed = [rows[tid] for tid in rows if tid not in wanted_set]
        if doomed:
            # Only unmount rows whose task is no longer visible, and never
            # the focused one while it still has focus.
            self._move_focus_before_remove(
                doomed,
                [rows[tid] for tid in rows if tid in wanted_set],
            )
        for row in doomed:
            await _remove_widget(row)
            rows.pop(row.task_id, None)
        # The "last finished" heading while the visible list is empty.
        try:
            heading = container.query_one("#last-finished", Static)
        except Exception:
            heading = None
        if finished:
            text = Text("last finished", style="#64748b")
            if heading is None:
                heading = NoSelectStatic(text, id="last-finished")
                anchor = None
                for child in container.children:
                    anchor = child
                    break
                result = container.mount(heading, before=anchor)
                if result is not None:
                    await result
            else:
                heading.update(text)
        elif heading is not None:
            await _remove_widget(heading)
        width = self.task_row_width()
        num_w, id_w, state_w, route_w = self._column_widths(wanted, width)
        for index, summary in enumerate(wanted):
            tid = str((summary or {}).get("id"))
            row = rows.get(tid)
            if row is not None:
                # Stable row: refresh its content in place.
                row.update_summary(summary, width, num_w, id_w, state_w, route_w)
                continue
            row = TaskChip(
                summary,
                width=width,
                ascii_only=self.ascii_only,
                id=self._row_widget_id(tid),
            )
            row.update_summary(summary, width, num_w, id_w, state_w, route_w)
            anchor = None
            for later in wanted[index + 1:]:
                later_id = str((later or {}).get("id"))
                if later_id in rows:
                    anchor = rows[later_id]
                    break
            if anchor is not None:
                result = container.mount(row, before=anchor)
            else:
                result = container.mount(row)
            if result is not None:
                await result
            rows[tid] = row
        # Rows that stayed mounted may stand in another view's order.
        shown = list(container.query(TaskChip))
        for index, summary in enumerate(wanted):
            row = rows[str((summary or {}).get("id"))]
            if index < len(shown) and shown[index] is not row and row in shown:
                container.move_child(row, before=shown[index])
                shown.remove(row)
                shown.insert(index, row)

    def _highlight_selection(self) -> None:
        sel = self.selected or {}
        sel_task = sel.get("task_id") if sel.get("kind") == "task" else None
        for row in self.query(TaskChip):
            row.set_class(row.task_id == sel_task, "selected")
        canvas = self._canvas()
        if canvas is not None:
            canvas.set_selection(self.selected)

    # ------------------------------------------------------------------
    # Top line / footer (updated in place)
    # ------------------------------------------------------------------

    def _queue_label(self):
        """A short label for the shared queue (its host, else ``queue``)."""
        url = getattr(self.settings, "url", None) if self.settings is not None else None
        if url:
            try:
                host = urlparse(str(url)).hostname
                if host:
                    return str(host)
            except Exception:
                pass
        return "queue"

    def _summary_text(self):
        """One short top-line summary, no counts block."""
        machines = self._all_machines or []
        online = sum(1 for m in machines if (m or {}).get("online"))
        writing = sum(
            1 for s in self._all_summaries.values() if (s or {}).get("status") == "running"
        )
        reviewing = sum(
            1 for s in self._all_summaries.values() if (s or {}).get("status") == "reviewing"
        )
        escalated = sum(
            1
            for s in self._all_summaries.values()
            if (s or {}).get("status") == "escalated"
        )
        sep = "|" if self.ascii_only else "·"
        text = "%s shared %s %d online %s %d writing %s %d reviewing" % (
            self._queue_label(), sep, online, sep, writing, sep, reviewing,
        )
        if self._cockpit_updating:
            text += " %s updating" % sep
        elif self._cockpit_disconnected:
            # The outage is said in the top line too: the counts beside it are
            # the last good ones, and the human has to know that. It comes
            # before the escalation count, so a narrow line drops the latter
            # first and never hides the outage.
            text += "%s disconnected" % sep
        if escalated:
            text += "%s %d escalated" % (sep, escalated)
        pending_del = self._pending_deletions()
        if pending_del:
            parts = []
            for entry in pending_del[:2]:
                proj = str(entry.get("project") or "?")
                waiting = sorted(
                    m for m, info in (entry.get("machines") or {}).items()
                    if isinstance(info, dict) and info.get("status") in ("pending", "error")
                )
                parts.append("%s (%s)" % (proj, ",".join(waiting)) if waiting else proj)
            text += " %s pending delete: %s" % (sep, ", ".join(parts))
        return _clean(text)

    def _updated_age_text(self):
        """The top-line age label: ``updated 12s ago`` / ``updated -`` / stale.

        ``updated -`` before the first successful load; after a failed
        refresh the old timestamp is kept and marked ``stale``.
        """
        ts = self._updated_ts
        if ts is None:
            return "updated -"
        try:
            age = float(self._now()) - float(ts)
        except (TypeError, ValueError):
            age = 0.0
        if age < 0.0:
            age = 0.0
        text = "updated %s" % _fmt_updated_age(age)
        if self._updated_stale:
            text += " (stale)"
        return text

    def _render_summary(self) -> None:
        try:
            summary = self.query_one("#summary", Static)
        except Exception:
            return
        text = self._summary_text()
        try:
            width = int(self.screen.size.width) - 8
        except Exception:
            width = 0
        sep = "|" if self.ascii_only else "·"
        # One line only: never let the summary wrap or push the top bar.  The
        # age always stays visible -- at narrow widths it is shortened to its
        # short form ("12s ago") rather than dropped.
        age = self._updated_age_text()
        short_age = age[len("updated "):] if age.startswith("updated ") else age
        line = None
        for candidate in (age, short_age):
            line = "%s %s %s" % (text, sep, candidate)
            if width <= 0 or len(line) <= width:
                break
        else:
            budget = width - 1 - len(sep) - len(short_age)
            line = "%s %s %s" % (
                _truncate(text, max(0, budget), self.ascii_only),
                sep,
                short_age,
            )
        final = _truncate(line, width, self.ascii_only)
        # Memoized: an identical rendered line (the "updated Xs ago" string
        # only changes about once a second) is not pushed again.
        if final == self._summary_rendered:
            return
        self._summary_rendered = final
        summary.update(Text(final))

    def _render_footer(self) -> None:
        try:
            footer = self.query_one("#footer", Static)
        except Exception:
            return
        try:
            width = int(self.screen.size.width) - 2
        except Exception:
            width = 0
        footer.update(Text(self._footer_keys(width)))

    def _footer_keys(self, width) -> str:
        """The one-line key help, fitted to ``width`` cells.

        The keys keep their reading order; when the line is wider than the
        footer, whole segments are dropped from the least useful end (a
        clipped key name is worse than a missing one).  The panel toggle, the
        filter and the quit key are the ones that survive an 80-column
        terminal, so ``m`` is never invisible just because the window is small.
        """
        segments = [
            ("?: help", 0),
            ("v: chat", 6),
            ("s: settings", 3),
            ("+: new project", 7),
            ("m: metrics", 7),
            ("f: filter [%s]" % self._state_filter, 4),
            ("c/r/e: task", 5),
            ("l: log", 3),
            ("P/U: machine", 8),
            ("p: project", 2),
            ("a: apply", 1),
            ("D: delete", 1),
            # The map is also on ``g`` and in the help panel; like ``a`` it is
            # the first segment a narrow footer drops, so the task keys, the
            # filter and the quit key keep their room.
            ("g: map", 1),
        ]
        if self.cockpit() is not None:
            # The notes live on the cockpit: without one the key opens nothing,
            # so it is only offered when there is one.  Like ``a``/``g`` it is
            # one of the first segments a narrow footer drops.
            segments.insert(2, ("n: notes", 2))
        tail = "q: quit"
        kept = list(segments)
        while True:
            line = " ".join([text for text, _rank in kept] + [tail])
            if width <= 0 or len(line) <= width:
                return _truncate(line, width, self.ascii_only)
            droppable = [
                index for index, (_text, rank) in enumerate(kept) if rank
            ]
            if not droppable:
                return _truncate(line, width, self.ascii_only)
            lowest = min(droppable, key=lambda index: kept[index][1])
            kept = [item for index, item in enumerate(kept) if index != lowest]

    # ------------------------------------------------------------------
    # Compact metrics panel (hidden by default; ``m`` toggles it)
    # ------------------------------------------------------------------

    def metrics_text(self) -> str:
        """Plain text currently rendered in the compact metrics panel."""
        try:
            renderable = self.query_one("#metrics", Static).render()
        except Exception:
            renderable = None
        plain = getattr(renderable, "plain", None)
        if isinstance(plain, str):
            return plain
        return self._metrics_plain

    def _metrics_lines(self):
        """The panel lines: the token totals first, then one per machine.

        The totals go first so a screen with more runners than the panel's
        height can hold still shows them; the bars are the rows that clip.
        """
        machines = list(self._drawn_machines or self._all_machines)
        lines = [self._token_totals_line()]
        lines.extend(
            _machine_metrics_line(machine, self.ascii_only) for machine in machines
        )
        return lines

    def _token_totals_line(self):
        """``tok  cockpit 28.4k · tasks 14.2k`` (``-`` when unknown)."""
        task_tokens = None
        for summary in (self._all_summaries or {}).values():
            value = _token_count((summary or {}).get("tokens"))
            if value is not None:
                task_tokens = (task_tokens or 0) + value
        sep = " | " if self.ascii_only else " · "
        return _clean(
            "tok  cockpit %s%stasks %s"
            % (
                _fmt_tokens(self._cockpit_tokens),
                sep,
                _fmt_tokens(task_tokens),
            )
        )

    def _render_metrics(self) -> None:
        """Paint the compact metrics panel (empty while it is hidden)."""
        try:
            panel = self.query_one("#metrics", Static)
        except Exception:
            return
        text = "\n".join(self._metrics_lines()) if self._show_metrics else ""
        renderable = Text(_clean(text))
        self._metrics_plain = text
        try:
            panel.update(renderable)
        except Exception:
            pass

    def _apply_metrics_visibility(self) -> None:
        """Show/hide the panel and the box bars, then repaint both."""
        try:
            panel = self.query_one("#metrics", Static)
        except Exception:
            panel = None
        if panel is not None:
            try:
                panel.set_class(not self._show_metrics, "hidden")
            except Exception:
                pass
        canvas = self._canvas()
        if canvas is not None:
            canvas.set_show_metrics(self._show_metrics)
        self._render_metrics()
        if self._show_metrics:
            self._start_cockpit_tokens()

    def _start_cockpit_tokens(self) -> None:
        """Fetch the cockpit's token total in the background (best effort).

        A missing cockpit (no url, no client) simply leaves the total unknown;
        the panel then shows ``-`` instead of a number.
        """
        if self._metrics_task is not None and not self._metrics_task.done():
            return
        client = self.cockpit()
        if client is None or not callable(getattr(client, "list_conversations", None)):
            return
        self._metrics_task = _spawn(self, self._fetch_cockpit_tokens(client))

    async def _fetch_cockpit_tokens(self, client) -> None:
        """Sum every conversation's ``total_tokens``; never raises."""
        try:
            conversations = await asyncio.to_thread(client.list_conversations)
        except Exception:
            return
        total = 0
        seen = False
        for conversation in conversations or []:
            try:
                value = _token_count((conversation or {}).get("total_tokens"))
            except Exception:
                continue
            if value is None:
                continue
            total += value
            seen = True
        # An answer without any token field leaves the total unknown rather
        # than claiming a zero spend.
        self._cockpit_tokens = total if seen else None
        self._render_metrics()

    # ------------------------------------------------------------------
    # Selection + detail panel
    # ------------------------------------------------------------------

    async def set_project(self, name) -> None:
        self._active_project = str(name or "all")
        # A project change aborts any pending task action.
        self._abort_pending_action()
        # Local only: re-derive from the raw data already in memory.
        await self._refresh_local()

    async def select_task(self, task_id, widget_id=None) -> None:
        selection = {"kind": "task", "task_id": task_id, "widget_id": widget_id}
        if selection != self.selected:
            self._disarm_apply()
            # A selection change aborts any pending task action.
            self._abort_pending_action()
        self.selected = selection
        self._highlight_selection()
        await self._render_detail()

    async def select_agent(
        self, runner, provider, widget_id=None, agent_id=None
    ) -> None:
        selection = {
            "kind": "agent",
            "runner": runner,
            "provider": provider,
            # The exact row: on a pooled runner ``provider`` alone is shared
            # by several rows, the slot id is not.
            "agent_id": agent_id,
            "widget_id": widget_id,
        }
        if selection != self.selected:
            self._disarm_apply()
            self._abort_pending_action()
        self.selected = selection
        self._highlight_selection()
        await self._render_detail()

    async def select_runner(self, runner, widget_id=None) -> None:
        selection = {"kind": "runner", "runner": runner, "widget_id": widget_id}
        if selection != self.selected:
            self._disarm_apply()
            self._abort_pending_action()
        self.selected = selection
        self._highlight_selection()
        await self._render_detail()

    async def _render_detail(self) -> None:
        # One label/value pair per line, every line clipped to the panel width
        # so nothing ever wraps mid-value (the Text is also set to no-wrap).
        # The lines (which read the live log tail from disk) are computed in a
        # worker thread so the UI thread never blocks on file I/O.
        width = self.detail_panel_width()
        try:
            lines = await asyncio.to_thread(self._detail_lines)
        except Exception:
            lines = []
        lines = [
            _truncate(_clean(line), width, self.ascii_only)
            for line in (lines or [])
        ]
        text = "\n".join(lines)
        self._detail_plain = text
        try:
            content = self.query_one("#detail-content", Static)
        except Exception:
            content = None
        if content is not None:
            renderable = Text(text)
            try:
                renderable.no_wrap = True
            except Exception:
                pass
            content.update(renderable)
        self._render_task_info()

    def _selected_task_summary(self):
        """The summary of the selected task, or ``None`` when none is selected."""
        selected = self.selected or {}
        if selected.get("kind") != "task":
            return None
        task_id = selected.get("task_id")
        if task_id is None:
            return None
        return (self._all_summaries or {}).get(task_id)

    def _render_task_info(self) -> None:
        """Paint the full-width strip: the selected task's four-field line."""
        summary = self._selected_task_summary()
        if summary:
            text = self._task_info_line(summary)
        else:
            text = "no task selected"
        text = _truncate(_clean(text), self.task_info_width(), self.ascii_only)
        self._task_info_plain = text
        try:
            strip = self.query_one("#task-info", Static)
        except Exception:
            return
        renderable = Text(text)
        try:
            renderable.no_wrap = True
        except Exception:
            pass
        try:
            strip.update(renderable)
        except Exception:
            pass

    def _detail_lines(self):
        selected = self.selected
        if not selected:
            # DETAILS shows only fields: with no selection there are none.
            lines = ["no selection"]
        elif selected.get("kind") == "runner":
            lines = self._runner_lines(selected.get("runner"))
        elif selected.get("kind") == "agent":
            lines = self._agent_lines(
                selected.get("runner"),
                selected.get("provider"),
                selected.get("agent_id"),
            )
        else:
            lines = self._task_lines(selected.get("task_id"))
        # Every line can carry submitter-controlled text (task spec,
        # verdict_reason, last_feedback, live log lines, task ids, runner
        # names): strip terminal control characters before rendering.
        return [_clean(line) for line in lines]

    def _machine_state_line(self, machine, slot=None):
        """The human ``state`` line: ``state    online · healthy · writing``.

        The label column is 9 (not ``_kv``'s 11) so the longest word line
        (``online · healthy · reviewing``) still fits the 40-column panel.
        """
        words = fleet_tui_model.machine_state_words(machine, slot=slot)
        sep = "|" if self.ascii_only else "·"
        return "%-9s%s" % ("state", (" %s " % sep).join(words))

    def _runner_lines(self, runner):
        machine = None
        for candidate in self._all_machines:
            if (candidate or {}).get("runner") == runner:
                machine = candidate
                break
        machine = machine or {}
        raw = None
        for candidate in self._runners_raw:
            if (candidate or {}).get("runner") == runner:
                raw = candidate
                break
        raw = raw or {}
        roles = set()
        for slot in machine.get("slots") or []:
            role = (slot or {}).get("role")
            if role and role != "idle":
                roles.add(str(role))
        for role in raw.get("roles") or []:
            if role:
                roles.add(str(role))
        projects = sorted((raw.get("projects") or {}).keys())
        lines = [
            # The readable name, never the kernel's own host name.
            _kv("runner", fleet_tui_model.readable_machine(runner) or "-"),
            _kv("arch", machine.get("arch") or "?"),
            self._machine_state_line(machine),
            # the precise numbers behind the glance bars
            _kv("load", _load_value(machine, raw)),
            _kv("mem", _mem_value(machine, raw)),
        ]
        lines.extend(
            [
                _kv("roles", ", ".join(sorted(roles)) or "-"),
                _kv("projects", ", ".join(projects) or "-"),
            ]
        )
        active = []
        for slot in machine.get("slots") or []:
            slot = slot or {}
            if slot.get("task_id"):
                # One compact line per running agent, then the task it came
                # from: the same seven fields the chat's agents panel shows.
                lines.append(_kv("running", self._slot_agent_line(slot, runner)))
                lines.append(_kv("task", slot.get("task_id")))
                if slot.get("task_id") not in active:
                    active.append(slot.get("task_id"))
        for task_id in active:
            lines.append("")
            lines.extend(self._task_lines(task_id))
        return lines

    def _slot_agent_line(self, slot, runner, provider=None):
        """One running agent as its one compact line (the unified view).

        ``● mistral-large-4-0 worker @worker1 panel-wrap writing 12s``: the
        status symbol, the real model name, the job, the readable machine, the
        short task name the boss set and what the agent is doing and for how
        long.  An idle slot says only what it knows -- never an invented model
        or a made-up duration.
        """
        slot = slot or {}
        provider = str(provider or slot.get("provider") or "")
        role = _clean(str(slot.get("role") or ""))
        live = bool(slot.get("task_id"))
        status = str(slot.get("status") or "")
        if status not in fleet_tui_model.AGENT_STATUS_DOTS:
            # ``launching``, ``idle`` and any other word a live row can carry
            # read as the one symbol the panel knows: running while it works,
            # the hollow queued dot when there is nothing to work on.
            status = "running" if live else "queued"
        agent = {
            "status": status,
            "model": slot.get("model") or "",
            "role": role,
            "machine": runner,
            "short_name": slot.get("short_name") or "",
            "activity": ("reviewing" if role == "review"
                         else ("writing" if role == "worker" else "")),
            "elapsed": slot.get("elapsed_s"),
        }
        line = fleet_tui_model.agent_line(agent, self.ascii_only, now=self._now())
        label = _clean(str(slot.get("attempt_label") or ""))
        if label:
            # A pooled runner has several live attempts of one provider: the
            # attempt suffix is what tells two rows apart.
            line = "%s %s:%s" % (line, provider, label) if provider else (
                "%s %s" % (line, label))
        return line

    def _agent_lines(self, runner, provider, agent_id=None):
        machine = None
        slot = None
        # The rows the canvas drew come first: a pooled runner labels its rows
        # inside the visible slice, so the row that was clicked is the one
        # whose slot id the click named (the full picture may label it
        # differently, or not at all).
        for source in (self._drawn_machines, self._all_machines):
            found = None
            for candidate in source:
                if candidate.get("runner") != runner:
                    continue
                machine = machine or candidate
                for candidate_slot in candidate.get("slots") or []:
                    if agent_id and candidate_slot.get("agent_id") == agent_id:
                        found = candidate_slot
                        break
                    if not agent_id and candidate_slot.get("provider") == provider:
                        found = candidate_slot
                if found is not None:
                    break
            if found is not None:
                slot = found
                break
        info = fleet_tui_model.provider_info(provider, ascii_only=self.ascii_only)
        machine = machine or {}
        slot = slot or {}
        label = slot.get("attempt_label")
        agent_text = "%s:%s" % (fleet_tui_model.readable_machine(runner) or "?",
                                provider)
        if label:
            agent_text = "%s:%s" % (agent_text, label)
        # The one line that says who is working, on what, and for how long --
        # the same order the chat's agents panel uses.
        lines = [
            self._slot_agent_line(slot, runner, provider=provider),
            _kv("agent", agent_text),
            _kv("model", "%s (%s)" % (info["label"], info["brand"])),
            _kv("arch", machine.get("arch") or "?"),
            self._machine_state_line(machine, slot),
            _kv("role", slot.get("role") or "idle"),
            _kv("status", slot.get("status") or "-"),
            _kv("task", slot.get("task_id") or "-"),
            _kv("attempt", slot.get("attempt_id") or "-"),
            _kv("elapsed", _fmt_duration(slot.get("elapsed_s"))),
        ]
        task_id = slot.get("task_id")
        if task_id:
            lines.append("")
            lines.extend(
                self._task_lines(task_id, attempt_id=slot.get("attempt_id"))
            )
        return lines

    def _projects_file_entries(self):
        """The runner's projects file entries (``{name, path}``), cached.

        Resolving a task's work folder needs the real checkout path, which
        the queue does not carry (it only registers a project name and url):
        the runner's own projects file is the only local source.  Reading it
        happens in the detail worker thread; the cache is keyed by the file's
        mtime, so an edited projects file is picked up on the next detail
        paint instead of being frozen for the whole session.
        """
        try:
            mtime = os.stat(self._projects_file_path()).st_mtime
        except (OSError, TypeError, ValueError):
            mtime = None
        cache = self._projects_file_cache
        if cache is None or cache[0] != mtime:
            cache = (mtime, tuple(self._read_projects_file()))
            self._projects_file_cache = cache
        return cache[1]

    def _work_folder(self, summary):
        """The task's work folder, else ``-``.

        Sources, in order: the task's own ``workdir`` / ``repo`` (an explicit
        path is used as-is -- a worktree or an unregistered repo still shows),
        then the project's ``path`` in the runner's projects file, then the
        queue's registered project entry (only when its url is a filesystem
        path -- an https remote is not a work folder and is never shown).  A
        path under the home directory is shortened with ``~``; anything
        unknown reads ``-``.
        """
        summary = summary or {}
        # The task's own fields win: a task can name a worktree, or a repo the
        # project map does not know at all.  A bare repo *name* (not a path)
        # is used as a lookup key against the project sources below.
        names = []
        for key in ("workdir", "repo"):
            value = summary.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            value = value.strip()
            if value.startswith("/") or value.startswith("~"):
                return _short_home(os.path.expanduser(value))
            names.append(value)
        project = str(summary.get("project") or "")
        if project:
            names.append(project)
        if not names:
            return "-"
        for entry in list(self._projects_file_entries()) + list(self._projects_raw or []):
            if isinstance(entry, dict):
                name = str(entry.get("name") or "")
                path = entry.get("path") or entry.get("url")
            else:
                name, path = str(entry or ""), None
            if name not in names or not isinstance(path, str) or not path:
                continue
            if path.startswith("/") or path.startswith("~"):
                return _short_home(os.path.expanduser(path))
        return "-"

    def _task_info_line(self, summary):
        """The full-width info-strip line for one task summary.

        ``writer vivobook/vibe/mistral-large · review oracle/claude/claude-3 ·
        14.2k tok · ~/Documents/projects/fleet-run`` -- the strip spans the
        window, so the machine names, the models, the token count and the work
        folder stay readable instead of being crushed into a 38-column panel.
        Every field stays on the single line; one the queue never recorded
        reads ``-`` (legacy tasks carry no model and no token count).
        """
        return _task_info_line(
            summary,
            self._work_folder(summary),
            self.task_info_width(),
            self.ascii_only,
        )

    def _task_lines(self, task_id, attempt_id=None):
        summary = self._all_summaries.get(task_id)
        if summary is None:
            raw = None
            for task in self._tasks_raw:
                if (task or {}).get("id") == task_id:
                    raw = task
                    break
            if raw is None:
                return ["task %s: not found" % (task_id,)]
            state = fleet_tui_model.build_graph_state(
                [raw],
                self._runners_raw,
                self._projects_raw,
                project="all",
                state_filter="all",
                now=self._now(),
                applied_ids=self._applied_ids,
            )
            summaries = state.get("tasks") or []
            summary = summaries[0] if summaries else {}
        status = str(summary.get("status") or "?")
        applied_ids = getattr(self, "_applied_ids", None)
        applied = bool(summary.get("applied")) or (
            summary.get("id") is not None
            and applied_ids is not None
            and str(summary.get("id")) in applied_ids
        )
        state_word = fleet_tui_model.state_word(status, summary.get("id"), applied_ids)
        # The machine a task ran on reads as its readable name here too.
        writer_desc = "%s (%s)" % (
            fleet_tui_model.readable_machine(summary.get("worker_runner")) or "-",
            summary.get("worker_provider") or "-",
        )
        reviewer_desc = "%s (%s)" % (
            fleet_tui_model.readable_machine(summary.get("reviewer_runner")) or "-",
            summary.get("reviewer_provider") or "-",
        )
        age = _fmt_ago(summary.get("age_s"))
        width = self.detail_panel_width()
        # The first line carries the task's 1-based number in the visible
        # list (``#N <id>``) -- the same number the arrow badge shows, so
        # the two always match.  The state word appears here only.
        numbers = getattr(self, "_number_by_task", None) or {}
        number = numbers.get(task_id)
        head = str(summary.get("id") or task_id)
        if number is not None:
            head = "#%s %s" % (number, head)
        # One label/value pair per line; the id line is truncated with an
        # ellipsis (by _render_detail) when it is too long.
        if applied and status == "cancelled":
            # The patch was applied (ledger) and only then cancelled in the
            # queue: both facts stay visible.
            state_value = "done %s (applied, cancelled in the queue)" % age
        else:
            state_value = state_word
        lines = [
            head,
            # The four-field info line lives on its own full-width strip
            # (#task-info), never crushed inside this narrow panel.
            _kv("project", summary.get("project") or "-"),
            _kv("writer", writer_desc),
            _kv("reviewer", reviewer_desc),
            _kv("state", state_value),
            _kv("revs", summary.get("revisions") or 0),
            _kv("age", age),
        ]
        short_name = fleet_tui_model.agent_short_name(summary)
        if short_name:
            # The short human-readable name the boss queued the task under:
            # the same name the running-agent line and the info strip carry.
            lines.insert(1, _kv("name", short_name))
        running = _live_attempt_s(summary)
        if running is not None:
            # Only while an attempt is live: its running duration.
            lines.append(_kv("running", _fmt_running(running)))
        # The task spec is one field on one line: the panel never grows prose.
        lines.append(_kv("spec", summary.get("task") or ""))
        lines.append(_kv("paths", summary.get("paths") or ""))
        lines.append(_kv("acceptance", summary.get("acceptance") or ""))
        if summary.get("mode") == "report":
            lines.append(_kv("mode", "report"))
        if summary.get("require_machine"):
            lines.append(_kv("machine", summary.get("require_machine")))
        if summary.get("waiting_reason"):
            lines.append(_kv("waiting", summary.get("waiting_reason")))
        verdict = summary.get("verdict")
        lines.append(_kv("verdict", verdict or "-"))
        reason = summary.get("verdict_reason")
        if reason:
            # On its own line so a long reason stays contiguous (it is still
            # clipped to the panel width by _render_detail).
            lines.append(str(reason))
        lines.append(_kv("feedback", summary.get("last_feedback") or "-"))
        if self._apply_result and self._apply_result[0] == task_id:
            _, rc, output = self._apply_result
            output_text = str(output or "").strip()
            last_line = output_text.splitlines()[-1] if output_text else ""
            lines.append(_kv("apply", "rc=%s %s" % (rc, last_line)))
        if attempt_id is None:
            attempts = summary.get("attempts") or []
            if attempts:
                latest = max(
                    attempts,
                    key=lambda attempt: float((attempt or {}).get("started") or 0.0),
                )
                attempt_id = latest.get("id")
        lines.append(_kv("attempt", attempt_id or "-"))
        log_lines = self._log_lines(task_id, attempt_id)
        if log_lines:
            lines.extend(log_lines[-40:])
        else:
            lines.append(_kv("log", "-"))
        return lines

    def _log_lines(self, task_id, attempt_id):
        if self.log_reader is not None:
            try:
                lines = self.log_reader(task_id, attempt_id)
                return [str(line) for line in (lines or [])]
            except Exception:
                pass
        try:
            return [
                str(line)
                for line in fleet_tui_model.read_live_log_tail(task_id, attempt_id)
            ]
        except Exception:
            return []

    # ------------------------------------------------------------------
    # Keyboard actions
    # ------------------------------------------------------------------

    def action_quit(self) -> None:
        # Nothing retries a cockpit nobody is watching any more.
        self._disarm_reconnect()
        self.exit(0)

    async def action_cycle_project(self) -> None:
        # A project change aborts any pending task action.
        self._abort_pending_action()
        projects = list((self.graph_state or {}).get("projects") or ["all"])
        if not projects:
            projects = ["all"]
        if self._active_project not in projects:
            projects.insert(0, self._active_project)
        index = projects.index(self._active_project)
        self._active_project = projects[(index + 1) % len(projects)]
        # Local only: no client call, the rows swap immediately.
        await self._refresh_local()

    async def action_cycle_filter(self) -> None:
        # Deterministic cycle running -> recent -> all -> running: the state
        # change happens synchronously, before any await, so rapid presses can
        # never be dropped or reordered. ``active`` (the old name of the first
        # tab) maps cleanly onto ``running``.
        cycle = FILTER_CYCLE
        # A filter change aborts any pending task action.
        self._abort_pending_action()
        current = fleet_tui_model.normalize_state_filter(self._state_filter)
        try:
            index = cycle.index(current)
        except ValueError:
            index = -1
        self._state_filter = cycle[(index + 1) % len(cycle)]
        # Local only: re-derive the visible rows from the raw data already in
        # memory (no client call) and repaint immediately.  The footer names
        # the filter, so it is painted by _apply_view *after* the rows: the
        # header never claims a filter the rows do not show yet.
        await self._refresh_local()

    def action_toggle_metrics(self) -> None:
        """``m``: show/hide the compact metrics panel (cpu/mem/disk + tokens)."""
        self._show_metrics = not self._show_metrics
        self._apply_metrics_visibility()
        self._render_footer()

    def action_show_logs(self) -> None:
        """Jump the details panel to the log tail of the selected task."""
        try:
            scroll = self.query_one("#detail-scroll", VerticalScroll)
            scroll.scroll_end(animate=False)
        except Exception:
            pass
        self._set_status("logs: showing the tail of the selected task")

    # ------------------------------------------------------------------
    # Task actions (c/r/e/l): the prepare/confirm two-press handshake
    # ------------------------------------------------------------------
    # Every network call below runs through _spawn + asyncio.to_thread, so
    # no message handler ever awaits network I/O. The first press only
    # prepares (the server executes nothing on a prepare); the second press
    # of the same key on the same task confirms. Any other key, a selection
    # or filter change, Esc, or 30 s idle aborts the pending action.

    def _is_main_screen(self) -> bool:
        main = getattr(self, "_main_screen", None)
        try:
            return main is None or self.screen is main
        except Exception:
            return True

    def _selected_task_id(self):
        """The task id of the current selection (a task row, or the task a
        selected runner/agent slot is working on)."""
        selected = self.selected or {}
        if selected.get("kind") == "task":
            return selected.get("task_id")
        runner = selected.get("runner")
        provider = selected.get("provider")
        if runner:
            for machine in self._all_machines:
                if machine.get("runner") == runner:
                    for slot in machine.get("slots") or []:
                        if provider is None or slot.get("provider") == provider:
                            if slot.get("task_id"):
                                return slot.get("task_id")
        return None

    def _pending_fresh(self) -> bool:
        """True while the armed pending action is inside its 30 s window."""
        pending = self._pending_action
        if pending is None:
            return False
        try:
            return self._now() - float(pending.get("armed_at") or 0.0) <= 30.0
        except (TypeError, ValueError):
            return False

    def _arm_pending_action(self, key, action, result, kind="task", task_id=None,
                            runner=None) -> None:
        """Arm the two-press pending from a prepare answer and show the
        server's summary in one status line."""
        pending_id = (result or {}).get("pending") if isinstance(result, dict) else None
        summary = str((result or {}).get("summary") or "") if isinstance(result, dict) else ""
        if not isinstance(pending_id, str) or not pending_id:
            self._set_status("cockpit: malformed prepare answer")
            return
        pending = {
            "kind": kind,
            "key": key,
            "action": action,
            "pending": pending_id,
            "summary": summary,
            "armed_at": self._now(),
        }
        if kind == "machine":
            pending["runner"] = runner
        else:
            pending["task_id"] = task_id
        self._pending_action = pending
        self._set_status("%s again to %s  (Esc cancels)" % (key, summary or action))

    def _abort_pending_action(self, drop_status=False) -> None:
        """Abort the armed pending action: clear it locally at once, then
        call abort best-effort off the event loop (errors ignored)."""
        pending = self._pending_action
        if pending is None:
            return
        self._pending_action = None
        if drop_status:
            self._set_status("")
        else:
            try:
                self._set_status("pending %s aborted" % (pending.get("action") or "?"))
            except Exception:
                pass
        if pending.get("kind") == "machine":
            target = pending.get("runner")
        else:
            target = pending.get("task_id")
        pending_id = pending.get("pending")
        if target and pending_id:
            _spawn(self, self._abort_pending_call(pending, target, pending_id))

    async def _abort_pending_call(self, pending, target, pending_id) -> None:
        client = self.cockpit()
        if client is None:
            return
        try:
            if pending.get("kind") == "machine":
                await asyncio.to_thread(client.abort_machine_action, target, pending_id)
            else:
                await asyncio.to_thread(client.abort_action, target, pending_id)
        except Exception:
            pass  # best-effort: abort errors are ignored

    async def _prepare_task_action(self, key, task_id, action, note) -> bool:
        """Spawned task: prepare only (the server executes nothing here) and
        arm the pending. Returns True when armed."""
        client = self.cockpit()
        if client is None:
            self._set_status(COCKPIT_NOT_CONFIGURED)
            return False
        try:
            result = await asyncio.to_thread(client.prepare_action, task_id, action, note)
        except CockpitError as exc:
            self._set_status("cockpit: %s" % _cockpit_error_message(exc))
            return False
        except Exception as exc:
            self._set_status("cockpit: %s" % _clean(str(exc)))
            return False
        self._arm_pending_action(key, action, result, kind="task", task_id=task_id)
        return self._pending_action is not None

    async def _confirm_task_action(self, task_id, pending) -> None:
        """Spawned task: the second press — the only request that executes."""
        client = self.cockpit()
        if client is None:
            self._set_status(COCKPIT_NOT_CONFIGURED)
            return
        try:
            result = await asyncio.to_thread(
                client.confirm_action, task_id, pending["pending"]
            )
        except CockpitError as exc:
            self._set_status("cockpit: %s" % _cockpit_error_message(exc))
            return
        except Exception as exc:
            self._set_status("cockpit: %s" % _clean(str(exc)))
            return
        result = result if isinstance(result, dict) else {}
        action = str(result.get("action") or pending.get("action") or "")
        detail = ""
        inner = result.get("result")
        if isinstance(inner, dict) and inner.get("submitted"):
            detail = " (new task %s)" % inner["submitted"]
        self._set_status("%s %s -> ok%s" % (action, task_id, detail))
        # Refresh so the task list shows the new state.
        self._on_refresh_timer()

    def _confirm_pending(self, task_id) -> None:
        """Second press of the armed key on the same task: confirm."""
        pending = self._pending_action
        if pending is None:
            return
        # Single use: clear locally first, then fire the confirm.
        self._pending_action = None
        self._set_status("%s %s ..." % (pending.get("action") or "?", task_id))
        _spawn(self, self._confirm_task_action(task_id, pending))

    def _simple_task_action(self, key, action) -> None:
        """``c``/``r``: first press prepares, second press on the same task
        confirms."""
        if not self._is_main_screen():
            return
        task_id = self._selected_task_id()
        if not task_id:
            self._abort_pending_action(drop_status=True)
            self._set_status("%s: no task selected" % key)
            return
        pending = self._pending_action
        if (pending is not None and pending.get("kind") != "machine"
                and pending.get("key") == key
                and pending.get("task_id") == task_id and self._pending_fresh()):
            self._confirm_pending(task_id)
            return
        if pending is not None:
            self._abort_pending_action()
        _spawn(self, self._prepare_task_action(key, task_id, action, None))

    def action_task_cancel(self) -> None:
        """``c``: cancel the selected task — press twice to confirm."""
        self._simple_task_action("c", "cancel")

    def action_task_requeue(self) -> None:
        """``r``: requeue the selected task — press twice to confirm."""
        self._simple_task_action("r", "requeue")

    def action_task_note_requeue(self) -> None:
        """``e``: note + requeue — opens the one-line note input; Enter
        prepares, a second ``e`` confirms."""
        if not self._is_main_screen():
            return
        task_id = self._selected_task_id()
        if not task_id:
            self._abort_pending_action(drop_status=True)
            self._set_status("e: no task selected")
            return
        pending = self._pending_action
        if (pending is not None and pending.get("kind") != "machine"
                and pending.get("key") == "e"
                and pending.get("task_id") == task_id and self._pending_fresh()):
            self._confirm_pending(task_id)
            return
        if pending is not None:
            self._abort_pending_action()
        self.push_screen(NoteScreen(task_id))

    def action_task_log(self) -> None:
        """``l``: the full log of the selected task in a LogScreen."""
        if not self._is_main_screen():
            return
        task_id = self._selected_task_id()
        if not task_id:
            self._abort_pending_action(drop_status=True)
            self._set_status("l: no task selected")
            return
        _spawn(self, self._open_task_log(task_id))

    async def _open_task_log(self, task_id) -> None:
        client = self.cockpit()
        if client is None:
            self._set_status(COCKPIT_NOT_CONFIGURED)
            return
        # The tail is a network call: say so on the status line while it is in
        # flight, so pressing ``l`` is never a press that seems to do nothing.
        self._set_status("loading the log of %s..." % _clean(str(task_id)))
        try:
            result = await asyncio.to_thread(client.task_log, task_id)
        except CockpitError as exc:
            self._set_status("cockpit: %s" % _cockpit_error_message(exc))
            return
        except Exception as exc:
            self._set_status("cockpit: %s" % _clean(str(exc)))
            return
        result = result if isinstance(result, dict) else {}
        log_text = str(result.get("log") or "")
        truncated = bool(result.get("truncated"))
        # The log screen is on top now and owns the screen: the dashboard's own
        # status line is behind it, so it must not keep claiming to load.
        self._set_status("")
        self.push_screen(LogScreen(task_id, log_text, truncated))

    # ------------------------------------------------------------------
    # Machine actions (P/U): the same prepare/confirm two-press handshake
    # ------------------------------------------------------------------

    def _selected_runner(self):
        """The runner of the current selection (a machine box, or an agent
        line inside one), or None."""
        selected = self.selected or {}
        if selected.get("kind") in ("runner", "agent"):
            runner = selected.get("runner")
            if runner:
                return str(runner)
        return None

    def _simple_machine_action(self, key, action) -> None:
        """``P``/``U``: first press prepares, second press on the same
        machine confirms — the same two-press flow as ``c``/``r``."""
        if not self._is_main_screen():
            return
        runner = self._selected_runner()
        if not runner:
            self._abort_pending_action(drop_status=True)
            self._set_status("%s: no machine selected" % key)
            return
        pending = self._pending_action
        if (pending is not None and pending.get("kind") == "machine"
                and pending.get("key") == key
                and pending.get("runner") == runner and self._pending_fresh()):
            self._confirm_pending_machine(runner)
            return
        if pending is not None:
            self._abort_pending_action()
        _spawn(self, self._prepare_machine_action(key, runner, action))

    def action_machine_pause(self) -> None:
        """``P``: pause the selected machine — press twice to confirm."""
        self._simple_machine_action("P", "pause")

    def action_machine_resume(self) -> None:
        """``U``: resume the selected machine — press twice to confirm."""
        self._simple_machine_action("U", "resume")

    async def _prepare_machine_action(self, key, runner, action) -> bool:
        """Spawned task: prepare only (the server executes nothing here) and
        arm the pending. Returns True when armed."""
        client = self.cockpit()
        if client is None:
            self._set_status(COCKPIT_NOT_CONFIGURED)
            return False
        try:
            result = await asyncio.to_thread(
                client.prepare_machine_action, runner, action
            )
        except CockpitError as exc:
            self._set_status("cockpit: %s" % _cockpit_error_message(exc))
            return False
        except Exception as exc:
            self._set_status("cockpit: %s" % _clean(str(exc)))
            return False
        self._arm_pending_action(key, action, result, kind="machine", runner=runner)
        return self._pending_action is not None

    def _confirm_pending_machine(self, runner) -> None:
        """Second press of the armed key on the same machine: confirm."""
        pending = self._pending_action
        if pending is None:
            return
        # Single use: clear locally first, then fire the confirm.
        self._pending_action = None
        self._set_status("%s %s ..." % (pending.get("action") or "?", runner))
        _spawn(self, self._confirm_machine_action(runner, pending))

    async def _confirm_machine_action(self, runner, pending) -> None:
        """Spawned task: the second press — the only request that executes.
        A failure is reported in the status line."""
        client = self.cockpit()
        if client is None:
            self._set_status(COCKPIT_NOT_CONFIGURED)
            return
        try:
            result = await asyncio.to_thread(
                client.confirm_machine_action, runner, pending["pending"]
            )
        except CockpitError as exc:
            self._set_status("cockpit: %s" % _cockpit_error_message(exc))
            return
        except Exception as exc:
            self._set_status("cockpit: %s" % _clean(str(exc)))
            return
        result = result if isinstance(result, dict) else {}
        action = str(result.get("action") or pending.get("action") or "")
        paused = bool(result.get("paused"))
        changed = bool(result.get("changed"))
        if changed:
            self._set_status("%s %s -> ok (%s)"
                             % (action, runner, "paused" if paused else "resumed"))
        else:
            # idempotent, honest: nothing actually flipped
            self._set_status("%s %s -> ok (already %s)"
                             % (action, runner, "paused" if paused else "active"))
        # Refresh so the machine box shows the new state.
        self._on_refresh_timer()

    # ------------------------------------------------------------------
    # Help overlay (``?`` / Esc)
    # ------------------------------------------------------------------

    async def action_toggle_help(self) -> None:
        """``?`` opens the help panel, ``?``/Esc closes it again.

        The task list (and its filter state) is untouched by the toggle.
        """
        panels = list(self.screen.query(HelpPanel))
        if panels:
            for panel in panels:
                await _remove_widget(panel)
            return
        try:
            root = self.query_one("#root")
        except Exception:
            return
        panel = HelpPanel(id="help-panel")
        try:
            result = root.mount(panel)
            if result is not None:
                await result
        except Exception:
            return
        try:
            content = self.query_one("#help-content", Static)
            content.update(Text(self._help_text()))
            self.query_one("#help-box").border_title = "HELP"
        except Exception:
            pass

    async def action_close_help(self) -> None:
        """Esc closes the help panel when open (no-op otherwise)."""
        for panel in list(self.screen.query(HelpPanel)):
            await _remove_widget(panel)

    def _help_text(self) -> str:
        """The help panel body: keys, dot/colour legend, image fallback note."""
        dot = lambda status: fleet_tui_model.state_dot(status, self.ascii_only)
        tag = lambda provider: fleet_tui_model.provider_info(
            provider, ascii_only=self.ascii_only
        )["tag"]
        sep = "|" if self.ascii_only else "·"
        if self._images_mode() == "logos":
            images = "logos via textual-image (kitty/iTerm2) replace the tags"
        else:
            # Say what is missing, so an iTerm2 over tmux/ssh (where only
            # FLEET_TUI_IMAGES=1 can tell us the terminal draws images) is a
            # fixable line rather than a mystery.
            images = ("coloured text tags (no graphics terminal detected or "
                      "textual-image/Pillow missing; FLEET_TUI_IMAGES=1 forces "
                      "images, FLEET_TUI_IMAGES=0 forces tags)")
        lines = [
            "keys",
            "  ?/esc  close this help",
            "  v      conversations (cockpit chat with a project agent)",
            "  s      settings: which provider/model/effort each role runs on",
            "  +      new project (name + one or more GitHub urls)",
            "  R      repositories of the active project (add one / remove one)",
            "  D      delete the active project from every machine (or view pending deletes)",
            "  click  a task-pane tab (running/recent/all) filters at once",
            "  c      cancel selected task (press twice)",
            "  r      requeue selected task (press twice)",
            "  e      note + requeue selected task (press twice)",
            "  l      full log of the selected task",
            "  P      pause the selected machine (press twice)",
            "  U      resume the selected machine (press twice)",
            "  f      filter running -> recent -> all (or click a tab)",
            "  m      metrics panel (cpu/mem/disk bars + token totals)",
            "  g      map: you -> queue -> machines -> providers (any key",
            "         skips it at launch)",
            "  p      cycle project (sidebar is primary)",
            "  a      apply ready task (press twice)",
            "  Q      auto boss quiet on/off (badge: AUTO/QUIET n/cap)",
            "  enter  log tail in DETAILS",
            "  q      quit",
            "  click  machine box / arrow / row -> DETAILS",
            "",
            "dots",
            "  %s ok (running/ready)   %s busy (queued/reviewing)"
            % (dot("running"), dot("reviewing")),
            "  %s needs you (escalated/rejected)   %s idle/done"
            % (dot("escalated"), dot("cancelled")),
            "  green ok %s yellow busy %s red needs you %s grey done"
            % (sep, sep, sep),
            "",
            "providers",
            "  %s vibe/mistral  %s gemini  %s claude  %s unknown"
            % (tag("vibe"), tag("antigravity"), tag("claude"), tag("other")),
            "  images: " + images,
        ]
        return "\n".join(_clean(line) for line in lines)

    # ------------------------------------------------------------------
    # Optional provider logos (textual-image); badges otherwise
    # ------------------------------------------------------------------

    def _images_mode(self):
        """``"logos"`` when real logos should render, else ``"badges"``.

        A graphics terminal and an importable ``textual_image`` are not
        enough: the path must be usable end to end (a logo *widget* class and
        Pillow for the image), otherwise the coloured text tag stays -- a
        bare badge glyph must never be exposed by a probe that only guesses.
        ``--ascii`` keeps the text badges on every screen.
        """
        return "logos" if _images_supported(
            ascii_only=bool(getattr(self, "ascii_only", False))) else "badges"

    def _build_logo_images(self, wanted):
        """Render the provider logo images for the wanted slots.

        ``wanted`` maps a slot key (the row's unique ``agent_id``) to
        ``(runner, provider, x, y)``.  Runs in a worker thread (PIL work is
        file/image I/O-ish and must not block the UI thread); returns
        ``{slot_key: PIL image}`` -- one image per slot, so two pooled rows
        of one provider each get their own.  The image itself is what the
        ``textual-image`` widget takes, so it is never wrapped here.
        """
        images = {}
        for key, value in wanted.items():
            try:
                image = _logo_image(value[1])
                if image is not None:
                    images[str(key)] = image
            except Exception:
                continue
        return images

    async def _sync_logos(self) -> None:
        """Best-effort provider logo widgets over the machine boxes.

        Never raises.  The provider text tag is the default and is dropped
        only once every wanted logo is actually on screen: a missing
        ``textual-image``, a missing Pillow image, a usable-widget probe that
        fails or a widget without per-widget offsets leaves the tags on, so
        a bare badge glyph is never exposed (the iTerm2 bug).

        Logos are keyed by the slot's own ``agent_id``, never by
        ``(runner, provider)``: a pooled runner has several live rows of one
        provider and each one carries its own logo.  A newer call (a view
        applied while the PIL work ran in its thread) supersedes an older one
        through ``_logo_run``, so a stale pass never mounts a logo over a
        slot that has already moved or gone.
        """
        self._logo_run = getattr(self, "_logo_run", 0) + 1
        run = self._logo_run
        try:
            canvas = self._canvas()
            if self._images_mode() != "logos" or canvas is None:
                await self._remove_logos()
                if canvas is not None:
                    canvas.set_provider_tags(True)
                return
            root = self.query_one("#root")
            logo_cls = _logo_widget_class()
            if logo_cls is None:
                await self._remove_logos()
                canvas.set_provider_tags(True)
                return
            region = canvas.content_region
            wanted = {}
            for runner, box in (canvas._boxes or {}).items():
                bx, by, _bw, _bh = box["rect"]
                for line in box.get("lines") or []:
                    agent_id = line.get("agent_id")
                    provider = line.get("port")
                    yy = line.get("y")
                    cells = line.get("cells") or []
                    if (
                        not agent_id
                        or not provider
                        or yy is None
                        or len(cells) < 3
                    ):
                        continue
                    # The badge is the 3rd cell of the slot line (dot, space, badge).
                    offset = sum(len(ch) for ch, _style in cells[:2])
                    wanted[str(agent_id)] = (
                        str(runner),
                        str(provider),
                        region.x + bx + 1 + offset,
                        region.y + yy,
                    )
            if not wanted:
                await self._remove_logos()
                canvas.set_provider_tags(True)
                return
            # PIL image work off the UI thread.
            images = await asyncio.to_thread(self._build_logo_images, wanted)
            if run != self._logo_run:
                # A newer _apply_view took over while the images rendered:
                # those slot offsets belong to a view that is already gone.
                return
            if any(images.get(key) is None for key in wanted):
                # A provider without a usable logo: mounting the others would
                # leave the bare glyph of this one exposed.
                await self._remove_logos()
                canvas.set_provider_tags(True)
                return
            keep = set()
            for key, value in wanted.items():
                runner, provider, x, y = value
                try:
                    image = images.get(key)
                    widget = self._logo_widgets.get(key)
                    if widget is None or not widget.is_mounted:
                        widget = _make_logo_widget(
                            logo_cls, image, runner=runner, provider=provider
                        )
                        if not _place_logo(widget, x, y):
                            # No per-widget offsets: keep the badges.
                            await self._remove_logos()
                            canvas.set_provider_tags(True)
                            return
                        result = root.mount(widget)
                        if result is not None:
                            await result
                        if run != self._logo_run:
                            # A newer pass owns the screen now: this widget
                            # was mounted for a view that no longer applies.
                            await _remove_widget(widget)
                            return
                        self._logo_widgets[key] = widget
                    elif not _place_logo(widget, x, y):
                        # It cannot be moved to its new slot: tags back on.
                        await self._remove_logos()
                        canvas.set_provider_tags(True)
                        return
                    keep.add(key)
                except Exception:
                    # A mount that failed mid-way: no half-logo, no bare glyph.
                    await self._remove_logos()
                    canvas.set_provider_tags(True)
                    return
            for key in [k for k in self._logo_widgets if k not in keep]:
                try:
                    await _remove_widget(self._logo_widgets.pop(key))
                except Exception:
                    self._logo_widgets.pop(key, None)
            # Every slot carries a logo now, so the text tags can go.
            canvas.set_provider_tags(False)
        except Exception:
            # Any failure: fall back to the badge path silently, tags on.
            try:
                await self._remove_logos()
            except Exception:
                self._logo_widgets = {}
            canvas = self._canvas()
            if canvas is not None:
                canvas.set_provider_tags(True)

    async def _remove_logos(self) -> None:
        for key, widget in list(getattr(self, "_logo_widgets", {}).items()):
            try:
                await _remove_widget(widget)
            except Exception:
                pass
        self._logo_widgets = {}


    def _disarm_apply(self) -> None:
        """Clear any pending (unconfirmed) apply arming."""
        self._armed_apply = None

    def _armed_apply_task(self):
        """The armed task id, or ``None`` when not armed (or expired after 5s)."""
        armed = self._armed_apply
        if armed is None:
            return None
        task_id, armed_at = armed
        if self._now() - armed_at >= 5.0:
            self._disarm_apply()
            return None
        return task_id

    async def action_apply_ready(self) -> None:
        if self._apply_in_flight:
            # An apply is already running off the event loop; extra keystrokes
            # must not start a second one.
            self._set_status(
                "apply: already applying %s" % (self._apply_in_flight_task,)
            )
            return
        task_id = None
        selected = self.selected or {}
        if selected.get("kind") == "task":
            task_id = selected.get("task_id")
        else:
            runner = selected.get("runner")
            provider = selected.get("provider")
            for machine in self._all_machines:
                if machine.get("runner") == runner:
                    for slot in machine.get("slots") or []:
                        if provider is None or slot.get("provider") == provider:
                            if slot.get("task_id"):
                                task_id = slot.get("task_id")
                                break
                    if task_id:
                        break
        summary = self._all_summaries.get(task_id) if task_id else None
        if summary is None:
            self._disarm_apply()
            self._set_status("apply: no task selected")
            return
        if summary.get("status") != "ready":
            self._disarm_apply()
            self._set_status(
                "apply: %s is %s (not ready)" % (task_id, summary.get("status"))
            )
            return
        if self._armed_apply_task() == task_id:
            # Second press on the same armed task: confirmed, run the apply.
            self._disarm_apply()
            await self._run_apply(task_id)
            return
        # First press only arms the apply and shows what would be applied.
        self._armed_apply = (task_id, self._now())
        project = summary.get("project") or "-"
        self._set_status(
            "armed apply: project %s task %s - press a again to apply %s"
            % (project, task_id, task_id)
        )

    async def _run_apply(self, task_id) -> None:
        """Run the (confirmed) apply off the event loop, then report the result."""
        self._apply_in_flight = True
        self._apply_in_flight_task = task_id
        self._set_status("applying %s ..." % (task_id,))
        fn = self.apply_fn if self.apply_fn is not None else self._default_apply
        try:
            result = await asyncio.to_thread(fn, task_id)
        except Exception as exc:
            rc, output = 1, "apply error: %s" % (exc,)
        else:
            if isinstance(result, tuple) and len(result) == 2:
                rc, output = result
            else:
                rc, output = 0, "" if result is None else str(result)
        finally:
            self._apply_in_flight = False
            self._apply_in_flight_task = None
        self._apply_result = (task_id, rc, output)
        output_text = str(output or "").strip()
        short = output_text.splitlines()[-1] if output_text else ""
        if len(short) > 60:
            short = short[:57] + "..."
        self._set_status("apply %s -> rc=%s %s" % (task_id, rc, short))
        await self._render_detail()

    def _default_apply(self, task_id):
        """Apply a ready task via ``queue_apply.apply`` without real stdio."""
        import queue_apply

        settings = self.settings
        queue = getattr(settings, "url", None) if settings is not None else None
        token_file = (
            getattr(settings, "token_file", None) if settings is not None else None
        )
        projects = self.projects_file or (
            getattr(settings, "projects_file", None) if settings is not None else None
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = queue_apply.apply(
            task_id,
            queue=queue,
            token_file=token_file,
            projects=projects,
            stdout=stdout,
            stderr=stderr,
        )
        output = stdout.getvalue()
        err = stderr.getvalue()
        if err:
            output = (output + "\n" + err).strip() if output else err
        return (rc, output)

    # ------------------------------------------------------------------
    # Misc helpers
    # ------------------------------------------------------------------

    def _projects_file_path(self):
        """The projects file this app resolves work folders from (``""``)."""
        path = self.projects_file
        if not path and self.settings is not None:
            path = getattr(self.settings, "projects_file", None)
        return str(path or "")

    def _read_projects_file(self):
        path = self._projects_file_path()
        if not path:
            return []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            return []
        if isinstance(data, dict):
            data = data.get("projects") or []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, (dict, str))]


def _splash_default() -> bool:
    """The launch splash: on for an interactive terminal, off when asked.

    ``FLEET_TUI_NO_SPLASH=1`` turns it off (a scripted run, a recording),
    and a non-tty stdout never gets it: the map is a screen for a human.
    """
    if os.environ.get("FLEET_TUI_NO_SPLASH", "").strip().lower() in (
        "1", "true", "yes", "on",
    ):
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def run_tui(
    client,
    projects_file=None,
    settings=None,
    project="all",
    refresh=2.0,
    ascii_only=False,
    cache_dir=None,
    cockpit_url=None,
    cockpit_token_file=None,
    cockpit_client=None,
    splash=None,
    splash_seconds=2.0,
) -> int:
    """Run the interactive fleet TUI; returns 0 once the app exits.

    ``splash`` defaults to ``_splash_default()`` (the map splash on an
    interactive terminal, off with ``FLEET_TUI_NO_SPLASH=1``); an explicit
    ``True``/``False`` always wins.
    """
    app = FleetTuiApp(
        client=client,
        projects_file=projects_file,
        settings=settings,
        project=project,
        refresh=refresh,
        ascii_only=ascii_only,
        cache_dir=cache_dir,
        cockpit_url=cockpit_url,
        cockpit_token_file=cockpit_token_file,
        cockpit_client=cockpit_client,
        splash=_splash_default() if splash is None else bool(splash),
        splash_seconds=splash_seconds,
    )
    # ``textual-image`` must probe the terminal for its graphics protocol
    # before Textual owns stdin/stdout, or every logo silently renders as text.
    _prime_textual_image(ascii_only=app.ascii_only)
    app.run()
    return 0
