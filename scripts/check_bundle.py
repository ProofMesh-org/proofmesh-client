"""Verify a built bundle without relying on shell-specific heredocs."""

import hashlib
import json
import pathlib
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = pathlib.Path(argv[0] if argv else "dist")
    manifest = json.loads((root / "client-bundle.json").read_text(encoding="utf-8"))
    data = (root / "client.pyz").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if manifest.get("schema") != 1:
        raise SystemExit("unsupported manifest schema")
    if manifest["files"]["client.pyz"]["sha256"] != digest:
        raise SystemExit("client.pyz digest does not match the manifest")
    if manifest["files"]["client.pyz"].get("size") != len(data):
        raise SystemExit("client.pyz size does not match the manifest")
    print(f"bundle ok: {manifest['client_version']} {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
