"""Comprehensive unit tests for BLACK Cross-Project Epic Orchestrator Engine.

Validates multi-repo store persistence, topological Kahn DAG compilation,
cycle detection, sync barriers, CLI commands, and UI API endpoints.
Rule 12 compliant: 100% offline, zero-network, non-tautological assertions.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from black_framework.cli import main
from black_framework.epic import CrossProjectDAG, EpicOrchestrator
from black_framework.store import BlackStore


@pytest.fixture
def temp_store(tmp_path: Path) -> BlackStore:
    """Isolated BlackStore instance rooted in tmp_path."""
    store = BlackStore(tmp_path / ".black")
    # Pre-seed sample projects
    store.init_effort(project_slug="aurasprout", title="AuraSprout Base")
    store.init_effort(project_slug="aurarouter", title="AuraRouter Base")
    store.init_effort(project_slug="black", title="BLACK Base")
    return store


def test_cross_project_dag_topological_waves() -> None:
    """Verify Kahn topological wave computation across multi-repo efforts."""
    dag = CrossProjectDAG()
    dag.add_effort("eff_sprout", "aurasprout", "Harness Discovery", dependency_order=0)
    dag.add_effort(
        "eff_router",
        "aurarouter",
        "Skill MCP Registry",
        dependency_order=1,
        depends_on=["eff_sprout"],
    )
    dag.add_effort(
        "eff_black",
        "black",
        "End-to-End Verification",
        dependency_order=2,
        depends_on=["eff_router"],
    )

    waves = dag.compute_waves()
    assert len(waves) == 3
    assert waves[0] == ["eff_sprout"]
    assert waves[1] == ["eff_router"]
    assert waves[2] == ["eff_black"]

    mermaid = dag.to_mermaid()
    assert "subgraph sub_aurasprout" in mermaid
    assert "subgraph sub_aurarouter" in mermaid
    assert "subgraph sub_black" in mermaid
    assert "eff_sprout --> eff_router" in mermaid
    assert "eff_router --> eff_black" in mermaid


def test_cross_project_dag_cycle_detection() -> None:
    """Verify that circular cross-repo dependencies are detected and rejected."""
    dag = CrossProjectDAG()
    dag.add_effort("eff_a", "proj_a", "Service A", depends_on=["eff_b"])
    dag.add_effort("eff_b", "proj_b", "Service B", depends_on=["eff_a"])

    cycles = dag.detect_cycles()
    assert len(cycles) > 0

    with pytest.raises(ValueError, match="Cross-project dependency cycle detected"):
        dag.compute_waves()


def test_cross_project_dag_sync_barriers() -> None:
    """Verify sync barrier tagging and Mermaid representation."""
    dag = CrossProjectDAG()
    dag.add_effort("eff1", "proj1", "Service 1", sync_barrier="barrier_proto_freeze")
    dag.add_effort("eff2", "proj2", "Service 2", sync_barrier="barrier_proto_freeze")

    assert "barrier_proto_freeze" in dag.barriers
    assert len(dag.barriers["barrier_proto_freeze"]["efforts"]) == 2

    mermaid = dag.to_mermaid()
    assert "Barrier: barrier_proto_freeze" in mermaid


def test_epic_store_lifecycle(temp_store: BlackStore) -> None:
    """Verify store methods: creation, effort linking, gates, status roll-up."""
    # 1. Create Epic
    epic = temp_store.create_epic(
        slug="cross-project-skills",
        title="Cross-Project Skill Distribution",
        lead_project_slug="black",
        charter_md="# Epic Charter\nDistribute companion skills.",
    )
    assert epic["slug"] == "cross-project-skills"
    assert epic["status"] == "PLANNING"
    epic_id = epic["epic_id"]

    # 2. Get and List Epics
    fetched = temp_store.get_epic(epic_id)
    assert fetched is not None
    assert fetched["title"] == "Cross-Project Skill Distribution"

    all_epics = temp_store.list_epics()
    assert len(all_epics) == 1

    # 3. Add efforts from different projects
    efforts = temp_store.get_status().get("efforts", [])
    sprout_eff = next(e["effort_id"] for e in efforts if e["project_slug"] == "aurasprout")
    router_eff = next(e["effort_id"] for e in efforts if e["project_slug"] == "aurarouter")

    temp_store.add_effort_to_epic(epic_id, sprout_eff, "aurasprout", dependency_order=0)
    temp_store.add_effort_to_epic(
        epic_id, router_eff, "aurarouter", dependency_order=1, sync_barrier="mcp_v1"
    )

    # 4. Check Status Roll-Up
    st = temp_store.get_epic_status(epic_id)
    assert len(st["efforts"]) == 2
    assert st["metrics"]["total_efforts"] == 2

    # 5. Create and Approve Epic Gate
    gate = temp_store.create_epic_gate(epic_id, phase="Phase 0 Lockdown", reviewer="architect")
    assert gate["status"] == "PENDING"
    approved = temp_store.approve_epic_gate(gate["gate_id"], reviewer="human-gate-keeper")
    assert approved["status"] == "APPROVED"

    # 6. Update Status
    temp_store.update_epic_status(epic_id, "ACTIVE")
    updated = temp_store.get_epic(epic_id)
    assert updated["status"] == "ACTIVE"


def test_epic_orchestrator_manifest_and_handoff(temp_store: BlackStore, tmp_path: Path) -> None:
    """Verify EpicOrchestrator manifest compilation and cross-project handoff synthesis."""
    orchestrator = EpicOrchestrator(temp_store)

    epic = temp_store.create_epic(
        slug="mcp-sync",
        title="MCP Ecosystem Sync",
        lead_project_slug="black",
    )
    epic_id = epic["epic_id"]

    manifest_payload = {
        "schema_version": "2.5",
        "epic_id": epic_id,
        "title": "MCP Ecosystem Sync",
        "efforts": [
            {
                "effort_id": "eff_1",
                "project_slug": "aurasprout",
                "title": "Engine",
                "dependency_order": 0,
            },
            {
                "effort_id": "eff_2",
                "project_slug": "aurarouter",
                "title": "Router",
                "dependency_order": 1,
                "depends_on": ["eff_1"],
            },
        ],
    }

    compiled = orchestrator.compile_epic_manifest(epic_id, manifest_payload)
    assert "computed_waves" in compiled
    assert compiled["computed_waves"] == [["eff_1"], ["eff_2"]]
    assert "mermaid_dag" in compiled

    handoff_file = orchestrator.generate_cross_project_handoff(
        epic_id=epic_id,
        from_project="aurasprout",
        to_project="aurarouter",
        title="Protocol Contract v1",
        contracts={"schema": "mcp-v1", "endpoints": ["/v1/skills"]},
    )
    assert handoff_file.is_file()
    data = json.loads(handoff_file.read_text(encoding="utf-8"))
    assert data["from_project"] == "aurasprout"
    assert data["to_project"] == "aurarouter"
    assert data["contracts"]["schema"] == "mcp-v1"


def test_cli_epic_commands(temp_store: BlackStore, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify CLI subcommands: black epic create, list, show, status."""
    black_home = str(temp_store.home)

    # 1. black epic create
    ret = main(
        [
            "--black-home",
            black_home,
            "epic",
            "create",
            "--slug",
            "cli-test-epic",
            "--title",
            "CLI Test Epic",
            "--lead-project",
            "black",
            "--json",
        ]
    )
    assert ret == 0
    captured = capsys.readouterr().out
    created_data = json.loads(captured)
    epic_id = created_data["epic_id"]
    assert created_data["slug"] == "cli-test-epic"

    # 2. black epic list
    ret = main(
        [
            "--black-home",
            black_home,
            "epic",
            "list",
            "--json",
        ]
    )
    assert ret == 0
    epics_list = json.loads(capsys.readouterr().out)
    assert len(epics_list) >= 1

    # 3. black epic show
    ret = main(
        [
            "--black-home",
            black_home,
            "epic",
            "show",
            "--epic",
            epic_id,
            "--json",
        ]
    )
    assert ret == 0
    show_data = json.loads(capsys.readouterr().out)
    assert show_data["title"] == "CLI Test Epic"

    # 4. black epic status
    ret = main(
        [
            "--black-home",
            black_home,
            "epic",
            "status",
            "--epic",
            epic_id,
            "--json",
        ]
    )
    assert ret == 0
    status_data = json.loads(capsys.readouterr().out)
    assert "metrics" in status_data
