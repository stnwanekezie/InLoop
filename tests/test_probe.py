"""Offline tests for probe.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import probe  # noqa: E402


class ProbeTests(unittest.TestCase):
    """A probe logs ids and sizes only, prints nothing and never fails."""

    def setUp(self) -> None:
        """Point the data folder at a temp dir."""
        self.tmp = tempfile.TemporaryDirectory()
        os.environ[probe.DATA_ENV] = self.tmp.name

    def tearDown(self) -> None:
        """Clean up the temp dir and env."""
        os.environ.pop(probe.DATA_ENV, None)
        self.tmp.cleanup()

    def _rows(self) -> list[dict[str, object]]:
        """Read back logged rows."""
        text = (Path(self.tmp.name) / "probe.jsonl").read_text("utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def test_logs_ids_and_sizes_not_content(self) -> None:
        """Opaque ids and the transcript size are logged; message and tool input are not."""
        transcript = Path(self.tmp.name) / "t.jsonl"
        transcript.write_text("12345", encoding="utf-8")
        payload = {
            "session_id": "s1",
            "prompt_id": "p1",
            "agent_id": "a1",
            "tool_use_id": "tu1",
            "message": "secret sk-123",
            "tool_input": {"command": "echo hunter2"},
            "cwd": str(Path(self.tmp.name) / "private-project"),
            "transcript_path": str(transcript),
            "agent_transcript_path": str(transcript),
        }
        self.assertEqual(
            probe.main(["p", "Notification"], json.dumps(payload).encode()), 0
        )
        row = self._rows()[0]
        self.assertEqual(
            (row["prompt_id"], row["agent_id"], row["tool_use_id"]), ("p1", "a1", "tu1")
        )
        self.assertEqual(row["transcript_size"], 5)
        self.assertEqual(row["message_len"], len("secret sk-123"))
        self.assertNotIn("hunter2", json.dumps(row))
        self.assertNotIn("sk-123", json.dumps(row))
        self.assertNotIn(str(Path(self.tmp.name)), json.dumps(row))
        self.assertNotIn("cwd", row)
        self.assertNotIn("transcript_path", row)
        self.assertNotIn("agent_transcript_path", row)

    def test_bad_payloads_exit_zero(self) -> None:
        """Invalid, empty, non-object and non-UTF-8 payloads are tolerated."""
        for raw in (b"", b"not json", b"[1,2]", b"\xff\xfe\x00"):
            self.assertEqual(probe.main(["p", "Stop"], raw), 0)
        self.assertEqual(len(self._rows()), 4)

    def test_unwritable_folder_exit_zero(self) -> None:
        """A data folder that cannot be created does not raise."""
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x", encoding="utf-8")
        os.environ[probe.DATA_ENV] = str(blocker / "sub")
        self.assertEqual(probe.main(["p", "Stop"], b"{}"), 0)

    def test_script_is_silent(self) -> None:
        """Running as a script prints nothing on stdout or stderr and exits 0."""
        env = {**os.environ, probe.DATA_ENV: self.tmp.name}
        out = subprocess.run(
            [sys.executable, str(HERE / "probe.py"), "Stop"],
            input=b"{}",
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))


if __name__ == "__main__":
    unittest.main()
