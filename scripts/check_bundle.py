"""Check the public release set, contract, versions and existing digests."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tomllib
from zipfile import ZipFile


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path, nargs="?", default=Path("dist"))
    parser.add_argument("--dev-revision")
    args = parser.parse_args()
    root = args.root
    names = {"client.pyz", "install.sh", "install.ps1"}
    if {p.name for p in root.iterdir()} != names | {"client.pyz.sha256", "client-bundle.json"}:
        raise SystemExit("unexpected or missing assets; use a clean output directory")
    manifest = json.loads((root / "client-bundle.json").read_text(encoding="utf-8"))
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    if manifest["schema"] != 1 or manifest["contract"] != {"min": 1, "max": 1}:
        raise SystemExit("unsupported manifest schema or Host contract")
    version = project["project"]["version"]
    revision = args.dev_revision
    if revision is not None:
        if not re.fullmatch("[0-9a-f]{40}", revision) or manifest.get("engine_commit") != revision:
            raise SystemExit("unexpected dev revision")
        if manifest.get("channel") != "dev":
            raise SystemExit("missing dev channel")
        version += f".dev0+g{revision[:12]}"
    elif "channel" in manifest or "engine_commit" in manifest:
        raise SystemExit("dev metadata in stable bundle")
    if manifest["client_version"] != version or set(manifest["files"]) != names:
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
        compose = archive.read("proofmesh_client/installers/compose.yml").decode()
        image, = [line.split()[1] for line in compose.splitlines() if line.strip().startswith("image:")]
        if revision:
            if image != "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v3-dev-" + revision:
                raise SystemExit("unexpected dev image")
        elif not re.fullmatch(r"ghcr\.io/proofmesh-org/proofmesh-verifier:participant-v3\.\d+\.\d+", image):
            raise SystemExit("unexpected stable image")
        if any(n != "__main__.py" and not n.startswith("proofmesh_client/") for n in archive.namelist()):
            raise SystemExit("unexpected package in client.pyz")
    print("bundle ok:", manifest["client_version"])


if __name__ == "__main__":
    main()
