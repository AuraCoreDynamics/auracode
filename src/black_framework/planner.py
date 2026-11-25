"""Deterministic Task Group DAG wave calculator and scoring.json scaffolder."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.redteam_harness import (
    COMPLEXITY_ORDER,
    ORDER_TO_COMPLEXITY,
    TAG_TO_PACK,
)
from black_framework.registry import resolve_packs_for_tags
from black_framework.store import _atomic_write_text
from black_framework.taskgroup_linter import (
    TG_HEADING_RE,
    _extract_produces_consumes_edges,
    compute_kahn_topological_order,
)

_TASK_HEADING_RE = re.compile(r"^####\s+(T\d+\.[A-Za-z0-9]+)\s*:\s*(.+)$", re.MULTILINE)

_TEXT_TO_RISK_FLAGS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(openapi|http|ipc|socket|cross-repo|cross-sovereignty)\b", re.I),
        "cross-sovereignty",
    ),
    (re.compile(r"\b(schema|dto|contract|migration)\b", re.I), "schema-change"),
    (re.compile(r"\b(sqlite|mutex|lock|concurrent|thread|race|smb)\b", re.I), "concurrency"),
    (re.compile(r"\b(ui|html|fetch\(|browser|css|javascript)\b", re.I), "ui-boundary"),
    (re.compile(r"\b(loopback|127\.0\.0\.1|csrf|bearer|token)\b", re.I), "loopback-http-ui"),
    (re.compile(r"\b(windows|junction|mklink|job object|subprocess)\b", re.I), "windows-userspace"),
    (re.compile(r"\b(pyproject\.toml|wheel|\.whl|package-data)\b", re.I), "packaging"),
]


def compute_plan_waves(plan_path: Path | str) -> dict[str, Any]:
    """Compute Kahn topological waves and dependency edges from a Task Group markdown plan."""
    p = Path(plan_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Plan file not found: {p}")

    md_text = p.read_text(encoding="utf-8", errors="ignore")
    nodes, edges = _extract_produces_consumes_edges(md_text)
    ordered, cycle_nodes = compute_kahn_topological_order(nodes, edges)

    preds: dict[str, set[str]] = {n: set() for n in nodes}
    succs: dict[str, set[str]] = {n: set() for n in nodes}
    for u, v in edges:
        if u in nodes and v in nodes and u != v:
            preds[v].add(u)
            succs[u].add(v)

    wave_of: dict[str, int] = {}
    for n in ordered:
        wave_of[n] = 0 if not preds[n] else max(wave_of[pr] for pr in preds[n]) + 1

    waves_map: dict[int, list[str]] = {}
    for tg in sorted(wave_of.keys()):
        waves_map.setdefault(wave_of[tg], []).append(tg)

    waves = [{"wave": w, "task_groups": sorted(tgs)} for w, tgs in sorted(waves_map.items())]

    return {
        "plan_path": str(p),
        "has_cycle": bool(cycle_nodes),
        "cycle_nodes": cycle_nodes,
        "topological_order": ordered,
        "waves": waves,
        "edges": [{"from": u, "to": v} for u, v in sorted(edges)],
    }


def _infer_flags(text: str) -> list[str]:
    flags: list[str] = []
    for pat, tag in _TEXT_TO_RISK_FLAGS:
        if pat.search(text) and tag not in flags:
            flags.append(tag)
    return sorted(flags)


def scaffold_scoring(
    plan_path: Path | str,
    *,
    out_path: Path | str | None = None,
) -> dict[str, Any]:
    """Deterministically generate a schema-compliant scoring.json from a Task Group plan."""
    p = Path(plan_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Plan file not found: {p}")

    md_text = p.read_text(encoding="utf-8", errors="ignore")
    splits = list(TG_HEADING_RE.finditer(md_text))

    per_task_group: list[dict[str, Any]] = []
    all_tags: set[str] = set()
    max_group_rank = 0
    boundary_groups = 0

    for idx, match in enumerate(splits):
        tg_id = f"TG{match.group(1)}"
        tg_name = match.group(2).strip()
        start = match.start()
        end = splits[idx + 1].start() if idx + 1 < len(splits) else len(md_text)
        section = md_text[start:end]

        prof_match = re.search(r"You are (?:a|an)\s+\*\*([^*]+)\*\*", section)
        rec_profile = (
            prof_match.group(1).strip().lower().replace(" ", "-").replace("&", "and")
            if prof_match
            else "domain-builder"
        )

        task_splits = list(_TASK_HEADING_RE.finditer(section))
        per_task: list[dict[str, Any]] = []
        tg_flags = set(_infer_flags(section))
        max_task_rank = 0

        for tidx, tmatch in enumerate(task_splits):
            tid = tmatch.group(1)
            tstart = tmatch.start()
            tend = task_splits[tidx + 1].start() if tidx + 1 < len(task_splits) else len(section)
            tblock = section[tstart:tend]
            tflags = _infer_flags(tblock)
            tg_flags.update(tflags)
            t_comp = (
                "high"
                if ("cross-sovereignty" in tflags or "concurrency" in tflags)
                else ("medium" if tflags else "low")
            )
            max_task_rank = max(max_task_rank, COMPLEXITY_ORDER[t_comp])
            per_task.append({"task_id": tid, "complexity": t_comp, "risk_flags": tflags})

        if not per_task:
            g_comp = (
                "high"
                if ("cross-sovereignty" in tg_flags or "concurrency" in tg_flags)
                else ("medium" if tg_flags else "low")
            )
        else:
            g_comp = ORDER_TO_COMPLEXITY[max_task_rank]

        max_group_rank = max(max_group_rank, COMPLEXITY_ORDER[g_comp])
        if tg_flags & {"cross-sovereignty", "interface-mutation"}:
            boundary_groups += 1
        all_tags.update(tg_flags)

        per_task_group.append(
            {
                "group_id": tg_id,
                "name": tg_name,
                "recommended_profile": rec_profile,
                "complexity": g_comp,
                "risk_flags": sorted(tg_flags),
                "per_task": per_task,
            }
        )

    overall_rank = max_group_rank
    if boundary_groups >= 2 and overall_rank < 3:
        overall_rank = min(3, overall_rank + 1)

    has_qa = any(g["recommended_profile"] == "adversarial-qa-assessor" for g in per_task_group)
    if overall_rank >= 2 and per_task_group and not has_qa:
        max_tg_num = max([int(m.group(1)) for m in splits] or [len(per_task_group) - 1])
        qa_num = max_tg_num + 1
        per_task_group.append(
            {
                "group_id": f"TG{qa_num}",
                "name": "Adversarial QA & Conformance Audit",
                "recommended_profile": "adversarial-qa-assessor",
                "complexity": ORDER_TO_COMPLEXITY[overall_rank],
                "risk_flags": sorted(all_tags),
                "per_task": [
                    {
                        "task_id": f"T{qa_num}.1",
                        "complexity": ORDER_TO_COMPLEXITY[overall_rank],
                        "risk_flags": sorted(all_tags),
                    }
                ],
            }
        )

    activated_packs = sorted({TAG_TO_PACK[t] for t in all_tags if t in TAG_TO_PACK})
    resolved_packs = resolve_packs_for_tags(all_tags)

    scoring: dict[str, Any] = {
        "schema_version": "2.4",
        "taskgroup_id": p.stem,
        "source_document": str(p),
        "generated_at": datetime.now(UTC).isoformat(),
        "overall_complexity": ORDER_TO_COMPLEXITY[overall_rank],
        "tags": sorted(all_tags),
        "activated_packs": activated_packs,
        "resolved_pack_details": resolved_packs,
        "per_task_group": per_task_group,
        "audit_findings": {
            "missing_behavioral_criteria": [],
            "conditional_coverage_gaps": [],
            "adversarial_testing_gaps": [],
        },
    }

    if out_path is not None:
        out = Path(out_path).resolve()
        _atomic_write_text(out, json.dumps(scoring, indent=2))
        scoring["saved_to"] = str(out)

    return scoring
