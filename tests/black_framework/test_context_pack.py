"""Comprehensive tests for `black context-pack` and skill-manifest parity gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from auracode.black import get_schema_path
from auracode.black.cli import main as auracode_black_cli_main
from auracode.black.context_pack import (
    build_context_pack,
    export_context_pack,
    redact_secrets,
    render_context_pack,
)
from auracode.black.parity import scan_code_doc_parity
from auracode.black.validators import validate_against_schema
from black_framework import context_pack as bf_context_pack
from black_framework.cli import main as bf_cli_main


def test_dual_namespace_parity() -> None:
    """Ensure auracode.black.context_pack and black_framework.context_pack resolve identically."""
    assert bf_context_pack.build_context_pack is build_context_pack
    assert bf_context_pack.export_context_pack is export_context_pack
    assert bf_context_pack.redact_secrets is redact_secrets
    assert bf_context_pack.render_context_pack is render_context_pack
    assert bf_cli_main is auracode_black_cli_main


def test_redact_secrets_counts_and_zero_leakage() -> None:
    """Verify secret patterns are redacted accurately with zero token leakage."""
    raw = (
        "api_key: sk-1234567890abcdefghij\n"
        'openai_api_key: "sk-proj-ABCDEF1234567890"\n'
        "nvidia_key = nvapi-9876543210zyxwvutsrq\n"
        "google_key = AIzaSyDummyTestKey1234567890\n"
        "gh_tok = ghp_1234567890abcdefghij\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig\n"
        "db_password: 'super-secret-password'\n"
        "client_secret=my_top_secret_val\n"
        "token: plain_token_value_123\n"
        "api_key: null\n"
        "token: str\n"
        "safe_setting: enabled\n"
    )
    redacted, count = redact_secrets(raw)

    assert count == 9
    for forbidden in (
        "sk-1234567890abcdefghij",
        "sk-proj-ABCDEF1234567890",
        "nvapi-9876543210zyxwvutsrq",
        "AIzaSyDummyTestKey1234567890",
        "ghp_1234567890abcdefghij",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "super-secret-password",
        "my_top_secret_val",
        "plain_token_value_123",
    ):
        assert forbidden not in redacted, f"Leaked secret token: {forbidden}"

    assert "safe_setting: enabled" in redacted
    assert "api_key: null" in redacted
    assert "token: str" in redacted
    assert "[REDACTED]" in redacted


def test_python_ast_contract_extraction_strips_bodies(tmp_path: Path) -> None:
    """Verify Python AST extractor keeps signatures/docstrings/env_keys/config_keys and strips bodies."""
    repo = tmp_path / "py_repo"
    src = repo / "src" / "demo"
    src.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        """[project]
name = "demo"
version = "0.1.0"

[project.scripts]
demo-cli = "demo.main:run"

[project.entry-points."demo.plugins"]
alpha = "demo.plugins:AlphaPlugin"
""",
        encoding="utf-8",
    )
    (repo / "app.manifest.json").write_text(
        json.dumps({"appId": "demo", "version": "0.1.0"}),
        encoding="utf-8",
    )
    (src / "provider_config.py").write_text(
        '''"""Provider configuration module.

Extra details here.
"""
import os
from dataclasses import dataclass

@dataclass
class ProviderSettings:
    """Settings for an LLM provider."""
    model_name: str
    timeout_seconds: int = 30
    _internal_flag: bool = False

    def resolve_endpoint(self, cfg: dict) -> str:
        """Return effective endpoint URL."""
        secret_body_marker = "IMPLEMENTATION_BODY_MUST_NOT_APPEAR"
        base = cfg.get("base_url", "http://example.local")
        env = os.environ.get("PROVIDER_ENDPOINT")
        return env or f"{base}/{secret_body_marker}"

    def _private_helper(self) -> None:
        return None

def load_provider(config: dict) -> ProviderSettings:
    """Load provider settings from config dict."""
    key = os.environ["PROVIDER_API_KEY"]
    alt = os.getenv("PROVIDER_ALT_KEY")
    mode = config.get("routing_mode", "local")
    BODY_ONLY_VALUE = f"{key}:{alt}:{mode}"
    raise RuntimeError(BODY_ONLY_VALUE)

def _internal_fn() -> int:
    return 42
''',
        encoding="utf-8",
    )

    pack = build_context_pack([repo], include_globs=["*provider*.py"], fmt="json")
    assert pack["schema_version"] == "1.0"
    assert pack["truncated"] is False

    # Validate against both stdlib validator and draft 2020-12 jsonschema if installed
    errs = validate_against_schema(pack, "context_pack")
    assert not errs, f"Schema validation errors: {errs}"
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(get_schema_path("context_pack.v1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(pack)

    r = pack["repos"][0]
    assert r["name"] == "py_repo"
    assert "pyproject.toml" in r["build_manifests"]
    assert r["entry_points"]["scripts"] == {"demo-cli": "demo.main:run"}
    assert r["entry_points"]["entry_points"] == {
        "demo.plugins": {"alpha": "demo.plugins:AlphaPlugin"}
    }
    assert r["app_manifest"] == {"appId": "demo", "version": "0.1.0"}
    assert len(r["contracts"]) == 1

    c = r["contracts"][0]
    assert c["language"] == "python"
    assert c["docstring"] == "Provider configuration module."
    assert set(c["env_keys"]) == {"PROVIDER_ENDPOINT", "PROVIDER_API_KEY", "PROVIDER_ALT_KEY"}
    assert set(c["config_keys"]) == {"base_url", "routing_mode"}

    sym_names = [s["name"] for s in c["symbols"]]
    assert sym_names == ["ProviderSettings", "load_provider"]
    cls_sym = c["symbols"][0]
    assert cls_sym["fields"] == ["model_name: str", "timeout_seconds: int"]
    assert any("def resolve_endpoint(self, cfg: dict) -> str" in m for m in cls_sym["methods"])
    assert not any("_private_helper" in m for m in cls_sym["methods"])

    rendered = render_context_pack(pack, "json")
    assert "IMPLEMENTATION_BODY_MUST_NOT_APPEAR" not in rendered
    assert "BODY_ONLY_VALUE" not in rendered


def test_csharp_contract_extraction(tmp_path: Path) -> None:
    """Verify lightweight C# contract parser extracts namespaces, types, properties, and methods."""
    repo = tmp_path / "dotnet_repo"
    src = repo / "AuraGrid.Core"
    src.mkdir(parents=True)
    (src / "AuraGrid.Core.csproj").write_text("<Project></Project>", encoding="utf-8")
    (src / "NodeService.cs").write_text(
        """using System;
using System.Threading.Tasks;

namespace AuraGrid.Core.Services;

/// <summary>Service contract for AuraGrid node lifecycle.</summary>
public interface INodeService
{
    string NodeId { get; }
    Task<bool> StartAsync(string configPath);
}

public class NodeService : INodeService
{
    public string NodeId { get; init; } = "default";
    private string _hiddenSecret = "CS_BODY_MUST_NOT_APPEAR";

    public NodeService(string nodeId)
    {
        NodeId = nodeId;
    }

    public async Task<bool> StartAsync(string configPath)
    {
        var env = Environment.GetEnvironmentVariable("AURAGRID_NODE_URL");
        var section = configuration.GetSection("AuraGrid");
        return !string.IsNullOrEmpty(env) && section != null && _hiddenSecret != "";
    }

    private void InternalCleanup()
    {
        // private body
    }
}

public record NodeStatus(string NodeId, bool Healthy);

public enum NodeState
{
    Starting,
    Running,
    Stopped
}
""",
        encoding="utf-8",
    )

    pack = build_context_pack([repo], include_globs=["*.cs"], fmt="json")
    errs = validate_against_schema(pack, "context_pack")
    assert not errs, errs

    r = pack["repos"][0]
    assert "AuraGrid.Core/AuraGrid.Core.csproj" in r["build_manifests"]
    assert len(r["contracts"]) == 1
    c = r["contracts"][0]
    assert c["language"] == "csharp"
    assert c["docstring"] == "Service contract for AuraGrid node lifecycle."
    assert "AURAGRID_NODE_URL" in c["env_keys"]
    assert "AuraGrid" in c["config_keys"]

    by_name = {s["name"]: s for s in c["symbols"]}
    assert set(by_name) == {"INodeService", "NodeService", "NodeStatus", "NodeState"}
    assert by_name["INodeService"]["namespace"] == "AuraGrid.Core.Services"
    assert by_name["INodeService"]["kind"] == "interface"
    assert any("StartAsync" in m for m in by_name["INodeService"]["methods"])
    assert by_name["NodeService"]["kind"] == "class"
    assert any("NodeId" in f for f in by_name["NodeService"]["fields"])
    assert any("StartAsync" in m for m in by_name["NodeService"]["methods"])
    assert not any("InternalCleanup" in m for m in by_name["NodeService"]["methods"])
    assert by_name["NodeStatus"]["kind"] == "record"
    assert by_name["NodeState"]["kind"] == "enum"
    assert by_name["NodeState"]["fields"] == ["Starting", "Running", "Stopped"]

    rendered_md = render_context_pack(pack, "md")
    assert "CS_BODY_MUST_NOT_APPEAR" not in rendered_md


def test_config_redaction_and_byte_budget_truncation(tmp_path: Path) -> None:
    """Verify embedded configs are redacted and byte budget enforces priority truncation."""
    repo = tmp_path / "budget_repo"
    repo.mkdir()
    cfg = repo / "auraconfig.yaml"
    cfg.write_text(
        "provider: openai\napi_key: sk-9999999999secretvalue\nendpoint: http://localhost:11434\n",
        encoding="utf-8",
    )
    for idx in range(10):
        (repo / f"module_{idx}.py").write_text(
            f'"""Module {idx} doc."""\n'
            + "\n".join(
                f"def exported_function_{idx}_{j}(alpha: int, beta: str) -> dict[str, int]:\n"
                f"    return {{'x': alpha}}\n"
                for j in range(10)
            ),
            encoding="utf-8",
        )

    pack = build_context_pack(
        [repo],
        config_files=[cfg],
        max_bytes=1200,
        redact=True,
        fmt="txt",
    )
    assert pack["truncated"] is True
    assert pack["redactions_count"] >= 1
    assert pack["actual_bytes"] <= 1200
    assert not validate_against_schema(pack, "context_pack")

    rendered = render_context_pack(pack, "txt")
    assert len(rendered.encode("utf-8")) <= 1200
    assert "sk-9999999999secretvalue" not in rendered
    assert "[REDACTED]" in rendered


def test_drive_safe_extension_guard(tmp_path: Path) -> None:
    """Verify .yaml and .yml export paths are rejected to protect Google Drive ingestion."""
    repo = tmp_path / "ext_repo"
    repo.mkdir()
    (repo / "a.py").write_text("def ping() -> str:\n    return 'pong'\n", encoding="utf-8")

    for bad_name in ("handoff.yaml", "handoff.yml", "handoff.bin"):
        with pytest.raises(ValueError, match="Drive|Allowed extensions"):
            export_context_pack([repo], out_path=tmp_path / bad_name, fmt="txt")

    ok_path = tmp_path / "handoff.txt"
    pack = export_context_pack([repo], out_path=ok_path, fmt="txt")
    assert ok_path.is_file()
    assert not validate_against_schema(pack, "context_pack")


def test_cli_context_pack_json_stdout_is_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `black context-pack --json` emits strictly parseable JSON receipt on stdout."""
    repo = tmp_path / "cli_repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        'def run_service(port: int) -> bool:\n    """Start service."""\n    return port > 0\n',
        encoding="utf-8",
    )
    cfg = repo / "settings.yaml"
    cfg.write_text("token: nvapi-1234567890supersecret\n", encoding="utf-8")
    out_file = tmp_path / "pack.md"
    probe_cmd = f'"{sys.executable}" -c "print(\'probe-ok\')"'

    rc = auracode_black_cli_main(
        [
            "context-pack",
            "--repo",
            str(repo),
            "--include-glob",
            "*.py",
            "--config-file",
            str(cfg),
            "--cli-probe",
            probe_cmd,
            "--format",
            "md",
            "--max-kb",
            "80",
            "--out",
            str(out_file),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    receipt = json.loads(captured.out)
    assert receipt["ok"] is True
    assert receipt["out_path"] == str(out_file)
    assert receipt["bytes"] > 0
    assert receipt["truncated"] is False
    assert receipt["redactions_count"] >= 1
    assert receipt["repos_count"] == 1
    assert receipt["contracts_count"] == 1
    assert receipt["schema_version"] == "1.0"

    content = out_file.read_text(encoding="utf-8")
    assert "nvapi-1234567890supersecret" not in content
    assert "probe-ok" in content

    # Verify CLI rejects .yaml export cleanly with non-zero exit code
    rc_bad = auracode_black_cli_main(
        [
            "context-pack",
            "--repo",
            str(repo),
            "--out",
            str(tmp_path / "bad.yaml"),
            "--json",
        ]
    )
    captured_bad = capsys.readouterr()
    assert rc_bad == 1
    assert "yaml" in captured_bad.err.lower()


def test_skill_manifest_parity_gate_detects_and_passes(tmp_path: Path) -> None:
    """Verify parity scanner catches missing and phantom entries in .agents/skills.json."""
    repo = tmp_path / "skill_repo"
    (repo / "skills" / "alpha").mkdir(parents=True)
    (repo / "skills" / "alpha" / "SKILL.md").write_text("# Alpha\n", encoding="utf-8")
    (repo / "skills" / "beta").mkdir(parents=True)
    (repo / "skills" / "beta" / "SKILL.md").write_text("# Beta\n", encoding="utf-8")
    (repo / ".agents").mkdir(parents=True)
    manifest = repo / ".agents" / "skills.json"

    # Missing 'beta' + phantom 'ghost'
    manifest.write_text(
        json.dumps({"entries": [{"path": "skills", "include_only": ["alpha", "ghost"]}]}),
        encoding="utf-8",
    )
    rep_bad = scan_code_doc_parity(
        repo, project_slug="skill-test", black_home=tmp_path / "bhome", persist_catalog=False
    )
    sm_disparities = [
        d for d in rep_bad["disparities"] if d["category"] == "skill-manifest-disparity"
    ]
    assert len(sm_disparities) == 2
    assert any("beta" in d["title"] for d in sm_disparities)
    assert any("ghost" in d["title"] for d in sm_disparities)

    # Reconciled manifest -> 0 skill-manifest disparities
    manifest.write_text(
        json.dumps({"entries": [{"path": "skills", "include_only": ["alpha", "beta"]}]}),
        encoding="utf-8",
    )
    rep_ok = scan_code_doc_parity(
        repo, project_slug="skill-test", black_home=tmp_path / "bhome", persist_catalog=False
    )
    assert not [d for d in rep_ok["disparities"] if d["category"] == "skill-manifest-disparity"]


def test_redact_secrets_ignores_non_secret_identifiers_and_type_keywords() -> None:
    """Verify code identifiers and type keywords are not falsely redacted."""
    clean_code = (
        "public Task RunAsync(CancellationToken cancellationToken = default)\n"
        "def acquire(fencing_token: int, token: Optional[str] = None) -> bool\n"
        "prompt_tokens: 512\n"
        "completion_tokens: 128\n"
        "max_tokens: 4096\n"
        "cached_tokens: 64\n"
        "reasoning_tokens: 32\n"
        "token_id: abc-123\n"
        "tok_id: xyz-789\n"
        "change_token: v2\n"
        "ChangeToken: v3\n"
        "secret_flag: True\n"
        "api_key: False\n"
        "auth_token: CancellationToken\n"
    )
    redacted, count = redact_secrets(clean_code)
    assert count == 0
    assert redacted == clean_code
    assert "[REDACTED]" not in redacted

    # Real secrets must still be redacted strictly.
    dirty = (
        'api_key: "sk-1234567890abcdef"\n'
        "NVIDIA_API_KEY=nvapi-9876543210fedcba\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\n"
    )
    redacted_dirty, dirty_count = redact_secrets(dirty)
    assert dirty_count == 3
    for secret in ("sk-1234567890abcdef", "nvapi-9876543210fedcba", "eyJhbGciOiJIUzI1NiJ9"):
        assert secret not in redacted_dirty


def test_context_pack_excludes_tests_by_default_and_supports_opt_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify test files are skipped by default and included with include_tests=True / --include-tests."""
    repo = tmp_path / "filter_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "Core.Tests").mkdir(parents=True)

    (repo / "src" / "service.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "src" / "test_inline.py").write_text(
        "def test_a() -> None:\n    assert True\n", encoding="utf-8"
    )
    (repo / "src" / "helper_test.py").write_text(
        "def test_b() -> None:\n    assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "conftest.py").write_text(
        "def fixture_fn() -> int:\n    return 0\n", encoding="utf-8"
    )
    (repo / "Core.Tests" / "Runner.cs").write_text(
        "public class Runner { public void Go() {} }\n", encoding="utf-8"
    )
    (repo / "src" / "ServiceTests.cs").write_text(
        "public class ServiceTests { public void Go() {} }\n", encoding="utf-8"
    )

    pack_default = build_context_pack([repo])
    default_paths = [c["path"] for c in pack_default["repos"][0]["contracts"]]
    assert default_paths == ["src/service.py"]

    pack_all = build_context_pack([repo], include_tests=True)
    all_paths = sorted(c["path"] for c in pack_all["repos"][0]["contracts"])
    assert all_paths == [
        "Core.Tests/Runner.cs",
        "src/ServiceTests.cs",
        "src/helper_test.py",
        "src/service.py",
        "src/test_inline.py",
        "tests/conftest.py",
    ]

    rc_def = auracode_black_cli_main(["context-pack", "--repo", str(repo), "--json"])
    assert rc_def == 0
    assert json.loads(capsys.readouterr().out)["contracts_count"] == 1

    rc_inc = auracode_black_cli_main(
        ["context-pack", "--repo", str(repo), "--include-tests", "--json"]
    )
    assert rc_inc == 0
    assert json.loads(capsys.readouterr().out)["contracts_count"] == 6


def test_python_decorators_and_csharp_attributes_preserved(tmp_path: Path) -> None:
    """Verify Python decorators and C# attributes are preserved on extracted contracts."""
    repo = tmp_path / "deco_repo"
    repo.mkdir()
    (repo / "svc.py").write_text(
        """from dataclasses import dataclass

@dataclass
class GridWorker:
    name: str

    @property
    def label(self) -> str:
        return self.name

    @auragrid_service(name="worker")
    def execute(self, payload: dict) -> dict:
        return payload

@mcp.tool()
def append_token(token: str) -> str:
    return token
""",
        encoding="utf-8",
    )
    (repo / "Svc.cs").write_text(
        """namespace Demo.Grid;

[AuraGridService("node-rpc")]
[Serializable]
public class GridNode
{
    [JsonPropertyName("node_id")]
    public string NodeId { get; init; } = "";

    [ServiceContract]
    public Task RunAsync(CancellationToken cancellationToken = default)
    {
        return Task.CompletedTask;
    }
}
""",
        encoding="utf-8",
    )

    pack = build_context_pack([repo], fmt="json")
    assert pack["redactions_count"] == 0
    assert not validate_against_schema(pack, "context_pack")

    contracts = {c["path"]: c for c in pack["repos"][0]["contracts"]}
    py_syms = {s["name"]: s for s in contracts["svc.py"]["symbols"]}
    assert "@dataclass" in py_syms["GridWorker"]["modifiers"]
    assert any(
        "@property" in m and "def label(self) -> str" in m for m in py_syms["GridWorker"]["methods"]
    )
    assert any("@auragrid_service(name='worker')" in m for m in py_syms["GridWorker"]["methods"])
    assert "@mcp.tool()" in py_syms["append_token"]["modifiers"]
    assert "token: str" in py_syms["append_token"]["signature"]

    cs_sym = contracts["Svc.cs"]["symbols"][0]
    assert '[AuraGridService("node-rpc")]' in cs_sym["modifiers"]
    assert "[Serializable]" in cs_sym["modifiers"]
    assert any('[JsonPropertyName("node_id")]' in f and "NodeId" in f for f in cs_sym["fields"])
    assert any("[ServiceContract]" in m and "RunAsync" in m for m in cs_sym["methods"])

    rendered_txt = render_context_pack(pack, "txt")
    assert "@dataclass" in rendered_txt
    assert "@mcp.tool()" in rendered_txt
    assert '[AuraGridService("node-rpc")]' in rendered_txt
    assert "token: str" in rendered_txt


def test_per_repo_glob_scoping_and_preset_seams_and_tree(tmp_path: Path) -> None:
    """Verify repo:glob scoping, --preset seams union semantics, and compact tree index."""
    repo_a = tmp_path / "benchwarmer"
    repo_b = tmp_path / "aurarouter"
    (repo_a / "src").mkdir(parents=True)
    (repo_a / "a" / "b" / "c" / "d").mkdir(parents=True)
    (repo_b / "src").mkdir(parents=True)

    (repo_a / "pyproject.toml").write_text('[project]\nname = "benchwarmer"\n', encoding="utf-8")
    (repo_a / "src" / "runner.py").write_text(
        "def run() -> None:\n    return None\n", encoding="utf-8"
    )
    (repo_a / "src" / "utils.py").write_text(
        "def helper() -> int:\n    return 1\n", encoding="utf-8"
    )
    (repo_a / "a" / "b" / "c" / "d" / "deep.py").write_text(
        "def deep() -> int:\n    return 2\n", encoding="utf-8"
    )

    (repo_b / "src" / "benchmarks.py").write_text(
        "def bench() -> None:\n    return None\n", encoding="utf-8"
    )
    (repo_b / "src" / "unrelated.py").write_text(
        "def noop() -> None:\n    return None\n", encoding="utf-8"
    )
    (repo_b / "src" / "public_api.py").write_text(
        '__all__ = ["exported"]\ndef exported() -> int:\n    return 1\n', encoding="utf-8"
    )
    (repo_b / "src" / "grid_handler.py").write_text(
        "@auragrid_service('h')\ndef handle() -> None:\n    return None\n", encoding="utf-8"
    )
    (repo_b / "src" / "node_config.py").write_text(
        "def cfg() -> dict:\n    return {}\n", encoding="utf-8"
    )

    # 1. Per-repo glob scoping only (preset=none)
    pack_scoped = build_context_pack(
        [repo_a, repo_b],
        include_globs=["benchwarmer:*.py", "aurarouter:*benchmarks.py"],
        preset="none",
    )
    by_repo = {r["name"]: r for r in pack_scoped["repos"]}
    assert sorted(c["path"] for c in by_repo["benchwarmer"]["contracts"]) == [
        "a/b/c/d/deep.py",
        "src/runner.py",
        "src/utils.py",
    ]
    assert [c["path"] for c in by_repo["aurarouter"]["contracts"]] == ["src/benchmarks.py"]

    # Tree index: depth <= 3, includes manifest & non-test sources, excludes depth 4
    tree_a = by_repo["benchwarmer"]["tree"]
    assert "pyproject.toml" in tree_a
    assert "src/runner.py" in tree_a
    assert "a/b/c/d/deep.py" not in tree_a
    assert not validate_against_schema(pack_scoped, "context_pack")

    # 2. --preset seams combined with scoped glob (union)
    pack_seams = build_context_pack(
        [repo_a, repo_b],
        include_globs=["benchwarmer:runner.py"],
        preset="seams",
    )
    seams_by_repo = {r["name"]: r for r in pack_seams["repos"]}
    assert [c["path"] for c in seams_by_repo["benchwarmer"]["contracts"]] == ["src/runner.py"]
    assert sorted(c["path"] for c in seams_by_repo["aurarouter"]["contracts"]) == [
        "src/benchmarks.py",
        "src/grid_handler.py",
        "src/node_config.py",
        "src/public_api.py",
    ]
    rendered_md = render_context_pack(pack_seams, "md")
    assert "- Tree:" in rendered_md


def test_parameter_annotation_token_not_redacted() -> None:
    """Ensure function parameter annotations like token: str / int / Optional[str] stay intact."""
    sig_text = (
        "def append_token(self, token: str) -> None\n"
        "def verify(token: int, auth_token: Optional[str]) -> bool\n"
        "def check(api_token: str | None) -> bool\n"
    )
    redacted, count = redact_secrets(sig_text)
    assert count == 0
    assert redacted == sig_text
    assert "[REDACTED]" not in redacted
