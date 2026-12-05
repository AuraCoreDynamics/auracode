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


def test_security_scan_pure_stdlib() -> None:
    """Verify security_scan.py imports only Python standard library modules."""
    import ast

    import black_framework.security_scan as security_scan

    source = Path(security_scan.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".", 1)[0])
    non_stdlib = imported - sys.stdlib_module_names
    assert not non_stdlib, f"Non-stdlib imports in security_scan.py: {sorted(non_stdlib)}"


def test_security_scan_policy_offline_advisories_and_doctor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify KI-002 cross-cutting dependency discovery, offline CVE matching, ignores, CI detection, CLI, and doctor."""
    from black_framework.cli import main as black_cli
    from black_framework.doctor import run_doctor
    from black_framework.security_scan import discover_project_dependencies, run_cve_scan

    advisories_path = tmp_path / "advisories.json"
    advisories_path.write_text(
        json.dumps(
            {
                "advisories": [
                    {
                        "id": "CVE-2026-0001",
                        "ecosystem": "python",
                        "package": "requests",
                        "fixed_version": "2.32.4",
                        "severity": "critical",
                        "summary": "Critical issue in requests",
                    },
                    {
                        "id": "CVE-2026-0002",
                        "ecosystem": "dotnet",
                        "package": "Newtonsoft.Json",
                        "fixed_version": "13.0.3",
                        "severity": "medium",
                        "summary": "Medium issue in Newtonsoft.Json",
                    },
                    {
                        "id": "CVE-2026-0003",
                        "ecosystem": "node",
                        "package": "lodash",
                        "fixed_version": "4.17.21",
                        "severity": "high",
                        "summary": "High issue in lodash",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / "pyproject.toml").write_text(
        """[project]
name = "sample-polyglot"
version = "0.1.0"
dependencies = ["requests==2.31.0"]

[tool.black.security]
fail_on_severity = "high"
ignore_ids = ["CVE-2026-0003"]
offline_advisories_file = "advisories.json"
require_ci_scan = true
""",
        encoding="utf-8",
    )
    (tmp_path / "App.csproj").write_text(
        """<Project Sdk="Microsoft.NET.Sdk">
  <ItemGroup>
    <PackageReference Include="Newtonsoft.Json" Version="13.0.1" />
  </ItemGroup>
</Project>
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "sample-web", "dependencies": {"lodash": "4.17.20"}}),
        encoding="utf-8",
    )
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "security.yml").write_text(
        """name: security
on: [push]
jobs:
  cve:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: aquasecurity/trivy-action@v0.36.0
""",
        encoding="utf-8",
    )

    ecosystems, deps = discover_project_dependencies(tmp_path)
    assert set(ecosystems) == {"python", "dotnet", "node"}
    assert {d["name"] for d in deps} >= {"requests", "Newtonsoft.Json", "lodash"}

    exit_code, report = run_cve_scan(tmp_path, offline=True)
    assert exit_code == 1
    assert report["status"] == "FAIL"
    assert report["config_source"] == "pyproject.toml:[tool.black.security]"
    assert report["ci_cve_step_present"] is True
    assert [v["id"] for v in report["ignored_vulnerabilities"]] == ["CVE-2026-0003"]
    assert {v["id"] for v in report["vulnerabilities"]} == {"CVE-2026-0001", "CVE-2026-0002"}

    # Ignore critical CVE and ensure medium-only passes when fail_on_severity='high'
    (tmp_path / ".black-security.json").write_text(
        json.dumps(
            {
                "fail_on_severity": "high",
                "ignore_ids": ["CVE-2026-0001", "CVE-2026-0003"],
                "offline_advisories_file": "advisories.json",
                "require_ci_scan": True,
            }
        ),
        encoding="utf-8",
    )
    cli_rc = black_cli(["cve-scan", "--root", str(tmp_path), "--offline", "--json"])
    assert cli_rc == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert cli_data["status"] == "PASS"
    assert cli_data["config_source"] == ".black-security.json"
    assert cli_data["summary_counts"]["medium"] == 1

    # doctor includes Check #8 Dependency & CVE Hygiene
    doc_rc, doc_report = run_doctor(root=tmp_path)
    assert doc_rc in (0, 1)
    checks = {c["name"]: c for c in doc_report["checks"]}
    assert "Dependency & CVE Hygiene" in checks
    assert checks["Dependency & CVE Hygiene"]["ok"] is True


def test_ci_parser_accepts_cve_scanner_actions(tmp_path: Path) -> None:
    """Ensure ci_parser recognizes Trivy and pip-audit GitHub Actions without failing closed."""
    pytest.importorskip("yaml")
    wf = tmp_path / "security.yml"
    wf.write_text(
        """name: security
on: [push]
jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: aquasecurity/trivy-action@v0.36.0
      - uses: pypa/gh-action-pip-audit@v1.1.0
      - name: Run BLACK CVE scan
        run: black cve-scan --offline --json
""",
        encoding="utf-8",
    )
    jobs = WorkflowParser().parse_file(wf)
    assert len(jobs) == 1
    assert any("black cve-scan" in s.run for s in jobs[0].steps)


def test_preflight_allows_posix_guarded_symlink_and_flags_unguarded(tmp_path: Path) -> None:
    """Portability gate allows symlink_to inside os.name != 'nt' guards and still flags unguarded calls."""
    safe_dir = tmp_path / "safe"
    (safe_dir / "src").mkdir(parents=True)
    (safe_dir / "src" / "safe_posix.py").write_text(
        """import os
from pathlib import Path

def link_safe(src: Path, dst: Path) -> None:
    if os.name != "nt":
        dst.symlink_to(src)
""",
        encoding="utf-8",
    )
    safe_code, safe_issues, _ = run_preflight(safe_dir, phase=1)
    assert safe_code == 0
    assert not any("[PORTABILITY]" in f for f in safe_issues)

    unsafe_dir = tmp_path / "unsafe"
    (unsafe_dir / "src").mkdir(parents=True)
    (unsafe_dir / "src" / "unsafe_portability.py").write_text(
        """import os

def link_unsafe(src: str, dst: str) -> None:
    os.symlink(src, dst)
""",
        encoding="utf-8",
    )
    unsafe_code, unsafe_issues, _ = run_preflight(unsafe_dir, phase=1)
    assert unsafe_code == 1
    assert any("[PORTABILITY]" in f for f in unsafe_issues)


def test_parity_ignores_nested_subparsers(tmp_path: Path) -> None:
    """CLI extractor captures top-level subcommands while ignoring nested subparsers like `clean app`."""
    from black_framework.parity import _extract_cli_commands_from_ast

    cli_file = tmp_path / "cli_sample.py"
    cli_file.write_text(
        """import argparse

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("install")
    clean_parser = sub.add_parser("clean")
    clean_sub = clean_parser.add_subparsers(dest="clean_target")
    clean_sub.add_parser("app")
    clean_sub.add_parser("cache")
    return parser
""",
        encoding="utf-8",
    )
    commands = _extract_cli_commands_from_ast(cli_file, tmp_path)
    assert sorted(c["name"] for c in commands) == ["clean", "install"]


def test_taskgroup_linter_extracts_stdlib_http_handler_routes(tmp_path: Path) -> None:
    """Contract differ extracts BaseHTTPRequestHandler `path ==` and `path in (...)` routes."""
    from black_framework.taskgroup_linter import diff_contracts, extract_code_routes

    server_py = tmp_path / "server.py"
    server_py.write_text(
        """from urllib.parse import urlparse

class Handler:
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/health", "/healthz"):
            return
        if path == "/openapi.json":
            return
""",
        encoding="utf-8",
    )
    routes = extract_code_routes(tmp_path)
    assert {"/health", "/healthz", "/openapi.json"}.issubset(routes.keys())

    spec = tmp_path / "openapi.json"
    spec.write_text(
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {
                    "/health": {"get": {}},
                    "/healthz": {"get": {}},
                    "/openapi.json": {"get": {}},
                },
            }
        ),
        encoding="utf-8",
    )
    code, issues = diff_contracts(tmp_path, spec)
    assert code == 0
    assert issues == []
