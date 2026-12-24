"""Small filesystem helpers shared by the client entry points."""

import os
import stat
import tempfile
from pathlib import Path


def atomic_write(path, content, *, replace=True, newline=None):
    """Write bytes or UTF-8 text through a private temp file, then publish atomically."""
    path = Path(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        if isinstance(content, bytes):
            handle = os.fdopen(fd, "wb")
        else:
            handle = os.fdopen(fd, "w", encoding="utf-8", newline=newline)
        with handle as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        if replace:
            os.replace(temp, path)
        else:
            os.link(temp, path)  # Atomic no-clobber, including concurrent invocations.
    finally:
        Path(temp).unlink(missing_ok=True)


def snapshot_file(path):
    """Snapshot a regular file as (bytes, mode, uid, gid), or None if missing.

    Symlinks and non-regular files are rejected so managed paths cannot be
    redirected outside the credential directory.
    """
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"拒绝使用符号链接 {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"拒绝使用非常规文件 {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        data = stream.read()
    return (data, info.st_mode & 0o777, info.st_uid, info.st_gid)


def restore_file(path, snap):
    """Restore a file from snapshot_file(); return False if restoration fails."""
    path = Path(path)
    if path.is_symlink():
        return False
    if snap is None:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    data, mode, uid, gid = snap
    try:
        atomic_write(path, data)
        if os.name != "nt":
            os.chmod(path, mode)
            try:
                os.chown(path, uid, gid)
            except PermissionError:
                # Non-root processes cannot restore another owner; keep current uid/gid.
                pass
        return True
    except OSError:
        return False
