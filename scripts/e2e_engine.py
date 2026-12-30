"""End-to-end smoke: the client proxy against a real Rust Engine Host (`pm-host`).

Requires a compiled `pm-host` binary (or ProofMesh Engine checkout with built
`pm-host`) and PostgreSQL. It migrates a temporary schema via `pm-host --migrate`,
seeds the public `even_sum_bound` demo task via `psycopg`, starts `pm-host` in
mock-verifier mode on loopback, and exercises discovery, task listing and
lease handoff over the stdio proxy. No Lean or team credentials are used.
"""

import argparse
import json
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager, suppress
from pathlib import Path

# Support both direct script execution and imports through the scripts package.
if __package__:
    from . import _e2e_host as _host, _e2e_proxy as _proxy
else:
    import _e2e_host as _host
    import _e2e_proxy as _proxy

TOKEN = _host.TOKEN
SCHEMA_RE = _host.SCHEMA_RE
CONFLICTING_HOST_ENV = _host.CONFLICTING_HOST_ENV
free_port = _host.free_port
resolve_host_binary = _host.resolve_host_binary
build_host_env = _host.build_host_env
write_tokens_file = _host.write_tokens_file
_validate_schema_name = _host._validate_schema_name
seed_demo_task = _host.seed_demo_task
drop_schema = _host.drop_schema

ROOT = _proxy.ROOT
log_tail = _proxy.log_tail
process_log = _proxy.process_log
wait_for_exit = _proxy.wait_for_exit
read_responses = _proxy.read_responses
start_proxy = _proxy.start_proxy
smoke_proxy = _proxy.smoke_proxy


def wait_health(port, process, log_path, timeout=30):
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/health", headers={"Authorization": "Bearer " + TOKEN})
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Host exited with {process.returncode}:\n{log_tail(log_path)}")
        try:
            with opener.open(request, timeout=1) as response:
                return json.load(response)
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Host did not become healthy:\n{log_tail(log_path)}")


def run(host=None, database_url=None, engine=None, bundle=None):
    host_bin = resolve_host_binary(host=host, engine=engine)
    if not database_url:
        raise SystemExit("set PROOFMESH_E2E_DATABASE_URL or pass --database-url (PostgreSQL)")
    schema = "pm_e2e_" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory(prefix="proofmesh-client-e2e-") as directory:
        temporary = Path(directory)
        tokens = temporary / "tokens.json"
        write_tokens_file(tokens)
        port = free_port()
        env = build_host_env(database_url, schema, tokens, port)
        try:
            migrate = subprocess.run(
                [str(host_bin), "--migrate"],
                cwd=host_bin.parent,
                env=env,
                capture_output=True,
                text=True,
            )
            if migrate.returncode != 0:
                raise RuntimeError(
                    f"pm-host --migrate exited with {migrate.returncode}:\n"
                    f"{migrate.stdout}{migrate.stderr}"
                )
            seed_demo_task(database_url, schema)
            log_path = temporary / "host.log"
            with process_log(log_path) as log, subprocess.Popen(
                [str(host_bin)],
                cwd=host_bin.parent,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            ) as host_proc:
                try:
                    health = wait_health(port, host_proc, log_path)
                    entry = ["-I", str(bundle.resolve()), "mcp"] if bundle else ["-m", "proofmesh_client.stdio"]
                    command = [sys.executable, "-u", *entry, "--url", f"http://127.0.0.1:{port}/mcp", "--token", TOKEN]
                    with start_proxy(command) as exchange:
                        count = smoke_proxy(exchange)
                    print(f"e2e ok: Host {health.get('version')} tools={count} task=even_sum_bound")
                finally:
                    host_proc.terminate()
                    wait_for_exit(host_proc)
        finally:
            with suppress(Exception):
                drop_schema(database_url, schema)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("PROOFMESH_HOST_BIN"),
                        help="path to compiled pm-host binary (default: PROOFMESH_HOST_BIN)")
    parser.add_argument("--engine", default=os.getenv("PROOFMESH_ENGINE"),
                        help="path to a ProofMesh Rust Engine checkout (default: PROOFMESH_ENGINE)")
    parser.add_argument("--database-url", default=os.getenv("PROOFMESH_E2E_DATABASE_URL"),
                        help="PostgreSQL DSN (default: PROOFMESH_E2E_DATABASE_URL)")
    parser.add_argument("--bundle", type=Path, help="exercise a built client.pyz")
    parser.add_argument("--url", help="read-only MCP smoke on a deployment using PROOFMESH_TOKEN")
    args = parser.parse_args(argv)
    if args.url:
        if not args.bundle or not os.getenv("PROOFMESH_TOKEN"):
            parser.error("--url requires --bundle and PROOFMESH_TOKEN")
        command = [sys.executable, "-I", str(args.bundle.resolve()), "mcp", "--url", args.url]
        with start_proxy(command) as exchange:
            for i, method in enumerate(("initialize", "tools/list"), 1):
                reply = exchange({"jsonrpc": "2.0", "id": i, "method": method, "params": {}})
                if "result" not in reply:
                    raise SystemExit(f"{method} failed")
            print("Host MCP reachable, tools:", len(reply["result"]["tools"]))
        return 0
    if not (args.host or args.engine):
        parser.error("pass --host PATH (or PROOFMESH_HOST_BIN) or --engine PATH (or PROOFMESH_ENGINE)")
    if not args.database_url:
        parser.error("pass --database-url or set PROOFMESH_E2E_DATABASE_URL")
    return run(host=args.host, database_url=args.database_url, engine=args.engine, bundle=args.bundle)


if __name__ == "__main__":
    raise SystemExit(main())
