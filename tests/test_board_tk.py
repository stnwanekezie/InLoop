"""Offline tests for the Tk window: worker behaviour, cold metadata, Windows glue, smoke test."""

from __future__ import annotations

import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _win  # noqa: E402
import metadata  # noqa: E402
import server  # noqa: E402
import viewmodel as vm  # noqa: E402
from test_viewmodel import SID, listing, row  # noqa: E402

try:
    import tkinter as tk
except ImportError:  # no Tk in this interpreter: the smoke tests skip
    tk = None  # type: ignore[assignment]

NOW = 1_800_000_000.0


class FakeBoard:
    """A Board stand-in: scripted listings, recorded commands."""

    def __init__(self) -> None:
        """Start healthy with one entry."""
        self.result: dict[str, object] | Exception = listing(row())
        self.warm = True
        self.calls: list[tuple[str, str]] = []
        self.open_result = True

    def listing(self) -> dict[str, object]:
        """Return the scripted listing or raise the scripted error."""
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def dismiss(self, item_id: str) -> bool:
        """Record a dismiss."""
        self.calls.append(("dismiss", item_id))
        return True

    def open(self, item_id: str) -> bool:
        """Record an open."""
        self.calls.append(("open", item_id))
        return self.open_result


class Clock:
    """A settable clock."""

    def __init__(self) -> None:
        """Start at ``NOW``."""
        self.now = NOW

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now


def make_worker(board: FakeBoard, clock: Clock) -> vm.Worker:
    """Return a worker over ``board`` with the fake clock."""
    return vm.Worker(
        listing=board.listing,
        warmed=lambda: board.warm,
        dismiss=board.dismiss,
        open_=board.open,
        clock=clock,
    )


def drain(worker: vm.Worker) -> list[vm.Snapshot | vm.Notice]:
    """Return everything the worker has queued."""
    items: list[vm.Snapshot | vm.Notice] = []
    while True:
        try:
            items.append(worker.out.get_nowait())
        except queue.Empty:
            return items


class WorkerTests(unittest.TestCase):
    """Polling, staleness and the command queue (no thread needed: tick/handle are direct)."""

    def setUp(self) -> None:
        """Build a worker over a fake board."""
        self.board = FakeBoard()
        self.clock = Clock()
        self.worker = make_worker(self.board, self.clock)

    def test_tick_posts_cards_and_loading_flag(self) -> None:
        """A good tick posts a fresh snapshot; loading mirrors ``warmed``."""
        self.board.warm = False
        self.worker.tick()
        snap = drain(self.worker)[-1]
        self.assertIsInstance(snap, vm.Snapshot)
        self.assertEqual(len(snap.cards), 1)
        self.assertTrue(snap.loading)
        self.assertFalse(snap.stale)

    def test_raise_keeps_last_list_marked_stale(self) -> None:
        """An error never fabricates an empty list: the last good cards stay, stale."""
        self.worker.tick()
        drain(self.worker)
        self.board.result = RuntimeError("disk gone")
        self.worker.tick()
        snap = drain(self.worker)[-1]
        self.assertTrue(snap.stale)
        self.assertEqual([c.id for c in snap.cards], [SID])

    def test_raise_before_any_good_tick_is_stale_and_empty(self) -> None:
        """No good list yet: stale with nothing, never a made-up entry."""
        self.board.result = OSError("x")
        self.worker.tick()
        snap = drain(self.worker)[-1]
        self.assertTrue(snap.stale)
        self.assertEqual(snap.cards, ())

    def test_heartbeat_goes_stale(self) -> None:
        """A snapshot is stale once the worker is silent for more than three polls."""
        self.worker.tick()
        snap = drain(self.worker)[-1]
        self.assertFalse(self.worker.is_stale(snap))
        self.clock.now += vm.STALE_TICKS * self.worker.interval + 1
        self.assertTrue(self.worker.is_stale(snap))
        self.assertFalse(self.worker.is_stale(None))

    def test_dismiss_through_command_queue_refreshes(self) -> None:
        """Dismiss runs on the worker and triggers an immediate poll."""
        self.worker.commands.put(vm.Command("dismiss", SID))
        self.worker.commands.put(None)
        self.worker.interval = 0.01
        self.worker.run()
        self.assertEqual(self.board.calls, [("dismiss", SID)])
        self.assertIsInstance(drain(self.worker)[-1], vm.Snapshot)

    def test_open_true_posts_no_notice(self) -> None:
        """A successful Open adds no error notice (the copy button is always there)."""
        self.worker.handle(vm.Command("open", SID))
        self.assertEqual(self.board.calls, [("open", SID)])
        self.assertFalse([i for i in drain(self.worker) if isinstance(i, vm.Notice)])

    def test_open_false_posts_notice(self) -> None:
        """A failed Open tells the user to copy the command."""
        self.board.open_result = False
        self.worker.handle(vm.Command("open", SID))
        notices = [i for i in drain(self.worker) if isinstance(i, vm.Notice)]
        self.assertEqual(len(notices), 1)

    def test_command_exception_does_not_kill_worker(self) -> None:
        """A raising dismiss becomes a notice and the poll still runs."""
        self.worker.dismiss = mock.Mock(side_effect=RuntimeError("boom"))
        self.worker.handle(vm.Command("dismiss", SID))
        items = drain(self.worker)
        self.assertTrue(any(isinstance(i, vm.Notice) for i in items))
        self.assertIsInstance(items[-1], vm.Snapshot)

    def test_swallowed_errors_are_logged(self) -> None:
        """A failing poll and a failing command both reach ``on_error`` (type only, never raise)."""
        seen: list[tuple[str, str]] = []
        self.worker.on_error = lambda event, exc: seen.append(
            (event, type(exc).__name__)
        )
        self.board.result = OSError("x")
        self.worker.tick()
        self.worker.dismiss = mock.Mock(side_effect=RuntimeError("boom"))
        self.worker.handle(vm.Command("dismiss", SID))
        self.assertIn(("board-tk-poll", "OSError"), seen)
        self.assertIn(("board-tk-command", "RuntimeError"), seen)

    def test_a_raising_logger_cannot_kill_the_worker(self) -> None:
        """Logging is best effort."""
        self.worker.on_error = mock.Mock(side_effect=ValueError("log broke"))
        self.board.result = OSError("x")
        self.worker.tick()
        self.assertTrue(drain(self.worker)[-1].stale)

    def test_thread_polls_and_stops(self) -> None:
        """The daemon thread delivers a snapshot and exits on stop."""
        self.worker.interval = 0.01
        self.worker.start()
        snap = self.worker.out.get(timeout=5)
        self.assertIsInstance(snap, vm.Snapshot)
        self.worker.stop()
        self.worker._thread.join(5)
        self.assertFalse(self.worker._thread.is_alive())


class ColdMetadataTests(unittest.TestCase):
    """Before the scan finishes entries still list, just without enrichment."""

    def test_cold_index_lists_entries_with_can_open_false(self) -> None:
        """No metadata yet: titles None, can_open False, entries present; warmed is False."""
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            (data / "entries").mkdir(parents=True)
            entry = {
                "v": 1,
                "session_id": SID,
                "agent_id": None,
                "kind": "permission",
                "message": "Bash: ls",
                "cwd": "C:\\work\\proj",
                "branch": "main",
                "ts": NOW - 30,
                "updated": NOW - 30,
                "pid": None,
            }
            (data / "entries" / f"{SID}.json").write_text(json.dumps(entry), "utf-8")
            meta = metadata.MetadataIndex(Path(tmp) / "meta", background=True)
            self.assertFalse(meta.warmed)
            board = server.Board(
                data,
                "",
                meta,
                probe=lambda pid: None,
                answered=lambda e: False,
                clock=lambda: NOW,
            )
            cards, more = vm.parse_listing(board.listing())
            self.assertEqual([c.id for c in cards], [SID])
            self.assertFalse(cards[0].can_open)
            self.assertEqual(cards[0].title, "")
            self.assertEqual(more, 0)

    def test_warmed_property(self) -> None:
        """True after the first scan, and always for a disabled (None-root) index."""
        self.assertTrue(metadata.MetadataIndex(None).warmed)
        with tempfile.TemporaryDirectory() as tmp:
            idx = metadata.MetadataIndex(Path(tmp))
            self.assertFalse(idx.warmed)
            idx.warm()  # foreground index: scans synchronously
            self.assertTrue(idx.warmed)

    def test_warmed_stays_true_during_rescan(self) -> None:
        """A later rescan must not bring the "Loading session details" banner back."""
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            idx = metadata.MetadataIndex(Path(tmp), clock=lambda: now[0])
            idx.warm()
            self.assertTrue(idx.warmed)
            with idx._lock:
                idx._scanning = True  # what a due rescan sets while it walks the files
            self.assertTrue(idx.warmed)


class WinGlueTests(unittest.TestCase):
    """_win degrades safely; sound and platform checks are mocked."""

    def test_mutex_name_is_local_and_per_dir(self) -> None:
        """Local\\ namespace, different per data dir."""
        a = _win.mutex_name(Path("C:/a"))
        self.assertTrue(a.startswith("Local\\"))
        self.assertNotEqual(a, _win.mutex_name(Path("C:/b")))

    def test_chime_uses_winsound_alias(self) -> None:
        """SystemAsterisk is played async with the alias flag; no bell."""
        fake = mock.Mock(SND_ALIAS=1, SND_ASYNC=2)
        bell = mock.Mock()
        with mock.patch.object(_win, "is_windows", return_value=True), mock.patch.dict(
            sys.modules, {"winsound": fake}
        ):
            _win.play_chime(bell)
        fake.PlaySound.assert_called_once_with("SystemAsterisk", 3)
        bell.assert_not_called()

    def test_chime_falls_back_to_bell(self) -> None:
        """A winsound failure rings the Tk bell instead."""
        fake = mock.Mock(SND_ALIAS=1, SND_ASYNC=2)
        fake.PlaySound.side_effect = RuntimeError("no device")
        bell = mock.Mock()
        with mock.patch.object(_win, "is_windows", return_value=True), mock.patch.dict(
            sys.modules, {"winsound": fake}
        ):
            _win.play_chime(bell)
        bell.assert_called_once()

    def test_non_windows_is_noop(self) -> None:
        """Every call is harmless off Windows."""
        with mock.patch.object(_win, "is_windows", return_value=False):
            _win.enable_dpi_awareness()
            _win.allow_foreground()
            _win.message_box("x")
            self.assertTrue(_win.acquire_single_instance(Path("x")))


@unittest.skipUnless(sys.platform == "win32" and tk is not None, "needs Windows and Tk")
class SmokeTests(unittest.TestCase):
    """A real, withdrawn Tk root with three cards."""

    def setUp(self) -> None:
        """Create the root, an app and a fake-board worker (not started)."""
        import ui

        self.ui = ui
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)  # runs after app.close (cleanups are LIFO)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.board = FakeBoard()
        self.worker = make_worker(self.board, Clock())
        self.saved_hook = threading.excepthook
        self.addCleanup(setattr, threading, "excepthook", self.saved_hook)
        self.dark = False  # what the fake Windows setting says
        self.app = ui.App(
            self.root, self.data, self.worker, system_dark=lambda: self.dark
        )
        self.addCleanup(self.app.close)

    def push(self, *rows: dict[str, object], more: int = 0) -> None:
        """Queue a poll result as the worker would and run one UI drain."""
        self.board.result = listing(*rows, more=more)
        self.worker.tick()
        with mock.patch.object(_win, "play_chime") as chime:
            self.app._drain()
        self.chime = chime

    def three(self) -> list[dict[str, object]]:
        """Return three distinct rows."""
        return [
            row("a" * 8 + SID[8:], kind="permission", ts=1.0),
            row("b" * 8 + SID[8:], kind="question", ts=2.0),
            row("c" * 8 + SID[8:], kind="plan", ts=3.0),
        ]

    def test_three_cards_title_and_destroy(self) -> None:
        """Three cards render, the title carries the count, update() is clean."""
        self.push(*self.three())
        self.root.update()
        self.assertEqual(len(self.app.cards), 3)
        self.assertEqual(self.root.title(), "(3) InLoop")
        self.chime.assert_not_called()  # first listing is the baseline

    def test_new_entry_chimes_and_mute_silences(self) -> None:
        """A later new (id, ts) chimes once; muted it stays silent."""
        rows = self.three()
        self.push(*rows[:2])
        self.push(*rows)
        self.chime.assert_called_once()
        self.app.muted.set(True)
        self.push(*rows, row("d" * 8 + SID[8:], ts=9.0))
        self.chime.assert_not_called()

    def test_can_open_flip_updates_in_place(self) -> None:
        """A can_open flip re-renders the same frame (focus survives) and enables Open."""
        first = row(can_open=False, title=None)
        self.push(first)
        view = self.app.cards[SID]
        frame = view.frame
        self.assertEqual(view.open_btn.state, "disabled")
        self.push(row(can_open=True, title="Named"))
        self.assertIs(self.app.cards[SID].frame, frame)
        self.assertEqual(view.open_btn.state, "normal")

    def test_resolved_entry_disappears_and_more_row(self) -> None:
        """A resolved entry's card is destroyed; +N more shows."""
        rows = self.three()
        self.push(*rows, more=4)
        self.assertIn("+4 more", self.app.more.cget("text"))
        self.push(*rows[:1])
        self.assertEqual(len(self.app.cards), 1)
        self.assertEqual(self.root.title(), "(1) InLoop")

    def test_empty_state_shows_data_dir(self) -> None:
        """The empty state names the data folder and whether entries/ exists."""
        self.push()
        text = self.app.empty.cget("text")
        self.assertIn(str(self.data), text)
        self.assertIn("missing", text)
        self.assertIn("Nothing in the loop right now.", text)
        self.assertEqual(self.root.title(), "InLoop")

    def test_buttons_are_at_least_28px_and_both_present(self) -> None:
        """Open, Resume cmd and Dismiss exist and meet the target size."""
        self.push(row())
        self.root.update()
        view = self.app.cards[SID]
        for button in (view.open_btn, view.dismiss_btn, view.copy_btn):
            self.assertGreaterEqual(button.winfo_reqheight(), 28)

    def test_copy_resume_command_uses_local_entry(self) -> None:
        """Copy puts the cd + resume line on the Tk clipboard."""
        (self.data / "entries").mkdir()
        entry = {"v": 1, "session_id": SID, "cwd": "C:\\work\\proj", "ts": 1}
        (self.data / "entries" / f"{SID}.json").write_text(json.dumps(entry), "utf-8")
        self.push(row())
        self.app.cards[SID].copy_btn.invoke()
        self.assertEqual(
            self.root.clipboard_get(), f'cd "C:\\work\\proj" && claude --resume {SID}'
        )

    def test_stale_banner_and_error_banner(self) -> None:
        """A poll error shows the stale banner; a thread error shows the error banner."""
        self.push(row())
        self.board.result = RuntimeError("x")
        self.worker.tick()
        self.app._drain()
        self.assertIn("Lost contact", self.app.banner.cget("text"))
        args = threading.ExceptHookArgs((ValueError, ValueError("secret"), None, None))
        self.app.on_thread_exception(args)
        self.app._drain()
        self.assertIn("ValueError", self.app.banner.cget("text"))
        self.assertNotIn("secret", self.app.banner.cget("text"))
        log = (self.data / "hook-errors.log").read_text(encoding="utf-8")
        self.assertIn("ValueError", log)
        self.assertNotIn("secret", log)

    def test_dismiss_button_queues_command(self) -> None:
        """Dismiss goes to the worker's command queue, not the board directly."""
        self.push(row())
        self.app.cards[SID].dismiss_btn.invoke()
        self.assertEqual(self.worker.commands.get_nowait(), vm.Command("dismiss", SID))

    def test_raise_flag_lifts_window(self) -> None:
        """A second launch's flag is consumed on the next tick."""
        vm.request_raise(self.data)
        with mock.patch.object(self.app, "bring_forward") as lift:
            self.app._drain()
        lift.assert_called_once()
        self.assertFalse((self.data / vm.RAISE_FLAG).exists())

    # ---- part B: theme, pills, remembered state ------------------------------------

    def saved(self) -> dict[str, object]:
        """Return the parsed window.json."""
        return json.loads((self.data / "window.json").read_text("utf-8"))

    def test_auto_follows_windows_and_rereads_each_tick(self) -> None:
        """Auto starts from the Windows setting and switches live when it changes."""
        import theme

        self.assertIs(self.app.palette, theme.LIGHT)
        self.dark = True
        self.app._drain()
        self.assertIs(self.app.palette, theme.DARK)
        self.assertEqual(self.root.cget("bg"), theme.DARK.bg)
        self.dark = False
        self.app._drain()
        self.assertIs(self.app.palette, theme.LIGHT)

    def test_pinned_theme_ignores_windows(self) -> None:
        """Light and Dark do not follow the Windows setting."""
        import theme

        self.app.cycle_theme()  # Auto to Light
        self.dark = True
        self.app._drain()
        self.assertIs(self.app.palette, theme.LIGHT)

    def test_cycle_persists_and_keeps_list_and_focus(self) -> None:
        """Auto, Light, Dark, Auto: saved each time; cards and focus are not rebuilt."""
        import theme

        self.push(*self.three())
        view = self.app.cards[SID[:0] + "a" * 8 + SID[8:]]
        self.root.deiconify()  # focus needs a mapped window
        view.copy_btn.focus_force()
        self.root.update()
        frames = {i: v.frame for i, v in self.app.cards.items()}
        modes = []
        for _ in range(3):
            self.app.cycle_theme()
            modes.append(self.saved()["theme"])
        self.assertEqual(modes, ["light", "dark", "auto"])
        self.assertEqual({i: v.frame for i, v in self.app.cards.items()}, frames)
        self.assertIs(self.root.focus_get(), view.copy_btn)
        self.app.cycle_theme()
        self.app.cycle_theme()
        self.assertIs(self.app.palette, theme.DARK)
        self.assertEqual(view.surface.palette, theme.DARK)
        self.assertEqual(view.message.cget("fg"), theme.DARK.ink)
        self.assertEqual(view.open_btn.palette, theme.DARK)

    def test_ctrl_t_is_bound_and_button_tooltip_names_the_mode(self) -> None:
        """Ctrl+T cycles the theme; the button tooltip names the current mode."""
        self.assertTrue(self.root.bind_all("<Control-t>"))
        self.assertIn("Auto", self.app.theme_btn.mode.title())
        import theme

        self.app.cycle_theme()
        self.assertIn("Light", theme.mode_tooltip(self.app.mode))

    def test_titlebar_follows_theme(self) -> None:
        """The dark title bar is requested exactly when the palette is dark."""
        import theme

        with mock.patch.object(_win, "set_dark_titlebar") as bar:
            self.dark = True
            self.app._drain()
            self.dark = False
            self.app._drain()
        self.assertEqual([c.args[1] for c in bar.call_args_list], [True, False])
        self.assertIs(self.app.palette, theme.LIGHT)

    def test_toggles_persist_and_restore(self) -> None:
        """Sound and Keep on top are saved to window.json and restored by a new window."""
        self.app.sound.flip()
        self.app.pin.flip()
        self.assertTrue(self.app.muted.get())
        self.assertTrue(self.app.on_top.get())
        self.assertEqual((self.saved()["muted"], self.saved()["topmost"]), (True, True))
        root2 = tk.Tk()
        root2.withdraw()
        self.addCleanup(root2.destroy)
        app2 = self.ui.App(root2, self.data, self.worker, system_dark=lambda: False)
        self.addCleanup(app2.close)
        self.assertTrue(app2.muted.get())
        self.assertTrue(app2.on_top.get())
        self.assertFalse(app2.sound.value)

    def test_saved_position_is_clamped_on_start(self) -> None:
        """A remembered position on a vanished monitor opens inside the virtual screen."""
        (self.data / "window.json").write_text(
            json.dumps({"x": 90000, "y": 90000, "width": 400, "height": 500}), "utf-8"
        )
        root2 = tk.Tk()
        root2.withdraw()
        self.addCleanup(root2.destroy)
        with mock.patch.object(_win, "virtual_screen", return_value=(0, 0, 1000, 800)):
            app2 = self.ui.App(root2, self.data, self.worker, system_dark=lambda: False)
            self.assertEqual(app2._start_geometry(), "400x500+600+300")
        self.addCleanup(app2.close)

    def test_close_saves_geometry(self) -> None:
        """Closing writes the current size and position."""
        self.root.deiconify()  # a withdrawn window reports its old geometry
        self.root.geometry("360x480+50+60")
        self.root.update()
        self.app.save_state()
        saved = self.saved()
        self.assertEqual((saved["width"], saved["height"]), (360, 480))

    def test_save_with_negative_position_and_never_raises(self) -> None:
        """A window left of or above the primary monitor saves; a failing save never raises."""
        for geometry, expected in (
            ("340x520+-1920+100", (-1920, 100)),
            ("340x520+100+-40", (100, -40)),
            ("340x520+-8+-8", (-8, -8)),
        ):
            with mock.patch.object(self.root, "geometry", return_value=geometry):
                self.app.save_state()
            self.assertEqual((self.saved()["x"], self.saved()["y"]), expected)
        with mock.patch.object(
            self.ui.windowstate, "save", side_effect=OSError("disk")
        ):
            self.app.save_state()  # no exception
        with mock.patch.object(self.root, "geometry", side_effect=ValueError("bad")):
            self.app.save_state()  # still no exception
        self.assertIn(
            "board-tk-save", (self.data / "hook-errors.log").read_text("utf-8")
        )

    def test_close_destroys_even_when_save_fails(self) -> None:
        """on_close always destroys the window, even if saving raises."""
        root2 = tk.Tk()
        root2.withdraw()
        app2 = self.ui.App(root2, self.data, self.worker, system_dark=lambda: False)
        app2.close()
        with mock.patch.object(app2, "_save_state", side_effect=RuntimeError("x")):
            app2.on_close()
        with self.assertRaises(tk.TclError):  # a destroyed root rejects every call
            root2.title()

    def test_error_banner_clears_and_later_notices_show(self) -> None:
        """An error expires, after which a notice is visible again."""
        self.app.set_error("Something went wrong (ValueError). See hook-errors.log.")
        self.assertIn("ValueError", self.app.banner.cget("text"))
        self.app.show_notice("Command copied")
        self.assertIn(
            "ValueError", self.app.banner.cget("text")
        )  # error outranks while shown
        self.app._clear_error(self.app.error_text)
        self.assertEqual(self.app.error_text, "")
        self.assertIn("copied", self.app.banner.cget("text"))
        self.app.set_error("first")
        self.app.set_error("second")
        self.app._clear_error("first")  # a stale timer must not clear the newer error
        self.assertEqual(self.app.error_text, "second")

    def test_branch_gets_width_before_project(self) -> None:
        """A long project gives way to the branch, which is cut in the middle, not at the end."""
        self.push(row(project="p" * 40, branch="loop/attention-board-tk-b"))
        self.root.update()
        view = self.app.cards[SID]
        self.assertTrue(view.project.cget("text").endswith("…"))
        short = row(project="proj", branch="loop/" + "x" * 80 + "-tk")
        self.push(short)
        self.root.update()
        shown = view.branch.cget("text")
        self.assertTrue(shown.startswith("loop/") and shown.endswith("-tk"))
        self.assertIn("…", shown)
        self.assertEqual(view.project.cget("text"), "proj")

    def test_pill_keyboard_and_pointer_states(self) -> None:
        """Enter and Space activate; hover and pressed show; disabled ignores everything."""
        self.push(row())
        view = self.app.cards[SID]
        hits: list[str] = []
        btn = view.copy_btn
        btn.command = lambda: hits.append("go")
        self.assertEqual(btn._on_return(None), "break")
        self.assertEqual(btn._on_key_down(None), "break")
        self.assertTrue(btn.pressed)
        btn._on_key_up(None)
        self.assertFalse(btn.pressed)
        self.assertEqual(hits, ["go", "go"])
        btn._on_enter(None)
        self.assertTrue(btn.hover)
        btn._on_press(None)
        btn._on_release(None)  # still hovering: activates
        self.assertEqual(len(hits), 3)
        btn._on_leave(None)
        self.assertFalse(btn.hover)
        btn._on_press(None)
        btn._on_leave(None)
        btn._on_release(None)  # pointer left before release: no activation
        self.assertEqual(len(hits), 3)
        btn.set_enabled(False)
        btn._on_return(None)
        btn._on_key_down(None)
        btn._on_key_up(None)
        self.assertEqual(len(hits), 3)
        self.assertEqual(str(btn.cget("takefocus")), "0")

    def test_disabled_open_looks_different(self) -> None:
        """The disabled Open paints with the disabled fill and keeps its label."""
        import theme

        self.push(row(can_open=False))
        btn = self.app.cards[SID].open_btn
        fill, _border, text = btn.colours()
        self.assertEqual(
            (fill, text), (theme.LIGHT.disabled_fill, theme.LIGHT.disabled_text)
        )
        self.assertEqual(btn.text, "Open")

    def test_focus_ring_follows_keyboard_focus(self) -> None:
        """Focusing a pill or the card draws a ring; leaving removes it."""
        self.push(row())
        self.root.update()
        view = self.app.cards[SID]
        self.root.deiconify()  # focus needs a mapped window
        view.open_btn.set_enabled(True)
        view.open_btn.focus_force()
        self.root.update()
        self.assertTrue(view.open_btn.focused)
        view.frame.focus_force()
        self.root.update()
        self.assertFalse(view.open_btn.focused)
        self.assertTrue(view.surface.focused)

    def test_tab_order_cards_before_footer(self) -> None:
        """Tab visits the theme button, the card, its three pills in visual order, then the footer."""
        self.push(row())
        self.root.deiconify()  # focus traversal only visits mapped widgets
        self.root.update()
        view = self.app.cards[SID]
        view.open_btn.set_enabled(True)
        expected = [
            view.surface,
            view.open_btn,
            view.copy_btn,
            view.dismiss_btn,
            self.app.sound,
            self.app.pin,
        ]
        walker: tk.Misc = self.app.theme_btn
        walked = []
        for _ in expected:
            walker = walker.tk_focusNext()
            walked.append(walker)
        self.assertEqual(walked, expected)

    def test_long_branch_is_ellipsized_and_age_stays(self) -> None:
        """An over-long branch is cut with an ellipsis; the age label stays packed."""
        self.push(row(branch="loop/" + "very-long-branch-name-" * 8))
        self.root.update()
        view = self.app.cards[SID]
        self.assertIn("…", view.branch.cget("text"))
        self.assertEqual(view.age.winfo_manager(), "pack")
        self.assertLessEqual(
            view.age.winfo_x() + view.age.winfo_width(), view.surface.winfo_width()
        )

    def test_count_pill_and_announcement(self) -> None:
        """The pill shows the count; the screen-reader line names the newest new entry."""
        rows = self.three()
        self.push(*rows[:2])
        self.push(*rows)
        self.assertEqual(self.app.announcement, "3 in the loop. New plan in proj")
        self.assertEqual(self.app.count.text, "3")

    def test_banner_uses_pinned_colours(self) -> None:
        """The banner colours come from the palette in both themes."""
        import theme

        for mode_dark in (False, True):
            self.dark = mode_dark
            self.app._drain()
            palette = theme.DARK if mode_dark else theme.LIGHT
            self.assertEqual(self.app.banner.cget("fg"), palette.on_clay)
            self.assertEqual(self.app.banner.cget("bg"), palette.clay)


@unittest.skipUnless(sys.platform == "win32" and tk is not None, "needs Windows and Tk")
class WidgetHelperTests(unittest.TestCase):
    """Small widget helpers that need a real Tk font."""

    def test_ellipsize(self) -> None:
        """Fits unchanged; too long is cut to fit with an ellipsis; tiny width gives just one."""
        import widgets
        from tkinter import font as tkfont

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        font = tkfont.Font(root=root, family="Segoe UI", size=10)
        self.assertEqual(widgets.ellipsize(font, "main", 500), "main")
        cut = widgets.ellipsize(font, "x" * 80, 100)
        self.assertTrue(cut.endswith("…"))
        self.assertLessEqual(font.measure(cut), 100)
        self.assertEqual(widgets.ellipsize(font, "x" * 80, 1), "…")
        self.assertEqual(widgets.ellipsize(font, "", 1), "")
        self.assertEqual(widgets.ellipsize_middle(font, "main", 500), "main")
        mid = widgets.ellipsize_middle(font, "loop/" + "x" * 60 + "-tk", 120)
        self.assertTrue(mid.startswith("loop") and mid.endswith("tk") and "…" in mid)
        self.assertLessEqual(font.measure(mid), 120)
        self.assertEqual(widgets.ellipsize_middle(font, "x" * 50, 1), "…")


class ThemeGlueTests(unittest.TestCase):
    """The registry, title bar and screen helpers degrade safely."""

    def test_system_prefers_dark_reads_apps_use_light_theme(self) -> None:
        """AppsUseLightTheme 0 means dark; 1 light; a missing key means light."""
        fake = mock.MagicMock()
        fake.HKEY_CURRENT_USER = 1
        key = fake.OpenKey.return_value.__enter__.return_value
        with mock.patch.object(_win, "is_windows", return_value=True), mock.patch.dict(
            sys.modules, {"winreg": fake}
        ):
            fake.QueryValueEx.return_value = (0, 4)
            self.assertTrue(_win.system_prefers_dark())
            fake.QueryValueEx.assert_called_with(key, "AppsUseLightTheme")
            fake.QueryValueEx.return_value = (1, 4)
            self.assertFalse(_win.system_prefers_dark())
            fake.OpenKey.side_effect = OSError("no key")
            self.assertFalse(_win.system_prefers_dark())

    def test_non_windows_theme_helpers_are_noops(self) -> None:
        """Off Windows: light, no title bar call, no screen."""
        with mock.patch.object(_win, "is_windows", return_value=False):
            self.assertFalse(_win.system_prefers_dark())
            _win.set_dark_titlebar(0, True)
            self.assertIsNone(_win.virtual_screen())

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_titlebar_failure_is_swallowed(self) -> None:
        """A bad handle never raises (the tint is cosmetic)."""
        _win.set_dark_titlebar(0, True)
        _win.set_dark_titlebar(-1, False)

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_virtual_screen_is_a_real_rectangle(self) -> None:
        """The desktop rectangle has positive width and height."""
        left, top, right, bottom = _win.virtual_screen() or (0, 0, 0, 0)
        self.assertGreater(right - left, 0)
        self.assertGreater(bottom - top, 0)


if __name__ == "__main__":
    unittest.main()
