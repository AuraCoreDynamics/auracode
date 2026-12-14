"""AuraRouter-driven issue aggregation, vision updating, and cross-effort DAG merge sweep."""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auracode.curator.config import AUTO_EFFORT_MARKER, AUTO_EFFORT_PREFIX, CuratorConfig
from auracode.curator.store import CuratorStore
from black_framework.graph import extract_repo_graph
from black_framework.planner import compute_plan_waves
from black_framework.store import BlackStore, _atomic_write_text, _slugify

logger = logging.getLogger(__name__)

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "where",
        "issue",
        "error",
        "bug",
        "fix",
        "add",
        "update",
        "support",
        "should",
        "does",
        "not",
        "are",
        "was",
        "have",
        "has",
        "will",
        "can",
        "auto",
        "generated",
    }
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-zA-Z0-9_]{3,}", (text or "").lower())
    return {w for w in words if w not in _STOPWORDS}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _extract_code_areas(source_path: str) -> list[str]:
    """Extract top-level module/package names from ArchitectureGraph if local repo exists."""
    if not source_path or not Path(source_path).is_dir():
        return []
    try:
        graph = extract_repo_graph(Path(source_path))
        areas: set[str] = set()
        for node in graph.nodes.values():
            mod = str(getattr(node, "module", "") or getattr(node, "file_path", "") or "")
            if mod:
                parts = [p for p in Path(mod).parts if p not in ("src", ".", "..")]
                if parts:
                    areas.add(parts[0].removesuffix(".py"))
        return sorted(areas)
    except Exception as exc:
        logger.debug("extract_repo_graph failed for %s: %s", source_path, exc)
        return []


def _query_aurarouter_json(
    prompt: str,
    *,
    route: str,
    role: str,
    aurarouter_url: str = "",
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Invoke AuraRouter-defined route (or test hook), returning parsed JSON dict or None."""
    if router_fn is not None:
        try:
            return router_fn(route, role, prompt)
        except Exception as exc:
            logger.debug("router_fn failed for route=%s: %s", route, exc)
            return None

    base_url = (aurarouter_url or os.environ.get("AURAROUTER_URL", "")).strip().rstrip("/")
    if not base_url:
        return None

    payload = {
        "route": route,
        "role": role,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.0,
    }
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = ""
        if isinstance(data, dict):
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                content = str(msg.get("content") or "")
            elif "result" in data and isinstance(data["result"], dict):
                return data["result"]
        if content.strip():
            match = re.search(r"\{.*\}", content, re.DOTALL)
            if match:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
    ):
        pass
    return None


def classify_issue(
    issue: dict[str, Any],
    *,
    known_areas: list[str],
    route: str,
    role: str,
    aurarouter_url: str = "",
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> tuple[str, str]:
    """Classify an issue into (code_area, functional_area) via AuraRouter or fallback."""
    prompt = (
        "Classify this software issue into JSON with keys 'code_area' and 'functional_area'.\n"
        f"Known code areas: {known_areas}\n"
        f"Title: {issue.get('title', '')}\n"
        f"Labels: {issue.get('labels', [])}\n"
        f"Description: {str(issue.get('description', ''))[:600]}"
    )
    routed = _query_aurarouter_json(
        prompt, route=route, role=role, aurarouter_url=aurarouter_url, router_fn=router_fn
    )
    if routed:
        c_area = _slugify(str(routed.get("code_area") or "")) if routed.get("code_area") else ""
        f_area = (
            _slugify(str(routed.get("functional_area") or ""))
            if routed.get("functional_area")
            else ""
        )
        if c_area or f_area:
            return (c_area or "core", f_area or c_area or "general")

    # Deterministic fallback: match against known AST code areas + labels + tokens
    text = f"{issue.get('title', '')} {issue.get('description', '')}".lower()
    matched_area = ""
    for area in known_areas:
        if area.lower() in text:
            matched_area = _slugify(area)
            break

    labels = [_slugify(str(lb)) for lb in (issue.get("labels") or []) if str(lb).strip()]
    label_area = next(
        (lb for lb in labels if lb not in {"bug", "enhancement", "p0", "p1", "p2", "high", "low"}),
        "",
    )
    if not matched_area:
        matched_area = label_area or "core"

    tokens = sorted(_tokenize(f"{issue.get('title', '')} {' '.join(labels)}"))
    func_area = label_area or (tokens[0] if tokens else matched_area)
    return (matched_area, func_area)


def _resolve_effort_dir(
    black_store: BlackStore, effort: dict[str, Any], project_slug: str, effort_id: str
) -> Path:
    raw_dir = effort.get("effort_dir") or (effort.get("effort") or {}).get("effort_dir")
    if raw_dir:
        return Path(str(raw_dir))
    return black_store._effort_dir(project_slug, effort_id)


def _is_non_executed_auto_effort(black_store: BlackStore, effort: dict[str, Any]) -> bool:
    eff_id = str(effort.get("effort_id") or "")
    status = str(effort.get("status") or "").upper()
    wave = int(effort.get("current_wave") or 0)
    if status not in ("ACTIVE", "GATE_PENDING") or wave > 0:
        return False
    if eff_id.startswith(AUTO_EFFORT_PREFIX):
        return True
    eff_dir = _resolve_effort_dir(
        black_store, effort, str(effort.get("project_slug") or ""), eff_id
    )
    plan_path = eff_dir / "plan.md"
    if plan_path.is_file():
        try:
            return AUTO_EFFORT_MARKER in plan_path.read_text(encoding="utf-8")
        except OSError:
            return False
    return False


def _render_effort_vision(
    title: str,
    project_slug: str,
    issues: list[dict[str, Any]],
    *,
    route: str,
    role: str,
    aurarouter_url: str = "",
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> str:
    """Synthesize/update vision.md for an auto-generated effort."""
    areas = sorted({str(i.get("code_area") or "core") for i in issues})
    funcs = sorted({str(i.get("functional_area") or "general") for i in issues})
    prompt = (
        'Update the effort vision summary in JSON {"vision_summary": "..."} '
        "for these aggregated issues.\n"
        f"Project: {project_slug}\nTitle: {title}\n"
        f"Code areas: {areas}\nFunctional areas: {funcs}\n"
        f"Issues: {[{'id': i.get('issue_id'), 'title': i.get('title')} for i in issues]}"
    )
    routed = _query_aurarouter_json(
        prompt, route=route, role=role, aurarouter_url=aurarouter_url, router_fn=router_fn
    )
    summary = (
        str(routed.get("vision_summary")).strip()
        if routed and routed.get("vision_summary")
        else (
            f"Consolidated remediation and feature effort for `{project_slug}` targeting "
            f"code area(s) {', '.join(f'`{a}`' for a in areas)} "
            f"across {len(issues)} linked issue(s)."
        )
    )

    lines = [
        AUTO_EFFORT_MARKER,
        f"# Effort Vision: {title}",
        "",
        f"**Project:** `{project_slug}`  ",
        f"**Updated:** {_utc_now()}  ",
        f"**Code Areas:** {', '.join(f'`{a}`' for a in areas)}  ",
        f"**Functional Areas:** {', '.join(f'`{f}`' for f in funcs)}",
        "",
        "## Vision Summary",
        summary,
        "",
        "## Aggregated Issues (Stored as Bugs)",
    ]
    for iss in issues:
        url = iss.get("url") or ""
        link = f" ([link]({url}))" if url else ""
        area = iss.get("code_area") or "core"
        func = iss.get("functional_area") or "general"
        lines.append(
            f"- `#{iss.get('issue_id')}` **{iss.get('title')}** "
            f"[area: `{area}`, func: `{func}`]{link}"
        )
    lines.append("")
    return "\n".join(lines)


def _render_dag_plan(
    title: str,
    issues: list[dict[str, Any]],
) -> str:
    """Compile a non-executed DAG taskgroup plan.md grouped by code_area with wave dependencies."""
    by_area: dict[str, list[dict[str, Any]]] = {}
    for iss in issues:
        area = str(iss.get("code_area") or "core")
        by_area.setdefault(area, []).append(iss)

    lines = [
        AUTO_EFFORT_MARKER,
        f"# Plan: {title}",
        "",
        "> **Status:** GATED (Auto-generated by `auracode-issue-curator`; "
        "do not execute until Architect approves the execution gate.)",
        "",
    ]

    area_names = sorted(by_area.keys())
    tg_ids: list[str] = []
    for idx, area in enumerate(area_names, start=1):
        tg_id = f"TG{idx}"
        tg_ids.append(tg_id)
        area_issues = by_area[area]
        issue_refs = ", ".join(f"#{i.get('issue_id')}" for i in area_issues)
        consumes = "None" if idx == 1 else f"Output from {tg_ids[0]}"
        lines.extend(
            [
                f"## Task Group {idx}: Remediate `{area}` ({issue_refs})",
                f"- **Consumes:** {consumes}",
                "- **Worker:** Developer",
                f"- **Scope:** Address aggregated bugs in `{area}`: "
                + "; ".join(str(i.get("title") or "") for i in area_issues),
                f"- **Deliverables:** Test-first fixes and regression tests for {issue_refs}",
                "",
            ]
        )

    if len(tg_ids) > 1:
        ver_idx = len(tg_ids) + 1
        lines.extend(
            [
                f"## Task Group {ver_idx}: Cross-Area Integration & Verification",
                f"- **Consumes:** {', '.join(tg_ids)}",
                "- **Worker:** QA",
                "- **Scope:** Run full regression suite and verify all merged issue criteria pass.",
                "- **Deliverables:** Passing verification record",
                "",
            ]
        )

    plan_text = "\n".join(lines)
    return plan_text


def _refresh_effort_artifacts(
    black_store: BlackStore,
    effort_id: str,
    title: str,
    project_slug: str,
    issues: list[dict[str, Any]],
    *,
    config: CuratorConfig,
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> None:
    eff = black_store.get_effort(effort_id) or {}
    eff_dir = _resolve_effort_dir(black_store, eff, project_slug, effort_id)
    vision_md = _render_effort_vision(
        title,
        project_slug,
        issues,
        route=config.aurarouter_route,
        role=config.aurarouter_role,
        aurarouter_url=config.aurarouter_url,
        router_fn=router_fn,
    )
    plan_md = _render_dag_plan(title, issues)
    _atomic_write_text(eff_dir / "vision.md", vision_md)
    _atomic_write_text(eff_dir / "plan.md", plan_md)
    compute_plan_waves(eff_dir / "plan.md")
    black_store.sync_human_edits(effort_id)

    # Ensure an open execution gate exists so taskgroups are never auto-executed
    existing_gates = eff.get("gates") or []
    has_open_exec_gate = any(
        str(g.get("phase_or_wave") or g.get("phase") or "") == "execution"
        and str(g.get("status") or "") == "PENDING"
        for g in existing_gates
    )
    if not has_open_exec_gate:
        black_store.open_gate(
            effort_id,
            "execution",
            checklist=[
                "Review auto-generated vision.md and DAG plan.md",
                "Approve before dispatching any taskgroup",
            ],
        )


def aggregate_issues_to_efforts(
    config: CuratorConfig,
    curator_store: CuratorStore,
    black_store: BlackStore,
    *,
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Aggregate unassigned pulled issues into non-executed auto- efforts and update visions."""
    unassigned = curator_store.list_issues(unassigned_only=True)
    if not unassigned:
        return {"issues_aggregated": 0, "efforts_created": 0, "efforts_updated": 0}

    apps_by_id = {a["app_id"]: a for a in curator_store.list_apps()}
    area_cache: dict[str, list[str]] = {}
    created_ids: set[str] = set()
    updated_ids: set[str] = set()

    for iss in unassigned:
        app_id = str(iss["app_id"])
        p_slug = str(iss["project_slug"])
        if app_id not in area_cache:
            src_path = str((apps_by_id.get(app_id) or {}).get("source_path") or "")
            area_cache[app_id] = _extract_code_areas(src_path)

        app_cfg = config.apps.get(app_id)
        route = app_cfg.aurarouter_route if app_cfg else config.aurarouter_route
        role = app_cfg.aurarouter_role if app_cfg else config.aurarouter_role

        code_area, func_area = classify_issue(
            iss,
            known_areas=area_cache[app_id],
            route=route,
            role=role,
            aurarouter_url=config.aurarouter_url,
            router_fn=router_fn,
        )

        # Find candidate non-executed auto- efforts for this project
        all_efforts = black_store.list_efforts(project_slug=p_slug)
        candidates = [e for e in all_efforts if _is_non_executed_auto_effort(black_store, e)]

        best_effort: dict[str, Any] | None = None
        best_score = 0.0
        iss_tokens = _tokenize(f"{iss.get('title', '')} {iss.get('description', '')}")

        for cand in candidates:
            cand_issues = [
                x
                for x in curator_store.list_issues(project_slug=p_slug)
                if x.get("effort_id") == cand["effort_id"]
            ]
            cand_areas = {str(x.get("code_area") or "") for x in cand_issues}
            cand_funcs = {str(x.get("functional_area") or "") for x in cand_issues}
            cand_tokens = set()
            for x in cand_issues:
                cand_tokens |= _tokenize(f"{x.get('title', '')} {x.get('description', '')}")

            score = _jaccard(iss_tokens, cand_tokens)
            if code_area and code_area in cand_areas:
                score = max(score, 0.75)
            if func_area and func_area in cand_funcs:
                score = max(score, 0.65)
            if score >= config.similarity_threshold and score > best_score:
                best_score = score
                best_effort = cand

        if best_effort is None:
            date_prefix = datetime.now(UTC).strftime("%Y%m%d")
            title = f"[Auto] {p_slug}: {func_area or code_area} issues"
            slug_part = _slugify(func_area or code_area)
            eff_id = f"{AUTO_EFFORT_PREFIX}{date_prefix}-{slug_part}-{uuid.uuid4().hex[:6]}"
            created = black_store.init_effort(
                p_slug,
                title,
                effort_id=eff_id,
                charter_text=f"{AUTO_EFFORT_MARKER}\n# Effort Charter: {title}\n",
            )
            target_effort_id = str(created["effort_id"])
            target_title = title
            created_ids.add(target_effort_id)
        else:
            target_effort_id = str(best_effort["effort_id"])
            target_title = str(best_effort["title"])
            updated_ids.add(target_effort_id)

        curator_store.assign_issue_effort(
            str(iss["issue_key"]),
            target_effort_id,
            code_area=code_area,
            functional_area=func_area,
        )
        effort_issues = [
            x
            for x in curator_store.list_issues(project_slug=p_slug)
            if x.get("effort_id") == target_effort_id
        ]
        _refresh_effort_artifacts(
            black_store,
            target_effort_id,
            target_title,
            p_slug,
            effort_issues,
            config=config,
            router_fn=router_fn,
        )

    return {
        "issues_aggregated": len(unassigned),
        "efforts_created": len(created_ids),
        "efforts_updated": len(updated_ids),
        "effort_ids": sorted(created_ids | updated_ids),
    }


def _efforts_should_merge(
    eff_a: dict[str, Any],
    issues_a: list[dict[str, Any]],
    eff_b: dict[str, Any],
    issues_b: list[dict[str, Any]],
    *,
    config: CuratorConfig,
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> bool:
    areas_a = {str(x.get("code_area") or "") for x in issues_a if x.get("code_area")}
    areas_b = {str(x.get("code_area") or "") for x in issues_b if x.get("code_area")}
    funcs_a = {str(x.get("functional_area") or "") for x in issues_a if x.get("functional_area")}
    funcs_b = {str(x.get("functional_area") or "") for x in issues_b if x.get("functional_area")}

    if areas_a & areas_b or funcs_a & funcs_b:
        return True

    tok_a = set()
    for x in issues_a:
        tok_a |= _tokenize(f"{x.get('title', '')} {x.get('description', '')}")
    tok_b = set()
    for x in issues_b:
        tok_b |= _tokenize(f"{x.get('title', '')} {x.get('description', '')}")
    if _jaccard(tok_a, tok_b) >= config.merge_similarity_threshold:
        return True

    prompt = (
        "Decide if these two non-executed efforts should merge into a single DAG effort. "
        'Return JSON {"merge": true|false}.\n'
        f"Effort A ({eff_a.get('title')}): {[x.get('title') for x in issues_a]}\n"
        f"Effort B ({eff_b.get('title')}): {[x.get('title') for x in issues_b]}"
    )
    routed = _query_aurarouter_json(
        prompt,
        route=config.aurarouter_route,
        role=config.aurarouter_role,
        aurarouter_url=config.aurarouter_url,
        router_fn=router_fn,
    )
    return bool(routed and routed.get("merge") is True)


def run_cross_effort_sweep(
    config: CuratorConfig,
    curator_store: CuratorStore,
    black_store: BlackStore,
    *,
    project_slug: str | None = None,
    router_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Sweep non-executed auto- efforts and merge overlapping ones into single DAG efforts."""
    all_efforts = black_store.list_efforts(project_slug=project_slug)
    by_project: dict[str, list[dict[str, Any]]] = {}
    for eff in all_efforts:
        if _is_non_executed_auto_effort(black_store, eff):
            by_project.setdefault(str(eff["project_slug"]), []).append(eff)

    merges: list[dict[str, Any]] = []
    for p_slug, efforts in sorted(by_project.items()):
        if len(efforts) < 2:
            continue
        proj_issues = curator_store.list_issues(project_slug=p_slug)
        issues_by_eff: dict[str, list[dict[str, Any]]] = {}
        for iss in proj_issues:
            eid = str(iss.get("effort_id") or "")
            if eid:
                issues_by_eff.setdefault(eid, []).append(iss)

        # Union-find over efforts that should merge
        parent = {e["effort_id"]: e["effort_id"] for e in efforts}

        def _find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(len(efforts)):
            for j in range(i + 1, len(efforts)):
                ea, eb = efforts[i], efforts[j]
                ra, rb = _find(ea["effort_id"]), _find(eb["effort_id"])
                if ra == rb:
                    continue
                if _efforts_should_merge(
                    ea,
                    issues_by_eff.get(ea["effort_id"], []),
                    eb,
                    issues_by_eff.get(eb["effort_id"], []),
                    config=config,
                    router_fn=router_fn,
                ):
                    parent[rb] = ra

        groups: dict[str, list[dict[str, Any]]] = {}
        for eff in efforts:
            groups.setdefault(_find(eff["effort_id"]), []).append(eff)

        for group in groups.values():
            if len(group) < 2:
                continue
            # Keep the oldest effort as primary, merge the rest into it
            group_sorted = sorted(group, key=lambda e: str(e.get("updated_at") or ""))
            primary = group_sorted[0]
            primary_id = str(primary["effort_id"])
            superseded_ids = [str(e["effort_id"]) for e in group_sorted[1:]]

            curator_store.reassign_effort_issues(superseded_ids, primary_id)
            merged_issues = [
                x
                for x in curator_store.list_issues(project_slug=p_slug)
                if x.get("effort_id") == primary_id
            ]
            areas = sorted({str(x.get("code_area") or "core") for x in merged_issues})
            merged_title = f"[Auto] {p_slug}: Consolidated ({', '.join(areas[:3])})"
            _refresh_effort_artifacts(
                black_store,
                primary_id,
                merged_title,
                p_slug,
                merged_issues,
                config=config,
                router_fn=router_fn,
            )

            with black_store._connect(write=True) as conn:
                conn.execute(
                    "UPDATE efforts SET title = ?, updated_at = ? WHERE effort_id = ?",
                    (merged_title, _utc_now(), primary_id),
                )
                for sid in superseded_ids:
                    conn.execute(
                        "UPDATE efforts SET status = 'MERGED', updated_at = ? WHERE effort_id = ?",
                        (_utc_now(), sid),
                    )
                    s_eff = black_store.get_effort(sid) or {}
                    s_dir = _resolve_effort_dir(black_store, s_eff, p_slug, sid)
                    _atomic_write_text(
                        s_dir / "vision.md",
                        f"{AUTO_EFFORT_MARKER}\n# Merged into `{primary_id}`\n",
                    )

            merges.append(
                {
                    "project_slug": p_slug,
                    "primary_effort_id": primary_id,
                    "merged_effort_ids": superseded_ids,
                    "issue_count": len(merged_issues),
                }
            )

    return {
        "efforts_merged": sum(len(m["merged_effort_ids"]) for m in merges),
        "merge_groups": merges,
    }
