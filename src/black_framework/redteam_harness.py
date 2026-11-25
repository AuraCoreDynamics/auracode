#!/usr/bin/env python3
"""BLACK Framework Red-Team & Scoring Verification Harness (v1.0).

Supports two lifecycle modes:
  --phase pre-dispatch  : Validates scoring.json rollup, multi-boundary complexity elevation,
                          tag propagation, OPEN audit_findings, and required adversarial-qa-assessor TG.
  --phase post-delivery : Scans repository test ASTs for non-tautological assertion density (Rule 16)
                          and enforces Test Tier Separation (unit vs mock-free conformance for cross-sovereignty).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

COMPLEXITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
ORDER_TO_COMPLEXITY = {v: k for k, v in COMPLEXITY_ORDER.items()}

TRANSPORT_MOCK_TOKENS = {
    "MockTransport",
    "MagicMock",
    "AsyncMock",
    "respx",
    "httpretty",
}

TAG_TO_PACK = {
    "ui-boundary": "packs/ui-wire-sync.md",
    "web-static": "packs/ui-wire-sync.md",
    "cross-sovereignty": "packs/ui-wire-sync.md",
    "concurrency": "packs/distributed-shared-fs.md",
    "concurrency-shared-state": "packs/distributed-shared-fs.md",
    "shared-network-fs": "packs/distributed-shared-fs.md",
    "file-system-untrusted": "packs/distributed-shared-fs.md",
    "network-risky": "packs/loopback-and-ipc.md",
    "loopback-http-ui": "packs/loopback-and-ipc.md",
    "local-ipc": "packs/loopback-and-ipc.md",
    "windows-userspace": "packs/windows-userspace.md",
    "process-invocation": "packs/windows-userspace.md",
    "packaging": "packs/python-and-polyglot-packaging.md",
    "multi-repo": "packs/python-and-polyglot-packaging.md",
    "new-dependency": "packs/python-and-polyglot-packaging.md",
    "schema-change": "packs/python-and-polyglot-packaging.md",
    "interface-mutation": "packs/python-and-polyglot-packaging.md",
    "financial-math": "packs/financial-and-scientific-math.md",
    "scientific-precision": "packs/financial-and-scientific-math.md",
    "simulation": "packs/financial-and-scientific-math.md",
    "graph-temporal": "packs/graph-and-projection.md",
    "projection-hydration": "packs/graph-and-projection.md",
}


def validate_scoring_document(data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Validate scoring.json rollup, tag propagation, audit_findings, and QA coverage.

    Returns (issues, activated_packs).
    """
    issues: list[str] = []
    overall_str = data.get("overall_complexity", "low")
    if overall_str not in COMPLEXITY_ORDER:
        issues.append(f"[SCORING_SCHEMA] Invalid overall_complexity '{overall_str}'")
        overall_rank = 0
    else:
        overall_rank = COMPLEXITY_ORDER[overall_str]

    tags = set(data.get("tags", []))
    groups = data.get("per_task_group") or data.get("task_groups") or []

    max_group_rank = 0
    boundary_group_count = 0
    all_group_flags: set[str] = set()
    has_adversarial_assessor = False

    for idx, g in enumerate(groups):
        gid = g.get("group_id") or g.get("tg_id") or f"group_{idx}"
        g_comp = g.get("complexity", "low")
        g_rank = COMPLEXITY_ORDER.get(g_comp, 0)
        max_group_rank = max(max_group_rank, g_rank)

        profile = (g.get("recommended_profile") or "").strip().lower()
        if profile == "adversarial-qa-assessor":
            has_adversarial_assessor = True

        g_flags = set(g.get("risk_flags", []))
        all_group_flags.update(g_flags)
        if g_flags & {"cross-sovereignty", "interface-mutation"}:
            boundary_group_count += 1

        # Verify task-to-group rollup
        max_task_rank = 0
        task_flags_union: set[str] = set()
        for t in g.get("per_task", []):
            tid = t.get("task_id", "unknown")
            t_comp = t.get("complexity", "low")
            t_rank = COMPLEXITY_ORDER.get(t_comp, 0)
            max_task_rank = max(max_task_rank, t_rank)
            task_flags_union.update(t.get("risk_flags", []))
            if t_rank > g_rank:
                issues.append(
                    f"[SCORING_ROLLUP] Group '{gid}' complexity '{g_comp}' is lower than its task '{tid}' complexity '{t_comp}'"
                )

        missing_g_flags = task_flags_union - g_flags
        if missing_g_flags:
            issues.append(
                f"[SCORING_TAGS] Group '{gid}' risk_flags omits flags present on its tasks: {sorted(missing_g_flags)}"
            )

    # Check overall_complexity vs max(group.complexity)
    if groups and overall_rank < max_group_rank:
        expected_str = ORDER_TO_COMPLEXITY[max_group_rank]
        issues.append(
            f"[SCORING_ROLLUP] overall_complexity is '{overall_str}' but highest group complexity is '{expected_str}'"
        )

    # Check top-level tags union
    missing_top_tags = all_group_flags - tags
    if missing_top_tags:
        issues.append(
            f"[SCORING_TAGS] Top-level 'tags' omits risk_flags declared in task groups: {sorted(missing_top_tags)}"
        )

    # Check audit_findings for unresolved OPEN items
    audit_findings = data.get("audit_findings", {})
    if isinstance(audit_findings, dict):
        for category, items in audit_findings.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, str):
                    issues.append(f"[AUDIT_FINDING_OPEN] Unresolved {category}: {item}")
                elif isinstance(item, dict) and item.get("status", "OPEN") == "OPEN":
                    fid = item.get("id", category)
                    desc = item.get("description", "")
                    issues.append(
                        f"[AUDIT_FINDING_OPEN] {fid} ({category}) has status=OPEN: {desc}"
                    )

    # Require adversarial-qa-assessor group when complexity is high/critical or adversarial-testing-gap is set
    effective_rank = max(overall_rank, max_group_rank)
    if boundary_group_count >= 2 and effective_rank < 3:
        effective_rank = min(3, effective_rank + 1)

    if (
        (effective_rank >= 2 or "adversarial-testing-gap" in tags)
        and groups
        and not has_adversarial_assessor
    ):
        issues.append(
            "[REDTEAM_MISSING_QA_GROUP] High/Critical delivery requires a dedicated 'adversarial-qa-assessor' Task Group in per_task_group (Rule 16)"
        )

    activated_packs = sorted({TAG_TO_PACK[t] for t in (tags | all_group_flags) if t in TAG_TO_PACK})
    return issues, activated_packs


def _is_tautological_assert(test_expr: ast.AST) -> bool:
    """Return True for trivial assertions like `assert True` or `assert 1 == 1`."""
    if isinstance(test_expr, ast.Constant) and bool(test_expr.value) is True:
        return True
    if (
        isinstance(test_expr, ast.Compare)
        and len(test_expr.ops) == 1
        and isinstance(test_expr.ops[0], ast.Eq)
        and isinstance(test_expr.left, ast.Constant)
        and isinstance(test_expr.comparators[0], ast.Constant)
        and test_expr.left.value == test_expr.comparators[0].value
    ):
        return True
    return False


def analyze_test_suite_ast(
    root: Path,
    require_sovereignty_conformance: bool = False,
    min_assertions: int = 3,
) -> tuple[list[str], dict[str, int]]:
    """Inspect Python & C# test files under root for assertion density and mock-free conformance."""
    issues: list[str] = []
    metrics = {
        "test_files": 0,
        "test_functions": 0,
        "behavioral_assertions": 0,
        "tautological_assertions": 0,
        "unit_mocked_files": 0,
        "conformance_unmocked_files": 0,
        "conformance_mock_violations": 0,
    }

    if not root.exists():
        issues.append(f"[REDTEAM_ROOT_MISSING] Target root does not exist: {root}")
        return issues, metrics

    py_tests = sorted(
        p
        for p in root.rglob("*.py")
        if p.is_file()
        and not any(
            part in {".git", ".venv", "venv", "__pycache__", "build", "dist"} for part in p.parts
        )
        and (
            "tests" in p.relative_to(root).parts
            or "test" in p.relative_to(root).parts
            or p.name.startswith("test_")
            or p.name.endswith("_test.py")
        )
    )
    cs_tests = sorted(
        p
        for p in root.rglob("*Tests.cs")
        if p.is_file() and not any(part in {"bin", "obj", ".git"} for part in p.parts)
    )

    for p in py_tests:
        rel = p.relative_to(root).as_posix()
        text = p.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            issues.append(f"[TEST_SYNTAX_ERROR] {rel}:{exc.lineno} -> {exc.msg}")
            continue

        if p.name == "conftest.py" or p.name == "__init__.py":
            continue

        metrics["test_files"] += 1
        uses_transport_mock = (
            any(tok in text for tok in TRANSPORT_MOCK_TOKENS) or "mock_ipc_client" in text
        )
        is_conformance_tier = (
            "conformance/" in rel.lower()
            or "adversarial/" in rel.lower()
            or p.name.lower().startswith("test_live_")
            or "mark.sovereignty" in text
        )

        if is_conformance_tier:
            if uses_transport_mock:
                metrics["conformance_mock_violations"] += 1
                issues.append(
                    f"[VERIFICATION_THEATER] Conformance/adversarial test file '{rel}' uses in-memory mocks ({sorted(t for t in TRANSPORT_MOCK_TOKENS if t in text)}); cross-sovereignty conformance tests must use live transport"
                )
            else:
                metrics["conformance_unmocked_files"] += 1
        elif uses_transport_mock:
            metrics["unit_mocked_files"] += 1

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
                "test_"
            ):
                metrics["test_functions"] += 1
            elif isinstance(node, ast.Assert):
                if _is_tautological_assert(node.test):
                    metrics["tautological_assertions"] += 1
                    issues.append(
                        f"[TAUTOLOGICAL_ASSERT] {rel}:{node.lineno} -> Trivial tautological assert detected"
                    )
                else:
                    metrics["behavioral_assertions"] += 1
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr in {
                    "raises",
                    "warns",
                    "fail",
                }:
                    metrics["behavioral_assertions"] += 1

    for p in cs_tests:
        metrics["test_files"] += 1
        text = p.read_text(encoding="utf-8", errors="ignore")
        metrics["test_functions"] += len(re.findall(r"\[(?:Fact|Theory)\b", text))
        metrics["behavioral_assertions"] += len(re.findall(r"\bAssert\.\w+|\.Should\(\)", text))
        if "Mock" not in text:
            metrics["conformance_unmocked_files"] += 1

    if metrics["test_files"] == 0:
        issues.append(f"[ZERO_TESTS] Found 0 test files under '{root}'")
    elif metrics["behavioral_assertions"] < min_assertions:
        issues.append(
            f"[LOW_TEST_DENSITY] Found only {metrics['behavioral_assertions']} behavioral assertions (< {min_assertions} minimum threshold, Rule 16)"
        )

    if require_sovereignty_conformance and metrics["conformance_unmocked_files"] == 0:
        issues.append(
            f"[VERIFICATION_THEATER] Delivery is tagged 'cross-sovereignty' but 100% of test files ({metrics['unit_mocked_files']}/{metrics['test_files']}) use MockTransport/MagicMock; at least one zero-mock conformance test suite is required (Rule 11/20)"
        )

    return issues, metrics


def evaluate_delivery(
    scoring_file: Path,
    phase: str = "pre-dispatch",
    root: Path | None = None,
    min_assertions: int = 3,
) -> int:
    if not scoring_file.exists():
        print(f"[RED-TEAM HARNESS] Missing {scoring_file}. Halting.")
        return 1

    try:
        data = json.loads(scoring_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[RED-TEAM HARNESS] Failed to parse {scoring_file.name}: {exc}")
        return 1

    issues, activated_packs = validate_scoring_document(data)
    tags = set(data.get("tags", []))

    if phase == "post-delivery" or root is not None:
        target_root = (root or Path(".")).resolve()
        require_conformance = "cross-sovereignty" in tags
        ast_issues, metrics = analyze_test_suite_ast(
            target_root,
            require_sovereignty_conformance=require_conformance,
            min_assertions=min_assertions,
        )
        issues.extend(ast_issues)
        print(
            f"[RED-TEAM HARNESS] Post-delivery AST scan ({target_root.name}): "
            f"{metrics['test_files']} test files, {metrics['test_functions']} tests, "
            f"{metrics['behavioral_assertions']} behavioral assertions, "
            f"{metrics['conformance_unmocked_files']} unmocked conformance files."
        )
    else:
        print(f"[RED-TEAM HARNESS] Pre-dispatch scoring validation: {scoring_file.name}")
        if activated_packs:
            print(f"[RED-TEAM HARNESS] Activated Domain Rule Packs: {', '.join(activated_packs)}")

    if issues:
        print(f"[RED-TEAM HARNESS] FAILED ({len(issues)} issues):")
        for issue in issues:
            print(f"  - {issue}")
        return 1

    print("[RED-TEAM HARNESS] PASSED.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BLACK Framework Red-Team & Scoring Verifier (v1.0)"
    )
    parser.add_argument(
        "scoring_file",
        nargs="?",
        type=Path,
        default=Path("scoring.json"),
        help="Path to scoring.json",
    )
    parser.add_argument(
        "--phase",
        choices=["pre-dispatch", "post-delivery"],
        default="pre-dispatch",
        help="Verification lifecycle stage",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Target repository root for post-delivery AST test audit",
    )
    parser.add_argument(
        "--min-assertions", type=int, default=3, help="Minimum behavioral assertions required"
    )
    args = parser.parse_args(argv)

    return evaluate_delivery(
        scoring_file=args.scoring_file,
        phase=args.phase,
        root=args.root,
        min_assertions=args.min_assertions,
    )


if __name__ == "__main__":
    sys.exit(main())
