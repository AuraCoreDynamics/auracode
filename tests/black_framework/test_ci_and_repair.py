"""Tests for merged CI workflow parsing, diagnostics, repair guardrails, and git hooks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework.ci_parser import UnsupportedActionError, WorkflowParser, discover_ci_jobs
from black_framework.diagnostics import DiagnosticExtractor
from black_framework.hooks import dispatch_pre_push, install_pre_push_hook
from black_framework.preflight_audit import run_preflight
from black_framework.repair_guard import (
    BannedSuppressionError,
    OscillationDetectedError,
    RepairGuard,
)


def test_diagnostics_extract_and_fingerprint() -> None:
    """Extract Ruff, Pytest, and MSBuild diagnostics into deterministic fingerprints."""
    raw = """
src/app.py:12:5: F401 'os' imported but unused
src/Core.cs(45,10): error CS0103: The name 'Foo' does not exist in the current context
FAILED tests/test_app.py::test_behavior
"""
    ext = DiagnosticExtractor()
    entries = ext.extract(raw)
    assert len(entries) == 3
    rules = {e.rule_id for e in entries}
    assert rules == {"F401", "CS0103", "PYTEST_FAIL"}
    fp1 = ext.fingerprint(entries)
    fp2 = ext.fingerprint(list(reversed(entries)))
    assert fp1 == fp2 and len(fp1) == 16


def test_repair_guard_patch_hygiene_and_oscillation() -> None:
    """Reject suppression hacks, restricted config edits, and oscillating repair loops."""
    guard = RepairGuard()

    bad_suppression_diff = """--- a/src/mod.py
+++ b/src/mod.py
@@ -1,2 +1,2 @@
-x = 1
+x = 1  # pragma: no cover
"""
    with pytest.raises(BannedSuppressionError):
        guard.validate_patch_hygiene(bad_suppression_diff)

    bad_config_diff = """--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1,1 +1,1 @@
-run: pytest
+run: true
"""
    with pytest.raises(BannedSuppressionError):
        guard.validate_patch_hygiene(bad_config_diff)

    good_diff = """--- a/src/mod.py
+++ b/src/mod.py
@@ -1,2 +1,2 @@
-def f(): return 1  # noqa
+def f(): return 1
"""
    guard.validate_patch_hygiene(good_diff)

    with pytest.raises(OscillationDetectedError):
        guard.verify_bounds(
            iteration=2,
            current_fingerprint="fp_a",
            current_count=1,
            fingerprint_history=["fp_a", "fp_b"],
            count_history=[3, 2],
        )

    with pytest.raises(ValueError, match="did not decrease"):
        guard.verify_bounds(
            iteration=2,
            current_fingerprint="fp_c",
            current_count=2,
            fingerprint_history=["fp_a"],
            count_history=[2],
        )


def test_preflight_catches_merged_anti_gaming_patterns(tmp_path: Path) -> None:
    """Verify merged ruff:noqa, pytest.skip, and xfail patterns trigger [ANTI_GAMING]."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "mod.py").write_text(
        "import os  # ruff: noqa: F401\n\ndef fn():\n    return 1\n",
        encoding="utf-8",
    )
    code, issues, _ = run_preflight(tmp_path, phase=1)
    assert code == 1
    assert any("[ANTI_GAMING]" in i for i in issues)


def test_ci_workflow_parser_github_and_gitlab(tmp_path: Path) -> None:
    """Parse push/PR GitHub workflows, ignore release workflows, and fail closed on unknown actions."""
    pytest.importorskip("yaml")
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text(
        """name: CI
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-version: ["3.11", "3.12"]
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        run: pytest -q ${{ secrets.TEST_TOKEN }}
""",
        encoding="utf-8",
    )
    (wf_dir / "release.yml").write_text(
        "name: Release\non: [push]\njobs:\n  pub:\n    steps:\n      - run: echo pub\n",
        encoding="utf-8",
    )
    jobs = discover_ci_jobs(tmp_path)
    assert len(jobs) == 2
    assert jobs[0].requires_secrets is True
    assert "[SECRET_REDACTED]" in jobs[0].steps[1].run

    (wf_dir / "bad.yml").write_text(
        "on: [push]\njobs:\n  bad:\n    steps:\n      - uses: evil/untrusted-action@v1\n",
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedActionError):
        WorkflowParser().parse_file(wf_dir / "bad.yml")


def test_pre_push_hook_install_and_bypass_audit(tmp_path: Path, monkeypatch) -> None:
    """Verify pre-push hook installation, pre-push blocking, and BLACK_CI_BYPASS audit trail."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, timeout=15, check=True)
    src = repo / "src"
    src.mkdir()
    (src / "bad.py").write_text("def stub():\n    pass\n", encoding="utf-8")

    hook_path = install_pre_push_hook(repo)
    assert hook_path.is_file()
    assert "black_framework.cli hook-dispatch" in hook_path.read_text(encoding="utf-8")

    monkeypatch.delenv("BLACK_CI_BYPASS", raising=False)
    blocked = dispatch_pre_push(
        f"refs/heads/main {'a' * 40} refs/heads/main {'0' * 40}\n",
        repo_path=repo,
        black_home=tmp_path / "black_home",
    )
    assert blocked == 1

    monkeypatch.setenv("BLACK_CI_BYPASS", "1")
    bypassed = dispatch_pre_push(
        f"refs/heads/main {'a' * 40} refs/heads/main {'0' * 40}\n",
        repo_path=repo,
        black_home=tmp_path / "black_home",
    )
    assert bypassed == 0
    audit_file = tmp_path / "black_home" / "audit" / "bypass.jsonl"
    assert audit_file.is_file()
    rec = json.loads(audit_file.read_text(encoding="utf-8").strip())
    assert rec["reason"] == "BLACK_CI_BYPASS=1"
