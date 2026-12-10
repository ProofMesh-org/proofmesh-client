import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from proofmesh_client import components, worker


def release(tmp_path, version, payload=b"worker-v1", argv=None):
    directory = tmp_path / ("release-" + version)
    directory.mkdir()
    artifact = directory / "worker.pyz"
    artifact.write_bytes(payload)
    manifest = {
        "schema": 1,
        "worker_version": version,
        "artifact": "worker.pyz",
        "argv": argv or ["{python}", "-I", "{artifact}", "--url", "{host}", "--token-file", "{token_file}"],
        "files": {"worker.pyz": {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}},
    }
    (directory / "worker-bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME" if os.name != "nt" else "LOCALAPPDATA", str(tmp_path / "data"))
    monkeypatch.setattr(worker, "register_user_unit", lambda *args: True)
    monkeypatch.setattr(worker, "restart_user_unit", lambda name: True)
    monkeypatch.setattr(worker, "remove_user_unit", lambda name: True)
    return tmp_path


def test_worker_install_writes_private_token_and_ledger(root, tmp_path):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert entry["service"] == "proofmesh-worker-gpu-1"
    assert Path(entry["artifact"]).read_bytes() == b"worker-v1"
    assert Path(entry["token_file"]).read_text() == "verifier-token"
    if os.name != "nt":
        assert Path(entry["token_file"]).stat().st_mode & 0o777 == 0o600
    rows = components.describe()
    assert any(row["type"] == "worker" and row["name"] == "gpu-1" for row in rows)


def test_worker_update_reports_restart_failure(root, tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    monkeypatch.setattr(worker, "restart_user_unit", lambda name: False)
    newer = release(tmp_path, "1.1.0", b"worker-v2")
    result = worker.update(newer, "gpu-1")[0]
    assert result["updated"] is True
    assert result["ok"] is False
    assert "did not restart" in result["error"]


def test_worker_remove_deletes_files_and_entry(root, tmp_path):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    worker.remove("gpu-1")
    assert not Path(entry["artifact"]).parent.exists()
    assert components.load()["workers"] == []


def test_worker_remove_keeps_the_worker_when_the_service_does_not_stop(root, tmp_path, monkeypatch):
    """A Worker that does not stop must keep its artifacts and its ledger entry."""
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert entry["service"]

    def refuse(name):
        raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

    monkeypatch.setattr(worker, "remove_user_unit", refuse)
    with pytest.raises(subprocess.TimeoutExpired):
        worker.remove("gpu-1")
    assert Path(entry["artifact"]).exists()
    assert Path(entry["token_file"]).exists()
    assert any(row["type"] == "worker" and row["name"] == "gpu-1" for row in components.describe())


def test_worker_install_accepts_tier_argv_without_image_args(root, tmp_path):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "2.0.0", argv=[
        "{python}", "-I", "{artifact}", "--url", "{host}", "--token-file", "{token_file}",
        "--backend", "lean", "--tier", "heavy",
    ])
    entry = worker.install(source, "https://team.example", "gpu-tier", "draft_verifier", token)
    assert "--tier" in entry["argv"]
    assert "heavy" in entry["argv"]
    assert not any("--l1-image" == item or "--l2-image" == item for item in entry["argv"])
