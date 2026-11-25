"""Tests for deterministic turn synthesis, structured manifests, and gap resolutions."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from black_framework.cli import main
from black_framework.preflight_audit import check_test_immutability
from black_framework.store import BlackStore
from black_framework.taskgroup_linter import (
    extract_black_manifest,
    lint_taskgroup,
    verify_produced_symbols,
)
from black_framework.validators import validate_against_schema
from black_framework.worktrees import (
    create_wave_worktree,
    merge_and_cleanup_worktree,
    synthesize_and_record_turn,
)


def test_schema_validator_handles_refs_and_oneof() -> None:
    """Verify stdlib validators.py correctly resolves $ref and evaluates oneOf."""
    valid_scoring = {
        "taskgroup_id": "TG_TEST",
        "generated_at": "2026-11-19T00:00:00Z",
        "overall_complexity": "high",
        "tags": ["concurrency", "packaging"],
        "recommended_profile": "domain-builder",
        "per_task_group": [
            {
                "group_id": "TG1",
                "name": "Core Builder",
                "recommended_profile": "domain-builder",
                "complexity": "high",
                "risk_flags": ["concurrency"],
                "per_task": [
                    {
                        "task_id": "T1.1",
                        "complexity": "high",
                        "risk_flags": ["concurrency"],
                    }
                ],
            }
        ],
        "audit_findings": {
            "missing_behavioral_criteria": [
                {
                    "id": "crit_1",
                    "severity": "high",
                    "target": "src/core.py",
                    "description": "Missing timeout in concurrent worker",
                    "status": "OPEN",
                }
            ],
            "conditional_coverage_gaps": [],
            "adversarial_testing_gaps": [],
        },
    }
    errs = validate_against_schema(valid_scoring, "scoring")
    assert not errs, f"Unexpected validation errors: {errs}"

    # Invalid profile slug in $ref target
    bad_scoring = dict(valid_scoring)
    bad_scoring["recommended_profile"] = "unregistered-ninja"
    bad_errs = validate_against_schema(bad_scoring, "scoring")
    assert any("allowed enum" in e for e in bad_errs)


def test_taskgroup_manifest_parsing_and_symbol_verification(tmp_path: Path) -> None:
    """Verify fenced black-manifest IR parsing, schema validation, and AST symbol verification."""
    plan_text = """# Effort Plan
```json black-manifest
{
  "schema_version": "2.4",
  "repos": ["."],
  "task_groups": [
    {
      "tg_id": "TG0",
      "wave": 0,
      "profile": "contract-architect",
      "produces": ["TG1"],
      "produces_symbols": [
        {"file": "src/contracts.py", "symbols": ["WidgetSpec", "validate_widget"]}
      ]
    },
    {
      "tg_id": "TG1",
      "wave": 1,
      "profile": "domain-builder",
      "consumes": ["TG0"]
    }
  ]
}
```

## Task Group 0: Contracts
## Task Group 1: Domain
"""
    manifest = extract_black_manifest(plan_text)
    assert manifest is not None
    assert len(manifest["task_groups"]) == 2
    assert validate_against_schema(manifest, "taskgroup") == []

    plan_file = tmp_path / "plan.md"
    plan_file.write_text(plan_text, encoding="utf-8")

    code, issues = lint_taskgroup(plan_file)
    assert code == 0, f"Lint failed with: {issues}"

    # Test symbol verification against mock repo
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    contracts_py = src_dir / "contracts.py"

    # Missing file check
    sym_issues = verify_produced_symbols(plan_file, tmp_path)
    assert any("[MISSING_PRODUCED_FILE]" in i for i in sym_issues)

    # Missing symbol check
    contracts_py.write_text("class WidgetSpec:\n    pass\n", encoding="utf-8")
    sym_issues2 = verify_produced_symbols(plan_file, tmp_path)
    assert any("Declared symbol 'validate_widget' missing" in i for i in sym_issues2)

    # All symbols present check
    contracts_py.write_text(
        "class WidgetSpec:\n    pass\n\ndef validate_widget() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    sym_issues3 = verify_produced_symbols(plan_file, tmp_path)
    assert not sym_issues3


def test_deterministic_turn_synthesis_and_conservation(tmp_path: Path) -> None:
    """Verify synthesize_and_record_turn, auto-write-masks, and test count conservation."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "config", "user.name", "BlackBot"], cwd=repo, capture_output=True, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "black@test.local"],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import run\ndef test_one():\n    assert run() == 42\n\ndef test_two():\n    assert run() != 0\n\ndef test_three():\n    assert run() > 10\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, capture_output=True, timeout=15, check=True
    )

    bhome = tmp_path / "black_home"
    store = BlackStore(bhome)
    eff = store.init_effort(
        project_slug="demo-turn", title="Turn Synthesis Test", repos=[str(repo)]
    )
    eid = eff["effort_id"]

    # Provision wave worktree
    wt = create_wave_worktree(repo, eid, "TG1", black_home=bhome)
    wt_dir = Path(wt["worktree_path"])
    assert wt_dir.is_dir()

    # Modify src in worktree without touching tests
    (wt_dir / "src" / "app.py").write_text("def run():\n    return 43\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt_dir, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: update"],
        cwd=wt_dir,
        capture_output=True,
        timeout=15,
        check=True,
    )

    # Synthesize and record turn deterministically (Gap #5)
    turn_res = synthesize_and_record_turn(eid, "TG1", 1, black_home=bhome)
    assert turn_res["passed"] is True
    assert turn_res["er"]["src_files_modified"] == ["src/app.py"]
    assert turn_res["er"]["test_files_modified"] == []
    assert turn_res["vr"]["passed"] is True
    assert Path(turn_res["er_path"]).is_file()
    assert Path(turn_res["vr_path"]).is_file()

    # Merging passing worktree works because it is VERIFIED
    merged = merge_and_cleanup_worktree(repo, eid, "TG1", black_home=bhome)
    assert merged["cleaned_up"] is True

    # Test Conservation check: verify that deleting a test fails check_test_immutability
    lock_file = bhome / "locks" / f"{eid}_TG1.sha256.json"
    assert lock_file.is_file()

    # Tamper tests by deleting test_two
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert 42 == 42\n", encoding="utf-8"
    )
    imm_issues = check_test_immutability(repo, lock_manifest_path=lock_file)
    assert any("[TEST_CONSERVATION_VIOLATION]" in i or "[TEST_TAMPERING]" in i for i in imm_issues)


def test_gate_checklist_promotion_and_backlog_deduplication(tmp_path: Path) -> None:
    """Verify automatic gate checklist promotion and backlog debt deduplication."""
    bhome = tmp_path / "bhome"
    store = BlackStore(bhome)
    eff = store.init_effort(project_slug="gate-demo", title="Gate Promotion Demo")
    eid = eff["effort_id"]

    # Write a scoring.json in effort dir with active packs and tags
    scoring = {
        "taskgroup_id": "TG_GATE",
        "generated_at": "2026-11-19T00:00:00Z",
        "overall_complexity": "critical",
        "tags": ["cross-sovereignty", "concurrency"],
        "activated_packs": ["packs/ui-wire-sync.md", "packs/distributed-shared-fs.md"],
        "audit_findings": {
            "missing_behavioral_criteria": [
                {
                    "id": "c1",
                    "target": "src/api.py",
                    "status": "OPEN",
                    "description": "Need timeout",
                }
            ]
        },
    }
    (Path(eff["effort_dir"]) / "scoring.json").write_text(json.dumps(scoring), encoding="utf-8")

    # Open gate and verify automated checklist promotion (Gap #6)
    gate = store.open_gate(eid, "wave-0", checklist=["Human review approved"])
    chk = gate.get("checklist") or json.loads(Path(gate["file_path"]).read_text())["checklist"]
    assert "Human review approved" in chk
    assert any("ui-wire-sync" in item for item in chk)
    assert any("distributed-shared-fs" in item for item in chk)
    assert any("Mock-free live wire" in item for item in chk)
    assert any("Need timeout" in item for item in chk)

    # Backlog deduplication check (Gap #11)
    b1 = store.add_backlog_item(
        "gate-demo", "Disparity: Broken script", category="entrypoint", severity="high"
    )
    assert b1.get("deduplicated") is not True

    # Re-adding exact same item updates existing instead of inserting duplicate
    b2 = store.add_backlog_item(
        "gate-demo", "Disparity: Broken script", category="entrypoint", severity="critical"
    )
    assert b2.get("deduplicated") is True
    assert b2["item_id"] == b1["item_id"]
    assert b2["severity"] == "critical"

    # Only 1 item exists in list
    items = store.list_backlog_items("gate-demo", status="OPEN")
    assert len(items) == 1


def test_cli_verify_turn_command(tmp_path: Path, capsys) -> None:
    """Verify CLI verify-turn command runs end-to-end and outputs structured JSON."""
    repo = tmp_path / "cli_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "config", "user.name", "BlackBot"], cwd=repo, capture_output=True, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "black@test.local"],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "from src.calc import add\ndef test_add():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n    assert add(-1, 1) == 0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, capture_output=True, timeout=15, check=True
    )

    bhome = tmp_path / "cli_bhome"
    store = BlackStore(bhome)
    eff = store.init_effort(project_slug="cli-demo", title="CLI Verify Turn", repos=[str(repo)])
    eid = eff["effort_id"]

    create_wave_worktree(repo, eid, "TG1", black_home=bhome)
    capsys.readouterr()

    ret = main(
        [
            "--black-home",
            str(bhome),
            "verify-turn",
            "--effort",
            eid,
            "--tg",
            "TG1",
            "--attempt",
            "1",
            "--json",
        ]
    )
    assert ret == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    assert "er" in out and "vr" in out
