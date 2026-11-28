"""Offline tests for the server: headers, auth matrix, listing, dismiss, open, concurrency."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import attention_common as common  # noqa: E402
import metadata  # noqa: E402
import server  # noqa: E402
from test_metadata import CLI, LOCAL, write_session  # noqa: E402

SESSION = CLI  # entries use the desktop cliSessionId so metadata maps
TOKEN = "tok-fixture"
NOW = 1_800_000_000.0
PAGE = '<html><meta name="t" content="__ATTENTION_TOKEN__"></html>'
ENTRY_ID = SESSION


class ServerCase(unittest.TestCase):
    """Runs a real server on an ephemeral port against temp dirs."""

    def setUp(self) -> None:
        """Start the server with injected boundaries."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.data = root / "data"
        (self.data / "entries").mkdir(parents=True)
        self.meta_root = root / "meta"
        self.static = root / "static"
        self.static.mkdir()
        (self.static / "index.html").write_text(PAGE, encoding="utf-8")
        self.opened: list[str] = []
        self.board = server.Board(
            self.data,
            TOKEN,
            metadata.MetadataIndex(self.meta_root),
            opener=self.opened.append,
            probe=lambda pid: None,
            answered=lambda entry: False,
            static_dir=self.static,
            clock=lambda: NOW,
        )
        self.httpd = server.create_server(self.board, 0)
        self.port = self.board.port
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def put_entry(self, key: str = ENTRY_ID, **over: object) -> None:
        """Write an entry file."""
        data: dict[str, object] = {
            "v": 1,
            "session_id": SESSION,
            "agent_id": None,
            "kind": "permission",
            "message": "Bash: ls",
            "cwd": "C:\\work\\proj",
            "branch": "main",
            "ts": NOW - 30,
            "updated": NOW - 30,
            "pid": None,
            "pid_created": None,
            "image": None,
            "transcript_path": "C:\\secret\\t.jsonl",
            "tool_name": "Bash",
            "prompt_id": "p1",
        }
        data.update(over)
        (self.data / "entries" / f"{key}.json").write_text(json.dumps(data), "utf-8")

    def call(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        token: bool = True,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Send a request with the correct Host/token unless overridden."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        sent = {"Host": f"127.0.0.1:{self.port}"}
        if token:
            sent[server.TOKEN_HEADER] = TOKEN
        sent.update(headers or {})
        conn.request(method, path, body=body, headers=sent)
        resp = conn.getresponse()
        data = resp.read()
        out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
        conn.close()
        return out


class SecurityTests(ServerCase):
    """Host, Origin, token, method, body and id matrix."""

    def test_binds_loopback_only(self) -> None:
        """The listening socket is 127.0.0.1."""
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")
        self.assertFalse(server.BoardServer.allow_reuse_address)

    def test_entries_need_token(self) -> None:
        """No token and a wrong token are 401."""
        self.assertEqual(self.call("GET", "/api/entries", token=False)[0], 401)
        bad = {server.TOKEN_HEADER: "nope"}
        self.assertEqual(self.call("GET", "/api/entries", bad, token=False)[0], 401)

    def test_token_in_query_rejected(self) -> None:
        """The token is only accepted in the header."""
        status = self.call("GET", f"/api/entries?token={TOKEN}", token=False)[0]
        self.assertEqual(status, 401)

    def test_host_check(self) -> None:
        """A foreign or portless Host is 403 (DNS rebinding)."""
        for host in ("evil.example", "127.0.0.1", f"evil.example:{self.port}"):
            self.assertEqual(
                self.call("GET", "/api/entries", {"Host": host})[0], 403, host
            )
        ok = self.call("GET", "/api/entries", {"Host": f"localhost:{self.port}"})
        self.assertEqual(ok[0], 200)

    def test_origin_check(self) -> None:
        """A foreign Origin is 403; our own is fine; no CORS headers either way."""
        self.assertEqual(
            self.call("GET", "/api/entries", {"Origin": "http://evil.example"})[0], 403
        )
        ours = self.call(
            "GET", "/api/entries", {"Origin": f"http://127.0.0.1:{self.port}"}
        )
        self.assertEqual(ours[0], 200)
        self.assertNotIn("access-control-allow-origin", ours[1])

    def test_method_matrix(self) -> None:
        """Wrong methods are 405."""
        self.assertEqual(self.call("POST", "/api/entries")[0], 405)
        self.assertEqual(self.call("GET", f"/api/dismiss/{ENTRY_ID}")[0], 405)
        self.assertEqual(self.call("PUT", "/api/entries")[0], 405)
        self.assertEqual(self.call("DELETE", f"/api/dismiss/{ENTRY_ID}")[0], 405)

    def test_id_regex_and_traversal(self) -> None:
        """Ids outside the regex 404 before any lookup; traversal never reaches disk."""
        for bad in ("..", "..%2f..%2fx", "ABC", "a" * 40, "x.y.z", "%2e%2e"):
            self.assertEqual(self.call("POST", f"/api/dismiss/{bad}")[0], 404, bad)
        self.assertEqual(self.call("POST", "/api/dismiss/a/b")[0], 404)
        self.assertEqual(self.call("GET", "/api/nope")[0], 404)

    def test_body_over_1kb_rejected(self) -> None:
        """A request body over 1 KB is 413 and never acted on."""
        self.put_entry()
        status = self.call("POST", f"/api/dismiss/{ENTRY_ID}", body=b"x" * 2000)[0]
        self.assertEqual(status, 413)
        self.assertTrue((self.data / "entries" / f"{ENTRY_ID}.json").exists())

    def test_headers(self) -> None:
        """CSP, nosniff and no-store ride on every reply."""
        _, headers, _ = self.call("GET", "/api/entries")
        self.assertEqual(headers["content-security-policy"], server.CSP)
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["cache-control"], "no-store")

    def test_log_message_silent(self) -> None:
        """Nothing is written to stderr."""
        import io
        from contextlib import redirect_stderr

        buf = io.StringIO()
        with redirect_stderr(buf):
            self.call("GET", "/api/entries")
            self.call("GET", "/api/entries", token=False)
        self.assertEqual(buf.getvalue(), "")


class PageTests(ServerCase):
    """Static whitelist and token injection."""

    def test_token_injected_from_fixture_page(self) -> None:
        """The placeholder is replaced; the page needs no token header."""
        status, headers, body = self.call("GET", "/", token=False)
        self.assertEqual(status, 200)
        self.assertIn(TOKEN.encode(), body)
        self.assertNotIn(b"__ATTENTION_TOKEN__", body)
        self.assertIn("text/html", headers["content-type"])

    def test_only_whitelisted_files(self) -> None:
        """Other paths, even existing files, are 404."""
        (self.static / "secret.txt").write_text("s")
        for path in ("/secret.txt", "/../server.py", "/static/index.html"):
            self.assertEqual(self.call("GET", path, token=False)[0], 404, path)

    def test_missing_page_404(self) -> None:
        """No page file means 404, not a crash."""
        (self.static / "index.html").unlink()
        self.assertEqual(self.call("GET", "/", token=False)[0], 404)


class ListingTests(ServerCase):
    """Response shape and privacy."""

    def test_shape_ts_and_privacy(self) -> None:
        """The documented shape, with ts, and no transcript path, pid or full cwd."""
        write_session(self.meta_root, scheduledTaskId="job")
        self.put_entry()
        status, _, body = self.call("GET", "/api/entries")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["more"], 0)
        (row,) = data["entries"]
        self.assertEqual(
            sorted(row),
            sorted(
                "id kind message project branch title ts age_s scheduled can_open".split()
            ),
        )
        self.assertEqual(row["ts"], NOW - 30)
        self.assertEqual(row["age_s"], 30)
        self.assertEqual(row["project"], "proj")
        self.assertEqual(row["title"], "My chat")
        self.assertTrue(row["scheduled"])
        self.assertTrue(row["can_open"])
        for needle in (b"secret", b"transcript", b"C:\\\\work"):
            self.assertNotIn(needle, body)

    def test_branch_is_redacted(self) -> None:
        """Branch goes through the same redaction as other text."""
        self.put_entry(branch="feat/sk-abcdef123456")
        (row,) = json.loads(self.call("GET", "/api/entries")[2])["entries"]
        self.assertNotIn("sk-abcdef", row["branch"])

    def test_no_metadata_still_works(self) -> None:
        """Hook data alone lists the entry; it just cannot be opened."""
        self.put_entry()
        (row,) = json.loads(self.call("GET", "/api/entries")[2])["entries"]
        self.assertFalse(row["can_open"])
        self.assertFalse(row["scheduled"])
        self.assertIsNone(row["title"])

    def test_archived_hidden(self) -> None:
        """An archived desktop session drops its entries."""
        write_session(self.meta_root, isArchived=True)
        self.put_entry()
        self.assertEqual(json.loads(self.call("GET", "/api/entries")[2])["entries"], [])

    def test_cap_of_fifty_and_more(self) -> None:
        """At most 50 entries are listed; more counts the rest."""
        for i in range(53):
            self.put_entry(f"{i:08x}-0000-4000-8000-000000000000", ts=NOW - 100 + i)
        data = json.loads(self.call("GET", "/api/entries")[2])
        self.assertEqual(len(data["entries"]), 50)
        self.assertEqual(data["more"], 3)

    def test_concurrent_writer_and_lists(self) -> None:
        """A writer thread against 50 list calls never breaks a response."""
        stop = threading.Event()

        def writer() -> None:
            i = 0
            while not stop.is_set():
                i += 1
                self.put_entry(ts=NOW - 30 + i % 5)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            for _ in range(50):
                status, _, body = self.call("GET", "/api/entries")
                self.assertEqual(status, 200)
                json.loads(body)
        finally:
            stop.set()
            thread.join()


class ActionTests(ServerCase):
    """Dismiss and open."""

    def test_dismiss_deletes_and_tombstones(self) -> None:
        """Dismiss removes the entry and writes a tombstone by prompt_id."""
        self.put_entry()
        status = self.call("POST", f"/api/dismiss/{ENTRY_ID}")[0]
        self.assertEqual(status, 200)
        self.assertFalse((self.data / "entries" / f"{ENTRY_ID}.json").exists())
        key = common.tombstone_key(ENTRY_ID, "p1")
        self.assertTrue((self.data / "resolved" / key).exists())

    def test_dismiss_null_prompt_id_no_tombstone(self) -> None:
        """Without a prompt_id there is nothing to suppress with."""
        self.put_entry(prompt_id=None)
        self.assertEqual(self.call("POST", f"/api/dismiss/{ENTRY_ID}")[0], 200)
        self.assertFalse((self.data / "resolved").exists())

    def test_dismiss_unknown_404(self) -> None:
        """An id that is not among the current entries is 404."""
        self.assertEqual(self.call("POST", f"/api/dismiss/{ENTRY_ID}")[0], 404)

    def test_open_builds_url_server_side(self) -> None:
        """Open launches the link built from the metadata, never client input."""
        write_session(self.meta_root)
        self.put_entry()
        status = self.call("POST", f"/api/open/{ENTRY_ID}", body=b'{"url":"calc"}')[0]
        self.assertEqual(status, 200)
        self.assertEqual(self.opened, ["claude://claude.ai/epitaxy/" + LOCAL])

    def test_open_without_metadata_404(self) -> None:
        """No metadata mapping means 404 and nothing launched."""
        self.put_entry()
        self.assertEqual(self.call("POST", f"/api/open/{ENTRY_ID}")[0], 404)
        self.assertEqual(self.opened, [])

    def test_open_failure_404(self) -> None:
        """An opener failure is a 404, not a 500."""
        write_session(self.meta_root)
        self.put_entry()

        def broken(url: str) -> None:
            raise OSError("no handler")

        self.board.opener = broken
        self.assertEqual(self.call("POST", f"/api/open/{ENTRY_ID}")[0], 404)

    def test_open_refuses_non_matching_url(self) -> None:
        """A tampered sessionId never reaches the opener."""
        write_session(self.meta_root, sessionId="local_not-a-uuid")
        self.put_entry()
        self.assertEqual(self.call("POST", f"/api/open/{ENTRY_ID}")[0], 404)
        self.assertEqual(self.opened, [])


class HandshakeTests(unittest.TestCase):
    """server.json and port conflicts."""

    def test_server_file_written_atomically(self) -> None:
        """The handshake holds port, token, pid and pid_created."""
        with tempfile.TemporaryDirectory() as tmp:
            path = server.write_server_file(Path(tmp), 1234, "tk")
            data = json.loads(path.read_text("utf-8"))
            self.assertEqual(sorted(data), ["pid", "pid_created", "port", "token"])
            self.assertEqual((data["port"], data["token"]), (1234, "tk"))

    def test_port_taken_exits_loudly(self) -> None:
        """A busy port makes main return 1 with a message on stderr."""
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            board = server.Board(
                Path(tmp), "t", metadata.MetadataIndex(None), clock=lambda: NOW
            )
            first = server.create_server(board, 0)
            self.addCleanup(first.server_close)
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = server.main(["--data-dir", tmp, "--port", str(board.port)])
            self.assertEqual(code, 1)
            self.assertIn("cannot bind", err.getvalue())
            self.assertFalse((Path(tmp) / server.SERVER_FILE).exists())

    def test_invalid_port_env_clean_error(self) -> None:
        """A bad port value is a one-line error and exit code 2, not a traceback."""
        import io
        import os
        from contextlib import redirect_stderr
        from unittest import mock

        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {server.PORT_ENV: "abc"}
        ), redirect_stderr(err):
            self.assertEqual(server.main(["--data-dir", tmp]), 2)
        self.assertIn("invalid port", err.getvalue())
        self.assertEqual(len(err.getvalue().splitlines()), 1)

    def test_handler_has_socket_timeout(self) -> None:
        """Slow clients cannot hold a thread forever."""
        board = server.Board(Path("."), "t", metadata.MetadataIndex(None))
        self.assertEqual(server.make_handler(board).timeout, server.SOCKET_TIMEOUT_S)


if __name__ == "__main__":
    unittest.main()
