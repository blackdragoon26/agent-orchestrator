#!/usr/bin/env python3
"""Text-only ``FLEET`` map screen for ``fleet tui`` (the ``g`` screen, the splash).

Stdlib only: nothing here imports textual, rich, PIL or an image protocol, so
the picture renders under a bare Python and can never break the dashboard on a
missing dependency.  It reads the shared data model (``fleet_tui_model``,
itself stdlib only) for the two things both screens must say identically: the
readable machine name and the one-line description of a running agent.  Every
cell is a plain character -- ASCII, Unicode box drawing or a block element --
so the same screen reads identically in Termux, iTerm2 and any UTF-8 terminal,
and an ASCII fallback keeps it readable without UTF-8 at all.  No Nerd Font
glyph, no wide emoji, so nothing shifts by a cell.

The topology runs top to bottom::

    you  ->  queue  ->  one box per runner machine  ->  one rounded box per
    provider (mistral / gemini / claude)

Machine boxes carry the readable name, an online dot and a rolling cpu
sparkline; running tasks are dots walking the edges (``frame`` advances them);
providers carry a text badge in their brand colour.  ``MapFrame.boxes`` names
the cells of every box, so the dashboard can lay a real ``textual-image``
logo over a provider box without re-deriving the geometry.

Public API:

- ``build_map_state(tasks, runners, now=None) -> dict`` -- the picture's data,
  derived from the raw queue payloads the app already holds (no client call).
- ``SparkHistory(size=8)`` -- a rolling cpu fraction history with a block
  sparkline, tolerant of empty, single-sample, NaN and out-of-range input.
- ``render_map(state, width, height, frame, ascii_only, histories, hint)
  -> MapFrame`` -- one frame of the screen, guaranteed to fit ``width`` cells
  by ``height`` lines.
- ``PROVIDER_COLORS``, ``PROVIDER_MARKS``, ``PROVIDER_ORDER``, ``MAP_COLORS``.
"""

import math

import fleet_tui_model

__all__ = [
    "MAP_COLORS",
    "PROVIDER_COLORS",
    "PROVIDER_MARKS",
    "PROVIDER_ORDER",
    "SPARK_BARS",
    "MapFrame",
    "SparkHistory",
    "build_map_state",
    "render_map",
]

# The provider row, in reading order.  Text badges only: a brand mark plus the
# name, drawn in the provider's own colour (no real logo is copied).
PROVIDER_ORDER = ("mistral", "gemini", "claude")

PROVIDER_COLORS = {
    "mistral": "#ff7000",
    "gemini": "#4285f4",
    "claude": "#d97757",
}

PROVIDER_MARKS = {
    "mistral": "\u25c6",   # ◆
    "gemini": "\u2726",    # ✦
    "claude": "\u2733",    # ✳
}

PROVIDER_MARKS_ASCII = {
    "mistral": "*",
    "gemini": "+",
    "claude": "x",
}

# Colors the dashboard reuses when it paints a frame: one hex per element.
MAP_COLORS = {
    "you": "#e2e8f0",
    "queue": "#38bdf8",
    "online": "#4ade80",
    "offline": "#64748b",
    "dot": "#fbbf24",
    "spark": "#22d3ee",
    "hint": "#64748b",
}

# Rolling cpu sparkline steps, quietest to busiest.
SPARK_BARS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
SPARK_BARS_ASCII = "_.-=+*#@"

_GLYPHS = {
    "h": "\u2500",
    "v": "\u2502",
    "tl": "\u250c",
    "tr": "\u2510",
    "bl": "\u2514",
    "br": "\u2518",
    "rtl": "\u256d",
    "rtr": "\u256e",
    "rbl": "\u2570",
    "rbr": "\u256f",
    "tt": "\u252c",
    "bt": "\u2534",
    "x": "\u253c",
    "on": "\u25cf",
    "off": "\u25cb",
    "dot": "\u25cf",
    "dot2": "\u2022",
}

_ASCII_GLYPHS = {
    "h": "-",
    "v": "|",
    "tl": "+",
    "tr": "+",
    "bl": "+",
    "br": "+",
    "rtl": "+",
    "rtr": "+",
    "rbl": "+",
    "rbr": "+",
    "tt": "+",
    "bt": "+",
    "x": "+",
    "on": "*",
    "off": "o",
    "dot": "o",
    "dot2": ".",
}

# 5x3 block letters: crisp, compact (29 cells for all of FLEET) and readable
# even on a phone, where the full 5x7 shapes would not fit.  Read the rows top
# to bottom: ``F`` is the top bar, a shorter middle bar, then the stem (an
# inverted middle and bottom bar would read as ``C``).
_FONT = {
    "F": ("#####", "#### ", "#    "),
    "L": ("#    ", "#    ", "#####"),
    "E": ("#####", "###  ", "#####"),
    "T": ("#####", "  #  ", "  #  "),
}

_BLOCK = "\u2588"     # █

# Statuses that mean "a task is being worked on right now" (the dots).
_LIVE_TASK_STATES = ("running", "reviewing")

# Attempt statuses that mean "this attempt is still in flight".
_LIVE_ATTEMPT_STATES = ("launching", "running", "reviewing")

# The map has no help panel of its own, so its hint only advertises the keys
# it really binds (``g``, Esc and ``q`` all close it).
_HINT_DEFAULT = "g/esc: close"

# How many in-flight agents the frame reports on its ``running`` lines: the
# picture is a glance, so a fleet of twenty never turns it into a log.
RUNNING_LINES_MAX = 6


# ----------------------------------------------------------------------
# Rolling cpu sparkline
# ----------------------------------------------------------------------

class SparkHistory:
    """A short rolling history of cpu fractions (0.0 - 1.0) -> a sparkline.

    ``push`` accepts anything: ``None``, a bool, a string, NaN, an infinity or
    a value far outside 0 - 1 never raise.  A value that is not a finite number
    is *not* a sample (the previous history is kept untouched), and a finite
    value is clamped into 0 - 1, so one bad reading can never blank the bar.
    ``bars()`` always returns at least one cell: an empty history reads as the
    flat baseline ``▁`` instead of an empty gap, and a single sample reads as
    one bar at its own level.
    """

    def __init__(self, size=8):
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = 8
        self.size = size if size > 0 else 8
        self.values = []

    def push(self, value):
        """Append one reading (clamped to 0.0 - 1.0); returns it or ``None``."""
        fraction = _fraction(value)
        if fraction is None:
            return None
        self.values.append(fraction)
        if len(self.values) > self.size:
            del self.values[: len(self.values) - self.size]
        return fraction

    def push_percent(self, value):
        """Append one reading given as a percentage (0 - 100)."""
        percent = _number(value)
        if percent is None:
            return None
        return self.push(percent / 100.0)

    def bars(self, ascii_only=False, width=None):
        """The sparkline string: one cell per sample, at least one cell."""
        steps = SPARK_BARS_ASCII if ascii_only else SPARK_BARS
        top = len(steps) - 1
        values = list(self.values)
        if width is not None:
            try:
                width = int(width)
            except (TypeError, ValueError):
                width = None
            if width is not None and width > 0:
                values = values[-width:]
        if not values:
            return steps[0]
        cells = []
        for fraction in values:
            index = int(round(fraction * top))
            cells.append(steps[max(0, min(top, index))])
        return "".join(cells)


def _number(value):
    """``value`` as a finite float, or ``None`` (bools are not numbers here)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _fraction(value):
    """``value`` clamped into 0.0 - 1.0, or ``None`` when it is not a sample."""
    number = _number(value)
    if number is None:
        return None
    return max(0.0, min(1.0, number))


# ----------------------------------------------------------------------
# Data: the picture's state (pure, from the raw payloads)
# ----------------------------------------------------------------------

def _cpu_fraction(runner):
    """The load fraction a runner reports (``load1 / cpu_count``), or ``None``."""
    runner = runner if isinstance(runner, dict) else {}
    health = runner.get("health")
    if not isinstance(health, dict):
        health = {}
    load1 = _number(runner.get("load1"))
    if load1 is None:
        load1 = _number(health.get("load1"))
    cpu_count = _number(runner.get("cpu_count"))
    if cpu_count is None:
        cpu_count = _number(health.get("cpu_count"))
    if load1 is None or not cpu_count or cpu_count <= 0:
        return None
    return _fraction(load1 / cpu_count)


def _live_attempts(task):
    """The in-flight attempts of one task.

    ``active_attempts`` is the explicit in-flight list some payloads send, so
    an entry without a status still counts there; the ``attempts`` history is
    only live while its own status says so.
    """
    active = task.get("active_attempts")
    if isinstance(active, list):
        return [
            attempt for attempt in active
            if isinstance(attempt, dict)
            and not attempt.get("ended")
            and str(attempt.get("status") or "") in _LIVE_ATTEMPT_STATES + ("",)
        ]
    attempts = task.get("attempts")
    if isinstance(attempts, list):
        return [
            attempt for attempt in attempts
            if isinstance(attempt, dict)
            and not attempt.get("ended")
            and str(attempt.get("status") or "") in _LIVE_ATTEMPT_STATES
        ]
    return []


def _active_tasks(tasks, now=None):
    """``[{task_id, runner, provider, kind, model, short_name, ...}]`` for every
    attempt still in flight.

    A task that carries its placement on itself (``runner``/``provider`` with
    no attempt list at all) counts too: the shape varies between payloads, the
    dot on the machine must not.  Each entry carries what the one-line agent
    view names it by -- the real model, the short task name and the live
    duration -- so the map and the dashboard say the same thing about it.
    """
    reference = _number(now)
    active = []
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "") not in _LIVE_TASK_STATES:
            continue
        task_id = str(task.get("id") or "")
        placed = False
        for attempt in _live_attempts(task):
            runner = str(attempt.get("runner") or "")
            if not runner:
                continue
            placed = True
            active.append(
                _active_entry(task, attempt, task_id, runner,
                              str(attempt.get("provider") or ""),
                              str(attempt.get("kind") or "worker"), reference)
            )
        if placed or "attempts" in task or "active_attempts" in task:
            continue
        # No attempt list at all: the placement is on the task itself.
        runner = str(task.get("runner") or "")
        if runner:
            active.append(
                _active_entry(task, {}, task_id, runner,
                              str(task.get("provider") or ""),
                              str(task.get("kind") or "worker"), reference)
            )
    return active


def _active_entry(task, attempt, task_id, runner, provider, kind, now=None):
    """One in-flight attempt as the map (and its one-line view) reads it."""
    role = "critic" if str(kind) == "review" else "worker"
    ai = task.get("ai") if isinstance(task.get("ai"), dict) else {}
    model = str(attempt.get("model") or "").strip()
    if not model:
        model = str((ai.get(role) or {}).get("model") or "").strip() if isinstance(
            ai.get(role), dict) else ""
    started = _number(attempt.get("started"))
    elapsed = None
    if started is not None and now is not None:
        elapsed = max(0.0, now - started)
    short_name = task.get("short_name")
    if not isinstance(short_name, str) or not short_name.strip():
        short_name = task.get("title")
    return {
        "task_id": task_id,
        "runner": runner,
        "provider": provider,
        "kind": str(kind),
        "role": role,
        "model": model,
        "machine": runner,
        "short_name": " ".join(short_name.split()) if isinstance(short_name, str) else "",
        "activity": "reviewing" if role == "critic" else "writing",
        "elapsed": elapsed,
    }


def provider_brand(provider):
    """The provider row entry a provider name belongs to.

    An unknown or empty provider falls back to the first row (``mistral``);
    ``antigravity`` runs on Gemini, so it joins the ``gemini`` box.
    """
    key = str(provider or "").strip().lower()
    if "gemini" in key or "antigravity" in key:
        return "gemini"
    if "claude" in key or "anthropic" in key:
        return "claude"
    return "mistral"


def build_map_state(tasks, runners, now=None):
    """The map picture's data, derived from the raw queue payloads.

    ``tasks`` and ``runners`` are exactly what the client returned (or what the
    local snapshot cache holds), so this never touches the network.  Returns
    ``{you, queue: {running, queued}, machines: [{name, display, online,
    paused, cpu}], active: [...], providers: [...]}``.  ``name`` is the
    runner's own identity (the history and the running dots are keyed by it);
    ``display`` is the readable name a human reads, so ``openclaw-server``
    never reaches the picture.
    """
    machines = []
    for runner in runners or []:
        if not isinstance(runner, dict):
            continue
        name = str(runner.get("runner") or "")
        if not name:
            continue
        machines.append(
            {
                "name": name,
                "display": fleet_tui_model.readable_machine(name),
                "online": bool(runner.get("online")),
                "paused": bool(runner.get("paused")),
                "cpu": _cpu_fraction(runner),
            }
        )
    running = 0
    queued = 0
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        status = str(task.get("status") or "")
        if status in _LIVE_TASK_STATES:
            running += 1
        elif status == "queued":
            queued += 1
    active = _active_tasks(tasks, now)
    for entry in active:
        entry["brand"] = provider_brand(entry.get("provider"))
    return {
        "you": "you",
        "queue": {"running": running, "queued": queued},
        "machines": machines,
        "active": active,
        "providers": [
            {
                "key": key,
                "mark": PROVIDER_MARKS[key],
                "color": PROVIDER_COLORS[key],
            }
            for key in PROVIDER_ORDER
        ],
    }


# ----------------------------------------------------------------------
# Frame: the rendered lines plus the colours to paint them
# ----------------------------------------------------------------------

class MapFrame:
    """One rendered map frame: plain ``lines``, colour ``spans``, dot ``dots``.

    ``spans`` are ``(row, start, end, color)`` half-open column ranges and
    ``dots`` are the ``(row, col)`` cells carrying a moving task dot, so a
    caller can paint colours (and tests can prove the animation moved) without
    this module knowing anything about rich or textual.

    ``boxes`` are the picture's own rectangles -- ``{"kind", "key", "x", "y",
    "width", "height", "label"}`` in cell coordinates -- and ``running`` is one
    compact line per in-flight agent (``fleet_tui_model.agent_line``).  They
    are what a screen needs to lay a real image over a provider box, or to list
    the running agents beside the picture, without re-deriving the geometry.
    """

    __slots__ = ("lines", "spans", "dots", "boxes", "running")

    def __init__(self, lines=(), spans=(), dots=(), boxes=(), running=()):
        self.lines = tuple(lines)
        self.spans = tuple(spans)
        self.dots = tuple(dots)
        self.boxes = tuple(boxes)
        self.running = tuple(running)

    @property
    def plain(self):
        """The whole frame as one string (lines joined by ``\\n``)."""
        return "\n".join(self.lines)

    @property
    def width(self):
        """The widest line, in cells."""
        return max((len(line) for line in self.lines), default=0)

    @property
    def height(self):
        """The number of lines."""
        return len(self.lines)

    def segments(self):
        """Per line, ``[(text, color_or_None), ...]`` in reading order."""
        rows = []
        for index, line in enumerate(self.lines):
            pieces = []
            cursor = 0
            for row, start, end, color in sorted(
                (span for span in self.spans if span[0] == index),
                key=lambda span: (span[1], span[2]),
            ):
                if end <= cursor or start >= len(line):
                    continue
                start = max(start, cursor)
                if start > cursor:
                    pieces.append((line[cursor:start], None))
                pieces.append((line[start:end], color))
                cursor = end
            if cursor < len(line):
                pieces.append((line[cursor:], None))
            rows.append([piece for piece in pieces if piece[0]])
        return rows


# ----------------------------------------------------------------------
# Small drawing helpers
# ----------------------------------------------------------------------

class _Canvas:
    """A fixed-width cell buffer that clamps every write to the width."""

    def __init__(self, width):
        self.width = max(1, int(width))
        self.rows = []
        self.spans = []

    def _row(self, index):
        while len(self.rows) <= index:
            self.rows.append([" "] * self.width)
        return self.rows[index]

    def put(self, row, col, text):
        if row < 0:
            return
        line = self._row(row)
        for offset, char in enumerate(str(text)):
            column = col + offset
            if 0 <= column < self.width:
                line[column] = char

    def color(self, row, start, end, color):
        start = max(0, int(start))
        end = min(self.width, int(end))
        if end > start:
            self.spans.append((int(row), start, end, str(color)))

    def lines(self):
        return ["".join(row).rstrip() for row in self.rows]


def _center_pad(text, width):
    """``text`` centred in exactly ``width`` cells (clipped when too long)."""
    text = str(text or "")
    if width <= 0:
        return ""
    if len(text) > width:
        return text[:width]
    pad = width - len(text)
    left = pad // 2
    return " " * left + text + " " * (pad - left)


def _truncate(text, width, ascii_only=False):
    """``text`` clipped to ``width`` cells, with a ``…``/``~`` when it was cut."""
    text = str(text or "")
    try:
        width = int(width)
    except (TypeError, ValueError):
        return text
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return text[:1]
    tail = "~" if ascii_only else "\u2026"
    return text[: width - 1] + tail


def _title_lines(ascii_only=False):
    """The ``FLEET`` title as three block-letter rows (all the same width)."""
    block = "#" if ascii_only else _BLOCK
    letters = [_FONT[char] for char in "FLEET"]
    rows = []
    for index in range(3):
        rows.append(" ".join(letter[index] for letter in letters))
    return [row.replace("#", block) for row in rows]


def _boxes_in_row(width, count, gap=2, max_w=46):
    """``[(x, box_width, center)]`` for ``count`` boxes across ``width`` cells."""
    count = max(1, int(count))
    gap = max(1, int(gap))
    boxw = (width - gap * (count + 1)) // count
    boxw = min(boxw, int(max_w))
    boxw = max(6, boxw)
    total = boxw * count + gap * (count + 1)
    start = max(0, (width - total) // 2) + gap
    boxes = []
    for index in range(count):
        x = start + index * (boxw + gap)
        boxes.append((x, boxw, x + boxw // 2))
    return boxes


def _box(canvas, x, y, width, glyphs, rounded=False):
    """A 3-row box: top border, one content row, bottom border."""
    width = max(3, int(width))
    if rounded:
        tl, tr = glyphs["rtl"], glyphs["rtr"]
        bl, br = glyphs["rbl"], glyphs["rbr"]
    else:
        tl, tr, bl, br = glyphs["tl"], glyphs["tr"], glyphs["bl"], glyphs["br"]
    middle = glyphs["h"] * max(0, width - 2)
    canvas.put(y, x, tl + middle + tr)
    canvas.put(y + 1, x, glyphs["v"])
    canvas.put(y + 1, x + width - 1, glyphs["v"])
    canvas.put(y + 2, x, bl + middle + br)
    return width


def _line(canvas, y, start, end, glyphs, char=None):
    """A horizontal run of cells from ``start`` to ``end`` inclusive."""
    char = char or glyphs["h"]
    for column in range(min(start, end), max(start, end) + 1):
        canvas.put(y, column, char)


def _walk(start, end):
    """The columns from ``start`` to ``end`` inclusive, in travel order.

    A dot always moves from the source column toward its destination, so an
    edge that runs right to left is walked right to left (a plain
    ``range(min, max)`` would send the dot backwards).
    """
    start, end = int(start), int(end)
    if start <= end:
        return range(start, end + 1)
    return range(start, end - 1, -1)


def _spark_bars(machine, histories, ascii_only=False):
    """The sparkline a machine box draws: its history, else one flat sample."""
    name = str((machine or {}).get("name") or "")
    history = None
    if histories:
        history = histories.get(name)
    if history is not None:
        try:
            return history.bars(ascii_only)
        except Exception:
            pass
    fallback = SparkHistory(1)
    fallback.push((machine or {}).get("cpu"))
    return fallback.bars(ascii_only)


def _queue_text(queue, glyphs):
    """The ``queue`` box line: its name, then the counts when they are non-zero."""
    queue = queue or {}
    running = int(_number(queue.get("running")) or 0)
    queued = int(_number(queue.get("queued")) or 0)
    parts = []
    if running:
        parts.append("%s %d running" % (glyphs["on"], running))
    if queued:
        parts.append("%s %d queued" % (glyphs["off"], queued))
    return "queue  " + ("  ".join(parts) if parts else "idle")


# ----------------------------------------------------------------------
# The screen
# ----------------------------------------------------------------------

def render_map(state, width=80, height=24, frame=0, ascii_only=False,
               histories=None, hint=None):
    """One frame of the map, fitting ``width`` cells by ``height`` lines.

    ``state`` is ``build_map_state``'s output; ``histories`` maps a machine name
    to its ``SparkHistory``; ``frame`` advances the running-task dots.  Every
    line is at most ``width`` cells and at most ``height`` lines are returned,
    from a 60-column phone up to a 140x44 desktop terminal.
    """
    state = state or {}
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = 80
    try:
        height = int(height)
    except (TypeError, ValueError):
        height = 24
    width = max(12, width)
    height = max(8, height)
    try:
        frame = int(frame)
    except (TypeError, ValueError):
        frame = 0
    glyphs = _ASCII_GLYPHS if ascii_only else _GLYPHS
    canvas = _Canvas(width)

    machines = [m for m in (state.get("machines") or []) if isinstance(m, dict)]
    if not machines:
        machines = [{"name": "no runners", "online": False, "paused": False,
                     "cpu": None}]
    active = [a for a in (state.get("active") or []) if isinstance(a, dict)]

    # The block title needs 29 cells and 3 rows; a narrow or short terminal
    # gets the one-line title (the same word, never clipped).  When the machine
    # boxes need a second row, the compact title wins: the machines matter more
    # than the lettering.
    block_title = width >= 29

    def fits(title_rows, machine_rows):
        # title + blank + you + edge + queue + edge + box rows (branch + box
        # each) + merge + providers + hint
        return title_rows + 14 + 4 * machine_rows <= height

    # Boxes per machine row, and how many machine rows the height allows.
    per_row = 3 if width >= 52 else (2 if width >= 34 else 1)
    needed_rows = max(1, int(math.ceil(len(machines) / float(per_row))))
    title_h = 3 if block_title else 1
    allowed_rows = needed_rows
    if not fits(title_h, allowed_rows) and title_h == 3:
        title_h = 1
    while allowed_rows > 1 and not fits(title_h, allowed_rows):
        allowed_rows -= 1
    hidden = max(0, len(machines) - per_row * allowed_rows)
    title = _title_lines(ascii_only) if title_h == 3 else ["FLEET"]

    # Centre the whole picture in the viewport: a 140x44 desktop terminal
    # gets the same drawing with even margins instead of a top-aligned block.
    used = title_h + 14 + 4 * allowed_rows
    y = max(0, (height - used) // 2)
    title_x = max(0, (width - len(title[0])) // 2)
    for offset, line in enumerate(title):
        canvas.put(y + offset, title_x, line)
    y += title_h + 1                      # blank line under the title

    center = width // 2
    # Every box this frame draws, in cell coordinates: a screen lays real
    # ``textual-image`` logos over the provider boxes from these rectangles
    # instead of re-deriving the geometry.
    boxes = []

    # ``you``
    you_x, you_w, _ = _boxes_in_row(width, 1, gap=2, max_w=min(44, width - 4))[0]
    _box(canvas, you_x, y, you_w, glyphs)
    canvas.put(y + 1, you_x + 1, _center_pad("you", you_w - 2))
    canvas.color(y + 1, you_x + 1, you_x + you_w - 1, MAP_COLORS["you"])
    boxes.append({"kind": "you", "key": "you", "label": "you",
                  "x": you_x, "y": y, "width": you_w, "height": 3})
    y += 3

    you_row = y                          # the edge from ``you`` down to ``queue``
    canvas.put(y, center, glyphs["v"])
    y += 1

    # ``queue``
    queue_x, queue_w, _ = _boxes_in_row(
        width, 1, gap=2, max_w=min(44, width - 4)
    )[0]
    _box(canvas, queue_x, y, queue_w, glyphs)
    canvas.put(y + 1, queue_x + 1, _center_pad(
        _truncate(_queue_text(state.get("queue"), glyphs), queue_w - 4, ascii_only),
        queue_w - 2,
    ))
    canvas.color(y + 1, queue_x + 1, queue_x + queue_w - 1, MAP_COLORS["queue"])
    boxes.append({"kind": "queue", "key": "queue",
                  "label": _queue_text(state.get("queue"), glyphs),
                  "x": queue_x, "y": y, "width": queue_w, "height": 3})
    y += 3

    trunk_row = y                        # ``queue`` down to the branch line
    canvas.put(y, center, glyphs["v"])
    y += 1

    geometry = _boxes_in_row(width, per_row, gap=2, max_w=46)
    machine_cells = {}
    row_centers = []
    drawn = 0
    for _row_index in range(allowed_rows):
        row_machines = machines[drawn:drawn + per_row]
        if not row_machines:
            break
        centers = [geometry[index][2] for index in range(len(row_machines))]
        # The fan-out line: the trunk meets one horizontal run per box.
        _line(canvas, y, min(centers + [center]), max(centers + [center]), glyphs)
        for column in centers:
            canvas.put(y, column, glyphs["tt"])
        canvas.put(y, center, glyphs["x"] if center in centers else glyphs["bt"])
        branch_row = y
        row_centers.append(centers)
        y += 1
        for index, machine in enumerate(row_machines):
            x, boxw, box_center = geometry[index]
            _box(canvas, x, y, boxw, glyphs)
            name = str(machine.get("name") or "?")
            # The box says what a human calls the machine: ``worker1``, never
            # the kernel's own ``openclaw-server``.
            display = str(machine.get("display") or "").strip()
            if not display:
                display = fleet_tui_model.readable_machine(name) or "?"
            online = bool(machine.get("online")) and not machine.get("paused")
            dot = glyphs["on"] if online else glyphs["off"]
            inner = boxw - 2
            area = max(4, inner - 2)
            # Reserve room for a short sparkline so the name never eats it.
            name_text = _truncate(display, max(4, area - 5), ascii_only)
            left = dot + " " + name_text
            bars = _spark_bars(machine, histories, ascii_only)
            spare = area - len(left) - 1
            spark = bars[-min(len(bars), 8, spare):] if spare >= 1 else ""
            content = left + (" " + spark if spark else "")
            canvas.put(y + 1, x + 1,
                       " " + _truncate(content, inner - 2, ascii_only).ljust(inner - 2))
            canvas.color(y + 1, x + 2, x + 3,
                         MAP_COLORS["online"] if online else MAP_COLORS["offline"])
            if spark:
                spark_start = x + 2 + len(left) + 1
                canvas.color(y + 1, spark_start, spark_start + len(spark),
                             MAP_COLORS["spark"])
            machine_cells.setdefault(name, (boxw, box_center, branch_row))
            boxes.append({"kind": "machine", "key": name, "label": display,
                          "x": x, "y": y, "width": boxw, "height": 3})
            drawn += 1
        y += 3

    # The merge line: the machine boxes join the provider row.  Only the boxes
    # on the last machine row sit directly above it, so only their columns get
    # a connector -- an earlier row's column would leave an orphan ``┴``.
    provider_boxes = _boxes_in_row(width, len(PROVIDER_ORDER), gap=2, max_w=30)
    provider_centers = [box[2] for box in provider_boxes]
    last_row_centers = list(row_centers[-1]) if row_centers else [center]
    merge_row = y
    span = provider_centers + last_row_centers + [center]
    _line(canvas, y, min(span), max(span), glyphs)
    for column in last_row_centers:
        canvas.put(y, column, glyphs["bt"])
    for column in provider_centers:
        canvas.put(y, column,
                   glyphs["x"] if column in last_row_centers else glyphs["tt"])
    y += 1

    # The provider row: rounded boxes, text badges in the brand colour.
    for index, key in enumerate(PROVIDER_ORDER):
        x, boxw, _ = provider_boxes[index]
        _box(canvas, x, y, boxw, glyphs, rounded=True)
        mark = PROVIDER_MARKS_ASCII[key] if ascii_only else PROVIDER_MARKS[key]
        label = mark + " " + key
        canvas.put(y + 1, x + 1, _center_pad(label, boxw - 2))
        for offset in range(3):
            canvas.color(y + offset, x, x + boxw, PROVIDER_COLORS[key])
        # Where a real logo goes: the cells the mark and the name occupy, named
        # so the map screen can mount a ``textual-image`` widget over exactly
        # those cells (the text badge underneath is the fallback).
        offset = max(0, (boxw - 2 - len(label)) // 2)
        boxes.append({
            "kind": "provider", "key": key, "label": key,
            "x": x, "y": y, "width": boxw, "height": 3,
            "badge_x": x + 1 + offset, "badge_y": y + 1,
            "badge_width": 2, "badge_height": 1,
        })
    y += 3

    # The hint line (the last row, when the terminal is tall enough).
    raw_hint = state.get("hint") if hint is None else hint
    hint_text = _HINT_DEFAULT if raw_hint is None else str(raw_hint)
    if hidden > 0:
        hint_text = "%s  +%d more" % (hint_text, hidden)
    if hint_text and y < height:
        painted = _truncate(hint_text, width - 2, ascii_only)
        canvas.put(y, 1, painted)
        canvas.color(y, 1, 1 + len(painted), MAP_COLORS["hint"])

    # Running tasks: a dot walking the path you -> queue -> its machine ->
    # its provider, always in that travel order.  Idle frames draw no dots at
    # all, so the edges stay calm.
    dots = []
    for index, entry in enumerate(active):
        cell = machine_cells.get(str(entry.get("runner") or ""))
        if cell is None:
            continue
        machine_center, branch_row = cell[1], cell[2]
        brand = str(entry.get("brand") or "").strip().lower()
        if brand not in PROVIDER_ORDER:
            brand = provider_brand(entry.get("provider"))
        provider_column = provider_boxes[PROVIDER_ORDER.index(brand)][2]
        path = [(you_row, center), (trunk_row, center)]
        path.extend(
            (branch_row, column) for column in _walk(center, machine_center)
        )
        path.extend(
            (merge_row, column) for column in _walk(machine_center, provider_column)
        )
        row, column = path[(frame + index * 3) % len(path)]
        canvas.put(row, column, glyphs["dot"] if index == 0 else glyphs["dot2"])
        canvas.color(row, column, column + 1, MAP_COLORS["dot"])
        dots.append((row, column))

    lines = canvas.lines()[:height]
    spans = [span for span in canvas.spans if span[0] < len(lines)]
    kept_dots = [dot for dot in dots if dot[0] < len(lines)]
    # One compact line per in-flight agent, in the one order every screen uses
    # (symbol, model, job, machine, short task name, activity, how long).
    running = tuple(
        fleet_tui_model.agent_line(entry, ascii_only)
        for entry in active[:RUNNING_LINES_MAX]
    )
    return MapFrame(lines=lines, spans=spans, dots=kept_dots,
                    boxes=boxes, running=running)
