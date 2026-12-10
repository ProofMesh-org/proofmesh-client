import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from proofmesh_client.stdio import LeaseTracker, claim_window, mcp_url, read_token_file

ROOT = Path(__file__).resolve().parents[1]


def _proxy(origin, *extra):
    return subprocess.Popen(
        [sys.executable, "-m", "proofmesh_client.stdio", "--url", origin + "/mcp",
         "--token", "member-token", *extra],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1,
    )


def _call(proc, message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, proc.stderr.read()
    return json.loads(line)


def test_claim_window_and_lease_tracker():
    response = {"result": {"content": [{"type": "text", "text": json.dumps(
        {"node_id": "n1", "lease_epoch": 4, "dispatched": True})}]}}
    claim = claim_window("claim_node", {"agent_id": "a1"}, response)
    assert claim == {"node_id": "n1", "lease_epoch": 4, "agent_id": "a1"}
    tracker = LeaseTracker()
    tracker.observe("claim_node", {"agent_id": "a1"}, response)
    assert tracker.claims[("a1", "n1")]["lease_epoch"] == 4


def test_mcp_url_accepts_root_or_full_endpoint():
    assert mcp_url("https://team.example") == "https://team.example/mcp"
    assert mcp_url("https://team.example/") == "https://team.example/mcp"
    assert mcp_url("https://team.example/mcp") == "https://team.example/mcp"
    with pytest.raises(ValueError):
        mcp_url("file:///tmp/host")


def test_token_file_rejects_group_readable_permissions(tmp_path):
    token = tmp_path / "token"
    token.write_text("secret\n")
    if os.name == "posix":
        token.chmod(0o644)
        with pytest.raises(ValueError, match="chmod 600"):
            read_token_file(token)
    token.chmod(0o600)
    assert read_token_file(token) == "secret"


def test_proxy_initialize_and_tools_list(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin)
        try:
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert reply["result"]["serverInfo"]["name"] == "fake"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert [tool["name"] for tool in reply["result"]["tools"]] == ["claim_node", "save_checkpoint"]
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_proxy_maps_maintenance_and_upgrade(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin)
        try:
            host.mode = "maintenance"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert reply["error"]["code"] == -32012
            assert reply["error"]["data"]["error"] == "host_maintenance"
            host.mode = "upgrade"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "initialize"})
            assert reply["error"]["code"] == -32011
            assert reply["error"]["data"]["retry_after_seconds"] == 3
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_proxy_budget_blocks_only_budgeted_tools(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--max-calls", "1")
        try:
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}})
            assert reply["result"]
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": "verify_draft", "arguments": {}}})
            assert reply["error"]["code"] == -32010
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_proxy_auto_releases_a_claim_on_exit(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--auto-release")
        reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}})
        assert reply["result"]
        proc.stdin.close()
        proc.wait(timeout=10)
        releases = [message for message in host.mcp_calls
                    if message.get("method") == "tools/call"
                    and (message.get("params") or {}).get("name") == "save_checkpoint"]
        assert releases
        arguments = releases[-1]["params"]["arguments"]
        assert arguments["release"] is True
        assert arguments["node_id"] == "n1"
        assert arguments["lease_epoch"] == 3


def _fake_engine(tmp_path, signature):
    package = tmp_path / signature / "proofmesh"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    if signature == "noarg":
        (package / "mcp_stdio.py").write_text(
            "import sys\ndef main():\n    print('ENGINE', sys.argv[1:])\n")
    else:
        (package / "mcp_stdio.py").write_text(
            "def main(argv=None):\n    print('ENGINE', list(argv or []))\n")
    return tmp_path / signature


def test_local_delegation_supports_old_and_new_engine_entry(tmp_path):
    for signature in ("noarg", "argv"):
        engine = _fake_engine(tmp_path, signature)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(engine), str(ROOT)))}
        for argv in (["--db", "board.sqlite3"], ["--db=board.sqlite3"]):
            result = subprocess.run([sys.executable, "-m", "proofmesh_client.stdio", *argv],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
            assert result.returncode == 0, result.stderr
            assert "ENGINE" in result.stdout
            assert argv[0] in result.stdout


def test_local_mode_without_engine_is_a_readable_error():
    code = f"""
import sys
class Block:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "proofmesh" or fullname.startswith("proofmesh."):
            raise ImportError("blocked for isolated test")
sys.meta_path.insert(0, Block())
sys.path.insert(0, {str(ROOT)!r})
from proofmesh_client import stdio
raise SystemExit(stdio.main(["--db", "missing.sqlite3"]))
"""
    result = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1
    assert "ProofMesh Engine" in result.stderr
    assert "Traceback" not in result.stderr


def test_proxy_does_not_auto_release_a_pending_submission(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--auto-release")
        _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}})
        reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "submit_proof", "arguments": {
                                 "agent_id": "a1", "node_id": "n1", "lease_epoch": 3,
                                 "submission_id": "s1", "proof_body": "by trivial"}}})
        assert reply["result"]
        proc.stdin.close()
        proc.wait(timeout=10)
        releases = [message for message in host.mcp_calls
                    if message.get("method") == "tools/call"
                    and (message.get("params") or {}).get("name") == "save_checkpoint"]
        assert not releases


def test_proxy_reads_a_private_token_file(tmp_path, fake_host):
    token = tmp_path / "token"
    token.write_text("member-token\n")
    token.chmod(0o600)
    host = fake_host
    host.protected = True
    with host:
        proc = subprocess.Popen(
            [sys.executable, "-m", "proofmesh_client.stdio", "--url", host.origin + "/mcp",
             "--token-file", str(token)],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1)
        try:
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert reply["result"]["serverInfo"]["name"] == "fake"
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
