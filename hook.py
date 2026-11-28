"""Claude Code hook: record sessions that wait on the owner, clear them when the session moves on.

Why: user-level hooks run for every session on the machine, so this must never disturb one.
stdout of ``UserPromptSubmit`` becomes model context and ``PermissionRequest`` stdout can act as a
decision, so every path prints nothing to stdout or stderr and returns 0. Rules: docs/CONTRACT.md.

    python hook.py [--data-dir DIR]      # hook payload JSON on stdin
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

# A broken sibling import must not print a traceback into a live session; main() then no-ops.
try:
    import attention_common as common
except Exception:  # noqa: BLE001
    common = None  # type: ignore[assignment]

MAX_PAYLOAD_BYTES = 1024 * 1024
Ancestor = Callable[[], "tuple[int, int, str] | None"]


def _text(value: object) -> str | None:
    """Return ``value`` when it is a non-empty string, else None."""
    return value if isinstance(value, str) and value else None


def _read(data_dir: Path, key: str) -> dict[str, object] | None:
    """Return the stored entry for ``key`` or None."""
    return common.read_entry(common.entries_dir(data_dir) / f"{key}.json")


def _new_entry(
    payload: dict[str, object],
    kind: common.Kind,
    message: str,
    now: float,
    ancestor: Ancestor,
) -> dict[str, object]:
    """Build a fresh entry; the process walk runs here only, never on clears."""
    found = ancestor()
    agent_id = _text(payload.get("agent_id"))
    entry: dict[str, object] = {
        "v": common.SCHEMA_VERSION,
        "session_id": common.safe_id(payload.get("session_id")),
        "agent_id": common.safe_id(agent_id) if agent_id else None,
        "kind": str(kind),
        "message": message,
        "cwd": _text(payload.get("cwd")),
        "branch": common.git_branch(payload.get("cwd")),
        "ts": now,
        "updated": now,
        "pid": found[0] if found else None,
        "pid_created": found[1] if found else None,
        "image": found[2] if found else None,
        "transcript_path": _text(payload.get("transcript_path")),
        "prompt_id": _text(payload.get("prompt_id")),
    }
    if _text(payload.get("agent_transcript_path")):
        entry["agent_transcript_path"] = payload["agent_transcript_path"]
    return entry


def _store(data_dir: Path, key: str, entry: dict[str, object]) -> None:
    """Write ``entry`` atomically under its key."""
    common.atomic_write(
        common.entries_dir(data_dir) / f"{key}.json",
        json.dumps(entry, ensure_ascii=False),
    )


def _same_prompt(old: dict[str, object] | None, new: dict[str, object]) -> bool:
    """Return True when ``old`` is the very prompt ``new`` describes.

    Click-approvals fire no hook, so an old entry may be an earlier, already-approved prompt:
    only the same tool, turn and message count as the same prompt (a duplicate event).
    """
    return (
        old is not None
        and old.get("tool_name") == new.get("tool_name")
        and old.get("prompt_id") == new.get("prompt_id")
        and old.get("message") == new.get("message")
    )


def _inherit(
    entry: dict[str, object], old: dict[str, object] | None, same: bool
) -> None:
    """Carry process identity from ``old``; carry ``ts`` and ``tool_use_id`` only for the same prompt."""
    if old is None:
        return
    kept = ("pid", "pid_created", "image", "branch") + (
        ("ts", "tool_use_id") if same else ()
    )
    for name in kept:
        if old.get(name) is not None:
            entry[name] = old[name]


def _on_permission_request(
    payload: dict[str, object], key: str, data_dir: Path, now: float, ancestor: Ancestor
) -> None:
    """Create or overwrite the entry, keeping the earlier ``ts`` and any PreToolUse tool_use_id."""
    tool = payload.get("tool_name")
    message = common.describe_tool(tool, payload.get("tool_input"))
    old = _read(data_dir, key)
    walk = ancestor if old is None else (lambda: None)  # walk on creation only
    entry = _new_entry(payload, common.kind_for_tool(tool), message, now, walk)
    entry["tool_name"] = _text(tool)
    _inherit(entry, old, _same_prompt(old, entry))
    _store(data_dir, key, entry)


def _on_pre_tool_use(
    payload: dict[str, object], key: str, data_dir: Path, now: float, ancestor: Ancestor
) -> None:
    """Create the entry (or add the tool_use_id to it) for each tool in ``PRE_TOOL_USE_TOOLS``."""
    tool = payload.get("tool_name")
    if tool not in common.PRE_TOOL_USE_TOOLS:
        return
    old = _read(data_dir, key)
    message = common.describe_tool(tool, payload.get("tool_input"))
    walk = ancestor if old is None else (lambda: None)
    entry = _new_entry(payload, common.kind_for_tool(tool), message, now, walk)
    entry["tool_name"] = tool
    _inherit(entry, old, _same_prompt(old, entry))
    entry["tool_use_id"] = _text(payload.get("tool_use_id"))
    _store(data_dir, key, entry)


def _on_notification(
    payload: dict[str, object], key: str, data_dir: Path, now: float, ancestor: Ancestor
) -> None:
    """Enrich an existing entry, or create one unless a live tombstone says it was answered."""
    kind = common.NOTIFICATION_KINDS.get(str(payload.get("notification_type")))
    if kind is None:
        return
    message = common.redact(payload.get("message"))
    entry = _read(data_dir, key)
    if entry is not None:
        # The generic "needs your permission" text must not replace the richer "Bash: cmd".
        if not entry.get("message"):
            entry["message"] = message
        entry["updated"] = now
        _store(data_dir, key, entry)
        return
    prompt_id = _text(payload.get("prompt_id"))
    if prompt_id and common.tombstone_live(
        data_dir, common.tombstone_key(key, prompt_id), now
    ):
        return
    _store(
        data_dir,
        key,
        _new_entry(payload, kind, message, now, ancestor),
    )


def _on_elicitation(
    payload: dict[str, object], key: str, data_dir: Path, now: float, ancestor: Ancestor
) -> None:
    """Create a question entry when an MCP server asks the owner for input mid-tool-call."""
    server = _text(payload.get("mcp_server_name")) or _text(payload.get("server_name"))
    text = _text(payload.get("message")) or (
        f"{server} needs your input" if server else "An MCP server needs your input"
    )
    entry = _new_entry(
        payload, common.Kind.QUESTION, common.redact(text), now, ancestor
    )
    _inherit(entry, _read(data_dir, key), False)
    _store(data_dir, key, entry)


def _clear(data_dir: Path, key: str, now: float) -> None:
    """Delete the entry and tombstone it by the prompt_id it stored (not the clearing event's)."""
    entry = _read(data_dir, key)
    path = common.entries_dir(data_dir) / f"{key}.json"
    if entry is None:
        path.unlink(missing_ok=True)  # also drops a corrupt or wrong-version file
        return
    path.unlink(
        missing_ok=True
    )  # first: a failing tombstone must never leave the entry behind
    prompt_id = _text(entry.get("prompt_id"))
    if prompt_id:
        try:
            common.write_tombstone(data_dir, common.tombstone_key(key, prompt_id), now)
        except OSError as exc:
            common.log_error(data_dir, "tombstone", exc)


def _clear_session(data_dir: Path, session_key: str, now: float) -> None:
    """Clear the main entry and every subagent entry of one session."""
    folder = common.entries_dir(data_dir)
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        stem = path.name[: -len(".json")] if path.name.endswith(".json") else ""
        if stem == session_key or stem.startswith(session_key + "."):
            try:
                _clear(data_dir, stem, now)
            except OSError as exc:  # one bad entry must not strand the rest
                common.log_error(data_dir, "SessionEnd", exc)


def _on_stop_question(
    payload: dict[str, object], data_dir: Path, now: float, ancestor: Ancestor
) -> None:
    """Flag a turn that ended by asking the owner something (no tool prompt involved).

    The question is the wrap-up box's ``ask`` when the turn made one, else the closing prose.

    The entry has no ``tool_name`` or ``tool_use_id``, so the server keeps it until the next
    ``UserPromptSubmit`` (the owner's reply) or ``SessionEnd`` clears it.
    """
    question = common.find_wrap_up_ask(
        payload.get("transcript_path")
    ) or common.find_waiting(payload.get("last_assistant_message"))
    if question:
        key = common.entry_key(payload.get("session_id"))
        _store(
            data_dir,
            key,
            _new_entry(payload, common.Kind.QUESTION, question, now, ancestor),
        )


def _apply_event_unlocked(
    payload: dict[str, object],
    data_dir: Path,
    now: float,
    ancestor: Ancestor | None = None,
) -> None:
    """Apply one hook payload to the data dir; never branches on the permission mode."""
    event = payload.get("hook_event_name")
    session_id = payload.get("session_id")
    if not isinstance(event, str) or not _text(session_id):
        return
    walk = ancestor or common.find_claude_ancestor
    agent_id = _text(payload.get("agent_id"))
    key = common.entry_key(session_id, agent_id)
    if event == common.HookEvent.PERMISSION_REQUEST:
        _on_permission_request(payload, key, data_dir, now, walk)
    elif event == common.HookEvent.PRE_TOOL_USE:
        _on_pre_tool_use(payload, key, data_dir, now, walk)
    elif event == common.HookEvent.NOTIFICATION:
        _on_notification(payload, key, data_dir, now, walk)
    elif event == common.HookEvent.ELICITATION:
        _on_elicitation(payload, key, data_dir, now, walk)
    elif event == common.HookEvent.ELICITATION_RESULT:
        _clear(data_dir, key, now)
    elif event in (common.HookEvent.USER_PROMPT_SUBMIT, common.HookEvent.STOP):
        _clear(data_dir, common.entry_key(session_id), now)  # main entry only
        if event == common.HookEvent.STOP:
            _on_stop_question(payload, data_dir, now, walk)
    elif event == common.HookEvent.SUBAGENT_STOP:
        if agent_id:
            _clear(data_dir, key, now)
    elif event == common.HookEvent.SESSION_END:
        _clear_session(data_dir, common.entry_key(session_id), now)


def apply_event(
    payload: dict[str, object],
    data_dir: Path,
    now: float,
    ancestor: Ancestor | None = None,
) -> None:
    """Apply one event while excluding concurrent hook and app state mutations."""
    with common.state_lock(data_dir):
        _apply_event_unlocked(payload, data_dir, now, ancestor)


def _data_dir_arg(argv: list[str]) -> str | None:
    """Return the value after ``--data-dir`` (or ``--data-dir=``) in ``argv``."""
    for index, arg in enumerate(argv):
        if arg == "--data-dir" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--data-dir="):
            return arg.split("=", 1)[1]
    return None


def main(
    argv: list[str],
    stdin_bytes: bytes,
    now: float | None = None,
    ancestor: Ancestor | None = None,
) -> int:
    """Handle one payload; swallow every error and always return 0 with nothing printed."""
    if common is None:
        return 0
    data_dir: Path | None = None
    event = "unknown"
    try:
        if len(stdin_bytes) > MAX_PAYLOAD_BYTES:
            return 0
        payload = json.loads(stdin_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            return 0
        event = str(payload.get("hook_event_name", "unknown"))
        data_dir = common.resolve_data_dir(_data_dir_arg(argv))
        apply_event(payload, data_dir, time.time() if now is None else now, ancestor)
    except Exception as exc:  # noqa: BLE001 - a hook must never fail or speak
        if data_dir is not None:
            common.log_error(data_dir, event, exc)
    return 0


if __name__ == "__main__":
    try:
        code = main(sys.argv, sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1))
    except BaseException:  # noqa: BLE001
        code = 0
    raise SystemExit(code)
