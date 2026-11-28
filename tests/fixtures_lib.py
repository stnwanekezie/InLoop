"""Payload builders for the hook tests, shaped from the key sets observed in the probe log.

``provisional_*`` builders mimic scenarios the probe has not yet observed (see CONTRACT.md).
"""

from __future__ import annotations

import json
from pathlib import Path

KEY_SETS: dict[str, list[str]] = json.loads(
    (Path(__file__).parent / "fixtures" / "real_key_sets.json").read_text("utf-8")
)
SESSION = "1463ad1c-2eb6-4be5-815e-377ff790c04a"
PROMPT_1 = "11111111-1111-4111-8111-111111111111"
PROMPT_2 = "22222222-2222-4222-8222-222222222222"
AGENT = "a0123456789abcdef"
_DEFAULTS: dict[str, object] = {
    "cwd": "C:\\work\\proj",
    "effort": "high",
    "permission_mode": "default",
    "scratchpad_dir": "C:\\tmp\\scratch",
    "session_id": SESSION,
    "transcript_path": "C:\\tmp\\t.jsonl",
    "prompt": "do it",
    "background_tasks": [],
    "session_crons": [],
    "stop_hook_active": False,
    "last_assistant_message": "done",
    "permission_suggestions": [],
    "tool_input": {"command": "git push origin main"},
    "tool_name": "Bash",
    "tool_use_id": "toolu_01",
    "message": "Claude needs your permission to use Bash",
    "notification_type": "permission_prompt",
    "agent_type": "general-purpose",
    "agent_id": AGENT,
    "agent_transcript_path": "C:\\tmp\\agent.jsonl",
    "prompt_id": PROMPT_1,
}


def build(event: str, key_set: str | None = None, **over: object) -> dict[str, object]:
    """Return a payload with exactly the observed keys for ``key_set`` (default: the event)."""
    payload: dict[str, object] = {
        n: _DEFAULTS[n] for n in KEY_SETS[key_set or event] if n in _DEFAULTS
    }
    payload["hook_event_name"] = event
    payload.update(over)
    return payload


def permission_request(**over: object) -> dict[str, object]:
    """Observed PermissionRequest (no agent_id, no tool_use_id)."""
    return build("PermissionRequest", **over)


def notification(**over: object) -> dict[str, object]:
    """Observed Notification(permission_prompt)."""
    return build("Notification", **over)


def pre_tool_use(**over: object) -> dict[str, object]:
    """Observed PreToolUse for AskUserQuestion."""
    base: dict[str, object] = {
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [{"question": "Which database?"}]},
    }
    return build("PreToolUse", **{**base, **over})


def user_prompt_submit(**over: object) -> dict[str, object]:
    """Observed UserPromptSubmit (carries the NEW turn's prompt_id)."""
    return build("UserPromptSubmit", **over)


def stop(**over: object) -> dict[str, object]:
    """Observed Stop."""
    return build("Stop", **over)


def stop_minimal(**over: object) -> dict[str, object]:
    """Observed Stop that carried only hook_event_name and session_id."""
    return build("Stop", "StopMinimal", **over)


def subagent_stop(**over: object) -> dict[str, object]:
    """Observed SubagentStop (agent_id is a+16 hex)."""
    return build("SubagentStop", **over)


def provisional_subagent_permission_request(**over: object) -> dict[str, object]:
    """UNOBSERVED: a PermissionRequest that carries agent_id."""
    return permission_request(**{"agent_id": AGENT, **over})


def session_end(**over: object) -> dict[str, object]:
    """UNOBSERVED shape of SessionEnd (session_id and event name only)."""
    return {"hook_event_name": "SessionEnd", "session_id": SESSION, **over}
