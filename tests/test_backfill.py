"""Offline tests for the start-up backfill of unanswered closing questions."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import attention_common as common  # noqa: E402
import backfill  # noqa: E402
import collect  # noqa: E402
from metadata import MetadataIndex, SessionMeta  # noqa: E402

CLI = "11111111-2222-3333-4444-555555555555"
NOW = 1_800_000_000.0


def stamp(offset_s: float) -> str:
    """Return the ISO time ``offset_s`` seconds before NOW."""
    return datetime.fromtimestamp(NOW - offset_s, timezone.utc).isoformat()


def assistant(
    text: str, ago: float, tool: bool = False, name: str = "Bash", data: object = None
) -> dict[str, object]:
    """Return an assistant transcript line."""
    block: dict[str, object] = (
        {"type": "tool_use", "id": "t1", "name": name, "input": data or {}}
        if tool
        else {"type": "text", "text": text}
    )
    return {
        "type": "assistant",
        "timestamp": stamp(ago),
        "message": {"content": [block]},
    }


def user(ago: float, tool_result: bool = False) -> dict[str, object]:
    """Return a user transcript line (a reply, or a tool result)."""
    block = (
        {"type": "tool_result", "tool_use_id": "t1"}
        if tool_result
        else {"type": "text", "text": "ok"}
    )
    return {"type": "user", "timestamp": stamp(ago), "message": {"content": [block]}}


class FakeIndex:
    """Stands in for MetadataIndex: only ``live_sessions`` is used."""

    def __init__(self, metas: list[SessionMeta]) -> None:
        self.metas = metas

    def live_sessions(self) -> list[SessionMeta]:
        """Return the canned sessions."""
        return self.metas


class BackfillTests(unittest.TestCase):
    """The backfill writes the entry the Stop hook would have, and only then."""

    def setUp(self) -> None:
        """Make a temp projects folder, data dir and one session."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.data = root / "data"
        self.project = root / "projects" / "slug"
        self.project.mkdir(parents=True)
        self.meta = SessionMeta(
            path=root / "s.json",
            mtime_ns=0,
            session_id="local_x",
            title="T",
            cwd=str(root),
            scheduled=False,
            archived=False,
            cli_id=CLI,
        )
        patcher = mock.patch.object(
            backfill, "transcript_roots", return_value=[self.project]
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def transcript(self, *records: dict[str, object], idle: float = 0.0) -> None:
        """Write the session transcript; its mtime is ``idle`` seconds before NOW."""
        path = self.project / f"{CLI}.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        os.utime(path, (NOW - idle, NOW - idle))

    def run_backfill(self) -> int:
        """Run the backfill at NOW."""
        return backfill.run(FakeIndex([self.meta]), self.data, now=NOW)  # type: ignore[arg-type]

    def entries(self) -> list[common.Entry]:
        """Return the stored entries."""
        return common.list_entries(self.data)

    def test_closing_question_after_tool_work_is_flagged(self) -> None:
        self.transcript(
            user(900),
            assistant("", 800, tool=True),
            user(790, tool_result=True),
            assistant("Done.\n\nShould I push it?", 780),
        )
        self.assertEqual(self.run_backfill(), 1)
        (entry,) = self.entries()
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["message"], "Should I push it?")
        self.assertEqual(entry["session_id"], CLI)
        self.assertTrue(entry["backfill"])

    def test_statement_and_answered_and_midflight_are_not_flagged(self) -> None:
        for records in (
            (user(900), assistant("All done.", 800)),
            (user(900), assistant("Push it?", 800), user(700)),
            (user(900), assistant("Push it?", 800), assistant("", 790, tool=True)),
        ):
            self.transcript(*records)
            self.assertEqual(self.run_backfill(), 0)
        self.assertEqual(self.entries(), [])

    def test_old_transcripts_are_skipped(self) -> None:
        self.transcript(user(700_000), assistant("Push it?", 690_000))
        self.assertEqual(self.run_backfill(), 0)

    def test_unanswered_question_tool_and_plan_are_recovered(self) -> None:
        for name, data, kind, message in (
            (
                "AskUserQuestion",
                {"questions": [{"question": "Which db?"}]},
                "question",
                "Which db?",
            ),
            ("ExitPlanMode", {"plan": "# Ship it\nx"}, "plan", "Ship it"),
        ):
            self.transcript(
                user(900), assistant("", 800, tool=True, name=name, data=data)
            )
            self.assertEqual(self.run_backfill(), 1)
            (entry,) = self.entries()
            self.assertEqual(
                (
                    entry["kind"],
                    entry["message"],
                    entry["tool_name"],
                    entry["tool_use_id"],
                ),
                (kind, message, name, "t1"),
            )
            (common.entries_dir(self.data) / f"{CLI}.json").unlink()
            (self.data / backfill.LEDGER).unlink()

    def test_old_permission_prompt_needs_ten_idle_minutes(self) -> None:
        records = (
            user(5000),
            assistant("", 4000, tool=True, data={"command": "ls"}),
        )
        self.transcript(*records, idle=60)  # may still be a running tool
        self.assertEqual(self.run_backfill(), 0)
        self.transcript(*records, idle=backfill.PERMISSION_IDLE_S)
        self.assertEqual(self.run_backfill(), 1)
        (entry,) = self.entries()
        self.assertEqual(
            (entry["kind"], entry["message"], entry["tool_name"]),
            ("permission", "Bash: ls", "Bash"),
        )

    def test_answered_tool_is_not_recovered(self) -> None:
        self.transcript(
            user(5000),
            assistant("", 4000, tool=True),
            user(3000, tool_result=True),
            idle=3000,
        )
        self.assertEqual(self.run_backfill(), 0)

    def test_dismissed_card_is_not_recreated(self) -> None:
        self.transcript(user(900), assistant("Push it?", 800))
        self.assertEqual(self.run_backfill(), 1)
        (common.entries_dir(self.data) / f"{CLI}.json").unlink()  # owner dismissed it
        self.assertEqual(self.run_backfill(), 0)
        self.transcript(
            user(900), assistant("Push it?", 800), user(700), assistant("Again?", 600)
        )
        self.assertEqual(self.run_backfill(), 1)  # a newer question is a new card

    def test_hook_entry_is_never_overwritten(self) -> None:
        self.transcript(user(900), assistant("Push it?", 800))
        folder = common.entries_dir(self.data)
        folder.mkdir(parents=True)
        (folder / f"{CLI}.json").write_text(json.dumps({"v": 1, "kind": "permission"}))
        self.assertEqual(self.run_backfill(), 0)

    def test_collect_keeps_backfilled_entry_past_the_hook_window_then_drops_on_reply(
        self,
    ) -> None:
        self.transcript(user(60_000), assistant("Push it?", 50_000))
        entry = {
            "v": 1, "session_id": CLI, "kind": "question", "ts": NOW - 50_000,
            "backfill": True, "pid": None,
            "transcript_path": str(self.project / f"{CLI}.jsonl"),
        }  # fmt: skip
        folder = common.entries_dir(self.data)
        folder.mkdir(parents=True)
        (folder / f"{CLI}.json").write_text(json.dumps(entry), encoding="utf-8")
        kept = collect.collect_items(self.data, MetadataIndex(None), NOW, answered=None)
        self.assertEqual([i.id for i in kept], [CLI])  # 14 h old, still inside the week
        self.assertFalse(collect.transcript_says_answered(entry))
        self.transcript(user(60_000), assistant("Push it?", 50_000), user(100))
        self.assertTrue(collect.transcript_says_answered(entry))


if __name__ == "__main__":
    unittest.main()


class RescanTests(BackfillTests):
    """The periodic pass: only recent transcripts, and a dismissed card stays dismissed."""

    def rescan(self) -> int:
        """Run a periodic pass at NOW."""
        return backfill.run(
            FakeIndex([self.meta]), self.data, now=NOW, recent_only=True  # type: ignore[arg-type]
        )

    def test_rescan_finds_a_session_that_just_ended_on_a_question(self) -> None:
        self.transcript(user(900), assistant("Push it?", 120), idle=120)
        self.assertEqual(self.rescan(), 1)

    def test_rescan_skips_transcripts_older_than_the_recent_window(self) -> None:
        self.transcript(
            user(900), assistant("Push it?", 800), idle=backfill.RECENT_S + 60
        )
        self.assertEqual(self.rescan(), 0)
        self.assertEqual(self.run_backfill(), 1)  # the start-up pass still sees it

    def test_dismissed_hook_entry_is_not_recreated(self) -> None:
        """A hook wrote the card, the owner dismissed it (file deleted): no resurrection."""
        self.transcript(user(900), assistant("Push it?", 120), idle=120)
        key = common.entry_key(CLI)
        target = common.entries_dir(self.data) / f"{key}.json"
        common.atomic_write(target, json.dumps({"v": 1, "session_id": CLI}))
        self.assertEqual(
            self.rescan(), 0
        )  # hook entry present: remembered, not rewritten
        target.unlink()  # Dismiss
        self.assertEqual(self.rescan(), 0)
        self.assertEqual(self.entries(), [])

    def test_a_newer_question_after_a_dismiss_is_flagged(self) -> None:
        self.transcript(user(900), assistant("Push it?", 600), idle=600)
        self.assertEqual(self.rescan(), 1)
        for path in common.entries_dir(self.data).glob("*.json"):
            path.unlink()
        self.transcript(
            user(900),
            assistant("Push it?", 600),
            user(500),
            assistant("Merge it?", 60),
            idle=60,
        )
        self.assertEqual(self.rescan(), 1)


class PendingToolClearsTests(BackfillTests):
    """A backfilled pending tool disappears when its own result arrives."""

    def test_long_tool_card_clears_on_its_result(self) -> None:
        self.transcript(user(2000), assistant("", 1900, tool=True), idle=1800)
        self.assertEqual(self.run_backfill(), 1)
        (entry,) = self.entries()
        self.assertFalse(collect.transcript_says_answered(entry))
        self.transcript(
            user(2000),
            assistant("", 1900, tool=True),
            user(10, tool_result=True),
        )
        self.assertTrue(collect.transcript_says_answered(entry))
