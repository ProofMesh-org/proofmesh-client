"""PMEV grayscale channel packing, Lean 4 module inspection, and preflight size guardrails."""

import os
import re
import stat
from pathlib import Path

VERIFIER_CHANNELS = ("default", "pmev")

DEFAULT_SINGLE_FILE_MAX_BYTES = 2 * 1024 * 1024      # 2 MiB (2,097,152 B)
PMEV_SINGLE_FILE_MAX_BYTES = 8 * 1024 * 1024         # 8 MiB (8,388,608 B)
PMEV_MAX_MODULES = 64                                # 1..=64 modules
PMEV_SINGLE_MODULE_MAX_BYTES = 4 * 1024 * 1024       # 4 MiB (4,194,304 B)
PMEV_MODULE_SOFT_WARN_BYTES = 512 * 1024             # 512 KiB (524,288 B)
PMEV_TOTAL_MODULES_MAX_BYTES = 16 * 1024 * 1024      # 16 MiB (16,777,216 B)
PMEV_DEFINITIONS_BUDGET_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB (2,097,152 B)

# Keep in exact sync with pm-host `pmev_dag.rs::RESERVED_ROOTS` and `pmev-scheduler`.
RESERVED_ROOTS = frozenset({
    "aesop",
    "all",
    "batteries",
    "cli",
    "conjectures",
    "importgraph",
    "init",
    "lake",
    "lean",
    "leansearchclient",
    "lib",
    "main",
    "mathlib",
    "new",
    "pmanchor",
    "pmseal",
    "plausible",
    "proofmesh",
    "proofwidgets",
    "qq",
    "researchsupport",
    "statements",
    "std",
})
WINDOWS_DEVICE_SEGMENTS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{d}" for d in range(10)}
    | {f"lpt{d}" for d in range(10)}
)
_KERNEL_AXIOMS = frozenset({"Classical.choice", "Quot.sound", "propext"})

_SKIP_DIRS = frozenset({".git", ".lake", ".github", "__pycache__", "build"})
_MODULE_SEGMENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_CONST_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']*$")
_OUTER_TOKEN_RE = re.compile(r'--[^\n]*|/-|"(?:\\.|[^"\\])*"')
_BLOCK_COMMENT_RE = re.compile(r"/-|-/")
_HEADER_PRELUDE_RE = re.compile(r"\s*prelude\b")
_FORBIDDEN_IMPORT_MOD_RE = re.compile(r"^[ \t]*(?:public|meta)\s+import\b")
_MIDFILE_IMPORT_RE = re.compile(r"(?m)^[ \t]*(?:(?:public|meta)\s+)*import\b")
_DECL_TOKEN_RE = re.compile(
    r"\n|@\[|[()\[\]{}⦃⦄]|:=|[A-Za-z_][A-Za-z0-9_'!?.]*|[^\s()\[\]{}⦃⦄:@A-Za-z_]+|[@:]"
)
_DECL_MODIFIERS = frozenset({
    "noncomputable",
    "private",
    "protected",
    "scoped",
    "local",
    "partial",
    "unsafe",
})
_DEF_KEYWORDS = frozenset({
    "def",
    "abbrev",
    "structure",
    "inductive",
    "class",
    "instance",
})
_OPEN_BRACKETS = frozenset("([{⦃")
_CLOSE_BRACKETS = frozenset(")]}⦄")


class SubmissionValidationError(ValueError):
    """Structured client-side preflight error raised before uploading oversized or invalid payloads."""

    def __init__(self, message, *, error_code="invalid_submission", **details):
        super().__init__(message)
        self.error_code = error_code
        self.details = details


def is_windows_device_segment(segment):
    return isinstance(segment, str) and segment.lower() in WINDOWS_DEVICE_SEGMENTS


def is_valid_module_identifier(name):
    """Match pm-host `pmev_dag.rs::is_valid_module_identifier` strictly."""
    if not isinstance(name, str) or not name or len(name) > 256 or not name.isascii():
        return False
    parts = name.split(".")
    return all(
        bool(_MODULE_SEGMENT_RE.fullmatch(part)) and not is_windows_device_segment(part)
        for part in parts
    )


def _validate_user_module_name(name, *, index=None):
    extra = {"index": index} if index is not None else {}
    if not isinstance(name, str) or not name:
        raise SubmissionValidationError(
            f"缺少合法的 module_name：{name!r}",
            error_code="invalid_module_name",
            **extra,
        )
    parts = name.split(".")
    for part in parts:
        if is_windows_device_segment(part):
            raise SubmissionValidationError(
                f"模块名 {name!r} 包含 Windows 保留设备名分段 {part!r}",
                error_code="windows_reserved_module_name",
                module_name=name,
                segment=part,
                **extra,
            )
    if not is_valid_module_identifier(name):
        raise SubmissionValidationError(
            f"模块名 {name!r} 非法（每段须为 ASCII 标识符 ^[A-Za-z][A-Za-z0-9_]*$ 且总长 <= 256）",
            error_code="invalid_module_name",
            module_name=name,
            **extra,
        )
    first_root = parts[0].lower()
    if first_root in RESERVED_ROOTS:
        raise SubmissionValidationError(
            f"模块名 {name!r} 使用了系统保留根命名空间 {first_root!r}",
            error_code="reserved_module_root",
            module_name=name,
            reserved_root=first_root,
            **extra,
        )


def _validate_import_module_name(target, *, module_name=None):
    ctx = f"模块 {module_name} 的 " if module_name else ""
    if not is_valid_module_identifier(target):
        raise SubmissionValidationError(
            f"{ctx}import 模块名非法：{target!r}",
            error_code="invalid_import",
            imported_module=target,
            **({"module_name": module_name} if module_name else {}),
        )
    first_root = target.split(".", 1)[0].lower()
    if first_root in ("lake", "all"):
        raise SubmissionValidationError(
            f"{ctx}Mode-M 禁止导入保留模块 {target!r}",
            error_code="invalid_import",
            imported_module=target,
            **({"module_name": module_name} if module_name else {}),
        )


def derive_module_name(rel_path):
    """Derive a dotted Lean module_name from a relative .lean path (e.g. GrayWork/LemmaA.lean -> GrayWork.LemmaA)."""
    if not isinstance(rel_path, (str, Path)):
        raise SubmissionValidationError("模块路径必须为字符串或路径对象", error_code="invalid_module_path")
    normalized = str(rel_path).replace("\\", "/").strip()
    normalized = normalized.removeprefix("./")
    if not normalized.endswith(".lean"):
        raise SubmissionValidationError(
            f"模块文件必须以 .lean 结尾：{rel_path}",
            error_code="invalid_module_path",
            path=str(rel_path),
        )
    stem_path = normalized[:-5]
    parts = stem_path.replace("/", ".").split(".")
    if not stem_path or any(not p or p in (".", "..") for p in parts):
        raise SubmissionValidationError(
            f"模块相对路径包含非法分段：{rel_path}",
            error_code="invalid_module_path",
            path=str(rel_path),
        )
    for part in parts:
        if is_windows_device_segment(part):
            raise SubmissionValidationError(
                f"路径分段 {part!r} 为 Windows 保留设备名（来自 {rel_path}）",
                error_code="windows_reserved_module_name",
                path=str(rel_path),
                segment=part,
            )
        if not part.isascii() or not _MODULE_SEGMENT_RE.fullmatch(part):
            raise SubmissionValidationError(
                f"路径分段 {part!r} 不是合法的 ASCII Lean 模块标识符（来自 {rel_path}）",
                error_code="invalid_module_name",
                path=str(rel_path),
            )
    candidate = ".".join(parts)
    if len(candidate) > 256:
        raise SubmissionValidationError(
            f"模块名长度超过 256 字符上限：{candidate!r}",
            error_code="invalid_module_name",
            path=str(rel_path),
        )
    return candidate


def _blank_preserving_newlines(segment):
    if "\n" not in segment:
        return " " * len(segment)
    return "\n".join(" " * len(line) for line in segment.split("\n"))


def _mask_comments_and_strings(code, *, strip_strings=True):
    """Return an equal-length string with Lean comments (and optionally string interiors) replaced by spaces."""
    n = len(code)
    pos = 0
    chunks = []
    while pos < n:
        match = _OUTER_TOKEN_RE.search(code, pos)
        if match is None:
            chunks.append(code[pos:])
            break
        start, end = match.start(), match.end()
        if start > pos:
            chunks.append(code[pos:start])
        token = match.group(0)
        if token.startswith("--"):
            chunks.append(" " * (end - start))
            pos = end
        elif token.startswith('"'):
            if strip_strings and end - start >= 2:
                chunks.append('"' + _blank_preserving_newlines(code[start + 1 : end - 1]) + '"')
            else:
                chunks.append(token)
            pos = end
        else:  # "/-" nested block comment
            depth = 1
            cursor = end
            while depth > 0:
                inner = _BLOCK_COMMENT_RE.search(code, cursor)
                if inner is None:
                    raise SubmissionValidationError(
                        "Lean 源码包含未闭合的块注释 '/-'",
                        error_code="unclosed_block_comment",
                    )
                if inner.group(0) == "/-":
                    depth += 1
                else:
                    depth -= 1
                cursor = inner.end()
            chunks.append(_blank_preserving_newlines(code[start:cursor]))
            pos = cursor
    return "".join(chunks)


def _pop_matching_end(scopes, target):
    if not scopes:
        return
    if not target:
        scopes.pop()
        return
    kind, val = scopes[-1]
    if kind == "section":
        if val == target:
            scopes.pop()
        return
    # kind == "namespace", val is list[str]
    joined = ".".join(val)
    if joined == target:
        scopes.pop()
        return
    if val[-1] == target:
        if len(val) == 1:
            scopes.pop()
        else:
            scopes[-1] = ("namespace", val[:-1])
        return
    target_segs = target.split(".")
    collected = []
    idx = len(scopes) - 1
    while idx >= 0 and scopes[idx][0] == "namespace" and len(collected) < len(target_segs):
        segs = scopes[idx][1]
        collected = segs + collected
        if collected == target_segs:
            del scopes[idx:]
            return
        if len(collected) > len(target_segs) and collected[-len(target_segs):] == target_segs:
            keep = len(collected) - len(target_segs)
            scopes[idx] = ("namespace", segs[:keep])
            del scopes[idx + 1 :]
            return
        idx -= 1


def _analyze_declarations(code, masked_body, body_offset):
    """Scan comment-masked Lean source tracking `namespace`/`section`/`end`, skipping `private theorem`."""
    has_definitions = False
    signatures = []
    scopes = []  # [("namespace", ["Foo", "Bar"]) | ("section", "Sec" | None)]
    depth = 0
    line_start = True
    pending_modifiers = False
    seen_private = False

    it = _DECL_TOKEN_RE.finditer(masked_body)
    for match in it:
        tok = match.group(0)
        if tok == "\n":
            line_start = True
            if depth == 0 and not pending_modifiers:
                seen_private = False
            continue
        if tok == "@[":
            if depth == 0 and (line_start or pending_modifiers):
                pending_modifiers = True
            depth += 1
            line_start = False
            continue
        if tok in _OPEN_BRACKETS:
            depth += 1
            line_start = False
            continue
        if tok in _CLOSE_BRACKETS:
            depth = max(0, depth - 1)
            line_start = False
            continue
        if depth > 0:
            continue

        first_ch = tok[0]
        if first_ch.isalpha() or first_ch == "_":
            at_cmd_head = line_start or pending_modifiers
            line_start = False
            if not at_cmd_head:
                continue
            if tok in _DECL_MODIFIERS:
                pending_modifiers = True
                if tok == "private":
                    seen_private = True
                continue
            is_private = seen_private
            pending_modifiers = False
            seen_private = False

            if tok in _DEF_KEYWORDS:
                has_definitions = True
                continue
            if tok in ("namespace", "section", "end"):
                line_end = masked_body.find("\n", match.end())
                rest = masked_body[match.end() : line_end if line_end != -1 else len(masked_body)].strip()
                first_arg = rest.split(None, 1)[0] if rest else None
                if tok == "namespace":
                    if first_arg and is_valid_module_identifier(first_arg):
                        scopes.append(("namespace", first_arg.split(".")))
                elif tok == "section":
                    sec = first_arg if (first_arg and is_valid_module_identifier(first_arg)) else None
                    scopes.append(("section", sec))
                else:
                    _pop_matching_end(scopes, first_arg)
                continue
            if tok == "theorem":
                thm_after = match.end()
                inner_depth = 0
                assign_pos = None
                for sub in it:
                    stok = sub.group(0)
                    if stok == "@[" or stok in _OPEN_BRACKETS:
                        inner_depth += 1
                    elif stok in _CLOSE_BRACKETS:
                        inner_depth = max(0, inner_depth - 1)
                    elif inner_depth == 0 and stok == ":=":
                        assign_pos = sub.start()
                        break
                if assign_pos is not None and not is_private:
                    raw_after = code[body_offset + thm_after : body_offset + assign_pos]
                    comment_free = _mask_comments_and_strings(raw_after, strip_strings=False).strip()
                    if comment_free:
                        name_end = len(comment_free)
                        for idx, ch in enumerate(comment_free):
                            if ch.isspace() or ch in "({[⦃:":
                                name_end = idx
                                break
                        decl_name = comment_free[:name_end]
                        tail = comment_free[name_end:]
                        ns_segments = [seg for kind, val in scopes if kind == "namespace" for seg in val]
                        if not ns_segments:
                            full_name = decl_name
                        else:
                            prefix_joined = ".".join(ns_segments)
                            if decl_name.startswith(prefix_joined + "."):
                                full_name = decl_name
                            else:
                                full_name = f"{prefix_joined}.{decl_name}"
                        signatures.append(" ".join(f"theorem {full_name}{tail}".split()))
                continue

        line_start = False
        pending_modifiers = False
        seen_private = False

    return has_definitions, signatures


def _parse_header_imports(masked):
    """Parse top-of-file Lean `import` lines (matching Mode-M rules) and return `(imports, body_offset)`."""
    n = len(masked)
    pos = 0
    prelude = _HEADER_PRELUDE_RE.match(masked, pos)
    if prelude:
        pos = prelude.end()
    header_imports = []
    seen_imports = set()
    while pos < n:
        line_end = masked.find("\n", pos)
        next_pos = n if line_end == -1 else line_end + 1
        line = masked[pos:next_pos]
        trimmed = line.strip()
        if not trimmed:
            pos = next_pos
            continue
        if _FORBIDDEN_IMPORT_MOD_RE.match(line):
            raise SubmissionValidationError(
                "Mode-M 多文件模式不支持 `public import` 或 `meta import`",
                error_code="invalid_import",
            )
        if trimmed == "import" or (trimmed.startswith("import") and trimmed[6:7].isspace()):
            rest = trimmed[6:].strip()
            if not rest:
                raise SubmissionValidationError("空的 `import` 语句", error_code="invalid_import")
            tokens = rest.split()
            if tokens[0] == "all":
                raise SubmissionValidationError(
                    "Mode-M 多文件模式禁止 `import all`",
                    error_code="invalid_import",
                )
            for target in tokens:
                _validate_import_module_name(target)
                if target not in seen_imports:
                    seen_imports.add(target)
                    header_imports.append(target)
            pos = next_pos
            continue
        break
    return header_imports, pos


def _validate_explicit_signature(raw_sig, module_name):
    if not isinstance(raw_sig, str):
        raise SubmissionValidationError(
            f"模块 {module_name} 的 signatures 项必须为字符串",
            error_code="invalid_module_signatures",
            module_name=module_name,
        )
    visible = _mask_comments_and_strings(raw_sig, strip_strings=False)
    single = " ".join(visible.split())
    if (
        ":=" in single
        or "--" in single
        or "/-" in single
        or any(ord(c) < 32 or c in ("\x7f", "\u2028", "\u2029") for c in single)
    ):
        raise SubmissionValidationError(
            f"模块 {module_name} 的 theorem signature 不得包含 ':='、注释或控制字符",
            error_code="invalid_module_signatures",
            module_name=module_name,
        )
    if not single.startswith("theorem "):
        raise SubmissionValidationError(
            f"模块 {module_name} 的 signature 必须以 'theorem <FullAsciiName>' 开头：{single!r}",
            error_code="invalid_module_signatures",
            module_name=module_name,
        )
    rest = single[len("theorem ") :].lstrip()
    end = len(rest)
    for idx, ch in enumerate(rest):
        if ch.isspace() or ch in "({[⦃:":
            end = idx
            break
    const_name = rest[:end]
    if (
        not const_name
        or len(const_name) > 256
        or not const_name.isascii()
        or ":" not in rest[end:]
        or not all(_CONST_SEGMENT_RE.fullmatch(p) for p in const_name.split("."))
    ):
        raise SubmissionValidationError(
            f"模块 {module_name} 的 theorem signature 语法非法：{single!r}",
            error_code="invalid_module_signatures",
            module_name=module_name,
        )
    if const_name in _KERNEL_AXIOMS:
        raise SubmissionValidationError(
            f"模块 {module_name} 的定理名 {const_name!r} 与内核公理冲突",
            error_code="invalid_module_signatures",
            module_name=module_name,
        )
    # Only validate the folded copy. Whitespace inside Lean literals is significant.
    return raw_sig


def inspect_lean_source(code):
    """Inspect Lean 4 source for top-level imports, definition declarations, and namespace-qualified theorem signatures."""
    if not isinstance(code, str):
        raise SubmissionValidationError("模块 code 字段必须为 UTF-8 字符串", error_code="invalid_module_code")
    masked = _mask_comments_and_strings(code, strip_strings=True)
    header_imports, pos = _parse_header_imports(masked)

    masked_body = masked[pos:]
    if _MIDFILE_IMPORT_RE.search(masked_body):
        raise SubmissionValidationError(
            "Lean 模块正文中间不允许出现 import 语句，所有 import 必须位于文件顶部",
            error_code="invalid_import",
        )

    has_definitions, signatures = _analyze_declarations(code, masked_body, pos)
    return {
        "imports": header_imports,
        "has_definitions": has_definitions,
        "signatures": signatures,
    }


def infer_module_role(code, *, signatures=None, inspected=None):
    """Infer module role ('definitions' vs 'proof') per GRAYSCALE_CONTRACT Section 2.1."""
    info = inspected if inspected is not None else inspect_lean_source(code)
    has_explicit_sigs = isinstance(signatures, list) and len(signatures) > 0
    if info["has_definitions"] and not has_explicit_sigs:
        return "definitions"
    return "proof"


def _parse_module_spec(spec):
    """Parse an explicit --module entry ('path/to/File.lean' or 'Explicit.Mod=path/to/File.lean')."""
    text = str(spec)
    if "=" in text:
        left, right = text.split("=", 1)
        candidate = left.strip()
        if candidate and right.strip() and "=" not in candidate and "/" not in candidate and "\\" not in candidate:
            _validate_user_module_name(candidate)
            return candidate, _module_path(right.strip())
    return None, _module_path(text)


def _module_path(text):
    path = Path(text)
    if ".." in path.parts or "//" in text.replace("\\", "/") or not text.endswith(".lean"):
        raise SubmissionValidationError(f"非法模块路径：{text}", error_code="invalid_module_path")
    return path.absolute()


def _check_links(path):
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or (os.name == "nt" and part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise SubmissionValidationError(f"不允许链接：{part}", error_code="invalid_module_path")


def _open_input(path):
    if os.name == "nt":
        _check_links(path)
        before = path.stat()
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        if not os.path.samestat(before, os.fstat(fd)):
            os.close(fd)
            raise SubmissionValidationError("读取前文件已更换", error_code="invalid_module_path")
        return fd
    # Pin each parent directory so a rename cannot redirect a later open.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags, dir_fd=parent)
    finally:
        os.close(parent)


def read_utf8_file(path, limit, error_code):
    path = Path(path).absolute()
    try:
        with os.fdopen(_open_input(path), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise SubmissionValidationError(f"只接受普通文件：{path}", error_code="invalid_file_type")
            if info.st_size > limit or len(raw := stream.read(limit + 1)) > limit:
                raise SubmissionValidationError(f"文件超过 {limit} B 读取上限：{path}",
                                                error_code=error_code, limit_bytes=limit)
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SubmissionValidationError(f"文件不是合法 UTF-8：{path}", error_code="invalid_utf8") from exc
    except OSError as exc:
        raise SubmissionValidationError(f"无法读取文件 {path}: {exc}", error_code="module_read_error") from exc


def _matches_root_selector(selector, module_name, rel_path, resolved_path=None):
    target = str(selector).strip()
    if not target:
        return False
    if not module_name and rel_path:
        module_name = derive_module_name(rel_path)
    if target == module_name:
        return True
    norm_target = target.replace("\\", "/")
    while norm_target.startswith("./"):
        norm_target = norm_target[2:]
    if rel_path and norm_target == rel_path:
        return True
    if norm_target.endswith(".lean"):
        try:
            if derive_module_name(norm_target) == module_name:
                return True
        except SubmissionValidationError:
            pass
    return resolved_path is not None and Path(target).absolute() == resolved_path


def apply_root_module(modules, root_module):
    """Mark exactly one module in modules as is_root=True matching root_module name or path."""
    if root_module is None:
        return modules
    matched = []
    for mod in modules:
        if not isinstance(mod, dict):
            raise SubmissionValidationError("模块必须为 JSON 对象", error_code="invalid_module")
        if _matches_root_selector(root_module, mod.get("module_name"), mod.get("path")):
            matched.append(mod)
    if not matched:
        available = ", ".join(str(m.get("module_name") or m.get("path")) for m in modules)
        raise SubmissionValidationError(
            f"未找到匹配的根模块 {root_module!r}（当前可用模块：{available}）",
            error_code="root_module_not_found",
            root_module=str(root_module),
        )
    if len(matched) > 1:
        raise SubmissionValidationError(
            f"根模块选择器 {root_module!r} 匹配了多个模块",
            error_code="ambiguous_root_module",
            root_module=str(root_module),
        )
    for mod in modules:
        mod.pop("is_root", None)
    matched[0]["is_root"] = True
    return modules


def pack_modules(*, module_dir=None, module_files=None, root_module=None, base_dir=None, extra_source_bytes=0):
    """Scan a directory and/or explicit .lean file paths into deterministically sorted contract modules."""
    if module_dir is None and not module_files:
        raise SubmissionValidationError(
            "未指定任何 Lean 模块目录（--module-dir）或文件（--module）",
            error_code="empty_modules",
        )

    directory = Path(module_dir).absolute() if module_dir is not None else None
    anchor = Path(base_dir).absolute() if base_dir is not None else directory
    entries = {}

    def add(path, name=None):
        if any(root and not path.is_relative_to(root) for root in (directory, anchor)):
            raise SubmissionValidationError(f"模块超出指定目录：{path}", error_code="invalid_module_path")
        if path not in entries or name is not None:
            entries[path] = name
        if len(entries) > PMEV_MAX_MODULES:
            raise SubmissionValidationError("多文件提交最多 64 个模块", error_code="module_count_exceeded",
                                            module_count=len(entries), max_modules=PMEV_MAX_MODULES)

    if extra_source_bytes > PMEV_SINGLE_MODULE_MAX_BYTES:
        raise SubmissionValidationError("附加 proof_body 超过 4 MiB", error_code="module_size_exceeded")
    if directory is not None:
        try:
            _check_links(directory)
            pending = [directory]
            while pending:
                with os.scandir(pending.pop()) as scan:
                    for entry in scan:
                        if entry.is_dir():
                            if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                                continue
                            _check_links(Path(entry.path))
                            pending.append(Path(entry.path))
                        elif entry.name.endswith(".lean"):
                            add(Path(entry.path))
        except OSError as exc:
            raise SubmissionValidationError(f"无法遍历模块目录：{exc}", error_code="invalid_module_dir") from exc

    for spec in module_files or ():
        name, path = _parse_module_spec(spec)
        add(path, name)
    if not entries:
        raise SubmissionValidationError("未找到任何 .lean 模块文件", error_code="empty_modules")
    if anchor is None:
        cwd = Path.cwd()
        anchor = (cwd if all(path.is_relative_to(cwd) for path in entries)
                  else Path(os.path.commonpath([path.parent for path in entries])))

    remaining = PMEV_TOTAL_MODULES_MAX_BYTES - extra_source_bytes
    packed = []
    for path, name in entries.items():
        rel = name.replace(".", "/") + ".lean" if name else path.relative_to(anchor).as_posix()
        name = name or derive_module_name(rel)
        _validate_user_module_name(name)
        limit = min(PMEV_SINGLE_MODULE_MAX_BYTES, remaining)
        error = "module_size_exceeded" if limit == PMEV_SINGLE_MODULE_MAX_BYTES else "total_source_size_exceeded"
        code = read_utf8_file(path, limit, error).replace("\r\n", "\n")
        remaining -= len(code.encode("utf-8"))
        mod = dict(module_name=name, path=rel, code=code, deps=[], imports=[])
        if root_module is not None and _matches_root_selector(root_module, name, rel, path):
            mod["is_root"] = True
        packed.append(mod)
    if root_module is not None and not any(m.get("is_root") for m in packed):
        raise SubmissionValidationError(f"未找到根模块 {root_module!r}", error_code="root_module_not_found")
    packed.sort(key=lambda m: m["path"])
    return validate_modules_list(packed, extra_source_bytes=extra_source_bytes)[0]


def _check_dag_acyclic(dep_graph):
    """Raise SubmissionValidationError if dep_graph ({module: [dep, ...]}) contains any cycle."""
    state = {}  # 0 = visiting, 1 = visited
    stack = []

    def visit(node):
        state[node] = 0
        stack.append(node)
        for dep in dep_graph.get(node, ()):
            dep_state = state.get(dep)
            if dep_state == 0:
                cycle_start = stack.index(dep)
                cycle = " -> ".join([*stack[cycle_start:], dep])
                raise SubmissionValidationError(
                    f"检测到多文件模块循环依赖：{cycle}",
                    error_code="cyclic_module_dependency",
                    cycle=[*stack[cycle_start:], dep],
                )
            if dep_state is None:
                visit(dep)
        stack.pop()
        state[node] = 1

    for mod in dep_graph:
        if state.get(mod) is None:
            visit(mod)


def validate_modules_list(modules, *, extra_source_bytes=0):
    """Normalize and validate a contract `modules` array, returning (normalized_modules, warnings)."""
    if not isinstance(modules, list) or not modules:
        raise SubmissionValidationError(
            "modules 必须为非空数组（1..=64 个模块）",
            error_code="invalid_modules",
        )
    if len(modules) > PMEV_MAX_MODULES:
        raise SubmissionValidationError(
            f"多文件提交模块数量 ({len(modules)}) 超过上限 {PMEV_MAX_MODULES} 个模块",
            error_code="module_count_exceeded",
            module_count=len(modules),
            max_modules=PMEV_MAX_MODULES,
        )

    normalized = []
    module_names = set()
    folded_names = set()
    for index, item in enumerate(modules):
        if not isinstance(item, dict):
            raise SubmissionValidationError(
                f"modules[{index}] 必须为 JSON 对象",
                error_code="invalid_module",
                index=index,
            )
        mod = dict(item)
        raw_name = mod.get("module_name")
        mod_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        raw_path = mod.get("path")
        if raw_path is not None and (not isinstance(raw_path, str) or not raw_path.strip()):
            raise SubmissionValidationError("模块路径不能为空", error_code="invalid_module_path")
        rel_path = raw_path.strip() if raw_path is not None else None
        derived_name = derive_module_name(rel_path) if rel_path is not None else None
        if mod_name is not None and derived_name is not None and mod_name != derived_name:
            raise SubmissionValidationError(
                f"modules[{index}] 的 module_name {mod_name!r} 与 path {rel_path!r} 推导模块名 {derived_name!r} 不一致",
                error_code="module_path_mismatch",
                index=index,
                module_name=mod_name,
                path=rel_path,
            )
        if mod_name is None:
            mod_name = derived_name
        _validate_user_module_name(mod_name, index=index)
        mod["module_name"] = mod_name
        folded = mod_name.lower()
        if folded in folded_names:
            raise SubmissionValidationError(
                f"modules 中存在重复模块名（大小写不敏感）：{mod_name}",
                error_code="duplicate_module_name",
                module_name=mod_name,
            )
        folded_names.add(folded)
        module_names.add(mod_name)
        normalized.append(mod)

    total_bytes = extra_source_bytes
    definitions_bytes = 0
    warnings = []
    dep_graph = {}
    external_import_roots = set()
    root_count = 0

    for mod in normalized:
        mod_name = mod["module_name"]
        code = mod.get("code")
        if not isinstance(code, str) or not code.strip():
            raise SubmissionValidationError(
                f"模块 {mod_name} 的 code 字段必须为非空字符串",
                error_code="invalid_module_code",
                module_name=mod_name,
            )
        mod_bytes = len(code.encode("utf-8"))
        if mod_bytes > PMEV_SINGLE_MODULE_MAX_BYTES:
            raise SubmissionValidationError(
                f"模块 {mod_name} 源码体积 ({mod_bytes} B) 超过单模块 4 MiB ({PMEV_SINGLE_MODULE_MAX_BYTES} B) 上限",
                error_code="module_size_exceeded",
                module_name=mod_name,
                actual_bytes=mod_bytes,
                limit_bytes=PMEV_SINGLE_MODULE_MAX_BYTES,
            )
        total_bytes += mod_bytes
        if total_bytes > PMEV_TOTAL_MODULES_MAX_BYTES:
            raise SubmissionValidationError(
                f"多文件去重前总源码体积 ({total_bytes} B) 超过 16 MiB ({PMEV_TOTAL_MODULES_MAX_BYTES} B) 上限",
                error_code="total_source_size_exceeded",
                actual_bytes=total_bytes,
                limit_bytes=PMEV_TOTAL_MODULES_MAX_BYTES,
            )

        if mod_bytes > PMEV_MODULE_SOFT_WARN_BYTES:
            warnings.append(
                f"提示：模块 {mod_name} 源码体积为 {mod_bytes} B (> 512 KiB)，"
                "建议拆分为更小粒度的引理模块以提升 PMEV 并行编译效率"
            )

        info = inspect_lean_source(code)
        explicit_sigs = mod.get("signatures")
        role = mod.get("role")
        if isinstance(role, str):
            role = mod["role"] = role.strip() or None
        if role is None:
            role = infer_module_role(code, signatures=explicit_sigs, inspected=info)
            mod["role"] = role
        elif role not in ("definitions", "proof"):
            raise SubmissionValidationError(
                f"模块 {mod_name} 的 role 非法：{role!r}（仅支持 'definitions' 或 'proof'）",
                error_code="invalid_module_role",
                module_name=mod_name,
                role=role,
            )

        # Respect explicit `signatures` when provided; NEVER force-inject auto-derived `signatures` ([F-05]).
        if explicit_sigs is not None:
            if not isinstance(explicit_sigs, list):
                raise SubmissionValidationError(
                    f"模块 {mod_name} 的 signatures 必须为字符串数组",
                    error_code="invalid_module_signatures",
                    module_name=mod_name,
                )
            if role == "definitions" and explicit_sigs:
                raise SubmissionValidationError(
                    f"模块 {mod_name} 为 role='definitions'，不得声明 signatures",
                    error_code="invalid_module_signatures",
                    module_name=mod_name,
                )
            if role == "proof" and explicit_sigs:
                mod["signatures"] = [_validate_explicit_signature(s, mod_name) for s in explicit_sigs]

        inferred_deps = [imp for imp in info["imports"] if imp in module_names]
        inferred_imports = [imp for imp in info["imports"] if imp not in module_names]

        explicit_deps = mod.get("deps")
        if explicit_deps is not None:
            if not isinstance(explicit_deps, list) or not all(isinstance(d, str) for d in explicit_deps):
                raise SubmissionValidationError(
                    f"模块 {mod_name} 的 deps 必须为字符串数组",
                    error_code="invalid_module_deps",
                    module_name=mod_name,
                )
            explicit_deps = [d.strip() for d in explicit_deps]
            unknown = [d for d in explicit_deps if d not in module_names]
            if unknown:
                raise SubmissionValidationError(
                    f"模块 {mod_name} 的 deps 引用了未在 modules 清单中声明的模块：{', '.join(unknown)}",
                    error_code="unknown_module_dependency",
                    module_name=mod_name,
                    unknown_deps=unknown,
                )
            merged_deps = list(dict.fromkeys([*explicit_deps, *inferred_deps]))
            mod["deps"] = merged_deps
        elif inferred_deps:
            merged_deps = inferred_deps
            mod["deps"] = merged_deps
        else:
            merged_deps = []

        explicit_imports = mod.get("imports")
        if explicit_imports is not None:
            if not isinstance(explicit_imports, list) or not all(isinstance(i, str) for i in explicit_imports):
                raise SubmissionValidationError(
                    f"模块 {mod_name} 的 imports 必须为字符串数组",
                    error_code="invalid_import",
                    module_name=mod_name,
                )
            routed_from_explicit = []
            cleaned_ext_imports = []
            for imp in explicit_imports:
                trimmed_imp = imp.strip()
                if trimmed_imp in module_names:
                    routed_from_explicit.append(trimmed_imp)
                else:
                    _validate_import_module_name(trimmed_imp, module_name=mod_name)
                    cleaned_ext_imports.append(trimmed_imp)
            if routed_from_explicit:
                merged_deps = list(dict.fromkeys([*merged_deps, *routed_from_explicit]))
                mod["deps"] = merged_deps
            final_ext_imports = list(dict.fromkeys([*cleaned_ext_imports, *inferred_imports]))
            mod["imports"] = final_ext_imports
        elif inferred_imports:
            final_ext_imports = inferred_imports
            mod["imports"] = final_ext_imports
        else:
            final_ext_imports = []

        for ext_imp in final_ext_imports:
            external_import_roots.add(ext_imp.split(".", 1)[0].lower())

        if mod_name in merged_deps:
            raise SubmissionValidationError(
                f"模块 {mod_name} 不能依赖自身",
                error_code="cyclic_module_dependency",
                cycle=[mod_name, mod_name],
            )
        dep_graph[mod_name] = merged_deps

        if mod.get("is_root") is not None and not isinstance(mod["is_root"], bool):
            raise SubmissionValidationError("is_root 必须为布尔值", error_code="invalid_root_module")
        if mod.get("is_root") is True:
            root_count += 1

        if role == "definitions":
            definitions_bytes += mod_bytes

    if root_count > 1:
        raise SubmissionValidationError(
            "modules 中最多只能标记一个根模块（is_root=true）",
            error_code="multiple_root_modules",
        )

    if definitions_bytes > PMEV_DEFINITIONS_BUDGET_MAX_BYTES:
        raise SubmissionValidationError(
            f"definitions_budget_exceeded: role='definitions' 定义模块源码总和 ({definitions_bytes} B) "
            f"超过 2 MiB ({PMEV_DEFINITIONS_BUDGET_MAX_BYTES} B) 预算上限",
            error_code="definitions_budget_exceeded",
            actual_bytes=definitions_bytes,
            limit_bytes=PMEV_DEFINITIONS_BUDGET_MAX_BYTES,
        )

    for mod in normalized:
        first_root = mod["module_name"].split(".", 1)[0].lower()
        if first_root in external_import_roots:
            raise SubmissionValidationError(
                f"模块 {mod['module_name']!r} 的顶层命名空间 {first_root!r} 与外部 import 库冲突",
                error_code="import_root_collision",
                module_name=mod["module_name"],
                root=first_root,
            )

    _check_dag_acyclic(dep_graph)
    # In a DAG every module is reachable from some sink via its dependencies.
    sinks = module_names.difference(*dep_graph.values())
    root = next((m for m in normalized if m.get("is_root")), None)
    if root is None:
        if len(sinks) != 1:
            raise SubmissionValidationError("多个末端模块，请指定根模块", error_code="ambiguous_root_module")
        root = next(m for m in normalized if m["module_name"] in sinks)
    if root["role"] != "proof":
        raise SubmissionValidationError("根模块必须为 proof", error_code="invalid_root_role")
    if not extra_source_bytes and sinks != {root["module_name"]}:
        raise SubmissionValidationError("存在根模块未引用的模块", error_code="unreachable_module")
    return normalized, warnings


def _single_file_source_bytes(payload):
    total = 0
    for field in ("proof_body", "helpers"):
        val = payload.get(field)
        if val is not None:
            if not isinstance(val, str):
                raise SubmissionValidationError(
                    f"{field} 必须为 UTF-8 字符串",
                    error_code="invalid_source_field",
                    field=field,
                )
            total += len(val.encode("utf-8"))
    if payload.get("proof_body") is None and isinstance(payload.get("code"), str):
        total += len(payload["code"].encode("utf-8"))
    return total


def prepare_submission_payload(payload):
    """Validate and normalize a single-file or multi-file submission payload.

    Returns ``(normalized_payload, warnings)``. If ``payload`` has neither
    ``modules`` nor ``verifier_channel`` and passes the default 2 MiB guardrail,
    the original ``payload`` dict is returned without injecting extra keys so
    existing single-file MCP and CLI calls remain 100% unchanged.
    """
    if not isinstance(payload, dict):
        raise SubmissionValidationError("提交载荷必须为 JSON 对象", error_code="invalid_payload")

    raw_channel = payload.get("verifier_channel")
    if raw_channel is not None and raw_channel not in VERIFIER_CHANNELS:
        raise SubmissionValidationError(
            f"不支持的 verifier_channel: {raw_channel!r}（仅允许 'default' 或 'pmev'）",
            error_code="invalid_verifier_channel",
            verifier_channel=raw_channel,
        )

    has_modules = "modules" in payload and payload.get("modules") is not None
    extra_bytes = _single_file_source_bytes(payload)

    if has_modules:
        if raw_channel == "default":
            raise SubmissionValidationError(
                "多文件 modules 提交不支持 verifier_channel='default'，多文件验证须走 'pmev' 灰测通道",
                error_code="pmev_channel_required",
                verifier_channel="default",
            )
        helpers = payload.get("helpers")
        if isinstance(helpers, str) and helpers.strip():
            raise SubmissionValidationError(
                "多文件 modules 模式不支持顶层 helpers 字段，请将辅助定义或引理放入独立模块",
                error_code="helpers_forbidden_with_modules",
            )
        body = payload.get("proof_body")
        extra_bytes = len(body.encode("utf-8")) if body and body.strip() else 0
        if extra_bytes > PMEV_SINGLE_MODULE_MAX_BYTES:
            raise SubmissionValidationError(
                f"附加根模块 proof_body 源码 ({extra_bytes} B) 超过单模块 4 MiB ({PMEV_SINGLE_MODULE_MAX_BYTES} B) 上限",
                error_code="module_size_exceeded",
                actual_bytes=extra_bytes,
                limit_bytes=PMEV_SINGLE_MODULE_MAX_BYTES,
            )
        normalized_modules, warnings = validate_modules_list(
            payload["modules"], extra_source_bytes=extra_bytes
        )
        updated = dict(payload)
        updated["verifier_channel"] = "pmev"
        updated["modules"] = normalized_modules
        return updated, warnings

    channel = raw_channel or "default"
    limit = PMEV_SINGLE_FILE_MAX_BYTES if channel == "pmev" else DEFAULT_SINGLE_FILE_MAX_BYTES
    if extra_bytes > limit:
        if channel == "default":
            hint = "可显式指定 --channel pmev / verifier_channel='pmev'（单文件上限 8 MiB）或拆分为多文件 modules"
            label = f"2 MiB ({DEFAULT_SINGLE_FILE_MAX_BYTES} B)"
        else:
            hint = "请将大证明拆分为多文件 modules 提交（最多 64 个模块，总源码上限 16 MiB）"
            label = f"8 MiB ({PMEV_SINGLE_FILE_MAX_BYTES} B)"
        raise SubmissionValidationError(
            f"单文件源码体积 ({extra_bytes} B) 超过 {channel!r} 通道上限 {label}；{hint}",
            error_code="single_file_size_exceeded",
            verifier_channel=channel,
            actual_bytes=extra_bytes,
            limit_bytes=limit,
        )
    return payload, []


def validate_submission_payload(payload):
    """Validate submission payload in preflight and return normalized payload."""
    normalized, _ = prepare_submission_payload(payload)
    return normalized
