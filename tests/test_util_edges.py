"""Filesystem failures and credential diagnostics through the original util API."""

import errno
import os
import stat
from pathlib import Path

import pytest

from proofmesh_client import util


def test_atomic_write_replaces_with_private_utf8_file(tmp_path):
    path = tmp_path / "设置.txt"
    path.write_bytes(b"old")
    if os.name != "nt":
        path.chmod(0o644)

    util.atomic_write(str(path), "证明\n", newline="\r\n")

    assert path.read_bytes() == "证明\r\n".encode("utf-8")
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_atomic_write_failure_cleans_staging_and_keeps_original(tmp_path, monkeypatch, operation):
    path = tmp_path / "target"
    path.write_bytes(b"old")
    error = OSError(errno.ENOSPC, "disk full")

    def fail(*args):
        raise error

    monkeypatch.setattr(util.os, operation, fail)
    with pytest.raises(OSError) as caught:
        util.atomic_write(path, b"new")

    assert caught.value is error
    assert path.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [path]


def test_create_only_never_replaces_an_existing_file(tmp_path):
    path = tmp_path / "target"
    util.atomic_write(path, b"\xff\x00", replace=False)
    with pytest.raises(FileExistsError):
        util.atomic_write(path, "other", replace=False)
    assert path.read_bytes() == b"\xff\x00"
    assert list(tmp_path.iterdir()) == [path]


def test_capture_rejects_non_regular_path(tmp_path):
    with pytest.raises(ValueError, match="非常规文件"):
        util.capture_file_state(tmp_path)


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ELOOP, errno.EACCES])
def test_capture_open_error_after_regular_file_check(tmp_path, monkeypatch, code):
    path = tmp_path / "target"
    path.touch()
    error = OSError(code, os.strerror(code))

    def fail_open(target, flags):
        assert target == path
        raise error

    monkeypatch.setattr(util.os, "open", fail_open)
    if code == errno.ENOENT:
        assert util.capture_file_state(path) is None
    elif code == errno.ELOOP:
        with pytest.raises(ValueError, match="符号链接") as caught:
            util.capture_file_state(path)
        assert caught.value.__cause__ is error
    else:
        with pytest.raises(PermissionError) as caught:
            util.capture_file_state(path)
        assert caught.value is error


def test_publish_error_after_quarantine_restores_original(tmp_path, monkeypatch):
    path = tmp_path / "target"
    path.write_bytes(b"old")
    before = util.capture_file_state(path)
    link = os.link

    def fail_publish(src, dst, **kwargs):
        if Path(src).name.startswith(".proofmesh-"):
            raise PermissionError("cannot publish")
        return link(src, dst, **kwargs)

    monkeypatch.setattr(util.os, "link", fail_publish)
    with pytest.raises(PermissionError, match="cannot publish"):
        util.compare_and_replace(path, b"new", before)
    assert util.capture_file_state(path) == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_managed_credentials_reject_symlink_parent_before_writing(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接") as caught:
        util.commit_credential_files(
            {"planner": alias / "token"}, ["planner"], {"planner": "dummy"}, {}, managed=True,
        )
    assert str(alias) in str(caught.value)
    assert not list(target.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_insecure_expired_file_reports_permissions_without_token(tmp_path):
    path = tmp_path / "planner.token"
    path.write_bytes(b"dummy-expired\n")
    path.chmod(0o640)
    with pytest.raises(ValueError) as caught:
        util._snapshot_pending({"planner": path}, ["planner"], {"planner": "dummy-expired"})
    msg = str(caught.value)
    assert str(path) in msg
    assert "600" in msg
    assert "dummy-expired" not in msg


@pytest.mark.parametrize("stored", [None, b"dummy-other\n", b"dummy-invalid\xff"])
def test_changed_credentials_hide_file_contents_and_expected_token(tmp_path, stored):
    path = tmp_path / "planner.token"
    if stored is not None:
        util.atomic_write(path, stored)
    with pytest.raises(ValueError) as caught:
        util.commit_credential_files(
            {"planner": path}, ["planner"], {"planner": "dummy-new"},
            {"planner": "dummy-old"}, managed=False,
        )
    msg = str(caught.value)
    assert "凭据" in msg and "变化" in msg
    for secret in ("dummy-new", "dummy-old", "dummy-other", "dummy-invalid"):
        assert secret not in msg
    assert (path.read_bytes() if path.exists() else None) == stored


def test_conflict_reports_failed_rollback_and_preserved_path_without_tokens(tmp_path, monkeypatch):
    paths = {"planner": tmp_path / "planner", "prover": tmp_path / "prover"}
    tokens = {"planner": "dummy-first", "prover": "dummy-second"}
    preserved = tmp_path / "conflict"
    publish = util.compare_and_replace

    def conflict_on_second(path, content, expected):
        if path == paths["prover"]:
            util.atomic_write(paths["planner"], b"external")
            raise util.FileStateConflictError(content, preserved=preserved)
        return publish(path, content, expected)

    monkeypatch.setattr(util, "compare_and_replace", conflict_on_second)
    with pytest.raises(ValueError) as caught:
        util.commit_credential_files(paths, list(paths), tokens, {}, managed=False)

    msg = str(caught.value)
    assert "凭据" in msg and "回滚" in msg
    assert str(paths["planner"]) in msg
    assert str(preserved) in msg
    for secret in ("dummy-first", "dummy-second", "external"):
        assert secret not in msg
    assert paths["planner"].read_bytes() == b"external"
    assert not paths["prover"].exists()
