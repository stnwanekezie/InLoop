"""Offline tests for the pure rasteriser (no Tk): coverage, symmetry, PNG validity, caching, icons."""

from __future__ import annotations

import struct
import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import raster  # noqa: E402


def decode(png: bytes) -> tuple[int, int, list[list[tuple[int, int, int, int]]]]:
    """Decode a PNG made by ``raster`` into (width, height, rows of RGBA tuples), checking CRCs."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, size = 8, b"", (0, 0)
    while pos < len(png):
        (length,) = struct.unpack(">I", png[pos : pos + 4])
        kind, body = png[pos + 4 : pos + 8], png[pos + 8 : pos + 8 + length]
        (crc,) = struct.unpack(">I", png[pos + 8 + length : pos + 12 + length])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF, kind
        if kind == b"IHDR":
            w, h, depth, colour, *_ = struct.unpack(">IIBBBBB", body)
            assert (depth, colour) == (8, 6)
            size = (w, h)
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    raw = zlib.decompress(idat)
    w, h = size
    stride = 1 + 4 * w
    assert len(raw) == h * stride
    rows = []
    for y in range(h):
        assert raw[y * stride] == 0
        line = raw[y * stride + 1 : (y + 1) * stride]
        rows.append([tuple(line[i : i + 4]) for i in range(0, len(line), 4)])
    return w, h, rows


class CoverageTests(unittest.TestCase):
    """The distance to coverage ramp."""

    def test_ramp(self) -> None:
        """Half covered on the edge, full inside, none outside, linear between."""
        self.assertEqual(raster.coverage(0.0), 0.5)
        self.assertEqual(raster.coverage(-1.0), 1.0)
        self.assertEqual(raster.coverage(1.0), 0.0)
        self.assertAlmostEqual(raster.coverage(-0.25), 0.75)

    def test_rect_distance_sign_and_corner(self) -> None:
        """Negative inside, zero on an edge, and the corner is rounded away."""
        self.assertLess(raster.rect_distance(0, 0, 50, 20, 10), 0)
        self.assertAlmostEqual(raster.rect_distance(50, 0, 50, 20, 10), 0.0)
        self.assertGreater(
            raster.rect_distance(49, 19, 50, 20, 10), 0
        )  # square corner is cut


class PngTests(unittest.TestCase):
    """Encoder output is a valid PNG."""

    def test_header_crcs_and_size(self) -> None:
        """Signature, IHDR dims, valid CRCs and the exact decompressed size."""
        w, h, rows = decode(raster.rect_png(30, 12, 6.0, "#336699", None, 1.0))
        self.assertEqual((w, h, len(rows), len(rows[0])), (30, 12, 12, 30))

    def test_one_pixel_image(self) -> None:
        """The smallest image still encodes."""
        w, h, rows = decode(raster.png_bytes(1, 1, [bytes((1, 2, 3, 4))]))
        self.assertEqual(rows[0][0], (1, 2, 3, 4))


class ShapeTests(unittest.TestCase):
    """Rounded rectangles: edges, symmetry, border, halo."""

    def alpha(self, rows: list[list[tuple[int, int, int, int]]], x: int, y: int) -> int:
        """Return one pixel's alpha."""
        return rows[y][x][3]

    def test_corner_clear_centre_solid_edge_partial(self) -> None:
        """A rounded corner pixel is transparent, the middle opaque, the curve partly covered."""
        _w, _h, rows = decode(raster.rect_png(60, 40, 14.0, "#ffffff", None, 1.0))
        self.assertEqual(self.alpha(rows, 0, 0), 0)
        self.assertEqual(self.alpha(rows, 30, 20), 255)
        self.assertEqual(self.alpha(rows, 30, 0), 255)  # the straight top edge is solid
        partial = [
            rows[y][x][3]
            for y in range(14)
            for x in range(14)
            if 0 < rows[y][x][3] < 255
        ]
        self.assertTrue(partial, "the curve must have anti-aliased pixels")

    def test_symmetry(self) -> None:
        """Left-right and top-bottom mirror images, for odd and even sizes."""
        for width, height in ((60, 40), (61, 41)):
            _w, _h, rows = decode(
                raster.rect_png(width, height, 12.0, "#102030", "#abcdef", 1.5)
            )
            self.assertEqual(rows, [list(reversed(r)) for r in rows])
            self.assertEqual(rows, list(reversed(rows)))

    def test_fast_path_equals_every_pixel(self) -> None:
        """Repeating the constant middle gives the same alpha as evaluating each pixel."""
        w, h = 90, 50
        _w, _h, rows = decode(raster.rect_png(w, h, 14.0, "#ffffff", None, 1.0))
        for y in range(h):
            for x in range(w):
                d = raster.rect_distance(
                    x + 0.5 - w / 2, y + 0.5 - h / 2, w / 2, h / 2, 14.0
                )
                self.assertEqual(rows[y][x][3], round(255 * raster.coverage(d)), (x, y))

    def test_border_and_ring(self) -> None:
        """A border band takes the border colour; a ring is transparent inside."""
        _w, _h, rows = decode(raster.rect_png(40, 40, 8.0, "#ffffff", "#ff0000", 2.0))
        self.assertEqual(rows[20][0][:3], (255, 0, 0))  # outer edge band
        self.assertEqual(rows[20][20][:3], (255, 255, 255))  # interior fill
        _w, _h, ring = decode(raster.rect_png(40, 40, 8.0, None, "#00ff00", 2.0))
        self.assertEqual(ring[20][20][3], 0)
        self.assertEqual(ring[20][0][3], 255)

    def test_no_halo_transparent_pixels_carry_the_shape_colour(self) -> None:
        """Edge and outside pixels keep the fill colour, so alpha blending shows no dark fringe."""
        _w, _h, rows = decode(raster.rect_png(30, 30, 15.0, "#d97757", None, 1.0))
        self.assertEqual(rows[0][0][:3], (0xD9, 0x77, 0x57))
        edge = rows[3][3]
        self.assertEqual(edge[:3], (0xD9, 0x77, 0x57))
        self.assertTrue(0 < edge[3] < 255 or edge[3] in (0, 255))

    def test_pill_radius_is_clamped(self) -> None:
        """A radius beyond half the height still gives a pill (no negative geometry)."""
        self.assertEqual(
            raster.rect_png(50, 20, 999.0, "#000000", None, 1.0),
            raster.rect_png(50, 20, 10.0, "#000000", None, 1.0),
        )

    def test_tiny_sizes_do_not_crash(self) -> None:
        """Sizes smaller than the corner cap fall back to the full evaluation."""
        w, h, rows = decode(raster.rect_png(3, 3, 8.0, "#ffffff", "#000000", 1.0))
        self.assertEqual((w, h), (3, 3))


class CacheTests(unittest.TestCase):
    """Results are cached by their arguments."""

    def test_same_arguments_hit_the_cache(self) -> None:
        """A second call is a hit and returns the identical object; a new colour is a new key."""
        raster.rect_png.cache_clear()
        first = raster.rect_png(20, 10, 5.0, "#111111", None, 1.0)
        second = raster.rect_png(20, 10, 5.0, "#111111", None, 1.0)
        self.assertIs(first, second)
        self.assertEqual(raster.rect_png.cache_info().hits, 1)
        raster.rect_png(20, 10, 5.0, "#222222", None, 1.0)
        self.assertEqual(raster.rect_png.cache_info().misses, 2)

    def test_icon_cache(self) -> None:
        """Icons are cached by name, size and colour."""
        raster.icon_png.cache_clear()
        a = raster.icon_png("branch", 16, "#777777")
        self.assertIs(a, raster.icon_png("branch", 16, "#777777"))
        self.assertIsNot(a, raster.icon_png("branch", 20, "#777777"))


class IconTests(unittest.TestCase):
    """The 16-grid icons."""

    def test_every_icon_renders_with_ink_in_the_requested_colour(self) -> None:
        """Each icon has opaque-ish pixels, all in the requested colour, at 100% and 125%."""
        for name in raster.ICONS:
            for size in (16, 20):
                w, h, rows = decode(raster.icon_png(name, size, "#1f1e1d"))
                self.assertEqual((w, h), (size, size))
                alphas = [p[3] for row in rows for p in row]
                self.assertGreater(max(alphas), 150, name)
                self.assertGreater(len([a for a in alphas if a == 0]), size, name)
                self.assertTrue(
                    all(p[:3] == (0x1F, 0x1E, 0x1D) for row in rows for p in row)
                )

    def test_branch_has_a_trunk_and_filled_nodes(self) -> None:
        """Trunk is inked between the nodes; the three nodes are solid dots (unmistakable at 16 px)."""
        _w, _h, rows = decode(raster.icon_png("branch", 32, "#000000"))
        self.assertGreater(
            max(rows[16][x][3] for x in range(6, 10)), 200
        )  # trunk, grid (4, 8)
        for gx, gy in ((4.0, 3.0), (4.0, 13.0), (12.0, 4.6)):  # node centres
            self.assertEqual(rows[int(gy * 2)][int(gx * 2)][3], 255, (gx, gy))
        self.assertEqual(rows[16][28][3], 0)  # empty space right of the trunk

    def test_crescent_has_a_bite(self) -> None:
        """The dark-theme icon is a disc with the second disc cut out."""
        _w, _h, rows = decode(raster.icon_png("theme_dark", 32, "#000000"))
        self.assertGreater(rows[16][5][3], 200)  # left body
        self.assertEqual(rows[11][22][3], 0)  # grid (11.2, 5.6) is inside the cut

    def test_auto_icon_is_half_filled(self) -> None:
        """Left half solid, right half only the ring."""
        _w, _h, rows = decode(raster.icon_png("theme_auto", 32, "#000000"))
        self.assertGreater(rows[16][10][3], 200)
        self.assertEqual(rows[16][20][3], 0)

    def test_sound_off_differs_from_on(self) -> None:
        """Muted and unmuted speakers are different images."""
        self.assertNotEqual(
            raster.icon_png("sound_on", 16, "#000000"),
            raster.icon_png("sound_off", 16, "#000000"),
        )


if __name__ == "__main__":
    unittest.main()
