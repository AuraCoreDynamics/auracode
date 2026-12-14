"""Tests for TG7: Dynamic Decision Tree, PhaseRunner, StagingBuffer, and Phase 0-4 plugins."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from auracode.black.graph import CodeGraphCache
from auracode.black.store import BlackStore
from auracode.engine.core import AuraCodeEngine
from auracode.engine.decision_tree import evaluate_execution_plan
from auracode.engine.phase_runner import (
    PhaseContext,
    PhaseMode,
    PhasePluginSpec,
    PhaseRegistry,
    PhaseResult,
    PhaseRunner,
    PhaseStage,
    StagingBuffer,
    WriteAuthority,
)
from auracode.engine.phases import register_builtin_phases
from auracode.models.config import AuraCodeConfig
from auracode.models.context import FileContext, SessionContext
from auracode.models.fmoe import (
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    LanePriority,
    RouteBudgetProfile,
)
from auracode.models.request import (
    EngineRequest,
    ExecutionPolicy,
    RequestIntent,
    SovereigntyEnforcement,
    SovereigntyPolicy,
)
from auracode.routing.base import BaseRouterBackend, ModelInfo, RouteResult


def _make_request(
    *,
    prompt: str = "Update handler",
    options: dict[str, Any] | None = None,
    policy: ExecutionPolicy | None = None,
    files: list[FileContext] | None = None,
    working_dir: str = ".",
) -> EngineRequest:
    return EngineRequest(
        request_id="req_test_tg7",
        intent=RequestIntent.EDIT_CODE,
        prompt=prompt,
        context=SessionContext(
            session_id="sess_tg7",
            working_directory=working_dir,
            files=files or [],
        ),
        adapter_name="opencode",
        options=options or {},
        execution_policy=policy or ExecutionPolicy(),
    )


def _make_budget(bias: str = "balanced", limit: int = 64_000) -> RouteBudgetProfile:
    return RouteBudgetProfile(
        available_input_budget=limit,
        effective_context_limit=limit,
        remaining_input_headroom=limit,
        per_lane_input_budget=limit // 2,
        headroom_score=0.8,
        compaction_bias=bias,  # type: ignore[arg-type]
    )


class _RecordingRouter(BaseRouterBackend):
    def __init__(self, *, slow_sidecar: bool = False) -> None:
        super().__init__()
        self.slow_sidecar = slow_sidecar
        self.dispatched_lanes: list[LaneDispatchContext | None] = []

    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        return RouteResult(content="primary_ok", model_used="primary-model")

    async def dispatch_lane(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        lane_context: LaneDispatchContext | None = None,
        options: dict[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> RouteResult:
        self.dispatched_lanes.append(lane_context)
        if self.slow_sidecar and lane_context is not None:
            if lane_context.lane_priority == LanePriority.BACKGROUND_SIDECAR:
                await asyncio.sleep(5.0)
        return RouteResult(content="sidecar_ok", model_used="local-slm")

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(model_id="local-slm", provider="ollama")]

    async def health_check(self) -> bool:
        return True


def test_decision_tree_matrix() -> None:
    """Decision tree enforces monolithic bypass, fastpath, biases, and sovereignty gate."""
    req = _make_request()
    pol = ExecutionPolicy()

    # 1. Monolithic skips all SLM phases, keeps deterministic Phases 0/3/4
    mono_tel = FabricTelemetrySnapshot(
        route_profile="monolithic",
        slm_pool_available=False,
        slm_idle_slots=0,
        local_models_count=1,
    )
    mono_plan = evaluate_execution_plan(
        req,
        pol,
        {"file_count": 4, "estimated_lines": 400, "doc_edges": 1, "risk_tags": ["sql"]},
        mono_tel,
        _make_budget("balanced"),
        route_profile="monolithic",
    )
    assert "slm_pool_unavailable_or_monolithic" in mono_plan.reason_codes
    by_id = {p.phase_id: p for p in mono_plan.phases}
    assert by_id["p0_graph_compact"].enabled is True
    assert by_id["p3_deterministic_preflight"].enabled is True
    assert by_id["p4_deterministic_audit"].enabled is True
    assert by_id["p1_slm_enrich"].enabled is False
    assert by_id["p2_sidecar"].enabled is False
    assert by_id["p3_slm_sanity"].enabled is False
    assert by_id["p4_slm_doc_sync"].enabled is False

    # 2. Small low-risk single-file edit triggers small_low_risk_fastpath
    rich_tel = FabricTelemetrySnapshot(
        route_profile="hybrid-local-first",
        slm_pool_available=True,
        slm_idle_slots=3,
        local_models_count=2,
    )
    fast_plan = evaluate_execution_plan(
        req,
        pol,
        {"file_count": 1, "estimated_lines": 80, "doc_edges": 0, "risk_tags": []},
        rich_tel,
        _make_budget("balanced"),
    )
    assert "small_low_risk_fastpath" in fast_plan.reason_codes
    fast_by_id = {p.phase_id: p for p in fast_plan.phases}
    assert fast_by_id["p1_slm_enrich"].enabled is False
    assert fast_by_id["p2_sidecar"].enabled is False

    # 3. MEGA_CONTEXT vs MICRO_SLICE reason codes
    mega_plan = evaluate_execution_plan(
        req,
        pol,
        {"file_count": 3, "estimated_lines": 300, "doc_edges": 0, "risk_tags": []},
        rich_tel,
        _make_budget("mega_context", limit=200_000),
    )
    assert "mega_context_single_pass" in mega_plan.reason_codes

    micro_plan = evaluate_execution_plan(
        req,
        pol,
        {"file_count": 1, "estimated_lines": 40, "doc_edges": 0, "risk_tags": []},
        rich_tel,
        _make_budget("micro_slice", limit=8_000),
    )
    assert "micro_slice_slm_distill" in micro_plan.reason_codes
    assert {p.phase_id: p for p in micro_plan.phases}["p1_slm_enrich"].enabled is True

    # 4. Sovereignty conflict escalates to decision_packet
    sov_pol = ExecutionPolicy(
        sovereignty=SovereigntyPolicy(
            enforcement=SovereigntyEnforcement.ENFORCE,
            allow_cloud=False,
        )
    )
    no_local_tel = FabricTelemetrySnapshot(local_models_count=0)
    sov_plan = evaluate_execution_plan(req, sov_pol, {}, no_local_tel, _make_budget())
    assert sov_plan.human_attention_policy == "decision_packet"
    assert "SOVEREIGNTY_CONFLICT" in sov_plan.decision_triggers


def test_staging_buffer_symbol_mutation_invalidation() -> None:
    """StagingBuffer drops artifacts whose symbol body_sha256 mutated and keeps unchanged ones."""
    buf = StagingBuffer()
    art_a = buf.stage(
        phase_id="p2_sidecar",
        target_symbol="func_a",
        expected_body_sha256="sha_v1",
        kind="boundary_test_draft",
        content="assert func_a(0) == 0",
    )
    art_b = buf.stage(
        phase_id="p2_sidecar",
        target_symbol="func_b",
        expected_body_sha256="sha_b1",
        kind="boundary_test_draft",
        content="assert func_b(1) == 1",
    )

    dropped = buf.invalidate_mutated({"func_a": "sha_v2", "func_b": "sha_b1"})
    assert dropped == [art_a.artifact_id]
    remaining = buf.list_valid({"func_a": "sha_v2", "func_b": "sha_b1"})
    assert [a.artifact_id for a in remaining] == [art_b.artifact_id]


@pytest.mark.asyncio
async def test_sidecar_cancellation_and_cloud_isolation(tmp_path: Path) -> None:
    """Background sidecar cancels cleanly, writes zero files, and blocks cloud egress."""
    router = _RecordingRouter(slow_sidecar=True)
    req = _make_request(working_dir=str(tmp_path))
    tel = FabricTelemetrySnapshot(slm_pool_available=True, slm_idle_slots=2, local_models_count=1)
    budget = _make_budget()
    plan = evaluate_execution_plan(
        req,
        ExecutionPolicy(),
        {"file_count": 3, "estimated_lines": 300, "doc_edges": 0, "risk_tags": ["io"]},
        tel,
        budget,
    )
    runner = PhaseRunner()
    ctx = PhaseContext(
        request=req,
        policy=ExecutionPolicy(),
        plan=plan,
        budget=budget,
        telemetry=tel,
        router=router,
        workspace_root=tmp_path,
    )

    await runner.run_stage(PhaseStage.PHASE_2_SIDECAR, ctx)
    await asyncio.sleep(0.02)
    cancelled = await runner.cancel_sidecars(ctx, reason="symbol_mutated")

    assert "p2_sidecar" in cancelled
    assert ctx.cancel_events["p2_sidecar"].is_set()
    assert list(tmp_path.iterdir()) == []
    assert router.dispatched_lanes
    assert router.dispatched_lanes[0] is not None
    assert router.dispatched_lanes[0].allow_cloud_sidecar is False


@pytest.mark.asyncio
async def test_soft_blocking_timeout_degrades_gracefully(tmp_path: Path) -> None:
    """A SOFT_BLOCKING phase that times out records a DegradationNotice without crashing."""
    registry = PhaseRegistry()

    async def _slow_p1(ctx: PhaseContext) -> PhaseResult:
        await asyncio.sleep(1.0)
        return PhaseResult(
            phase_id="p1_slm_enrich",
            stage=PhaseStage.PHASE_1,
            mode=PhaseMode.SOFT_BLOCKING,
        )

    registry.register(
        PhasePluginSpec(
            phase_id="p1_slm_enrich",
            stage=PhaseStage.PHASE_1,
            mode=PhaseMode.SOFT_BLOCKING,
            requires_router_role="slm_fast",
            write_authority=WriteAuthority.NONE,
            default_timeout_s=0.05,
        ),
        _slow_p1,
    )
    req = _make_request(working_dir=str(tmp_path))
    tel = FabricTelemetrySnapshot(slm_pool_available=True, slm_idle_slots=2, local_models_count=1)
    budget = _make_budget()
    plan = evaluate_execution_plan(
        req,
        ExecutionPolicy(),
        {"file_count": 2, "estimated_lines": 200, "doc_edges": 1, "risk_tags": []},
        tel,
        budget,
        phase_timeouts={"p1_slm_enrich": 0.05},
    )
    ctx = PhaseContext(
        request=req,
        policy=ExecutionPolicy(),
        plan=plan,
        budget=budget,
        telemetry=tel,
        workspace_root=tmp_path,
    )
    results = await PhaseRunner(registry).run_stage(PhaseStage.PHASE_1, ctx)
    assert len(results) == 1
    assert results[0].status == "timed_out"
    assert results[0].degraded is True
    assert any(
        d.capability == "p1_slm_enrich" and d.actual == "timed_out" for d in ctx.degradations
    )


@pytest.mark.asyncio
async def test_phase4_stale_doc_detection_and_decision_packet(tmp_path: Path) -> None:
    """Phase 4 detects stale README sections and opens a DecisionPacket on public API edit."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    cli_file = src_dir / "cli.py"
    cli_file.write_text("def run_cli():\n    return 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# CLI\nUse `run_cli` to start.\n", encoding="utf-8")

    cache = CodeGraphCache(tmp_path)
    cache.update()

    store = BlackStore(tmp_path / ".black")
    eff = store.init_effort(project_slug="auracode", title="TG7 Doc Sync", repos=[str(tmp_path)])
    effort_id = eff["effort_id"]

    registry = PhaseRegistry()
    register_builtin_phases(registry)
    req = _make_request(working_dir=str(tmp_path))
    tel = FabricTelemetrySnapshot(slm_pool_available=False, local_models_count=1)
    budget = _make_budget()
    plan = evaluate_execution_plan(req, ExecutionPolicy(), {}, tel, budget)

    ctx = PhaseContext(
        request=req,
        policy=ExecutionPolicy(),
        plan=plan,
        budget=budget,
        telemetry=tel,
        workspace_root=tmp_path,
        effort_id=effort_id,
        tg_id="TG7",
        graph_cache=cache,
        black_store=store,
        modified_files=["src/cli.py"],
    )
    results = await PhaseRunner(registry).run_stage(PhaseStage.PHASE_4, ctx)
    assert results[0].status == "passed"
    assert results[0].findings[0]["stale_docs_count"] >= 1
    packets = store.list_decision_packets(effort_id=effort_id)
    assert any(p["trigger"] == "PUBLIC_API_DRIFT" for p in packets)


@pytest.mark.asyncio
async def test_engine_populates_execution_plan_and_phase_telemetry(tmp_path: Path) -> None:
    """AuraCodeEngine.execute attaches execution_plan and phase_telemetry to metadata."""
    (tmp_path / "mod.py").write_text("def alpha():\n    return 42\n", encoding="utf-8")
    router = _RecordingRouter()
    engine = AuraCodeEngine(AuraCodeConfig(), router)
    req = _make_request(
        options={"_enable_phased_pipeline": True},
        files=[FileContext(path="mod.py", content="def alpha():\n    return 42\n")],
        working_dir=str(tmp_path),
    )
    resp = await engine.execute(req)
    assert resp.error is None
    assert resp.execution_metadata is not None
    assert resp.execution_metadata.execution_plan is not None
    assert len(resp.execution_metadata.phase_telemetry) >= 1
