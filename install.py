"""Install, inspect or remove the attention-board hooks in a Claude Code ``settings.json``.

Why: the hooks are user-level, so the owner installs them once. This merges nine events without
touching any other key or hook, keeps a never-overwritten backup, and points settings at a copy of
the hook under ``<data_dir>/bin/`` so git pulls cannot swap code under live sessions.

    python install.py [--settings PATH] [--python PATH] [--data-dir DIR]
                      [--dry-run | --uninstall | --status] [--force]
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import attention_common as common

HERE = Path(__file__).resolve().parent
BUNDLE_FILES = ("hook.py", "attention_common.py")
BIN_PREFIX = "attention-board-"  # marks our own hook commands (".../bin/attention-board-<hash>/")
HOOK_TIMEOUT_S = 5
# (event, matcher or None). No PostToolUse: the server reads the transcript instead.
EVENTS: tuple[tuple[str, str | None], ...] = (
    ("PermissionRequest", None),
    ("Notification", None),
    ("PreToolUse", "AskUserQuestion|ExitPlanMode|mcp__Claude_Browser__preview_start"),
    ("Elicitation", None),
    ("ElicitationResult", None),
    ("UserPromptSubmit", None),
    ("Stop", None),
    ("SubagentStop", None),
    ("SessionEnd", None),
)
SELF_TEST_PAYLOAD = {
    "hook_event_name": "PermissionRequest",
    "session_id": "00000000-0000-0000-0000-000000000001",
    "tool_name": "Bash",
    "tool_input": {"command": "echo self-test"},
    "cwd": "C:/self-test",
    "prompt_id": "00000000-0000-0000-0000-000000000002",
}


class InstallError(Exception):
    """A refusal the owner must read; the settings file is left untouched."""


def default_settings_path() -> Path:
    """Return ``$CLAUDE_CONFIG_DIR/settings.json`` or ``~/.claude/settings.json``."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "settings.json"


def bundle_version() -> str:
    """Return a short content hash of the bundled files (a new hash means a new bin folder)."""
    digest = hashlib.sha256()
    for name in BUNDLE_FILES:
        digest.update((HERE / name).read_bytes())
    return digest.hexdigest()[:10]


def check_interpreter(python: Path, force: bool) -> None:
    """Refuse a WindowsApps stub always, and a venv or worktree interpreter unless forced."""
    low = python.as_posix().lower()
    if "/windowsapps/" in low:
        raise InstallError(
            "interpreter is under WindowsApps (an app-execution alias); pass --python"
        )
    if force:
        return
    if (python.parent / "pyvenv.cfg").exists() or (
        python.parent.parent / "pyvenv.cfg"
    ).exists():
        raise InstallError(
            "interpreter is inside a virtual environment; pass a system --python"
        )
    if "/.claude/worktrees/" in low:
        raise InstallError("interpreter is inside a .claude/worktrees folder")


def hook_command(python: Path, bin_dir: Path, data_dir: Path) -> str:
    """Return the command line; the resolved data dir is baked in so hook and server agree."""
    return (
        f'"{python.as_posix()}" -E -s "{(bin_dir / "hook.py").as_posix()}"'
        f' --data-dir "{data_dir.as_posix()}"'
    )


def is_ours(hook: object) -> bool:
    """Return True for a hook entry whose command points into one of our bin folders."""
    command = hook.get("command") if isinstance(hook, dict) else None
    return isinstance(command, str) and "/bin/" + BIN_PREFIX in command.replace(
        "\\", "/"
    )


def merge_hooks(settings: dict[str, object], command: str) -> None:
    """Add or replace (in place) our hook for each event; every other hook is left alone."""
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise InstallError('settings "hooks" is not an object')
    for event, matcher in EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise InstallError(f"settings hooks.{event} is not a list")
        ours = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}
        replaced = False
        emptied: list[object] = []
        for group in groups:
            inner = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(inner, list):
                continue
            if (group.get("matcher") or None) == matcher:
                for index, hook in enumerate(inner):
                    if is_ours(hook):
                        inner[index] = ours
                        replaced = True
                continue
            # Why: a group left from an older install keeps its old matcher, so the event
            # would never fire for a newly watched tool. Move our hook, leave others' alone.
            kept = [h for h in inner if not is_ours(h)]
            if len(kept) != len(inner):
                group["hooks"] = kept
                if not kept:
                    emptied.append(group)  # only groups WE emptied are pruned
        if emptied:
            groups[:] = [g for g in groups if not any(g is e for e in emptied)]
        if not replaced:
            group = {"matcher": matcher} if matcher else {}
            groups.append({**group, "hooks": [ours]})


def remove_hooks(settings: dict[str, object]) -> None:
    """Remove only our hook entries and prune groups and event lists they leave empty."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in [e for e, _ in EVENTS]:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        emptied: list[object] = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                before = len(group["hooks"])
                group["hooks"] = [h for h in group["hooks"] if not is_ours(h)]
                if before and not group["hooks"]:
                    emptied.append(group)  # only groups WE emptied are pruned
        hooks[event] = [g for g in groups if not any(g is e for e in emptied)]
        if not hooks[event]:
            del hooks[event]
    if not hooks:
        del settings["hooks"]


def matchers_current(settings: dict[str, object]) -> bool:
    """Return True when every event of ours sits in a group whose matcher is the wanted one."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event, matcher in EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            return False
        if not any(
            isinstance(g, dict)
            and isinstance(g.get("hooks"), list)
            and (g.get("matcher") or None) == matcher
            and any(is_ours(h) for h in g["hooks"])
            for g in groups
        ):
            return False
    return True


def installed_events(settings: dict[str, object]) -> list[str]:
    """Return the events that currently carry one of our hooks."""
    hooks = settings.get("hooks")
    found: list[str] = []
    for event, _ in EVENTS:
        groups = hooks.get(event) if isinstance(hooks, dict) else None
        if isinstance(groups, list) and any(
            is_ours(h)
            for g in groups
            if isinstance(g, dict) and isinstance(g.get("hooks"), list)
            for h in g["hooks"]
        ):
            found.append(event)
    return found


def load_settings(path: Path) -> tuple[dict[str, object], str | None]:
    """Return (settings, raw text); a missing file is ``{}``; invalid JSON raises InstallError."""
    if not path.exists():
        return {}, None
    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw or "{}")
    except ValueError as exc:
        raise InstallError(
            f"{path} is not valid JSON; fix it first ({type(exc).__name__})"
        ) from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} is not a JSON object")
    return data, raw


def dump(settings: dict[str, object]) -> str:
    """Serialise settings the way Claude Code writes them (2-space indent, trailing newline)."""
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def backup(path: Path) -> Path:
    """Copy ``path`` to a timestamped backup that never overwrites an earlier one."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.attention-board.bak.{stamp}")
    counter = 1
    while target.exists():
        target = path.with_name(f"{path.name}.attention-board.bak.{stamp}-{counter}")
        counter += 1
    shutil.copy2(path, target)
    return target


def copy_bundle(bin_dir: Path) -> None:
    """Copy the hook and its shared module into the versioned bin folder."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in BUNDLE_FILES:
        shutil.copy2(HERE / name, bin_dir / name)


def self_test(python: Path, bin_dir: Path) -> None:
    """Run the copied hook on a fixture against a temp data dir; it must write one entry silently."""
    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run(
            [str(python), "-E", "-s", str(bin_dir / "hook.py"), "--data-dir", tmp],
            input=json.dumps(SELF_TEST_PAYLOAD).encode(),
            capture_output=True,
            timeout=30,
            check=False,
            # pythonw has no console: without this the test child flashes a window.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        wrote = len(common.list_entries(Path(tmp))) == 1
    if result.returncode != 0 or result.stdout or result.stderr or not wrote:
        raise InstallError("self-test of the copied hook failed; settings not changed")


def atomic_write_text(path: Path, text: str) -> None:
    """Write settings through a temp file so a crash cannot leave a half-written file."""
    common.atomic_write(path, text)


def run(args: argparse.Namespace) -> int:
    """Execute the requested action and return the exit code."""
    settings_path = Path(args.settings) if args.settings else default_settings_path()
    data_dir = common.resolve_data_dir(args.data_dir)
    settings, raw = load_settings(settings_path)

    if args.status:
        events = installed_events(settings)
        print(f"settings: {settings_path}")
        print(f"installed events: {', '.join(events) if events else 'none'}")
        return 0

    if args.uninstall:
        remove_hooks(settings)
        new = dump(settings)
        if args.dry_run or raw == new or (raw is None and not settings):
            print(new if args.dry_run else "nothing to remove")
            return 0
        print(f"backup: {backup(settings_path)}")
        atomic_write_text(settings_path, new)
        print("uninstalled")
        return 0

    if common.is_under_appdata(data_dir) and not args.force:
        raise InstallError(
            f"{data_dir} is under AppData; the packaged desktop app redirects hook writes there. "
            "Use a folder under your home directory."
        )
    python = Path(args.python or getattr(sys, "_base_executable", sys.executable))
    check_interpreter(python, args.force)
    bin_dir = data_dir / "bin" / f"{BIN_PREFIX}{bundle_version()}"
    command = hook_command(python, bin_dir, data_dir)
    merge_hooks(settings, command)
    new = dump(settings)
    if args.dry_run:
        print(f"would copy hook to {bin_dir}\nwould run: {command}\n{new}")
        return 0
    copy_bundle(bin_dir)
    self_test(python, bin_dir)
    if raw == new:
        print("already installed")
        return 0
    if raw is not None:
        print(f"backup: {backup(settings_path)}")
        if raw != dump(json.loads(raw or "{}")):
            print(
                "note: settings.json was not in canonical formatting and has been "
                "re-serialised (content preserved); the backup keeps the original bytes"
            )
    atomic_write_text(settings_path, new)
    print(f"installed {len(EVENTS)} events into {settings_path}\ndata dir: {data_dir}")
    return 0


def refresh_if_stale(data_dir: Path, settings_path: Path | None = None) -> bool:
    """Reinstall the hooks when ours are installed but older than the bundled files; True if run.

    Why: the hooks run a frozen copy under ``<data_dir>/bin/``, so a pull never reaches them
    until ``install.py`` runs again. The window calls this at start-up so a restart is enough.
    A missing or uninstalled setup is left alone (the owner opted out), and any failure
    (refusal, bad JSON, self-test) returns False: the window must open regardless.
    """
    path = settings_path or default_settings_path()
    try:
        settings, raw = load_settings(path)
        if not installed_events(settings):
            return False
        if (
            f"{BIN_PREFIX}{bundle_version()}" in (raw or "")
            and len(installed_events(settings)) == len(EVENTS)
            and matchers_current(settings)
        ):
            return False
        base = Path(getattr(sys, "_base_executable", sys.executable))
        if (
            base.name.lower() == "pythonw.exe"
        ):  # the hook command must be python.exe, not pythonw
            base = base.with_name("python.exe")
        args = argparse.Namespace(
            settings=str(path),
            python=str(base),
            data_dir=str(data_dir),
            dry_run=False,
            uninstall=False,
            status=False,
            force=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            return run(args) == 0
    except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
        common.log_error(data_dir, "auto-install", exc)
        return False


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--settings", help="settings.json to edit (default: user settings)"
    )
    parser.add_argument(
        "--python", help="interpreter for the hook (default: base Python)"
    )
    parser.add_argument("--data-dir", help="data folder (default: ~/.claude-attention)")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the result, write nothing"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--uninstall", action="store_true", help="remove only our hooks")
    mode.add_argument(
        "--status", action="store_true", help="show which events are installed"
    )
    parser.add_argument(
        "--force", action="store_true", help="skip the venv and AppData refusals"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, run, and turn a refusal into a message and exit code 1."""
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except InstallError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
