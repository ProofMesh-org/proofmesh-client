import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.e2e_engine import start_proxy

ROOT = Path(__file__).resolve().parents[1]
ENGINE = os.getenv("PROOFMESH_ENGINE")
DATABASE = os.getenv("PROOFMESH_E2E_DATABASE_URL")


def test_proxy_exchanges_utf8_lines():
    child = r"""
import json
import sys

for line in sys.stdin:
    reply = {"id": json.loads(line)["id"], "result": "\u8bc1\u660e"}
    sys.stdout.buffer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
"""
    with start_proxy([sys.executable, "-u", "-c", child]) as exchange:
        assert exchange({"id": 1}) == {"id": 1, "result": "证明"}
        assert exchange({"id": 2}) == {"id": 2, "result": "证明"}


def test_proxy_timeout_reports_stderr_with_unfinished_line():
    child = """
import sys
import time

sys.stdin.readline()
print("{}")
sys.stdin.readline()
sys.stderr.write("x" * 128_000 + "still waiting for Host\\n")
sys.stdout.write("{")
time.sleep(20)
"""
    started = time.monotonic()
    with pytest.raises(RuntimeError, match=r"(?s)client proxy timed out:.*still waiting for Host"):
        with start_proxy([sys.executable, "-u", "-c", child]) as exchange:
            assert exchange({"id": 1}) == {}
            exchange({"id": 2}, timeout=2)
    assert time.monotonic() - started < 10


def test_proxy_exit_reports_stderr():
    child = """
import sys

sys.stdin.readline()
print("failed to start proxy", file=sys.stderr)
"""
    with pytest.raises(RuntimeError, match=r"(?s)client proxy closed:.*failed to start proxy"):
        with start_proxy([sys.executable, "-u", "-c", child]) as exchange:
            exchange({"id": 1})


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
