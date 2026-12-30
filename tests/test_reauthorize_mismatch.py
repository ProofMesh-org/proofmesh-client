"""Role and member mismatches, authorization failures and bundled login."""

import os
import subprocess
import sys

import pytest
from reauthorize_helpers import (
    _assert_no_token_leak,
    _other_member,
    _token_path,
    _write_token,
)
from reauthorize_helpers import home as home

from proofmesh_client import bundle, cli, device_login


def test_issue_87_plain_rejects_and_reauthorize_self_heals_without_revoking_prover(home, fake_host, capsys):
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 0
        planner_path = _token_path(home, host.origin, "m1", "planner")
        prover_path = _token_path(home, host.origin, "m1", "prover")
        prover_bytes = prover_path.read_bytes()
        device_login.atomic_write(planner_path, prover_bytes)
        host.requests.clear(); host.mcp_auth.clear()
        assert cli.main(["login", "--url", host.origin, "--install", "3"]) == 1
        captured = _assert_no_token_leak(capsys); assert "不匹配" in captured.err and "--reauthorize" in captured.err
        assert planner_path.read_bytes() == prover_bytes and prover_path.read_bytes() == prover_bytes
        assert not any(path == "/auth/github/device/start" for _, path, _ in host.requests); host.requests.clear()
        assert cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"]) == 0; _assert_no_token_leak(capsys)
        assert planner_path.read_text(encoding="utf-8").strip() == "pmt_planner"
        assert prover_path.read_bytes() == prover_bytes and any(path == "/auth/github/device/start" for _, path, _ in host.requests)
        assert not any(path.endswith("/pat_prover/revoke") for _, path, _ in host.requests); assert host.mcp_auth == ["Bearer pmt_planner"] * 2


@pytest.mark.parametrize("case", ["wrong_role", "wrong_member", "health_not_ok"])
def test_reauthorize_replaces_mismatched_pat(home, fake_host, capsys, case):
    fake_host.device_pats["planner"]["token"] = "pmt_new_planner"
    if case == "wrong_role":
        old_token = fake_host.device_pats["prover"]["token"]
    elif case == "wrong_member":
        old_token = "pmt_m2_planner"
        _other_member(fake_host)
    else:
        old_token = "pmt_stale_planner"
        fake_host.get_results["/api/health"] = (200, {"ok": False})

    with fake_host as host:
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), old_token)
        old_bytes = planner_path.read_bytes()

        rc = cli.main(["login", "--url", host.origin, "--install", "3"])
        assert rc == 1
        captured = _assert_no_token_leak(capsys)
        assert "--reauthorize" in captured.err
        assert not any(p == "/auth/github/device/start" for _, p, _ in host.requests)
        assert not any(p == "/mcp" for _, p, _ in host.requests)
        assert planner_path.read_bytes() == old_bytes

        host.requests.clear()
        rc = cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"])
        assert rc == 0
        _assert_no_token_leak(capsys)
        assert any(p == "/auth/github/device/start" for _, p, _ in host.requests)
        assert any(p == "/mcp" for _, p, _ in host.requests)
        assert host.mcp_auth == ["Bearer pmt_new_planner"] * 2
        assert planner_path.read_text(encoding="utf-8").strip() == "pmt_new_planner"


def test_multi_role_plain_rejects_and_reauthorize_replaces_only_mismatched(home, fake_host, capsys):
    old_prover = "pmt_old_prover"
    fake_host.device_pats["prover_old"] = {
        "member_id": "m1", "role": "prover", "roles": ["prover"],
        "token_id": "pat_old_prover", "token": old_prover,
    }
    fake_host.device_pats["prover"]["token"] = "pmt_extra_prover"
    fake_host.device_pats["planner"]["token"] = "pmt_new_planner"

    with fake_host as host:
        prover_path = _write_token(_token_path(home, host.origin, "m1", "prover"), old_prover)
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), old_prover)
        prover_bytes = prover_path.read_bytes()
        planner_bytes = planner_path.read_bytes()

        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 1
        captured = _assert_no_token_leak(capsys)
        assert "--reauthorize" in captured.err
        assert not any(p.startswith("/auth/") for _, p, _ in host.requests)
        assert not any(p == "/mcp" for _, p, _ in host.requests)
        assert prover_path.read_bytes() == prover_bytes
        assert planner_path.read_bytes() == planner_bytes

        host.requests.clear()
        host.mcp_calls.clear()
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3", "--reauthorize"]) == 0
        _assert_no_token_leak(capsys)
        assert prover_path.read_bytes() == prover_bytes
        assert planner_path.read_text(encoding="utf-8").strip() == "pmt_new_planner"
        revokes = [p for _, p, _ in host.requests if p.endswith("/revoke")]
        assert revokes == ["/api/me/tokens/pat_prover/revoke"]
        assert len(host.mcp_calls) == 4
        assert host.mcp_auth == ["Bearer pmt_new_planner"] * 2 + ["Bearer " + old_prover] * 2


def test_two_member_dirs_plain_install_still_refuses_mismatch(home, fake_host, capsys):
    with fake_host as host:
        m1_planner = _write_token(
            _token_path(home, host.origin, "m1", "planner"),
            fake_host.device_pats["prover"]["token"],
        )
        _token_path(home, host.origin, "m2", "prover").parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        old_bytes = m1_planner.read_bytes()

        assert cli.main(["login", "--url", host.origin, "--install", "3"]) == 1
        captured = _assert_no_token_leak(capsys)
        assert "--reauthorize" in captured.err
        assert any(p == "/auth/github/device/start" for _, p, _ in host.requests)
        assert m1_planner.read_bytes() == old_bytes
        assert not any(p == "/mcp" for _, p, _ in host.requests)


@pytest.mark.parametrize("failure", ["auth_denied", "planner_403", "mismatched_issued", "health_503"])
def test_reauthorize_preserves_mismatched_credential_on_auth_or_host_failure(
    home, fake_host, monkeypatch, capsys, failure
):
    old_token = fake_host.device_pats["prover"]["token"]
    if failure == "auth_denied":
        orig_request = device_login.request

        def deny_poll(url, path, token=None, data=None):
            if path == "/auth/github/device/poll":
                return {"status": "access_denied"}
            return orig_request(url, path, token, data)

        monkeypatch.setattr(device_login, "request", deny_poll)
    elif failure == "planner_403":
        fake_host.device_pats = {"prover": fake_host.device_pats["prover"]}
    elif failure == "mismatched_issued":
        fake_host.device_pats["planner"] = {
            "member_id": "m1", "role": "prover", "token_id": "pat_bad", "token": "pmt_bad_role",
        }
    else:
        fake_host.get_results["/api/health"] = (503, {"error": "unavailable"})

    with fake_host as host:
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), old_token)
        old_bytes = planner_path.read_bytes()

        assert cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"]) == 1
        _assert_no_token_leak(capsys)
        assert planner_path.read_bytes() == old_bytes
        assert not any(p == "/mcp" for _, p, _ in host.requests)


def test_non_install_login_never_overwrites_existing_even_with_reauthorize(
    home, fake_host, capsys, tmp_path
):
    mismatched = fake_host.device_pats["prover"]["token"]
    default_token = _write_token(home / ".config/proofmesh/token", mismatched)
    custom_token = _write_token(tmp_path / "custom.token", mismatched)
    default_bytes = default_token.read_bytes()
    custom_bytes = custom_token.read_bytes()

    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--role", "planner", "--reauthorize"]) == 1
        _assert_no_token_leak(capsys)
        assert default_token.read_bytes() == default_bytes

        args = ["login", "--url", host.origin, "--role", "planner", "--token-out", str(custom_token)]
        assert cli.main([*args, "--reauthorize"]) == 1
        _assert_no_token_leak(capsys)
        assert custom_token.read_bytes() == custom_bytes


def test_bundle_wrong_role_switch(home, fake_host, tmp_path):
    bundle.build(tmp_path)
    with fake_host as host:
        cmd = [sys.executable, "-I", "-X", "utf8", str(tmp_path / "client.pyz"), "login", "--url", host.origin,
               "--proxy", "direct", "--install"]

        def run(expected, *args):
            result = subprocess.run([*cmd, *args], cwd=home, capture_output=True, timeout=30)
            assert b"pmt_" not in result.stdout + result.stderr
            assert result.returncode == expected, result.stderr

        run(0, "1", "3")
        planner = _token_path(home, host.origin, "m1", "planner")
        prover = planner.with_name("prover.token")
        original = planner.read_bytes()
        planner.write_bytes(prover.read_bytes())
        host.mcp_auth.clear()
        run(1, "3")
        assert not host.mcp_auth and planner.read_bytes() == prover.read_bytes()
        run(0, "3", "--reauthorize")
        assert host.mcp_auth == ["Bearer pmt_planner"] * 2
        assert planner.read_bytes() == original
        if os.name != "nt":
            host.mcp_auth.clear()
            planner.chmod(0o644)
            run(1, "3", "--reauthorize")
            assert planner.read_bytes() == original
            planner.unlink()
            planner.symlink_to(home / "missing")
            run(1, "3", "--reauthorize")
            assert planner.is_symlink() and not host.mcp_auth


def test_validate_extra_before_revoke(home, fake_host, capsys):
    with fake_host as host:
        old = host.device_pats["planner"]
        host.device_pats["old"] = dict(old, roles=["planner"])
        host.device_pats["planner"] = dict(old, role="prover", token="pmt_bad")
        path = _write_token(_token_path(home, host.origin, "m1", "planner"), old["token"])
        assert cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"]) == 1
        _assert_no_token_leak(capsys)
        assert not any(p.endswith("/revoke") or p == "/mcp" for _, p, _ in host.requests)
        assert path.read_text().strip() == old["token"]
