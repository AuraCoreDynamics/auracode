"""Tests for BLACK hybrid Filesystem + SQLite state store."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework.store import BlackStore


def test_effort_lifecycle_co_architect_and_compact_resume(tmp_path: Path) -> None:
    """Verify effort creation, Co-Architect decisions, turns, and transcript-free resume."""
    black_home = tmp_path / "black_home"
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        """## Execution Topology
PHASE 0 (Sequential):
[TG0: Contracts]
PHASE 1 (Parallel):
[TG1: Store] [TG2: CLI]

## Task Group 0: Contracts
You are a **Contract Architect**.
- **Produces**: `schema` -> consumed by TG1, TG2.
- **Consumes**: Nothing.

## Task Group 1: Store
You are a **Domain Builder**.
- **Produces**: `store`.
- **Consumes**: `schema` from TG0.

## Task Group 2: CLI
You are a **Domain Builder**.
- **Produces**: `cli`.
- **Consumes**: `schema` from TG0.
""",
        encoding="utf-8",
    )

    store = BlackStore(black_home)
    init_res = store.init_effort(
        project_slug="my-app",
        title="Hybrid State Migration",
        repos=[str(tmp_path)],
        plan_path=plan_file,
    )
    effort_id = init_res["effort_id"]
    assert len(init_res["task_groups"]) == 3

    dec = store.record_co_architect_decision(
        effort_id,
        topic="State backend",
        decision="Use SQLite WAL + write-once JSON records",
        rationale="Safe concurrent GUI polling + human-readable artifacts",
    )
    assert dec["topic"] == "State backend"

    turn_res = store.record_turn(
        effort_id,
        "TG0",
        1,
        execution_record={
            "id": "er_1",
            "task_group_id": "TG0",
            "agent_profile": "contract-architect",
            "mode": "phase-0-contract",
            "status": "COMPLETED",
            "src_files_modified": ["schemas/item.json"],
            "test_files_modified": [],
            "deviations": [],
        },
        validation_result={"id": "vr_1", "passed": True},
        transcript_lines=[json.dumps({"role": "assistant", "text": "VERY_LONG_TRANSCRIPT_BODY"})],
        wave=0,
    )
    assert turn_res["tg_status"] == "PASSED"
    assert Path(turn_res["er_path"]).is_file()
    assert Path(turn_res["vr_path"]).is_file()
    assert Path(turn_res["transcript_path"]).is_file()

    handoff_path = store.save_wave_handoff(
        effort_id,
        wave=0,
        summary="Phase 0 schema locked.",
        accepted_artifacts=["schemas/item.json"],
    )
    assert handoff_path.is_file()

    # Resume capsule must include DAG progress & handoff, NEVER transcript body.
    pkt = store.build_resume_packet(effort_id)
    serialized = json.dumps(pkt)
    assert "VERY_LONG_TRANSCRIPT_BODY" not in serialized
    assert pkt["cold_transcript_index"]["count"] == 1
    assert pkt["cold_transcript_index"]["loaded_into_resume"] is False
    assert pkt["latest_wave_handoff"]["summary"] == "Phase 0 schema locked."
    assert pkt["next_recommended_action"] == "dispatch_tg:TG1"


def test_phase_gates_exceptions_human_sync_and_shared_mode(tmp_path: Path, monkeypatch) -> None:
    """Verify on-the-loop gates, DesignExceptionReport transitions, sync, and shared TRUNCATE mode."""
    monkeypatch.setenv("BLACK_STORAGE_MODE", "shared")
    store = BlackStore(tmp_path / "shared_black")
    assert store.journal_mode == "TRUNCATE"

    eff = store.init_effort(project_slug="proj-x", title="Gate Test")
    eid = eff["effort_id"]

    gate = store.open_gate(eid, "wave-1", checklist=["All conformance tests pass"])
    assert gate["status"] == "PENDING"
    assert store.get_status()["pending_gates_count"] == 1

    resolved_gate = store.resolve_gate(
        gate["gate_id"], approved=True, reviewer="steve", notes="LGTM"
    )
    assert resolved_gate["status"] == "APPROVED"
    assert store.get_status()["pending_gates_count"] == 0

    exc = store.emit_exception(
        eid,
        "TG1",
        trigger="REMEDIATION_BUDGET_EXHAUSTED_3_ATTEMPTS",
        conflicting_constraint="Rule 12 test lock",
        proposed_alternative="Update Phase 0 contract",
        justification="Wire contract drifted upstream",
        remediation_attempts_used=3,
    )
    assert exc["state"] == "HALTED"
    assert Path(exc["file_path"]).is_file()
    assert store.get_status()["open_exceptions_count"] == 1

    res_exc = store.resolve_exception(
        exc["report_id"], decision="OVERRIDE_APPROVED", notes="Approved"
    )
    assert res_exc["state"] == "RESUMED"
    assert store.get_status()["open_exceptions_count"] == 0

    # Simulate human editing charter.md out-of-band
    charter_path = Path(eff["effort_dir"]) / "co_architect" / "charter.md"
    charter_path.write_text("# Updated Charter by Human\n", encoding="utf-8")
    sync_res = store.sync_human_edits(eid)
    assert "co_architect/charter.md" in sync_res["changed_files"]

    events = store.poll_events(since_seq=0, effort_id=eid)
    event_types = [e["event_type"] for e in events]
    assert "gate.opened" in event_types
    assert "gate.resolved" in event_types
    assert "exception.halted" in event_types
    assert "exception.resolved" in event_types
    assert "effort.synced_human_edits" in event_types
