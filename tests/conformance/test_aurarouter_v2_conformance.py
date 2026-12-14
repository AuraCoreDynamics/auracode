"""Live-wire AuraRouter v0.7+ conformance tests (zero mocks)."""

from __future__ import annotations

from pathlib import Path

import pytest

aurarouter = pytest.importorskip("aurarouter")

from aurarouter.config import ConfigLoader  # noqa: E402
from aurarouter.fabric import ComputeFabric  # noqa: E402

from auracode.black.graph import CodeGraphCache  # noqa: E402
from auracode.engine.compactor import ContextCompactor  # noqa: E402
from auracode.engine.decision_tree import evaluate_execution_plan  # noqa: E402
from auracode.models.context import SessionContext  # noqa: E402
from auracode.models.request import (  # noqa: E402
    EngineRequest,
    ExecutionPolicy,
    RequestIntent,
    SovereigntyEnforcement,
    SovereigntyPolicy,
)
from auracode.routing.embedded import EmbeddedRouterBackend  # noqa: E402


def _write_config(tmp_path: Path, yaml_text: str) -> ConfigLoader:
    cfg_path = tmp_path / "auraconfig.yaml"
    cfg_path.write_text(yaml_text, encoding="utf-8")
    return ConfigLoader(config_path=str(cfg_path))


@pytest.mark.asyncio
async def test_conformance_monolithic_profile_live_fabric(tmp_path: Path) -> None:
    """Real ConfigLoader + ComputeFabric under monolithic disables SLM phases."""
    loader = _write_config(
        tmp_path,
        """
fmoe:
  route_profile: monolithic
models:
  local_main:
    provider: ollama
    model_name: qwen2.5-coder:7b
    endpoint: http://127.0.0.1:11434
    context_limit: 32768
roles:
  coding:
    - local_main
  router:
    - local_main
""",
    )
    fabric = ComputeFabric(loader)
    backend = EmbeddedRouterBackend.__new__(EmbeddedRouterBackend)
    backend._fabric = fabric
    backend._config_loader = loader
    backend._route_profile = "monolithic"
    backend._last_stream_result = None

    telemetry = await backend.get_fabric_telemetry()
    assert telemetry.route_profile == "monolithic"
    assert telemetry.slm_pool_available is False
    assert telemetry.slm_idle_slots == 0

    budget = await backend.negotiate_budget(role="coding", estimated_tokens=500)
    req = EngineRequest(
        request_id="conf_mono",
        intent=RequestIntent.EDIT_CODE,
        prompt="Refactor helper",
        adapter_name="opencode",
    )
    plan = evaluate_execution_plan(
        req,
        ExecutionPolicy(),
        {"file_count": 3, "estimated_lines": 250, "doc_edges": 1, "risk_tags": ["io"]},
        telemetry,
        budget,
        route_profile="monolithic",
    )
    by_id = {p.phase_id: p for p in plan.phases}
    assert by_id["p0_graph_compact"].enabled is True
    assert by_id["p3_deterministic_preflight"].enabled is True
    assert by_id["p4_deterministic_audit"].enabled is True
    assert by_id["p1_slm_enrich"].enabled is False
    assert by_id["p2_sidecar"].enabled is False


@pytest.mark.asyncio
async def test_conformance_free_tier_burst_mega_vs_micro_slice(tmp_path: Path) -> None:
    """Real ComputeFabric negotiates MEGA_CONTEXT vs MICRO_SLICE for 256k vs 8k models."""
    loader = _write_config(
        tmp_path,
        """
fmoe:
  route_profile: standard
models:
  nim_256k:
    provider: openapi
    model_name: deepseek-r1
    endpoint: https://integrate.api.nvidia.com/v1
    context_limit: 256000
    tags: [cloud]
  groq_8k:
    provider: openapi
    model_name: llama-3.1-8b-instant
    endpoint: https://api.groq.com/openai/v1
    context_limit: 8192
    tags: [cloud]
roles:
  reasoning:
    - nim_256k
  coding:
    - groq_8k
  router:
    - groq_8k
""",
    )
    fabric = ComputeFabric(loader)
    backend = EmbeddedRouterBackend.__new__(EmbeddedRouterBackend)
    backend._fabric = fabric
    backend._config_loader = loader
    backend._route_profile = "free-tier-burst"
    backend._last_stream_result = None

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        "def process_order(order_id: int) -> int:\n    total = order_id * 10\n    return total\n",
        encoding="utf-8",
    )
    cache = CodeGraphCache(repo)
    cache.update()
    compactor = ContextCompactor(cache=cache, project_root=repo)

    reasoning_budget = await backend.negotiate_budget(role="reasoning", estimated_tokens=1_000)
    coding_budget = await backend.negotiate_budget(role="coding", estimated_tokens=1_000)
    assert reasoning_budget.compaction_bias == "mega_context"
    assert coding_budget.compaction_bias == "micro_slice"

    mega_slice = compactor.compact(reasoning_budget, explicit_files=["service.py"])
    micro_slice = compactor.compact(coding_budget, explicit_files=["service.py"])
    assert mega_slice.compaction_bias == "mega_context"
    assert micro_slice.compaction_bias == "micro_slice"
    assert any("process_order" in sym for sym in mega_slice.escalated_symbols)


@pytest.mark.asyncio
async def test_conformance_sovereign_ddil_escalates_without_local_models(tmp_path: Path) -> None:
    """Cloud-only fabric with ENFORCE + allow_cloud=False escalates to decision_packet."""
    loader = _write_config(
        tmp_path,
        """
models:
  cloud_only:
    provider: openapi
    model_name: gpt-4o
    endpoint: https://api.openai.com/v1
    context_limit: 128000
    tags: [cloud]
roles:
  coding:
    - cloud_only
  router:
    - cloud_only
""",
    )
    fabric = ComputeFabric(loader)
    backend = EmbeddedRouterBackend.__new__(EmbeddedRouterBackend)
    backend._fabric = fabric
    backend._config_loader = loader
    backend._route_profile = "sovereign-ddil"
    backend._last_stream_result = None

    telemetry = await backend.get_fabric_telemetry()
    budget = await backend.negotiate_budget(role="coding", estimated_tokens=200)
    assert telemetry.local_models_count == 0

    req = EngineRequest(
        request_id="conf_sov",
        intent=RequestIntent.EDIT_CODE,
        prompt="Edit classified module",
        context=SessionContext(session_id="s_conf", working_directory=str(tmp_path)),
        adapter_name="opencode",
    )
    policy = ExecutionPolicy(
        sovereignty=SovereigntyPolicy(
            enforcement=SovereigntyEnforcement.ENFORCE,
            allow_cloud=False,
        )
    )
    plan = evaluate_execution_plan(
        req,
        policy,
        {"file_count": 1, "estimated_lines": 20},
        telemetry,
        budget,
        route_profile="sovereign-ddil",
    )
    assert plan.human_attention_policy == "decision_packet"
    assert "SOVEREIGNTY_CONFLICT" in plan.decision_triggers
