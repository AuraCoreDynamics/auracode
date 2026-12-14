"""Tests for Scope Amendments, Decision Packets, and Mid-Flight DAG Re-Weaving (TG6)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from auracode.black.cli import main as black_cli_main
from auracode.black.planner import inject_scope_amendment
from auracode.black.store import BlackStore
from auracode.black.taskgroup_linter import extract_black_manifest
from auracode.black.validators import validate_against_schema


def _write_sample_plan(path: Path) -> Path:
    manifest = {
        "schema_version": "2.4",
        "repos": ["."],
        "task_groups": [
            {
                "tg_id": "TG0",
                "wave": 0,
                "profile": "contract-architect",
                "produces": ["TG1"],
                "write_globs": ["src/contracts.py"],
            },
            {
                "tg_id": "TG1",
                "wave": 1,
                "profile": "domain-builder",
                "consumes": ["TG0"],
                "write_globs": ["src/api/*.py"],
            },
            {
                "tg_id": "TG2",
                "wave": 2,
                "profile": "adversarial-qa-assessor",
                "consumes": ["TG1"],
                "write_globs": ["tests/test_api.py"],
            },
        ],
    }
    plan_text = (
        "# Effort Plan\n\n"
        "```json black-manifest\n"
        f"{json.dumps(manifest, indent=2)}\n"
        "```\n\n"
        "## Task Group 0: Contracts\n"
        "You are a **contract-architect**.\n"
        "- **Produces**: contract types consumed by TG1\n\n"
        "## Task Group 1: API Implementation\n"
        "You are a **domain-builder**.\n"
        "- **Consumes**: TG0\n\n"
        "## Task Group 2: Adversarial QA\n"
        "You are an **adversarial-qa-assessor**.\n"
        "- **Consumes**: TG1\n"
    )
    path.write_text(plan_text, encoding="utf-8")
    return path


def _mark_tg_passed_with_vr(store: BlackStore, effort_id: str, tg_id: str) -> Path:
    eff = store.get_effort(effort_id)
    assert eff is not None
    eff_dir = Path(eff["effort"]["effort_dir"])
    vr_path = eff_dir / "records" / f"{tg_id}_1.vr.json"
    vr_doc = {"tg_id": tg_id, "status": "PASSED", "attempt": 1}
    vr_path.write_text(json.dumps(vr_doc), encoding="utf-8")
    with store._connect(write=True) as conn:
        conn.execute(
            "UPDATE task_groups SET status = 'PASSED' WHERE effort_id = ? AND tg_id = ?",
            (effort_id, tg_id),
        )
    return vr_path


def test_store_scope_amendment_and_decision_packet_crud(tmp_path: Path) -> None:
    """Verify BlackStore CRUD, event emission, and schema-valid JSON artifacts."""
    store = BlackStore(tmp_path / ".black")
    plan = _write_sample_plan(tmp_path / "plan.md")
    init = store.init_effort("demo-proj", "Midflight CRUD", plan_path=plan)
    effort_id = init["effort_id"]

    # Scope amendment propose -> list -> resolve
    amd = store.propose_amendment(
        effort_id,
        "Add rate limiting",
        "API requires per-tenant rate limiting",
        [
            {
                "name": "Rate Limiter Middleware",
                "description": "Add token bucket middleware",
                "profile": "domain-builder",
                "touched_file_hints": ["src/api/rate_limit.py"],
                "acceptance_criteria": ["Returns HTTP 429 on burst"],
            }
        ],
    )
    assert amd["status"] == "PROPOSED"
    amd_path = Path(amd["file_path"])
    assert amd_path.is_file()
    assert amd_path.parent.name == "handoffs"
    assert (
        validate_against_schema(json.loads(amd_path.read_text(encoding="utf-8")), "scope-amendment")
        == []
    )

    listed = store.list_amendments(effort_id=effort_id, status="PROPOSED")
    assert len(listed) == 1
    assert listed[0]["amendment_id"] == amd["amendment_id"]

    resolved_amd = store.resolve_amendment(
        amd["amendment_id"],
        status="APPROVED",
        resolved_by="human-architect",
        resolution_notes="Looks good",
    )
    assert resolved_amd["status"] == "APPROVED"
    assert resolved_amd["resolved_by"] == "human-architect"

    # DecisionPacket open -> list -> resolve
    pkt = store.open_decision_packet(
        effort_id,
        "BOUNDARY_SHIFT",
        "Should rate-limit state live in SQLite or in-memory?",
        [
            {"option_id": "sqlite", "label": "SQLite", "recommended": True},
            {"option_id": "memory", "label": "In-memory"},
        ],
        task_group_id="TG1",
        phase_id="phase-1",
        context={"latency_budget_ms": 5},
    )
    assert pkt["status"] == "OPEN"
    pkt_path = Path(pkt["file_path"])
    assert pkt_path.is_file()
    assert pkt_path.parent.name == "gates"
    assert (
        validate_against_schema(json.loads(pkt_path.read_text(encoding="utf-8")), "decision-packet")
        == []
    )

    open_pkts = store.list_decision_packets(effort_id=effort_id, status="OPEN")
    assert len(open_pkts) == 1
    assert open_pkts[0]["packet_id"] == pkt["packet_id"]

    res_pkt = store.resolve_decision_packet(
        pkt["packet_id"],
        chosen_option="sqlite",
        resolution_notes="Durable across restarts",
    )
    assert res_pkt["status"] == "RESOLVED"
    assert res_pkt["chosen_option"] == "sqlite"
    assert store.list_decision_packets(effort_id=effort_id, status="OPEN") == []

    # Verify events emitted
    events = store.poll_events(effort_id=effort_id)
    ev_types = {e["event_type"] for e in events}
    assert {
        "scope_amendment.proposed",
        "scope_amendment.approved",
        "decision_packet.opened",
        "decision_packet.resolved",
    }.issubset(ev_types)


def test_inject_scope_amendment_folds_pending_and_spawns_kahn_tg(tmp_path: Path) -> None:
    """Verify mid-flight re-weaving folds into PENDING TGs, spawns clean-seam TGs, and never mutates PASSED TGs."""
    store = BlackStore(tmp_path / ".black")
    plan = _write_sample_plan(tmp_path / "plan.md")
    init = store.init_effort("demo-proj", "Midflight Reweave", plan_path=plan)
    effort_id = init["effort_id"]

    vr_path = _mark_tg_passed_with_vr(store, effort_id, "TG0")
    vr_before = vr_path.read_text(encoding="utf-8")

    amd = store.propose_amendment(
        effort_id,
        "Add auth & metrics",
        "Add API auth header check and separate telemetry module",
        [
            {
                "name": "API Auth Header",
                "description": "Validate bearer token in API routes",
                "touched_file_hints": ["src/api/routes.py"],
                "acceptance_criteria": ["Rejects missing Authorization header"],
            },
            {
                "name": "Telemetry Metrics",
                "description": "Emit structured metrics",
                "profile": "domain-builder",
                "touched_file_hints": ["src/telemetry/metrics.py"],
                "consumes": ["TG1"],
                "acceptance_criteria": ["Exports emit_metric()"],
            },
        ],
    )

    result = inject_scope_amendment(store, effort_id, amd["amendment_id"])
    assert result["status"] == "INJECTED"
    assert result["affected_task_groups"] == ["TG1"]
    assert result["spawned_task_groups"] == ["TG3"]

    # PASSED TG0 and its VR must remain untouched
    eff = store.get_effort(effort_id)
    assert eff is not None
    tgs_by_id = {t["tg_id"]: t for t in eff["task_groups"]}
    assert tgs_by_id["TG0"]["status"] == "PASSED"
    assert tgs_by_id["TG0"]["wave"] == 0
    assert tgs_by_id["TG3"]["status"] == "PENDING"
    assert tgs_by_id["TG3"]["wave"] == 2
    assert vr_path.read_text(encoding="utf-8") == vr_before

    updated_plan = Path(result["plan_path"]).read_text(encoding="utf-8")
    assert "### Amended Scope (Add auth & metrics): API Auth Header" in updated_plan
    assert "## Task Group 3: Telemetry Metrics" in updated_plan

    manifest = extract_black_manifest(updated_plan)
    assert manifest is not None
    m_tgs = {t["tg_id"]: t for t in manifest["task_groups"]}
    assert "src/api/routes.py" in m_tgs["TG1"]["write_globs"]
    assert m_tgs["TG3"]["wave"] == 2
    assert m_tgs["TG3"]["write_globs"] == ["src/telemetry/metrics.py"]


def test_inject_scope_amendment_rejects_parallel_collision(tmp_path: Path) -> None:
    """Verify inject_scope_amendment aborts on undeclared same-wave file collisions."""
    store = BlackStore(tmp_path / ".black")
    plan_file = tmp_path / "plan.md"
    manifest = {
        "schema_version": "2.4",
        "task_groups": [
            {"tg_id": "TG0", "wave": 0, "profile": "domain-builder", "write_globs": ["src/a.py"]},
            {"tg_id": "TG1", "wave": 0, "profile": "domain-builder", "write_globs": ["src/b.py"]},
        ],
    }
    plan_file.write_text(
        f"# Plan\n```json black-manifest\n{json.dumps(manifest, indent=2)}\n```\n"
        "## Task Group 0: A\n## Task Group 1: B\n",
        encoding="utf-8",
    )
    init = store.init_effort("demo-proj", "Collision Check", plan_path=plan_file)
    effort_id = init["effort_id"]

    # Force a collision by adding src/b.py into TG0 (wave 0) while TG1 (wave 0) also owns src/b.py
    amd = store.propose_amendment(
        effort_id,
        "Touch both a and b in TG0",
        "Would collide with TG1",
        [
            {
                "name": "Cross-edit",
                "touched_file_hints": ["src/a.py", "src/b.py"],
            }
        ],
    )
    with pytest.raises(ValueError, match="Parallel file collision"):
        inject_scope_amendment(store, effort_id, amd["amendment_id"])


def test_cli_co_architect_propose_epic_inject_and_decision_packet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CLI backwards-compatibility and new TG6 subcommands with --json."""
    black_home = tmp_path / ".black"
    store = BlackStore(black_home)
    plan = _write_sample_plan(tmp_path / "plan.md")
    init = store.init_effort("cli-proj", "CLI Reweave", plan_path=plan)
    effort_id = init["effort_id"]

    # 1. Backwards-compatible `black co-architect --effort --topic --decision --rationale --json`
    rc = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "co-architect",
            "--effort",
            effort_id,
            "--topic",
            "storage",
            "--decision",
            "Use SQLite",
            "--rationale",
            "Zero external deps",
            "--json",
        ]
    )
    assert rc == 0
    dec_out = json.loads(capsys.readouterr().out)
    assert dec_out["topic"] == "storage"
    assert dec_out["decision"] == "Use SQLite"

    # 2. `black co-architect propose`
    ws_json = json.dumps(
        [{"name": "Audit Logger", "touched_file_hints": ["src/audit/log.py"], "consumes": ["TG1"]}]
    )
    rc = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "co-architect",
            "propose",
            "--effort",
            effort_id,
            "--title",
            "Add Audit Logger",
            "--rationale",
            "Compliance requirement",
            "--workstreams-json",
            ws_json,
            "--json",
        ]
    )
    assert rc == 0
    amd_out = json.loads(capsys.readouterr().out)
    assert amd_out["status"] == "PROPOSED"

    # 3. `black epic inject`
    rc = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "epic",
            "inject",
            "--effort",
            effort_id,
            "--amendment",
            amd_out["amendment_id"],
            "--json",
        ]
    )
    assert rc == 0
    inj_out = json.loads(capsys.readouterr().out)
    assert inj_out["status"] == "INJECTED"
    assert inj_out["spawned_task_groups"] == ["TG3"]

    # 4. `black decision-packet list` & `resolve`
    pkt = store.open_decision_packet(
        effort_id,
        "SCOPE_AMENDMENT",
        "Confirm audit log retention",
        [{"option_id": "30d", "label": "30 days", "recommended": True}],
    )
    rc = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "decision-packet",
            "list",
            "--effort",
            effort_id,
            "--status",
            "OPEN",
            "--json",
        ]
    )
    assert rc == 0
    list_out = json.loads(capsys.readouterr().out)
    assert len(list_out) == 1
    assert list_out[0]["packet_id"] == pkt["packet_id"]

    rc = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "decision-packet",
            "resolve",
            "--packet-id",
            pkt["packet_id"],
            "--option",
            "30d",
            "--notes",
            "Standard retention",
            "--json",
        ]
    )
    assert rc == 0
    res_out = json.loads(capsys.readouterr().out)
    assert res_out["status"] == "RESOLVED"
    assert res_out["chosen_option"] == "30d"
