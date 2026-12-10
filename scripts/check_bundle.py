"""Verify a built bundle without relying on shell-specific heredocs."""

import hashlib
import json
import pathlib
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = pathlib.Path(argv[0] if argv else "dist")
    manifest = json.loads((root / "client-bundle.json").read_text(encoding="utf-8"))
    if manifest.get("schema") != 1:
        raise SystemExit("unsupported manifest schema")
    for name, entry in manifest["files"].items():
        data = (root / name).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if entry.get("sha256") != digest:
            raise SystemExit(f"{name} digest does not match the manifest")
        if entry.get("size") != len(data):
            raise SystemExit(f"{name} size does not match the manifest")
    print(f"bundle ok: {manifest['client_version']} {len(manifest['files'])} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
