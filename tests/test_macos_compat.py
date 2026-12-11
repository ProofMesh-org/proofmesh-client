"""macOS compatibility: a host without systemd must degrade, not crash.

macOS ships no systemd at all, so every systemctl call there raises
FileNotFoundError and leaves a unit file that nothing can read. The client
must treat that as "this platform has no background service" instead of
failing the install with a traceback.

The cases below model a macOS host by making the systemctl binary
undiscoverable, so every CI runner can verify the macOS behaviour without a
macOS machine.
"""

import shutil
import subprocess

import pytest

from proofmesh_client import client_setup, service


@pytest.fixture
def no_systemd(monkeypatch, tmp_path):
    """Model a host without systemd, the way macOS behaves."""
    # No systemctl binary: that is all that separates macOS from a Linux host
    # as far as the client is concerned.
    monkeypatch.setattr(shutil, "which", lambda name: None)
    # Not Windows either: Windows registers background services as scheduled
    # tasks, so it never reaches the systemd branch.
    monkeypatch.setattr(client_setup, "windows_host", lambda: False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


def units_dir(root):
    return root / "config" / "systemd" / "user"


def test_has_systemctl_is_false_without_the_binary(no_systemd):
    assert service.has_systemctl() is False


def test_register_user_unit_refuses_without_systemd(no_systemd):
    """A worker service must not be registered where systemd cannot run it."""
    assert service.register_user_unit("proofmesh-worker-gpu-1", "w", ["/usr/bin/true"]) is False
    assert not units_dir(no_systemd).exists()


def test_remove_user_unit_deletes_the_unit_without_systemd(no_systemd):
    """Removing a worker must drop the unit file even without systemctl."""
    units = units_dir(no_systemd)
    units.mkdir(parents=True)
    (units / "proofmesh-worker-gpu-1.service").write_text("[Unit]\n", encoding="utf-8")
    assert service.remove_user_unit("proofmesh-worker-gpu-1") is True
    assert not (units / "proofmesh-worker-gpu-1.service").exists()


def test_remove_user_unit_keeps_the_unit_when_the_stop_fails(no_systemd, monkeypatch):
    """A unit that does not stop keeps its file, so the caller can retry."""
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    units = units_dir(no_systemd)
    units.mkdir(parents=True)
    unit = units / "proofmesh-worker-gpu-1.service"
    unit.write_text("[Unit]\n", encoding="utf-8")

    def refuse(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

    monkeypatch.setattr(service.subprocess, "run", refuse)
    with pytest.raises(subprocess.TimeoutExpired):
        service.remove_user_unit("proofmesh-worker-gpu-1")
    assert unit.exists()


@pytest.mark.parametrize(
    ("failed_command", "expected_commands"),
    [
        ("stop", ["stop"]),
        ("disable", ["stop", "disable"]),
        ("daemon-reload", ["stop", "disable", "daemon-reload"]),
    ],
)
def test_remove_user_unit_keeps_the_unit_on_nonzero_exit(
    no_systemd, monkeypatch, failed_command, expected_commands,
):
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    units = units_dir(no_systemd)
    units.mkdir(parents=True)
    unit = units / "proofmesh-worker-gpu-1.service"
    definition = b"[Service]\nExecStart=/bin/false\n"
    unit.write_bytes(definition)
    called = []

    def run(command, *, check=False, **_):
        verb = command[3] if command[2] == "--no-reload" else command[2]
        called.append(verb)
        if verb == "daemon-reload":
            assert not unit.exists()
        result = subprocess.CompletedProcess(command, int(verb == failed_command))
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(service.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        service.remove_user_unit("proofmesh-worker-gpu-1")
    assert called == expected_commands
    assert unit.read_bytes() == definition

    called.clear()
    failed_command = None
    assert service.remove_user_unit("proofmesh-worker-gpu-1") is True
    assert called == ["stop", "disable", "daemon-reload"]
    assert not list(units.iterdir())


def test_remove_user_unit_accepts_an_already_removed_unit(no_systemd, monkeypatch):
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    called = []

    def run(command, *, check=False, **_):
        called.append(command[2])
        result = subprocess.CompletedProcess(command, 5 if command[2] == "stop" else 0)
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(service.subprocess, "run", run)
    assert service.remove_user_unit("proofmesh-worker-gpu-1") is True
    assert called == ["stop", "daemon-reload"]


def test_remove_user_unit_preserves_backup_if_the_restore_fails(no_systemd, monkeypatch):
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    units = units_dir(no_systemd)
    units.mkdir(parents=True)
    unit = units / "proofmesh-worker-gpu-1.service"
    definition = b"[Service]\nExecStart=/bin/false\n"
    unit.write_bytes(definition)

    def run(command, *, check=False, **_):
        result = subprocess.CompletedProcess(command, int(command[2] == "daemon-reload"))
        if check:
            result.check_returncode()
        return result

    def cannot_restore(*_):
        raise PermissionError("could not restore the unit")

    monkeypatch.setattr(service.subprocess, "run", run)
    monkeypatch.setattr(service.Path, "replace", cannot_restore)
    with pytest.raises(PermissionError, match="could not restore the unit"):
        service.remove_user_unit("proofmesh-worker-gpu-1")
    backups = list(units.glob(".proofmesh-remove-*/" + unit.name))
    assert len(backups) == 1 and backups[0].read_bytes() == definition


def test_remove_user_unit_leaves_an_unexpected_directory_intact(no_systemd, monkeypatch):
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    unit = units_dir(no_systemd) / "proofmesh-worker-gpu-1.service"
    unit.mkdir(parents=True)
    sentinel = unit / "keep"
    sentinel.write_bytes(b"data")

    def no_systemctl_call(*_, **__):
        pytest.fail("should check the path before issuing any systemctl command")

    monkeypatch.setattr(service.subprocess, "run", no_systemctl_call)
    with pytest.raises(OSError, match="unexpected systemd unit file type"):
        service.remove_user_unit("proofmesh-worker-gpu-1")
    assert sentinel.read_bytes() == b"data"


def test_register_service_refuses_without_systemd(no_systemd):
    """The background client service must report the platform limit."""
    with pytest.raises(ValueError, match="systemd"):
        client_setup.register_service(no_systemd / "profile")
    assert not units_dir(no_systemd).exists()


def test_prepare_profile_refuses_without_systemd(no_systemd):
    """Probing the systemd user environment must not raise FileNotFoundError."""
    with pytest.raises(ValueError, match="systemd"):
        client_setup.prepare_profile("https://team.example", {"member_id": "m1"}, "prover",
                                      agents=None, providers={"codex": "/usr/bin/codex"},
                                      automatic=True)


def test_background_service_is_unsupported_on_macos():
    """macOS keeps the interactive MCP roles only."""
    assert client_setup.background_supported("darwin") is False
    assert client_setup.background_supported("win32") is True


def test_install_explains_that_macos_has_no_background_prover(fake_host, no_systemd, monkeypatch):
    """Asking for the background Prover on macOS must name the platform."""
    from proofmesh_client.agent_discovery import Agent
    from proofmesh_client.clients import find

    monkeypatch.setattr(client_setup, "background_supported", lambda: False)
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    target = no_systemd / "config.toml"
    # The .exe spelling keeps the provider visible on a Windows runner too.
    agent = Agent(find("codex"), "codex", target, r"C:\Users\worker\bin\codex.exe")
    monkeypatch.setattr(client_setup, "discover", lambda: [agent])
    fake_host.roles = ["planner", "prover"]
    with fake_host as host:
        with pytest.raises(ValueError, match="不支持后台 Prover"):
            client_setup.install(host.origin, clients="auto", yes=True, role="prover")


def test_restart_service_probes_the_platform_instead_of_a_missing_binary(no_systemd, monkeypatch):
    """--restart must ask the probe first: macOS has no systemctl to call."""
    from proofmesh_client import updater

    def no_systemctl_call(*args, **kwargs):
        pytest.fail("没有 systemctl 时不应调用 systemd")

    monkeypatch.setattr(updater.subprocess, "run", no_systemctl_call)
    assert updater.restart_service(no_systemd / "profile") is False
