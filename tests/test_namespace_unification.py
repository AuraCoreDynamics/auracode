"""Namespace unification, stdlib-only BLACK invariant, and shim compatibility tests."""

from __future__ import annotations

import ast
import sys
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_auracode_black_stdlib_only_invariant() -> None:
    """Modules under src/auracode/black/ must import only stdlib + auracode.black at top level."""
    black_dir = _repo_root() / "src" / "auracode" / "black"
    assert black_dir.is_dir()

    allowed_stdlib = sys.stdlib_module_names | {"__future__"}
    violations: list[str] = []

    for py_file in sorted(black_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in allowed_stdlib:
                        continue
                    if alias.name == "auracode.black" or alias.name.startswith("auracode.black."):
                        continue
                    violations.append(f"{py_file.name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                mod = node.module or ""
                top = mod.split(".")[0]
                if top in allowed_stdlib:
                    continue
                if mod == "auracode.black" or mod.startswith("auracode.black."):
                    continue
                violations.append(f"{py_file.name}:{node.lineno}: from {mod} import ...")

    assert not violations, (
        f"Top-level third-party imports found in src/auracode/black: {violations}"
    )


def test_auracode_black_package_resources() -> None:
    """Package resource helpers resolve inside auracode.black."""
    import auracode.black as ab

    assert ab.get_package_root().name == "black"
    assert ab.get_registry_path().is_file()
    assert ab.get_schema_path("scoring").is_file()
    assert ab.get_pack_path("windows-userspace").is_file()


def test_black_framework_compat_shims() -> None:
    """Legacy black_framework.* imports resolve identically to auracode.black.*."""
    import auracode.black as ab
    import auracode.black.cli as ab_cli
    import auracode.black.store as ab_store
    import black_framework as bf
    import black_framework.cli as bf_cli
    import black_framework.store as bf_store

    assert bf.get_package_root is ab.get_package_root
    assert bf_cli.main is ab_cli.main
    assert bf_store.BlackStore is ab_store.BlackStore


def test_util_logging_compat_shim() -> None:
    """auracode.util.logging forwards cleanly to auracode.utils.logging."""
    from auracode.util.logging import configure_logging as legacy_fn
    from auracode.utils.logging import configure_logging as canonical_fn

    assert legacy_fn is canonical_fn


def test_ci_deduplication_onto_auracode_black() -> None:
    """auracode.ci.{diagnostics,repair} inherit from auracode.black.{diagnostics,repair_guard}."""
    from auracode.black.diagnostics import DiagnosticExtractor as BlackExtractor
    from auracode.black.repair_guard import RepairGuard
    from auracode.ci.diagnostics import DiagnosticExtractor as CiExtractor
    from auracode.ci.repair import RepairEngine

    assert issubclass(CiExtractor, BlackExtractor)
    assert issubclass(RepairEngine, RepairGuard)

    entries = CiExtractor().extract("src/foo.py:12:1: F401 'os' imported but unused")
    assert len(entries) == 1
    assert entries[0].rule_id == "F401"
