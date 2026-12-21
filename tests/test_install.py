import io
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
@pytest.mark.parametrize("pat", [True, False])
def test_real_installer_and_generated_command(home, fake_host, tmp_path, pat):
    if pat:
        import secrets
        fake_host.device_pats = {"prover": {"role": "prover", "member_id": "m1",
                                             "token": "pmt_" + secrets.token_urlsafe(32)}}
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer")
def test_verifier_manifest_survives_running_zipapp_rename(home, fake_host, tmp_path, monkeypatch):
    fake_host.roles = ["verifier"]
    fake_host.bundle = tmp_path / "dist"
    bundle.build(fake_host.bundle)
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\ntest "$1" = compose && test -s "$5"\n')
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    with fake_host as host:
        script = (host.bundle / "install.sh").read_text().replace("__ORIGIN__", host.origin)
        subprocess.run(["sh", "-s", "--", "4"], input=script, text=True, timeout=20, check=True)
    assert next(home.rglob("compose.yml")).read_text() == device_login.COMPOSE
    assert (home / ".local/share/ProofMesh/v3/client.pyz").is_file()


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


def test_granted_planner_separate_mcp_and_no_private_values(home, fake_host, capsys):
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "2", "3"]) == 0
    text = capsys.readouterr().out
    assert text.count("复制开始") == 2
    assert "proofmesh-planner" in text
    assert "pm_device_" not in text and SETUP_TOKEN not in text
    assert {p.name for p in home.rglob("*.token")} == {"prover.token", "planner.token"}


def test_reinstall_reuses_prover_without_rotation(home, fake_host, capsys):
    with fake_host as host:
        args = ["login", "--url", host.origin, "--install"]
        assert cli.main(args + ["2"]) == 0
        first = next(home.rglob("prover.token"))
        initial = first.read_bytes()
        assert cli.main(args + ["1", "3"]) == 0
    activations = [data["devices"] for _, path, data in host.requests if path.endswith("/activate")]
    assert [[entry["role"] for entry in devices] for devices in activations] == [["prover"], ["planner"]]
    assert first.read_bytes() == initial


def test_wrong_activation_never_publishes_partial_batch(home, fake_host, monkeypatch):
    real = device_login.request

    def mismatch(url, path, *args, **kwargs):
        response = real(url, path, *args, **kwargs)
        if path.endswith("/activate"):
            response["prover"]["token"] = "wrong"
        return response

    monkeypatch.setattr(device_login, "request", mismatch)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 1
    assert not list(home.rglob("*.token"))


def test_auth_poll_backoff(monkeypatch):
    slept = []
    monkeypatch.setattr(device_login.time, "sleep", slept.append)
    replies = iter([{"interval": 2, "device_code": "d", "expires_in": 120, "user_code": "user"},
                    {"status": "authorization_pending"}, {"status": "slow_down"},
                    {"status": "approved", "device_token_version": 1, "setup_token": SETUP_TOKEN}])
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: next(replies))
    assert device_login.authorize("https://example.org", {"prover"})["setup_token"] == SETUP_TOKEN
    assert slept == [2, 2, 7]


def test_verifier_launch_and_failure_preserve_mcp(home, fake_host, monkeypatch, capsys):
    fake_host.roles = ["prover", "verifier"]
    monkeypatch.setenv("COMPOSE_FILE", "unexpected.yml")
    monkeypatch.setattr(device_login.shutil, "which", lambda name: "docker")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:2] == ["docker", "compose"]
        assert "--wait" in argv
        manifest = Path(argv[argv.index("-f") + 1]).read_text()
        assert "participant-v3.0.0" in manifest and "--no-only-own" in manifest
        assert "COMPOSE_FILE" not in kwargs["env"]
        assert kwargs["env"]["COMPOSE_DISABLE_ENV_FILE"] == "1"
        assert "pm_device_" not in str(argv)
        assert kwargs["env"]["PROOFMESH_TOKEN"].startswith("pm_device_")
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(device_login.subprocess, "run", run)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "4"]) == 1
    assert not any(path.startswith("/verifier/") for _, path, _ in host.requests)
    assert len(calls) == 1 and next(home.rglob("prover.token")).is_file()
    output = capsys.readouterr()
    assert "复制开始" in output.out
    assert "pm_device_" not in output.err and "凭据已保留" in output.err


def test_direct_verifier_only_uses_explicit_worker(home, fake_host, monkeypatch):
    fake_host.roles = ["verifier"]
    worker = home / "worker.pyz"
    worker.touch()
    monkeypatch.setenv("PROOFMESH_WORKER_PYZ", str(worker))
    launched = []
    monkeypatch.setattr(device_login.subprocess, "run", lambda argv, **kwargs: launched.append(argv))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "4", "--direct"]) == 0
    command, = launched
    assert str(worker) in command and "--only-own" in command and "--token-file" in command
    assert "--sandbox-external" not in command
    assert not any(path.startswith("/verifier/") for _, path, _ in host.requests)


@pytest.mark.parametrize(("answers", "direct"), [("4\n\n", False), ("all\n1\n", False), ("1 4\n2\n", True)])
def test_interactive_verifier_choice(home, fake_host, monkeypatch, capsys, answers, direct):
    fake_host.roles = ["prover", "planner", "draft_verifier"]
    launches = []
    monkeypatch.setattr(sys, "stdin", io.StringIO(answers))
    monkeypatch.setattr(device_login, "deploy", lambda url, path, mode: launches.append(mode))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install"]) == 0
    assert launches == [direct]
    output = capsys.readouterr().out
    assert output.count("Verifier 接入方式") == 1
    assert "共享草稿" in output and "仅接本人草稿" in output and "管理员手动授权" in output
    assert "Docker 一键接入" in output and "复用本机已有环境" in output


@pytest.mark.parametrize("answers", ["4\n3\n", "4\n"])
def test_bad_or_interrupted_choice_stops_before_auth(home, fake_host, monkeypatch, answers):
    monkeypatch.setattr(sys, "stdin", io.StringIO(answers))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install"]) == 1
    assert not host.requests and not list(home.rglob("*.token"))


def test_interactive_prover_skips_verifier_choice(home, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("1\n"))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install"]) == 0
    assert "Verifier 接入方式" not in capsys.readouterr().out


def test_interactive_cancel_does_not_replace_install(home, fake_host):
    target = home / "client.pyz"
    target.write_bytes(b"previous installation")
    bundle.build(home / "dist")
    candidate = home / ".client-candidate"
    candidate.write_bytes((home / "dist/client.pyz").read_bytes())
    with fake_host as host:
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", str(candidate), "login",
                                 "--publish", "--url", host.origin, "--install"],
                                input="\n", capture_output=True, encoding="utf-8", check=True)
    assert device_login.MENU in result.stdout
    assert target.read_bytes() == b"previous installation"
    assert not host.requests


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell installer")
def test_powershell_install_and_reinstall(home, fake_host):
    fake_host.bundle = home / "dist"
    bundle.build(fake_host.bundle)
    with fake_host as host:
        script = (host.bundle / "install.ps1").read_text().replace("__ORIGIN__", host.origin)
        installer = home / "install.ps1"
        installer.write_text(script, encoding="utf-8-sig")
        for _ in range(2):
            subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(installer), "1", "2"], timeout=40, check=True)
            assert (home / "ProofMesh/v3/client.pyz").read_bytes() == (host.bundle / "client.pyz").read_bytes()
    assert sum(path.endswith("/activate") for _, path, _ in host.requests) == 1


def test_reinstall_checks_saved_device_before_signin(home, fake_host):
    with fake_host as host:
        args = ["login", "--url", host.origin, "--install"]
        assert cli.main(args + ["prover"]) == 0
        saved = next(home.rglob("prover.token")).read_bytes()
        host.requests.clear()
        assert cli.main(args + ["researcher"]) == 0
        assert host.requests[0][1] == "/api/health"
        assert not any(path.startswith("/auth/") for _, path, _ in host.requests)
        assert cli.main(args + ["prover", "--reauthorize"]) == 0
        assert any(path.endswith("/start") for _, path, _ in host.requests)
        assert not any(path.endswith("/activate") for _, path, _ in host.requests)
        assert next(home.rglob("prover.token")).read_bytes() == saved


def test_reinstall_preserves_credentials_on_host_error_and_refreshes_revoked(home, fake_host):
    with fake_host as host:
        args = ["login", "--url", host.origin, "--install", "prover"]
        assert cli.main(args) == 0
        token = next(home.rglob("prover.token"))
        original = token.read_bytes()
        host.requests.clear()
        host.get_results["/api/health"] = (503, {})
        assert cli.main(args) == 1
        assert token.read_bytes() == original
        assert not any(path.startswith("/auth/") for _, path, _ in host.requests)
        host.get_results["/api/health"] = (401, {})
        assert cli.main(args) == 0
        assert token.read_bytes() != original
        assert any(path.endswith("/activate") for _, path, _ in host.requests)


def test_reinstall_never_guesses_between_accounts(home, fake_host):
    with fake_host as host:
        args = ["login", "--url", host.origin, "--install", "prover"]
        assert cli.main(args) == 0
        folder = next(home.rglob("prover.token")).parent
        (folder.parent / b"other".hex()).mkdir()
        host.requests.clear()
        assert cli.main(args) == 0
        assert host.requests[0][1].endswith("/start")


@pytest.mark.skipif(sys.platform != "linux", reason="Direct Worker requires Linux")
def test_docker_hint_runs_the_published_client_with_checked_device(home, fake_host, tmp_path, monkeypatch, capsys):
    bundle.build(tmp_path)
    archive = tmp_path / "client.pyz"
    monkeypatch.setattr(sys, "argv", [str(archive)])
    monkeypatch.setattr(device_login.shutil, "which", lambda _: None)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "verifier"]) == 1
        retry = shlex.split(capsys.readouterr().err.splitlines()[-1])
        assert retry[:4] == [sys.executable, "-I", str(archive), "login"]
        host.get_results["/api/health"] = (200, {"ok": True, "member_id": "m1", "role": "draft_verifier"})
        host.requests.clear()
        monkeypatch.delenv("PROOFMESH_WORKER_PYZ", raising=False)
        result = subprocess.run(retry, capture_output=True, text=True, timeout=10)
        assert "PROOFMESH_WORKER_PYZ" in result.stderr
        assert [path for _, path, _ in host.requests] == ["/api/health"]


def test_installed_console_and_long_compose_project(home, monkeypatch, capsys):
    from unittest.mock import Mock

    path = home / ("ab" * 64) / ("cd" * 32) / "draft_verifier.token"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "argv", ["proofmesh-client.exe"])
    device_login.show_config("https://example.org", "prover", path.with_name("prover.token"))
    output = capsys.readouterr().out
    assert "command：proofmesh-client" in output and 'args：["mcp",' in output
    monkeypatch.setattr(device_login.shutil, "which", lambda name: "docker")
    monkeypatch.setattr(device_login.stdio, "read_token_file", lambda _: "")
    launch = Mock()
    monkeypatch.setattr(device_login.subprocess, "run", launch)
    device_login.deploy("https://example.org", path, False)
    device_login.deploy("https://example.org", path, False)
    projects = [call.args[0][3] for call in launch.call_args_list]
    assert projects[0] == projects[1] and len(projects[0]) <= 63

def test_device_pat_one_grant_multiple_roles(home, fake_host, capsys):
    import secrets
    fake_host.device_pats = {role: {"member_id": "m1", "role": role, "token_id": "pat_" + role,
                                    "token": "pmt_" + secrets.token_urlsafe(32)}
                             for role in ("planner", "prover")}
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "2", "3"]) == 0
        assert [(path, data) for _, path, data in host.requests if path.startswith("/auth/")] == [
            ("/auth/github/device/start", {"roles": ["planner", "prover"]}),
            ("/auth/github/device/poll", {"device_code": "dev"})]
        for role, device in fake_host.device_pats.items():
            assert next(home.rglob(role + ".token")).read_text().strip() == device["token"]
        assert cli.main(["login", "--url", host.origin, "--install", "1", "2", "3", "--reauthorize"]) == 0
        assert sum(path.endswith("/revoke") for _, path, _ in host.requests) == 2
    assert "pmt_" not in capsys.readouterr().out


def test_device_pat_reject_mixed_members(home, fake_host):
    fake_host.device_pats = {role: {"member_id": member, "role": role, "token": "pmt_" + role}
                             for role, member in [("prover", "m1"), ("planner", "m2")]}
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 1
    assert not list(home.rglob("*.token"))
