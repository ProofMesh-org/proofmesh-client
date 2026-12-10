import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fake_host import FakeHost  # noqa: E402


@pytest.fixture(autouse=True)
def _no_desktop_side_effects(monkeypatch):
    """Never touch the real clipboard or browser while running the suite."""
    from proofmesh_client import client_setup

    monkeypatch.setattr(client_setup, "copy_to_clipboard", lambda text: False)
    monkeypatch.setattr(client_setup, "open_browser", lambda url: False)


@pytest.fixture
def fake_host():
    return FakeHost()
