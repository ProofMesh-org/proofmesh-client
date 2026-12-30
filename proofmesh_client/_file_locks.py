"""Advisory directory locks for cooperating client processes."""

import contextlib
import errno
import os
from pathlib import Path


@contextlib.contextmanager
def _lock_directory_nt(path):
    import msvcrt

    lock_path = Path(path) / ".proofmesh.lock"
    if lock_path.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {lock_path}")
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def lock_directory(path, *, nofollow=True):
    """Acquire an exclusive advisory lock on a directory across cooperating processes."""
    path = Path(path)
    if nofollow and path.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {path}")
    if os.name == "nt":
        with _lock_directory_nt(path):
            yield
        return

    import fcntl

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | (getattr(os, "O_NOFOLLOW", 0) if nofollow else 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝使用符号链接 {path}") from exc
        raise
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
