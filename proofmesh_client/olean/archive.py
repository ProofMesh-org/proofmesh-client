"""Validate a complete slice in private staging before replacing any Lake files."""

import contextlib
import gzip
import hashlib
import os
from pathlib import Path
import re
import stat
import tarfile
import unicodedata

from .._file_locks import lock_directory
from .download import CacheError

LEAN = Path(".lake/build/lib/lean")
MAX_EXPANDED = 8 * 1024**3
ZERO = bytes(tarfile.BLOCKSIZE)
COMPANIONS = (".olean.private", ".olean.server", ".ir", ".ir.sig", ".ir.private", ".ir.server")
DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)


def _path(name):
    parts = name.split("/")
    if (len(name) > 4096 or len(parts) > 128 or not name.isprintable()
            or any(c in name for c in '\\:<>"|?*')
            or any(not p or p.startswith(".") or p.endswith((".", " "))
                   or DEVICE.fullmatch(p.split(".")[0].rstrip()) for p in parts)):
        raise CacheError("分片包含不安全的模块路径")
    if not name.endswith(".olean"):
        raise CacheError("v1 分片只支持单文件 .olean 模块，不能安装配套产物")
    stem = parts[-1].removesuffix(".olean")
    if any(p.casefold() in {"audit", "root"} for p in (*parts[:-1], stem)):
        raise CacheError("分片包含非预期的缓存文件")
    return Path(*parts)


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _read(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise CacheError("tar 分片不完整")
    return data


def _members(stream):
    # Read one header at a time. Only deterministic regular files and bounded
    # GNU long names are part of the exporter contract. No PAX size overrides,
    # sparse files, links, special nodes, ownership, modes or extraction hooks.
    long_name = None
    while (block := _read(stream, len(ZERO))) != ZERO:
        info = tarfile.TarInfo.frombuf(block, encoding="utf-8", errors="strict")
        if info.type == tarfile.GNUTYPE_LONGNAME and long_name is None and 0 < info.size <= 4096:
            long_name = _read(stream, info.size).removesuffix(b"\0").decode("utf-8")
            if not long_name:
                raise CacheError("无效的 tar 长文件名")
        elif info.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and 0 < info.size <= 2 * 1024**3:
            yield long_name or info.name, info.size
            long_name = None
        else:
            raise CacheError("tar 只允许大小受限的普通缓存文件")
        if any(_read(stream, -info.size % len(ZERO))):
            raise CacheError("tar 文件间的填充数据无效")
    # Read through gzip's CRC and reject hidden second archives or huge padding.
    tail = stream.read(1024**2 + 1)
    if long_name or not len(ZERO) <= len(tail) <= 1024**2 or any(tail):
        raise CacheError("tar 结束标记或尾部无效")


def unpack(shards, stage, module_count, expected=None):
    files, names = {}, set()
    total = 0
    for shard in shards:
        before = len(files)
        with gzip.open(shard, "rb") as stream:
            for name, size in _members(stream):
                rel = _path(name)
                key = _key(name)
                total += size
                if key in names or total > MAX_EXPANDED or len(files) >= module_count:
                    raise CacheError("缓存路径重复或解包超过限制")
                names.add(key)
                digest = hashlib.sha256() if expected is not None else None
                length = size
                # Never use an archive path to write into the staging area.
                files[rel] = stage / f"file-{len(files)}"
                with files[rel].open("xb") as out:
                    while size:
                        chunk = _read(stream, min(size, 1024**2))
                        out.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                        size -= len(chunk)
                if digest is not None and expected.get(name) != (length, digest.hexdigest()):
                    raise CacheError("模块路径、字节数或 SHA-256 与清单不符")
        if len(files) == before:
            raise CacheError("不允许空分片")
    if len(files) != module_count:
        raise CacheError("分片模块数不符")
    return files


def exists(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if (not check(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise CacheError("拒绝链接、重解析点或类型不符的 Lake 路径")
    return True


def directory(path, *, create=False):
    if not exists(path, directory=True):
        if not create:
            raise CacheError("请用 --into 指定已有的 Lake 工作区")
        path.mkdir(mode=0o700)
    return path


def _preflight(root, files):
    """Inspect the whole batch before creating directories or linking backups."""
    missing = {}
    siblings = {}
    for rel in files:
        parent = root
        for component in (LEAN / rel).parts[:-1]:
            parent /= component
            if parent not in missing and not exists(parent, directory=True):
                missing[parent] = None
        if parent in missing:
            continue
        exists(parent / rel.name)
        if parent not in siblings:
            # Name-only lookup also detects dangling links without following them.
            siblings[parent] = {_key(name) for name in os.listdir(parent)}
        stem = _key(rel.stem)
        if any(stem + suffix in siblings[parent] for suffix in COMPANIONS):
            raise CacheError(f"目标模块 {rel.as_posix()} 已有配套产物，整批未安装。请使用干净工程或本地重建")
    return missing


def install(root, files, stage):
    # Cooperating pulls share this lock. A replacement is atomic per file.
    # Keep the previous inodes until the entire slice has been installed.
    if os.name == "nt":
        # Windows creates a persistent lock file. Reject conflicts before even
        # creating that file and repeat under the lock to serialize two pulls.
        _preflight(root, files)
    with lock_directory(root):
        missing = _preflight(root, files)
        created = []
        updates = []
        done = []
        try:
            for folder in missing:
                folder.mkdir(mode=0o700)
                created.append(folder)
            for rel, source in files.items():
                dst = root / LEAN / rel
                old = None
                if exists(dst):
                    old = stage / f"old-{len(updates)}"
                    os.link(dst, old)
                updates.append((source, dst, old))
            for entry in updates:
                source, dst, old = entry
                os.replace(source, dst)
                done.append(entry)
        except BaseException:
            for _, dst, old in reversed(done):
                if old is None:
                    dst.unlink()
                else:
                    os.replace(old, dst)
            for folder in reversed(created):
                with contextlib.suppress(OSError):
                    folder.rmdir()
            raise
