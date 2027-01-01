import io
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from proofmesh_client import cli, stdio

def denied(delay, status=429):
    return HTTPError("https://example.test", status, "denied", {"Retry-After": delay}, io.BytesIO())

def tool(name, **arguments):
    return {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name, "arguments": arguments}, "id": 8}
def _opener(monkeypatch, responses):
    opener = Mock()
    opener.open.side_effect = responses
    monkeypatch.setattr(stdio, "opener", opener)
    sleep = Mock()
    monkeypatch.setattr(stdio.time, "sleep", sleep)
    return opener, sleep

def _assert_refused(reply, meta, data, code=-32013):
    assert (reply["error"]["code"], reply["error"]["data"], meta["refused"]) == (code, data, True)

@pytest.mark.parametrize("status,delay,timeout", [
    *((429, delay, 10) for delay in ("0", "-1", "3", "60", "not-a-number")),
    (429, "1", 1),  # Backoff would consume the entire timeout.
    *((status, "1", 10) for status in (401, 403, 503)),
])
def test_ineligible_retry_after_never_sleeps_or_replays(monkeypatch, status, delay, timeout):
    opener, sleep = _opener(monkeypatch, denied(delay, status))
    monkeypatch.setattr(stdio.time, "monotonic", lambda: 0.0)
    with pytest.raises(HTTPError) as caught:
        stdio.open_query(Request("https://example.test/api/tasks"), timeout, retryable=True)
    assert caught.value.code == status
    assert opener.open.call_count == 1
    sleep.assert_not_called()


@pytest.mark.parametrize("elapsed", [1.5, 2.5, 3.0], ids=["remaining", "deadline", "overrun"])
def test_retry_charges_request_and_sleep_to_original_timeout(monkeypatch, elapsed):
    now = 0.0
    request = Request("https://example.test/api/tasks")
    response = io.BytesIO(b"[]")
    timeouts = []

    def send(req, timeout):
        nonlocal now
        timeouts.append(timeout)
        if len(timeouts) == 1:
            now += 0.5
            raise denied("1")
        return response

    def backoff(seconds):
        nonlocal now
        now += elapsed

    _, sleep = _opener(monkeypatch, send)
    monkeypatch.setattr(stdio.time, "monotonic", lambda: now)
    sleep.side_effect = backoff
    if elapsed < 2.5:
        assert stdio.open_query(request, 3, retryable=True) is response
        assert timeouts == [3, 1.0]
    else:
        with pytest.raises(HTTPError) as caught:
            stdio.open_query(request, 3, retryable=True)
        assert caught.value.code == 429
        assert timeouts == [3]
    sleep.assert_called_once_with(1)


@pytest.mark.parametrize("client", ["mcp", "api"])
def test_exhausted_backoff_preserves_429_diagnostic(monkeypatch, capsys, client):
    now = 0

    def oversleep(seconds):
        nonlocal now
        now += 30

    opener, sleep = _opener(monkeypatch, denied("1"))
    monkeypatch.setattr(stdio.time, "monotonic", lambda: now)
    sleep.side_effect = oversleep
    if client == "mcp":
        reply, meta = stdio.remote("https://example.test", None, tool("list_work", view="tasks"), timeout=30)
        _assert_refused(reply, meta, {"http_status": 429, "retry_after_seconds": 1})
    else:
        assert cli.main(["api", "/api/tasks", "--url", "https://example.test"]) == 1
        assert "Host HTTP 429; retry after 1s" in capsys.readouterr().err
    sleep.assert_called_once_with(1)
    assert opener.open.call_count == 1


def test_only_get_polling_can_retry(monkeypatch):
    opener, _ = _opener(monkeypatch, [denied("2"), io.BytesIO(b"[]"), denied("1"), denied("60")])
    args = ["api", "/api/tasks?limit=5", "--url", "https://example.test"]
    assert cli.main(args) == 0
    assert cli.main([*args, "--data", "{}"]) == 1
    assert cli.main(args) == 1
    assert opener.open.call_count == 4

def test_notification_and_short_timeout_never_retry(monkeypatch):
    opener, _ = _opener(monkeypatch, [denied("1"), denied("2")])
    notification = tool("list_work", view="tasks")
    del notification["id"]
    with pytest.raises(HTTPError):
        stdio.remote("https://example.test", None, notification)
    reply, _ = stdio.remote("https://example.test", None, tool("list_work", view="tasks"), timeout=1)
    assert reply["error"]["code"] == -32013
    assert opener.open.call_count == 2

@pytest.mark.parametrize("path", [
    "/api/tasks/L-725/notes",
    "/api/v4/projects",
    "/api/v4/projects/goldbach",
    "/api/v4/projects/goldbach/work?limit=20",
    "/api/v4/projects/goldbach/work/w1",
    "/api/v4/projects/goldbach/deliveries",
    "/api/v4/projects/goldbach/deliveries/d1",
    "/api/v4/projects/goldbach/knowledge",
    "/api/v4/projects/goldbach/knowledge/k1",
])
def test_allowed_rest_reads_retry_once_on_get(monkeypatch, path):
    opener, _ = _opener(monkeypatch, [denied("1"), io.BytesIO(b"{}")])
    assert cli.main(["api", path, "--url", "https://example.test"]) == 0
    assert opener.open.call_count == 2

@pytest.mark.parametrize("path", [
    "/api/research/projects",
    "/api/tasks/L-725/explorations?limit=50",
    "/api/tasks//notes",
    "/api/tasks/L-725/sub/notes",
    "/api/tasks/L-725/policy",
    "/api/research/closeout/deliveries",
    "/api/v4/projects//work",
    "/api/v4/projects/goldbach/benches/lean4",
    "/api/v4/projects/goldbach/work/w1/claim",
    "/api/v4/projects/goldbach/work/w1/deliveries",
    "/api/v4/projects/goldbach/deliveries/d1/review",
    "/api/v4/projects/goldbach/unknown",
])
def test_non_whitelisted_rest_paths_do_not_retry(monkeypatch, path):
    opener, _ = _opener(monkeypatch, [denied("1")])
    assert cli.main(["api", path, "--url", "https://example.test"]) == 1
    assert opener.open.call_count == 1

@pytest.mark.parametrize("delay", ["1", "60"])
def test_compression_required_429_is_structured_and_not_replayed(monkeypatch, capsys, delay):
    def comp_err():
        body = io.BytesIO(b'{"error":"compression required","hint":"Send Accept-Encoding: gzip"}')
        return HTTPError("https://example.test", 429, "Too Many Requests", {"Retry-After": delay}, body)

    opener, sleep = _opener(monkeypatch, [comp_err(), comp_err(), comp_err(), denied("30")])

    reply, meta = stdio.remote("https://example.test", None, tool("claim_node"))
    assert opener.open.call_count == 1
    _assert_refused(reply, meta, {"http_status": 429, "error": "compression_required"})

    assert cli.main(["api", "/api/v4/projects", "--url", "https://example.test"]) == 1
    err = capsys.readouterr().err
    assert "Host HTTP 429 (compression required)" in err and "Accept-Encoding: gzip" in err
    assert "retry after" not in err
    poll, _ = stdio.remote("https://example.test", None, tool("list_work", view="tasks"))
    assert poll["error"]["data"] == reply["error"]["data"]
    assert opener.open.call_count == 3
    sleep.assert_not_called()

    assert cli.main(["api", "/api/v4/projects", "--url", "https://example.test"]) == 1
    err = capsys.readouterr().err
    assert "Host HTTP 429; retry after 30s" in err
    assert "compression required" not in err

@pytest.mark.parametrize("name,arguments,cooldown", [
    ("list_work", {"view": "tasks"}, 30),
    ("list_work", {"view": "open_nodes", "task_id": "t"}, 45),
    ("inspect_task", {"view": "summary"}, 60),
    ("search_knowledge", {"scope": "lemmas"}, 45),
    ("manage_lease", {"action": "status"}, 45),
    ("manage_lease", {"action": "list"}, 30),
    ("task_notes", {"action": "list"}, 45),
    ("notices", {"action": "list"}, 30),
    ("replan_node", {"action": "list"}, 45),
])
def test_read_tools_retry_once_and_return_second_cooldown(monkeypatch, name, arguments, cooldown):
    opener, sleep = _opener(monkeypatch, [denied("1"), denied(str(cooldown))])
    reply, meta = stdio.remote("https://example.test", None, tool(name, **arguments))
    sleep.assert_called_once_with(1)
    assert opener.open.call_count == 2
    _assert_refused(reply, meta, {"http_status": 429, "retry_after_seconds": cooldown})


@pytest.mark.parametrize(("name", "arguments"), [
    ("submit_proof", {}),
    ("claim_node", {}),
    ("unknown", {}),
    ("manage_lease", {"action": "renew"}),
    ("task_notes", {"action": "post"}),
    ("notices", {"action": "ack"}),
    ("replan_node", {"action": "execute"}),
    ("replan_node", {"action": "propose"}),
    ("decompose_node", {"mode": "skeleton"}),
    ("manage_task", {"action": "create"}),
    ("submit_proof", {"mode": "draft"}),
])
def test_mutating_and_unknown_tools_never_retry(monkeypatch, name, arguments):
    opener, sleep = _opener(monkeypatch, [denied("1"), denied("1")])
    msg = tool(name, **arguments)
    with pytest.raises(HTTPError):
        stdio.remote("https://example.test", None, msg)
    assert opener.open.call_count == 1
    sleep.assert_not_called()


@pytest.mark.parametrize("args,delay,hint", [
    (["doctor"], None, "稍后重试"),
    (["api", "/api/tasks"], "1", "等待 1 秒"),
    (["api", "/api/tasks", "--data", "{}"], "secret-delay", "稍后重试"),
    (["olean", "list"], "37", "等待 37 秒"),
])
def test_host_maintenance_is_actionable_without_replay(monkeypatch, capsys, args, delay, hint):
    monkeypatch.setattr(stdio, "configure_network", Mock())
    headers = {"Retry-After": delay} if delay is not None else {}
    body = io.BytesIO(b'{"error":"host_maintenance","message":"secret-body"}')
    error = HTTPError("https://example.test", 503, "secret-message", headers, body)
    opener, sleep = _opener(monkeypatch, error)
    assert cli.main([*args, "--url", "https://example.test", "--token", "secret-token"]) == 1
    out, err = capsys.readouterr()
    assert "Host HTTP 503" in err and "维护中" in err and hint in err
    assert "secret" not in out + err and "缓存仓" not in err
    assert opener.open.call_count == 1
    sleep.assert_not_called()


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
