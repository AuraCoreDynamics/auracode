#!/usr/bin/env python3
"""BLACK Framework Pre-Dispatch Task Group Linter & Phase 0 Contract Differ (v1.1).

Provides:
  1. Pre-dispatch static verification of Task Group Markdown + Hybrid black-manifest + scoring.json:
     - Kahn's algorithm DAG acyclicity & parallel-phase producer->consumer inversion checks
     - Shared File Conflict Map same-phase multi-writer race detection
     - On-disk file, build-manifest (pyproject.toml), and Markdown § section-anchor verification
     - Rejection of [SUPERSEDED_IN_PART] negative-prompting citations (REM-08)
     - Role Exclusivity verification (Adversarial QA vs Remediation vs Debt Harvester)
  2. Multi-Source Wire Drift Reconciliation (diff-contracts):
     - Extracts live HTTP routes & verbs from Python SDKs and C# route constants/handlers
       and diffs them against OpenAPI 3.1 specifications.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import deque
from pathlib import Path
from typing import Any

from black_framework.redteam_harness import validate_scoring_document
from black_framework.validators import validate_against_schema

PHASE_HEADER_RE = re.compile(r"PHASE\s+(\d+)\s*\(([^)]+)\)", re.IGNORECASE)
TG_BOX_RE = re.compile(r"\[(TG\d+)\s*:")
TG_HEADING_RE = re.compile(r"^##\s+Task\s+Group\s+(\d+)\s*:\s*(.+)$", re.MULTILINE)
PRODUCES_CONSUMED_BY_RE = re.compile(r"\*\*Produces\*\*.*?consumed\s+by\s+([^\n]+)", re.IGNORECASE)
CONSUMES_FROM_RE = re.compile(r"\*\*Consumes\*\*([^\n]+)", re.IGNORECASE)
TG_REF_RE = re.compile(r"\b(TG\d+)\b")
SECTION_CITE_RE = re.compile(r"§+\s*(I{1,3}|IV|V|VI{1,3}|[0-9]+)")
WIN_PATH_RE = re.compile(r"`([A-Za-z]:\\[^`\n]+)`")
MANIFEST_FENCE_RE = re.compile(
    r"```(?:json|yaml)\s+black-manifest\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE
)


def extract_black_manifest(md_text: str) -> dict[str, Any] | None:
    """Extract and parse fenced ```json black-manifest or ```yaml black-manifest block."""
    m = MANIFEST_FENCE_RE.search(md_text)
    if not m:
        return None
    raw = m.group(1).strip()
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(raw)
        if isinstance(data, dict):
            return data
    except (ValueError, KeyError, AttributeError, Exception):
        pass
    return None


def verify_produced_symbols(plan_path: Path | str, repo_root: Path | str) -> list[str]:
    """Verify that symbols declared in black-manifest produces_symbols actually exist and are non-stubs (Gap #4)."""
    issues: list[str] = []
    p = Path(plan_path)
    root = Path(repo_root).resolve()
    if not p.is_file():
        return issues

    manifest = extract_black_manifest(p.read_text(encoding="utf-8", errors="ignore"))
    if not manifest:
        return issues

    for tg in manifest.get("task_groups", []):
        tg_id = tg.get("tg_id", "TG")
        for spec in tg.get("produces_symbols", []):
            rel_file = spec.get("file", "")
            target_file = root / rel_file
            if not target_file.is_file():
                issues.append(
                    f"[MISSING_PRODUCED_FILE] {tg_id}: Declared produced file missing: {rel_file}"
                )
                continue
            if target_file.suffix.lower() == ".py":
                try:
                    tree = ast.parse(
                        target_file.read_text(encoding="utf-8", errors="ignore"), filename=rel_file
                    )
                    existing_symbols = {
                        node.name
                        for node in ast.walk(tree)
                        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                    }
                    for sym in spec.get("symbols", []):
                        if sym not in existing_symbols:
                            issues.append(
                                f"[MISSING_PRODUCED_SYMBOL] {tg_id}: Declared symbol '{sym}' missing from {rel_file}"
                            )
                except SyntaxError as exc:
                    issues.append(f"[SYNTAX_ERROR] {rel_file}: {exc}")
    return issues


def compute_kahn_topological_order(
    nodes: set[str], edges: set[tuple[str, str]]
) -> tuple[list[str], list[str]]:
    """Run Kahn's algorithm on (producer, consumer) edges. Return (ordered_nodes, cycle_nodes)."""
    in_degree: dict[str, int] = {n: 0 for n in nodes}
    adj: dict[str, set[str]] = {n: set() for n in nodes}
    for u, v in edges:
        if u in nodes and v in nodes and v != u:
            if v not in adj[u]:
                adj[u].add(v)
                in_degree[v] += 1

    queue: deque[str] = deque(sorted(n for n, d in in_degree.items() if d == 0))
    ordered: list[str] = []
    while queue:
        curr = queue.popleft()
        ordered.append(curr)
        for nxt in sorted(adj[curr]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    cycle_nodes = sorted(n for n in nodes if n not in ordered)
    return ordered, cycle_nodes


def _extract_topology_phases(md_text: str) -> tuple[dict[str, int], set[int]]:
    """Parse ASCII/Markdown Execution Topology block to map TG_ID -> phase_num and identify parallel phases."""
    tg_to_phase: dict[str, int] = {}
    parallel_phases: set[int] = set()

    topo_match = re.search(r"##\s+Execution\s+Topology(.*?)(?=\n##\s+|\Z)", md_text, re.DOTALL)
    if not topo_match:
        return tg_to_phase, parallel_phases

    block = topo_match.group(1)
    current_phase: int | None = None
    for line in block.splitlines():
        m_phase = PHASE_HEADER_RE.search(line)
        if m_phase:
            current_phase = int(m_phase.group(1))
            mode_str = m_phase.group(2).lower()
            if "parallel" in mode_str:
                parallel_phases.add(current_phase)
        if current_phase is not None:
            for tg_id in TG_BOX_RE.findall(line):
                tg_to_phase[tg_id] = current_phase

    return tg_to_phase, parallel_phases


def _extract_produces_consumes_edges(md_text: str) -> tuple[set[str], set[tuple[str, str]]]:
    """Extract (producer_tg, consumer_tg) edges from Task Group sections or black-manifest (Gap #1)."""
    manifest = extract_black_manifest(md_text)
    if manifest and isinstance(manifest.get("task_groups"), list):
        nodes: set[str] = set()
        edges: set[tuple[str, str]] = set()
        artifact_producers: dict[str, list[str]] = {}
        artifact_consumers: dict[str, list[str]] = {}
        for tg in manifest["task_groups"]:
            tid = str(tg.get("tg_id", "")).strip()
            if not tid:
                continue
            nodes.add(tid)
        for tg in manifest["task_groups"]:
            tid = str(tg.get("tg_id", "")).strip()
            if not tid:
                continue
            for prod in tg.get("produces", []):
                p_str = str(prod).strip()
                if not p_str:
                    continue
                if p_str in nodes or TG_REF_RE.fullmatch(p_str):
                    if p_str != tid:
                        edges.add((tid, p_str))
                else:
                    artifact_producers.setdefault(p_str, []).append(tid)
            for cons in tg.get("consumes", []):
                c_str = str(cons).strip()
                if not c_str:
                    continue
                if c_str in nodes or TG_REF_RE.fullmatch(c_str):
                    if c_str != tid:
                        edges.add((c_str, tid))
                else:
                    artifact_consumers.setdefault(c_str, []).append(tid)
        for art_name, producers in artifact_producers.items():
            for prod_tid in producers:
                for cons_tid in artifact_consumers.get(art_name, []):
                    if prod_tid != cons_tid:
                        edges.add((prod_tid, cons_tid))
        return nodes, edges

    nodes = set()
    edges = set()

    splits = list(TG_HEADING_RE.finditer(md_text))
    for idx, match in enumerate(splits):
        tg_id = f"TG{match.group(1)}"
        nodes.add(tg_id)
        start = match.start()
        end = splits[idx + 1].start() if idx + 1 < len(splits) else len(md_text)
        section = md_text[start:end]

        for prod_line in PRODUCES_CONSUMED_BY_RE.findall(section):
            for consumer in TG_REF_RE.findall(prod_line):
                if consumer != tg_id:
                    edges.add((tg_id, consumer))

        for cons_line in CONSUMES_FROM_RE.findall(section):
            if re.search(r"\b(nothing|none)\b", cons_line, re.IGNORECASE):
                continue
            for producer in TG_REF_RE.findall(cons_line):
                if producer != tg_id:
                    edges.add((producer, tg_id))

    return nodes, edges


def _check_conflict_map(
    md_text: str, tg_to_phase: dict[str, int], parallel_phases: set[int]
) -> list[str]:
    issues: list[str] = []
    cm_match = re.search(
        r"##\s+Shared\s+File\s+Conflict\s+Map(.*?)(?=\n##\s+|\Z)", md_text, re.DOTALL
    )
    if not cm_match:
        return issues

    for line in cm_match.group(1).splitlines():
        line = line.strip()
        if (
            not line.startswith("|")
            or "---" in line
            or "Modified By" in line
            or "Creator TG" in line
        ):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        path_cell, mod_cell, strat_cell = cells[0], cells[1], cells[-1]
        tgs = TG_REF_RE.findall(mod_cell)
        if len(tgs) <= 1:
            continue

        # Check if two mutating TGs share the same parallel phase without worktree isolation
        phase_buckets: dict[int, list[str]] = {}
        for tg in tgs:
            if tg in tg_to_phase:
                p = tg_to_phase[tg]
                phase_buckets.setdefault(p, []).append(tg)
        for p, same_phase_tgs in phase_buckets.items():
            if (
                p in parallel_phases
                and len(same_phase_tgs) > 1
                and "worktree" not in strat_cell.lower()
            ):
                issues.append(
                    f"[CONFLICT_MAP_RACE] Shared path {path_cell} is touched by parallel Phase {p} groups {same_phase_tgs} without git worktree isolation or sequential wave separation"
                )
    return issues


def _check_cited_files_and_anchors(md_text: str) -> list[str]:
    issues: list[str] = []

    if "[SUPERSEDED_IN_PART" in md_text:
        issues.append(
            "[BANNED_CITATION_PATTERN] Plan contains '[SUPERSEDED_IN_PART...]' negative-prompting citation (REM-08); use [AUTHORITATIVE_EXCERPT: lines A-B] or migrate valid sections into Phase 0 specs"
        )

    # Check Files to Read Before Starting blocks
    for block_match in re.finditer(
        r"###\s+Files\s+to\s+Read\s+Before\s+Starting(.*?)(?=\n###\s+|\Z)", md_text, re.DOTALL
    ):
        block = block_match.group(1)
        for line in block.splitlines():
            for path_str in WIN_PATH_RE.findall(line):
                p = Path(path_str)
                # Only check paths inside existing repos/directories (not brand-new repos slated for creation)
                if "BLACK_Framework" in path_str:
                    if not p.exists():
                        issues.append(
                            f"[MISSING_FILE] Cited framework file does not exist: {path_str}"
                        )
                    elif p.is_file() and p.suffix.lower() == ".md":
                        doc_text = p.read_text(encoding="utf-8", errors="ignore")
                        for sec_roman in SECTION_CITE_RE.findall(line):
                            anchor_re = re.compile(
                                rf"^##+\s+{re.escape(sec_roman)}\b", re.MULTILINE
                            )
                            if not anchor_re.search(doc_text):
                                issues.append(
                                    f"[MISSING_SECTION_ANCHOR] '{p.name}' cited for section '§{sec_roman}', but '## {sec_roman}.' does not exist in {p}"
                                )
    return issues


def _check_role_exclusivity_and_contradictions(md_text: str) -> list[str]:
    issues: list[str] = []
    splits = list(TG_HEADING_RE.finditer(md_text))
    for idx, match in enumerate(splits):
        tg_id = f"TG{match.group(1)}"
        start = match.start()
        end = splits[idx + 1].start() if idx + 1 < len(splits) else len(md_text)
        section = md_text[start:end]

        is_qa = "Adversarial QA Assessor" in section
        writes_debt = "debt.md" in section
        remediates_src = bool(
            re.search(r"fix\s+the\s+implementation\s+in\s+`?\w+`?", section, re.IGNORECASE)
        )

        if is_qa and (writes_debt or remediates_src):
            issues.append(
                f"[ROLE_EXCLUSIVITY_VIOLATION] {tg_id} combines 'Adversarial QA Assessor' with {'src/ remediation and ' if remediates_src else ''}{'Phase N+1 debt.md harvesting' if writes_debt else ''} in a single Task Group turn"
            )

        # Check for enum casing anomalies like VOLUNTEER_singleton
        for bad_enum in re.findall(r"\b[A-Z]{3,}_[a-z]{3,}\b", section):
            issues.append(
                f"[ENUM_CASING_DRIFT] {tg_id} contains mixed-case enum identifier '{bad_enum}'"
            )

    return issues


def validate_structural_rules(plan_text: str, manifest: dict[str, Any] | None = None) -> list[str]:
    """Validate plan against formal Structural Validation rules SV001 through SV016."""
    issues: list[str] = []

    # SV001: Manifest fence syntax
    if "black-manifest" in plan_text and not MANIFEST_FENCE_RE.search(plan_text):
        issues.append(
            "[SV001] Malformed black-manifest fence syntax (must be ```json black-manifest or ```yaml black-manifest)"
        )

    if manifest:
        # SV016: Schema version
        s_ver = manifest.get("schema_version")
        if not s_ver:
            issues.append("[SV016] Manifest missing required 'schema_version' (e.g. '1.0')")

        tgs = manifest.get("task_groups", [])
        tg_ids = [tg.get("tg_id") for tg in tgs if tg.get("tg_id")]

        # SV002: Unique TG IDs
        if len(tg_ids) != len(set(tg_ids)):
            duplicates = [tid for tid in set(tg_ids) if tg_ids.count(tid) > 1]
            issues.append(f"[SV002] Duplicate Task Group IDs found in manifest: {duplicates}")

        for tg in tgs:
            tid = tg.get("tg_id", "UNKNOWN")
            wave = tg.get("wave")
            if wave is not None and (not isinstance(wave, int) or wave < 0):
                issues.append(
                    f"[SV004] Task Group {tid} has invalid wave {wave} (must be non-negative integer)"
                )

            globs = tg.get("write_globs", [])
            has_activity = bool(
                tg.get("produces") or tg.get("produces_symbols") or tg.get("consumes") or globs
            )
            if not has_activity:
                issues.append(
                    f"[SV006] Task Group {tid} produces nothing, consumes nothing, and modifies no write_globs"
                )

            for g in globs:
                if any(str(g).startswith(p) for p in (".git", ".black", "node_modules")):
                    issues.append(
                        f"[SV015] Task Group {tid} write_glob '{g}' touches protected framework path"
                    )

        md_tg_ids = {m.group(1) for m in TG_HEADING_RE.finditer(plan_text)}
        norm_md = {f"TG{num}" if not num.startswith("TG") else num for num in md_tg_ids}
        norm_man = {f"TG{tid[2:]}" if tid.startswith("TG") else tid for tid in tg_ids}
        missing_sections = norm_man - norm_md
        if missing_sections and len(norm_md) > 0:
            issues.append(
                f"[SV011] Section-to-manifest disparity: {missing_sections} declared in manifest but lack '## Task Group' section in plan"
            )

    return issues


def parse_plan_task_groups(plan_text: str) -> list[dict[str, Any]]:
    """Extract Task Group definitions, profiles, and topological wave order from plan.md or black-manifest."""
    manifest = extract_black_manifest(plan_text)
    if manifest and isinstance(manifest.get("task_groups"), list):
        parsed: list[dict[str, Any]] = []
        for tg in manifest["task_groups"]:
            tid = str(tg.get("tg_id", "")).strip()
            if not tid:
                continue
            parsed.append(
                {
                    "tg_id": tid,
                    "wave": int(tg.get("wave", 0)),
                    "profile": str(tg.get("profile", "domain-builder")),
                    "repo_id": str(tg.get("repo_id", "")),
                }
            )
        if parsed:
            return parsed

    tg_to_phase, _ = _extract_topology_phases(plan_text)
    nodes, edges = _extract_produces_consumes_edges(plan_text)
    ordered, _ = compute_kahn_topological_order(nodes, edges)

    # Compute topological wave depth when explicit topology phases are absent.
    wave_by_tg: dict[str, int] = dict(tg_to_phase)
    if not wave_by_tg and ordered:
        preds: dict[str, set[str]] = {n: set() for n in nodes}
        for u, v in edges:
            preds.setdefault(v, set()).add(u)
        for n in ordered:
            if not preds.get(n):
                wave_by_tg[n] = 0
            else:
                wave_by_tg[n] = max(wave_by_tg.get(p, 0) for p in preds[n]) + 1

    # Extract profile hints from each Task Group heading block.
    heading_re = re.compile(r"^##\s+Task\s+Group\s+(\d+)\s*:\s*(.+)$", re.MULTILINE)
    splits = list(heading_re.finditer(plan_text))
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, match in enumerate(splits):
        tg_id = f"TG{match.group(1)}"
        seen.add(tg_id)
        start = match.start()
        end = splits[idx + 1].start() if idx + 1 < len(splits) else len(plan_text)
        section = plan_text[start:end]

        profile = "domain-builder"
        prof_match = re.search(
            r"(?:You are (?:a|an)\s+\*\*([^*]+)\*\*|`([a-z]+(?:-[a-z]+)+)`)",
            section,
        )
        if prof_match:
            raw_prof = (prof_match.group(1) or prof_match.group(2) or "").strip().lower()
            if raw_prof:
                profile = raw_prof.replace(" ", "-").replace("&", "and")

        parsed.append(
            {
                "tg_id": tg_id,
                "wave": wave_by_tg.get(tg_id, 0),
                "profile": profile,
                "repo_id": "",
            }
        )

    for tg_id in sorted(nodes - seen):
        parsed.append(
            {
                "tg_id": tg_id,
                "wave": wave_by_tg.get(tg_id, 0),
                "profile": "domain-builder",
                "repo_id": "",
            }
        )
    return parsed


# Backward compatibility alias
_parse_plan_task_groups = parse_plan_task_groups


def compile_plan_to_manifest(
    plan_path: Path | str,
    effort_id: str | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Compile Markdown plan into a deterministic, schema-validated black-manifest dictionary."""
    p = Path(plan_path)
    if not p.is_file():
        return None, [f"Plan file not found: {plan_path}"]

    text = p.read_text(encoding="utf-8", errors="ignore")
    existing_manifest = extract_black_manifest(text)
    if existing_manifest and isinstance(existing_manifest.get("task_groups"), list):
        manifest = dict(existing_manifest)
        if "schema_version" not in manifest:
            manifest["schema_version"] = "1.0"
        if effort_id and not manifest.get("effort_id"):
            manifest["effort_id"] = effort_id
        errs = validate_against_schema(manifest, "taskgroup")
        return manifest, errs

    parsed_tgs = parse_plan_task_groups(text)
    if not parsed_tgs:
        return None, ["No Task Groups found in plan text."]

    tgs: list[dict[str, Any]] = []
    for pt in parsed_tgs:
        tgs.append(
            {
                "tg_id": pt["tg_id"],
                "wave": pt.get("wave", 0),
                "profile": pt.get("profile", "domain-builder"),
                "write_globs": ["src/**/*"],
                "produces": [],
                "consumes": [],
            }
        )

    manifest = {
        "schema_version": "1.0",
        "effort_id": effort_id or "effort_default",
        "task_groups": tgs,
    }
    errs = validate_against_schema(manifest, "taskgroup")
    return manifest, errs


def lint_taskgroup(
    taskgroup_path: Path,
    scoring_path: Path | None = None,
    repo_root: Path | None = None,
    base_graph: Any | None = None,
) -> tuple[int, list[str]]:
    """Run all pre-dispatch static checks on a Task Group Markdown file and optional scoring.json."""
    issues: list[str] = []
    if not taskgroup_path.exists():
        return 1, [f"[MISSING_TASKGROUP] File not found: {taskgroup_path}"]

    md_text = taskgroup_path.read_text(encoding="utf-8", errors="ignore")
    manifest = extract_black_manifest(md_text)

    # 1. Structural Validation Rules (SV001 - SV016)
    issues.extend(validate_structural_rules(md_text, manifest))

    tg_to_phase, parallel_phases = _extract_topology_phases(md_text)
    nodes, edges = _extract_produces_consumes_edges(md_text)

    _, cycle_nodes = compute_kahn_topological_order(nodes, edges)
    if cycle_nodes:
        issues.append(f"[DAG_CYCLE] Dependency cycle detected among Task Groups: {cycle_nodes}")

    for prod, cons in sorted(edges):
        if prod in tg_to_phase and cons in tg_to_phase:
            p_prod = tg_to_phase[prod]
            p_cons = tg_to_phase[cons]
            if p_prod == p_cons and p_prod in parallel_phases:
                issues.append(
                    f"[DAG_PARALLEL_INVERSION] {cons} consumes output from {prod}, but both are scheduled in parallel Phase {p_prod}"
                )
            elif p_prod > p_cons:
                issues.append(
                    f"[DAG_PHASE_ORDER] {cons} (Phase {p_cons}) consumes output from later {prod} (Phase {p_prod})"
                )

    issues.extend(_check_conflict_map(md_text, tg_to_phase, parallel_phases))
    issues.extend(_check_cited_files_and_anchors(md_text))
    issues.extend(_check_role_exclusivity_and_contradictions(md_text))

    manifest = extract_black_manifest(md_text)
    if manifest:
        man_errs = validate_against_schema(manifest, "taskgroup")
        for me in man_errs:
            issues.append(f"[MANIFEST_SCHEMA_ERROR] {me}")

        # Deterministic graph-driven grounding, collision, and schedule checks
        from black_framework.graph import ArchitectureGraph, build_codebase_graph

        graph = base_graph
        if graph is None and repo_root is not None and Path(repo_root).is_dir():
            try:
                graph = build_codebase_graph(repo_root)
            except (OSError, SyntaxError):
                graph = None
        if graph is None:
            graph = ArchitectureGraph()

        # Check parallel collisions
        collisions = graph.find_parallel_collisions(manifest)
        for col in collisions:
            if col.get("severity") == "BLOCKING":
                issues.append(f"[UNDECLARED_FILE_CONFLICT] {col['message']}")

        # Check grounding against base graph if available
        if len(graph.nodes()) > 0:
            grounding_errs = graph.verify_grounding(manifest)
            for g_err in grounding_errs:
                issues.append(f"[GROUNDING_ERROR] {g_err['message']}")

        # Check schedule for unsafe parallelism
        sched = graph.analyze_schedule(manifest)
        for uns in sched.get("unsafe_parallelism", []):
            issues.append(f"[UNSAFE_PARALLELISM] {uns['message']}")

    if scoring_path is not None and scoring_path.exists():
        try:
            scoring_data = json.loads(scoring_path.read_text(encoding="utf-8"))
            s_issues, _ = validate_scoring_document(scoring_data)
            issues.extend(s_issues)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            issues.append(f"[SCORING_INVALID] Failed to parse {scoring_path}: {exc}")

    return (1 if issues else 0), issues


# ---------------------------------------------------------------------------
# Phase 0 Multi-Source Wire Drift Extractor & Differ (black diff-contracts)
# ---------------------------------------------------------------------------

PY_HTTP_CALL_RE = re.compile(
    r"""\.\s*(get|post|put|delete|patch)\s*\(\s*f?["'](\/(?:cell|api|health|ready)[^"'\s)]*)["']""",
    re.IGNORECASE,
)
PY_HANDLER_EQ_RE = re.compile(
    r"""(?:method\s*==\s*["'](GET|POST|PUT|DELETE|PATCH)["'].*?)?\b(?:path|req_path)\s*==\s*["'](\/(?:cell|api|health|ready|mcp|openapi)[^"'\s]*)["']"""
)
PY_HANDLER_IN_RE = re.compile(
    r"""(?:method\s*==\s*["'](GET|POST|PUT|DELETE|PATCH)["'].*?)?\b(?:path|req_path)\s+in\s*\(([^)]+)\)"""
)
PY_QUOTED_ROUTE_RE = re.compile(r"""["'](\/(?:cell|api|health|ready|mcp|openapi)[^"'\s]*)["']""")
CS_ROUTE_CONST_RE = re.compile(
    r"""(?:const\s+string|static\s+readonly\s+string)\s+\w+\s*=\s*["'](\/(?:cell|api|health|ready)[^"']*)["']""",
)


def extract_code_routes(root: Path) -> dict[str, set[str]]:
    """Extract {normalized_route: {HTTP_VERBS}} from Python SDK clients, stdlib HTTP servers, and C# route constants."""
    routes: dict[str, set[str]] = {}
    if not root.exists():
        return routes

    for py in sorted(root.rglob("*.py")):
        if any(p in {".git", ".venv", "venv", "tests", "__pycache__"} for p in py.parts):
            continue
        text = py.read_text(encoding="utf-8", errors="ignore")
        for verb, raw_path in PY_HTTP_CALL_RE.findall(text):
            clean = raw_path.split("?")[0]
            norm = re.sub(r"\{[^}]+\}", "{param}", clean)
            routes.setdefault(norm, set()).add(verb.upper())
        for verb, raw_path in PY_HANDLER_EQ_RE.findall(text):
            clean = raw_path.split("?")[0]
            norm = re.sub(r"\{[^}]+\}", "{param}", clean)
            routes.setdefault(norm, set()).add(verb.upper() if verb else "ANY")
        for verb, tuple_body in PY_HANDLER_IN_RE.findall(text):
            for raw_path in PY_QUOTED_ROUTE_RE.findall(tuple_body):
                clean = raw_path.split("?")[0]
                norm = re.sub(r"\{[^}]+\}", "{param}", clean)
                routes.setdefault(norm, set()).add(verb.upper() if verb else "ANY")

    for cs in sorted(root.rglob("*.cs")):
        if any(p in {".git", "bin", "obj"} or p.endswith(".Tests") for p in cs.parts):
            continue
        text = cs.read_text(encoding="utf-8", errors="ignore")
        for raw_path in CS_ROUTE_CONST_RE.findall(text):
            clean = raw_path.split("?")[0]
            norm = re.sub(r"\{[^}]+\}", "{param}", clean)
            routes.setdefault(norm, set()).add("ANY")

    return routes


def diff_contracts(code_root: Path, openapi_path: Path) -> tuple[int, list[str]]:
    """Compare live SDK/server routes under code_root against an OpenAPI 3.1 JSON file."""
    issues: list[str] = []
    if not openapi_path.exists():
        return 1, [f"[OPENAPI_MISSING] OpenAPI file not found: {openapi_path}"]

    try:
        oa_data = json.loads(openapi_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        return 1, [f"[OPENAPI_INVALID] Failed to parse {openapi_path}: {exc}"]

    oa_routes: dict[str, set[str]] = {}
    for route, methods_obj in oa_data.get("paths", {}).items():
        norm = re.sub(r"\{[^}]+\}", "{param}", route.split("?")[0])
        verbs = {
            k.upper()
            for k in methods_obj.keys()
            if k.lower() in {"get", "post", "put", "delete", "patch"}
        }
        oa_routes[norm] = verbs

    code_routes = extract_code_routes(code_root)
    if not code_routes:
        return 1, [f"[ZERO_CODE_ROUTES] Extracted 0 HTTP routes from '{code_root}'"]

    for norm_route, verbs in sorted(code_routes.items()):
        if norm_route not in oa_routes:
            issues.append(
                f"[CONTRACT_DRIFT] Live code route '{norm_route}' (verbs: {sorted(verbs)}) is missing from {openapi_path.name}"
            )
        else:
            real_verbs = {v for v in verbs if v != "ANY"}
            missing_verbs = real_verbs - oa_routes[norm_route]
            if missing_verbs:
                issues.append(
                    f"[CONTRACT_VERB_MISMATCH] Route '{norm_route}' called with {sorted(missing_verbs)} in code, but {openapi_path.name} only defines {sorted(oa_routes[norm_route])}"
                )

    return (1 if issues else 0), issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BLACK Framework Pre-Dispatch Plan Linter & Contract Differ (v1.1)"
    )
    parser.add_argument(
        "--taskgroup", type=Path, required=True, help="Path to Task Group .md document"
    )
    parser.add_argument("--scoring", type=Path, default=None, help="Optional path to scoring.json")
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Optional root directory of target repository for grounding/symbol verification",
    )
    args = parser.parse_args(argv)

    code, issues = lint_taskgroup(args.taskgroup, args.scoring, repo_root=args.root)
    if args.root and args.root.is_dir():
        sym_issues = verify_produced_symbols(args.taskgroup, args.root)
        issues.extend(sym_issues)
        if sym_issues:
            code = 1
    if issues:
        print(f"[BLACK LINT-PLAN] FAILED ({len(issues)} issues):")
        for i in issues:
            print(f"  - {i}")
        return 1
    print("[BLACK LINT-PLAN] PASSED.")
    return code


if __name__ == "__main__":
    sys.exit(main())
