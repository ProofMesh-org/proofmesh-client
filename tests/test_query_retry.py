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


@pytest.mark.parametrize("delay", ["1", "60"])
def test_compression_required_429_is_structured_and_not_replayed(monkeypatch, capsys, delay):
    def comp_err():
        body = io.BytesIO(b'{"error":"compression required","hint":"Send Accept-Encoding: gzip"}')
        return HTTPError("https://example.test", 429, "Too Many Requests", {"Retry-After": delay}, body)

    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [comp_err(), comp_err(), comp_err(), denied("30")]

    reply, meta = stdio.remote("https://example.test", None, tool("claim_exploration"))
    assert opener.open.call_count == 1
    assert reply["error"]["code"] == -32013
    assert reply["error"]["data"] == {
        "http_status": 429,
        "error": "compression_required",
    }
    assert meta["refused"]

    assert cli.main(["api", "/api/research/projects", "--url", "https://example.test"]) == 1
    err = capsys.readouterr().err
    assert "Host HTTP 429 (compression required)" in err and "Accept-Encoding: gzip" in err
    assert "retry after" not in err
    poll, _ = stdio.remote("https://example.test", None, tool("list_tasks"))
    assert poll["error"]["data"] == reply["error"]["data"]
    assert opener.open.call_count == 3
    stdio.time.sleep.assert_not_called()

    assert cli.main(["api", "/api/research/projects", "--url", "https://example.test"]) == 1
    err = capsys.readouterr().err
    assert "Host HTTP 429; retry after 30s" in err
    assert "compression required" not in err


@pytest.mark.parametrize(("name", "arguments"), [
    ("list_work", {"view": "tasks"}),
    ("inspect_task", {"view": "summary"}),
    ("search_knowledge", {"scope": "lemmas"}),
    ("manage_lease", {"action": "status"}),
    ("manage_lease", {"action": "list"}),
    ("task_notes", {"action": "list"}),
    ("notices", {"action": "list"}),
    ("replan_node", {"action": "list"}),
])
def test_v4_orthogonal_read_tools_retry_once_on_429(monkeypatch, name, arguments):
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1"), denied("30")]
    msg = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name, "arguments": arguments}, "id": 9}
    reply, meta = stdio.remote("https://example.test", None, msg)
    assert opener.open.call_count == 2
    assert reply["error"]["code"] == -32013
    assert reply["error"]["data"] == {"http_status": 429, "retry_after_seconds": 30}
    assert meta["refused"]


@pytest.mark.parametrize(("name", "arguments"), [
    ("manage_lease", {"action": "renew"}),
    ("task_notes", {"action": "post"}),
    ("notices", {"action": "ack"}),
    ("replan_node", {"action": "execute"}),
    ("replan_node", {"action": "propose"}),
    ("decompose_node", {"mode": "skeleton"}),
    ("manage_task", {"action": "create"}),
    ("submit_proof", {"mode": "draft"}),
])
def test_v4_orthogonal_mutating_tools_never_retry(monkeypatch, name, arguments):
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = denied("1")
    msg = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name, "arguments": arguments}, "id": 9}
    with pytest.raises(HTTPError):
        stdio.remote("https://example.test", None, msg)
    assert opener.open.call_count == 1


@pytest.mark.parametrize("path", [
    "/api/v4/projects",
    "/api/v4/projects/goldbach",
    "/api/v4/projects/goldbach/work?limit=20",
    "/api/v4/projects/goldbach/work/w1",
    "/api/v4/projects/goldbach/deliveries",
    "/api/v4/projects/goldbach/deliveries/d1",
    "/api/v4/projects/goldbach/knowledge",
    "/api/v4/projects/goldbach/knowledge/k1",
])
def test_v4_projects_rest_reads_retry_once_on_get(monkeypatch, path):
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1"), io.BytesIO(b"{}")]
    assert cli.main(["api", path, "--url", "https://example.test"]) == 0
    assert opener.open.call_count == 2


@pytest.mark.parametrize("path", [
    "/api/v4/projects//work",
    "/api/v4/projects/goldbach/benches/lean4",
    "/api/v4/projects/goldbach/work/w1/claim",
    "/api/v4/projects/goldbach/work/w1/deliveries",
    "/api/v4/projects/goldbach/deliveries/d1/review",
    "/api/v4/projects/goldbach/unknown",
])
def test_v4_projects_non_read_paths_do_not_retry(monkeypatch, path):
    monkeypatch.setattr(stdio.time, "sleep", Mock())
    opener = Mock()
    monkeypatch.setattr(stdio, "opener", opener)
    opener.open.side_effect = [denied("1")]
    assert cli.main(["api", path, "--url", "https://example.test"]) == 1
    assert opener.open.call_count == 1


def test_401_explains_auth_without_echoing_the_credential_or_response(monkeypatch, capsys):
    monkeypatch.setattr(stdio, "configure_network", Mock())
    def reject(*args, **kwargs):
        raise HTTPError("https://example.test", 401, "secret-marker", {"Retry-After": "1"},
                         io.BytesIO(b'{"error":"secret-marker"}'))
    opener = Mock()
    opener.open.side_effect = reject
    monkeypatch.setattr(stdio, "opener", opener)
    reply, meta = stdio.remote("https://example.test", "secret-marker", tool("submit_proof"))
    assert reply["error"]["data"] == {"http_status": 401, "error": "unauthorized"}
    assert "doctor" in reply["error"]["message"] and "secret-marker" not in str(reply)
    assert meta["refused"]
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert stdio.remote("https://example.test", None, notification)[0] is None
    assert cli.main(["doctor", "--url", "https://example.test"]) == 1
    err = capsys.readouterr().err
    assert "Host HTTP 401" in err and "doctor" in err
    assert "secret-marker" not in err and "retry after" not in err
    assert opener.open.call_count == 3
