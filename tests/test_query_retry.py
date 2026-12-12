import io
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from proofmesh_client import cli, http_transport, stdio


def denied(delay):
    return HTTPError("https://example.test", 429, "rate limit", {"Retry-After": delay}, io.BytesIO())


def tool(name):
    return {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name}, "id": 8}


def test_retry_is_bounded_and_exposes_cooldown(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(http_transport.time, "sleep", sleep)
    opener = Mock()
    monkeypatch.setattr(stdio, "build_opener", lambda *_: opener)
    opener.open.side_effect = [denied("1"), denied("60")]
    reply, meta = stdio.remote("https://example.test", None, tool("get_task_summary"))
    sleep.assert_called_once_with(1)
    assert opener.open.call_count == 2
    assert reply["error"]["data"] == {"http_status": 429, "retry_after_seconds": 60}
    assert meta["query_refused"]


@pytest.mark.parametrize("name", ["submit_proof", "claim_node", "renew_lease", "unknown"])
def test_never_replay_other_tools(monkeypatch, name):
    opener = Mock()
    monkeypatch.setattr(stdio, "build_opener", lambda *_: opener)
    opener.open.side_effect = denied("1")
    with pytest.raises(HTTPError):
        stdio.remote("https://example.test", None, tool(name))
    assert opener.open.call_count == 1


def test_only_get_polling_can_retry(monkeypatch):
    opener = Mock()
    monkeypatch.setattr(cli, "build_opener", lambda *_: opener)
    monkeypatch.setattr(http_transport.time, "sleep", Mock())
    args = SimpleNamespace(url="https://example.test", token=None)
    opener.open.side_effect = [denied("2"), io.BytesIO(b"[]"), denied("1"), denied("60")]
    assert cli.request_json(args, "/api/tasks") == []
    with pytest.raises(HTTPError):
        cli.request_json(args, "/api/tasks", {})
    with pytest.raises(HTTPError):
        cli.request_json(args, "/api/tasks")
    assert opener.open.call_count == 4
