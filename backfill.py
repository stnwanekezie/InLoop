"""Backfill: flag sessions that stopped waiting on the owner before the hooks could see it.

Why: entries come from hook events, so a prompt raised while InLoop was closed, before the
hooks were (re)installed, or in a session where hooks never fire (possibly scheduled tasks) never
became an entry. At start-up, and then every ``RESCAN_S`` on recently changed transcripts, this reads the tail of each recent
session's transcript and writes the entry the hooks would have written for the first of:
a final ``tool_use`` with no result (``AskUserQuestion`` question, ``ExitPlanMode`` plan, any
other tool a permission prompt once the transcript has been idle ``PERMISSION_IDLE_S``), or a
last turn of prose ending in a question with no reply after it. Read-only on transcripts.
A ledger records what was already offered so a dismissed card is not resurrected on the next
start. Stdlib only; every failure means "no entry", never an exception.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import attention_common as common
import collect
from metadata import MetadataIndex, SessionMeta

WINDOW_S = 7 * 24 * 3600  # owner decision 2026-11-24: look back a week
# A tool with no result yet is blocked on a permission prompt or is still running; only a
# transcript idle this long is treated as the former (a long build must not become a card).
PERMISSION_IDLE_S = 10 * 60
RESCAN_S = 45  # how often the window rescans after the start-up pass
# A rescan only reads transcripts touched this recently: long enough for the idle-permission
# rule (``PERMISSION_IDLE_S``) to fire, short enough that 1500 old sessions are not re-read.
RECENT_S = PERMISSION_IDLE_S + 20 * 60
LEDGER = "backfilled.json"
LEDGER_MAX = 500
TAIL_BYTES = 256 * 1024  # the last turn is a few KB; a big tool_result can precede it


def transcript_roots() -> list[Path]:
    """Return the ``projects/<slug>`` folders of the Claude Code config dir."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    root = (Path(base) if base else Path.home() / ".claude") / "projects"
    try:
        return [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []


def _last_turn(path: Path) -> tuple[str, float] | None:
    """Return (closing text, its timestamp) when the transcript ends on assistant prose.

    The closing run is the assistant lines after the last user line (a reply or a tool result:
    earlier tool calls in the turn are finished). A tool_use inside the run means the turn is
    mid-flight or blocked on a tool prompt, which is the hook's business.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return None
    lines = raw.split(b"\n")[1 if size > TAIL_BYTES else 0 :]
    texts: list[str] = []
    stamp: float | None = None
    for record in reversed([r for r in map(collect._parse, lines) if r]):
        kind = record.get("type")
        if kind not in ("user", "assistant") or record.get("isSidechain") is True:
            continue
        blocks = collect._blocks(record)
        if kind == "user":
            break  # a reply or a tool result: the assistant lines after it are the closing run
        if any(b.get("type") == "tool_use" for b in blocks):
            return None
        for block in reversed(blocks):
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
        when = collect._epoch(record.get("timestamp"))
        stamp = when if stamp is None else stamp
    if not texts or stamp is None:
        return None
    return "\n\n".join(reversed(texts)), stamp


def _pending_tool(path: Path) -> tuple[str, object, str, float] | None:
    """Return (tool name, input, tool_use id, timestamp) of a final tool_use with no result.

    Only the very last main-thread record counts: any later line (a result, a reply, more
    assistant text) means the tool was answered or the turn moved on.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return None
    lines = raw.split(b"\n")[1 if size > TAIL_BYTES else 0 :]
    for record in reversed([r for r in map(collect._parse, lines) if r]):
        if record.get("type") not in ("user", "assistant") or (
            record.get("isSidechain") is True
        ):
            continue
        if record.get("type") != "assistant":
            return None
        uses = [b for b in collect._blocks(record) if b.get("type") == "tool_use"]
        when = collect._epoch(record.get("timestamp"))
        if not uses or when is None:
            return None
        last = uses[-1]
        name, ident = last.get("name"), last.get("id")
        if not isinstance(name, str) or not isinstance(ident, str):
            return None
        return name, last.get("input"), ident, when
    return None


def _ledger(data_dir: Path) -> dict[str, float]:
    """Return {cli id: timestamp already offered}; unreadable means empty."""
    try:
        data = json.loads((data_dir / LEDGER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (
        {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}
        if isinstance(data, dict)
        else {}
    )


def _find_transcript(roots: list[Path], meta: SessionMeta) -> Path | None:
    """Return the transcript file of ``meta`` under any project folder, if there is one."""
    for root in roots:
        candidate = root / f"{meta.cli_id}.jsonl"
        if candidate.is_file():
            return candidate
    return None


def _recent_transcripts(roots: list[Path], now: float) -> dict[str, Path]:
    """Return {cli id: transcript} for files changed within ``RECENT_S`` (one cheap directory pass)."""
    found: dict[str, Path] = {}
    for root in roots:
        try:
            with os.scandir(root) as entries:
                for item in entries:
                    try:
                        recent = now - item.stat().st_mtime <= RECENT_S
                    except OSError:  # deleted between listing and stat
                        continue
                    if item.name.endswith(".jsonl") and recent:
                        found[item.name[: -len(".jsonl")]] = Path(item.path)
        except OSError:
            continue
    return found


def _is_waiting(
    pending: tuple[str, object, str, float], path: Path, now: float
) -> bool:
    """Return True when the final tool_use is in the window and surely waits on the owner."""
    name, _, _, when = pending
    if now - when > WINDOW_S:
        return False
    if name in ("AskUserQuestion", "ExitPlanMode"):
        return True
    try:
        return now - path.stat().st_mtime >= PERMISSION_IDLE_S
    except OSError:
        return False


def _locate(
    index: MetadataIndex,
    roots: list[Path],
    recent: dict[str, Path] | None,
    now: float,
) -> list[tuple[SessionMeta, Path, float]]:
    """Return (session, transcript, mtime) for every live session whose transcript is in range."""
    found: list[tuple[SessionMeta, Path, float]] = []
    for meta in index.live_sessions():
        path = (
            recent.get(meta.cli_id or "")
            if recent is not None
            else _find_transcript(roots, meta)
        )
        try:
            mtime = path.stat().st_mtime if path else None
        except OSError:
            continue
        if path is not None and mtime is not None and now - mtime <= WINDOW_S:
            found.append((meta, path, mtime))
    return found


def _task_key(meta: SessionMeta) -> tuple[str, str] | None:
    """Return what makes runs of one task alike (same title, same folder), else None.

    Why: a scheduled task starts a fresh session every run, each ending in a similar report, so
    only the newest run's report can still be waiting on the owner.
    """
    if not meta.title:
        return None
    return (meta.title, meta.cwd or "")


def _latest_by_task(
    located: list[tuple[SessionMeta, Path, float]],
) -> dict[tuple[str, str] | None, float]:
    """Return the newest transcript time of each task."""
    latest: dict[tuple[str, str] | None, float] = {}
    for meta, _, mtime in located:
        key = _task_key(meta)
        if key is not None:
            latest[key] = max(latest.get(key, 0.0), mtime)
    return latest


def run(
    index: MetadataIndex,
    data_dir: Path,
    now: float | None = None,
    recent_only: bool = False,
) -> int:
    """Create a question entry for each recent session that ended on an unanswered question.

    ``recent_only`` (the periodic rescan) looks only at transcripts changed in the last
    ``RECENT_S``; the start-up pass looks back the whole ``WINDOW_S``.
    """
    now = time.time() if now is None else now
    created = 0
    dirty = False
    try:
        roots = transcript_roots()
        ledger = _ledger(data_dir)
        recent = _recent_transcripts(roots, now) if recent_only else None
        located = _locate(index, roots, recent, now)
        latest = _latest_by_task(located)
        for meta, path, mtime in located:
            try:
                pending = _pending_tool(path)
                if pending is not None and not _is_waiting(pending, path, now):
                    continue
                turn = None if pending else _last_turn(path)
                question = common.find_waiting(turn[0]) if turn else None
                if pending is None and (
                    turn is None or question is None or now - turn[1] > WINDOW_S
                ):
                    continue
                if pending is None and latest.get(_task_key(meta), mtime) > mtime:
                    continue  # a newer run of the same task replaces this one's report
                stamp = pending[3] if pending else turn[1]  # type: ignore[index]
                key = common.entry_key(meta.cli_id)
                target = common.entries_dir(data_dir) / f"{key}.json"
                if ledger.get(key, 0.0) >= stamp:
                    continue
                tool = pending[0] if pending else None
                entry: dict[str, object] = {
                    "v": common.SCHEMA_VERSION,
                    "session_id": common.safe_id(meta.cli_id),
                    "agent_id": None,
                    "kind": str(
                        common.kind_for_tool(tool) if tool else common.Kind.QUESTION
                    ),
                    "message": (
                        common.describe_tool(tool, pending[1]) if pending else question
                    ),
                    "cwd": meta.cwd,
                    "branch": common.git_branch(meta.cwd),
                    "ts": stamp,
                    "updated": stamp,
                    "pid": None,
                    "pid_created": None,
                    "image": None,
                    "transcript_path": str(path),
                    "prompt_id": None,
                    "backfill": True,
                }
                if pending:
                    entry["tool_name"], entry["tool_use_id"] = pending[0], pending[2]
                with common.state_lock(data_dir):
                    if target.exists():
                        # A hook already wrote it. Remember that, so a Dismiss (which deletes
                        # the file) is not undone by the next rescan.
                        ledger[key] = stamp
                        dirty = True
                        continue
                    common.atomic_write(target, json.dumps(entry, ensure_ascii=False))
                    ledger[key] = stamp
                    dirty = True
                    created += 1
            except (
                Exception
            ) as exc:  # noqa: BLE001  one bad session must not stop the rest
                common.log_error(data_dir, "backfill-session", exc)
        if dirty:
            kept = dict(sorted(ledger.items(), key=lambda kv: kv[1])[-LEDGER_MAX:])
            common.atomic_write(data_dir / LEDGER, json.dumps(kept))
    except Exception as exc:  # noqa: BLE001  start-up must never fail on this
        common.log_error(data_dir, "backfill", exc)
    return created
