"""Offline tests for hook.py: event sequences, keying, tombstones and the silent subprocess."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import attention_common as common  # noqa: E402
import fixtures_lib as fx  # noqa: E402
import hook  # noqa: E402

CLAUDE = (4242, 99, "claude.exe")


class HookBase(unittest.TestCase):
    """Feeds payloads to ``hook.main`` against a temp data dir with a controlled clock."""

    def setUp(self) -> None:
        """Create the data dir and clock."""
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = 1000.0
        self.walks = 0

    def tearDown(self) -> None:
        """Remove the data dir."""
        self.tmp.cleanup()

    def _walk(self) -> tuple[int, int, str]:
        """Count process walks (they must run only on creation)."""
        self.walks += 1
        return CLAUDE

    def send(self, payload: dict[str, object], dt: float = 0.0) -> None:
        """Deliver one payload ``dt`` seconds after the previous one."""
        self.now += dt
        code = hook.main(
            ["hook.py", "--data-dir", str(self.dir)],
            json.dumps(payload).encode(),
            self.now,
            self._walk,
        )
        self.assertEqual(code, 0)

    def entries(self) -> dict[str, dict[str, object]]:
        """Return stored entries by key."""
        return (
            {
                p.stem: json.loads(p.read_text("utf-8"))
                for p in (self.dir / "entries").glob("*.json")
            }
            if (self.dir / "entries").exists()
            else {}
        )


class SequenceTests(HookBase):
    """Event sequences built from the observed key sets."""

    def test_permission_then_reply_clears_and_tombstones_stored_prompt(self) -> None:
        """UserPromptSubmit clears, and the tombstone uses the cleared entry's prompt_id."""
        self.send(fx.permission_request())
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["kind"], e["message"], e["tool_name"]),
            ("permission", "Bash: git push origin main", "Bash"),
        )
        self.assertEqual(
            (e["pid"], e["image"], e["agent_id"]), (4242, "claude.exe", None)
        )
        self.send(fx.user_prompt_submit(prompt_id=fx.PROMPT_2), 3)
        self.assertEqual(self.entries(), {})
        key = common.tombstone_key(fx.SESSION, fx.PROMPT_1)
        self.assertTrue(common.tombstone_live(self.dir, key, self.now))
        self.assertFalse(
            common.tombstone_live(
                self.dir, common.tombstone_key(fx.SESSION, fx.PROMPT_2), self.now
            )
        )

    def test_answered_under_6s_then_late_notification_creates_nothing(self) -> None:
        """Reply at +3 s, Notification at +6 s: suppressed by the tombstone."""
        self.send(fx.permission_request())
        self.send(fx.user_prompt_submit(prompt_id=fx.PROMPT_2), 3)
        self.send(fx.notification(), 3)
        self.assertEqual(self.entries(), {})

    def test_tombstone_expires_at_30s(self) -> None:
        """A Notification 30 s after the clear is no longer suppressed."""
        self.send(fx.permission_request())
        self.send(fx.stop(), 1)
        self.send(fx.notification(), 29)
        self.assertEqual(self.entries(), {})
        self.send(fx.notification(), 1)  # 30 s after the clear
        self.assertIn(fx.SESSION, self.entries())

    def test_second_permission_request_same_turn_after_clear_creates_entry(
        self,
    ) -> None:
        """A new PermissionRequest in the same turn after a clear resurfaces."""
        self.send(fx.permission_request())
        self.send(fx.stop(), 1)
        self.send(fx.permission_request(tool_input={"command": "ls"}), 1)
        self.assertEqual(self.entries()[fx.SESSION]["message"], "Bash: ls")

    def test_late_notification_with_live_entry_only_updates_message(self) -> None:
        """Entry present: Notification keeps kind, ts, tool_name and the richer message."""
        self.send(fx.permission_request())
        before = self.entries()[fx.SESSION]
        self.send(fx.notification(), 6)
        after = self.entries()[fx.SESSION]
        self.assertEqual(after["message"], before["message"])
        self.assertEqual(
            (after["ts"], after["kind"], after["tool_name"]),
            (before["ts"], "permission", "Bash"),
        )
        self.assertEqual(after["updated"], before["updated"] + 6)

    def test_notification_other_type_ignored(self) -> None:
        """Notifications that need no human input (auth_success) are ignored."""
        self.send(fx.notification(notification_type="auth_success"))
        self.assertEqual(self.entries(), {})

    def test_duplicate_permission_request_keeps_ts_and_walks_once(self) -> None:
        """A duplicate overwrites in place, keeps ts and pid, and does not walk again."""
        self.send(fx.permission_request())
        self.send(fx.permission_request(), 2)
        e = self.entries()[fx.SESSION]
        self.assertEqual((e["ts"], e["updated"], e["pid"]), (1000.0, 1002.0, 4242))
        self.assertEqual(self.walks, 1)

    def test_pretooluse_then_permission_request_keeps_ts_and_tool_use_id(self) -> None:
        """PreToolUse creates the question entry; PermissionRequest overwrites but keeps both."""
        self.send(fx.pre_tool_use(tool_use_id="toolu_Q"))
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["kind"], e["message"], e["tool_use_id"]),
            ("question", "Which database?", "toolu_Q"),
        )
        self.send(
            fx.permission_request(
                tool_name="AskUserQuestion",
                tool_input={"questions": [{"question": "Which database?"}]},
            ),
            1,
        )
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["ts"], e["tool_use_id"], e["kind"]), (1000.0, "toolu_Q", "question")
        )

    def test_pretooluse_adds_tool_use_id_to_existing_and_ignores_other_tools(
        self,
    ) -> None:
        """A PermissionRequest first, then PreToolUse adds the id; Bash PreToolUse is ignored."""
        self.send(
            fx.permission_request(
                tool_name="ExitPlanMode", tool_input={"plan": "# Ship it\nx"}
            )
        )
        self.send(
            fx.pre_tool_use(
                tool_name="ExitPlanMode",
                tool_input={"plan": "# Ship it\nx"},
                tool_use_id="toolu_P",
            ),
            1,
        )
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["kind"], e["message"], e["tool_use_id"], e["ts"]),
            ("plan", "Ship it", "toolu_P", 1000.0),
        )
        self.send(fx.pre_tool_use(tool_name="Bash"), 1)
        self.assertEqual(self.entries()[fx.SESSION]["tool_use_id"], "toolu_P")

    def test_preview_start_pretooluse_creates_permission_entry(self) -> None:
        """The desktop app's own preview approval is registered via PreToolUse, tool name only."""
        self.send(
            fx.pre_tool_use(
                tool_name="mcp__Claude_Browser__preview_start",
                tool_input={"name": "mobile"},
                tool_use_id="toolu_PV",
            )
        )
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["kind"], e["message"], e["tool_use_id"]),
            ("permission", "mcp__Claude_Browser__preview_start", "toolu_PV"),
        )

    def test_every_human_input_notification_creates_a_card(self) -> None:
        """idle, elicitation, background-agent and auth-storage notifications each list a card."""
        for number, (kind_name, kind) in enumerate(
            (
                ("idle_prompt", "question"),
                ("elicitation_dialog", "question"),
                ("elicitation_url_dialog", "question"),
                ("agent_needs_input", "question"),
                ("auth_storage_failure", "permission"),
            )
        ):
            # A fresh prompt_id each time: the tombstone of the cleared one would suppress it.
            self.send(
                fx.notification(
                    notification_type=kind_name,
                    message="needs you",
                    prompt_id=f"{number:08d}-1111-4111-8111-111111111111",
                )
            )
            e = self.entries()[fx.SESSION]
            self.assertEqual((e["kind"], e["message"]), (kind, "needs you"), kind_name)
            self.send(fx.user_prompt_submit())
            self.assertEqual(self.entries(), {})
        self.send(fx.notification(notification_type="auth_success"))
        self.assertEqual(self.entries(), {})

    def test_elicitation_creates_a_card_and_its_result_clears_it(self) -> None:
        """An MCP server asking for input is a question card until the owner answers."""
        self.send(
            fx.build(
                "Elicitation",
                "Notification",
                mcp_server_name="docs",
                message="Pick a workspace",
            )
        )
        e = self.entries()[fx.SESSION]
        self.assertEqual((e["kind"], e["message"]), ("question", "Pick a workspace"))
        self.send(fx.build("ElicitationResult", "Stop"))
        self.assertEqual(self.entries(), {})
        self.send(
            fx.build("Elicitation", "Notification", mcp_server_name="docs", message="")
        )
        self.assertEqual(self.entries()[fx.SESSION]["message"], "docs needs your input")

    def test_install_matcher_matches_hook_tools(self) -> None:
        """install.py's PreToolUse matcher lists exactly the tools the hook accepts."""
        import install

        matcher = dict(install.EVENTS)["PreToolUse"]
        self.assertEqual(matcher, "|".join(common.PRE_TOOL_USE_TOOLS))

    def test_bash_entry_has_no_tool_use_id(self) -> None:
        """PermissionRequest carries none, so a Bash entry has no tool_use_id."""
        self.send(fx.permission_request())
        self.assertNotIn("tool_use_id", self.entries()[fx.SESSION])

    def test_stop_hook_active_and_minimal_stop_clear(self) -> None:
        """Stop with stop_hook_active true, and the key-less minimal Stop, both clear."""
        self.send(fx.permission_request())
        self.send(fx.stop(stop_hook_active=True), 1)
        self.assertEqual(self.entries(), {})
        self.send(fx.permission_request(), 1)
        self.send(fx.stop_minimal(), 1)
        self.assertEqual(self.entries(), {})

    def test_user_prompt_after_system_injected_turn(self) -> None:
        """A UserPromptSubmit with no entry is a no-op and creates nothing."""
        self.send(fx.user_prompt_submit(prompt_id=fx.PROMPT_2))
        self.assertEqual(self.entries(), {})
        self.assertFalse((self.dir / "resolved").exists())

    def test_permission_mode_never_matters(self) -> None:
        """Every mode yields the identical entry, with and without PermissionRequest."""
        results = []
        for mode in (
            "default",
            "acceptEdits",
            "auto",
            "plan",
            "bypassPermissions",
            "weird",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp)
                hook.apply_event(
                    fx.permission_request(permission_mode=mode), data, 5.0, lambda: None
                )
                hook.apply_event(
                    fx.notification(permission_mode=mode), data, 6.0, lambda: None
                )
                entry = next(iter(common.list_entries(data)))
                results.append({k: v for k, v in entry.items() if k != "updated"})
        self.assertTrue(all(r == results[0] for r in results))
        self.assertNotIn("permission_mode", Path(HERE / "hook.py").read_text("utf-8"))
        self.assertNotIn(
            "permission_mode", Path(HERE / "attention_common.py").read_text("utf-8")
        )


class ConcurrentHookTests(HookBase):
    """Hook events for one key must not lose fields during concurrent updates."""

    def test_concurrent_pretool_and_permission_keep_tool_use_id(self) -> None:
        for attempt in range(12):
            self.dir = Path(self.tmp.name) / f"case-{attempt}"
            gate = threading.Barrier(2)
            permission = fx.permission_request(
                tool_name="AskUserQuestion",
                tool_input={"questions": [{"question": "Which database?"}]},
            )
            pretool = fx.pre_tool_use(tool_use_id=f"toolu_{attempt}")

            def deliver(payload: dict[str, object]) -> None:
                gate.wait()
                hook.apply_event(payload, self.dir, self.now, lambda: CLAUDE)

            threads = [
                threading.Thread(target=deliver, args=(permission,)),
                threading.Thread(target=deliver, args=(pretool,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive(), "hook state lock deadlocked")
            self.assertEqual(self.entries()[fx.SESSION]["tool_use_id"], f"toolu_{attempt}")


class FreshPromptTests(HookBase):
    """Click-approvals fire no hook, so an old entry may be an approved earlier prompt."""

    def test_bash_a_then_bash_b_same_turn_gets_fresh_ts(self) -> None:
        """A different command in the same turn is a new prompt with a new ts."""
        self.send(fx.permission_request())
        self.send(fx.permission_request(tool_input={"command": "ls"}), 5)
        self.assertEqual(self.entries()[fx.SESSION]["ts"], 1005.0)

    def test_question_id_never_lands_on_later_plan_or_bash(self) -> None:
        """AskUserQuestion's tool_use_id is not inherited by a later ExitPlanMode or Bash entry."""
        self.send(fx.pre_tool_use(tool_use_id="toolu_Q"))
        self.send(
            fx.permission_request(tool_name="ExitPlanMode", tool_input={"plan": "P"}), 1
        )
        self.assertNotIn("tool_use_id", self.entries()[fx.SESSION])
        self.send(fx.pre_tool_use(tool_use_id="toolu_Q2"), 1)
        self.send(fx.permission_request(), 1)
        e = self.entries()[fx.SESSION]
        self.assertNotIn("tool_use_id", e)
        self.assertEqual((e["ts"], e["pid"]), (1003.0, 4242))

    def test_pretooluse_for_new_prompt_replaces_old_entry(self) -> None:
        """A later AskUserQuestion after a stale Bash entry gets its own ts and id."""
        self.send(fx.permission_request())
        self.send(fx.pre_tool_use(tool_use_id="toolu_Q"), 4)
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["kind"], e["ts"], e["tool_use_id"]), ("question", 1004.0, "toolu_Q")
        )


class ClearRobustnessTests(HookBase):
    """One failing tombstone or entry never leaves entries behind."""

    def test_unwritable_tombstone_dir_still_deletes_entry(self) -> None:
        """A tombstone write failure is logged and the entry is gone anyway."""
        self.send(fx.permission_request())
        with mock.patch.object(common, "write_tombstone", side_effect=OSError):
            self.send(fx.stop(), 1)
        self.assertEqual(self.entries(), {})

    def test_one_failing_entry_does_not_stop_session_end(self) -> None:
        """SessionEnd still clears the other entries when one clear raises."""
        self.send(fx.permission_request())
        self.send(fx.provisional_subagent_permission_request())
        real = hook._clear
        failed: list[str] = []

        def flaky(data_dir: Path, key: str, now: float) -> None:
            if not failed:
                failed.append(key)
                raise OSError
            real(data_dir, key, now)

        with mock.patch.object(hook, "_clear", flaky):
            self.send(fx.session_end(), 1)
        self.assertEqual(len(self.entries()), 1)

    def test_huge_command_still_creates_entry(self) -> None:
        """A 50 KB single-word Bash command yields an entry quickly."""
        import time

        start = time.perf_counter()
        self.send(fx.permission_request(tool_input={"command": "a" * 50_000}))
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertIn(fx.SESSION, self.entries())


class KeyingTests(HookBase):
    """Main versus agent keys and session end."""

    def test_provisional_subagent_keys_on_agent_id(self) -> None:
        """A PermissionRequest with agent_id is stored under session.agent, apart from main."""
        self.send(fx.permission_request())
        self.send(
            fx.provisional_subagent_permission_request(tool_input={"command": "ls"})
        )
        keys = sorted(self.entries())
        self.assertEqual(keys, sorted([fx.SESSION, f"{fx.SESSION}.{fx.AGENT}"]))
        self.assertEqual(
            self.entries()[f"{fx.SESSION}.{fx.AGENT}"]["agent_id"], fx.AGENT
        )

    def test_main_stop_leaves_agent_entry_subagent_stop_clears_it(self) -> None:
        """Stop clears main only; SubagentStop clears its agent only."""
        self.send(fx.permission_request())
        self.send(fx.provisional_subagent_permission_request())
        self.send(fx.stop(), 1)
        self.assertEqual(list(self.entries()), [f"{fx.SESSION}.{fx.AGENT}"])
        self.send(fx.subagent_stop(), 1)
        self.assertEqual(self.entries(), {})

    def test_provisional_parallel_subagents(self) -> None:
        """Two agents prompt at once; stopping one leaves the other."""
        other = "b0123456789abcdef"
        self.send(fx.provisional_subagent_permission_request())
        self.send(fx.provisional_subagent_permission_request(agent_id=other))
        self.send(fx.subagent_stop())
        self.assertEqual(list(self.entries()), [f"{fx.SESSION}.{other}"])

    def test_provisional_background_subagent_prompt_without_agent_id_cleared_by_stop(
        self,
    ) -> None:
        """Known limitation: a subagent prompt that lacks agent_id lives under the main key."""
        self.send(fx.permission_request())  # arrives without agent_id
        self.send(fx.stop(background_tasks=[{"id": "x"}]), 1)
        self.assertEqual(self.entries(), {})

    def test_provisional_auto_notification_only(self) -> None:
        """No PermissionRequest at all: the Notification creates the entry."""
        self.send(fx.notification(permission_mode="auto"))
        e = self.entries()[fx.SESSION]
        self.assertEqual(
            (e["kind"], e["tool_name"] if "tool_name" in e else None),
            ("permission", None),
        )
        self.assertEqual(e["message"], "Claude needs your permission to use Bash")
        self.send(fx.stop(), 1)
        self.assertEqual(self.entries(), {})

    def test_session_end_clears_all_of_the_session_only(self) -> None:
        """SessionEnd removes main and agent entries but not another session's."""
        other = "99999999-9999-4999-8999-999999999999"
        self.send(fx.permission_request())
        self.send(fx.provisional_subagent_permission_request())
        self.send(fx.permission_request(session_id=other))
        self.send(fx.session_end())
        self.assertEqual(list(self.entries()), [other])

    def test_hostile_ids_stay_inside_entries_dir(self) -> None:
        """Path-traversal ids are hashed, so nothing is written outside entries/."""
        self.send(fx.permission_request(session_id="../../evil", agent_id="..\\x"))
        names = [p.name for p in (self.dir / "entries").glob("*.json")]
        self.assertEqual(len(names), 1)
        self.assertTrue(
            all(p.parent == self.dir / "entries" for p in self.dir.rglob("*.json"))
        )

    def test_stored_entry_never_contains_secrets(self) -> None:
        """Byte grep of every file written after feeding secrets everywhere."""
        secret = "sk-SUPERSECRETVALUE123"
        self.send(
            fx.permission_request(
                tool_input={"command": f"curl -u a:{secret} x", "token": secret}
            )
        )
        self.send(fx.notification(message=f"use {secret}"), 1)
        self.send(fx.pre_tool_use(tool_input={"questions": [{"question": secret}]}), 1)
        blob = b"".join(p.read_bytes() for p in self.dir.rglob("*") if p.is_file())
        self.assertNotIn(b"SUPERSECRET", blob)
        self.assertNotIn(b"tool_input", blob)


class FixtureShapeTests(unittest.TestCase):
    """The builders reproduce exactly the key sets seen in the probe log."""

    def test_keys_match_observed(self) -> None:
        """Builder key sets equal the recorded real key sets (agent/tool ids absent where unobserved)."""
        for name, builder in (
            ("PermissionRequest", fx.permission_request),
            ("Notification", fx.notification),
            ("PreToolUse", fx.pre_tool_use),
            ("UserPromptSubmit", fx.user_prompt_submit),
            ("Stop", fx.stop),
            ("StopMinimal", fx.stop_minimal),
            ("SubagentStop", fx.subagent_stop),
        ):
            self.assertEqual(sorted(builder()), fx.KEY_SETS[name], name)
        self.assertNotIn("tool_use_id", fx.permission_request())
        self.assertNotIn("agent_id", fx.permission_request())


class SilentSubprocessTests(unittest.TestCase):
    """The real script prints nothing and exits 0 on every input."""

    def run_hook(
        self, data: bytes, data_dir: str
    ) -> subprocess.CompletedProcess[bytes]:
        """Run hook.py as Claude Code would."""
        return subprocess.run(
            [sys.executable, "-E", "-s", str(HERE / "hook.py"), "--data-dir", data_dir],
            input=data,
            capture_output=True,
            timeout=30,
            check=False,
        )

    def assert_silent(self, result: subprocess.CompletedProcess[bytes]) -> None:
        """Exit 0 with byte-empty stdout and stderr."""
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr), (0, b"", b"")
        )

    def test_bad_inputs(self) -> None:
        """Malformed, empty, non-dict, huge and non-UTF-8 payloads are all silent."""
        with tempfile.TemporaryDirectory() as tmp:
            huge = json.dumps(
                {
                    "hook_event_name": "Stop",
                    "session_id": fx.SESSION,
                    "pad": "x" * 1_200_000,
                }
            ).encode()
            for data in (
                b"{oops",
                b"",
                b"[1,2]",
                b"null",
                b"\xff\xfe\x00",
                huge,
                b'{"hook_event_name": 5}',
            ):
                self.assert_silent(self.run_hook(data, tmp))

    def test_valid_events_are_silent_and_write(self) -> None:
        """Every event type prints nothing; PermissionRequest writes an entry."""
        with tempfile.TemporaryDirectory() as tmp:
            for payload in (
                fx.permission_request(),
                fx.notification(),
                fx.user_prompt_submit(),
                fx.stop(),
                fx.subagent_stop(),
                fx.session_end(),
                fx.pre_tool_use(),
            ):
                self.assert_silent(self.run_hook(json.dumps(payload).encode(), tmp))
            self.run_hook(json.dumps(fx.permission_request()).encode(), tmp)
            self.assertEqual(len(common.list_entries(Path(tmp))), 1)

    def test_missing_and_unwritable_data_dir(self) -> None:
        """A data dir that is a file (cannot be created) and a missing parent stay silent."""
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            payload = json.dumps(fx.permission_request()).encode()
            self.assert_silent(self.run_hook(payload, str(blocker)))
            self.assert_silent(self.run_hook(payload, str(blocker / "sub")))
            self.assert_silent(self.run_hook(payload, str(Path(tmp) / "a" / "b" / "c")))

    @unittest.skipIf(
        sys.platform == "win32", "chmod read-only is not enforced the same way"
    )
    def test_read_only_data_dir(self) -> None:
        """A read-only data dir stays silent."""
        if os.geteuid() == 0:
            self.skipTest("root ignores permissions")
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o500)
            try:
                self.assert_silent(
                    self.run_hook(json.dumps(fx.permission_request()).encode(), tmp)
                )
            finally:
                os.chmod(tmp, 0o700)

    def test_hook_honours_data_dir_flag_over_default(self) -> None:
        """--data-dir wins: the entry lands there, not under a patched home."""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "USERPROFILE": home, "HOME": home}
            env.pop(common.DATA_ENV, None)
            subprocess.run(
                [sys.executable, "-E", "-s", str(HERE / "hook.py"), "--data-dir", tmp],
                input=json.dumps(fx.permission_request()).encode(),
                env=env,
                capture_output=True,
                check=False,
            )
            self.assertEqual(len(common.list_entries(Path(tmp))), 1)
            self.assertFalse((Path(home) / ".claude-attention").exists())

    def test_cold_run_latency_warn_only(self) -> None:
        """Warn (never fail) when a cold run exceeds one second."""
        import time

        with tempfile.TemporaryDirectory() as tmp:
            start = time.perf_counter()
            self.run_hook(json.dumps(fx.permission_request()).encode(), tmp)
            elapsed = time.perf_counter() - start
        if elapsed > 1.0:
            print(f"WARN cold hook run took {elapsed:.2f}s", file=sys.stderr)

    def test_hook_module_has_no_forbidden_imports(self) -> None:
        """hook.py imports only stdlib and attention_common; no subprocess, network or sleep."""
        tree = ast.parse((HERE / "hook.py").read_text("utf-8"))
        names = {
            a.name.split(".")[0]
            for n in ast.walk(tree)
            if isinstance(n, (ast.Import, ast.ImportFrom))
            for a in (
                n.names
                if isinstance(n, ast.Import)
                else [ast.alias(name=n.module or "")]
            )
        }
        self.assertFalse(names & {"subprocess", "socket", "urllib", "http", "requests"})
        self.assertNotIn("sleep", (HERE / "hook.py").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
