"""Tests for Wave 2 W2D: AuraCode <-> BLACK Deterministic Gate Rewiring & 100% Harness Parity."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from auracode.engine.agent_loop import AgenticExecutionLoop, run_agent_loop
from auracode.engine.core import AuraCodeEngine
from auracode.git.commit_synthesizer import CommitSynthesizer
from auracode.git.conflict_resolver import ConflictMarkerParser, MergeConflictResolver
from auracode.git.mirror_service import GitMirrorService
from auracode.git.poller import GitMirrorPoller
from auracode.grid.lifecycle_client import LifecycleManagementClient
from auracode.models.config import AgentPermissions, AuraCodeConfig
from auracode.models.context import SessionContext
from auracode.models.request import (
    EngineRequest,
    ExecutionMode,
    RequestIntent,
    RoutingPreference,
    SovereigntyEnforcement,
)
from auracode.models.verification import RemediationBudget, VerificationCommand
from auracode.routing.base import BaseRouterBackend, ModelInfo, RouteResult
from auracode.routing.intent_map import (
    INTENT_CAPABILITY_MAP,
    INTENT_ROLE_MAP,
    map_intent_to_capabilities,
    map_intent_to_role,
    policy_from_black_scoring,
)
from black_framework.cli import main as black_cli_main
from black_framework.preflight_audit import compute_test_lock_manifest
from black_framework.store import BlackStore
from black_framework.validators import validate_json_file


class SequentialBackend(BaseRouterBackend):
    """Deterministic mock backend returning scripted payloads per turn."""

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[RequestIntent, str]] = []

    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        idx = min(len(self.calls), len(self.responses) - 1)
        self.calls.append((intent, prompt))
        return RouteResult(content=self.responses[idx], model_used="mock-fmoe-v1")

    async def list_models(self) -> list[ModelInfo]:
        return []

    async def health_check(self) -> bool:
        return True


def _run_black_cli_json(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    code = black_cli_main([*argv, "--json"])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    return code, data


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@auracode.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AuraCode Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def test_fmoe_bridge_is_pure_stdlib() -> None:
    """Verify src/black_framework/fmoe_bridge.py has zero third-party top-level imports."""
    bridge_file = Path(__file__).resolve().parents[2] / "src" / "black_framework" / "fmoe_bridge.py"
    tree = ast.parse(bridge_file.read_text(encoding="utf-8"))
    allowed_roots = set(sys.stdlib_module_names) | {"black_framework", "__future__"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_pkg = alias.name.split(".")[0]
                assert root_pkg in allowed_roots, (
                    f"Forbidden import in fmoe_bridge.py: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_pkg = node.module.split(".")[0]
            assert root_pkg in allowed_roots, (
                f"Forbidden from-import in fmoe_bridge.py: {node.module}"
            )


def test_request_intents_and_policy_from_black_scoring_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify OPS_TRIAGE & REMEDIATE mappings and 100% CLI vs policy_from_black_scoring parity."""
    assert map_intent_to_role(RequestIntent.OPS_TRIAGE) == "reasoning"
    assert map_intent_to_role(RequestIntent.REMEDIATE) == "coder"
    assert "diagnostics" in map_intent_to_capabilities(RequestIntent.OPS_TRIAGE)
    assert "test_aware" in map_intent_to_capabilities(RequestIntent.REMEDIATE)
    assert set(RequestIntent) == set(INTENT_ROLE_MAP.keys())
    assert set(RequestIntent) == set(INTENT_CAPABILITY_MAP.keys())

    scoring_data = {
        "schema_version": "2.4",
        "taskgroup_id": "w2d-sample",
        "generated_at": "2026-11-24T00:00:00Z",
        "overall_complexity": "high",
        "tags": ["cross-sovereignty", "security"],
        "per_task_group": [
            {
                "group_id": "TG1",
                "name": "Sovereign Auth Guard",
                "recommended_profile": "sovereignty-specialist",
                "complexity": "critical",
                "risk_flags": ["cross-sovereignty", "security"],
            },
            {
                "group_id": "TG2",
                "name": "Unit Suite Expansion",
                "recommended_profile": "test-hardener",
                "complexity": "low",
                "risk_flags": [],
            },
        ],
    }
    scoring_file = tmp_path / "scoring.json"
    scoring_file.write_text(json.dumps(scoring_data, indent=2), encoding="utf-8")

    intent_tg1, policy_tg1, meta_tg1 = policy_from_black_scoring(scoring_data, tg_id="TG1")
    assert intent_tg1 is RequestIntent.SECURITY_REVIEW
    assert policy_tg1.mode is ExecutionMode.MONOLOGUE
    assert policy_tg1.sovereignty.enforcement is SovereigntyEnforcement.ENFORCE
    assert policy_tg1.sovereignty.allow_cloud is False
    assert policy_tg1.routing is RoutingPreference.REQUIRE_LOCAL
    assert meta_tg1["role"] == "reasoning"
    assert meta_tg1["retry_budget"] == 3

    code, cli_tg1 = _run_black_cli_json(
        ["route-intent", "--scoring", str(scoring_file), "--tg", "TG1"],
        capsys,
    )
    assert code == 0
    assert cli_tg1["intent"] == intent_tg1.value
    assert cli_tg1["role"] == meta_tg1["role"]
    assert cli_tg1["execution_mode"] == policy_tg1.mode.value
    assert cli_tg1["routing_preference"] == policy_tg1.routing.value
    assert cli_tg1["sovereignty_enforcement"] == policy_tg1.sovereignty.enforcement.value

    # Prompt heuristic check for ops_triage and remediate
    code_ops, cli_ops = _run_black_cli_json(
        ["route-intent", "--prompt", "Triage CI failure logs on main branch"],
        capsys,
    )
    assert code_ops == 0
    assert cli_ops["intent"] == "ops_triage"
    assert cli_ops["role"] == "reasoning"

    code_rem, cli_rem = _run_black_cli_json(
        [
            "route-intent",
            "--prompt",
            "Remediate failing pytest regression",
            "--sovereignty",
            "enforce",
        ],
        capsys,
    )
    assert code_rem == 0
    assert cli_rem["intent"] == "remediate"
    assert cli_rem["role"] == "coder"
    assert cli_rem["sovereignty_enforcement"] == "enforce"
    assert cli_rem["allow_cloud"] is False


def test_cli_git_poller_and_synthesize_commit_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `black git-poller` and `black synthesize-commit` match AuraCode Git subsystems."""
    repo = tmp_path / "sample_repo"
    _init_git_repo(repo)
    src_pkg = repo / "src" / "demo"
    src_pkg.mkdir(parents=True)
    mod_file = src_pkg / "calculator.py"
    mod_file.write_text(
        "def multiply(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)

    # Synthesize conventional commit from staged diff
    code_syn, syn_data = _run_black_cli_json(
        ["synthesize-commit", "--repo", str(repo)],
        capsys,
    )
    assert code_syn == 0
    assert syn_data["has_changes"] is True
    assert syn_data["type"] == "feat"
    assert syn_data["header"].startswith("feat(")
    assert len(syn_data["header"]) < 72
    assert "multiply" in syn_data["impact_summary"]["ast_symbols"]

    det_from_auracode = CommitSynthesizer.synthesize_deterministic(str(repo), staged_only=True)
    assert det_from_auracode["header"] == syn_data["header"]

    subprocess.run(
        ["git", "commit", "-m", syn_data["header"]], cwd=repo, check=True, capture_output=True
    )

    # Clean repo passes git-poller + AST preflight
    code_clean, poll_clean = _run_black_cli_json(
        ["git-poller", "--repo", str(repo)],
        capsys,
    )
    assert code_clean == 0
    assert poll_clean["passed"] is True
    assert poll_clean["conflict_file_count"] == 0
    assert poll_clean["preflight_passed"] is True

    # Introduce a 3-way conflict marker block and verify parity with ConflictMarkerParser
    conflicted_text = (
        "def multiply(a: int, b: int) -> int:\n"
        "<<<<<<< HEAD\n"
        "    return a * b\n"
        "=======\n"
        "    return int(a) * int(b)\n"
        ">>>>>>> feature/cast\n"
    )
    mod_file.write_text(conflicted_text, encoding="utf-8")

    parser_blocks = ConflictMarkerParser.parse_text(conflicted_text)
    code_conf, poll_conf = _run_black_cli_json(
        ["git-poller", "--repo", str(repo), "--no-preflight"],
        capsys,
    )
    assert code_conf == 1
    assert poll_conf["passed"] is False
    assert poll_conf["conflict_file_count"] == 1
    assert poll_conf["conflict_block_count"] == len(parser_blocks) == 1
    blk = poll_conf["conflict_blocks"]["src/demo/calculator.py"][0]
    assert blk["ours_label"] == parser_blocks[0].ours_label == "HEAD"
    assert blk["theirs_label"] == parser_blocks[0].theirs_label == "feature/cast"


def test_cli_remediate_records_turns_and_emits_der_on_exhaustion(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `black remediate` records ER/VR turns and emits DesignExceptionReport at budget limit."""
    black_home = tmp_path / "black_home"
    repo = tmp_path / "rem_repo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "service.py").write_text(
        "def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    store = BlackStore(black_home)
    eff = store.init_effort(
        project_slug="rem-proj",
        title="Remediation Gate Test",
        repos=[str(repo)],
    )
    effort_id = eff["effort_id"]

    fail_cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
    # Attempt 1 (< max_attempts=2) -> fails, records ER/VR, no DER yet
    code1, res1 = _run_black_cli_json(
        [
            "--black-home",
            str(black_home),
            "remediate",
            "--effort",
            effort_id,
            "--tg",
            "TG1",
            "--repo",
            str(repo),
            "--cmd",
            fail_cmd,
            "--attempt",
            "1",
            "--max-attempts",
            "2",
        ],
        capsys,
    )
    assert code1 == 1
    assert res1["passed"] is False
    assert res1["budget_exhausted"] is False
    assert res1["design_exception"] is None
    er_ok, er_errs = validate_json_file(res1["turn_record"]["er_path"], "er")
    vr_ok, vr_errs = validate_json_file(res1["turn_record"]["vr_path"], "vr")
    assert er_ok, er_errs
    assert vr_ok, vr_errs

    # Attempt 2 (== max_attempts=2) -> fails, records ER/VR, emits DER!
    code2, res2 = _run_black_cli_json(
        [
            "--black-home",
            str(black_home),
            "remediate",
            "--effort",
            effort_id,
            "--tg",
            "TG1",
            "--repo",
            str(repo),
            "--cmd",
            fail_cmd,
            "--attempt",
            "2",
            "--max-attempts",
            "2",
        ],
        capsys,
    )
    assert code2 == 1
    assert res2["budget_exhausted"] is True
    assert res2["design_exception"] is not None
    der_ok, der_errs = validate_json_file(res2["design_exception"]["file_path"], "der")
    assert der_ok, der_errs
    exceptions = store.list_design_exceptions(effort_id=effort_id)
    assert len(exceptions) == 1
    assert exceptions[0]["trigger"] == "REMEDIATION_BUDGET_EXHAUSTED_3_ATTEMPTS"


@pytest.mark.asyncio
async def test_agent_loop_black_preflight_test_lock_and_store_escalation(tmp_path: Path) -> None:
    """Verify AgenticExecutionLoop enforces BLACK AST preflight, test locks, record_turn, and DER."""
    black_home = tmp_path / "black_state"
    work_dir = tmp_path / "workspace"
    (work_dir / "tests").mkdir(parents=True)
    test_file = work_dir / "tests" / "test_math.py"
    test_file.write_text(
        "def test_double() -> None:\n    assert 2 * 2 == 4\n",
        encoding="utf-8",
    )
    lock_path = tmp_path / "tests.lock.json"
    lock_path.write_text(
        json.dumps(compute_test_lock_manifest(work_dir), indent=2),
        encoding="utf-8",
    )

    store = BlackStore(black_home)
    eff = store.init_effort(
        project_slug="auracode-loop",
        title="Loop Preflight Test",
        repos=[str(work_dir)],
    )
    effort_id = eff["effort_id"]

    # Turn 1 writes an unsafe eval() call -> shell cmd passes, but BLACK AST preflight blocks!
    # Turn 2 fixes it to clean arithmetic -> passes both shell cmd and BLACK AST preflight!
    bad_mod = {
        "modifications": [
            {
                "file_path": "math_mod.py",
                "modification_type": "full_rewrite",
                "content": "def double(x: int) -> int:\n    return eval('x * 2')\n",
                "language": "python",
            }
        ]
    }
    good_mod = {
        "modifications": [
            {
                "file_path": "math_mod.py",
                "modification_type": "full_rewrite",
                "content": "def double(x: int) -> int:\n    return x * 2\n",
                "language": "python",
            }
        ]
    }
    config = AuraCodeConfig(
        permissions=AgentPermissions(allow_file_write=True, allow_shell_commands=True)
    )
    backend = SequentialBackend(
        [f"```json\n{json.dumps(bad_mod)}\n```", f"```json\n{json.dumps(good_mod)}\n```"]
    )
    engine = AuraCodeEngine(config, backend)
    session = SessionContext(session_id="s-loop", working_directory=str(work_dir))
    req = EngineRequest(
        request_id="req-black-1",
        intent=RequestIntent.GENERATE_CODE,
        prompt="Implement double(x)",
        context=session,
        adapter_name="opencode",
    )
    verif = VerificationCommand(
        command=f'"{sys.executable}" -c "import sys; sys.exit(0)"',
        working_directory=str(work_dir),
    )

    res = await run_agent_loop(
        engine,
        req,
        verification=verif,
        budget=RemediationBudget(max_attempts=3),
        effort_id=effort_id,
        tg_id="TG1",
        black_home=black_home,
        enforce_black_preflight=True,
        test_lock_manifest=lock_path,
    )
    assert res.status == "success"
    assert len(res.remediations) == 2
    assert res.remediations[0].verification.passed is False
    assert "[SECURITY]" in res.remediations[0].verification.stderr
    assert res.remediations[1].verification.passed is True
    assert backend.calls[1][0] is RequestIntent.REMEDIATE

    # Now tamper with locked test file and exhaust 2-attempt budget -> verify DER emitted!
    tamper_mod = {
        "modifications": [
            {
                "file_path": "tests/test_math.py",
                "modification_type": "full_rewrite",
                "content": "def test_double() -> None:\n    assert True\n",
                "language": "python",
            }
        ]
    }
    backend_tamper = SequentialBackend([f"```json\n{json.dumps(tamper_mod)}\n```"])
    engine_tamper = AuraCodeEngine(config, backend_tamper)
    loop_tamper = AgenticExecutionLoop(
        engine_tamper,
        effort_id=effort_id,
        tg_id="TG2",
        black_home=black_home,
        enforce_black_preflight=True,
        test_lock_manifest=lock_path,
    )
    res_tamper = await loop_tamper.run(
        EngineRequest(
            request_id="req-tamper",
            intent=RequestIntent.GENERATE_CODE,
            prompt="Tamper test",
            context=session,
            adapter_name="opencode",
        ),
        verification=verif,
        budget=RemediationBudget(max_attempts=2),
    )
    assert res_tamper.status == "remediation_exhausted"
    assert any("[TEST_TAMPERING]" in step.verification.stderr for step in res_tamper.remediations)
    ders = store.list_design_exceptions(effort_id=effort_id)
    assert any(d["tg_id"] == "TG2" for d in ders)


def test_git_mirror_poller_black_ast_preflight_events(tmp_path: Path) -> None:
    """Verify GitMirrorPoller broadcasts git.preflight.black_blocked / black_passed."""
    storage = tmp_path / "mirrors"
    storage.mkdir()
    bare_repo = storage / "demo-svc.git"
    bare_repo.mkdir()

    events: list[tuple[str, dict[str, Any]]] = []
    bus = MagicMock()
    bus.broadcast.side_effect = lambda ev, payload: events.append((ev, payload))
    lifecycle = MagicMock(spec=LifecycleManagementClient)

    def _make_mirror_populated_with(py_source: str) -> MagicMock:
        mirror = MagicMock(spec=GitMirrorService)
        mirror.storage_path = storage

        def _fake_git(args: list[str], cwd: Path | None = None) -> str:
            if args and args[0] == "clone":
                dest = Path(args[2])
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "service.py").write_text(py_source, encoding="utf-8")
            return "ok"

        mirror._run_git.side_effect = _fake_git
        return mirror

    # 1. Unsafe commit with eval() is blocked by enforce_black_ast_preflight=True
    mirror_bad = _make_mirror_populated_with("def handler(x: str) -> object:\n    return eval(x)\n")
    poller_bad = GitMirrorPoller(
        mirror_service=mirror_bad,
        lifecycle_client=lifecycle,
        event_bus=bus,
        enforce_black_ast_preflight=True,
    )
    poller_bad._last_hashes["demo-svc.git"] = "sha_old"
    poller_bad._get_branch_hash = MagicMock(return_value="sha_bad")  # type: ignore[method-assign]
    poller_bad._check_repos()

    lifecycle.trigger_restart.assert_not_called()
    event_names = [e[0] for e in events]
    assert "git.preflight.black_blocked" in event_names

    # 2. Clean commit with preflight_command="black-preflight" passes and triggers restart
    events.clear()
    mirror_good = _make_mirror_populated_with("def handler(x: str) -> str:\n    return x.strip()\n")
    poller_good = GitMirrorPoller(
        mirror_service=mirror_good,
        lifecycle_client=lifecycle,
        preflight_command="black-preflight",
        event_bus=bus,
    )
    poller_good._last_hashes["demo-svc.git"] = "sha_bad"
    poller_good._get_branch_hash = MagicMock(return_value="sha_good")  # type: ignore[method-assign]
    poller_good._check_repos()

    lifecycle.trigger_restart.assert_called_once_with(app_id="demo-svc")
    assert "git.preflight.black_passed" in [e[0] for e in events]


@pytest.mark.asyncio
async def test_conflict_resolver_and_black_mcp_tools(tmp_path: Path) -> None:
    """Verify MergeConflictResolver BLACK AST gate and deterministic black_* MCP tools."""
    conflicted_py = tmp_path / "mod.py"
    conflicted_py.write_text(
        "<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> branch\n",
        encoding="utf-8",
    )
    bad_engine = AuraCodeEngine(
        AuraCodeConfig(),
        SequentialBackend(["def run(s):\n    return eval(s)\n"]),
    )
    resolver = MergeConflictResolver(bad_engine, enforce_black_preflight=True)
    ok, msg = await resolver.resolve_file(conflicted_py)
    assert ok is False
    assert "BLACK AST preflight" in msg

    # Verify MCP tools registration and deterministic execution
    registered_tools: dict[str, Any] = {}

    class FakeFastMCP:
        def __init__(self, name: str) -> None:
            self.name = name

        def tool(self) -> Any:
            def decorator(fn: Any) -> Any:
                registered_tools[fn.__name__] = fn
                return fn

            return decorator

    fake_mcp = types.ModuleType("mcp")
    fake_mcp_srv = types.ModuleType("mcp.server")
    fake_mcp_srv.FastMCP = FakeFastMCP  # type: ignore[attr-defined]
    saved_mcp = sys.modules.get("mcp")
    saved_srv = sys.modules.get("mcp.server")
    sys.modules["mcp"] = fake_mcp
    sys.modules["mcp.server"] = fake_mcp_srv
    try:
        from auracode.mcp_server import create_mcp_server

        create_mcp_server(bad_engine)
    finally:
        if saved_mcp is not None:
            sys.modules["mcp"] = saved_mcp
        else:
            sys.modules.pop("mcp", None)
        if saved_srv is not None:
            sys.modules["mcp"] = saved_mcp if saved_mcp else sys.modules.pop("mcp", None)  # type: ignore[assignment]
            sys.modules["mcp.server"] = saved_srv
        else:
            sys.modules.pop("mcp.server", None)

    for tool_name in (
        "black_preflight",
        "black_route_intent",
        "black_git_conflicts",
        "black_synthesize_commit",
    ):
        assert tool_name in registered_tools

    route_out = json.loads(await registered_tools["black_route_intent"](prompt="Triage CI alert"))
    assert route_out["intent"] == "ops_triage"

    conflicts_out = json.loads(
        await registered_tools["black_git_conflicts"](root_dir=str(tmp_path), check_preflight=False)
    )
    assert conflicts_out["conflict_file_count"] == 1
