"""Detect external credential changes and roll back multi-role updates."""

import os

import pytest
from reauthorize_helpers import (
    _assert_no_token_leak,
    _other_member,
    _token_path,
    _write_token,
)
from reauthorize_helpers import home as home

from proofmesh_client import cli, device_login, util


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
