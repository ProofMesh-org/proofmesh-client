"""macOS compatibility: a host without systemd must degrade, not crash.

macOS ships no systemd at all, so every systemctl call there raises
FileNotFoundError and leaves a unit file that nothing can read. The client
must treat that as "this platform has no background service" instead of
failing the install with a traceback.

The cases below model a macOS host by removing the systemctl binary, so every
CI runner can verify the macOS behaviour without a macOS machine.
"""

import os
import shutil
import sys
import types

import pytest

from proofmesh_client import client_setup, service


@pytest.fixture
def macos_host(monkeypatch, tmp_path):
    """Model a POSIX host without systemd, the way macOS behaves."""
    fake_os = types.SimpleNamespace(**vars(os))
    fake_os.name = "posix"
    monkeypatch.setattr(service, "os", fake_os)
    monkeypatch.setattr(client_setup, "os", fake_os)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


def units_dir(root):
    return root / "config" / "systemd" / "user"


def test_has_systemctl_is_false_without_the_binary(macos_host):
    assert service.has_systemctl() is False


def test_register_user_unit_refuses_without_systemd(macos_host):
    """A worker service must not be registered where systemd cannot run it."""
    assert service.register_user_unit("proofmesh-worker-gpu-1", "w", ["/usr/bin/true"]) is False
    assert not units_dir(macos_host).exists()


def test_remove_user_unit_deletes_the_unit_without_systemd(macos_host):
    """Removing a worker must drop the unit file even without systemctl."""
    units = units_dir(macos_host)
    units.mkdir(parents=True)
    (units / "proofmesh-worker-gpu-1.service").write_text("[Unit]\n", encoding="utf-8")
    assert service.remove_user_unit("proofmesh-worker-gpu-1") is True
    assert not (units / "proofmesh-worker-gpu-1.service").exists()


def test_register_service_refuses_without_systemd(macos_host):
    """The background client service must report the platform limit."""
    with pytest.raises(ValueError, match="systemd"):
        client_setup.register_service(macos_host / "profile")
    assert not units_dir(macos_host).exists()


def test_prepare_profile_refuses_without_systemd(macos_host):
    """Probing the systemd user environment must not raise FileNotFoundError."""
    with pytest.raises(ValueError, match="systemd"):
        client_setup.prepare_profile("https://team.example", {"member_id": "m1"}, "prover",
                                      agents=None, providers={"codex": "/usr/bin/codex"},
                                      automatic=True)


def test_background_service_is_unsupported_on_macos(monkeypatch):
    """macOS keeps the interactive MCP roles only."""
    fake_sys = types.SimpleNamespace(**vars(sys))
    fake_sys.platform = "darwin"
    monkeypatch.setattr(client_setup, "sys", fake_sys)
    assert client_setup.background_supported() is False


def test_install_explains_that_macos_has_no_background_prover(fake_host, macos_host, monkeypatch):
    """Asking for the background Prover on macOS must name the platform."""
    from proofmesh_client.agent_discovery import Agent
    from proofmesh_client.clients import find

    fake_sys = types.SimpleNamespace(**vars(sys))
    fake_sys.platform = "darwin"
    monkeypatch.setattr(client_setup, "sys", fake_sys)
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    target = macos_host / "config.toml"
    agent = Agent(find("codex"), "codex", target, "/usr/bin/codex")
    monkeypatch.setattr(client_setup, "discover", lambda: [agent])
    fake_host.roles = ["planner", "prover"]
    with fake_host as host:
        with pytest.raises(ValueError, match="不支持后台 Prover"):
            client_setup.install(host.origin, clients="auto", yes=True, role="prover")
