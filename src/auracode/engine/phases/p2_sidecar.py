"""Phase 2 sidecar plugin: non-blocking local-only test & guard drafting into StagingBuffer."""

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
    phase_id="p2_sidecar",
    stage=PhaseStage.PHASE_2_SIDECAR,
    mode=PhaseMode.BACKGROUND,
    requires_router_role="slm_sidecar",
    write_authority=WriteAuthority.STAGING_ONLY,
    cancel_on_symbol_mutation=True,
    default_timeout_s=30.0,
)


async def run(ctx: PhaseContext) -> PhaseResult:
    """Draft boundary tests/guards into StagingBuffer while Phase 2 runs."""
    cancel_ev = ctx.cancel_events.get(SPEC.phase_id)
    if cancel_ev is not None and cancel_ev.is_set():
        return PhaseResult(
            phase_id=SPEC.phase_id,
            stage=SPEC.stage,
            mode=SPEC.mode,
            status="cancelled",
            degraded=True,
        )

    if ctx.router is None:
        return PhaseResult(
            phase_id=SPEC.phase_id,
            stage=SPEC.stage,
            mode=SPEC.mode,
            status="skipped",
        )

    slc = ctx.compacted_slice
    target_sym = slc.focus_symbols[0] if slc and slc.focus_symbols else "module"
    expected_sha = ctx.symbol_hashes.get(target_sym, "")

    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.BACKGROUND_SIDECAR,
        allow_cloud_sidecar=False,
        phase_id=SPEC.phase_id,
        task_group_id=ctx.tg_id,
        symbol_sha256=expected_sha or None,
        focus_symbols=(target_sym,),
    )
    prompt = (
        f"Draft concise boundary unit test assertions and input guards for `{target_sym}`.\n"
        f"Context:\n{(slc.stable_prefix[:1500] if slc else ctx.request.prompt[:1000])}"
    )
    res = await ctx.router.dispatch_lane(
        prompt=prompt,
        intent=RequestIntent.GENERATE_TESTS,
        context=ctx.request.context,
        lane_context=lane_ctx,
        options={"role": "slm_sidecar"},
        cancel_event=cancel_ev,
    )

    if res.metadata.get("skipped"):
        ctx.degradations.append(
            DegradationNotice(
                capability=SPEC.phase_id,
                requested="slm_sidecar",
                actual="skipped",
                reason=str(res.metadata.get("reason", "local_sidecar_unavailable")),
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
        ctx.staging.stage(
            phase_id=SPEC.phase_id,
            target_symbol=target_sym,
            expected_body_sha256=expected_sha,
            kind="boundary_test_draft",
            content=res.content,
        )

    return PhaseResult(
        phase_id=SPEC.phase_id,
        stage=SPEC.stage,
        mode=SPEC.mode,
        status="passed",
        findings=[{"staged_for": target_sym}],
    )
