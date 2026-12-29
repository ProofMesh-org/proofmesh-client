import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from proofmesh_client import bundle, cli, device_login, util


def _lock_worker(target_dir_str, result_queue):
    with util.lock_directory(target_dir_str):
        enter_ts = time.monotonic()
        time.sleep(0.15)
        exit_ts = time.monotonic()
    result_queue.put((enter_ts, exit_ts))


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


def _other_member(host):
    for role in ("planner", "prover"):
        key = "m2_" + role
        host.device_pats[key] = dict(member_id="m2", role=role, roles=[role],
                                     token_id="pat_" + key, token="pmt_" + key)


def _assert_no_token_leak(capsys):
    captured = capsys.readouterr()
    assert "pmt_" not in captured.out + captured.err
    return captured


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
    _other_member(fake_host)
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
    _other_member(fake_host)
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

        orig_write = util.compare_and_replace
        calls = 0

        def fail_second_write(path, content, expected, *, mode=0o600):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("disk full")
            return orig_write(path, content, expected, mode=mode)

        monkeypatch.setattr(util, "compare_and_replace", fail_second_write)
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

        args = ["login", "--url", host.origin, "--role", "planner", "--token-out", str(custom_token)]
        assert cli.main([*args, "--reauthorize"]) == 1
        _assert_no_token_leak(capsys)
        assert custom_token.read_bytes() == custom_bytes


@pytest.mark.parametrize("mutation", [
    "content_changed",
    "inode_replaced_same_content",
    pytest.param("mode_changed", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")),
    "deleted",
    pytest.param("symlink_swapped", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")),
])
def test_post_snapshot_pre_write_external_modification_rejected(
    home, fake_host, monkeypatch, capsys, tmp_path, mutation
):
    old_token = fake_host.device_pats["prover"]["token"]
    fake_host.device_pats["planner"]["token"] = "pmt_new_planner"
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep-me\n")

    with fake_host as host:
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), old_token)
        old_bytes = planner_path.read_bytes()
        old_ino = planner_path.stat().st_ino
        new_ino = None
        orig_capture = util.capture_file_state
        mutated = False

        def mutate_after_snapshot(path):
            nonlocal mutated, new_ino
            state = orig_capture(path)
            if path == planner_path and not mutated:
                mutated = True
                if mutation == "content_changed":
                    device_login.atomic_write(planner_path, b"pmt_external_change\n")
                elif mutation == "inode_replaced_same_content":
                    device_login.atomic_write(planner_path, old_bytes)
                    new_ino = planner_path.stat().st_ino
                    assert new_ino != old_ino
                elif mutation == "mode_changed":
                    os.chmod(planner_path, 0o644)
                elif mutation == "deleted":
                    planner_path.unlink()
                elif mutation == "symlink_swapped":
                    planner_path.unlink()
                    planner_path.symlink_to(outside)
            return state

        monkeypatch.setattr(util, "capture_file_state", mutate_after_snapshot)
        rc = cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"])
        assert rc == 1
        captured = _assert_no_token_leak(capsys)
        if mutation == "symlink_swapped":
            assert "符号链接" in captured.err
            assert planner_path.is_symlink()
            assert outside.read_bytes() == b"keep-me\n"
        else:
            assert "已变化" in captured.err
            if mutation == "content_changed":
                assert planner_path.read_bytes() == b"pmt_external_change\n"
            elif mutation == "inode_replaced_same_content":
                assert planner_path.stat().st_ino == new_ino
                assert planner_path.read_bytes() == old_bytes
            elif mutation == "mode_changed":
                assert planner_path.stat().st_mode & 0o777 == 0o644
                assert planner_path.read_bytes() == old_bytes
            elif mutation == "deleted":
                assert not planner_path.exists()


def test_external_modification_during_temp_fsync_before_replace_rejected(
    home, fake_host, monkeypatch, capsys
):
    old_token = fake_host.device_pats["prover"]["token"]
    fake_host.device_pats["planner"]["token"] = "pmt_new_planner"

    with fake_host as host:
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), old_token)
        orig_fsync = util.os.fsync
        mutated = False

        def mutate_during_fsync(fd):
            nonlocal mutated
            orig_fsync(fd)
            if not mutated:
                mutated = True
                device_login.atomic_write(planner_path, b"pmt_late_fsync_change\n")

        monkeypatch.setattr(util.os, "fsync", mutate_during_fsync)
        rc = cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"])
        assert rc == 1
        captured = _assert_no_token_leak(capsys)
        assert "已变化" in captured.err
        assert planner_path.read_bytes() == b"pmt_late_fsync_change\n"


def test_multi_role_post_snapshot_edit_on_second_role_rolls_back_first(
    home, fake_host, monkeypatch, capsys
):
    _other_member(fake_host)
    with fake_host as host:
        planner_path = _write_token(_token_path(home, host.origin, "m1", "planner"), "pmt_m2_planner")
        prover_path = _write_token(_token_path(home, host.origin, "m1", "prover"), "pmt_m2_prover")
        planner_bytes = planner_path.read_bytes()
        orig_car = util.compare_and_replace
        calls = 0

        def mutate_prover_after_first_write(path, content, expected, *, mode=0o600):
            nonlocal calls
            calls += 1
            res = orig_car(path, content, expected, mode=mode)
            if calls == 1:
                device_login.atomic_write(prover_path, b"pmt_external_prover\n")
            return res

        monkeypatch.setattr(util, "compare_and_replace", mutate_prover_after_first_write)
        rc = cli.main(["login", "--url", host.origin, "--install", "1", "3", "--reauthorize"])
        assert rc == 1
        captured = _assert_no_token_leak(capsys)
        assert "已变化" in captured.err
        assert planner_path.read_bytes() == planner_bytes
        if os.name != "nt":
            assert planner_path.stat().st_mode & 0o777 == 0o600
        assert prover_path.read_bytes() == b"pmt_external_prover\n"


@pytest.mark.parametrize("planner_exists", [True, False])
def test_multi_role_rollback_refuses_to_clobber_external_edit_on_first_role(
    home, fake_host, monkeypatch, capsys, planner_exists
):
    _other_member(fake_host)
    with fake_host as host:
        planner_path = _token_path(home, host.origin, "m1", "planner")
        if planner_exists:
            _write_token(planner_path, "pmt_m2_planner")
        prover_path = _write_token(_token_path(home, host.origin, "m1", "prover"), "pmt_m2_prover")
        prover_bytes = prover_path.read_bytes()
        orig_car = util.compare_and_replace
        calls = 0

        def mutate_first_then_fail_second(path, content, expected, *, mode=0o600):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("disk full")
            res = orig_car(path, content, expected, mode=mode)
            if calls == 1:
                device_login.atomic_write(planner_path, b"pmt_external_after_write\n")
            return res

        monkeypatch.setattr(util, "compare_and_replace", mutate_first_then_fail_second)
        rc = cli.main(["login", "--url", host.origin, "--install", "1", "3", "--reauthorize"])
        assert rc == 1
        captured = _assert_no_token_leak(capsys)
        assert "无法写入" in captured.err
        assert "回滚失败" in captured.err
        assert planner_path.read_bytes() == b"pmt_external_after_write\n"
        assert prover_path.read_bytes() == prover_bytes


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory flock")
def test_lock_directory_serializes_cooperating_processes(tmp_path):
    target_dir = tmp_path / "lock-target"
    target_dir.mkdir(mode=0o700)
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_lock_worker, args=(str(target_dir), queue)) for _ in range(2)]
    for proc in procs:
        proc.start()
    intervals = sorted(queue.get(timeout=10) for _ in procs)
    for proc in procs:
        proc.join(timeout=10)
        assert proc.exitcode == 0
    first_enter, first_exit = intervals[0]
    second_enter, second_exit = intervals[1]
    assert first_enter < first_exit <= second_enter < second_exit
    assert list(target_dir.iterdir()) == []


@pytest.mark.parametrize("occupied", [False, True])
@pytest.mark.parametrize("in_place", [False, True])
def test_compare_and_replace_quarantine_preserves_external_write_after_precheck(
    home, fake_host, monkeypatch, capsys, occupied, in_place
):
    old_token = fake_host.device_pats["prover"]["token"]
    fake_host.device_pats["planner"]["token"] = "pmt_new_planner"
    with fake_host as host:
        target = _write_token(_token_path(home, host.origin, "m1", "planner"), old_token)
        rename, move = os.rename, util._move_no_clobber
        external = b"pmt_external_after_precheck\n"

        def race_before_rename(src, dst):
            if src == target:
                if in_place:
                    target.write_bytes(external)
                else:
                    util.atomic_write(target, external)
            rename(src, dst)

        def move_with_occupant(src, dst):
            if occupied and dst == target:
                util.atomic_write(target, b"pmt_occupant\n")
            return move(src, dst)

        monkeypatch.setattr(os, "rename", race_before_rename)
        monkeypatch.setattr(util, "_move_no_clobber", move_with_occupant)
        assert cli.main(["login", "--url", host.origin, "--install", "3", "--reauthorize"]) == 1
        captured = _assert_no_token_leak(capsys)
        assert "已变化" in captured.err
        assert not host.mcp_auth
        if occupied:
            assert "已保留冲突副本" in captured.err
            assert target.read_bytes() == b"pmt_occupant\n"
            conflict, = target.parent.glob(".planner.token.conflict-*")
            assert conflict.read_bytes() == external
        else:
            assert target.read_bytes() == external
            ignored = {".proofmesh.lock"} if os.name == "nt" else set()
            assert {p.name for p in target.parent.iterdir()} - ignored == {"planner.token"}


def test_no_clobber_after_quarantine(tmp_path, monkeypatch):
    sub = tmp_path / "case_c"
    sub.mkdir()
    target = sub / "target.token"
    expected = util.compare_and_replace(target, "pmt_orig\n", None)
    orig_rename = util.os.rename
    injected = False

    def rename_then_place_occupant(src, dst):
        nonlocal injected
        orig_rename(src, dst)
        if not injected and Path(src) == target:
            injected = True
            util.atomic_write(target, b"pmt_new_occupant\n")

    with monkeypatch.context() as m:
        m.setattr(util.os, "rename", rename_then_place_occupant)
        with pytest.raises(util.FileStateConflictError) as exc_info:
            util.compare_and_replace(target, "pmt_replacement\n", expected)
    assert exc_info.value.preserved is None
    assert target.read_bytes() == b"pmt_new_occupant\n"
    assert [p.name for p in sub.iterdir()] == ["target.token"]


@pytest.mark.parametrize("occupied", [False, True])
def test_restore_new_file_quarantine_preserves_external_write_after_precheck(tmp_path, monkeypatch, occupied):
    capture, move = util.capture_file_state, util._move_no_clobber
    target = tmp_path / "target.token"
    written = util.compare_and_replace(target, "pmt_created\n", None)
    external = b"pmt_external_before_unlink\n"

    def mutate_after_precheck(path):
        state = capture(path)
        if path == target:
            util.atomic_write(target, external)
        return state

    def move_with_occupant(src, dst):
        if occupied and dst == target:
            util.atomic_write(target, b"pmt_occupant\n")
        return move(src, dst)

    conflicts = []
    monkeypatch.setattr(util, "capture_file_state", mutate_after_precheck)
    monkeypatch.setattr(util, "_move_no_clobber", move_with_occupant)
    assert util.restore_file_if_matches(target, None, written, conflicts=conflicts) is False
    if occupied:
        assert len(conflicts) == 1
        assert Path(conflicts[0]).read_bytes() == external
        assert target.read_bytes() == b"pmt_occupant\n"
    else:
        assert target.read_bytes() == external
        assert list(tmp_path.iterdir()) == [target]


def test_windows_lock_preserves_existing_lock_file_and_token_out_never_touches_lock(
    home, fake_host, monkeypatch, capsys, tmp_path
):
    if os.name != "nt":
        lock_calls = []
        fake_msvcrt = SimpleNamespace(
            LK_LOCK=1, LK_UNLCK=0, locking=lambda fd, mode, nbytes: lock_calls.append((fd, mode, nbytes)),
        )
        monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)

    lock_dir = tmp_path / "nt-existing"
    lock_dir.mkdir()
    existing_lock = lock_dir / ".proofmesh.lock"
    existing_lock.write_bytes(b"existing-lock-sentinel")
    with util._lock_directory_nt(lock_dir):
        assert existing_lock.exists()
    assert existing_lock.exists()
    assert existing_lock.read_bytes() == b"existing-lock-sentinel"

    fresh_lock_dir = tmp_path / "nt-fresh"
    fresh_lock_dir.mkdir()
    with util._lock_directory_nt(fresh_lock_dir):
        assert (fresh_lock_dir / ".proofmesh.lock").exists()
    assert (fresh_lock_dir / ".proofmesh.lock").exists()

    lock_dir_called = []
    orig_lock_dir = util.lock_directory

    def spy_lock_dir(path, *, nofollow=True):
        lock_dir_called.append(path)
        return orig_lock_dir(path, nofollow=nofollow)

    monkeypatch.setattr(util, "lock_directory", spy_lock_dir)

    with fake_host as host:
        args = ["login", "--url", host.origin, "--role", "planner", "--token-out"]
        for existing in (True, False):
            directory = tmp_path / ("out-with-lock" if existing else "out-fresh")
            directory.mkdir()
            sentinel = directory / ".proofmesh.lock"
            if existing:
                sentinel.write_bytes(b"existing-lock-sentinel")
            token = directory / "custom.token"
            assert cli.main([*args, str(token)]) == 0
            _assert_no_token_leak(capsys)
            assert token.read_text().strip() == host.device_pats["planner"]["token"]
            if existing:
                assert sentinel.read_bytes() == b"existing-lock-sentinel"
            else:
                assert not sentinel.exists()
            assert lock_dir_called == []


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
