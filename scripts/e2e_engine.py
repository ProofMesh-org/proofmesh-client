"""End-to-end smoke: the client proxy against a real Engine Host.

Requires an Engine dev checkout and PostgreSQL. It starts the Host in
mock-verifier mode in a temporary schema, then exercises initialize, tools/list
and list_tasks over the stdio proxy. No Lean or team credentials are used.
"""

import argparse
import json
import os
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "member-secret"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(port, process, log_path, timeout=30):
    deadline = time.time() + timeout
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/health", headers={"Authorization": "Bearer " + TOKEN})
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Host exited with {process.returncode}:\n{log_path.read_text()[-2000:]}")
        try:
            with urllib.request.urlopen(request, timeout=1) as response:
                return json.load(response)
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Host did not become healthy:\n{log_path.read_text()[-2000:]}")


def exchange(proxy, message, timeout=15):
    proxy.stdin.write(json.dumps(message) + "\n")
    proxy.stdin.flush()
    ready, _, _ = select.select([proxy.stdout], [], [], timeout)
    if not ready:
        raise RuntimeError("client proxy timed out: " + proxy.stderr.read(2000))
    line = proxy.stdout.readline()
    if not line:
        raise RuntimeError("client proxy closed: " + proxy.stderr.read(2000))
    return json.loads(line)


def run(engine, database_url, engine_python=None):
    engine = Path(engine).expanduser().resolve()
    if not (engine / "proofmesh" / "server.py").is_file():
        raise SystemExit(f"{engine} is not a ProofMesh Engine checkout")
    if not database_url:
        raise SystemExit("set PROOFMESH_E2E_DATABASE_URL or pass --database-url (PostgreSQL)")
    schema = "pm_e2e_" + secrets.token_hex(6)
    temporary = Path(tempfile.mkdtemp(prefix="proofmesh-client-e2e-"))
    tokens = temporary / "tokens.json"
    tokens.write_text(json.dumps({TOKEN: {"member_id": "m1", "role": "planner", "roles": ["planner"]}}),
                      encoding="utf-8")
    if os.name != "nt":
        os.chmod(tokens, 0o600)
    port = free_port()
    log_path = temporary / "host.log"
    log = log_path.open("w", encoding="utf-8")
    host = subprocess.Popen(
        [engine_python or sys.executable, "-u", "-m", "proofmesh.server",
         "--db", database_url, "--db-schema", schema, "--seed-demo", "--verifier-backend", "mock",
         "--host", "127.0.0.1", "--port", str(port), "--tokens-file", str(tokens),
         "--no-public-dashboard"],
        cwd=engine, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    proxy = None
    try:
        health = wait_health(port, host, log_path)
        proxy = subprocess.Popen(
            [sys.executable, "-u", "-m", "proofmesh_client.stdio",
             "--url", f"http://127.0.0.1:{port}/mcp", "--token", TOKEN],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, start_new_session=True)
        initialized = exchange(proxy, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert initialized["result"]["serverInfo"]["name"] == "ProofMesh", initialized
        tools = exchange(proxy, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {tool["name"] for tool in tools["result"]["tools"]}
        assert {"list_tasks", "claim_next_node", "submit_proof"} <= names, sorted(names)
        tasks = exchange(proxy, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "list_tasks", "arguments": {}}})
        text = tasks["result"]["content"][0]["text"]
        assert "even_sum_bound" in text, text[:200]
        print(f"e2e ok: Host {health.get('version')} tools={len(names)} task=even_sum_bound")
    finally:
        if proxy is not None:
            proxy.stdin.close()
            try:
                proxy.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proxy.kill()
        host.terminate()
        try:
            host.wait(timeout=10)
        except subprocess.TimeoutExpired:
            host.kill()
        log.close()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", default=os.getenv("PROOFMESH_ENGINE"),
                        help="path to an Engine checkout (default: PROOFMESH_ENGINE)")
    parser.add_argument("--database-url", default=os.getenv("PROOFMESH_E2E_DATABASE_URL"),
                        help="PostgreSQL DSN (default: PROOFMESH_E2E_DATABASE_URL)")
    parser.add_argument("--engine-python", default=os.getenv("PROOFMESH_E2E_PYTHON"),
                        help="Python with psycopg for the Engine process")
    args = parser.parse_args(argv)
    if not args.engine:
        parser.error("pass --engine PATH or set PROOFMESH_ENGINE")
    if not args.database_url:
        parser.error("pass --database-url or set PROOFMESH_E2E_DATABASE_URL")
    return run(args.engine, args.database_url, args.engine_python)


if __name__ == "__main__":
    raise SystemExit(main())
