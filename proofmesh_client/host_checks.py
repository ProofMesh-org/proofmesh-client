"""Host JSON requests and the read-only MCP connectivity check."""

import json
from urllib.parse import urlsplit
from urllib.request import Request

from . import http_transport, stdio

_POLLABLE_STATIC = frozenset({
    "/api/tasks", "/api/dispatch/queue", "/api/cluster/live",
    "/api/leaderboard", "/api/verifiers", "/api/v4/projects",
})


def _pollable_path(ep):
    if ep in _POLLABLE_STATIC:
        return True
    if ep.startswith("/api/tasks/"):
        task = ep.removeprefix("/api/tasks/")
        if not task or task.startswith("/"):
            return False
        return "/" not in task or (task.count("/") == 1 and task.endswith("/notes"))
    if ep.startswith("/api/v4/projects/"):
        parts = ep.removeprefix("/api/v4/projects/").split("/")
        if not all(parts):
            return False
        if len(parts) == 1:
            return True
        return len(parts) in (2, 3) and parts[1] in ("work", "deliveries", "knowledge")
    return False


def request(url, path, token=None, data=None, *, timeout=None, compress=None):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    clean_path = urlsplit(path).path
    raw_len = 0
    if data is not None:
        raw_bytes = bytes(data) if isinstance(data, (bytes, bytearray)) else json.dumps(data, allow_nan=False).encode("utf-8")
        raw_len = len(raw_bytes)
        data, extra_headers = http_transport.encode_host_request(clean_path, raw_bytes, compress=compress)
        headers["Content-Type"] = "application/json"
        headers.update(extra_headers)
    req = Request(url + path, data, headers)
    retryable = data is None and _pollable_path(clean_path)
    if timeout is None:
        heavy = data is not None and (
            clean_path == "/mcp" and raw_len > http_transport.GZIP_REQUEST_THRESHOLD_BYTES
            or clean_path == "/api/verification-jobs"
        )
        timeout = http_transport.LARGE_REQUEST_TIMEOUT if heavy else 30
    with stdio.open_query(req, timeout, retryable=retryable) as reply:
        return json.load(reply)


def probe_mcp(url, path):
    """Check both RPC responses and the tool list shape without acquiring work."""
    for idx, method in enumerate(("initialize", "tools/list"), 1):
        message = {"jsonrpc": "2.0", "id": idx, "method": method, "params": {}}
        reply, _ = stdio.remote(
            url + "/mcp", stdio.read_token_file(path), message, timeout=30
        )
        if not reply or "result" not in reply:
            raise ValueError(method)
    _ = {tool["name"] for tool in reply["result"]["tools"]}
