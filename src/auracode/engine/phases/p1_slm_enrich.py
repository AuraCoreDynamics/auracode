"""Phase 1 plugin: soft-blocking SLM pre-request spec & neighborhood enrichment."""

from __future__ import annotations

from auracode.engine.phase_runner import (
    PhaseContext,
    PhaseMode,
    PhasePluginSpec,
    PhaseResult,
    PhaseStage,
    WriteAuthority,
)
from auracode.models.fmoe import LaneDispatchContext, LanePriority
from auracode.models.request import DegradationNotice, RequestIntent

SPEC = PhasePluginSpec(
    phase_id="p1_slm_enrich",
    stage=PhaseStage.PHASE_1,
    mode=PhaseMode.SOFT_BLOCKING,
    requires_router_role="slm_fast",
    write_authority=WriteAuthority.NONE,
    default_timeout_s=8.0,
)


async def run(ctx: PhaseContext) -> PhaseResult:
    """Summarize linked Markdown constraints/neighborhoods via slm_fast."""
    slc = ctx.compacted_slice
    if slc is None or (not slc.linked_docs and len(slc.focus_symbols) < 2):
        return PhaseResult(
            phase_id=SPEC.phase_id,
            stage=SPEC.stage,
            mode=SPEC.mode,
            status="skipped",
        )

    if ctx.router is None:
        return PhaseResult(
            phase_id=SPEC.phase_id,
            stage=SPEC.stage,
            mode=SPEC.mode,
            status="skipped",
        )

    prompt = (
        "Distill concise architectural invariants and constraints from the following "
        f"context for symbols {', '.join(slc.focus_symbols[:8])}:\n\n"
        f"{slc.stable_prefix[:2500]}"
    )
    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.STANDARD,
        allow_cloud_sidecar=False,
        phase_id=SPEC.phase_id,
        task_group_id=ctx.tg_id,
        focus_symbols=slc.focus_symbols[:8],
    )
    res = await ctx.router.dispatch_lane(
        prompt=prompt,
        intent=RequestIntent.PLAN,
        context=ctx.request.context,
        lane_context=lane_ctx,
        options={"role": "slm_fast"},
    )
    if res.metadata.get("skipped"):
        ctx.degradations.append(
            DegradationNotice(
                capability=SPEC.phase_id,
                requested="slm_fast",
                actual="skipped",
                reason=str(res.metadata.get("reason", "slm_unavailable")),
            )
        )
        return PhaseResult(
            phase_id=SPEC.phase_id,
            stage=SPEC.stage,
            mode=SPEC.mode,
            status="degraded",
            degraded=True,
        )

    if res.content.strip():
        ctx.enrichment_notes.append(res.content.strip()[:1200])

    return PhaseResult(
        phase_id=SPEC.phase_id,
        stage=SPEC.stage,
        mode=SPEC.mode,
        status="passed",
        findings=[{"notes_added": len(ctx.enrichment_notes)}],
    )
