"""Native Tk window for InLoop (part B: Claude-style look, light and dark, rounded cards).

Why: a browser tab cannot be a small always-on-top window with a native sound, so this replaces
the web front-end. Only the main thread touches widgets; a daemon worker polls
``Board.listing()`` and the window drains its queue every 250 ms. Cards are updated in place by
id so keyboard focus survives the 2 s refresh, and a theme switch only re-colours widgets (it
never rebuilds the list). Shapes Tk cannot draw (pills, rounded cards) live in ``widgets``;
colours and geometry in ``theme``; remembered state in ``windowstate``. Stdlib only (tkinter).

    pythonw board_tk.pyw [--data-dir DIR] [--force]
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import font as tkfont

import _win
import attention_common as common
import backfill
import install
import metadata
import theme
import viewmodel as vm
import widgets
import windowstate
from server import Board
from theme import Palette, scaled
from viewmodel import Card, Command, Notice, Snapshot, Worker
from widgets import PillButton, Themer, Tooltip

SIZE = widgets.SIZE  # points: the minimum text size
RAISE_POLL_MS = 250
NOTICE_MS = 6000
BACKFILL_WAIT_S = 120  # give up waiting for the first session scan after this long
SAVE_DEBOUNCE_MS = 500
MIN_SIZE = windowstate.MIN_SIZE
OUTER_PAD = 10  # px each side of a card column


class CardView:
    """The widgets of one card; ``apply`` updates them in place and ``retheme`` re-colours them."""

    def __init__(self, app: App, parent: tk.Widget, card: Card) -> None:
        """Build the rounded card for ``card`` (the surface is the focusable stop)."""
        self.app = app
        self.id = card.id
        p = app.palette
        self.surface = widgets.CardSurface(parent, p, app.scale)
        self.frame = self.surface
        self.themer = Themer()
        inner = self.surface.inner
        top = tk.Frame(inner, bg=p.card)
        top.pack(fill="x")
        self.dot = tk.Label(
            top, bg=p.card, bd=0
        )  # an anti-aliased disc sprite, set below
        self.dot.pack(side="left")
        self.kind = tk.Label(
            top, bg=p.card, fg=p.muted, font=(app.body, SIZE - 1, "bold")
        )
        self.kind.pack(side="left", padx=(4, 0))
        self.message = tk.Label(
            inner, bg=p.card, fg=p.ink, anchor="w", justify="left", wraplength=app.wrap
        )
        self.message.pack(fill="x", pady=(6, 4))
        line = tk.Frame(inner, bg=p.card)
        line.pack(fill="x")
        self.age = tk.Label(line, bg=p.card, fg=p.muted, font=(app.body, SIZE))
        self.age.pack(side="right")  # packed first so a long branch never pushes it out
        self.project = tk.Label(line, bg=p.card, fg=p.ink, font=(app.body, SIZE))
        self.project.pack(side="left")
        self.glyph = tk.Label(line, bg=p.card, bd=0)  # git-branch icon sprite
        self.branch = tk.Label(line, bg=p.card, fg=p.muted, font=(app.body, SIZE))
        self.line_font = tkfont.Font(root=parent, family=app.body, size=SIZE)
        self.buttons = tk.Frame(inner, bg=p.card)
        self.buttons.pack(fill="x", pady=(8, 0))
        # Created in visual order so Tab follows the eye: Open, Resume cmd, Dismiss.
        self.open_btn = self._pill("Open", self._open, "primary")
        self.copy_btn = self._pill("Resume cmd", self._copy, "outline", icon="copy")
        self.dismiss_btn = self._pill("Dismiss", self._dismiss, "plain")
        for button in (self.open_btn, self.copy_btn, self.dismiss_btn):
            button.pack(side="left", padx=(0, 4))
        Tooltip(self.copy_btn, lambda: vm.COPY_TIP, lambda: self.app.palette, app.body)
        for frame in (top, line, self.buttons):
            self.themer.add(frame, bg="card")
        self.themer.add(self.dot, bg="card")
        self.themer.add(self.glyph, bg="card")
        self.themer.add(self.kind, bg="card", fg="muted")
        self.themer.add(self.message, bg="card", fg="ink")
        self.themer.add(self.project, bg="card", fg="ink")
        self.themer.add(self.branch, bg="card", fg="muted")
        self.themer.add(self.age, bg="card", fg="muted")
        self.themer.on_change(self._recolour)
        self.focusables: list[tk.Widget] = [
            self.frame,
            self.open_btn,
            self.copy_btn,
            self.dismiss_btn,
        ]
        for widget in self.focusables:
            widget.bind("<Delete>", lambda e: self._dismiss() or "break", add="+")
            widget.bind(
                "<Up>", lambda e: app.move_focus(self.id, -1) or "break", add="+"
            )
            widget.bind(
                "<Down>", lambda e: app.move_focus(self.id, 1) or "break", add="+"
            )
            widget.bind("<FocusIn>", lambda e: app.reveal(self), add="+")
            widget.bind(
                "<FocusOut>",
                lambda e: self.surface.after_idle(self.surface.sync_focus),
                add="+",
            )
        self.frame.bind("<Return>", lambda e: self._default() or "break")
        self.card = card
        self.shown: tuple[object, ...] | None = None
        self.apply(card)

    def _pill(
        self,
        text: str,
        command: Callable[[], None],
        style: str,
        icon: str | None = None,
    ) -> PillButton:
        """Create a pill button on the card surface."""
        return PillButton(
            self.buttons,
            text,
            command,
            style,
            self.app.palette,
            self.app.scale,
            self.app.body,
            icon=icon,
        )

    def apply(self, card: Card) -> None:
        """Update every changed widget; the age ticks, the rest only when a field changed."""
        self.card = card
        self.age.configure(text=vm.age_text(card.age_s))
        if self.shown != card.display:
            self.shown = card.display
            self.kind.configure(text=card.kind_caption)
            family = self.app.mono if card.kind == "permission" else self.app.body
            self.message.configure(text=card.message, font=(family, SIZE))
            self.open_btn.set_enabled(card.can_open)
            self._recolour(self.app.palette)
            self.fit_line()

    def fit_line(self) -> None:
        """Show project and branch on one line; the age on the right always stays visible.

        The branch is the part people look for, so it is measured first: the project gives up
        width only when both do not fit, and the branch is cut in the middle (``loop/…-tk``).
        """
        card = self.card
        font = self.line_font
        room = self.app.wrap - self.age.winfo_reqwidth() - 8
        glyph_px = self.glyph.winfo_reqwidth() + 4 if card.branch else 0
        gap = 8 if card.project and card.branch else 0
        avail = max(60, room - glyph_px - gap)
        branch_w = font.measure(card.branch)
        project_w = font.measure(card.project)
        if project_w + branch_w <= avail:
            project_max = project_w
        else:
            project_max = min(project_w, max(avail * 0.35, avail - branch_w))
        project = widgets.ellipsize(font, card.project, int(project_max))
        self.project.configure(text=project)
        self.project.pack_forget()
        self.glyph.pack_forget()
        self.branch.pack_forget()
        if project:
            self.project.pack(side="left")
        if card.branch:
            shown = widgets.ellipsize_middle(
                font, card.branch, max(30, avail - font.measure(project))
            )
            self.branch.configure(text=shown)
            self.glyph.pack(side="left", padx=(8 if project else 0, 4))
            self.branch.pack(side="left")

    def _recolour(self, palette: Palette) -> None:
        """Colours that depend on the card's kind or are drawn (the branch glyph)."""
        sp = widgets.sprites_for(self.surface)
        scale = self.app.scale
        widgets.set_image(
            self.dot, sp.disc(scaled(8, scale), palette.kind_colour(self.card.kind))
        )
        widgets.set_image(
            self.glyph, sp.icon("branch", scaled(16, scale), palette.branch_icon)
        )

    def retheme(self, palette: Palette) -> None:
        """Re-colour in place (focus and the list are untouched)."""
        self.surface.retheme(palette)
        self.themer.apply(palette)
        for button in (self.open_btn, self.copy_btn, self.dismiss_btn):
            button.retheme(palette)

    def set_wrap(self, width: int) -> None:
        """Re-wrap the message and re-fit the project line to the current width."""
        self.message.configure(wraplength=width)
        self.fit_line()

    def _default(self) -> None:
        """Enter on the card: open when possible, else copy the command."""
        (self._open if self.open_btn.enabled else self._copy)()

    def _open(self) -> None:
        """Ask the worker to open this session."""
        self.app.worker.commands.put(Command("open", self.id))

    def _copy(self) -> None:
        """Copy the command (read from the local entry) to the clipboard."""
        self.app.copy_resume(self.id)

    def _dismiss(self) -> None:
        """Ask the worker to dismiss this entry."""
        self.app.worker.commands.put(Command("dismiss", self.id))


class App:
    """The window: title strip, banner, scrolling card list, footer, empty and loading states."""

    def __init__(
        self,
        root: tk.Tk,
        data_dir: Path,
        worker: Worker,
        system_dark: Callable[[], bool] = _win.system_prefers_dark,
    ) -> None:
        """Build the widgets and start draining the worker queue."""
        self.root = root
        self.data_dir = data_dir
        self.worker = worker
        self.system_dark = system_dark
        self.state = windowstate.load(data_dir)
        self.mode = self.state.theme
        self.palette = theme.resolve_palette(self.mode, system_dark())
        self.scale = widgets.dpi_scale(root)
        self.serif = widgets.pick_family(root, theme.SERIF_FONTS)
        self.mono = widgets.pick_family(root, theme.MONO_FONTS)
        self.body_font = widgets.pick_family(root, theme.BODY_FONTS)
        self.wrap = 240
        self.cards: dict[str, CardView] = {}
        self.order: list[str] = []
        self.snapshot: Snapshot | None = None
        self.newest: Card | None = None
        self.tracker = vm.ChimeTracker()
        self.errors: queue.Queue[str] = queue.Queue()
        self.error_text = ""
        self.notice_text = ""
        self.themer = Themer()
        self.muted = tk.BooleanVar(master=root, value=self.state.muted)
        self.on_top = tk.BooleanVar(master=root, value=self.state.topmost)
        self.chimes = 0
        self._save_job: str | None = None
        self._closed = False
        root.title(vm.window_title(0))
        root.geometry(self._start_geometry())
        root.minsize(*MIN_SIZE)
        root.configure(bg=self.palette.bg)
        root.report_callback_exception = self.on_ui_exception
        threading.excepthook = self.on_thread_exception
        self._build()
        root.attributes("-topmost", bool(self.on_top.get()))
        root.bind_all("<MouseWheel>", self._wheel)
        for key in ("<Control-t>", "<Control-T>"):
            root.bind_all(key, lambda e: self.cycle_theme() or "break")
        root.bind("<Configure>", self._on_root_configure, add="+")
        self._tint_titlebar()
        self._after_id = root.after(RAISE_POLL_MS, self._drain)

    def close(self) -> None:
        """Cancel the timers (the window is going away)."""
        self._closed = True
        self.root.after_cancel(self._after_id)
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
            self._save_job = None

    def on_close(self) -> None:
        """Remember the window, then close it."""
        try:
            self.save_state()
        finally:
            self.root.destroy()

    def _start_geometry(self) -> str:
        """Return the remembered ``WxH+X+Y`` clamped to the virtual screen (size only if unplaced)."""
        state = windowstate.clamp_to_screen(self.state, _win.virtual_screen())
        size = f"{state.width}x{state.height}"
        if state.x is None or state.y is None:
            return size
        return f"{size}+{state.x}+{state.y}"

    def _build(self) -> None:
        """Create the title strip, banner, status line, list and footer."""
        p, scale, t = self.palette, self.scale, self.themer
        head = tk.Frame(
            self.root, bg=p.strip, padx=scaled(14, scale), pady=scaled(8, scale)
        )
        head.pack(fill="x")
        t.add(head, bg="strip")
        self.heading = tk.Label(
            head,
            text=vm.PRODUCT,
            bg=p.strip,
            fg=p.ink,
            font=(self.serif, 15, "bold"),
        )
        self.heading.pack(side="left")
        t.add(self.heading, bg="strip", fg="ink")
        self.count = widgets.CountPill(head, p, scale, self.body_font)
        self.count.pack(side="left", padx=10)
        t.on_change(self.count.retheme)
        self.theme_btn = widgets.ThemeButton(
            head, self.cycle_theme, p, scale, self.mode
        )
        self.theme_btn.pack(side="right")
        t.on_change(self.theme_btn.retheme)
        self.announcement = vm.announcement(0, None)
        Tooltip(
            self.theme_btn,
            lambda: theme.mode_tooltip(self.mode),
            lambda: self.palette,
            self.body_font,
        )
        Tooltip(
            self.count, lambda: self.announcement, lambda: self.palette, self.body_font
        )
        self.banner = tk.Label(
            self.root,
            bg=p.clay,
            fg=p.on_clay,
            font=(self.body_font, SIZE),
            anchor="w",
            justify="left",
            wraplength=300,
            padx=12,
            pady=4,
        )
        t.add(self.banner, bg="clay", fg="on_clay")
        self.status = tk.Label(
            self.root,
            bg=p.bg,
            fg=p.muted,
            font=(self.body_font, SIZE),
            anchor="w",
            padx=12,
        )
        t.add(self.status, bg="bg", fg="muted")
        self.body = tk.Frame(self.root, bg=p.bg)
        self.body.pack(fill="both", expand=True)
        t.add(self.body, bg="bg")
        self.canvas = tk.Canvas(self.body, bg=p.bg, highlightthickness=0)
        self.scroll = widgets.SlimScrollbar(self.body, self.canvas.yview, p, scale)
        self.scroll.pack(side="right", fill="y", padx=(0, 2))
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        t.add(self.canvas, bg="bg")
        t.on_change(self.scroll.retheme)
        self.inner = tk.Frame(self.canvas, bg=p.bg, padx=OUTER_PAD)
        t.add(self.inner, bg="bg")
        self.window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.empty = tk.Label(
            self.inner,
            bg=p.bg,
            fg=p.muted,
            font=(self.body_font, SIZE),
            justify="left",
            anchor="w",
            wraplength=self.wrap,
        )
        t.add(self.empty, bg="bg", fg="muted")
        self.more = tk.Label(
            self.inner, bg=p.bg, fg=p.muted, font=(self.body_font, SIZE), anchor="w"
        )
        t.add(self.more, bg="bg", fg="muted")
        self.footer = tk.Frame(
            self.root, bg=p.bg, padx=scaled(10, scale), pady=scaled(4, scale)
        )
        t.add(self.footer, bg="bg")
        self.sound = widgets.Toggle(
            self.footer,
            ("Sound off", "Sound on"),
            ("sound_off", "sound_on"),
            not self.muted.get(),
            self._on_sound,
            p,
            scale,
            self.body_font,
        )
        self.sound.pack(side="left")
        self.pin = widgets.Toggle(
            self.footer,
            ("Keep on top", "Keep on top"),
            ("pin", "pin"),
            bool(self.on_top.get()),
            self._on_pin,
            p,
            scale,
            self.body_font,
        )
        self.pin.pack(side="right")
        t.on_change(self.sound.retheme)
        t.on_change(self.pin.retheme)
        # Created last so Tab visits the cards first, but packed first so it keeps its space.
        self.footer.pack(side="bottom", fill="x", before=self.body)
        self.count.set_text("0")

    def _on_inner(self, _event: object) -> None:
        """Keep the scroll region equal to the content."""
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event: tk.Event) -> None:
        """Make the card column follow the canvas width and re-wrap the text."""
        self.canvas.itemconfigure(self.window, width=event.width)
        self.wrap = max(
            120, event.width - 2 * OUTER_PAD - 2 * scaled(14, self.scale) - 6
        )
        self.banner.configure(wraplength=max(120, event.width - 30))
        self.empty.configure(wraplength=self.wrap)
        for view in self.cards.values():
            view.set_wrap(self.wrap)

    def _wheel(self, event: tk.Event) -> None:
        """Scroll by wheel notches (Windows delta is a multiple of 120)."""
        steps = max(1, abs(event.delta) // 120)
        self.canvas.yview_scroll(-steps if event.delta > 0 else steps, "units")

    # ---- remembered state -------------------------------------------------------------

    def _on_sound(self, on: bool) -> None:
        """Sound switch: remember the mute state."""
        self.muted.set(not on)
        self._apply_toggles()

    def _on_pin(self, on: bool) -> None:
        """Keep-on-top switch."""
        self.on_top.set(on)
        self._apply_toggles()

    def _apply_toggles(self) -> None:
        """Apply the always-on-top toggle (mute is read when a chime is due) and remember both."""
        self.root.attributes("-topmost", bool(self.on_top.get()))
        self.sound.set_value(not self.muted.get())
        self.pin.set_value(bool(self.on_top.get()))
        self.save_state()

    def _on_root_configure(self, event: tk.Event) -> None:
        """Remember the new position or size shortly after the user stops dragging."""
        if event.widget is not self.root or self._closed:
            return
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(SAVE_DEBOUNCE_MS, self.save_state)

    def save_state(self) -> None:
        """Write the remembered state; never raises (it runs from Tk callbacks and on close)."""
        try:
            self._save_state()
        except (
            Exception
        ) as exc:  # noqa: BLE001  remembering the window must never break it
            common.log_error(self.data_dir, "board-tk-save", exc)

    def _save_state(self) -> None:
        """Collect position, size, topmost, mute and theme and write ``window.json``."""
        if (
            self._save_job is not None
        ):  # a direct save supersedes the pending debounced one
            self.root.after_cancel(self._save_job)
            self._save_job = None
        state = self.state
        state.topmost = bool(self.on_top.get())
        state.muted = bool(self.muted.get())
        state.theme = self.mode
        found = windowstate.parse_geometry(self.root.geometry())
        if found and self.root.state() in ("normal", "withdrawn"):
            state.width, state.height, state.x, state.y = found
        windowstate.save(self.data_dir, state)

    # ---- theme ------------------------------------------------------------------------

    def cycle_theme(self) -> None:
        """Auto, Light, Dark: switch live and remember the choice."""
        self.mode = theme.next_mode(self.mode)
        self.theme_btn.set_mode(self.mode)
        self.sync_theme()
        self.save_state()

    def sync_theme(self) -> None:
        """Apply the palette the current mode resolves to (Auto re-reads Windows each tick)."""
        palette = theme.resolve_palette(self.mode, self.system_dark())
        if palette is self.palette:
            return
        self.palette = palette
        self.root.configure(bg=palette.bg)
        self.themer.apply(palette)
        for view in self.cards.values():
            view.retheme(palette)
        self._tint_titlebar()

    def _tint_titlebar(self) -> None:
        """Match the native title bar to the theme (needs the window to exist)."""
        self.root.update_idletasks()
        _win.set_dark_titlebar(self.root.winfo_id(), self.palette is theme.DARK)

    # ---- list -------------------------------------------------------------------------

    def reveal(self, view: CardView) -> None:
        """Scroll so the focused card is fully visible."""
        self.root.update_idletasks()
        total = max(1, self.inner.winfo_height())
        top = view.frame.winfo_y()
        bottom = top + view.frame.winfo_height()
        seen_top = self.canvas.canvasy(0)
        seen_h = self.canvas.winfo_height()
        if top < seen_top:
            self.canvas.yview_moveto(top / total)
        elif bottom > seen_top + seen_h:
            self.canvas.yview_moveto((bottom - seen_h) / total)

    def move_focus(self, item_id: str, step: int) -> None:
        """Focus the neighbouring card (Up/Down)."""
        if item_id not in self.order:
            return
        index = self.order.index(item_id) + step
        if 0 <= index < len(self.order):
            self.cards[self.order[index]].frame.focus_set()

    def copy_resume(self, item_id: str) -> None:
        """Copy ``cd <cwd> && claude --resume <id>`` for a main-turn item, else say why not."""
        command = vm.resume_for_item(self.data_dir, item_id)
        if command is None:
            self.show_notice("No command for this item.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        self.show_notice("Command copied")

    def show_notice(self, text: str) -> None:
        """Show a transient one-line notice in the banner."""
        self.notice_text = text
        self._refresh_banner()
        self.root.after(NOTICE_MS, self._clear_notice, text)

    def _clear_notice(self, text: str) -> None:
        """Drop ``text`` unless a newer notice replaced it."""
        if self.notice_text == text:
            self.notice_text = ""
            self._refresh_banner()

    def _refresh_banner(self) -> None:
        """Show the most important message: an error, a notice, or the stale warning."""
        stale = self.worker.is_stale(self.snapshot)
        text = self.error_text or self.notice_text
        if not text and stale:
            text = "Lost contact with the data folder. Showing the last list."
        if text:
            self.banner.configure(text=text)
            if not self.banner.winfo_manager():
                self.banner.pack(fill="x", before=self.body)
        elif self.banner.winfo_manager():
            self.banner.pack_forget()

    def set_error(self, text: str) -> None:
        """Show an error in the banner; it clears itself so later notices are not hidden."""
        self.error_text = text
        self._refresh_banner()
        self.root.after(NOTICE_MS, self._clear_error, text)

    def _clear_error(self, text: str) -> None:
        """Drop ``text`` unless a newer error replaced it."""
        if self.error_text == text:
            self.error_text = ""
            self._refresh_banner()

    def on_ui_exception(
        self, exc_type: type[BaseException], exc: BaseException, tb: object
    ) -> None:
        """Tk callback errors: log type and line only and show the banner (pythonw has no stderr)."""
        common.log_error(self.data_dir, "board-tk-ui", exc)
        self.set_error(
            f"Something went wrong ({exc_type.__name__}). See hook-errors.log."
        )

    def on_thread_exception(self, args: threading.ExceptHookArgs) -> None:
        """Thread errors: log, then hand the banner text to the main thread via a queue."""
        if args.exc_value is not None:
            common.log_error(self.data_dir, "board-tk-thread", args.exc_value)
        name = args.exc_type.__name__ if args.exc_type else "error"
        self.errors.put(f"Something went wrong ({name}). See hook-errors.log.")

    def _drain(self) -> None:
        """Run one drain and always reschedule, so a render error cannot freeze the window."""
        self.root.after_cancel(
            self._after_id
        )  # one timer only, even if called directly
        try:
            self._drain_once()
        finally:
            self._after_id = self.root.after(RAISE_POLL_MS, self._drain)

    def _drain_once(self) -> None:
        """Main-thread tick: theme, worker output, errors and a raise request."""
        self.sync_theme()
        latest: Snapshot | None = None
        while True:
            try:
                item = self.worker.out.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, Notice):
                self.show_notice(item.text)
                continue
            if not item.stale:
                if self.tracker.update(item.cards):
                    self.newest = max(item.cards, key=lambda c: c.ts)
                    self.chime()
            latest = item
        while not self.errors.empty():
            self.set_error(self.errors.get_nowait())
        if latest is not None:
            self.snapshot = latest
            self.render(latest)
        self._refresh_banner()
        if vm.consume_raise_flag(self.data_dir):
            self.bring_forward()

    def chime(self) -> None:
        """Play the new-entry sound on the main thread unless muted."""
        self.chimes += 1
        if not self.muted.get():
            _win.play_chime(self.root.bell)

    def bring_forward(self) -> None:
        """Lift the window when a second launch asked for it."""
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def render(self, snap: Snapshot) -> None:
        """Bring the card list in line with ``snap`` without rebuilding unchanged cards."""
        focused = self.root.focus_get()
        redraw, gone = vm.changed_ids(
            {i: v.card for i, v in self.cards.items()}, snap.cards
        )
        for item_id in gone:
            self._remove(item_id, focused)
        by_id = {c.id: c for c in snap.cards}
        for item_id in redraw:
            if item_id in self.cards:
                self.cards[item_id].apply(by_id[item_id])
            else:
                view = CardView(self, self.inner, by_id[item_id])
                view.set_wrap(self.wrap)
                self.cards[item_id] = view
        for card in snap.cards:  # ages tick even when nothing else changed
            self.cards[card.id].age.configure(text=vm.age_text(card.age_s))
        self._order([c.id for c in snap.cards])
        self._header(snap)

    def _remove(self, item_id: str, focused: object) -> None:
        """Destroy a resolved card, moving focus to a neighbour when it held focus."""
        view = self.cards.pop(item_id)
        index = self.order.index(item_id) if item_id in self.order else 0
        had_focus = isinstance(focused, tk.Widget) and str(focused).startswith(
            str(view.frame)
        )
        view.frame.destroy()
        if item_id in self.order:
            self.order.remove(item_id)
        if had_focus and self.order:
            self.cards[self.order[min(index, len(self.order) - 1)]].frame.focus_set()

    def _order(self, ids: list[str]) -> None:
        """Pack cards in listing order, repacking only when the order changed."""
        if ids == self.order and all(self.cards[i].frame.winfo_manager() for i in ids):
            return
        self.order = ids
        for item_id in ids:
            self.cards[item_id].frame.pack_forget()
        for item_id in ids:
            self.cards[item_id].frame.pack(fill="x", pady=(0, scaled(8, self.scale)))

    def _header(self, snap: Snapshot) -> None:
        """Update the count, title, +N more row, empty and loading states."""
        n = len(snap.cards) + snap.more
        self.count.set_text(str(n))
        self.announcement = vm.announcement(n, self.newest if n else None)
        self.root.title(vm.window_title(n))
        if snap.more:
            self.more.configure(text=f"+{snap.more} more")
            self.more.pack(fill="x")
        else:
            self.more.pack_forget()
        if snap.loading:
            self.status.configure(text="Loading session details…")
            self.status.pack(fill="x", before=self.body)
        else:
            self.status.pack_forget()
        if snap.cards:
            self.empty.pack_forget()
        else:
            folder = common.entries_dir(self.data_dir)
            self.empty.configure(
                text=f"{vm.EMPTY_TEXT}\n\n"
                f"Data folder: {self.data_dir}\n"
                f"entries/ folder: {'found' if folder.is_dir() else 'missing'}"
            )
            self.empty.pack(fill="x", pady=12)


def build_parser() -> argparse.ArgumentParser:
    """Return the command line parser."""
    parser = argparse.ArgumentParser(description="InLoop window")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--force", action="store_true", help="skip the venv refusal")
    return parser


def check_interpreter(force: bool) -> str | None:
    """Return a refusal message for a venv or WindowsApps interpreter, else None."""
    try:
        install.check_interpreter(Path(sys.executable), force)
    except install.InstallError as exc:
        return str(exc)
    return None


def _backfill_when_warm(meta: metadata.MetadataIndex, data_dir: Path) -> None:
    """Flag waiting sessions the hooks missed: once at start-up, then on a steady rescan.

    Why keep going: a session whose hooks never fired (a scheduled task, or hooks not installed)
    only ever shows up through its transcript, and it can start after InLoop did.
    """
    deadline = time.monotonic() + BACKFILL_WAIT_S
    while not meta.warmed and time.monotonic() < deadline:
        time.sleep(0.5)
    if meta.warmed:
        backfill.run(meta, data_dir)
    while True:
        meta.refresh()  # pick up sessions created since the last pass
        time.sleep(backfill.RESCAN_S)
        backfill.run(meta, data_dir, recent_only=True)


def main(argv: list[str] | None = None) -> int:
    """Start the window; a second launch raises the first and exits."""
    for name in ("stdout", "stderr"):  # pythonw has no console: any print would raise
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    args = build_parser().parse_args(argv)
    refusal = check_interpreter(args.force)
    if refusal:
        _win.message_box(f"InLoop will not start: {refusal}")
        return 2
    data_dir = common.resolve_data_dir(args.data_dir)
    if not _win.acquire_single_instance(data_dir):
        _win.allow_foreground()
        vm.request_raise(data_dir)
        return 0
    if not args.data_dir:  # a custom data dir is a test run: leave the real hooks alone
        install.refresh_if_stale(data_dir)
    meta = metadata.MetadataIndex(metadata.default_root(), background=True)
    board = Board(data_dir, "", meta)
    meta.warm()  # scan in a thread; the first listing shows "Loading session details"
    if not args.data_dir:  # custom data dir = test run: do not read real transcripts
        threading.Thread(
            target=_backfill_when_warm, args=(meta, data_dir), daemon=True
        ).start()
    _win.enable_dpi_awareness()
    root = tk.Tk()
    worker = Worker(
        listing=board.listing,
        warmed=lambda: meta.warmed,
        dismiss=board.dismiss,
        open_=board.open,
        on_error=lambda event, exc: common.log_error(data_dir, event, exc),
    )
    app = App(root, data_dir, worker)
    worker.start()
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    app.root.mainloop()
    worker.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
