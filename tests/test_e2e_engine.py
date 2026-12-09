import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENGINE = os.getenv("PROOFMESH_ENGINE")


@pytest.mark.skipif(not ENGINE, reason="set PROOFMESH_ENGINE to an Engine checkout")
def test_client_proxy_against_real_engine():
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "e2e_engine.py"), "--engine", ENGINE],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "e2e ok" in result.stdout
