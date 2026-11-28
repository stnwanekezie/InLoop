"""Offline tests for the pure look: palettes, contrast, theme cycle, pill geometry, window state."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import theme  # noqa: E402
import windowstate  # noqa: E402
from theme import DARK, LIGHT, ThemeMode  # noqa: E402

SCREEN = (0, 0, 1920, 1080)


class ContrastTests(unittest.TestCase):
    """Every text colour is pinned per theme and clears WCAG AA."""

    def test_reference_ratio(self) -> None:
        """Black on white is 21:1."""
        self.assertAlmostEqual(
            theme.contrast_ratio("#000000", "#ffffff"), 21.0, places=1
        )

    def test_every_text_pair_in_both_themes_is_aa(self) -> None:
        """Every (text, background) pair the window draws is at least 4.5:1."""
        for palette in (LIGHT, DARK):
            for label, fg, bg in theme.text_pairs(palette):
                ratio = theme.contrast_ratio(fg, bg)
                self.assertGreaterEqual(
                    ratio, theme.TEXT_MIN_RATIO, f"{palette.name}: {label} {fg} on {bg}"
                )

    def test_pairs_cover_the_buttons_in_each_state(self) -> None:
        """The list names each button state, so a new state cannot skip the check."""
        labels = {label for label, _fg, _bg in theme.text_pairs(LIGHT)}
        for expected in (
            "Open",
            "Open hover",
            "Open pressed",
            "Resume cmd",
            "Dismiss",
        ):
            self.assertIn(expected, labels)

    def test_dots_are_visible_on_the_card(self) -> None:
        """Kind dots are decorative (the word says the kind) but must still show on the card."""
        for palette in (LIGHT, DARK):
            for kind in ("permission", "question", "plan"):
                ratio = theme.contrast_ratio(palette.kind_colour(kind), palette.card)
                self.assertGreaterEqual(ratio, 2.5, (palette.name, kind))

    def test_non_text_parts_are_visible(self) -> None:
        """Focus ring and kind dots reach 3:1 on the card and window; the branch icon reads as text."""
        for p in (LIGHT, DARK):
            for bg in (p.card, p.bg):
                self.assertGreaterEqual(
                    theme.contrast_ratio(p.focus, bg), 3.0, (p.name, bg)
                )
            for kind in ("permission", "question", "plan"):
                self.assertGreaterEqual(
                    theme.contrast_ratio(p.kind_colour(kind), p.card),
                    3.0,
                    (p.name, kind),
                )
            self.assertGreaterEqual(
                theme.contrast_ratio(p.branch_icon, p.card), 4.5, p.name
            )
            # The owner's hairline outline is decorative (the label names the button): visible, about 2:1.
            self.assertGreater(theme.contrast_ratio(p.outline, p.card), 2.0, p.name)

    def test_disabled_open_label_is_readable(self) -> None:
        """The disabled Open pair is in the text list and reaches 4.5:1 in both themes."""
        for p in (LIGHT, DARK):
            self.assertIn(
                ("Open disabled", p.disabled_text, p.disabled_fill), theme.text_pairs(p)
            )
            self.assertGreaterEqual(
                theme.contrast_ratio(p.disabled_text, p.disabled_fill), 4.5, p.name
            )

    def test_mix(self) -> None:
        """Mixing runs from the first colour to the second."""
        self.assertEqual(theme.mix("#000000", "#ffffff", 0.0), "#000000")
        self.assertEqual(theme.mix("#000000", "#ffffff", 1.0), "#ffffff")
        self.assertEqual(theme.mix("#000000", "#ffffff", 0.5), "#808080")

    def test_disabled_open_is_distinguishable_from_enabled(self) -> None:
        """A disabled Open differs from the filled one by fill and by text colour."""
        for palette in (LIGHT, DARK):
            self.assertNotEqual(palette.disabled_fill, palette.open_fill)
            self.assertNotEqual(palette.disabled_text, palette.on_open)
            self.assertGreaterEqual(
                theme.contrast_ratio(palette.disabled_text, palette.disabled_fill), 4.5
            )

    def test_owner_palette_values(self) -> None:
        """The approved mockup colours are pinned (clay light is adjusted for contrast)."""
        self.assertEqual(
            (LIGHT.bg, LIGHT.strip, LIGHT.card), ("#f5f4ee", "#ebe9e0", "#fdfcf9")
        )
        self.assertEqual(
            (DARK.bg, DARK.strip, DARK.card), ("#262624", "#1f1f1d", "#30302e")
        )
        self.assertEqual(
            (LIGHT.permission, LIGHT.question, LIGHT.plan),
            ("#c47d10", "#3b78c4", "#7a62c9"),
        )
        self.assertEqual(DARK.clay, "#d97757")


class ThemeModeTests(unittest.TestCase):
    """Auto, Light, Dark."""

    def test_resolution(self) -> None:
        """Auto follows Windows; Light and Dark ignore it."""
        self.assertIs(theme.resolve_palette(ThemeMode.AUTO, False), LIGHT)
        self.assertIs(theme.resolve_palette(ThemeMode.AUTO, True), DARK)
        self.assertIs(theme.resolve_palette(ThemeMode.LIGHT, True), LIGHT)
        self.assertIs(theme.resolve_palette(ThemeMode.DARK, False), DARK)

    def test_cycle_wraps(self) -> None:
        """Auto to Light to Dark and back to Auto."""
        mode = ThemeMode.AUTO
        seen = []
        for _ in range(4):
            mode = theme.next_mode(mode)
            seen.append(mode)
        self.assertEqual(
            seen, [ThemeMode.LIGHT, ThemeMode.DARK, ThemeMode.AUTO, ThemeMode.LIGHT]
        )

    def test_parse_mode_defaults_to_auto(self) -> None:
        """Junk, None and the wrong type all mean Auto."""
        self.assertIs(theme.parse_mode("dark"), ThemeMode.DARK)
        for junk in ("neon", None, 3, ["dark"]):
            self.assertIs(theme.parse_mode(junk), ThemeMode.AUTO)

    def test_tooltip_names_mode_and_shortcut(self) -> None:
        """The tooltip names the current mode and Ctrl+T."""
        for mode in ThemeMode:
            tip = theme.mode_tooltip(mode)
            self.assertIn(theme.MODE_LABELS[mode], tip)
            self.assertIn("Ctrl+T", tip)


class GeometryTests(unittest.TestCase):
    """Pill and rounded-rectangle maths (no Tk)."""

    def test_points_stay_inside_the_box_and_hit_each_edge(self) -> None:
        """Every point is within the rectangle and the extremes are reached."""
        pts = theme.rounded_rect_points(10, 20, 110, 70, 14)
        xs, ys = pts[0::2], pts[1::2]
        self.assertEqual((min(xs), max(xs), min(ys), max(ys)), (10, 110, 20, 70))
        self.assertEqual(len(pts) % 2, 0)

    def test_radius_is_clamped_to_a_pill(self) -> None:
        """A radius larger than half the height behaves as exactly half (a full pill)."""
        big = theme.rounded_rect_points(0, 0, 100, 30, 999)
        half = theme.rounded_rect_points(0, 0, 100, 30, 15)
        self.assertEqual(big, half)
        self.assertEqual(theme.rounded_rect_points(0, 0, 10, 10, -5)[:2], [0.0, 0])

    def test_pill_size_scales_and_has_a_minimum_height(self) -> None:
        """At least 32 px tall at 100%; larger text and DPI grow it; width pads the text."""
        self.assertEqual(theme.pill_size(50, 12, 1.0), (78, 32))
        self.assertEqual(theme.pill_size(50, 12, 1.5), (92, 48))
        self.assertEqual(theme.pill_size(50, 30, 1.0)[1], 44)

    def test_scaled_never_below_one(self) -> None:
        """Rounded, and never zero (a 0 px border would vanish)."""
        self.assertEqual(theme.scaled(14, 1.25), 18)
        self.assertEqual(theme.scaled(0.1, 1.0), 1)


class WindowStateTests(unittest.TestCase):
    """window.json round trip, tolerance and clamping."""

    def setUp(self) -> None:
        """Temp data dir."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_round_trip(self) -> None:
        """Position, size, topmost, mute and theme come back unchanged."""
        state = windowstate.WindowState(
            x=-30,
            y=44,
            width=400,
            height=600,
            topmost=True,
            muted=True,
            theme=ThemeMode.DARK,
        )
        windowstate.save(self.dir, state)
        self.assertEqual(windowstate.load(self.dir), state)
        self.assertEqual(
            json.loads((self.dir / "window.json").read_text("utf-8"))["theme"], "dark"
        )

    def test_missing_corrupt_and_wrong_types_give_defaults(self) -> None:
        """No file, bad JSON, a list, and bad field types never raise."""
        self.assertEqual(windowstate.load(self.dir), windowstate.WindowState())
        path = self.dir / "window.json"
        for text in (
            "{not json",
            "[1, 2]",
            '{"x": "a", "y": 1, "width": true, "theme": 7, "topmost": "yes"}',
        ):
            path.write_text(text, "utf-8")
            state = windowstate.load(self.dir)
            self.assertIsNone(state.x)
            self.assertEqual((state.width, state.height), windowstate.DEFAULT_SIZE)
            self.assertIs(state.theme, ThemeMode.AUTO)
            self.assertFalse(state.topmost)

    def test_half_a_position_is_dropped(self) -> None:
        """x without y is not a position."""
        (self.dir / "window.json").write_text('{"x": 5}', "utf-8")
        state = windowstate.load(self.dir)
        self.assertEqual((state.x, state.y), (None, None))

    def test_save_failure_is_swallowed(self) -> None:
        """An unwritable data dir must not break the window."""
        blocker = self.dir / "blocked"
        blocker.write_text("file, not a dir", "utf-8")
        windowstate.save(blocker, windowstate.WindowState())  # no exception

    def test_clamp_pulls_a_stranded_window_back(self) -> None:
        """A window left on a removed monitor returns to the visible desktop."""
        far = windowstate.WindowState(x=5000, y=-900, width=340, height=520)
        out = windowstate.clamp_to_screen(far, SCREEN)
        self.assertEqual((out.x, out.y), (1920 - 340, 0))

    def test_clamp_keeps_a_negative_origin_on_a_left_monitor(self) -> None:
        """A virtual screen starting left of zero keeps its negative coordinates."""
        state = windowstate.WindowState(x=-1800, y=10, width=340, height=520)
        out = windowstate.clamp_to_screen(state, (-1920, 0, 1920, 1080))
        self.assertEqual((out.x, out.y), (-1800, 10))

    def test_clamp_limits_and_floors_size(self) -> None:
        """Oversized shrinks to the screen; tiny grows to the minimum."""
        big = windowstate.clamp_to_screen(
            windowstate.WindowState(x=0, y=0, width=9000, height=9000), SCREEN
        )
        self.assertEqual((big.width, big.height), (1920, 1080))
        tiny = windowstate.clamp_to_screen(
            windowstate.WindowState(x=0, y=0, width=10, height=10), SCREEN
        )
        self.assertEqual((tiny.width, tiny.height), windowstate.MIN_SIZE)

    def test_parse_geometry_handles_negative_positions(self) -> None:
        """Tk writes ``+-1920`` left of the primary monitor; every sign form parses."""
        pg = windowstate.parse_geometry
        self.assertEqual(pg("340x520+100+50"), (340, 520, 100, 50))
        self.assertEqual(pg("340x520+-1920+100"), (340, 520, -1920, 100))
        self.assertEqual(pg("340x520+-5+-30"), (340, 520, -5, -30))
        self.assertEqual(pg("340x520-1920+100"), (340, 520, -1920, 100))
        self.assertIsNone(pg("1x1"))
        self.assertIsNone(pg("junk"))

    def test_unknown_screen_caps_a_giant_size(self) -> None:
        """A hand-edited huge size is capped even when the screen cannot be read."""
        huge = windowstate.WindowState(x=1, y=1, width=90000, height=90000)
        out = windowstate.clamp_to_screen(huge, None)
        self.assertEqual((out.width, out.height), windowstate.MAX_SIZE)

    def test_clamp_without_a_screen_drops_position_keeps_settings(self) -> None:
        """Unknown screen: let the window manager place it; other settings survive."""
        state = windowstate.WindowState(
            x=1, y=2, topmost=True, muted=True, theme=ThemeMode.LIGHT
        )
        out = windowstate.clamp_to_screen(state, None)
        self.assertEqual((out.x, out.y), (None, None))
        self.assertTrue(out.topmost and out.muted)
        self.assertIs(out.theme, ThemeMode.LIGHT)


if __name__ == "__main__":
    unittest.main()
