import json

import pytest

from proofmesh_client import cli


def test_cli_surface(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["--help"])
    assert done.value.code == 0
    assert "{mcp,login,doctor,api}" in capsys.readouterr().out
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
        assert "/v1/draft/enroll OK (ready=True)" in out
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
