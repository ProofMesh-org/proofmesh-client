import hashlib
from types import SimpleNamespace

import pytest

from proofmesh_client import bundle, updater


def test_semver_helpers():
    assert updater.parse_semver("v2.15.0") == (2, 15, 0)
    assert updater.normalize_version("2.15.0") == "2.15.0"
    assert updater.is_newer_version("2.14.0", "2.15.0")
    assert not updater.is_newer_version("2.15.0", "2.15.0")
    with pytest.raises(ValueError):
        updater.normalize_version("latest")


def test_fetch_bundle_and_download_verify(tmp_path, fake_host):
    dist = tmp_path / "dist"
    bundle.build(dist)
    fake_host.bundle = dist
    with fake_host as host:
        manifest = updater.fetch_bundle(host.origin)
        archive = updater.download_bundle(host.origin, manifest)
    assert hashlib.sha256(archive).hexdigest() == manifest["files"]["client.pyz"]["sha256"]


def test_tampered_archive_is_refused(tmp_path, fake_host):
    dist = tmp_path / "dist"
    bundle.build(dist)
    fake_host.bundle = dist
    with fake_host as host:
        manifest = updater.fetch_bundle(host.origin)
        manifest["files"]["client.pyz"]["sha256"] = "0" * 64
        with pytest.raises(ValueError, match="checksum mismatch"):
            updater.download_bundle(host.origin, manifest)


def test_install_bundle_replaces_target_atomically(tmp_path):
    target = tmp_path / "client.pyz"
    target.write_bytes(b"old")
    archive = bundle.archive()
    installed = updater.install_bundle(archive, target)
    assert installed == str(target)
    assert target.read_bytes() == archive


def test_build_upgrade_spec_uses_client_repo():
    spec = updater.build_upgrade_spec("2.15.0")
    assert spec == "git+https://github.com/ProofMesh-org/proofmesh-client.git@v2.15.0"
    with pytest.raises(ValueError):
        updater.build_upgrade_spec("2.15.0", "http://insecure.example/repo.git")


def test_install_bundle_rejects_malformed_zipapp(tmp_path):
    target = tmp_path / "client.pyz"
    target.write_bytes(b"old")
    with pytest.raises(ValueError, match="not a valid zipapp"):
        updater.install_bundle(b"not a zip", target)


def test_fetch_runtime_reports_artifact_hosting(tmp_path, fake_host):
    fake_host.bundle = tmp_path
    with fake_host as host:
        runtime = updater.fetch_runtime(host.origin)
    assert runtime["api_mode"] == "headless"
    assert runtime["client_artifacts_hosted"] is True
