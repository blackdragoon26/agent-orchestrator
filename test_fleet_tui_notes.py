#!/usr/bin/env python3
"""The notes screen (``n``): one cockpit note per scope, viewed and edited.

Everything here is driven through real Textual pilots (the same fakes and the
same helpers as ``test_fleet_tui``).  The calls of ``fleet_cockpit_client``
(``list_notes``/``get_notes``/``put_notes``) run in worker threads, so each test
can hold one of them open with an ``asyncio.Event`` and let it answer late: the
screen must keep working while a call is in flight, and an answer that lands
after the person has moved on must never paint over the scope now on screen.
"""

import asyncio
import shutil
import tempfile
import unittest

# test_fleet_tui goes first: without Textual it puts stand-ins in place.
from test_fleet_tui import (
    HAVE_TEXTUAL,
    _FakeClient,
    _painted_text,
    _until,
    _widget_plain,
)
import fleet_tui


class _NotesCockpit:
    """A cockpit that serves notes and can hold open or fail any of its calls.

    ``notes`` maps a scope to ``{"content", "suggestions"}``; ``scopes``
    replaces the ``list_notes()`` answer outright (a server that omits a scope,
    for instance).  ``*_gate`` is an ``asyncio.Event`` the call blocks on inside
    its worker thread -- ``loop`` has to hold the running loop for that.
    """

    def __init__(self, notes=None, scopes=None):
        self.notes = {str(scope): {"content": str(doc.get("content") or ""),
                                   "suggestions": list(doc.get("suggestions") or [])}
                      for scope, doc in (notes or {}).items()}
        self.scopes = scopes
        self.calls = []
        self.list_error = None
        self.list_gate = None
        self.get_errors = {}
        self.get_gates = {}
        self.put_errors = {}
        self.put_gate = None
        self.put_replies = {}
        self.loop = None

    # -- plumbing ---------------------------------------------------------
    def _record(self, name, args):
        self.calls.append((name, args))

    def _wait(self, gate):
        """Block this (worker) thread until the test sets ``gate``."""
        if gate is None or self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(gate.wait(), self.loop).result(
                timeout=10.0)
        except Exception:
            pass

    def names(self, name):
        return [args for called, args in self.calls if called == name]

    def release_all(self):
        gates = [self.list_gate, self.put_gate] + list(self.get_gates.values())
        for gate in gates:
            if gate is not None:
                try:
                    gate.set()
                except Exception:
                    pass

    # -- the three note calls --------------------------------------------
    def list_notes(self):
        self._record("list_notes", ())
        self._wait(self.list_gate)
        if self.list_error is not None:
            raise self.list_error
        if self.scopes is not None:
            return [dict(entry) for entry in self.scopes]
        ordered = [scope for scope in self.notes if scope == "global"]
        ordered += [scope for scope in self.notes if scope != "global"]
        return [{"scope": scope,
                 "content_len": len(self.notes[scope]["content"]),
                 "has_content": bool(self.notes[scope]["content"]),
                 "pending_suggestions": len(self.notes[scope]["suggestions"])}
                for scope in ordered]

    def get_notes(self, scope):
        scope = str(scope)
        self._record("get_notes", (scope,))
        self._wait(self.get_gates.get(scope))
        error = self.get_errors.get(scope)
        if error is not None:
            raise error
        doc = self.notes.setdefault(scope, {"content": "", "suggestions": []})
        return {"scope": scope,
                "content": doc["content"],
                "suggestions": [dict(item) for item in doc["suggestions"]]}

    def put_notes(self, scope, content):
        scope = str(scope)
        self._record("put_notes", (scope, content))
        self._wait(self.put_gate)
        error = self.put_errors.get(scope)
        if error is not None:
            raise error
        doc = self.notes.setdefault(scope, {"content": "", "suggestions": []})
        doc["content"] = str(content)
        reply = self.put_replies.get(scope)
        if callable(reply):
            return reply(content)
        return {"scope": scope, "content": str(content)}


def _notes_error(message="notes are down"):
    return fleet_tui.CockpitError(500, message)


@unittest.skipUnless(HAVE_TEXTUAL, "textual is not installed")
class _NotesCase(unittest.TestCase):
    """Shared machinery: a hermetic dashboard with a notes cockpit on it."""

    def _app(self, cockpit, project="all", **kwargs):
        cache_dir = tempfile.mkdtemp(prefix="notes-tui-cache-")
        self.addCleanup(shutil.rmtree, cache_dir, True)
        if cockpit is not None:
            cockpit.loop = None
            self.addCleanup(cockpit.release_all)
        return fleet_tui.FleetTuiApp(
            client=_FakeClient(),
            projects_file="/tmp/projects.json",
            refresh=60.0,
            clock=lambda: 2000.0,
            cache_dir=cache_dir,
            cockpit_client=cockpit,
            project=project,
            **kwargs
        )

    async def _bind_loop(self, cockpit):
        cockpit.loop = asyncio.get_running_loop()

    async def _open(self, pilot, app):
        """Press ``n`` and return the notes screen it pushed (or ``None``)."""
        await pilot.press("n")
        await _until(pilot, lambda: isinstance(app.screen, fleet_tui.NotesScreen))
        screen = app.screen
        return screen if isinstance(screen, fleet_tui.NotesScreen) else None

    async def _loaded(self, pilot, screen, scope, timeout=5.0):
        return await _until(
            pilot,
            lambda: screen._loaded_scope == scope and screen._scope == scope,
            timeout=timeout,
        )

    @staticmethod
    def _editor_text(screen):
        return str(screen.query_one("#notes-editor").text or "")

    @staticmethod
    def _status(screen):
        return _widget_plain(screen.query_one("#notes-status"))

    @staticmethod
    def _labels(screen):
        return [screen._scope_label(entry) for entry in screen._scopes]

    @staticmethod
    def _button_for(screen, scope):
        for btn_id, name in screen._scope_by_btn_id.items():
            if name == scope:
                return screen.query_one("#" + btn_id)
        return None


class TestNotesRowModel(unittest.TestCase):
    """The pure half of the row: the labels and the normalized scope list.

    No widgets are touched, so this runs on a python without Textual too (the
    pilot tests below then skip), and every rule the row leans on is still
    checked there: ``global`` leads, a real entry keeps its count, a long name
    is cut before its badge.
    """

    @staticmethod
    def _screen(cockpit, initial_scope="global", ascii_only=False):
        return fleet_tui.NotesScreen(cockpit, initial_scope=initial_scope,
                                     ascii_only=ascii_only)

    def test_a_long_name_is_truncated_before_its_badge(self):
        screen = self._screen(_NotesCockpit())
        name = "a-very-long-project-name-here-ok"
        label = screen._scope_label({"scope": name, "pending_suggestions": 3})
        self.assertTrue(label.endswith(" (3)"), label)
        self.assertNotIn(name, label)
        self.assertLessEqual(len(label), 20 + len(" (3)"), label)

    def test_ascii_only_cuts_with_three_dots(self):
        screen = self._screen(_NotesCockpit(), ascii_only=True)
        label = screen._scope_label({"scope": "x" * 30, "pending_suggestions": 0})
        self.assertTrue(label.endswith("..."), label)
        self.assertEqual(len(label), 20)

    def test_the_global_label_is_capitalised_and_keeps_its_badge(self):
        screen = self._screen(_NotesCockpit())
        self.assertEqual(screen._scope_label({"scope": "global"}), "Global")
        self.assertEqual(
            screen._scope_label({"scope": "global", "pending_suggestions": 2}),
            "Global (2)",
        )
        self.assertEqual(screen._scope_label({"scope": "alpha"}), "alpha")

    def test_the_listing_keeps_the_real_global_entry_and_its_count(self):
        cockpit = _NotesCockpit(
            {"global": {"content": "", "suggestions": [{"id": "s1"}]},
             "alpha": {"content": "a"}}
        )
        screen = self._screen(cockpit, initial_scope="alpha")
        scopes = asyncio.run(screen._fetch_scopes())
        self.assertEqual([entry["scope"] for entry in scopes], ["global", "alpha"])
        self.assertEqual(scopes[0]["pending_suggestions"], 1)

    def test_a_listing_without_global_gets_a_zero_count_global_first(self):
        cockpit = _NotesCockpit(
            {"alpha": {"content": "a"}},
            scopes=[{"scope": "alpha", "content_len": 1, "has_content": True,
                     "pending_suggestions": 0}],
        )
        screen = self._screen(cockpit)
        scopes = asyncio.run(screen._fetch_scopes())
        self.assertEqual(scopes[0], {"scope": "global", "pending_suggestions": 0})
        self.assertEqual([entry["scope"] for entry in scopes], ["global", "alpha"])

    def test_a_listing_failure_keeps_global_and_the_initial_scope(self):
        cockpit = _NotesCockpit({})
        cockpit.list_error = _notes_error("list failed")
        screen = self._screen(cockpit, initial_scope="alpha")
        scopes = asyncio.run(screen._fetch_scopes())
        self.assertEqual([entry["scope"] for entry in scopes], ["global", "alpha"])
        self.assertIn("could not list notes", screen._list_error)


class TestNotesOpenSaveClose(_NotesCase):
    """``n`` opens the notes, the editor edits them, save and escape work."""

    def test_n_opens_on_the_selected_project(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"},
                                     "alpha": {"content": "alpha note"}})
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                # the footer offers the key only when there is a cockpit
                self.assertIn("n: notes", _widget_plain(app.query_one("#footer")))
                screen = await self._open(pilot, app)
                self.assertIsNotNone(screen)
                self.assertEqual(screen._initial_scope, "alpha")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                self.assertEqual(self._editor_text(screen), "alpha note")
                self.assertFalse(screen.query_one("#notes-editor").read_only)
                # the row leads with global and carries the project second
                self.assertEqual([entry["scope"] for entry in screen._scopes][:2],
                                 ["global", "alpha"])

        asyncio.run(_run())

    def test_n_on_every_project_opens_the_global_scope(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"}})
            app = self._app(cockpit, project="all")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertIsNotNone(screen)
                self.assertEqual(screen._initial_scope, "global")
                self.assertTrue(await self._loaded(pilot, screen, "global"))

        asyncio.run(_run())

    def test_n_without_a_cockpit_says_so_and_pushes_nothing(self):
        async def _run():
            app = self._app(None)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                self.assertNotIn("n: notes", _widget_plain(app.query_one("#footer")))
                await pilot.press("n")
                await pilot.pause(0.1)
                self.assertNotIsInstance(app.screen, fleet_tui.NotesScreen)
                self.assertIn("cockpit not configured",
                              _widget_plain(app.query_one("#status")))

        asyncio.run(_run())

    def test_ctrl_s_saves_the_edited_note(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "old text"}})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "new text"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in self._status(screen))
                )
                self.assertEqual(cockpit.names("put_notes"), [("global", "new text")])
                self.assertEqual(cockpit.notes["global"]["content"], "new text")
                self.assertEqual(screen._saved_text, "new text")

        asyncio.run(_run())

    def test_the_save_button_saves_the_edited_note(self):
        async def _run():
            cockpit = _NotesCockpit({"alpha": {"content": ""}})
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                await pilot.click("#notes-editor")
                screen.query_one("#notes-editor").text = "typed by hand"
                await pilot.click("#notes-save")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: cockpit.names("put_notes")
                        == [("alpha", "typed by hand")],
                    )
                )
                self.assertEqual(cockpit.notes["alpha"]["content"], "typed by hand")

        asyncio.run(_run())

    def test_escape_closes_the_screen(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "note"}})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NotesScreen),
                    )
                )

        asyncio.run(_run())

    def test_escape_closes_the_screen_while_list_notes_is_blocked(self):
        """The mount must not await the client: ``escape`` stays live."""

        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "note"}})
            cockpit.list_gate = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertIsNotNone(screen)
                # the call is in flight, still blocked in its worker thread
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("list_notes")))
                )
                self.assertFalse(cockpit.list_gate.is_set())
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NotesScreen),
                        timeout=2.0,
                    ),
                    "escape must close the screen while list_notes is blocked",
                )
                # the answer lands on a screen that is gone: nothing paints
                cockpit.list_gate.set()
                await pilot.pause(0.2)
                self.assertNotIn("notes", str(app.screen.__class__.__name__).lower())

        asyncio.run(_run())


class TestNotesScopeRow(_NotesCase):
    """The scope row: ``global`` first, its badge kept, the fallback row."""

    def test_a_listing_without_global_still_shows_global_first(self):
        async def _run():
            cockpit = _NotesCockpit(
                {"alpha": {"content": "alpha note"}},
                scopes=[{"scope": "alpha", "content_len": 10, "has_content": True,
                         "pending_suggestions": 0}],
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual([entry["scope"] for entry in screen._scopes],
                                 ["global", "alpha"])
                self.assertEqual(screen._scope_by_btn_id.get("notes-scope-0"), "global")
                self.assertEqual(self._labels(screen)[0], "Global")
                self.assertIn("Global", _painted_text(app))

        asyncio.run(_run())

    def test_the_global_pending_count_shows_as_a_badge(self):
        async def _run():
            cockpit = _NotesCockpit(
                {"global": {"content": "fleet note",
                            "suggestions": [{"id": "s1"}, {"id": "s2"}]}}
            )
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._labels(screen)[0], "Global (2)")
                self.assertIn("Global (2)", _painted_text(app))

        asyncio.run(_run())

    def test_a_listing_failure_keeps_global_and_the_initial_scope(self):
        async def _run():
            cockpit = _NotesCockpit(
                {"alpha": {"content": "alpha note",
                           "suggestions": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}]}}
            )
            cockpit.list_error = _notes_error("list failed")
            app = self._app(cockpit, project="alpha")
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                self.assertEqual([entry["scope"] for entry in screen._scopes],
                                 ["global", "alpha"])
                # the note itself loaded, and its badge came from get_notes
                self.assertEqual(self._editor_text(screen), "alpha note")
                self.assertEqual(self._labels(screen)[1], "alpha (3)")
                self.assertIn("could not list notes", self._status(screen))

        asyncio.run(_run())


class TestNotesRowAtEightyColumns(_NotesCase):
    """Ten-plus scopes on an 80-column terminal: every label stays readable."""

    @staticmethod
    def _many_scopes():
        names = ["proj-%02d" % index for index in range(10)]
        names += ["foo.bar", "foo-bar", "a-very-long-project-name-here-ok"]
        return names

    def test_ctrl_right_reaches_the_last_scope_and_its_badge(self):
        async def _run():
            names = self._many_scopes()
            notes = {name: {"content": name} for name in names}
            notes["global"] = {"content": "fleet note"}
            notes["proj-03"]["suggestions"] = [{"id": "s1"}, {"id": "s2"}]
            cockpit = _NotesCockpit(notes)
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                row = screen.query_one("#notes-scopes")
                self.assertIsInstance(row, fleet_tui.HorizontalScroll)
                self.assertEqual(len(list(screen.query(".notes-scope"))),
                                 len(names) + 1)
                # proj-03 keeps its badge on the row
                self.assertTrue(
                    await _until(pilot, lambda: "proj-03 (2)" in _painted_text(app)),
                    _painted_text(app),
                )
                # three rights reach proj-03 and its note
                for _ in range(4):
                    await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "proj-03"))
                self.assertEqual(self._editor_text(screen), "proj-03")
                self.assertIn("proj-03 (2)", self._labels(screen))
                # on to the last scope: the row scrolls it into view
                for _ in range(len(names) - 4):
                    await pilot.press("ctrl+right")
                last = names[-1]
                self.assertTrue(await self._loaded(pilot, screen, last))
                self.assertEqual(self._editor_text(screen), last)
                last_label = screen._scope_label(
                    {"scope": last, "pending_suggestions": 0})
                self.assertTrue(
                    await _until(pilot, lambda: last_label in _painted_text(app)),
                    _painted_text(app),
                )
                self.assertLessEqual(len(_painted_text(app).splitlines()[0]), 80)

        asyncio.run(_run())

    def test_a_long_name_is_truncated_before_its_badge(self):
        async def _run():
            long_name = "a-very-long-project-name-here-ok"
            cockpit = _NotesCockpit(
                {"global": {"content": ""},
                 long_name: {"content": "long note", "suggestions": [{"id": "s1"}]}}
            )
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                entry = [item for item in screen._scopes
                         if item["scope"] == long_name][0]
                label = screen._scope_label(entry)
                self.assertTrue(label.endswith(" (1)"), label)
                # the name was cut, never the badge
                self.assertNotIn(long_name, label)
                self.assertLessEqual(len(label), 20 + len(" (1)"), label)
                painted = _painted_text(app)
                self.assertIn(label, painted)
                self.assertNotIn(long_name, painted)

        asyncio.run(_run())

    def test_dotted_and_dashed_names_render_and_switch_without_collisions(self):
        async def _run():
            cockpit = _NotesCockpit(
                {"global": {"content": ""},
                 "foo.bar": {"content": "dotted note"},
                 "foo-bar": {"content": "dashed note"}}
            )
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(len(list(screen.query(".notes-scope"))), 3)
                painted = _painted_text(app)
                self.assertIn("foo.bar", painted)
                self.assertIn("foo-bar", painted)
                await pilot.click("#notes-scope-1")
                self.assertTrue(await self._loaded(pilot, screen, "foo.bar"))
                self.assertEqual(self._editor_text(screen), "dotted note")
                await pilot.click("#notes-scope-2")
                self.assertTrue(await self._loaded(pilot, screen, "foo-bar"))
                self.assertEqual(self._editor_text(screen), "dashed note")
                self.assertEqual(len(list(screen.query(".notes-scope"))), 3)

        asyncio.run(_run())


class TestNotesErrorSafety(_NotesCase):
    """A failing read or write leaves the editor honest and save blocked."""

    def test_an_initial_read_failure_leaves_the_editor_empty(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "note"}})
            cockpit.get_errors["global"] = _notes_error("no notes for you")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(
                    await _until(pilot, lambda: "could not load" in self._status(screen))
                )
                self.assertIsNone(screen._loaded_scope)
                self.assertEqual(self._editor_text(screen), "")
                self.assertTrue(screen.query_one("#notes-editor").read_only)
                # nothing loaded, so ``ctrl+s`` refuses to write anything
                await pilot.press("ctrl+s")
                await pilot.pause(0.1)
                self.assertEqual(cockpit.names("put_notes"), [])
                self.assertIn("nothing loaded", self._status(screen))

        asyncio.run(_run())

    def test_switching_to_a_failing_scope_clears_it_and_blocks_save(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"},
                                     "alpha": {"content": "alpha note"}})
            cockpit.get_errors["alpha"] = _notes_error("alpha is broken")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "fleet note")
                await pilot.press("ctrl+right")
                self.assertTrue(
                    await _until(pilot, lambda: "could not load alpha"
                                 in self._status(screen))
                )
                self.assertEqual(screen._scope, "alpha")
                self.assertIsNone(screen._loaded_scope)
                self.assertEqual(self._editor_text(screen), "")
                self.assertTrue(screen.query_one("#notes-editor").read_only)
                button = self._button_for(screen, "alpha")
                self.assertTrue(button.has_class("active"))
                self.assertFalse(self._button_for(screen, "global").has_class("active"))
                await pilot.press("ctrl+s")
                await pilot.pause(0.1)
                self.assertEqual(cockpit.names("put_notes"), [])

        asyncio.run(_run())

    def test_a_failed_save_keeps_the_typed_text(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "old"}})
            cockpit.put_errors["global"] = _notes_error("disk is full")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "precious text"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: "could not save" in self._status(screen))
                )
                self.assertEqual(self._editor_text(screen), "precious text")
                self.assertEqual(screen._saved_text, "old")
                self.assertEqual(cockpit.notes["global"]["content"], "old")

        asyncio.run(_run())

    def test_a_failed_save_never_overwrites_a_newer_draft(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": ""},
                                     "alpha": {"content": ""}})
            cockpit.put_gate = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "first attempt"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("put_notes")))
                )
                # leave the scope while the save is still stuck in its thread
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                self.assertEqual(screen._drafts.get("global"), "first attempt")
                await pilot.press("ctrl+left")
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "first attempt")
                # the person keeps typing: a newer draft than the save's text
                screen.query_one("#notes-editor").text = "newer text"
                cockpit.put_errors["global"] = _notes_error("disk is full")
                cockpit.put_gate.set()
                self.assertTrue(
                    await _until(pilot, lambda: "could not save" in self._status(screen))
                )
                self.assertEqual(self._editor_text(screen), "newer text")
                self.assertNotIn("first attempt", (screen._drafts or {}).values())
                self.assertEqual(screen._saved_text, "")

        asyncio.run(_run())


class TestNotesDraftsAndRaces(_NotesCase):
    """Drafts survive scope switches; late answers never paint over the now."""

    def test_a_draft_survives_a_round_trip_and_goes_when_reverted(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"},
                                     "alpha": {"content": "alpha note"}})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "fleet noteD"
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                self.assertEqual(self._editor_text(screen), "alpha note")
                self.assertEqual(screen._drafts.get("global"), "fleet noteD")
                await pilot.press("ctrl+left")
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "fleet noteD")
                # reverting to the server's text drops the draft
                screen.query_one("#notes-editor").text = "fleet note"
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                await pilot.press("ctrl+left")
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "fleet note")
                self.assertIsNone(screen._drafts.get("global"))
                self.assertEqual(cockpit.names("put_notes"), [])

        asyncio.run(_run())

    def test_a_save_finishing_after_a_switch_clears_that_draft(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": ""},
                                     "alpha": {"content": ""}})
            cockpit.put_gate = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "saved from under you"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("put_notes")))
                )
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                self.assertEqual(screen._drafts.get("global"), "saved from under you")
                cockpit.put_gate.set()
                self.assertTrue(
                    await _until(pilot, lambda: screen._drafts.get("global") is None)
                )
                self.assertEqual(cockpit.notes["global"]["content"],
                                 "saved from under you")
                self.assertEqual(self._editor_text(screen), "")

        asyncio.run(_run())

    def test_a_late_superseded_load_does_not_steal_focus_or_scroll(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"},
                                     "alpha": {"content": "alpha note"}})
            cockpit.get_gates["global"] = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                # the first read of ``global`` is in flight and stuck
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("get_notes")))
                )
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                focused = app.focused
                row = screen.query_one("#notes-scopes")
                scrolled = row.scroll_offset
                # the superseded ``global`` answer lands now
                cockpit.get_gates["global"].set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: bool(cockpit.calls)
                        and cockpit.names("get_notes").count(("global",)) == 1,
                    )
                )
                await pilot.pause(0.2)
                self.assertEqual(screen._scope, "alpha")
                self.assertEqual(screen._loaded_scope, "alpha")
                self.assertEqual(self._editor_text(screen), "alpha note")
                self.assertIs(app.focused, focused)
                self.assertEqual(row.scroll_offset, scrolled)
                self.assertTrue(self._button_for(screen, "alpha").has_class("active"))
                self.assertFalse(self._button_for(screen, "global").has_class("active"))

        asyncio.run(_run())

    def test_a_load_landing_under_another_screen_still_fills_the_editor(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"}})
            cockpit.get_gates["global"] = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("get_notes")))
                )
                # something else on top (``ctrl+p`` does exactly this)
                app.push_screen(fleet_tui.Screen())
                await pilot.pause(0.1)
                self.assertIsNot(app.screen, screen)
                cockpit.get_gates["global"].set()
                self.assertTrue(
                    await _until(pilot, lambda: screen._loaded_scope == "global"),
                    "an answer landing under another screen must still be applied",
                )
                app.pop_screen()
                await pilot.pause(0.1)
                self.assertIs(app.screen, screen)
                self.assertEqual(self._editor_text(screen), "fleet note")
                self.assertFalse(screen.query_one("#notes-editor").read_only)

        asyncio.run(_run())

    def test_concurrent_repaints_raise_no_duplicate_ids(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": ""},
                                     "foo.bar": {"content": "dotted"},
                                     "foo-bar": {"content": "dashed"}})
            app = self._app(cockpit)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                # three repaints started together: one removes, one mounts
                await asyncio.gather(
                    screen._render_scopes(),
                    screen._render_scopes(),
                    screen._render_scopes(),
                )
                await pilot.pause(0.05)
                self.assertEqual(len(list(screen.query(".notes-scope"))),
                                 len(screen._scopes))
                self.assertEqual(sorted(screen._scope_by_btn_id.values()),
                                 sorted(entry["scope"] for entry in screen._scopes))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
