#!/usr/bin/env python3
"""BLACK Framework Automated Polyglot Pre-Flight, AST Security & Rule 12/17 Verifier (v1.1)."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import io
import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path
from typing import Any

SOURCE_EXTENSIONS = {
    ".py",
    ".cs",
    ".js",
    ".ts",
    ".html",
    ".css",
    ".ps1",
    ".bat",
    ".sh",
    ".yml",
    ".yaml",
    ".csproj",
}
EXCLUDED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "build",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "bin",
    "obj",
    "fixtures",
    "wire_vectors",
    ".bootstrapped_python",
    ".sprout",
    "app_data",
    ".agents",
    "dist_test",
}

TODO_RE = re.compile(r"\b(TODO|FIXME)\b")
CDN_RE = re.compile(
    r"""(?:<script[^>]+src=["']https?://|<link[^>]+href=["']https?://|@import\s+["']https?://)""",
    re.IGNORECASE,
)
FETCH_ROUTE_RE = re.compile(
    r"""fetch\(\s*[`"'](\/(?:api|cell)\/[^`"'\s?$]+)[`"']""",
)
HARDCODED_URL_RE = re.compile(
    r"""https?://(?:localhost|127\.0\.0\.1)(?::(\d+))?\b""",
    re.IGNORECASE,
)
ANTI_GAMING_PATTERNS = [
    (
        re.compile(r"#\s*(?:ruff:\s*)?noqa\b", re.IGNORECASE),
        "Unauthorized '# noqa' lint suppression (Rule 5)",
    ),
    (
        re.compile(r"#\s*type:\s*ignore\b(?!\[)", re.IGNORECASE),
        "Bare '# type: ignore' without specific error code (Rule 5)",
    ),
    (re.compile(r"\[SuppressMessage\b"), "Unauthorized C# '[SuppressMessage]' attribute (Rule 5)"),
    (
        re.compile(r"#pragma\s+warning\s+disable\b", re.IGNORECASE),
        "Unauthorized C# '#pragma warning disable' suppression (Rule 5)",
    ),
    (
        re.compile(r"<WarningsNotAsErrors>", re.IGNORECASE),
        "Unauthorized MSBuild '<WarningsNotAsErrors>' suppression (Rule 5)",
    ),
    (
        re.compile(r"<TreatWarningsAsErrors>\s*false\s*</TreatWarningsAsErrors>", re.IGNORECASE),
        "Disabled TreatWarningsAsErrors in project file (Rule 5)",
    ),
    (
        re.compile(r"@pytest\.mark\.(?:skip|xfail)\b"),
        "Unapproved '@pytest.mark.skip/xfail' decorator (Rule 12/17)",
    ),
    (re.compile(r"\bpytest\.skip\s*\("), "Unapproved 'pytest.skip()' call (Rule 12/17)"),
    (re.compile(r"@unittest\.skip\b"), "Unapproved '@unittest.skip' decorator (Rule 12/17)"),
    (
        re.compile(r"\[(?:Fact|Theory)\s*\(\s*Skip\s*="),
        "Unapproved xUnit Skip attribute (Rule 12/17)",
    ),
]


def is_test_path(rel_path: str) -> bool:
    """Return True if a relative POSIX path belongs to a test suite."""
    parts = Path(rel_path).parts
    if not parts:
        return False
    if parts[0] in ("tests", "test") or any(
        p in ("tests", "test") or p.endswith(".Tests") for p in parts
    ):
        return True
    name = Path(rel_path).name
    return name.startswith("test_") or name.endswith("_test.py") or name.endswith("Tests.cs")


_TRIVY_USES_RE = re.compile(r"uses:\s*aquasecurity/trivy-action@([^\s#]+)")
_KNOWN_SIBLING_IMPORTS = {
    "auragrid": "auragrid",
    "auragrid_api": "auragrid-api",
    "aurasprout": "aurasprout",
    "auraseed": "auraseed",
    "aurarouter": "aurarouter",
    "auracode": "auracode",
    "black_framework": "auracode",
}
_PEP508_NAME_RE = re.compile(
    r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(?:>=|==|~=|>)?\s*([0-9]+\.[0-9]+(?:\.[0-9]+)?)?"
)


def check_ci_workflow_hygiene(root: Path) -> list[str]:
    """Validate GitHub Actions workflows for known invalid action refs (e.g., trivy-action tags)."""
    issues: list[str] = []
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return issues
    for wf in sorted(wf_dir.glob("*.yml")) + sorted(wf_dir.glob("*.yaml")):
        rel = wf.relative_to(root).as_posix()
        try:
            text = wf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            m = _TRIVY_USES_RE.search(line)
            if m:
                ref = m.group(1).strip()
                # aquasecurity/trivy-action releases are v-prefixed (e.g. v0.28.0, v0.36.0; only 0.35.0 omitted v)
                if re.match(r"^0\.\d+\.\d+$", ref) and ref != "0.35.0":
                    issues.append(
                        f"[CI_ACTION_INVALID_REF] {rel}:{lineno} uses invalid tag "
                        f"'aquasecurity/trivy-action@{ref}' (missing 'v' prefix; use 'v{ref}' or 'v0.36.0')"
                    )
    return issues


def _collect_workflow_installed_pkgs(root: Path) -> str:
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return ""
    chunks: list[str] = []
    for wf in sorted(wf_dir.glob("*.yml")) + sorted(wf_dir.glob("*.yaml")):
        try:
            chunks.append(wf.read_text(encoding="utf-8", errors="ignore").lower())
        except OSError:
            continue
    return "\n".join(chunks)


def check_python_test_isolation_deps(root: Path) -> list[str]:
    """Catch unguarded cross-repo imports in tests/ and un-resolvable sibling bounds."""
    issues: list[str] = []
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return issues

    try:
        import tomllib

        parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, Exception):
        return issues

    project = parsed.get("project", {}) if isinstance(parsed, dict) else {}
    own_name = str(project.get("name", "")).strip().lower().replace("_", "-")
    declared_pkgs: set[str] = {own_name} if own_name else set()
    dep_specs: list[tuple[str, str]] = []

    raw_deps = list(project.get("dependencies", []) or [])
    opt_deps = project.get("optional-dependencies", {}) or {}
    if isinstance(opt_deps, dict):
        for grp in opt_deps.values():
            if isinstance(grp, list):
                raw_deps.extend(grp)

    for spec in raw_deps:
        m = _PEP508_NAME_RE.match(str(spec))
        if m:
            pkg_norm = m.group(1).lower().replace("_", "-")
            declared_pkgs.add(pkg_norm)
            if m.group(2):
                dep_specs.append((pkg_norm, m.group(2)))

    # Local importable modules inside this repo
    local_mods: set[str] = set()
    for base in (root / "src", root):
        if base.is_dir():
            for d in base.iterdir():
                if d.is_dir() and (d / "__init__.py").is_file():
                    local_mods.add(d.name)

    wf_text = _collect_workflow_installed_pkgs(root)

    # 1. Check sibling lower bounds vs workflow git installs
    sibling_root = root.parent
    for pkg_norm, min_ver in dep_specs:
        sib_pyproject = sibling_root / pkg_norm / "pyproject.toml"
        if sib_pyproject.is_file():
            try:
                import tomllib

                sib_ver = str(
                    tomllib.loads(sib_pyproject.read_text(encoding="utf-8"))
                    .get("project", {})
                    .get("version", "")
                ).strip()
            except (OSError, Exception):
                sib_ver = ""
            if sib_ver and min_ver == sib_ver and wf_text and pkg_norm not in wf_text:
                issues.append(
                    f"[WARNING][CI_SIBLING_DEP_BOUND] pyproject.toml requires '{pkg_norm}>={min_ver}' "
                    f"matching local sibling v{sib_ver}; ensure {pkg_norm} v{sib_ver} is published to PyPI "
                    f"or installed from git in .github/workflows/ci.yml"
                )

    # 2. Check top-level module-scope imports in tests/ for undeclared AuraCore siblings
    tests_dir = root / "tests"
    if not tests_dir.is_dir() or not wf_text:
        return issues

    for py_test in sorted(tests_dir.rglob("*.py")):
        try:
            source = py_test.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        if "importorskip" in source:
            continue
        rel = py_test.relative_to(root).as_posix()
        for node in tree.body:
            imported_tops: list[str] = []
            if isinstance(node, ast.Import):
                imported_tops.extend(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_tops.append(node.module.split(".", 1)[0])
            for top in imported_tops:
                if top in local_mods:
                    continue
                dist_name = _KNOWN_SIBLING_IMPORTS.get(top)
                if not dist_name:
                    continue
                if dist_name in declared_pkgs or dist_name in wf_text or top in wf_text:
                    continue
                issues.append(
                    f"[CI_UNDECLARED_CROSS_REPO_IMPORT] {rel}:{node.lineno} imports sibling module "
                    f"'{top}' at module scope without declaring '{dist_name}' in pyproject.toml, "
                    f"installing it in CI workflows, or guarding with pytest.importorskip('{top}')"
                )
    return issues


def discover_source_files(root: Path) -> list[Path]:
    """Auto-discover polyglot source files across both src/ and flat-layout repositories."""
    files: list[Path] = []
    if not root.exists():
        return files
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel_parts):
            continue
        rel_posix = p.relative_to(root).as_posix()
        if is_test_path(rel_posix):
            continue
        if p.suffix.lower() in SOURCE_EXTENSIONS or p.name == "pyproject.toml":
            files.append(p)
    return files


def discover_test_files(root: Path) -> list[Path]:
    """Discover all test files under root for Rule 12/17 SHA-256 locking and AST inspection."""
    test_files: list[Path] = []
    if not root.exists():
        return test_files
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in EXCLUDED_DIRS for part in rel_parts):
            continue
        rel_posix = p.relative_to(root).as_posix()
        if is_test_path(rel_posix) and p.suffix.lower() in {".py", ".cs", ".js", ".ts", ".json"}:
            test_files.append(p)
    return test_files


def _is_exempt_loopback(rel_posix: str, allow_globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel_posix, g) for g in allow_globs)


class PythonPreflightVisitor(ast.NodeVisitor):
    """AST visitor enforcing stub detection, semantic loopback rules, and security/portability gates."""

    def __init__(
        self, rel_path: str, source_lines: list[str], phase: int, allow_loopback: bool
    ) -> None:
        self.rel_path = rel_path
        self.source_lines = source_lines
        self.phase = phase
        self.allow_loopback = allow_loopback
        self.issues: list[str] = []
        self._exported_symbols: list[tuple[str, int]] = []
        self._in_abstract_or_protocol_class = False
        self._posix_guard_depth = 0
        self._is_production = not is_test_path(rel_path)
        self._has_logger = any("logging.getLogger" in ln for ln in source_lines)

    @staticmethod
    def _classify_os_guard(test: ast.expr) -> tuple[bool, bool]:
        """Return (is_os_guard, body_is_posix_only) for OS platform conditionals."""
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
            left = test.left
            op = test.ops[0]
            right = test.comparators[0]
            is_os_name = (
                isinstance(left, ast.Attribute)
                and isinstance(left.value, ast.Name)
                and left.value.id == "os"
                and left.attr == "name"
                and isinstance(right, ast.Constant)
                and right.value == "nt"
            )
            is_sys_platform = (
                isinstance(left, ast.Attribute)
                and isinstance(left.value, ast.Name)
                and left.value.id == "sys"
                and left.attr == "platform"
                and isinstance(right, ast.Constant)
                and right.value == "win32"
            )
            if is_os_name or is_sys_platform:
                if isinstance(op, ast.NotEq):
                    return True, True
                if isinstance(op, ast.Eq):
                    return True, False
        if (
            isinstance(test, ast.UnaryOp)
            and isinstance(test.op, ast.Not)
            and isinstance(test.operand, ast.Call)
            and isinstance(test.operand.func, ast.Attribute)
            and test.operand.func.attr == "startswith"
            and test.operand.args
            and isinstance(test.operand.args[0], ast.Constant)
            and str(test.operand.args[0].value).lower() == "win"
        ):
            return True, True
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            for val in test.values:
                is_guard, posix_body = PythonPreflightVisitor._classify_os_guard(val)
                if is_guard and posix_body:
                    return True, True
        return False, False

    def visit_If(self, node: ast.If) -> None:
        is_guard, body_is_posix = self._classify_os_guard(node.test)
        if not is_guard:
            self.generic_visit(node)
            return
        self.visit(node.test)
        if body_is_posix:
            self._posix_guard_depth += 1
            for stmt in node.body:
                self.visit(stmt)
            self._posix_guard_depth -= 1
            for stmt in node.orelse:
                self.visit(stmt)
        else:
            for stmt in node.body:
                self.visit(stmt)
            self._posix_guard_depth += 1
            for stmt in node.orelse:
                self.visit(stmt)
            self._posix_guard_depth -= 1

    def visit_Assign(self, node: ast.Assign) -> None:
        """Track __all__ public API exports for PublicExportCheck (RFL-API-001)."""
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "__all__":
                if isinstance(node.value, ast.List | ast.Tuple | ast.Set):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            self._exported_symbols.append((elt.value, node.lineno))
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        prev = self._in_abstract_or_protocol_class
        base_names = {
            (b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "")
            for b in node.bases
        }
        if base_names & {"ABC", "Protocol"} or node.name.endswith(
            ("Protocol", "Interface", "Base")
        ):
            self._in_abstract_or_protocol_class = True

        # AST Reflection: Missing logger on state-mutating class
        if self._is_production and not self._has_logger:
            has_state_mutation = False
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    for child in ast.walk(item):
                        if isinstance(child, ast.Attribute) and isinstance(child.ctx, ast.Store):
                            if child.attr in ("state", "status", "_state", "_status"):
                                has_state_mutation = True
                                break
            if has_state_mutation:
                self.issues.append(
                    f"[WARNING][MISSING_LOGGER] {self.rel_path}:{node.lineno} -> Class '{node.name}' has state-mutating methods but file has no 'logging.getLogger'"
                )

        # AST Reflection: Dataclass enum/datetime serialization & string enum checks
        is_dataclass = any(
            (isinstance(dec, ast.Name) and dec.id == "dataclass")
            or (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Name)
                and dec.func.id == "dataclass"
            )
            for dec in node.decorator_list
        )
        if self._is_production and is_dataclass:
            has_enum_or_datetime = False
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and item.annotation:
                    ann_dump = ast.dump(item.annotation)
                    if any(
                        t in ann_dump
                        for t in ("datetime", "Enum", "Status", "Mode", "Strategy", "State")
                    ):
                        has_enum_or_datetime = True
                    # String enum candidate check
                    if isinstance(item.target, ast.Name) and item.target.id in (
                        "status",
                        "strategy",
                        "mode",
                        "state",
                    ):
                        is_str = (
                            isinstance(item.annotation, ast.Name) and item.annotation.id == "str"
                        ) or (
                            isinstance(item.annotation, ast.Constant)
                            and item.annotation.value == "str"
                        )
                        if is_str:
                            self.issues.append(
                                f"[WARNING][STRING_ENUM_CANDIDATE] {self.rel_path}:{item.lineno} -> Dataclass field '{item.target.id}' in '{node.name}' is typed as 'str'; prefer a discrete str Enum"
                            )

            if has_enum_or_datetime:
                to_dict_fn = next(
                    (
                        m
                        for m in node.body
                        if isinstance(m, ast.FunctionDef) and m.name == "to_dict"
                    ),
                    None,
                )
                if to_dict_fn is not None:
                    src_seg = "\n".join(
                        self.source_lines[
                            to_dict_fn.lineno - 1 : (to_dict_fn.end_lineno or to_dict_fn.lineno)
                        ]
                    )
                    if "asdict(self)" in src_seg and not any(
                        k in src_seg for k in (".value", ".isoformat()", "isinstance")
                    ):
                        self.issues.append(
                            f"[WARNING][UNSERIALIZED_DATACLASS] {self.rel_path}:{to_dict_fn.lineno} -> Class '{node.name}' to_dict() calls raw asdict() without converting enum/datetime fields"
                        )

        self.generic_visit(node)
        self._in_abstract_or_protocol_class = prev

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_function(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_function(node)
        self.generic_visit(node)

    def _check_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        decorator_names = {
            (d.id if isinstance(d, ast.Name) else d.attr if isinstance(d, ast.Attribute) else "")
            for d in node.decorator_list
        }
        is_abstract = "abstractmethod" in decorator_names or self._in_abstract_or_protocol_class
        body = list(node.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]

        if self.phase >= 1 and not is_abstract and not node.name.startswith("_"):
            if len(body) == 1:
                stmt = body[0]
                if isinstance(stmt, ast.Pass):
                    self.issues.append(
                        f"[AST_STUB] {self.rel_path}:{node.lineno} -> Public function '{node.name}' is a bare 'pass' stub"
                    )
                elif (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and stmt.value.value is Ellipsis
                ):
                    self.issues.append(
                        f"[AST_STUB] {self.rel_path}:{node.lineno} -> Public function '{node.name}' is a bare '...' stub without @abstractmethod"
                    )
                elif isinstance(stmt, ast.Raise):
                    exc = stmt.exc
                    exc_name = (
                        exc.func.id
                        if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name)
                        else (exc.id if isinstance(exc, ast.Name) else "")
                    )
                    if exc_name == "NotImplementedError":
                        self.issues.append(
                            f"[AST_STUB] {self.rel_path}:{node.lineno} -> Non-abstract function '{node.name}' raises NotImplementedError in Phase {self.phase}"
                        )

        # Zero-Yield Streaming Check: methods named stream_* or returning Iterator/Generator must yield
        is_stream_name = node.name.startswith("stream_") or node.name.endswith("_stream")
        returns_none = isinstance(node.returns, ast.Constant) and node.returns.value is None
        returns_gen = isinstance(node.returns, ast.Name) and node.returns.id in (
            "Iterator",
            "AsyncIterator",
            "Generator",
            "AsyncGenerator",
        )
        if (
            ((is_stream_name and not returns_none) or returns_gen)
            and not is_abstract
            and self.phase >= 1
        ):
            has_yield = any(
                isinstance(child, ast.Yield | ast.YieldFrom) for child in ast.walk(node)
            )
            if not has_yield:
                self.issues.append(
                    f"[ZERO_YIELD_STREAMING] {self.rel_path}:{node.lineno} -> Streaming function '{node.name}' has 0 yield expressions"
                )

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        """Active De-Stubbing Gate & AST Reflection: Bare except & silent degraded stubbing."""
        if self._is_production and self.phase >= 1:
            is_bare = node.type is None
            is_broad = isinstance(node.type, ast.Name) and node.type.id == "Exception"

            if is_bare or is_broad:
                has_reraise = False
                has_logging = False
                silent_success = False

                for child in ast.walk(node):
                    if isinstance(child, ast.Raise):
                        has_reraise = True
                    if isinstance(child, ast.Call):
                        fn = child.func
                        if isinstance(fn, ast.Attribute) and fn.attr in (
                            "exception",
                            "error",
                            "warning",
                            "info",
                            "debug",
                        ):
                            has_logging = True
                    if isinstance(child, ast.Return) and isinstance(child.value, ast.Dict):
                        for k in child.value.keys:
                            if isinstance(k, ast.Constant) and k.value in ("status", "success"):
                                silent_success = True

                if silent_success and not has_reraise and not has_logging:
                    self.issues.append(
                        f"[SILENT_DEGRADED_STUB] {self.rel_path}:{node.lineno} -> Broad except handler silently returns success dictionary without logging or re-raise"
                    )
                elif not has_reraise and not has_logging:
                    label = "bare except:" if is_bare else "except Exception:"
                    self.issues.append(
                        f"[WARNING][BARE_EXCEPT] {self.rel_path}:{node.lineno} -> Broad '{label}' without re-raise or logging"
                    )

        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        """Active De-Stubbing Gate: Mock and canned data scan in production files."""
        if self._is_production and self.phase >= 1 and isinstance(node.value, ast.Dict):
            key_values = {
                k.value: v
                for k, v in zip(node.value.keys, node.value.values)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
            # Synthetic coordinates check (lat/long mock returns)
            if "latitude" in key_values and "longitude" in key_values:
                lat = self._extract_numeric_val(key_values["latitude"])
                lon = self._extract_numeric_val(key_values["longitude"])
                if lat is not None and lon is not None:
                    self.issues.append(
                        f"[MOCK_DATA_IN_PRODUCTION] {self.rel_path}:{node.lineno} -> Production method returns hardcoded synthetic geospatial coordinates"
                    )
            # Generic mock data key check
            for k in key_values:
                if k.startswith(("mock_", "synthetic_", "fake_")) or k in (
                    "canned_response",
                    "dummy_payload",
                ):
                    self.issues.append(
                        f"[MOCK_DATA_IN_PRODUCTION] {self.rel_path}:{node.lineno} -> Production method returns hardcoded '{k}' canned mock payload"
                    )
        self.generic_visit(node)

    @staticmethod
    def _extract_numeric_val(node: ast.expr) -> int | float | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
            if isinstance(node.operand, ast.Constant) and isinstance(
                node.operand.value, int | float
            ):
                return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
        return None

    def visit_Call(self, node: ast.Call) -> None:
        func_name = ""
        owner_name = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
            if isinstance(node.func.value, ast.Name):
                owner_name = node.func.value.id

        # 1. Tar-Slip / Zip-Slip checks
        if func_name == "extractall":
            kw_names = {kw.arg for kw in node.keywords if kw.arg}
            if "filter" not in kw_names:
                self.issues.append(
                    f"[SECURITY] {self.rel_path}:{node.lineno} -> Unfiltered '.extractall()' call (Tar-Slip/Zip-Slip hazard; use filter='data' or member-by-member path & symlink mode 0o120000 validation)"
                )

        # 2. Subprocess shell=True check
        if owner_name == "subprocess" or func_name in {
            "Popen",
            "run",
            "call",
            "check_call",
            "check_output",
        }:
            for kw in node.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    self.issues.append(
                        f"[SECURITY] {self.rel_path}:{node.lineno} -> subprocess invoked with shell=True (Section V violation)"
                    )

        # 3. Unsafe deserialization / code execution sinks
        if owner_name == "yaml" and func_name == "load":
            kw_names = {kw.arg for kw in node.keywords if kw.arg}
            if "Loader" not in kw_names:
                self.issues.append(
                    f"[SECURITY] {self.rel_path}:{node.lineno} -> Unsafe yaml.load() without Loader (use yaml.safe_load)"
                )
        if owner_name == "pickle" and func_name in {"load", "loads"}:
            self.issues.append(
                f"[SECURITY] {self.rel_path}:{node.lineno} -> Unsafe pickle.{func_name}() deserialization"
            )
        if func_name in {"eval", "exec"} and not owner_name:
            self.issues.append(
                f"[SECURITY] {self.rel_path}:{node.lineno} -> Dynamic '{func_name}()' execution sink"
            )

        # 4. Windows portability: private _winapi.CreateJunction or unprivileged os.symlink
        if owner_name == "_winapi" and func_name == "CreateJunction":
            self.issues.append(
                f"[PORTABILITY] {self.rel_path}:{node.lineno} -> Private CPython '_winapi.CreateJunction' used; use active_version.json pointer or stdlib 'cmd /c mklink /J'"
            )
        if (
            (owner_name == "os" and func_name == "symlink") or func_name == "symlink_to"
        ) and self._posix_guard_depth == 0:
            self.issues.append(
                f"[PORTABILITY] {self.rel_path}:{node.lineno} -> '{func_name}' fails on non-admin Windows (WinError 1314); use active_version.json pointer or NTFS junction ('cmd /c mklink /J')"
            )

        self.generic_visit(node)


def scan_python_file(path: Path, rel_posix: str, phase: int, allow_loopback: bool) -> list[str]:
    issues: list[str] = []
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()

    # 1. AST analysis
    try:
        tree = ast.parse(text, filename=rel_posix)
        visitor = PythonPreflightVisitor(
            rel_posix, lines, phase=phase, allow_loopback=allow_loopback
        )
        visitor.visit(tree)
        issues.extend(visitor.issues)

        # Verify PublicExportCheck (RFL-API-001): verify __all__ symbols exist
        if visitor._exported_symbols:
            defined_symbols: set[str] = set()
            for item in tree.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    defined_symbols.add(item.name)
                elif isinstance(item, ast.Assign):
                    for tgt in item.targets:
                        if isinstance(tgt, ast.Name):
                            defined_symbols.add(tgt.id)
                elif isinstance(item, ast.Import | ast.ImportFrom):
                    for alias in item.names:
                        defined_symbols.add(alias.asname or alias.name.split(".")[-1])
            for sym, lineno in visitor._exported_symbols:
                if sym not in defined_symbols:
                    issues.append(
                        f"[RFL-API-001] {rel_posix}:{lineno} -> '__all__' exports '{sym}', which is not defined or imported in module"
                    )
    except SyntaxError as exc:
        issues.append(f"[SYNTAX_ERROR] {rel_posix}:{exc.lineno} -> {exc.msg}")
        return issues

    # 2. Lexer-aware token scan (ignores docstrings & comments for loopback checks!)
    docstring_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_node = node.body[0]
                for ln in range(doc_node.lineno, (doc_node.end_lineno or doc_node.lineno) + 1):
                    docstring_lines.add(ln)

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except tokenize.TokenError:
        tokens = []

    cors_flagged_lines: set[int] = set()
    for tok in tokens:
        lineno = tok.start[0]
        if tok.type == tokenize.COMMENT:
            if TODO_RE.search(tok.string):
                issues.append(
                    f"[BANNED] {rel_posix}:{lineno} -> Unresolved TODO/FIXME marker in comment"
                )
            for pat, desc in ANTI_GAMING_PATTERNS:
                if pat.search(tok.string):
                    issues.append(f"[ANTI_GAMING] {rel_posix}:{lineno} -> {desc}")
        elif tok.type == tokenize.STRING and lineno not in docstring_lines:
            val = tok.string.strip("\"'`")
            line_text = lines[lineno - 1] if 1 <= lineno <= len(lines) else ""
            _cors_hdr = "Access-Control-Allow-" + "Origin"
            _wildcard_host = ".".join(["0", "0", "0", "0"])
            if _cors_hdr in line_text and "*" in line_text and lineno not in cors_flagged_lines:
                cors_flagged_lines.add(lineno)
                issues.append(
                    f"[SECURITY] {rel_posix}:{lineno} -> Wildcard CORS '{_cors_hdr}: *' is prohibited"
                )
            if val == _wildcard_host:
                issues.append(
                    f"[SECURITY] {rel_posix}:{lineno} -> Unintended '{_wildcard_host}' wildcard network bind"
                )
            if not allow_loopback:
                # Flag hardcoded client URLs with fixed ports or bare loopback unless ephemeral bind (, 0) or Host allowlist
                m_url = HARDCODED_URL_RE.search(val)
                if m_url:
                    port_str = m_url.group(1)
                    if port_str != "0" and "{" not in line_text:
                        issues.append(
                            f"[BANNED] {rel_posix}:{lineno} -> Hardcoded loopback client URL '{m_url.group(0)}'"
                        )
                elif val in ("localhost", "127.0.0.1"):
                    # Allow ephemeral bind ('127.0.0.1', 0) and Host header validation
                    is_ephemeral_bind = bool(
                        re.search(r"""['"](?:127\.0\.0\.1|localhost)['"]\s*,\s*0\b""", line_text)
                    )
                    is_host_check = any(
                        k in line_text.lower() for k in ("host", "origin", "allow", "valid")
                    )
                    if not (is_ephemeral_bind or is_host_check):
                        issues.append(
                            f"[BANNED] {rel_posix}:{lineno} -> Hardcoded '{val}' literal without ephemeral port 0 or Host allowlist"
                        )

    # 3. Check for unescaped </script> in HTML generator files
    if "json.dumps" in text and "<script" in text and "</" not in text and "<\\/" not in text:
        issues.append(
            f"[UI_XSS] {rel_posix}:1 -> Embeds json.dumps() into <script> without escaping '</script>' ('<\\/')"
        )

    return issues


def scan_non_python_file(path: Path, rel_posix: str, allow_loopback: bool) -> list[str]:
    issues: list[str] = []
    text = path.read_text(encoding="utf-8", errors="ignore")
    for lineno, line in enumerate(text.splitlines(), 1):
        if TODO_RE.search(line):
            issues.append(f"[BANNED] {rel_posix}:{lineno} -> Unresolved TODO/FIXME marker")
        for pat, desc in ANTI_GAMING_PATTERNS:
            if pat.search(line):
                issues.append(f"[ANTI_GAMING] {rel_posix}:{lineno} -> {desc}")
        if path.suffix.lower() in {".html", ".js", ".ts", ".css"}:
            if CDN_RE.search(line):
                issues.append(
                    f"[UI_CDN] {rel_posix}:{lineno} -> External HTTP(S) CDN asset prohibited (ui-wire-sync pack)"
                )
        if not allow_loopback and path.suffix.lower() in {".cs", ".js", ".ts"}:
            stripped = line.strip()
            if (
                not stripped.startswith("//")
                and not stripped.startswith("/*")
                and not stripped.startswith("*")
            ):
                m_url = HARDCODED_URL_RE.search(line)
                if m_url and m_url.group(1) != "0" and "{" not in line:
                    issues.append(
                        f"[BANNED] {rel_posix}:{lineno} -> Hardcoded loopback URL '{m_url.group(0)}'"
                    )
    return issues


def verify_ui_against_openapi(
    root: Path, files: list[Path], openapi_override: Path | None = None
) -> list[str]:
    """Verify frontend JS/HTML fetch() routes against openapi/*.json if both UI and OpenAPI files exist."""
    issues: list[str] = []
    ui_files = [p for p in files if p.suffix.lower() in {".html", ".js", ".ts"}]
    if not ui_files:
        return issues

    openapi_files: list[Path] = []
    if openapi_override and openapi_override.exists():
        openapi_files.append(openapi_override)
    else:
        openapi_files.extend(sorted(root.rglob("*openapi*.json")))

    if not openapi_files:
        return issues

    known_paths: set[str] = set()
    for oa in openapi_files:
        try:
            data = json.loads(oa.read_text(encoding="utf-8"))
            for route in data.get("paths", {}).keys():
                known_paths.add(route)
        except (json.JSONDecodeError, OSError) as exc:
            issues.append(f"[OPENAPI_INVALID] {oa.name} -> Failed to parse JSON: {exc}")

    if not known_paths:
        return issues

    # Normalize parameterized OpenAPI paths (/api/v1/apps/{app_id} -> regex)
    route_patterns = [
        re.compile("^" + re.sub(r"\{[^}]+\}", r"[^/]+", re.escape(r)) + "$") for r in known_paths
    ]

    for ui in ui_files:
        rel_posix = ui.relative_to(root).as_posix()
        text = ui.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in FETCH_ROUTE_RE.finditer(line):
                fetched_route = m.group(1).rstrip("/") or "/"
                if "${" in fetched_route:
                    # Convert JS template param ${...} to dummy segment for matching
                    fetched_route = re.sub(r"\$\{[^}]+\}", "param", fetched_route)
                if not any(pat.match(fetched_route) for pat in route_patterns):
                    issues.append(
                        f"[UI_OPENAPI_MISMATCH] {rel_posix}:{lineno} -> Frontend route '{m.group(1)}' not defined in OpenAPI paths"
                    )
    return issues


def compute_test_lock_manifest(root: Path) -> dict[str, Any]:
    """Compute SHA-256 hashes of all test files under root for Orchestrator-owned Rule 12/17 locking."""
    test_files = discover_test_files(root)
    file_hashes: dict[str, str] = {}
    total_test_funcs = 0
    total_skips = 0

    for tf in test_files:
        rel = tf.relative_to(root).as_posix()
        txt = tf.read_text(encoding="utf-8", errors="ignore")
        digest = hashlib.sha256(tf.read_bytes()).hexdigest()
        file_hashes[rel] = digest

        if tf.suffix.lower() == ".py":
            try:
                tree = ast.parse(txt, filename=rel)
                for node in ast.walk(tree):
                    if isinstance(
                        node, ast.FunctionDef | ast.AsyncFunctionDef
                    ) and node.name.startswith("test_"):
                        total_test_funcs += 1
                    elif isinstance(node, ast.Attribute) and node.attr in {"skip", "xfail"}:
                        total_skips += 1
            except (SyntaxError, OSError):
                pass
        elif tf.suffix.lower() == ".cs":
            total_test_funcs += len(re.findall(r"\[(?:Fact|Theory)\b", txt))
            total_skips += len(re.findall(r"Skip\s*=", txt))

    head_sha = None
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        head_sha = res.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        head_sha = None

    return {
        "schema_version": "2.4",
        "root": str(root),
        "git_head_sha": head_sha,
        "test_file_count": len(file_hashes),
        "baseline_test_count": total_test_funcs,
        "baseline_skip_count": total_skips,
        "files": file_hashes,
    }


def verify_test_locks(
    root: Path,
    lock_manifest_path: Path,
    baseline_ref: str | None = None,
    allowed_write_globs: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Verify Rule 12/17 test immutability against a SHA-256 lock manifest."""
    issues = check_test_immutability(
        root=Path(root).resolve(),
        baseline_ref=baseline_ref,
        lock_manifest_path=Path(lock_manifest_path).resolve(),
        allowed_write_globs=allowed_write_globs,
    )
    return (len(issues) == 0), issues


def check_test_immutability(
    root: Path,
    baseline_ref: str | None = None,
    lock_manifest_path: Path | None = None,
    allowed_write_globs: list[str] | None = None,
) -> list[str]:
    """Rule 12/17 & Layer-2 Write-Mask verification (Fail-Closed!)."""
    issues: list[str] = []

    # 1. Verify cryptographic SHA-256 lock manifest if provided
    if lock_manifest_path is not None:
        if not lock_manifest_path.exists():
            issues.append(
                f"[TEST_LOCK_ERROR] Specified lock manifest does not exist: {lock_manifest_path}"
            )
            return issues
        try:
            lock_data = json.loads(lock_manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            issues.append(
                f"[TEST_LOCK_ERROR] Failed to parse lock manifest {lock_manifest_path}: {exc}"
            )
            return issues

        locked_files: dict[str, str] = lock_data.get("files", {})
        current_manifest = compute_test_lock_manifest(root)
        current_files = current_manifest["files"]

        def _is_permitted_test_write(rel_path: str) -> bool:
            return bool(
                allowed_write_globs
                and any(fnmatch.fnmatch(rel_path, g) for g in allowed_write_globs)
            )

        for rel_path, expected_hash in locked_files.items():
            actual_hash = current_files.get(rel_path)
            if actual_hash is None and not _is_permitted_test_write(rel_path):
                issues.append(f"[TEST_TAMPERING] Locked test file deleted: {rel_path}")
            elif actual_hash != expected_hash and not _is_permitted_test_write(rel_path):
                issues.append(
                    f"[TEST_TAMPERING] Locked test file modified (SHA-256 mismatch): {rel_path}"
                )
        for rel_path in current_files:
            if rel_path not in locked_files and not _is_permitted_test_write(rel_path):
                issues.append(
                    f"[TEST_TAMPERING] Unauthorized new test file added while tests locked: {rel_path}"
                )

        # Gap #7: Test Coverage Conservation Gate
        baseline_test_count = lock_data.get("baseline_test_count")
        if baseline_test_count is not None:
            curr_count = current_manifest.get("baseline_test_count", 0)
            if curr_count < baseline_test_count:
                issues.append(
                    f"[TEST_CONSERVATION_VIOLATION] Baseline test count dropped from {baseline_test_count} to {curr_count} (Rule 12/17 test conservation)"
                )
        baseline_skips = lock_data.get("baseline_skip_count")
        if baseline_skips is not None:
            curr_skips = current_manifest.get("baseline_skip_count", 0)
            if curr_skips > baseline_skips:
                issues.append(
                    f"[TEST_CONSERVATION_VIOLATION] Skipped tests increased from {baseline_skips} to {curr_skips} without Architect waiver"
                )

        if not baseline_ref and lock_data.get("git_head_sha"):
            baseline_ref = lock_data["git_head_sha"]

    # 2. Fail-closed git status / diff check
    try:
        git_check = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        if git_check.stdout.strip().lower() != "true":
            raise RuntimeError("Not inside a git work tree")
    except (subprocess.SubprocessError, OSError, RuntimeError):
        if lock_manifest_path is None:
            issues.append(
                f"[TEST_LOCK_ERROR] Target '{root}' is not a git repository (missing .git) and no --verify-lock manifest was provided (Rule 12/17 fail-closed)"
            )
        return issues

    touched_paths: set[str] = set()
    diff_cmds = [
        ["git", "diff", "--name-only"],
        ["git", "diff", "--cached", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    if baseline_ref:
        diff_cmds.append(["git", "diff", "--name-only", f"{baseline_ref}..HEAD"])

    for cmd in diff_cmds:
        res = subprocess.run(
            cmd, cwd=str(root), capture_output=True, text=True, timeout=15, check=False
        )
        if res.returncode != 0 and baseline_ref and f"{baseline_ref}..HEAD" in cmd:
            issues.append(f"[TEST_LOCK_ERROR] Invalid or missing git baseline ref '{baseline_ref}'")
            continue
        for line in res.stdout.splitlines():
            clean = line.strip().replace("\\", "/")
            if clean:
                touched_paths.add(clean)

    for rel in sorted(touched_paths):
        if is_test_path(rel):
            permitted = bool(
                allowed_write_globs and any(fnmatch.fnmatch(rel, g) for g in allowed_write_globs)
            )
            if not permitted:
                msg = f"[TEST_TAMPERING] Locked test file modified/added in git: {rel}"
                if msg not in issues:
                    issues.append(msg)
        if allowed_write_globs:
            if not any(fnmatch.fnmatch(rel, g) for g in allowed_write_globs):
                issues.append(
                    f"[WRITE_MASK_VIOLATION] Modified file '{rel}' is outside allowed write-mask {allowed_write_globs}"
                )

    return issues


def run_preflight(
    root: Path,
    phase: int = 1,
    remediation_mode: bool = False,
    baseline_ref: str | None = None,
    lock_tests_out: Path | None = None,
    verify_lock_in: Path | None = None,
    allow_loopback_globs: list[str] | None = None,
    allowed_write_globs: list[str] | None = None,
    openapi_path: Path | None = None,
    *,
    changed_files_only: bool = False,
    verbose: bool = True,
) -> tuple[int, list[str], int]:
    """Execute the full preflight gate and return (exit_code, issues, scanned_file_count)."""
    root = root.resolve()
    allow_globs = allow_loopback_globs or []

    if lock_tests_out is not None:
        manifest = compute_test_lock_manifest(root)
        lock_tests_out.parent.mkdir(parents=True, exist_ok=True)
        lock_tests_out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if verbose:
            print(f"LOCKED {manifest['test_file_count']} test files -> {lock_tests_out}")
        return 0, [], manifest["test_file_count"]

    files = discover_source_files(root)
    issues: list[str] = []

    if not files:
        issues.append(f"[ZERO_FILES] Scanned 0 source files under '{root}' (fail-closed gate)")
        return 1, issues, 0

    scan_files = files
    if changed_files_only and baseline_ref:
        changed_rel: set[str] = set()
        git_cmds = [
            ["git", "diff", "--name-only", f"{baseline_ref}..HEAD"],
            ["git", "diff", "--name-only"],
            ["git", "diff", "--cached", "--name-only"],
            ["git", "ls-files", "--others", "--exclude-standard"],
        ]
        diff_ok = False
        for gcmd in git_cmds:
            res = subprocess.run(
                gcmd, cwd=str(root), capture_output=True, text=True, timeout=15, check=False
            )
            if res.returncode == 0:
                if ".." in gcmd[-1]:
                    diff_ok = True
                for line in res.stdout.splitlines():
                    if line.strip():
                        changed_rel.add(line.strip().replace("\\", "/"))
        if diff_ok:
            scan_files = [f for f in files if f.relative_to(root).as_posix() in changed_rel]

    for f in scan_files:
        rel_posix = f.relative_to(root).as_posix()
        allow_lb = _is_exempt_loopback(rel_posix, allow_globs)
        if f.suffix.lower() == ".py":
            issues.extend(scan_python_file(f, rel_posix, phase=phase, allow_loopback=allow_lb))
        else:
            issues.extend(scan_non_python_file(f, rel_posix, allow_loopback=allow_lb))

    issues.extend(verify_ui_against_openapi(root, scan_files, openapi_override=openapi_path))
    issues.extend(check_ci_workflow_hygiene(root))
    issues.extend(check_python_test_isolation_deps(root))

    # Circular Dependency Check (RFL-DEP-001)
    if any(f.suffix == ".py" for f in files):
        from black_framework.graph import build_codebase_graph

        try:
            g = build_codebase_graph(root)
            cycles = g.detect_cycles()
            for cycle in cycles:
                if any(node.startswith("mod:") for node in cycle):
                    issues.append(
                        f"[RFL-DEP-001] Circular module import cycle detected: {' -> '.join(cycle)}"
                    )
        except (OSError, SyntaxError, ValueError):
            pass

    if remediation_mode or verify_lock_in is not None or allowed_write_globs:
        issues.extend(
            check_test_immutability(
                root,
                baseline_ref=baseline_ref,
                lock_manifest_path=verify_lock_in,
                allowed_write_globs=allowed_write_globs,
            )
        )

    errors = [i for i in issues if not i.startswith("[WARNING]")]
    return (1 if errors else 0), issues, len(files)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BLACK Framework Polyglot Preflight & Rule 12/17 Verifier (v1.1)"
    )
    parser.add_argument(
        "--root", type=Path, default=Path("."), help="Target repository root directory"
    )
    parser.add_argument(
        "--phase",
        type=int,
        default=1,
        help="Execution phase (0 = Contract Lockdown, 1+ = Execution)",
    )
    parser.add_argument(
        "--remediation-mode", action="store_true", help="Enforce Rule 12/17 test immutability"
    )
    parser.add_argument(
        "--baseline-ref",
        type=str,
        default=None,
        help="Git baseline commit/tag for Rule 12/17 diffing",
    )
    parser.add_argument(
        "--lock-tests",
        type=Path,
        default=None,
        help="Write SHA-256 test lock manifest to this path and exit",
    )
    parser.add_argument(
        "--verify-lock",
        type=Path,
        default=None,
        help="Verify tests against an Orchestrator SHA-256 lock manifest",
    )
    parser.add_argument(
        "--allow-loopback-in",
        type=str,
        default="",
        help="Comma-separated path globs exempted for host loopback listeners",
    )
    parser.add_argument(
        "--allowed-write-globs",
        type=str,
        default="",
        help="Comma-separated path globs permitted by the active profile write-mask",
    )
    parser.add_argument(
        "--openapi",
        type=Path,
        default=None,
        help="Explicit OpenAPI JSON file for UI route verification",
    )
    parser.add_argument(
        "--strict-reflection",
        action="store_true",
        help="Treat reflection warnings as blocking gate errors",
    )
    args = parser.parse_args(argv)

    allow_lb = [g.strip() for g in args.allow_loopback_in.split(",") if g.strip()]
    write_globs = [g.strip() for g in args.allowed_write_globs.split(",") if g.strip()]

    code, issues, count = run_preflight(
        root=args.root,
        phase=args.phase,
        remediation_mode=args.remediation_mode,
        baseline_ref=args.baseline_ref,
        lock_tests_out=args.lock_tests,
        verify_lock_in=args.verify_lock,
        allow_loopback_globs=allow_lb,
        allowed_write_globs=write_globs if write_globs else None,
        openapi_path=args.openapi,
    )
    if args.lock_tests is not None:
        return code

    errors = [i for i in issues if not i.startswith("[WARNING]")]
    warnings = [i for i in issues if i.startswith("[WARNING]")]

    if args.strict_reflection and warnings:
        errors.extend(warnings)

    print(f"Scanned {count} source files in {args.root.resolve()}")
    if warnings and not errors:
        print(f"BLACK PREFLIGHT ({len(warnings)} reflection warnings):")
        for w in warnings[:10]:
            print(f"  ~ {w}")
        if len(warnings) > 10:
            print(f"  ... and {len(warnings) - 10} more reflection warnings")

    if errors:
        print(f"BLACK GATE FAILED ({len(errors)} blocking errors):")
        for i in errors:
            print(f"  - {i}")
        return 1

    print("BLACK GATE PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
