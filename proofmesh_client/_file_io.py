"""Private staging, publication and regular-file snapshots."""

import contextlib
import errno
import os
import stat
import tempfile
from pathlib import Path


class FileStateConflictError(ValueError):
    """Raised when a target file changed between snapshot and publish."""

    def __init__(self, message, *, preserved=None):
        super().__init__(message)
        self.preserved = preserved


@contextlib.contextmanager
def _staged_file(path, content, mode=0o600, newline=None):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        options = {} if isinstance(content, bytes) else dict(encoding="utf-8", newline=newline)
        with os.fdopen(fd, "w" if options else "wb", **options) as out:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            out.write(content)
            out.flush()
            os.fsync(fd)
            info = os.fstat(fd)
        yield temp, info
    finally:
        Path(temp).unlink(missing_ok=True)


def atomic_write(path, content, *, replace=True, newline=None):
    """Write bytes or UTF-8 text through a private temp file, then publish atomically."""
    with _staged_file(Path(path), content, newline=newline) as (temp, _):
        publish = os.replace if replace else os.link
        publish(temp, path)


def _file_state(data, info):
    return (data, info.st_mode & 0o777, info.st_uid, info.st_gid, info.st_dev, info.st_ino)


def capture_file_state(path):
    """Capture a regular file as (bytes, mode, uid, gid, dev, ino), or None if missing.

    Symlinks and non-regular files are rejected without blocking on FIFOs.
    """
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"拒绝使用符号链接 {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"拒绝使用非常规文件 {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝使用符号链接 {path}") from exc
        raise
    with os.fdopen(fd, "rb") as stream:
        finfo = os.fstat(stream.fileno())
        if not stat.S_ISREG(finfo.st_mode):
            raise ValueError(f"拒绝使用非常规文件 {path}")
        data = stream.read()
    return _file_state(data, finfo)


def _move_no_clobber(src, dst):
    if os.name == "nt":
        os.rename(src, dst)
        return
    if os.link in os.supports_follow_symlinks:
        os.link(src, dst, follow_symlinks=False)
    else:
        os.link(src, dst)
    Path(src).unlink(missing_ok=True)
