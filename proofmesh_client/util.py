"""Small filesystem helpers shared by the client entry points."""

import os
import tempfile
from pathlib import Path


def atomic_write(path, content, *, replace=True, newline=None):
    """Write UTF-8 text through a private temp file, then publish atomically."""
    path = Path(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            out.write(content)
        if replace:
            os.replace(temp, path)
        else:
            os.link(temp, path)  # Atomic no-clobber, including concurrent invocations.
    finally:
        Path(temp).unlink(missing_ok=True)
