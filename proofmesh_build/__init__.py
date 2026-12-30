"""Build the versioned client.pyz bundle and its release metadata."""

import argparse
import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import proofmesh_client
from proofmesh_client import CONTRACT_VERSION, __version__

PACKAGE = "proofmesh_client"
ARCHIVE_NAME = "client.pyz"
MANIFEST_NAME = "client-bundle.json"


def _write(bundle, name, data):
    entry = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    entry.compress_type = ZIP_DEFLATED
    entry.create_system = 3
    entry.external_attr = 0o644 << 16
    bundle.writestr(entry, data)


def installer_files(revision=None, *, staging_origin=None, production_origin=None):
    root = Path(proofmesh_client.__file__).resolve().parent / "installers"
    # Keep POSIX scripts runnable and Compose identical on CRLF checkouts.
    assets = {path.name: path.read_bytes().replace(b"\r\n", b"\n") for path in root.iterdir() if path.is_file()}
    if (revision is None and staging_origin is not None) or (revision is not None and production_origin is not None):
        raise ValueError("--staging-origin requires --dev-revision; --production-origin forbids it")
    if revision is not None and not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Dev bundles require a full Engine commit")
    origin = staging_origin if revision is not None else production_origin
    if revision is None and origin is None:
        return assets
    flag = "--staging-origin" if revision is not None else "--production-origin"
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    pattern = r"https://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?" if revision is not None else rf"https://(?:{label}\.)+{label}(?::[0-9]{{1,5}})?"
    if not re.fullmatch(pattern, origin or ""):
        raise ValueError(f"{flag} requires a bare HTTPS origin")
    if urlsplit(origin).port == 0:
        raise ValueError(f"Invalid HTTPS origin for {flag}")
    for name, directory in (("install.sh", b"ProofMesh/v3"), ("install.ps1", rb"ProofMesh\v3")):
        data = assets[name]
        replacements = [(b"https://proofmesh.goldbach.tech", origin.encode("ascii"))]
        if revision is not None:
            replacements += [(directory, directory + b"-dev"), (b"proofmesh-client/v3-dist", b"ProofMesh/v3-dev-dist")]
        for old, new in replacements:
            if data.count(old) != 1:
                raise ValueError(f"Unexpected {name} template")
            data = data.replace(old, new)
        assets[name] = data
    if revision is None:
        return assets
    assets["compose.yml"], count = re.subn(
        rb"(?m)(^ +image: ghcr.io/proofmesh-org/proofmesh-verifier:)participant-v3\.\d+\.\d+$",
        rb"\1participant-v3-dev-" + revision.encode(), assets["compose.yml"])
    if count != 1:
        raise ValueError("Unexpected participant image")
    return assets


def archive(assets=None, version=__version__):
    """Return a deterministic zipapp containing only this package."""
    root = Path(proofmesh_client.__file__).resolve().parent
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as bundle:
        _write(bundle, "__main__.py",
               b"from proofmesh_client.__main__ import main\nraise SystemExit(main())\n")
        for path in sorted(root.rglob("*.py")):
            name = path.relative_to(root).as_posix()
            if name == "bundle.py" or name.startswith("installers/"):
                continue
            data = path.read_bytes()
            if name == "__init__.py" and version != __version__:
                data = data.replace(__version__.encode(), version.encode())
            _write(bundle, f"{PACKAGE}/{name}", data)
        for name, data in sorted((assets or installer_files()).items()):
            _write(bundle, f"{PACKAGE}/installers/{name}", data)
    return output.getvalue()


def manifest(artifacts):
    files = {name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)} for name, data in artifacts.items()}
    return {
        "schema": 1,
        "client_version": __version__,
        "contract": {"min": CONTRACT_VERSION, "max": CONTRACT_VERSION},
        "files": files,
    }


def build(outdir, *, dev_revision=None, staging_origin=None, production_origin=None):
    """Write client.pyz, its digest, installers and manifest to ``outdir``."""
    assets = installer_files(dev_revision, staging_origin=staging_origin, production_origin=production_origin)
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    version = __version__ if dev_revision is None else f"{__version__}.dev0+g{dev_revision[:12]}"
    artifacts = {
        ARCHIVE_NAME: archive(assets, version),
        "install.sh": assets["install.sh"],
        "install.ps1": assets["install.ps1"],
    }
    for name, data in artifacts.items():
        (outdir / name).write_bytes(data)
    document = manifest(artifacts)
    checksum = document["files"][ARCHIVE_NAME]["sha256"]
    (outdir / (ARCHIVE_NAME + ".sha256")).write_text(checksum + "\n", encoding="ascii")
    if dev_revision:
        document.update(client_version=version, channel="dev", engine_commit=dev_revision)
    (outdir / MANIFEST_NAME).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("outdir", nargs="?", default="dist")
    parser.add_argument("--dev-revision", help="Build an isolated staging bundle for this Engine commit")
    parser.add_argument("--staging-origin", help="Required HTTPS origin for a DEV bundle")
    parser.add_argument("--production-origin", help="HTTPS origin for a stable bundle")
    args = parser.parse_args(argv)
    document = build(args.outdir, dev_revision=args.dev_revision, staging_origin=args.staging_origin, production_origin=args.production_origin)
    print(json.dumps(document, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
