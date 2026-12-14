"""Phase 0 plugin: deterministic CodeGraphCache refresh and ContextCompactor."""

from __future__ import annotations

from auracode.engine.compactor import ContextCompactor
from auracode.engine.phase_runner import (
    PhaseContext,
    PhaseMode,
    PhasePluginSpec,
    PhaseResult,
    PhaseStage,
    WriteAuthority,
)
from auracode.models.request import DegradationNotice

SPEC = PhasePluginSpec(
    phase_id="p0_graph_compact",
    stage=PhaseStage.PHASE_0,
    mode=PhaseMode.BLOCKING,
    requires_router_role=None,
    write_authority=WriteAuthority.NONE,
    default_timeout_s=10.0,
)


async def run(ctx: PhaseContext) -> PhaseResult:
    """Refresh CodeGraphCache and build CompactedContextSlice."""
    compactor = ctx.compactor
    if compactor is None:
        compactor = ContextCompactor(
            cache=ctx.graph_cache,
            project_root=ctx.workspace_root,
        )
        ctx.compactor = compactor

    seed_files: list[str] = []
    if ctx.request.context is not None:
        seed_files.extend(str(getattr(f, "path", f)) for f in (ctx.request.context.files or []))
    seed_files.extend(ctx.modified_files)

    edit_symbols = list(ctx.request.options.get("edit_symbols", []) or [])
    diff_paths = list(ctx.request.options.get("diff_paths", []) or [])

    compacted = compactor.compact(
        ctx.budget,
        prompt=ctx.request.prompt,
        diff_paths=diff_paths or ctx.modified_files,
        explicit_files=seed_files,
        edit_symbols=edit_symbols,
        store=ctx.black_store,
        effort_id=ctx.effort_id,
        retrieval_mode=ctx.policy.retrieval.mode,
    )
    ctx.compacted_slice = compacted

    # Populate current symbol body hashes from CodeGraphCache if available
    try:
        graph = compactor.cache.load_graph()
        for node in graph.nodes():
            sha = str(node.metadata.get("body_sha256", "") or "")
            if sha:
                ctx.symbol_hashes[node.name] = sha
    except Exception as exc:
        compactor.cache  # keep reference; log at debug if graph load fails
        _ = exc

    for msg in compacted.degradations:
        ctx.degradations.append(
            DegradationNotice(
                capability="retrieval",
                requested=ctx.policy.retrieval.mode.value,
                actual="degraded",
                reason=msg,
            )
        )

    return PhaseResult(
        phase_id=SPEC.phase_id,
        stage=SPEC.stage,
        mode=SPEC.mode,
        status="passed",
        findings=[
            {
                "included_files": len(compacted.included_files),
                "focus_symbols": len(compacted.focus_symbols),
                "estimated_tokens": max(0, compacted.estimated_tokens),
                "compaction_bias": compacted.compaction_bias,
            }
        ],
    )
