import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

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
    for name in ("install.sh", "install.ps1", "client-catalog.json", "client-bundle.json"):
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
    assert not any(name in ("proofmesh/server.py", "proofmesh/service.py") for name in names)
    assert not any(name.startswith("proofmesh/") and not name.startswith("proofmesh_client/")
                   for name in names)


def test_zipapp_runs_without_site_packages(tmp_path):
    bundle.build(tmp_path)
    result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "--version"],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == __version__


def test_catalog_contains_adapters(tmp_path):
    bundle.build(tmp_path)
    document = json.loads((tmp_path / "client-catalog.json").read_text(encoding="utf-8"))
    assert document["schema"] == 1
    assert document["client_version"] == __version__
    assert len(document["clients"]) >= 50
    codex = next(item for item in document["clients"] if item["id"] == "codex")
    assert codex["transport"] == "command"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="native bwrap probe is Linux-only")
def test_native_probe_without_engine_does_not_crash(tmp_path):
    bundle.build(tmp_path / "dist")
    project = tmp_path / "lean"
    project.mkdir()
    (project / "lakefile.lean").write_text("")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    lake = binary_dir / "lake"
    lake.write_text("#!/bin/sh\n")
    lake.chmod(0o755)
    code = f"""
import sys
class Block:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "proofmesh" or fullname.startswith("proofmesh."):
            raise ImportError("blocked for isolated test")
sys.meta_path.insert(0, Block())
sys.path.insert(0, {str(tmp_path / "dist" / "client.pyz")!r})
from proofmesh_client import client_setup
ok, reason = client_setup._probe_native_lean_bin({str(project)!r}, "4.36.0", "test", {str(binary_dir)!r})
print("RESULT", ok, reason)
"""
    result = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RESULT False" in result.stdout
    assert "ProofMesh Engine" in result.stdout
    assert "Traceback" not in result.stderr
