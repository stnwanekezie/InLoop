"""Canvas controls for the InLoop window: pills, switches, rounded cards, tooltips.

Why: Tk buttons and frames are square and ignore themes, so every shape the owner asked for
(pill buttons, rounded cards, a slim scrollbar, switches, icons) is a focusable canvas whose
shapes are anti-aliased sprites from ``raster`` (Tk's own canvas shapes and font glyphs are
jagged). Text is always real Tk text drawn over the sprite, never baked into an image, so
ClearType rendering is kept. Each control is a Tab stop with a visible ring, activates on Enter
and Space, and shows hover, pressed and disabled looks. Only the main thread touches these.
Stdlib only (tkinter).
"""

from __future__ import annotations

import base64
import tkinter as tk
from collections.abc import Callable
from tkinter import font as tkfont

import raster
import theme
from theme import Palette, scaled

SIZE = 10  # points: the minimum text size
HOVER_DELAY_MS = 450
PHOTO_CACHE_MAX = 256


def dpi_scale(root: tk.Misc) -> float:
    """Return the display scale (1.0 at 96 dpi) so pixel measurements follow Windows scaling."""
    try:
        return max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
    except tk.TclError:
        return 1.0


def pick_family(root: tk.Misc, candidates: tuple[str, ...]) -> str:
    """Return the first installed font family among ``candidates`` (else the last one)."""
    installed = {name.lower() for name in tkfont.families(root)}
    for name in candidates:
        if name.lower() in installed:
            return name
    return candidates[-1]


def ellipsize(font: tkfont.Font, text: str, max_px: int) -> str:
    """Return ``text`` cut with an ellipsis so it measures at most ``max_px`` (Tk labels cannot)."""
    if font.measure(text) <= max_px:
        return text
    low, high = 0, len(text)
    while low < high:  # longest prefix that still fits with the ellipsis
        mid = (low + high + 1) // 2
        if font.measure(text[:mid] + "…") <= max_px:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…" if low else "…"


def ellipsize_middle(font: tkfont.Font, text: str, max_px: int) -> str:
    """Return ``text`` with its middle replaced by an ellipsis so it measures at most ``max_px``.

    Branch names carry their meaning at both ends (``loop/`` prefix and the topic suffix).
    """
    if font.measure(text) <= max_px:
        return text
    low, high = 0, len(text)
    while low < high:  # most characters kept in total (split evenly) that still fit
        mid = (low + high + 1) // 2
        head, tail = (mid + 1) // 2, mid // 2
        shown = text[:head] + "…" + (text[len(text) - tail :] if tail else "")
        if font.measure(shown) <= max_px:
            low = mid
        else:
            high = mid - 1
    head, tail = (low + 1) // 2, low // 2
    return text[:head] + "…" + (text[len(text) - tail :] if tail else "")


class Sprites:
    """Anti-aliased ``PhotoImage`` sprites for one Tk root, cached by their arguments.

    Callers keep their own reference to every image they show (Tk deletes an image when its last
    Python reference goes), so the cache may be cleared wholesale when it grows during a resize.
    """

    def __init__(self, root: tk.Misc) -> None:
        """Bind the cache to ``root``."""
        self.root = root
        self._photos: dict[tuple[object, ...], tk.PhotoImage] = {}

    def _photo(self, key: tuple[object, ...], png: bytes) -> tk.PhotoImage:
        """Return the cached image for ``key``, creating it from ``png`` on first use."""
        photo = self._photos.get(key)
        if photo is None:
            if len(self._photos) >= PHOTO_CACHE_MAX:
                self._photos.clear()
            photo = tk.PhotoImage(master=self.root, data=base64.b64encode(png))
            self._photos[key] = photo
        return photo

    def rect(
        self,
        width: int,
        height: int,
        radius: float,
        fill: str | None,
        border: str | None = None,
        border_w: float = 1.0,
    ) -> tk.PhotoImage:
        """Return a rounded rectangle (a pill when ``radius`` is half the height; a ring if no fill)."""
        w, h = max(2, int(width)), max(2, int(height))
        key = ("rect", w, h, round(radius, 2), fill, border, round(border_w, 2))
        return self._photo(key, raster.rect_png(w, h, radius, fill, border, border_w))

    def disc(self, diameter: int, colour: str) -> tk.PhotoImage:
        """Return a filled disc."""
        return self.rect(diameter, diameter, diameter / 2, colour)

    def icon(self, name: str, size_px: int, colour: str) -> tk.PhotoImage:
        """Return icon ``name`` on a ``size_px`` square in ``colour``."""
        key = ("icon", name, size_px, colour)
        return self._photo(key, raster.icon_png(name, size_px, colour))


def sprites_for(widget: tk.Misc) -> Sprites:
    """Return the sprite cache of the widget's root (created on first use, dies with the root)."""
    root = (
        widget._root()
    )  # noqa: SLF001  tkinter's documented way to reach the toplevel Tk
    cache = getattr(root, "inloop_sprites", None)
    if cache is None:
        cache = Sprites(root)
        root.inloop_sprites = cache
    return cache


def set_image(label: tk.Label, image: tk.PhotoImage) -> None:
    """Show ``image`` on a label and keep the Python reference alive on it."""
    label.configure(image=image)
    label.image = image  # type: ignore[attr-defined]


class Themer:
    """Re-colour plain Tk widgets on a theme change without rebuilding anything.

    ``add`` maps Tk options to ``Palette`` field names (``bg="card"``); ``apply`` reads the
    fields off the new palette. Custom callbacks cover widgets that need more than options.
    """

    def __init__(self) -> None:
        """Start empty."""
        self._items: list[tuple[tk.Misc, dict[str, str]]] = []
        self._callbacks: list[Callable[[Palette], None]] = []

    def add(self, widget: tk.Misc, **options: str) -> tk.Misc:
        """Track ``widget`` and return it so calls can be chained into a constructor."""
        self._items.append((widget, options))
        return widget

    def on_change(self, callback: Callable[[Palette], None]) -> None:
        """Register a callback run with the palette on every change."""
        self._callbacks.append(callback)

    def apply(self, palette: Palette) -> None:
        """Re-colour every tracked widget; widgets already destroyed are skipped."""
        for widget, options in self._items:
            try:
                widget.configure(
                    **{opt: getattr(palette, attr) for opt, attr in options.items()}
                )
            except tk.TclError:
                continue
        for callback in self._callbacks:
            callback(palette)


class Control(tk.Canvas):
    """A focusable canvas control with hover, pressed, focus and disabled state.

    Subclasses implement ``paint`` (called after the canvas is cleared) and call ``resize``.
    The ``surface`` is the ``Palette`` field the control sits on, so sprite corners blend in.
    """

    def __init__(
        self,
        parent: tk.Misc,
        command: Callable[[], None] | None,
        palette: Palette,
        scale: float,
        surface: str = "card",
    ) -> None:
        """Create the canvas, bind pointer and keyboard handling."""
        super().__init__(parent, highlightthickness=0, bd=0, takefocus=True)
        self.command = command
        self.palette = palette
        self.scale = scale
        self.surface = surface
        self.hover = False
        self.pressed = False
        self.focused = False
        self.enabled = True
        self.margin = scaled(2, scale)  # room for the focus ring around the shape
        self.refs: list[tk.PhotoImage] = (
            []
        )  # images on show (Tk drops an unreferenced image)
        self.configure(cursor="hand2")
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self.bind("<FocusIn>", lambda e: self._set_focus(True), add="+")
        self.bind("<FocusOut>", lambda e: self._set_focus(False), add="+")
        self.bind("<KeyPress-space>", self._on_key_down, add="+")
        self.bind("<KeyRelease-space>", self._on_key_up, add="+")
        self.bind("<Return>", self._on_return, add="+")

    @property
    def state(self) -> str:
        """Return ``normal`` or ``disabled`` (the names a Tk button uses)."""
        return "normal" if self.enabled else "disabled"

    def surface_colour(self) -> str:
        """Return the colour behind the control."""
        return str(getattr(self.palette, self.surface))

    def resize(self, width: int, height: int) -> None:
        """Set the canvas size in pixels."""
        self.configure(width=width, height=height)

    def paint(self) -> None:
        """Draw the control (overridden)."""

    def refresh(self) -> None:
        """Repaint from the current state."""
        self.configure(bg=self.surface_colour())
        self.delete("all")
        self.refs = []
        self.paint()

    def put(self, image: tk.PhotoImage, x: float, y: float, anchor: str = "nw") -> None:
        """Place a sprite on the canvas and keep it referenced."""
        self.refs.append(image)
        self.create_image(round(x), round(y), image=image, anchor=anchor)

    def retheme(self, palette: Palette) -> None:
        """Switch to ``palette`` and repaint (focus state is untouched)."""
        self.palette = palette
        self.refresh()

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable; a disabled control leaves the Tab order."""
        self.enabled = enabled
        self.hover = self.pressed = False
        self.configure(takefocus=enabled, cursor="hand2" if enabled else "arrow")
        self.refresh()

    def invoke(self) -> None:
        """Run the command (nothing when disabled), like ``Button.invoke``."""
        if self.enabled and self.command is not None:
            self.command()

    def ring(self, width: int, height: int, radius: float) -> None:
        """Draw the keyboard focus ring (a 2 px outline) around the whole canvas."""
        sp = sprites_for(self)
        self.put(
            sp.rect(width, height, radius, None, self.palette.focus, 2 * self.scale),
            0,
            0,
        )

    def _on_enter(self, _e: object) -> None:
        """Hover look."""
        if self.enabled:
            self.hover = True
            self.refresh()

    def _on_leave(self, _e: object) -> None:
        """Clear hover and a half-finished press."""
        self.hover = self.pressed = False
        self.refresh()

    def _on_press(self, _e: object) -> None:
        """Pressed look and keyboard focus."""
        if self.enabled:
            self.pressed = True
            self.focus_set()
            self.refresh()

    def _on_release(self, _e: object) -> None:
        """Activate when the pointer is still over the control."""
        fire = self.pressed and self.hover
        self.pressed = False
        self.refresh()
        if fire:
            self.invoke()

    def _set_focus(self, focused: bool) -> None:
        """Show or hide the focus ring."""
        self.focused = focused
        self.refresh()

    def _on_key_down(self, _e: object) -> str:
        """Space shows the pressed look; it activates on release."""
        if self.enabled:
            self.pressed = True
            self.refresh()
        return "break"

    def _on_key_up(self, _e: object) -> str:
        """Space activates."""
        fire = self.pressed
        self.pressed = False
        self.refresh()
        if fire:
            self.invoke()
        return "break"

    def _on_return(self, _e: object) -> str:
        """Enter activates."""
        self.invoke()
        return "break"


class PillButton(Control):
    """A fully rounded button: ``primary`` (filled ink), ``outline`` or ``plain`` (text only)."""

    ICON_GAP = 6  # px at 100% between a leading icon and the label

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None] | None,
        style: str,
        palette: Palette,
        scale: float,
        family: str,
        surface: str = "card",
        icon: str | None = None,
    ) -> None:
        """Measure the label (and optional leading icon) and size the canvas around it."""
        super().__init__(parent, command, palette, scale, surface)
        self.style = style
        self.text = text
        self.icon = icon
        self.icon_px = scaled(14, scale) if icon else 0
        self.font = tkfont.Font(root=parent, family=family, size=SIZE)
        self._size()
        self.refresh()

    def _size(self) -> None:
        """Size the canvas to the label plus pill padding and the ring margin."""
        extra = self.icon_px + scaled(self.ICON_GAP, self.scale) if self.icon else 0
        width, height = theme.pill_size(
            self.font.measure(self.text) + extra,
            self.font.metrics("linespace"),
            self.scale,
        )
        self.pill = (width, height)
        self.resize(width + 2 * self.margin, height + 2 * self.margin)

    def set_text(self, text: str) -> None:
        """Change the label and resize."""
        self.text = text
        self._size()
        self.refresh()

    def colours(self) -> tuple[str, str, str]:
        """Return (fill, border, text) for the current style and state, all from the palette."""
        p = self.palette
        if self.style == "primary":
            if not self.enabled:
                return p.disabled_fill, p.outline, p.disabled_text
            fill = (
                p.open_press
                if self.pressed
                else p.open_hover if self.hover else p.open_fill
            )
            return fill, fill, p.on_open
        surface = self.surface_colour()
        fill = p.press_fill if self.pressed else p.hover_fill if self.hover else surface
        if self.style == "outline":
            return fill, p.outline, p.ink
        return fill, fill, p.ink if self.hover or self.pressed else p.muted

    def paint(self) -> None:
        """Draw the anti-aliased pill and its border, then the label (real text) over it."""
        width, height = self.pill
        m = self.margin
        fill, border, text = self.colours()
        sp = sprites_for(self)
        self.put(
            sp.rect(
                width,
                height,
                height / 2,
                fill,
                border if border != fill else None,
                self.scale,
            ),
            m,
            m,
        )
        centre_y = m + height // 2
        label_x = m + width / 2
        if self.icon:
            gap = scaled(self.ICON_GAP, self.scale)
            span = self.icon_px + gap + self.font.measure(self.text)
            left = m + (width - span) / 2
            self.put(
                sp.icon(self.icon, self.icon_px, text),
                left,
                centre_y - self.icon_px / 2,
            )
            label_x = left + self.icon_px + gap + self.font.measure(self.text) / 2
        self.create_text(
            round(label_x), centre_y, text=self.text, fill=text, font=self.font
        )
        if self.focused:
            self.ring(2 * m + width, 2 * m + height, (height + 2 * m) / 2)


class ThemeButton(Control):
    """A round icon button that cycles the theme; the icon shows the current mode."""

    def __init__(
        self,
        parent: tk.Misc,
        command: Callable[[], None] | None,
        palette: Palette,
        scale: float,
        mode: theme.ThemeMode,
    ) -> None:
        """Create the 32 px button for ``mode``."""
        super().__init__(parent, command, palette, scale, surface="strip")
        self.mode = mode
        self.diameter = scaled(32, scale)
        self.resize(self.diameter + 2 * self.margin, self.diameter + 2 * self.margin)
        self.refresh()

    def set_mode(self, mode: theme.ThemeMode) -> None:
        """Show the icon for ``mode``."""
        self.mode = mode
        self.refresh()

    def paint(self) -> None:
        """Draw the hover disc, the icon and the ring."""
        p, m, d = self.palette, self.margin, self.diameter
        sp = sprites_for(self)
        if self.hover or self.pressed:
            self.put(sp.disc(d, p.press_fill if self.pressed else p.hover_fill), m, m)
        px = scaled(18, self.scale)
        self.put(
            sp.icon(f"theme_{self.mode}", px, p.ink), m + (d - px) / 2, m + (d - px) / 2
        )
        if self.focused:
            self.ring(2 * m + d, 2 * m + d, (d + 2 * m) / 2)


class Toggle(Control):
    """A switch with an icon and a label to its right (``Sound on``, ``Keep on top``)."""

    def __init__(
        self,
        parent: tk.Misc,
        labels: tuple[str, str],
        icons: tuple[str, str],
        value: bool,
        on_change: Callable[[bool], None] | None,
        palette: Palette,
        scale: float,
        family: str,
    ) -> None:
        """Create the switch; ``labels`` and ``icons`` are (when off, when on)."""
        super().__init__(parent, None, palette, scale, surface="bg")
        self.labels = labels
        self.icons = icons
        self.value = value
        self.on_change = on_change
        self.command = self.flip
        self.font = tkfont.Font(root=parent, family=family, size=SIZE)
        self.track = (scaled(34, scale), scaled(18, scale))
        self.gap = scaled(8, scale)
        self.icon_px = scaled(16, scale)
        text_w = max(self.font.measure(t) for t in labels)
        height = max(self.track[1], self.font.metrics("linespace")) + scaled(10, scale)
        self.height_px = height
        self.resize(
            2 * self.margin + self.track[0] + 2 * self.gap + self.icon_px + text_w + 4,
            height,
        )
        self.refresh()

    def flip(self) -> None:
        """Toggle the value and tell the owner."""
        self.set_value(not self.value)
        if self.on_change is not None:
            self.on_change(self.value)

    def set_value(self, value: bool) -> None:
        """Set the value without notifying (the owner changed it)."""
        self.value = value
        self.refresh()

    def paint(self) -> None:
        """Draw the track, knob, icon, label (real text) and ring."""
        p, m = self.palette, self.margin
        tw, th = self.track
        sp = sprites_for(self)
        h = self.height_px
        top = (h - th) // 2
        track = p.clay if self.value else p.outline
        self.put(sp.rect(tw, th, th / 2, track), m, top)
        knob = th - scaled(6, self.scale)
        pad = (th - knob) // 2
        kx = m + tw - knob - pad if self.value else m + pad
        self.put(sp.disc(knob, p.on_clay if self.value else p.card), kx, top + pad)
        x = m + tw + self.gap
        self.put(
            sp.icon(self.icons[1 if self.value else 0], self.icon_px, p.ink),
            x,
            h / 2 - self.icon_px / 2,
        )
        self.create_text(
            round(x + self.icon_px + self.gap),
            h // 2,
            text=self.labels[1 if self.value else 0],
            anchor="w",
            fill=p.ink,
            font=self.font,
        )
        if self.focused:
            self.ring(int(self.cget("width")), h, scaled(10, self.scale))


class CountPill(tk.Canvas):
    """The clay count pill in the title strip (not interactive)."""

    def __init__(
        self, parent: tk.Misc, palette: Palette, scale: float, family: str
    ) -> None:
        """Create an empty pill."""
        super().__init__(parent, highlightthickness=0, bd=0)
        self.palette = palette
        self.scale = scale
        self.font = tkfont.Font(root=parent, family=family, size=SIZE, weight="bold")
        self.text = "0"
        self.image: tk.PhotoImage | None = None
        self.refresh()

    def set_text(self, text: str) -> None:
        """Show ``text`` (the count)."""
        self.text = text
        self.refresh()

    def retheme(self, palette: Palette) -> None:
        """Switch palette and repaint."""
        self.palette = palette
        self.refresh()

    def refresh(self) -> None:
        """Repaint the pill sized to its text."""
        p = self.palette
        h = scaled(22, self.scale)
        w = max(h, self.font.measure(self.text) + 2 * scaled(9, self.scale))
        self.configure(width=w, height=h, bg=p.strip)
        self.delete("all")
        self.image = sprites_for(self).rect(w, h, h / 2, p.clay)
        self.create_image(0, 0, image=self.image, anchor="nw")
        self.create_text(
            round(w / 2), h // 2, text=self.text, fill=p.on_clay, font=self.font
        )


class CardSurface(tk.Canvas):
    """A rounded, bordered card: a sprite behind an inner frame that holds the content.

    The canvas is the focus stop for the card (Up/Down, Delete, Enter); its height follows the
    inner frame. The inner frame is inset so its square corners never poke out of the curve.
    """

    def __init__(self, parent: tk.Misc, palette: Palette, scale: float) -> None:
        """Create the surface and its content frame."""
        super().__init__(parent, highlightthickness=0, bd=0, takefocus=True)
        self.palette = palette
        self.scale = scale
        self.focused = False
        self.image: tk.PhotoImage | None = None
        self.pad_x = scaled(14, scale)
        self.pad_y = scaled(12, scale)
        self.inner = tk.Frame(self, bg=palette.card)
        self._window = self.create_window(
            self.pad_x, self.pad_y, window=self.inner, anchor="nw"
        )
        self.bind("<Configure>", self._on_resize, add="+")
        self.inner.bind("<Configure>", self._on_inner, add="+")
        self.bind("<FocusIn>", lambda e: self.set_focused(True), add="+")
        self.bind("<FocusOut>", lambda e: self.after_idle(self.sync_focus), add="+")
        self.refresh()

    def content_width(self, width: int) -> int:
        """Return the inner frame width for a canvas ``width``."""
        return max(1, width - 2 * self.pad_x)

    def _on_resize(self, event: tk.Event) -> None:
        """Fit the content to the new width and repaint the background."""
        self.itemconfigure(self._window, width=self.content_width(event.width))
        self.refresh()

    def _on_inner(self, _e: object) -> None:
        """Grow or shrink with the content."""
        wanted = self.inner.winfo_reqheight() + 2 * self.pad_y
        if int(self.cget("height")) != wanted:
            self.configure(height=wanted)

    def sync_focus(self) -> None:
        """Show the ring when focus is on the card or anything inside it."""
        try:
            current = self.focus_get()
        except (KeyError, tk.TclError):
            current = None
        inside = current is not None and str(current).startswith(str(self))
        self.set_focused(inside)

    def set_focused(self, focused: bool) -> None:
        """Change the ring and repaint."""
        if focused != self.focused:
            self.focused = focused
            self.refresh()

    def retheme(self, palette: Palette) -> None:
        """Switch palette and repaint."""
        self.palette = palette
        self.inner.configure(bg=palette.card)
        self.refresh()

    def refresh(self) -> None:
        """Repaint the rounded background (hairline border, or the 2 px ring when focused)."""
        p = self.palette
        self.configure(bg=p.bg)
        self.delete("card")
        w = max(2, self.winfo_width())
        h = max(2, int(self.cget("height")))
        radius = scaled(theme.CARD_RADIUS_PX, self.scale)
        border_w = 2 * self.scale if self.focused else self.scale
        self.image = sprites_for(self).rect(
            w, h, radius, p.card, p.focus if self.focused else p.card_border, border_w
        )
        self.create_image(0, 0, image=self.image, anchor="nw", tags="card")
        self.tag_lower("card")


class SlimScrollbar(tk.Canvas):
    """A thin rounded scroll thumb (the native scrollbar cannot be themed)."""

    def __init__(
        self,
        parent: tk.Misc,
        command: Callable[..., object],
        palette: Palette,
        scale: float,
    ) -> None:
        """Create the bar; ``command`` is the target's ``yview``."""
        super().__init__(parent, highlightthickness=0, bd=0, width=scaled(10, scale))
        self.command = command
        self.palette = palette
        self.first, self.last = 0.0, 1.0
        self.grab_offset = 0.0
        self.image: tk.PhotoImage | None = None
        self.bind("<Configure>", lambda e: self.refresh(), add="+")
        self.bind("<ButtonPress-1>", self._press, add="+")
        self.bind("<B1-Motion>", self._drag, add="+")

    def set(self, first: str | float, last: str | float) -> None:
        """Receive the view fractions from the scrolled canvas."""
        self.first, self.last = float(first), float(last)
        self.refresh()

    def retheme(self, palette: Palette) -> None:
        """Switch palette and repaint."""
        self.palette = palette
        self.refresh()

    def refresh(self) -> None:
        """Draw the thumb sprite, or nothing when everything fits."""
        self.configure(bg=self.palette.bg)
        self.delete("all")
        if self.last - self.first >= 0.999:
            return
        h = max(1, self.winfo_height())
        w = int(self.cget("width"))
        top = round(self.first * h)
        thumb_h = max(24, round((self.last - self.first) * h))
        thumb_w = max(4, w // 2)
        self.image = sprites_for(self).rect(
            thumb_w, thumb_h, thumb_w / 2, self.palette.outline
        )
        self.create_image((w - thumb_w) // 2, top, image=self.image, anchor="nw")

    def _press(self, event: tk.Event) -> None:
        """Remember where on the thumb the drag started, or jump when pressed on the track."""
        h = max(1, self.winfo_height())
        if self.first * h <= event.y <= self.last * h:
            self.grab_offset = event.y / h - self.first
        else:
            self.grab_offset = (self.last - self.first) / 2
            self._drag(event)

    def _drag(self, event: tk.Event) -> None:
        """Scroll so the thumb follows the pointer."""
        h = max(1, self.winfo_height())
        self.command("moveto", max(0.0, min(1.0, event.y / h - self.grab_offset)))


class Tooltip:
    """A small themed hint shown on hover or keyboard focus after a short delay."""

    def __init__(
        self,
        widget: tk.Misc,
        text: Callable[[], str],
        palette: Callable[[], Palette],
        family: str,
        wrap: int = 240,
    ) -> None:
        """Bind to ``widget``; ``text`` and ``palette`` are read when the tip is shown."""
        self.widget = widget
        self.text = text
        self.palette = palette
        self.family = family
        self.wrap = wrap
        self.tip: tk.Toplevel | None = None
        self._job: str | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<FocusIn>", self._schedule, add="+")
        for sequence in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<Destroy>"):
            widget.bind(sequence, self.hide, add="+")

    def _schedule(self, _e: object = None) -> None:
        """Show after a short delay (a quick pass-over should not flash a tip)."""
        self.hide()
        self._job = self.widget.after(HOVER_DELAY_MS, self.show)

    def show(self) -> None:
        """Create the tip window just below the widget."""
        self._job = None
        message = self.text()
        if not message or self.tip is not None:
            return
        p = self.palette()
        try:
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.configure(bg=p.open_fill)
            tk.Label(
                tip,
                text=message,
                bg=p.open_fill,
                fg=p.on_open,
                font=(self.family, SIZE),
                justify="left",
                wraplength=self.wrap,
                padx=10,
                pady=6,
            ).pack()
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip.wm_geometry(f"+{x}+{y}")
        except tk.TclError:
            return
        self.tip = tip

    def hide(self, _e: object = None) -> None:
        """Cancel a pending tip and close a shown one."""
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
        if self.tip is not None:
            try:
                self.tip.destroy()
            except tk.TclError:
                pass
            self.tip = None
