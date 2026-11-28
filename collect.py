"""Decide which stored entries are still waiting on the owner (the staleness rules).

Why: click-approvals fire no hook, so an entry can outlive its prompt. We drop an entry when its
process is dead, the session is archived, it is over 12 h old, or the transcript shows the prompt
was answered. Anything we cannot prove keeps the entry (a stale row beats a missed prompt).
Stdlib only; every failure degrades to "keep", never an exception.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import attention_common as common
from metadata import MetadataIndex, SessionMeta

# Owner decision 2026-11-24: an unanswered prompt stays listed for a week, whether a hook or the
# start-up backfill found it. BACKFILL_MAX_AGE_S equals backfill.WINDOW_S.
MAX_AGE_S = 7 * 24 * 3600
BACKFILL_MAX_AGE_S = 7 * 24 * 3600
MAX_ENTRIES = 50
TAIL_BLOCK = 64 * 1024
TAIL_CAP = 2 * 1024 * 1024  # a big tool_result can push the tool_use out of one block
TAIL_MARGIN_S = 60.0  # read back to a line this much older than the prompt
MATCH_SKEW_S = 5.0  # hook ``ts`` and transcript timestamps come from different clocks
ID_RE = re.compile(
    r"(?:[0-9a-f-]{36}|h[0-9a-f]{32})(?:\.(?:[0-9a-f]{8,64}|h[0-9a-f]{32}))?"
)

Record = dict[str, object]
Probe = Callable[[int], "common.ProcessInfo | None"]


@dataclass(frozen=True)
class Item:
    """One entry that is still waiting, with its file key and optional metadata."""

    id: str
    entry: common.Entry
    meta: SessionMeta | None


def _epoch(value: object) -> float | None:
    """Return epoch seconds for an ISO timestamp string, else None."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _parse(line: bytes) -> Record | None:
    """Return the JSON object on a transcript line or None."""
    if not line.startswith(b"{"):
        return None
    try:
        data = json.loads(line.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def read_tail(path: Path, oldest_wanted: float) -> list[Record]:
    """Read ``path`` backwards in 64 KB blocks until a line older than ``oldest_wanted`` (<= 2 MB).

    Returns parsed records oldest first. The partial first line of a block is dropped.
    """
    with path.open("rb") as fh:
        pos = fh.seek(0, os.SEEK_END)
        buf = b""
        read = 0
        while True:
            step = min(TAIL_BLOCK, pos)
            pos -= step
            fh.seek(pos)
            buf = fh.read(step) + buf
            read += step
            lines = buf.split(b"\n")
            if pos > 0:
                lines = lines[1:]  # first line may be cut mid-way
            if pos == 0 or read >= TAIL_CAP:
                break
            first = next(
                (r for r in map(_parse, lines) if r and r.get("timestamp")), None
            )
            first_ts = _epoch(first.get("timestamp")) if first else None
            if first_ts is not None and first_ts < oldest_wanted:
                break
    return [r for r in map(_parse, lines) if r is not None]


def _blocks(record: Record) -> list[dict[str, object]]:
    """Return the content blocks of a transcript record (empty for plain-string content)."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return (
        [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    )


def prompt_answered(
    records: list[Record], entry: common.Entry, main_thread_only: bool
) -> bool:
    """Return True when the transcript proves the prompt of ``entry`` was answered.

    The tool_use line is written before PermissionRequest fires, so the match is the newest
    ``tool_use`` of the entry's tool at or before ``ts`` plus a small skew (or the stored
    ``tool_use_id``). It is resolved by its own ``tool_result`` or by a newer assistant line;
    a parallel tool's result alone never resolves it.
    """
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)):
        return False
    wanted_id = entry.get("tool_use_id")
    wanted_id = wanted_id if isinstance(wanted_id, str) and wanted_id else None
    tool = entry.get("tool_name")
    if wanted_id is None and not isinstance(tool, str):
        return False
    target: str | None = wanted_id
    if target is None:
        for record in records:
            when = _epoch(record.get("timestamp"))
            if record.get("type") != "assistant" or when is None:
                continue
            # Lower bound too: an older, already-resolved tool_use of the same name must not match.
            if not ts - TAIL_MARGIN_S <= when <= ts + MATCH_SKEW_S:
                continue
            for block in _blocks(record):
                if block.get("type") == "tool_use" and block.get("name") == tool:
                    found = block.get("id")
                    target = found if isinstance(found, str) else target
        if target is None:
            return False  # tool_use not in the tail: cannot prove anything
    siblings = _sibling_ids(records, target)
    for record in records:
        kind = record.get("type")
        if kind == "user":
            for block in _blocks(record):
                if (
                    block.get("type") == "tool_result"
                    and block.get("tool_use_id") == target
                ):
                    return True
        elif kind == "assistant":
            when = _epoch(record.get("timestamp"))
            if (
                when is not None
                and when > ts
                and not (main_thread_only and record.get("isSidechain") is True)
                and not any(b.get("id") == target for b in _blocks(record))
                and not (_message_ids(record) & siblings)
            ):
                return True
    return False


def _message_ids(record: Record) -> set[str]:
    """Return the ``message.id`` and ``requestId`` of a record (they group one model reply)."""
    message = record.get("message")
    found = [
        message.get("id") if isinstance(message, dict) else None,
        record.get("requestId"),
    ]
    return {v for v in found if isinstance(v, str) and v}


def _sibling_ids(records: list[Record], target: str) -> set[str]:
    """Return the reply ids of the line holding ``target``.

    Parallel tool_use blocks of one reply are separate lines that can be stamped seconds after
    ``ts``; they are not a newer turn and must not resolve a prompt parked on a sibling.
    """
    for record in records:
        if record.get("type") == "assistant" and any(
            b.get("type") == "tool_use" and b.get("id") == target
            for b in _blocks(record)
        ):
            return _message_ids(record)
    return set()


_verdicts: dict[tuple[str, int, int, float, str], bool] = {}
_verdicts_lock = threading.Lock()
_VERDICTS_MAX = 256


def transcript_says_answered(entry: common.Entry) -> bool:
    """Return True when the entry's transcript proves it was answered; unreadable keeps it.

    The verdict is cached by (path, size, mtime, ts, tool_use_id): a poll over unchanged files
    must not re-read up to 2 MB per entry. Any append changes size or mtime and so the key.
    """
    if entry.get("backfill") is True:
        return _reply_follows(entry)
    agent_path = entry.get("agent_transcript_path")
    path_text = agent_path if isinstance(agent_path, str) and agent_path else None
    path_text = path_text or entry.get("transcript_path")
    ts = entry.get("ts")
    if not isinstance(path_text, str) or not isinstance(ts, (int, float)):
        return False
    path = Path(path_text)
    try:
        stat = path.stat()
        key = (
            path_text,
            stat.st_size,
            stat.st_mtime_ns,
            float(ts),
            str(entry.get("tool_use_id") or entry.get("tool_name")),
        )
        with _verdicts_lock:
            if key in _verdicts:
                return _verdicts[key]
        records = read_tail(path, ts - TAIL_MARGIN_S)
    except OSError:
        return False
    verdict = prompt_answered(records, entry, main_thread_only=agent_path is None)
    with _verdicts_lock:
        if len(_verdicts) >= _VERDICTS_MAX:
            _verdicts.clear()
        _verdicts[key] = verdict
    return verdict


def _reply_follows(entry: common.Entry) -> bool:
    """Return True when the owner replied after a backfilled question (no hook will clear it)."""
    path_text, ts = entry.get("transcript_path"), entry.get("ts")
    if not isinstance(path_text, str) or not isinstance(ts, (int, float)):
        return False
    wanted = entry.get("tool_use_id")
    try:
        records = read_tail(Path(path_text), ts)
    except OSError:
        return False
    for record in records:
        when = _epoch(record.get("timestamp"))
        if record.get("type") != "user" or when is None or when <= ts:
            continue
        blocks = _blocks(record)
        if not (blocks and all(b.get("type") == "tool_result" for b in blocks)):
            return True
        # A pending tool (long build, permission, question) is answered by its own result.
        if wanted and any(b.get("tool_use_id") == wanted for b in blocks):
            return True
    return False


def _alive(entry: common.Entry, probe: Probe) -> bool:
    """Return True unless ``pid`` is an int and that exact process is gone (null pid = unknown)."""
    pid = entry.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return True
    return common.pid_alive(pid, entry.get("pid_created"), entry.get("image"), probe)


def load_keyed(data_dir: Path) -> list[tuple[str, common.Entry]]:
    """Return (file key, entry) for every readable v1 entry whose file name passes ``ID_RE``."""
    folder = common.entries_dir(data_dir)
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        return []
    out: list[tuple[str, common.Entry]] = []
    for name in names:
        key = name[: -len(".json")]
        entry = common.read_entry(folder / name) if ID_RE.fullmatch(key) else None
        if entry is not None:
            out.append((key, entry))
    return out


def collect_items(
    data_dir: Path,
    meta: MetadataIndex,
    now: float,
    probe: Probe = common.process_info,
    answered: Callable[[common.Entry], bool] | None = transcript_says_answered,
) -> list[Item]:
    """Return the entries still waiting, oldest first; never raises.

    ``answered=None`` skips the transcript check (cheap rules only), used to look an id up.
    """
    items: list[Item] = []
    for key, entry in load_keyed(data_dir):
        try:
            ts = entry.get("ts")
            limit = BACKFILL_MAX_AGE_S if entry.get("backfill") is True else MAX_AGE_S
            if not isinstance(ts, (int, float)) or now - ts > limit:
                continue
            if not _alive(entry, probe):
                continue
            found = meta.lookup(entry.get("session_id"))
            if found is not None and found.archived:
                continue
            if answered is not None and answered(entry):
                continue
            items.append(Item(key, entry, found))
        except Exception:  # noqa: BLE001  one bad entry must not hide the others
            continue
    items.sort(key=lambda i: float(i.entry.get("ts") or 0))
    return items
