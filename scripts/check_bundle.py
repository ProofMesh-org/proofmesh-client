"""Check the public release set, contract, versions and existing digests."""
import hashlib
import json
from pathlib import Path
import sys
import tomllib
from zipfile import ZipFile


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "dist")
    names = {"client.pyz", "install.sh", "install.ps1"}
    if {p.name for p in root.iterdir()} != names | {"client.pyz.sha256", "client-bundle.json"}:
        raise SystemExit("unexpected or missing assets; use a clean output directory")
    manifest = json.loads((root / "client-bundle.json").read_text(encoding="utf-8"))
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    if manifest["schema"] != 1 or manifest["contract"] != {"min": 1, "max": 1}:
        raise SystemExit("unsupported manifest schema or Host contract")
    if manifest["client_version"] != project["project"]["version"] or set(manifest["files"]) != names:
        raise SystemExit("manifest version or asset list mismatch")
    for name, entry in manifest["files"].items():
        data = (root / name).read_bytes()
        if entry["sha256"] != hashlib.sha256(data).hexdigest() or entry["size"] != len(data):
            raise SystemExit(f"{name} does not match the manifest")
    if (root / "client.pyz.sha256").read_text().strip() != manifest["files"]["client.pyz"]["sha256"]:
        raise SystemExit("standalone digest mismatch")
    with ZipFile(root / "client.pyz") as archive:
        if "proofmesh_client/installers/compose.yml" not in archive.namelist():
            raise SystemExit("participant Compose manifest missing from client.pyz")
        if any(n != "__main__.py" and not n.startswith("proofmesh_client/") for n in archive.namelist()):
            raise SystemExit("unexpected package in client.pyz")
    print("bundle ok:", manifest["client_version"])


if __name__ == "__main__":
    main()
