import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fake_host import FakeHost  # noqa: E402


@pytest.fixture
def fake_host():
    return FakeHost()
