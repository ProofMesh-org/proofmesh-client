import json
import os
import stat
import subprocess
import sys
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts import e2e_engine
from scripts.e2e_engine import (
    build_host_env,
    log_tail,
    process_log,
    resolve_host_binary,
    smoke_proxy,
    start_proxy,
)

ROOT = Path(__file__).resolve().parents[1]
HOST_BIN = os.getenv("PROOFMESH_HOST_BIN")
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


def test_smoke_proxy_uses_canonical_mcp_tools():
    seen = []

    def exchange(message):
        seen.append(message)
        method = message["method"]
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "ProofMesh"}}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "tools": [
                        {"name": "list_work"},
                        {"name": "claim_node"},
                        {"name": "submit_proof"},
                        {"name": "manage_task"},
                    ]
                },
            }
        if method == "tools/call":
            assert message["params"] == {"name": "list_work", "arguments": {"view": "tasks"}}
            return {
                "jsonrpc": "2.0",
                "id": 3,
                "result": {"content": [{"type": "text", "text": json.dumps({"tasks": [{"task_id": "even_sum_bound"}]})}]},
            }
        raise AssertionError(f"unexpected method: {method}")

    assert smoke_proxy(exchange) == 4
    assert [msg["method"] for msg in seen] == ["initialize", "tools/list", "tools/call"]


def test_smoke_proxy_rejects_legacy_only_catalog_and_tool_errors():
    def legacy_catalog(message):
        if message["method"] == "initialize":
            return {"result": {"serverInfo": {"name": "ProofMesh"}}}
        return {
            "result": {
                "tools": [
                    {"name": "list_tasks"},
                    {"name": "claim_next_node"},
                    {"name": "submit_proof"},
                ]
            }
        }

    with pytest.raises(AssertionError):
        smoke_proxy(legacy_catalog)

    def failing_list_work(message):
        if message["method"] == "initialize":
            return {"result": {"serverInfo": {"name": "ProofMesh"}}}
        if message["method"] == "tools/list":
            return {
                "result": {
                    "tools": [
                        {"name": "list_work"},
                        {"name": "claim_node"},
                        {"name": "submit_proof"},
                    ]
                }
            }
        return {"result": {"isError": True, "content": [{"type": "text", "text": "even_sum_bound denied"}]}}

    with pytest.raises(AssertionError):
        smoke_proxy(failing_list_work)


def test_resolve_host_binary_supports_host_and_rust_engine(tmp_path):
    exe_name = "pm-host.exe" if os.name == "nt" else "pm-host"
    direct = tmp_path / exe_name
    direct.write_text("#!/bin/sh\n", encoding="utf-8")
    assert resolve_host_binary(host=direct) == direct.resolve()

    legacy_engine = tmp_path / "legacy-engine"
    (legacy_engine / "proofmesh").mkdir(parents=True)
    (legacy_engine / "proofmesh" / "server.py").write_text("", encoding="utf-8")
    with pytest.raises(SystemExit, match="rust/Cargo.toml"):
        resolve_host_binary(engine=legacy_engine)

    rust_engine = tmp_path / "rust-engine"
    (rust_engine / "rust").mkdir(parents=True)
    (rust_engine / "rust" / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="cargo build"):
        resolve_host_binary(engine=rust_engine)

    release_bin = rust_engine / "rust" / "target" / "release" / exe_name
    release_bin.parent.mkdir(parents=True)
    release_bin.write_text("", encoding="utf-8")
    assert resolve_host_binary(engine=rust_engine) == release_bin.resolve()

    debug_bin = rust_engine / "rust" / "target" / "debug" / exe_name
    debug_bin.parent.mkdir(parents=True)
    debug_bin.write_text("", encoding="utf-8")
    assert resolve_host_binary(engine=rust_engine) == debug_bin.resolve()
    assert resolve_host_binary(host=direct, engine=rust_engine) == direct.resolve()


def test_build_host_env_binds_loopback_and_clears_conflicts(tmp_path):
    tokens = tmp_path / "tokens.json"
    env = build_host_env(
        "postgresql://postgres:postgres@127.0.0.1:5432/proofmesh",
        "pm_e2e_0123456789ab",
        tokens,
        43210,
        base_env={
            "PATH": "/usr/bin",
            "DATABASE_URL": "postgresql://stale",
            "PROOFMESH_DB_SCHEMA": "stale_schema",
            "PROOFMESH_TOKENS": "{}",
            "PROOFMESH_RUST_MEMBER_TOKENS": "x",
            "PROOFMESH_RUST_HOST_TOKEN": "stale-host",
            "PROOFMESH_TOKEN": "stale-token",
            "PROOFMESH_RUST_ALLOW_PUBLIC_BIND": "1",
            "PROOFMESH_RUST_ROUTES": "all",
        },
    )
    assert env["PROOFMESH_RUST_BIND"] == "127.0.0.1:43210"
    assert env["PROOFMESH_DATABASE_URL"] == "postgresql://postgres:postgres@127.0.0.1:5432/proofmesh"
    assert env["PROOFMESH_RUST_PG_SCHEMA"] == "pm_e2e_0123456789ab"
    assert env["PROOFMESH_TOKENS_FILE"] == str(tokens)
    assert env["PROOFMESH_CAPABILITIES"] == "core"
    assert env["PROOFMESH_RUST_BACKEND"] == "mock"
    assert env["PROOFMESH_RUST_PUBLIC_DASHBOARD"] == "false"
    for cleared in (
        "DATABASE_URL",
        "PROOFMESH_DB_SCHEMA",
        "PROOFMESH_TOKENS",
        "PROOFMESH_RUST_MEMBER_TOKENS",
        "PROOFMESH_RUST_HOST_TOKEN",
        "PROOFMESH_TOKEN",
        "PROOFMESH_RUST_ALLOW_PUBLIC_BIND",
        "PROOFMESH_RUST_ROUTES",
    ):
        assert cleared not in env


def test_run_migrates_first_seeds_via_psycopg_and_starts_pm_host(tmp_path, monkeypatch, capsys):
    host_bin = tmp_path / ("pm-host.exe" if os.name == "nt" else "pm-host")
    host_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    events = []
    executed_sql = []

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql, params=None):
            executed_sql.append((sql, params))
            if "INSERT INTO tasks" in sql:
                events.append("seed")
            elif "DROP SCHEMA" in sql:
                events.append("drop")

    fake_psycopg = types.SimpleNamespace(connect=lambda dsn: FakeConn())
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    def fake_run(cmd, *, cwd, env, capture_output, text):
        events.append(("migrate", cmd, env["PROOFMESH_RUST_BIND"], env["PROOFMESH_RUST_PG_SCHEMA"]))
        tokens_path = Path(env["PROOFMESH_TOKENS_FILE"])
        assert tokens_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(tokens_path.stat().st_mode) == 0o600
        assert "PROOFMESH_RUST_ALLOW_PUBLIC_BIND" not in env
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class FakeProc:
        def __init__(self, cmd, *, cwd, env, stdout, stderr, start_new_session):
            events.append(("spawn", cmd, env["PROOFMESH_RUST_BIND"]))
            self.returncode = None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def poll(self):
            return self.returncode

        def terminate(self):
            events.append("terminate")
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

    @contextmanager
    def fake_start_proxy(command):
        events.append(("proxy", command))

        def exchange(message):
            if message["method"] == "initialize":
                return {"result": {"serverInfo": {"name": "ProofMesh"}}}
            if message["method"] == "tools/list":
                return {
                    "result": {
                        "tools": [
                            {"name": "list_work"},
                            {"name": "claim_node"},
                            {"name": "submit_proof"},
                        ]
                    }
                }
            assert message["params"] == {"name": "list_work", "arguments": {"view": "tasks"}}
            return {"result": {"content": [{"type": "text", "text": "even_sum_bound"}]}}

        yield exchange

    monkeypatch.setattr(e2e_engine, "free_port", lambda: 45123)
    monkeypatch.setattr(e2e_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(e2e_engine.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(e2e_engine, "wait_health", lambda port, proc, log_path: {"version": "4.2.1"})
    monkeypatch.setattr(e2e_engine, "start_proxy", fake_start_proxy)

    rc = e2e_engine.run(host=host_bin, database_url="postgresql://postgres:postgres@127.0.0.1:5432/proofmesh")
    assert rc == 0
    assert events[0][0] == "migrate"
    assert events[0][1] == [str(host_bin.resolve()), "--migrate"]
    assert events[0][2] == "127.0.0.1:45123"
    assert events[1] == "seed"
    assert events[2] == ("spawn", [str(host_bin.resolve())], "127.0.0.1:45123")
    assert events[3][0] == "proxy"
    assert "http://127.0.0.1:45123/mcp" in events[3][1]
    assert "terminate" in events
    assert events[-1] == "drop"
    insert_sql = [sql for sql, _ in executed_sql if sql.startswith("INSERT INTO ")]
    assert len(insert_sql) == 2
    assert all("%s" in sql and "?" not in sql for sql in insert_sql)
    assert "e2e ok: Host 4.2.1 tools=3 task=even_sum_bound" in capsys.readouterr().out


@pytest.mark.skipif(not ((HOST_BIN or ENGINE) and DATABASE),
                    reason="set PROOFMESH_HOST_BIN or PROOFMESH_ENGINE, plus PROOFMESH_E2E_DATABASE_URL")
def test_client_proxy_against_real_engine():
    command = [sys.executable, str(ROOT / "scripts" / "e2e_engine.py"),
               "--database-url", DATABASE]
    if HOST_BIN:
        command += ["--host", HOST_BIN]
    if ENGINE:
        command += ["--engine", ENGINE]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "e2e ok" in result.stdout
