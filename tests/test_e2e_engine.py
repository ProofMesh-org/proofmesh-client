import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENGINE = os.getenv("PROOFMESH_ENGINE")
DATABASE = os.getenv("PROOFMESH_E2E_DATABASE_URL")


@pytest.mark.skipif(not (ENGINE and DATABASE),
                    reason="set PROOFMESH_ENGINE and PROOFMESH_E2E_DATABASE_URL")
def test_client_proxy_against_real_engine():
    command = [sys.executable, str(ROOT / "scripts" / "e2e_engine.py"),
               "--engine", ENGINE, "--database-url", DATABASE]
    if os.getenv("PROOFMESH_E2E_PYTHON"):
        command += ["--engine-python", os.getenv("PROOFMESH_E2E_PYTHON")]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "e2e ok" in result.stdout
