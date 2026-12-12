"""Stable per-user paths shared by the client and optional components."""

import os
from pathlib import Path


def data_root():
    root = Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else Path(
        os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    return root.absolute() / "ProofMesh"


def profile_root():
    return data_root()
