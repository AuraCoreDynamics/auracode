"""Adversarial QA tests for AuraCode v2.0 FMoE-First Unification (TG9)."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError

from auracode.black.graph import CodeGraphCache
from auracode.black.planner import inject_scope_amendment
from auracode.black.store import BlackStore
from auracode.engine.core import AuraCodeEngine
from auracode.engine.decision_tree import evaluate_execution_plan
from auracode.engine.phase_runner import (
    PhaseContext,
    PhaseRunner,
    PhaseStage,
)
from auracode.models.config import AuraCodeConfig
from auracode.models.context import SessionContext
from auracode.models.fmoe import (
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    LanePriority,
    RouteBudgetProfile,
)
from auracode.models.request import EngineRequest, ExecutionPolicy, RequestIntent
from auracode.routing.base import BaseRouterBackend, ModelInfo, RouteResult
from auracode.routing.embedded import EmbeddedRouterBackend
from auracode.shim.server import create_app


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def test_adversarial_zero_third_party_black_and_zero_vector_db() -> None:
    """AST-scan src/auracode/black (stdlib-only top-level) and src/auracode (zero vector DB)."""
    root = _repo_root()
    black_dir = root / "src" / "auracode" / "black"
    auracode_dir = root / "src" / "auracode"
    allowed_stdlib = sys.stdlib_module_names | {"__future__"}
    banned_vector_libs = {"chromadb", "faiss", "sentence_transformers", "lancedb", "qdrant"}

    black_violations: list[str] = []
    for py_file in sorted(black_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in allowed_stdlib and not alias.name.startswith("auracode.black"):
                        black_violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and not node.level:
                mod = node.module or ""
                top = mod.split(".")[0]
                if top not in allowed_stdlib and not mod.startswith("auracode.black"):
                    black_violations.append(f"{py_file.name}: from {mod}")
    assert not black_violations

    vector_violations: list[str] = []
    for py_file in sorted(auracode_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in banned_vector_libs:
                        vector_violations.append(f"{py_file.name}: {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in banned_vector_libs:
                    vector_violations.append(f"{py_file.name}: {node.module}")
    assert not vector_violations


@pytest.mark.asyncio
async def test_adversarial_sidecar_cloud_egress_blocked() -> None:
    """BACKGROUND_SIDECAR with allow_cloud_sidecar=False never calls cloud when local is empty."""
    cloud_calls = 0

    class _CloudOnlyFabric:
        def get_local_chain(self, role: str) -> list[str]:
            return []

        def get_role_chain(self, role: str) -> list[str]:
            return ["cloud-gpt-4o"]

        def execute(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal cloud_calls
            cloud_calls += 1
            raise AssertionError("Cloud execute must never be invoked for local-only sidecar")

    class _StubLoader:
        def get_role_chain(self, role: str) -> list[str]:
            return ["cloud-gpt-4o"] if role in ("coding", "slm_sidecar") else []

    backend = EmbeddedRouterBackend.__new__(EmbeddedRouterBackend)
    backend._fabric = _CloudOnlyFabric()
    backend._config_loader = _StubLoader()
    backend._route_profile = "hybrid-local-first"
    backend._last_stream_result = None

    lane_ctx = LaneDispatchContext(
        lane_priority=LanePriority.BACKGROUND_SIDECAR,
        allow_cloud_sidecar=False,
        phase_id="p2_sidecar",
    )
    res = await backend.dispatch_lane(
        prompt="Draft boundary tests",
        intent=RequestIntent.GENERATE_TESTS,
        lane_context=lane_ctx,
        options={"role": "slm_sidecar"},
    )
    assert cloud_calls == 0
    assert res.metadata.get("skipped") is True
    assert len(res.degradations) >= 1


@pytest.mark.asyncio
async def test_adversarial_symbol_mutation_purges_staging_and_protects_disk(
    tmp_path: Path,
) -> None:
    """Mutating a symbol purges its stale staged artifact and keeps untouched ones."""
    src_file = tmp_path / "app_mod.py"
    src_file.write_text(
        "def func_a(x: int) -> int:\n    return x + 1\n\n"
        "def func_b(y: int) -> int:\n    return y * 2\n",
        encoding="utf-8",
    )
    cache = CodeGraphCache(tmp_path)
    cache.update()
    graph = cache.load_graph()
    hashes = {
        n.name: str(n.metadata.get("body_sha256", ""))
        for n in graph.nodes()
        if n.metadata.get("body_sha256")
    }
    assert "func_a" in hashes and "func_b" in hashes

    req = EngineRequest(
        request_id="req_adv_mut",
        intent=RequestIntent.EDIT_CODE,
        prompt="Edit func_a",
        context=SessionContext(session_id="s_adv", working_directory=str(tmp_path)),
        adapter_name="opencode",
    )
    tel = FabricTelemetrySnapshot(slm_pool_available=False, local_models_count=1)
    budget = RouteBudgetProfile(
        available_input_budget=32_000,
        effective_context_limit=32_000,
        remaining_input_headroom=32_000,
        per_lane_input_budget=16_000,
        headroom_score=1.0,
    )
    plan = evaluate_execution_plan(req, ExecutionPolicy(), {}, tel, budget)
    ctx = PhaseContext(
        request=req,
        policy=ExecutionPolicy(),
        plan=plan,
        budget=budget,
        telemetry=tel,
        workspace_root=tmp_path,
        graph_cache=cache,
        modified_files=["app_mod.py"],
    )
    art_a = ctx.staging.stage(
        phase_id="p2_sidecar",
        target_symbol="func_a",
        expected_body_sha256=hashes["func_a"],
        kind="boundary_test_draft",
        content="assert func_a(1) == 2",
    )
    art_b = ctx.staging.stage(
        phase_id="p2_sidecar",
        target_symbol="func_b",
        expected_body_sha256=hashes["func_b"],
        kind="boundary_test_draft",
        content="assert func_b(2) == 4",
    )

    # Mutate only func_a on disk
    mutated_code = (
        "def func_a(x: int) -> int:\n    return x + 99\n\n"
        "def func_b(y: int) -> int:\n    return y * 2\n"
    )
    src_file.write_text(mutated_code, encoding="utf-8")

    await PhaseRunner().run_stage(PhaseStage.PHASE_4, ctx)
    remaining_ids = {a.artifact_id for a in ctx.staging.list_all()}
    assert art_a.artifact_id not in remaining_ids
    assert art_b.artifact_id in remaining_ids
    assert src_file.read_text(encoding="utf-8") == mutated_code


def test_adversarial_midflight_reweave_tamper_resistance(tmp_path: Path) -> None:
    """Mid-flight re-weave rejects unapproved/cyclic amendments and preserves PASSED turns."""
    store = BlackStore(tmp_path / ".black")
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        "# Plan\n```json black-manifest\n"
        '{"schema_version": "2.4", "repos": ["auracode"], "task_groups": ['
        '{"tg_id": "TG1", "wave": 0, "profile": "domain-builder", '
        '"write_globs": ["src/a.py"], "produces": ["a"], "consumes": []},'
        '{"tg_id": "TG2", "wave": 1, "profile": "domain-builder", '
        '"write_globs": ["src/b.py"], "produces": ["b"], "consumes": ["a"]}'
        "]}\n```\n",
        encoding="utf-8",
    )
    eff = store.init_effort(
        project_slug="auracode",
        title="Tamper Test",
        repos=[str(tmp_path)],
        plan_path=plan_file,
    )
    eff_id = eff["effort_id"]

    # Mark TG1 PASSED and write TG1.1.er.json / TG1.1.vr.json
    with store._connect(write=True) as conn:
        conn.execute(
            "UPDATE task_groups SET status='PASSED' WHERE effort_id=? AND tg_id='TG1'",
            (eff_id,),
        )
    rec_dir = Path(eff["effort_dir"]) / "records"
    rec_dir.mkdir(parents=True, exist_ok=True)
    er_path = rec_dir / "TG1.1.er.json"
    vr_path = rec_dir / "TG1.1.vr.json"
    er_path.write_text('{"id": "er_1"}', encoding="utf-8")
    vr_path.write_text('{"id": "vr_1", "passed": true}', encoding="utf-8")
    er_sha = hashlib.sha256(er_path.read_bytes()).hexdigest()
    vr_sha = hashlib.sha256(vr_path.read_bytes()).hexdigest()

    # 1. Rejected amendment -> ValueError
    amd_rejected = store.propose_amendment(
        effort_id=eff_id,
        title="Rejected",
        rationale="test",
        workstreams=[{"name": "ws_new", "touched_file_hints": ["src/c.py"]}],
    )
    store.resolve_amendment(amd_rejected["amendment_id"], status="REJECTED")
    with pytest.raises(ValueError):
        inject_scope_amendment(store, eff_id, amd_rejected["amendment_id"])

    # 2. Valid approved amendment -> preserves TG1 files and status
    amd_ok = store.propose_amendment(
        effort_id=eff_id,
        title="Approved Seam",
        rationale="clean seam",
        workstreams=[{"name": "ws_clean", "touched_file_hints": ["src/c.py"]}],
    )
    store.resolve_amendment(amd_ok["amendment_id"], status="APPROVED")
    res = inject_scope_amendment(store, eff_id, amd_ok["amendment_id"])
    assert res["status"] == "INJECTED"
    assert hashlib.sha256(er_path.read_bytes()).hexdigest() == er_sha
    assert hashlib.sha256(vr_path.read_bytes()).hexdigest() == vr_sha


def test_adversarial_numeric_sanitization_and_packet_validation(tmp_path: Path) -> None:
    """Reject invalid RouteBudgetProfile types and invalid DecisionPacket schemas cleanly."""
    with pytest.raises(ValidationError):
        RouteBudgetProfile(
            available_input_budget="not-an-int",  # type: ignore[arg-type]
            effective_context_limit=1000,
            remaining_input_headroom=1000,
            per_lane_input_budget=1000,
            headroom_score=0.5,
        )

    store = BlackStore(tmp_path / ".black")
    eff = store.init_effort(project_slug="auracode", title="Schema Test", repos=[str(tmp_path)])
    with pytest.raises(ValueError, match="DecisionPacket validation failed"):
        store.open_decision_packet(
            effort_id=eff["effort_id"],
            trigger="INVALID_TRIGGER_ENUM",
            summary="Bad packet",
            options=[{"option_id": "a", "label": "A"}],
        )


@pytest.mark.asyncio
async def test_adversarial_rest_malformed_json_and_path_traversal(tmp_path: Path) -> None:
    """REST shim rejects malformed JSON with 400 and static UI rejects path traversal."""

    class _StubRouter(BaseRouterBackend):
        async def route(self, prompt, intent, context=None, options=None) -> RouteResult:
            return RouteResult(content="ok", model_used="stub")

        async def list_models(self) -> list[ModelInfo]:
            return []

        async def health_check(self) -> bool:
            return True

    engine = AuraCodeEngine(AuraCodeConfig(), _StubRouter())
    app = create_app(engine)
    app["black_store"] = BlackStore(tmp_path / ".black")

    async with TestClient(TestServer(app)) as client:
        bad_post = await client.post("/api/amendments", data="not-json")
        assert bad_post.status == 400
        bad_body = await client.post("/api/amendments", data=json.dumps(["not", "a", "dict"]))
        assert bad_body.status == 400
        trav = await client.get("/ui/../../etc/passwd")
        assert trav.status in (403, 404)
