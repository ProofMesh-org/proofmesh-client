"""Publish the agent adapter catalogue consumed by Host and Web.

The Python registry is the source of truth for snippets and client metadata.
This module renders a stable JSON document so another repository never needs to
import client code to draw the invite page or workbench.
"""

from . import CONTRACT_VERSION, __version__
from .clients import CLIENTS
from .tools import PROVER_TOOLS

SCHEMA = 1


def _entry(client):
    return {
        "id": client.id,
        "label": client.label,
        "docs": client.docs,
        "transport": client.transport,
        "harness": client.harness_id,
        "config_path": client.config_path,
        "path_note": client.path_note,
        "scope": client.scope,
        "root": list(client.root),
        "note": client.note,
        "token_env_upper": client.token_env_upper,
        "remote_entry": client.remote_entry,
        "stdio_entry": client.stdio_entry,
        "remote_yaml": client.remote_yaml,
        "stdio_yaml": client.stdio_yaml,
        "argv": list(client.argv) if client.argv else None,
        "stdio_argv": list(client.stdio_argv) if client.stdio_argv else None,
        "stdio_args_flag": client.stdio_args_flag,
    }


def catalog():
    """Return a JSON-serializable snapshot of the adapter registry."""
    clients = [_entry(client) for client in CLIENTS]
    return {
        "schema": SCHEMA,
        "contract": CONTRACT_VERSION,
        "client_version": __version__,
        "clients": clients,
        "prover_tools": sorted(PROVER_TOOLS),
    }
