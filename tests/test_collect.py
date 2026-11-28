"""Offline tests for collect: staleness rules and the tail reader."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import collect  # noqa: E402
import metadata  # noqa: E402

SESSION = "1463ad1c-2eb6-4be5-815e-377ff790c04a"
AGENT = "a0123456789abcdef"
NOW = 1_800_000_000.0


def iso(epoch: float) -> str:
    """Return a transcript-style ISO timestamp."""
    stamp = datetime.fromtimestamp(epoch, timezone.utc).isoformat()
    return stamp.replace("+00:00", "Z")


def use(epoch: float, name: str, tid: str, side: bool = False) -> dict[str, object]:
    """Return an assistant line holding one tool_use block."""
    return {
        "type": "assistant",
        "timestamp": iso(epoch),
        "isSidechain": side,
        "message": {"content": [{"type": "tool_use", "name": name, "id": tid}]},
    }


def result(epoch: float, tid: str, pad: int = 0) -> dict[str, object]:
    """Return a user line holding a tool_result (optionally padded)."""
    block = {"type": "tool_result", "tool_use_id": tid, "content": "x" * pad}
    return {"type": "user", "timestamp": iso(epoch), "message": {"content": [block]}}


def text(epoch: float, side: bool = False) -> dict[str, object]:
    """Return a plain assistant text line."""
    return {
        "type": "assistant",
        "timestamp": iso(epoch),
        "isSidechain": side,
        "message": {"content": [{"type": "text", "text": "hi"}]},
    }


class Env(unittest.TestCase):
    """Temp data dir with helpers to write entries and transcripts."""

    def setUp(self) -> None:
        """Create the temp dirs."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "entries").mkdir()

    def transcript(self, lines: list[dict[str, object]]) -> Path:
        """Write transcript lines and return the path."""
        path = self.dir / "t.jsonl"
        body = "\n".join(json.dumps(x) for x in lines) + "\n"
        path.write_text(body, encoding="utf-8")
        return path

    def entry(self, key: str = SESSION, **over: object) -> None:
        """Write an entry file."""
        data: dict[str, object] = {
            "v": 1,
            "session_id": SESSION,
            "agent_id": None,
            "kind": "permission",
            "message": "Bash: ls",
            "cwd": "C:\\work\\proj",
            "branch": "main",
            "ts": NOW - 100,
            "updated": NOW - 100,
            "pid": None,
            "pid_created": None,
            "image": None,
            "transcript_path": None,
            "tool_name": "Bash",
            "prompt_id": "p1",
        }
        data.update(over)
        (self.dir / "entries" / f"{key}.json").write_text(json.dumps(data), "utf-8")

    def collect(self, **kw: object) -> list[collect.Item]:
        """Run collect_items with no metadata and a fake probe."""
        kw.setdefault("probe", lambda pid: None)
        return collect.collect_items(
            self.dir, metadata.MetadataIndex(None), NOW, **kw  # type: ignore[arg-type]
        )


class StalenessTests(Env):
    """Each drop rule and each keep rule."""

    def test_unreadable_transcript_keeps(self) -> None:
        """A missing transcript degrades to keep."""
        self.entry(transcript_path=str(self.dir / "missing.jsonl"))
        self.assertEqual(len(self.collect()), 1)

    def test_null_pid_kept(self) -> None:
        """Null pid means unknown: the entry stays and the probe is never called."""
        self.entry(pid=None)

        def boom(pid: int) -> None:
            raise AssertionError("probe called")

        self.assertEqual(len(self.collect(probe=boom)), 1)

    def test_dead_pid_dropped(self) -> None:
        """An int pid whose process is gone drops the entry."""
        self.entry(pid=4242, pid_created=1, image="claude.exe")
        self.assertEqual(self.collect(probe=lambda pid: None), [])

    def test_pid_reuse_dropped(self) -> None:
        """Same pid with another creation time is a different process."""
        self.entry(pid=4242, pid_created=1, image="claude.exe")
        self.assertEqual(self.collect(probe=lambda pid: (2, "claude.exe")), [])

    def test_live_pid_kept(self) -> None:
        """Matching creation time and image keeps the entry."""
        self.entry(pid=4242, pid_created=1, image="claude.exe")
        self.assertEqual(len(self.collect(probe=lambda pid: (1, "claude.exe"))), 1)

    def test_over_a_week_dropped_and_six_days_kept(self) -> None:
        """Entries stay a week (owner decision 2026-11-24), then go."""
        self.entry(ts=NOW - 8 * 24 * 3600)
        self.assertEqual(self.collect(), [])
        self.entry(ts=NOW - 6 * 24 * 3600)
        self.assertEqual(len(self.collect()), 1)

    def test_corrupt_partial_wrong_version_and_ordering(self) -> None:
        """Bad files are ignored, good ones listed oldest first."""
        second = "22222222-2222-4222-8222-222222222222"
        self.entry(SESSION, ts=NOW - 10)
        self.entry(second, ts=NOW - 50)
        folder = self.dir / "entries"
        (folder / "33333333-3333-4333-8333-333333333333.json").write_text("{")
        self.entry("44444444-4444-4444-8444-444444444444", v=2)
        (folder / "not-an-id.json").write_text("{}")
        self.assertEqual([i.id for i in self.collect()], [second, SESSION])


class TranscriptTests(Env):
    """Transcript matching rules."""

    def dropped(self, lines: list[dict[str, object]], **over: object) -> bool:
        """Return True when the entry is dropped given ``lines``."""
        self.entry(transcript_path=str(self.transcript(lines)), **over)
        return self.collect() == []

    def test_unanswered_stays(self) -> None:
        """A tool_use with no result and nothing newer stays."""
        self.assertFalse(self.dropped([use(NOW - 101, "Bash", "t1")]))

    def test_tool_result_resolves(self) -> None:
        """The matching tool_result resolves the entry."""
        lines = [use(NOW - 101, "Bash", "t1"), result(NOW - 50, "t1")]
        self.assertTrue(self.dropped(lines))

    def test_match_three_seconds_before_ts_resolves(self) -> None:
        """The tool_use is written BEFORE ts: ts - 3 s must match."""
        lines = [use(NOW - 103, "Bash", "t1"), result(NOW - 50, "t1")]
        self.assertTrue(self.dropped(lines))

    def test_skew_after_ts_still_matches(self) -> None:
        """A tool_use 3 s after ts is inside the 5 s skew."""
        lines = [use(NOW - 97, "Bash", "t1"), result(NOW - 50, "t1")]
        self.assertTrue(self.dropped(lines))

    def test_newer_assistant_line_resolves(self) -> None:
        """A main-thread assistant line newer than ts proves the turn moved on."""
        self.assertTrue(self.dropped([use(NOW - 101, "Bash", "t1"), text(NOW - 90)]))

    def test_sidechain_assistant_line_does_not_resolve(self) -> None:
        """Subagent chatter in the main transcript is not an answer."""
        lines = [use(NOW - 101, "Bash", "t1"), text(NOW - 90, side=True)]
        self.assertFalse(self.dropped(lines))

    def test_parallel_read_result_alone_does_not_resolve(self) -> None:
        """A parallel auto-allowed Read result must not resolve the pending Bash."""
        lines = [
            use(NOW - 102, "Read", "r1"),
            use(NOW - 101, "Bash", "b1"),
            result(NOW - 99, "r1"),
        ]
        self.assertFalse(self.dropped(lines))

    def test_newest_matching_tool_use_wins(self) -> None:
        """An older, answered Bash must not resolve the newer pending one."""
        lines = [
            use(NOW - 300, "Bash", "old"),
            result(NOW - 290, "old"),
            use(NOW - 101, "Bash", "new"),
        ]
        self.assertFalse(self.dropped(lines))

    def test_tool_use_id_preferred(self) -> None:
        """A stored tool_use_id matches regardless of name or time."""
        lines = [use(NOW - 101, "AskUserQuestion", "q1"), result(NOW - 50, "q1")]
        self.assertTrue(
            self.dropped(lines, tool_name="AskUserQuestion", tool_use_id="q1")
        )

    def test_tool_use_pushed_out_by_big_result_still_found(self) -> None:
        """A 300 KB tool_result after the tool_use must not hide it from the tail."""
        lines = [
            text(NOW - 200),
            use(NOW - 101, "Bash", "t1"),
            result(NOW - 99, "other", pad=300_000),
            result(NOW - 50, "t1"),
        ]
        self.assertTrue(self.dropped(lines))

    def test_tool_use_not_in_tail_keeps(self) -> None:
        """No tool_use in the readable tail: keep."""
        self.assertFalse(self.dropped([text(NOW - 200)]))

    def test_subagent_uses_agent_transcript(self) -> None:
        """An agent entry reads agent_transcript_path and ignores isSidechain."""
        agent = self.dir / "agent.jsonl"
        agent.write_text(
            json.dumps(use(NOW - 101, "Bash", "a1", side=True))
            + "\n"
            + json.dumps(text(NOW - 90, side=True))
            + "\n",
            "utf-8",
        )
        self.entry(
            f"{SESSION}.{AGENT}",
            agent_id=AGENT,
            agent_transcript_path=str(agent),
            transcript_path=str(self.dir / "missing.jsonl"),
        )
        self.assertEqual(self.collect(), [])

    def test_malformed_lines_tolerated(self) -> None:
        """Garbage lines in the tail are skipped."""
        path = self.dir / "t.jsonl"
        good = json.dumps(use(NOW - 101, "Bash", "t1"))
        path.write_text("garbage\n{bad\n" + good + "\n", encoding="utf-8")
        self.entry(transcript_path=str(path))
        self.assertEqual(len(self.collect()), 1)

    def test_sibling_tool_use_line_does_not_resolve(self) -> None:
        """Parallel tool_use lines of one reply, stamped after ts, are not a newer turn."""
        a = use(NOW - 101, "Bash", "a")
        b = use(NOW - 95, "Read", "b")
        for rec in (a, b):
            rec["requestId"] = "req_1"
            rec["message"]["id"] = "msg_1"  # type: ignore[index]
        self.assertFalse(self.dropped([a, b]))

    def test_old_same_name_tool_use_not_matched(self) -> None:
        """Without a tool_use_id an older, resolved tool_use of the same name is out of range."""
        lines = [use(NOW - 400, "Bash", "old"), result(NOW - 390, "old")]
        self.assertFalse(self.dropped(lines))

    def test_unchanged_transcript_not_reread(self) -> None:
        """A second poll over unchanged files reuses the cached verdict."""
        self.entry(transcript_path=str(self.transcript([use(NOW - 101, "Bash", "t")])))
        with mock.patch.object(collect, "read_tail", wraps=collect.read_tail) as spy:
            self.collect(answered=collect.transcript_says_answered)
            self.collect(answered=collect.transcript_says_answered)
        self.assertEqual(spy.call_count, 1)

    def test_changed_transcript_rechecked(self) -> None:
        """Appending a result changes the cache key and resolves the entry."""
        path = self.transcript([use(NOW - 101, "Bash", "t")])
        self.entry(transcript_path=str(path))
        self.assertEqual(
            len(self.collect(answered=collect.transcript_says_answered)), 1
        )
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result(NOW - 50, "t")) + "\n")
        self.assertEqual(self.collect(answered=collect.transcript_says_answered), [])

    def test_cheap_collect_skips_transcript(self) -> None:
        """answered=None never touches the transcript (used by dismiss/open lookups)."""
        self.entry(
            transcript_path=str(
                self.transcript([use(NOW - 101, "Bash", "t"), result(NOW - 50, "t")])
            )
        )
        self.assertEqual(len(self.collect(answered=None)), 1)


class TailTests(Env):
    """The backwards reader."""

    def test_reads_back_to_old_line(self) -> None:
        """Reading spans blocks until a line older than ts - 60 s is seen."""
        old = [text(NOW - 5000 + i) for i in range(40)]
        big = [result(NOW - 99, "x", pad=100_000)]
        path = self.transcript(old + big + [use(NOW - 101, "Bash", "t1")])
        records = collect.read_tail(path, NOW - 160)
        ids = [b.get("id") for r in records for b in collect._blocks(r)]
        self.assertIn("t1", ids)

    def test_capped_at_2mb(self) -> None:
        """A huge file is not read past the cap."""
        path = self.transcript(
            [result(NOW - 99, "x", pad=3_000_000), use(NOW - 1, "Bash", "t")]
        )
        records = collect.read_tail(path, NOW - 160)
        self.assertEqual([r["type"] for r in records], ["assistant"])


if __name__ == "__main__":
    unittest.main()
