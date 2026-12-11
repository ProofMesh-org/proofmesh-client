import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.e2e_engine import log_tail, process_log, start_proxy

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


def test_proxy_exit_reports_stderr_even_if_stdout_closes_first():
    child = """
import os
import sys
import time

sys.stdin.readline()
os.close(sys.stdout.fileno())
time.sleep(0.1)
print("failed to start proxy", file=sys.stderr)
"""
    with pytest.raises(RuntimeError, match=r"(?s)client proxy closed:.*failed to start proxy"):
        with start_proxy([sys.executable, "-u", "-c", child]) as exchange:
            exchange({"id": 1})


def test_proxy_invalid_json_reports_stderr():
    child = """
import sys

sys.stdin.readline()
print("could not decode a proxy message", file=sys.stderr)
print("not JSON")
"""
    with pytest.raises(RuntimeError, match=r"(?s)invalid JSON from client proxy:.*could not decode"):
        with start_proxy([sys.executable, "-u", "-c", child]) as exchange:
            exchange({"id": 1})


def test_log_tail_can_read_a_plain_file_repeatedly(tmp_path):
    path = tmp_path / "proxy.log"
    payload = b"x" * 2000 + "失败\n".encode("utf-8")
    with path.open("wb") as log:
        log.write(payload)
        log.flush()
        assert log_tail(path) == payload[-2000:].decode("utf-8")
        assert log_tail(path) == payload[-2000:].decode("utf-8")
    assert path.read_bytes() == payload


def test_process_log_retries_a_windows_sharing_violation(tmp_path, monkeypatch):
    path = tmp_path / "host.log"
    unlink = Path.unlink
    attempts = []

    def try_unlink(current, **kwargs):
        if current == path:
            attempts.append(current)
            if len(attempts) == 1:
                error = PermissionError("sharing violation")
                error.winerror = 32
                raise error
        unlink(current, **kwargs)

    monkeypatch.setattr(Path, "unlink", try_unlink)
    with process_log(path) as log:
        log.write(b"temporary diagnostics\n")
    assert attempts == [path, path]
    assert not path.exists()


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
