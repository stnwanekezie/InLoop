"""Offline tests: a turn that ends by asking the owner something is flagged as a question."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import attention_common as common  # noqa: E402
import fixtures_lib as fx  # noqa: E402
from test_hook import HookBase  # noqa: E402


class FindQuestionTests(unittest.TestCase):
    """``find_question`` picks the asking line of the closing paragraph, and only that."""

    def test_plain_closing_question(self) -> None:
        text = "Done. Tests pass.\n\nShould I save the rule to memory?"
        self.assertEqual(
            common.find_question(text), "Should I save the rule to memory?"
        )

    def test_markdown_decoration_after_the_mark_is_ignored(self) -> None:
        for text in (
            "**Should I push?**",
            "Should I push? ",
            'Should I push "now"?"',
            "(Should I push?)",
            "_Should I push?_",
            "Should I push?`",
        ):
            self.assertIsNotNone(common.find_question(text), text)

    def test_statement_is_not_a_question(self) -> None:
        self.assertIsNone(common.find_question("All done. Nothing to decide."))
        self.assertIsNone(common.find_question(""))
        self.assertIsNone(common.find_question(None))
        self.assertIsNone(common.find_question(42))

    def test_question_answered_earlier_in_the_message_does_not_flag(self) -> None:
        text = "Why did it fail?\n\nBecause the import was stale. Fixed and pushed."
        self.assertIsNone(common.find_question(text))

    def test_question_inside_a_code_fence_is_ignored(self) -> None:
        text = "Here is the query:\n\n```sql\nselect 1 where x = ?\n```"
        self.assertIsNone(common.find_question(text))
        self.assertIsNone(common.find_question("run:\n```\nwhy?\n"))  # unclosed fence

    def test_options_list_after_the_question_still_flags(self) -> None:
        text = "Which fix do you prefer?\n\n- Option A\n- Option B"
        self.assertEqual(common.find_question(text), "Which fix do you prefer?")
        numbered = "Which fix do you prefer?\n\n1. A\n2. B"
        self.assertEqual(common.find_question(numbered), "Which fix do you prefer?")

    def test_list_without_a_question_before_it_does_not_flag(self) -> None:
        self.assertIsNone(common.find_question("Changes:\n\n- a\n- b"))

    def test_url_with_a_trailing_query_mark_is_not_a_question(self) -> None:
        self.assertIsNone(common.find_question("See https://example.com/page?"))

    def test_question_followed_by_a_line_in_the_same_paragraph_still_flags(
        self,
    ) -> None:
        """Deliberately inclusive: a missed ask costs more than an extra card."""
        self.assertEqual(
            common.find_question("Is it fast?\nLet me know."), "Is it fast?"
        )

    def test_fullwidth_question_mark(self) -> None:
        self.assertIsNotNone(common.find_question("続けますか？"))

    def test_message_is_redacted_and_capped(self) -> None:
        text = "Use token sk-" + "a" * 40 + " " + "x" * 400 + "?"
        found = common.find_question(text)
        self.assertIsNotNone(found)
        self.assertLessEqual(len(found or ""), common.MESSAGE_MAX)
        self.assertNotIn("a" * 40, found or "")

    def test_huge_message_only_scans_the_tail(self) -> None:
        text = "x" * 500_000 + "\n\nProceed?"
        self.assertEqual(common.find_question(text), "Proceed?")


class StopQuestionHookTests(HookBase):
    """The Stop event creates a question entry; the owner's next prompt clears it."""

    def _stop(self, message: object, **over: object) -> None:
        self.send(fx.stop(last_assistant_message=message, **over), 1)

    def test_stop_with_a_question_creates_a_question_entry(self) -> None:
        self._stop("Done.\n\nBind PR 420 so Auto-fix can watch it?")
        entry = self.entries()[fx.SESSION]
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["message"], "Bind PR 420 so Auto-fix can watch it?")
        self.assertEqual(entry["prompt_id"], fx.PROMPT_1)
        self.assertNotIn("tool_name", entry)
        self.assertNotIn("tool_use_id", entry)
        self.assertEqual(self.walks, 1)

    def test_stop_without_a_question_creates_nothing(self) -> None:
        self._stop("All done.")
        self.assertEqual(self.entries(), {})

    def test_minimal_stop_without_a_message_creates_nothing(self) -> None:
        self.send(fx.stop_minimal(), 1)
        self.assertEqual(self.entries(), {})

    def test_owner_reply_clears_the_question_and_tombstones_it(self) -> None:
        self._stop("Ship it?")
        self.send(fx.user_prompt_submit(prompt_id=fx.PROMPT_2), 5)
        self.assertEqual(self.entries(), {})
        self.assertTrue(any((self.dir / "resolved").iterdir()))

    def test_next_stop_replaces_the_old_question_with_the_new_one(self) -> None:
        self._stop("First question?")
        self._stop("Second question?", prompt_id=fx.PROMPT_2)
        self.assertEqual(self.entries()[fx.SESSION]["message"], "Second question?")

    def test_next_stop_without_a_question_clears_the_old_one(self) -> None:
        self._stop("First question?")
        self._stop("Fine, done.", prompt_id=fx.PROMPT_2)
        self.assertEqual(self.entries(), {})

    def test_permission_entry_is_replaced_by_the_closing_question(self) -> None:
        self.send(fx.permission_request())
        self._stop("Ok to proceed?")
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[fx.SESSION]["kind"], "question")

    def test_session_end_clears_the_question(self) -> None:
        self._stop("Ship it?")
        self.send(fx.session_end(), 1)
        self.assertEqual(self.entries(), {})

    def test_subagent_stop_never_flags(self) -> None:
        """A subagent's closing message is a report to the parent, not to the owner."""
        self.send(
            fx.subagent_stop(last_assistant_message="Should the parent retry?"), 1
        )
        self.assertEqual(self.entries(), {})

    def test_question_entry_is_redacted(self) -> None:
        self._stop("Use sk-" + "b" * 40 + " here?")
        self.assertNotIn("b" * 40, self.entries()[fx.SESSION]["message"])


if __name__ == "__main__":
    unittest.main()


def _line(kind: str, *blocks: dict[str, object], **extra: object) -> str:
    """One transcript line: ``kind`` is ``user`` or ``assistant``."""
    import json  # local: only this helper writes transcripts

    return json.dumps({"type": kind, "message": {"content": list(blocks)}, **extra})


WRAP_UP = {
    "type": "tool_use",
    "name": common.WRAP_UP_TOOL,
    "input": {"recap": "Done.", "ask": "Merge #452 after checking it?"},
}


class WrapUpAskTests(HookBase):
    """The wrap-up box's ask becomes a question card on Stop."""

    def _transcript(self, *lines: str) -> str:
        path = self.dir / "t.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def test_ask_from_this_turn_creates_a_question_entry(self) -> None:
        path = self._transcript(
            _line("user", {"type": "text", "text": "go"}),
            _line("assistant", WRAP_UP),
            _line("user", {"type": "tool_result", "content": "ok"}),
            _line("assistant", {"type": "text", "text": "All done."}),
        )
        self.send(fx.stop(transcript_path=path, last_assistant_message="All done."), 1)
        entry = self.entries()[fx.SESSION]
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["message"], "Merge #452 after checking it?")

    def test_ask_from_an_earlier_turn_does_not_count(self) -> None:
        path = self._transcript(
            _line("assistant", WRAP_UP),
            _line("user", {"type": "text", "text": "next thing"}),
            _line("assistant", {"type": "text", "text": "Done."}),
        )
        self.send(fx.stop(transcript_path=path, last_assistant_message="Done."), 1)
        self.assertEqual(self.entries(), {})

    def test_wrap_up_without_an_ask_creates_nothing(self) -> None:
        bare = {**WRAP_UP, "input": {"recap": "Done."}}
        path = self._transcript(_line("assistant", bare))
        self.send(fx.stop(transcript_path=path, last_assistant_message="Done."), 1)
        self.assertEqual(self.entries(), {})

    def test_subagent_wrap_up_is_ignored(self) -> None:
        path = self._transcript(_line("assistant", WRAP_UP, isSidechain=True))
        self.send(fx.stop(transcript_path=path, last_assistant_message="Done."), 1)
        self.assertEqual(self.entries(), {})

    def test_missing_or_bad_transcript_falls_back_to_prose(self) -> None:
        self.send(
            fx.stop(transcript_path="/nope/x.jsonl", last_assistant_message="Ship it?"),
            1,
        )
        self.assertEqual(self.entries()[fx.SESSION]["message"], "Ship it?")
        self.assertIsNone(common.find_wrap_up_ask(None))
        self.assertIsNone(common.find_wrap_up_ask(42))
