import json

import pytest

from proofmesh_client import cli


def test_cli_surface(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["--help"])
    assert done.value.code == 0
    assert "{mcp,login,doctor,api,olean}" in capsys.readouterr().out
    for cmd in ["provide", "worker", "upgrade", "install", "connect", "status"]:
        with pytest.raises(SystemExit):
            cli.main([cmd])


def test_api_and_doctor(fake_host, capsys, monkeypatch):
    fake_host.protected = True
    monkeypatch.setenv("TEST_TOKEN", fake_host.token)
    assert cli.main(["doctor"]) == 0
    with fake_host as host:
        opts = ["--url", host.origin, "--token-env", "TEST_TOKEN"]
        assert cli.main(["doctor", *opts]) == 0
        host.get_results["/api/runtime"] = (200, {"service": "wrong"})
        assert cli.main(["doctor", *opts]) == 1
        capsys.readouterr()
        assert cli.main(["api", "/api/health", *opts]) == 0
        assert json.loads(capsys.readouterr().out)["ok"]
        for value in [None, {}, {"message": "你好"}]:
            assert cli.main(["api", "/api/echo", *opts, "--data", json.dumps(value)]) == 0
            assert json.loads(capsys.readouterr().out) == value
        count = len(host.requests)
        for path in ("https://example.org", "//example.org", "/\\example.org", "/x#fragment"):
            assert cli.main(["api", path, *opts]) == 1
        assert cli.main(["api", "/api/echo", *opts, "--data", "{"]) == 1
        assert len(host.requests) == count


def test_doctor_checks_draft_enroll_for_draft_verifier(fake_host, capsys, monkeypatch):
    import secrets
    tok = "pmt_" + secrets.token_urlsafe(32)
    fake_host.device_pats = {"draft_verifier": {"member_id": "m1", "role": "draft_verifier", "token": tok}}
    monkeypatch.setenv("TEST_VERIFIER_TOKEN", tok)
    with fake_host as host:
        opts = ["--url", host.origin, "--token-env", "TEST_VERIFIER_TOKEN"]
        assert cli.main(["doctor", *opts]) == 0
        out = capsys.readouterr().out
        assert "verifier enroll OK (ready=True)" in out
        enroll_paths = [p for m, p, _ in host.requests if m == "POST" and p.startswith("/v1/")]
        assert enroll_paths == ["/v1/enroll"]

        # Legacy server without /v1/enroll falls back cleanly on 404 or 405.
        for fallback_code in (404, 405):
            host.requests.clear()
            host.disable_native_enroll = fallback_code
            assert cli.main(["doctor", *opts]) == 0
            assert "verifier enroll OK (ready=True)" in capsys.readouterr().out
            enroll_paths = [p for m, p, _ in host.requests if m == "POST" and p.startswith("/v1/")]
            assert enroll_paths == ["/v1/enroll", "/v1/draft/enroll"]

        host.disable_native_enroll = False
        host.draft_enroll = (405, {"error": "method not allowed"})
        assert cli.main(["doctor", *opts]) == 1
        assert "HTTP 405" in capsys.readouterr().err


def test_doctor_checks_promoted_and_quarantined_worker(fake_host, capsys, monkeypatch):
    import secrets
    token = "pmt_" + secrets.token_urlsafe(32)
    fake_host.device_pats = {"trusted_verifier": {"member_id": "m1", "role": "trusted_verifier", "token": token}}
    monkeypatch.setenv("TEST_VERIFIER_TOKEN", token)
    with fake_host as host:
        opts = ["doctor", "--url", host.origin, "--token-env", "TEST_VERIFIER_TOKEN"]
        host.draft_enroll = (200, {"ready": False, "trusted": True})
        assert cli.main(opts) == 0
        assert "等待自检" in capsys.readouterr().out
        host.draft_enroll = (200, {"ready": True, "trusted": False})
        assert cli.main(opts) == 1
        assert "尚未接通" in capsys.readouterr().err
        host.draft_enroll = (200, {"ready": False, "trusted": False, "quarantined": True})
        assert cli.main(opts) == 1
        assert "熔断隔离" in capsys.readouterr().err

        # Combined PAT (primary role planner + secondary trusted_verifier) also checks enroll.
        fake_host.device_pats = {
            "planner": {
                "member_id": "m1",
                "role": "planner",
                "roles": ["planner", "trusted_verifier"],
                "token": token,
            }
        }
        host.draft_enroll = (200, {"ready": True, "trusted": True})
        assert cli.main(opts) == 0
        assert "可接单" in capsys.readouterr().out


def test_cli_keyboard_interrupt_exits_130(monkeypatch, capsys):
    from proofmesh_client import device_login
    monkeypatch.setattr(device_login, "login", lambda args: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert cli.main(["login", "--url", "https://example.org", "--install", "1"]) == 130
    assert "已取消" in capsys.readouterr().err


def test_cli_surfaces_actionable_400_and_403_errors(fake_host, capsys, monkeypatch, tmp_path):
    from proofmesh_client import device_login
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)
    monkeypatch.setenv("TEST_TOKEN", fake_host.token)
    with fake_host as host:
        opts = ["--url", host.origin, "--token-env", "TEST_TOKEN"]
        host.get_results["/api/bad"] = (400, {"error": "invalid query parameter"})
        assert cli.main(["api", "/api/bad", *opts]) == 1
        err = capsys.readouterr().err
        assert "Host HTTP 400 (invalid query parameter)" in err

        host.get_results["/api/bad-empty"] = (400, {})
        assert cli.main(["api", "/api/bad-empty", *opts]) == 1
        err = capsys.readouterr().err
        assert "Host HTTP 400 (请求无效或参数错误)" in err

        host.get_results["/api/denied"] = (403, {"message": "requires planner role"})
        assert cli.main(["api", "/api/denied", *opts]) == 1
        err = capsys.readouterr().err
        assert "Host HTTP 403" in err and "requires planner role" in err

        host.device_poll_error = (400, {"error": "expired or unknown device code"})
        assert cli.main(["login", "--url", host.origin, "--role", "prover"]) == 1
        err = capsys.readouterr().err
        assert "expired or unknown device code" in err and "重新运行登录命令" in err

        host.device_poll_error = (403, {"error": "GitHub authorization denied or expired"})
        assert cli.main(["login", "--url", host.origin, "--role", "prover"]) == 1
        err = capsys.readouterr().err
        assert "授权失败" in err and "GitHub authorization denied or expired" in err


def test_doctor_skips_default_draft_verifier_surfaces_404_and_upgrade(fake_host, capsys, monkeypatch):
    import secrets
    tok = "pmt_" + secrets.token_urlsafe(32)
    fake_host.device_pats = {
        "prover": {"member_id": "m1", "role": "prover", "roles": ["prover", "draft_verifier"], "token": tok}
    }
    fake_host.draft_enroll = (401, {"error": "unauthorized"})
    monkeypatch.setenv("TEST_PROVER_TOKEN", tok)
    with fake_host as host:
        opts = ["--url", host.origin, "--token-env", "TEST_PROVER_TOKEN"]
        host.get_results["/api/runtime"] = (200, {"service": "ProofMesh", "recommended_client_version": "9.9.9"})
        assert cli.main(["doctor", *opts]) == 0
        io_cap = capsys.readouterr()
        assert "/api/health OK" in io_cap.out and "skipped" in io_cap.out
        assert "9.9.9" in io_cap.err
        assert not [p for m, p, _ in host.requests if m == "POST" and p.startswith("/v1/")]
        host.get_results["/api/tasks/t1/merged"] = (404, {"error": "route_retired", "message": "use /api/tasks/t1?include_proofs=1"})
        assert cli.main(["api", "/api/tasks/t1/merged", *opts]) == 1
        err404 = capsys.readouterr().err
        assert "use /api/tasks/t1?include_proofs=1" in err404 and "[path=/api/tasks/t1/merged]" in err404
        fake_host.device_pats = {"draft_verifier": {"member_id": "m1", "role": "draft_verifier", "token": tok}}
        assert cli.main(["doctor", *opts]) == 1
        err401 = capsys.readouterr().err
        assert "HTTP 401" in err401 and "[path=/v1/" in err401 and "使用 doctor 检查" not in err401


def test_stderr_reconfigure_and_stdio_404_hint(monkeypatch, capsys):
    from io import BytesIO
    from urllib.error import HTTPError
    from proofmesh_client import stdio
    calls = []

    class FakeStream:
        def reconfigure(self, **kw):
            calls.append(kw)
        def write(self, s):
            return len(s)

    with monkeypatch.context() as mp:
        mp.setattr(cli.sys, "stdout", FakeStream())
        mp.setattr(cli.sys, "stderr", FakeStream())
        assert cli.main(["doctor"]) == 0
    assert calls == [{"encoding": "utf-8", "errors": "replace"}] * 2
    exc = HTTPError("https://h/mcp", 404, "Not Found", {}, BytesIO(b'{"error":"route_retired","message":"migrate to /api/tasks/1"}'))
    msg, data = stdio.http_error_details(exc)
    assert "migrate to /api/tasks/1" in msg and data["detail"].startswith("migrate to /api/tasks/1")
    sess = stdio.ProxySession(type("A", (), {"url": "https://h/mcp", "token": "t", "max_calls": None, "max_minutes": None, "auto_release": False})())
    monkeypatch.setattr(stdio, "remote", lambda *a, **k: ({"jsonrpc": "2.0", "id": 1, "result": {}}, {"version": "4.3.1", "client_version": "9.9.9", "tools_hash": None}))
    sess.process_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert "9.9.9" in capsys.readouterr().err
