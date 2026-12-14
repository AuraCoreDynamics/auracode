"""Phase 0 contract lock tests for AuraCode v2.0 FMoE-First Unification."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from auracode.black import get_registry_path, get_schema_path
from auracode.black.validators import validate_against_schema, validate_json_file
from auracode.models.config import AuraCodeConfig
from auracode.models.fmoe import (
    CompactedContextSlice,
    DecisionPacket,
    ExecutionPlan,
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    LanePriority,
    PhaseSpec,
    RouteBudgetProfile,
    ScopeAmendmentProposal,
)
from auracode.models.request import ExecutionMetadata, RequestIntent
from auracode.routing.base import BaseRouterBackend, ModelInfo, RouteResult


class _DummyBackend(BaseRouterBackend):
    def __init__(self) -> None:
        super().__init__()
        self.last_options: dict[str, Any] | None = None

    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context=None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        self.last_options = options
        return RouteResult(content="ok", model_used="dummy-local")

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(model_id="dummy-local", provider="local")]

    async def health_check(self) -> bool:
        return True


def test_new_black_schemas_registered_and_valid(tmp_path: Path) -> None:
    """scope-amendment and decision-packet schemas resolve and validate payloads."""
    for name in ("scope-amendment", "decision-packet"):
        schema_path = get_schema_path(name)
        assert schema_path.is_file()
        parsed = json.loads(schema_path.read_text(encoding="utf-8"))
        assert parsed["type"] == "object"

    registry_text = get_registry_path().read_text(encoding="utf-8")
    assert "scope-amendment.schema.json" in registry_text
    assert "decision-packet.schema.json" in registry_text

    valid_amendment = {
        "amendment_id": "amd_001",
        "effort_id": "eff_001",
        "title": "Add telemetry hook",
        "rationale": "Needed for Phase 4 sync",
        "status": "PROPOSED",
        "workstreams": [
            {
                "name": "hook-stream",
                "touched_file_hints": ["src/auracode/engine/phases/p4_consolidate_sync.py"],
            }
        ],
        "created_at": "2026-12-14T00:00:00Z",
    }
    assert validate_against_schema(valid_amendment, "scope-amendment") == []

    amd_file = tmp_path / "amendment.json"
    amd_file.write_text(json.dumps(valid_amendment), encoding="utf-8")
    assert validate_json_file(amd_file, "scope-amendment") == (True, [])

    valid_packet = {
        "packet_id": "pkt_001",
        "effort_id": "eff_001",
        "trigger": "BOUNDARY_SHIFT",
        "summary": "Public CLI signature change detected",
        "status": "OPEN",
        "options": [{"option_id": "opt_a", "label": "Approve", "recommended": True}],
        "created_at": "2026-12-14T00:00:00Z",
    }
    pkt_file = tmp_path / "packet.json"
    pkt_file.write_text(json.dumps(valid_packet), encoding="utf-8")
    assert validate_json_file(pkt_file, "decision-packet") == (True, [])

    invalid_packet = {"packet_id": "pkt_bad"}
    assert validate_against_schema(invalid_packet, "decision-packet")


def test_fmoe_models_are_frozen() -> None:
    """All v2.0 FMoE models are immutable (frozen=True)."""
    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.BACKGROUND_SIDECAR,
        allow_cloud_sidecar=False,
        focus_symbols=("ContextCompactor",),
    )
    budget = RouteBudgetProfile(
        available_input_budget=12_000,
        effective_context_limit=16_000,
        remaining_input_headroom=12_000,
        per_lane_input_budget=6_000,
        headroom_score=0.75,
        compaction_bias="micro_slice",
    )
    telemetry = FabricTelemetrySnapshot(slm_pool_available=True, slm_idle_slots=2)
    slice_obj = CompactedContextSlice(stable_prefix="prefix", volatile_tail="tail")
    phase = PhaseSpec(phase_id="p0", name="Graph & Compact", blocking_mode="blocking")
    plan = ExecutionPlan(plan_id="plan_1", phases=(phase,))
    amendment = ScopeAmendmentProposal(amendment_id="a1", effort_id="e1", title="Amend")
    packet = DecisionPacket(
        packet_id="p1",
        effort_id="e1",
        trigger="BOUNDARY_SHIFT",
        summary="Boundary shifted",
    )

    for model, field, new_val in [
        (lane_ctx, "allow_cloud_sidecar", True),
        (budget, "compaction_bias", "balanced"),
        (telemetry, "slm_idle_slots", 0),
        (slice_obj, "truncated", True),
        (phase, "enabled", False),
        (plan, "route_profile", "monolithic"),
        (amendment, "status", "APPROVED"),
        (packet, "status", "RESOLVED"),
    ]:
        with pytest.raises(ValidationError):
            setattr(model, field, new_val)


def test_request_and_config_backwards_compatible_defaults() -> None:
    """ExecutionMetadata and AuraCodeConfig preserve backwards-compatible defaults."""
    meta = ExecutionMetadata()
    assert meta.execution_plan is None
    assert meta.phase_telemetry == []

    cfg = AuraCodeConfig()
    assert cfg.route_profile == "standard"
    assert cfg.phase_timeouts == {}


@pytest.mark.asyncio
async def test_base_router_backend_v2_defaults() -> None:
    """BaseRouterBackend provides deterministic defaults for v2.0 async methods."""
    backend = _DummyBackend()

    micro = await backend.negotiate_budget(estimated_tokens=90_000, context_limit=100_000)
    assert micro.compaction_bias == "micro_slice"

    mega = await backend.negotiate_budget(estimated_tokens=10_000, context_limit=200_000)
    assert mega.compaction_bias == "mega_context"

    telemetry = await backend.get_fabric_telemetry()
    assert telemetry.local_models_count == 1
    assert telemetry.slm_pool_available is False

    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.STANDARD,
        system_prefix="SYS",
        static_prefix_chars=3,
        focus_symbols=("foo",),
    )
    res = await backend.dispatch_lane("hello", RequestIntent.CHAT, lane_context=lane_ctx)
    assert res.content == "ok"
    assert backend.last_options is not None
    assert backend.last_options["system_prefix"] == "SYS"
    assert backend.last_options["focus_symbols"] == ["foo"]

    cancel_ev = asyncio.Event()
    cancel_ev.set()
    cancelled = await backend.dispatch_lane(
        "hello", RequestIntent.CHAT, lane_context=lane_ctx, cancel_event=cancel_ev
    )
    assert cancelled.model_used == "cancelled"
    assert cancelled.metadata["skipped"] is True
