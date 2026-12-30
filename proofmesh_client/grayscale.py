"""PMEV grayscale channel packing, Lean 4 module inspection, and preflight size guardrails."""

import os
import re
from pathlib import Path

VERIFIER_CHANNELS = ("default", "pmev")

DEFAULT_SINGLE_FILE_MAX_BYTES = 2 * 1024 * 1024      # 2 MiB (2,097,152 B)
PMEV_SINGLE_FILE_MAX_BYTES = 8 * 1024 * 1024         # 8 MiB (8,388,608 B)
PMEV_MAX_MODULES = 64                                # 1..=64 modules
PMEV_SINGLE_MODULE_MAX_BYTES = 4 * 1024 * 1024       # 4 MiB (4,194,304 B)
PMEV_MODULE_SOFT_WARN_BYTES = 512 * 1024             # 512 KiB (524,288 B)
PMEV_TOTAL_MODULES_MAX_BYTES = 16 * 1024 * 1024      # 16 MiB (16,777,216 B)
PMEV_DEFINITIONS_BUDGET_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB (2,097,152 B)

_SKIP_DIRS = frozenset({".git", ".lake", ".github", "__pycache__", "build"})
_MODULE_SEGMENT_RE = re.compile(r"^(?:[A-Za-z_\u0080-\uffff][A-Za-z0-9_'\u0080-\uffff]*|«[^»\r\n]+»)$")
_OUTER_TOKEN_RE = re.compile(r'--[^\n]*|/-|"(?:\\.|[^"\\])*"')
_BLOCK_COMMENT_RE = re.compile(r"/-|-/")
_HEADER_PRELUDE_RE = re.compile(r"\s*prelude\b")
_HEADER_IMPORT_RE = re.compile(r"\s*(?:(?:public|meta)\s+)*import\s+(?:all\s+)?([^\s;]+)")
_MIDFILE_IMPORT_RE = re.compile(r"(?m)^[ \t]*(?:(?:public|meta)\s+)*import\b")
_DEF_DECL_RE = re.compile(
    r"(?m)^[ \t]*(?:@\[[^\]\n]*\]\s*)*"
    r"(?:(?:private|protected|noncomputable|partial|unsafe|scoped|local)\s+)*"
    r"(?:def|abbrev|structure|inductive|class|instance)\b"
)
_THEOREM_DECL_RE = re.compile(
    r"(?m)^[ \t]*(?:@\[[^\]\n]*\]\s*)*"
    r"(?:(?:private|protected|noncomputable)\s+)*"
    r"(theorem)\s+\S+"
)
_TOP_DECL_BOUNDARY_RE = re.compile(
    r"(?m)^[ \t]*(?:@\[[^\]\n]*\]\s*)*"
    r"(?:(?:private|protected|noncomputable|partial|unsafe|scoped|local)\s+)*"
    r"(?:theorem|lemma|def|abbrev|structure|inductive|class|instance|axiom|opaque|example|namespace|section|end)\b"
)
_OPEN_BRACKETS = frozenset("([{⦃")
_CLOSE_BRACKETS = frozenset(")]}⦄")


class SubmissionValidationError(ValueError):
    """Structured client-side preflight error raised before uploading oversized or invalid payloads."""

    def __init__(self, message, *, error_code="invalid_submission", **details):
        super().__init__(message)
        self.error_code = error_code
        self.details = details


def _valid_module_name(name):
    if not isinstance(name, str) or not name or name.startswith(".") or name.endswith("."):
        return False
    return all(_MODULE_SEGMENT_RE.fullmatch(part) for part in name.split("."))


def derive_module_name(rel_path):
    """Derive a dotted Lean module_name from a relative .lean path (e.g. GrayWork/LemmaA.lean -> GrayWork.LemmaA)."""
    if not isinstance(rel_path, (str, Path)):
        raise SubmissionValidationError("模块路径必须为字符串或路径对象", error_code="invalid_module_path")
    normalized = str(rel_path).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized.endswith(".lean"):
        raise SubmissionValidationError(
            f"模块文件必须以 .lean 结尾：{rel_path}",
            error_code="invalid_module_path",
            path=str(rel_path),
        )
    stem_path = normalized[:-5]
    parts = stem_path.split("/")
    if not stem_path or any(not p or p in (".", "..") for p in parts):
        raise SubmissionValidationError(
            f"模块相对路径包含非法分段：{rel_path}",
            error_code="invalid_module_path",
            path=str(rel_path),
        )
    for part in parts:
        if not _MODULE_SEGMENT_RE.fullmatch(part):
            raise SubmissionValidationError(
                f"路径分段 {part!r} 不是合法的 Lean 模块标识符（来自 {rel_path}）",
                error_code="invalid_module_name",
                path=str(rel_path),
            )
    return ".".join(parts)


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


def _extract_theorem_signatures(code, masked_body, body_offset):
    """Extract 'theorem <Name> ...' declaration headers before depth-0 ':='."""
    signatures = []
    for match in _THEOREM_DECL_RE.finditer(masked_body):
        thm_rel = match.start(1)
        scan_end_match = _TOP_DECL_BOUNDARY_RE.search(masked_body, match.end())
        limit = scan_end_match.start() if scan_end_match else len(masked_body)
        depth = 0
        assign_pos = None
        idx = thm_rel
        while idx < limit:
            ch = masked_body[idx]
            if ch in _OPEN_BRACKETS:
                depth += 1
            elif ch in _CLOSE_BRACKETS:
                depth = max(0, depth - 1)
            elif depth == 0 and ch == ":" and idx + 1 < limit and masked_body[idx + 1] == "=":
                assign_pos = idx
                break
            idx += 1
        if assign_pos is not None:
            raw_header = code[body_offset + thm_rel : body_offset + assign_pos]
            comment_free = _mask_comments_and_strings(raw_header, strip_strings=False)
            cleaned = " ".join(comment_free.split())
            if cleaned:
                signatures.append(cleaned)
    return signatures


def inspect_lean_source(code):
    """Inspect Lean 4 source for top-level imports, definition declarations, and theorem signatures."""
    if not isinstance(code, str):
        raise SubmissionValidationError("模块 code 字段必须为 UTF-8 字符串", error_code="invalid_module_code")
    masked = _mask_comments_and_strings(code, strip_strings=True)
    pos = 0
    prelude = _HEADER_PRELUDE_RE.match(masked, pos)
    if prelude:
        pos = prelude.end()
    header_imports = []
    seen_imports = set()
    while True:
        imp = _HEADER_IMPORT_RE.match(masked, pos)
        if not imp:
            break
        target = imp.group(1)
        if not _valid_module_name(target):
            raise SubmissionValidationError(
                f"顶层 import 模块名非法：{target!r}",
                error_code="invalid_import",
                imported_module=target,
            )
        if target not in seen_imports:
            seen_imports.add(target)
            header_imports.append(target)
        pos = imp.end()

    masked_body = masked[pos:]
    if _MIDFILE_IMPORT_RE.search(masked_body):
        raise SubmissionValidationError(
            "Lean 模块正文中间不允许出现 import 语句，所有 import 必须位于文件顶部",
            error_code="invalid_import",
        )

    has_definitions = bool(_DEF_DECL_RE.search(masked_body))
    signatures = _extract_theorem_signatures(code, masked_body, pos)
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
    if "=" in text and not Path(text).exists():
        left, right = text.split("=", 1)
        if _valid_module_name(left.strip()) and right.strip():
            return left.strip(), Path(right.strip())
    return None, Path(text)


def _read_lean_file(path):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SubmissionValidationError(
            f"无法读取 Lean 模块文件 {path}: {exc}",
            error_code="module_read_error",
            path=str(path),
        ) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SubmissionValidationError(
            f"Lean 模块文件不是合法的 UTF-8 编码：{path}",
            error_code="invalid_utf8",
            path=str(path),
        ) from exc
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n")


def _matches_root_selector(selector, module_name, rel_path, resolved_path=None):
    target = str(selector).strip()
    if not target:
        return False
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
    if resolved_path is not None:
        candidate = Path(target)
        if candidate.exists():
            try:
                if candidate.resolve() == resolved_path:
                    return True
            except OSError:
                pass
    return False


def apply_root_module(modules, root_module):
    """Mark exactly one module in modules as is_root=True matching root_module name or path."""
    if root_module is None:
        return modules
    matched = []
    for mod in modules:
        if _matches_root_selector(root_module, mod.get("module_name"), mod.get("path")):
            matched.append(mod)
    if not matched:
        available = ", ".join(m.get("module_name", "?") for m in modules)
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


def pack_modules(*, module_dir=None, module_files=None, root_module=None, base_dir=None):
    """Scan a directory and/or explicit .lean file paths into deterministically sorted contract modules."""
    if module_dir is None and not module_files:
        raise SubmissionValidationError(
            "未指定任何 Lean 模块目录（--module-dir）或文件（--module）",
            error_code="empty_modules",
        )

    entries = []  # (rel_posix, explicit_mod_name, resolved_path)
    seen_resolved = set()
    resolved_dir = None

    if module_dir is not None:
        dir_path = Path(module_dir)
        if not dir_path.exists() or not dir_path.is_dir():
            raise SubmissionValidationError(
                f"模块目录不存在或不是目录：{module_dir}",
                error_code="invalid_module_dir",
                path=str(module_dir),
            )
        resolved_dir = dir_path.resolve()
        for root, dirs, files in os.walk(resolved_dir):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
            for fname in sorted(files):
                if not fname.endswith(".lean"):
                    continue
                fpath = (Path(root) / fname).resolve()
                rel_posix = fpath.relative_to(resolved_dir).as_posix()
                seen_resolved.add(fpath)
                entries.append((rel_posix, None, fpath))

    explicit_specs = []
    for spec in module_files or ():
        explicit_name, fpath = _parse_module_spec(spec)
        if not fpath.exists() or not fpath.is_file():
            raise SubmissionValidationError(
                f"指定的模块文件不存在：{fpath}",
                error_code="module_not_found",
                path=str(fpath),
            )
        if fpath.suffix != ".lean":
            raise SubmissionValidationError(
                f"模块文件必须以 .lean 结尾：{fpath}",
                error_code="invalid_module_path",
                path=str(fpath),
            )
        explicit_specs.append((explicit_name, fpath, fpath.resolve()))

    anchor_dir = None
    if base_dir is not None:
        anchor_dir = Path(base_dir).resolve()
    elif resolved_dir is not None:
        anchor_dir = resolved_dir
    elif explicit_specs:
        cwd = Path.cwd().resolve()
        if all(not raw_p.is_absolute() and resolved.is_relative_to(cwd) for _, raw_p, resolved in explicit_specs):
            anchor_dir = cwd
        else:
            parents = [str(resolved.parent) for _, _, resolved in explicit_specs]
            anchor_dir = Path(os.path.commonpath(parents)).resolve()

    for explicit_name, raw_p, resolved in explicit_specs:
        if resolved in seen_resolved:
            if explicit_name is not None:
                entries = [
                    (rel, explicit_name if res == resolved else ename, res)
                    for rel, ename, res in entries
                ]
            continue
        seen_resolved.add(resolved)
        if anchor_dir is not None and resolved.is_relative_to(anchor_dir):
            rel_posix = resolved.relative_to(anchor_dir).as_posix()
        elif not raw_p.is_absolute():
            rel_posix = raw_p.as_posix().lstrip("./")
        else:
            rel_posix = resolved.name
        entries.append((rel_posix, explicit_name, resolved))

    if not entries:
        raise SubmissionValidationError(
            "在指定路径下未找到任何 .lean 模块文件",
            error_code="empty_modules",
        )
    if len(entries) > PMEV_MAX_MODULES:
        raise SubmissionValidationError(
            f"多文件提交模块数量 ({len(entries)}) 超过上限 {PMEV_MAX_MODULES} 个模块",
            error_code="module_count_exceeded",
            module_count=len(entries),
            max_modules=PMEV_MAX_MODULES,
        )

    entries.sort(key=lambda item: item[0])

    raw_items = []
    module_names = set()
    for rel_posix, explicit_name, resolved in entries:
        mod_name = explicit_name if explicit_name is not None else derive_module_name(rel_posix)
        if not _valid_module_name(mod_name):
            raise SubmissionValidationError(
                f"非法模块名：{mod_name!r}",
                error_code="invalid_module_name",
                module_name=mod_name,
            )
        if mod_name in module_names:
            raise SubmissionValidationError(
                f"存在重复的模块名：{mod_name}",
                error_code="duplicate_module_name",
                module_name=mod_name,
            )
        module_names.add(mod_name)
        code = _read_lean_file(resolved)
        raw_items.append((rel_posix, mod_name, resolved, code))

    packed = []
    root_matched = False
    for rel_posix, mod_name, resolved, code in raw_items:
        info = inspect_lean_source(code)
        role = infer_module_role(code, inspected=info)
        deps = [imp for imp in info["imports"] if imp in module_names]
        ext_imports = [imp for imp in info["imports"] if imp not in module_names]
        entry = {
            "module_name": mod_name,
            "path": rel_posix,
            "role": role,
            "code": code,
            "imports": ext_imports,
            "deps": deps,
        }
        if role == "proof" and info["signatures"]:
            entry["signatures"] = info["signatures"]
        if root_module is not None and _matches_root_selector(root_module, mod_name, rel_posix, resolved):
            if root_matched:
                raise SubmissionValidationError(
                    f"根模块选择器 {root_module!r} 匹配了多个模块",
                    error_code="ambiguous_root_module",
                    root_module=str(root_module),
                )
            entry["is_root"] = True
            root_matched = True
        packed.append(entry)

    if root_module is not None and not root_matched:
        available = ", ".join(m["module_name"] for m in packed)
        raise SubmissionValidationError(
            f"未找到匹配的根模块 {root_module!r}（当前可用模块：{available}）",
            error_code="root_module_not_found",
            root_module=str(root_module),
        )

    validate_modules_list(packed)
    return packed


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
    for index, item in enumerate(modules):
        if not isinstance(item, dict):
            raise SubmissionValidationError(
                f"modules[{index}] 必须为 JSON 对象",
                error_code="invalid_module",
                index=index,
            )
        mod = dict(item)
        mod_name = mod.get("module_name")
        rel_path = mod.get("path")
        if (mod_name is None or mod_name == "") and isinstance(rel_path, str) and rel_path.strip():
            mod_name = derive_module_name(rel_path)
            mod["module_name"] = mod_name
        if not _valid_module_name(mod_name):
            raise SubmissionValidationError(
                f"modules[{index}] 缺少合法的 module_name：{mod_name!r}",
                error_code="invalid_module_name",
                index=index,
            )
        if mod_name in module_names:
            raise SubmissionValidationError(
                f"modules 中存在重复模块名：{mod_name}",
                error_code="duplicate_module_name",
                module_name=mod_name,
            )
        module_names.add(mod_name)
        normalized.append(mod)

    total_bytes = extra_source_bytes
    definitions_bytes = 0
    warnings = []
    dep_graph = {}
    root_count = 0

    for mod in normalized:
        mod_name = mod["module_name"]
        code = mod.get("code")
        if not isinstance(code, str):
            raise SubmissionValidationError(
                f"模块 {mod_name} 的 code 字段必须为字符串",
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
        if mod_bytes > PMEV_MODULE_SOFT_WARN_BYTES:
            warnings.append(
                f"提示：模块 {mod_name} 源码体积为 {mod_bytes} B (> 512 KiB)，"
                "建议拆分为更小粒度的引理模块以提升 PMEV 并行编译效率"
            )

        info = inspect_lean_source(code)
        role = mod.get("role")
        if role is None:
            role = infer_module_role(code, signatures=mod.get("signatures"), inspected=info)
            mod["role"] = role
        elif role not in ("definitions", "proof"):
            raise SubmissionValidationError(
                f"模块 {mod_name} 的 role 非法：{role!r}（仅支持 'definitions' 或 'proof'）",
                error_code="invalid_module_role",
                module_name=mod_name,
                role=role,
            )

        if role == "proof" and "signatures" not in mod and info["signatures"]:
            mod["signatures"] = info["signatures"]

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
            for imp in explicit_imports:
                if not _valid_module_name(imp):
                    raise SubmissionValidationError(
                        f"模块 {mod_name} 的 imports 包含非法模块名：{imp!r}",
                        error_code="invalid_import",
                        module_name=mod_name,
                        imported_module=imp,
                    )
            if inferred_imports:
                mod["imports"] = list(dict.fromkeys([*explicit_imports, *inferred_imports]))
        elif inferred_imports:
            mod["imports"] = inferred_imports

        if mod_name in merged_deps:
            raise SubmissionValidationError(
                f"模块 {mod_name} 不能依赖自身",
                error_code="cyclic_module_dependency",
                cycle=[mod_name, mod_name],
            )
        dep_graph[mod_name] = merged_deps

        if mod.get("is_root") is True:
            root_count += 1

        total_bytes += mod_bytes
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

    if total_bytes > PMEV_TOTAL_MODULES_MAX_BYTES:
        raise SubmissionValidationError(
            f"多文件去重前总源码体积 ({total_bytes} B) 超过 16 MiB ({PMEV_TOTAL_MODULES_MAX_BYTES} B) 上限",
            error_code="total_source_size_exceeded",
            actual_bytes=total_bytes,
            limit_bytes=PMEV_TOTAL_MODULES_MAX_BYTES,
        )

    _check_dag_acyclic(dep_graph)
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
        if extra_bytes > PMEV_SINGLE_MODULE_MAX_BYTES:
            raise SubmissionValidationError(
                f"附加根模块 proof_body/helpers 源码 ({extra_bytes} B) 超过单模块 4 MiB ({PMEV_SINGLE_MODULE_MAX_BYTES} B) 上限",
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
