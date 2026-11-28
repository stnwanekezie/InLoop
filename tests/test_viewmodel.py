"""Offline tests for the toolkit-free view model (no tkinter, no Windows needed)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import viewmodel as vm  # noqa: E402

SID = "3f486a96-5f4a-4d60-863c-d4c3ef000001"


def row(item_id: str = SID, **over: object) -> dict[str, object]:
    """Return one ``Board.listing()`` entry dict."""
    data: dict[str, object] = {
        "id": item_id,
        "kind": "permission",
        "message": "Bash: ls",
        "project": "proj",
        "branch": "main",
        "title": "My chat",
        "ts": 100.0,
        "age_s": 30,
        "scheduled": True,
        "can_open": True,
    }
    data.update(over)
    return data


def listing(*rows: dict[str, object], more: int = 0) -> dict[str, object]:
    """Return a ``Board.listing()`` dict."""
    return {"v": 1, "entries": list(rows), "more": more}


class ParseTests(unittest.TestCase):
    """The listing dict becomes display cards."""

    def test_card_fields_and_where_line(self) -> None:
        """Kind label, project and branch; no scheduled field on the card."""
        cards, more = vm.parse_listing(listing(row(), more=3))
        self.assertEqual(more, 3)
        card = cards[0]
        self.assertEqual(card.kind_label, "Permission")
        self.assertEqual((card.project, card.branch), ("proj", "main"))
        self.assertFalse(hasattr(card, "scheduled"))

    def test_missing_fields_and_bad_rows(self) -> None:
        """Rows without a string id are skipped; absent project/branch become empty strings."""
        cards, more = vm.parse_listing(
            listing(row(project=None, branch=None, title=None), {"id": 5}, "x")
        )
        self.assertEqual(len(cards), 1)
        self.assertEqual((cards[0].project, cards[0].branch), ("", ""))
        self.assertEqual(cards[0].title, "")
        self.assertEqual(more, 0)

    def test_garbage_listing(self) -> None:
        """A malformed listing yields no cards instead of raising."""
        self.assertEqual(vm.parse_listing({"entries": "x", "more": -4}), ((), 0))

    def test_can_open_must_be_true(self) -> None:
        """Only a literal True enables Open."""
        cards, _ = vm.parse_listing(listing(row(can_open="yes")))
        self.assertFalse(cards[0].can_open)


class TextTests(unittest.TestCase):
    """Title, age and contrast."""

    def test_window_title(self) -> None:
        """``(N) InLoop`` when something waits, else the idle title."""
        self.assertEqual(vm.window_title(3), "(3) InLoop")
        self.assertEqual(vm.window_title(0), "InLoop")

    def test_age_text(self) -> None:
        """Seconds, minutes and hours."""
        self.assertEqual(vm.age_text(5), "just now")
        self.assertEqual(vm.age_text(59), "just now")
        self.assertEqual(vm.age_text(60), "1 min ago")
        self.assertEqual(vm.age_text(3599), "59 min ago")
        self.assertEqual(vm.age_text(7300), "2 h ago")

    def test_kind_caption_is_spaced_upper_case(self) -> None:
        """The small label is upper-case with a hair space between letters; unknown kinds say Prompt."""
        cards, _ = vm.parse_listing(listing(row(), row("b" * 8 + SID[8:], kind="zzz")))
        spaced = vm.KIND_SPACING.join("PERMISSION")
        self.assertEqual(cards[0].kind_caption, spaced)
        self.assertEqual(cards[1].kind_label, "Prompt")

    def test_announcement_line(self) -> None:
        """``N in the loop. New <kind> in <project>``; no project or no card shortens it."""
        cards, _ = vm.parse_listing(
            listing(row(), row("b" * 8 + SID[8:], project=None))
        )
        self.assertEqual(
            vm.announcement(2, cards[0]), "2 in the loop. New permission in proj"
        )
        self.assertEqual(vm.announcement(2, cards[1]), "2 in the loop. New permission")
        self.assertEqual(vm.announcement(0, None), "0 in the loop.")

    def test_product_strings_use_inloop(self) -> None:
        """One word, capital L, everywhere the view model words something."""
        self.assertEqual(vm.EMPTY_TEXT, "Nothing in the loop right now.")
        self.assertNotIn("Needs you", vm.EMPTY_TEXT + vm.PRODUCT)


class ResumeTests(unittest.TestCase):
    """The pasted resume line is built only from validated parts."""

    def test_builds_command(self) -> None:
        """cwd is quoted and the id is the session uuid."""
        self.assertEqual(
            vm.resume_command("C:\\work\\proj", SID),
            f'cd "C:\\work\\proj" && claude --resume {SID}',
        )

    def test_rejects_non_uuid_and_subagent_ids(self) -> None:
        """A non-uuid session id, a subagent key and a hashed id give None."""
        self.assertIsNone(vm.resume_command("C:\\w", "not-a-uuid"))
        self.assertIsNone(vm.resume_command("C:\\w", f"{SID}.abcdef0123456789"))
        self.assertIsNone(vm.resume_command("C:\\w", "h" + "a" * 32))
        self.assertIsNone(vm.resume_command("C:\\w", None))

    def test_rejects_unsafe_cwd(self) -> None:
        """Quotes, newlines and blanks in cwd cannot bend the command."""
        for bad in ('C:\\w" && calc', "C:\\w\nx", "  ", None):
            self.assertIsNone(vm.resume_command(bad, SID))

    def test_resume_for_item_reads_local_entry(self) -> None:
        """The cwd and session id come from the entry file; subagent keys get None."""
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "entries").mkdir()
            entry = {"v": 1, "session_id": SID, "cwd": "C:\\work\\proj", "ts": 1}
            (data / "entries" / f"{SID}.json").write_text(json.dumps(entry), "utf-8")
            self.assertIn(SID, vm.resume_for_item(data, SID) or "")
            self.assertIsNone(vm.resume_for_item(data, f"{SID}.abcdef01"))
            self.assertIsNone(vm.resume_for_item(data, "../x"))
            self.assertIsNone(
                vm.resume_for_item(data, "4f486a96-5f4a-4d60-863c-d4c3ef000009")
            )


class ChimeTests(unittest.TestCase):
    """Chime only on a new (id, ts) after the baseline."""

    def cards(self, *rows: dict[str, object]) -> tuple[vm.Card, ...]:
        """Parse rows to cards."""
        return vm.parse_listing(listing(*rows))[0]

    def test_first_listing_is_baseline(self) -> None:
        """What was already waiting at start does not chime."""
        tracker = vm.ChimeTracker()
        self.assertFalse(tracker.update(self.cards(row())))
        self.assertFalse(tracker.update(self.cards(row())))

    def test_empty_first_listing_still_baselines(self) -> None:
        """A first empty listing is the baseline; the next arrival chimes."""
        tracker = vm.ChimeTracker()
        self.assertFalse(tracker.update(()))
        self.assertTrue(tracker.update(self.cards(row())))

    def test_new_id_and_new_ts_chime(self) -> None:
        """A new id chimes, and so does a follow-up (same id, new ts)."""
        tracker = vm.ChimeTracker()
        tracker.update(self.cards(row()))
        self.assertTrue(tracker.update(self.cards(row(), row("b" * 36, ts=5.0))))
        self.assertTrue(tracker.update(self.cards(row(ts=200.0))))

    def test_title_or_can_open_change_does_not_chime(self) -> None:
        """Metadata arriving later (title, can_open) is not a new entry."""
        tracker = vm.ChimeTracker()
        tracker.update(self.cards(row(title=None, can_open=False)))
        self.assertFalse(tracker.update(self.cards(row(title="Named", can_open=True))))

    def test_removal_does_not_chime(self) -> None:
        """A resolved entry disappearing is silent."""
        tracker = vm.ChimeTracker()
        tracker.update(self.cards(row()))
        self.assertFalse(tracker.update(()))


class DiffTests(unittest.TestCase):
    """In-place update decisions."""

    def test_rerender_only_on_displayed_change(self) -> None:
        """A can_open flip, title, message or branch change redraws; age alone does not."""
        base = vm.parse_listing(listing(row()))[0]
        old = {c.id: c for c in base}
        same = vm.parse_listing(listing(row(age_s=99)))[0]
        self.assertEqual(vm.changed_ids(old, same), ([], []))
        for field, value in (
            ("can_open", False),
            ("title", "New"),
            ("message", "Other"),
            ("branch", "dev"),
        ):
            changed = vm.parse_listing(listing(row(**{field: value})))[0]
            self.assertEqual(vm.changed_ids(old, changed)[0], [SID], field)

    def test_added_and_removed(self) -> None:
        """New ids are created, vanished ids removed."""
        old = {c.id: c for c in vm.parse_listing(listing(row()))[0]}
        new = vm.parse_listing(listing(row("c" * 36)))[0]
        self.assertEqual(vm.changed_ids(old, new), (["c" * 36], [SID]))


class RaiseFlagTests(unittest.TestCase):
    """Second launch asks the first to come forward."""

    def test_flag_round_trip(self) -> None:
        """Requested once, consumed once."""
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "d"
            self.assertFalse(vm.consume_raise_flag(data))
            vm.request_raise(data)
            self.assertTrue(vm.consume_raise_flag(data))
            self.assertFalse(vm.consume_raise_flag(data))


class NoToolkitImportsTests(unittest.TestCase):
    """viewmodel must import on Linux: no tkinter, winreg or ctypes."""

    def test_source_has_no_windows_or_tk_imports(self) -> None:
        """Grep the module source."""
        src = (Path(vm.__file__)).read_text(encoding="utf-8")
        for name in ("tkinter", "winreg", "ctypes", "winsound"):
            self.assertNotIn(f"import {name}", src)


if __name__ == "__main__":
    unittest.main()
