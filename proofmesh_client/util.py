"""Small filesystem helpers shared by the client entry points."""

import contextlib
import errno
import os
import secrets
import stat
import sys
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


def snapshot_file(path):
    """Snapshot (bytes, mode, uid, gid) for a regular file, or None if missing."""
    state = capture_file_state(path)
    return None if state is None else state[:4]


def _move_no_clobber(src, dst):
    if os.name == "nt":
        os.rename(src, dst)
        return
    if os.link in os.supports_follow_symlinks:
        os.link(src, dst, follow_symlinks=False)
    else:
        os.link(src, dst)
    Path(src).unlink(missing_ok=True)


def _restore_quarantined(staged_old, path):
    try:
        _move_no_clobber(staged_old, path)
        return None
    except OSError:
        return staged_old


def _discard_if_unchanged(staged_old, expected):
    try:
        if capture_file_state(staged_old) == expected:
            staged_old.unlink(missing_ok=True)
            return None
    except (OSError, ValueError):
        pass
    return staged_old


def _quarantine(path, expected):
    """Check the actual file moved aside, including races after the precheck."""
    if capture_file_state(path) != expected:
        raise FileStateConflictError(f"{path} changed before write")
    staged = path.with_name(f".{path.name}.conflict-{secrets.token_hex(6)}")
    try:
        os.rename(path, staged)
    except FileNotFoundError as exc:
        raise FileStateConflictError(f"{path} changed before write") from exc
    try:
        if capture_file_state(staged) == expected:
            return staged
    except (OSError, ValueError) as exc:
        preserved = _restore_quarantined(staged, path)
        note = f"（已保留冲突副本 {preserved}）" if preserved else ""
        raise ValueError(f"{str(exc).replace(str(staged), str(path))}{note}") from exc
    raise FileStateConflictError(f"{path} changed before write", preserved=_restore_quarantined(staged, path))


def compare_and_replace(path, content, expected, *, mode=0o600):
    """Publish without overwriting another writer. Already-open writable fds remain live."""
    path = Path(path)
    raw = content if isinstance(content, bytes) else content.encode("utf-8")
    with _staged_file(path, raw, mode) as (temp, info):
        staged = _quarantine(path, expected) if expected is not None else None
        try:
            os.link(temp, path)
        except FileExistsError as exc:
            preserved = _discard_if_unchanged(staged, expected) if staged else None
            if path.is_symlink():
                note = f"（已保留冲突副本 {preserved}）" if preserved else ""
                raise ValueError(f"拒绝使用符号链接 {path}{note}") from exc
            raise FileStateConflictError(f"{path} changed before write", preserved=preserved) from exc
        except OSError:
            if staged:
                _restore_quarantined(staged, path)
            raise
        if staged:
            _discard_if_unchanged(staged, expected)
        return _file_state(raw, info)


def restore_file_if_matches(path, orig_state, expected_current, *, conflicts=None):
    """Undo only our own write, using the same quarantine checks as publication."""
    path = Path(path)
    try:
        if orig_state is None:
            if not path.exists() and not path.is_symlink():
                return True
            _quarantine(path, expected_current).unlink()
        else:
            data, mode, uid, gid = orig_state[:4]
            compare_and_replace(path, data, expected_current, mode=mode)
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    os.chown(path, uid, gid, follow_symlinks=False)
        return True
    except FileStateConflictError as exc:
        if exc.preserved is not None and conflicts is not None:
            conflicts.append(str(exc.preserved))
        return False
    except (OSError, ValueError):
        return False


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


@contextlib.contextmanager
def _lock_pending_dirs(paths, pending, *, managed):
    with contextlib.ExitStack() as stack:
        for parent in sorted({paths[role].parent for role in pending}):
            if managed and parent.is_symlink():
                raise ValueError(f"拒绝使用符号链接 {parent}")
            try:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if managed:
                    stack.enter_context(lock_directory(parent, nofollow=True))
            except OSError as exc:
                raise ValueError(
                    f"设备已授权但无法锁定凭据目录 {parent}，请核对设备并重新授权"
                ) from exc
        yield


def _snapshot_pending(paths, pending, expired):
    snaps = {}
    for role in pending:
        path = paths[role]
        try:
            snap = capture_file_state(path)
        except OSError as exc:
            if exc.errno == errno.ELOOP or path.is_symlink():
                raise ValueError(f"拒绝使用符号链接 {path}") from exc
            raise ValueError(f"无法读取凭据文件 {path}，请核对设备并重新授权") from exc
        if role in expired:
            if snap is None:
                raise ValueError("凭据文件已变化，请重新运行安装脚本")
            try:
                current = snap[0].decode("utf-8").strip()
            except UnicodeDecodeError:
                raise ValueError("凭据文件已变化，请重新运行安装脚本") from None
            if current != expired[role]:
                raise ValueError("凭据文件已变化，请重新运行安装脚本")
            if sys.platform != "win32" and snap[1] & 0o077:
                raise ValueError(f"token file is group/world accessible; run chmod 600 {path}")
        elif snap is not None:
            raise ValueError("凭据文件已变化，请重新运行安装脚本")
        snaps[role] = snap
    return snaps


def _write_pending(paths, pending, tokens, snaps):
    written = []
    for role in pending:
        path = paths[role]
        try:
            published = compare_and_replace(path, tokens[role] + "\n", snaps[role])
            written.append((role, published))
        except (OSError, ValueError) as exc:
            conflicts = []
            if isinstance(exc, FileStateConflictError) and exc.preserved is not None:
                conflicts.append(str(exc.preserved))
            failed = [
                str(paths[done])
                for done, published in reversed(written)
                if not restore_file_if_matches(paths[done], snaps[done], published, conflicts=conflicts)
            ]
            notes = []
            if failed:
                notes.append(f"回滚失败：{', '.join(failed)}")
            if conflicts:
                notes.append(f"已保留冲突副本：{', '.join(conflicts)}")
            note = f"（{'；'.join(notes)}）" if notes else ""
            if isinstance(exc, FileStateConflictError):
                raise ValueError(f"凭据文件已变化，请重新运行安装脚本{note}") from exc
            if isinstance(exc, ValueError):
                if note:
                    raise ValueError(f"{exc}{note}") from exc
                raise
            raise ValueError(
                f"设备已授权但无法写入 {path}，请核对设备并重新授权{note}"
            ) from exc


def commit_credential_files(paths, pending, tokens, expired, *, managed):
    """Verify all targets under managed directory locks and attempt rollback on write failure."""
    with _lock_pending_dirs(paths, pending, managed=managed):
        snaps = _snapshot_pending(paths, pending, expired)
        _write_pending(paths, pending, tokens, snaps)
