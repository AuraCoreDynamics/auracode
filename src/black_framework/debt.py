"""Deterministic Phase N+1 Debt Harvester (AST stubs, TODOs, deviations, bypasses)."""

from __future__ import annotations

import ast
import io
import json
import tokenize
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.preflight_audit import TODO_RE, discover_source_files
from black_framework.store import BlackStore, _atomic_write_text

_CONSTANT_SUCCESS_REPR = {True, None}
_STDLIB_NOOP_HOOKS = {"log_message"}


def _is_four_condition_behavioral_stub(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Detect Phase 1+ non-abstract methods returning constant trivial values with zero I/O or calls."""
    decorator_names = {
        (d.id if isinstance(d, ast.Name) else d.attr if isinstance(d, ast.Attribute) else "")
        for d in node.decorator_list
    }
    if (
        "abstractmethod" in decorator_names
        or node.name.startswith("_")
        or node.name in _STDLIB_NOOP_HOOKS
    ):
        return False

    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]

    if len(body) != 1:
        return False

    stmt = body[0]
    if isinstance(stmt, ast.Return):
        val = stmt.value
        if val is None:
            return True
        if isinstance(val, ast.Constant) and val.value in _CONSTANT_SUCCESS_REPR:
            return True
        if isinstance(val, ast.Dict) and len(val.keys) == 1:
            k0, v0 = val.keys[0], val.values[0]
            if (
                isinstance(k0, ast.Constant)
                and k0.value == "ok"
                and isinstance(v0, ast.Constant)
                and v0.value is True
            ):
                return True
    return False


def _scan_repo_debt(repo_path: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    repo = repo_path.resolve()
    for src in discover_source_files(repo):
        rel = src.relative_to(repo).as_posix()
        text = src.read_text(encoding="utf-8", errors="ignore")
        if src.suffix.lower() == ".py":
            try:
                tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
            except tokenize.TokenError:
                tokens = []
            for tok in tokens:
                if tok.type == tokenize.COMMENT and TODO_RE.search(tok.string):
                    findings.append(
                        {
                            "kind": "todo_fixme",
                            "severity": "medium",
                            "file": rel,
                            "line": tok.start[0],
                            "detail": tok.string.strip()[:160],
                        }
                    )
            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    if _is_four_condition_behavioral_stub(node):
                        findings.append(
                            {
                                "kind": "behavioral-stub",
                                "severity": "high",
                                "file": rel,
                                "line": node.lineno,
                                "detail": f"Public function '{node.name}' returns constant trivial result with zero work",
                            }
                        )
        else:
            for lineno, line in enumerate(text.splitlines(), 1):
                if TODO_RE.search(line):
                    findings.append(
                        {
                            "kind": "todo_fixme",
                            "severity": "medium",
                            "file": rel,
                            "line": lineno,
                            "detail": line.strip()[:160],
                        }
                    )
    return findings


def harvest_debt(
    repo_paths: list[Path | str],
    *,
    effort_id: str | None = None,
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Scan repositories + effort execution records and emit structured debt.md + JSON."""
    store = BlackStore(black_home)
    ast_findings: list[dict[str, Any]] = []
    for rp in repo_paths:
        ast_findings.extend(_scan_repo_debt(Path(rp)))

    er_deviations: list[dict[str, Any]] = []
    open_exceptions: list[dict[str, Any]] = []
    effort_dir: Path | None = None

    if effort_id:
        with store._connect(write=False) as conn:
            eff = store._get_effort_row(conn, effort_id)
            effort_dir = Path(eff["effort_dir"])
            open_exceptions = [
                dict(r)
                for r in conn.execute(
                    "SELECT report_id, tg_id, trigger, state FROM design_exceptions WHERE effort_id = ? AND state = 'HALTED'",
                    (effort_id,),
                ).fetchall()
            ]
        records_dir = effort_dir / "records"
        if records_dir.is_dir():
            for er_file in sorted(records_dir.glob("*.er.json")):
                try:
                    data = json.loads(er_file.read_text(encoding="utf-8"))
                    for dev in data.get("deviations", []):
                        er_deviations.append(
                            {
                                "task_group_id": data.get("task_group_id"),
                                "class": dev.get("class"),
                                "description": dev.get("description"),
                            }
                        )
                except (json.JSONDecodeError, OSError):
                    pass

    bypass_file = store.home / "audit" / "bypass.jsonl"
    bypass_count = 0
    if bypass_file.is_file():
        resolved_repos = {str(Path(r).resolve()) for r in repo_paths}
        for ln in bypass_file.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
                if not resolved_repos or rec.get("repo") in resolved_repos:
                    bypass_count += 1
            except (json.JSONDecodeError, ValueError):
                pass

    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "effort_id": effort_id,
        "ast_findings": ast_findings,
        "er_deviations": er_deviations,
        "open_exceptions": open_exceptions,
        "hook_bypass_count": bypass_count,
    }

    if effort_dir is not None:
        lines = [
            f"# Debt Harvest — {effort_id}",
            f"- Generated: {report['generated_at']}",
            f"- AST Findings: {len(ast_findings)}",
            f"- ExecutionRecord Deviations: {len(er_deviations)}",
            f"- Open Design Exceptions: {len(open_exceptions)}",
            f"- Pre-Push Hook Bypasses Recorded: {bypass_count}",
            "",
            "## AST Findings",
        ]
        if not ast_findings:
            lines.append("- None.")
        for item in ast_findings:
            lines.append(
                f"- [{item['severity'].upper()}] `{item['file']}:{item['line']}` ({item['kind']}): {item['detail']}"
            )
        lines.append("\n## Execution Deviations")
        if not er_deviations:
            lines.append("- None.")
        for d in er_deviations:
            lines.append(f"- `{d['task_group_id']}` ({d['class']}): {d['description']}")

        debt_path = effort_dir / "debt.md"
        _atomic_write_text(debt_path, "\n".join(lines) + "\n")
        report["saved_to"] = str(debt_path)

        with store._connect(write=True) as conn:
            store._append_event(
                conn,
                effort_id,
                "phase_n_plus_1.debt_harvested",
                "debt-harvester",
                {"ast_findings": len(ast_findings), "deviations": len(er_deviations)},
            )

    return report
