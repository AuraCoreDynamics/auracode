"""Phase 3 plugins: deterministic preflight guard + soft-blocking SLM sanity check."""

from __future__ import annotations

from pathlib import Path

from auracode.black.preflight_audit import is_test_path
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
    phase_id="p3_deterministic_preflight",
    stage=PhaseStage.PHASE_3,
    mode=PhaseMode.BLOCKING,
    requires_router_role=None,
    write_authority=WriteAuthority.NONE,
    default_timeout_s=15.0,
)

SLM_SPEC = PhasePluginSpec(
    phase_id="p3_slm_sanity",
    stage=PhaseStage.PHASE_3,
    mode=PhaseMode.SOFT_BLOCKING,
    requires_router_role="slm_fast",
    write_authority=WriteAuthority.NONE,
    default_timeout_s=10.0,
)


async def run_deterministic(ctx: PhaseContext) -> PhaseResult:
    """Verify workspace path containment for modified files."""
    findings: list[dict[str, str]] = []
    root = ctx.workspace_root.resolve()
    for rel in ctx.modified_files:
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            findings.append({"severity": "error", "file": rel, "issue": "path_escape"})
            raise ValueError(f"Path containment violation in modified file: {rel}")

        if is_test_path(Path(rel).as_posix()):
            findings.append({"severity": "info", "file": rel, "issue": "test_file_touched"})

    return PhaseResult(
        phase_id=DETERMINISTIC_SPEC.phase_id,
        stage=DETERMINISTIC_SPEC.stage,
        mode=DETERMINISTIC_SPEC.mode,
        status="passed",
        findings=findings,
    )


async def run_slm_sanity(ctx: PhaseContext) -> PhaseResult:
    """Run optional slm_fast contract, venv readiness, and test isolation checks."""
    if ctx.router is None or not ctx.modified_files:
        return PhaseResult(
            phase_id=SLM_SPEC.phase_id,
            stage=SLM_SPEC.stage,
            mode=SLM_SPEC.mode,
            status="skipped",
        )

    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.STANDARD,
        allow_cloud_sidecar=False,
        phase_id=SLM_SPEC.phase_id,
        task_group_id=ctx.tg_id,
    )
    prompt = (
        "Inspect modified files for callee-internal contract sanity, venv/runtime readiness, "
        f"and unmocked live-network/DB/GPU test isolation: {', '.join(ctx.modified_files[:10])}"
    )
    res = await ctx.router.dispatch_lane(
        prompt=prompt,
        intent=RequestIntent.REVIEW,
        context=ctx.request.context,
        lane_context=lane_ctx,
        options={"role": "slm_fast"},
    )
    return PhaseResult(
        phase_id=SLM_SPEC.phase_id,
        stage=SLM_SPEC.stage,
        mode=SLM_SPEC.mode,
        status="degraded" if res.metadata.get("skipped") else "passed",
        degraded=bool(res.metadata.get("skipped")),
        findings=[{"sanity_summary": res.content[:400]}] if res.content else [],
    )
