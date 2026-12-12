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
