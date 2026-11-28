"""What the InLoop window remembers between runs: position, size, topmost, sound and theme.

Why: a small side-pane window is annoying if it reopens somewhere else every time. State lives in
``<data>/window.json``, is read tolerantly (a corrupt or hand-edited file means defaults, never a
crash) and the rectangle is clamped to the virtual screen so a disconnected monitor cannot strand
the window off-screen. Toolkit-free; stdlib only.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import attention_common as common
from theme import ThemeMode, parse_mode

FILE = "window.json"
VERSION = 1
DEFAULT_SIZE = (340, 520)
MAX_SIZE = (
    2000,
    3000,
)  # cap when the screen is unknown, so a hand-edited file cannot make a giant window
MIN_SIZE = (320, 300)  # narrower and the three pills no longer fit a card
GEOMETRY_RE = re.compile(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)")
Rect = tuple[int, int, int, int]  # left, top, right, bottom


@dataclass
class WindowState:
    """The remembered settings; ``x``/``y`` are None until the window has been placed once."""

    x: int | None = None
    y: int | None = None
    width: int = DEFAULT_SIZE[0]
    height: int = DEFAULT_SIZE[1]
    topmost: bool = False
    muted: bool = False
    theme: ThemeMode = ThemeMode.AUTO


def _int(value: object) -> int | None:
    """Return ``value`` when it is a real integer (bools excluded), else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_geometry(text: str) -> tuple[int, int, int, int] | None:
    """Return (width, height, x, y) from a Tk ``WxH+X+Y`` string, or None.

    Tk writes a window left of or above the primary monitor as ``+-1920``; the sign pair is
    normalised so ``int`` accepts it.
    """
    found = GEOMETRY_RE.fullmatch(text)
    if not found:
        return None
    x, y = (int(found[i].replace("+-", "-")) for i in (3, 4))
    return int(found[1]), int(found[2]), x, y


def load(data_dir: Path) -> WindowState:
    """Read ``window.json``; any problem yields the defaults (never raises)."""
    try:
        raw = json.loads((data_dir / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return WindowState()
    if not isinstance(raw, dict):
        return WindowState()
    state = WindowState(
        x=_int(raw.get("x")),
        y=_int(raw.get("y")),
        topmost=raw.get("topmost") is True,
        muted=raw.get("muted") is True,
        theme=parse_mode(raw.get("theme")),
    )
    width, height = _int(raw.get("width")), _int(raw.get("height"))
    if width is not None and height is not None:
        state.width, state.height = width, height
    if state.x is None or state.y is None:
        state.x = state.y = None
    return state


def save(data_dir: Path, state: WindowState) -> None:
    """Write ``window.json`` atomically; a failure is swallowed (the window still works)."""
    payload = {
        "v": VERSION,
        "x": state.x,
        "y": state.y,
        "width": state.width,
        "height": state.height,
        "topmost": state.topmost,
        "muted": state.muted,
        "theme": str(state.theme),
    }
    try:
        common.atomic_write(data_dir / FILE, json.dumps(payload))
    except OSError:
        pass


def clamp_to_screen(state: WindowState, screen: Rect | None) -> WindowState:
    """Return ``state`` with size and position pulled inside ``screen`` (the virtual screen).

    The size is limited to the screen and floored at ``MIN_SIZE``; the position is moved so the
    whole window is on screen. Without a known screen the position is dropped so the window
    manager places it.
    """
    left, top, right, bottom = screen if screen else (0, 0, 0, 0)
    out = WindowState(
        width=min(max(MIN_SIZE[0], state.width), MAX_SIZE[0]),
        height=min(max(MIN_SIZE[1], state.height), MAX_SIZE[1]),
        topmost=state.topmost,
        muted=state.muted,
        theme=state.theme,
    )
    if screen is None or state.x is None or state.y is None:
        return out
    out.width = min(out.width, max(MIN_SIZE[0], right - left))
    out.height = min(out.height, max(MIN_SIZE[1], bottom - top))
    out.x = min(max(state.x, left), max(left, right - out.width))
    out.y = min(max(state.y, top), max(top, bottom - out.height))
    return out
