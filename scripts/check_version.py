"""Check that a release tag matches both package version declarations."""

import pathlib
import re
import sys

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.11+ guarantees it
    import tomli as tomllib


ROOT = pathlib.Path(__file__).resolve().parents[1]
VERSION = re.compile(r'__version__\s*=\s*"([^"]+)"')


def declared_versions():
    init = (ROOT / "proofmesh_client" / "__init__.py").read_text(encoding="utf-8")
    match = VERSION.search(init)
    if match is None:
        raise SystemExit("proofmesh_client/__init__.py has no __version__")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return match.group(1), project["project"]["version"]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        raise SystemExit("usage: check_version.py vX.Y.Z")
    tag = argv[0]
    expected = tag.removeprefix("v")
    package, project = declared_versions()
    if package != project:
        raise SystemExit(f"version mismatch: __init__={package} pyproject={project}")
    if package != expected:
        raise SystemExit(f"tag {tag} does not match package version {package}")
    print(f"version ok: {package}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
