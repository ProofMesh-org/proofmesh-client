"""Merge and roll back user MCP registrations without putting tokens in them."""
import hashlib
import json
import os
import stat
from pathlib import Path
import tempfile
import tomllib
from urllib.parse import urlsplit

from .clients import STDIO_PROXY, _stdio_entry, find


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_):
    raise ValueError


def _load(client, original):
    try:
        if client.id == "codex":
            return tomllib.loads((original or b"").decode("utf-8"))
        document = json.loads((original if original is not None else b"{}").decode("utf-8-sig"),
                              object_pairs_hook=_json_object, parse_constant=_invalid_constant)
        if not isinstance(document, dict):
            raise ValueError
        return document
    except (ValueError, RecursionError):
        raise ValueError("配置格式无法安全合并，请手动配置") from None


def _server_map(document, root):
    for key in root:
        document = document.setdefault(key, {})
        if not isinstance(document, dict):
            raise ValueError("MCP 配置结构不兼容，请手动配置")
    return document


def _registration(client, argv):
    if client.id == "codex":
        return ("mcp_servers",), dict(command=argv[0], args=argv[1:])
    entry = _stdio_entry(client, argv)
    if entry.get("command") == STDIO_PROXY:
        entry["command"] = argv[0]
    return client.root, entry


def _toml_block(name, entry, newline):
    return newline.join(("", f"[mcp_servers.{name}]",
                         "command = " + json.dumps(entry["command"], ensure_ascii=False),
                         "args = " + json.dumps(entry["args"], ensure_ascii=False), "")).encode("utf-8")


def _skip_space(text, index):
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _members(text, index):
    decoder = json.JSONDecoder()
    index = _skip_space(text, index + 1)
    while text[index] != "}":
        start = index
        key, end_key = decoder.raw_decode(text, start)
        value = _skip_space(text, _skip_space(text, end_key) + 1)
        _, end = decoder.raw_decode(text, value)
        yield key, start, value, end
        index = _skip_space(text, end)
        if text[index] == "}":
            return
        index = _skip_space(text, index + 1)


def _edit_json(original, keys, entry, *, remove=False):
    # The document was validated before reaching this function. Splice only
    # our entry so unrelated whitespace, string escapes and numbers are kept.
    text = original.decode("utf-8-sig") if original is not None else "{}\n"
    opening = _skip_space(text, 0)
    for depth, key in enumerate(keys):
        members = list(_members(text, opening))
        match = next((index for index, item in enumerate(members) if item[0] == key), None)
        if match is None:
            for nested_key in reversed(keys[depth + 1:]):
                entry = {nested_key: entry}
            offset = members[-1][3] if members else opening + 1
            newline = "\r\n" if "\r\n" in text else "\n"
            addition = ("," if members else "") + newline + "  " * (depth + 1)
            addition += json.dumps(key) + ": " + json.dumps(entry)
            if not members and text[offset] == "}":
                addition += newline + "  " * depth
            updated = text[:offset] + addition + text[offset:]
            break
        _, start, opening, end = members[match]
        if remove and depth == len(keys) - 1:
            if match + 1 < len(members):
                end = members[match + 1][1]
            elif match > 0:
                start = members[match - 1][3]
            updated = text[:start] + text[end:]
            break
    return updated.encode("utf-8-sig" if original and original.startswith(b"\xef\xbb\xbf") else "utf-8")


def _merge(client, original, name, argv):
    document = _load(client, original)
    root, entry = _registration(client, argv)
    servers = _server_map(document, root)
    if name in servers:
        if servers[name] == entry:
            return original
        raise ValueError("同名 MCP 项已有其他设置，请手动处理")
    servers[name] = entry
    if client.id == "codex":
        original = original or b""
        newline = "\r\n" if b"\r\n" in original else "\n"
        updated = original + _toml_block(name, entry, newline)
        # Reject incompatible TOML layouts (e.g. pre-existing inline tables).
        if _load(client, updated) != document:
            raise ValueError("TOML 配置结构不兼容，请手动配置")
        return updated
    return _edit_json(original, (*root, name), entry)


def _remove_registration(client, current, name, argv):
    document = _load(client, current)
    root, entry = _registration(client, argv)
    servers = _server_map(document, root)
    if name not in servers:
        return current
    if servers[name] != entry:
        raise ValueError("MCP 项已有其他设置")
    if client.id != "codex":
        return _edit_json(current, (*root, name), entry, remove=True)
    del servers[name]
    for newline in ("\n", "\r\n"):
        block = _toml_block(name, entry, newline)
        if current.count(block) == 1:
            updated = current.replace(block, b"", 1)
            after = _load(client, updated)
            if not servers and "mcp_servers" not in after:
                del document["mcp_servers"]
            if after == document:
                return updated
            raise ValueError("TOML 配置已有其他改动")
    raise ValueError("TOML 的 MCP 项已有其他改动")


def _read(path):
    if path.is_symlink():
        raise ValueError("配置是符号链接，请手动配置")
    try:
        if not path.is_file() and path.exists():
            raise ValueError("配置路径不是普通文件")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def availability(agent):
    if not agent.can_merge:
        return "需手动配置（项目级或非 JSON 配置）"
    path = agent.target
    try:
        original = _read(path)
        parent = path.parent
        while not parent.exists():
            parent = parent.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            return "配置目录不可写"
        if original is not None and not os.access(path, os.W_OK):
            return "配置文件不可写"
        # Use a probe name outside the namespace of actual profile registrations.
        _merge(agent.client, original, "proofmesh-install-preview", ["python", "client.pyz"])
    except (ValueError, RecursionError):
        return "配置无法安全合并，请手动配置"
    except OSError:
        return "无法读取配置，请手动配置"
    return None


def _replace(path, content, *, new=False, mode=None):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-")
    try:
        with os.fdopen(fd, "wb") as stream:
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if new and os.name == "nt":
            os.rename(temporary, path)
        elif new:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def journal_dir(root, host):
    return root / hashlib.sha256(host.encode()).hexdigest()[:20]


def merge_registration(agent, name, argv, journal):
    """Caller holds the shared Agent installation lock."""
    path = agent.target
    path = path.parent.resolve() / path.name
    original = _read(path)
    updated = _merge(agent.client, original, name, argv)
    if original == updated:
        return None

    journal.mkdir(mode=0o700, parents=True, exist_ok=True)
    records = sorted(journal.glob("*.json"))
    index = int(records[-1].stem) + 1 if records else 1
    record = journal / f"{index:012d}.json"
    backup = record.with_suffix(".bak")
    if original is not None:
        _replace(backup, original)
    mode = stat.S_IMODE(path.stat().st_mode) & 0o777 if original is not None else None
    metadata = dict(path=str(path), previous=original is not None, mode=mode, client=agent.client.id,
                    name=name, argv=argv, installed=hashlib.sha256(updated).hexdigest())
    _replace(record, json.dumps(metadata).encode("utf-8"))
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _read(path) != original:
            raise ValueError("客户端配置刚刚被修改，请重试")
        _replace(path, updated, new=original is None, mode=mode)
    except (OSError, ValueError):
        record.unlink()
        backup.unlink(missing_ok=True)
        raise
    return backup if original is not None else None


def journal_paths(root):
    return {path for path, _ in journal_entries(root)}


def journal_entries(root):
    entries = set()
    for record in root.glob("*/*.json"):
        try:
            metadata = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        path = metadata.get("path") if isinstance(metadata, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        if path and name:
            entries.add((Path(path), name))
    return entries


def rollback(journal):
    """Restore the snapshot or remove the still-owned entry from a changed file."""
    conflicts = []
    conflicted_paths = set()
    restored = []
    for record in sorted(journal.glob("*.json"), reverse=True):
        metadata = json.loads(record.read_text(encoding="utf-8"))
        path = Path(metadata["path"])
        backup = record.with_suffix(".bak")
        if path in conflicted_paths:
            continue
        try:
            original = backup.read_bytes() if metadata["previous"] else None
            current = _read(path)
            if current is None and original is not None:
                raise ValueError("原有配置已删除")
            if current is not None and current != original:
                if hashlib.sha256(current).hexdigest() == metadata["installed"]:
                    updated, mode = original, metadata["mode"]
                else:
                    updated = _remove_registration(find(metadata["client"]), current,
                                                   metadata["name"], metadata["argv"])
                    mode = stat.S_IMODE(path.stat().st_mode) & 0o777
                if updated != current:
                    if _read(path) != current:
                        raise ValueError("配置刚刚被修改")
                    if updated is None:
                        path.unlink()
                    else:
                        _replace(path, updated, mode=mode)
                    restored.append(path)
        except (OSError, ValueError):
            conflicts.append((path, backup if metadata["previous"] else None))
            conflicted_paths.add(path)
            continue
        record.unlink()
        backup.unlink(missing_ok=True)
    return restored, conflicts


def _legacy_root(client):
    return ("mcp_servers",) if client.id == "codex" else ("mcpServers",)


def _entry_values(entry):
    values = []
    if not isinstance(entry, dict):
        return values
    for key in ("command", "args"):
        value = entry.get(key)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, list):
            values.extend(str(item) for item in value)
    return values


def _legacy_entry(entry):
    return any("client.pyz" in value or "proofmesh-mcp-stdio" in value
               for value in _entry_values(entry))


def _entry_host(entry):
    for value in _entry_values(entry):
        path = Path(value)
        if path.name == "client.pyz":
            try:
                profile = json.loads((path.parent / "profile.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                profile = None
            host = profile.get("host") if isinstance(profile, dict) else None
            if isinstance(host, str) and host:
                return host.rstrip("/")
        if value.startswith(("http://", "https://")):
            parts = urlsplit(value)
            if parts.scheme and parts.netloc:
                return parts.scheme + "://" + parts.netloc
    return None


def _expected_without(document, root, name):
    import copy
    expected = copy.deepcopy(document)
    target = expected
    for key in root:
        target = target.get(key) if isinstance(target, dict) else None
    if isinstance(target, dict):
        target.pop(name, None)
    return expected


def _remove_toml_section(original, name):
    text = original.decode("utf-8")
    lines = text.splitlines(keepends=True)
    headers = {f"[mcp_servers.{name}]", f'[mcp_servers."{name}"]'}
    start = next((index for index, line in enumerate(lines) if line.strip() in headers), None)
    if start is None:
        return None
    end = start + 1
    while end < len(lines) and not lines[end].lstrip().startswith("["):
        end += 1
    return "".join(lines[:start] + lines[end:]).encode("utf-8")


def _normalize_path(path):
    path = Path(path)
    return path.parent.resolve() / path.name


def legacy_uninstall(agents, host, protected_paths=(), protected_entries=()):
    """Remove journal-less proofmesh-* entries that belong to this Host."""
    removed = []
    manual = []
    skipped = []
    protected = {_normalize_path(path) for path in protected_paths}
    protected_entries = {(_normalize_path(path), name) for path, name in protected_entries}
    host = host.rstrip("/")
    seen = set()
    for agent in agents:
        if agent.client.id not in ("codex", "claude-code") or agent.target is None:
            continue
        path = _normalize_path(agent.target)
        key = (agent.client.id, path)
        if key in seen:
            continue
        seen.add(key)
        if path in protected:
            skipped.append((path, "", "配置有 journal 冲突，需人工处理"))
            continue
        try:
            original = _read(path)
        except (OSError, ValueError):
            manual.append((path, "", "无法读取配置或配置是符号链接"))
            continue
        if original is None:
            continue
        names = []
        parsed = False
        try:
            document = _load(agent.client, original)
            parsed = True
            root = _legacy_root(agent.client)
            target = document
            for part in root:
                target = target.get(part) if isinstance(target, dict) else None
            if not isinstance(target, dict):
                continue
            names = sorted(name for name, entry in target.items()
                           if name.startswith("proofmesh-") and _legacy_entry(entry))
            for name in names:
                current = _read(path)
                if current is None:
                    manual.append((path, name, "配置已删除"))
                    continue
                current_document = _load(agent.client, current)
                current_target = current_document
                for part in root:
                    current_target = current_target.get(part) if isinstance(current_target, dict) else None
                if not isinstance(current_target, dict) or name not in current_target:
                    continue
                if (path, name) in protected_entries:
                    skipped.append((path, name, "由 journal 持有"))
                    continue
                entry = current_target[name]
                if not _legacy_entry(entry):
                    manual.append((path, name, "条目已变化，需人工确认"))
                    continue
                owner = _entry_host(entry)
                if owner is None:
                    manual.append((path, name, "无法确认所属 Host，需人工确认"))
                    continue
                if owner != host:
                    skipped.append((path, name, owner))
                    continue
                if agent.client.id == "codex":
                    updated = _remove_toml_section(current, name)
                    if updated is None:
                        manual.append((path, name, "TOML 不是独立表，需手动移除"))
                        continue
                else:
                    updated = _edit_json(current, (*root, name), entry, remove=True)
                expected = _expected_without(current_document, root, name)
                if agent.client.id == "codex" and not expected.get("mcp_servers"):
                    expected.pop("mcp_servers", None)
                if agent.client.id == "codex":
                    if tomllib.loads(updated.decode("utf-8")) != expected:
                        manual.append((path, name, "TOML 结构不兼容，需手动移除"))
                        continue
                elif json.loads(updated.decode("utf-8-sig")) != expected:
                    manual.append((path, name, "JSON 结构不兼容，需手动移除"))
                    continue
                mode = stat.S_IMODE(path.stat().st_mode) & 0o777
                if _read(path) != current:
                    manual.append((path, name, "配置刚刚被修改"))
                    continue
                _replace(path, updated, mode=mode)
                removed.append((path, name))
        except (OSError, ValueError, RecursionError, KeyError):
            if parsed:
                for name in names:
                    manual.append((path, name, "配置格式无法安全识别，需手动移除"))
            else:
                manual.append((path, "", "配置格式无法安全识别，需手动移除"))
    return removed, manual, skipped








