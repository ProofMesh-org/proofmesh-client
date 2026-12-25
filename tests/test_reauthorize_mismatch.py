import os

import pytest

from proofmesh_client import cli, device_login


@pytest.fixture
def home(monkeypatch, tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(path))
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)
    return path


def _token_path(home, url, member, role):
    return home / ".config/proofmesh" / url.encode().hex() / member.encode().hex() / f"{role}.token"


def _write_token(path, token):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    device_login.atomic_write(path, token + "\n")
    return path


def _assert_no_token_leak(capsys):
    captured = capsys.readouterr()
    assert "pmt_" not in captured.out + captured.err
    return captured


@pytest.mark.parametrize("case", ["wrong_role", "wrong_member", "health_not_ok"])
def test_reauthorize_replaces_mismatched_pat(home, fake_host, capsys, case):
    fake_host.device_pats["planner"]["token"] = "pmt_new_planner"
    if case == "wrong_role":
        old_token = fake_host.device_pats["prover"]["token"]
    elif case == "wrong_member":
        old_token = "pmt_m2_planner"
        fake_host.device_pats["m2_planner"] = {
            "member_id": "m2",
            "role": "planner",
            "roles": ["planner"],
            "token_id": "pat_m2_planner",
            "token": old_token,
        }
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
        assert planner_path.read_text(encoding="utf-8").strip() == "pmt_new_planner"


def test_multi_role_plain_rejects_and_reauthorize_replaces_only_mismatched(home, fake_host, capsys):
    old_prover = "pmt_old_prover"
    fake_host.device_pats["prover_old"] = {
        "member_id": "m1",
        "role": "prover",
        "roles": ["prover"],
        "token_id": "pat_old_prover",
        "token": old_prover,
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
        fake_host.device_pats = {
            "prover": fake_host.device_pats["prover"],
        }
    elif failure == "mismatched_issued":
        fake_host.device_pats["planner"] = {
            "member_id": "m1",
            "role": "prover",
            "token_id": "pat_bad",
            "token": "pmt_bad_role",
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_reauthorize_refuses_symlink_and_toctou_symlink_swap(home, fake_host, monkeypatch, capsys, tmp_path):
    with fake_host as host:
        planner_path = _token_path(home, host.origin, "m1", "planner")
        planner_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

        regular_target = tmp_path / "outside.txt"
        regular_target.write_bytes(b"keep-me\n")
        planner_path.symlink_to(regular_target)
        for extra in ([], ["--reauthorize"]):
            assert cli.main(["login", "--url", host.origin, "--install", "3", *extra]) == 1
            captured = _assert_no_token_leak(capsys)
            assert "符号链接" in captured.err
            assert planner_path.is_symlink()
            assert regular_target.read_bytes() == b"keep-me\n"

        planner_path.unlink()
        broken_target = tmp_path / "missing.txt"
        planner_path.symlink_to(broken_target)
        for extra in ([], ["--reauthorize"]):
            assert cli.main(["login", "--url", host.origin, "--install", "3", *extra]) == 1
            captured = _assert_no_token_leak(capsys)
            assert "符号链接" in captured.err
            assert planner_path.is_symlink()
            assert not broken_target.exists()

        planner_path.unlink()
        _write_token(planner_path, fake_host.device_pats["prover"]["token"])
        orig_valid = device_login.valid_device

        def swap_after_valid(url, path, member, role, expired=None):
            try:
                return orig_valid(url, path, member, role, expired)
            finally:
                if path == planner_path:
                    path.unlink()
                    path.symlink_to(regular_target)

        monkeypatch.setattr(device_login, "valid_device", swap_after_valid)
        assert cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"]) == 1
        captured = _assert_no_token_leak(capsys)
        assert "符号链接" in captured.err
        assert planner_path.is_symlink()
        assert regular_target.read_bytes() == b"keep-me\n"


def test_reauthorize_toctou_external_modification_aborts_before_any_write(
    home, fake_host, monkeypatch, capsys
):
    fake_host.device_pats["m2_planner"] = {
        "member_id": "m2",
        "role": "planner",
        "roles": ["planner"],
        "token_id": "pat_m2_planner",
        "token": "pmt_m2_planner",
    }
    fake_host.device_pats["m2_prover"] = {
        "member_id": "m2",
        "role": "prover",
        "roles": ["prover"],
        "token_id": "pat_m2_prover",
        "token": "pmt_m2_prover",
    }

    with fake_host as host:
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), "pmt_m2_planner")
        prover_path = _write_token(_token_path(home, host.origin, "m1", "prover"), "pmt_m2_prover")
        planner_bytes = planner_path.read_bytes()
        orig_valid = device_login.valid_device

        def mutate_prover_after_valid(url, path, member, role, expired=None):
            try:
                return orig_valid(url, path, member, role, expired)
            finally:
                if path == prover_path:
                    device_login.atomic_write(prover_path, b"pmt_external_change\n")

        monkeypatch.setattr(device_login, "valid_device", mutate_prover_after_valid)
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3", "--reauthorize"]) == 1
        captured = _assert_no_token_leak(capsys)
        assert "已变化" in captured.err
        assert planner_path.read_bytes() == planner_bytes
        assert prover_path.read_bytes() == b"pmt_external_change\n"


@pytest.mark.parametrize(("planner_exists", "prover_exists"), [(True, False), (True, True), (False, True)])
def test_multi_role_write_failure_rolls_back_already_written_credentials(
    home, fake_host, monkeypatch, capsys, planner_exists, prover_exists
):
    fake_host.device_pats["m2_planner"] = {
        "member_id": "m2",
        "role": "planner",
        "roles": ["planner"],
        "token_id": "pat_m2_planner",
        "token": "pmt_m2_planner",
    }
    fake_host.device_pats["m2_prover"] = {
        "member_id": "m2",
        "role": "prover",
        "roles": ["prover"],
        "token_id": "pat_m2_prover",
        "token": "pmt_m2_prover",
    }

    with fake_host as host:
        planner_path = _token_path(home, host.origin, "m1", "planner")
        planner_bytes = None
        if planner_exists:
            _write_token(planner_path, "pmt_m2_planner")
            planner_bytes = planner_path.read_bytes()
        prover_path = _token_path(home, host.origin, "m1", "prover")
        prover_bytes = None
        if prover_exists:
            _write_token(prover_path, "pmt_m2_prover")
            prover_bytes = prover_path.read_bytes()

        orig_write = device_login.atomic_write
        calls = 0

        def fail_second_write(path, content, *, replace=True, newline=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("disk full")
            return orig_write(path, content, replace=replace, newline=newline)

        monkeypatch.setattr(device_login, "atomic_write", fail_second_write)
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3", "--reauthorize"]) == 1
        captured = _assert_no_token_leak(capsys)
        assert "无法写入" in captured.err
        if planner_exists:
            assert planner_path.read_bytes() == planner_bytes
            if os.name != "nt":
                assert planner_path.stat().st_mode & 0o777 == 0o600
        else:
            assert not planner_path.exists()
        if prover_exists:
            assert prover_path.read_bytes() == prover_bytes
            if os.name != "nt":
                assert prover_path.stat().st_mode & 0o777 == 0o600
        else:
            assert not prover_path.exists()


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

        assert (
            cli.main(
                [
                    "login",
                    "--url",
                    host.origin,
                    "--role",
                    "planner",
                    "--token-out",
                    str(custom_token),
                    "--reauthorize",
                ]
            )
            == 1
        )
        _assert_no_token_leak(capsys)
        assert custom_token.read_bytes() == custom_bytes
