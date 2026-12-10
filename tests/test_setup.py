import json
import os

from proofmesh_client import client_setup
from proofmesh_client.device_login import enrollment_token
from proofmesh_client.provider import Connection

from fake_host import MEMBER_TOKEN, SETUP_TOKEN


def test_check_host_accepts_auth_required_health(capsys, fake_host):
    host = fake_host
    host.protected = True
    with host:
        client_setup.check_host(host.origin)
    assert "需要登录" in capsys.readouterr().out


def test_device_login_and_account(capsys, fake_host, monkeypatch):
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    with fake_host as host:
        setup = client_setup.device_login(host.origin)
        assert setup.token == SETUP_TOKEN
        account = client_setup.member_account(setup)
    assert account["member_id"] == "m1"
    assert "ABCD-1234" in capsys.readouterr().out


def test_activate_profiles_derives_matching_device_tokens(tmp_path, fake_host, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    else:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    with fake_host as host:
        directory = client_setup.profile_dir(host.origin, "m1", "prover")
        directory.mkdir(parents=True)
        config = dict(host=host.origin, role="prover", name="laptop", store="plain",
                      client="codex", model="gpt-5.4", slots=1)
        tokens = client_setup.activate_profiles(
            [client_setup.Profile(directory, config, {})],
            Connection(host.origin, SETUP_TOKEN))
    assert tokens["prover"] == enrollment_token(SETUP_TOKEN, "prover", "laptop")
    saved = json.loads((directory / "profile.json").read_text(encoding="utf-8"))
    assert saved["credential"] == tokens["prover"]
    assert not (directory / "pending-profile.json").exists()


def test_install_dry_run_does_not_contact_the_host(capsys, fake_host):
    with fake_host as host:
        client_setup.install(host.origin, clients="none", dry_run=True)
    output = capsys.readouterr().out
    assert "预览 MCP 客户端" in output


def test_profile_directory_is_stable_and_role_scoped(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    first = client_setup.profile_dir("https://team.example", "m1", "prover")
    second = client_setup.profile_dir("https://team.example", "m1", "prover")
    other = client_setup.profile_dir("https://team.example", "m1", "planner")
    assert first == second
    assert first != other


def test_full_install_registers_and_activates_a_profile(tmp_path, fake_host, monkeypatch):
    from proofmesh_client.agent_discovery import Agent
    from proofmesh_client.clients import find

    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    else:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    target = tmp_path / "mcp.json"
    agent = Agent(find("cursor"), "cursor", target, "/usr/bin/cursor")
    monkeypatch.setattr(client_setup, "discover", lambda: [agent])
    monkeypatch.setattr(client_setup, "install_runtime", lambda directory: None)
    monkeypatch.setattr(client_setup, "register", lambda directory, config: "proofmesh-test")
    monkeypatch.setattr(client_setup, "protect", lambda token: token)
    monkeypatch.setattr(client_setup, "unprotect", lambda token: token)
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    with fake_host as host:
        client_setup.install(host.origin, clients="auto", yes=True, role="interactive_prover")
        profiles = list((client_setup.profile_root()).glob("*/profile.json"))
    assert len(profiles) == 1
    saved = json.loads(profiles[0].read_text(encoding="utf-8"))
    assert saved["host"] == host.origin
    assert saved["role"] == "prover"
    assert saved["interactive"] is True
    assert saved["credential"] == enrollment_token(SETUP_TOKEN, saved["role"], saved["name"])
    from proofmesh_client import components
    rows = components.describe()
    assert any(row["type"] == "client" and row["host"] == host.origin for row in rows)


def test_install_with_verifier_requires_worker_arguments(capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["client.pyz", "install", "https://team.example",
                                     "--with-verifier", "--yes", "--role", "interactive-prover"])
    status = client_setup.main()
    assert status == 1
    assert "worker-release" in capsys.readouterr().err
