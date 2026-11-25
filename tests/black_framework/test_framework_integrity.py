"""Automated Self-Test Suite for BLACK Framework v1.0 (`black self-test`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

FRAMEWORK_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = FRAMEWORK_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework import get_pack_path, get_registry_path, get_schema_path
from black_framework.preflight_audit import run_preflight
from black_framework.redteam_harness import analyze_test_suite_ast, validate_scoring_document
from black_framework.taskgroup_linter import diff_contracts, lint_taskgroup


def test_core_documents_skills_and_sections_exist() -> None:
    """Verify refined framework docs, skills, app manifest, and packaged registry exist."""
    for doc_name in ("BLACK.md", "README.md", "app.manifest.json", "pyproject.toml"):
        p = FRAMEWORK_ROOT / doc_name
        assert p.exists() and p.stat().st_size > 50, (
            f"Missing or truncated framework doc: {doc_name}"
        )

    for obsolete_doc in ("METHODOLOGY.md", "PROFILES.md", "TASKGROUP_SCHEMA.md"):
        assert not (FRAMEWORK_ROOT / obsolete_doc).exists(), (
            f"Redundant originating prose doc still present: {obsolete_doc}"
        )

    assert get_registry_path().is_file()

    for skill_name in (
        "black-epic-orchestrator",
        "black-orchestrator",
        "black-plan-and-score",
        "black-preflight-and-redteam",
        "black-ci-and-repair",
    ):
        skill_md = FRAMEWORK_ROOT / "skills" / skill_name / "SKILL.md"
        assert skill_md.is_file() and skill_md.stat().st_size > 200, f"Missing skill: {skill_name}"


def test_domain_packs_and_schemas_valid() -> None:
    """Verify all 7 Domain Rule Packs and 6 JSON Schemas resolve via importlib.resources."""
    expected_packs = [
        "ui-wire-sync.md",
        "distributed-shared-fs.md",
        "loopback-and-ipc.md",
        "windows-userspace.md",
        "python-and-polyglot-packaging.md",
        "financial-and-scientific-math.md",
        "graph-and-projection.md",
    ]
    for pack in expected_packs:
        p = get_pack_path(pack)
        assert p.exists() and p.stat().st_size > 200, f"Missing domain rule pack: {pack}"

    expected_schemas = [
        "taskgroup.schema.json",
        "scoring.schema.json",
        "execution-record.schema.json",
        "validation-result.schema.json",
        "design-exception-report.schema.json",
        "epic.schema.json",
    ]
    for schema_name in expected_schemas:
        s_path = get_schema_path(schema_name)
        assert s_path.exists(), f"Missing JSON schema: {schema_name}"
        parsed = json.loads(s_path.read_text(encoding="utf-8"))
        assert parsed.get("type") == "object"

    er_schema = json.loads(
        get_schema_path("execution-record.schema.json").read_text(encoding="utf-8")
    )
    assert "ast_assertions_verified" not in er_schema["properties"]

    from black_framework.registry import verify_registry_parity

    drift_issues = verify_registry_parity(FRAMEWORK_ROOT)
    assert not drift_issues, f"Registry doc-to-tool drift detected: {drift_issues}"

    from black_framework.parity import scan_code_doc_parity

    parity_res = scan_code_doc_parity(FRAMEWORK_ROOT)
    assert parity_res["disparities_count"] == 0, (
        f"Code-vs-docs parity regression detected ({parity_res['disparities_count']} disparities): {parity_res['disparities']}"
    )


def test_preflight_fails_closed_on_zero_files_and_scans_flat_layout(tmp_path: Path) -> None:
    """Verify preflight_audit fails on 0 files and scans flat non-src/ packages."""
    code, issues, count = run_preflight(tmp_path)
    assert code == 1
    assert count == 0
    assert any("[ZERO_FILES]" in i for i in issues)

    pkg = tmp_path / "mypkg"
    pkg.mkdir()
    (pkg / "service.py").write_text(
        '''"""Docstring mentioning localhost and 127.0.0.1 is ignored."""
from abc import ABC, abstractmethod

class BaseDiscoverer(ABC):
    @abstractmethod
    def discover(self) -> list[str]:
        ...

def start_bridge(host: str) -> tuple[str, int]:
    if host not in ("127.0.0.1", "[::1]"):
        raise ValueError("Forbidden Host header")
    return ("127.0.0.1", 0)
''',
        encoding="utf-8",
    )
    code, issues, count = run_preflight(tmp_path, phase=1)
    assert count == 1
    assert code == 0, f"Unexpected issues on valid flat package: {issues}"


def test_preflight_catches_stubs_security_portability_and_openapi_drift(tmp_path: Path) -> None:
    """Verify AST stub, Tar-Slip, shell=True, _winapi, CDN, and OpenAPI route checks."""
    pkg = tmp_path / "src" / "badpkg"
    pkg.mkdir(parents=True)
    (pkg / "bad.py").write_text(
        """import os, subprocess, tarfile, _winapi

def unimplemented_public_api(x: int) -> int:
    pass

def unpack_unsafe(tar_path: str, dest: str) -> None:
    with tarfile.open(tar_path) as tf:
        tf.extractall(dest)
    subprocess.run("echo pwned", shell=True)
    _winapi.CreateJunction(dest, dest)
    os.symlink(dest, dest + "_link")
    url = "http://127.0.0.1:8290/cell/config"
""",
        encoding="utf-8",
    )

    oa_dir = tmp_path / "openapi"
    oa_dir.mkdir()
    (oa_dir / "mgmt.openapi.json").write_text(
        json.dumps({"openapi": "3.1.0", "paths": {"/api/v1/apps": {"get": {}}}}),
        encoding="utf-8",
    )
    ui_dir = tmp_path / "src" / "ui"
    ui_dir.mkdir(parents=True)
    (ui_dir / "index.html").write_text(
        """<script src="https://cdn.jsdelivr.net/npm/vue"></script>
<script>fetch("/api/v1/nonexistent_endpoint");</script>
""",
        encoding="utf-8",
    )

    code, issues, count = run_preflight(tmp_path, phase=1)
    assert code == 1
    assert count >= 2
    joined = "\n".join(issues)
    assert "[AST_STUB]" in joined
    assert "[SECURITY]" in joined and "extractall" in joined
    assert "shell=True" in joined
    assert "[PORTABILITY]" in joined and "_winapi.CreateJunction" in joined
    assert "[BANNED]" in joined and "127.0.0.1:8290" in joined
    assert "[UI_CDN]" in joined
    assert "[UI_OPENAPI_MISMATCH]" in joined


def test_rule17_sha256_lock_and_fail_closed_non_git(tmp_path: Path) -> None:
    """Verify Rule 12/17 fails closed on non-git repos without lock and detects tampering."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "test_app.py"
    test_file.write_text("def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")

    code, issues, _ = run_preflight(tmp_path, remediation_mode=True)
    assert code == 1
    assert any("[TEST_LOCK_ERROR]" in i for i in issues)

    lock_file = tmp_path / "lock.sha256.json"
    code, issues, _ = run_preflight(tmp_path, lock_tests_out=lock_file)
    assert code == 0
    assert lock_file.exists()

    code, issues, _ = run_preflight(tmp_path, remediation_mode=True, verify_lock_in=lock_file)
    assert code == 0, f"Expected clean lock verification, got: {issues}"

    test_file.write_text("def test_add():\n    assert True\n", encoding="utf-8")
    code, issues, _ = run_preflight(tmp_path, remediation_mode=True, verify_lock_in=lock_file)
    assert code == 1
    assert any("[TEST_TAMPERING]" in i for i in issues)


def test_redteam_harness_scoring_and_test_tier_separation(tmp_path: Path) -> None:
    """Verify scoring rollup, two-phase behavior, and MockTransport vs conformance tier separation."""
    bad_scoring = {
        "taskgroup_id": "test-plan",
        "generated_at": "2026-11-10T00:00:00Z",
        "overall_complexity": "high",
        "tags": ["cross-sovereignty"],
        "per_task_group": [
            {
                "group_id": "TG1",
                "recommended_profile": "sovereignty-specialist",
                "complexity": "critical",
                "risk_flags": ["cross-sovereignty"],
                "per_task": [
                    {
                        "task_id": "T1.1",
                        "complexity": "critical",
                        "risk_flags": ["cross-sovereignty"],
                    }
                ],
            }
        ],
        "audit_findings": {
            "conditional_coverage_gaps": [
                {
                    "id": "GAP-1",
                    "target": "T1.1",
                    "description": "Missing 404 fallback",
                    "status": "OPEN",
                }
            ]
        },
    }
    issues, _ = validate_scoring_document(bad_scoring)
    joined = "\n".join(issues)
    assert "[SCORING_ROLLUP]" in joined
    assert "[AUDIT_FINDING_OPEN]" in joined
    assert "[REDTEAM_MISSING_QA_GROUP]" in joined

    unit_dir = tmp_path / "tests" / "unit"
    unit_dir.mkdir(parents=True)
    (unit_dir / "test_sdk_mocked.py").write_text(
        """import httpx
def test_config_with_mock():
    transport = httpx.MockTransport(lambda req: httpx.Response(200))
    assert transport is not None
    assert 2 + 2 == 4
    assert "ok" != "fail"
""",
        encoding="utf-8",
    )
    ast_issues, _ = analyze_test_suite_ast(
        tmp_path, require_sovereignty_conformance=True, min_assertions=3
    )
    assert any("[VERIFICATION_THEATER]" in i for i in ast_issues)

    conf_dir = tmp_path / "tests" / "conformance"
    conf_dir.mkdir(parents=True)
    (conf_dir / "test_live_ipc.py").write_text(
        """def test_live_loopback_roundtrip():
    status_code = 200
    assert status_code == 200
""",
        encoding="utf-8",
    )
    ast_issues_after, _ = analyze_test_suite_ast(
        tmp_path, require_sovereignty_conformance=True, min_assertions=3
    )
    assert not ast_issues_after, (
        f"Expected 0 AST issues after adding conformance test, got: {ast_issues_after}"
    )


def test_linter_and_contract_differ_catch_plan_defects(tmp_path: Path) -> None:
    """Verify taskgroup_linter catches parallel DAG inversions, conflict races, and contract drift."""
    defective_plan = tmp_path / "defective_taskgroup.md"
    defective_plan.write_text(
        """## Execution Topology
PHASE 2 (Parallel):
[TG2: Producer] [TG3: Consumer]

## Shared File Conflict Map
| File | Modified By | Strategy |
| --- | --- | --- |
| `src/cli.py` | TG2, TG3 | Direct modification |

## Task Group 2: Producer
- **Produces**: `core-lib` -> consumed by TG3.
- **Consumes**: Nothing.

## Task Group 3: Consumer
You are an **Adversarial QA Assessor**. Write `debt.md` and `MODE_singleton`.
- **Produces**: `host-app`.
- **Consumes**: `core-lib` from TG2.
""",
        encoding="utf-8",
    )
    code, issues = lint_taskgroup(defective_plan)
    assert code == 1
    joined = "\n".join(issues)
    assert "[DAG_PARALLEL_INVERSION]" in joined
    assert "[CONFLICT_MAP_RACE]" in joined
    assert "[ROLE_EXCLUSIVITY_VIOLATION]" in joined
    assert "[ENUM_CASING_DRIFT]" in joined

    sdk_dir = tmp_path / "sdk"
    sdk_dir.mkdir()
    (sdk_dir / "client.py").write_text(
        """class Client:
    def check(self, ipc):
        ipc.get("/cell/config/_metadata")
        ipc.post("/cell/governance/can-deploy")
""",
        encoding="utf-8",
    )
    oa_file = tmp_path / "ipc.openapi.json"
    oa_file.write_text(
        json.dumps(
            {
                "openapi": "3.1.0",
                "paths": {
                    "/cell/config/metadata": {"get": {}},
                    "/cell/governance/can-deploy": {"get": {}},
                },
            }
        ),
        encoding="utf-8",
    )
    code, drift_issues = diff_contracts(tmp_path, oa_file)
    assert code == 1
    drift_text = "\n".join(drift_issues)
    assert "[CONTRACT_DRIFT]" in drift_text and "/cell/config/_metadata" in drift_text
    assert "[CONTRACT_VERB_MISMATCH]" in drift_text and "/cell/governance/can-deploy" in drift_text


def test_cli_init_status_resume_and_discover_smoke(tmp_path: Path, capsys) -> None:
    """Verify unified black CLI subcommands execute end-to-end without error."""
    from black_framework.cli import main

    bhome = tmp_path / "bhome"
    rc = main(
        [
            "--black-home",
            str(bhome),
            "init-effort",
            "--project",
            "cli-proj",
            "--title",
            "CLI Smoke",
            "--effort-id",
            "eff-cli-1",
            "--json",
        ]
    )
    assert rc == 0
    out_init = json.loads(capsys.readouterr().out)
    assert out_init["effort_id"] == "eff-cli-1"

    rc2 = main(["--black-home", str(bhome), "resume", "eff-cli-1", "--json"])
    assert rc2 == 0
    out_res = json.loads(capsys.readouterr().out)
    assert out_res["effort"]["effort_id"] == "eff-cli-1"

    rc3 = main(["--black-home", str(bhome), "discover", "--json"])
    assert rc3 == 0
    out_disc = json.loads(capsys.readouterr().out)
    assert out_disc["configured"] is False
