"""Probe: log which Claude Code hook events fire and which opaque ids they carry.

Why: the attention board's clearing and keying rules depend on hook behaviour nobody has proven
(subagent prompts, parallel tool calls, auto/acceptEdits modes, scheduled tasks). This script
records evidence only. It logs event names, payload KEYS, opaque ids (session, prompt, agent,
tool-use) and the transcript size, never message text, commands or tool input. It prints nothing
and always exits 0 so it cannot disturb a session (stdout of some hooks becomes model context).

    python probe.py <label>      # payload JSON on stdin; one JSONL line appended to probe.jsonl
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

DATA_ENV = "CLAUDE_ATTENTION_DIR"
# Opaque identifiers and flags only; none of these carries user content.
SAFE_FIELDS = (
    "session_id",
    "hook_event_name",
    "notification_type",
    "tool_name",
    "tool_use_id",
    "prompt_id",
    "agent_id",
    "agent_type",
    "permission_mode",
    "stop_hook_active",
    "transcript_path",
    "agent_transcript_path",
)


def data_dir() -> Path:
    """Return the data folder: ``$CLAUDE_ATTENTION_DIR`` or ``~/.claude-attention`` (never AppData)."""
    override = os.environ.get(DATA_ENV)
    if override:
        return Path(override).resolve()
    # Not %LOCALAPPDATA%: the MSIX-packaged desktop app redirects writes there into Packages\...
    return Path.home() / ".claude-attention"


def file_size(path: object) -> int | None:
    """Return the size in bytes of ``path`` or None when it is absent or not a path."""
    if not isinstance(path, str) or not path:
        return None
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def build_row(label: str, payload: dict[str, object]) -> dict[str, object]:
    """Describe one hook call without copying message text or tool input."""
    message = payload.get("message")
    row: dict[str, object] = {
        "ts": round(time.time(), 3),
        "label": label,
        "keys": sorted(payload),
        "cwd": payload.get("cwd"),
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "message_len": len(message) if isinstance(message, str) else None,
        "transcript_size": file_size(payload.get("transcript_path")),
        "agent_transcript_size": file_size(payload.get("agent_transcript_path")),
    }
    for name in SAFE_FIELDS:
        if name in payload:
            row[name] = payload[name]
    return row


def main(argv: list[str], stdin_bytes: bytes) -> int:
    """Append one row; swallow every error so a hook never breaks a session."""
    try:
        label = argv[1] if len(argv) > 1 else "unknown"
        try:
            payload = json.loads(stdin_bytes.decode("utf-8", errors="replace") or "{}")
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        folder = data_dir()
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "probe.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(build_row(label, payload)) + "\n")
    except Exception:  # noqa: BLE001 - a probe must never fail the session
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv, sys.stdin.buffer.read()))
