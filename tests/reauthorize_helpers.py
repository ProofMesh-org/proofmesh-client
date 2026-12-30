"""Shared fixture and credential helpers for reauthorization tests."""

import pytest

from proofmesh_client import device_login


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
