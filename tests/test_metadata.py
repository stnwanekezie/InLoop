"""Offline tests for metadata: whitelist, id mapping, archive flips, rescan throttle."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import metadata  # noqa: E402

CLI = "1f486a96-5f4a-4d60-863c-d4c3ef000001"
PRIOR = "2f486a96-5f4a-4d60-863c-d4c3ef000002"
LOCAL = "local_0032d883-a976-412c-820b-93f83e318c56"


def write_session(root: Path, **over: object) -> Path:
    """Write a session file carrying sensitive extras that must never surface."""
    data: dict[str, object] = {
        "sessionId": LOCAL,
        "cliSessionId": CLI,
        "priorCliSessionIds": [PRIOR],
        "cwd": "C:\\work\\proj",
        "title": "My chat",
        "scheduledTaskId": "",
        "isArchived": False,
        "accountId": "SECRET-ACCOUNT",
        "email": "a@b.c",
        "postTurnSummary": {"text": "SECRET-SUMMARY"},
    }
    data.update(over)
    folder = root / "acct" / "org"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{data['sessionId']}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class MetadataTests(unittest.TestCase):
    """Index behaviour against fixture files."""

    def setUp(self) -> None:
        """Create a temp root and a fake clock."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100.0

    def index(self) -> metadata.MetadataIndex:
        """Return an index with the controllable clock."""
        return metadata.MetadataIndex(self.root, lambda: self.now)

    def test_maps_current_and_prior_ids(self) -> None:
        """Resumed sessions map through cliSessionId and priorCliSessionIds."""
        write_session(self.root)
        idx = self.index()
        for sid in (CLI, PRIOR):
            found = idx.lookup(sid)
            self.assertIsNotNone(found)
            self.assertEqual(found.open_url, "claude://claude.ai/epitaxy/" + LOCAL)
        self.assertIsNone(idx.lookup("3f486a96-5f4a-4d60-863c-d4c3ef000003"))

    def test_whitelist_only(self) -> None:
        """Sensitive keys never appear on the parsed object."""
        write_session(self.root)
        found = self.index().lookup(CLI)
        self.assertNotIn("SECRET", repr(found))
        self.assertEqual(found.title, "My chat")

    def test_scheduled_label_follows_non_empty_task_id(self) -> None:
        """Scheduled is true only for a non-empty string (label unverified, see README)."""
        write_session(self.root, scheduledTaskId="routed-build")
        self.assertTrue(self.index().lookup(CLI).scheduled)

    def test_empty_or_missing_task_id_not_scheduled(self) -> None:
        """Empty and non-string ids are not scheduled."""
        write_session(self.root, scheduledTaskId=None)
        self.assertFalse(self.index().lookup(CLI).scheduled)

    def test_session_id_must_equal_filename(self) -> None:
        """A file whose sessionId differs from its name is ignored."""
        path = write_session(self.root)
        path.rename(path.with_name("local_ffffffff-a976-412c-820b-93f83e318c56.json"))
        self.assertIsNone(self.index().lookup(CLI))

    def test_malformed_sessionid_rejected(self) -> None:
        """A sessionId that is not local_<uuid> never builds a link."""
        write_session(self.root, sessionId="local_../../x")
        self.assertIsNone(self.index().lookup(CLI))

    def test_corrupt_and_huge_files_ignored(self) -> None:
        """Corrupt JSON and files over 1 MB yield no metadata and no error."""
        path = write_session(self.root)
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.index().lookup(CLI))
        path.write_text(json.dumps({"pad": "x" * 1_100_000}), encoding="utf-8")
        self.assertIsNone(self.index().lookup(CLI))

    def test_archive_flip_caught_by_mtime(self) -> None:
        """isArchived flipping between rescans is seen on the next lookup."""
        path = write_session(self.root)
        idx = self.index()
        self.assertFalse(idx.lookup(CLI).archived)
        write_session(self.root, isArchived=True)
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.now += 1  # well inside the 10 s rescan window
        self.assertTrue(idx.lookup(CLI).archived)
        self.assertIsNone(metadata.open_url_for(idx.lookup(CLI)))

    def test_rescan_throttled_then_finds_new_file(self) -> None:
        """New files appear only after the rescan interval."""
        idx = self.index()
        self.assertIsNone(idx.lookup(CLI))
        write_session(self.root)
        self.now += 1
        self.assertIsNone(idx.lookup(CLI))
        self.now += metadata.RESCAN_S
        self.assertIsNotNone(idx.lookup(CLI))

    def test_missing_root_degrades(self) -> None:
        """No directory means no metadata."""
        idx = metadata.MetadataIndex(self.root / "nope")
        self.assertIsNone(idx.lookup(CLI))
        self.assertIsNone(metadata.MetadataIndex(None).lookup(CLI))

    def test_deleted_file_forgotten(self) -> None:
        """A removed file stops mapping."""
        path = write_session(self.root)
        idx = self.index()
        self.assertIsNotNone(idx.lookup(CLI))
        path.unlink()
        self.assertIsNone(idx.lookup(CLI))

    def test_lookup_during_slow_scan_does_not_block(self) -> None:
        """A background scan in progress never stalls lookup; it answers without enrichment."""
        write_session(self.root)
        idx = metadata.MetadataIndex(self.root, lambda: self.now, background=True)
        release = threading.Event()
        real_walk = idx._walk

        def slow_walk() -> tuple[dict[Path, int], bool]:
            release.wait(10)
            return real_walk()

        with mock.patch.object(idx, "_walk", slow_walk):
            done: list[object] = []
            worker = threading.Thread(target=lambda: done.append(idx.lookup(CLI)))
            worker.start()
            worker.join(2)
            self.assertFalse(worker.is_alive(), "lookup blocked on the scan")
            self.assertEqual(done, [None])
            release.set()
            for _ in range(100):
                if idx.lookup(CLI) is not None:
                    break
                threading.Event().wait(0.05)
        self.assertIsNotNone(idx.lookup(CLI))

    def test_partial_walk_keeps_known_files(self) -> None:
        """An OSError mid-walk must not make unseen files look deleted."""
        write_session(self.root)
        idx = self.index()
        self.assertIsNotNone(idx.lookup(CLI))
        with mock.patch.object(idx, "_walk", return_value=({}, False)):
            self.now += metadata.RESCAN_S
            self.assertIsNotNone(idx.lookup(CLI))


if __name__ == "__main__":
    unittest.main()
