import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from proofmesh_client import __version__
from proofmesh_client import bundle


def check_installer_urls(directory, origin, artifacts):
    # Run the native installer's URL selection, stopping before file or network I/O.
    if os.name == "nt":
        script = (directory / "install.ps1").read_text(encoding="utf-8")
        setup, _ = re.split(r"(?m)^\s*\$python\s*=", script, maxsplit=1)
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
               setup + "\nWrite-Output $origin, $artifacts"]
    else:
        script = (directory / "install.sh").read_text(encoding="utf-8")
        setup, _ = re.split(r"(?m)^\s*dir=", script, maxsplit=1)
        cmd = ["sh", "-c", setup + '\necho "$origin"\necho "$artifacts"\n)\ninstall_proofmesh']
    assert subprocess.check_output(cmd, text=True, timeout=10).splitlines() == [origin, artifacts]


@pytest.mark.parametrize("origin", [None, "https://prod.example.test", "https://mirror.example.test:8443"])
def test_bundle_is_deterministic_and_matches_manifest(tmp_path, origin):
    first = bundle.build(tmp_path / "one", production_origin=origin)
    second = bundle.build(tmp_path / "two", production_origin=origin)
    assert (tmp_path / "one/client.pyz").read_bytes() == (tmp_path / "two/client.pyz").read_bytes()
    assert second == first
    with zipfile.ZipFile(tmp_path / "one/client.pyz") as archive:
        for name in ("install.sh", "install.ps1"):
            assert archive.read("proofmesh_client/installers/" + name) == (tmp_path / "one" / name).read_bytes()
        compose = Path("proofmesh_client/installers/compose.yml")
        assert archive.read(compose.as_posix()) == compose.read_bytes().replace(b"\r\n", b"\n")
    assert (tmp_path / "one" / "client.pyz.sha256").read_text().strip() == first["files"]["client.pyz"]["sha256"]
    for name in first["files"]:
        data = (tmp_path / "one" / name).read_bytes()
        assert first["files"][name]["sha256"] == hashlib.sha256(data).hexdigest()
    check_installer_urls(tmp_path / "one", origin or "https://proofmesh.goldbach.tech",
                         "https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist")


def test_zipapp_contains_only_the_client_package(tmp_path):
    bundle.build(tmp_path)
    with zipfile.ZipFile(tmp_path / "client.pyz") as archive:
        names = archive.namelist()
    assert "__main__.py" in names
    assert "proofmesh_client/stdio.py" in names
    assert "proofmesh_client/bundle.py" not in names
    assert all(name == "__main__.py" or name.startswith("proofmesh_client/") for name in names)


def test_zipapp_imports_nested_client_package(tmp_path, monkeypatch):
    import proofmesh_client

    source = Path(proofmesh_client.__file__).resolve().parent
    root = tmp_path / "proofmesh_client"
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(proofmesh_client, "__file__", str(root / "__init__.py"))
    nested = root / "nested"
    nested.mkdir()
    (nested / "__init__.py").write_text("from .module import version\n", encoding="utf-8")
    (nested / "module.py").write_text("from .. import __version__ as version\n", encoding="utf-8")
    bundle.build(tmp_path / "dist")
    result = subprocess.check_output(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
         "from proofmesh_client.nested import version; print(version)", str(tmp_path / "dist/client.pyz")],
        text=True,
    )
    assert result.strip() == __version__


def test_zipapp_runs_without_site_packages(tmp_path):
    bundle.build(tmp_path)
    assert subprocess.check_output([sys.executable, "-I", str(tmp_path / "client.pyz"), "--version"], text=True).strip() == __version__


def test_zipapp_api(tmp_path, fake_host):
    bundle.build(tmp_path)
    with fake_host as host:
        result = subprocess.run([sys.executable, "-I", str(tmp_path / "client.pyz"), "api", "/api/tasks/demo",
                                 "--url", host.origin],
                                capture_output=True, text=True, check=True, timeout=10)
        assert json.loads(result.stdout)["task_id"] == "demo"
        assert host.requests == [("GET", "/api/tasks/demo", None)]


def test_dev_channel_is_isolated_and_cannot_pass_stable_checks(tmp_path):
    revision = "a1" * 20
    origin = "https://staging.example.test:8443"
    manifest = bundle.build(tmp_path, dev_revision=revision, staging_origin=origin)
    assert manifest["channel"] == "dev" and manifest["engine_commit"] == revision
    for name, directory in (("install.sh", "ProofMesh/v3-dev"), ("install.ps1", r"ProofMesh\v3-dev")):
        script = (tmp_path / name).read_text()
        assert directory in script
    check_installer_urls(tmp_path, origin,
                         "https://raw.githubusercontent.com/ProofMesh-org/ProofMesh/v3-dev-dist")
    with zipfile.ZipFile(tmp_path / "client.pyz") as archive:
        assert b"participant-v3-dev-" + revision.encode() in archive.read("proofmesh_client/installers/compose.yml")
        assert all(origin.encode() in archive.read("proofmesh_client/installers/" + name) for name in ("install.sh", "install.ps1"))
    version = subprocess.check_output([sys.executable, "-I", tmp_path / "client.pyz", "--version"], text=True)
    assert version.strip() == manifest["client_version"] == __version__ + ".dev0+g" + revision[:12]
    check = [sys.executable, "scripts/check_bundle.py", tmp_path]
    subprocess.run([*check, "--dev-revision", revision], check=True)
    assert subprocess.run(check).returncode != 0


@pytest.mark.parametrize("revision, origin", [(None, None), (None, "https://prod.example.test"), (None, "https://mirror.example.test:8443"), ("a" * 40, "https://other.example.test")])
def test_hosted_mirrors_pin_scripts_and_archive_to_same_site(tmp_path, revision, origin):
    from scripts.build_hosted import build_hosted
    directory = tmp_path / "hosted"
    kwargs = {"staging_origin" if revision else "production_origin": origin}
    build_hosted(directory, revision, **kwargs)
    bundle.build(tmp_path / "raw", dev_revision=revision, **kwargs)
    origin = origin or "https://proofmesh.goldbach.tech"
    assert (directory / "client.pyz").read_bytes() == (tmp_path / "raw/client.pyz").read_bytes()
    for name in ("install.sh", "install.ps1"):
        script = (directory / name).read_text(encoding="utf-8")
        assert "__ORIGIN__" not in script and "raw.githubusercontent.com" not in script
    with zipfile.ZipFile(directory / "client.pyz") as archive:
        assert all(origin.encode() in archive.read("proofmesh_client/installers/" + name) for name in ("install.sh", "install.ps1"))
    check_installer_urls(directory, origin, origin + "/client/v3")
    args = ["--dev-revision", revision] if revision else []
    subprocess.run([sys.executable, "scripts/check_bundle.py", str(directory), *args], check=True)


INVALID_ORIGINS = ["", "http://example.test", "https://x.test/path", "https://x.test/'", "https://x.test:99999", "https://x.test:0", "https://x.test?query", "https://user@x.test"]
INVALID_DNS_ORIGINS = ["https://.", "https://-foo..bar", "https://foo-.bar", "https://foo..bar", "https://foo", "https://[::1]", "https://foo.bar/", "https://" + "a" * 64 + ".test"]
@pytest.mark.parametrize("kwargs", [
    *[dict(dev_revision="a" * 40, staging_origin=origin) for origin in [None, *INVALID_ORIGINS]],
    *[dict(production_origin=origin) for origin in INVALID_ORIGINS + INVALID_DNS_ORIGINS],
    dict(staging_origin="https://staging.example.test"),
    dict(dev_revision="a" * 40, production_origin="https://prod.example.test", staging_origin="https://staging.example.test"),
])
def test_rejects_invalid_or_mixed_origins(tmp_path, kwargs):
    from scripts.build_hosted import build_hosted
    for builder in (bundle.build, build_hosted):
        with pytest.raises(ValueError):
            builder(tmp_path / "dist", **kwargs)
    assert not (tmp_path / "dist").exists()
