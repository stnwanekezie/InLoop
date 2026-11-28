"""Create (or remove) the InLoop shortcut on the Desktop and in the Startup folder.

Why: InLoop is started by hand (``board_tk.pyw``). A shortcut in Startup launches it at login and
one on the Desktop opens it on demand. Both run the *system* ``pythonw.exe`` (no console window),
never a venv one, so they survive a venv rebuild. An existing shortcut is left alone unless
``--force`` is given, so a hand-made one is never overwritten by surprise.

    python make_shortcuts.py [--python PATH] [--dry-run | --remove] [--force] [--allow-venv]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import install

HERE = Path(__file__).resolve().parent
LAUNCHER = HERE / "board_tk.pyw"
SHORTCUT_NAME = "InLoop.lnk"
DESCRIPTION = "InLoop: sessions waiting on you"
# .NET special-folder names, resolved by Windows so OneDrive-redirected folders are honoured.
FOLDERS: tuple[tuple[str, str], ...] = (("Startup", "Startup"), ("Desktop", "Desktop"))
POWERSHELL_TIMEOUT_S = 30
# Values travel in environment variables, never spliced into the script, so a path with a quote
# or a space cannot change what PowerShell runs.
RESOLVE_SCRIPT = (
    "[Console]::OutputEncoding = [Text.Encoding]::UTF8;"
    "[Environment]::GetFolderPath($env:LNK_FOLDER)"
)
WRITE_SCRIPT = (
    "$ErrorActionPreference = 'Stop';"
    "$l = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK_PATH);"
    "$l.TargetPath = $env:LNK_TARGET;"
    "$l.Arguments = $env:LNK_ARGS;"
    "$l.WorkingDirectory = $env:LNK_WORKDIR;"
    "$l.Description = $env:LNK_DESC;"
    "$l.Save()"
)


class ShortcutError(Exception):
    """A refusal or failure the owner must read; nothing is left half-done."""


@dataclass(frozen=True)
class Spec:
    """What a shortcut runs: the interpreter, its argument string and the start-in folder."""

    target: Path
    arguments: str
    workdir: Path


def pythonw_for(python: Path) -> Path:
    """Return the windowless ``pythonw.exe`` that sits beside ``python``."""
    return (
        python
        if python.name.lower() == "pythonw.exe"
        else python.with_name("pythonw.exe")
    )


def build_spec(python_arg: str | None, allow_venv: bool) -> Spec:
    """Pick the system pythonw and reuse install.py's interpreter refusals (venv, WindowsApps)."""
    base = Path(python_arg or getattr(sys, "_base_executable", sys.executable))
    target = pythonw_for(base)
    if not target.is_file():
        raise ShortcutError(
            f"{target} does not exist; pass --python with a system Python"
        )
    try:
        install.check_interpreter(target, allow_venv)
    except install.InstallError as exc:
        raise ShortcutError(str(exc)) from exc
    return Spec(target, f'"{LAUNCHER}"', HERE)


def _powershell(script: str, env: dict[str, str]) -> str:
    """Run ``script`` in Windows PowerShell with ``env`` added; return stdout, raise on failure."""
    exe = shutil.which("powershell.exe")
    if exe is None:
        raise ShortcutError(
            "powershell.exe not found; this script only supports Windows"
        )
    result = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, **env},
        capture_output=True,
        encoding="utf-8",  # paired with the UTF-8 console encoding set in the scripts
        timeout=POWERSHELL_TIMEOUT_S,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        # No stderr in the message: it can carry paths and is not ours to echo.
        raise ShortcutError(f"PowerShell exited {result.returncode}")
    return result.stdout.strip()


def resolve_folder(name: str) -> Path:
    """Return the real path of a Windows special folder such as ``Startup`` or ``Desktop``."""
    out = _powershell(RESOLVE_SCRIPT, {"LNK_FOLDER": name})
    if not out:
        raise ShortcutError(f"Windows has no {name} folder for this account")
    return Path(out)


def write_shortcut(path: Path, spec: Spec) -> None:
    """Create ``path`` as a ``.lnk`` that runs ``spec``."""
    _powershell(
        WRITE_SCRIPT,
        {
            "LNK_PATH": str(path),
            "LNK_TARGET": str(spec.target),
            "LNK_ARGS": spec.arguments,
            "LNK_WORKDIR": str(spec.workdir),
            "LNK_DESC": DESCRIPTION,
        },
    )


def create(
    spec: Spec, folders: dict[str, Path], force: bool, dry_run: bool
) -> list[str]:
    """Create the shortcut in each folder; report what was made, kept or would be made."""
    report: list[str] = []
    for label, folder in folders.items():
        path = folder / SHORTCUT_NAME
        if path.exists() and not force:
            report.append(f"kept existing {label}: {path} (use --force to replace)")
            continue
        verb = "would write" if dry_run else "wrote"
        if not dry_run:
            write_shortcut(path, spec)
        report.append(f"{verb} {label}: {path}")
    return report


def remove(folders: dict[str, Path], dry_run: bool) -> list[str]:
    """Delete our shortcut from each folder; a missing one is not an error."""
    report: list[str] = []
    for label, folder in folders.items():
        path = folder / SHORTCUT_NAME
        if not path.exists():
            report.append(f"none in {label}")
            continue
        if not dry_run:
            path.unlink()
        report.append(f"{'would remove' if dry_run else 'removed'} {label}: {path}")
    return report


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--python", help="interpreter to launch with (default: base Python)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan, change nothing"
    )
    parser.add_argument(
        "--force", action="store_true", help="replace an existing shortcut"
    )
    parser.add_argument(
        "--allow-venv",
        action="store_true",
        help="accept a venv or worktree interpreter (the shortcut breaks if it is rebuilt)",
    )
    parser.add_argument(
        "--remove", action="store_true", help="delete our shortcuts instead"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the requested action; a refusal prints a message and exits 1."""
    args = build_parser().parse_args(argv)
    try:
        folders = {label: resolve_folder(name) for label, name in FOLDERS}
        if args.remove:
            lines = remove(folders, args.dry_run)
        else:
            spec = build_spec(args.python, args.allow_venv)
            lines = create(spec, folders, args.force, args.dry_run)
    except ShortcutError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
