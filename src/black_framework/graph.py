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
import re
import sys
import tomllib
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class NodeKind(StrEnum):
    PACKAGE = "PACKAGE"  # External dependency / SBOM (e.g. pydantic, pytest)
    MODULE = "MODULE"  # Code module (e.g. black_framework.store)
    FILE = "FILE"  # Source file (e.g. src/black_framework/store.py)
    SYMBOL = "SYMBOL"  # Class, function, method, interface
    TASK_GROUP = "TASK_GROUP"  # Planned/executed task group (e.g. TG1)
    RESOURCE = "RESOURCE"  # Shared resource (DB table, socket, env key)


class EdgeKind(StrEnum):
    IMPORTS = "IMPORTS"  # Module/File -> Module/Package
    DEFINES = "DEFINES"  # File/Module -> Symbol
    CALLS = "CALLS"  # Symbol -> Symbol
    PRODUCES = "PRODUCES"  # TaskGroup -> Symbol / File / Schema
    CONSUMES = "CONSUMES"  # TaskGroup -> Symbol / File / Schema
    MODIFIES = "MODIFIES"  # TaskGroup -> File
    DEPENDS_ON = "DEPENDS_ON"  # TaskGroup -> TaskGroup / Module -> Module
    CONFLICTS_WITH = "CONFLICTS_WITH"  # TaskGroup <-> TaskGroup collision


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


def build_codebase_graph(
    project_root: Path | str, include_tests: bool = False
) -> ArchitectureGraph:
    """Deterministically extract base architecture, SBOM, modules, and symbols using AST."""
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

            # Project root node
            graph.add_node(
                Node(
                    id=f"pkg:{p_name}",
                    kind=NodeKind.PACKAGE,
                    name=p_name,
                    path="pyproject.toml",
                    metadata={"version": p_version, "role": "root_project"},
                )
            )

            # Direct dependencies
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

            # Optional/Dev dependencies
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
    excluded_dirs = {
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
    }

    py_files: list[Path] = []
    for p in root.rglob("*.py"):
        rel_parts = p.relative_to(root).parts
        if any(part in excluded_dirs for part in rel_parts):
            continue
        if not include_tests and (rel_parts[0] in ("tests", "test") or p.name.startswith("test_")):
            continue
        py_files.append(p)

    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    builtin_names = {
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
        "typing",
    }

    def is_stdlib(name):
        return name in stdlib_names or name in builtin_names

    # Pass 1: Discover files, index module names, parse AST
    mod_index: dict[str, str] = {}
    parsed_files: list[tuple[Path, str, str, list[str], ast.AST]] = []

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

        # Dotted module name
        parts = list(p.relative_to(root).parts)
        if parts[0] == "src":
            parts = parts[1:]
        if parts[-1].endswith(".py"):
            parts[-1] = parts[-1][:-3]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        module_name = ".".join(parts)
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
            if "." in module_name:
                short = module_name.split(".")[-1]
                if short not in mod_index:
                    mod_index[short] = module_id

        try:
            content = p.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(content, filename=str(p))
            parsed_files.append((p, rel_posix, module_id, parts, tree))
        except (SyntaxError, OSError):
            continue

    # Pass 2: Register Classes, Methods, and Functions
    module_symbols: dict[str, dict[str, str]] = {}

    for p, rel_posix, module_id, parts, tree in parsed_files:
        module_name = ".".join(parts) if parts else p.stem
        sym_map = module_symbols.setdefault(module_id, {})

        for item in tree.body:
            if isinstance(item, ast.ClassDef):
                sym_id = f"sym:{module_name}.{item.name}" if module_name else f"sym:{item.name}"
                bases = [ast.unparse(b) for b in item.bases]
                graph.add_node(
                    Node(
                        id=sym_id,
                        kind=NodeKind.SYMBOL,
                        name=item.name,
                        path=rel_posix,
                        metadata={"symbol_type": "class", "bases": bases, "line": item.lineno},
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
                                metadata={"symbol_type": "method", "line": m.lineno},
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
                        metadata={"symbol_type": "function", "line": item.lineno},
                    )
                )
                graph.add_edge(Edge(source=module_id, target=sym_id, kind=EdgeKind.DEFINES))
                sym_map[item.name] = sym_id

    # Pass 3: Extract Inter-Module Imports and Symbol Calls
    def _is_type_checking_guard(test_node: ast.AST) -> bool:
        if isinstance(test_node, ast.Name) and test_node.id == "TYPE_CHECKING":
            return True
        if isinstance(test_node, ast.Attribute) and test_node.attr == "TYPE_CHECKING":
            return True
        return isinstance(test_node, ast.Constant) and test_node.value is False

    def _iter_import_nodes(stmts: list[ast.stmt], *, in_func: bool = False):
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

    for p, rel_posix, module_id, parts, tree in parsed_files:
        module_name = ".".join(parts) if parts else p.stem
        sym_map = module_symbols.get(module_id, {})

        # Imports (excluding TYPE_CHECKING blocks; tag function-local imports as lazy)
        for node, is_lazy in _iter_import_nodes(getattr(tree, "body", [])):
            edge_meta = {"lazy": True} if is_lazy else {}
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imp_name = alias.name
                    top_name = imp_name.split(".")[0]
                    if imp_name in mod_index:
                        tgt = mod_index[imp_name]
                        if tgt != module_id:
                            graph.add_edge(
                                Edge(
                                    source=module_id,
                                    target=tgt,
                                    kind=EdgeKind.IMPORTS,
                                    metadata=edge_meta,
                                )
                            )
                    elif top_name in mod_index:
                        tgt = mod_index[top_name]
                        if tgt != module_id:
                            graph.add_edge(
                                Edge(
                                    source=module_id,
                                    target=tgt,
                                    kind=EdgeKind.IMPORTS,
                                    metadata=edge_meta,
                                )
                            )
                    elif not is_stdlib(top_name):
                        target_pkg = f"pkg:{top_name}"
                        if not graph.has_node(target_pkg):
                            graph.add_node(
                                Node(
                                    id=target_pkg,
                                    kind=NodeKind.PACKAGE,
                                    name=top_name,
                                    metadata={"type": "external"},
                                )
                            )
                        graph.add_edge(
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
                    pkg_parts = parts[:-1] if (parts and parts[-1] != "__init__") else parts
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
                            graph.add_edge(
                                Edge(
                                    source=module_id,
                                    target=tgt,
                                    kind=EdgeKind.IMPORTS,
                                    metadata=edge_meta,
                                )
                            )
                    elif top_name in mod_index:
                        tgt = mod_index[top_name]
                        if tgt != module_id:
                            graph.add_edge(
                                Edge(
                                    source=module_id,
                                    target=tgt,
                                    kind=EdgeKind.IMPORTS,
                                    metadata=edge_meta,
                                )
                            )
                    elif not is_stdlib(top_name):
                        target_pkg = f"pkg:{top_name}"
                        if not graph.has_node(target_pkg):
                            graph.add_node(
                                Node(
                                    id=target_pkg,
                                    kind=NodeKind.PACKAGE,
                                    name=top_name,
                                    metadata={"type": "external"},
                                )
                            )
                        graph.add_edge(
                            Edge(
                                source=module_id,
                                target=target_pkg,
                                kind=EdgeKind.IMPORTS,
                                metadata=edge_meta,
                            )
                        )

        # Calls extraction
        for item in tree.body:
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
                                callee = None
                                if isinstance(subnode.func, ast.Name):
                                    callee = subnode.func.id
                                elif isinstance(subnode.func, ast.Attribute):
                                    callee = subnode.func.attr
                                if callee and callee in sym_map:
                                    target_sym = sym_map[callee]
                                    if target_sym != method_id:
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
                        callee = None
                        if isinstance(subnode.func, ast.Name):
                            callee = subnode.func.id
                        elif isinstance(subnode.func, ast.Attribute):
                            callee = subnode.func.attr
                        if callee and callee in sym_map:
                            target_sym = sym_map[callee]
                            if target_sym != func_id:
                                graph.add_edge(
                                    Edge(source=func_id, target=target_sym, kind=EdgeKind.CALLS)
                                )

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
