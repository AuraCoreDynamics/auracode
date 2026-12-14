"""BLACK Framework Deterministic Architecture, SBOM & Dependency Graph Engine.

Provides formal graph primitives, AST-driven codebase extraction, SBOM parsing,
cycle detection, topological analysis, forward-modeled effort graphs, grounding verification,
conflict detection, critical path scheduling, and visual export (Mermaid/Cytoscape).
Zero required third-party runtime dependencies (pure Python stdlib core).
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import sys
import tomllib
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


class NodeKind(StrEnum):
    PACKAGE = "PACKAGE"  # External dependency / SBOM (e.g. pydantic, pytest)
    MODULE = "MODULE"  # Code module (e.g. black_framework.store)
    FILE = "FILE"  # Source file (e.g. src/black_framework/store.py)
    SYMBOL = "SYMBOL"  # Class, function, method, interface
    DOC_SECTION = "DOC_SECTION"  # Markdown heading section
    TASK_GROUP = "TASK_GROUP"  # Planned/executed task group (e.g. TG1)
    RESOURCE = "RESOURCE"  # Shared resource (DB table, socket, env key)


class EdgeKind(StrEnum):
    IMPORTS = "IMPORTS"  # Module/File -> Module/Package
    DEFINES = "DEFINES"  # File/Module -> Symbol / DocSection
    CALLS = "CALLS"  # Symbol -> Symbol
    DOCUMENTS = "DOCUMENTS"  # DocSection -> Symbol / File / Module
    TESTS = "TESTS"  # Test Symbol/File -> Symbol/File
    PRODUCES = "PRODUCES"  # TaskGroup -> Symbol / File / Schema
    CONSUMES = "CONSUMES"  # TaskGroup -> Symbol / File / Schema
    MODIFIES = "MODIFIES"  # TaskGroup -> File
    DEPENDS_ON = "DEPENDS_ON"  # TaskGroup -> TaskGroup / Module -> Module
    CONFLICTS_WITH = "CONFLICTS_WITH"  # TaskGroup <-> TaskGroup collision
    OWNED_BY_TG = "OWNED_BY_TG"  # File / Symbol / Contract -> TaskGroup


class ConflictStrategy(StrEnum):
    DIRECT_MODIFICATION = "direct_modification"
    DELIMITED_SECTIONS = "delimited_sections"
    CONSTRUCTOR_MERGE = "constructor_merge"
    APPEND_ONLY = "append_only"
    FINAL_ASSEMBLY = "final_assembly"


@dataclass
class Node:
    """A node in the architecture, dependency, or task execution graph."""

    id: str
    kind: NodeKind | str
    name: str
    path: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if isinstance(data["kind"], NodeKind):
            data["kind"] = data["kind"].value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Node:
        data_copy = dict(data)
        if "kind" in data_copy and isinstance(data_copy["kind"], str):
            try:
                data_copy["kind"] = NodeKind(data_copy["kind"])
            except ValueError:
                pass
        return cls(**data_copy)


@dataclass
class Edge:
    """A directed edge in the architecture, dependency, or task execution graph."""

    source: str
    target: str
    kind: EdgeKind | str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if isinstance(data["kind"], EdgeKind):
            data["kind"] = data["kind"].value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Edge:
        data_copy = dict(data)
        if "kind" in data_copy and isinstance(data_copy["kind"], str):
            try:
                data_copy["kind"] = EdgeKind(data_copy["kind"])
            except ValueError:
                pass
        return cls(**data_copy)


class ArchitectureGraph:
    """Deterministic, versioned multi-layer graph representation of software systems."""

    def __init__(self) -> None:
        self._nodes: dict[str, Node] = {}
        self._out_edges: dict[str, list[Edge]] = {}
        self._in_edges: dict[str, list[Edge]] = {}

    def add_node(self, node: Node | dict[str, Any]) -> Node:
        if isinstance(node, dict):
            node = Node.from_dict(node)
        self._nodes[node.id] = node
        if node.id not in self._out_edges:
            self._out_edges[node.id] = []
        if node.id not in self._in_edges:
            self._in_edges[node.id] = []
        return node

    def get_node(self, node_id: str) -> Node | None:
        return self._nodes.get(node_id)

    def has_node(self, node_id: str) -> bool:
        return node_id in self._nodes

    def remove_node(self, node_id: str) -> bool:
        if node_id not in self._nodes:
            return False
        del self._nodes[node_id]
        # Remove outgoing edges
        out_edges = self._out_edges.pop(node_id, [])
        for e in out_edges:
            if e.target in self._in_edges:
                self._in_edges[e.target] = [
                    edge for edge in self._in_edges[e.target] if edge.source != node_id
                ]
        # Remove incoming edges
        in_edges = self._in_edges.pop(node_id, [])
        for e in in_edges:
            if e.source in self._out_edges:
                self._out_edges[e.source] = [
                    edge for edge in self._out_edges[e.source] if edge.target != node_id
                ]
        return True

    def add_edge(self, edge: Edge | dict[str, Any]) -> Edge:
        if isinstance(edge, dict):
            edge = Edge.from_dict(edge)
        if edge.source not in self._nodes:
            self.add_node(Node(id=edge.source, kind=NodeKind.SYMBOL, name=edge.source))
        if edge.target not in self._nodes:
            self.add_node(Node(id=edge.target, kind=NodeKind.SYMBOL, name=edge.target))

        kind_val = edge.kind.value if isinstance(edge.kind, EdgeKind) else str(edge.kind)
        # Avoid duplicate edges
        existing = [
            e
            for e in self._out_edges[edge.source]
            if e.target == edge.target
            and (e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)) == kind_val
        ]
        if not existing:
            self._out_edges[edge.source].append(edge)
            self._in_edges[edge.target].append(edge)
        return edge

    def get_edges(
        self,
        source: str | None = None,
        target: str | None = None,
        kind: EdgeKind | str | None = None,
    ) -> list[Edge]:
        edges: list[Edge] = []
        kind_str = (
            kind.value if isinstance(kind, EdgeKind) else (str(kind) if kind is not None else None)
        )

        if source is not None:
            candidate_list = self._out_edges.get(source, [])
            for e in candidate_list:
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if (target is None or e.target == target) and (
                    kind_str is None or e_kind == kind_str
                ):
                    edges.append(e)
            return edges

        if target is not None:
            candidate_list = self._in_edges.get(target, [])
            for e in candidate_list:
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if kind_str is None or e_kind == kind_str:
                    edges.append(e)
            return edges

        # All edges
        for out_list in self._out_edges.values():
            for e in out_list:
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if kind_str is None or e_kind == kind_str:
                    edges.append(e)
        return edges

    def nodes(self, kind: NodeKind | str | None = None) -> list[Node]:
        if kind is None:
            return list(self._nodes.values())
        k_str = kind.value if isinstance(kind, NodeKind) else str(kind)
        return [
            n
            for n in self._nodes.values()
            if (n.kind.value if isinstance(n.kind, NodeKind) else str(n.kind)) == k_str
        ]

    def edges(self, kind: EdgeKind | str | None = None) -> list[Edge]:
        return self.get_edges(kind=kind)

    def compute_hash(self) -> str:
        """Deterministic canonical SHA-256 fingerprint of the graph."""
        sorted_nodes = sorted(
            [n.to_dict() for n in self._nodes.values()], key=lambda x: str(x["id"])
        )
        all_edges = self.get_edges()
        sorted_edges = sorted(
            [e.to_dict() for e in all_edges],
            key=lambda x: (str(x["source"]), str(x["target"]), str(x["kind"])),
        )
        canonical = json.dumps({"nodes": sorted_nodes, "edges": sorted_edges}, sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "graph_sha": self.compute_hash(),
            "nodes": [n.to_dict() for n in self._nodes.values()],
            "edges": [e.to_dict() for e in self.get_edges()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArchitectureGraph:
        graph = cls()
        for nd in data.get("nodes", []):
            graph.add_node(Node.from_dict(nd))
        for ed in data.get("edges", []):
            graph.add_edge(Edge.from_dict(ed))
        return graph

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_json(cls, text: str) -> ArchitectureGraph:
        data = json.loads(text)
        return cls.from_dict(data)

    def clone(self) -> ArchitectureGraph:
        return ArchitectureGraph.from_dict(self.to_dict())

    # -------------------------------------------------------------------------
    # Graph Algorithms (Tarjan, Kahn, DFS Reachability, CPM, Collisions)
    # -------------------------------------------------------------------------

    def detect_cycles(
        self,
        edge_kinds: list[EdgeKind | str] | None = None,
        *,
        include_lazy: bool = False,
    ) -> list[list[str]]:
        """Detect directed cycles in the graph using DFS recursion stack."""
        kinds_set = (
            {k.value if isinstance(k, EdgeKind) else str(k) for k in edge_kinds}
            if edge_kinds is not None
            else None
        )
        visited: set[str] = set()
        rec_stack: set[str] = set()
        path: list[str] = []
        cycles: list[list[str]] = []
        reported: set[tuple[str, ...]] = set()

        def dfs(node_id: str) -> None:
            visited.add(node_id)
            rec_stack.add(node_id)
            path.append(node_id)

            for e in self._out_edges.get(node_id, []):
                if not include_lazy and e.metadata.get("lazy"):
                    continue
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if kinds_set is not None and e_kind not in kinds_set:
                    continue
                neighbor = e.target
                if neighbor not in visited:
                    dfs(neighbor)
                elif neighbor in rec_stack:
                    idx = path.index(neighbor)
                    cycle = path[idx:] + [neighbor]
                    canonical = tuple(sorted(path[idx:]))
                    if canonical not in reported:
                        reported.add(canonical)
                        cycles.append(cycle)

            path.pop()
            rec_stack.discard(node_id)

        for n_id in sorted(self._nodes.keys()):
            if n_id not in visited:
                dfs(n_id)

        return cycles

    def topological_sort(
        self,
        edge_kinds: list[EdgeKind | str] | None = None,
        filter_node_kinds: list[NodeKind | str] | None = None,
    ) -> list[str]:
        """Kahn's algorithm for linear ordering of DAG nodes."""
        kinds_set = (
            {k.value if isinstance(k, EdgeKind) else str(k) for k in edge_kinds}
            if edge_kinds is not None
            else None
        )
        node_kinds_set = (
            {k.value if isinstance(k, NodeKind) else str(k) for k in filter_node_kinds}
            if filter_node_kinds is not None
            else None
        )

        relevant_nodes = set()
        for nid, n in self._nodes.items():
            nkind = n.kind.value if isinstance(n.kind, NodeKind) else str(n.kind)
            if node_kinds_set is None or nkind in node_kinds_set:
                relevant_nodes.add(nid)

        in_degree: dict[str, int] = {nid: 0 for nid in relevant_nodes}
        adj: dict[str, list[str]] = {nid: [] for nid in relevant_nodes}

        for nid in relevant_nodes:
            for e in self._out_edges.get(nid, []):
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if kinds_set is not None and e_kind not in kinds_set:
                    continue
                if e.target in relevant_nodes:
                    adj[nid].append(e.target)
                    in_degree[e.target] += 1

        queue = deque(sorted([nid for nid, deg in in_degree.items() if deg == 0]))
        ordered: list[str] = []

        while queue:
            curr = queue.popleft()
            ordered.append(curr)
            for neighbor in adj[curr]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        if len(ordered) < len(relevant_nodes):
            remaining = relevant_nodes - set(ordered)
            raise ValueError(f"Cycle detected in graph; nodes involved: {sorted(remaining)}")

        return ordered

    def find_reachable(
        self,
        start_ids: list[str],
        edge_kinds: list[EdgeKind | str] | None = None,
        reverse: bool = False,
    ) -> set[str]:
        """Find all nodes reachable from start_ids (or predecessors if reverse=True)."""
        kinds_set = (
            {k.value if isinstance(k, EdgeKind) else str(k) for k in edge_kinds}
            if edge_kinds is not None
            else None
        )
        visited: set[str] = set()
        queue = deque(start_ids)

        while queue:
            curr = queue.popleft()
            if curr in visited:
                continue
            visited.add(curr)

            edge_list = self._in_edges.get(curr, []) if reverse else self._out_edges.get(curr, [])
            for e in edge_list:
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if kinds_set is not None and e_kind not in kinds_set:
                    continue
                neighbor = e.source if reverse else e.target
                if neighbor not in visited:
                    queue.append(neighbor)

        return visited

    def find_parallel_collisions(self, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        """Identify undeclared file collisions between task groups executing in the same wave."""
        tgs = manifest.get("task_groups", [])
        if not tgs:
            return []

        # Parse declared conflict strategies
        declared_conflicts: dict[str, dict[str, Any]] = {}
        for fc in manifest.get("file_conflicts", []):
            fpath = str(fc.get("file", "")).strip().replace("\\", "/")
            if fpath:
                declared_conflicts[fpath] = fc

        # Group task groups by wave
        waves: dict[int, list[dict[str, Any]]] = {}
        for tg in tgs:
            w = int(tg.get("wave", 0))
            waves.setdefault(w, []).append(tg)

        collisions: list[dict[str, Any]] = []

        for w, wave_tgs in waves.items():
            if len(wave_tgs) < 2:
                continue

            # Map file -> list of TG IDs modifying it
            file_modifiers: dict[str, list[str]] = {}
            for tg in wave_tgs:
                tg_id = tg.get("tg_id", "")
                globs = tg.get("write_globs", [])
                for g in globs:
                    norm = str(g).strip().replace("\\", "/")
                    file_modifiers.setdefault(norm, []).append(tg_id)

            for fpath, modifiers in file_modifiers.items():
                if len(set(modifiers)) >= 2:
                    # Overlap detected! Check if declared in file_conflicts
                    decl = declared_conflicts.get(fpath)
                    strategy = decl.get("strategy") if decl else None
                    if not strategy:
                        collisions.append(
                            {
                                "wave": w,
                                "file": fpath,
                                "modified_by": sorted(list(set(modifiers))),
                                "severity": "BLOCKING",
                                "message": f"Parallel TaskGroups {sorted(list(set(modifiers)))} in Wave {w} modify '{fpath}' without declared ConflictStrategy",
                            }
                        )
                    else:
                        collisions.append(
                            {
                                "wave": w,
                                "file": fpath,
                                "modified_by": sorted(list(set(modifiers))),
                                "severity": "DECLARED",
                                "strategy": strategy,
                                "message": f"Parallel TaskGroups modify '{fpath}' with strategy '{strategy}'",
                            }
                        )

        return collisions

    def verify_grounding(self, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        """Verify that every symbol/file consumed by a task group exists or is produced in an earlier wave."""
        discrepancies: list[dict[str, Any]] = []
        tgs = manifest.get("task_groups", [])

        # Map wave -> produced symbols/files
        produced_by_wave: dict[int, set[str]] = {}
        tg_wave: dict[str, int] = {}

        for tg in tgs:
            tid = tg.get("tg_id", "")
            w = int(tg.get("wave", 0))
            tg_wave[tid] = w
            produced_by_wave.setdefault(w, set())

            for prod in tg.get("produces", []):
                produced_by_wave[w].add(str(prod).strip())
            for sym_spec in tg.get("produces_symbols", []):
                for s in sym_spec.get("symbols", []):
                    produced_by_wave[w].add(str(s).strip())

        for tg in tgs:
            tid = tg.get("tg_id", "")
            curr_wave = int(tg.get("wave", 0))

            for consumed in tg.get("consumes", []):
                c_clean = str(consumed).strip()
                # Check 1: Does it exist in base architecture graph?
                exists_in_base = self.has_node(c_clean) or any(
                    n.name == c_clean for n in self._nodes.values()
                )
                if exists_in_base:
                    continue

                # Check 2: Was it produced in an earlier wave?
                produced_earlier = any(
                    c_clean in produced_by_wave[prior_w]
                    for prior_w in produced_by_wave
                    if prior_w < curr_wave
                )
                if produced_earlier:
                    continue

                # Grounding discrepancy!
                discrepancies.append(
                    {
                        "tg_id": tid,
                        "wave": curr_wave,
                        "missing_target": c_clean,
                        "severity": "HIGH",
                        "message": f"Grounding Error: '{tid}' in Wave {curr_wave} consumes '{c_clean}', which neither exists in base graph nor is produced in prior waves.",
                    }
                )

        return discrepancies

    def analyze_schedule(self, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
        """Analyze parallel-serial execution schedule for missed optimizations and critical path."""
        if manifest is not None:
            tgs = manifest.get("task_groups", [])
        else:
            tgs = []
            for n in self.nodes(NodeKind.TASK_GROUP):
                tgs.append(
                    {
                        "tg_id": n.metadata.get("tg_id", n.name),
                        "wave": n.metadata.get("wave", 0),
                        "profile": n.metadata.get("profile", "domain-builder"),
                        "write_globs": n.metadata.get("write_globs", []),
                        "produces": n.metadata.get("produces", []),
                        "consumes": n.metadata.get("consumes", []),
                    }
                )
        if not tgs:
            return {"missed_parallelism": [], "unsafe_parallelism": [], "critical_path": []}

        # Build taskgroup dependency graph
        tg_nodes = {tg["tg_id"]: tg for tg in tgs if "tg_id" in tg}
        edges: list[tuple[str, str]] = []

        # Wave ordering & produces/consumes
        waves: dict[int, list[str]] = {}
        for tg_id, tg in tg_nodes.items():
            w = int(tg.get("wave", 0))
            waves.setdefault(w, []).append(tg_id)

        # Produces -> Consumes edges
        symbol_producers: dict[str, str] = {}
        for tg_id, tg in tg_nodes.items():
            for p in tg.get("produces", []):
                symbol_producers[str(p).strip()] = tg_id
            for sspec in tg.get("produces_symbols", []):
                for sym in sspec.get("symbols", []):
                    symbol_producers[str(sym).strip()] = tg_id

        for consumer_id, tg in tg_nodes.items():
            for c in tg.get("consumes", []):
                c_clean = str(c).strip()
                if c_clean in symbol_producers:
                    prod_id = symbol_producers[c_clean]
                    if prod_id != consumer_id:
                        edges.append((prod_id, consumer_id))

        # Check for unsafe parallelism (parallel wave with dependency edge)
        unsafe_parallelism: list[dict[str, Any]] = []
        for src, tgt in edges:
            src_wave = int(tg_nodes[src].get("wave", 0))
            tgt_wave = int(tg_nodes[tgt].get("wave", 0))
            if src_wave == tgt_wave:
                unsafe_parallelism.append(
                    {
                        "source_tg": src,
                        "target_tg": tgt,
                        "wave": src_wave,
                        "message": f"Unsafe Parallelism: '{tgt}' consumes output from '{src}' but both are scheduled in Wave {src_wave}.",
                    }
                )

        def _globs_overlap(glob_a: str, glob_b: str) -> bool:
            if glob_a == glob_b:
                return True
            if fnmatch.fnmatch(glob_a, glob_b) or fnmatch.fnmatch(glob_b, glob_a):
                return True
            dir_a = glob_a.split("*")[0].rstrip("/\\")
            dir_b = glob_b.split("*")[0].rstrip("/\\")
            if dir_a and dir_b and (dir_a.startswith(dir_b) or dir_b.startswith(dir_a)):
                return True
            return False

        # Check for missed parallelism: sequential waves where groups have zero dependency
        missed_parallelism: list[dict[str, Any]] = []
        sorted_waves = sorted(waves.keys())
        for i in range(len(sorted_waves) - 1):
            w1 = sorted_waves[i]
            w2 = sorted_waves[i + 1]
            tgs_w1 = set(waves[w1])
            tgs_w2 = set(waves[w2])

            for tg2 in tgs_w2:
                # Does tg2 depend on anything in wave 1?
                depends_on_w1 = any(src in tgs_w1 for src, tgt in edges if tgt == tg2)
                # Does tg2 share write globs with anything in wave 1?
                globs2 = tg_nodes[tg2].get("write_globs", [])
                has_file_overlap = False
                for tg1 in tgs_w1:
                    globs1 = tg_nodes[tg1].get("write_globs", [])
                    if any(_globs_overlap(g2, g1) for g2 in globs2 for g1 in globs1):
                        has_file_overlap = True
                        break
                if not depends_on_w1 and not has_file_overlap and len(tgs_w1) > 0:
                    missed_parallelism.append(
                        {
                            "tg_id": tg2,
                            "current_wave": w2,
                            "candidate_wave": w1,
                            "message": f"Potential Parallelism: '{tg2}' has zero dependencies and no file overlap with Wave {w1} tasks; could potentially run earlier.",
                        }
                    )

        # Compute critical path via topological DAG relaxation
        in_degree: dict[str, int] = {tg_id: 0 for tg_id in tg_nodes}
        adj: dict[str, list[str]] = {tg_id: [] for tg_id in tg_nodes}
        for src, tgt in edges:
            if src in in_degree and tgt in in_degree:
                adj[src].append(tgt)
                in_degree[tgt] += 1

        queue = deque([tg_id for tg_id, deg in in_degree.items() if deg == 0])
        topo_order: list[str] = []
        while queue:
            curr = queue.popleft()
            topo_order.append(curr)
            for nxt in adj[curr]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        for tg_id in tg_nodes:
            if tg_id not in topo_order:
                topo_order.append(tg_id)

        dist: dict[str, int] = {tg_id: 1 for tg_id in tg_nodes}
        pred: dict[str, str | None] = {tg_id: None for tg_id in tg_nodes}

        for u in topo_order:
            for v in adj[u]:
                if dist[u] + 1 > dist[v]:
                    dist[v] = dist[u] + 1
                    pred[v] = u

        max_tg = max(dist.keys(), key=lambda k: dist[k]) if dist else None
        critical_path: list[str] = []
        curr_node: str | None = max_tg
        while curr_node is not None:
            critical_path.append(curr_node)
            curr_node = pred[curr_node]
        critical_path.reverse()

        return {
            "missed_parallelism": missed_parallelism,
            "unsafe_parallelism": unsafe_parallelism,
            "critical_path": critical_path,
        }

    def diff(self, other: ArchitectureGraph) -> dict[str, Any]:
        """Compute structural diff between two architecture graphs."""
        self_nodes = {n.id: n for n in self._nodes.values()}
        other_nodes = {n.id: n for n in other._nodes.values()}

        added_nodes = [n.to_dict() for nid, n in other_nodes.items() if nid not in self_nodes]
        removed_nodes = [n.to_dict() for nid, n in self_nodes.items() if nid not in other_nodes]
        modified_nodes = []
        for nid, n in other_nodes.items():
            if nid in self_nodes and self_nodes[nid].to_dict() != n.to_dict():
                modified_nodes.append({"before": self_nodes[nid].to_dict(), "after": n.to_dict()})

        self_edges = {
            (e.source, e.target, e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)): e
            for e in self.get_edges()
        }
        other_edges = {
            (e.source, e.target, e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)): e
            for e in other.get_edges()
        }

        added_edges = [e.to_dict() for k, e in other_edges.items() if k not in self_edges]
        removed_edges = [e.to_dict() for k, e in self_edges.items() if k not in other_edges]

        return {
            "graph_sha_before": self.compute_hash(),
            "graph_sha_after": other.compute_hash(),
            "added_nodes": added_nodes,
            "removed_nodes": removed_nodes,
            "modified_nodes": modified_nodes,
            "added_edges": added_edges,
            "removed_edges": removed_edges,
        }

    # -------------------------------------------------------------------------
    # Visual Export (Mermaid & Cytoscape)
    # -------------------------------------------------------------------------

    def to_mermaid(
        self,
        title: str = "Architecture Graph",
        filter_kinds: list[NodeKind | str] | None = None,
        status_map: dict[str, str] | None = None,
    ) -> str:
        """Render the graph as a clean Mermaid diagram with Catppuccin Mocha styling."""
        lines: list[str] = ["---", f"title: {title}", "---", "flowchart TD"]

        kinds_set = (
            {k.value if isinstance(k, NodeKind) else str(k) for k in filter_kinds}
            if filter_kinds is not None
            else None
        )
        status_map = status_map or {}

        def sanitize_id(raw: str) -> str:
            return re.sub(r"[^a-zA-Z0-9_]", "_", raw)

        def sanitize_label(raw: str) -> str:
            return raw.replace('"', "'").replace("[", "(").replace("]", ")")

        # Group by node kind for subgraphs
        grouped: dict[str, list[Node]] = {}
        for n in self._nodes.values():
            nkind = n.kind.value if isinstance(n.kind, NodeKind) else str(n.kind)
            if kinds_set is None or nkind in kinds_set:
                grouped.setdefault(nkind, []).append(n)

        for k, nlist in sorted(grouped.items()):
            lines.append(f'    subgraph sg_{sanitize_id(k)}["{k}s"]')
            for n in sorted(nlist, key=lambda x: x.id):
                sid = sanitize_id(n.id)
                lbl = sanitize_label(n.name or n.id)
                lines.append(f'        {sid}["{lbl}"]')
            lines.append("    end")

        # Edges
        visible_ids = {n.id for nlist in grouped.values() for n in nlist}
        for e in self.get_edges():
            if e.source in visible_ids and e.target in visible_ids:
                s_id = sanitize_id(e.source)
                t_id = sanitize_id(e.target)
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                lines.append(f'    {s_id} -->|"{e_kind}"| {t_id}')

        # Status classes
        lines.append("")
        lines.append("    classDef pending fill:#6c7086,stroke:#6c7086,color:#1e1e2e;")
        lines.append("    classDef running fill:#f9e2af,stroke:#f9e2af,color:#1e1e2e;")
        lines.append("    classDef completed fill:#a6e3a1,stroke:#a6e3a1,color:#1e1e2e;")
        lines.append("    classDef failed fill:#f38ba8,stroke:#f38ba8,color:#1e1e2e;")

        for nid, status in status_map.items():
            if nid in visible_ids:
                lines.append(f"    class {sanitize_id(nid)} {status.lower()};")

        return "\n".join(lines)

    def to_cytoscape_elements(
        self,
        filter_kinds: list[NodeKind | str] | None = None,
    ) -> list[dict[str, Any]]:
        """Export graph elements for interactive Cytoscape.js canvas rendering."""
        kinds_set = (
            {k.value if isinstance(k, NodeKind) else str(k) for k in filter_kinds}
            if filter_kinds is not None
            else None
        )
        elements: list[dict[str, Any]] = []
        visible_ids: set[str] = set()

        for n in self._nodes.values():
            nkind = n.kind.value if isinstance(n.kind, NodeKind) else str(n.kind)
            if kinds_set is None or nkind in kinds_set:
                visible_ids.add(n.id)
                elements.append(
                    {
                        "group": "nodes",
                        "data": {
                            "id": n.id,
                            "label": n.name or n.id,
                            "kind": nkind,
                            "path": n.path,
                            **n.metadata,
                        },
                    }
                )

        for idx, e in enumerate(self.get_edges()):
            if e.source in visible_ids and e.target in visible_ids:
                e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                elements.append(
                    {
                        "group": "edges",
                        "data": {
                            "id": f"e{idx}_{e.source}_{e.target}",
                            "source": e.source,
                            "target": e.target,
                            "kind": e_kind,
                            **e.metadata,
                        },
                    }
                )

        return elements

    # -------------------------------------------------------------------------
    # NetworkX Interop
    # -------------------------------------------------------------------------

    def to_networkx(self) -> Any:
        """Convert to a networkx.DiGraph instance if networkx is installed."""
        try:
            import networkx as nx
        except ImportError:
            raise ImportError(
                "networkx is not installed. Install networkx ('pip install networkx') to enable networkx interop."
            )

        G = nx.DiGraph()
        for n in self._nodes.values():
            G.add_node(n.id, **n.to_dict())
        for e in self.get_edges():
            G.add_edge(e.source, e.target, **e.to_dict())
        return G

    @classmethod
    def from_networkx(cls, G: Any) -> ArchitectureGraph:
        """Build an ArchitectureGraph from a networkx.DiGraph instance."""
        graph = cls()
        for node_id, attrs in G.nodes(data=True):
            nd = dict(attrs)
            nd["id"] = str(node_id)
            if "name" not in nd:
                nd["name"] = str(node_id)
            if "kind" not in nd:
                nd["kind"] = NodeKind.SYMBOL
            graph.add_node(Node.from_dict(nd))

        for u, v, attrs in G.edges(data=True):
            ed = dict(attrs)
            ed["source"] = str(u)
            ed["target"] = str(v)
            if "kind" not in ed:
                ed["kind"] = EdgeKind.CALLS
            graph.add_edge(Edge.from_dict(ed))

        return graph


# -----------------------------------------------------------------------------
# Codebase AST & SBOM Graph Extractor
# -----------------------------------------------------------------------------


_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "build",
        "dist",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "conda",
        "miniconda",
        "portabella",
        ".agents",
        ".auracode",
    }
)

_BUILTIN_MODULE_NAMES = frozenset(
    {
        "sys",
        "os",
        "io",
        "re",
        "json",
        "ast",
        "math",
        "time",
        "datetime",
        "pathlib",
        "hashlib",
        "collections",
        "itertools",
        "functools",
        "typing",
        "dataclasses",
        "enum",
        "logging",
        "shutil",
        "tempfile",
        "unittest",
        "subprocess",
        "urllib",
        "http",
        "socket",
        "sqlite3",
        "csv",
        "xml",
        "copy",
        "traceback",
        "inspect",
        "contextlib",
        "asyncio",
        "threading",
        "multiprocessing",
        "concurrent",
        "queue",
        "abc",
        "builtins",
        "platform",
        "signal",
        "glob",
        "fnmatch",
        "tomllib",
    }
)

_RISK_SQL_TOKENS = ("sqlite3", "execute", "executemany", "executescript", "pragma")
_RISK_SQL_KEYWORDS = ("select ", "insert ", "update ", "delete ", "create table", "begin immediate")
_RISK_LOCK_TOKENS = (
    "lock",
    "rlock",
    "semaphore",
    "mutex",
    "condition",
    "acquire",
    "release",
    "threading",
)
_RISK_AUTH_TOKENS = (
    "auth",
    "token",
    "jwt",
    "oauth",
    "password",
    "passwd",
    "secret",
    "credential",
    "api_key",
    "apikey",
    "permission",
    "rbac",
    "hmac",
    "login",
    "session",
)
_RISK_IO_TOKENS = (
    "open",
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "mkdir",
    "unlink",
    "rmdir",
    "shutil",
    "subprocess",
    "socket",
    "urllib",
    "httpx",
    "aiohttp",
    "requests",
    "fsync",
    "replace",
    "mkstemp",
    "tempfile",
)
_RISK_FFI_TOKENS = ("ctypes", "cffi", "cdll", "windll", "oledll", "pydll", "ffi")


def _is_stdlib_module(name: str) -> bool:
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    return name in stdlib_names or name in _BUILTIN_MODULE_NAMES


def _dotted_module_from_rel_posix(rel_posix: str) -> tuple[str, list[str]]:
    parts = list(Path(rel_posix).parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts), parts


def _extract_symbol_signature(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix}{node.name}({args_str}){ret_str}"


def _extract_docstring_summary(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
) -> str:
    doc = ast.get_docstring(node) or ""
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:200]
    return ""


def _extract_risk_tags(node: ast.AST, source_slice: str) -> list[str]:
    tags: set[str] = set()
    lower_src = source_slice.lower()

    if isinstance(node, ast.AsyncFunctionDef):
        tags.add("async")

    for sub in ast.walk(node):
        if isinstance(sub, ast.Await | ast.AsyncFor | ast.AsyncWith | ast.AsyncFunctionDef):
            tags.add("async")
        elif isinstance(sub, ast.Global | ast.Nonlocal):
            tags.add("state")
        elif isinstance(sub, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            for tgt in targets:
                if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name):
                    if tgt.value.id in ("self", "cls"):
                        tags.add("state")
                elif isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Attribute):
                    if tgt.value.attr == "environ":
                        tags.add("state")
        elif isinstance(sub, ast.Name):
            lid = sub.id.lower()
            if any(tok in lid for tok in _RISK_AUTH_TOKENS):
                tags.add("auth")
            if any(tok in lid for tok in _RISK_LOCK_TOKENS):
                tags.add("lock")
            if lid in _RISK_FFI_TOKENS:
                tags.add("ffi")
            if lid in ("sqlite3", "shutil", "subprocess", "socket", "urllib", "tempfile"):
                if lid == "sqlite3":
                    tags.add("sql")
                else:
                    tags.add("io")
        elif isinstance(sub, ast.Attribute):
            lattr = sub.attr.lower()
            if lattr in _RISK_SQL_TOKENS:
                tags.add("sql")
            if lattr in _RISK_IO_TOKENS:
                tags.add("io")
            if any(tok in lattr for tok in _RISK_LOCK_TOKENS):
                tags.add("lock")
            if any(tok in lattr for tok in _RISK_AUTH_TOKENS):
                tags.add("auth")
            if lattr in _RISK_FFI_TOKENS:
                tags.add("ffi")
        elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
            fname = sub.func.id.lower()
            if fname in _RISK_IO_TOKENS:
                tags.add("io")
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            lval = sub.value.lower()
            if any(kw in lval for kw in _RISK_SQL_KEYWORDS):
                tags.add("sql")

    if any(kw in lower_src for kw in _RISK_SQL_KEYWORDS):
        tags.add("sql")

    return sorted(tags)


def _build_symbol_metadata(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    base_meta: dict[str, Any],
) -> dict[str, Any]:
    start_line = int(node.lineno)
    end_line = int(getattr(node, "end_lineno", None) or start_line)
    if lines and 1 <= start_line <= len(lines):
        slice_text = "\n".join(lines[start_line - 1 : min(end_line, len(lines))])
    else:
        slice_text = ast.dump(node)
    body_sha256 = hashlib.sha256(slice_text.encode("utf-8")).hexdigest()
    token_estimate = max(1, len(slice_text) // 4) if slice_text else 1

    meta = dict(base_meta)
    meta.update(
        {
            "line": start_line,
            "start_line": start_line,
            "end_line": end_line,
            "signature": _extract_symbol_signature(node),
            "docstring_summary": _extract_docstring_summary(node),
            "body_sha256": body_sha256,
            "token_estimate": token_estimate,
            "risk_tags": _extract_risk_tags(node, slice_text),
        }
    )
    return meta


def _is_type_checking_guard(test_node: ast.AST) -> bool:
    if isinstance(test_node, ast.Name) and test_node.id == "TYPE_CHECKING":
        return True
    if isinstance(test_node, ast.Attribute) and test_node.attr == "TYPE_CHECKING":
        return True
    return isinstance(test_node, ast.Constant) and test_node.value is False


def _iter_import_nodes(
    stmts: list[ast.stmt], *, in_func: bool = False
) -> Iterator[tuple[ast.stmt, bool]]:
    for stmt in stmts:
        if isinstance(stmt, ast.Import | ast.ImportFrom):
            yield stmt, in_func
        elif isinstance(stmt, ast.If):
            if not _is_type_checking_guard(stmt.test):
                yield from _iter_import_nodes(stmt.body, in_func=in_func)
            yield from _iter_import_nodes(stmt.orelse, in_func=in_func)
        elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            yield from _iter_import_nodes(stmt.body, in_func=True)
        elif isinstance(stmt, ast.ClassDef):
            yield from _iter_import_nodes(stmt.body, in_func=in_func)
        elif isinstance(stmt, ast.With | ast.AsyncWith | ast.For | ast.AsyncFor | ast.While):
            yield from _iter_import_nodes(stmt.body, in_func=in_func)
            if hasattr(stmt, "orelse") and stmt.orelse:
                yield from _iter_import_nodes(stmt.orelse, in_func=in_func)
        elif isinstance(stmt, ast.Try):
            yield from _iter_import_nodes(stmt.body, in_func=in_func)
            for h in stmt.handlers:
                yield from _iter_import_nodes(h.body, in_func=in_func)
            yield from _iter_import_nodes(stmt.orelse, in_func=in_func)
            yield from _iter_import_nodes(stmt.finalbody, in_func=in_func)


def _extract_call_chain(func_node: ast.AST) -> list[str]:
    chain: list[str] = []
    curr: ast.AST | None = func_node
    while isinstance(curr, ast.Attribute):
        chain.append(curr.attr)
        curr = curr.value
    if isinstance(curr, ast.Name):
        chain.append(curr.id)
        chain.reverse()
        return chain
    return []


def _resolve_module_imports(
    *,
    p: Path,
    module_id: str,
    parts: list[str],
    tree: ast.AST,
    mod_index: dict[str, str],
    module_symbols: dict[str, dict[str, str]],
) -> tuple[list[Edge], list[Node], dict[str, str], dict[str, str]]:
    """Resolve imports for one module into IMPORTS edges, external pkg nodes, and bindings."""
    edges: list[Edge] = []
    pkg_nodes: list[Node] = []
    imported_symbols: dict[str, str] = {}
    imported_modules: dict[str, str] = {}

    for node, is_lazy in _iter_import_nodes(getattr(tree, "body", [])):
        edge_meta = {"lazy": True} if is_lazy else {}
        if isinstance(node, ast.Import):
            for alias in node.names:
                imp_name = alias.name
                top_name = imp_name.split(".")[0]
                local_name = alias.asname or top_name
                if imp_name in mod_index:
                    tgt = mod_index[imp_name]
                    imported_modules[local_name] = imp_name
                    if not alias.asname:
                        imported_modules[imp_name] = imp_name
                    if tgt != module_id:
                        edges.append(
                            Edge(
                                source=module_id,
                                target=tgt,
                                kind=EdgeKind.IMPORTS,
                                metadata=edge_meta,
                            )
                        )
                elif top_name in mod_index:
                    tgt = mod_index[top_name]
                    imported_modules[local_name] = top_name
                    if tgt != module_id:
                        edges.append(
                            Edge(
                                source=module_id,
                                target=tgt,
                                kind=EdgeKind.IMPORTS,
                                metadata=edge_meta,
                            )
                        )
                elif not _is_stdlib_module(top_name):
                    target_pkg = f"pkg:{top_name}"
                    pkg_nodes.append(
                        Node(
                            id=target_pkg,
                            kind=NodeKind.PACKAGE,
                            name=top_name,
                            metadata={"type": "external"},
                        )
                    )
                    edges.append(
                        Edge(
                            source=module_id,
                            target=target_pkg,
                            kind=EdgeKind.IMPORTS,
                            metadata=edge_meta,
                        )
                    )

        elif isinstance(node, ast.ImportFrom):
            resolved_mod = None
            if node.level > 0:
                pkg_parts = parts if p.stem == "__init__" else (parts[:-1] if parts else parts)
                up_levels = node.level - 1
                if up_levels <= len(pkg_parts):
                    base_parts = pkg_parts[: len(pkg_parts) - up_levels]
                    if node.module:
                        resolved_mod = ".".join(base_parts + node.module.split("."))
                    else:
                        resolved_mod = ".".join(base_parts)
            elif node.module:
                resolved_mod = node.module

            if resolved_mod:
                top_name = resolved_mod.split(".")[0]
                if resolved_mod in mod_index:
                    tgt = mod_index[resolved_mod]
                    if tgt != module_id:
                        edges.append(
                            Edge(
                                source=module_id,
                                target=tgt,
                                kind=EdgeKind.IMPORTS,
                                metadata=edge_meta,
                            )
                        )
                    tgt_syms = module_symbols.get(tgt, {})
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        local_name = alias.asname or alias.name
                        if alias.name in tgt_syms:
                            imported_symbols[local_name] = tgt_syms[alias.name]
                        else:
                            sub_mod = f"{resolved_mod}.{alias.name}"
                            if sub_mod in mod_index:
                                imported_modules[local_name] = sub_mod
                elif top_name in mod_index:
                    tgt = mod_index[top_name]
                    if tgt != module_id:
                        edges.append(
                            Edge(
                                source=module_id,
                                target=tgt,
                                kind=EdgeKind.IMPORTS,
                                metadata=edge_meta,
                            )
                        )
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        local_name = alias.asname or alias.name
                        sub_mod = f"{resolved_mod}.{alias.name}"
                        if sub_mod in mod_index:
                            imported_modules[local_name] = sub_mod
                elif not _is_stdlib_module(top_name):
                    target_pkg = f"pkg:{top_name}"
                    pkg_nodes.append(
                        Node(
                            id=target_pkg,
                            kind=NodeKind.PACKAGE,
                            name=top_name,
                            metadata={"type": "external"},
                        )
                    )
                    edges.append(
                        Edge(
                            source=module_id,
                            target=target_pkg,
                            kind=EdgeKind.IMPORTS,
                            metadata=edge_meta,
                        )
                    )

    return edges, pkg_nodes, imported_symbols, imported_modules


def _resolve_call_target(
    *,
    subnode: ast.Call,
    class_name: str | None,
    sym_map: dict[str, str],
    imported_symbols: dict[str, str],
    imported_modules: dict[str, str],
    mod_index: dict[str, str],
    module_symbols: dict[str, dict[str, str]],
) -> str | None:
    chain = _extract_call_chain(subnode.func)
    if chain:
        if len(chain) == 1:
            name = chain[0]
            if name in sym_map:
                return sym_map[name]
            if name in imported_symbols:
                return imported_symbols[name]
            return None

        head = chain[0]
        tail = chain[-1]
        if head in ("self", "cls") and class_name:
            method_key = f"{class_name}.{tail}"
            if method_key in sym_map:
                return sym_map[method_key]

        if head in imported_modules:
            mod_prefix = ".".join([imported_modules[head]] + chain[1:-1])
            if mod_prefix in mod_index:
                tgt_syms = module_symbols.get(mod_index[mod_prefix], {})
                if tail in tgt_syms:
                    return tgt_syms[tail]
            full_prefix = ".".join(chain[:-1])
            if full_prefix in mod_index:
                tgt_syms = module_symbols.get(mod_index[full_prefix], {})
                if tail in tgt_syms:
                    return tgt_syms[tail]
            base_mod = imported_modules[head]
            if base_mod in mod_index:
                tgt_syms = module_symbols.get(mod_index[base_mod], {})
                if len(chain) >= 3:
                    cls_method = f"{chain[-2]}.{tail}"
                    if cls_method in tgt_syms:
                        return tgt_syms[cls_method]
                if tail in tgt_syms:
                    return tgt_syms[tail]

        if head in imported_symbols:
            cls_sym_id = imported_symbols[head]
            cand_method = f"{cls_sym_id}.{tail}"
            for tgt_syms in module_symbols.values():
                if cand_method in tgt_syms.values():
                    return cand_method

    if isinstance(subnode.func, ast.Attribute):
        attr = subnode.func.attr
        if attr in sym_map:
            return sym_map[attr]
    return None


def _slugify_heading(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "section"


_BACKTICK_INLINE_RE = re.compile(r"`([^`\n]+)`")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _chunk_markdown_sections(rel_posix: str, content: str) -> list[dict[str, Any]]:
    """Chunk a Markdown file into heading sections, ignoring fenced code blocks for headings."""
    lines = content.splitlines()
    if not lines:
        return []

    sections_raw: list[dict[str, Any]] = []
    in_fence = False
    fence_char = ""
    curr_level = 0
    curr_title = ""
    curr_start = 1
    curr_lines: list[str] = []

    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
            elif marker[0] == fence_char:
                in_fence = False
                fence_char = ""
            curr_lines.append(line)
            continue

        if not in_fence:
            m = _MD_HEADING_RE.match(line)
            if m:
                if curr_lines and (curr_title or any(ln.strip() for ln in curr_lines)):
                    sections_raw.append(
                        {
                            "level": curr_level,
                            "title": curr_title or Path(rel_posix).stem,
                            "start_line": curr_start,
                            "end_line": idx - 1,
                            "lines": curr_lines,
                        }
                    )
                curr_level = len(m.group(1))
                curr_title = m.group(2).strip()
                curr_start = idx
                curr_lines = [line]
                continue

        curr_lines.append(line)

    if curr_lines and (curr_title or any(ln.strip() for ln in curr_lines)):
        sections_raw.append(
            {
                "level": curr_level or 1,
                "title": curr_title or Path(rel_posix).stem,
                "start_line": curr_start,
                "end_line": len(lines),
                "lines": curr_lines,
            }
        )

    slug_counts: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    for sec in sections_raw:
        base_slug = _slugify_heading(sec["title"])
        count = slug_counts.get(base_slug, 0)
        slug_counts[base_slug] = count + 1
        slug = base_slug if count == 0 else f"{base_slug}-{count}"
        sec_text = "\n".join(sec["lines"])

        refs: list[str] = []
        seen_refs: set[str] = set()
        sec_in_fence = False
        sec_fence_char = ""
        for sl in sec["lines"]:
            s_strip = sl.lstrip()
            if s_strip.startswith("```") or s_strip.startswith("~~~"):
                marker = s_strip[:3]
                if not sec_in_fence:
                    sec_in_fence = True
                    sec_fence_char = marker[0]
                elif marker[0] == sec_fence_char:
                    sec_in_fence = False
                    sec_fence_char = ""
                continue
            if sec_in_fence:
                continue
            for match in _BACKTICK_INLINE_RE.finditer(sl):
                token = match.group(1).strip()
                if token and token not in seen_refs:
                    seen_refs.add(token)
                    refs.append(token)

        cli_refs = [
            r for r in refs if " " in r and not r.startswith("def ") and not r.startswith("class ")
        ]
        results.append(
            {
                "id": f"doc:{rel_posix}#{slug}",
                "heading_level": sec["level"],
                "heading_text": sec["title"],
                "slug": slug,
                "start_line": sec["start_line"],
                "end_line": sec["end_line"],
                "body_sha256": hashlib.sha256(sec_text.encode("utf-8")).hexdigest(),
                "token_estimate": max(1, len(sec_text) // 4),
                "backtick_refs": refs,
                "cli_refs": cli_refs,
            }
        )
    return results


def _build_graph_lookups(
    graph: ArchitectureGraph,
) -> tuple[dict[str, str], dict[str, list[str]], dict[str, str]]:
    """Build (file_lookup, symbol_lookup, mod_lookup) from nodes in an ArchitectureGraph."""
    file_lookup: dict[str, str] = {}
    symbol_lookup: dict[str, list[str]] = {}
    mod_lookup: dict[str, str] = {}

    for n in graph.nodes():
        if n.kind == NodeKind.FILE:
            norm = n.path.replace("\\", "/")
            if norm:
                file_lookup[norm] = n.id
            if n.name and n.name not in file_lookup:
                file_lookup[n.name] = n.id
        elif n.kind == NodeKind.MODULE:
            if n.name:
                mod_lookup[n.name] = n.id
            mod_lookup[n.id.removeprefix("mod:")] = n.id
        elif n.kind == NodeKind.SYMBOL:
            symbol_lookup.setdefault(n.id, []).append(n.id)
            stripped_id = n.id.removeprefix("sym:")
            symbol_lookup.setdefault(stripped_id, []).append(n.id)
            if n.name:
                symbol_lookup.setdefault(n.name, []).append(n.id)
                short = n.name.split(".")[-1]
                if short != n.name:
                    symbol_lookup.setdefault(short, []).append(n.id)

    return file_lookup, symbol_lookup, mod_lookup


def _resolve_doc_links_for_section(
    section_node: Node,
    file_lookup: dict[str, str],
    symbol_lookup: dict[str, list[str]],
    mod_lookup: dict[str, str],
) -> list[Edge]:
    edges: list[Edge] = []
    seen_targets: set[str] = set()
    for ref in section_node.metadata.get("backtick_refs", []):
        clean = ref.strip()
        if not clean:
            continue
        norm_path = clean.replace("\\", "/").lstrip("./")
        if norm_path in file_lookup:
            tgt = file_lookup[norm_path]
            if tgt not in seen_targets:
                seen_targets.add(tgt)
                edges.append(
                    Edge(
                        source=section_node.id,
                        target=tgt,
                        kind=EdgeKind.DOCUMENTS,
                        metadata={"ref": ref, "ref_type": "file"},
                    )
                )
            continue

        sym_clean = clean[:-2] if clean.endswith("()") else clean
        if sym_clean in symbol_lookup:
            for tgt in symbol_lookup[sym_clean]:
                if tgt not in seen_targets:
                    seen_targets.add(tgt)
                    edges.append(
                        Edge(
                            source=section_node.id,
                            target=tgt,
                            kind=EdgeKind.DOCUMENTS,
                            metadata={"ref": ref, "ref_type": "symbol"},
                        )
                    )
            continue

        if sym_clean in mod_lookup:
            tgt = mod_lookup[sym_clean]
            if tgt not in seen_targets:
                seen_targets.add(tgt)
                edges.append(
                    Edge(
                        source=section_node.id,
                        target=tgt,
                        kind=EdgeKind.DOCUMENTS,
                        metadata={"ref": ref, "ref_type": "module"},
                    )
                )

    return edges


def build_codebase_graph(
    project_root: Path | str,
    include_tests: bool = False,
    *,
    include_docs: bool = True,
) -> ArchitectureGraph:
    """Deterministically extract base architecture, SBOM, modules, symbols, and doc sections."""
    root = Path(project_root).resolve()
    graph = ArchitectureGraph()

    # 1. Parse SBOM / External Dependencies from pyproject.toml
    pyproject_path = root / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            with open(pyproject_path, "rb") as f:
                pyproj = tomllib.load(f)
            project_info = pyproj.get("project", {})
            p_name = project_info.get("name", root.name)
            p_version = project_info.get("version", "0.1.0")

            graph.add_node(
                Node(
                    id=f"pkg:{p_name}",
                    kind=NodeKind.PACKAGE,
                    name=p_name,
                    path="pyproject.toml",
                    metadata={"version": p_version, "role": "root_project"},
                )
            )

            deps = project_info.get("dependencies", [])
            for dep_str in deps:
                dep_name = re.split(r"[><=~!]", dep_str)[0].strip()
                if dep_name:
                    pkg_id = f"pkg:{dep_name}"
                    graph.add_node(
                        Node(
                            id=pkg_id,
                            kind=NodeKind.PACKAGE,
                            name=dep_name,
                            metadata={"spec": dep_str, "type": "runtime"},
                        )
                    )
                    graph.add_edge(
                        Edge(
                            source=f"pkg:{p_name}",
                            target=pkg_id,
                            kind=EdgeKind.DEPENDS_ON,
                        )
                    )

            opt_deps = project_info.get("optional-dependencies", {})
            for group, group_deps in opt_deps.items():
                for dep_str in group_deps:
                    dep_name = re.split(r"[><=~!]", dep_str)[0].strip()
                    if dep_name:
                        pkg_id = f"pkg:{dep_name}"
                        graph.add_node(
                            Node(
                                id=pkg_id,
                                kind=NodeKind.PACKAGE,
                                name=dep_name,
                                metadata={"spec": dep_str, "type": f"optional:{group}"},
                            )
                        )
        except (tomllib.TOMLDecodeError, OSError):
            pass

    # 2. Walk Python files and parse AST
    py_files: list[Path] = []
    for p in root.rglob("*.py"):
        rel_parts = p.relative_to(root).parts
        if any(part in _EXCLUDED_DIRS for part in rel_parts):
            continue
        if not include_tests and (rel_parts[0] in ("tests", "test") or p.name.startswith("test_")):
            continue
        py_files.append(p)

    # Pass 1: Discover files, index module names, parse AST
    mod_index: dict[str, str] = {}
    parsed_files: list[tuple[Path, str, str, list[str], list[str], ast.AST]] = []

    for p in py_files:
        rel_posix = p.relative_to(root).as_posix()
        file_id = f"file:{rel_posix}"
        graph.add_node(
            Node(
                id=file_id,
                kind=NodeKind.FILE,
                name=p.name,
                path=rel_posix,
            )
        )

        module_name, parts = _dotted_module_from_rel_posix(rel_posix)
        module_id = f"mod:{module_name}" if module_name else f"mod:{p.stem}"

        graph.add_node(
            Node(
                id=module_id,
                kind=NodeKind.MODULE,
                name=module_name or p.stem,
                path=rel_posix,
            )
        )
        graph.add_edge(Edge(source=file_id, target=module_id, kind=EdgeKind.DEFINES))

        if module_name:
            mod_index[module_name] = module_id

        try:
            content = p.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(content, filename=str(p))
            parsed_files.append((p, rel_posix, module_id, parts, content.splitlines(), tree))
        except (SyntaxError, OSError):
            continue

    # Pass 2: Register Classes, Methods, and Functions with rich metadata
    module_symbols: dict[str, dict[str, str]] = {}

    for p, rel_posix, module_id, parts, lines, tree in parsed_files:
        module_name = ".".join(parts) if parts else p.stem
        sym_map = module_symbols.setdefault(module_id, {})

        for item in getattr(tree, "body", []):
            if isinstance(item, ast.ClassDef):
                sym_id = f"sym:{module_name}.{item.name}" if module_name else f"sym:{item.name}"
                bases = [ast.unparse(b) for b in item.bases]
                graph.add_node(
                    Node(
                        id=sym_id,
                        kind=NodeKind.SYMBOL,
                        name=item.name,
                        path=rel_posix,
                        metadata=_build_symbol_metadata(
                            item,
                            lines,
                            {"symbol_type": "class", "bases": bases},
                        ),
                    )
                )
                graph.add_edge(Edge(source=module_id, target=sym_id, kind=EdgeKind.DEFINES))
                sym_map[item.name] = sym_id

                for m in item.body:
                    if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef):
                        method_id = f"{sym_id}.{m.name}"
                        graph.add_node(
                            Node(
                                id=method_id,
                                kind=NodeKind.SYMBOL,
                                name=f"{item.name}.{m.name}",
                                path=rel_posix,
                                metadata=_build_symbol_metadata(
                                    m,
                                    lines,
                                    {"symbol_type": "method"},
                                ),
                            )
                        )
                        graph.add_edge(Edge(source=sym_id, target=method_id, kind=EdgeKind.DEFINES))
                        sym_map[f"{item.name}.{m.name}"] = method_id

            elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                sym_id = f"sym:{module_name}.{item.name}" if module_name else f"sym:{item.name}"
                graph.add_node(
                    Node(
                        id=sym_id,
                        kind=NodeKind.SYMBOL,
                        name=item.name,
                        path=rel_posix,
                        metadata=_build_symbol_metadata(
                            item,
                            lines,
                            {"symbol_type": "function"},
                        ),
                    )
                )
                graph.add_edge(Edge(source=module_id, target=sym_id, kind=EdgeKind.DEFINES))
                sym_map[item.name] = sym_id

    # Pass 3: Extract Inter-Module Imports and Intra/Cross-Module Symbol Calls
    for p, _rel_posix, module_id, parts, _lines, tree in parsed_files:
        module_name = ".".join(parts) if parts else p.stem
        sym_map = module_symbols.get(module_id, {})

        imp_edges, pkg_nodes, imported_symbols, imported_modules = _resolve_module_imports(
            p=p,
            module_id=module_id,
            parts=parts,
            tree=tree,
            mod_index=mod_index,
            module_symbols=module_symbols,
        )
        for pkg_node in pkg_nodes:
            if not graph.has_node(pkg_node.id):
                graph.add_node(pkg_node)
        for edge in imp_edges:
            graph.add_edge(edge)

        for item in getattr(tree, "body", []):
            if isinstance(item, ast.ClassDef):
                for m in item.body:
                    if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef):
                        method_id = (
                            f"sym:{module_name}.{item.name}.{m.name}"
                            if module_name
                            else f"sym:{item.name}.{m.name}"
                        )
                        for subnode in ast.walk(m):
                            if isinstance(subnode, ast.Call):
                                target_sym = _resolve_call_target(
                                    subnode=subnode,
                                    class_name=item.name,
                                    sym_map=sym_map,
                                    imported_symbols=imported_symbols,
                                    imported_modules=imported_modules,
                                    mod_index=mod_index,
                                    module_symbols=module_symbols,
                                )
                                if target_sym and target_sym != method_id:
                                    graph.add_edge(
                                        Edge(
                                            source=method_id,
                                            target=target_sym,
                                            kind=EdgeKind.CALLS,
                                        )
                                    )

            elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                func_id = f"sym:{module_name}.{item.name}" if module_name else f"sym:{item.name}"
                for subnode in ast.walk(item):
                    if isinstance(subnode, ast.Call):
                        target_sym = _resolve_call_target(
                            subnode=subnode,
                            class_name=None,
                            sym_map=sym_map,
                            imported_symbols=imported_symbols,
                            imported_modules=imported_modules,
                            mod_index=mod_index,
                            module_symbols=module_symbols,
                        )
                        if target_sym and target_sym != func_id:
                            graph.add_edge(
                                Edge(source=func_id, target=target_sym, kind=EdgeKind.CALLS)
                            )

    # Pass 4: Markdown heading chunker + backticked symbol/path/CLI extractor
    if include_docs:
        md_files: list[Path] = []
        for p in root.rglob("*.md"):
            rel_parts = p.relative_to(root).parts
            if any(part in _EXCLUDED_DIRS for part in rel_parts):
                continue
            md_files.append(p)

        file_lookup, symbol_lookup, mod_lookup = _build_graph_lookups(graph)
        doc_file_contents: list[tuple[str, str]] = []
        for p in md_files:
            rel_posix = p.relative_to(root).as_posix()
            file_id = f"file:{rel_posix}"
            graph.add_node(Node(id=file_id, kind=NodeKind.FILE, name=p.name, path=rel_posix))
            file_lookup[rel_posix] = file_id
            file_lookup.setdefault(p.name, file_id)
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            doc_file_contents.append((rel_posix, content))

        for rel_posix, content in doc_file_contents:
            file_id = f"file:{rel_posix}"
            for sec in _chunk_markdown_sections(rel_posix, content):
                sec_node = Node(
                    id=sec["id"],
                    kind=NodeKind.DOC_SECTION,
                    name=sec["heading_text"],
                    path=rel_posix,
                    metadata={
                        "heading_level": sec["heading_level"],
                        "slug": sec["slug"],
                        "start_line": sec["start_line"],
                        "end_line": sec["end_line"],
                        "body_sha256": sec["body_sha256"],
                        "token_estimate": sec["token_estimate"],
                        "backtick_refs": sec["backtick_refs"],
                        "cli_refs": sec["cli_refs"],
                    },
                )
                graph.add_node(sec_node)
                graph.add_edge(Edge(source=file_id, target=sec_node.id, kind=EdgeKind.DEFINES))
                for doc_edge in _resolve_doc_links_for_section(
                    sec_node, file_lookup, symbol_lookup, mod_lookup
                ):
                    graph.add_edge(doc_edge)

    return graph


def extract_repo_graph(repo_root: Path | str) -> ArchitectureGraph:
    """Extract deterministic codebase ArchitectureGraph from repository root."""
    return build_codebase_graph(repo_root)


def forward_model_effort_graph(
    base_graph: ArchitectureGraph,
    effort_id: str,
    manifest: dict[str, Any],
) -> ArchitectureGraph:
    """Forward-model planned task groups, symbols, and dependencies onto base architecture graph."""
    graph = base_graph.clone()
    tgs = manifest.get("task_groups", [])

    for tg in tgs:
        tid = tg.get("tg_id", "")
        if not tid:
            continue
        tg_node_id = f"tg:{effort_id}:{tid}"
        wave = int(tg.get("wave", 0))
        profile = tg.get("profile", "domain-builder")

        graph.add_node(
            Node(
                id=tg_node_id,
                kind=NodeKind.TASK_GROUP,
                name=f"{tid} (Wave {wave})",
                metadata={"effort_id": effort_id, "tg_id": tid, "wave": wave, "profile": profile},
            )
        )

        # Modifies edges
        for wglob in tg.get("write_globs", []):
            fpath = str(wglob).strip().replace("\\", "/")
            fnode_id = f"file:{fpath}"
            if not graph.has_node(fnode_id):
                graph.add_node(
                    Node(id=fnode_id, kind=NodeKind.FILE, name=Path(fpath).name, path=fpath)
                )
            graph.add_edge(Edge(source=tg_node_id, target=fnode_id, kind=EdgeKind.MODIFIES))

        # Produces edges
        for prod in tg.get("produces", []):
            p_clean = str(prod).strip()
            pnode_id = f"sym:{p_clean}" if not graph.has_node(p_clean) else p_clean
            if not graph.has_node(pnode_id):
                graph.add_node(Node(id=pnode_id, kind=NodeKind.SYMBOL, name=p_clean))
            graph.add_edge(Edge(source=tg_node_id, target=pnode_id, kind=EdgeKind.PRODUCES))

        for sym_spec in tg.get("produces_symbols", []):
            f_rel = sym_spec.get("file", "")
            for sym in sym_spec.get("symbols", []):
                s_clean = str(sym).strip()
                snode_id = f"sym:{s_clean}"
                if not graph.has_node(snode_id):
                    graph.add_node(
                        Node(id=snode_id, kind=NodeKind.SYMBOL, name=s_clean, path=f_rel)
                    )
                graph.add_edge(Edge(source=tg_node_id, target=snode_id, kind=EdgeKind.PRODUCES))

        # Consumes edges
        for cons in tg.get("consumes", []):
            c_clean = str(cons).strip()
            cnode_id = f"sym:{c_clean}" if not graph.has_node(c_clean) else c_clean
            if not graph.has_node(cnode_id):
                graph.add_node(Node(id=cnode_id, kind=NodeKind.SYMBOL, name=c_clean))
            graph.add_edge(Edge(source=tg_node_id, target=cnode_id, kind=EdgeKind.CONSUMES))

    # Add DEPENDS_ON edges across consecutive waves
    waves: dict[int, list[str]] = {}
    for tg in tgs:
        tid = tg.get("tg_id", "")
        w = int(tg.get("wave", 0))
        waves.setdefault(w, []).append(f"tg:{effort_id}:{tid}")

    sorted_w = sorted(waves.keys())
    for i in range(len(sorted_w) - 1):
        w_curr = sorted_w[i]
        w_next = sorted_w[i + 1]
        for src_tg in waves[w_curr]:
            for tgt_tg in waves[w_next]:
                graph.add_edge(Edge(source=src_tg, target=tgt_tg, kind=EdgeKind.DEPENDS_ON))

    return graph


def build_effort_graph(effort_data: dict[str, Any]) -> ArchitectureGraph:
    """Build a standalone execution DAG ArchitectureGraph for an effort."""
    graph = ArchitectureGraph()
    effort_id = effort_data.get("effort_id", "unknown")
    effort_title = effort_data.get("title", effort_id)
    p_slug = effort_data.get("project_slug", "")

    root_id = f"effort:{effort_id}"
    graph.add_node(
        Node(
            id=root_id,
            kind=NodeKind.RESOURCE,
            name=f"[{p_slug}] {effort_title}",
            metadata={"effort_id": effort_id, "status": effort_data.get("status", "ACTIVE")},
        )
    )

    tgs = effort_data.get("task_groups", [])
    waves: dict[int, list[str]] = {}

    for tg in tgs:
        tid = tg.get("tg_id", "")
        if not tid:
            continue
        tg_id = f"tg:{tid}"
        wave = int(tg.get("wave", 0))
        status = tg.get("status", "PENDING")
        profile = tg.get("profile", "domain-builder")

        graph.add_node(
            Node(
                id=tg_id,
                kind=NodeKind.TASK_GROUP,
                name=f"{tid} (W{wave}: {profile})",
                metadata={
                    "effort_id": effort_id,
                    "tg_id": tid,
                    "wave": wave,
                    "status": status,
                    "profile": profile,
                },
            )
        )
        waves.setdefault(wave, []).append(tg_id)

    if waves:
        min_wave = min(waves.keys())
        for tg_id in waves[min_wave]:
            graph.add_edge(Edge(source=root_id, target=tg_id, kind=EdgeKind.PRODUCES))

        sorted_w = sorted(waves.keys())
        for i in range(len(sorted_w) - 1):
            w_curr = sorted_w[i]
            w_next = sorted_w[i + 1]
            for src_tg in waves[w_curr]:
                for tgt_tg in waves[w_next]:
                    graph.add_edge(Edge(source=src_tg, target=tgt_tg, kind=EdgeKind.DEPENDS_ON))

    return graph


def build_epic_graph(epic_status: dict[str, Any]) -> ArchitectureGraph:
    """Build a cross-project multi-repo dependency DAG ArchitectureGraph for an epic."""
    graph = ArchitectureGraph()
    epic_id = epic_status.get("epic_id", "epic")
    epic_title = epic_status.get("title", epic_id)
    lead_proj = epic_status.get("lead_project", "")

    epic_node_id = f"epic:{epic_id}"
    graph.add_node(
        Node(
            id=epic_node_id,
            kind=NodeKind.PACKAGE,
            name=f"EPIC: {epic_title}",
            metadata={
                "epic_id": epic_id,
                "status": epic_status.get("status", "PLANNING"),
                "lead": lead_proj,
            },
        )
    )

    efforts = epic_status.get("efforts", [])
    eff_node_map = {}

    for eff in efforts:
        eid = eff.get("effort_id", "")
        pslug = eff.get("project_slug", "")
        etitle = eff.get("effort_title", eid)
        enode_id = f"effort:{eid}"
        eff_node_map[eid] = enode_id

        graph.add_node(
            Node(
                id=enode_id,
                kind=NodeKind.RESOURCE,
                name=f"{pslug} -> {etitle}",
                metadata=eff,
            )
        )
        graph.add_edge(Edge(source=epic_node_id, target=enode_id, kind=EdgeKind.PRODUCES))

    for eff in efforts:
        eid = eff.get("effort_id", "")
        dep_id = eff.get("dependency_effort_id")
        if dep_id and dep_id in eff_node_map:
            graph.add_edge(
                Edge(
                    source=eff_node_map[dep_id], target=eff_node_map[eid], kind=EdgeKind.DEPENDS_ON
                )
            )

    return graph


def find_stale_docs_for_symbols(
    graph: ArchitectureGraph,
    changed_symbols: Iterable[str],
) -> list[dict[str, Any]]:
    """Return DOC_SECTION records linked via DOCUMENTS edges to changed or missing symbols."""
    changed_norm: set[str] = set()
    for sym in changed_symbols:
        clean = str(sym).strip()
        if not clean:
            continue
        changed_norm.add(clean)
        changed_norm.add(clean.removesuffix("()"))
        stripped = clean.removeprefix("sym:").removesuffix("()")
        changed_norm.add(stripped)

    stale: list[dict[str, Any]] = []
    for doc_node in graph.nodes(NodeKind.DOC_SECTION):
        matched_targets: set[str] = set()
        reasons: set[str] = set()

        for edge in graph.get_edges(source=doc_node.id, kind=EdgeKind.DOCUMENTS):
            tgt_id = edge.target
            tgt_node = graph.get_node(tgt_id)
            tgt_name = tgt_node.name if tgt_node else tgt_id
            tgt_short = tgt_name.split(".")[-1]
            tgt_stripped = tgt_id.removeprefix("sym:").removeprefix("file:").removeprefix("mod:")

            candidates = {tgt_id, tgt_name, tgt_short, tgt_stripped}
            if candidates & changed_norm:
                matched_targets.add(tgt_id)
                reasons.add("changed_symbol")

            is_missing = (
                tgt_node is None
                or bool(tgt_node.metadata.get("missing"))
                or (
                    tgt_node.kind == NodeKind.SYMBOL
                    and not tgt_node.path
                    and not graph.get_edges(target=tgt_id, kind=EdgeKind.DEFINES)
                )
            )
            if is_missing:
                matched_targets.add(tgt_id)
                reasons.add("missing_symbol")

        if reasons:
            stale.append(
                {
                    "doc_id": doc_node.id,
                    "name": doc_node.name,
                    "path": doc_node.path,
                    "start_line": doc_node.metadata.get("start_line"),
                    "end_line": doc_node.metadata.get("end_line"),
                    "matched_targets": sorted(matched_targets),
                    "reasons": sorted(reasons),
                }
            )

    stale.sort(key=lambda d: (str(d["path"]), int(d["start_line"] or 0), str(d["doc_id"])))
    return stale


_CODE_GRAPH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS code_graph_files (
    file_path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    file_kind TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS code_graph_nodes (
    node_id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cgn_file ON code_graph_nodes(file_path);

CREATE TABLE IF NOT EXISTS code_graph_edges (
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    file_path TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    PRIMARY KEY (source, target, kind, file_path)
);
CREATE INDEX IF NOT EXISTS idx_cge_file ON code_graph_edges(file_path);

CREATE TABLE IF NOT EXISTS code_graph_slices (
    slice_key TEXT PRIMARY KEY,
    file_path TEXT NOT NULL,
    graph_sha TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _is_shared_fs_path(path: Path) -> bool:
    if os.environ.get("BLACK_STORAGE_MODE", "").strip().lower() == "shared":
        return True
    raw = str(path)
    return raw.startswith("\\\\") or raw.startswith("//")


class CodeGraphCache:
    """Content-addressed incremental SQLite cache for codebase, call, and markdown graphs."""

    def __init__(
        self,
        project_root: Path | str,
        db_path: Path | str | None = None,
        *,
        include_tests: bool = False,
        include_docs: bool = True,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.db_path = (
            Path(db_path).resolve()
            if db_path is not None
            else (self.project_root / ".auracode" / "graph.db")
        )
        self.include_tests = include_tests
        self.include_docs = include_docs
        self.journal_mode = "TRUNCATE" if _is_shared_fs_path(self.db_path) else "WAL"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if write and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect(write=False) as conn:
            conn.execute(f"PRAGMA journal_mode = {self.journal_mode}")
            conn.executescript(_CODE_GRAPH_SCHEMA_SQL)

    def _discover_files(self) -> dict[str, tuple[Path, str, str, int]]:
        """Discover tracked files -> {rel_posix: (abs_path, file_kind, sha256, mtime_ns)}."""
        discovered: dict[str, tuple[Path, str, str, int]] = {}

        pyproject = self.project_root / "pyproject.toml"
        if pyproject.is_file():
            try:
                stat = pyproject.stat()
                digest = hashlib.sha256(pyproject.read_bytes()).hexdigest()
                discovered["pyproject.toml"] = (pyproject, "manifest", digest, stat.st_mtime_ns)
            except OSError:
                pass

        for p in self.project_root.rglob("*.py"):
            rel_parts = p.relative_to(self.project_root).parts
            if any(part in _EXCLUDED_DIRS for part in rel_parts):
                continue
            if not self.include_tests and (
                rel_parts[0] in ("tests", "test") or p.name.startswith("test_")
            ):
                continue
            try:
                stat = p.stat()
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                discovered[p.relative_to(self.project_root).as_posix()] = (
                    p,
                    "python",
                    digest,
                    stat.st_mtime_ns,
                )
            except OSError:
                continue

        if self.include_docs:
            for p in self.project_root.rglob("*.md"):
                rel_parts = p.relative_to(self.project_root).parts
                if any(part in _EXCLUDED_DIRS for part in rel_parts):
                    continue
                try:
                    stat = p.stat()
                    digest = hashlib.sha256(p.read_bytes()).hexdigest()
                    discovered[p.relative_to(self.project_root).as_posix()] = (
                        p,
                        "markdown",
                        digest,
                        stat.st_mtime_ns,
                    )
                except OSError:
                    continue

        return discovered

    def update(self, *, force: bool = False) -> dict[str, Any]:
        """Incrementally update SQLite graph tables, skipping unchanged files via sha256."""
        current_files = self._discover_files()
        with self._connect(write=False) as conn:
            rows = conn.execute("SELECT file_path, sha256 FROM code_graph_files").fetchall()
        existing_shas = {str(r["file_path"]): str(r["sha256"]) for r in rows}

        deleted = sorted(set(existing_shas) - set(current_files))
        added = sorted(set(current_files) - set(existing_shas))
        dirty = sorted(
            fp
            for fp in current_files
            if fp in existing_shas and (force or existing_shas[fp] != current_files[fp][2])
        )
        skipped = sorted(
            fp
            for fp in current_files
            if fp in existing_shas and not force and existing_shas[fp] == current_files[fp][2]
        )

        if not deleted and not added and not dirty:
            return {
                "skipped": skipped,
                "added": [],
                "updated": [],
                "deleted": [],
                "total_files": len(current_files),
            }

        now = datetime.now(UTC).isoformat()
        stale_paths = sorted(set(deleted) | set(dirty))
        recompute_paths = sorted(set(added) | set(dirty))

        with self._connect(write=True) as conn:
            for fp in stale_paths:
                conn.execute("DELETE FROM code_graph_files WHERE file_path = ?", (fp,))
                conn.execute("DELETE FROM code_graph_nodes WHERE file_path = ?", (fp,))
                conn.execute("DELETE FROM code_graph_edges WHERE file_path = ?", (fp,))
                conn.execute("DELETE FROM code_graph_slices WHERE file_path = ?", (fp,))

            mod_index: dict[str, str] = {}
            module_symbols: dict[str, dict[str, str]] = {}
            file_lookup: dict[str, str] = {}
            symbol_lookup: dict[str, list[str]] = {}
            mod_lookup: dict[str, str] = {}

            surviving_nodes = conn.execute(
                "SELECT node_id, file_path, kind, name FROM code_graph_nodes"
            ).fetchall()
            for r in surviving_nodes:
                nid = str(r["node_id"])
                fpath = str(r["file_path"])
                nkind = str(r["kind"])
                nname = str(r["name"])
                if nkind == NodeKind.FILE.value:
                    file_lookup[fpath] = nid
                    file_lookup.setdefault(nname, nid)
                elif nkind == NodeKind.MODULE.value:
                    mod_index[nname] = nid
                    mod_lookup[nname] = nid
                    mod_lookup[nid.removeprefix("mod:")] = nid
                elif nkind == NodeKind.SYMBOL.value:
                    symbol_lookup.setdefault(nid, []).append(nid)
                    symbol_lookup.setdefault(nid.removeprefix("sym:"), []).append(nid)
                    symbol_lookup.setdefault(nname, []).append(nid)
                    short = nname.split(".")[-1]
                    if short != nname:
                        symbol_lookup.setdefault(short, []).append(nid)
                    m_name, _ = _dotted_module_from_rel_posix(fpath)
                    m_id = f"mod:{m_name}" if m_name else f"mod:{Path(fpath).stem}"
                    module_symbols.setdefault(m_id, {})[nname] = nid

            per_file_nodes: dict[str, list[Node]] = {fp: [] for fp in recompute_paths}
            per_file_edges: dict[str, list[Edge]] = {fp: [] for fp in recompute_paths}

            if "pyproject.toml" in recompute_paths:
                ppath = current_files["pyproject.toml"][0]
                try:
                    with open(ppath, "rb") as f:
                        pyproj = tomllib.load(f)
                    project_info = pyproj.get("project", {})
                    p_name = project_info.get("name", self.project_root.name)
                    p_version = project_info.get("version", "0.1.0")
                    root_pkg = Node(
                        id=f"pkg:{p_name}",
                        kind=NodeKind.PACKAGE,
                        name=p_name,
                        path="pyproject.toml",
                        metadata={"version": p_version, "role": "root_project"},
                    )
                    per_file_nodes["pyproject.toml"].append(root_pkg)
                    for dep_str in project_info.get("dependencies", []):
                        dep_name = re.split(r"[><=~!]", dep_str)[0].strip()
                        if dep_name:
                            pkg_id = f"pkg:{dep_name}"
                            per_file_nodes["pyproject.toml"].append(
                                Node(
                                    id=pkg_id,
                                    kind=NodeKind.PACKAGE,
                                    name=dep_name,
                                    metadata={"spec": dep_str, "type": "runtime"},
                                )
                            )
                            per_file_edges["pyproject.toml"].append(
                                Edge(
                                    source=f"pkg:{p_name}",
                                    target=pkg_id,
                                    kind=EdgeKind.DEPENDS_ON,
                                )
                            )
                except (tomllib.TOMLDecodeError, OSError):
                    pass

            parsed_py: list[tuple[str, Path, str, list[str], list[str], ast.AST]] = []
            for fp in recompute_paths:
                abs_p, fkind, _sha, _mtime = current_files[fp]
                if fkind != "python":
                    continue
                file_id = f"file:{fp}"
                fnode = Node(id=file_id, kind=NodeKind.FILE, name=abs_p.name, path=fp)
                per_file_nodes[fp].append(fnode)
                file_lookup[fp] = file_id
                file_lookup.setdefault(abs_p.name, file_id)

                module_name, parts = _dotted_module_from_rel_posix(fp)
                module_id = f"mod:{module_name}" if module_name else f"mod:{abs_p.stem}"
                mnode = Node(
                    id=module_id,
                    kind=NodeKind.MODULE,
                    name=module_name or abs_p.stem,
                    path=fp,
                )
                per_file_nodes[fp].append(mnode)
                per_file_edges[fp].append(
                    Edge(source=file_id, target=module_id, kind=EdgeKind.DEFINES)
                )
                if module_name:
                    mod_index[module_name] = module_id
                    mod_lookup[module_name] = module_id
                    mod_lookup[module_id.removeprefix("mod:")] = module_id

                try:
                    content = abs_p.read_text(encoding="utf-8", errors="replace")
                    tree = ast.parse(content, filename=str(abs_p))
                except (SyntaxError, OSError):
                    continue

                lines = content.splitlines()
                parsed_py.append((fp, abs_p, module_id, parts, lines, tree))
                mod_name = ".".join(parts) if parts else abs_p.stem
                sym_map = module_symbols.setdefault(module_id, {})

                for item in getattr(tree, "body", []):
                    if isinstance(item, ast.ClassDef):
                        sym_id = f"sym:{mod_name}.{item.name}" if mod_name else f"sym:{item.name}"
                        bases = [ast.unparse(b) for b in item.bases]
                        cnode = Node(
                            id=sym_id,
                            kind=NodeKind.SYMBOL,
                            name=item.name,
                            path=fp,
                            metadata=_build_symbol_metadata(
                                item, lines, {"symbol_type": "class", "bases": bases}
                            ),
                        )
                        per_file_nodes[fp].append(cnode)
                        per_file_edges[fp].append(
                            Edge(source=module_id, target=sym_id, kind=EdgeKind.DEFINES)
                        )
                        sym_map[item.name] = sym_id
                        symbol_lookup.setdefault(sym_id, []).append(sym_id)
                        symbol_lookup.setdefault(sym_id.removeprefix("sym:"), []).append(sym_id)
                        symbol_lookup.setdefault(item.name, []).append(sym_id)

                        for m in item.body:
                            if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef):
                                method_id = f"{sym_id}.{m.name}"
                                m_node = Node(
                                    id=method_id,
                                    kind=NodeKind.SYMBOL,
                                    name=f"{item.name}.{m.name}",
                                    path=fp,
                                    metadata=_build_symbol_metadata(
                                        m, lines, {"symbol_type": "method"}
                                    ),
                                )
                                per_file_nodes[fp].append(m_node)
                                per_file_edges[fp].append(
                                    Edge(source=sym_id, target=method_id, kind=EdgeKind.DEFINES)
                                )
                                sym_map[f"{item.name}.{m.name}"] = method_id
                                symbol_lookup.setdefault(method_id, []).append(method_id)
                                symbol_lookup.setdefault(method_id.removeprefix("sym:"), []).append(
                                    method_id
                                )
                                symbol_lookup.setdefault(f"{item.name}.{m.name}", []).append(
                                    method_id
                                )
                                symbol_lookup.setdefault(m.name, []).append(method_id)

                    elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                        sym_id = f"sym:{mod_name}.{item.name}" if mod_name else f"sym:{item.name}"
                        f_node = Node(
                            id=sym_id,
                            kind=NodeKind.SYMBOL,
                            name=item.name,
                            path=fp,
                            metadata=_build_symbol_metadata(
                                item, lines, {"symbol_type": "function"}
                            ),
                        )
                        per_file_nodes[fp].append(f_node)
                        per_file_edges[fp].append(
                            Edge(source=module_id, target=sym_id, kind=EdgeKind.DEFINES)
                        )
                        sym_map[item.name] = sym_id
                        symbol_lookup.setdefault(sym_id, []).append(sym_id)
                        symbol_lookup.setdefault(sym_id.removeprefix("sym:"), []).append(sym_id)
                        symbol_lookup.setdefault(item.name, []).append(sym_id)

            for fp, abs_p, module_id, parts, _lines, tree in parsed_py:
                mod_name = ".".join(parts) if parts else abs_p.stem
                sym_map = module_symbols.get(module_id, {})
                imp_edges, pkg_nodes, imported_symbols, imported_modules = _resolve_module_imports(
                    p=abs_p,
                    module_id=module_id,
                    parts=parts,
                    tree=tree,
                    mod_index=mod_index,
                    module_symbols=module_symbols,
                )
                per_file_nodes[fp].extend(pkg_nodes)
                per_file_edges[fp].extend(imp_edges)

                for item in getattr(tree, "body", []):
                    if isinstance(item, ast.ClassDef):
                        for m in item.body:
                            if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef):
                                method_id = (
                                    f"sym:{mod_name}.{item.name}.{m.name}"
                                    if mod_name
                                    else f"sym:{item.name}.{m.name}"
                                )
                                for subnode in ast.walk(m):
                                    if isinstance(subnode, ast.Call):
                                        target_sym = _resolve_call_target(
                                            subnode=subnode,
                                            class_name=item.name,
                                            sym_map=sym_map,
                                            imported_symbols=imported_symbols,
                                            imported_modules=imported_modules,
                                            mod_index=mod_index,
                                            module_symbols=module_symbols,
                                        )
                                        if target_sym and target_sym != method_id:
                                            per_file_edges[fp].append(
                                                Edge(
                                                    source=method_id,
                                                    target=target_sym,
                                                    kind=EdgeKind.CALLS,
                                                )
                                            )
                    elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                        func_id = f"sym:{mod_name}.{item.name}" if mod_name else f"sym:{item.name}"
                        for subnode in ast.walk(item):
                            if isinstance(subnode, ast.Call):
                                target_sym = _resolve_call_target(
                                    subnode=subnode,
                                    class_name=None,
                                    sym_map=sym_map,
                                    imported_symbols=imported_symbols,
                                    imported_modules=imported_modules,
                                    mod_index=mod_index,
                                    module_symbols=module_symbols,
                                )
                                if target_sym and target_sym != func_id:
                                    per_file_edges[fp].append(
                                        Edge(
                                            source=func_id,
                                            target=target_sym,
                                            kind=EdgeKind.CALLS,
                                        )
                                    )

            md_contents: list[tuple[str, str]] = []
            for fp in recompute_paths:
                abs_p, fkind, _sha, _mtime = current_files[fp]
                if fkind != "markdown":
                    continue
                file_id = f"file:{fp}"
                per_file_nodes[fp].append(
                    Node(id=file_id, kind=NodeKind.FILE, name=abs_p.name, path=fp)
                )
                file_lookup[fp] = file_id
                file_lookup.setdefault(abs_p.name, file_id)
                try:
                    md_contents.append((fp, abs_p.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    continue

            for fp, content in md_contents:
                file_id = f"file:{fp}"
                for sec in _chunk_markdown_sections(fp, content):
                    sec_node = Node(
                        id=sec["id"],
                        kind=NodeKind.DOC_SECTION,
                        name=sec["heading_text"],
                        path=fp,
                        metadata={
                            "heading_level": sec["heading_level"],
                            "slug": sec["slug"],
                            "start_line": sec["start_line"],
                            "end_line": sec["end_line"],
                            "body_sha256": sec["body_sha256"],
                            "token_estimate": sec["token_estimate"],
                            "backtick_refs": sec["backtick_refs"],
                            "cli_refs": sec["cli_refs"],
                        },
                    )
                    per_file_nodes[fp].append(sec_node)
                    per_file_edges[fp].append(
                        Edge(source=file_id, target=sec_node.id, kind=EdgeKind.DEFINES)
                    )
                    per_file_edges[fp].extend(
                        _resolve_doc_links_for_section(
                            sec_node, file_lookup, symbol_lookup, mod_lookup
                        )
                    )

            for fp in recompute_paths:
                _abs_p, fkind, sha, mtime_ns = current_files[fp]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO code_graph_files
                        (file_path, sha256, mtime_ns, file_kind, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (fp, sha, mtime_ns, fkind, now),
                )

                seen_nids: set[str] = set()
                dedup_nodes: list[Node] = []
                for n in per_file_nodes[fp]:
                    if n.id in seen_nids:
                        continue
                    seen_nids.add(n.id)
                    dedup_nodes.append(n)
                    n_kind = n.kind.value if isinstance(n.kind, NodeKind) else str(n.kind)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO code_graph_nodes
                            (node_id, file_path, kind, name, metadata_json)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (n.id, fp, n_kind, n.name, json.dumps(n.metadata, sort_keys=True)),
                    )

                seen_ekeys: set[tuple[str, str, str]] = set()
                dedup_edges: list[Edge] = []
                for e in per_file_edges[fp]:
                    e_kind = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                    ekey = (e.source, e.target, e_kind)
                    if ekey in seen_ekeys:
                        continue
                    seen_ekeys.add(ekey)
                    dedup_edges.append(e)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO code_graph_edges
                            (source, target, kind, file_path, metadata_json)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            e.source,
                            e.target,
                            e_kind,
                            fp,
                            json.dumps(e.metadata, sort_keys=True),
                        ),
                    )

                slice_payload = {
                    "file_path": fp,
                    "nodes": [n.to_dict() for n in dedup_nodes],
                    "edges": [e.to_dict() for e in dedup_edges],
                }
                payload_json = json.dumps(slice_payload, sort_keys=True)
                slice_sha = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO code_graph_slices
                        (slice_key, file_path, graph_sha, payload_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (f"file:{fp}", fp, slice_sha, payload_json, now),
                )

        return {
            "skipped": skipped,
            "added": added,
            "updated": dirty,
            "deleted": deleted,
            "total_files": len(current_files),
        }

    def load_graph(self) -> ArchitectureGraph:
        """Reconstruct an ArchitectureGraph from the cached SQLite tables."""
        graph = ArchitectureGraph()
        with self._connect(write=False) as conn:
            node_rows = conn.execute(
                "SELECT node_id, file_path, kind, name, metadata_json FROM code_graph_nodes"
            ).fetchall()
            edge_rows = conn.execute(
                "SELECT source, target, kind, metadata_json FROM code_graph_edges"
            ).fetchall()

        for r in node_rows:
            graph.add_node(
                Node.from_dict(
                    {
                        "id": r["node_id"],
                        "kind": r["kind"],
                        "name": r["name"],
                        "path": r["file_path"],
                        "metadata": json.loads(r["metadata_json"]),
                    }
                )
            )
        for r in edge_rows:
            graph.add_edge(
                Edge.from_dict(
                    {
                        "source": r["source"],
                        "target": r["target"],
                        "kind": r["kind"],
                        "metadata": json.loads(r["metadata_json"]),
                    }
                )
            )
        return graph

    def impact_for_paths(
        self,
        paths: Iterable[Path | str],
        max_hops: int = 2,
    ) -> dict[str, Any]:
        """Compute bounded-hop impact set and stale doc sections for changed file paths."""
        with self._connect(write=False) as conn:
            count = conn.execute("SELECT COUNT(*) FROM code_graph_files").fetchone()[0]
        if count == 0:
            self.update()

        graph = self.load_graph()
        norm_paths: list[str] = []
        for raw_p in paths:
            p_obj = Path(raw_p)
            if p_obj.is_absolute():
                try:
                    rel = p_obj.resolve().relative_to(self.project_root).as_posix()
                except ValueError:
                    rel = p_obj.as_posix()
            else:
                rel = str(raw_p).replace("\\", "/").lstrip("./")
            if rel and rel not in norm_paths:
                norm_paths.append(rel)

        norm_set = set(norm_paths)
        seed_ids: set[str] = {n.id for n in graph.nodes() if n.path.replace("\\", "/") in norm_set}

        for sid in list(seed_ids):
            for nid in graph.find_reachable([sid], edge_kinds=[EdgeKind.DEFINES]):
                seed_ids.add(nid)

        traverse_kinds = {
            EdgeKind.CALLS.value,
            EdgeKind.IMPORTS.value,
            EdgeKind.DOCUMENTS.value,
            EdgeKind.TESTS.value,
            EdgeKind.DEPENDS_ON.value,
            EdgeKind.DEFINES.value,
            EdgeKind.OWNED_BY_TG.value,
        }

        visited: set[str] = set(seed_ids)
        queue: deque[tuple[str, int]] = deque((sid, 0) for sid in sorted(seed_ids))

        while queue:
            curr, depth = queue.popleft()
            if depth >= max_hops:
                continue
            neighbors: list[str] = []
            for e in graph.get_edges(source=curr):
                ek = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if ek in traverse_kinds:
                    neighbors.append(e.target)
            for e in graph.get_edges(target=curr):
                ek = e.kind.value if isinstance(e.kind, EdgeKind) else str(e.kind)
                if ek in traverse_kinds:
                    neighbors.append(e.source)

            for nxt in neighbors:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, depth + 1))

        impacted_files: set[str] = set(norm_paths)
        impacted_symbols: set[str] = set()
        impacted_docs: set[str] = set()
        for nid in visited:
            node = graph.get_node(nid)
            if node is None:
                continue
            if node.path:
                impacted_files.add(node.path.replace("\\", "/"))
            if node.kind == NodeKind.SYMBOL:
                impacted_symbols.add(node.id)
            elif node.kind == NodeKind.DOC_SECTION:
                impacted_docs.add(node.id)

        stale_docs = find_stale_docs_for_symbols(graph, impacted_symbols)
        return {
            "paths": sorted(norm_paths),
            "max_hops": max_hops,
            "seed_nodes": sorted(seed_ids),
            "impacted_nodes": sorted(visited),
            "impacted_files": sorted(impacted_files),
            "impacted_symbols": sorted(impacted_symbols),
            "impacted_docs": sorted(impacted_docs),
            "stale_docs": stale_docs,
        }


def overlay_live_effort(
    graph: ArchitectureGraph,
    store: Any,
    effort_id: str,
) -> ArchitectureGraph:
    """Merge active black.db effort, task_groups, write_globs, and unlanded contracts onto graph."""
    packet = store.get_effort(effort_id)
    if packet is None:
        raise KeyError(f"Unknown effort_id: {effort_id}")

    overlaid = graph.clone()
    effort_info = packet.get("effort", {})
    eff_dir_raw = effort_info.get("effort_dir", "")
    eff_dir = Path(eff_dir_raw) if eff_dir_raw else None

    tg_specs: dict[str, dict[str, Any]] = {}
    if eff_dir is not None and eff_dir.is_dir():
        scoring_path = eff_dir / "scoring.json"
        if scoring_path.is_file():
            try:
                scoring_data = json.loads(scoring_path.read_text(encoding="utf-8"))
                for spec in scoring_data.get("task_groups", []):
                    tid = str(spec.get("tg_id", "")).strip()
                    if tid:
                        tg_specs[tid] = dict(spec)
            except (json.JSONDecodeError, OSError):
                pass

        plan_path = eff_dir / "plan.md"
        if plan_path.is_file():
            try:
                from auracode.black.taskgroup_linter import _parse_plan_task_groups

                plan_text = plan_path.read_text(encoding="utf-8")
                for spec in _parse_plan_task_groups(plan_text):
                    tid = str(spec.get("tg_id", "")).strip()
                    if tid and tid not in tg_specs:
                        tg_specs[tid] = dict(spec)
            except (ImportError, OSError):
                pass

    file_nodes = overlaid.nodes(NodeKind.FILE)

    merged_tgs: list[dict[str, Any]] = list(packet.get("task_groups", []))
    seen_tg_ids = {str(tg.get("tg_id", "")).strip() for tg in merged_tgs}
    for tid, spec in tg_specs.items():
        if tid not in seen_tg_ids:
            merged_tgs.append(spec)

    for tg in merged_tgs:
        tid = str(tg.get("tg_id", "")).strip()
        if not tid:
            continue
        spec = tg_specs.get(tid, {})
        wave = int(tg.get("wave", spec.get("wave", 0)))
        status = str(tg.get("status", "PENDING"))
        profile = str(tg.get("profile", spec.get("profile", "domain-builder")))
        write_globs = list(tg.get("write_globs", spec.get("write_globs", [])))
        produces = list(tg.get("produces", spec.get("produces", [])))
        produces_symbols = list(tg.get("produces_symbols", spec.get("produces_symbols", [])))

        tg_node_id = f"tg:{effort_id}:{tid}"
        overlaid.add_node(
            Node(
                id=tg_node_id,
                kind=NodeKind.TASK_GROUP,
                name=f"{tid} (Wave {wave})",
                metadata={
                    "effort_id": effort_id,
                    "tg_id": tid,
                    "wave": wave,
                    "status": status,
                    "profile": profile,
                    "worktree_path": tg.get("worktree_path"),
                    "head_sha": tg.get("head_sha"),
                    "write_globs": write_globs,
                    "virtual": True,
                },
            )
        )

        for wglob in write_globs:
            norm_glob = str(wglob).strip().replace("\\", "/").lstrip("./")
            if not norm_glob:
                continue
            matched_file_ids = [
                fn.id
                for fn in file_nodes
                if fn.path
                and (
                    fn.path.replace("\\", "/") == norm_glob
                    or fnmatch.fnmatch(fn.path.replace("\\", "/"), norm_glob)
                )
            ]
            if not matched_file_ids and not any(ch in norm_glob for ch in ("*", "?", "[")):
                vf_id = f"file:{norm_glob}"
                if not overlaid.has_node(vf_id):
                    overlaid.add_node(
                        Node(
                            id=vf_id,
                            kind=NodeKind.FILE,
                            name=Path(norm_glob).name,
                            path=norm_glob,
                            metadata={"virtual": True, "effort_id": effort_id},
                        )
                    )
                matched_file_ids = [vf_id]

            for f_id in matched_file_ids:
                overlaid.add_edge(
                    Edge(
                        source=f_id,
                        target=tg_node_id,
                        kind=EdgeKind.OWNED_BY_TG,
                        metadata={
                            "effort_id": effort_id,
                            "tg_id": tid,
                            "status": status,
                            "write_glob": norm_glob,
                        },
                    )
                )

        if status != "COMPLETED":
            for prod in produces:
                p_clean = str(prod).strip()
                if not p_clean:
                    continue
                p_id = p_clean if overlaid.has_node(p_clean) else f"sym:{p_clean}"
                if not overlaid.has_node(p_id):
                    overlaid.add_node(
                        Node(
                            id=p_id,
                            kind=NodeKind.SYMBOL,
                            name=p_clean,
                            metadata={
                                "unlanded": True,
                                "effort_id": effort_id,
                                "tg_id": tid,
                            },
                        )
                    )
                overlaid.add_edge(
                    Edge(
                        source=p_id,
                        target=tg_node_id,
                        kind=EdgeKind.OWNED_BY_TG,
                        metadata={"unlanded": True, "effort_id": effort_id, "tg_id": tid},
                    )
                )
                overlaid.add_edge(
                    Edge(
                        source=tg_node_id,
                        target=p_id,
                        kind=EdgeKind.PRODUCES,
                        metadata={"unlanded": True},
                    )
                )

            for sym_spec in produces_symbols:
                f_rel = str(sym_spec.get("file", "")).strip().replace("\\", "/")
                for sym in sym_spec.get("symbols", []):
                    s_clean = str(sym).strip()
                    if not s_clean:
                        continue
                    s_id = f"sym:{s_clean}"
                    if not overlaid.has_node(s_id):
                        overlaid.add_node(
                            Node(
                                id=s_id,
                                kind=NodeKind.SYMBOL,
                                name=s_clean,
                                path=f_rel,
                                metadata={
                                    "unlanded": True,
                                    "effort_id": effort_id,
                                    "tg_id": tid,
                                },
                            )
                        )
                    overlaid.add_edge(
                        Edge(
                            source=s_id,
                            target=tg_node_id,
                            kind=EdgeKind.OWNED_BY_TG,
                            metadata={"unlanded": True, "effort_id": effort_id, "tg_id": tid},
                        )
                    )
                    overlaid.add_edge(
                        Edge(
                            source=tg_node_id,
                            target=s_id,
                            kind=EdgeKind.PRODUCES,
                            metadata={"unlanded": True},
                        )
                    )

    return overlaid
