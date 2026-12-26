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


def compare_and_replace(path, content, expected, *, mode=0o600):
    """Stage content in a temp file and publish only if path still matches expected.

    Serializes cooperating clients via lock_directory and guards against non-cooperating
    external writes, replacements, or symlinks via same-directory quarantine, post-move
    verification, and no-clobber link publish. Requires same-directory rename/link support;
    cannot prevent writes via an already-open writable fd after post-quarantine check.
    """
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
            return published

        if capture_file_state(path) != expected:
            raise FileStateConflictError(f"{path} changed before write")
        staged_old = path.parent / f".{path.name}.conflict-{secrets.token_hex(6)}"
        try:
            os.rename(path, staged_old)
        except FileNotFoundError as exc:
            raise FileStateConflictError(f"{path} changed before write") from exc
        try:
            actual = capture_file_state(staged_old)
        except ValueError as exc:
            preserved = _restore_quarantined(staged_old, path)
            msg = str(exc).replace(str(staged_old), str(path))
            if preserved is not None:
                msg += f"（已保留冲突副本 {preserved}）"
            raise ValueError(msg) from exc
        except OSError:
            _restore_quarantined(staged_old, path)
            raise
        if actual != expected:
            preserved = _restore_quarantined(staged_old, path)
            raise FileStateConflictError(f"{path} changed before write", preserved=preserved)
        try:
            os.link(temp, path)
        except FileExistsError as exc:
            preserved = _discard_if_unchanged(staged_old, expected)
            if path.is_symlink():
                note = f"（已保留冲突副本 {preserved}）" if preserved else ""
                raise ValueError(f"拒绝使用符号链接 {path}{note}") from exc
            raise FileStateConflictError(f"{path} changed before write", preserved=preserved) from exc
        except OSError:
            _restore_quarantined(staged_old, path)
            raise
        _discard_if_unchanged(staged_old, expected)
        return published
    finally:
        Path(temp).unlink(missing_ok=True)


def restore_file_if_matches(path, orig_state, expected_current, *, conflicts=None):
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
        staged_old = path.parent / f".{path.name}.conflict-{secrets.token_hex(6)}"
        try:
            os.rename(path, staged_old)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            actual = capture_file_state(staged_old)
        except (OSError, ValueError):
            actual = None
        if actual == expected_current:
            try:
                staged_old.unlink(missing_ok=True)
                return True
            except OSError:
                return False
        preserved = _restore_quarantined(staged_old, path)
        if preserved is not None and conflicts is not None:
            conflicts.append(str(preserved))
        return False

    data, mode, uid, gid = orig_state[:4]
    try:
        compare_and_replace(path, data, expected_current, mode=mode)
    except FileStateConflictError as exc:
        if exc.preserved is not None and conflicts is not None:
            conflicts.append(str(exc.preserved))
        return False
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
def _lock_directory_nt(path):
    import msvcrt

    lock_path = Path(path) / ".proofmesh.lock"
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
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(fd)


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
    """Lock pending credential directories, verify initial snapshots, and commit atomically."""
    with _lock_pending_dirs(paths, pending, managed=managed):
        snaps = _snapshot_pending(paths, pending, expired)
        _write_pending(paths, pending, tokens, snaps)
