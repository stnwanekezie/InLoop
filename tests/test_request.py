"""Offline tests: a closing statement that asks the owner to act is flagged like a question."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import attention_common as common  # noqa: E402
import fixtures_lib as fx  # noqa: E402
import backfill  # noqa: E402
from metadata import SessionMeta  # noqa: E402
from test_backfill import (  # noqa: E402
    NOW,
    BackfillTests,
    FakeIndex,
    assistant,
    user,
)
from test_hook import HookBase  # noqa: E402


class FindRequestTests(unittest.TestCase):
    """``find_request`` flags phrases that ask a person to act, in the closing paragraph only."""

    def test_requests_without_a_question_mark_are_found(self) -> None:
        for text, line in (
            (
                "Reports are uncommitted.\n\nPlease commit and PR them.",
                "Please commit and PR them.",
            ),
            ("All set.\n\nWaiting on your approval.", "Waiting on your approval."),
            ("Blocked on a human to merge #443.", "Blocked on a human to merge #443."),
            ("Needs your decision before I continue.", None),
            ("Let me know which option you prefer.", None),
            ("You need to run the migration first.", None),
            ("Action required: rotate the key.", None),
            ("I need you to approve the plan.", None),
            ("Over to you.", "Over to you."),
        ):
            with self.subTest(text=text):
                found = common.find_request(text)
                self.assertIsNotNone(found)
                if line:
                    self.assertEqual(found, line)

    def test_plain_statements_are_not_flagged(self) -> None:
        for text in (
            "All done. Tests pass.",
            "Reports are committed in worktree X.",
            "Merged PR 12 and deleted the branch.",
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(common.find_request(text))

    def test_non_text_is_ignored(self) -> None:
        for value in (None, 42, b"please", ["please"]):
            self.assertIsNone(common.find_request(value))

    def test_only_the_closing_paragraph_counts(self) -> None:
        text = "Please note the cache is warm.\n\nThe build is green and merged."
        self.assertIsNone(common.find_request(text))

    def test_a_request_inside_a_code_fence_is_ignored(self) -> None:
        text = "Done.\n\n```\nplease run this\n```\n"
        self.assertIsNone(common.find_request(text))

    def test_request_before_an_options_list_is_found(self) -> None:
        text = "Done.\n\nPlease choose one:\n\n- a\n- b"
        self.assertEqual(common.find_request(text), "Please choose one: a")

    def test_a_bare_header_takes_the_line_under_it(self) -> None:
        text = "Report.\n\n**Needs owner:**\n\n- merge #453 to unblock b2"
        self.assertEqual(
            common.find_request(text), "**Needs owner:** merge #453 to unblock b2"
        )

    def test_a_report_that_nothing_is_needed_is_not_flagged(self) -> None:
        for text in (
            "Needs owner: none.",
            "**Needs owner:** nothing new.",
            "Waiting on you: no one, all clear.",
            "Blocked / needs owner: no new items.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(common.find_request(text))

    def test_a_secret_in_the_line_is_masked(self) -> None:
        found = common.find_request("Please set token=sk-abc123abc123abc123abc123")
        self.assertNotIn("abc123abc123", found or "")

    def test_a_question_wins_over_a_request(self) -> None:
        text = "Please review.\n\nShould I merge it?"
        self.assertEqual(common.find_waiting(text), "Should I merge it?")
        self.assertEqual(common.find_waiting("Please review."), "Please review.")
        self.assertIsNone(common.find_waiting("All done."))


class RequestHookTests(HookBase):
    """The Stop event flags a closing request; the owner's next prompt clears it."""

    def test_stop_with_a_request_creates_a_question_entry(self) -> None:
        self.send(
            fx.stop(last_assistant_message="Done.\n\nPlease commit the audit reports."),
            1,
        )
        entry = self.entries()[fx.SESSION]
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["message"], "Please commit the audit reports.")
        self.assertNotIn("tool_name", entry)

    def test_stop_with_a_plain_statement_creates_nothing(self) -> None:
        self.send(fx.stop(last_assistant_message="All done."), 1)
        self.assertEqual(self.entries(), {})


class RequestBackfillTests(BackfillTests):
    """The transcript scan flags a closing request in a session whose hooks never fired."""

    def test_closing_request_is_flagged(self) -> None:
        self.transcript(
            user(900), assistant("Reports ready.\n\nPlease merge #443.", 800)
        )
        self.assertEqual(self.run_backfill(), 1)
        (entry,) = self.entries()
        self.assertEqual(entry["message"], "Please merge #443.")
        self.assertTrue(entry["backfill"])

    def test_answered_request_is_not_flagged(self) -> None:
        self.transcript(user(900), assistant("Please merge #443.", 800), user(700))
        self.assertEqual(self.run_backfill(), 0)

    def sibling(self, title: str, ago: float, *records: dict[str, object]) -> str:
        """Add a second session with ``title`` whose transcript ended ``ago`` seconds before NOW."""
        cli = "99999999-2222-3333-4444-555555555555"
        path = self.project / f"{cli}.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        os.utime(path, (NOW - ago, NOW - ago))
        self.other = SessionMeta(
            path=self.meta.path,
            mtime_ns=0,
            session_id="local_y",
            title=title,
            cwd=self.meta.cwd,
            scheduled=True,
            archived=False,
            cli_id=cli,
        )
        return cli

    def run_both(self) -> int:
        """Run the scan over this session and its sibling."""
        return backfill.run(FakeIndex([self.meta, self.other]), self.data, now=NOW)  # type: ignore[arg-type]

    def test_a_newer_run_of_the_same_task_replaces_the_older_report(self) -> None:
        self.transcript(user(900), assistant("Please merge #443.", 800), idle=800)
        cli = self.sibling("T", 100, user(90), assistant("Please merge #443.", 80))
        self.assertEqual(self.run_both(), 1)
        (entry,) = self.entries()
        self.assertEqual(entry["session_id"], cli)  # only the newer run

    def test_different_tasks_each_keep_their_card(self) -> None:
        self.transcript(user(900), assistant("Please merge #443.", 800), idle=800)
        self.sibling("Another task", 100, user(90), assistant("Please review.", 80))
        self.assertEqual(self.run_both(), 2)

    def test_a_blocked_prompt_is_never_replaced_by_a_newer_run(self) -> None:
        self.transcript(
            user(900),
            assistant(
                "",
                800,
                tool=True,
                name="AskUserQuestion",
                data={"questions": [{"question": "Which db?"}]},
            ),
            idle=800,
        )
        self.sibling("T", 100, user(90), assistant("Please merge #443.", 80))
        self.assertEqual(self.run_both(), 2)


if __name__ == "__main__":
    unittest.main()
