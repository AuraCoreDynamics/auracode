"""Dynamic policy decision tree for FMoE-first phased execution."""

from __future__ import annotations

import uuid
from typing import Any

from auracode.models.fmoe import (
    ExecutionPlan,
    FabricTelemetrySnapshot,
    LanePriority,
    PhaseSpec,
    RouteBudgetProfile,
)
from auracode.models.request import (
    EngineRequest,
    ExecutionPolicy,
    SovereigntyEnforcement,
)

_DEFAULT_TIMEOUTS: dict[str, float] = {
    "p0_graph_compact": 10.0,
    "p1_slm_enrich": 8.0,
    "p2_primary": 120.0,
    "p2_sidecar": 30.0,
    "p3_deterministic_preflight": 15.0,
    "p3_slm_sanity": 10.0,
    "p4_deterministic_audit": 15.0,
    "p4_slm_doc_sync": 12.0,
}


def _clamp_timeout(value: float | None, default: float) -> float:
    raw = default if value is None else float(value)
    return max(0.05, raw)


def evaluate_execution_plan(
    request: EngineRequest,
    policy: ExecutionPolicy,
    graph_stats: dict[str, Any],
    telemetry: FabricTelemetrySnapshot,
    budget: RouteBudgetProfile,
    *,
    route_profile: str = "standard",
    phase_timeouts: dict[str, float] | None = None,
) -> ExecutionPlan:
    """Evaluate request, graph stats, telemetry, and budget into an ExecutionPlan."""
    timeouts = {**_DEFAULT_TIMEOUTS, **(phase_timeouts or {})}
    effective_profile = route_profile or telemetry.route_profile or budget.route_profile
    reason_codes: list[str] = []

    slm_available = (
        effective_profile != "monolithic"
        and telemetry.slm_pool_available
        and telemetry.slm_idle_slots > 0
    )

    file_count = int(graph_stats.get("file_count", 0) or 0)
    estimated_lines = int(graph_stats.get("estimated_lines", 0) or 0)
    doc_edges = int(graph_stats.get("doc_edges", 0) or 0)
    risk_tags = list(graph_stats.get("risk_tags", []) or [])

    small_fastpath = (
        file_count <= 1 and estimated_lines <= 150 and doc_edges == 0 and len(risk_tags) == 0
    )

    if not slm_available:
        reason_codes.append("slm_pool_unavailable_or_monolithic")
    if small_fastpath:
        reason_codes.append("small_low_risk_fastpath")
    if budget.compaction_bias == "mega_context":
        reason_codes.append("mega_context_single_pass")
    elif budget.compaction_bias == "micro_slice":
        reason_codes.append("micro_slice_slm_distill")

    if slm_available and not small_fastpath:
        reason_codes.append("fmoe_full_phased_pipeline")

    enable_p1 = slm_available and (not small_fastpath or budget.compaction_bias == "micro_slice")
    enable_p2_sidecar = slm_available and not small_fastpath and telemetry.slm_idle_slots >= 2
    enable_p3_slm = slm_available and not small_fastpath
    enable_p4_slm = slm_available and (not small_fastpath or doc_edges > 0)

    def _phase(
        phase_id: str,
        name: str,
        mode: str,
        enabled: bool,
        lane: LanePriority,
        codes: tuple[str, ...] = (),
    ) -> PhaseSpec:
        return PhaseSpec(
            phase_id=phase_id,
            name=name,
            blocking_mode=mode,  # type: ignore[arg-type]
            enabled=enabled,
            timeout_seconds=_clamp_timeout(timeouts.get(phase_id), _DEFAULT_TIMEOUTS[phase_id]),
            reason_codes=codes,
            lane_priority=lane,
        )

    phases = (
        _phase("p0_graph_compact", "Graph & Compaction", "blocking", True, LanePriority.STANDARD),
        _phase(
            "p1_slm_enrich",
            "SLM Spec & Neighborhood Enrichment",
            "soft_blocking",
            enable_p1,
            LanePriority.STANDARD,
            ("slm_pool_unavailable_or_monolithic",) if not slm_available else (),
        ),
        _phase(
            "p2_primary",
            "Primary Model Execution",
            "blocking",
            True,
            LanePriority.CRITICAL_FOREGROUND,
        ),
        _phase(
            "p2_sidecar",
            "Background Sidecar Hardening",
            "background",
            enable_p2_sidecar,
            LanePriority.BACKGROUND_SIDECAR,
        ),
        _phase(
            "p3_deterministic_preflight",
            "Deterministic Preflight Guard",
            "blocking",
            True,
            LanePriority.STANDARD,
        ),
        _phase(
            "p3_slm_sanity",
            "SLM Contract & Isolation Check",
            "soft_blocking",
            enable_p3_slm,
            LanePriority.STANDARD,
        ),
        _phase(
            "p4_deterministic_audit",
            "Post-Edit Graph & Lock Audit",
            "blocking",
            True,
            LanePriority.STANDARD,
        ),
        _phase(
            "p4_slm_doc_sync",
            "SLM Stale Doc Diff Drafter",
            "soft_blocking",
            enable_p4_slm,
            LanePriority.BACKGROUND_SIDECAR,
        ),
    )

    decision_triggers: list[str] = []
    if (
        policy.sovereignty.enforcement == SovereigntyEnforcement.ENFORCE
        and not policy.sovereignty.allow_cloud
        and telemetry.local_models_count == 0
    ):
        decision_triggers.append("SOVEREIGNTY_CONFLICT")
    opts = request.options or {}
    if opts.get("architecture_boundary_shift"):
        decision_triggers.append("BOUNDARY_SHIFT")
    if opts.get("test_lock_dispute"):
        decision_triggers.append("TEST_LOCK_DISPUTE")

    attention_policy = "decision_packet" if decision_triggers else "autonomous"

    return ExecutionPlan(
        plan_id=f"plan_{uuid.uuid4().hex[:12]}",
        phases=phases,
        reason_codes=tuple(dict.fromkeys(reason_codes)),
        human_attention_policy=attention_policy,  # type: ignore[arg-type]
        decision_triggers=tuple(decision_triggers),
        compaction_bias=budget.compaction_bias,
        route_profile=effective_profile,
    )
