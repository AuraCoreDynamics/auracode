"""Integration tests for BLACK Architecture Graph, SBOM, Grounding, Conflict Strategies & De-Stubbing."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from black_framework.cli import main as cli_main
from black_framework.graph import (
    ArchitectureGraph,
    ConflictStrategy,
    Edge,
    EdgeKind,
    Node,
    NodeKind,
    build_codebase_graph,
    forward_model_effort_graph,
)
from black_framework.preflight_audit import run_preflight, scan_python_file
from black_framework.store import BlackStore
from black_framework.ui import export_graph_html


def test_architecture_graph_primitives_and_algorithms() -> None:
    g = ArchitectureGraph()
    # Add nodes
    g.add_node(Node(id="pkg:pytest", kind=NodeKind.PACKAGE, name="pytest"))
    g.add_node(Node(id="mod:core", kind=NodeKind.MODULE, name="core"))
    g.add_node(Node(id="sym:Service", kind=NodeKind.SYMBOL, name="Service"))
    g.add_node(Node(id="sym:Helper", kind=NodeKind.SYMBOL, name="Helper"))

    # Add edges
    g.add_edge(Edge(source="mod:core", target="pkg:pytest", kind=EdgeKind.IMPORTS))
    g.add_edge(Edge(source="mod:core", target="sym:Service", kind=EdgeKind.DEFINES))
    g.add_edge(Edge(source="sym:Service", target="sym:Helper", kind=EdgeKind.CALLS))

    assert len(g.nodes()) == 4
    assert len(g.edges()) == 3
    assert g.has_node("mod:core")

    # Hash stability
    h1 = g.compute_hash()
    h2 = g.clone().compute_hash()
    assert h1 == h2

    # Reachability
    reachable = g.find_reachable(["mod:core"])
    assert "pkg:pytest" in reachable
    assert "sym:Service" in reachable
    assert "sym:Helper" in reachable

    # Topological sort (DAG)
    order = g.topological_sort()
    assert order.index("sym:Service") < order.index("sym:Helper")

    # Cycle detection
    g_cycle = g.clone()
    g_cycle.add_edge(Edge(source="sym:Helper", target="sym:Service", kind=EdgeKind.CALLS))
    cycles = g_cycle.detect_cycles()
    assert len(cycles) > 0


def test_codebase_graph_extraction_and_sbom() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    graph = build_codebase_graph(repo_root)

    packages = graph.nodes(NodeKind.PACKAGE)
    modules = graph.nodes(NodeKind.MODULE)
    symbols = graph.nodes(NodeKind.SYMBOL)

    assert len(packages) > 0, "SBOM packages should be discovered from pyproject.toml"
    assert len(modules) > 0, "Internal modules should be discovered"
    assert len(symbols) > 0, "Classes and functions should be extracted"

    # Verify root project node
    root_pkg = graph.get_node("pkg:auracode")
    assert root_pkg is not None
    assert root_pkg.metadata.get("role") == "root_project"

    # Verify internal module-to-module imports
    mod_imports = [
        e
        for e in graph.get_edges()
        if e.kind == EdgeKind.IMPORTS
        and e.source.startswith("mod:")
        and e.target.startswith("mod:")
    ]
    assert len(mod_imports) > 0, "Internal module-to-module imports should be captured"

    # Verify calls edges
    calls = [e for e in graph.get_edges() if e.kind == EdgeKind.CALLS]
    assert len(calls) > 0, "AST symbol CALLS edges should be captured"

    # Verify stdlib modules like json, ast, sys are filtered from third-party packages
    assert not graph.has_node("pkg:sys")
    assert not graph.has_node("pkg:ast")
    assert not graph.has_node("pkg:json")

    # Verify Mermaid rendering
    mermaid_out = graph.to_mermaid()
    assert "flowchart TD" in mermaid_out
    assert "classDef completed" in mermaid_out

    # Verify Cytoscape elements
    cy_elements = graph.to_cytoscape_elements()
    assert len(cy_elements) > 0
    assert any(el["data"]["kind"] == "PACKAGE" for el in cy_elements if el["group"] == "nodes")


def test_forward_modeling_grounding_and_collisions(tmp_path: Path) -> None:
    base = ArchitectureGraph()
    base.add_node(Node(id="sym:ExistingClass", kind=NodeKind.SYMBOL, name="ExistingClass"))
    base.add_node(
        Node(id="file:src/models.py", kind=NodeKind.FILE, name="models.py", path="src/models.py")
    )

    # Manifest with parallel file collision (undeclared strategy)
    manifest_collision: dict[str, Any] = {
        "task_groups": [
            {
                "tg_id": "TG1",
                "wave": 1,
                "write_globs": ["src/service.py"],
                "produces": ["OrderService"],
            },
            {
                "tg_id": "TG2",
                "wave": 1,
                "write_globs": ["src/service.py"],  # Overlap in Wave 1!
                "produces": ["PaymentService"],
            },
        ],
    }
    collisions = base.find_parallel_collisions(manifest_collision)
    assert len(collisions) == 1
    assert collisions[0]["severity"] == "BLOCKING"
    assert "src/service.py" in collisions[0]["file"]

    # Manifest with declared conflict strategy
    manifest_declared = dict(manifest_collision)
    manifest_declared["file_conflicts"] = [
        {
            "file": "src/service.py",
            "modified_by": ["TG1", "TG2"],
            "strategy": ConflictStrategy.DELIMITED_SECTIONS.value,
        }
    ]
    collisions_dec = base.find_parallel_collisions(manifest_declared)
    assert len(collisions_dec) == 1
    assert collisions_dec[0]["severity"] == "DECLARED"

    # Grounding error test
    manifest_grounding: dict[str, Any] = {
        "task_groups": [
            {
                "tg_id": "TG1",
                "wave": 1,
                "consumes": ["NonExistentHallucinatedSymbol"],  # Missing!
            }
        ]
    }
    grounding_errs = base.verify_grounding(manifest_grounding)
    assert len(grounding_errs) == 1
    assert "NonExistentHallucinatedSymbol" in grounding_errs[0]["missing_target"]

    # Forward model effort graph
    forward_graph = forward_model_effort_graph(base, "eff_test", manifest_collision)
    assert forward_graph.has_node("tg:eff_test:TG1")
    assert forward_graph.has_node("tg:eff_test:TG2")

    # Schedule analysis test (unsafe parallelism)
    manifest_unsafe: dict[str, Any] = {
        "task_groups": [
            {
                "tg_id": "TG1",
                "wave": 1,
                "produces": ["TokenBucket"],
            },
            {
                "tg_id": "TG2",
                "wave": 1,
                "consumes": ["TokenBucket"],  # Consumes TG1 output in the same wave!
            },
        ]
    }
    sched = base.analyze_schedule(manifest_unsafe)
    assert len(sched["unsafe_parallelism"]) == 1


def test_store_architecture_graphs_snapshots(tmp_path: Path) -> None:
    store = BlackStore(tmp_path / "black_home")
    proj = store.configure_project("graph-proj", name="Graph Test Project", repos=[str(tmp_path)])

    g1 = ArchitectureGraph()
    g1.add_node(Node(id="sym:A", kind=NodeKind.SYMBOL, name="A"))
    snap1_id = store.save_graph_snapshot(proj["project_id"], snapshot_type="BASE", graph=g1)
    assert snap1_id.startswith("graph_")

    g2 = g1.clone()
    g2.add_node(Node(id="sym:B", kind=NodeKind.SYMBOL, name="B"))
    g2.add_edge(Edge(source="sym:A", target="sym:B", kind=EdgeKind.CALLS))
    snap2_id = store.save_graph_snapshot(proj["project_id"], snapshot_type="VERIFIED", graph=g2)

    # Retrieval
    latest = store.get_latest_graph_snapshot(proj["project_id"])
    assert latest is not None
    assert latest["graph_id"] == snap2_id
    assert latest["node_count"] == 2

    # Listing
    snaps = store.list_graph_snapshots(proj["project_id"])
    assert len(snaps) == 2

    # Graph diff
    diff_res = g1.diff(g2)
    assert len(diff_res["added_nodes"]) == 1
    assert diff_res["added_nodes"][0]["id"] == "sym:B"
    assert len(diff_res["added_edges"]) == 1


def test_active_destubbing_and_reflection_audit(tmp_path: Path) -> None:
    # 1. Mock coordinates in production file
    prod_file = tmp_path / "service.py"
    prod_file.write_text(
        textwrap.dedent(
            """
            def get_location():
                # Hardcoded synthetic coordinates in production
                return {"latitude": 37.7749, "longitude": -122.4194}
            """
        ),
        encoding="utf-8",
    )
    issues = scan_python_file(prod_file, "service.py", phase=1, allow_loopback=False)
    assert any("[MOCK_DATA_IN_PRODUCTION]" in i for i in issues)

    # 2. Silent degraded stub in production file
    stub_file = tmp_path / "handler.py"
    stub_file.write_text(
        textwrap.dedent(
            """
            def execute_job():
                try:
                    do_work()
                except Exception:
                    return {"status": "completed"}
            """
        ),
        encoding="utf-8",
    )
    issues_stub = scan_python_file(stub_file, "handler.py", phase=1, allow_loopback=False)
    assert any("[SILENT_DEGRADED_STUB]" in i for i in issues_stub)

    # 3. Test files are exempt from mock data checks
    test_file = tmp_path / "test_geo.py"
    test_file.write_text(
        textwrap.dedent(
            """
            def test_location():
                return {"latitude": 37.7749, "longitude": -122.4194}
            """
        ),
        encoding="utf-8",
    )
    issues_test = scan_python_file(test_file, "tests/test_geo.py", phase=1, allow_loopback=False)
    assert not any("[MOCK_DATA_IN_PRODUCTION]" in i for i in issues_test)


def test_ui_html_export_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    g = ArchitectureGraph()
    g.add_node(Node(id="mod:app", kind=NodeKind.MODULE, name="app"))
    g.add_node(Node(id="pkg:click", kind=NodeKind.PACKAGE, name="click"))
    g.add_edge(Edge(source="mod:app", target="pkg:click", kind=EdgeKind.IMPORTS))

    out_html = tmp_path / "report.html"
    export_graph_html(g, out_html, title="Test Report")
    assert out_html.is_file()
    text = out_html.read_text(encoding="utf-8")
    assert "cytoscape" in text
    assert "mermaid" in text
    assert "mod:app" in text

    # CLI test: black graph summary
    capsys.readouterr()
    repo_root = Path(__file__).resolve().parents[2]
    code = cli_main(["graph", "--root", str(repo_root)])
    out, _ = capsys.readouterr()
    assert code == 0
    assert "Architecture Graph Summary" in out
    assert "Nodes:" in out


def test_doctor_and_compile_plan_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from black_framework.sprout import sync_manifest

    clean_repo = tmp_path / "doctor_repo"
    (clean_repo / "src" / "demo").mkdir(parents=True)
    (clean_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\ndescription = "Demo"\n',
        encoding="utf-8",
    )
    (clean_repo / "src" / "demo" / "core.py").write_text(
        "def compute(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    sync_manifest(clean_repo)

    # Test black doctor
    capsys.readouterr()
    doc_code = cli_main(["doctor", "--root", str(clean_repo)])
    doc_out, _ = capsys.readouterr()
    assert doc_code == 0
    assert "BLACK DOCTOR REPORT" in doc_out
    assert "ALL SYSTEMS NOMINAL" in doc_out

    # Test black compile-plan
    plan_file = tmp_path / "sample_plan.md"
    plan_file.write_text(
        "# Sample Plan\n\n## Task Group 1: Core Engine\n`domain-builder`\n\n## Task Group 2: UI View\n`contract-architect`\n",
        encoding="utf-8",
    )
    out_manifest = tmp_path / "compiled_manifest.json"
    comp_code = cli_main(["compile-plan", "--plan", str(plan_file), "--out", str(out_manifest)])
    assert comp_code == 0
    assert out_manifest.is_file()
    man_data = json.loads(out_manifest.read_text(encoding="utf-8"))
    assert len(man_data["task_groups"]) == 2
    assert man_data["task_groups"][0]["tg_id"] == "TG1"
    assert man_data["task_groups"][1]["tg_id"] == "TG2"


def test_public_export_and_streaming_checks(tmp_path: Path) -> None:
    # 1. Public export check (__all__)
    bad_mod = tmp_path / "src" / "bad_export.py"
    bad_mod.parent.mkdir(parents=True, exist_ok=True)
    bad_mod.write_text(
        "__all__ = ['ValidFunc', 'GhostFunc']\n\ndef ValidFunc():\n    return True\n",
        encoding="utf-8",
    )

    # 2. Zero yield streaming check
    bad_stream = tmp_path / "src" / "bad_stream.py"
    bad_stream.write_text(
        "def stream_events():\n    return []\n",
        encoding="utf-8",
    )

    _, issues, _ = run_preflight(tmp_path)
    assert any("[RFL-API-001]" in i and "GhostFunc" in i for i in issues)
    assert any("[ZERO_YIELD_STREAMING]" in i and "stream_events" in i for i in issues)


def test_subpackage_init_relative_import_no_false_cycle(tmp_path: Path) -> None:
    """Verify __init__.py relative imports resolve within the subpackage, not parent package."""
    pkg = tmp_path / "mypkg"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .sub import Client\n", encoding="utf-8")
    (sub / "__init__.py").write_text("from .client import Client\n", encoding="utf-8")
    (sub / "client.py").write_text("class Client:\n    pass\n", encoding="utf-8")

    graph = build_codebase_graph(tmp_path)
    cycles = graph.detect_cycles()
    assert not any("mod:mypkg.sub" in c for c in cycles), f"Unexpected cycle: {cycles}"
    mod_edges = {(e.source, e.target) for e in graph.get_edges() if e.kind == EdgeKind.IMPORTS}
    assert ("mod:mypkg.sub", "mod:mypkg.sub.client") in mod_edges
    assert ("mod:mypkg.sub", "mod:mypkg") not in mod_edges


def test_subpackage_named_after_external_pkg_no_false_cycle(tmp_path: Path) -> None:
    """Verify nested subpackage name (e.g. mypkg.extpkg) does not hijack external 'from extpkg import ...'."""
    pkg = tmp_path / "src" / "mypkg"
    sub = pkg / "extpkg"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (sub / "__init__.py").write_text("from .events import Bridge\n", encoding="utf-8")
    (sub / "events.py").write_text(
        "from extpkg import Client\nclass Bridge:\n    pass\n", encoding="utf-8"
    )

    graph = build_codebase_graph(tmp_path)
    cycles = graph.detect_cycles()
    assert cycles == []
    mod_edges = {(e.source, e.target) for e in graph.get_edges() if e.kind == EdgeKind.IMPORTS}
    assert ("mod:mypkg.extpkg.events", "mod:mypkg.extpkg") not in mod_edges
    assert ("mod:mypkg.extpkg.events", "pkg:extpkg") in mod_edges
