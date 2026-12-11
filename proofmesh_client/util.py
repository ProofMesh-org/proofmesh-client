"""Small filesystem helpers shared by the client entry points."""

from contextlib import contextmanager
import os
import tempfile
from pathlib import Path


def atomic_write(path, content, *, replace=True):
    """Write UTF-8 text through a private temp file, then publish atomically."""
    path = Path(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            out.write(content)
        if replace:
            os.replace(temp, path)
        else:
            os.link(temp, path)  # Atomic no-clobber, including concurrent invocations.
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def installation_lock(directory):
    with (directory/"install.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("此配置正在由另一个安装程序更新") from exc
        yield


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
