import gzip
import threading
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request

import pytest

from proofmesh_client import cli, stdio


@pytest.fixture
def server(monkeypatch):
    # This fixture checks direct socket reuse. urllib owns proxy connections.
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    calls = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.client_address, self.headers.get("Accept-Encoding")))
            if self.path in ("/short-429", "/invalid-gzip-429"):
                body = b"invalid"
                self.send_response(429)
                self.send_header("Retry-After", "60")
                if self.path == "/invalid-gzip-429":
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body) + (self.path == "/short-429")))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/gzip-429":
                body = gzip.compress(b'{"error":"compression required"}')
                self.send_response(429)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Retry-After", "60")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.close_connection = True

        def do_GET(self):
            calls.append((self.client_address, self.headers.get("Accept-Encoding")))
            self.send_response(200)
            body = b"abc"
            if self.path != "/short":
                body = gzip.compress(body)
                self.send_header("Content-Encoding", "gzip")
            if self.path == "/truncated":
                body = body[:-4]
            if self.path == "/short":
                self.close_connection = True
            self.send_header("Content-Length", str(len(body) + (self.path == "/short")))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}", calls
        finally:
            httpd.shutdown()
            thread.join()


def test_reuses_connection_but_never_replays_post(server):
    url, calls = server
    for _ in range(2):
        with stdio.opener.open(url, timeout=5) as response:
            assert response.read() == b"abc"
            assert not response.headers.get("Content-Encoding")
    with pytest.raises(OSError):
        stdio.opener.open(Request(url, b"{}"), timeout=5)
    assert len(calls) == 3 and len({addr for addr, _ in calls}) == 1
    assert all("gzip" in (enc or "") for _, enc in calls)


def test_decodes_gzip_compressed_429_error_body(server):
    url, calls = server
    reply, meta = stdio.remote(url + "/gzip-429", None, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert reply["error"]["code"] == -32013
    assert reply["error"]["data"]["error"] == "compression_required"
    assert "retry_after_seconds" not in reply["error"]["data"]
    assert meta["refused"]
    assert "gzip" in (calls[-1][1] or "")


@pytest.mark.parametrize("path", ["/short", "/truncated"])
def test_incomplete_responses(server, path):
    url, _ = server
    with stdio.opener.open(url + path, timeout=5) as response:
        with pytest.raises(IncompleteRead):
            response.read()


@pytest.mark.parametrize("path", ["/short-429", "/invalid-gzip-429"])
def test_unreadable_429_preserves_cli_cooldown(server, path, capsys):
    url, calls = server
    assert cli.main(["api", path, "--url", url, "--data", "{}"]) == 1
    assert "Host HTTP 429; retry after 60s" in capsys.readouterr().err.splitlines()
    assert len(calls) == 1


@pytest.mark.parametrize("path", ["/short-429", "/invalid-gzip-429"])
def test_unreadable_429_preserves_poll_cooldown(server, path):
    url, calls = server
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "list_work", "arguments": {"view": "tasks"}}}
    reply, meta = stdio.remote(url + path, None, message, timeout=5)
    assert reply["error"]["code"] == -32013
    assert reply["error"]["data"] == {"http_status": 429, "retry_after_seconds": 60}
    assert meta["refused"]
    assert len(calls) == 1
