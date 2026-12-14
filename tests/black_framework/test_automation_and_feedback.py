"""Tests for deterministic BLACK automation (recon, planner, worktrees, debt, WAL/retro)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework.cli import main
from black_framework.debt import harvest_debt
from black_framework.feedback import (
    add_wal_entry,
    list_wal_entries,
    reconcile_wal_entry,
    resolve_proposal,
    run_retrospective,
)
from black_framework.hooks import log_bypass_event
from black_framework.planner import compute_plan_waves, scaffold_scoring
from black_framework.recon import build_seam_inventory
from black_framework.registry import resolve_packs_for_tags
from black_framework.store import BlackStore
from black_framework.validators import validate_json_file
from black_framework.worktrees import (
    create_wave_worktree,
    merge_and_cleanup_worktree,
    verify_wave_worktree,
)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "def run_job(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "def test_run_job():\n    assert 2 == 2\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )


def test_recon_waves_scaffold_scoring_and_pack_resolution(tmp_path: Path) -> None:
    """Verify deterministic Phase -1 recon, Kahn waves, scoring scaffold, and schema validation."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bhome = tmp_path / "bhome"

    store = BlackStore(bhome)
    eff = store.init_effort(project_slug="demo", title="Auto Plan", repos=[str(repo)])
    eid = eff["effort_id"]

    inv = build_seam_inventory([repo], effort_id=eid, black_home=bhome)
    assert inv["repos"][0]["git"]["is_git"] is True
    assert "pyproject.toml" in inv["repos"][0]["build_manifests"]
    assert inv["repos"][0]["test_inventory"]["total_test_files"] == 1
    assert Path(inv["saved_to"]).is_file()

    plan_md = tmp_path / "plan.md"
    plan_md.write_text(
        """## Task Group 0: Contracts
You are a **Contract Architect**.
- **Produces**: `schema` -> consumed by TG1, TG2.
- **Consumes**: Nothing.

#### T0.1: Define DTO schema

## Task Group 1: UI Sync
You are a **Domain Builder**.
- **Produces**: `ui`.
- **Consumes**: `schema` from TG0.

#### T1.1: Sync fetch() with openapi routes

## Task Group 2: Concurrency
You are a **Domain Builder**.
- **Produces**: `db`.
- **Consumes**: `schema` from TG0.

#### T2.1: Add sqlite3 mutex lock
""",
        encoding="utf-8",
    )

    waves = compute_plan_waves(plan_md)
    assert waves["has_cycle"] is False
    assert waves["waves"] == [
        {"wave": 0, "task_groups": ["TG0"]},
        {"wave": 1, "task_groups": ["TG1", "TG2"]},
    ]

    scoring_path = tmp_path / "scoring.json"
    scoring = scaffold_scoring(plan_md, out_path=scoring_path)
    ok, errs = validate_json_file(scoring_path, "scoring")
    assert ok, f"Scaffolded scoring failed schema validation: {errs}"
    assert scoring["overall_complexity"] == "high"
    assert any(
        g["recommended_profile"] == "adversarial-qa-assessor" for g in scoring["per_task_group"]
    )

    packs = resolve_packs_for_tags(scoring["tags"])
    pack_ids = {p["id"] for p in packs}
    assert "ui-wire-sync" in pack_ids
    assert "distributed-shared-fs" in pack_ids


def test_wave_worktree_create_verify_merge_and_debt_harvest(tmp_path: Path) -> None:
    """Verify full isolated worktree lifecycle, Rule 12/17 verification, merge, and debt harvest."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bhome = tmp_path / "bhome"

    store = BlackStore(bhome)
    eff = store.init_effort(project_slug="demo", title="Worktree Test", repos=[str(repo)])
    eid = eff["effort_id"]

    wt_info = create_wave_worktree(repo, eid, "TG1", black_home=bhome)
    wt_dir = Path(wt_info["worktree_path"])
    assert wt_dir.is_dir()
    assert wt_info["locked_test_files"] == 1

    # Modify src/ in worktree (with a deliberate TODO + stub to verify debt-harvest catches it)
    (wt_dir / "src" / "feature.py").write_text(
        "# TODO: refine edge case\ndef helper_ok() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=wt_dir, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: tg1"],
        cwd=wt_dir,
        capture_output=True,
        timeout=15,
        check=True,
    )

    # Preflight verification catches TODO in worktree; verify fails closed when TODO present
    verif_bad = verify_wave_worktree(eid, "TG1", allowed_write_globs=["src/**"], black_home=bhome)
    assert verif_bad["passed"] is False

    # Remove TODO and re-commit -> Rule 12/17 lock + write-mask + preflight passes
    (wt_dir / "src" / "feature.py").write_text(
        "def helper_ok() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=wt_dir, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "fix: clean todo"],
        cwd=wt_dir,
        capture_output=True,
        timeout=15,
        check=True,
    )
    verif_ok = verify_wave_worktree(eid, "TG1", allowed_write_globs=["src/**"], black_home=bhome)
    assert verif_ok["passed"] is True, f"Expected clean verification, got: {verif_ok}"

    merged = merge_and_cleanup_worktree(repo, eid, "TG1", black_home=bhome)
    assert merged["cleaned_up"] is True
    assert (repo / "src" / "feature.py").is_file()

    # Debt harvest catches the 4-condition behavioral stub in src/feature.py
    debt = harvest_debt([repo], effort_id=eid, black_home=bhome)
    assert any(f["kind"] == "behavioral-stub" for f in debt["ast_findings"])
    assert Path(debt["saved_to"]).is_file()


def test_self_improvement_backpressure_wal_and_retro_proposals(tmp_path: Path, capsys) -> None:
    """Verify manual WAL entries + automatic cross-effort retro mining + CLI parity."""
    bhome = tmp_path / "bhome"
    store = BlackStore(bhome)
    eff = store.init_effort(project_slug="demo", title="Feedback Loop")
    eid = eff["effort_id"]

    # Generate automated failure signals: 2 failed turns, 1 exception, 1 rejected gate, 2 hook bypasses
    er_base = {
        "id": "er_1",
        "task_group_id": "TG1",
        "agent_profile": "domain-builder",
        "mode": "remediation",
        "status": "FAILED",
        "src_files_modified": ["src/a.py"],
        "test_files_modified": [],
        "deviations": [],
    }
    store.record_turn(eid, "TG1", 1, er_base, validation_result={"id": "vr_1", "passed": False})
    store.record_turn(eid, "TG1", 2, er_base, validation_result={"id": "vr_2", "passed": False})
    store.emit_exception(
        eid,
        "TG1",
        trigger="WORKSPACE_RULE_COLLISION",
        conflicting_constraint="Rule 2",
        proposed_alternative="Add waiver",
        justification="Local IPC",
    )
    gate = store.open_gate(eid, "wave-1", checklist=["Check 1"])
    store.resolve_gate(gate["gate_id"], approved=False, notes="Missing conformance test")

    log_bypass_event(tmp_path / "repo", "abc123", black_home=bhome)
    log_bypass_event(tmp_path / "repo", "def456", black_home=bhome)

    # Manual WAL entry
    wal = add_wal_entry(
        "false-positive",
        "Preflight flagged test helper fixture",
        effort_id=eid,
        target="preflight_audit.py",
        black_home=bhome,
    )
    assert len(list_wal_entries(status="OPEN", black_home=bhome)) == 1
    assert (bhome / "wal.md").is_file()

    # Automatic retro mines all 5 signal classes
    retro = run_retrospective(write_proposals=True, black_home=bhome)
    keys = {p["signal_key"] for p in retro["proposals"]}
    assert "turn_failures:domain-builder:remediation" in keys
    assert "exception_trigger:WORKSPACE_RULE_COLLISION" in keys
    assert "gate_rejected:wave-1" in keys
    assert any(k.startswith("hook_bypass:") for k in keys)
    assert f"wal:{wal['wal_id']}" in keys

    pid = retro["proposals"][0]["proposal_id"]
    resolved = resolve_proposal(pid, status="ACCEPTED", black_home=bhome)
    assert resolved["status"] == "ACCEPTED"

    rec_wal = reconcile_wal_entry(wal["wal_id"], resolution="Fixed in preflight", black_home=bhome)
    assert rec_wal["status"] == "RECONCILED"

    # CLI check for retro + wal list
    assert main(["--black-home", str(bhome), "retro", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["proposal_count"] >= 4


def test_worktree_verify_scopes_preflight_scan_to_changed_files(tmp_path: Path) -> None:
    """Verify worktree verify does not fail on pre-existing untouched legacy files outside TG scope."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "legacy").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    # Pre-existing legacy file intentionally contains a standalone preflight violation
    (repo / "legacy" / "old.py").write_text("url = 'http://localhost:7077/old'\n", encoding="utf-8")
    (repo / "src" / "clean.py").write_text("def ok() -> bool:\n    return True\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )

    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=repo, capture_output=True, timeout=15, check=True)

    bhome = tmp_path / "bhome"
    eff = BlackStore(bhome).init_effort(project_slug="demo", title="Scoped Verify")
    eid = eff["effort_id"]
    wt = create_wave_worktree(repo, eid, "TG1", black_home=bhome)
    wt_dir = Path(wt["worktree_path"])

    # Clean edit in allowed TG scope -> passes worktree verify despite untouched legacy/old.py
    (wt_dir / "src" / "clean.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt_dir, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: clean"],
        cwd=wt_dir,
        capture_output=True,
        timeout=15,
        check=True,
    )
    res_ok = verify_wave_worktree(eid, "TG1", allowed_write_globs=["src/**"], black_home=bhome)
    assert res_ok["passed"] is True, res_ok

    # Introducing a violation inside a changed file still fails closed
    (wt_dir / "src" / "clean.py").write_text(
        "def ok() -> int:\n    # TODO: fix\n    return 1\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=wt_dir, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: todo"],
        cwd=wt_dir,
        capture_output=True,
        timeout=15,
        check=True,
    )
    res_bad = verify_wave_worktree(eid, "TG1", allowed_write_globs=["src/**"], black_home=bhome)
    assert res_bad["passed"] is False
    assert any("src/clean.py" in i for i in res_bad["issues"])
