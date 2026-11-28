"""Shared helpers for the attention board: data dir, ids, redaction, entries, process checks.

Why: the hook (writer) and the later server (reader) must agree on file names, the entry shape
and redaction, so both import this one module. Stdlib only. Windows-only calls (ctypes toolhelp)
happen at call time behind ``sys.platform == "win32"`` so the module imports on Linux.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
from enum import StrEnum
from collections.abc import Callable, Mapping
from pathlib import Path

_STATE_THREAD_LOCK = threading.RLock()


@contextlib.contextmanager
def state_lock(data_dir: Path):
    """Serialize entry mutations across hook, backfill, and server processes."""
    with _STATE_THREAD_LOCK:
        lock_dir = data_dir / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        path = lock_dir / "state.lock"
        with path.open("a+b") as fh:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if not fh.read(1):
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

DATA_ENV = "CLAUDE_ATTENTION_DIR"
# Home, not AppData: the desktop app is MSIX-packaged and redirects hook writes under
# %LOCALAPPDATA% into Packages\Claude_*\LocalCache\Local, invisible to a normal-process server.
DEFAULT_DIR_NAME = ".claude-attention"
SCHEMA_VERSION = 1
MESSAGE_MAX = 200
TOMBSTONE_LIFE_S = (
    30.0  # a late Notification arrives ~6 s after PermissionRequest; 5x margin
)
ERROR_LOG_MAX = 64 * 1024
WRITE_RETRIES = 3
WRITE_RETRY_DELAY_S = 0.02
ANCESTOR_IMAGES = frozenset({"claude.exe", "node.exe", "claude"})
MAX_ANCESTOR_DEPTH = 12

LINE_CAP = 2000  # bound regex input: a 50 KB one-word command must not outlast the 5 s hook timeout
PREFIX_CAP = 64  # longest plausible variable name before password/token/key

Entry = dict[str, object]


class Kind(StrEnum):
    """What the owner is being asked for."""

    PERMISSION = "permission"
    QUESTION = "question"
    PLAN = "plan"


class HookEvent(StrEnum):
    """Claude Code hook event names the board handles."""

    PERMISSION_REQUEST = "PermissionRequest"
    NOTIFICATION = "Notification"
    PRE_TOOL_USE = "PreToolUse"
    USER_PROMPT_SUBMIT = "UserPromptSubmit"
    STOP = "Stop"
    SUBAGENT_STOP = "SubagentStop"
    SESSION_END = "SessionEnd"
    ELICITATION = "Elicitation"
    ELICITATION_RESULT = "ElicitationResult"


_UUID_RE = re.compile(r"[0-9a-f-]{36}")
_HEX_RE = re.compile(r"[0-9a-f]{8,64}")


def resolve_data_dir(cli_value: str | None = None) -> Path:
    """Return the data dir: ``--data-dir`` value, else ``$CLAUDE_ATTENTION_DIR``, else home."""
    chosen = cli_value or os.environ.get(DATA_ENV)
    if chosen:
        return Path(chosen).expanduser().resolve()
    return (Path.home() / DEFAULT_DIR_NAME).resolve()


def is_under_appdata(path: Path) -> bool:
    """Return True when ``path`` sits under an AppData folder (hook writes may be redirected)."""
    if "appdata" in {p.lower() for p in path.parts}:
        return True
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return False
    try:
        path.resolve().relative_to(Path(local).resolve())
    except ValueError:
        return False
    return True


def safe_id(value: object) -> str:
    """Return a filename-safe form of an id: uuid or hex ids pass, anything else is hashed."""
    if isinstance(value, str) and (
        _UUID_RE.fullmatch(value) or _HEX_RE.fullmatch(value)
    ):
        return value
    digest = hashlib.sha256(str(value).encode("utf-8", errors="replace")).hexdigest()
    return "h" + digest[:32]


def entry_key(session_id: object, agent_id: object = None) -> str:
    """Return ``<session>`` for the main turn or ``<session>.<agent>`` for a subagent."""
    key = safe_id(session_id)
    return f"{key}.{safe_id(agent_id)}" if agent_id else key


def tombstone_key(entry_key_value: str, prompt_id: object) -> str:
    """Return the tombstone name ``<session_id>[.<agent_id>].<prompt_id>``."""
    return f"{entry_key_value}.{safe_id(prompt_id)}"


def entries_dir(data_dir: Path) -> Path:
    """Return the folder holding one JSON file per waiting prompt."""
    return data_dir / "entries"


def resolved_dir(data_dir: Path) -> Path:
    """Return the folder holding tombstones of recently cleared prompts."""
    return data_dir / "resolved"


# --- redaction ---------------------------------------------------------------------------------

_BIDI = {
    chr(c)
    for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C)
}
_MASK = "***"
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]+"), _MASK),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]+|\bgithub_pat_[A-Za-z0-9_]+"), _MASK),
    (re.compile(r"\bAKIA[0-9A-Z]{4,}"), _MASK),
    (re.compile(r"\bxox[A-Za-z]-[A-Za-z0-9-]+"), _MASK),
    (re.compile(r"(?i)\bauthorization\s*[:=].*"), "Authorization: " + _MASK),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer " + _MASK),
    (re.compile(r"(\w+://)[^/\s:@]+:[^/\s@]+@"), r"\1" + _MASK + "@"),
    (re.compile(r"(?i)(?<![\w-])(-u|--user)\s+\S+"), r"\1 " + _MASK),
    (re.compile(r"(?i)(--(?:password|passwd|pwd|secret|token))\s+\S+"), r"\1 " + _MASK),
    (
        re.compile(
            r"(?i)([\w.-]{0,64}(?:password|passwd|pwd|secret|token|key)[\w.-]{0,64})\s*[=:]\s*"
            r"(?:\"[^\"]*\"|'[^']*'|\S+)"
        ),
        r"\1=" + _MASK,
    ),
    (re.compile(r"\b([A-Z][A-Z0-9_]{2,})=(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1=" + _MASK),
    (re.compile(r"[0-9A-Fa-f]{32,}"), _MASK),
    (re.compile(r"[A-Za-z0-9+/]{32,}={0,2}"), _MASK),
)


def redact(value: object, limit: int = MESSAGE_MAX) -> str:
    """Return the first line of ``value`` cleaned, secret-masked and cut to ``limit`` chars."""
    if not isinstance(value, str):
        return ""
    first = next((ln for ln in value.splitlines() if ln.strip()), "")[:LINE_CAP]
    cleaned = "".join(
        " " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") or c in _BIDI else c
        for c in first
    )
    text = re.sub(r"\s+", " ", cleaned).strip()
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text[:limit]


_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_QUESTION_TAIL = " \t*_`\"'’”)]>"
QUESTION_SCAN_CHARS = 20_000


def _closing_paragraphs(text: str) -> list[list[str]]:
    """Return the closing paragraph of ``text`` as lines (code fences dropped).

    When that paragraph is only a bullet or numbered list, the paragraph before it comes too
    ("Which do you prefer?" then options), so the line that frames the list is seen.
    """
    body = _FENCE_RE.sub("", text[-QUESTION_SCAN_CHARS:])
    paragraphs = [
        [ln for ln in block.splitlines() if ln.strip()]
        for block in re.split(r"\n\s*\n", body)
    ]
    paragraphs = [p for p in paragraphs if p]
    picked = paragraphs[-1:]
    if (
        picked
        and all(_LIST_ITEM_RE.match(ln) for ln in picked[0])
        and len(paragraphs) > 1
    ):
        picked = paragraphs[-2:]
    return picked


# English phrases by which a closing message asks a person to do or decide something without a
# question mark ("Please commit the reports", "Waiting on your approval"). Deliberately broad: a
# missed ask costs more than an extra card, and a card can be dismissed in one click.
_REQUEST_RE = re.compile(
    r"(?i)\b(?:"
    r"please\b|let me know\b|over to you\b|your turn\b|action (?:is )?required\b"
    r"|(?:i|we) need you\b|you (?:need|must|should|will need|'ll need) to\b"
    r"|(?:could|can|would) you\b|once you(?:'ve| have)? (?:approve|confirm|merge|review|decide|reply)"
    r"|needs? (?:your|you\b|owner|human|manual|a (?:decision|review|approval|human))"
    r"|(?:waiting|awaiting|blocked) (?:on|for|by) (?:you|your|the owner|approval|a human|a decision)"
    r"|awaiting (?:your|approval|input|review|a decision|the owner)"
    r"|(?:your|owner) (?:approval|decision|input|go-ahead|sign-off|review|call)\b"
    r")"
)


def find_request(text: object) -> str | None:
    """Return the closing line that asks the owner to act without a question mark, else None.

    Why: a session can stop on a statement ("Reports are uncommitted, please commit them"),
    which has no ``?`` and no tool prompt, so ``find_question`` cannot see it. Same scope as
    ``find_question`` (closing paragraph, fences ignored); a line counts when it matches
    ``_REQUEST_RE``. Keyword matching is a heuristic and misses some and flags some.
    """
    if not isinstance(text, str):
        return None
    lines = [ln for paragraph in _closing_paragraphs(text) for ln in paragraph]
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if any(_asks(line, m.end()) for m in _REQUEST_RE.finditer(line)):
            shown = _LIST_ITEM_RE.sub("", line.strip())
            if shown.rstrip("*_` ").endswith(":") and index + 1 < len(lines):
                # A bare header ("**Needs owner:**") says nothing alone: add the line under it.
                shown += " " + _LIST_ITEM_RE.sub("", lines[index + 1].strip())
            return redact(shown)
    return None


# A trigger phrase followed closely by one of these is a report that nothing is needed
# ("Needs owner: none", "Waiting on you: nothing new"), not a request.
_NOTHING_RE = re.compile(
    r"(?i)\b(?:none|nothing|no new|no one|nobody|n/a|not needed|no action)\b"
)
_NOTHING_REACH = 30  # characters after the phrase that can negate it


def _asks(line: str, after: int) -> bool:
    """Return False when the text right after a trigger phrase says nothing is needed."""
    return _NOTHING_RE.search(line[after : after + _NOTHING_REACH]) is None


def find_waiting(text: object) -> str | None:
    """Return the closing line that waits on the owner: a question first, else a request."""
    return find_question(text) or find_request(text)


def find_question(text: object) -> str | None:
    """Return the line of the closing paragraph that asks the owner something, else None.

    Why: the board must flag a session that stopped on a question in prose, not only one
    blocked on a tool prompt. Code fences are ignored (a ``?`` in code is not a question).
    Only the final paragraph counts, plus the one before it when the final one is an
    options list ("Which do you prefer?" then bullets), so a mid-message question that
    the reply went on to answer does not flag. A line counts when it ends in ``?``
    (markdown emphasis, quotes and brackets after it are ignored).
    """
    if not isinstance(text, str) or ("?" not in text and "？" not in text):
        return None
    for paragraph in _closing_paragraphs(
        text
    ):  # the question paragraph before its options list
        for line in reversed(paragraph):
            stripped = line.strip().rstrip(_QUESTION_TAIL)
            if stripped.endswith(("?", "？")) and "://" not in stripped:
                return redact(_LIST_ITEM_RE.sub("", line.strip()))
    return None


# The desktop app's end-of-turn box (a recap plus an optional question with buttons) is a tool call whose
# result returns at once, so no tool prompt exists to track; the question lives only in the transcript.
WRAP_UP_TOOL = "mcp__ccd_turn__wrap_up"
WRAP_UP_TAIL_BYTES = 262_144


def find_wrap_up_ask(transcript_path: object) -> str | None:
    """Return the ``ask`` of this turn's wrap-up box, else None.

    Why: the wrap-up box is a question to the owner that is neither a tool prompt nor in the
    closing prose, so the Stop hook reads it from the transcript. Scans the tail newest first;
    a real owner message (a user line that is not a tool result) ends the turn, so an ask from an
    earlier turn never counts. Subagent lines are ignored.
    """
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    try:
        path = Path(transcript_path)
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - WRAP_UP_TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return None
    for line in reversed(raw.splitlines()):
        try:
            record = json.loads(line)
        except ValueError:
            continue  # a blank line, or the partial first line of the tail
        if not isinstance(record, dict) or record.get("isSidechain") is True:
            continue
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = (
            [b for b in content if isinstance(b, dict)]
            if isinstance(content, list)
            else []
        )
        if record.get("type") == "user":
            if any(b.get("type") == "tool_result" for b in blocks):
                continue
            return None
        if record.get("type") != "assistant":
            continue
        for block in reversed(blocks):
            if block.get("type") == "tool_use" and block.get("name") == WRAP_UP_TOOL:
                data = block.get("input")
                ask = data.get("ask") if isinstance(data, dict) else None
                return redact(ask) or None
    return None


def _basename(path: object) -> str:
    """Return the last component of a POSIX or Windows path string."""
    return re.split(r"[\\/]", path.strip())[-1] if isinstance(path, str) else ""


# Tools whose approval fires no PermissionRequest we can rely on (the desktop app gates them
# itself), so PreToolUse registers them: the entry lives until the transcript shows the tool_result.
# install.py builds its PreToolUse matcher from this order; test_install keeps the two in step.
PRE_TOOL_USE_TOOLS: tuple[str, ...] = (
    "AskUserQuestion",
    "ExitPlanMode",
    "mcp__Claude_Browser__preview_start",
)


# Notification types (documented, code.claude.com/docs/en/hooks-guide) that mean Claude is
# waiting on the owner, and the card kind each becomes. permission_prompt is the tool prompt;
# the rest have no tool to match in the transcript, so a card stays until the next
# UserPromptSubmit, Stop or SessionEnd clears it.
NOTIFICATION_KINDS: dict[str, Kind] = {
    "permission_prompt": Kind.PERMISSION,
    "idle_prompt": Kind.QUESTION,
    "elicitation_dialog": Kind.QUESTION,
    "elicitation_url_dialog": Kind.QUESTION,
    "agent_needs_input": Kind.QUESTION,
    "auth_storage_failure": Kind.PERMISSION,
}


def kind_for_tool(tool_name: object) -> Kind:
    """Return the entry kind from the tool name alone (never from the permission mode)."""
    if tool_name == "AskUserQuestion":
        return Kind.QUESTION
    if tool_name == "ExitPlanMode":
        return Kind.PLAN
    return Kind.PERMISSION


def describe_tool(tool_name: object, tool_input: object) -> str:
    """Return a short redacted message for a prompt; ``tool_input`` itself is never stored."""
    name = redact(tool_name, 80) or "Tool"
    data: Mapping[str, object] = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        return redact("Bash: " + redact(data.get("command")))
    if tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        base = redact(_basename(data.get("file_path") or data.get("notebook_path")))
        return redact(f"{name}: {base}") if base else name
    if tool_name == "AskUserQuestion":
        questions = data.get("questions")
        first = questions[0] if isinstance(questions, list) and questions else {}
        text = redact(first.get("question") if isinstance(first, dict) else None)
        return text or name
    if tool_name == "ExitPlanMode":
        lines = [
            ln.strip().lstrip("#").strip()
            for ln in str(data.get("plan") or "").splitlines()
        ]
        return redact(next((ln for ln in lines if ln), "")) or name
    return name


# --- files -------------------------------------------------------------------------------------


def atomic_write(path: Path, text: str) -> None:
    """Write ``text`` via a same-folder temp file and ``os.replace`` (3 PermissionError retries)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(WRITE_RETRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == WRITE_RETRIES - 1:
                    raise
                time.sleep(WRITE_RETRY_DELAY_S)
    finally:
        tmp.unlink(missing_ok=True)


def read_entry(path: Path) -> Entry | None:
    """Return the entry in ``path`` or None when absent, corrupt, partial or not ``v == 1``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION:
        return None
    return data


def list_entries(data_dir: Path) -> list[Entry]:
    """Return every readable v1 entry (unknown fields are kept; readers ignore them)."""
    folder = entries_dir(data_dir)
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        return []
    found = (read_entry(folder / n) for n in names)
    return [e for e in found if e is not None]


def tombstone_live(data_dir: Path, key: str, now: float) -> bool:
    """Return True when a tombstone for ``key`` exists and is younger than its 30 s life."""
    try:
        written = float(
            json.loads((resolved_dir(data_dir) / key).read_text("utf-8"))["ts"]
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return 0 <= now - written < TOMBSTONE_LIFE_S


def write_tombstone(data_dir: Path, key: str, now: float) -> None:
    """Record that ``key`` was answered so a late Notification cannot resurrect it."""
    folder = resolved_dir(data_dir)
    atomic_write(folder / key, json.dumps({"ts": now}))
    for name in os.listdir(folder):  # prune expired ones; the folder stays tiny
        if not name.startswith(".") and not tombstone_live(data_dir, name, now):
            (folder / name).unlink(missing_ok=True)


def log_error(data_dir: Path, event: str, exc: BaseException) -> None:
    """Append ``ExcType line event`` (never ``str(exc)``, it may echo input) to a capped log."""
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    line = tb.tb_lineno if tb is not None else 0
    log = data_dir / "hook-errors.log"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size > ERROR_LOG_MAX:
            log.write_text("", encoding="utf-8")
        with log.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{int(time.time())} {type(exc).__name__} line {line} event {redact(event, 40)}\n"
            )
    except OSError:
        pass


def git_branch(cwd: object) -> str | None:
    """Return the branch named by ``.git/HEAD`` above ``cwd`` (worktree files followed), no subprocess."""
    if not isinstance(cwd, str) or not cwd:
        return None
    try:
        folder = Path(cwd)
        for candidate in (folder, *list(folder.parents)[:6]):
            git = candidate / ".git"
            if git.is_file():
                text = git.read_text("utf-8").strip()
                if not text.startswith("gitdir:"):
                    return None
                git = Path(text[7:].strip())
            if git.is_dir():
                head = (git / "HEAD").read_text("utf-8").strip()
                prefix = "ref: refs/heads/"
                return (
                    redact(head[len(prefix) :], 100)
                    if head.startswith(prefix)
                    else None
                )
    except (OSError, ValueError):
        return None
    return None


# --- process identity --------------------------------------------------------------------------

ProcessInfo = tuple[
    int, str
]  # (creation time as FILETIME int, lower-case image basename)


def process_info(pid: int) -> ProcessInfo | None:
    """Return (creation time, image) of a live process, or None (Windows only)."""
    if sys.platform != "win32":
        return None
    import ctypes  # lazy: start-up cost; most hook runs (clears) never need ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    # Explicit signatures: default int conversion truncates 64-bit handles.
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        if (times[1].dwHighDateTime << 32) | times[1].dwLowDateTime:
            return None  # exit time set: the process is gone
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return created, re.split(r"[\\/]", buf.value)[-1].lower()
    finally:
        kernel.CloseHandle(handle)


def _parent_map() -> dict[int, int]:
    """Return pid -> parent pid from a toolhelp snapshot (Windows only)."""
    import ctypes  # lazy: start-up cost, see process_info
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        """PROCESSENTRY32W layout."""

        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    parents: dict[int, int] = {}
    if snap in (None, wintypes.HANDLE(-1).value):
        return parents
    try:
        pe = ProcessEntry()
        pe.dwSize = ctypes.sizeof(ProcessEntry)
        ok = kernel.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            parents[pe.th32ProcessID] = pe.th32ParentProcessID
            ok = kernel.Process32NextW(snap, ctypes.byref(pe))
    finally:
        kernel.CloseHandle(snap)
    return parents


def find_claude_ancestor() -> tuple[int, int, str] | None:
    """Return (pid, creation, image) of the nearest claude/Claude/node ancestor, else None."""
    if sys.platform != "win32":
        return None
    parents = _parent_map()
    pid = os.getppid()
    for _ in range(MAX_ANCESTOR_DEPTH):
        info = process_info(pid)
        if info is not None and info[1] in ANCESTOR_IMAGES:
            return pid, info[0], info[1]
        pid = parents.get(pid, 0)
        if pid <= 4:
            return None
    return None


def pid_alive(
    pid: object,
    pid_created: object,
    image: object,
    probe: Callable[[int], ProcessInfo | None] = process_info,
) -> bool:
    """Return True when ``pid`` is alive with the same creation time and image (PID reuse safe)."""
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    info = probe(pid)
    if info is None:
        return False
    return info[0] == pid_created and (image is None or info[1] == image)
