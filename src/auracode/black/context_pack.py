"""Deterministic Context Pack builder, secret redactor, and Drive-safe exporter."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from auracode.black.preflight_audit import EXCLUDED_DIRS
from auracode.black.recon import _git_info
from auracode.black.store import _atomic_write_text
from auracode.black.validators import validate_against_schema

ContextPackFormat = Literal["json", "md", "txt"]
ContextPackPreset = Literal["none", "seams"]

ALLOWED_EXPORT_EXTENSIONS = frozenset({".txt", ".md", ".json"})
BANNED_EXPORT_EXTENSIONS = frozenset({".yaml", ".yml"})
DEFAULT_MAX_BYTES = 80_000
CLI_PROBE_TIMEOUT_SECONDS = 15
TREE_MAX_DEPTH = 3
TREE_MAX_BYTES = 1800

_SEAM_FILENAME_GLOBS = (
    "*manifest*",
    "*config*",
    "*discover*",
    "*service*",
    "*remoting*",
    "*registry*",
    "*ipc*",
    "*client*",
    "*context*",
    "*api*.py",
    "*gpu*.py",
    "*benchmark*",
)
_SEAM_MARKER_TOKENS = (
    "auragrid_service",
    "AuraGridService",
    "mcp.tool",
    "ServiceContract",
)
_CS_SEAM_ATTR_RE = re.compile(
    r"\[[^\]]*\b(?:AuraGridService|ServiceContract|auragrid_service|mcp\.tool)\b"
)

_BUILD_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "package.json",
        "requirements.txt",
        "Directory.Build.props",
        "Directory.Packages.props",
    }
)
_BUILD_MANIFEST_SUFFIXES = frozenset({".csproj", ".slnx", ".sln"})

_CS_EXCLUDED_DIRS = EXCLUDED_DIRS | frozenset({"bin", "obj", "packages"})

# ── Secret Redaction Patterns ─────────────────────────────────────────────
# Key-value pattern matches YAML, JSON, TOML, INI, and ENV assignments.
_SECRET_KEY_NAMES = (
    r"api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"bearer[_-]?token|token|client[_-]?secret|secret[_-]?key|secret|"
    r"private[_-]?key|access[_-]?key|password|passwd|pwd"
)
_NON_SECRET_KEY_NAMES = frozenset(
    {
        "cancellation_token",
        "cancellationtoken",
        "fencing_token",
        "fencingtoken",
        "prompt_tokens",
        "completion_tokens",
        "max_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "token_id",
        "tok_id",
        "change_token",
        "changetoken",
    }
)
_KV_SECRET_RE = re.compile(
    rf"""(?i)(?P<prefix>(?P<keyquote>["']?)(?P<key>[A-Za-z0-9_.-]*(?:{_SECRET_KEY_NAMES}))(?P=keyquote)\s*[:=]\s*)"""
    rf"""(?:(?P<q>["'])(?P<qval>[^"'\r\n]+)(?P=q)|(?P<uval>[^\s"'#,;)\r\n}}]+))"""
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-+/=]{8,})")
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{8,}|nvapi-[A-Za-z0-9_\-]{8,}|AIza[A-Za-z0-9_\-]{10,}|"
    r"gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{12,})"
)

_SAFE_VALUE_TOKENS = frozenset(
    {
        "[redacted]",
        "redacted",
        "default",
        "none",
        "null",
        "true",
        "false",
        "~",
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        "object",
        "any",
        "string",
        "optional",
        "required",
        "unset",
        "empty",
        "cancellationtoken",
    }
)


def _is_non_secret_key(key: str) -> bool:
    clean = key.strip().strip("\"'").lower()
    if clean in _NON_SECRET_KEY_NAMES:
        return True
    leaf = clean.rsplit(".", 1)[-1]
    return leaf in _NON_SECRET_KEY_NAMES


def _should_skip_kv_value(val: str) -> bool:
    low = val.strip().rstrip("),:;").lower()
    if not low or low in _SAFE_VALUE_TOKENS:
        return True
    if low.startswith(
        ("optional[", "list[", "dict[", "union[", "sequence[", "mapping[")
    ) and low.endswith("]"):
        return True
    if re.fullmatch(
        r"(?:str|int|float|bool|bytes|none|any|object|cancellationtoken)"
        r"(?:\s*\|\s*(?:str|int|float|bool|bytes|none|any|object))*",
        low,
    ):
        return True
    if low.startswith("[redacted"):
        return True
    if low.startswith("${") or low.startswith("$(") or low.startswith("$env:"):
        return True
    if low.startswith("<") and low.endswith(">"):
        return True
    if low.startswith(("os.environ", "os.getenv")):
        return True
    return False


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact API keys, tokens, secrets, passwords, and Bearer headers.

    Returns ``(redacted_text, redactions_count)``.
    """
    if not text:
        return text, 0

    count = 0

    def _kv_sub(match: re.Match[str]) -> str:
        nonlocal count
        key = match.group("key")
        if _is_non_secret_key(key):
            return match.group(0)
        prefix = match.group("prefix")
        quote = match.group("q") or ""
        val = (
            match.group("qval") if match.group("qval") is not None else (match.group("uval") or "")
        )
        if _should_skip_kv_value(val):
            return match.group(0)
        count += 1
        return f"{prefix}{quote}[REDACTED]{quote}"

    result = _KV_SECRET_RE.sub(_kv_sub, text)

    def _bearer_sub(match: re.Match[str]) -> str:
        nonlocal count
        val = match.group(2)
        if val.upper().startswith("[REDACTED"):
            return match.group(0)
        count += 1
        return f"{match.group(1)}[REDACTED]"

    result = _BEARER_RE.sub(_bearer_sub, result)

    def _prefix_sub(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "[REDACTED]"

    result = _TOKEN_PREFIX_RE.sub(_prefix_sub, result)
    return result, count


def _redact_obj(obj: Any) -> tuple[Any, int]:
    """Recursively redact strings (and secret-keyed dict values) inside JSON-like objects."""
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, list):
        total = 0
        out: list[Any] = []
        for item in obj:
            r_item, c = _redact_obj(item)
            out.append(r_item)
            total += c
        return out, total
    if isinstance(obj, dict):
        total = 0
        out_d: dict[str, Any] = {}
        key_pat = re.compile(rf"(?i)(?:{_SECRET_KEY_NAMES})")
        for k, v in obj.items():
            if (
                isinstance(v, str)
                and not _is_non_secret_key(str(k))
                and key_pat.search(str(k))
                and not _should_skip_kv_value(v)
            ):
                out_d[k] = "[REDACTED]"
                total += 1
            else:
                r_val, c = _redact_obj(v)
                out_d[k] = r_val
                total += c
        return out_d, total
    return obj, 0


# ── Python AST Contract Extraction ────────────────────────────────────────


def _first_line(doc: str | None) -> str | None:
    if not doc:
        return None
    for line in doc.splitlines():
        s = line.strip()
        if s:
            return s
    return None


def _is_os_environ_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "environ":
        return isinstance(node.value, ast.Name) and node.value.id == "os"
    return False


def _format_py_func_signature(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    include_decorators: bool = False,
) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_src = ast.unparse(node.args)
    ret_src = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    sig = f"{prefix} {node.name}({args_src}){ret_src}"
    if include_decorators and node.decorator_list:
        dec_prefix = " ".join(f"@{ast.unparse(d)}" for d in node.decorator_list)
        return f"{dec_prefix} {sig}"
    return sig


def _extract_python_contract(file_path: Path, rel_path: str) -> dict[str, Any]:
    """Extract signature-only Python contract record using stdlib AST."""
    text = file_path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return {
            "path": rel_path,
            "language": "python",
            "docstring": None,
            "env_keys": [],
            "config_keys": [],
            "symbols": [],
        }

    mod_doc = _first_line(ast.get_docstring(tree))
    env_keys: set[str] = set()
    config_keys: set[str] = set()

    for node in ast.walk(tree):
        # os.environ["KEY"]
        if isinstance(node, ast.Subscript) and _is_os_environ_expr(node.value):
            slc = node.slice
            if isinstance(slc, ast.Constant) and isinstance(slc.value, str) and slc.value:
                env_keys.add(slc.value)
        elif isinstance(node, ast.Call):
            fn = node.func
            first_str = (
                node.args[0].value
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value
                )
                else None
            )
            if first_str is None:
                continue
            # os.getenv("KEY", ...)
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr == "getenv"
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "os"
            ):
                env_keys.add(first_str)
            # os.environ.get("KEY", ...) / setdefault / pop
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr in ("get", "setdefault", "pop")
                and _is_os_environ_expr(fn.value)
            ):
                env_keys.add(first_str)
            # *.get("KEY", ...) for config keys
            elif isinstance(fn, ast.Attribute) and fn.attr == "get":
                config_keys.add(first_str)

    symbols: list[dict[str, Any]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            bases = [ast.unparse(b) for b in stmt.bases]
            modifiers = [f"@{ast.unparse(d)}" for d in stmt.decorator_list]
            base_part = f"({', '.join(bases)})" if bases else ""
            fields: list[str] = []
            methods: list[str] = []
            for member in stmt.body:
                if isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
                    fname = member.target.id
                    if not fname.startswith("_"):
                        fields.append(f"{fname}: {ast.unparse(member.annotation)}")
                elif isinstance(member, ast.FunctionDef | ast.AsyncFunctionDef):
                    if member.name == "__init__" or not member.name.startswith("_"):
                        methods.append(_format_py_func_signature(member, include_decorators=True))
            sym: dict[str, Any] = {
                "kind": "class",
                "name": stmt.name,
                "signature": f"class {stmt.name}{base_part}",
                "bases": bases,
                "docstring": _first_line(ast.get_docstring(stmt)),
                "fields": fields,
                "methods": methods,
            }
            if modifiers:
                sym["modifiers"] = modifiers
            symbols.append(sym)
        elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            if stmt.name.startswith("_"):
                continue
            modifiers = [f"@{ast.unparse(d)}" for d in stmt.decorator_list]
            sym = {
                "kind": "function",
                "name": stmt.name,
                "signature": _format_py_func_signature(stmt),
                "returns": ast.unparse(stmt.returns) if stmt.returns is not None else None,
                "docstring": _first_line(ast.get_docstring(stmt)),
            }
            if modifiers:
                sym["modifiers"] = modifiers
            symbols.append(sym)

    return {
        "path": rel_path,
        "language": "python",
        "docstring": mod_doc,
        "env_keys": sorted(env_keys),
        "config_keys": sorted(config_keys),
        "symbols": symbols,
    }


# ── C# Lightweight Deterministic Contract Extraction ──────────────────────

_CS_ENV_RE = re.compile(r'Environment\.GetEnvironmentVariable\(\s*"([^"]+)"')
_CS_CFG_RE = re.compile(
    r'(?:\b(?:config|configuration|_config|_configuration)\s*\[\s*"([^"]+)"\s*\]|'
    r'\.GetValue<[^>]+>\(\s*"([^"]+)"|'
    r'\.GetSection\(\s*"([^"]+)")',
    re.IGNORECASE,
)
_CS_NS_FILE_RE = re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.MULTILINE)
_CS_NS_BLOCK_RE = re.compile(r"\bnamespace\s+([A-Za-z_][A-Za-z0-9_.]*)\s*\{")
_CS_TYPE_RE = re.compile(
    r"\b(?P<access>public|internal)\s+"
    r"(?P<mods>(?:(?:static|sealed|abstract|partial|readonly|ref|unsafe|new)\s+)*)"
    r"(?P<kind>record\s+class|record\s+struct|class|interface|record|struct|enum)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P<generic><[^>]+>)?"
    r"(?P<ctor_params>\([^)]*\))?"
    r"(?:\s*:\s*(?P<bases>[^{;]+))?"
    r"\s*(?:\{|;)"
)
_CS_XML_SUMMARY_RE = re.compile(r"///\s*<summary>\s*(.*?)\s*</summary>", re.DOTALL)
_CS_PROP_RE = re.compile(
    r"^\s*(?:public\s+)?(?:(?:static|virtual|override|abstract|new|required|sealed|readonly)\s+)*"
    r"(?P<type>[A-Za-z_][A-Za-z0-9_<>,.\[\]?\s]*?)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:\{\s*(?:get|set|init)|=>)"
)
_CS_METHOD_RE = re.compile(
    r"^\s*(?:(?P<access>public|internal|protected|private)\s+)?"
    r"(?P<mods>(?:(?:static|virtual|override|abstract|async|new|sealed|extern|partial)\s+)*)"
    r"(?P<ret>[A-Za-z_][A-Za-z0-9_<>,.\[\]?\s]*?)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P<generic><[^>]+>)?\s*"
    r"\((?P<params>[^)]*)\)"
    r"(?:\s*where\s+[^{;]+)?"
    r"\s*(?:\{|;|=>)"
)
_CS_KEYWORDS_NOT_TYPES = frozenset(
    {"return", "throw", "new", "if", "else", "for", "foreach", "while", "switch", "catch", "using"}
)


def _strip_cs_comments(text: str) -> str:
    """Strip C# line/block comments while preserving string literals and newlines."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        # String literal
        if ch == '"':
            out.append(ch)
            i += 1
            is_verbatim = len(out) >= 2 and out[-2] == "@"
            while i < n:
                c = text[i]
                out.append(c)
                if not is_verbatim and c == "\\" and i + 1 < n:
                    out.append(text[i + 1])
                    i += 2
                    continue
                if c == '"':
                    if is_verbatim and i + 1 < n and text[i + 1] == '"':
                        out.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        # Line comment
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        # Block comment
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_matching_brace(text: str, open_idx: int) -> int:
    """Return index of matching '}' for '{' at open_idx, or len(text)."""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == '"':
                    break
                i += 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _split_cs_leading_attrs(raw_stmt: str) -> tuple[list[str], str]:
    """Split contiguous leading C# ``[Attribute(...)]`` blocks from a declaration."""
    attrs: list[str] = []
    s = raw_stmt.lstrip()
    while s.startswith("["):
        depth = 0
        end = -1
        in_str = False
        i = 0
        while i < len(s):
            c = s[i]
            if in_str:
                if c == "\\" and i + 1 < len(s):
                    i += 2
                    continue
                if c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    end = i
                    break
            i += 1
        if end < 0:
            break
        attrs.append(" ".join(s[: end + 1].split()))
        s = s[end + 1 :].lstrip()
    return attrs, s


def _extract_cs_leading_attrs(code: str, type_start: int) -> list[str]:
    """Collect contiguous ``[Attribute(...)]`` blocks immediately before a C# type declaration."""
    attrs: list[str] = []
    pos = type_start
    while pos > 0:
        while pos > 0 and code[pos - 1].isspace():
            pos -= 1
        if pos == 0 or code[pos - 1] != "]":
            break
        # Scan backward for the matching '['
        depth = 0
        i = pos - 1
        start = -1
        while i >= 0:
            c = code[i]
            if c == "]":
                depth += 1
            elif c == "[":
                depth -= 1
                if depth == 0:
                    start = i
                    break
            i -= 1
        if start < 0:
            break
        attr_text = " ".join(code[start:pos].split())
        attrs.append(attr_text)
        pos = start
    attrs.reverse()
    return attrs


def _extract_cs_type_members(
    body: str, type_name: str, is_interface: bool, is_enum: bool
) -> tuple[list[str], list[str]]:
    """Extract public properties/fields and method signatures from a C# type body."""
    fields: list[str] = []
    methods: list[str] = []

    if is_enum:
        for raw in body.split(","):
            tok = raw.strip().split("=")[0].strip()
            tok = re.sub(r"\[[^\]]*\]", "", tok).strip()
            if tok and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tok):
                fields.append(tok)
        return fields, methods

    # Scan only top-level declarations inside the type body (depth == 0),
    # capturing the brace-enclosed inner text so property accessors are preserved.
    top_entries: list[tuple[str, str]] = []
    depth = 0
    buf: list[str] = []
    block_start = -1
    cur_header = ""
    for idx, ch in enumerate(body):
        if ch == "{":
            if depth == 0:
                buf.append("{")
                cur_header = "".join(buf)
                buf = []
                block_start = idx + 1
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
            if depth == 0:
                inner = body[block_start:idx] if block_start >= 0 else ""
                top_entries.append((cur_header, inner))
                cur_header = ""
                block_start = -1
                buf = []
        elif depth == 0:
            if ch == ";":
                buf.append(";")
                top_entries.append(("".join(buf), ""))
                buf = []
            elif ch == "\n":
                buf.append(" ")
            else:
                buf.append(ch)

    for stmt, inner_block in top_entries:
        attrs, rest_stmt = _split_cs_leading_attrs(stmt)
        attr_prefix = f"{' '.join(attrs)} " if attrs else ""
        clean = " ".join(rest_stmt.split()).strip()
        if not clean:
            continue
        if clean.startswith(
            (
                "class ",
                "interface ",
                "record ",
                "struct ",
                "enum ",
                "public class ",
                "public interface ",
                "internal class ",
                "internal interface ",
            )
        ):
            continue
        # Only public members (or implicit public members in interfaces)
        if not is_interface and not re.match(r"^public\b", clean):
            continue
        if is_interface and re.match(r"^(?:private|protected|internal)\b", clean):
            continue

        # Constructor check: public TypeName(...)
        ctor_m = re.match(
            rf"^public\s+{re.escape(type_name)}\s*\(([^)]*)\)\s*(?::[^{{;]+)?(?:\{{|;)", clean
        )
        if ctor_m:
            methods.append(f"{attr_prefix}public {type_name}({ctor_m.group(1).strip()})")
            continue

        # Property check
        header_before_brace = clean.split("{")[0].split("=>")[0]
        if "(" not in header_before_brace:
            probe_text = f"{clean} {inner_block}" if clean.endswith("{") and inner_block else clean
            pm = _CS_PROP_RE.match(probe_text)
            if pm:
                ptype = " ".join(pm.group("type").split())
                pname = pm.group("name")
                if ptype.split()[0] not in _CS_KEYWORDS_NOT_TYPES:
                    access_prefix = "" if is_interface else "public "
                    accessors = ""
                    if "{" in probe_text:
                        acc_parts = [
                            a for a in ("get", "set", "init") if re.search(rf"\b{a}\b", inner_block)
                        ]
                        if acc_parts:
                            accessors = f" {{ {'; '.join(acc_parts)}; }}"
                    fields.append(f"{attr_prefix}{access_prefix}{ptype} {pname}{accessors}")
                continue

        # Method check
        mm = _CS_METHOD_RE.match(clean)
        if mm:
            ret = " ".join(mm.group("ret").split())
            mname = mm.group("name")
            generic = mm.group("generic") or ""
            params = " ".join(mm.group("params").split())
            if ret.split()[0] in _CS_KEYWORDS_NOT_TYPES or mname in _CS_KEYWORDS_NOT_TYPES:
                continue
            mods = " ".join((mm.group("mods") or "").split())
            access_prefix = "" if is_interface else "public "
            mod_part = f"{mods} " if mods else ""
            methods.append(
                f"{attr_prefix}{access_prefix}{mod_part}{ret} {mname}{generic}({params})"
            )

    return fields, methods


def _extract_csharp_contract(file_path: Path, rel_path: str) -> dict[str, Any]:
    """Extract namespace, type declarations, and public signatures from a C# file."""
    raw = file_path.read_text(encoding="utf-8", errors="replace")

    env_keys = sorted(set(_CS_ENV_RE.findall(raw)))
    cfg_matches: set[str] = set()
    for m in _CS_CFG_RE.finditer(raw):
        for g in m.groups():
            if g:
                cfg_matches.add(g)

    doc_match = _CS_XML_SUMMARY_RE.search(raw)
    file_doc = (
        " ".join(re.sub(r"^\s*///\s?", "", doc_match.group(1), flags=re.MULTILINE).split())
        if doc_match
        else None
    )

    code = _strip_cs_comments(raw)

    # Determine namespace spans
    file_ns_m = _CS_NS_FILE_RE.search(code)
    default_ns = file_ns_m.group(1) if file_ns_m else None
    ns_spans: list[tuple[int, int, str]] = []
    for nm in _CS_NS_BLOCK_RE.finditer(code):
        brace_open = nm.end() - 1
        brace_close = _find_matching_brace(code, brace_open)
        ns_spans.append((brace_open, brace_close, nm.group(1)))

    def _ns_at(pos: int) -> str | None:
        for start, end, ns_name in ns_spans:
            if start <= pos <= end:
                return ns_name
        return default_ns

    symbols: list[dict[str, Any]] = []
    skip_until = -1
    for tm in _CS_TYPE_RE.finditer(code):
        if tm.start() < skip_until:
            continue
        access = tm.group("access")
        mods_str = " ".join((tm.group("mods") or "").split())
        raw_kind = " ".join(tm.group("kind").split())
        kind = "record" if raw_kind.startswith("record") else raw_kind
        name = tm.group("name")
        generic = tm.group("generic") or ""
        ctor_params = tm.group("ctor_params") or ""
        bases_raw = tm.group("bases") or ""
        bases = [b.strip() for b in bases_raw.split(",") if b.strip()] if bases_raw else []
        ns = _ns_at(tm.start())

        attrs = _extract_cs_leading_attrs(code, tm.start())
        mod_list = [*attrs, access, *(mods_str.split() if mods_str else [])]
        base_suffix = f" : {', '.join(bases)}" if bases else ""
        sig = f"{' '.join(mod_list[len(attrs) :])} {raw_kind} {name}{generic}{ctor_params}{base_suffix}"

        fields: list[str] = []
        methods: list[str] = []
        if tm.group(0).rstrip().endswith("{"):
            open_idx = tm.end() - 1
            close_idx = _find_matching_brace(code, open_idx)
            body = code[open_idx + 1 : close_idx]
            fields, methods = _extract_cs_type_members(
                body,
                type_name=name,
                is_interface=(kind == "interface"),
                is_enum=(kind == "enum"),
            )
            skip_until = close_idx + 1

        symbols.append(
            {
                "kind": kind,
                "name": name,
                "signature": sig,
                "namespace": ns,
                "bases": bases,
                "modifiers": mod_list,
                "fields": fields,
                "methods": methods,
            }
        )

    return {
        "path": rel_path,
        "language": "csharp",
        "docstring": file_doc,
        "env_keys": env_keys,
        "config_keys": sorted(cfg_matches),
        "symbols": symbols,
    }


# ── Repo Scanning & Probes ────────────────────────────────────────────────


def _split_glob_scope(pat: str) -> tuple[str | None, str]:
    """Parse optional ``repo_name:glob`` scoping prefix (ignoring Windows drive letters)."""
    if ":" not in pat:
        return None, pat
    prefix, rest = pat.split(":", 1)
    if len(prefix) >= 2 and "/" not in prefix and "\\" not in prefix and rest:
        return prefix, rest
    return None, pat


def _globs_for_repo(include_globs: list[str], repo_name: str) -> list[str]:
    """Return effective globs applying to ``repo_name``."""
    target = repo_name.lower()
    matched: list[str] = []
    for pat in include_globs:
        scope, raw_glob = _split_glob_scope(pat)
        if scope is None or scope.lower() == target:
            matched.append(raw_glob)
    return matched


def _matches_any_glob(rel_path: str, file_name: str, globs: list[str]) -> bool:
    for pat in globs:
        if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(file_name, pat):
            return True
    return False


def _is_seam_file(file_path: Path, file_name: str) -> bool:
    """Return True if a source file matches the semantic ``seams`` preset."""
    low_name = file_name.lower()
    if any(fnmatch.fnmatch(low_name, pat) for pat in _SEAM_FILENAME_GLOBS):
        return True

    suffix = file_path.suffix.lower()
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    if suffix == ".py":
        if not (any(tok in text for tok in _SEAM_MARKER_TOKENS) or "__all__" in text):
            return False
        try:
            tree = ast.parse(text, filename=file_name)
        except SyntaxError:
            return False
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "__all__":
                        return True
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "__all__"
            ):
                return True
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                for dec in node.decorator_list:
                    dec_src = ast.unparse(dec)
                    if any(tok in dec_src for tok in _SEAM_MARKER_TOKENS):
                        return True
        return False

    if suffix == ".cs":
        if not any(tok in text for tok in _SEAM_MARKER_TOKENS):
            return False
        code = _strip_cs_comments(text)
        return _CS_SEAM_ATTR_RE.search(code) is not None

    return False


def _build_tree_index(candidates: list[str], *, max_bytes: int = TREE_MAX_BYTES) -> list[str]:
    """Return sorted relative file paths capped to ``max_bytes``."""
    out: list[str] = []
    used = 0
    sorted_paths = sorted(set(candidates))
    total = len(sorted_paths)
    for idx, rel in enumerate(sorted_paths):
        cost = len(rel.encode("utf-8")) + 4
        if out and used + cost > max_bytes - 24:
            remaining = total - idx
            out.append(f"... (+{remaining} more)")
            break
        out.append(rel)
        used += cost
    return out


def _extract_entry_points(repo: Path) -> dict[str, Any]:
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file():
        return {"scripts": {}, "entry_points": {}}
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError, ValueError):
        return {"scripts": {}, "entry_points": {}}
    proj = data.get("project", {}) if isinstance(data, dict) else {}
    scripts = proj.get("scripts", {})
    eps = proj.get("entry-points", {})
    return {
        "scripts": dict(scripts) if isinstance(scripts, dict) else {},
        "entry_points": dict(eps) if isinstance(eps, dict) else {},
    }


def _extract_app_manifest(repo: Path, *, redact: bool) -> tuple[dict[str, Any] | None, int]:
    manifest = repo / "app.manifest.json"
    if not manifest.is_file():
        return None, 0
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError):
        return None, 0
    if not isinstance(data, dict):
        return None, 0
    if redact:
        redacted_obj, cnt = _redact_obj(data)
        return redacted_obj, cnt
    return data, 0


def _run_cli_probe(command: str, cwd: Path, *, redact: bool) -> tuple[dict[str, Any], int]:
    try:
        parts = shlex.split(command, posix=(os.name != "nt"))
    except ValueError as exc:
        return {"command": command, "exit_code": 2, "output": f"Invalid probe command: {exc}"}, 0
    if not parts:
        return {"command": command, "exit_code": 2, "output": "Empty probe command"}, 0

    exe = shutil.which(parts[0])
    if exe is None and os.name == "nt":
        # Strip wrapping quotes that shlex posix=False keeps on Windows
        parts = [p.strip('"') for p in parts]
        exe = shutil.which(parts[0])
    elif os.name == "nt":
        parts = [p.strip('"') for p in parts]

    cmd_args = [exe, *parts[1:]] if exe else parts
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        res = subprocess.run(
            cmd_args,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CLI_PROBE_TIMEOUT_SECONDS,
            shell=False,
            creationflags=creationflags,
            check=False,
        )
        out = res.stdout or ""
        if res.stderr:
            out = f"{out}\n[stderr]\n{res.stderr}".strip() if out else res.stderr
        rc = res.returncode
    except FileNotFoundError as exc:
        out = f"Command not found: {exc}"
        rc = 127
    except subprocess.TimeoutExpired:
        out = f"Probe timed out after {CLI_PROBE_TIMEOUT_SECONDS}s"
        rc = 124
    except OSError as exc:
        out = f"Probe execution error: {exc}"
        rc = 126

    redactions = 0
    if redact:
        out, redactions = redact_secrets(out)
    return {"command": command, "exit_code": rc, "output": out.strip()}, redactions


# ── Rendering & Budget Enforcement ────────────────────────────────────────


def render_context_pack(pack: dict[str, Any], fmt: ContextPackFormat = "txt") -> str:
    """Render a context pack dict into compact JSON, Markdown, or plain text."""
    if fmt == "json":
        return json.dumps(pack, indent=2, default=str)

    if fmt == "md":
        lines = [
            f"# Context Pack (v{pack.get('schema_version', '1.0')})",
            "",
            f"- Generated: `{pack.get('generated_at', '')}`",
            f"- Byte Budget: `{pack.get('actual_bytes', 0)}` / `{pack.get('byte_budget', 0)}`",
            f"- Truncated: `{pack.get('truncated', False)}`",
            f"- Redactions: `{pack.get('redactions_count', 0)}`",
            "",
        ]
        for repo in pack.get("repos", []):
            g = repo.get("git", {})
            lines.append(f"## Repo: {repo.get('name', '')}")
            lines.append(f"- Path: `{repo.get('path', '')}`")
            lines.append(
                f"- Git: branch=`{g.get('branch')}` head=`{g.get('head_sha')}` "
                f"dirty=`{g.get('dirty')}` dirty_count=`{g.get('dirty_count')}`"
            )
            if repo.get("build_manifests"):
                lines.append(f"- Manifests: {', '.join(f'`{m}`' for m in repo['build_manifests'])}")
            if repo.get("tree"):
                lines.append(f"- Tree: {', '.join(f'`{t}`' for t in repo['tree'])}")
            ep = repo.get("entry_points") or {}
            if ep.get("scripts"):
                lines.append(f"- Scripts: `{json.dumps(ep['scripts'])}`")
            if ep.get("entry_points"):
                lines.append(f"- Entry Points: `{json.dumps(ep['entry_points'])}`")
            if repo.get("app_manifest") is not None:
                am = repo["app_manifest"]
                lines.append(
                    f"- App Manifest: `id={am.get('appId', '')} v={am.get('version', '')}`"
                )
            for cfg in repo.get("configs", []):
                lines.append("")
                lines.append(f"### Config: `{cfg['path']}` (redacted={cfg['redacted']})")
                lines.append("```text")
                lines.append(cfg["content"])
                lines.append("```")
            for probe in repo.get("cli_probes", []):
                lines.append("")
                lines.append(f"### Probe: `{probe['command']}` (exit={probe['exit_code']})")
                lines.append("```text")
                lines.append(probe["output"])
                lines.append("```")
            if repo.get("contracts"):
                lines.append("")
                lines.append("### Contracts")
                for c in repo["contracts"]:
                    lines.append(f"#### `{c['path']}` ({c['language']})")
                    if c.get("docstring"):
                        lines.append(f"> {c['docstring']}")
                    if c.get("env_keys"):
                        lines.append(f"- env_keys: {', '.join(f'`{k}`' for k in c['env_keys'])}")
                    if c.get("config_keys"):
                        lines.append(
                            f"- config_keys: {', '.join(f'`{k}`' for k in c['config_keys'])}"
                        )
                    for sym in c.get("symbols", []):
                        ns_part = f"[{sym['namespace']}] " if sym.get("namespace") else ""
                        decs = [m for m in sym.get("modifiers", []) if m.startswith(("@", "["))]
                        dec_part = f"{' '.join(decs)} " if decs else ""
                        lines.append(f"- {ns_part}`{dec_part}{sym['signature']}`")
                        for fld in sym.get("fields", []):
                            lines.append(f"  - field: `{fld}`")
                        for meth in sym.get("methods", []):
                            lines.append(f"  - `{meth}`")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    if fmt == "txt":
        lines = [
            f"CONTEXT_PACK v{pack.get('schema_version', '1.0')} | "
            f"generated={pack.get('generated_at', '')} | "
            f"bytes={pack.get('actual_bytes', 0)}/{pack.get('byte_budget', 0)} | "
            f"truncated={pack.get('truncated', False)} | "
            f"redactions={pack.get('redactions_count', 0)}"
        ]
        for repo in pack.get("repos", []):
            g = repo.get("git", {})
            lines.append(f"\n=== REPO: {repo.get('name', '')} ({repo.get('path', '')}) ===")
            lines.append(
                f"GIT: branch={g.get('branch')} sha={g.get('head_sha')} "
                f"dirty={g.get('dirty')} dirty_count={g.get('dirty_count')}"
            )
            if repo.get("build_manifests"):
                lines.append(f"MANIFESTS: {', '.join(repo['build_manifests'])}")
            if repo.get("tree"):
                lines.append(f"TREE: {', '.join(repo['tree'])}")
            ep = repo.get("entry_points") or {}
            if ep.get("scripts"):
                lines.append(f"SCRIPTS: {json.dumps(ep['scripts'])}")
            if ep.get("entry_points"):
                lines.append(f"ENTRY_POINTS: {json.dumps(ep['entry_points'])}")
            if repo.get("app_manifest") is not None:
                lines.append(f"APP_MANIFEST: {json.dumps(repo['app_manifest'])}")
            for cfg in repo.get("configs", []):
                lines.append(f"\n--- CONFIG: {cfg['path']} (redacted={cfg['redacted']}) ---")
                lines.append(cfg["content"])
            for probe in repo.get("cli_probes", []):
                lines.append(f"\n--- PROBE: {probe['command']} (exit={probe['exit_code']}) ---")
                lines.append(probe["output"])
            for c in repo.get("contracts", []):
                lines.append(f"\n--- CONTRACT: {c['path']} [{c['language']}] ---")
                if c.get("docstring"):
                    lines.append(f"DOC: {c['docstring']}")
                if c.get("env_keys"):
                    lines.append(f"ENV: {', '.join(c['env_keys'])}")
                if c.get("config_keys"):
                    lines.append(f"CFG: {', '.join(c['config_keys'])}")
                for sym in c.get("symbols", []):
                    ns_part = f"({sym['namespace']}) " if sym.get("namespace") else ""
                    decs = [m for m in sym.get("modifiers", []) if m.startswith(("@", "["))]
                    dec_part = f"{' '.join(decs)} " if decs else ""
                    lines.append(f"  {ns_part}{dec_part}{sym['signature']}")
                    for fld in sym.get("fields", []):
                        lines.append(f"    . {fld}")
                    for meth in sym.get("methods", []):
                        lines.append(f"    + {meth}")
        return "\n".join(lines).rstrip() + "\n"

    raise ValueError(f"Unsupported context-pack format '{fmt}'. Expected one of: json, md, txt.")


def _rendered_bytes(pack: dict[str, Any], fmt: ContextPackFormat) -> int:
    return len(render_context_pack(pack, fmt).encode("utf-8"))


def _stabilize_actual_bytes(pack: dict[str, Any], fmt: ContextPackFormat) -> int:
    for _ in range(4):
        size = _rendered_bytes(pack, fmt)
        if pack["actual_bytes"] == size:
            return size
        pack["actual_bytes"] = size
    return pack["actual_bytes"]


def _enforce_byte_budget(pack: dict[str, Any], fmt: ContextPackFormat) -> None:
    """Enforce deterministic priority-ordered byte budget truncation:
    (1) repo git/manifest/entry_points/app_manifest
    (2) redacted configs + cli_probes
    (3) AST contract symbols
    """
    budget = pack["byte_budget"]
    if _stabilize_actual_bytes(pack, fmt) <= budget:
        return

    pack["truncated"] = True

    # Tier 3: trim contract symbols & contract files (reverse order for determinism)
    for repo in reversed(pack["repos"]):
        while repo["contracts"] and _stabilize_actual_bytes(pack, fmt) > budget:
            last_c = repo["contracts"][-1]
            if last_c["symbols"]:
                last_c["symbols"].pop()
            else:
                repo["contracts"].pop()
        if _stabilize_actual_bytes(pack, fmt) <= budget:
            return

    # Tier 2: truncate then drop cli_probes and configs
    marker = "\n...[TRUNCATED]"
    for repo in reversed(pack["repos"]):
        for probe in reversed(repo["cli_probes"]):
            while probe["output"] and _stabilize_actual_bytes(pack, fmt) > budget:
                cur_len = len(probe["output"])
                if cur_len <= len(marker) + 16:
                    probe["output"] = ""
                    break
                half = max(16, cur_len // 2)
                probe["output"] = probe["output"][:half] + marker
            if _stabilize_actual_bytes(pack, fmt) <= budget:
                return
        while repo["cli_probes"] and _stabilize_actual_bytes(pack, fmt) > budget:
            repo["cli_probes"].pop()
        if _stabilize_actual_bytes(pack, fmt) <= budget:
            return

        for cfg in reversed(repo["configs"]):
            while cfg["content"] and _stabilize_actual_bytes(pack, fmt) > budget:
                cur_len = len(cfg["content"])
                if cur_len <= len(marker) + 16:
                    cfg["content"] = ""
                    break
                half = max(16, cur_len // 2)
                cfg["content"] = cfg["content"][:half] + marker
            if _stabilize_actual_bytes(pack, fmt) <= budget:
                return
        while repo["configs"] and _stabilize_actual_bytes(pack, fmt) > budget:
            repo["configs"].pop()
        if _stabilize_actual_bytes(pack, fmt) <= budget:
            return

    # Tier 1: only under extreme tiny budgets
    for repo in reversed(pack["repos"]):
        if _stabilize_actual_bytes(pack, fmt) > budget and repo["app_manifest"] is not None:
            repo["app_manifest"] = None
        while repo.get("tree") and _stabilize_actual_bytes(pack, fmt) > budget:
            repo["tree"].pop()
        while repo["build_manifests"] and _stabilize_actual_bytes(pack, fmt) > budget:
            repo["build_manifests"].pop()
        if _stabilize_actual_bytes(pack, fmt) > budget and repo["entry_points"]:
            repo["entry_points"] = {"scripts": {}, "entry_points": {}}
        if _stabilize_actual_bytes(pack, fmt) <= budget:
            return

    _stabilize_actual_bytes(pack, fmt)


def _is_test_file(rel_parts: tuple[str, ...], file_name: str) -> bool:
    """Return True if path belongs to a test directory or follows test file naming conventions."""
    for dir_part in rel_parts[:-1]:
        low = dir_part.lower()
        if low == "tests" or low.endswith(".tests"):
            return True
    if (file_name.startswith("test_") and file_name.endswith(".py")) or file_name.endswith(
        "_test.py"
    ):
        return True
    if file_name.endswith("Tests.cs"):
        return True
    return False


# ── Public API ────────────────────────────────────────────────────────────


def build_context_pack(
    repos: list[Path],
    *,
    include_globs: list[str] | None = None,
    include_tests: bool = False,
    preset: ContextPackPreset = "none",
    config_files: list[Path] | None = None,
    cli_probes: list[str] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    redact: bool = True,
    fmt: ContextPackFormat = "txt",
) -> dict[str, Any]:
    """Build a deterministic, schema-validated Context Pack across repositories."""
    if not repos:
        raise ValueError("At least one repository path is required for context-pack.")
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be >= 0, got {max_bytes}")
    if fmt not in ("json", "md", "txt"):
        raise ValueError(f"Unsupported format '{fmt}'. Expected one of: json, md, txt.")
    if preset not in ("none", "seams"):
        raise ValueError(f"Unsupported preset '{preset}'. Expected one of: none, seams.")

    resolved_repos = [Path(r).expanduser().resolve() for r in repos]
    total_redactions = 0

    # Assign each requested config file to its owning repo (or repos[0] fallback).
    repo_configs: list[list[tuple[Path, str]]] = [[] for _ in resolved_repos]
    for cfg in config_files or []:
        cfg_path = Path(cfg).expanduser().resolve()
        assigned = False
        for idx, rpath in enumerate(resolved_repos):
            try:
                rel = cfg_path.relative_to(rpath).as_posix()
                repo_configs[idx].append((cfg_path, rel))
                assigned = True
                break
            except ValueError:
                continue
        if not assigned:
            repo_configs[0].append((cfg_path, cfg_path.name))

    repo_entries: list[dict[str, Any]] = []
    for idx, repo_path in enumerate(resolved_repos):
        git_info = (
            _git_info(repo_path, fetch_remote=False)
            if repo_path.exists()
            else {
                "is_git": False,
                "branch": None,
                "head_sha": None,
                "dirty": False,
                "dirty_count": 0,
            }
        )

        manifests: list[str] = []
        tree_candidates: list[str] = []
        contracts: list[dict[str, Any]] = []
        effective_globs = _globs_for_repo(include_globs, repo_path.name) if include_globs else []
        has_glob_filter = bool(include_globs)
        if repo_path.is_dir():
            for p in sorted(repo_path.rglob("*")):
                if not p.is_file():
                    continue
                rel_parts = p.relative_to(repo_path).parts
                if any(
                    part in _CS_EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel_parts
                ):
                    continue
                rel = p.relative_to(repo_path).as_posix()
                is_manifest = (
                    p.name in _BUILD_MANIFEST_NAMES
                    or p.name == "app.manifest.json"
                    or p.suffix.lower() in _BUILD_MANIFEST_SUFFIXES
                )
                if p.name in _BUILD_MANIFEST_NAMES or p.suffix.lower() in _BUILD_MANIFEST_SUFFIXES:
                    manifests.append(rel)

                suffix = p.suffix.lower()
                is_src = suffix in (".py", ".cs")
                is_test = _is_test_file(rel_parts, p.name)
                if (is_manifest or (is_src and (include_tests or not is_test))) and len(
                    rel_parts
                ) <= TREE_MAX_DEPTH:
                    tree_candidates.append(rel)

                if is_src:
                    if not include_tests and is_test:
                        continue
                    glob_match = (
                        _matches_any_glob(rel, p.name, effective_globs)
                        if effective_globs
                        else False
                    )
                    if preset == "seams":
                        if not (glob_match or _is_seam_file(p, p.name)):
                            continue
                    elif has_glob_filter and not glob_match:
                        continue
                    if suffix == ".py":
                        rec = _extract_python_contract(p, rel)
                    else:
                        rec = _extract_csharp_contract(p, rel)
                    if redact:
                        rec, rcnt = _redact_obj(rec)
                        total_redactions += rcnt
                    contracts.append(rec)

        entry_points = (
            _extract_entry_points(repo_path)
            if repo_path.is_dir()
            else {"scripts": {}, "entry_points": {}}
        )
        if redact:
            entry_points, rcnt = _redact_obj(entry_points)
            total_redactions += rcnt

        app_manifest, am_rcnt = (
            _extract_app_manifest(repo_path, redact=redact) if repo_path.is_dir() else (None, 0)
        )
        total_redactions += am_rcnt

        configs_out: list[dict[str, Any]] = []
        for cfg_path, display_path in repo_configs[idx]:
            if not cfg_path.is_file():
                continue
            raw_cfg = cfg_path.read_text(encoding="utf-8", errors="replace")
            if redact:
                clean_cfg, rcnt = redact_secrets(raw_cfg)
                total_redactions += rcnt
                is_redacted = rcnt > 0
            else:
                clean_cfg = raw_cfg
                is_redacted = False
            configs_out.append(
                {"path": display_path, "content": clean_cfg, "redacted": is_redacted}
            )

        probes_out: list[dict[str, Any]] = []
        if idx == 0 and cli_probes:
            cwd = repo_path if repo_path.is_dir() else Path.cwd()
            for cmd in cli_probes:
                probe_rec, rcnt = _run_cli_probe(cmd, cwd, redact=redact)
                total_redactions += rcnt
                probes_out.append(probe_rec)

        repo_entries.append(
            {
                "name": repo_path.name,
                "path": str(repo_path),
                "git": git_info,
                "build_manifests": sorted(manifests),
                "tree": _build_tree_index(tree_candidates),
                "entry_points": entry_points,
                "app_manifest": app_manifest,
                "configs": configs_out,
                "cli_probes": probes_out,
                "contracts": contracts,
            }
        )

    pack: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at": datetime.now(UTC).isoformat(),
        "byte_budget": max_bytes,
        "actual_bytes": 0,
        "truncated": False,
        "redactions_count": total_redactions,
        "format": fmt,
        "repos": repo_entries,
    }

    _enforce_byte_budget(pack, fmt)

    errors = validate_against_schema(pack, "context_pack")
    if errors:
        raise ValueError(f"Context pack failed schema validation: {'; '.join(errors)}")

    return pack


def export_context_pack(
    repos: list[Path],
    *,
    out_path: Path,
    fmt: ContextPackFormat = "txt",
    include_globs: list[str] | None = None,
    include_tests: bool = False,
    preset: ContextPackPreset = "none",
    config_files: list[Path] | None = None,
    cli_probes: list[str] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    redact: bool = True,
) -> dict[str, Any]:
    """Build, validate, and export a Drive-safe context pack to ``out_path``."""
    target = Path(out_path)
    ext = target.suffix.lower()
    if ext in BANNED_EXPORT_EXTENSIONS:
        raise ValueError(
            f"Refusing to export context pack to '{ext}' ({target.name}): Google Drive classifies "
            f"{ext} as application/octet-stream and breaks out-of-band ingestion. "
            f"Use one of: {', '.join(sorted(ALLOWED_EXPORT_EXTENSIONS))}."
        )
    if ext not in ALLOWED_EXPORT_EXTENSIONS:
        raise ValueError(
            f"Unsupported context pack export extension '{ext}' ({target.name}). "
            f"Allowed extensions: {', '.join(sorted(ALLOWED_EXPORT_EXTENSIONS))}."
        )

    pack = build_context_pack(
        repos,
        include_globs=include_globs,
        include_tests=include_tests,
        preset=preset,
        config_files=config_files,
        cli_probes=cli_probes,
        max_bytes=max_bytes,
        redact=redact,
        fmt=fmt,
    )
    rendered = render_context_pack(pack, fmt)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(target, rendered)
    return pack


__all__ = [
    "ALLOWED_EXPORT_EXTENSIONS",
    "BANNED_EXPORT_EXTENSIONS",
    "DEFAULT_MAX_BYTES",
    "build_context_pack",
    "export_context_pack",
    "redact_secrets",
    "render_context_pack",
]
