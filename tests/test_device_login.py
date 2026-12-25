import io
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from proofmesh_client import device_login, stdio
from proofmesh_client.device_login import available_roles, enrollment_token

VECTORS = json.loads((Path(__file__).resolve().parents[1] / "contract" /
                      "device-token-vectors.json").read_text(encoding="utf-8"))


def _http_error(url, code, body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(raw))


def test_device_token_vectors_match_the_contract():
    for vector in VECTORS["vectors"]:
        assert enrollment_token(vector["setup"], vector["role"], vector["name"]) == vector["token"]


def test_available_roles_expands_admin_and_verifier_grants():
    assert available_roles({"prover"}) == ["prover"]
    assert available_roles({"planner"}) == ["planner", "prover"]
    assert set(available_roles({"admin"})) == {"planner", "prover"}
    assert available_roles({"verifier"}) == []


def test_worker_enroll_prefers_native_and_falls_back_only_on_404_405(monkeypatch):
    seen = []

    def native_ok(url, route, token=None, data=None):
        seen.append(route)
        return {"worker_id": "w1", "ready": True}

    monkeypatch.setattr(device_login, "request", native_ok)
    assert device_login._worker_enroll("https://example.org", "pmt_tok") == {"worker_id": "w1", "ready": True}
    assert seen == ["/v1/enroll"]

    # Fallback ONLY on 404 or 405
    for code in (404, 405):
        seen.clear()

        def fallback(url, route, token=None, data=None, _code=code):
            seen.append(route)
            if route == "/v1/enroll":
                raise _http_error(url + route, _code, {"error": "not found"})
            return {"worker_id": "w1", "ready": True}

        monkeypatch.setattr(device_login, "request", fallback)
        assert device_login._worker_enroll("https://example.org", "pmt_tok") == {"worker_id": "w1", "ready": True}
        assert seen == ["/v1/enroll", "/v1/draft/enroll"]

    # Preflight (token=None) accepts 401 on /v1/enroll without falling back, or after 404 fallback
    seen.clear()

    def preflight_native(url, route, token=None, data=None):
        seen.append(route)
        raise _http_error(url + route, 401, {"error": "credential required"})

    monkeypatch.setattr(device_login, "request", preflight_native)
    assert device_login._worker_enroll("https://example.org") is None
    assert seen == ["/v1/enroll"]

    # 502/503 fail immediately without falling back to /v1/draft/enroll
    for code in (502, 503):
        seen.clear()

        def gateway_err(url, route, token=None, data=None, _code=code):
            seen.append(route)
            raise _http_error(url + route, _code, {"error": "unavailable"})

        monkeypatch.setattr(device_login, "request", gateway_err)
        with pytest.raises(ValueError, match=f"HTTP {code}"):
            device_login._worker_enroll("https://example.org", "pmt_tok")
        assert seen == ["/v1/enroll"]

    # Authenticated 401/403 re-raise HTTPError with unread body intact, no fallback
    seen.clear()

    def auth_err(url, route, token=None, data=None):
        seen.append(route)
        raise _http_error(url + route, 403, {"error": "forbidden"})

    monkeypatch.setattr(device_login, "request", auth_err)
    with pytest.raises(HTTPError) as exc_info:
        device_login._worker_enroll("https://example.org", "pmt_tok")
    assert seen == ["/v1/enroll"]
    assert stdio.error_json(exc_info.value) == {"error": "forbidden"}
    exc_info.value.close()

    # Misconfigured reverse proxy returning 200 HTML -> clean ValueError (no JSONDecodeError)
    seen.clear()

    def html_200(url, route, token=None, data=None):
        seen.append(route)
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    monkeypatch.setattr(device_login, "request", html_200)
    with pytest.raises(ValueError, match="非 JSON"):
        device_login._worker_enroll("https://example.org", "pmt_tok")
    assert seen == ["/v1/enroll"]


def test_authorize_surfaces_actionable_400_and_403_errors(monkeypatch):
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)

    def start_reply():
        return {"interval": 1, "device_code": "dev", "expires_in": 60, "user_code": "ABCD-1234"}

    # Poll 400 (e.g. Host restarted or device code expired) -> clear ValueError with detail
    calls = iter([start_reply(), _http_error("https://example.org/auth/github/device/poll", 400,
                                             {"error": "expired or unknown device code"})])

    def fake_req(url, route, token=None, data=None):
        item = next(calls)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(device_login, "request", fake_req)
    with pytest.raises(ValueError, match=r"expired or unknown device code.*重新运行登录命令"):
        device_login.authorize("https://example.org", {"prover"})

    # Poll 403 (denied) -> clear ValueError with detail (and redacts reflected PATs)
    calls = iter([start_reply(), _http_error("https://example.org/auth/github/device/poll", 403,
                                             {"error": "GitHub authorization denied or expired pmt_secret123"})])
    with pytest.raises(ValueError) as exc_info:
        device_login.authorize("https://example.org", {"prover"})
    assert "GitHub authorization denied or expired" in str(exc_info.value)
    assert "pmt_secret123" not in str(exc_info.value)

    # Poll 403 "no requested role granted" passes through for device_paths() role-skip UX
    calls = iter([start_reply(), _http_error("https://example.org/auth/github/device/poll", 403,
                                             {"error": "no requested role granted"})])
    with pytest.raises(HTTPError) as exc_info:
        device_login.authorize("https://example.org", {"planner"})
    assert exc_info.value.code == 403
    assert stdio.error_json(exc_info.value) == {"error": "no requested role granted"}
    exc_info.value.close()

    # Start 400 / 403 -> clear ValueError
    for code, msg in [(400, "invalid roles"), (403, "registration closed")]:
        calls = iter([_http_error("https://example.org/auth/github/device/start", code, {"error": msg})])
        with pytest.raises(ValueError, match=msg):
            device_login.authorize("https://example.org", {"prover"})
