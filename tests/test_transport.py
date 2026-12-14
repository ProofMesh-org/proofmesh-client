import gzip
import threading
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request

import pytest

from proofmesh_client import stdio


@pytest.fixture
def server(monkeypatch):
    # This fixture checks direct socket reuse. urllib owns proxy connections.
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    calls = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append(self.client_address)
            self.close_connection = True

        def do_GET(self):
            calls.append(self.client_address)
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
    assert len(calls) == 3 and len(set(calls)) == 1


@pytest.mark.parametrize("path", ["/short", "/truncated"])
def test_incomplete_responses(server, path):
    url, _ = server
    with stdio.opener.open(url + path, timeout=5) as response:
        with pytest.raises(IncompleteRead):
            response.read()
