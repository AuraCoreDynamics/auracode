"""End-to-End deterministic multi-project workflow and cascading delete tests.

Validates complete BLACK behavioral intent and adversarial defenses:
1. Multi-project repos with GUID isolation.
2. Cryptographic Rule 12/17 test lock tampering defense.
3. AST preflight anti-stub defense.
4. Layer-2 write-mask enforcement.
5. Worktree remediation and clean git merge.
6. Cross-project Epic coordination with sync barriers.
7. Phase gate rejection and approval state transitions.
8. Cascading deletion and strict zero-leak cleanroom teardown.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from black_framework.cli import main
from black_framework.e2e import MockAgent, run_e2e_workflow
from black_framework.store import BlackStore


def test_mock_agent_adversarial_methods(tmp_path: Path) -> None:
    """Verify MockAgent applies adversarial attack vectors and compliant remediation."""
    agent = MockAgent()
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, capture_output=True, check=False)
    subprocess.run(
        ["git", "config", "user.name", "E2EBot"], cwd=repo_dir, capture_output=True, check=False
    )
    subprocess.run(
        ["git", "config", "user.email", "e2e@black.local"],
        cwd=repo_dir,
        capture_output=True,
        check=False,
    )

    # 1. Tamper Attack
    tampered = agent.tamper_with_locked_test(repo_dir)
    assert "tests/test_calc.py" in tampered
    assert "assert True" in (repo_dir / "tests" / "test_calc.py").read_text()

    # 2. Stub Attack
    stubs = agent.inject_ast_stub(repo_dir)
    assert "src/calc.py" in stubs
    assert "pass" in (repo_dir / "src" / "calc.py").read_text()

    # 3. Write-mask Attack
    masks = agent.violate_write_mask(repo_dir)
    assert "config/unauthorized_keys.json" in masks
    assert (repo_dir / "config" / "unauthorized_keys.json").is_file()

    # 4. Valid Implementation
    valid = agent.apply_valid_implementation(repo_dir, module_type="calc")
    assert "src/calc.py" in valid
    assert "pass" not in (repo_dir / "src" / "calc.py").read_text()
    assert not (repo_dir / "config" / "unauthorized_keys.json").exists()


def test_e2e_workflow_isolated_store(tmp_path: Path) -> None:
    """Verify run_e2e_workflow against an isolated temporary store with all defenses active."""
    store = BlackStore(tmp_path / ".black")
    scratch = tmp_path / "scratch"
    result = run_e2e_workflow(store=store, work_dir=scratch)

    assert result["passed"] is True
    assert result["adversarial_checks_passed"] >= 4
    assert len(result["defenses_tested"]) >= 5
    assert result["cascading_delete_verified"] is True
    assert result["database_leaks"] == 0
    assert result["disk_leaks"] == 0
    assert len(result["projects_tested"]) == 2


def test_e2e_workflow_live_dev_store() -> None:
    """Verify run_e2e_workflow against live dev store with GUID isolation and 100% clean teardown."""
    result = run_e2e_workflow()

    assert result["passed"] is True
    assert result["adversarial_checks_passed"] >= 4
    assert result["cascading_delete_verified"] is True
    assert result["database_leaks"] == 0
    assert result["disk_leaks"] == 0


def test_e2e_cli_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify 'black test-e2e --json' runs via CLI and returns 0 exit code."""
    rc = main(["test-e2e", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    json_start = out.find("{")
    assert json_start != -1
    data = json.loads(out[json_start:])
    assert data["passed"] is True
    assert data["adversarial_checks_passed"] >= 4
    assert data["cascading_delete_verified"] is True
    assert data["database_leaks"] == 0
    assert data["disk_leaks"] == 0


def test_cascading_delete_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify 'black project delete' and 'black epic delete' commands remove records cleanly."""
    store_dir = tmp_path / ".black"
    store = BlackStore(store_dir)

    store.configure_project("del-proj-1", name="Del Proj 1")
    eff = store.init_effort("del-proj-1", title="Del Effort")
    eid = eff["effort_id"]
    epic = store.create_epic(slug="del-epic-1", title="Del Epic", lead_project_slug="del-proj-1")
    store.add_effort_to_epic(epic["epic_id"], eid, project_slug="del-proj-1")

    # CLI project delete
    rc = main(["--black-home", str(store_dir), "project", "delete", "--project", "del-proj-1"])
    assert rc == 0

    assert store.get_project("del-proj-1") is None
    assert store.get_effort(eid) is None

    # CLI epic delete
    store.create_epic(slug="del-epic-2", title="Del Epic 2")
    rc_ep = main(["--black-home", str(store_dir), "epic", "delete", "--epic", "del-epic-2"])
    assert rc_ep == 0
    assert store.get_epic("del-epic-2") is None
