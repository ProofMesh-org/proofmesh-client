import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from proofmesh_client import device_auth, device_login, host_checks, verifier_enrollment

URL = "https://example.org"


def test_device_auth_import_does_not_load_deployment_modules():
    subprocess.run(
        [sys.executable, "-S", "-c", """
import sys
from proofmesh_client import device_auth
assert not any(name.startswith("proofmesh_client.verifier_") for name in sys.modules)
"""],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )


def test_cached_member_reuses_only_valid_roles(tmp_path):
    member = tmp_path / b"alice".hex()
    member.mkdir()
    prover = member / "prover.token"
    prover.touch()
    (member / "planner.token").touch()
    checks = []

    def validate(url, path, member, role):
        checks.append((url, path, member, role))
        return role == "prover"

    roles = {"planner", "prover"}
    assert device_auth._cached_devices(tmp_path, URL, roles, validate) == ("alice", {"prover": prover})
    assert checks == [
        (URL, member / "planner.token", "alice", "planner"),
        (URL, prover, "alice", "prover"),
    ]
    (tmp_path / b"bob".hex()).mkdir()
    assert device_auth._cached_devices(tmp_path, URL, roles, validate) == (None, {})
    assert len(checks) == 2


def test_explicit_verifier_login_never_runs_installer(monkeypatch, tmp_path):
    args = SimpleNamespace(
        url=URL, direct=False, install=None, role=["draft_verifier"],
        token_out=tmp_path / "token", reauthorize=False,
    )
    monkeypatch.setattr(device_login.stdio, "configure_network", lambda *a, **kw: None)
    monkeypatch.setattr(device_login, "preflight_verifier", lambda *a: pytest.fail("unexpected Docker"))
    monkeypatch.setattr(device_login, "finish_install", lambda *a, **kw: pytest.fail("unexpected install"))

    def authorize(url, roles):
        assert (url, roles) == (URL, {"draft_verifier"})
        device = {"role": "draft_verifier", "member_id": "alice", "token": "pmt_example"}
        return {"member_id": "alice", "issued": {"draft_verifier": device}}

    monkeypatch.setattr(device_login, "authorize", authorize)
    device_login.login(args)
    assert args.token_out.read_text().strip() == "pmt_example"


def test_mcp_probe_uses_only_the_two_read_only_calls(monkeypatch):
    seen = []

    def remote(url, token, message, timeout):
        seen.append((url, message["id"], message["method"], timeout))
        return {"result": {"tools": [{"name": "example"}]}}, None

    monkeypatch.setattr(host_checks.stdio, "read_token_file", lambda path: "pmt_example")
    monkeypatch.setattr(host_checks.stdio, "remote", remote)
    host_checks.probe_mcp(URL, Path("prover.token"))
    assert seen == [(URL + "/mcp", 1, "initialize", 30), (URL + "/mcp", 2, "tools/list", 30)]


def test_preflight_checks_docker_then_probes_host_once_without_credentials(monkeypatch):
    calls = []

    def run(command, *, capture_output, text, timeout):
        assert capture_output and text and timeout == 10
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "v2.17.0")

    monkeypatch.setattr(device_login.shutil, "which", lambda name: "docker")
    monkeypatch.setattr(device_login.subprocess, "run", run)
    monkeypatch.setattr(device_login, "_worker_enroll", lambda url: calls.append(url))
    device_login.preflight_verifier(URL)
    assert calls == [["docker", "compose", "version", "--short"], ["docker", "info"], URL]


@pytest.mark.parametrize("quarantined", [False, True])
def test_readiness_stops_on_quarantine_or_after_ten_attempts(quarantined):
    calls, sleeps = [], []

    def enroll(url, token):
        calls.append((url, token))
        return {"ready": quarantined, "quarantined": quarantined}

    with pytest.raises(ValueError, match="隔离" if quarantined else "尚未确认"):
        verifier_enrollment.wait_ready(URL, "pmt_example", enroll_fn=enroll, sleep_fn=sleeps.append)
    assert calls == [(URL, "pmt_example")] * (1 if quarantined else 10)
    assert sleeps == ([] if quarantined else [3] * 9)
