import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fake_host import FakeHost  # noqa: E402


@pytest.fixture
def fake_host():
    return FakeHost()


@pytest.fixture
def ps1_downloader():
    """Extract embedded Python for network tests that run without PowerShell."""
    script = (ROOT / "proofmesh_client/installers/install.ps1").read_text(encoding="utf-8")
    match = re.search(r"'([^']+urllib\.request[^']+)'\s*\|\s*& \$python", script)
    assert match, "Cannot find the embedded Python downloader in install.ps1"
    return match.group(1)
