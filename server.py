"""Local HTTP server for the attention board: lists waiting sessions, dismisses, opens.

Why: the page (a later chunk) needs one trusted local endpoint. It binds ``127.0.0.1`` only, needs
a per-launch token in the ``X-Attention-Token`` header (never the query string), checks Host and
Origin against DNS rebinding, sends no CORS headers and logs nothing to stderr. Ids from the
client are only looked up among the current entries, never turned into paths. Stdlib only.

    python server.py [--data-dir DIR] [--port N]
"""

from __future__ import annotations

import argparse
import atexit
import hmac
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import attention_common as common
import collect
import metadata

PORT_ENV = "CLAUDE_ATTENTION_PORT"
DEFAULT_PORT = 47615
TOKEN_HEADER = "X-Attention-Token"
TOKEN_PLACEHOLDER = "__ATTENTION_TOKEN__"
MAX_BODY_BYTES = 1024
SOCKET_TIMEOUT_S = 10
API_VERSION = 1
SERVER_FILE = "server.json"
TOOL_DIR = Path(__file__).resolve().parent
STATIC_DIR = TOOL_DIR / "static"
# Fixed whitelist: request path -> (file name, content type). Nothing else is ever served.
STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
}
CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
ID_ROUTE_RE = re.compile(r"/api/(dismiss|open)/([^/]+)")

Opener = Callable[[str], None]


def _startfile(url: str) -> None:
    """Open ``url`` with the OS handler (Windows ``os.startfile``)."""
    os.startfile(url)  # type: ignore[attr-defined]  # win32 only; AttributeError -> 404


def _basename(path: object) -> str | None:
    """Return the last component of a POSIX or Windows path, or None."""
    if not isinstance(path, str) or not path.strip():
        return None
    return re.split(r"[\\/]", path.strip().rstrip("\\/"))[-1] or None


class Board:
    """Server state shared by every request thread (read-only after construction)."""

    def __init__(
        self,
        data_dir: Path,
        token: str,
        meta: metadata.MetadataIndex,
        opener: Opener = _startfile,
        probe: collect.Probe = common.process_info,
        answered: Callable[[common.Entry], bool] = collect.transcript_says_answered,
        static_dir: Path = STATIC_DIR,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Hold the data dir, token and injectable boundaries (probe, opener, transcript)."""
        self.data_dir = data_dir
        self.token = token
        self.meta = meta
        self.opener = opener
        self.probe = probe
        self.answered = answered
        self.static_dir = static_dir
        self.clock = clock
        self.port = 0

    def items(self, cheap: bool = False) -> list[collect.Item]:
        """Return the entries currently waiting; ``cheap`` skips the transcript check."""
        hooked = collect.collect_items(
            self.data_dir,
            self.meta,
            self.clock(),
            self.probe,
            None if cheap else self.answered,
        )
        return sorted(hooked, key=lambda i: float(i.entry.get("ts") or 0))

    def view(self, item: collect.Item, now: float) -> dict[str, object]:
        """Return the public shape of an item: never the transcript path, pid or full cwd."""
        entry, meta = item.entry, item.meta
        ts = float(entry.get("ts") or 0)
        cwd = entry.get("cwd") or (meta.cwd if meta else None)
        return {
            "id": item.id,
            "kind": entry.get("kind"),
            "message": common.redact(entry.get("message")),
            "project": _basename(cwd),
            "branch": common.redact(entry.get("branch"), 100) or None,
            "title": meta.title if meta else None,
            "ts": ts,
            "age_s": max(0, int(now - ts)),
            "scheduled": bool(meta and meta.scheduled),
            "can_open": metadata.open_url_for(meta) is not None,
        }

    def listing(self) -> dict[str, object]:
        """Return ``{v, entries, more}`` for ``GET /api/entries`` (at most 50 entries)."""
        now = self.clock()
        items = self.items()
        shown = items[: collect.MAX_ENTRIES]
        return {
            "v": API_VERSION,
            "entries": [self.view(i, now) for i in shown],
            "more": len(items) - len(shown),
        }

    def find(self, item_id: str) -> collect.Item | None:
        """Return the current item with this id (the id is only compared, never used as a path)."""
        return next((i for i in self.items(cheap=True) if i.id == item_id), None)

    def dismiss(self, item_id: str) -> bool:
        """Delete the entry and tombstone its prompt; False when unknown."""
        with common.state_lock(self.data_dir):
            item = self.find(item_id)
            if item is None:
                return False
            folder = common.entries_dir(self.data_dir)
            (folder / f"{item.id}.json").unlink(missing_ok=True)
            prompt_id = item.entry.get("prompt_id")
            if prompt_id:  # a null prompt_id has nothing to suppress with: no tombstone
                common.write_tombstone(
                    self.data_dir, common.tombstone_key(item.id, prompt_id), self.clock()
                )
            return True

    def open(self, item_id: str) -> bool:
        """Open the session through the validated deep link; False on any failure."""
        item = self.find(item_id)
        url = metadata.open_url_for(item.meta) if item else None
        if url is None:
            return False
        try:
            self.opener(url)
        except (OSError, AttributeError):
            return False
        return True


def make_handler(board: Board) -> type[BaseHTTPRequestHandler]:
    """Return a request handler class bound to ``board``."""

    class Handler(BaseHTTPRequestHandler):
        """Serves the whitelisted page and the token-guarded ``/api`` routes."""

        timeout = SOCKET_TIMEOUT_S  # a stalled client must not hold a thread forever
        server_version = "attention-board"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            """Log nothing: stderr of a background server must stay quiet."""

        def _send(
            self,
            status: int,
            body: bytes = b"",
            content_type: str = "application/json",
        ) -> None:
            """Send a response with the security headers on every reply."""
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: object) -> None:
            """Send ``payload`` as JSON."""
            self._send(status, json.dumps(payload).encode("utf-8"))

        def _allowed_origin(self) -> bool:
            """Return True when Host is ours and any Origin is ours (DNS-rebinding defence)."""
            hosts = {f"127.0.0.1:{board.port}", f"localhost:{board.port}"}
            if self.headers.get("Host") not in hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin in {f"http://{h}" for h in hosts}

        def _token_ok(self) -> bool:
            """Return True when the header token matches (constant time; query is ignored)."""
            given = self.headers.get(TOKEN_HEADER, "")
            return hmac.compare_digest(
                given.encode("utf-8", "replace"), board.token.encode("utf-8")
            )

        def _body_ok(self) -> bool:
            """Return True when there is no body, or a small one with a plain length."""
            if self.headers.get("Transfer-Encoding"):
                return False
            try:
                return int(self.headers.get("Content-Length") or 0) <= MAX_BODY_BYTES
            except ValueError:
                return False

        def _page(self, path: str) -> None:
            """Serve a whitelisted static file with the token injected."""
            spec = STATIC_FILES.get(path)
            if spec is None:
                self._send(HTTPStatus.NOT_FOUND)
                return
            try:
                text = (board.static_dir / spec[0]).read_text(encoding="utf-8")
            except OSError:
                self._send(HTTPStatus.NOT_FOUND)
                return
            body = text.replace(TOKEN_PLACEHOLDER, board.token).encode("utf-8")
            self._send(HTTPStatus.OK, body, spec[1])

        def _route(self, method: str) -> None:
            """Dispatch one request; any failure becomes a bare 500."""
            if not self._allowed_origin():
                self._send(HTTPStatus.FORBIDDEN)
                return
            path = urlsplit(self.path).path
            if method == "GET" and path in STATIC_FILES:
                self._page(path)
                return
            if not path.startswith("/api/"):
                self._send(HTTPStatus.NOT_FOUND)
                return
            if not self._token_ok():
                self._send(HTTPStatus.UNAUTHORIZED)
                return
            if not self._body_ok():
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            if path == "/api/entries":
                if method != "GET":
                    self._send(HTTPStatus.METHOD_NOT_ALLOWED)
                    return
                self._json(HTTPStatus.OK, board.listing())
                return
            match = ID_ROUTE_RE.fullmatch(path)
            if match is None or not collect.ID_RE.fullmatch(match.group(2)):
                self._send(HTTPStatus.NOT_FOUND)
                return
            if method != "POST":
                self._send(HTTPStatus.METHOD_NOT_ALLOWED)
                return
            action = board.dismiss if match.group(1) == "dismiss" else board.open
            if action(match.group(2)):
                self._json(HTTPStatus.OK, {"ok": True})
            else:
                self._send(HTTPStatus.NOT_FOUND)

        def _handle(self, method: str) -> None:
            """Run ``_route`` and never let an exception escape."""
            try:
                self._route(method)
            except Exception:  # noqa: BLE001  a bad request must not kill the server
                try:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR)
                except OSError:
                    pass

        def do_GET(self) -> None:  # noqa: N802
            """Handle GET."""
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            """Handle POST."""
            self._handle("POST")

        def do_PUT(self) -> None:  # noqa: N802
            """Reject PUT."""
            self._send(HTTPStatus.METHOD_NOT_ALLOWED)

        do_DELETE = do_PATCH = do_PUT  # noqa: N815

    return Handler


class BoardServer(ThreadingHTTPServer):
    """Threaded server that refuses to share its port (Windows SO_REUSEADDR would allow it)."""

    allow_reuse_address = False
    daemon_threads = True


def write_server_file(data_dir: Path, port: int, token: str) -> Path:
    """Write the handshake file ``launch.py`` uses to prove this is our server."""
    info = common.process_info(os.getpid())
    path = data_dir / SERVER_FILE
    common.atomic_write(
        path,
        json.dumps(
            {
                "port": port,
                "token": token,
                "pid": os.getpid(),
                "pid_created": info[0] if info else None,
            }
        ),
    )
    return path


def create_server(board: Board, port: int) -> BoardServer:
    """Bind ``127.0.0.1:port`` (0 = any free port) and attach ``board``; OSError if taken."""
    server = BoardServer(("127.0.0.1", port), make_handler(board))
    board.port = server.server_address[1]
    return server


def build_parser() -> argparse.ArgumentParser:
    """Return the command line parser."""
    parser = argparse.ArgumentParser(description="Attention board server")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--port", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the server until interrupted; exit 1 loudly when the port is taken."""
    args = build_parser().parse_args(argv)
    data_dir = common.resolve_data_dir(args.data_dir)
    try:
        port = args.port or int(os.environ.get(PORT_ENV) or DEFAULT_PORT)
        if not 0 < port < 65536:
            raise ValueError(port)
    except ValueError:
        print(
            f"attention-board: invalid port (--port or {PORT_ENV}); use 1-65535",
            file=sys.stderr,
        )
        return 2
    token = secrets.token_urlsafe(32)
    board = Board(
        data_dir,
        token,
        metadata.MetadataIndex(metadata.default_root(), background=True),
    )
    try:
        server = create_server(board, port)
    except OSError as exc:
        print(
            f"attention-board: cannot bind 127.0.0.1:{port} ({type(exc).__name__}); "
            "is another instance running?",
            file=sys.stderr,
        )
        return 1
    board.meta.warm()  # scan in a thread; requests never wait for it
    handshake = write_server_file(data_dir, board.port, token)
    atexit.register(lambda: handshake.unlink(missing_ok=True))
    print(f"attention-board listening on http://127.0.0.1:{board.port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        handshake.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
