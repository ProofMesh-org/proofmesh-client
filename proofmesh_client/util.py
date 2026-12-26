"""Small filesystem helpers shared by the client entry points."""

import contextlib
import errno
import os
import stat
import tempfile
from pathlib import Path


class FileStateConflictError(ValueError):
    """Raised when a target file changed between snapshot and publish."""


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


def capture_file_state(path):
    """Capture a regular file as (bytes, mode, uid, gid, dev, ino), or None if missing.

    Symlinks and non-regular files are rejected without blocking on FIFOs.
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
    try:
        fd = os.open(path, flags)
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
    return (data, finfo.st_mode & 0o777, finfo.st_uid, finfo.st_gid, finfo.st_dev, finfo.st_ino)


def snapshot_file(path):
    """Snapshot a regular file as (bytes, mode, uid, gid), or None if missing.

    Symlinks and non-regular files are rejected so managed paths cannot be
    redirected outside the credential directory.
    """
    state = capture_file_state(path)
    return None if state is None else state[:4]


def compare_and_replace(path, content, expected, *, mode=0o600):
    """Stage content in a temp file and publish only if path still matches expected."""
    path = Path(path)
    raw = content if isinstance(content, bytes) else content.encode("utf-8")
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        with os.fdopen(fd, "wb") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), mode)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
            tinfo = os.fstat(out.fileno())
            published = (
                raw,
                tinfo.st_mode & 0o777,
                tinfo.st_uid,
                tinfo.st_gid,
                tinfo.st_dev,
                tinfo.st_ino,
            )
        if expected is None:
            if path.is_symlink():
                raise ValueError(f"拒绝使用符号链接 {path}")
            try:
                os.link(temp, path)
            except FileExistsError as exc:
                if path.is_symlink():
                    raise ValueError(f"拒绝使用符号链接 {path}") from exc
                raise FileStateConflictError(f"{path} changed before write") from exc
        else:
            live = capture_file_state(path)
            if live != expected:
                raise FileStateConflictError(f"{path} changed before write")
            os.replace(temp, path)
        return published
    finally:
        Path(temp).unlink(missing_ok=True)


def restore_file_if_matches(path, orig_state, expected_current):
    """Restore path to orig_state only if it still matches expected_current."""
    path = Path(path)
    if orig_state is None:
        try:
            live = capture_file_state(path)
        except (OSError, ValueError):
            return False
        if live is None:
            return True
        if live != expected_current:
            return False
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False
    data, mode, uid, gid = orig_state[:4]
    try:
        compare_and_replace(path, data, expected_current, mode=mode)
    except (OSError, ValueError):
        return False
    if os.name != "nt":
        try:
            os.chown(path, uid, gid)
        except (PermissionError, OSError):
            pass
    return True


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


@contextlib.contextmanager
def lock_directory(path, *, nofollow=True):
    """Acquire an exclusive advisory lock on a directory across cooperating processes."""
    path = Path(path)
    if nofollow and path.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {path}")
    if os.name == "nt":
        import msvcrt

        lock_path = path / ".proofmesh.lock"
        if lock_path.is_symlink():
            raise ValueError(f"拒绝使用符号链接 {lock_path}")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        except BaseException:
            os.close(fd)
            raise
        try:
            yield
        finally:
            try:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            finally:
                os.close(fd)
                try:
                    lock_path.unlink()
                except OSError:
                    pass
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
