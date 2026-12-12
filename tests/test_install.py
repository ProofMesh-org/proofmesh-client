import itertools
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from proofmesh_client import bundle, cli, device_login
from fake_host import SETUP_TOKEN


@pytest.fixture
def home(monkeypatch, tmp_path):
    path = tmp_path / "有空格 test"
    path.mkdir()
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(path))
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)
    return path


def test_selections():
    for count in range(1, 5):
        for ids in itertools.combinations(range(4), count):
            expected = {device_login.MODES[i] for i in ids}
            assert device_login.select_modes([str(i + 1) for i in ids]) == expected
            assert device_login.select_modes(sorted(expected)) == expected
    assert device_login.select_modes(["all"]) == set(device_login.MODES)
    with pytest.raises(ValueError):
        device_login.select_modes(["5"])


def test_all_filtered_and_delegated_once(home, fake_host, monkeypatch, capsys):
    launched = []
    monkeypatch.setattr(device_login, "deploy", lambda *args: launched.append(args))
    fake_host.roles = ["prover", "draft_verifier"]
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "all"]) == 0
    output = capsys.readouterr().out
    assert "已跳过 Planner" in output and "共用" in output and "当前未开放" in output
    assert "proofmesh-planner" not in output
    assert output.count("复制开始") == 1
    activations = [data for _, path, data in host.requests if path.endswith("/activate")]
    assert len(activations) == 1
    assert {x["role"] for x in activations[0]["devices"]} == {"prover", "draft_verifier"}
    assert len(launched) == 1 and launched[0][1].is_file()
    assert SETUP_TOKEN not in output and "pm_device_" not in output


def test_no_planner_grant_no_activation(home, fake_host):
    fake_host.roles = ["prover"]
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "3"]) == 1
    assert not any(path.endswith("/activate") for _, path, _ in host.requests)
    assert not list(home.rglob("*.token"))


def test_verifier_only_no_prompt(home, fake_host, monkeypatch, capsys):
    fake_host.roles = ["verifier"]
    monkeypatch.setattr(device_login, "deploy", lambda *args: None)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
    assert "MCP" not in capsys.readouterr().out
    assert host.mcp_calls == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer")
def test_real_installer_and_generated_command(home, fake_host, tmp_path):
    fake_host.bundle = tmp_path / "dist"
    bundle.build(fake_host.bundle)
    with fake_host as host:
        script = (host.bundle / "install.sh").read_text().replace("__ORIGIN__", host.origin)
        result = subprocess.run(["sh", "-s", "--", "1", "2"], input=script, capture_output=True,
                                text=True, timeout=20, check=True)
        lines = result.stdout.splitlines()
        command = next(line for line in lines if " -I " in line)
        args = json.loads(next(line for line in lines if line.startswith("args：")).split("：", 1)[1])
        assert shlex.split(command)[1:] == args
        assert Path(args[1]).is_file() and Path(args[-1]).stat().st_mode & 0o777 == 0o600
        assert str(home) in args[1] and "<用户名>" not in result.stdout
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        proxy = subprocess.run(shlex.split(command), input=request + "\n", text=True,
                               capture_output=True, check=True, timeout=10)
        assert json.loads(proxy.stdout)["result"]["tools"]
        old = Path(args[1]).read_bytes()
        (host.bundle / "client.pyz").write_bytes(b"broken")
        assert subprocess.run(["sh", "-s", "--", "1"], input=script, text=True).returncode != 0
        assert Path(args[1]).read_bytes() == old


def test_login_never_clobbers_existing_token(home, fake_host):
    token = home / "verifier.token"
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        argv = ["login", "--role", "draft_verifier", "--name", "gpu-1", "--url", host.origin,
                "--token-out", str(token)]
        assert cli.main(argv) == 0
        assert cli.main(argv) == 1
    assert token.read_text().strip() == device_login.enrollment_token(SETUP_TOKEN, "draft_verifier", "gpu-1")
    assert sum(path.endswith("/activate") for _, path, _ in host.requests) == 1
