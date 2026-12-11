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


def write_private(path, data):
    """Write bytes to a 0600 file through an atomic replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        with os.fdopen(fd, "wb") as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
