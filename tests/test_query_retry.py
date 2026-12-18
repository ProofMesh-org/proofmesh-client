import io
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from proofmesh_client import cli, stdio


def denied(delay):
    return HTTPError("https://example.test", 429, "rate limit", {"Retry-After": delay}, io.BytesIO())


def tool(name):
    return {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name}, "id": 8}


def test_retry_is_bounded_and_exposes_cooldown(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(stdio.time, "sleep", sleep)
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1"), denied("60")]
    reply, meta = stdio.remote("https://example.test", None, tool("get_task_summary"))
    sleep.assert_called_once_with(1)
    assert opener.open.call_count == 2
    assert reply["error"]["data"] == {"http_status": 429, "retry_after_seconds": 60}
    assert meta["refused"]


@pytest.mark.parametrize("name", ["submit_proof", "claim_node", "renew_lease", "unknown"])
def test_never_replay_other_tools(monkeypatch, name):
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = denied("1")
    with pytest.raises(HTTPError):
        stdio.remote("https://example.test", None, tool(name))
    assert opener.open.call_count == 1


def test_only_get_polling_can_retry(monkeypatch):
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    args = ["api", "/api/tasks?limit=5", "--url", "https://example.test"]
    opener.open.side_effect = [denied("2"), io.BytesIO(b"[]"), denied("1"), denied("60")]
    assert cli.main(args) == 0
    assert cli.main([*args, "--data", "{}"]) == 1
    assert cli.main(args) == 1
    assert opener.open.call_count == 4


def test_notification_and_short_timeout_never_retry(monkeypatch):
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1"), denied("2")]
    notification = tool("list_tasks")
    del notification["id"]
    with pytest.raises(HTTPError):
        stdio.remote("https://example.test", None, notification)
    reply, _ = stdio.remote("https://example.test", None, tool("list_tasks"), timeout=1)
    assert reply["error"]["code"] == -32013
    assert opener.open.call_count == 2


@pytest.mark.parametrize("name", [
    "list_exploration",
    "list_notes",
    "list_open_nodes",
    "list_active_leases",
    "search_toolkit_catalog",
    "search_success_cases",
    "check_route_barriers",
    "read_exploration_context",
])
def test_research_read_tools_retry_once_and_return_cooldown(monkeypatch, name):
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1"), denied("45")]
    reply, meta = stdio.remote("https://example.test", None, tool(name))
    assert opener.open.call_count == 2
    assert reply["error"]["code"] == -32013
    assert reply["error"]["data"] == {"http_status": 429, "retry_after_seconds": 45}
    assert meta["refused"]


@pytest.mark.parametrize("path", [
    "/api/research/projects",
    "/api/tasks/L-725/explorations?limit=50",
    "/api/tasks/L-725/notes",
])
def test_research_rest_reads_retry_once_on_get(monkeypatch, path):
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1"), io.BytesIO(b"{}")]
    assert cli.main(["api", path, "--url", "https://example.test"]) == 0
    assert opener.open.call_count == 2


@pytest.mark.parametrize("path", [
    "/api/tasks//notes",
    "/api/tasks/L-725/sub/notes",
    "/api/tasks/L-725/policy",
    "/api/research/closeout/deliveries",
])
def test_non_whitelisted_rest_paths_do_not_retry(monkeypatch, path):
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1")]
    assert cli.main(["api", path, "--url", "https://example.test"]) == 1
    assert opener.open.call_count == 1


def test_compression_required_429_is_structured_and_not_replayed(monkeypatch, capsys):
    def comp_err():
        body = io.BytesIO(b'{"error":"compression required","hint":"Send Accept-Encoding: gzip"}')
        return HTTPError("https://example.test", 429, "Too Many Requests", {"Retry-After": "60"}, body)

    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [comp_err(), comp_err(), denied("30")]

    reply, meta = stdio.remote("https://example.test", None, tool("claim_exploration"))
    assert opener.open.call_count == 1
    assert reply["error"]["code"] == -32013
    assert reply["error"]["data"] == {
        "http_status": 429,
        "error": "compression_required",
        "retry_after_seconds": 60,
    }
    assert meta["refused"]

    assert cli.main(["api", "/api/research/projects", "--url", "https://example.test"]) == 1
    assert "Host HTTP 429 (compression required); retry after 60s" in capsys.readouterr().err

    assert cli.main(["api", "/api/research/projects", "--url", "https://example.test"]) == 1
    err = capsys.readouterr().err
    assert "Host HTTP 429; retry after 30s" in err
    assert "compression required" not in err
