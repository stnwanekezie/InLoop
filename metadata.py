"""Optional enrichment from the desktop app's own session files (title, scheduled, archived).

Why: hook data alone says nothing about a session's title or whether the owner archived it, and
the open link needs the app's ``local_<uuid>`` id. The format is unstable and undocumented, so
every failure here means "no metadata", never an error. Only a fixed whitelist of keys is read;
tokens, account ids, emails and message content are never touched. Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import attention_common as common

META_ENV = "CLAUDE_ATTENTION_META_DIR"
RESCAN_S = (
    10.0  # new session files are rare; a directory walk per poll would be wasteful
)
MAX_FILE_BYTES = 1024 * 1024  # real files reach ~134 KB; anything over 1 MB is not ours
TITLE_MAX = 200
SESSION_FILE_RE = re.compile(r"local_[0-9a-f-]{36}")
CLI_ID_RE = re.compile(r"[0-9a-f-]{36}")
OPEN_URL_PREFIX = "claude://claude.ai/epitaxy/"
OPEN_URL_RE = re.compile(r"claude://claude\.ai/epitaxy/local_[0-9a-f-]{36}")


@dataclass(frozen=True)
class SessionMeta:
    """Whitelisted facts about one desktop session file."""

    path: Path
    mtime_ns: int
    session_id: str
    title: str | None
    cwd: str | None
    scheduled: bool
    archived: bool
    cli_id: str | None = (
        None  # the current Claude Code session id (names the transcript)
    )

    @property
    def open_url(self) -> str:
        """Return the deep link built from the validated ``sessionId`` (never from client input)."""
        return OPEN_URL_PREFIX + self.session_id


def default_root() -> Path | None:
    """Return the ``claude-code-sessions`` folder: the env override, else the first one found."""
    override = os.environ.get(META_ENV)
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    base = Path(local) / "Claude-Data"
    try:
        for child in sorted(base.iterdir()):
            candidate = child / "claude-code-sessions"
            if candidate.is_dir():
                return candidate
    except OSError:
        return None
    return None


def parse_file(path: Path, mtime_ns: int) -> tuple[SessionMeta, list[str]] | None:
    """Return (meta, every cli session id it covers) or None when the file is unusable."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    session_id = data.get("sessionId")
    # The link is built from this field, so it must be well formed and equal the filename.
    if (
        not isinstance(session_id, str)
        or not SESSION_FILE_RE.fullmatch(session_id)
        or session_id != path.stem
    ):
        return None
    cli_ids: list[str] = []
    current = data.get("cliSessionId")
    prior = data.get("priorCliSessionIds")  # resumed sessions carry several ids
    for value in [current, *(prior if isinstance(prior, list) else [])]:
        if isinstance(value, str) and CLI_ID_RE.fullmatch(value):
            cli_ids.append(value)
    title = data.get("title")
    cwd = data.get("cwd")
    task = data.get("scheduledTaskId")
    meta = SessionMeta(
        path=path,
        mtime_ns=mtime_ns,
        session_id=session_id,
        title=common.redact(title, TITLE_MAX) or None,
        cwd=cwd if isinstance(cwd, str) and cwd else None,
        # Unverified: most files carry a non-empty value, so this label may over-report.
        scheduled=isinstance(task, str) and bool(task),
        archived=data.get("isArchived") is True,
        cli_id=cli_ids[0] if isinstance(current, str) and cli_ids else None,
    )
    return meta, cli_ids


class MetadataIndex:
    """Map hook session ids to desktop session files; thread-safe, tolerant of any failure.

    The directory scan can take tens of seconds on a real profile (about 1500 files), so it
    never runs under the lock a request needs: ``background=True`` (the server) scans in a
    daemon thread and lookups answer from whatever is indexed so far (nothing, until warm).
    """

    def __init__(
        self,
        root: Path | None,
        clock: Callable[[], float] = time.monotonic,
        background: bool = False,
    ) -> None:
        """Create an index over ``root`` (None disables enrichment)."""
        self._root = root
        self._clock = clock
        self._background = background
        self._lock = threading.Lock()
        self._by_cli: dict[str, Path] = {}
        self._metas: dict[Path, SessionMeta] = {}
        self._mtimes: dict[Path, int] = {}
        self._last_scan: float | None = None
        self._scanning = False
        self._first_scan_done = False

    def _walk(self) -> tuple[dict[Path, int], bool]:
        """Return ({file: mtime}, complete) for ``<root>/*/*/local_*.json``; no lock held."""
        seen: dict[Path, int] = {}
        try:
            for outer in os.scandir(self._root):
                if not outer.is_dir():
                    continue
                for inner in os.scandir(outer.path):
                    if not inner.is_dir():
                        continue
                    for item in os.scandir(inner.path):
                        if item.name.startswith("local_") and item.name.endswith(
                            ".json"
                        ):
                            seen[Path(item.path)] = item.stat().st_mtime_ns
        except OSError:
            return seen, False
        return seen, True

    def _scan_job(self) -> None:
        """Index new or changed files; parsing happens outside the lock."""
        try:
            seen, complete = self._walk()
            with self._lock:
                # A partial walk must not make unseen files look deleted.
                if complete:
                    for path in [p for p in self._mtimes if p not in seen]:
                        self._forget(path)
                changed = [p for p, m in seen.items() if self._mtimes.get(p) != m]
            for path in changed:
                parsed = parse_file(path, seen[path])
                with self._lock:
                    self._apply(path, seen[path], parsed)
        finally:
            with self._lock:
                self._scanning = False
                self._first_scan_done = True

    @property
    def warmed(self) -> bool:
        """Return True once the first scan has finished (or there is nothing to scan).

        Why latched: later 10 s rescans also set ``_scanning``, and reading that here made the
        window flash "Loading session details" on every rescan. Rescans refresh quietly.
        """
        if self._root is None:
            return True
        with self._lock:
            return self._first_scan_done

    def warm(self) -> None:
        """Start the first scan now (call at start-up so the first poll is not cold)."""
        self._kick(force=True)

    def refresh(self) -> None:
        """Start a rescan when one is due, so sessions created after start-up become visible.

        ``lookup`` only rescans while some card exists; the periodic backfill has none to rely on.
        """
        self._kick()

    def _kick(self, force: bool = False) -> None:
        """Start a scan when one is due and none is running."""
        with self._lock:
            now = self._clock()
            due = force or self._last_scan is None or now - self._last_scan >= RESCAN_S
            if self._scanning or not due:
                return
            self._last_scan = now
            self._scanning = True
        if self._background:
            threading.Thread(target=self._scan_job, daemon=True).start()
        else:
            self._scan_job()

    def _forget(self, path: Path) -> None:
        """Drop a file and every id that pointed at it."""
        self._mtimes.pop(path, None)
        self._metas.pop(path, None)
        for key in [k for k, v in self._by_cli.items() if v == path]:
            del self._by_cli[key]

    def _apply(
        self,
        path: Path,
        mtime: int,
        parsed: tuple[SessionMeta, list[str]] | None,
    ) -> None:
        """Store a parse result for ``path`` (lock held)."""
        self._forget(path)
        self._mtimes[path] = mtime
        if parsed is None:
            return
        meta, cli_ids = parsed
        self._metas[path] = meta
        for cli_id in cli_ids:
            self._by_cli[cli_id] = path

    def live_sessions(self) -> list[SessionMeta]:
        """Return every indexed, non-archived session that has a current cli id."""
        with self._lock:
            return [m for m in self._metas.values() if m.cli_id and not m.archived]

    def lookup(self, session_id: object) -> SessionMeta | None:
        """Return the metadata for a hook ``session_id``, re-statting its file every call."""
        if self._root is None or not isinstance(session_id, str):
            return None
        self._kick()
        with self._lock:
            path = self._by_cli.get(session_id)
            if path is None:
                return None
            try:
                mtime = path.stat().st_mtime_ns
            except OSError:
                self._forget(path)
                return None
            if self._mtimes.get(path) != mtime:
                # One small file; catches an isArchived flip between scans.
                self._apply(path, mtime, parse_file(path, mtime))
            return self._metas.get(self._by_cli.get(session_id, path))


def open_url_for(meta: SessionMeta | None) -> str | None:
    """Return the validated deep link for ``meta`` or None."""
    if meta is None or meta.archived:
        return None
    url = meta.open_url
    return url if OPEN_URL_RE.fullmatch(url) else None
