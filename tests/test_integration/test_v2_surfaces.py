"""Integration tests for TG8: EventBus bridge, REST endpoints, REPL, MCP, and parity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from auracode.black.parity import scan_code_doc_parity
from auracode.black.store import BlackStore
from auracode.engine.core import AuraCodeEngine
from auracode.mcp_server import create_mcp_server
from auracode.models.config import AuraCodeConfig
from auracode.models.context import SessionContext
from auracode.models.request import ExecutionMetadata, RequestIntent
from auracode.repl.commands import get as get_repl_command
from auracode.repl.commands import register_builtin_commands
from auracode.routing.base import BaseRouterBackend, ModelInfo, RouteResult
from auracode.shim.event_bus import MissionEventBus
from auracode.shim.server import create_app


class _StubRouter(BaseRouterBackend):
    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        return RouteResult(content="ok", model_used="stub-local")

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(model_id="stub-local", provider="local")]

    async def health_check(self) -> bool:
        return True


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def test_event_bus_bridge_black_events_cursor_safe(tmp_path: Path) -> None:
    """MissionEventBus.bridge_black_events advances cursor monotonically with zero duplicates."""
    store = BlackStore(tmp_path / ".black")
    eff = store.init_effort(project_slug="auracode", title="Bridge Test", repos=[str(tmp_path)])
    eff_id = eff["effort_id"]
    store.open_decision_packet(
        effort_id=eff_id,
        trigger="BOUNDARY_SHIFT",
        summary="Check bridge",
        options=[{"option_id": "ok", "label": "OK"}],
    )

    bus = MissionEventBus()
    seq1 = bus.bridge_black_events(store, effort_id=eff_id)
    assert seq1 > 0
    first_count = len(bus.get_recent_events(limit=50))
    assert first_count >= 1
    assert all(e["type"].startswith("black.") for e in bus.get_recent_events(limit=50))

    # Re-polling from seq1 produces zero duplicates
    seq2 = bus.bridge_black_events(store, since_seq=seq1, effort_id=eff_id)
    assert seq2 == seq1
    assert len(bus.get_recent_events(limit=50)) == first_count


@pytest.mark.asyncio
async def test_shim_decision_packets_and_amendments_endpoints(tmp_path: Path) -> None:
    """REST endpoints list/resolve DecisionPackets and propose/inject Amendments with auth."""
    store = BlackStore(tmp_path / ".black")
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        "# Plan\n```json black-manifest\n"
        '{"schema_version": "2.4", "repos": ["auracode"], "task_groups": ['
        '{"tg_id": "TG1", "wave": 0, "profile": "domain-builder", '
        '"write_globs": ["src/a.py"], "produces": [], "consumes": []}'
        "]}\n```\n",
        encoding="utf-8",
    )
    eff = store.init_effort(
        project_slug="auracode",
        title="REST Test",
        repos=[str(tmp_path)],
        plan_path=plan_file,
    )
    eff_id = eff["effort_id"]
    pkt = store.open_decision_packet(
        effort_id=eff_id,
        trigger="BOUNDARY_SHIFT",
        summary="Boundary shifted",
        options=[{"option_id": "approve", "label": "Approve"}],
    )

    bus = MissionEventBus()
    cfg = AuraCodeConfig(auth_token="secret-token")
    engine = AuraCodeEngine(cfg, _StubRouter(), event_bus=bus)
    app = create_app(engine)
    app["black_store"] = store
    app["event_bus"] = bus

    async with TestClient(TestServer(app)) as client:
        # 401 when auth_token is missing
        unauth = await client.get("/api/decision-packets")
        assert unauth.status == 401

        headers = {"Authorization": "Bearer secret-token"}
        lst = await client.get(f"/api/decision-packets?effort_id={eff_id}", headers=headers)
        assert lst.status == 200
        lst_data = await lst.json()
        assert lst_data["count"] == 1

        # 400 on malformed JSON
        bad = await client.post(
            f"/api/decision-packets/{pkt['packet_id']}/resolve",
            data="{not-json",
            headers=headers,
        )
        assert bad.status == 400

        res = await client.post(
            f"/api/decision-packets/{pkt['packet_id']}/resolve",
            json={"chosen_option_id": "approve", "status": "RESOLVED"},
            headers=headers,
        )
        assert res.status == 200
        assert (await res.json())["status"] == "RESOLVED"

        # Amendments: POST -> GET -> inject
        prop = await client.post(
            "/api/amendments",
            json={
                "effort_id": eff_id,
                "title": "Add helper",
                "workstreams": [{"name": "ws1", "touched_file_hints": ["src/b.py"]}],
            },
            headers=headers,
        )
        assert prop.status == 200
        amd_id = (await prop.json())["amendment_id"]

        get_amd = await client.get(f"/api/amendments?effort_id={eff_id}", headers=headers)
        assert get_amd.status == 200
        assert (await get_amd.json())["count"] == 1

        inj = await client.post(
            f"/api/amendments/{amd_id}/inject",
            json={"effort_id": eff_id, "auto_approve": True},
            headers=headers,
        )
        assert inj.status == 200
        assert (await inj.json())["amendment_id"] == amd_id


@pytest.mark.asyncio
async def test_repl_profile_decision_and_enriched_trace(tmp_path: Path) -> None:
    """REPL /profile, /decision, and /trace return structured v2.0 output."""
    store = BlackStore(tmp_path / ".black")
    eff = store.init_effort(project_slug="auracode", title="REPL Test", repos=[str(tmp_path)])
    store.open_decision_packet(
        effort_id=eff["effort_id"],
        trigger="BOUNDARY_SHIFT",
        summary="Check REPL",
        options=[{"option_id": "ok", "label": "OK"}],
    )

    class _DummyConsole:
        def __init__(self) -> None:
            self.engine = AuraCodeEngine(AuraCodeConfig(), _StubRouter())
            self._black_store = store
            self._last_execution_metadata = ExecutionMetadata(
                execution_plan={
                    "route_profile": "monolithic",
                    "compaction_bias": "balanced",
                    "reason_codes": ["slm_pool_unavailable_or_monolithic"],
                    "phases": [
                        {"phase_id": "p0_graph_compact", "enabled": True},
                        {"phase_id": "p1_slm_enrich", "enabled": False},
                    ],
                },
                phase_telemetry=[
                    {
                        "phase_id": "p0_graph_compact",
                        "status": "passed",
                        "mode": "blocking",
                        "duration_ms": 5,
                    }
                ],
            )

    register_builtin_commands()
    prof_cmd = get_repl_command("profile")
    dec_cmd = get_repl_command("decision")
    trace_cmd = get_repl_command("trace")
    assert prof_cmd is not None and dec_cmd is not None and trace_cmd is not None

    console = _DummyConsole()
    prof_list = await prof_cmd.handler(console, "")
    assert prof_list is not None and "monolithic" in prof_list

    prof_set = await prof_cmd.handler(console, "monolithic")
    assert prof_set is not None and "monolithic" in prof_set
    assert console.engine.config.route_profile == "monolithic"

    dec_list = await dec_cmd.handler(console, "list")
    assert dec_list is not None and "BOUNDARY_SHIFT" in dec_list

    trace_out = await trace_cmd.handler(console, "")
    assert trace_out is not None
    assert "ExecutionPlan: profile=monolithic" in trace_out
    assert "p0_graph_compact: status=passed" in trace_out


@pytest.mark.asyncio
async def test_mcp_server_registers_and_executes_v2_tools(tmp_path: Path) -> None:
    """Reverse-MCP server exposes v2.0 context slice, amendment, and packet tools."""
    (tmp_path / "mod.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    engine = AuraCodeEngine(AuraCodeConfig(), _StubRouter())
    server = create_mcp_server(engine)
    assert server is not None, "FastMCP server should be created when mcp is installed"

    tools = {t.name: t for t in await server.list_tools()}
    for name in (
        "auracode_context_slice",
        "auracode_propose_amendment",
        "auracode_inject_amendment",
        "auracode_decision_packets",
    ):
        assert name in tools

    res = await server.call_tool(
        "auracode_context_slice",
        {"seed_paths": ["mod.py"], "root_dir": str(tmp_path)},
    )
    payload_text = res[0][0].text if isinstance(res, tuple) else res[0].text
    parsed = json.loads(payload_text)
    assert "compaction_bias" in parsed
    assert "stable_prefix" in parsed


def test_code_doc_parity_zero_disparities() -> None:
    """Code-vs-docs parity scan reports 0 disparities across the repository."""
    res = scan_code_doc_parity(_repo_root())
    assert res["disparities_count"] == 0, f"Disparities: {res['disparities']}"
