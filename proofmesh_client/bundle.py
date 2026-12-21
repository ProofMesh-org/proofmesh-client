"""Compatibility entry point for release tooling, excluded from the zipapp."""
from proofmesh_build import ARCHIVE_NAME, MANIFEST_NAME, archive, build, installer_files, main, manifest

if __name__ == "__main__":
    raise SystemExit(main())
