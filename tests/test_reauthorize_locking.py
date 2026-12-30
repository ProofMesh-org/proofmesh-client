"""Directory locks and no-clobber quarantine during credential replacement."""

import multiprocessing
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from reauthorize_helpers import _assert_no_token_leak, _token_path, _write_token
from reauthorize_helpers import home as home

from proofmesh_client import cli, util


def _lock_worker(target_dir_str, result_queue):
    with util.lock_directory(target_dir_str):
        enter_ts = time.monotonic()
        time.sleep(0.15)
        exit_ts = time.monotonic()
    result_queue.put((enter_ts, exit_ts))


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
