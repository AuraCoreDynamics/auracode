"""Frozen Phase 0 domain contracts for AuraCode v2.0 FMoE-First Unification."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class LanePriority(StrEnum):
    """Scheduling and isolation priority for an FMoE dispatch lane."""

    CRITICAL_FOREGROUND = "critical_foreground"
    STANDARD = "standard"
    BACKGROUND_SIDECAR = "background_sidecar"


class LaneDispatchContext(BaseModel):
    """Typed context attached to a lane-aware router dispatch."""

    model_config = ConfigDict(frozen=True)

    lane_priority: LanePriority = LanePriority.STANDARD
    allow_cloud_sidecar: bool = False
    phase_id: str | None = None
    task_group_id: str | None = None
    symbol_sha256: str | None = None
    timeout_seconds: float | None = None
    system_prefix: str | None = None
    static_prefix_chars: int = 0
    focus_symbols: tuple[str, ...] = ()


class RouteBudgetProfile(BaseModel):
    """Normalized budget negotiation snapshot from ComputeFabric or fallback."""

    model_config = ConfigDict(frozen=True)

    available_input_budget: int
    effective_context_limit: int
    remaining_input_headroom: int
    per_lane_input_budget: int
    headroom_score: float
    recommended_concurrency_slots: int = 1
    is_cloud: bool = False
    unbounded: bool = False
    fits_budget: bool = True
    route_profile: str = "standard"
    compaction_bias: Literal["micro_slice", "balanced", "mega_context"] = "balanced"


class FabricTelemetrySnapshot(BaseModel):
    """Live FMoE fabric availability and SLM pool telemetry."""

    model_config = ConfigDict(frozen=True)

    route_profile: str = "standard"
    slm_pool_available: bool = False
    slm_idle_slots: int = 0
    cloud_available: bool = False
    local_models_count: int = 0
    cloud_models_count: int = 0
    recommended_concurrency_slots: int = 1
    metadata: dict[str, Any] = {}


class CompactedContextSlice(BaseModel):
    """Budget-aware context slice split into cache-stable prefix and volatile tail."""

    model_config = ConfigDict(frozen=True)

    stable_prefix: str = ""
    volatile_tail: str = ""
    focus_symbols: tuple[str, ...] = ()
    escalated_symbols: tuple[str, ...] = ()
    included_files: tuple[str, ...] = ()
    linked_docs: tuple[str, ...] = ()
    estimated_tokens: int = 0
    compaction_bias: Literal["micro_slice", "balanced", "mega_context"] = "balanced"
    truncated: bool = False
    slice_sha256: str = ""
    degradations: tuple[str, ...] = ()


class PhaseSpec(BaseModel):
    """Specification for a single execution phase in an ExecutionPlan."""

    model_config = ConfigDict(frozen=True)

    phase_id: str
    name: str
    blocking_mode: Literal["blocking", "soft_blocking", "background"] = "blocking"
    enabled: bool = True
    timeout_seconds: float | None = None
    reason_codes: tuple[str, ...] = ()
    lane_priority: LanePriority = LanePriority.STANDARD


class ExecutionPlan(BaseModel):
    """Deterministic phase execution plan produced by the decision tree."""

    model_config = ConfigDict(frozen=True)

    plan_id: str
    phases: tuple[PhaseSpec, ...] = ()
    reason_codes: tuple[str, ...] = ()
    human_attention_policy: Literal["autonomous", "decision_packet"] = "autonomous"
    decision_triggers: tuple[str, ...] = ()
    compaction_bias: Literal["micro_slice", "balanced", "mega_context"] = "balanced"
    route_profile: str = "standard"


class ScopeAmendmentProposal(BaseModel):
    """Proposal to amend unexecuted Task Groups mid-flight."""

    model_config = ConfigDict(frozen=True)

    amendment_id: str
    effort_id: str
    title: str
    rationale: str = ""
    status: Literal["PROPOSED", "APPROVED", "INJECTED", "REJECTED"] = "PROPOSED"
    workstreams: tuple[dict[str, Any], ...] = ()
    affected_task_groups: tuple[str, ...] = ()
    spawned_task_groups: tuple[str, ...] = ()
    proposed_by: str = "co-architect"
    resolved_by: str | None = None
    resolution_notes: str | None = None
    created_at: str = ""
    resolved_at: str | None = None


class DecisionPacket(BaseModel):
    """Structured Co-Architect decision request for boundary or policy escalations."""

    model_config = ConfigDict(frozen=True)

    packet_id: str
    effort_id: str
    task_group_id: str | None = None
    phase_id: str | None = None
    trigger: str
    summary: str
    context: dict[str, Any] = {}
    options: tuple[dict[str, Any], ...] = ()
    status: Literal["OPEN", "RESOLVED", "DISMISSED"] = "OPEN"
    chosen_option: str | None = None
    resolution_notes: str | None = None
    created_at: str = ""
    resolved_at: str | None = None
