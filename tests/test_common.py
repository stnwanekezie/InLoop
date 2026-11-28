"""Offline tests for attention_common: data dir, ids, redaction, files, process identity."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import attention_common as common  # noqa: E402


class DataDirTests(unittest.TestCase):
    """The default data dir is under home, never AppData; overrides are honoured."""

    def test_default_not_under_appdata(self) -> None:
        """Default is ~/.claude-attention and is not under LOCALAPPDATA."""
        with tempfile.TemporaryDirectory() as home:
            env = {
                "USERPROFILE": home,
                "HOME": home,
                "LOCALAPPDATA": str(Path(home) / "AppData" / "Local"),
            }
            with mock.patch.dict(os.environ, env):
                os.environ.pop(common.DATA_ENV, None)
                path = common.resolve_data_dir()
                self.assertEqual(path.name, ".claude-attention")
                self.assertEqual(path.parent, Path(home).resolve())
                with self.assertRaises(ValueError):  # not under LOCALAPPDATA
                    path.relative_to(Path(env["LOCALAPPDATA"]).resolve())
                self.assertTrue(
                    common.is_under_appdata(Path(env["LOCALAPPDATA"]) / "x")
                )

    def test_env_and_cli_override(self) -> None:
        """The CLI value beats the env var; both resolve to absolute paths."""
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            with mock.patch.dict(os.environ, {common.DATA_ENV: a}):
                self.assertEqual(common.resolve_data_dir(), Path(a).resolve())
                self.assertEqual(common.resolve_data_dir(b), Path(b).resolve())


class IdTests(unittest.TestCase):
    """safe_id never lets a hostile id reach the filesystem."""

    def test_pass_and_hash(self) -> None:
        """Uuids and hex agent ids pass; traversal and non-strings are hashed."""
        uid = "1463ad1c-2eb6-4be5-815e-377ff790c04a"
        self.assertEqual(common.safe_id(uid), uid)
        self.assertEqual(common.safe_id("a0123456789abcdef"), "a0123456789abcdef")
        for bad in ("../../etc/passwd", "a/b", "..\\x", "", None, 5, "G" * 36):
            out = common.safe_id(bad)
            self.assertRegex(out, r"^h[0-9a-f]{32}$")

    def test_keys(self) -> None:
        """Main and agent keys differ; tombstone key appends the prompt id."""
        uid = "1463ad1c-2eb6-4be5-815e-377ff790c04a"
        self.assertEqual(common.entry_key(uid), uid)
        self.assertEqual(
            common.entry_key(uid, "a0123456789abcdef"), uid + ".a0123456789abcdef"
        )
        self.assertTrue(common.tombstone_key(uid, "../x").startswith(uid + ".h"))


class RedactionTests(unittest.TestCase):
    """Every mask in the contract, plus shape rules."""

    def test_masks(self) -> None:
        """Each secret form is masked out of the message."""
        cases = {
            "sk-abc123DEF456": "sk-abc123DEF456",
            "ghp_abcdefghijklmnop": "ghp_abcdefghijklmnop",
            "AKIAIOSFODNN7EXAMPLE": "AKIAIOSFODNN7EXAMPLE",
            "xoxb-1234-abcd": "xoxb-1234-abcd",
            "curl -H 'Authorization: Basic Zm9vOmJhcg==' x": "Zm9vOmJhcg",
            "echo Bearer abc.def.ghi": "abc.def.ghi",
            "login --password=hunter2 now": "hunter2",
            "login --password hunter2": "hunter2",
            "export api_key=topsecretvalue": "topsecretvalue",
            "curl -u alice:pw123 https://x": "pw123",
            "git clone https://bob:s3cr3t@host/r.git": "s3cr3t",
            "FOO_BAR=sekrit run": "sekrit",
            "echo " + "a" * 40: "a" * 40,
            "echo " + "0123456789abcdef" * 3: "0123456789abcdef" * 3,
            "echo " + "QUJD" * 12 + "==": "QUJD" * 12,
        }
        for text, secret in cases.items():
            self.assertNotIn(secret, common.redact(text), text)

    def test_shape(self) -> None:
        """First line only, controls and bidi stripped, whitespace collapsed, 200 cap, non-str ok."""
        self.assertEqual(common.redact("cat <<EOF\nsecret body\nEOF"), "cat <<EOF")
        self.assertEqual(common.redact("a\x00b\u202etxt  \t c"), "a b txt c")
        self.assertEqual(len(common.redact("x " * 150)), 200)
        self.assertEqual(len(common.redact("x " * 99 + "xx")), 200)
        self.assertEqual(len(common.redact("x " * 100 + "x")), 200)
        self.assertEqual(common.redact(None), "")
        self.assertEqual(common.redact(12), "")
        self.assertEqual(common.redact("\n\n  second\n"), "second")

    def test_huge_single_word_is_fast(self) -> None:
        """A 50 KB one-word command redacts in well under a second (no quadratic regex)."""
        import time

        start = time.perf_counter()
        for text in (
            "a" * 50_000,
            "x" * 50_000 + "=1",
            "password" * 6000,
            "k-" * 25_000,
        ):
            common.redact(text)
        common.describe_tool("Bash", {"command": "a" * 50_000})
        self.assertLess(time.perf_counter() - start, 1.0)

    def test_safe_id_rejects_trailing_newline(self) -> None:
        """fullmatch: an id with a trailing newline is hashed, not passed through."""
        uid = "1463ad1c-2eb6-4be5-815e-377ff790c04a"
        self.assertNotEqual(common.safe_id(uid + "\n"), uid + "\n")

    def test_enums_are_strings(self) -> None:
        """Kind and HookEvent compare equal to their wire strings."""
        self.assertEqual(common.Kind.PLAN, "plan")
        self.assertEqual(common.HookEvent.STOP, "Stop")

    def test_describe(self) -> None:
        """Tool summaries follow the contract and never contain tool_input bodies."""
        self.assertEqual(
            common.describe_tool("Bash", {"command": "ls\nrm -rf /"}), "Bash: ls"
        )
        self.assertEqual(
            common.describe_tool("Edit", {"file_path": "C:\\a\\b\\main.py"}),
            "Edit: main.py",
        )
        self.assertEqual(
            common.describe_tool(
                "Write", {"file_path": "/x/y/z.txt", "content": "SECRET"}
            ),
            "Write: z.txt",
        )
        q = {"questions": [{"question": "Which db?\nmore"}]}
        self.assertEqual(common.describe_tool("AskUserQuestion", q), "Which db?")
        self.assertEqual(
            common.describe_tool("ExitPlanMode", {"plan": "\n## Plan A\nstep"}),
            "Plan A",
        )
        self.assertEqual(
            common.describe_tool("mcp__x__do", {"a": "SECRET"}), "mcp__x__do"
        )
        self.assertEqual(common.describe_tool("Bash", "not a dict"), "Bash:")
        self.assertEqual(common.describe_tool(None, None), "Tool")

    def test_kind(self) -> None:
        """Kind comes from the tool name only."""
        self.assertEqual(common.kind_for_tool("AskUserQuestion"), "question")
        self.assertEqual(common.kind_for_tool("ExitPlanMode"), "plan")
        self.assertEqual(common.kind_for_tool("Bash"), "permission")


class FileTests(unittest.TestCase):
    """Atomic writes, tolerant reads, tombstones, process identity."""

    def setUp(self) -> None:
        """Create a temp data dir."""
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        """Remove it."""
        self.tmp.cleanup()

    def test_atomic_write_retries_permission_error(self) -> None:
        """Two PermissionErrors are retried; a third propagates and leaves no temp file."""
        target = self.dir / "e" / "x.json"
        real = os.replace
        calls = {"n": 0}

        def flaky(src: object, dst: object) -> None:
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError
            real(src, dst)

        with mock.patch("os.replace", flaky), mock.patch("time.sleep"):
            common.atomic_write(target, "{}")
        self.assertEqual(target.read_text(), "{}")
        with mock.patch("os.replace", side_effect=PermissionError), mock.patch(
            "time.sleep"
        ):
            with self.assertRaises(PermissionError):
                common.atomic_write(target, "{}")
        self.assertEqual([p.name for p in target.parent.iterdir()], ["x.json"])

    def test_read_entry_tolerates_junk(self) -> None:
        """Corrupt, partial, wrong-version and non-dict files read as None."""
        folder = common.entries_dir(self.dir)
        folder.mkdir()
        (folder / "a.json").write_text("{not json", "utf-8")
        (folder / "b.json").write_text('{"v": 2}', "utf-8")
        (folder / "c.json").write_text("[1]", "utf-8")
        (folder / "d.json").write_text('{"v": 1, "kind": "plan", "future": 1}', "utf-8")
        self.assertEqual([e["kind"] for e in common.list_entries(self.dir)], ["plan"])

    def test_tombstone_expires_at_30s(self) -> None:
        """A tombstone is live under 30 s and gone at 30 s; expired ones are pruned."""
        common.write_tombstone(self.dir, "k.p", 1000.0)
        self.assertTrue(common.tombstone_live(self.dir, "k.p", 1029.9))
        self.assertFalse(common.tombstone_live(self.dir, "k.p", 1030.0))
        common.write_tombstone(self.dir, "k.q", 1100.0)
        self.assertFalse((common.resolved_dir(self.dir) / "k.p").exists())

    def test_error_log_capped_and_no_message(self) -> None:
        """The log records type and line only and is reset past 64 KB."""
        try:
            raise ValueError("SECRET-in-message")
        except ValueError as exc:
            common.log_error(self.dir, "Stop", exc)
        text = (self.dir / "hook-errors.log").read_text()
        self.assertIn("ValueError", text)
        self.assertNotIn("SECRET", text)
        (self.dir / "hook-errors.log").write_text("x" * (common.ERROR_LOG_MAX + 1))
        common.log_error(self.dir, "Stop", ValueError())
        self.assertLess((self.dir / "hook-errors.log").stat().st_size, 1000)

    def test_pid_alive_creation_mismatch(self) -> None:
        """A reused PID (different creation time or image) is not alive."""
        probe = lambda pid: (111, "claude.exe")  # noqa: E731
        self.assertTrue(common.pid_alive(5, 111, "claude.exe", probe))
        self.assertFalse(common.pid_alive(5, 222, "claude.exe", probe))
        self.assertFalse(common.pid_alive(5, 111, "node.exe", probe))
        self.assertFalse(common.pid_alive(5, 111, None, lambda p: None))
        self.assertFalse(common.pid_alive(None, 1, None, probe))
        self.assertFalse(common.pid_alive(True, 1, None, probe))

    @unittest.skipUnless(sys.platform == "win32", "ctypes toolhelp is Windows only")
    def test_process_info_of_self(self) -> None:
        """The live probe sees this process with its own image name."""
        info = common.process_info(os.getpid())
        self.assertIsNotNone(info)
        self.assertIn("python", info[1])

    def test_git_branch(self) -> None:
        """Branch is read from .git/HEAD, including via a worktree .git file."""
        repo = self.dir / "r"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/loop/x\n")
        self.assertEqual(common.git_branch(str(repo)), "loop/x")
        wt = self.dir / "wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {repo / '.git'}\n")
        self.assertEqual(common.git_branch(str(wt)), "loop/x")
        self.assertIsNone(common.git_branch(None))


if __name__ == "__main__":
    unittest.main()
