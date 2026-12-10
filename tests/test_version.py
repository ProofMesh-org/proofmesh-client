import subprocess
import sys
from pathlib import Path

import tomllib

from proofmesh_client import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_declared_versions_match():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == __version__


def test_check_version_accepts_matching_tag():
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_version.py"), f"v{__version__}"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_check_version_rejects_other_tag():
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_version.py"), "v0.0.0"],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert "does not match" in result.stderr
