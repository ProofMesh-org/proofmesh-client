import hashlib
import json
import subprocess
import sys

from proofmesh_client import __version__
from proofmesh_client import bundle


def test_bundle_is_deterministic_and_matches_manifest(tmp_path):
    first = bundle.build(tmp_path / "one")
    second = bundle.build(tmp_path / "two")
    left = (tmp_path / "one" / "client.pyz").read_bytes()
    right = (tmp_path / "two" / "client.pyz").read_bytes()
    assert left == right
    assert first["files"]["client.pyz"]["sha256"] == hashlib.sha256(left).hexdigest()
    assert second == first
    assert (tmp_path / "one" / "client.pyz.sha256").read_text().strip() == first["files"]["client.pyz"]["sha256"]
    for name in ("install.sh", "install.ps1", "client-bundle.json"):
        assert (tmp_path / "one" / name).is_file()
        if name in first["files"]:
            data = (tmp_path / "one" / name).read_bytes()
            assert first["files"][name]["sha256"] == hashlib.sha256(data).hexdigest()


def test_zipapp_contains_only_the_client_package(tmp_path):
    bundle.build(tmp_path)
    import zipfile
    with zipfile.ZipFile(tmp_path / "client.pyz") as archive:
        names = archive.namelist()
    assert "__main__.py" in names
    assert "proofmesh_client/stdio.py" in names
    assert "proofmesh_client/local_config.py" not in names
    assert not any(name in ("proofmesh/server.py", "proofmesh/service.py") for name in names)
    assert not any(name.startswith("proofmesh/") and not name.startswith("proofmesh_client/")
                   for name in names)


def test_zipapp_runs_without_site_packages(tmp_path):
    bundle.build(tmp_path)
    result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "--version"],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == __version__


def test_zipapp_api(tmp_path, fake_host):
    bundle.build(tmp_path)
    with fake_host as host:
        result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "api", "/api/tasks/demo",
                                 "--url", host.origin],
                                capture_output=True, text=True, check=True, timeout=10)
        assert json.loads(result.stdout)["task_id"] == "demo"
        assert host.requests == [("GET", "/api/tasks/demo", None)]


def test_dev_channel_is_isolated_and_cannot_pass_stable_checks(tmp_path):
    from pathlib import Path
    from zipfile import ZipFile

    revision = "a1" * 20
    manifest = bundle.build(tmp_path, dev_revision=revision)
    assert manifest["channel"] == "dev" and manifest["engine_commit"] == revision
    for name, directory in (("install.sh", "ProofMesh/v3-dev"), ("install.ps1", r"ProofMesh\v3-dev")):
        script = (tmp_path / name).read_text()
        assert directory in script
        host = "https://proofmesh.dwknowledge.cloud"
        channel = "https://raw.githubusercontent.com/ProofMesh-org/ProofMesh/v3-dev-dist"
        lines = [line.strip() for line in script.splitlines()]
        if name == "install.sh":
            assert f"__*) origin={host}" in lines
            assert f"artifacts={channel} ;;" in lines
        else:
            assert f"$origin = '{host}'" in lines
            assert f"$artifacts = '{channel}'" in lines
    with ZipFile(tmp_path / "client.pyz") as archive:
        assert b"participant-v3-dev-" + revision.encode() in archive.read("proofmesh_client/installers/compose.yml")
    version = subprocess.check_output([sys.executable, "-I", tmp_path / "client.pyz", "--version"], text=True)
    assert version.strip() == manifest["client_version"] == __version__ + ".dev0+g" + revision[:12]
    check = [sys.executable, Path(__file__).parents[1] / "scripts/check_bundle.py", tmp_path]
    subprocess.run([*check, "--dev-revision", revision], check=True)
    assert subprocess.run(check).returncode != 0


def test_hosted_mirrors_pin_scripts_and_archive_to_same_site(tmp_path):
    from scripts.build_hosted import build_hosted
    for revision, host in [(None, "goldbach.tech"), ("a" * 40, "dwknowledge.cloud")]:
        directory = tmp_path / host
        build_hosted(directory, revision)
        for name in ("install.sh", "install.ps1"):
            script = (directory / name).read_text()
            assert f"https://proofmesh.{host}" in script and "$origin/client/v3" in script
            assert "__ORIGIN__" not in script and "raw.githubusercontent.com" not in script
        check = [sys.executable, "scripts/check_bundle.py", str(directory)]
        if revision:
            check.extend(["--dev-revision", revision])
        subprocess.run(check, check=True)
