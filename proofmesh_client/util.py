"""Shared filesystem operations and credential transactions."""

# Keep the original module attributes available to callers of util.
import contextlib
import errno
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path

from . import _credential_files
from ._file_io import (
    FileStateConflictError,
    _file_state,
    _move_no_clobber,
    _staged_file,
    atomic_write,
    capture_file_state,
)
from ._file_locks import _lock_directory_nt, lock_directory


def snapshot_file(path):
    """Snapshot (bytes, mode, uid, gid) for a regular file, or None if missing."""
    state = capture_file_state(path)
    return None if state is None else state[:4]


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


# Resolve the file operations here so replacements on util also apply to batches.
@contextlib.contextmanager
def _lock_pending_dirs(paths, pending, *, managed):
    with _credential_files.lock_pending_dirs(paths, pending, managed=managed, lock_directory=lock_directory):
        yield


def _snapshot_pending(paths, pending, expired):
    return _credential_files.snapshot_pending(paths, pending, expired, capture_file_state=capture_file_state)


def _write_pending(paths, pending, tokens, snaps):
    return _credential_files.write_pending(
        paths, pending, tokens, snaps,
        compare_and_replace=compare_and_replace,
        restore_file_if_matches=restore_file_if_matches,
    )


def commit_credential_files(paths, pending, tokens, expired, *, managed):
    """Verify all targets under managed directory locks and attempt rollback on write failure."""
    with _lock_pending_dirs(paths, pending, managed=managed):
        snaps = _snapshot_pending(paths, pending, expired)
        _write_pending(paths, pending, tokens, snaps)
