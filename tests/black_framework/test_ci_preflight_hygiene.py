"""Tests for CI workflow hygiene and cross-repo import preflight checks."""

from __future__ import annotations

from pathlib import Path

from black_framework.preflight_audit import (
    check_ci_workflow_hygiene,
    check_python_test_isolation_deps,
)
from black_framework.security_scan import detect_ci_cve_step


def test_ci_trivy_action_invalid_tag_caught(tmp_path: Path) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf = wf_dir / "ci.yml"
    wf.write_text(
        "jobs:\n  cve:\n    steps:\n      - uses: aquasecurity/trivy-action@0.28.0\n",
        encoding="utf-8",
    )

    issues = check_ci_workflow_hygiene(tmp_path)
    assert any("[CI_ACTION_INVALID_REF]" in msg for msg in issues)
    assert detect_ci_cve_step(tmp_path) is False

    wf.write_text(
        "jobs:\n  cve:\n    steps:\n      - uses: aquasecurity/trivy-action@v0.36.0\n",
        encoding="utf-8",
    )
    assert check_ci_workflow_hygiene(tmp_path) == []
    assert detect_ci_cve_step(tmp_path) is True


def test_undeclared_cross_repo_test_import_caught(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\nversion = "1.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text("jobs:\n  test:\n    run: pytest\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    bad_test = tests_dir / "test_e2e.py"
    bad_test.write_text("import auragrid_api\n\ndef test_ok(): pass\n", encoding="utf-8")

    issues = check_python_test_isolation_deps(tmp_path)
    assert any("[CI_UNDECLARED_CROSS_REPO_IMPORT]" in msg for msg in issues)

    bad_test.write_text(
        "import pytest\nauragrid_api = pytest.importorskip('auragrid_api')\n",
        encoding="utf-8",
    )
    assert check_python_test_isolation_deps(tmp_path) == []
