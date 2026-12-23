"""The text-only ``FLEET`` map (``fleet_tui_map``): rendering, fit and animation.

This module needs nothing but the standard library, so it runs under the system
python (no rich/textual installed) and under the fleet-tui venv alike:

    python3 -m unittest test_fleet_tui_map
"""

import unicodedata
import unittest

import fleet_tui_map


def _runners():
    return [
        {
            "runner": "vivobook",
            "arch": "amd64",
            "online": True,
            "paused": False,
            "providers": ["vibe"],
            "health": {"ok": True},
            "load1": 3.2,
            "cpu_count": 8,
        },
        {
            "runner": "worker1",
            "arch": "arm64",
            "online": True,
            "paused": False,
            "providers": ["vibe"],
            "health": {"ok": True},
            "load1": 0.5,
            "cpu_count": 4,
        },
        {
            "runner": "oracle-main",
            "arch": "arm64",
            "online": False,
            "paused": False,
            "providers": ["claude"],
            "health": {"ok": False},
        },
    ]


def _running_task(task_id, runner, provider, kind="worker"):
    return {
        "id": task_id,
        "project": "agent-orchestrator",
        "status": "running",
        "attempts": [
            {
                "id": "%s-attempt" % task_id,
                "kind": kind,
                "runner": runner,
                "provider": provider,
                "status": "launching",
                "started": 100.0,
                "ended": None,
            }
        ],
    }


def _tasks():
    return [
        _running_task("t-1", "vivobook", "vibe"),
        _running_task("t-2", "worker1", "claude", kind="review"),
        {"id": "t-3", "project": "agent-orchestrator", "status": "queued"},
    ]


def _state(tasks=None, runners=None):
    return fleet_tui_map.build_map_state(
        _tasks() if tasks is None else tasks,
        _runners() if runners is None else runners,
        now=200.0,
    )


def _histories(values=(0.1, 0.35, 0.6, 0.8)):
    histories = {}
    for name in ("vivobook", "worker1", "oracle-main"):
        history = fleet_tui_map.SparkHistory(size=8)
        for value in values:
            history.push(value)
        histories[name] = history
    return histories


def _title_rows(frame, block="\u2588"):
    """The rows the block-letter title painted (full blocks only)."""
    return [line for line in frame.lines if line.strip()
            and set(line.strip()) <= set(block) | {" "}]


def _dot_walk(state, width=80, height=24):
    """The cells the first running task's dot visits, in travel order."""
    cells = []
    for frame in range(240):
        dot = fleet_tui_map.render_map(
            state, width=width, height=height, frame=frame
        ).dots[0]
        if cells and dot == cells[0]:
            break
        cells.append(dot)
    return cells


def _assert_fits(test, frame, width, height):
    """Every line inside ``width`` cells, at most ``height`` lines, no wide char."""
    test.assertLessEqual(frame.height, height, "frame is taller than the screen")
    for index, line in enumerate(frame.lines):
        test.assertLessEqual(
            len(line), width, "line %d is %d cells wide" % (index, len(line))
        )
        for char in line:
            test.assertNotIn(
                unicodedata.east_asian_width(char), ("W", "F"),
                "wide character %r would shift the layout" % (char,),
            )


class TestMapRender(unittest.TestCase):
    def test_draws_the_title_and_every_node(self):
        frame = fleet_tui_map.render_map(
            _state(), width=80, height=24, histories=_histories()
        )
        rows = [line.strip() for line in frame.lines if line.strip()]
        # The block title: three rows of full blocks, five letters.
        block_rows = [row for row in rows if row and set(row) <= set("\u2588 ")]
        self.assertEqual(len(block_rows), 3, rows[:5])
        self.assertEqual(len(block_rows[0].split()), 5, "FLEET is five letters")
        # Every block row, letter by letter: an inverted F (top bar, stem,
        # bottom bar) would read 'CLEET' and still pass a shape-free check.
        self.assertEqual(fleet_tui_map._FONT["F"], ("#####", "#### ", "#    "))
        expected = [
            " ".join(fleet_tui_map._FONT[letter][index] for letter in "FLEET").rstrip()
            for index in range(3)
        ]
        painted = [
            "".join("#" if char == "\u2588" else " " for char in row).rstrip()
            for row in block_rows
        ]
        self.assertEqual(painted, expected, frame.plain)
        # The F is the first letter: its five columns are the F glyph exactly.
        self.assertEqual(painted[0][:5], "#####")
        self.assertEqual(painted[1][:5], "#### ")
        self.assertEqual(painted[2][:5], "#    ")
        # The nodes, top to bottom.
        self.assertIn("you", frame.plain)
        self.assertIn("queue", frame.plain)
        for name in ("vivobook", "worker1", "oracle-main"):
            self.assertIn(name, frame.plain)
        # Online dot, offline dot, cpu sparkline.
        self.assertIn("\u25cf", frame.plain, "no online dot")
        self.assertIn("\u25cb", frame.plain, "no offline dot")
        bars = set(fleet_tui_map.SPARK_BARS)
        self.assertTrue(bars & set(frame.plain), "no cpu sparkline cell")

    def test_provider_boxes_are_rounded_and_brand_coloured(self):
        frame = fleet_tui_map.render_map(
            _state(), width=80, height=24, histories=_histories()
        )
        for mark, key in (
            ("\u25c6 mistral", "mistral"),   # ◆ mistral
            ("\u2726 gemini", "gemini"),     # ✦ gemini
            ("\u2733 claude", "claude"),     # ✳ claude
        ):
            self.assertIn(mark, frame.plain)
        colours = {span[3] for span in frame.spans}
        for key, colour in (
            ("mistral", "#ff7000"),
            ("gemini", "#4285f4"),
            ("claude", "#d97757"),
        ):
            self.assertEqual(fleet_tui_map.PROVIDER_COLORS[key], colour)
            self.assertIn(colour, colours, "%s badge is not %s" % (key, colour))
        # Rounded corners on the provider row, square corners on the nodes.
        self.assertIn("\u256d", frame.plain)   # ╭
        self.assertIn("\u256f", frame.plain)   # ╯
        self.assertIn("\u250c", frame.plain)   # ┌
        # The colour spans line up with the text they paint.
        for row, start, end, _colour in frame.spans:
            self.assertLessEqual(end, len(frame.lines[row]))

    def test_fits_80x24_and_the_termux_and_desktop_viewports(self):
        state = _state()
        histories = _histories()
        for width, height in ((80, 24), (60, 24), (72, 24), (100, 30), (140, 44)):
            with self.subTest(size="%dx%d" % (width, height)):
                frame = fleet_tui_map.render_map(
                    state, width=width, height=height, histories=histories
                )
                _assert_fits(self, frame, width, height)
                # The title and the whole topology survive every viewport.
                self.assertTrue(_title_rows(frame), "no block title")
                for token in ("you", "queue"):
                    self.assertIn(token, frame.plain)
                for name in ("vivobook", "worker1"):
                    self.assertIn(name, frame.plain)
                # 80 columns show the full third name; a 60-column phone may
                # clip it, but the box is always there.
                self.assertIn("claude", frame.plain)
                self.assertIn("mistral", frame.plain)
                self.assertIn("gemini", frame.plain)

    def test_sixty_columns_still_shows_three_machines_and_three_providers(self):
        frame = fleet_tui_map.render_map(
            _state(), width=60, height=24, histories=_histories()
        )
        self.assertIn("vivobook", frame.plain)
        self.assertIn("worker1", frame.plain)
        # you + queue + three machine boxes are square, three providers round.
        self.assertEqual(frame.plain.count("\u250c"), 5, "not three machine boxes")
        self.assertEqual(frame.plain.count("\u256d"), 3, "not three provider boxes")

    def test_ascii_only_is_pure_ascii_and_still_fits(self):
        frame = fleet_tui_map.render_map(
            _state(), width=80, height=24, histories=_histories(), ascii_only=True
        )
        _assert_fits(self, frame, 80, 24)
        for char in frame.plain:
            self.assertLess(ord(char), 128, "non-ASCII %r in ascii mode" % (char,))
        self.assertTrue(_title_rows(frame, block="#"), "no ascii block title")
        self.assertIn("* mistral", frame.plain)
        self.assertIn("+ gemini", frame.plain)
        self.assertIn("x claude", frame.plain)

    def test_running_task_dots_move_with_the_frame(self):
        state = _state()
        histories = _histories()
        frames = [
            fleet_tui_map.render_map(
                state, width=80, height=24, frame=frame, histories=histories
            )
            for frame in range(6)
        ]
        for frame in frames:
            self.assertTrue(frame.dots, "a running task draws no dot")
            for row, column in frame.dots:
                self.assertLess(row, frame.height)
                self.assertLess(column, len(frame.lines[row]),
                                "the dot sits past the end of its line")
        placed = {frame.dots for frame in frames}
        self.assertGreaterEqual(
            len(placed), 4, "the dots barely moved: %s" % (sorted(placed),)
        )
        # Each dot sits on a cell the edges actually use (it replaced a glyph).
        self.assertNotEqual(frames[0].lines, frames[1].lines)

    def test_the_dot_never_walks_backwards_on_a_right_to_left_edge(self):
        center = 40
        cases = [
            # vivobook is left of centre: the branch edge runs right to left.
            ("vivobook", "vibe", "the branch edge"),
            # worker1 sits on the trunk column and mistral left of it: the
            # merge edge runs right to left.
            ("worker1", "vibe", "the merge edge"),
        ]
        for runner, provider, label in cases:
            with self.subTest(edge=label):
                state = fleet_tui_map.build_map_state(
                    [_running_task("t-1", runner, provider)], _runners(), now=200.0
                )
                cells = _dot_walk(state)
                rows = [row for row, _column in cells]
                # you -> queue (two vertical cells), the branch row, the merge
                # row: four distinct rows, always in this order.
                self.assertEqual(len(set(rows)), 4, cells)
                branch_row, merge_row = rows[2], rows[-1]
                branch = [column for row, column in cells if row == branch_row]
                merge = [column for row, column in cells if row == merge_row]
                self.assertEqual(branch[0], center, "the dot starts at the trunk")
                self.assertEqual(merge[0], branch[-1],
                                 "the dot must drop through its machine")
                for name, columns in (("branch", branch), ("merge", merge)):
                    steps = [later - earlier
                             for earlier, later in zip(columns, columns[1:])]
                    self.assertTrue(
                        all(step < 0 for step in steps),
                        "%s (%s) walked backwards: %s" % (label, name, columns),
                    )

    def test_online_and_offline_dots_keep_their_own_colours(self):
        frame = fleet_tui_map.render_map(
            _state(), width=80, height=24, histories=_histories()
        )
        by_colour = {}
        for row, start, end, colour in frame.spans:
            by_colour.setdefault(colour, []).append((row, start, end))
        online = by_colour.get(fleet_tui_map.MAP_COLORS["online"], [])
        # #64748b is also the hint colour: keep only the machine's own dot cell.
        offline = [
            span for span in by_colour.get(fleet_tui_map.MAP_COLORS["offline"], [])
            if frame.lines[span[0]][span[1]] == "\u25cb"
        ]
        # Two machines are online, one is not: one dot span each, in its colour.
        self.assertEqual(len(online), 2, online)
        self.assertEqual(len(offline), 1, offline)
        self.assertEqual(len({start for _row, start, _end in online}), 2,
                         "the two online dots share a column")
        for row, start, end in online:
            self.assertEqual(end - start, 1)
            self.assertEqual(frame.lines[row][start], "\u25cf")
        for row, start, end in offline:
            self.assertEqual(end - start, 1)
            self.assertEqual(frame.lines[row][start], "\u25cb")
        # The queue's own dots are painted in the queue colour, not the
        # machine colours, so the two rows can never blur together.
        queue_spans = by_colour.get(fleet_tui_map.MAP_COLORS["queue"], [])
        self.assertTrue(queue_spans, "the queue box is not queue-coloured")
        queue_rows = {row for row, _start, _end in queue_spans}
        self.assertFalse(
            queue_rows & {row for row, _start, _end in online},
            "the queue box and the machine boxes share a row",
        )

    def test_a_second_machine_row_leaves_no_orphan_merge_connector(self):
        runners = [{"runner": "r%d" % index, "online": True} for index in range(4)]
        state = fleet_tui_map.build_map_state([], runners, now=200.0)
        # Wide enough that a first-row machine column is not also a provider
        # column: that is where an orphan connector would show.
        frame = fleet_tui_map.render_map(state, width=140, height=44)
        _assert_fits(self, frame, 140, 44)
        lines = list(frame.lines)
        provider_row = next(
            index for index, line in enumerate(lines) if "\u256d" in line
        )
        merge_line = lines[provider_row - 1]
        # Only the one machine on the last row sits above the merge line: the
        # three on the first row must not leave a connector dangling below.
        self.assertEqual(merge_line.count("\u2534"), 1, merge_line)

    def test_ascii_only_never_emits_a_unicode_ellipsis(self):
        runners = [
            {"runner": "a-very-long-machine-name", "online": True},
            {"runner": "another-long-machine-name", "online": False},
        ]
        state = fleet_tui_map.build_map_state(
            [_running_task("t-1", "a-very-long-machine-name", "vibe")],
            runners,
            now=200.0,
        )
        clipped = False
        for width in (24, 30, 40, 60):
            with self.subTest(width=width):
                frame = fleet_tui_map.render_map(
                    state, width=width, height=24, ascii_only=True
                )
                _assert_fits(self, frame, width, 24)
                self.assertNotIn("\u2026", frame.plain, "a unicode ellipsis in ascii mode")
                for char in frame.plain:
                    self.assertLess(ord(char), 128, "non-ASCII %r" % (char,))
                clipped = clipped or "~" in frame.plain
        self.assertTrue(clipped, "no ASCII clip marker at any narrow width")

    def test_idle_edges_are_static(self):
        idle = fleet_tui_map.build_map_state(
            [{"id": "t-q", "project": "agent-orchestrator", "status": "queued"}],
            _runners(),
            now=200.0,
        )
        histories = _histories()
        frames = [
            fleet_tui_map.render_map(
                idle, width=80, height=24, frame=frame, histories=histories
            )
            for frame in (0, 1, 7)
        ]
        for frame in frames:
            self.assertEqual(frame.dots, (), "an idle map draws a dot")
        self.assertEqual(frames[0].lines, frames[1].lines)
        self.assertEqual(frames[1].lines, frames[2].lines)

    def test_queue_box_shows_the_counts_only_when_non_zero(self):
        busy = fleet_tui_map.render_map(
            _state(), width=80, height=24, histories=_histories()
        )
        self.assertIn("2 running", busy.plain)
        self.assertIn("1 queued", busy.plain)
        quiet = fleet_tui_map.render_map(
            fleet_tui_map.build_map_state([], _runners(), now=200.0),
            width=80,
            height=24,
        )
        self.assertIn("idle", quiet.plain)
        self.assertNotIn("running", quiet.plain)

    def test_empty_state_and_one_to_five_runners(self):
        frame = fleet_tui_map.render_map({}, width=80, height=24)
        _assert_fits(self, frame, 80, 24)
        self.assertIn("queue", frame.plain)
        for count in (1, 2, 3, 4, 5):
            with self.subTest(runners=count):
                runners = [
                    {"runner": "r%d" % index, "online": index % 2 == 0,
                     "paused": False, "load1": 0.5, "cpu_count": 2}
                    for index in range(count)
                ]
                state = fleet_tui_map.build_map_state([], runners, now=200.0)
                frame = fleet_tui_map.render_map(
                    state, width=80, height=24, histories=_histories()
                )
                _assert_fits(self, frame, 80, 24)
                self.assertIn("mistral", frame.plain)
                for index in range(count):
                    self.assertIn("r%d" % index, frame.plain)

    def test_machines_that_do_not_fit_are_counted_in_the_hint(self):
        runners = [
            {"runner": "r%d" % index, "online": True, "paused": False}
            for index in range(6)
        ]
        state = fleet_tui_map.build_map_state([], runners, now=200.0)
        frame = fleet_tui_map.render_map(state, width=80, height=20)
        _assert_fits(self, frame, 80, 20)
        self.assertIn("+3 more", frame.plain)

    def test_paused_machine_reads_offline(self):
        runners = [{"runner": "paused-box", "online": True, "paused": True}]
        state = fleet_tui_map.build_map_state([], runners, now=200.0)
        frame = fleet_tui_map.render_map(state, width=80, height=24)
        self.assertIn("paused-box", frame.plain)
        self.assertIn("\u25cb", frame.plain)      # ○, not ●
        self.assertNotIn("\u25cf", frame.plain)

    def test_splash_hint_replaces_the_close_hint(self):
        state = _state()
        state["hint"] = "any key: skip"
        frame = fleet_tui_map.render_map(state, width=80, height=24)
        self.assertIn("any key: skip", frame.plain)
        self.assertNotIn("g/esc: close", frame.plain)


class TestSparkHistory(unittest.TestCase):
    def test_empty_history_is_one_flat_baseline_cell(self):
        history = fleet_tui_map.SparkHistory()
        self.assertEqual(history.bars(), fleet_tui_map.SPARK_BARS[0])
        self.assertEqual(len(history.bars()), 1)

    def test_single_sample_is_one_cell_at_its_level(self):
        history = fleet_tui_map.SparkHistory()
        history.push(1.0)
        self.assertEqual(history.bars(), fleet_tui_map.SPARK_BARS[-1])
        self.assertEqual(len(history.bars()), 1)

    def test_levels_rise_and_fall_with_the_values(self):
        history = fleet_tui_map.SparkHistory()
        for value in (0.0, 0.5, 1.0):
            history.push(value)
        levels = [fleet_tui_map.SPARK_BARS.index(cell) for cell in history.bars()]
        self.assertEqual(levels[0], 0)
        self.assertEqual(levels[-1], len(fleet_tui_map.SPARK_BARS) - 1)
        self.assertEqual(levels, sorted(levels))

    def test_rolling_window_keeps_the_newest_samples(self):
        history = fleet_tui_map.SparkHistory(size=3)
        for value in (0.0, 0.1, 0.2, 0.3, 1.0):
            history.push(value)
        self.assertEqual(len(history.values), 3)
        self.assertEqual(history.values, [0.2, 0.3, 1.0])
        self.assertEqual(len(history.bars()), 3)
        third = int(round(0.3 * (len(fleet_tui_map.SPARK_BARS) - 1)))
        self.assertEqual(history.bars(width=2),
                         fleet_tui_map.SPARK_BARS[third]
                         + fleet_tui_map.SPARK_BARS[-1])

    def test_out_of_range_and_nan_never_raise_never_blank(self):
        history = fleet_tui_map.SparkHistory()
        for bad in (None, "x", float("nan"), float("inf"), float("-inf"),
                    True, False, [], {}, object()):
            self.assertIsNone(history.push(bad), "accepted %r" % (bad,))
        self.assertEqual(history.values, [])
        self.assertEqual(history.bars(), fleet_tui_map.SPARK_BARS[0])
        # Clamped, not rejected: a spike over 100% still paints the top bar.
        self.assertEqual(history.push(4.5), 1.0)
        self.assertEqual(history.push(-2), 0.0)
        self.assertEqual(history.bars(), fleet_tui_map.SPARK_BARS[-1]
                         + fleet_tui_map.SPARK_BARS[0])
        self.assertEqual(history.push_percent(50), 0.5)
        half = int(round(0.5 * (len(fleet_tui_map.SPARK_BARS) - 1)))
        self.assertEqual(history.bars()[-1], fleet_tui_map.SPARK_BARS[half])

    def test_bad_size_falls_back_to_eight(self):
        for size in (0, -3, None, "x"):
            self.assertEqual(fleet_tui_map.SparkHistory(size=size).size, 8)

    def test_ascii_bars_are_ascii(self):
        history = fleet_tui_map.SparkHistory()
        for value in (0.0, 0.5, 1.0):
            history.push(value)
        bars = history.bars(ascii_only=True)
        self.assertEqual(len(bars), 3)
        for char in bars:
            self.assertIn(char, fleet_tui_map.SPARK_BARS_ASCII)
            self.assertLess(ord(char), 128)


class TestBuildMapState(unittest.TestCase):
    def test_machines_queue_and_running_tasks(self):
        state = _state()
        names = [machine["name"] for machine in state["machines"]]
        self.assertEqual(names, ["vivobook", "worker1", "oracle-main"])
        self.assertTrue(state["machines"][0]["online"])
        self.assertFalse(state["machines"][2]["online"])
        # load1 / cpu_count, and None when the runner reported nothing.
        self.assertAlmostEqual(state["machines"][0]["cpu"], 0.4)
        self.assertAlmostEqual(state["machines"][1]["cpu"], 0.125)
        self.assertIsNone(state["machines"][2]["cpu"])
        self.assertEqual(state["queue"], {"running": 2, "queued": 1})
        self.assertEqual(len(state["active"]), 2)
        self.assertEqual(
            [(entry["runner"], entry["brand"]) for entry in state["active"]],
            [("vivobook", "mistral"), ("worker1", "claude")],
        )

    def test_provider_brand_mapping(self):
        self.assertEqual(fleet_tui_map.provider_brand("vibe"), "mistral")
        self.assertEqual(fleet_tui_map.provider_brand("mistral"), "mistral")
        # Antigravity runs on Gemini: it belongs in the Gemini box.
        self.assertEqual(fleet_tui_map.provider_brand("antigravity"), "gemini")
        self.assertEqual(fleet_tui_map.provider_brand("Antigravity"), "gemini")
        self.assertEqual(fleet_tui_map.provider_brand("gemini"), "gemini")
        self.assertEqual(fleet_tui_map.provider_brand("Gemini-CLI"), "gemini")
        self.assertEqual(fleet_tui_map.provider_brand("claude"), "claude")
        self.assertEqual(fleet_tui_map.provider_brand("anthropic"), "claude")
        self.assertEqual(fleet_tui_map.provider_brand(None), "mistral")
        self.assertEqual(fleet_tui_map.provider_brand(""), "mistral")

    def test_active_attempts_and_top_level_placement_are_drawn(self):
        tasks = [
            # The explicit in-flight list, without a per-attempt status.
            {"id": "t-a", "status": "running",
             "active_attempts": [{"runner": "vivobook", "provider": "antigravity"}]},
            # No attempt list at all: the placement is on the task.
            {"id": "t-b", "status": "running", "runner": "worker1",
             "provider": "claude"},
            # An empty in-flight list still means "no attempt right now".
            {"id": "t-c", "status": "running", "active_attempts": []},
            # A finished top-level task is not drawn either.
            {"id": "t-d", "status": "applied", "runner": "oracle-main",
             "provider": "claude"},
        ]
        state = fleet_tui_map.build_map_state(tasks, _runners(), now=200.0)
        self.assertEqual(
            [(entry["task_id"], entry["runner"], entry["provider"], entry["brand"])
             for entry in state["active"]],
            [("t-a", "vivobook", "antigravity", "gemini"),
             ("t-b", "worker1", "claude", "claude")],
        )
        frame = fleet_tui_map.render_map(state, width=80, height=24)
        self.assertEqual(len(frame.dots), 2, "both placements must draw a dot")

    def test_a_malformed_health_blob_never_raises(self):
        runners = [
            {"runner": "odd", "online": True, "health": "boom",
             "load1": 2.0, "cpu_count": 4},
            {"runner": "worse", "online": True, "health": ["boom"], "load1": 2.0},
            {"runner": "flat", "online": True, "health": 7},
        ]
        state = fleet_tui_map.build_map_state([], runners, now=200.0)
        self.assertAlmostEqual(state["machines"][0]["cpu"], 0.5)
        self.assertIsNone(state["machines"][1]["cpu"])
        self.assertIsNone(state["machines"][2]["cpu"])
        frame = fleet_tui_map.render_map(state, width=80, height=24)
        _assert_fits(self, frame, 80, 24)

    def test_finished_attempts_and_junk_payloads_are_ignored(self):
        tasks = [
            {"id": "t-done", "status": "running", "attempts": [
                {"runner": "vivobook", "provider": "vibe", "status": "done",
                 "started": 1.0, "ended": 2.0},
            ]},
            {"id": "t-ended", "status": "running", "attempts": [
                {"runner": "vivobook", "provider": "vibe", "status": "launching",
                 "started": 1.0, "ended": 2.0},
            ]},
            {"id": "t-norunner", "status": "running", "attempts": [
                {"provider": "vibe", "status": "launching", "started": 1.0},
            ]},
            {"id": "t-finished", "status": "applied",
             "attempts": [{"runner": "vivobook", "provider": "vibe",
                           "status": "launching", "started": 1.0}]},
            None,
            "junk",
        ]
        state = fleet_tui_map.build_map_state(tasks, [None, "junk"], now=200.0)
        self.assertEqual(state["active"], [])
        self.assertEqual(state["machines"], [])
        # Three tasks are still "running" even though no attempt of theirs is
        # live: the queue counts tasks, the dots follow the live attempts.
        self.assertEqual(state["queue"], {"running": 3, "queued": 0})
        # And the picture still renders on that empty data.
        frame = fleet_tui_map.render_map(state, width=80, height=24)
        _assert_fits(self, frame, 80, 24)
        self.assertIn("no runners", frame.plain)

    def test_providers_are_the_three_brand_boxes_in_order(self):
        state = _state()
        self.assertEqual([entry["key"] for entry in state["providers"]],
                         ["mistral", "gemini", "claude"])
        for entry in state["providers"]:
            self.assertEqual(entry["color"],
                             fleet_tui_map.PROVIDER_COLORS[entry["key"]])
            self.assertEqual(entry["mark"],
                             fleet_tui_map.PROVIDER_MARKS[entry["key"]])


class TestMapFrame(unittest.TestCase):
    def test_segments_cover_each_line_and_keep_the_colours(self):
        frame = fleet_tui_map.render_map(
            _state(), width=80, height=24, histories=_histories()
        )
        rows = frame.segments()
        self.assertEqual(len(rows), frame.height)
        for index, pieces in enumerate(rows):
            self.assertEqual("".join(text for text, _ in pieces),
                             frame.lines[index],
                             "segments %d do not rebuild the line" % (index,))
        colours = {colour for pieces in rows for _text, colour in pieces if colour}
        self.assertIn("#ff7000", colours)

    def test_plain_and_size_helpers(self):
        frame = fleet_tui_map.render_map(_state(), width=80, height=24)
        self.assertEqual(frame.plain.split("\n"), list(frame.lines))
        self.assertLessEqual(frame.width, 80)
        self.assertEqual(frame.height, len(frame.lines))


class TestMapProviderBoxes(unittest.TestCase):
    """The cells a screen needs to lay a real logo over a provider box."""

    def test_every_provider_box_reports_its_badge_cells(self):
        frame = fleet_tui_map.render_map(_state(), width=100, height=40)
        providers = [box for box in frame.boxes if box["kind"] == "provider"]
        self.assertEqual([box["key"] for box in providers],
                         list(fleet_tui_map.PROVIDER_ORDER))
        for box in providers:
            # the rectangle is on the frame, inside the badge row, and the
            # badge it covers is the two cells the mark and the name begin at
            self.assertLess(box["y"], frame.height)
            self.assertLessEqual(box["x"] + box["width"], frame.width)
            self.assertEqual(box["badge_y"], box["y"] + 1)
            self.assertGreaterEqual(box["badge_width"], 1)
            self.assertGreaterEqual(box["badge_height"], 1)
            self.assertLessEqual(
                box["badge_x"] + box["badge_width"], box["x"] + box["width"]
            )
            line = frame.lines[box["badge_y"]]
            self.assertIn(fleet_tui_map.PROVIDER_MARKS[box["key"]],
                          line[box["badge_x"]:box["badge_x"] + 2])
        # the machine boxes and the fixed ones are named too, so a caller can
        # place something over any of them without re-deriving the geometry
        kinds = {box["kind"] for box in frame.boxes}
        self.assertEqual(kinds, {"you", "queue", "machine", "provider"})


class TestReadableMachineNamesOnTheMap(unittest.TestCase):
    """``openclaw-server`` never reaches the picture: the box says ``worker1``."""

    def test_the_host_name_is_drawn_as_the_runner_name(self):
        runners = [{"runner": "openclaw-server", "online": True, "paused": False,
                    "load1": 0.5, "cpu_count": 4, "providers": ["vibe"]}]
        state = fleet_tui_map.build_map_state([], runners, now=1000.0)
        self.assertEqual(state["machines"][0]["name"], "openclaw-server")
        self.assertEqual(state["machines"][0]["display"], "worker1")
        frame = fleet_tui_map.render_map(state, width=100, height=40)
        self.assertNotIn("openclaw-server", frame.plain)
        self.assertIn("worker1", frame.plain)

    def test_oracle_names_fold_onto_the_one_readable_name(self):
        runners = [{"runner": "oracle-worker-1", "online": False,
                    "paused": False, "providers": ["vibe"]},
                   {"runner": "oracle-main-fleet", "online": True,
                    "paused": False, "providers": ["claude"]}]
        state = fleet_tui_map.build_map_state([], runners, now=1000.0)
        self.assertEqual([machine["display"] for machine in state["machines"]],
                         ["worker1", "oracle-main"])
        # a custom runner name is preserved, never rewritten
        state = fleet_tui_map.build_map_state(
            [], [{"runner": "mini-mac", "online": True, "paused": False}],
            now=1000.0)
        self.assertEqual(state["machines"][0]["display"], "mini-mac")


class TestMapRunningAgents(unittest.TestCase):
    """The map reports the same one-line agent view the dashboard shows."""

    def test_a_running_agent_is_one_compact_line(self):
        task = _running_task("t1", "worker1", "vibe")
        task["short_name"] = "panel-wrap"
        task["ai"] = {"worker": {"provider": "vibe",
                                 "model": "mistral-large-4-0"}}
        for attempt in task["attempts"]:
            attempt["started"] = 990.0
        state = fleet_tui_map.build_map_state([task], _runners(), now=1000.0)
        frame = fleet_tui_map.render_map(state, width=100, height=40)
        self.assertEqual(len(frame.running), 1)
        line = frame.running[0]
        self.assertIn("mistral-large-4-0", line)
        self.assertIn("worker", line)
        self.assertIn("@worker1", line)
        self.assertIn("panel-wrap", line)
        self.assertIn("writing", line)
        self.assertIn("10s", line)
        self.assertNotIn("\n", line)

    def test_a_review_agent_says_reviewing(self):
        task = _running_task("t1", "vivobook", "claude", kind="review")
        task["short_name"] = "critic pass"
        for attempt in task["attempts"]:
            attempt["started"] = 940.0
        state = fleet_tui_map.build_map_state([task], _runners(), now=1000.0)
        frame = fleet_tui_map.render_map(state, width=100, height=40)
        self.assertIn("reviewing", frame.running[0])
        self.assertIn("critic pass", frame.running[0])
        self.assertIn("1m00s", frame.running[0])

    def test_no_running_agent_means_no_lines(self):
        frame = fleet_tui_map.render_map(_state(tasks=[]), width=80, height=24)
        self.assertEqual(frame.running, ())


if __name__ == "__main__":
    unittest.main()
