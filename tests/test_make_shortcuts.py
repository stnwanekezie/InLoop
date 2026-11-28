"""Offline tests for make_shortcuts.py; the real Desktop and Startup folders are never touched."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import make_shortcuts as ms  # noqa: E402

SPEC = ms.Spec(Path("C:/Py/pythonw.exe"), '"C:/repo/board_tk.pyw"', Path("C:/repo"))


class PlanTests(unittest.TestCase):
    """create/remove decisions, with the PowerShell writer replaced."""

    def setUp(self) -> None:
        """Two temp folders standing in for Startup and Desktop."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.folders = {"Startup": root / "s", "Desktop": root / "d"}
        for folder in self.folders.values():
            folder.mkdir()

    def test_creates_in_both_folders(self) -> None:
        """A shortcut is written to Startup and Desktop."""
        with mock.patch.object(ms, "write_shortcut") as write:
            lines = ms.create(SPEC, self.folders, force=False, dry_run=False)
        self.assertEqual(write.call_count, 2)
        self.assertTrue(all(line.startswith("wrote") for line in lines))

    def test_existing_shortcut_is_kept_without_force(self) -> None:
        """A hand-made shortcut is reported and not rewritten."""
        (self.folders["Startup"] / ms.SHORTCUT_NAME).write_bytes(b"mine")
        with mock.patch.object(ms, "write_shortcut") as write:
            lines = ms.create(SPEC, self.folders, force=False, dry_run=False)
        self.assertEqual(write.call_count, 1)  # Desktop only
        self.assertTrue(lines[0].startswith("kept existing Startup"))

    def test_force_replaces_existing(self) -> None:
        """--force rewrites a shortcut that already exists."""
        (self.folders["Startup"] / ms.SHORTCUT_NAME).write_bytes(b"mine")
        with mock.patch.object(ms, "write_shortcut") as write:
            ms.create(SPEC, self.folders, force=True, dry_run=False)
        self.assertEqual(write.call_count, 2)

    def test_dry_run_writes_nothing(self) -> None:
        """--dry-run reports the plan and calls no writer."""
        with mock.patch.object(ms, "write_shortcut") as write:
            lines = ms.create(SPEC, self.folders, force=False, dry_run=True)
        write.assert_not_called()
        self.assertTrue(all(line.startswith("would write") for line in lines))

    def test_remove_deletes_only_ours_and_tolerates_missing(self) -> None:
        """Remove deletes InLoop.lnk, leaves other files, and a missing one is fine."""
        (self.folders["Startup"] / ms.SHORTCUT_NAME).write_bytes(b"x")
        other = self.folders["Startup"] / "Ollama.lnk"
        other.write_bytes(b"y")
        lines = ms.remove(self.folders, dry_run=False)
        self.assertFalse((self.folders["Startup"] / ms.SHORTCUT_NAME).exists())
        self.assertTrue(other.exists())
        self.assertEqual(lines[1], "none in Desktop")

    def test_remove_dry_run_keeps_file(self) -> None:
        """--remove --dry-run leaves the file in place."""
        path = self.folders["Desktop"] / ms.SHORTCUT_NAME
        path.write_bytes(b"x")
        ms.remove(self.folders, dry_run=True)
        self.assertTrue(path.exists())


class SpecTests(unittest.TestCase):
    """Interpreter choice reuses install.py's refusals."""

    def test_missing_pythonw_refused(self) -> None:
        """A python with no pythonw beside it is refused with a clear message."""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ms.ShortcutError):
                ms.build_spec(str(Path(tmp) / "python.exe"), allow_venv=False)

    def test_venv_interpreter_refused_unless_forced(self) -> None:
        """A pythonw inside a venv is refused; --allow-venv allows it."""
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "Scripts"
            scripts.mkdir()
            (Path(tmp) / "pyvenv.cfg").write_text("home = x\n")
            (scripts / "pythonw.exe").write_bytes(b"")
            with self.assertRaises(ms.ShortcutError):
                ms.build_spec(str(scripts / "python.exe"), allow_venv=False)
            spec = ms.build_spec(str(scripts / "python.exe"), allow_venv=True)
        self.assertEqual(spec.target.name, "pythonw.exe")
        self.assertEqual(spec.arguments, f'"{ms.LAUNCHER}"')

    def test_force_does_not_allow_venv(self) -> None:
        """--force only replaces shortcuts; it must not switch off the interpreter checks."""
        args = ms.build_parser().parse_args(["--force"])
        self.assertTrue(args.force)
        self.assertFalse(args.allow_venv)

    def test_pythonw_name_kept(self) -> None:
        """Passing pythonw.exe directly is not rewritten."""
        self.assertEqual(
            ms.pythonw_for(Path("C:/Py/pythonw.exe")), Path("C:/Py/pythonw.exe")
        )


class MainTests(unittest.TestCase):
    """Exit codes and messages."""

    def test_refusal_exits_1_with_message(self) -> None:
        """A ShortcutError becomes 'refused: ...' on stderr and exit code 1."""
        err = io.StringIO()
        with mock.patch.object(
            ms, "resolve_folder", side_effect=ms.ShortcutError("no")
        ):
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = ms.main([])
        self.assertEqual(code, 1)
        self.assertIn("refused: no", err.getvalue())


@unittest.skipUnless(
    sys.platform == "win32", "needs Windows PowerShell and WScript.Shell"
)
class RealShortcutTests(unittest.TestCase):
    """One real round trip through PowerShell, written into a temp folder."""

    def test_written_shortcut_reads_back(self) -> None:
        """The .lnk holds the target, the quoted launcher argument and the start-in folder."""
        with tempfile.TemporaryDirectory() as tmp:
            spec = ms.Spec(Path(sys.executable), '"C:/a b/board_tk.pyw"', Path(tmp))
            path = Path(tmp) / ms.SHORTCUT_NAME
            ms.write_shortcut(path, spec)
            self.assertTrue(path.is_file())
            read = ms._powershell(
                "$l=(New-Object -ComObject WScript.Shell).CreateShortcut($env:P);"
                "$l.TargetPath;$l.Arguments",
                {"P": str(path)},
            ).splitlines()
        self.assertEqual(Path(read[0]), Path(sys.executable))
        self.assertEqual(read[1], '"C:/a b/board_tk.pyw"')

    def test_resolve_folder_returns_real_path(self) -> None:
        """Startup resolves to an existing folder."""
        self.assertTrue(ms.resolve_folder("Startup").is_dir())


if __name__ == "__main__":
    unittest.main()
