"""A tiny anti-aliased rasteriser: rounded rectangles, discs and 16-grid icons as RGBA PNG bytes.

Why: Tk canvas polygons and font glyphs have hard, aliased edges. Every shape the window draws
(card, pill, dot, switch, icon) is rendered here as a sprite with per-pixel coverage and loaded as
a ``PhotoImage`` (Tk 8.6 keeps PNG alpha). Coverage comes from an analytic signed distance to the
shape, ``clamp(0.5 - d)`` per pixel centre, which is the exact box-filter limit of supersampling
(no 4x grid needed, so a card renders in a few milliseconds). Edge pixels carry the border or
fill colour with partial alpha (straight alpha), so there is no dark or light halo on either
theme. Pure Python, no tkinter; results are cached by their arguments. Stdlib only.
"""

from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Callable
from functools import lru_cache

Dist = Callable[
    [float, float], float
]  # signed distance in icon-grid units; negative inside
GRID = (
    16.0  # icons are designed on a 16 unit grid and scaled to the requested pixel size
)
STROKE = 1.5  # stroke width in grid units
CACHE_SIZE = 512


def parse_colour(colour: str) -> tuple[int, int, int]:
    """Return (r, g, b) for ``#rrggbb``."""
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def _clamp01(value: float) -> float:
    """Clamp to 0..1."""
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def coverage(distance_px: float) -> float:
    """Return the pixel coverage 0..1 for a signed distance (pixels) from the shape edge."""
    return _clamp01(0.5 - distance_px)


def rect_distance(
    px: float, py: float, half_w: float, half_h: float, r: float
) -> float:
    """Return the signed distance from (px, py) (relative to the centre) to a rounded rectangle."""
    qx = abs(px) - (half_w - r)
    qy = abs(py) - (half_h - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def png_bytes(width: int, height: int, rows: list[bytes]) -> bytes:
    """Encode 8-bit RGBA ``rows`` (``width * 4`` bytes each) as a PNG file."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        """Return one length-prefixed, CRC-suffixed PNG chunk."""
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + row for row in rows)  # filter type 0 on every scanline
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def rect_rows(
    width: int,
    height: int,
    radius: float,
    fill: str | None,
    border: str | None,
    border_w: float,
) -> list[bytes]:
    """Return RGBA rows of a rounded rectangle with an optional border (``fill`` None: a ring).

    Rows and columns far from an edge are identical, so only the corner caps are evaluated; the
    rest is repeated. The result is the same as evaluating every pixel (a test checks that).
    """
    r = max(0.0, min(radius, width / 2, height / 2))
    bw = border_w if border else 0.0
    f_rgb = parse_colour(fill) if fill else None
    b_rgb = parse_colour(border) if border else None
    base = b_rgb or f_rgb or (0, 0, 0)
    half_w, half_h = width / 2, height / 2

    def pixel(x: int, y: int) -> bytes:
        """Return the straight-alpha RGBA of one pixel centre."""
        d = rect_distance(x + 0.5 - half_w, y + 0.5 - half_h, half_w, half_h, r)
        outer = coverage(d)
        if outer <= 0.0:
            return bytes((*base, 0))
        inner = coverage(d + bw) if bw else 1.0  # the area inside the border band
        if f_rgb is None:  # ring: only the band is opaque
            return bytes((*base, round(255 * outer * (1.0 - inner))))
        if b_rgb is None or not bw:
            return bytes((*f_rgb, round(255 * outer)))
        mix = tuple(round(b * (1 - inner) + f * inner) for b, f in zip(b_rgb, f_rgb))
        return bytes((*mix, round(255 * outer)))

    cap = math.ceil(r + bw + 2)
    band = cap

    def row(y: int) -> bytes:
        """Evaluate the left cap, mirror it, repeat the constant middle."""
        if 2 * cap >= width:
            return b"".join(pixel(x, y) for x in range(width))
        left = [pixel(x, y) for x in range(cap)]
        middle = pixel(cap, y) * (width - 2 * cap)
        return b"".join(left) + middle + b"".join(reversed(left))

    template: bytes | None = None
    rows: list[bytes] = []
    for y in range(height):
        if y < band or y >= height - band:
            rows.append(row(y))
        else:
            template = template if template is not None else row(y)
            rows.append(template)
    return rows


@lru_cache(maxsize=CACHE_SIZE)
def rect_png(
    width: int,
    height: int,
    radius: float,
    fill: str | None,
    border: str | None,
    border_w: float,
) -> bytes:
    """Return the cached PNG of a rounded rectangle, pill (radius >= half height) or disc."""
    return png_bytes(
        width, height, rect_rows(width, height, radius, fill, border, border_w)
    )


# ---- icons (16 unit grid) ---------------------------------------------------------------


def _segment(a: tuple[float, float], b: tuple[float, float]) -> Dist:
    """Return the distance to the segment a-b."""
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    length2 = dx * dx + dy * dy or 1e-9

    def dist(x: float, y: float) -> float:
        """Distance to the segment."""
        t = _clamp01(((x - ax) * dx + (y - ay) * dy) / length2)
        return math.hypot(x - (ax + t * dx), y - (ay + t * dy))

    return dist


def stroke(points: list[tuple[float, float]], width: float = STROKE) -> Dist:
    """Return the signed distance to a polyline stroke with round caps."""
    segments = [_segment(a, b) for a, b in zip(points, points[1:])]
    half = width / 2

    def dist(x: float, y: float) -> float:
        """Distance to the stroke edge."""
        return min(s(x, y) for s in segments) - half

    return dist


def bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 16,
) -> list[tuple[float, float]]:
    """Return points along a cubic Bezier curve."""
    out = []
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        out.append(
            tuple(
                u**3 * a + 3 * u * u * t * b + 3 * u * t * t * c + t**3 * d
                for a, b, c, d in zip(p0, p1, p2, p3)
            )
        )
    return out  # type: ignore[return-value]


def disc(cx: float, cy: float, r: float) -> Dist:
    """Return the signed distance to a filled disc."""
    return lambda x, y: math.hypot(x - cx, y - cy) - r


def ring(cx: float, cy: float, r: float, width: float = STROKE) -> Dist:
    """Return the signed distance to a circle outline."""
    return lambda x, y: abs(math.hypot(x - cx, y - cy) - r) - width / 2


def union(*shapes: Dist) -> Dist:
    """Return the union of shapes."""
    return lambda x, y: min(s(x, y) for s in shapes)


def subtract(a: Dist, b: Dist) -> Dist:
    """Return ``a`` with ``b`` cut out."""
    return lambda x, y: max(a(x, y), -b(x, y))


def intersect(a: Dist, b: Dist) -> Dist:
    """Return the overlap of two shapes."""
    return lambda x, y: max(a(x, y), b(x, y))


def _branch() -> Dist:
    """Git branch (Lucide/Tabler proportions): a trunk with a node at each end and a side node.

    Filled nodes of radius 2.2 and a 1.75 stroke keep it legible at 14 to 16 px.
    """
    width = 1.75
    return union(
        disc(4.0, 3.0, 2.2),
        disc(4.0, 13.0, 2.2),
        disc(12.0, 4.6, 2.2),
        stroke([(4.0, 3.0), (4.0, 13.0)], width),
        stroke(bezier((12.0, 4.6), (12.0, 9.2), (8.8, 9.6), (4.0, 10.0)), width),
    )


def _pin() -> Dist:
    """Push-pin (keep on top)."""
    return union(
        stroke([(5.0, 2.5), (11.0, 2.5)]),
        stroke(
            [(6.0, 2.5), (6.0, 7.6), (4.0, 9.2), (12.0, 9.2), (10.0, 7.6), (10.0, 2.5)]
        ),
        stroke([(8.0, 9.2), (8.0, 14.0)]),
    )


def _speaker() -> Dist:
    """Speaker cone."""
    return stroke(
        [
            (2.0, 6.0),
            (5.0, 6.0),
            (8.5, 3.0),
            (8.5, 13.0),
            (5.0, 10.0),
            (2.0, 10.0),
            (2.0, 6.0),
        ]
    )


def _speaker_on() -> Dist:
    """Speaker with two sound waves."""
    return union(
        _speaker(),
        stroke(bezier((10.9, 5.9), (12.4, 7.3), (12.4, 8.7), (10.9, 10.1))),
        stroke(bezier((12.6, 4.0), (15.2, 6.6), (15.2, 9.4), (12.6, 12.0))),
    )


def _speaker_off() -> Dist:
    """Speaker with a cross (muted)."""
    return union(
        _speaker(),
        stroke([(11.2, 6.2), (14.8, 9.8)]),
        stroke([(14.8, 6.2), (11.2, 9.8)]),
    )


def _theme_auto() -> Dist:
    """Circle with the left half filled."""
    half = intersect(disc(8.0, 8.0, 6.2), lambda x, y: x - 8.0)
    return union(ring(8.0, 8.0, 6.0), half)


def _theme_light() -> Dist:
    """Sun: disc and eight rays."""
    rays = [
        stroke(
            [
                (8 + math.cos(a) * 5.2, 8 + math.sin(a) * 5.2),
                (8 + math.cos(a) * 7.2, 8 + math.sin(a) * 7.2),
            ]
        )
        for a in (k * math.pi / 4 for k in range(8))
    ]
    return union(disc(8.0, 8.0, 3.2), *rays)


def _theme_dark() -> Dist:
    """Crescent moon."""
    return subtract(disc(8.0, 8.0, 6.4), disc(11.2, 5.6, 5.4))


def _copy() -> Dist:
    """Two overlapping sheets."""
    return union(
        stroke([(6.5, 6.5), (13.5, 6.5), (13.5, 13.5), (6.5, 13.5), (6.5, 6.5)]),
        stroke([(2.5, 9.0), (2.5, 2.5), (9.0, 2.5)]),
    )


ICONS: dict[str, Callable[[], Dist]] = {
    "branch": _branch,
    "pin": _pin,
    "sound_on": _speaker_on,
    "sound_off": _speaker_off,
    "theme_auto": _theme_auto,
    "theme_light": _theme_light,
    "theme_dark": _theme_dark,
    "copy": _copy,
}


def icon_rows(name: str, size_px: int, colour: str) -> list[bytes]:
    """Return RGBA rows of icon ``name`` rendered on a ``size_px`` square in ``colour``."""
    shape = ICONS[name]()
    rgb = parse_colour(colour)
    unit = GRID / size_px  # grid units per pixel
    rows: list[bytes] = []
    for y in range(size_px):
        row = bytearray()
        for x in range(size_px):
            d_px = shape((x + 0.5) * unit, (y + 0.5) * unit) / unit
            row += bytes((*rgb, round(255 * coverage(d_px))))
        rows.append(bytes(row))
    return rows


@lru_cache(maxsize=CACHE_SIZE)
def icon_png(name: str, size_px: int, colour: str) -> bytes:
    """Return the cached PNG of an icon."""
    return png_bytes(size_px, size_px, icon_rows(name, size_px, colour))
