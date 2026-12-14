"""Phase 4 plugins: post-edit CodeGraphCache delta, staging invalidation & doc sync."""

from __future__ import annotations

from auracode.black.graph import CodeGraphCache, find_stale_docs_for_symbols
from auracode.engine.phase_runner import (
    PhaseContext,
    PhaseMode,
    PhasePluginSpec,
    PhaseResult,
    PhaseStage,
    WriteAuthority,
)
from auracode.models.fmoe import LaneDispatchContext, LanePriority
from auracode.models.request import RequestIntent

DETERMINISTIC_SPEC = PhasePluginSpec(
    phase_id="p4_deterministic_audit",
    stage=PhaseStage.PHASE_4,
    mode=PhaseMode.BLOCKING,
    requires_router_role=None,
    write_authority=WriteAuthority.NONE,
    default_timeout_s=15.0,
)

SLM_SPEC = PhasePluginSpec(
    phase_id="p4_slm_doc_sync",
    stage=PhaseStage.PHASE_4,
    mode=PhaseMode.SOFT_BLOCKING,
    requires_router_role="slm_fast",
    write_authority=WriteAuthority.STAGING_ONLY,
    default_timeout_s=12.0,
)


async def run_deterministic(ctx: PhaseContext) -> PhaseResult:
    """Refresh CodeGraphCache delta, invalidate mutated staging, and detect stale docs."""
    cache = ctx.graph_cache
    if cache is None and ctx.compactor is not None:
        cache = ctx.compactor.cache
    if cache is None:
        cache = CodeGraphCache(ctx.workspace_root)
        ctx.graph_cache = cache

    cache.update()
    graph = cache.load_graph()

    latest_hashes: dict[str, str] = {}
    changed_symbols: list[str] = []
    mod_set = {p.replace("\\", "/") for p in ctx.modified_files}
    for node in graph.nodes():
        sha = str(node.metadata.get("body_sha256", "") or "")
        if sha:
            latest_hashes[node.name] = sha
        node_path = (node.path or "").replace("\\", "/")
        if node_path in mod_set and node.name:
            changed_symbols.append(node.name)

    dropped_ids = ctx.staging.invalidate_mutated(latest_hashes)
    ctx.symbol_hashes = latest_hashes

    stale_docs = find_stale_docs_for_symbols(graph, changed_symbols) if changed_symbols else []
    findings: list[dict[str, object]] = [
        {
            "invalidated_staged": dropped_ids,
            "stale_docs_count": len(stale_docs),
            "stale_docs": stale_docs[:10],
        }
    ]

    public_api_changed = any(
        p.endswith(("cli.py", "mcp_server.py", "base.py", ".schema.json")) for p in mod_set
    )
    if stale_docs and public_api_changed and ctx.black_store is not None and ctx.effort_id:
        ctx.black_store.open_decision_packet(
            effort_id=ctx.effort_id,
            trigger="PUBLIC_API_DRIFT",
            summary=f"Public API/CLI/schema edit may have staled {len(stale_docs)} doc section(s).",
            options=[
                {"option_id": "sync_docs", "label": "Apply staged doc diff", "recommended": True},
                {"option_id": "defer", "label": "Defer doc sync to TG8"},
            ],
            task_group_id=ctx.tg_id,
            phase_id=DETERMINISTIC_SPEC.phase_id,
            context={"stale_docs": stale_docs[:10], "modified_files": sorted(mod_set)},
        )

    return PhaseResult(
        phase_id=DETERMINISTIC_SPEC.phase_id,
        stage=DETERMINISTIC_SPEC.stage,
        mode=DETERMINISTIC_SPEC.mode,
        status="passed",
        findings=findings,
    )


async def run_slm_doc_sync(ctx: PhaseContext) -> PhaseResult:
    """Draft targeted Markdown doc diffs into StagingBuffer when stale docs exist."""
    stale_docs: list[dict[str, object]] = []
    for entry in ctx.phase_telemetry:
        if entry.get("phase_id") == DETERMINISTIC_SPEC.phase_id:
            for f in entry.get("findings", []) or []:
                stale_docs.extend(f.get("stale_docs", []) or [])

    if not stale_docs or ctx.router is None:
        return PhaseResult(
            phase_id=SLM_SPEC.phase_id,
            stage=SLM_SPEC.stage,
            mode=SLM_SPEC.mode,
            status="skipped",
        )

    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.BACKGROUND_SIDECAR,
        allow_cloud_sidecar=False,
        phase_id=SLM_SPEC.phase_id,
        task_group_id=ctx.tg_id,
    )
    res = await ctx.router.dispatch_lane(
        prompt=f"Draft concise Markdown doc updates for stale sections: {stale_docs[:5]}",
        intent=RequestIntent.EDIT_CODE,
        context=ctx.request.context,
        lane_context=lane_ctx,
        options={"role": "slm_sidecar"},
    )
    if res.content.strip() and not res.metadata.get("skipped"):
        ctx.staging.stage(
            phase_id=SLM_SPEC.phase_id,
            target_symbol="docs",
            expected_body_sha256="",
            kind="doc_diff_draft",
            content=res.content,
        )

    return PhaseResult(
        phase_id=SLM_SPEC.phase_id,
        stage=SLM_SPEC.stage,
        mode=SLM_SPEC.mode,
        status="degraded" if res.metadata.get("skipped") else "passed",
        degraded=bool(res.metadata.get("skipped")),
    )
