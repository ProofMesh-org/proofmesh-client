"""Local Rust Host configuration and temporary demo schema for the Engine smoke."""

import json
import os
import re
import socket
from contextlib import suppress
from pathlib import Path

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
