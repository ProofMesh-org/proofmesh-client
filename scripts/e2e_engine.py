"""End-to-end smoke: the client proxy against a real Engine Host.

Requires an Engine dev checkout and PostgreSQL. It starts the Host in
mock-verifier mode in a temporary schema, then exercises initialize, tools/list
and list_tasks over the stdio proxy. No Lean or team credentials are used.
"""

import argparse
import json
import os
import queue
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

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "member-secret"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(port, process, log_path, timeout=30):
    deadline = time.monotonic() + timeout
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/health", headers={"Authorization": "Bearer " + TOKEN})
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Host exited with {process.returncode}:\n{log_tail(log_path)}")
        try:
            with urllib.request.urlopen(request, timeout=1) as response:
                return json.load(response)
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Host did not become healthy:\n{log_tail(log_path)}")


def log_tail(path):
    with Path(path).open("rb") as log:
        end = log.seek(0, os.SEEK_END)
        log.seek(max(0, end - 2000))
        return log.read(2000).decode("utf-8", errors="replace")


@contextmanager
def process_log(path):
    """Capture child output in a new scratch file and remove it on exit."""
    log = path.open("xb")
    try:
        with log:
            yield log
    finally:
        # On Windows a venv launcher can exit before its child closes its
        # inherited log handle. Retry only this transient sharing violation.
        deadline = time.monotonic() + 1
        while True:
            try:
                path.unlink(missing_ok=True)
                break
            except PermissionError as error:
                if getattr(error, "winerror", None) != 32 or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


def wait_for_exit(process):
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def read_responses(stdout, responses):
    try:
        for line in stdout:
            responses.put(line)
    except (OSError, UnicodeError) as error:
        responses.put(error)
    finally:
        responses.put(None)


@contextmanager
def start_proxy(command):
    # Windows select() only supports sockets. A reader thread can wait on the
    # pipe while the test enforces its deadline, even for an unfinished line.
    with (
        tempfile.TemporaryDirectory(prefix="proofmesh-proxy-") as directory,
        process_log(log_path := Path(directory) / "proxy.log") as log,
        subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=log, encoding="utf-8", bufsize=1, start_new_session=True,
        ) as proxy,
    ):
        responses = queue.Queue()
        reader = threading.Thread(target=read_responses, args=(proxy.stdout, responses), daemon=True)
        reader.start()

        def exchange(message, timeout=15):
            try:
                proxy.stdin.write(json.dumps(message) + "\n")
                proxy.stdin.flush()
            except OSError as error:
                raise RuntimeError("could not send client proxy request:\n" + log_tail(log_path)) from error
            deadline = time.monotonic() + timeout
            try:
                line = responses.get(timeout=timeout)
            except queue.Empty:
                raise RuntimeError("client proxy timed out:\n" + log_tail(log_path)) from None
            if line is None:
                # stdout may close just before the process flushes stderr.
                # Give it a short chance to exit within the request deadline.
                with suppress(subprocess.TimeoutExpired):
                    proxy.wait(timeout=max(0, min(1, deadline - time.monotonic())))
                raise RuntimeError("client proxy closed:\n" + log_tail(log_path))
            if isinstance(line, Exception):
                raise RuntimeError("could not read client proxy response:\n" + log_tail(log_path)) from line
            try:
                return json.loads(line)
            except json.JSONDecodeError as error:
                raise RuntimeError("invalid JSON from client proxy:\n" + log_tail(log_path)) from error

        try:
            yield exchange
        except BaseException:
            proxy.kill()
            raise
        finally:
            with suppress(OSError):
                proxy.stdin.close()
            wait_for_exit(proxy)
            reader.join()


def smoke_proxy(exchange):
    initialized = exchange({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert initialized["result"]["serverInfo"]["name"] == "ProofMesh", initialized
    tools = exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in tools["result"]["tools"]}
    assert {"list_tasks", "claim_next_node", "submit_proof"} <= names, sorted(names)
    tasks = exchange({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                      "params": {"name": "list_tasks", "arguments": {}}})
    text = tasks["result"]["content"][0]["text"]
    assert "even_sum_bound" in text, text[:200]
    return len(names)


def run(engine, database_url, engine_python=None, bundle=None):
    engine = Path(engine).expanduser().resolve()
    if not (engine / "proofmesh" / "server.py").is_file():
        raise SystemExit(f"{engine} is not a ProofMesh Engine checkout")
    if not database_url:
        raise SystemExit("set PROOFMESH_E2E_DATABASE_URL or pass --database-url (PostgreSQL)")
    schema = "pm_e2e_" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory(prefix="proofmesh-client-e2e-") as directory:
        temporary = Path(directory)
        tokens = temporary / "tokens.json"
        tokens.write_text(json.dumps({TOKEN: {"member_id": "m1", "role": "planner", "roles": ["planner"]}}),
                          encoding="utf-8")
        if os.name != "nt":
            tokens.chmod(0o600)
        port = free_port()
        log_path = temporary / "host.log"
        with process_log(log_path) as log, subprocess.Popen(
            [engine_python or sys.executable, "-u", "-m", "proofmesh.server",
             "--db", database_url, "--db-schema", schema, "--seed-demo", "--verifier-backend", "mock",
             "--host", "127.0.0.1", "--port", str(port), "--tokens-file", str(tokens),
             "--no-public-dashboard"],
            cwd=engine, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        ) as host:
            try:
                health = wait_health(port, host, log_path)
                entry = ["-I", str(bundle.resolve()), "mcp"] if bundle else ["-m", "proofmesh_client.stdio"]
                command = [sys.executable, "-u", *entry, "--url", f"http://127.0.0.1:{port}/mcp", "--token", TOKEN]
                with start_proxy(command) as exchange:
                    count = smoke_proxy(exchange)
                print(f"e2e ok: Host {health.get('version')} tools={count} task=even_sum_bound")
            finally:
                host.terminate()
                wait_for_exit(host)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", default=os.getenv("PROOFMESH_ENGINE"),
                        help="path to an Engine checkout (default: PROOFMESH_ENGINE)")
    parser.add_argument("--database-url", default=os.getenv("PROOFMESH_E2E_DATABASE_URL"),
                        help="PostgreSQL DSN (default: PROOFMESH_E2E_DATABASE_URL)")
    parser.add_argument("--engine-python", default=os.getenv("PROOFMESH_E2E_PYTHON"),
                        help="Python with psycopg for the Engine process")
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
    if not args.engine:
        parser.error("pass --engine PATH or set PROOFMESH_ENGINE")
    if not args.database_url:
        parser.error("pass --database-url or set PROOFMESH_E2E_DATABASE_URL")
    return run(args.engine, args.database_url, args.engine_python, args.bundle)


if __name__ == "__main__":
    raise SystemExit(main())
