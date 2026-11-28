"""Toolkit-free logic for the native window: view model, chime rule, polling worker.

Why: everything the Tk window shows or decides (what a card says, when to chime, what "stale"
means, which command to copy) is plain data work that must be testable on any OS, so it lives
here with no tkinter, winreg or ctypes import. The worker thread only reads ``Board.listing()``
(the one place that redacts and applies ``can_open``); the UI thread drains its queue. Stdlib only.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import attention_common as common
import collect
import metadata

POLL_S = 2.0
STALE_TICKS = 3  # a worker silent for this many polls is treated as stuck
RAISE_FLAG = "raise.flag"
KIND_LABELS = {"permission": "Permission", "question": "Question", "plan": "Plan"}
PRODUCT = "InLoop"  # one word, capital L: a human in the loop
EMPTY_TEXT = "Nothing in the loop right now."
KIND_SPACING = "\u200a"  # hair space: Tk has no letter-spacing option
RESUME_NOTE = (
    "Resuming a session the desktop app has open puts two processes on one transcript."
)
COPY_TIP = f"Copy the terminal command that resumes this session. {RESUME_NOTE}"


@dataclass(frozen=True)
class Card:
    """Everything one card displays; equality decides whether it is re-rendered."""

    id: str
    kind: str
    message: str
    project: str
    branch: str
    title: str
    can_open: bool
    ts: float
    age_s: int

    @property
    def kind_label(self) -> str:
        """Return the chip text for the kind."""
        return KIND_LABELS.get(self.kind, "Prompt")

    @property
    def kind_caption(self) -> str:
        """Return the small upper-case, letter-spaced kind label shown above the message."""
        return KIND_SPACING.join(self.kind_label.upper())

    @property
    def display(self) -> tuple[object, ...]:
        """Return the fields whose change forces a widget update (age excluded: it ticks)."""
        return (
            self.kind,
            self.message,
            self.project,
            self.branch,
            self.title,
            self.can_open,
        )


@dataclass(frozen=True)
class Snapshot:
    """One poll result handed from the worker to the UI thread."""

    cards: tuple[Card, ...]
    more: int
    stale: bool
    loading: bool
    sent_at: float


def _text(value: object) -> str:
    """Return ``value`` when it is a string, else an empty string."""
    return value if isinstance(value, str) else ""


def parse_listing(listing: dict[str, object]) -> tuple[tuple[Card, ...], int]:
    """Turn a ``Board.listing()`` dict into cards plus the ``more`` count; bad rows are skipped."""
    cards: list[Card] = []
    rows = listing.get("entries")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        ts = row.get("ts")
        age = row.get("age_s")
        cards.append(
            Card(
                id=row["id"],
                kind=_text(row.get("kind")),
                message=_text(row.get("message")),
                project=_text(row.get("project")),
                branch=_text(row.get("branch")),
                title=_text(row.get("title")),
                can_open=row.get("can_open") is True,
                ts=float(ts) if isinstance(ts, (int, float)) else 0.0,
                age_s=int(age) if isinstance(age, (int, float)) else 0,
            )
        )
    more = listing.get("more")
    return tuple(cards), more if isinstance(more, int) and more > 0 else 0


def age_text(age_s: int) -> str:
    """Return a short age such as ``just now``, ``5 min ago`` or ``2 h ago``."""
    if age_s < 60:
        return "just now"
    if age_s < 3600:
        return f"{age_s // 60} min ago"
    return f"{age_s // 3600} h ago"


def window_title(count: int) -> str:
    """Return ``(N) InLoop`` when something waits, else ``InLoop``."""
    return f"({count}) {PRODUCT}" if count > 0 else PRODUCT


def announcement(count: int, newest: Card | None) -> str:
    """Return the screen-reader line: ``N in the loop. New <kind> in <project>``."""
    line = f"{count} in the loop."
    if newest is not None:
        kind = newest.kind_label.lower()
        line += f" New {kind} in {newest.project}" if newest.project else f" New {kind}"
    return line


def resume_command(cwd: object, session_id: object) -> str | None:
    """Return ``cd "<cwd>" && claude --resume <uuid>`` or None when either part is unusable.

    ``session_id`` is the hook's session id from the local entry, never the item id (a subagent
    key is ``<sid>.<agent>`` and has nothing to resume). Quotes in ``cwd`` are refused so the
    pasted line cannot be bent into another command.
    """
    if not isinstance(session_id, str) or not metadata.CLI_ID_RE.fullmatch(session_id):
        return None
    if not isinstance(cwd, str) or not cwd.strip() or '"' in cwd or "\n" in cwd:
        return None
    return f'cd "{cwd.strip()}" && claude --resume {session_id}'


def resume_for_item(data_dir: Path, item_id: str) -> str | None:
    """Return the resume command for a main-turn item by reading its local entry file."""
    if not collect.ID_RE.fullmatch(item_id) or "." in item_id:
        return None  # subagent keys have no resume command
    entry = common.read_entry(common.entries_dir(data_dir) / f"{item_id}.json")
    if entry is None:
        return None
    return resume_command(entry.get("cwd"), entry.get("session_id"))


class ChimeTracker:
    """Decide when a snapshot holds a genuinely new prompt.

    The first successful listing is the baseline (no chime for what was already waiting). After
    that a card chimes when its ``(id, ts)`` was never seen, so a follow-up on the same session
    (new ts) chimes but a title or can_open change does not.
    """

    def __init__(self) -> None:
        """Start without a baseline."""
        self._seen: set[tuple[str, float]] = set()
        self._baseline = False

    def update(self, cards: tuple[Card, ...]) -> bool:
        """Record ``cards`` and return True when any is new since the baseline."""
        keys = {(c.id, c.ts) for c in cards}
        fresh = keys - self._seen
        self._seen |= keys
        was_baseline = self._baseline
        self._baseline = True
        return was_baseline and bool(fresh)


def changed_ids(
    old: dict[str, Card], new: tuple[Card, ...]
) -> tuple[list[str], list[str]]:
    """Return (ids to create or re-render, ids to remove) going from ``old`` to ``new``."""
    redraw = [c.id for c in new if c.id not in old or old[c.id].display != c.display]
    gone = [i for i in old if i not in {c.id for c in new}]
    return redraw, gone


@dataclass(frozen=True)
class Command:
    """A user action for the worker: ``dismiss`` or ``open`` one item."""

    action: str
    item_id: str


@dataclass(frozen=True)
class Notice:
    """A one-line outcome shown to the user (for example an Open that did not work)."""

    text: str


@dataclass
class Worker:
    """Poll a board on a daemon thread; the UI thread only reads ``out`` and ``commands``.

    Thread-safety: only the worker touches ``listing``, ``dismiss`` and ``open_``; the UI puts
    ``Command`` objects on ``commands`` and drains ``out``. ``heartbeat`` is a float written by
    the worker and read by the UI (an atomic attribute store).
    """

    listing: Callable[[], dict[str, object]]
    warmed: Callable[[], bool]
    dismiss: Callable[[str], bool]
    open_: Callable[[str], bool]
    clock: Callable[[], float] = time.time
    on_error: Callable[[str, BaseException], None] | None = (
        None  # (event, error): type and line only
    )
    interval: float = POLL_S
    out: queue.Queue[Snapshot | Notice] = field(default_factory=queue.Queue)
    commands: queue.Queue[Command | None] = field(default_factory=queue.Queue)
    heartbeat: float = 0.0
    last_good: tuple[tuple[Card, ...], int] | None = None
    _thread: threading.Thread | None = None

    def _report(self, event: str, exc: BaseException) -> None:
        """Log a swallowed worker error (the logger itself must never raise into the worker)."""
        if self.on_error is None:
            return
        try:
            self.on_error(event, exc)
        except Exception:  # noqa: BLE001  logging is best effort
            pass

    def tick(self) -> None:
        """Poll once; any failure marks the last good list stale instead of inventing one."""
        self.heartbeat = self.clock()
        try:
            cards, more = parse_listing(self.listing())
            loading = not self.warmed()
            self.last_good = (cards, more)
            self.out.put(Snapshot(cards, more, False, loading, self.clock()))
        except Exception as exc:  # noqa: BLE001  one bad tick must not end the worker
            self._report("board-tk-poll", exc)
            cards, more = self.last_good or ((), 0)
            self.out.put(Snapshot(cards, more, True, False, self.clock()))

    def handle(self, command: Command) -> None:
        """Run one user command, then refresh at once; an Open that fails posts a notice."""
        try:
            ok = (self.dismiss if command.action == "dismiss" else self.open_)(
                command.item_id
            )
            if command.action == "open" and not ok:
                self.out.put(Notice("Could not open that session; copy the command."))
        except (
            Exception
        ) as exc:  # noqa: BLE001  keep the worker alive; the next tick shows truth
            self._report("board-tk-command", exc)
            self.out.put(Notice("That action failed."))
        self.tick()

    def run(self) -> None:
        """Loop: wait up to ``interval`` for a command, then poll; ``None`` stops the worker."""
        while True:
            try:
                command = self.commands.get(timeout=self.interval)
            except queue.Empty:
                self.tick()
                continue
            if command is None:
                return
            self.handle(command)

    def start(self) -> None:
        """Start the daemon thread."""
        self._thread = threading.Thread(target=self.run, daemon=True, name="board-poll")
        self._thread.start()

    def stop(self) -> None:
        """Ask the loop to end."""
        self.commands.put(None)

    def is_stale(self, snapshot: Snapshot | None) -> bool:
        """Return True when the snapshot is stale or the worker has gone quiet."""
        if snapshot is None:
            return False
        quiet = (
            self.heartbeat
            and self.clock() - self.heartbeat > STALE_TICKS * self.interval
        )
        return snapshot.stale or bool(quiet)


def consume_raise_flag(data_dir: Path) -> bool:
    """Return True (and delete the file) when a second launch asked this window to come forward."""
    flag = data_dir / RAISE_FLAG
    try:
        flag.unlink()
    except OSError:
        return False
    return True


def request_raise(data_dir: Path) -> None:
    """Touch the raise flag so the running window lifts itself."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / RAISE_FLAG).touch()
    except OSError:
        pass
