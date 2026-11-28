"""Offline tests for install.py; the real home and settings are never touched."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import attention_common as common  # noqa: E402
import install  # noqa: E402

OTHER_HOOK = {"type": "command", "command": "echo \u00e9 other", "timeout": 9}
REALISTIC: dict[str, object] = {
    "permissions": {"allow": ["Bash(ls:*)"], "deny": []},
    "model": "opus",
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [OTHER_HOOK]}],
        "Stop": [{"hooks": [{"type": "command", "command": "notify.sh"}]}],
        "SessionStart": [{"hooks": [OTHER_HOOK]}],
    },
}


class InstallTests(unittest.TestCase):
    """Install, idempotency, upgrade, uninstall, refusals."""

    def setUp(self) -> None:
        """Temp home, settings, data dir; HOME patched so the real settings are unreachable."""
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.settings = self.root / "settings.json"
        self.data = self.root / "data"
        patcher = mock.patch.dict(
            os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("CLAUDE_CONFIG_DIR", common.DATA_ENV):
            os.environ.pop(var, None)

    def tearDown(self) -> None:
        """Remove temp files."""
        self.tmp.cleanup()

    def write_settings(self, data: object = REALISTIC) -> str:
        """Write a settings file in Claude Code's formatting and return its text."""
        text = install.dump(data)  # type: ignore[arg-type]
        self.settings.write_text(text, encoding="utf-8")
        return text

    def run_install(self, *extra: str) -> tuple[int, str, str]:
        """Run main with test-safe defaults; return (code, stdout, stderr)."""
        argv = [
            "--settings",
            str(self.settings),
            "--data-dir",
            str(self.data),
            "--python",
            sys.executable,
            "--force",
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = install.main(argv)
        return code, out.getvalue(), err.getvalue()

    def settings_json(self) -> dict[str, object]:
        """Parse the settings file."""
        return json.loads(self.settings.read_text("utf-8"))

    def test_install_merges_nine_events_and_preserves_others(self) -> None:
        """Nine events, timeout 5, matcher on PreToolUse, other hooks untouched, data dir baked in."""
        self.write_settings()
        code, _, err = self.run_install()
        self.assertEqual((code, err), (0, ""))
        data = self.settings_json()
        hooks = data["hooks"]
        for event, _m in install.EVENTS:
            ours = [h for g in hooks[event] for h in g["hooks"] if install.is_ours(h)]
            self.assertEqual(len(ours), 1, event)
            self.assertEqual(ours[0]["timeout"], 5)
            self.assertIn(
                f'--data-dir "{self.data.resolve().as_posix()}"', ours[0]["command"]
            )
            self.assertIn('-E -s "', ours[0]["command"])
        self.assertNotIn("PostToolUse", hooks)
        pre = [
            g
            for g in hooks["PreToolUse"]
            if g.get("matcher")
            == "AskUserQuestion|ExitPlanMode|mcp__Claude_Browser__preview_start"
        ]
        self.assertEqual(len(pre), 1)
        self.assertEqual(hooks["PreToolUse"][0], REALISTIC["hooks"]["PreToolUse"][0])  # type: ignore[index]
        self.assertEqual(hooks["SessionStart"], REALISTIC["hooks"]["SessionStart"])  # type: ignore[index]
        self.assertEqual(data["permissions"], REALISTIC["permissions"])
        self.assertTrue(
            list(self.settings.parent.glob("settings.json.attention-board.bak.*"))
        )
        bin_dirs = list((self.data / "bin").iterdir())
        self.assertEqual(len(bin_dirs), 1)
        self.assertTrue(
            (bin_dirs[0] / "hook.py").exists()
            and (bin_dirs[0] / "attention_common.py").exists()
        )

    def refresh(self) -> bool:
        """Call refresh_if_stale on the temp settings with the interpreter check relaxed."""
        with (
            mock.patch.object(install, "check_interpreter"),
            mock.patch.object(common, "is_under_appdata", return_value=False),
        ):
            return install.refresh_if_stale(self.data, self.settings)

    def test_refresh_reinstalls_stale_hooks(self) -> None:
        """Hooks from an older bundle are replaced when the window starts."""
        self.write_settings()
        with mock.patch.object(install, "bundle_version", return_value="oldversion1"):
            self.run_install()
        self.assertTrue(self.refresh())
        self.assertIn(install.bundle_version(), self.settings.read_text("utf-8"))
        self.assertNotIn("oldversion1", self.settings.read_text("utf-8"))

    def test_refresh_is_noop_when_current(self) -> None:
        """Up-to-date hooks are not rewritten and no backup is made."""
        self.write_settings()
        self.run_install()
        baks = len(list(self.root.glob("settings.json.attention-board.bak.*")))
        self.assertFalse(self.refresh())
        self.assertEqual(
            len(list(self.root.glob("settings.json.attention-board.bak.*"))), baks
        )

    def test_refresh_leaves_uninstalled_setup_alone(self) -> None:
        """No hooks of ours means the owner opted out: nothing is installed."""
        text = self.write_settings()
        self.assertFalse(self.refresh())
        self.assertEqual(self.settings.read_text("utf-8"), text)

    def test_refresh_swallows_failures(self) -> None:
        """A refusal or bad settings returns False and logs; it never raises."""
        self.settings.write_text("{not json", encoding="utf-8")
        self.assertFalse(self.refresh())
        self.write_settings()
        with mock.patch.object(install, "bundle_version", return_value="oldversion1"):
            self.run_install()
        with mock.patch.object(
            install, "check_interpreter", side_effect=install.InstallError("x")
        ):
            self.assertFalse(install.refresh_if_stale(self.data, self.settings))

    def test_idempotent_twice(self) -> None:
        """A second run changes nothing and makes no second backup."""
        self.write_settings()
        self.run_install()
        first = self.settings.read_text("utf-8")
        baks = len(list(self.root.glob("settings.json.attention-board.bak.*")))
        code, out, _ = self.run_install()
        self.assertEqual(code, 0)
        self.assertIn("already installed", out)
        self.assertEqual(self.settings.read_text("utf-8"), first)
        self.assertEqual(
            len(list(self.root.glob("settings.json.attention-board.bak.*"))), baks
        )

    def test_reinstall_after_upgrade_replaces_in_place(self) -> None:
        """A new bundle version swaps the command without duplicating entries."""
        self.write_settings()
        self.run_install()
        with mock.patch.object(install, "bundle_version", return_value="newversion1"):
            self.run_install()
        hooks = self.settings_json()["hooks"]
        for event, _m in install.EVENTS:
            ours = [h for g in hooks[event] for h in g["hooks"] if install.is_ours(h)]
            self.assertEqual(len(ours), 1, event)
            self.assertIn("attention-board-newversion1", ours[0]["command"])

    def stale_matcher_settings(self) -> None:
        """Install, then rewrite our PreToolUse group back to the older, narrower matcher."""
        self.write_settings()
        self.run_install()
        data = self.settings_json()
        for group in data["hooks"]["PreToolUse"]:  # type: ignore[index]
            if any(install.is_ours(h) for h in group["hooks"]):
                group["matcher"] = "AskUserQuestion|ExitPlanMode"
        self.settings.write_text(install.dump(data), encoding="utf-8")

    def test_reinstall_updates_a_stale_matcher(self) -> None:
        """An older install's matcher is corrected, with no duplicate hook and others untouched."""
        self.stale_matcher_settings()
        self.assertFalse(install.matchers_current(self.settings_json()))
        code, _, _ = self.run_install()
        self.assertEqual(code, 0)
        data = self.settings_json()
        self.assertTrue(install.matchers_current(data))
        groups = data["hooks"]["PreToolUse"]  # type: ignore[index]
        ours = [h for g in groups for h in g["hooks"] if install.is_ours(h)]
        self.assertEqual(len(ours), 1)
        self.assertEqual(groups[0], REALISTIC["hooks"]["PreToolUse"][0])  # type: ignore[index]
        self.assertEqual(len(groups), 2)

    def test_stale_matcher_in_shared_group_moves_only_our_hook(self) -> None:
        """A group that also holds someone else's hook keeps it; ours moves to a correct group."""
        self.write_settings()
        self.run_install()
        data = self.settings_json()
        pre = data["hooks"]["PreToolUse"]  # type: ignore[index]
        ours_group = next(g for g in pre if any(install.is_ours(h) for h in g["hooks"]))
        ours_group["matcher"] = "AskUserQuestion"
        ours_group["hooks"].append(OTHER_HOOK)
        self.settings.write_text(install.dump(data), encoding="utf-8")
        self.run_install()
        pre = self.settings_json()["hooks"]["PreToolUse"]  # type: ignore[index]
        shared = [
            g
            for g in pre
            if OTHER_HOOK in g["hooks"] and g["matcher"] == "AskUserQuestion"
        ]
        self.assertEqual(len(shared), 1)
        self.assertFalse(any(install.is_ours(h) for h in shared[0]["hooks"]))
        self.assertTrue(install.matchers_current(self.settings_json()))

    def test_refresh_fixes_a_stale_matcher(self) -> None:
        """The window's start-up refresh repairs a matcher even when the bundle is current."""
        self.stale_matcher_settings()
        self.assertTrue(self.refresh())
        self.assertTrue(install.matchers_current(self.settings_json()))
        self.assertFalse(self.refresh())

    def test_uninstall_round_trip_is_byte_identical(self) -> None:
        """Install then uninstall restores the original bytes (including non-ASCII)."""
        original = self.write_settings()
        self.run_install()
        code, _, _ = self.run_install("--uninstall")
        self.assertEqual(code, 0)
        self.assertEqual(self.settings.read_text("utf-8"), original)

    def test_uninstall_prunes_empty_arrays_and_hooks_key(self) -> None:
        """Installing into an empty file then uninstalling leaves no hooks key."""
        self.settings.write_text("{}\n")
        self.run_install()
        self.run_install("--uninstall")
        self.assertEqual(self.settings_json(), {})

    def test_non_canonical_file_is_noted_and_backed_up(self) -> None:
        """A compact settings file is re-serialised with a note and the original kept in the backup."""
        compact = '{"model":"opus"}'
        self.settings.write_text(compact, encoding="utf-8")
        code, out, _ = self.run_install()
        self.assertEqual(code, 0)
        self.assertIn("not in canonical formatting", out)
        baks = list(self.root.glob("settings.json.attention-board.bak.*"))
        self.assertEqual(baks[0].read_text("utf-8"), compact)

    def test_uninstall_keeps_user_empty_groups(self) -> None:
        """A pre-existing user group with hooks: [] survives uninstall; groups we empty are pruned."""
        data = json.loads(json.dumps(REALISTIC))
        data["hooks"]["Notification"] = [{"matcher": "x", "hooks": []}]
        original = self.write_settings(data)
        self.run_install()
        self.run_install("--uninstall")
        self.assertEqual(self.settings.read_text("utf-8"), original)

    def test_dry_run_writes_nothing(self) -> None:
        """--dry-run prints the plan, creates no file, no bin, no backup."""
        original = self.write_settings()
        code, out, _ = self.run_install("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would run:", out)
        self.assertEqual(self.settings.read_text("utf-8"), original)
        self.assertFalse(self.data.exists())

    def test_invalid_json_refused(self) -> None:
        """A broken settings file is left byte-identical and the run exits 1."""
        self.settings.write_text("{broken", encoding="utf-8")
        code, _, err = self.run_install()
        self.assertEqual(code, 1)
        self.assertIn("not valid JSON", err)
        self.assertEqual(self.settings.read_text(), "{broken")

    def test_status(self) -> None:
        """--status lists installed events and writes nothing."""
        self.write_settings()
        self.assertIn("none", self.run_install("--status")[1])
        self.run_install()
        self.assertIn("PermissionRequest", self.run_install("--status")[1])

    def test_claude_config_dir_honoured(self) -> None:
        """Without --settings the default path follows CLAUDE_CONFIG_DIR, else the patched home."""
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "cfg")}):
            self.assertEqual(
                install.default_settings_path(), self.root / "cfg" / "settings.json"
            )
        self.assertEqual(
            install.default_settings_path(), self.home / ".claude" / "settings.json"
        )

    def test_real_settings_never_opened(self) -> None:
        """No path under the patched home is opened for a --settings run."""
        self.write_settings()
        opened: list[str] = []
        real_open = Path.read_text

        def spy(self_: Path, *a: object, **k: object) -> str:
            opened.append(str(self_))
            return real_open(self_, *a, **k)  # type: ignore[arg-type]

        with mock.patch.object(Path, "read_text", spy):
            self.run_install()
        self.assertFalse([p for p in opened if str(self.home) in p])

    def test_data_dir_flag_honoured_and_default_not_appdata(self) -> None:
        """--data-dir is where bin goes; with no flag the default is ~/.claude-attention."""
        self.run_install()
        self.assertTrue((self.data / "bin").is_dir())
        self.assertEqual(
            common.resolve_data_dir(), (self.home / ".claude-attention").resolve()
        )
        self.assertNotIn(
            "AppData", common.resolve_data_dir().relative_to(self.home.resolve()).parts
        )

    def test_refuses_appdata_data_dir_and_windowsapps_python(self) -> None:
        """AppData data dir needs --force; a WindowsApps interpreter is always refused."""
        appdata = self.root / "AppData" / "Local" / "ca"
        argv = [
            "--settings",
            str(self.settings),
            "--data-dir",
            str(appdata),
            "--python",
            sys.executable,
        ]
        with redirect_stderr(io.StringIO()):
            self.assertEqual(install.main(argv), 1)
        self.assertFalse(appdata.exists())
        stub = "C:/Users/x/AppData/Local/Microsoft/WindowsApps/python.exe"
        code, _, err = self.run_install("--python", stub)
        self.assertEqual(code, 1)
        self.assertIn("WindowsApps", err)

    def test_refuses_venv_and_worktree_interpreters_without_force(self) -> None:
        """A venv python and a .claude/worktrees python are refused."""
        venv = self.root / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (self.root / "venv" / "pyvenv.cfg").write_text("home = x")
        with self.assertRaises(install.InstallError):
            install.check_interpreter(venv / "python.exe", force=False)
        with self.assertRaises(install.InstallError):
            install.check_interpreter(
                Path("C:/r/.claude/worktrees/w/python.exe"), force=False
            )
        install.check_interpreter(venv / "python.exe", force=True)

    def test_self_test_failure_blocks_settings_write(self) -> None:
        """If the copied hook misbehaves, settings stay untouched."""
        original = self.write_settings()
        with mock.patch.object(
            install, "self_test", side_effect=install.InstallError("x")
        ):
            code, _, _ = self.run_install()
        self.assertEqual(code, 1)
        self.assertEqual(self.settings.read_text("utf-8"), original)


if __name__ == "__main__":
    unittest.main()
