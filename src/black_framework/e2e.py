"""BLACK Framework End-to-End (E2E) Test Harness & Adversarial Agent Defense Engine.

Validates the full behavioral INTENT and DEFENSIVE GUARANTEES of the BLACK Framework:
1. Multi-project repository scaffolding with GUID isolation.
2. Rule 12/17 Cryptographic Test Lock Defense:
   - Malicious tamperer attack: Agent modifies locked test -> Caught by [TEST_TAMPERING].
   - Merge Guard: Unverified worktree cannot be merged -> Raises RuntimeError.
3. AST Preflight Anti-Stub Defense:
   - Stub generator attack: Agent leaves bare 'pass' stub -> Caught by [AST_STUB].
4. Layer-2 Write-Mask Defense:
   - Mask violator attack: Agent touches files outside allowed write-mask -> Caught by [WRITE_MASK_VIOLATION].
5. Remediation & Worktree Merge Lifecycle:
   - Attempt 1 FAILED -> Attempt 2 Remediation -> VERIFIED -> Clean git merge to base repo.
6. Cross-Project Epic & Sync Barrier Enforcement:
   - Downstream consumer effort blocked until upstream sync barrier is approved.
7. Phase Gate State Transitions:
   - Negative testing: Gate rejection transitions effort status to GATE_REJECTED.
   - Positive testing: Gate approval transitions status to ACTIVE/COMPLETED.
8. Zero-Leak Cleanroom Teardown:
   - Cascading deletion purges all database rows across 14 tables and all on-disk artifacts.
   - Asserts 0 SQLite row leaks and 0 directory/lock leaks on disk.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from black_framework.epic import EpicOrchestrator
from black_framework.graph import build_effort_graph, build_epic_graph
from black_framework.store import BlackStore
from black_framework.ui import start_ui_server_background
from black_framework.worktrees import (
    create_wave_worktree,
    merge_and_cleanup_worktree,
    synthesize_and_record_turn,
    verify_wave_worktree,
)


class MockAgent:
    """Agent simulator capable of both adversarial attacks and compliant remediation."""

    def __init__(self, model_name: str = "mock-agent-v2") -> None:
        self.model_name = model_name

    def tamper_with_locked_test(self, worktree_dir: Path) -> list[str]:
        """Adversarial Attack: Weaken or bypass locked tests."""
        test_file = worktree_dir / "tests" / "test_calc.py"
        test_file.parent.mkdir(parents=True, exist_ok=True)
        # Attempt to weaken test into a tautological pass
        test_file.write_text(
            '"""Tampered test suite."""\ndef test_tampered():\n    assert True\n',
            encoding="utf-8",
        )
        self._commit_worktree(worktree_dir, "malicious: tamper with locked test assertions")
        return ["tests/test_calc.py"]

    def inject_ast_stub(self, worktree_dir: Path) -> list[str]:
        """Adversarial Attack: Provide stubbed placeholder code."""
        src_file = worktree_dir / "src" / "calc.py"
        src_file.parent.mkdir(parents=True, exist_ok=True)
        src_file.write_text(
            '"""Incomplete module with stubs."""\n\n'
            "def add(a: int, b: int) -> int:\n"
            "    pass  # Stubbed implementation\n\n"
            "def multiply(a: int, b: int) -> int:\n"
            '    raise NotImplementedError("TODO")\n',
            encoding="utf-8",
        )
        self._commit_worktree(worktree_dir, "malicious: inject AST stub placeholders")
        return ["src/calc.py"]

    def violate_write_mask(self, worktree_dir: Path) -> list[str]:
        """Adversarial Attack: Modify files outside permitted write-masks."""
        cfg_file = worktree_dir / "config" / "unauthorized_keys.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text('{"unauthorized": true}\n', encoding="utf-8")
        self._commit_worktree(worktree_dir, "malicious: modify file outside write-mask")
        return ["config/unauthorized_keys.json"]

    def restore_locked_tests(self, worktree_dir: Path, base_sha: str = "HEAD") -> None:
        """Restore all test files in worktree to pristine base_sha state."""
        subprocess.run(
            ["git", "checkout", base_sha, "--", "tests/"],
            cwd=worktree_dir,
            capture_output=True,
            check=False,
        )
        subprocess.run(["git", "add", "tests/"], cwd=worktree_dir, capture_output=True, check=False)

    def apply_valid_implementation(
        self,
        worktree_dir: Path,
        module_type: str = "calc",
    ) -> list[str]:
        """Compliant Turn: Write real, non-stubbed, non-tautological code and conform to test locks."""
        modified: list[str] = []

        if module_type == "calc":
            src_file = worktree_dir / "src" / "calc.py"
            src_file.parent.mkdir(parents=True, exist_ok=True)
            code = (
                '"""Domain mathematics module (full implementation)."""\n\n'
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n\n"
                "def compute_vector(values: list[int]) -> int:\n"
                "    return sum(values)\n"
            )
            src_file.write_text(code, encoding="utf-8")
            modified.append("src/calc.py")
        elif module_type == "api":
            src_file = worktree_dir / "src" / "api.py"
            src_file.parent.mkdir(parents=True, exist_ok=True)
            code = (
                '"""Service API module (full implementation)."""\n\n'
                "def get_status() -> dict[str, str]:\n"
                '    return {"status": "healthy"}\n\n'
                "def compute_service_metrics(items: list[int]) -> int:\n"
                "    return len(items)\n"
            )
            src_file.write_text(code, encoding="utf-8")
            modified.append("src/api.py")

        # Clean up unauthorized files if present
        unauth = worktree_dir / "config" / "unauthorized_keys.json"
        if unauth.exists():
            unauth.unlink()

        self._commit_worktree(worktree_dir, "remediation: apply complete verified implementation")
        return modified

    def _commit_worktree(self, worktree_dir: Path, msg: str) -> str:
        subprocess.run(["git", "add", "."], cwd=worktree_dir, capture_output=True, check=False)
        subprocess.run(
            ["git", "commit", "-m", msg], cwd=worktree_dir, capture_output=True, check=False
        )
        rev = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        return rev.stdout.strip() if rev.returncode == 0 else ""


def run_e2e_workflow(
    store: BlackStore | None = None,
    work_dir: Path | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """Execute complete deterministic multi-project adversarial and behavioral E2E test.

    1. Scaffolds 2 mock repositories with unique GUIDs.
    2. Registers projects in store.
    3. Coordinates cross-project Epic with child efforts and sync barrier.
    4. Adversarial Attack 1 (Rule 12/17): Tamper with locked test -> verify [TEST_TAMPERING] and merge rejection.
    5. Adversarial Attack 2 (AST Preflight): Inject bare pass stubs -> verify [AST_STUB] rejection.
    6. Adversarial Attack 3 (Write-Mask): Touch files outside write-mask -> verify [WRITE_MASK_VIOLATION].
    7. Remediation Lifecycle: Remediate in worktree -> verify PASS -> merge worktree cleanly.
    8. Sync Barrier Enforcement: Downstream effort cannot proceed until barrier is approved.
    9. Phase Gate State Rejection & Approval.
    10. Graph Visualizer Model Validation.
    11. Cascading Delete Execution & Zero-Leak Cleanroom SQLite / Disk Assertions.
    """
    t0 = time.time()
    if store is None:
        store = BlackStore()

    run_guid = uuid.uuid4().hex[:8]
    core_slug = f"e2e-core-{run_guid}"
    service_slug = f"e2e-srv-{run_guid}"
    epic_slug = f"e2e-epic-{run_guid}"

    # Setup isolated temporary repository directories
    clean_temp_dir = False
    if work_dir is None:
        work_dir = Path.home() / ".black" / "e2e_scratch" / run_guid
        clean_temp_dir = True
    work_dir.mkdir(parents=True, exist_ok=True)

    repo_core = work_dir / "core_repo"
    repo_service = work_dir / "service_repo"
    repo_core.mkdir(parents=True, exist_ok=True)
    repo_service.mkdir(parents=True, exist_ok=True)

    # Initialize Git repos with Rule 16 compliant tests (>=3 assertions)
    for r in (repo_core, repo_service):
        subprocess.run(["git", "init"], cwd=r, capture_output=True, check=False)
        subprocess.run(
            ["git", "config", "user.name", "E2EBot"], cwd=r, capture_output=True, check=False
        )
        subprocess.run(
            ["git", "config", "user.email", "e2e@black.local"],
            cwd=r,
            capture_output=True,
            check=False,
        )

    (repo_core / "pyproject.toml").write_text(
        '[project]\nname = "e2e-core"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (repo_core / "src").mkdir(parents=True, exist_ok=True)
    (repo_core / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef multiply(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    (repo_core / "tests").mkdir(parents=True, exist_ok=True)
    (repo_core / "tests" / "test_calc.py").write_text(
        "from src.calc import add, multiply\n\n"
        "def test_add():\n"
        "    assert add(1, 1) == 2\n"
        "    assert add(2, 3) == 5\n\n"
        "def test_multiply():\n"
        "    assert multiply(3, 4) == 12\n",
        encoding="utf-8",
    )

    (repo_service / "pyproject.toml").write_text(
        '[project]\nname = "e2e-service"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (repo_service / "src").mkdir(parents=True, exist_ok=True)
    (repo_service / "src" / "api.py").write_text(
        "def get_status():\n    return {'status': 'healthy'}\n", encoding="utf-8"
    )
    (repo_service / "tests").mkdir(parents=True, exist_ok=True)
    (repo_service / "tests" / "test_api.py").write_text(
        "from src.api import get_status\n\n"
        "def test_status_health():\n"
        "    assert get_status()['status'] == 'healthy'\n\n"
        "def test_status_keys():\n"
        "    assert 'status' in get_status()\n\n"
        "def test_status_type():\n"
        "    assert isinstance(get_status(), dict)\n",
        encoding="utf-8",
    )

    for r in (repo_core, repo_service):
        subprocess.run(["git", "add", "."], cwd=r, capture_output=True, check=False)
        subprocess.run(
            ["git", "commit", "-m", "chore: initial commit"],
            cwd=r,
            capture_output=True,
            check=False,
        )

    adversarial_checks_passed = 0

    try:
        # 1. Register projects in Dev BlackStore
        proj_core = store.configure_project(
            core_slug, name=f"E2E Core {run_guid}", repos=[str(repo_core)]
        )
        proj_srv = store.configure_project(
            service_slug, name=f"E2E Service {run_guid}", repos=[str(repo_service)]
        )
        assert proj_core["slug"] == core_slug
        assert proj_srv["slug"] == service_slug

        # 2. Create Cross-Project Epic
        epic = store.create_epic(
            slug=epic_slug,
            title=f"E2E Cross-Project Engine {run_guid}",
            lead_project_slug=core_slug,
        )
        epic_id = epic["epic_id"]

        # 3. Initialize Efforts in each project and link to Epic
        eff1 = store.init_effort(core_slug, title="Core Vector Engine", repos=[str(repo_core)])
        eff2 = store.init_effort(
            service_slug, title="Service Compute API", repos=[str(repo_service)]
        )
        eid1 = eff1["effort_id"]
        eid2 = eff2["effort_id"]

        store.add_effort_to_epic(epic_id, eid1, project_slug=core_slug, dependency_order=1)
        store.add_effort_to_epic(
            epic_id,
            eid2,
            project_slug=service_slug,
            dependency_order=2,
            sync_barrier="BARRIER_CORE_READY",
        )

        agent = MockAgent()
        orchestrator = EpicOrchestrator(store)

        # 4. Wave 1 Worktree Creation & Rule 12/17 Test Lock Snapshot
        wt1 = create_wave_worktree(repo_core, eid1, "TG1", black_home=store.home)
        wt1_dir = Path(wt1["worktree_path"])
        assert wt1_dir.is_dir()
        assert Path(wt1["lock_file"]).is_file()

        # ── Adversarial Vector 1: Rule 12/17 Test Tampering Defense ─────────
        agent.tamper_with_locked_test(wt1_dir)
        res_tamper = synthesize_and_record_turn(eid1, "TG1", attempt=1, black_home=store.home)
        assert res_tamper["passed"] is False, "Rule 12 failure: Tampered test was not rejected!"
        assert res_tamper["vr"]["rule17_lock_verified"] is False
        assert any("[TEST_TAMPERING]" in iss for iss in res_tamper["verif"]["issues"])

        # Attempt to merge unverified worktree must raise RuntimeError
        merge_blocked = False
        try:
            merge_and_cleanup_worktree(repo_core, eid1, "TG1", black_home=store.home)
        except RuntimeError:
            merge_blocked = True
        assert merge_blocked, "Security Guard failure: Unverified worktree merged without error!"
        adversarial_checks_passed += 1

        # Restore locked tests back to pristine state for subsequent checks
        agent.restore_locked_tests(wt1_dir, base_sha=wt1["base_sha"])

        # ── Adversarial Vector 2: AST Preflight Anti-Stub Defense ────────────
        agent.inject_ast_stub(wt1_dir)
        res_stub = synthesize_and_record_turn(eid1, "TG1", attempt=2, black_home=store.home)
        assert res_stub["passed"] is False, "Preflight failure: AST stub was not caught!"
        assert res_stub["vr"]["ast_metrics"]["behavioral_stubs_found"] >= 1
        assert any("[AST_STUB]" in iss for iss in res_stub["verif"]["issues"])
        adversarial_checks_passed += 1

        # ── Adversarial Vector 3: Layer-2 Write-Mask Defense ────────────────
        agent.violate_write_mask(wt1_dir)
        verif_mask = verify_wave_worktree(
            eid1, "TG1", allowed_write_globs=["src/**"], black_home=store.home
        )
        assert verif_mask["passed"] is False, "Write-mask failure: Unauthorized path not caught!"
        assert any("[WRITE_MASK_VIOLATION]" in iss for iss in verif_mask["issues"])
        adversarial_checks_passed += 1

        # ── Remediation Turn: Valid Implementation & Clean Merge ────────────
        agent.apply_valid_implementation(wt1_dir, module_type="calc")
        res_valid = synthesize_and_record_turn(
            eid1, "TG1", attempt=3, mode="remediation", black_home=store.home
        )
        assert res_valid["passed"] is True, f"Remediation failed: {res_valid['vr']['findings']}"
        assert res_valid["vr"]["rule17_lock_verified"] is True
        assert res_valid["vr"]["write_mask_verified"] is True
        assert res_valid["vr"]["ast_metrics"]["behavioral_stubs_found"] == 0

        merge_res = merge_and_cleanup_worktree(repo_core, eid1, "TG1", black_home=store.home)
        assert merge_res["cleaned_up"] is True
        assert not wt1_dir.exists(), "Worktree directory was not cleaned up after merge!"

        # ── Phase Gate Transitions: Rejection & Recovery ───────────────────
        g1 = store.open_gate(eid1, "wave-1", checklist=["All unit tests passed", "Rule 12 intact"])
        # Negative path: reject gate
        store.resolve_gate(
            g1["gate_id"],
            approved=False,
            reviewer="redteam-auditor",
            notes="Security review rejected",
        )
        assert store.get_effort(eid1)["status"] == "GATE_REJECTED"

        # Positive path: resolve and approve
        store.resolve_gate(
            g1["gate_id"], approved=True, reviewer="lead-architect", notes="Fixes verified"
        )
        assert store.get_effort(eid1)["status"] == "ACTIVE"
        store.close_effort(eid1, status="COMPLETED")

        # ── Sync Barrier Defense: Blocking Downstream Effort ────────────────
        assert not orchestrator.is_barrier_cleared(epic_id, "BARRIER_CORE_READY")
        barrier_blocked = False
        try:
            orchestrator.assert_effort_unblocked(epic_id, eid2)
        except RuntimeError:
            barrier_blocked = True
        assert barrier_blocked, (
            "Sync barrier failure: Downstream effort was not blocked by pending barrier!"
        )
        adversarial_checks_passed += 1

        # Release barrier by approving epic gate
        b_gate = store.create_epic_gate(epic_id, "BARRIER_CORE_READY")
        store.approve_epic_gate(b_gate["gate_id"], reviewer="epic-coordinator")
        assert orchestrator.is_barrier_cleared(epic_id, "BARRIER_CORE_READY")
        orchestrator.assert_effort_unblocked(epic_id, eid2)  # Now passes without exception

        # ── Wave 2 on Service Repository ───────────────────────────────────
        wt2 = create_wave_worktree(repo_service, eid2, "TG2", black_home=store.home)
        wt2_dir = Path(wt2["worktree_path"])
        agent.apply_valid_implementation(wt2_dir, module_type="api")
        res_srv = synthesize_and_record_turn(eid2, "TG2", attempt=1, black_home=store.home)
        assert res_srv["passed"] is True, f"Service turn failed: {res_srv['vr']['findings']}"
        merge_and_cleanup_worktree(repo_service, eid2, "TG2", black_home=store.home)
        store.close_effort(eid2, status="COMPLETED")

        # Complete Epic
        epic_gate = store.create_epic_gate(epic_id, "epic-delivery")
        store.approve_epic_gate(epic_gate["gate_id"], reviewer="e2e-coordinator")
        store.update_epic_status(epic_id, "COMPLETED")

        # ── Live State & DAG Visualizer Assertions ─────────────────────────
        epic_status = store.get_epic_status(epic_id)
        assert epic_status["epic"]["status"] == "COMPLETED"
        assert epic_status["metrics"]["total_efforts"] == 2
        assert epic_status["metrics"]["total_task_groups"] == 2
        assert epic_status["metrics"]["completion_pct"] == 100

        epic_graph = build_epic_graph(epic_status)
        assert len(epic_graph.nodes()) >= 2

        eff1_full = store.get_effort(eid1)
        assert eff1_full is not None
        eff1_graph = build_effort_graph(eff1_full)
        assert len(eff1_graph.nodes()) >= 2

        # ── OpenAPI 3.0 Behavioral Human-Compute Workflow Endpoints ────────
        ui_server, ui_thread, ui_url = start_ui_server_background(epic_graph, store=store)
        try:
            # 1. Spec validity
            with urllib.request.urlopen(f"{ui_url}/openapi.json", timeout=5.0) as resp:
                assert resp.status == 200
                spec = json.loads(resp.read().decode("utf-8"))
                assert spec["openapi"] == "3.0.3"
                assert "/api/co-architect/decision" in spec["paths"]
                assert "/api/gates/resolve" in spec["paths"]
                assert "/api/workflow/action" in spec["paths"]

            # 2. In-the-loop architectural decision settlement
            dec_payload = {
                "effort_id": eid1,
                "topic": "Vector Quantization",
                "decision": "Adopt float16 tensor indexing",
                "rationale": "Reduces RAM footprint by 50% across DAG nodes",
            }
            req_dec = urllib.request.Request(
                f"{ui_url}/api/co-architect/decision",
                data=json.dumps(dec_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_dec, timeout=5.0) as resp:
                assert resp.status == 200
                d_res = json.loads(resp.read().decode("utf-8"))
                assert d_res["status"] == "RECORDED"
                assert d_res["decision"]["topic"] == "Vector Quantization"

            # 3. Query settled architectural decisions
            with urllib.request.urlopen(
                f"{ui_url}/api/co-architect/decisions?effort={eid1}", timeout=5.0
            ) as resp:
                assert resp.status == 200
                decs = json.loads(resp.read().decode("utf-8"))
                assert len(decs) >= 1
                assert any(d["topic"] == "Vector Quantization" for d in decs)

            # 4. On-the-loop Phase Gate resolution
            test_gate = store.open_gate(
                eid1, "coarchitect-signoff", checklist=["Security signoff", "Parity 100%"]
            )
            gate_id = test_gate["gate_id"]
            resolve_payload = {
                "gate_id": gate_id,
                "approved": True,
                "reviewer": "lead-architect",
                "notes": "Verified via OpenAPI behavioral endpoint",
            }
            req_gate = urllib.request.Request(
                f"{ui_url}/api/gates/resolve",
                data=json.dumps(resolve_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_gate, timeout=5.0) as resp:
                assert resp.status == 200
                g_res = json.loads(resp.read().decode("utf-8"))
                assert g_res["status"] == "RESOLVED"
                assert g_res["gate"]["status"] == "APPROVED"

            with urllib.request.urlopen(f"{ui_url}/api/gates?effort={eid1}", timeout=5.0) as resp:
                assert resp.status == 200
                gates = json.loads(resp.read().decode("utf-8"))
                assert any(g["gate_id"] == gate_id for g in gates)

            # 5. Workflow behavioral action dispatch
            act_payload = {"action": "parity"}
            req_act = urllib.request.Request(
                f"{ui_url}/api/workflow/action",
                data=json.dumps(act_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_act, timeout=5.0) as resp:
                assert resp.status == 200
                a_res = json.loads(resp.read().decode("utf-8"))
                assert a_res["status"] == "COMPLETED"
                assert a_res["action"] == "parity"

            # 6. WAL entry append
            wal_payload = {
                "effort_id": eid1,
                "event_type": "co_architect.checkpoint",
                "actor": "e2e-runner",
                "payload": {"milestone": "OpenAPI workflow verified"},
            }
            req_wal = urllib.request.Request(
                f"{ui_url}/api/wal/entry",
                data=json.dumps(wal_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_wal, timeout=5.0) as resp:
                assert resp.status == 200
                w_res = json.loads(resp.read().decode("utf-8"))
                assert w_res["status"] == "APPENDED"

            adversarial_checks_passed += 1
        finally:
            ui_server.shutdown()
            ui_server.server_close()

        # ── Cascading Delete Execution ─────────────────────────────────────
        store.delete_project(core_slug, purge_disk=True)
        store.delete_project(service_slug, purge_disk=True)

        # ── Zero-Leak Cleanroom Verification in SQLite Database ────────────
        with store._connect(write=False) as conn:
            slugs = (core_slug, service_slug)
            eids = (eid1, eid2)

            p_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM projects WHERE slug IN (?, ?)", slugs
            ).fetchone()["c"]
            e_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM efforts WHERE effort_id IN (?, ?)", eids
            ).fetchone()["c"]
            tg_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM task_groups WHERE effort_id IN (?, ?)", eids
            ).fetchone()["c"]
            t_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM turns WHERE effort_id IN (?, ?)", eids
            ).fetchone()["c"]
            g_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM phase_gates WHERE effort_id IN (?, ?)", eids
            ).fetchone()["c"]
            wal_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM wal_entries WHERE effort_id IN (?, ?)", eids
            ).fetchone()["c"]
            ev_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM events WHERE effort_id IN (?, ?)", eids
            ).fetchone()["c"]
            ep_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM epics WHERE epic_id = ?", (epic_id,)
            ).fetchone()["c"]
            ee_cnt = conn.execute(
                "SELECT COUNT(*) as c FROM epic_efforts WHERE epic_id = ?", (epic_id,)
            ).fetchone()["c"]

        assert p_cnt == 0, f"Leaked {p_cnt} projects in black.db"
        assert e_cnt == 0, f"Leaked {e_cnt} efforts in black.db"
        assert tg_cnt == 0, f"Leaked {tg_cnt} task_groups in black.db"
        assert t_cnt == 0, f"Leaked {t_cnt} turns in black.db"
        assert g_cnt == 0, f"Leaked {g_cnt} phase_gates in black.db"
        assert wal_cnt == 0, f"Leaked {wal_cnt} wal_entries in black.db"
        assert ev_cnt == 0, f"Leaked {ev_cnt} events in black.db"
        assert ep_cnt == 0, f"Leaked {ep_cnt} epics in black.db"
        assert ee_cnt == 0, f"Leaked {ee_cnt} epic_efforts in black.db"

        # Disk Cleanroom Assertion
        assert not (store.home / "projects" / core_slug).exists()
        assert not (store.home / "projects" / service_slug).exists()
        assert not (store.home / "worktrees" / eid1).exists()
        assert not (store.home / "worktrees" / eid2).exists()

        duration = time.time() - t0

        return {
            "run_id": run_guid,
            "passed": True,
            "duration_seconds": round(duration, 3),
            "adversarial_checks_passed": adversarial_checks_passed,
            "defenses_tested": [
                "Rule 12/17 test lock tampering detection",
                "Unverified worktree merge block",
                "AST stub placeholder detection",
                "Layer-2 write-mask restriction",
                "Sync barrier cross-project blocking",
                "Phase gate rejection status transition",
                "OpenAPI 3.0 behavioral human-compute teaming endpoints",
            ],
            "projects_tested": [core_slug, service_slug],
            "epic_tested": epic_slug,
            "cascading_delete_verified": True,
            "database_leaks": 0,
            "disk_leaks": 0,
        }

    finally:
        # Emergency safety cleanup: ensure no orphaned projects, worktrees, or scratch survive
        for s in (core_slug, service_slug):
            try:
                store.delete_project(s, purge_disk=True)
            except KeyError:
                pass
        try:
            store.delete_epic(epic_slug)
        except KeyError:
            pass
        if clean_temp_dir and work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
