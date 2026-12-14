"""Deterministic Task Group DAG wave calculator and scoring.json scaffolder."""

from __future__ import annotations

import fnmatch
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from auracode.black.graph import ArchitectureGraph
from auracode.black.redteam_harness import (
    COMPLEXITY_ORDER,
    ORDER_TO_COMPLEXITY,
    TAG_TO_PACK,
)
from auracode.black.registry import resolve_packs_for_tags
from auracode.black.store import _atomic_write_text
from auracode.black.taskgroup_linter import (
    MANIFEST_FENCE_RE,
    TG_HEADING_RE,
    _extract_produces_consumes_edges,
    _parse_plan_task_groups,
    compute_kahn_topological_order,
    extract_black_manifest,
)

if TYPE_CHECKING:
    from auracode.black.store import BlackStore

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


def _globs_intersect(hints: list[str], write_globs: list[str]) -> bool:
    """Return True if any hint overlaps any write_glob via exact or fnmatch matching."""
    for h in hints:
        nh = str(h).strip().replace("\\", "/")
        if not nh:
            continue
        for g in write_globs:
            ng = str(g).strip().replace("\\", "/")
            if not ng:
                continue
            if nh == ng or fnmatch.fnmatch(nh, ng) or fnmatch.fnmatch(ng, nh):
                return True
    return False


def _append_workstream_to_tg_section(
    md_text: str,
    tg_num: str,
    amendment_title: str,
    ws: dict[str, Any],
) -> str:
    """Append an amended workstream's spec and acceptance criteria to an unexecuted TG section."""
    lines: list[str] = [
        "",
        f"### Amended Scope ({amendment_title}): {ws['name']}",
    ]
    if ws.get("description"):
        lines.append(str(ws["description"]))
    hints = ws.get("touched_file_hints") or []
    if hints:
        lines.append(f"- **Touched Files**: {', '.join(f'`{h}`' for h in hints)}")
    criteria = ws.get("acceptance_criteria") or []
    if criteria:
        lines.append("- **Acceptance Criteria**:")
        for c in criteria:
            lines.append(f"  - {c}")
    addition = "\n".join(lines) + "\n"

    matches = list(TG_HEADING_RE.finditer(md_text))
    for idx, m in enumerate(matches):
        if m.group(1) == tg_num:
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(md_text)
            before = md_text[:end].rstrip("\n")
            after = md_text[end:]
            return before + "\n" + addition + ("\n" + after if after else "")

    return md_text.rstrip("\n") + "\n" + addition


def _render_new_tg_section(tg_num: int, ws: dict[str, Any], tg_def: dict[str, Any]) -> str:
    """Render a new ## Task Group N markdown section for a spawned workstream."""
    profile = str(tg_def.get("profile", "domain-builder"))
    lines: list[str] = [
        "",
        f"## Task Group {tg_num}: {ws['name']}",
        f"You are a **{profile}**.",
    ]
    consumes = tg_def.get("consumes") or []
    if consumes:
        lines.append(f"- **Consumes**: {', '.join(consumes)}")
    write_globs = tg_def.get("write_globs") or []
    if write_globs:
        lines.append(f"- **Write Globs**: {', '.join(f'`{g}`' for g in write_globs)}")
    if ws.get("description"):
        lines.append("")
        lines.append(str(ws["description"]))
    criteria = ws.get("acceptance_criteria") or []
    if criteria:
        lines.append("")
        lines.append("### Acceptance Criteria")
        for c in criteria:
            lines.append(f"- {c}")
    return "\n".join(lines) + "\n"


def inject_scope_amendment(
    store: BlackStore,
    effort_id: str,
    amendment_id: str,
) -> dict[str, Any]:
    """Re-weave a proposed/approved scope amendment into unexecuted (PENDING) Task Groups."""
    effort_packet = store.get_effort(effort_id)
    if not effort_packet:
        raise KeyError(f"Unknown effort_id: {effort_id}")

    amendments = [
        a for a in store.list_amendments(effort_id=effort_id) if a["amendment_id"] == amendment_id
    ]
    if not amendments:
        raise KeyError(f"Unknown amendment_id '{amendment_id}' for effort '{effort_id}'")
    amendment = amendments[0]
    if amendment["status"] in {"REJECTED", "INJECTED"}:
        raise ValueError(
            f"Amendment '{amendment_id}' cannot be injected from status '{amendment['status']}'"
        )

    eff_row = effort_packet["effort"]
    plan_path_str = eff_row.get("plan_path") or str(Path(eff_row["effort_dir"]) / "plan.md")
    plan_path = Path(plan_path_str)
    if not plan_path.is_file():
        raise FileNotFoundError(f"Active plan.md not found for effort '{effort_id}': {plan_path}")

    plan_text = plan_path.read_text(encoding="utf-8")
    manifest = extract_black_manifest(plan_text)
    if manifest is None:
        parsed = _parse_plan_task_groups(plan_text)
        manifest = {
            "schema_version": "2.4",
            "task_groups": [
                {
                    "tg_id": tg["tg_id"],
                    "wave": tg.get("wave", 0),
                    "profile": tg.get("profile") or "domain-builder",
                }
                for tg in parsed
            ],
        }

    db_tgs = {tg["tg_id"]: tg for tg in effort_packet.get("task_groups", [])}
    manifest_tgs: list[dict[str, Any]] = list(manifest.get("task_groups", []))
    tg_by_id: dict[str, dict[str, Any]] = {tg["tg_id"]: tg for tg in manifest_tgs}

    def _is_pending(tg_id: str) -> bool:
        if tg_id in db_tgs:
            return db_tgs[tg_id].get("status") == "PENDING"
        return True

    existing_nums = [
        int(m.group(1))
        for tg_id in tg_by_id
        if (m := re.fullmatch(r"TG(\d+)", str(tg_id))) is not None
    ]
    existing_nums.extend(int(m.group(1)) for m in TG_HEADING_RE.finditer(plan_text))
    next_tg_num = (max(existing_nums) + 1) if existing_nums else 0

    affected_task_groups: list[str] = []
    spawned_task_groups: list[str] = []
    spawned_tg_defs: list[dict[str, Any]] = []
    updated_plan_text = plan_text

    for ws in amendment.get("workstreams", []):
        hints = [
            str(h).strip().replace("\\", "/")
            for h in ws.get("touched_file_hints", [])
            if str(h).strip()
        ]
        matched_tg: dict[str, Any] | None = None
        for tg in manifest_tgs:
            tg_id = tg["tg_id"]
            if not _is_pending(tg_id):
                continue
            if _globs_intersect(hints, tg.get("write_globs", [])):
                matched_tg = tg
                break

        if matched_tg is not None:
            tg_id = matched_tg["tg_id"]
            existing_globs = list(matched_tg.get("write_globs", []))
            for h in hints:
                if h not in existing_globs:
                    existing_globs.append(h)
            matched_tg["write_globs"] = existing_globs

            existing_consumes = list(matched_tg.get("consumes", []))
            for dep in ws.get("consumes", []):
                if dep != tg_id and dep not in existing_consumes:
                    existing_consumes.append(dep)
            if existing_consumes:
                matched_tg["consumes"] = existing_consumes

            tg_num_match = re.fullmatch(r"TG(\d+)", str(tg_id))
            if tg_num_match:
                updated_plan_text = _append_workstream_to_tg_section(
                    updated_plan_text, tg_num_match.group(1), amendment["title"], ws
                )
            if tg_id not in affected_task_groups:
                affected_task_groups.append(tg_id)
        else:
            tg_num = next_tg_num
            next_tg_num += 1
            new_tg_id = f"TG{tg_num}"
            consumes = [str(c) for c in ws.get("consumes", []) if str(c) != new_tg_id]
            new_tg: dict[str, Any] = {
                "tg_id": new_tg_id,
                "wave": 0,
                "profile": str(ws.get("profile") or "domain-builder"),
                "name": str(ws["name"]),
                "consumes": consumes,
                "write_globs": list(hints),
            }
            manifest_tgs.append(new_tg)
            tg_by_id[new_tg_id] = new_tg
            spawned_tg_defs.append(new_tg)
            spawned_task_groups.append(new_tg_id)
            updated_plan_text = (
                updated_plan_text.rstrip("\n") + "\n" + _render_new_tg_section(tg_num, ws, new_tg)
            )

    manifest["task_groups"] = manifest_tgs

    # Recompute Kahn topological waves across the updated DAG
    nodes = {tg["tg_id"] for tg in manifest_tgs}
    edges: set[tuple[str, str]] = set()
    for tg in manifest_tgs:
        tid = tg["tg_id"]
        for dep in tg.get("consumes", []):
            if dep in nodes and dep != tid:
                edges.add((dep, tid))
        for succ in tg.get("produces", []):
            if succ in nodes and succ != tid:
                edges.add((tid, succ))

    ordered, cycle_nodes = compute_kahn_topological_order(nodes, edges)
    if cycle_nodes:
        raise ValueError(f"DAG cycle detected after scope amendment: {cycle_nodes}")

    preds: dict[str, set[str]] = {n: set() for n in nodes}
    for u, v in edges:
        preds[v].add(u)

    wave_of: dict[str, int] = {}
    for n in ordered:
        tg_obj = tg_by_id[n]
        if not _is_pending(n) and "wave" in tg_obj:
            wave_of[n] = int(tg_obj["wave"])
        else:
            wave_of[n] = 0 if not preds[n] else max(wave_of[p] for p in preds[n]) + 1

    for tg in manifest_tgs:
        tid = tg["tg_id"]
        if _is_pending(tid):
            tg["wave"] = wave_of[tid]

    # Verify no blocking parallel file collisions
    collisions = ArchitectureGraph().find_parallel_collisions(manifest)
    blocking = [c for c in collisions if c.get("severity") == "BLOCKING"]
    if blocking:
        raise ValueError(
            f"Parallel file collision detected after re-weave: {blocking[0]['message']}"
        )

    manifest_block = "```json black-manifest\n" + json.dumps(manifest, indent=2) + "\n```"
    if MANIFEST_FENCE_RE.search(updated_plan_text):
        updated_plan_text = MANIFEST_FENCE_RE.sub(
            lambda _m: manifest_block, updated_plan_text, count=1
        )
    else:
        updated_plan_text = manifest_block + "\n\n" + updated_plan_text

    _atomic_write_text(plan_path, updated_plan_text)

    updated_pending_tgs = [
        tg_by_id[tid] for tid in affected_task_groups if tid in tg_by_id and _is_pending(tid)
    ]
    store.apply_plan_amendment(
        effort_id, plan_path, updated_pending_tgs, spawned_tg_defs, amendment_id
    )
    resolved = store.resolve_amendment(
        amendment_id,
        status="INJECTED",
        resolved_by="planner",
        resolution_notes=(
            f"Injected into {len(affected_task_groups)} pending TG(s); "
            f"spawned {len(spawned_task_groups)} new TG(s)."
        ),
        affected_task_groups=affected_task_groups,
        spawned_task_groups=spawned_task_groups,
    )

    return {
        "effort_id": effort_id,
        "amendment_id": amendment_id,
        "status": resolved["status"],
        "affected_task_groups": affected_task_groups,
        "spawned_task_groups": spawned_task_groups,
        "plan_path": str(plan_path),
        "topological_order": ordered,
    }
