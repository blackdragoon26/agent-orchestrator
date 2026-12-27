#!/usr/bin/env python3
"""The notes screen (``n``): one cockpit note per scope, viewed and edited.

Everything here is driven through real Textual pilots (the same fakes and the
same helpers as ``test_fleet_tui``).  The calls of ``fleet_cockpit_client``
(``list_notes``/``get_notes``/``put_notes``, and the two decisions
``approve_note_suggestion``/``reject_note_suggestion``) run in worker threads,
so each test can hold one of them open with an ``asyncio.Event`` and let it
answer late: the screen must keep working while a call is in flight, and an
answer that lands after the person has moved on must never paint over the scope
now on screen -- no stale note in the editor, no card of a scope already left.
"""

import asyncio
import shutil
import tempfile
import threading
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

    ``get_notes`` snapshots its answer *before* it waits on its gate, the way a
    server answers a read that is already on the wire: whatever the test changes
    while the call is held open is not in that answer, which is exactly what
    makes a superseded read's reply stale.
    """

    def __init__(self, notes=None, scopes=None):
        self.notes = {str(scope): {"content": str(doc.get("content") or ""),
                                   "suggestions": [dict(item) for item
                                                   in (doc.get("suggestions") or [])]}
                      for scope, doc in (notes or {}).items()}
        self.scopes = scopes
        self.calls = []
        self.list_error = None
        self.list_gate = None
        self.get_errors = {}
        self.get_gates = {}
        #: ``(scope, content)`` for every ``get_notes`` answer, in call order:
        #: what a gated read was actually holding when it was held open.
        self.get_snapshots = []
        self.put_errors = {}
        self.put_gate = None
        self.put_replies = {}
        #: How many ``put_notes`` calls are inside this fake right now, and the
        #: high-water mark over the whole test: the screen serializes its saves,
        #: so a second write must wait and the mark must stay at 1.
        self.put_concurrent = 0
        self.put_max_concurrent = 0
        self._put_count_lock = threading.Lock()
        self.approve_gates = {}
        self.approve_errors = {}
        self.reject_gates = {}
        self.reject_errors = {}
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
        gates += list(self.approve_gates.values())
        gates += list(self.reject_gates.values())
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
        doc = self.notes.setdefault(scope, {"content": "", "suggestions": []})
        # The answer is what the server holds *now*, before this call is held
        # open: a change made while it is gated is not in it.
        answer = {"scope": scope,
                  "content": doc["content"],
                  "suggestions": [dict(item) for item in doc["suggestions"]]}
        self.get_snapshots.append((scope, answer["content"]))
        self._wait(self.get_gates.get(scope))
        error = self.get_errors.get(scope)
        if error is not None:
            raise error
        return answer

    def put_notes(self, scope, content):
        scope = str(scope)
        self._record("put_notes", (scope, content))
        with self._put_count_lock:
            self.put_concurrent += 1
            self.put_max_concurrent = max(self.put_max_concurrent,
                                          self.put_concurrent)
        try:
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
        finally:
            with self._put_count_lock:
                self.put_concurrent -= 1

    # -- the two decisions -------------------------------------------------
    def _take_suggestion(self, suggestion_id):
        """Pop one suggestion (whichever scope holds it) and say which it was."""
        sid = str(suggestion_id)
        for scope, doc in self.notes.items():
            for index, item in enumerate(doc["suggestions"]):
                if str(item.get("id")) == sid:
                    found = dict(doc["suggestions"].pop(index))
                    found["scope"] = scope
                    return scope, found
        raise fleet_tui.CockpitError(404, "no suggestion %s" % sid)

    def approve_note_suggestion(self, suggestion_id):
        sid = str(suggestion_id)
        self._record("approve_note_suggestion", (sid,))
        self._wait(self.approve_gates.get(sid))
        error = self.approve_errors.get(sid)
        if error is not None:
            raise error
        scope, item = self._take_suggestion(sid)
        doc = self.notes.setdefault(scope, {"content": "", "suggestions": []})
        text = str(item.get("text") or "")
        if str(item.get("mode") or "append") == "replace" or not doc["content"]:
            doc["content"] = text
        else:
            doc["content"] = doc["content"] + "\n" + text
        return {"suggestion": item, "content": doc["content"]}

    def reject_note_suggestion(self, suggestion_id):
        sid = str(suggestion_id)
        self._record("reject_note_suggestion", (sid,))
        self._wait(self.reject_gates.get(sid))
        error = self.reject_errors.get(sid)
        if error is not None:
            raise error
        _scope, item = self._take_suggestion(sid)
        return {"suggestion": item}


def _notes_error(message="notes are down"):
    return fleet_tui.CockpitError(500, message)


def _pending(sid, text="more text", reason="because it matters",
             mode="append", author="runner", scope="global"):
    """One pending suggestion, with the keys ``get_notes`` really hands over."""
    return {"id": sid, "scope": scope, "mode": mode, "text": text,
            "reason": reason, "author": author}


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

    @staticmethod
    def _card_texts(screen):
        """What every pending-suggestion card in the pane says, in order."""
        texts = []
        for card in screen.query(".notes-suggestion"):
            texts.append(_widget_plain(card.query_one("Static")))
        return texts

    @staticmethod
    def _pane_notice(screen):
        """The pane's own notice (``\"\"`` while a card is showing)."""
        notices = list(screen.query(".notes-suggestion-empty"))
        return _widget_plain(notices[0]) if notices else ""

    @staticmethod
    def _pane_children(screen):
        return list(screen.query_one("#notes-suggestions").children)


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


class TestNotesSuggestionsPane(_NotesCase):
    """The pending-suggestion pane: one card per suggestion, Approve, Reject."""

    def test_an_empty_scope_says_there_is_nothing_to_decide(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"}})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertIsInstance(screen.query_one("#notes-suggestions"),
                                      fleet_tui.VerticalScroll)
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: self._pane_notice(screen) == "No pending suggestions",
                    )
                )
                self.assertEqual(len(list(screen.query(".notes-approve"))), 0)
                self.assertEqual(len(list(screen.query(".notes-reject"))), 0)
                self.assertEqual(len(self._pane_children(screen)), 1)
                self.assertTrue(
                    await _until(pilot, lambda: "No pending suggestions"
                                 in _painted_text(app))
                )

        asyncio.run(_run())

    def test_a_card_shows_who_why_how_and_what_and_approve_edits_the_note(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "fleet note",
                "suggestions": [_pending("s1", text="one more paragraph",
                                         reason="the deploy moved",
                                         mode="append", author="runner-7")],
            }})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(pilot, lambda: bool(self._card_texts(screen)))
                )
                card = self._card_texts(screen)[0]
                for piece in ("runner-7", "the deploy moved", "append",
                              "one more paragraph"):
                    self.assertIn(piece, card)
                self.assertTrue(
                    await _until(pilot, lambda: "one more paragraph"
                                 in _painted_text(app))
                )
                self.assertEqual(len(list(screen.query(".notes-approve"))), 1)
                self.assertEqual(len(list(screen.query(".notes-reject"))), 1)
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: self._editor_text(screen)
                        == "fleet note\none more paragraph",
                    )
                )
                self.assertTrue(
                    await _until(pilot, lambda: not self._card_texts(screen))
                )
                self.assertEqual(len(list(screen.query(".notes-approve"))), 0)
                self.assertEqual(self._labels(screen)[0], "Global")
                self.assertEqual(screen._saved_text, "fleet note\none more paragraph")
                self.assertEqual(screen._drafts, {})
                self.assertEqual(cockpit.names("approve_note_suggestion"), [("s1",)])
                self.assertIn("approved s1", self._status(screen))
                self.assertEqual(cockpit.notes["global"]["content"],
                                 "fleet note\none more paragraph")

        asyncio.run(_run())

    def test_reject_drops_the_card_and_leaves_the_editor_alone(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "fleet note",
                "suggestions": [_pending("s1"), _pending("s2")],
            }})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(pilot, lambda: len(self._card_texts(screen)) == 2)
                )
                self.assertEqual(self._labels(screen)[0], "Global (2)")
                self.assertEqual(self._editor_text(screen), "fleet note")
                await pilot.click("#notes-reject-0")
                self.assertTrue(
                    await _until(pilot, lambda: len(self._card_texts(screen)) == 1)
                )
                self.assertEqual(self._editor_text(screen), "fleet note")
                self.assertEqual(screen._saved_text, "fleet note")
                self.assertEqual(screen._drafts, {})
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                self.assertEqual(cockpit.names("reject_note_suggestion"), [("s1",)])
                self.assertEqual(cockpit.notes["global"]["content"], "fleet note")
                self.assertIn("rejected s1", self._status(screen))

        asyncio.run(_run())

    def test_a_failed_approve_reports_it_and_keeps_the_card(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "fleet note",
                "suggestions": [_pending("s1", text="one more")],
            }})
            cockpit.approve_errors["s1"] = _notes_error("the note is locked")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(pilot, lambda: bool(self._card_texts(screen)))
                )
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(pilot, lambda: "could not approve"
                                 in self._status(screen))
                )
                self.assertIn("the note is locked", self._status(screen))
                self.assertEqual(self._editor_text(screen), "fleet note")
                self.assertEqual(screen._saved_text, "fleet note")
                self.assertEqual(screen._drafts, {})
                self.assertEqual(len(self._card_texts(screen)), 1)
                self.assertEqual(len(list(screen.query(".notes-approve"))), 1)
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                self.assertNotIn("s1", screen._inflight_suggestions)
                # the guard is released, so the same suggestion can be decided
                # again (the second click goes through the action, not the
                # mouse: Textual reads a repeated click as a double-click)
                cockpit.approve_errors.clear()
                screen.action_approve("s1")
                self.assertTrue(
                    await _until(pilot, lambda: self._editor_text(screen)
                                 == "fleet note\none more")
                )
                self.assertEqual(cockpit.names("approve_note_suggestion"),
                                 [("s1",), ("s1",)])

        asyncio.run(_run())

    def test_a_failed_reject_reports_it_and_keeps_the_card(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "fleet note",
                "suggestions": [_pending("s1")],
            }})
            cockpit.reject_errors["s1"] = _notes_error("the note is locked")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(pilot, lambda: bool(self._card_texts(screen)))
                )
                await pilot.click("#notes-reject-0")
                self.assertTrue(
                    await _until(pilot, lambda: "could not reject"
                                 in self._status(screen))
                )
                self.assertIn("the note is locked", self._status(screen))
                self.assertEqual(len(self._card_texts(screen)), 1)
                self.assertEqual(len(list(screen.query(".notes-reject"))), 1)
                self.assertEqual(self._editor_text(screen), "fleet note")
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                self.assertNotIn("s1", screen._inflight_suggestions)

        asyncio.run(_run())


class TestNotesSuggestionSwitches(_NotesCase):
    """The pane always describes the note on screen -- never the one left."""

    def test_switching_to_a_failing_scope_drops_the_pending_cards_at_once(self):
        async def _run():
            cockpit = _NotesCockpit({
                "global": {"content": "fleet note",
                           "suggestions": [_pending("s1")]},
                "alpha": {"content": "alpha note"},
            })
            cockpit.get_errors["alpha"] = _notes_error("alpha is broken")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: len(list(screen.query(".notes-approve"))) == 1,
                    )
                )
                await pilot.press("ctrl+right")
                self.assertTrue(
                    await _until(pilot, lambda: "could not load alpha"
                                 in self._status(screen))
                )
                # not one button of the scope just left survives
                self.assertEqual(list(screen.query(".notes-approve")), [])
                self.assertEqual(list(screen.query(".notes-reject")), [])
                self.assertEqual(screen._approve_by_btn_id, {})
                self.assertEqual(screen._reject_by_btn_id, {})
                self.assertEqual(screen._suggestions, [])
                self.assertEqual(self._pane_notice(screen), "No pending suggestions")
                self.assertEqual(len(self._pane_children(screen)), 1)

        asyncio.run(_run())


class TestNotesSuggestionRaces(_NotesCase):
    """A decision landing late never paints over the scope now on screen."""

    def test_a_slow_failed_save_never_brings_back_a_pre_approval_draft(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "old text",
                "suggestions": [_pending("s1", text="approved text",
                                         mode="replace")],
            }})
            cockpit.put_gate = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "a draft of my own"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("put_notes")))
                )
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(pilot, lambda: self._editor_text(screen)
                                 == "approved text")
                )
                self.assertIsNone(screen._drafts.get("global"))
                # the save was already on the wire when the approval landed; it
                # fails now, long after the note moved on
                cockpit.put_errors["global"] = _notes_error("disk is full")
                cockpit.put_gate.set()
                self.assertTrue(
                    await _until(pilot, lambda: "could not save"
                                 in self._status(screen))
                )
                self.assertEqual(self._editor_text(screen), "approved text")
                self.assertEqual(screen._saved_text, "approved text")
                self.assertIsNone(screen._drafts.get("global"))
                self.assertEqual(cockpit.notes["global"]["content"], "approved text")

        asyncio.run(_run())

    def test_an_approval_while_on_another_scope_only_touches_its_own(self):
        async def _run():
            cockpit = _NotesCockpit({
                "global": {"content": "A note",
                           "suggestions": [_pending("s1", text="A approved",
                                                    mode="replace")]},
                "alpha": {"content": "B note",
                          "suggestions": [_pending("s9", scope="alpha",
                                                   text="B more")]},
            })
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                screen.query_one("#notes-editor").text = "A draft"
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                self.assertEqual(screen._drafts.get("global"), "A draft")
                self.assertEqual(self._editor_text(screen), "B note")
                self.assertIn("B more", self._card_texts(screen)[0])
                # the approval of A's suggestion lands while B is on screen
                await screen._approve("s1")
                await pilot.pause(0.05)
                self.assertEqual(screen._scope, "alpha")
                self.assertEqual(screen._loaded_scope, "alpha")
                self.assertEqual(self._editor_text(screen), "B note")
                self.assertEqual(screen._saved_text, "B note")
                self.assertEqual(len(self._card_texts(screen)), 1)
                self.assertIn("B more", self._card_texts(screen)[0])
                self.assertEqual(self._labels(screen)[0], "Global")
                self.assertIsNone(screen._drafts.get("global"))
                self.assertEqual(cockpit.notes["global"]["content"], "A approved")
                # back on A: the approved note, not the draft it replaced
                await pilot.press("ctrl+left")
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "A approved")
                self.assertEqual(self._pane_notice(screen), "No pending suggestions")

        asyncio.run(_run())

    def test_a_pre_approval_read_is_dropped_when_the_person_comes_back(self):
        async def _run():
            cockpit = _NotesCockpit({
                "global": {"content": "pre",
                           "suggestions": [_pending("s1", text="post",
                                                    mode="replace")]},
                "alpha": {"content": "B note"},
            })
            cockpit.approve_gates["s1"] = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "pre")
                # from here on A's reads are held open, so the read the switch
                # back makes is still in flight when the approval lands
                cockpit.get_gates["global"] = asyncio.Event()
                # the approval starts and is held open in its thread
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: bool(cockpit.names("approve_note_suggestion")),
                    )
                )
                # away to B and straight back: A's read is held open too
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                await pilot.press("ctrl+left")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: cockpit.names("get_notes").count(("global",)) == 2,
                    )
                )
                self.assertIsNone(screen._loaded_scope)
                # that read really is holding the pre-approval note: the
                # snapshot was taken before the approval changed anything
                self.assertEqual(cockpit.get_snapshots,
                                 [("global", "pre"), ("alpha", "B note"),
                                  ("global", "pre")])
                cockpit.approve_gates["s1"].set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: cockpit.names("get_notes").count(("global",)) == 3,
                    )
                )
                self.assertEqual(cockpit.notes["global"]["content"], "post")
                self.assertEqual(cockpit.get_snapshots[-1], ("global", "post"))
                # the stale read is dropped, the fresh one paints
                cockpit.get_gates["global"].set()
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertEqual(self._editor_text(screen), "post")
                self.assertEqual(self._card_texts(screen), [])
                self.assertEqual(self._pane_notice(screen), "No pending suggestions")
                self.assertEqual(screen._suggestions, [])

        asyncio.run(_run())

    def test_an_approval_landing_under_another_screen_still_repaints(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "old",
                "suggestions": [_pending("s1", text="new", mode="replace")],
            }})
            cockpit.approve_gates["s1"] = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: bool(cockpit.names("approve_note_suggestion")),
                    )
                )
                # something else on top (``ctrl+p`` does exactly this)
                app.push_screen(fleet_tui.Screen())
                await pilot.pause(0.1)
                self.assertIsNot(app.screen, screen)
                cockpit.approve_gates["s1"].set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: screen._suggestions == []
                        and self._editor_text(screen) == "new",
                    ),
                    "an approval landing under another screen must still apply",
                )
                app.pop_screen()
                await pilot.pause(0.1)
                self.assertIs(app.screen, screen)
                self.assertEqual(self._editor_text(screen), "new")
                self.assertEqual(len(list(screen.query(".notes-approve"))), 0)
                self.assertEqual(self._pane_notice(screen), "No pending suggestions")
                self.assertEqual(len(self._pane_children(screen)), 1)

        asyncio.run(_run())

    def test_a_failure_after_a_repaint_hands_the_buttons_back(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "fleet note",
                "suggestions": [_pending("s1", text="one more"), _pending("s2")],
            }})
            cockpit.approve_gates["s1"] = asyncio.Event()
            cockpit.approve_errors["s1"] = _notes_error("the note is locked")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(pilot, lambda: len(self._card_texts(screen)) == 2)
                )
                # s1's approval is on the wire and held open by the server
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: bool(cockpit.names("approve_note_suggestion")),
                    )
                )
                # rejecting s2 repaints the pane while s1 is still in flight:
                # s1's card comes back disabled and unmapped
                pane = screen.query_one("#notes-suggestions")
                pane.scroll_to_widget(screen.query_one("#notes-reject-1"),
                                      animate=False)
                await pilot.pause(0.1)
                await pilot.click("#notes-reject-1")
                self.assertTrue(
                    await _until(pilot, lambda: len(self._card_texts(screen)) == 1)
                )
                self.assertEqual(list(screen._approve_by_btn_id), [])
                self.assertEqual(list(screen._reject_by_btn_id), [])
                self.assertEqual(
                    [button.disabled
                     for button in screen.query("#notes-suggestions Button")],
                    [True, True],
                )
                # the slow approval fails now: the card must get its buttons
                # back, not stay dead until the scope is left and reopened
                cockpit.approve_gates["s1"].set()
                self.assertTrue(
                    await _until(pilot, lambda: "could not approve"
                                 in self._status(screen))
                )
                self.assertIn("the note is locked", self._status(screen))
                self.assertNotIn("s1", screen._inflight_suggestions)
                # the failure repaint maps the card's buttons again
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: screen._approve_by_btn_id
                        == {"notes-approve-0": "s1"},
                    )
                )
                self.assertEqual(screen._reject_by_btn_id,
                                 {"notes-reject-0": "s1"})
                self.assertEqual(
                    [button.disabled
                     for button in screen.query("#notes-suggestions Button")],
                    [False, False],
                )
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                self.assertEqual(self._editor_text(screen), "fleet note")
                # and the rebuilt button really decides the suggestion again
                cockpit.approve_errors.clear()
                await pilot.click("#notes-approve-0")
                self.assertTrue(
                    await _until(pilot, lambda: self._editor_text(screen)
                                 == "fleet note\none more")
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: self._pane_notice(screen)
                        == "No pending suggestions",
                    )
                )
                self.assertEqual(self._card_texts(screen), [])
                self.assertEqual(cockpit.names("approve_note_suggestion"),
                                 [("s1",), ("s1",)])

        asyncio.run(_run())

    def test_overlapping_repaints_and_concurrent_decisions_raise_no_duplicate_ids(
            self):
        async def _run():
            cockpit = _NotesCockpit({"global": {
                "content": "fleet note",
                "suggestions": [_pending("s1", text="one"),
                                _pending("s2", text="two"),
                                _pending("s3", text="three")],
            }})
            cockpit.approve_gates["s1"] = asyncio.Event()
            cockpit.reject_gates["s2"] = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                self.assertTrue(
                    await _until(pilot, lambda: len(self._card_texts(screen)) == 3)
                )
                # three repaints started together: one removes, another mounts
                await asyncio.gather(
                    screen._render_suggestions(),
                    screen._render_suggestions(),
                    screen._render_suggestions(),
                )
                await pilot.pause(0.05)
                self.assertEqual(len(self._card_texts(screen)), 3)
                self.assertEqual(len(list(screen.query(".notes-approve"))), 3)
                # no id twice: two mounts that interleaved would leave six
                # cards and a duplicated ``notes-approve-0`` behind
                ids = [widget.id for widget in screen.query("#notes-suggestions *")
                       if widget.id]
                self.assertEqual(len(ids), 6)
                self.assertEqual(len(ids), len(set(ids)))
                self.assertEqual(sorted(screen._approve_by_btn_id.values()),
                                 ["s1", "s2", "s3"])
                self.assertEqual(sorted(screen._reject_by_btn_id.values()),
                                 ["s1", "s2", "s3"])
                # an approve and a reject of two *different* suggestions, both
                # held open in their worker threads, with two repaints running
                # over the pane at the same time
                approve = asyncio.ensure_future(screen._approve("s1"))
                reject = asyncio.ensure_future(screen._reject("s2"))
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: bool(cockpit.names("approve_note_suggestion"))
                        and bool(cockpit.names("reject_note_suggestion")),
                    )
                )
                await asyncio.gather(
                    screen._render_suggestions(),
                    screen._render_suggestions(),
                )
                # both in-flight cards are painted, disabled and unmapped; the
                # one still decidable keeps its buttons
                self.assertEqual(len(self._card_texts(screen)), 3)
                self.assertEqual(sorted(screen._approve_by_btn_id.values()),
                                 ["s3"])
                self.assertEqual(sorted(screen._reject_by_btn_id.values()),
                                 ["s3"])
                self.assertEqual(
                    [button.disabled
                     for button in screen.query(".notes-approve")],
                    [True, True, False],
                )
                cockpit.approve_gates["s1"].set()
                cockpit.reject_gates["s2"].set()
                await asyncio.gather(approve, reject)
                self.assertEqual(cockpit.names("approve_note_suggestion"),
                                 [("s1",)])
                self.assertEqual(cockpit.names("reject_note_suggestion"),
                                 [("s2",)])
                # one repaint from the state both decisions left behind, so the
                # counts below describe the settled pane
                await screen._render_suggestions()
                await pilot.pause(0.05)
                self.assertEqual(len(self._card_texts(screen)), 1)
                self.assertEqual(self._labels(screen)[0], "Global (1)")
                self.assertEqual(screen._approve_by_btn_id,
                                 {"notes-approve-0": "s3"})
                self.assertEqual(screen._reject_by_btn_id,
                                 {"notes-reject-0": "s3"})
                ids = [widget.id for widget in screen.query("#notes-suggestions *")
                       if widget.id]
                self.assertEqual(len(ids), 2)
                self.assertEqual(len(ids), len(set(ids)))
                self.assertEqual(len(self._pane_children(screen)), 1)
                # the last one: exactly the notice, and nothing else
                await screen._approve("s3")
                self.assertEqual(screen._suggestions, [])
                self.assertEqual(self._card_texts(screen), [])
                self.assertEqual(len(list(screen.query(".notes-approve"))), 0)
                self.assertEqual(len(self._pane_children(screen)), 1)
                self.assertEqual(self._pane_notice(screen), "No pending suggestions")
                self.assertEqual(self._labels(screen)[0], "Global")

        asyncio.run(_run())


class TestNotesDraftsAcrossClose(_NotesCase):
    """``escape`` keeps the drafts (the app owns them); late saves report there.

    The drafts, the save lock and the per-scope generation counters belong to
    ``FleetTuiApp``, so closing the screen never loses typed text and reopening
    it with ``n`` shows that text again.  A ``put_notes`` that answers after the
    close has no screen left to talk to: its news goes to the dashboard's
    ``#status`` line instead.
    """

    @staticmethod
    def _dashboard_status(app):
        return _widget_plain(app.query_one("#status"))

    def test_escape_keeps_the_draft_of_every_scope_and_n_shows_it_again(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "fleet note"},
                                     "alpha": {"content": "alpha note"}})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "global draft"
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, screen, "alpha"))
                screen.query_one("#notes-editor").text = "alpha draft"
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NotesScreen),
                    )
                )
                # both drafts are the app's now, not the closed screen's
                self.assertIs(screen._drafts, app._notes_drafts)
                self.assertEqual(app._notes_drafts,
                                 {"global": "global draft",
                                  "alpha": "alpha draft"})
                self.assertEqual(cockpit.names("put_notes"), [])
                # ``n`` again: global first, its draft already in the editor
                again = await self._open(pilot, app)
                self.assertIsNotNone(again)
                self.assertIsNot(again, screen)
                self.assertTrue(await self._loaded(pilot, again, "global"))
                self.assertEqual(self._editor_text(again), "global draft")
                await pilot.press("ctrl+right")
                self.assertTrue(await self._loaded(pilot, again, "alpha"))
                self.assertEqual(self._editor_text(again), "alpha draft")

        asyncio.run(_run())

    def test_a_save_failing_after_escape_reports_on_the_dashboard(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "note"}})
            cockpit.put_gate = asyncio.Event()
            cockpit.put_errors["global"] = _notes_error("disk full")
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "unsaved work"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("put_notes")))
                )
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NotesScreen),
                    )
                )
                self.assertEqual(app._notes_drafts.get("global"), "unsaved work")
                cockpit.put_gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "could not save global"
                        in self._dashboard_status(app),
                    ),
                    "a save failing after escape must report on the dashboard",
                )
                self.assertIn("disk full", self._dashboard_status(app))
                # the text is still a draft, and reopening brings it back
                self.assertEqual(app._notes_drafts.get("global"), "unsaved work")
                self.assertEqual(cockpit.notes["global"]["content"], "note")
                again = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, again, "global"))
                self.assertEqual(self._editor_text(again), "unsaved work")

        asyncio.run(_run())

    def test_a_save_landing_after_escape_clears_the_draft_and_reports_it(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "note"}})
            cockpit.put_gate = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                screen.query_one("#notes-editor").text = "kept by the server"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: bool(cockpit.names("put_notes")))
                )
                await pilot.press("escape")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: not isinstance(app.screen, fleet_tui.NotesScreen),
                    )
                )
                self.assertEqual(app._notes_drafts.get("global"),
                                 "kept by the server")
                cockpit.put_gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: app._notes_drafts.get("global") is None,
                    ),
                    "a save that landed must drop the draft it came from",
                )
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: "saved global" in self._dashboard_status(app),
                    ),
                    "a save landing after escape must report on the dashboard",
                )
                self.assertEqual(cockpit.notes["global"]["content"],
                                 "kept by the server")
                # nothing is left as a draft, so ``n`` shows the server's text
                again = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, again, "global"))
                self.assertEqual(self._editor_text(again), "kept by the server")

        asyncio.run(_run())


class TestNotesSaveKeepsTheCursor(_NotesCase):
    """A save must not reload the document, which would jump the cursor home."""

    def test_an_echoed_save_leaves_the_cursor_where_it_was(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "one\ntwo\nthree"}})
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                editor = screen.query_one("#notes-editor")
                editor.text = "one\nchanged two\nthree"
                editor.cursor_location = (1, 7)
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in self._status(screen))
                )
                # the server echoed the text back: no reload, no jumped cursor
                self.assertEqual(editor.cursor_location, (1, 7))
                self.assertEqual(editor.text, "one\nchanged two\nthree")
                self.assertEqual(cockpit.notes["global"]["content"],
                                 "one\nchanged two\nthree")

        asyncio.run(_run())

    def test_a_normalized_save_puts_the_cursor_back_after_the_reload(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": "one\ntwo\nthree"}})
            # a server that normalizes: every note it stores ends in a newline
            cockpit.put_replies["global"] = lambda content: {
                "scope": "global", "content": content + "\n"}
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                editor = screen.query_one("#notes-editor")
                editor.text = "one\ntwo three\nfour"
                editor.cursor_location = (1, 3)
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(pilot, lambda: "saved" in self._status(screen))
                )
                # the server really changed the text, so the document reloads --
                # but the cursor goes back to where it was, not to (0, 0)
                self.assertEqual(editor.text, "one\ntwo three\nfour\n")
                self.assertEqual(editor.cursor_location, (1, 3))
                self.assertEqual(screen._saved_text, "one\ntwo three\nfour\n")

        asyncio.run(_run())


class TestNotesSaveSerialization(_NotesCase):
    """Two quick ``ctrl+s`` presses queue: the newer text always lands last."""

    def test_two_quick_saves_wait_for_each_other_and_the_newer_text_wins(self):
        async def _run():
            cockpit = _NotesCockpit({"global": {"content": ""}})
            cockpit.put_gate = asyncio.Event()
            app = self._app(cockpit)
            async with app.run_test(size=(140, 44)) as pilot:
                await self._bind_loop(cockpit)
                await pilot.pause(0.1)
                screen = await self._open(pilot, app)
                self.assertTrue(await self._loaded(pilot, screen, "global"))
                editor = screen.query_one("#notes-editor")
                editor.text = "first"
                await pilot.press("ctrl+s")
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: cockpit.names("put_notes") == [("global", "first")],
                    )
                )
                # the first write is held open; a second press queues behind it
                editor.text = "second"
                await pilot.press("ctrl+s")
                await pilot.pause(0.15)
                self.assertEqual(cockpit.names("put_notes"),
                                 [("global", "first")])
                self.assertEqual(cockpit.put_concurrent, 1)
                cockpit.put_gate.set()
                self.assertTrue(
                    await _until(
                        pilot,
                        lambda: cockpit.notes["global"]["content"] == "second",
                    ),
                    "the newer text must be the one left on the server",
                )
                self.assertEqual(cockpit.names("put_notes"),
                                 [("global", "first"), ("global", "second")])
                self.assertEqual(cockpit.put_max_concurrent, 1)
                self.assertEqual(screen._saved_text, "second")
                self.assertIn("saved", self._status(screen))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
