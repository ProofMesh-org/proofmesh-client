"""Stable per-user paths shared by the client and optional components."""

import os
from pathlib import Path


def data_root():
    root = Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else Path(
        os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    return root.absolute() / "ProofMesh"


def profile_root():
    return data_root()


def components_path():
    return data_root() / "components.json"


def worker_host_root(host):
    import hashlib
    key = hashlib.sha256(host.encode()).hexdigest()[:20]
    return data_root() / "worker" / key


def worker_root(host, name):
    return worker_host_root(host) / name
