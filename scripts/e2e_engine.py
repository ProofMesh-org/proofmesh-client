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

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "member-secret"
SCHEMA_RE = re.compile(r"\Apm_e2e_[0-9a-f]{12}\Z")
CONFLICTING_HOST_ENV = (
    "DATABASE_URL",
    "PROOFMESH_DB_SCHEMA",
    "PROOFMESH_TOKENS",
    "PROOFMESH_RUST_MEMBER_TOKENS",
    "PROOFMESH_RUST_HOST_TOKEN",
    "PROOFMESH_TOKEN",
    "PROOFMESH_RUST_ALLOW_PUBLIC_BIND",
    "PROOFMESH_RUST_ROUTES",
)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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
    assert {"list_work", "claim_node", "submit_proof", "save_checkpoint"} <= names, sorted(names)

    def call(request_id, name, **arguments):
        reply = exchange({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})
        assert "result" in reply and not reply["result"].get("isError"), reply
        return reply["result"]["content"][0]["text"]

    tasks = call(3, "list_work", view="tasks")
    assert "even_sum_bound" in tasks, tasks[:200]
    claim = json.loads(call(4, "claim_node", agent_id="m1", node_id="demo_root",
                            model_id="gpt-6.2-sol", harness="codex"))
    assert claim["node_id"] == "demo_root" and claim["task_id"] == "even_sum_bound", claim
    released = json.loads(call(5, "save_checkpoint", agent_id="m1", node_id=claim["node_id"],
                               lease_epoch=claim["lease_epoch"], submission_id="smoke-release",
                               release=True, note="Smoke test"))
    assert released["released"] is True, released
    return len(names)


def resolve_host_binary(host=None, engine=None):
    exe_name = "pm-host.exe" if os.name == "nt" else "pm-host"
    engine_path = None
    if engine is not None:
        engine_path = Path(engine).expanduser().resolve()
        if not (engine_path / "rust" / "Cargo.toml").is_file():
            raise SystemExit(
                f"{engine_path} is not a ProofMesh Rust Engine checkout (missing rust/Cargo.toml)"
            )
    if host is not None:
        host_path = Path(host).expanduser().resolve()
        if not host_path.is_file():
            raise SystemExit(f"pm-host binary not found: {host_path}")
        return host_path
    if engine_path is None:
        raise SystemExit("pass --host PATH (or PROOFMESH_HOST_BIN) or --engine PATH (or PROOFMESH_ENGINE)")
    for profile in ("debug", "release"):
        candidate = engine_path / "rust" / "target" / profile / exe_name
        if candidate.is_file():
            return candidate
    raise SystemExit(
        f"pm-host binary not found under {engine_path / 'rust' / 'target'}; "
        "build with `cargo build --locked --manifest-path rust/Cargo.toml -p pm-host --bin pm-host` "
        "or pass --host PATH"
    )


def build_host_env(database_url, schema, tokens_path, port, base_env=None):
    env = dict(os.environ if base_env is None else base_env)
    for key in CONFLICTING_HOST_ENV:
        env.pop(key, None)
    env.update(
        PROOFMESH_DATABASE_URL=database_url,
        PROOFMESH_RUST_BIND=f"127.0.0.1:{port}",
        PROOFMESH_RUST_PG_SCHEMA=schema,
        PROOFMESH_TOKENS_FILE=str(tokens_path),
        PROOFMESH_CAPABILITIES="core",
        PROOFMESH_RUST_BACKEND="mock",
        PROOFMESH_RUST_PUBLIC_DASHBOARD="false",
        RUST_LOG=env.get("RUST_LOG") or "error",
    )
    return env


def write_tokens_file(path):
    payload = json.dumps({TOKEN: {"member_id": "m1", "role": "planner", "roles": ["planner"]}})
    if os.name == "nt":
        path.write_text(payload, encoding="utf-8")
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except BaseException:
        with suppress(OSError):
            path.unlink(missing_ok=True)
        raise
    path.chmod(0o600)


def _validate_schema_name(schema):
    if not SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"unexpected temporary schema name: {schema!r}")


def seed_demo_task(database_url, schema):
    _validate_schema_name(schema)
    import psycopg

    imports = json.dumps(["Mathlib.Data.Nat.Prime.Basic"])
    statement = "2 + 2 ≤ 8"
    with psycopg.connect(database_url) as conn:
        with conn.transaction():
            conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            conn.execute(
                "INSERT INTO tasks(task_id, module_name, frozen_statement, imports, backend, allowed_imports) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                ("even_sum_bound", "Conjectures.Demo.EvenSumBound", statement, imports, "lean", imports),
            )
            conn.execute(
                "INSERT INTO nodes(task_id, node_id, status, statement, imports) "
                "VALUES (%s, %s, %s, %s, %s)",
                ("even_sum_bound", "demo_root", "OPEN", statement, imports),
            )


def drop_schema(database_url, schema):
    _validate_schema_name(schema)
    import psycopg

    with psycopg.connect(database_url) as conn:
        with conn.transaction():
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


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
