import hashlib
import json
import os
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
    assert "proofmesh_client/local_config.py" not in names
    assert not any(name in ("proofmesh/server.py", "proofmesh/service.py") for name in names)
    assert not any(name.startswith("proofmesh/") and not name.startswith("proofmesh_client/")
                   for name in names)


def test_zipapp_runs_without_site_packages(tmp_path):
    bundle.build(tmp_path)
    result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "--version"],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == __version__


def test_zipapp_ships_and_reads_the_builtin_prompt(tmp_path):
    bundle.build(tmp_path)
    import zipfile
    with zipfile.ZipFile(tmp_path / "client.pyz") as archive:
        assert "proofmesh_client/prompt_defaults.toml" in archive.namelist()
    home = tmp_path / "empty"
    env = {**os.environ, "XDG_DATA_HOME": str(home), "LOCALAPPDATA": str(home)}
    env.pop("PROOFMESH_PROVER_PROMPT_FILE", None)
    result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "prover-prompt", "show",
                             "--tier", "S", "--agent", "p-9"],
                            capture_output=True, text=True, check=True, env=env, timeout=10)
    assert result.stdout.startswith("You are the ProofMesh Prover p-9.")
    assert "(tier S)" in result.stdout


def test_catalog_contains_adapters(tmp_path):
    bundle.build(tmp_path)
    document = json.loads((tmp_path / "client-catalog.json").read_text(encoding="utf-8"))
    assert document["schema"] == 1
    assert document["client_version"] == __version__
    assert len(document["clients"]) >= 50
    codex = next(item for item in document["clients"] if item["id"] == "codex")
    assert codex["transport"] == "command"


def test_zipapp_planner_watch(tmp_path, fake_host):
    bundle.build(tmp_path)
    with fake_host as host:
        result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "planner-watch",
                                 "--url", host.origin, "--task-id", "demo", "--once"],
                                capture_output=True, text=True, check=True, timeout=10)
        assert json.loads(result.stdout) == {"needs_replan_nodes": [], "pending_replan_proposals": []}
        assert host.requests == [("GET", "/api/tasks/demo", None)]
