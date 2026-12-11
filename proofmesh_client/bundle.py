"""Build the versioned client.pyz bundle and its release metadata."""

import argparse
import hashlib
import json
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from . import CONTRACT_VERSION, __version__
from .catalog import catalog

PACKAGE = "proofmesh_client"
ARCHIVE_NAME = "client.pyz"
MANIFEST_NAME = "client-bundle.json"
CATALOG_NAME = "client-catalog.json"


def _write(bundle, name, data):
    entry = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    entry.compress_type = ZIP_DEFLATED
    entry.create_system = 3
    entry.external_attr = 0o644 << 16
    bundle.writestr(entry, data)


def package_root():
    return Path(__file__).resolve().parent


def archive():
    """Return a deterministic zipapp containing only this package."""
    root = package_root()
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as bundle:
        _write(bundle, "__main__.py",
               b"from proofmesh_client.__main__ import main\nraise SystemExit(main())\n")
        for path in sorted(root.glob("*.py")):
            _write(bundle, f"{PACKAGE}/{path.name}", path.read_bytes())
        for path in sorted(root.glob("*.toml")):
            _write(bundle, f"{PACKAGE}/{path.name}", path.read_bytes())
        for path in sorted((root / "installers").glob("*")):
            if path.is_file():
                _write(bundle, f"{PACKAGE}/installers/{path.name}", path.read_bytes())
    return output.getvalue()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest(artifacts):
    files = {name: {"sha256": digest(data), "size": len(data)} for name, data in artifacts.items()}
    return {
        "schema": 1,
        "client_version": __version__,
        "contract": {"min": CONTRACT_VERSION, "max": CONTRACT_VERSION},
        "files": files,
    }


def build(outdir):
    """Write client.pyz, its digest, installers, catalog and manifest to ``outdir``."""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    root = package_root()
    catalog_bytes = (json.dumps(catalog(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    artifacts = {
        ARCHIVE_NAME: archive(),
        "install.sh": (root / "installers" / "install.sh").read_bytes(),
        "install.ps1": (root / "installers" / "install.ps1").read_bytes(),
        CATALOG_NAME: catalog_bytes,
    }
    for name, data in artifacts.items():
        (outdir / name).write_bytes(data)
    (outdir / (ARCHIVE_NAME + ".sha256")).write_text(digest(artifacts[ARCHIVE_NAME]) + "\n", encoding="ascii")
    document = manifest(artifacts)
    (outdir / MANIFEST_NAME).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("outdir", nargs="?", default="dist")
    args = parser.parse_args(argv)
    document = build(args.outdir)
    print(json.dumps(document, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
