"""Build the two official same-origin mirrors. Run as python -m scripts.build_hosted."""

import argparse
import json
from pathlib import Path

from proofmesh_client import bundle


def build_hosted(directory, dev_revision=None, *, staging_origin=None, production_origin=None):
    document = bundle.build(directory, dev_revision=dev_revision, staging_origin=staging_origin, production_origin=production_origin)
    origin = staging_origin if dev_revision is not None else production_origin or "https://proofmesh.goldbach.tech"
    for name, start, end, assignment in (
        ("install.sh", "    artifacts=$origin", "    dir=", '    artifacts="$origin/client/v3"'),
        ("install.ps1", "$artifacts = $origin", "$python =", '$artifacts = "$origin/client/v3"'),
    ):
        path = directory / name
        script = path.read_text(encoding="utf-8")
        # The raw GitHub channel uses a separate fallback. Hosted scripts must
        # take both the API and the archive from the selected deployment.
        before = script[:script.index(start)]
        after = script[script.index(end, script.index(start)):]
        rendered = before.replace("__ORIGIN__", origin) + assignment + "\n" + after
        path.write_bytes(rendered.encode())
    artifacts = {name: (directory / name).read_bytes() for name in document["files"]}
    document["files"] = bundle.manifest(artifacts)["files"]
    (directory / bundle.MANIFEST_NAME).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--dev-revision")
    parser.add_argument("--staging-origin", help="Required HTTPS origin for a DEV bundle")
    parser.add_argument("--production-origin", help="HTTPS origin for a stable bundle")
    args = parser.parse_args()
    build_hosted(args.directory, args.dev_revision, staging_origin=args.staging_origin, production_origin=args.production_origin)
