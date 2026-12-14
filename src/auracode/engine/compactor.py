"""Signature-first structural context compactor backed by CodeGraphCache."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from auracode.black.graph import (
    ArchitectureGraph,
    CodeGraphCache,
    EdgeKind,
    Node,
    NodeKind,
    find_stale_docs_for_symbols,
    overlay_live_effort,
)
from auracode.models.fmoe import CompactedContextSlice, RouteBudgetProfile
from auracode.models.request import RetrievalMode, RetrievalPolicy
from auracode.routing.auraxlm_hook import AuraXlmRetrievalClient

log = structlog.get_logger()

HIGH_RISK_TAGS: frozenset[str] = frozenset({"async", "lock", "sql", "auth", "io", "ffi", "state"})

_TRAVERSE_EDGE_KINDS: frozenset[str] = frozenset(
    {
        EdgeKind.CALLS.value,
        EdgeKind.IMPORTS.value,
        EdgeKind.DOCUMENTS.value,
        EdgeKind.TESTS.value,
        EdgeKind.DEPENDS_ON.value,
        EdgeKind.DEFINES.value,
        EdgeKind.OWNED_BY_TG.value,
        EdgeKind.PRODUCES.value,
    }
)

_TRACEBACK_RE = re.compile(r'File "([^"]+)", line (\d+), in ([A-Za-z0-9_.<>]+)')
_DYNAMIC_CALL_NAMES: frozenset[str] = frozenset(
    {"getattr", "globals", "locals", "eval", "exec", "__import__", "import_module"}
)


class ContextCompactor:
    """Budget-aware, signature-first structural compactor over CodeGraphCache."""

    def __init__(
        self,
        cache: CodeGraphCache | None = None,
        *,
        project_root: Path | str | None = None,
        auraxlm_client: AuraXlmRetrievalClient | None = None,
    ) -> None:
        if cache is None:
            cache = CodeGraphCache(project_root or ".")
        self.cache = cache
        self.auraxlm_client = auraxlm_client
        self._memory_slices: dict[str, CompactedContextSlice] = {}

    def compact(
        self,
        budget: RouteBudgetProfile,
        *,
        prompt: str = "",
        diff_paths: Iterable[str | Path] = (),
        diff_text: str = "",
        traceback_text: str = "",
        traceback_paths: Iterable[str | Path] = (),
        traceback_symbols: Iterable[str] = (),
        explicit_files: Iterable[str | Path] = (),
        explicit_symbols: Iterable[str] = (),
        edit_symbols: Iterable[str] = (),
        max_hops: int = 2,
        store: Any = None,
        effort_id: str | None = None,
        retrieval_mode: RetrievalMode | str = RetrievalMode.AUTO,
        auraxlm_client: AuraXlmRetrievalClient | None = None,
        auto_update: bool = True,
    ) -> CompactedContextSlice:
        """Build a budget-aware CompactedContextSlice from CodeGraphCache."""
        if auto_update:
            self.cache.update()

        base_graph = self.cache.load_graph()
        graph = base_graph
        overlay_header = ""
        effort_overlay_sha = ""

        if store is not None and effort_id:
            try:
                graph = overlay_live_effort(base_graph, store, effort_id)
                overlay_header, effort_overlay_sha = self._format_effort_overlay(graph, effort_id)
            except KeyError:
                log.warning("compactor.unknown_effort", effort_id=effort_id)

        graph_sha = graph.compute_hash()
        norm_diff_paths = self._normalize_paths(diff_paths)
        norm_tb_paths, parsed_tb_syms, tb_lines_by_path = self._parse_traceback(
            traceback_text, traceback_paths, traceback_symbols
        )
        norm_explicit_files = self._normalize_paths(explicit_files)
        norm_explicit_syms = self._normalize_symbols(explicit_symbols)
        norm_edit_syms = self._normalize_symbols(edit_symbols)

        retrieval_str = (
            retrieval_mode.value
            if isinstance(retrieval_mode, RetrievalMode)
            else str(retrieval_mode)
        )
        client = auraxlm_client or self.auraxlm_client

        slice_key = self._compute_slice_key(
            diff_paths=norm_diff_paths,
            tb_paths=norm_tb_paths,
            tb_syms=sorted(parsed_tb_syms),
            explicit_files=norm_explicit_files,
            explicit_syms=sorted(norm_explicit_syms),
            edit_syms=sorted(norm_edit_syms),
            prompt=prompt,
            diff_text=diff_text,
            max_hops=max_hops,
            budget=budget,
            graph_sha=graph_sha,
            effort_overlay_sha=effort_overlay_sha,
            retrieval_mode=retrieval_str,
            auraxlm_endpoint=client.endpoint if client else None,
        )

        cached = self._get_cached_slice(slice_key, graph_sha)
        if cached is not None:
            return cached

        seed_paths = set(norm_diff_paths) | set(norm_tb_paths) | set(norm_explicit_files)
        seed_syms = set(norm_explicit_syms) | set(norm_edit_syms) | parsed_tb_syms

        hop_distances = self._traverse_seeds(
            graph=graph,
            seed_paths=seed_paths,
            seed_symbols=seed_syms,
            max_hops=max_hops,
        )
        in_degrees = self._compute_in_degrees(graph)

        ranked_symbols = self._rank_symbols(graph, hop_distances, in_degrees)
        doc_nodes = self._collect_linked_docs(graph, hop_distances, ranked_symbols)

        char_budget = self._compute_char_budget(budget)
        stable_prefix, volatile_tail, meta = self._assemble_sections(
            graph=graph,
            overlay_header=overlay_header,
            ranked_symbols=ranked_symbols,
            hop_distances=hop_distances,
            doc_nodes=doc_nodes,
            diff_paths=set(norm_diff_paths),
            edit_symbols=norm_edit_syms,
            tb_symbols=parsed_tb_syms,
            tb_paths=set(norm_tb_paths),
            tb_lines_by_path=tb_lines_by_path,
            compaction_bias=budget.compaction_bias,
            diff_text=diff_text,
            prompt=prompt,
            char_budget=char_budget,
        )

        degradations: list[str] = []
        if meta["truncated"] and retrieval_str in (
            RetrievalMode.AUTO.value,
            RetrievalMode.REQUIRED.value,
        ):
            active_client = client or AuraXlmRetrievalClient(endpoint=None)
            policy = RetrievalPolicy(mode=RetrievalMode(retrieval_str))
            _, notices = active_client.negotiate_retrieval(policy, stable_prefix)
            for notice in notices:
                degradations.append(f"{notice.capability}: {notice.reason}")

        combined = f"{stable_prefix}\n---\n{volatile_tail}"
        slice_sha = hashlib.sha256(combined.encode("utf-8")).hexdigest()
        total_chars = len(stable_prefix) + len(volatile_tail)
        est_tokens = max(1, total_chars // 4) if total_chars > 0 else 0

        result = CompactedContextSlice(
            stable_prefix=stable_prefix,
            volatile_tail=volatile_tail,
            focus_symbols=tuple(meta["focus_symbols"]),
            escalated_symbols=tuple(meta["escalated_symbols"]),
            included_files=tuple(meta["included_files"]),
            linked_docs=tuple(meta["linked_docs"]),
            estimated_tokens=est_tokens,
            compaction_bias=budget.compaction_bias,
            truncated=bool(meta["truncated"]),
            slice_sha256=slice_sha,
            degradations=tuple(degradations),
        )

        primary_file = (
            norm_diff_paths[0]
            if norm_diff_paths
            else (norm_explicit_files[0] if norm_explicit_files else "__compactor__")
        )
        self._store_cached_slice(slice_key, primary_file, graph_sha, result)
        return result

    def _normalize_paths(self, paths: Iterable[str | Path]) -> list[str]:
        normalized: list[str] = []
        for raw in paths:
            p = Path(raw)
            if p.is_absolute():
                try:
                    rel = p.resolve().relative_to(self.cache.project_root).as_posix()
                except ValueError:
                    rel = p.as_posix()
            else:
                rel = str(raw).replace("\\", "/").lstrip("./")
            if rel and rel not in normalized:
                normalized.append(rel)
        return normalized

    @staticmethod
    def _normalize_symbols(symbols: Iterable[str]) -> set[str]:
        norm: set[str] = set()
        for sym in symbols:
            clean = str(sym).strip()
            if not clean:
                continue
            norm.add(clean)
            norm.add(clean.removeprefix("sym:"))
        return norm

    def _parse_traceback(
        self,
        traceback_text: str,
        traceback_paths: Iterable[str | Path],
        traceback_symbols: Iterable[str],
    ) -> tuple[list[str], set[str], dict[str, set[int]]]:
        paths = self._normalize_paths(traceback_paths)
        syms = self._normalize_symbols(traceback_symbols)
        lines_by_path: dict[str, set[int]] = {}

        if traceback_text:
            for match in _TRACEBACK_RE.finditer(traceback_text):
                raw_file, raw_line, func_name = match.groups()
                norm_list = self._normalize_paths([raw_file])
                if norm_list:
                    rel = norm_list[0]
                    if rel not in paths:
                        paths.append(rel)
                    lines_by_path.setdefault(rel, set()).add(int(raw_line))
                if func_name and not func_name.startswith("<"):
                    syms.add(func_name)
                    syms.add(func_name.split(".")[-1])

        return paths, syms, lines_by_path

    @staticmethod
    def _symbol_matches(node: Node, candidates: set[str]) -> bool:
        if not candidates:
            return False
        sym_keys = {
            node.id,
            node.id.removeprefix("sym:"),
            node.name,
            node.name.split(".")[-1],
        }
        return bool(sym_keys & candidates)

    def _traverse_seeds(
        self,
        *,
        graph: ArchitectureGraph,
        seed_paths: set[str],
        seed_symbols: set[str],
        max_hops: int,
    ) -> dict[str, int]:
        seed_ids: set[str] = set()
        for node in graph.nodes():
            norm_node_path = node.path.replace("\\", "/") if node.path else ""
            if norm_node_path and norm_node_path in seed_paths:
                seed_ids.add(node.id)
            elif node.kind == NodeKind.SYMBOL and self._symbol_matches(node, seed_symbols):
                seed_ids.add(node.id)

        # Include symbols directly defined by seed files/modules/classes at hop 0.
        for sid in list(seed_ids):
            for nid in graph.find_reachable([sid], edge_kinds=[EdgeKind.DEFINES]):
                seed_ids.add(nid)

        if not seed_ids:
            # Fallback when no explicit seeds are given: seed all symbol/doc nodes at hop 0.
            return {
                n.id: 0 for n in graph.nodes() if n.kind in (NodeKind.SYMBOL, NodeKind.DOC_SECTION)
            }

        distances: dict[str, int] = {sid: 0 for sid in seed_ids}
        queue: deque[tuple[str, int]] = deque((sid, 0) for sid in sorted(seed_ids))

        while queue:
            curr, depth = queue.popleft()
            if depth >= max_hops:
                continue
            neighbors: list[str] = []
            for edge in graph.get_edges(source=curr):
                ek = edge.kind.value if isinstance(edge.kind, EdgeKind) else str(edge.kind)
                if ek in _TRAVERSE_EDGE_KINDS:
                    neighbors.append(edge.target)
            for edge in graph.get_edges(target=curr):
                ek = edge.kind.value if isinstance(edge.kind, EdgeKind) else str(edge.kind)
                if ek in _TRAVERSE_EDGE_KINDS:
                    neighbors.append(edge.source)

            for nxt in neighbors:
                if nxt not in distances:
                    distances[nxt] = depth + 1
                    queue.append((nxt, depth + 1))

        return distances

    @staticmethod
    def _compute_in_degrees(graph: ArchitectureGraph) -> dict[str, int]:
        in_degrees: dict[str, int] = {}
        for edge in graph.edges():
            in_degrees[edge.target] = in_degrees.get(edge.target, 0) + 1
        return in_degrees

    @staticmethod
    def _rank_symbols(
        graph: ArchitectureGraph,
        hop_distances: dict[str, int],
        in_degrees: dict[str, int],
    ) -> list[Node]:
        symbols: list[Node] = []
        for nid in hop_distances:
            node = graph.get_node(nid)
            if node is not None and node.kind == NodeKind.SYMBOL:
                symbols.append(node)
        symbols.sort(
            key=lambda n: (
                hop_distances.get(n.id, 999),
                -in_degrees.get(n.id, 0),
                n.id,
            )
        )
        return symbols

    @staticmethod
    def _collect_linked_docs(
        graph: ArchitectureGraph,
        hop_distances: dict[str, int],
        ranked_symbols: list[Node],
    ) -> list[Node]:
        doc_ids: set[str] = set()
        for nid, node in ((n.id, n) for n in graph.nodes(NodeKind.DOC_SECTION)):
            if nid in hop_distances:
                doc_ids.add(nid)
                continue
            for edge in graph.get_edges(source=nid, kind=EdgeKind.DOCUMENTS):
                if edge.target in hop_distances:
                    doc_ids.add(nid)
                    break

        stale_records = find_stale_docs_for_symbols(graph, [s.id for s in ranked_symbols])
        for rec in stale_records:
            doc_ids.add(str(rec["doc_id"]))

        docs = [graph.get_node(did) for did in doc_ids]
        valid_docs = [d for d in docs if d is not None]
        valid_docs.sort(
            key=lambda d: (
                hop_distances.get(d.id, 999),
                str(d.path),
                int(d.metadata.get("start_line") or 0),
                d.id,
            )
        )
        return valid_docs

    def _read_symbol_slice(self, node: Node) -> str:
        if not node.path:
            return ""
        abs_path = self.cache.project_root / node.path
        if not abs_path.is_file():
            return ""
        try:
            lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        start = int(node.metadata.get("start_line") or node.metadata.get("line") or 0)
        end = int(node.metadata.get("end_line") or start)
        if start < 1 or start > len(lines):
            return ""
        return "\n".join(lines[start - 1 : min(end, len(lines))])

    @staticmethod
    def _has_unresolved_dynamic_call(node: Node, source_slice: str) -> bool:
        if node.metadata.get("has_dynamic_call"):
            return True
        if "dynamic_call" in node.metadata.get("risk_tags", []):
            return True
        if not source_slice:
            return False
        try:
            tree = ast.parse(source_slice.lstrip())
        except SyntaxError:
            return any(f"{name}(" in source_slice for name in _DYNAMIC_CALL_NAMES)

        for sub in ast.walk(tree):
            if isinstance(sub, ast.Call):
                if isinstance(sub.func, ast.Name) and sub.func.id in _DYNAMIC_CALL_NAMES:
                    return True
                if isinstance(sub.func, ast.Attribute) and sub.func.attr == "import_module":
                    return True
                if isinstance(sub.func, ast.Subscript):
                    return True
        return False

    def _escalation_reason(
        self,
        *,
        node: Node,
        hop: int,
        diff_paths: set[str],
        edit_symbols: set[str],
        tb_symbols: set[str],
        tb_paths: set[str],
        tb_lines_by_path: dict[str, set[int]],
        compaction_bias: str,
        source_slice: str,
    ) -> str | None:
        norm_path = node.path.replace("\\", "/") if node.path else ""
        if self._symbol_matches(node, edit_symbols) or (norm_path and norm_path in diff_paths):
            return "edit_scope"

        if self._symbol_matches(node, tb_symbols):
            return "traceback"
        if norm_path and norm_path in tb_paths:
            tb_lines = tb_lines_by_path.get(norm_path, set())
            if not tb_lines:
                return "traceback"
            start = int(node.metadata.get("start_line") or 0)
            end = int(node.metadata.get("end_line") or start)
            if any(start <= ln <= end for ln in tb_lines):
                return "traceback"

        risk_tags = set(node.metadata.get("risk_tags", []))
        if hop <= 1 and (risk_tags & HIGH_RISK_TAGS):
            return f"risk:{','.join(sorted(risk_tags & HIGH_RISK_TAGS))}"

        if self._has_unresolved_dynamic_call(node, source_slice):
            return "dynamic_call"

        if compaction_bias == "mega_context":
            return "mega_context"

        return None

    @staticmethod
    def _compute_char_budget(budget: RouteBudgetProfile) -> int | None:
        if budget.unbounded:
            return None
        token_budget = budget.available_input_budget
        if budget.per_lane_input_budget > 0:
            token_budget = min(token_budget, budget.per_lane_input_budget)
        return max(0, token_budget * 4)

    def _assemble_sections(
        self,
        *,
        graph: ArchitectureGraph,
        overlay_header: str,
        ranked_symbols: list[Node],
        hop_distances: dict[str, int],
        doc_nodes: list[Node],
        diff_paths: set[str],
        edit_symbols: set[str],
        tb_symbols: set[str],
        tb_paths: set[str],
        tb_lines_by_path: dict[str, set[int]],
        compaction_bias: str,
        diff_text: str,
        prompt: str,
        char_budget: int | None,
    ) -> tuple[str, str, dict[str, Any]]:
        truncated = False
        included_files: list[str] = []
        included_file_set: set[str] = set()
        escalated_symbols: list[str] = []
        focus_symbols: list[str] = []
        linked_docs: list[str] = []

        # Reserve space for active diff + prompt in volatile_tail first.
        tail_fixed_parts: list[str] = []
        if diff_text.strip():
            tail_fixed_parts.append(f"[Active Diff]\n{diff_text.strip()}")
        if prompt.strip():
            tail_fixed_parts.append(f"[User Prompt]\n{prompt.strip()}")
        tail_fixed_len = sum(len(p) + 2 for p in tail_fixed_parts)

        prefix_parts: list[str] = []
        used_chars = tail_fixed_len
        if overlay_header:
            prefix_parts.append(overlay_header)
            used_chars += len(overlay_header) + 2

        # Group skeleton entries by file, preserving ranked order of first appearance.
        skeleton_by_file: dict[str, list[str]] = {}
        escalated_blocks: list[str] = []

        for node in ranked_symbols:
            sig = str(node.metadata.get("signature") or node.name)
            doc_sum = str(node.metadata.get("docstring_summary") or "").strip()
            skel_line = f"  {sig}" + (f"  # {doc_sum}" if doc_sum else "")
            file_key = node.path.replace("\\", "/") if node.path else "<virtual>"

            add_len = len(skel_line) + 1
            if file_key not in skeleton_by_file:
                add_len += len(file_key) + 2

            if char_budget is not None and used_chars + add_len > char_budget:
                truncated = True
                break

            skeleton_by_file.setdefault(file_key, []).append(skel_line)
            used_chars += add_len
            if file_key != "<virtual>" and file_key not in included_file_set:
                included_file_set.add(file_key)
                included_files.append(file_key)
            if len(focus_symbols) < 16:
                focus_symbols.append(node.id)

            source_slice = self._read_symbol_slice(node)
            reason = self._escalation_reason(
                node=node,
                hop=hop_distances.get(node.id, 999),
                diff_paths=diff_paths,
                edit_symbols=edit_symbols,
                tb_symbols=tb_symbols,
                tb_paths=tb_paths,
                tb_lines_by_path=tb_lines_by_path,
                compaction_bias=compaction_bias,
                source_slice=source_slice,
            )
            if reason and source_slice:
                start = node.metadata.get("start_line") or node.metadata.get("line") or 1
                end = node.metadata.get("end_line") or start
                block = f"# {file_key}:{start}-{end} ({node.id}) [{reason}]\n{source_slice}"
                if char_budget is not None and used_chars + len(block) + 2 > char_budget:
                    truncated = True
                else:
                    escalated_blocks.append(block)
                    escalated_symbols.append(node.id)
                    used_chars += len(block) + 2

        if skeleton_by_file:
            skel_lines = ["[Graph Skeleton]"]
            for fp, lines in skeleton_by_file.items():
                skel_lines.append(f"{fp}:")
                skel_lines.extend(lines)
            prefix_parts.append("\n".join(skel_lines))

        if doc_nodes:
            doc_lines: list[str] = ["[Linked Documentation Constraints]"]
            doc_added = False
            for doc in doc_nodes:
                d_path = doc.path.replace("\\", "/") if doc.path else ""
                start = doc.metadata.get("start_line") or 1
                end = doc.metadata.get("end_line") or start
                entry = f"- {d_path}:{start}-{end} {doc.name}"
                if char_budget is not None and used_chars + len(entry) + 1 > char_budget:
                    truncated = True
                    break
                doc_lines.append(entry)
                linked_docs.append(doc.id)
                used_chars += len(entry) + 1
                doc_added = True
            if doc_added:
                prefix_parts.append("\n".join(doc_lines))

        tail_parts: list[str] = []
        if escalated_blocks:
            tail_parts.append("[Escalated Symbols]\n" + "\n\n".join(escalated_blocks))
        tail_parts.extend(tail_fixed_parts)

        stable_prefix = "\n\n".join(prefix_parts)
        volatile_tail = "\n\n".join(tail_parts)

        return (
            stable_prefix,
            volatile_tail,
            {
                "focus_symbols": focus_symbols,
                "escalated_symbols": escalated_symbols,
                "included_files": included_files,
                "linked_docs": linked_docs,
                "truncated": truncated,
            },
        )

    @staticmethod
    def _format_effort_overlay(
        graph: ArchitectureGraph,
        effort_id: str,
    ) -> tuple[str, str]:
        tg_nodes = sorted(graph.nodes(NodeKind.TASK_GROUP), key=lambda n: n.id)
        lines = [f"[Live Effort Overlay: {effort_id}]"]
        fingerprint_items: list[dict[str, Any]] = []
        for tg in tg_nodes:
            status = tg.metadata.get("status", "UNKNOWN")
            wave = tg.metadata.get("wave", 0)
            globs = tg.metadata.get("write_globs", [])
            lines.append(f"- {tg.id} | wave={wave} | status={status} | globs={globs}")
            fingerprint_items.append(
                {
                    "id": tg.id,
                    "status": status,
                    "wave": wave,
                    "globs": globs,
                }
            )
        overlay_sha = hashlib.sha256(
            json.dumps(fingerprint_items, sort_keys=True).encode("utf-8")
        ).hexdigest()
        return "\n".join(lines), overlay_sha

    @staticmethod
    def _compute_slice_key(
        *,
        diff_paths: list[str],
        tb_paths: list[str],
        tb_syms: list[str],
        explicit_files: list[str],
        explicit_syms: list[str],
        edit_syms: list[str],
        prompt: str,
        diff_text: str,
        max_hops: int,
        budget: RouteBudgetProfile,
        graph_sha: str,
        effort_overlay_sha: str,
        retrieval_mode: str,
        auraxlm_endpoint: str | None,
    ) -> str:
        payload = {
            "seed_hashes": {
                "diff_paths": diff_paths,
                "tb_paths": tb_paths,
                "tb_syms": tb_syms,
                "explicit_files": explicit_files,
                "explicit_syms": explicit_syms,
                "edit_syms": edit_syms,
                "prompt_sha": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "diff_sha": hashlib.sha256(diff_text.encode("utf-8")).hexdigest(),
            },
            "max_hops": max_hops,
            "budget": {
                "available_input_budget": budget.available_input_budget,
                "per_lane_input_budget": budget.per_lane_input_budget,
                "unbounded": budget.unbounded,
            },
            "compaction_bias": budget.compaction_bias,
            "graph_sha": graph_sha,
            "effort_overlay_sha": effort_overlay_sha,
            "retrieval_mode": retrieval_mode,
            "auraxlm_endpoint": auraxlm_endpoint or "",
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _get_cached_slice(self, slice_key: str, graph_sha: str) -> CompactedContextSlice | None:
        if slice_key in self._memory_slices:
            return self._memory_slices[slice_key]
        try:
            with self.cache._connect(write=False) as conn:
                row = conn.execute(
                    "SELECT graph_sha, payload_json FROM code_graph_slices WHERE slice_key = ?",
                    (slice_key,),
                ).fetchone()
            if row is not None and str(row["graph_sha"]) == graph_sha:
                loaded = CompactedContextSlice.model_validate_json(str(row["payload_json"]))
                self._memory_slices[slice_key] = loaded
                return loaded
        except Exception:
            log.debug("compactor.slice_cache_read_error", exc_info=True)
        return None

    def _store_cached_slice(
        self,
        slice_key: str,
        file_path: str,
        graph_sha: str,
        result: CompactedContextSlice,
    ) -> None:
        self._memory_slices[slice_key] = result
        now = datetime.now(UTC).isoformat()
        try:
            with self.cache._connect(write=True) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO code_graph_slices
                        (slice_key, file_path, graph_sha, payload_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (slice_key, file_path, graph_sha, result.model_dump_json(), now),
                )
        except Exception:
            log.debug("compactor.slice_cache_write_error", exc_info=True)
