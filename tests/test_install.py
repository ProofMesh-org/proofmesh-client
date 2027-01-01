import hashlib
import io
import itertools
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from proofmesh_client import bundle, cli, device_login
from fake_host import SETUP_TOKEN

IMAGE = next(line.split()[1] for line in device_login.COMPOSE.splitlines() if line.strip().startswith("image:"))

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

@pytest.mark.parametrize("selection", ["all", "1 4", "4"])
def test_verifier_uses_one_grant_and_only_prover_calls_mcp(home, fake_host, monkeypatch, capsys, selection):
    roles = ["draft_verifier"] if selection == "4" else ["draft_verifier", "prover"]
    fake_host.device_pats = {role: {"role": role, "member_id": "m1", "token": "pmt_" + secrets.token_urlsafe(32)}
                             for role in roles}
    launched, preflights = [], []
    monkeypatch.setattr(sys, "stdin", io.StringIO(selection + "\n"))
    monkeypatch.setattr(device_login, "preflight_verifier", preflights.append)
    monkeypatch.setattr(device_login, "install_verifier", lambda url, path, auto_upgrade=None: launched.append(path.name))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install"]) == 0
    output = capsys.readouterr().out
    starts = [data["roles"] for _, path, data in host.requests if path.endswith("/start")]
    assert starts == [sorted(roles + (["planner"] if selection == "all" else []))]
    assert preflights == [host.origin]
    assert len(fake_host.mcp_calls) == (0 if selection == "4" else 2)
    assert launched == ["draft_verifier.token"]
    assert {p.stem for p in home.rglob("*.token")} == set(roles)
    assert "pmt_" not in output and "pm_device_" not in output
    assert "已通过 GitHub 授权并签发凭据" in output
    if selection == "all":
        assert "已跳过 Planner" in output and "共用" in output and "/api/v4/projects" in output
        assert "当前未开放探索工单认领" not in output

def test_no_planner_grant_no_activation(home, fake_host, capsys):
    fake_host.device_pats = {}
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "3"]) == 1
    assert not any(path in ("/api/github/join", "/auth/github/device/activate") for _, path, _ in host.requests)
    assert not list(home.rglob("*.token"))
    captured = capsys.readouterr()
    assert host.origin + "/account" in captured.out + captured.err
    assert "管理员" in captured.out + captured.err

@pytest.mark.parametrize("args", [["--install", "1", "3"], ["--role", "prover"]])
def test_legacy_setup_rejected_without_followup_requests(home, fake_host, capsys, args):
    fake_host.device_pats = None
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, *args]) == 1
    assert [path for _, path, _ in host.requests] == ["/auth/github/device/start", "/auth/github/device/poll"]
    assert not list(home.rglob("*.token"))
    output = capsys.readouterr()
    assert "升级 Host" in output.err and SETUP_TOKEN not in output.out + output.err

@pytest.mark.parametrize("extra", [["--install", "verifier", "--direct"], ["--role", "trusted_verifier"]])
def test_verifier_shows_independent_service_migration_guide(home, fake_host, capsys, extra):
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, *extra]) == 1
    assert "ProofMesh-Verifier" in capsys.readouterr().err
    assert not host.requests and not list(home.rglob("*.token"))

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


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer")
@pytest.mark.parametrize("failure,exit_code", [("digest-404", 22), ("checksum", 1), ("login", 1)])
def test_failed_reinstall_keeps_previous_client(home, fake_host, tmp_path, failure, exit_code):
    fake_host.bundle = tmp_path / "dist"
    bundle.build(fake_host.bundle)
    target = home / ".local/share/ProofMesh/v3/client.pyz"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"previous installation")
    if failure == "digest-404":
        fake_host.get_results["/client.pyz.sha256"] = (404, {})
    elif failure == "checksum":
        # A valid, executable archive would reach login if verification were skipped.
        fake_host.get_results["/client.pyz.sha256"] = (200, b"0" * 64)
    else:
        fake_host.device_start_error = (403, {"error": "denied"})
    with fake_host as host:
        script = (host.bundle / "install.sh").read_text().replace("__ORIGIN__", host.origin)
        result = subprocess.run(
            ["sh", "-s", "--", "prover"], input=script, text=True, capture_output=True,
            env=dict(os.environ, no_proxy="127.0.0.1", PROOFMESH_PROXY="direct"), timeout=20,
        )
    assert result.returncode == exit_code, result.stderr
    paths = [path for _, path, _ in host.requests]
    assert "/client.pyz" in paths and "/client.pyz.sha256" in paths
    assert [path for path in paths if path.startswith("/auth/")] == (
        ["/auth/github/device/start"] if failure == "login" else []
    )
    assert target.read_bytes() == b"previous installation"
    assert not list(target.parent.glob(".client-*"))
    assert not list(home.rglob("*.token"))


def test_login_never_clobbers_existing_token(home, fake_host):
    token = home / "prover.token"
    original = fake_host.device_pats["prover"]["token"]
    with fake_host as host:
        argv = ["login", "--role", "prover", "--name", "laptop-1", "--url", host.origin,
                "--token-out", str(token)]
        assert cli.main(argv) == 0
        fake_host.device_pats["prover"]["token"] = "pmt_new"
        assert cli.main(argv) == 1
    assert token.read_text().strip() == original
    assert not any(path.endswith("/activate") for _, path, _ in host.requests)

def test_granted_planner_separate_mcp_and_no_private_values(home, fake_host, capsys):
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "2", "3"]) == 0
    text = capsys.readouterr().out
    assert text.count("---------------- 复制开始 ----------------") == 2
    assert text.count("Planner 提示词复制开始") == 1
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
    assert [data["roles"] for _, path, data in host.requests if path.endswith("/start")] == [["prover"], ["planner"]]
    assert first.read_bytes() == initial

def test_wrong_pat_never_publishes_partial_batch(home, fake_host):
    fake_host.device_pats["prover"]["token"] = "wrong"
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 1
    assert not list(home.rglob("*.token"))

def _authorize(monkeypatch, replies, sleep=lambda _: None):
    request = Mock(side_effect=replies)
    monkeypatch.setattr(device_login, "request", request)
    monkeypatch.setattr(device_login.time, "sleep", sleep)
    return device_login.authorize("https://example.org", {"prover"}), request
def test_auth_poll_backoff(monkeypatch):
    slept = []
    replies = [{"interval": 2, "device_code": "d", "expires_in": 120, "user_code": "user"}, {"status": "authorization_pending"}, {"status": "slow_down"}, {"status": "approved", "device_token_version": 1, "setup_token": SETUP_TOKEN}]
    assert _authorize(monkeypatch, replies, slept.append)[0]["setup_token"] == SETUP_TOKEN
    assert slept == [2, 2, 7]
def test_auth_poll_rate_limit_increases_interval(monkeypatch):
    slept = []
    monkeypatch.setattr(device_login.time, "monotonic", lambda: sum(slept))
    replies = [{"interval": 2, "device_code": "d", "expires_in": 120, "user_code": "user"}, HTTPError("https://example.org/auth/github/device/poll", 429, "rate limited", {}, io.BytesIO()), {"status": "approved", "device_token_version": 2, "issued": {}}]
    assert _authorize(monkeypatch, replies, slept.append)[0]["status"] == "approved"
    assert slept == [2, 7]
def test_auth_poll_rejected_status_stops_without_followup(monkeypatch):
    replies = [{"interval": 1, "device_code": "d", "expires_in": 120, "user_code": "user"}, {"status": "denied"}]
    request = Mock(side_effect=replies)
    monkeypatch.setattr(device_login, "request", request)
    with pytest.raises(ValueError, match="授权被拒绝或已过期"):
        device_login.authorize("https://example.org", {"prover"})
    assert request.call_count == 2

@pytest.fixture
def verifier_install(home, monkeypatch):
    path = home / "draft_verifier.token"
    token = "pmt_" + secrets.token_urlsafe(32)
    device_login.atomic_write(path, token)
    events = []
    elapsed = 0

    def sleep(seconds):
        nonlocal elapsed
        assert events[-1] == "pending"
        elapsed += seconds
        assert elapsed <= 27, "Verifier exceeded its post-start probe window"

    def compose(argv, **kwargs):
        assert token not in str(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            events.append("inspect")
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"]:
            assert "--network=none" in argv and "--cap-drop=ALL" in argv and token not in str(argv)
            events.append("probe")
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert argv[:2] == ["docker", "compose"]
        if "down" not in argv:
            assert kwargs["check"]
        env = kwargs["env"]
        assert "PM_DRAFT_PAT" not in env and "PM_VERIFY_WORKER_TOKEN" not in env
        assert "PM_VERIFY_URL" not in env and "PROOFMESH_TOKEN" not in env
        assert env["COMPOSE_DISABLE_ENV_FILE"] == "1"
        assert all(token not in p.read_text() for p in home.glob("*.yml"))
        assert all(token not in p.read_text() for p in home.glob("*.json"))
        if "up" in argv:
            assert "--force-recreate" in argv and "--remove-orphans" in argv and "--wait" in argv
            events.append("up")
        elif "down" in argv:
            events.append("down")
        else:
            assert "pull" in argv
            events.append("pull")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def install(ready_after=0):
        def enroll(url, route, bearer, data):
            assert route == "/v1/enroll" and bearer == token
            started = "up" in events
            ready = started and elapsed >= ready_after
            events.append("ready" if ready else "pending" if started else "register")
            return {"worker_id": "a" * 64, "worker_alias": "draft-1234567890ab",
                    "ready": ready}

        monkeypatch.setattr(device_login, "request", enroll)
        device_login.install_verifier("https://example.org", path)
        return events

    install.events = events
    monkeypatch.setenv("PROOFMESH_TOKEN", secrets.token_urlsafe(32))
    monkeypatch.setenv("PM_DRAFT_PAT", "ambient-secret-must-be-stripped")
    monkeypatch.setattr(device_login.time, "sleep", sleep)
    monkeypatch.setattr(subprocess, "run", compose)
    return install

def test_verifier_probes_after_start_and_stops_when_ready(verifier_install, home):
    assert verifier_install() == ["register", "pull", "probe", "up", "ready"]
    assert not list(home.glob("*.next.yml"))

def test_verifier_accepts_readiness_at_timeout(verifier_install):
    verifier_install(ready_after=27)

def test_verifier_rejects_late_readiness(verifier_install, home):
    with pytest.raises(ValueError, match="尚未确认"):
        verifier_install(ready_after=28)
    events = verifier_install.events
    assert events[:4] == ["register", "pull", "probe", "up"]
    assert events[-1] == "down" and "pending" in events
    assert not list(home.glob("*.next.yml"))
    assert not (home / "participant.yml").exists()
    assert not (home / "participant.override.yml").exists()
    assert not (home / "participant.json").exists()
    assert (home / "draft_verifier.token").exists()

def test_verifier_maintenance_commands_do_not_expose_token(verifier_install, home, capsys):
    verifier_install()
    out = capsys.readouterr().out
    assert "已确认验证节点注册" in out and "13 分钟" in out and "自动升级" in out
    assert "docker compose -p pm-draft-" in out and "participant.override.yml" in out
    assert "participant.auto-upgrade.yml" in out
    assert "ps" in out and "logs -f" in out and "up -d --force-recreate" in out and "down" in out
    assert (home / "draft_verifier.token").read_text().strip() not in out

def test_verifier_compose_defaults_and_secret_mount(verifier_install, home):
    verifier_install()
    path = home / "draft_verifier.token"
    token = path.read_text().strip()
    base_yml = (home / "participant.yml").read_text()
    assert "PM_VERIFY_LEAN_MEMORY_MB:-8192" in base_yml and "stop_grace_period: 780s" in base_yml
    assert "PM_VERIFY_DRAIN_TIMEOUT_SECS:-750" in base_yml
    assert "read_only: true" in base_yml and "PM_VERIFY_WORKSPACE_LOCK:-/tmp/proofmesh-workspace.lock" in base_yml
    assert all(k not in base_yml for k in ("PM_VERIFY_URL:", "PM_VERIFY_WORKER_TOKEN:", "PM_VERIFY_WORKER_ID:"))
    assert re.fullmatch(r"ghcr\.io/proofmesh-org/proofmesh-verifier:participant-v3\.\d+\.\d+", IMAGE)
    assert IMAGE in base_yml and (home / "participant.auto-upgrade.yml").exists()
    overlay = json.loads((home / "participant.override.yml").read_text())
    verifier = overlay["services"]["verifier"]
    assert "entrypoint" not in verifier and verifier["stop_grace_period"] == "780s"
    assert verifier["environment"] == {
        "PM_VERIFY_URL": "https://example.org",
        "PM_VERIFY_WORKER_ID": "draft-1234567890ab",
        "PM_VERIFY_WORKER_TOKEN_FILE": "/run/secrets/draft_pat",
        "PM_VERIFY_HEARTBEAT_FILE": "/tmp/proofmesh-heartbeat",
    }
    assert verifier["secrets"] == ["draft_pat"]
    assert overlay["secrets"] == {"draft_pat": {"file": str(path.resolve())}}
    assert verifier["labels"]["com.centurylinklabs.watchtower.enable"] == "false"
    assert verifier["labels"]["com.centurylinklabs.watchtower.scope"].startswith("pm-draft-")
    assert verifier["healthcheck"]["start_period"] == "180s"
    assert verifier["ulimits"]["core"] == {"soft": 0, "hard": 0}
    meta = json.loads((home / "participant.json").read_text())
    assert meta["auto_upgrade"] is True and meta["secret_mode"] == "file" and token not in json.dumps(meta)
    assert meta["image"] == device_login.AUTO_IMAGE
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600

def test_interactive_prover_skips_verifier_notice(home, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("1\n"))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install"]) == 0
    assert "PM_VERIFY_URL" not in capsys.readouterr().out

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
def test_powershell_install_and_reinstall(home, fake_host, monkeypatch):
    # A second launcher later on PATH must not shadow the working one.
    launcher = "py.exe" if shutil.which("py.exe") else "python.exe"
    (home / launcher).touch()
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + str(home))
    fake_host.bundle = home / "dist"
    bundle.build(fake_host.bundle)
    with fake_host as host:
        script = (host.bundle / "install.ps1").read_text().replace("__ORIGIN__", host.origin)
        installer = home / "install.ps1"
        installer.write_text(script, encoding="utf-8-sig")
        for attempt in range(2):
            if attempt:
                # An unavailable launcher default must not block versioned probes.
                monkeypatch.delenv("PYLAUNCHER_ALLOW_INSTALL", raising=False)
                monkeypatch.setenv("PY_PYTHON", "3.0")
            subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(installer), "1", "2"], timeout=40, check=True)
            assert (home / "ProofMesh/v3/client.pyz").read_bytes() == (host.bundle / "client.pyz").read_bytes()
    assert sum(path.endswith("/start") for _, path, _ in host.requests) == 1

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

def _install_prover(host):
    args = ["login", "--url", host.origin, "--install", "prover"]
    assert cli.main(args) == 0
    return args
def _change_token_during_reauth(monkeypatch, token_path):
    original = device_login.valid_device
    changed = [False]

    def valid_device(url, path, member, role, expired=None):
        result = original(url, path, member, role, expired)
        if expired is not None and not result and not changed[0]:
            token_path.write_text("pmt_external_change", encoding="utf-8")
            changed[0] = True
        return result

    monkeypatch.setattr(device_login, "valid_device", valid_device)

def test_reinstall_stops_on_health_outage_without_using_saved_token(home, fake_host):
    with fake_host as host:
        args = _install_prover(host)
        token = next(home.rglob("prover.token"))
        original = token.read_bytes()
        host.requests.clear()
        host.get_results["/api/health"] = (503, {})
        assert cli.main(args) == 1
        assert token.read_bytes() == original
        assert [path for _, path, _ in host.requests] == ["/api/health"]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("granted", [True, False], ids=["rotated", "denied"])
def test_revoked_credential_never_reaches_mcp(home, fake_host, capsys, status, granted):
    with fake_host as host:
        args = _install_prover(host)
        token = next(home.rglob("prover.token"))
        original = token.read_bytes()
        host.requests.clear()
        host.mcp_auth.clear()
        host.get_results["/api/health"] = (status, {})
        host.device_pats["prover"]["token"] = "pmt_rotated"
        if not granted:
            host.device_poll_error = (403, {"error": "access denied"})
        assert cli.main(args) == (0 if granted else 1)
    assert host.requests[0][1] == "/api/health"
    assert any(path.endswith("/poll") for _, path, _ in host.requests)
    assert host.mcp_auth == (["Bearer pmt_rotated"] * 2 if granted else [])
    if granted:
        assert token.read_text().strip() == "pmt_rotated"
    else:
        assert token.read_bytes() == original
    captured = capsys.readouterr()
    assert "pmt_" not in captured.out + captured.err


def test_partial_reinstall_omits_revoked_role_when_host_denies_refresh(home, fake_host):
    with fake_host as host:
        args = ["login", "--url", host.origin, "--install", "prover", "planner"]
        assert cli.main(args) == 0
        planner = next(home.rglob("planner.token"))
        original = planner.read_bytes()
        host.protected = True  # Unknown tokens fail health checks with 401.
        del host.device_pats["planner"]
        host.token = host.device_pats["prover"]["token"]
        host.requests.clear()
        host.mcp_auth.clear()
        assert cli.main(args) == 0
    assert [body["roles"] for _, path, body in host.requests if path.endswith("/start")] == [["planner"]]
    assert host.mcp_auth == ["Bearer " + host.token] * 2
    assert planner.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_cached_credential_permissions_before_network_use(home, fake_host, capsys):
    with fake_host as host:
        previous = os.umask(0o022)
        try:
            args = _install_prover(host)
        finally:
            os.umask(previous)
        token = next(home.rglob("prover.token"))
        assert token.parent.stat().st_mode & 0o777 == 0o700
        assert token.stat().st_mode & 0o777 == 0o600
        host.requests.clear()
        for mode in (0o640, 0o604, 0o620, 0o602):
            token.chmod(mode)
            assert cli.main(args) == 1, oct(mode)
            assert not host.requests
            captured = capsys.readouterr()
            assert "chmod 600" in captured.err and "pmt_" not in captured.out + captured.err


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("component", ["host", "member", "token"])
def test_reinstall_refuses_link_to_valid_external_credentials(home, fake_host, tmp_path, component):
    with fake_host as host:
        args = _install_prover(host)
        token = next(home.rglob("prover.token"))
        original = token.read_bytes()
        link = {"host": token.parent.parent, "member": token.parent, "token": token}[component]
        outside = link.rename(tmp_path / "outside")
        link.symlink_to(outside, target_is_directory=outside.is_dir())
        host.requests.clear()
        assert cli.main(args) == 1
        assert not any(path in ("/api/health", "/mcp") for _, path, _ in host.requests)
        assert link.is_symlink() and token.read_bytes() == original


def test_expired_credential_changed_during_reauth_is_not_overwritten(home, fake_host, monkeypatch):
    with fake_host as host:
        args = _install_prover(host)
        token_path = next(home.rglob("prover.token"))
        fake_host.device_pats["prover"]["token"] = "pmt_reissued_test_token"
        host.get_results["/api/health"] = (401, {})
        _change_token_during_reauth(monkeypatch, token_path)
        assert cli.main(args) == 1

    assert token_path.read_text(encoding="utf-8").strip() == "pmt_external_change"

def test_install_mcp_failure_returns_nonzero_without_exposing_token(home, monkeypatch, capsys):
    token = "pmt_install_failure_test_token"
    token_path = home / "prover.token"
    device_login.atomic_write(token_path, token)
    def fail_remote(_url, received_token, _message, timeout=1100):
        assert received_token == token and timeout == 30
        raise HTTPError("https://example.org/mcp", 503, "temporary failure", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(device_login.stdio, "remote", fail_remote)
    assert device_login.finish_install("https://example.org", {"prover": token_path}, {"prover"}) == 1
    captured = capsys.readouterr()
    assert "HTTP 503" in captured.err and token not in captured.out + captured.err
    assert token_path.read_text(encoding="utf-8").strip() == token

def test_reinstall_never_guesses_between_accounts(home, fake_host):
    with fake_host as host:
        args = _install_prover(host)
        folder = next(home.rglob("prover.token")).parent
        (folder.parent / b"other".hex()).mkdir()
        host.requests.clear()
        assert cli.main(args) == 0
        assert host.requests[0][1].endswith("/start")

@pytest.mark.parametrize("proxy", [
    None, "direct", "http://127.0.0.1:7890", "http://alice@proxy.example", "http://alice:secret@proxy.example:8080",
])
def test_installed_console_command_format(home, monkeypatch, capsys, proxy):
    path = home / ("ab" * 64) / ("cd" * 32) / "prover.token"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "argv", ["proofmesh-client.exe"])
    device_login.show_config("https://example.org", "prover", path, proxy=proxy)
    output = capsys.readouterr()
    assert "command：proofmesh-client" in output.out and 'args：["mcp",' in output.out
    if proxy and "@" in proxy:
        assert "--proxy" not in output.out and "HTTPS_PROXY" in output.err
        assert "alice" not in output.out + output.err and "secret" not in output.out + output.err
    elif proxy:
        assert f'"--proxy", "{proxy}"' in output.out

@pytest.mark.parametrize("role", ["prover", "planner"])
def test_config_explains_mcp_reload_for_manual_and_agent_setup(home, capsys, role):
    device_login.show_config("https://example.org", role, home / f"{role}.token")
    manual, rest = capsys.readouterr().out.split("复制开始", 1)
    agent = rest.split("复制结束", 1)[0]
    for instructions in (manual, agent):
        assert "刷新 MCP 连接" in instructions and "重启客户端" in instructions
    assert agent.index("刷新 MCP 连接") < agent.index("initialize") < agent.index("tools/list")
    assert "暂时不要领取任务" in agent


def test_device_pat_one_grant_multiple_roles(home, fake_host, capsys):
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

def test_device_pat_add_role_skips_valid_existing_tokens_without_revoke(home, fake_host, monkeypatch, capsys):
    fake_host.device_pats = {
        role: {"member_id": "m1", "role": role, "token_id": "pat_" + role,
               "token": "pmt_" + secrets.token_urlsafe(32)}
        for role in ("draft_verifier", "prover")
    }
    monkeypatch.setattr(device_login, "preflight_verifier", lambda url: None)
    monkeypatch.setattr(device_login, "install_verifier", lambda url, path, auto_upgrade=None: None)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
        initial_verifier = next(home.rglob("draft_verifier.token")).read_bytes()
        host.requests.clear()
        assert cli.main(["login", "--url", host.origin, "--install", "1", "4"]) == 0
        starts = [data["roles"] for _, path, data in host.requests if path.endswith("/start")]
        assert starts == [["prover"]]
        assert not any(path.endswith("/revoke") for _, path, _ in host.requests)
        assert next(home.rglob("draft_verifier.token")).read_bytes() == initial_verifier
        assert next(home.rglob("prover.token")).read_text().strip() == fake_host.device_pats["prover"]["token"]
        host.requests.clear()
        # Re-running 'all' when planner is not granted reuses valid prover + verifier tokens cleanly.
        assert cli.main(["login", "--url", host.origin, "--install", "all"]) == 0
        starts = [data["roles"] for _, path, data in host.requests if path.endswith("/start")]
        assert starts == [["planner"]]
        assert not any(path.endswith("/revoke") for _, path, _ in host.requests)
    assert "已跳过 Planner" in capsys.readouterr().out

def test_reinstall_after_promotion_keeps_same_verifier_pat(home, fake_host, monkeypatch):
    device = {"member_id": "m1", "role": "draft_verifier", "token_id": "pat_v",
              "token": "pmt_" + secrets.token_urlsafe(32)}
    fake_host.device_pats = {"draft_verifier": device}
    monkeypatch.setattr(device_login, "preflight_verifier", lambda url: None)
    monkeypatch.setattr(device_login, "install_verifier", lambda url, path, auto_upgrade=None: None)
    with fake_host as host:
        args = ["login", "--url", host.origin, "--install", "4"]
        assert cli.main(args) == 0
        host.device_pats = {"trusted_verifier": dict(device, role="trusted_verifier")}
        host.requests.clear()
        assert cli.main(args) == 0
        assert not any(path.endswith(("/start", "/revoke")) for _, path, _ in host.requests)
        assert next(home.rglob("draft_verifier.token")).read_text().strip() == device["token"]

def test_device_pat_partial_reuse_rejects_account_mismatch(home, fake_host, monkeypatch, capsys):
    fake_host.device_pats = {
        "prover": {"member_id": "m1", "role": "prover", "token_id": "pat_p",
                   "token": "pmt_" + secrets.token_urlsafe(32)},
    }
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1"]) == 0
        fake_host.device_pats["planner"] = {
            "member_id": "m2", "role": "planner", "token_id": "pat_pl",
            "token": "pmt_" + secrets.token_urlsafe(32),
        }
        # Simulate signing into a different account on the second authorization.
        orig_poll = device_login.authorize
        monkeypatch.setattr(
            device_login,
            "authorize",
            lambda url, roles: {"status": "approved", "member_id": "m2",
                                "issued": {"planner": fake_host.device_pats["planner"]}},
        )
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 1
        monkeypatch.setattr(device_login, "authorize", orig_poll)
    assert "不一致" in capsys.readouterr().err
    assert not list(home.rglob("planner.token"))

def test_install_verifier_skips_pull_when_cached_and_redacts_failure_logs(home, monkeypatch, capsys):
    path = home / "draft_verifier.token"
    token = "pmt_" + secrets.token_urlsafe(32)
    device_login.atomic_write(path, token)
    cmds = []
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: {"worker_id": "draft1", "worker_alias": "draft1", "ready": True})
    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"] or argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            raise subprocess.CalledProcessError(1, argv)
        if "logs" in argv:
            other_pat = "pmt_otherLeakedToken_987654"
            return subprocess.CompletedProcess(argv, 0, f"Draft service HTTP 502 {token} {other_pat}\n", "")
        if "down" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected command: {argv}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="Docker 日志"):
        device_login.install_verifier("https://example.org", path, auto_upgrade=False)
    assert not any("pull" in c for c in cmds)
    assert any("down" in c for c in cmds)
    assert not (home / "participant.yml").exists() and not list(home.glob("*.next.yml"))
    err = capsys.readouterr().err
    assert "Draft service HTTP 502" in err and "[REDACTED]" in err
    assert token not in err and "pmt_otherLeakedToken_987654" not in err

def test_install_verifier_pull_failure_reports_clear_error(home, monkeypatch):
    path = home / "draft_verifier.token"
    device_login.atomic_write(path, "pmt_" + secrets.token_urlsafe(32))
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: {"worker_id": "draft1", "worker_alias": "draft1", "ready": True})
    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if "pull" in argv:
            raise subprocess.CalledProcessError(1, argv)
        raise AssertionError(f"unexpected command: {argv}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="拉取 Verifier 镜像失败"):
        device_login.install_verifier("https://example.org", path)

def test_install_verifier_rejects_legacy_bridge_without_recreating_container(home, monkeypatch):
    path = home / "draft_verifier.token"
    compose = home / "participant.yml"
    overlay = home / "participant.override.yml"
    device_login.atomic_write(path, "pmt_" + secrets.token_urlsafe(32))
    device_login.atomic_write(compose, "legacy-compose")
    device_login.atomic_write(overlay, "legacy-overlay")
    cmds = []
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: {"worker_id": "a" * 64, "ready": True})
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: cmds.append(argv))
    with pytest.raises(ValueError, match="升级.*保留"):
        device_login.install_verifier("https://example.org", path)
    assert cmds == []
    assert compose.read_text() == "legacy-compose"
    assert overlay.read_text() == "legacy-overlay"

def test_preflight_verifier_checks_env_and_endpoint(monkeypatch, capsys):
    from urllib.error import HTTPError
    with pytest.raises(ValueError, match="HTTPS"):
        device_login.preflight_verifier("http://127.0.0.1:8080")
    monkeypatch.setattr(device_login.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="未找到 docker"):
        device_login.preflight_verifier("https://example.org")
    monkeypatch.setattr(device_login.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "2.16.9\n", ""))
    with pytest.raises(ValueError, match="2.17"):
        device_login.preflight_verifier("https://example.org")
    def run_perm(argv, **kw):
        if "compose" in argv:
            return subprocess.CompletedProcess(argv, 0, "v2.24.5\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "Got permission denied while trying to connect")
    monkeypatch.setattr(subprocess, "run", run_perm)
    with pytest.raises(ValueError, match="usermod -aG docker"):
        device_login.preflight_verifier("https://example.org")
    def run_down(argv, **kw):
        if "compose" in argv:
            return subprocess.CompletedProcess(argv, 0, "v2.24.5\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "Cannot connect to the Docker daemon")
    monkeypatch.setattr(subprocess, "run", run_down)
    with pytest.raises(ValueError, match="Docker Desktop"):
        device_login.preflight_verifier("https://example.org")
    def run_ok(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, "v2.24.5\n" if "compose" in argv else "", "")
    monkeypatch.setattr(subprocess, "run", run_ok)
    def http_err(code):
        def _req(url, route, *a, **kw):
            raise HTTPError(url + route, code, "err", {}, io.BytesIO(b"{}"))
        return _req
    monkeypatch.setattr(device_login, "request", http_err(405))
    with pytest.raises(ValueError, match="HTTP 405"):
        device_login.preflight_verifier("https://example.org")
    def fallback_404(url, route, *a, **kw):
        if route == "/v1/enroll":
            raise HTTPError(url + route, 404, "not found", {}, io.BytesIO(b"{}"))
        raise HTTPError(url + route, 401, "unauthorized", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(device_login, "request", fallback_404)
    device_login.preflight_verifier("https://example.org")
    def html_reply(url, route, *a, **kw):
        raise json.JSONDecodeError("Expecting value", "<!doctype html>", 0)
    monkeypatch.setattr(device_login, "request", html_reply)
    with pytest.raises(ValueError, match="非 JSON"):
        device_login.preflight_verifier("https://example.org")
    monkeypatch.setattr(device_login, "request", http_err(401))
    device_login.preflight_verifier("https://example.org")
    assert "Docker Compose v2.24.5 可用" in capsys.readouterr().out

def test_preflight_blocks_before_github_oauth(home, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(device_login, "preflight_verifier", lambda url: (_ for _ in ()).throw(ValueError("未找到 docker")))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 1
    assert "未找到 docker" in capsys.readouterr().err
    assert not host.requests

def test_authorize_prints_expiry_and_verification_uri(monkeypatch, capsys):
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)
    replies = iter([
        {"interval": 1, "device_code": "d", "expires_in": 900, "user_code": "ABCD-9999",
         "verification_uri": "https://github.com/login/device"},
        {"status": "approved", "device_token_version": 1, "setup_token": SETUP_TOKEN},
    ])
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: next(replies))
    device_login.authorize("https://example.org", {"draft_verifier"})
    out = capsys.readouterr().out
    assert "ABCD-9999" in out and "15 分钟" in out and "等待浏览器确认" in out

@pytest.mark.skipif(os.name == "nt", reason="POSIX installer")
def test_install_sh_falls_back_to_versioned_python311_plus(home, fake_host, tmp_path):
    fake_host.bundle = tmp_path / "dist"
    bundle.build(fake_host.bundle)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    old_py = fake_bin / "python3"
    old_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    old_py.chmod(0o755)
    (fake_bin / "python3.14").symlink_to(sys.executable)
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
    with fake_host as host:
        script = (host.bundle / "install.sh").read_text().replace("__ORIGIN__", host.origin)
        result = subprocess.run(["sh", "-s", "--", "1"], input=script, env=env,
                                capture_output=True, text=True, timeout=20, check=True)
    assert "prover 的 MCP 代理已连通 Host" in result.stdout

def test_install_ps1_python_downloader_supports_gzip_and_blocks_redirects(tmp_path, ps1_downloader):
    import gzip
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    payload = b"PK\x03\x04fake-client-pyz-bytes"
    digest = hashlib.sha256(payload).hexdigest().encode()
    seen_encodings = []

    class GzipServer(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            seen_encodings.append(self.headers.get("Accept-Encoding"))
            if self.path == "/redir/client.pyz":
                self.send_response(302)
                self.send_header("Location", "/client.pyz")
                self.end_headers()
                return
            raw = payload if self.path.endswith("/client.pyz") else digest
            if "gzip" not in (self.headers.get("Accept-Encoding") or ""):
                self.send_response(429)
                self.end_headers()
                return
            body = gzip.compress(raw)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    out_file = tmp_path / "downloaded.pyz"
    with HTTPServer(("127.0.0.1", 0), GzipServer) as srv:
        t = Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            subprocess.run([sys.executable, "-I", "-", base, str(out_file)],
                           input=ps1_downloader, text=True, check=True, timeout=15)
            assert out_file.read_bytes() == payload
            assert seen_encodings == ["gzip", "gzip"]
            redir = subprocess.run([sys.executable, "-I", "-", base + "/redir", str(tmp_path / "r.pyz")],
                                   input=ps1_downloader, text=True, capture_output=True, timeout=15)
            assert redir.returncode != 0
        finally:
            srv.shutdown()

def test_install_verifier_volume_fallback_and_secret_hygiene(home, monkeypatch, capsys):
    path = home / "draft_verifier.token"
    token = "pmt_" + secrets.token_urlsafe(32)
    device_login.atomic_write(path, token)
    runs = []
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: {"worker_id": "a" * 64, "worker_alias": "draft-vol1", "ready": True})
    def fake_run(argv, **kwargs):
        runs.append((argv, kwargs))
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")  # force Mode B
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            assert kwargs["input"] == (token + "\n").encode("utf-8") and token not in str(argv)
            assert "env" not in kwargs or "PM_DRAFT_PAT" not in kwargs["env"]
            assert "--network=none" in argv and "chown 1000:1000" in argv[-1] and "chmod 0400" in argv[-1]
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        assert token not in str(argv) and "PM_DRAFT_PAT" not in kwargs["env"]
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    device_login.install_verifier("https://example.org", path)
    out = capsys.readouterr().out
    assert token not in out
    overlay = json.loads((home / "participant.override.yml").read_text())
    meta = json.loads((home / "participant.json").read_text())
    vol_name = f"{meta['project']}_pm_draft_pat"
    assert "secrets" not in overlay and "secrets" not in overlay["services"]["verifier"]
    assert overlay["services"]["verifier"]["volumes"] == [
        {"type": "volume", "source": "pm_draft_pat", "target": "/run/secrets", "read_only": True}
    ]
    assert overlay["volumes"] == {"pm_draft_pat": {"name": vol_name, "external": True}}
    assert overlay["volumes"]["pm_draft_pat"]["external"] is True
    assert meta["secret_mode"] == "volume" and token not in json.dumps(meta)
    assert any(f"{vol_name}:/secret" in argv for argv, _ in runs if argv[:2] == ["docker", "run"] and "-i" in argv)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600

def test_install_verifier_auto_upgrade_enable_and_disable_cleanup(home, monkeypatch, capsys):
    path = home / "draft_verifier.token"
    token = "pmt_" + secrets.token_urlsafe(32)
    device_login.atomic_write(path, token)
    cmds = []
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: {"worker_id": "a" * 64, "worker_alias": "draft-wt1", "ready": True})
    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"] or argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert "PM_DRAFT_PAT" not in kwargs["env"] and token not in str(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)

    # Enable auto-upgrade: must pull even when pinned image is cached, emit socket warning, write scoped Watchtower overlay.
    device_login.install_verifier("https://example.org", path, auto_upgrade=True)
    out = capsys.readouterr().out
    assert "/var/run/docker.sock" in out and "root" in out and "自动升级" in out
    assert "participant.auto-upgrade.yml" in out
    assert any("pull" in c for c in cmds)
    auto_file = home / "participant.auto-upgrade.yml"
    auto = json.loads(auto_file.read_text())
    meta = json.loads((home / "participant.json").read_text())
    project = meta["project"]
    assert meta["auto_upgrade"] is True and meta["image"] == device_login.AUTO_IMAGE
    assert str(auto_file) in meta["compose_files"]
    assert auto["services"]["verifier"] == {
        "image": "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v3",
        "labels": {"com.centurylinklabs.watchtower.enable": "true", "com.centurylinklabs.watchtower.scope": project},
    }
    wt = auto["services"]["watchtower"]
    assert wt["image"] == device_login.WATCHTOWER_IMAGE and wt["restart"] == "unless-stopped"
    assert wt["volumes"] == ["/var/run/docker.sock:/var/run/docker.sock"]
    assert "ports" not in wt
    assert wt["environment"] == {
        "WATCHTOWER_LABEL_ENABLE": "true",
        "WATCHTOWER_SCOPE": project,
        "WATCHTOWER_POLL_INTERVAL": "3600",
        "WATCHTOWER_TIMEOUT": "780s",
        "WATCHTOWER_CLEANUP": "true",
    }
    assert wt["labels"] == {"com.centurylinklabs.watchtower.enable": "false", "com.centurylinklabs.watchtower.scope": project}

    # Disable auto-upgrade: must explicitly rm -sf watchtower, delete auto file, and up --remove-orphans back to pinned image.
    cmds.clear()
    device_login.install_verifier("https://example.org", path, auto_upgrade=False)
    out = capsys.readouterr().out
    assert "固定版本" in out and "participant.auto-upgrade.yml" not in out
    assert not auto_file.exists()
    rm_idx = next(i for i, c in enumerate(cmds) if c[-3:] == ["rm", "-sf", "watchtower"])
    up_idx = next(i for i, c in enumerate(cmds) if "up" in c)
    assert rm_idx < up_idx and str(auto_file) in cmds[rm_idx]
    assert "--remove-orphans" in cmds[up_idx] and str(auto_file) not in cmds[up_idx]
    meta = json.loads((home / "participant.json").read_text())
    assert meta["auto_upgrade"] is False and meta["image"] == IMAGE
    assert str(auto_file) not in meta["compose_files"]

    # Manual deletion of auto_file before disabling still runs --remove-orphans without rm -sf.
    cmds.clear()
    device_login.install_verifier("https://example.org", path, auto_upgrade=False)
    assert not any("rm" in c for c in cmds)
    assert any("up" in c and "--remove-orphans" in c for c in cmds)

def test_auto_upgrade_cli_flags_prompt_and_dev_refusal(home, fake_host, monkeypatch, capsys):
    fake_host.device_pats = {"draft_verifier": {"role": "draft_verifier", "member_id": "m1", "token": "pmt_" + secrets.token_urlsafe(32)}}
    monkeypatch.setattr(device_login, "preflight_verifier", lambda url: None)
    seen = []
    orig_install = device_login.install_verifier
    monkeypatch.setattr(device_login, "install_verifier", lambda url, path, **kw: seen.append(kw.get("auto_upgrade")))
    with fake_host as host:
        with pytest.raises(SystemExit):
            cli.main(["login", "--url", host.origin, "--install", "4", "--auto-upgrade", "--no-auto-upgrade"])
        assert cli.main(["login", "--url", host.origin, "--install", "4", "--auto-upgrade"]) == 0
        assert cli.main(["login", "--url", host.origin, "--install", "4", "--no-auto-upgrade"]) == 0
        assert seen == [True, False]
        # Without explicit flags, login defers interactive prompt & existing-state check to install_verifier.
        seen.clear()
        class FakeTTY(io.StringIO):
            def isatty(self): return True
        monkeypatch.setattr(sys, "stdin", FakeTTY("y\n"))
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
        monkeypatch.setattr(sys, "stdin", FakeTTY("\n"))
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
        assert seen == [None, None]
        # DEV build refuses --auto-upgrade before OAuth and skips interactive prompt.
        seen.clear()
        host.requests.clear()
        monkeypatch.setattr(device_login, "__version__", "4.1.0.dev0+g0123456789ab")
        assert cli.main(["login", "--url", host.origin, "--install", "4", "--auto-upgrade"]) == 1
        assert "DEV" in capsys.readouterr().err and not host.requests
        monkeypatch.setattr(sys, "stdin", FakeTTY("y\n"))
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
        assert seen == [None] and "/var/run/docker.sock" not in capsys.readouterr().out
    # DEV image inside COMPOSE also refuses direct install_verifier(..., auto_upgrade=True).
    monkeypatch.setattr(device_login, "__version__", "4.1.0")
    monkeypatch.setattr(device_login, "COMPOSE", device_login.COMPOSE.replace(IMAGE.split(":")[1], "participant-v3-dev-" + "0" * 40))
    tok_path = home / "draft_verifier.token"
    device_login.atomic_write(tok_path, "pmt_" + secrets.token_urlsafe(32))
    with pytest.raises(ValueError, match="DEV"):
        orig_install("https://example.org", tok_path, auto_upgrade=True)

def test_revoked_verifier_pat_rotates_resyncs_volume_and_verifies_new_token(home, fake_host, monkeypatch):
    old_tok = "pmt_" + secrets.token_urlsafe(32)
    new_tok = "pmt_" + secrets.token_urlsafe(32)
    fake_host.device_pats = {"draft_verifier": {"role": "draft_verifier", "member_id": "m1", "token": old_tok}}
    monkeypatch.setattr(device_login, "preflight_verifier", lambda url: None)
    synced, verified = [], []
    orig_req = device_login.request
    orig_install = device_login.install_verifier
    monkeypatch.setattr(device_login, "install_verifier", lambda _url, path, **kw: orig_install("https://example.org", path, **kw))
    def fake_req(url, route, token=None, data=None):
        if route in ("/v1/enroll", "/v1/draft/enroll"):
            verified.append(token)
            return {"worker_id": "a" * 64, "worker_alias": "draft-rot1", "ready": True}
        return orig_req(url, route, token, data)
    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            synced.append(kwargs["input"].decode("utf-8").strip())
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(device_login, "request", fake_req)
    monkeypatch.setattr(subprocess, "run", fake_run)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
        tok_file = next(home.rglob("draft_verifier.token"))
        assert tok_file.read_text().strip() == old_tok and synced == [old_tok]
        # Revoke PAT on host and issue rotated PAT.
        fake_host.device_pats["draft_verifier"]["token"] = new_tok
        host.get_results["/api/health"] = (401, {})
        verified.clear()
        assert cli.main(["login", "--url", host.origin, "--install", "4"]) == 0
        assert tok_file.read_text().strip() == new_tok
        assert synced == [old_tok, new_tok]
        assert verified == [new_tok, new_tok]

@pytest.mark.parametrize("switches,expected", [
    (["-AutoUpgrade"], "--auto-upgrade"),
    (["-NoAutoUpgrade"], "--no-auto-upgrade"),
    (["-AutoUpgrade", "-NoAutoUpgrade"], None),
])
def test_powershell_forwards_upgrade_switches_and_fails_closed(
    home, fake_host, tmp_path, monkeypatch, switches, expected
):
    shell = "powershell.exe" if os.name == "nt" else shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell required to run install.ps1")
    if os.name != "nt":
        (tmp_path / "python.exe").symlink_to(sys.executable)
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PROOFMESH_PROXY", "direct")
    fake_host.bundle = tmp_path / "dist"
    bundle.build(fake_host.bundle)
    # Record the actual installer handoff without starting Docker.
    stub = b"import json,sys; print(json.dumps(sys.argv[1:])); sys.exit(17)"
    fake_host.get_results["/client.pyz"] = (200, stub)
    fake_host.get_results["/client.pyz.sha256"] = (200, hashlib.sha256(stub).hexdigest().encode())
    with fake_host as host:
        script = (host.bundle / "install.ps1").read_text().replace("__ORIGIN__", host.origin)
        installer = home / "install.ps1"
        installer.write_text(script, encoding="utf-8-sig")
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), *switches, "verifier"],
            capture_output=True, timeout=30,
        )
    assert result.returncode != 0
    assert not list(home.rglob(".client-*"))
    if expected:
        assert result.stdout, result.stderr
        args = json.loads(result.stdout)
        assert args[0] == "login" and args[args.index("--install") + 1] == "verifier"
        assert [arg for arg in args if arg in ("--auto-upgrade", "--no-auto-upgrade")] == [expected]
    else:
        assert not result.stdout and b"AutoUpgrade" in result.stderr and b"NoAutoUpgrade" in result.stderr


def test_install_verifier_preserves_auto_upgrade_on_rerun(home, monkeypatch, capsys):
    path = home / "draft_verifier.token"
    device_login.atomic_write(path, "pmt_" + secrets.token_urlsafe(32))
    cmds = []
    monkeypatch.setattr(device_login, "request", lambda *a, **kw: {"worker_id": "a" * 64, "worker_alias": "draft-keep1", "ready": True})
    def fake_run(argv, **kwargs):
        cmds.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    class FakeTTY(io.StringIO):
        def isatty(self): return True
    auto_file = home / "participant.auto-upgrade.yml"
    meta_file = home / "participant.json"

    # Fresh non-interactive install defaults to True (with docker.sock notice).
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    assert "/var/run/docker.sock" in capsys.readouterr().out and auto_file.exists()
    assert json.loads(meta_file.read_text())["auto_upgrade"] is True and json.loads(meta_file.read_text())["image"] == device_login.AUTO_IMAGE
    # Fresh interactive TTY with empty input defaults to True ([Y/n]); 'n' disables.
    auto_file.unlink(); meta_file.unlink()
    monkeypatch.setattr(sys, "stdin", FakeTTY("\n"))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    out = capsys.readouterr().out
    assert "/var/run/docker.sock" in out and "[Y/n]" in out and auto_file.exists() and json.loads(meta_file.read_text())["auto_upgrade"] is True
    auto_file.unlink(); meta_file.unlink()
    monkeypatch.setattr(sys, "stdin", FakeTTY("n\n"))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    out = capsys.readouterr().out
    assert "/var/run/docker.sock" in out and "[Y/n]" in out and not auto_file.exists() and json.loads(meta_file.read_text())["auto_upgrade"] is False
    # Non-interactive re-run after opt-out preserves False; interactive 'y' re-enables.
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    assert not auto_file.exists() and json.loads(meta_file.read_text())["auto_upgrade"] is False
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", FakeTTY("y\n"))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    out = capsys.readouterr().out
    assert "/var/run/docker.sock" in out and "[Y/n]" in out and auto_file.exists() and json.loads(meta_file.read_text())["auto_upgrade"] is True

    # Non-interactive re-run (e.g. PAT rotation) with auto_upgrade=None preserves auto-upgrade.
    cmds.clear()
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    assert not any("rm" in c for c in cmds)
    assert auto_file.exists()
    meta = json.loads(meta_file.read_text())
    assert meta["auto_upgrade"] is True and meta["image"] == device_login.AUTO_IMAGE
    capsys.readouterr()

    # Interactive re-run with empty input preserves auto-upgrade and shows [Y/n] prompt.
    cmds.clear()
    monkeypatch.setattr(sys, "stdin", FakeTTY("\n"))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    out = capsys.readouterr().out
    assert "/var/run/docker.sock" in out and "[Y/n]" in out
    assert not any("rm" in c for c in cmds)
    assert auto_file.exists() and json.loads(meta_file.read_text())["auto_upgrade"] is True

    # Interactive re-run with 'n' explicitly disables auto-upgrade and removes Watchtower.
    cmds.clear()
    monkeypatch.setattr(sys, "stdin", FakeTTY("n\n"))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    assert any(c[-3:] == ["rm", "-sf", "watchtower"] for c in cmds)
    assert not auto_file.exists()
    meta = json.loads(meta_file.read_text())
    assert meta["auto_upgrade"] is False and meta["image"] == IMAGE
    capsys.readouterr()

    # Explicit auto_upgrade=False (--no-auto-upgrade) disables even when auto_file exists.
    device_login.install_verifier("https://example.org", path, auto_upgrade=True)
    assert auto_file.exists()
    cmds.clear()
    device_login.install_verifier("https://example.org", path, auto_upgrade=False)
    assert any(c[-3:] == ["rm", "-sf", "watchtower"] for c in cmds)
    assert not auto_file.exists()
    meta = json.loads(meta_file.read_text())
    assert meta["auto_upgrade"] is False and meta["image"] == IMAGE

    # DEV build never preserves existing auto_file and never prompts.
    device_login.install_verifier("https://example.org", path, auto_upgrade=True)
    assert auto_file.exists()
    cmds.clear()
    capsys.readouterr()
    monkeypatch.setattr(device_login, "__version__", "4.1.0.dev0+g0123456789ab")
    monkeypatch.setattr(sys, "stdin", FakeTTY("y\n"))
    device_login.install_verifier("https://example.org", path, auto_upgrade=None)
    out = capsys.readouterr().out
    assert "/var/run/docker.sock" not in out and "[Y/n]" not in out and "[y/N]" not in out
    assert any(c[-3:] == ["rm", "-sf", "watchtower"] for c in cmds)
    assert not auto_file.exists() and json.loads(meta_file.read_text())["auto_upgrade"] is False
