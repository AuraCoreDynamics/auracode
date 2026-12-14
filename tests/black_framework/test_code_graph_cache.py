"""Tests for TG4: Incremental SQLite Code/Call/Markdown Graph & Live Effort Overlay."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from auracode.black.graph import (
    ArchitectureGraph,
    CodeGraphCache,
    Edge,
    EdgeKind,
    Node,
    NodeKind,
    build_codebase_graph,
    find_stale_docs_for_symbols,
    overlay_live_effort,
)
from auracode.black.store import BlackStore


def _create_sample_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample_app"\nversion = "0.1.0"\ndependencies = ["pydantic>=2.0"]\n',
        encoding="utf-8",
    )
    pkg = root / "src" / "sample_app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    (pkg / "db.py").write_text(
        '''import sqlite3
import threading

_LOCK = threading.Lock()


class RepoStore:
    """Persistent SQLite repository store."""

    def __init__(self, path: str) -> None:
        self.path = path

    def query_user(self, user_id: str, auth_token: str) -> str:
        """Fetch user row after checking token."""
        with _LOCK:
            conn = sqlite3.connect(self.path)
            cur = conn.execute("SELECT name FROM users WHERE id = ?", (user_id,))
            row = cur.fetchone()
            return str(row[0]) if row else auth_token
''',
        encoding="utf-8",
    )

    (pkg / "service.py").write_text(
        '''import ctypes
from pathlib import Path
from sample_app import db
from sample_app.db import RepoStore


async def load_profile(store: RepoStore, user_id: str) -> str:
    """Async profile loader."""
    return store.query_user(user_id, "tok")


def export_profile(path: Path, payload: str) -> None:
    """Write profile to disk."""
    path.write_text(payload, encoding="utf-8")


def call_ffi() -> int:
    """Invoke native library."""
    return int(bool(ctypes.CDLL))
''',
        encoding="utf-8",
    )

    (pkg / "handler.py").write_text(
        '''from sample_app.service import export_profile


def handle_request(out_path, data: str) -> None:
    """Handle request and export profile."""
    export_profile(out_path, data)
''',
        encoding="utf-8",
    )

    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "architecture.md").write_text(
        """# Architecture Overview

The `RepoStore` class and `query_user()` handle persistence in `src/sample_app/db.py`.

```python
# This is not a markdown heading
def fake_in_fence():
    pass
```

## Service Layer

`load_profile` and `export_profile()` coordinate async and disk I/O.
Run `auracode black doctor` to validate.
""",
        encoding="utf-8",
    )
    return root


def test_new_enum_members_exist() -> None:
    assert NodeKind.DOC_SECTION == "DOC_SECTION"
    assert EdgeKind.DOCUMENTS == "DOCUMENTS"
    assert EdgeKind.TESTS == "TESTS"
    assert EdgeKind.OWNED_BY_TG == "OWNED_BY_TG"


def test_symbol_metadata_and_cross_module_calls(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path / "repo")
    graph = build_codebase_graph(repo)

    query_node = graph.get_node("sym:sample_app.db.RepoStore.query_user")
    assert query_node is not None
    meta = query_node.metadata
    assert meta["start_line"] == 13
    assert meta["end_line"] >= 19
    assert "def query_user(self, user_id: str, auth_token: str) -> str" in meta["signature"]
    assert meta["docstring_summary"] == "Fetch user row after checking token."
    assert len(meta["body_sha256"]) == 64
    assert meta["token_estimate"] >= 1
    assert {"sql", "lock", "auth"}.issubset(set(meta["risk_tags"]))

    init_node = graph.get_node("sym:sample_app.db.RepoStore.__init__")
    assert init_node is not None
    assert "state" in init_node.metadata["risk_tags"]

    load_node = graph.get_node("sym:sample_app.service.load_profile")
    assert load_node is not None
    assert load_node.metadata["signature"].startswith("async def load_profile(")
    assert "async" in load_node.metadata["risk_tags"]

    export_node = graph.get_node("sym:sample_app.service.export_profile")
    assert export_node is not None
    assert "io" in export_node.metadata["risk_tags"]

    ffi_node = graph.get_node("sym:sample_app.service.call_ffi")
    assert ffi_node is not None
    assert "ffi" in ffi_node.metadata["risk_tags"]

    # Cross-module CALLS: handler.handle_request -> service.export_profile
    call_edges = graph.get_edges(
        source="sym:sample_app.handler.handle_request",
        target="sym:sample_app.service.export_profile",
        kind=EdgeKind.CALLS,
    )
    assert len(call_edges) == 1


def test_markdown_chunking_and_find_stale_docs_for_symbols(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path / "repo")
    graph = build_codebase_graph(repo)

    doc_nodes = graph.nodes(NodeKind.DOC_SECTION)
    doc_ids = {n.id for n in doc_nodes}
    assert "doc:docs/architecture.md#architecture-overview" in doc_ids
    assert "doc:docs/architecture.md#service-layer" in doc_ids
    # Heading inside fenced code block must be ignored
    assert not any("not-a-markdown-heading" in did for did in doc_ids)

    service_sec = graph.get_node("doc:docs/architecture.md#service-layer")
    assert service_sec is not None
    assert "auracode black doctor" in service_sec.metadata["cli_refs"]

    doc_edges = graph.get_edges(
        source="doc:docs/architecture.md#architecture-overview",
        kind=EdgeKind.DOCUMENTS,
    )
    targets = {e.target for e in doc_edges}
    assert "sym:sample_app.db.RepoStore" in targets
    assert "sym:sample_app.db.RepoStore.query_user" in targets
    assert "file:src/sample_app/db.py" in targets

    # Changed symbol -> finds linked DOC_SECTION
    stale = find_stale_docs_for_symbols(graph, ["export_profile"])
    assert len(stale) == 1
    assert stale[0]["doc_id"] == "doc:docs/architecture.md#service-layer"
    assert "changed_symbol" in stale[0]["reasons"]

    # Missing/placeholder symbol -> finds DOC_SECTION even with empty changed_symbols
    g2 = ArchitectureGraph()
    g2.add_node(
        Node(
            id="doc:README.md#api",
            kind=NodeKind.DOC_SECTION,
            name="API",
            path="README.md",
            metadata={"start_line": 1, "end_line": 5},
        )
    )
    g2.add_edge(Edge(source="doc:README.md#api", target="sym:deleted_fn", kind=EdgeKind.DOCUMENTS))
    stale_missing = find_stale_docs_for_symbols(g2, [])
    assert len(stale_missing) == 1
    assert stale_missing[0]["doc_id"] == "doc:README.md#api"
    assert "missing_symbol" in stale_missing[0]["reasons"]


def test_code_graph_cache_incremental_and_impact(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path / "repo")
    cache = CodeGraphCache(repo)
    assert cache.db_path == repo / ".auracode" / "graph.db"

    # 1. Initial populate
    res1 = cache.update()
    assert len(res1["added"]) == 6
    assert res1["updated"] == []
    assert res1["deleted"] == []

    # Verify required SQLite tables exist and have rows
    with sqlite3.connect(str(cache.db_path)) as conn:
        for table in (
            "code_graph_files",
            "code_graph_nodes",
            "code_graph_edges",
            "code_graph_slices",
        ):
            cnt = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert cnt > 0, f"Expected rows in {table}"

    # 2. Second run skips unchanged files via sha256
    res2 = cache.update()
    assert len(res2["skipped"]) == 6
    assert res2["added"] == []
    assert res2["updated"] == []
    assert res2["deleted"] == []

    # 3. Modify one file -> only that file is recomputed
    service_py = repo / "src" / "sample_app" / "service.py"
    service_py.write_text(
        service_py.read_text(encoding="utf-8") + "\ndef extra_helper() -> None:\n    pass\n",
        encoding="utf-8",
    )
    res3 = cache.update()
    assert res3["updated"] == ["src/sample_app/service.py"]
    assert res3["added"] == []
    assert res3["deleted"] == []
    assert len(res3["skipped"]) == 5

    loaded = cache.load_graph()
    assert loaded.has_node("sym:sample_app.service.extra_helper")

    # 4. Impact query for service.py reaches handler.py (caller) and docs/architecture.md
    impact = cache.impact_for_paths(["src/sample_app/service.py"], max_hops=2)
    assert "src/sample_app/service.py" in impact["impacted_files"]
    assert "src/sample_app/handler.py" in impact["impacted_files"]
    assert "doc:docs/architecture.md#service-layer" in impact["impacted_docs"]
    assert any(
        d["doc_id"] == "doc:docs/architecture.md#service-layer" for d in impact["stale_docs"]
    )

    # 5. Delete handler.py -> pruned from cache
    (repo / "src" / "sample_app" / "handler.py").unlink()
    res4 = cache.update()
    assert res4["deleted"] == ["src/sample_app/handler.py"]
    loaded_after_del = cache.load_graph()
    assert not loaded_after_del.has_node("file:src/sample_app/handler.py")
    assert not loaded_after_del.has_node("sym:sample_app.handler.handle_request")


def test_overlay_live_effort_with_black_store(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path / "repo")
    base_graph = build_codebase_graph(repo)

    store = BlackStore(tmp_path / "black_home")
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        """# Plan
## Task Group 1: Update Service
You are a **Domain Builder**.
- **Wave**: 1
- **Profile**: domain-builder
- **Write Globs**: `src/sample_app/service.py`, `src/sample_app/new_module.py`
- **Produces**: `NewServiceContract`
""",
        encoding="utf-8",
    )

    effort = store.init_effort(
        "sample-app",
        "Live Overlay Test",
        repos=[str(repo)],
        effort_id="eff-overlay-1",
        plan_path=plan_file,
        phase="execution",
    )
    eff_dir = Path(effort["effort_dir"])
    (eff_dir / "scoring.json").write_text(
        json.dumps(
            {
                "task_groups": [
                    {
                        "tg_id": "TG1",
                        "wave": 1,
                        "write_globs": [
                            "src/sample_app/service.py",
                            "src/sample_app/new_module.py",
                        ],
                        "produces": ["NewServiceContract"],
                        "produces_symbols": [
                            {
                                "file": "src/sample_app/new_module.py",
                                "symbols": ["build_widget"],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    overlaid = overlay_live_effort(base_graph, store, "eff-overlay-1")
    tg_node_id = "tg:eff-overlay-1:TG1"
    tg_node = overlaid.get_node(tg_node_id)
    assert tg_node is not None
    assert tg_node.kind == NodeKind.TASK_GROUP

    owned_edges = overlaid.get_edges(target=tg_node_id, kind=EdgeKind.OWNED_BY_TG)
    owned_sources = {e.source for e in owned_edges}
    assert "file:src/sample_app/service.py" in owned_sources
    assert "file:src/sample_app/new_module.py" in owned_sources
    assert "sym:NewServiceContract" in owned_sources
    assert "sym:build_widget" in owned_sources

    unlanded_sym = overlaid.get_node("sym:build_widget")
    assert unlanded_sym is not None
    assert unlanded_sym.metadata.get("unlanded") is True
