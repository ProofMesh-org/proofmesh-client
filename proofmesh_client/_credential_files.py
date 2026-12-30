"""Lock, validate and publish a batch of device credentials."""

import contextlib
import errno
import sys

from ._file_io import FileStateConflictError


@contextlib.contextmanager
def lock_pending_dirs(paths, pending, *, managed, lock_directory):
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


def snapshot_pending(paths, pending, expired, *, capture_file_state):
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


def write_pending(paths, pending, tokens, snaps, *, compare_and_replace, restore_file_if_matches):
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
