"""Toolkit-free look of the InLoop window: palettes, theme modes, contrast and pill geometry.

Why: colours, the Auto/Light/Dark cycle and the rounded-rectangle maths are plain data work that
must be testable without Tk, winreg or ctypes (like ``viewmodel``). Every text colour is pinned
per theme here, never left to a widget default, and ``text_pairs`` lists every text/background
pair so one test can hold them all to WCAG AA (4.5:1). Stdlib only.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

SERIF_FONTS = ("Georgia", "Cambria", "Times New Roman")
BODY_FONTS = ("Segoe UI Variable Text", "Segoe UI")
MONO_FONTS = ("Consolas", "Cascadia Mono", "Courier New")
CARD_RADIUS_PX = 14  # at 100% DPI; scaled by the caller
TEXT_MIN_RATIO = 4.5  # WCAG AA for normal text


class ThemeMode(StrEnum):
    """How the theme is chosen: follow Windows, or pinned."""

    AUTO = "auto"
    LIGHT = "light"
    DARK = "dark"


MODE_LABELS = {
    ThemeMode.AUTO: "Auto (follows Windows)",
    ThemeMode.LIGHT: "Light",
    ThemeMode.DARK: "Dark",
}
_CYCLE = (ThemeMode.AUTO, ThemeMode.LIGHT, ThemeMode.DARK)


@dataclass(frozen=True)
class Palette:
    """Every colour the window uses for one theme (``#rrggbb`` strings)."""

    name: str
    bg: str
    strip: str
    card: str
    card_border: str
    ink: str
    muted: str
    clay: str
    on_clay: str
    open_fill: str
    open_hover: str
    open_press: str
    on_open: str
    outline: str
    hover_fill: str
    press_fill: str
    focus: str
    disabled_fill: str
    disabled_text: str
    permission: str
    question: str
    plan: str

    @property
    def branch_icon(self) -> str:
        """Return the branch icon colour: halfway between secondary and ink, so it reads clearly."""
        return mix(self.muted, self.ink, 0.5)

    def kind_colour(self, kind: str) -> str:
        """Return the dot colour for a card kind (unknown kinds use the secondary ink)."""
        return {
            "permission": self.permission,
            "question": self.question,
            "plan": self.plan,
        }.get(kind, self.muted)


LIGHT = Palette(
    name="light",
    bg="#f5f4ee",
    strip="#ebe9e0",
    card="#fdfcf9",
    card_border="#e3e0d5",
    ink="#1f1e1d",
    muted="#6b6963",
    clay="#b85a3a",  # owner's #c96442 gives 3.9:1 with white text; this is the nearest >= 4.5
    on_clay="#ffffff",
    open_fill="#1f1e1d",
    open_hover="#3a3935",
    open_press="#4d4b46",
    on_open="#f5f4ee",
    outline="#b5b1a2",
    hover_fill="#ebe9e0",
    press_fill="#e0ddd0",
    focus="#1f1e1d",
    disabled_fill="#ebe9e0",
    disabled_text="#6b6963",
    permission="#c47d10",  # owner's #d08a1f is 2.8:1 on the card; this reaches 3:1 for the dot
    question="#3b78c4",
    plan="#7a62c9",
)
DARK = Palette(
    name="dark",
    bg="#262624",
    strip="#1f1f1d",
    card="#30302e",
    card_border="#3f3e3a",
    ink="#eceae3",
    muted="#a8a59c",
    clay="#d97757",
    on_clay="#1f1e1d",
    open_fill="#eceae3",
    open_hover="#ffffff",
    open_press="#d2cfc6",
    on_open="#262624",
    outline="#6a6963",
    hover_fill="#3a3a37",
    press_fill="#454440",
    focus="#eceae3",
    disabled_fill="#3a3a37",
    disabled_text="#a8a59c",
    permission="#e0a23c",
    question="#6aa3e8",
    plan="#a590e8",
)


def mix(a: str, b: str, t: float) -> str:
    """Return the colour ``t`` of the way from ``a`` to ``b`` (both ``#rrggbb``)."""
    chans = [
        round(int(a[i : i + 2], 16) * (1 - t) + int(b[i : i + 2], 16) * t)
        for i in (1, 3, 5)
    ]
    return "#" + "".join(f"{c:02x}" for c in chans)


def next_mode(mode: ThemeMode) -> ThemeMode:
    """Return the next mode in the Auto, Light, Dark cycle."""
    return _CYCLE[(_CYCLE.index(mode) + 1) % len(_CYCLE)]


def parse_mode(value: object) -> ThemeMode:
    """Return the mode named by ``value`` (a saved string); anything else means Auto."""
    try:
        return ThemeMode(value)
    except ValueError:
        return ThemeMode.AUTO


def resolve_palette(mode: ThemeMode, system_dark: bool) -> Palette:
    """Return the palette for ``mode``; Auto follows the Windows app theme."""
    if mode is ThemeMode.AUTO:
        return DARK if system_dark else LIGHT
    return DARK if mode is ThemeMode.DARK else LIGHT


def mode_tooltip(mode: ThemeMode) -> str:
    """Return the theme button's tooltip, naming the current mode and the shortcut."""
    return f"Theme: {MODE_LABELS[mode]}. Click or press Ctrl+T to change."


def _luminance(colour: str) -> float:
    """Return the WCAG relative luminance of ``#rrggbb``."""
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast_ratio(fg: str, bg: str) -> float:
    """Return the WCAG contrast ratio of two ``#rrggbb`` colours."""
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def text_pairs(p: Palette) -> list[tuple[str, str, str]]:
    """Return every (label, text colour, background) the window draws text on, for one palette."""
    return [
        ("heading on strip", p.ink, p.strip),
        ("body on window", p.ink, p.bg),
        ("secondary on window", p.muted, p.bg),
        ("secondary on strip", p.muted, p.strip),
        ("message on card", p.ink, p.card),
        ("secondary on card", p.muted, p.card),
        ("count pill", p.on_clay, p.clay),
        ("banner", p.on_clay, p.clay),
        ("Open", p.on_open, p.open_fill),
        ("Open hover", p.on_open, p.open_hover),
        ("Open pressed", p.on_open, p.open_press),
        ("Resume cmd", p.ink, p.card),
        ("Resume cmd hover", p.ink, p.hover_fill),
        ("Resume cmd pressed", p.ink, p.press_fill),
        ("Dismiss", p.muted, p.card),
        ("Dismiss hover", p.ink, p.hover_fill),
        ("Dismiss pressed", p.ink, p.press_fill),
        ("footer toggle on window", p.ink, p.bg),
        ("tooltip", p.on_open, p.open_fill),
        ("Open disabled", p.disabled_text, p.disabled_fill),
    ]


def rounded_rect_points(
    x0: float, y0: float, x1: float, y1: float, radius: float
) -> list[float]:
    """Return polygon points that Tk draws as a rounded rectangle when ``smooth=True``.

    Each corner's two end points are repeated so the spline hugs the straight edges; the radius
    is clamped to half the shorter side, so a radius of half the height gives a full pill.
    """
    r = max(0.0, min(radius, (x1 - x0) / 2, (y1 - y0) / 2))
    return [
        x0 + r, y0, x0 + r, y0, x1 - r, y0, x1 - r, y0,
        x1, y0, x1, y0 + r, x1, y0 + r, x1, y1 - r, x1, y1 - r,
        x1, y1, x1 - r, y1, x1 - r, y1, x0 + r, y1, x0 + r, y1,
        x0, y1, x0, y1 - r, x0, y1 - r, x0, y0 + r, x0, y0 + r,
        x0, y0,
    ]  # fmt: skip


def scaled(px: float, scale: float) -> int:
    """Return ``px`` at the DPI ``scale`` (1.0 is 100%), rounded, never below 1."""
    return max(1, round(px * scale))


def pill_size(text_px: int, line_px: int, scale: float) -> tuple[int, int]:
    """Return (width, height) in pixels of a pill button around text of the given size.

    The height is at least 32 px at 100% DPI (a comfortable pointer target); the horizontal
    padding is 14 px each side.
    """
    height = max(scaled(32, scale), line_px + scaled(14, scale))
    return text_px + 2 * scaled(14, scale), height
