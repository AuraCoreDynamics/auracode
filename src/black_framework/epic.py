"""Cross-Project Epic Orchestrator Engine for BLACK Framework.

Coordinates multi-repository efforts, cross-project DAG compilation,
sync barrier enforcement, distributed wave execution, and multi-repo parity verification.
Zero required external dependencies (100% offline, air-gapped).
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.parity import scan_code_doc_parity
from black_framework.store import BlackStore, _atomic_write_text


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class CrossProjectDAG:
    """Directed Acyclic Graph compiler for cross-project effort dependencies and sync barriers."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self.dependencies: dict[str, set[str]] = defaultdict(set)
        self.dependents: dict[str, set[str]] = defaultdict(set)
        self.barriers: dict[str, dict[str, Any]] = {}

    def add_effort(
        self,
        effort_id: str,
        project_slug: str,
        title: str = "",
        dependency_order: int = 0,
        depends_on: list[str] | None = None,
        sync_barrier: str | None = None,
    ) -> None:
        """Register an effort node in the cross-project DAG."""
        self.nodes[effort_id] = {
            "effort_id": effort_id,
            "project_slug": project_slug,
            "title": title,
            "dependency_order": dependency_order,
            "sync_barrier": sync_barrier,
        }
        if depends_on:
            for dep in depends_on:
                self.add_dependency(from_effort=dep, to_effort=effort_id)
        if sync_barrier:
            self.barriers.setdefault(sync_barrier, {"name": sync_barrier, "efforts": set()})[
                "efforts"
            ].add(effort_id)

    def add_dependency(self, from_effort: str, to_effort: str) -> None:
        """Register a directed dependency: to_effort depends on from_effort."""
        self.dependencies[to_effort].add(from_effort)
        self.dependents[from_effort].add(to_effort)

    def detect_cycles(self) -> list[list[str]]:
        """Return list of cycles detected via Tarjan or DFS, or empty list if acyclic."""
        visited: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
        cycles: list[list[str]] = []
        path: list[str] = []

        def dfs(u: str) -> None:
            visited[u] = 1
            path.append(u)
            for v in self.dependents.get(u, set()):
                if visited.get(v, 0) == 1:
                    cycle_start = path.index(v)
                    cycles.append(list(path[cycle_start:] + [v]))
                elif visited.get(v, 0) == 0:
                    dfs(v)
            path.pop()
            visited[u] = 2

        for node in self.nodes:
            if visited.get(node, 0) == 0:
                dfs(node)

        return cycles

    def compute_waves(self) -> list[list[str]]:
        """Topological Kahn wave assignment for cross-project efforts."""
        cycles = self.detect_cycles()
        if cycles:
            raise ValueError(f"Cross-project dependency cycle detected: {cycles}")

        in_degree = {n: len(self.dependencies.get(n, set())) for n in self.nodes}
        queue = deque([n for n, deg in in_degree.items() if deg == 0])
        waves: list[list[str]] = []

        while queue:
            current_wave: list[str] = []
            for _ in range(len(queue)):
                u = queue.popleft()
                current_wave.append(u)
                for v in self.dependents.get(u, set()):
                    in_degree[v] -= 1
                    if in_degree[v] == 0:
                        queue.append(v)
            waves.append(sorted(current_wave))

        return waves

    def to_mermaid(self, title: str = "Cross-Project Epic DAG") -> str:
        """Render multi-repo effort DAG in Mermaid syntax."""
        lines = ["---", f"title: {title}", "---", "flowchart TD"]

        # Group efforts by project subgraphs
        by_proj: dict[str, list[str]] = defaultdict(list)
        for eff_id, data in self.nodes.items():
            by_proj[data["project_slug"]].append(eff_id)

        for proj, effs in sorted(by_proj.items()):
            lines.append(f'  subgraph sub_{proj} ["Project: {proj}"]')
            for eff in sorted(effs):
                d = self.nodes[eff]
                label = f"{eff}\\n{d.get('title', '')}"
                lines.append(f'    {eff}["{label}"]')
            lines.append("  end")

        # Add edges
        for to_eff, from_set in sorted(self.dependencies.items()):
            for from_eff in sorted(from_set):
                lines.append(f"  {from_eff} --> {to_eff}")

        # Add sync barriers
        for b_name, b_data in sorted(self.barriers.items()):
            b_id = f"barrier_{b_name}"
            lines.append(f"  {b_id}{{{{Barrier: {b_name}}}}}")
            for eff in sorted(b_data["efforts"]):
                lines.append(f"  {eff} -.-> {b_id}")

        return "\n".join(lines)


class EpicOrchestrator:
    """High-tier orchestrator managing cross-project epics and multi-repo consistency."""

    def __init__(self, store: BlackStore) -> None:
        self.store = store

    def compile_epic_manifest(
        self,
        epic_id: str,
        manifest_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate and compile an Epic manifest IR."""
        required = ["epic_id", "title", "efforts"]
        for r in required:
            if r not in manifest_data:
                raise ValueError(f"Missing required epic manifest field: {r}")

        dag = CrossProjectDAG()
        efforts = manifest_data.get("efforts", [])
        for eff in efforts:
            dag.add_effort(
                effort_id=eff["effort_id"],
                project_slug=eff["project_slug"],
                title=eff.get("title", ""),
                dependency_order=eff.get("dependency_order", 0),
                depends_on=eff.get("depends_on", []),
                sync_barrier=eff.get("sync_barrier"),
            )

        waves = dag.compute_waves()
        manifest_data["computed_waves"] = waves
        manifest_data["mermaid_dag"] = dag.to_mermaid(title=manifest_data.get("title", "Epic DAG"))
        manifest_data["compiled_at"] = _utc_now()

        # Update in database and filesystem
        epic = self.store.get_epic(epic_id)
        if epic:
            e_slug = epic["slug"]
            manifest_path = self.store.home / "epics" / e_slug / "manifest.json"
            _atomic_write_text(manifest_path, json.dumps(manifest_data, indent=2))
            with self.store._connect(write=True) as conn:
                conn.execute(
                    "UPDATE epics SET manifest_json = ?, updated_at = ? WHERE epic_id = ?",
                    (json.dumps(manifest_data), _utc_now(), epic["epic_id"]),
                )

        return manifest_data

    def scan_cross_project_parity(self, epic_id: str) -> dict[str, Any]:
        """Run code-vs-docs parity scan across all projects involved in the epic."""
        st = self.store.get_epic_status(epic_id)
        if not st or "efforts" not in st:
            return {"status": "error", "message": "Epic not found"}

        efforts = st["efforts"]
        project_slugs = sorted({e["project_slug"] for e in efforts})
        parity_reports: dict[str, Any] = {}
        total_disparities = 0

        with self.store._connect(write=False) as conn:
            for p_slug in project_slugs:
                p_row = conn.execute(
                    "SELECT repos_json FROM projects WHERE slug = ?", (p_slug,)
                ).fetchone()
                if not p_row:
                    continue
                repos = json.loads(p_row["repos_json"])
                for r in repos:
                    repo_path = Path(r)
                    if repo_path.is_dir():
                        report = scan_code_doc_parity(repo_path, black_home=self.store.home)
                        if p_slug not in parity_reports:
                            parity_reports[p_slug] = report
                        else:
                            existing_rep = parity_reports[p_slug]
                            by_repo = existing_rep.setdefault("repos", [existing_rep.copy()])
                            by_repo.append(report)
                            existing_rep["disparities_count"] = int(
                                existing_rep.get("disparities_count", 0)
                            ) + int(
                                report.get("disparities_count", report.get("disparity_count", 0))
                            )
                        total_disparities += int(
                            report.get("disparities_count", report.get("disparity_count", 0))
                        )

        passed = total_disparities == 0
        return {
            "epic_id": epic_id,
            "scanned_projects": project_slugs,
            "total_disparities": total_disparities,
            "passed": passed,
            "project_reports": parity_reports,
            "scanned_at": _utc_now(),
        }

    def generate_cross_project_handoff(
        self,
        epic_id: str,
        from_project: str,
        to_project: str,
        title: str,
        contracts: dict[str, Any],
    ) -> Path:
        """Synthesize a formal cross-project contract handoff artifact."""
        epic = self.store.get_epic(epic_id)
        if not epic:
            raise ValueError(f"Epic not found: {epic_id}")

        e_slug = epic["slug"]
        handoffs_dir = self.store.home / "epics" / e_slug / "handoffs"
        handoffs_dir.mkdir(parents=True, exist_ok=True)

        import re

        safe_from = re.sub(r"[^A-Za-z0-9._-]+", "_", from_project).strip("._-") or "from"
        safe_to = re.sub(r"[^A-Za-z0-9._-]+", "_", to_project).strip("._-") or "to"
        filename = f"handoff_{safe_from}_to_{safe_to}_{_utc_now()[:10]}.json"
        handoff_path = (handoffs_dir / filename).resolve()
        handoff_path.relative_to(handoffs_dir.resolve())

        payload = {
            "epic_id": epic["epic_id"],
            "title": title,
            "from_project": from_project,
            "to_project": to_project,
            "timestamp": _utc_now(),
            "contracts": contracts,
        }
        _atomic_write_text(handoff_path, json.dumps(payload, indent=2))
        return handoff_path

    def is_barrier_cleared(self, epic_id: str, barrier_name: str) -> bool:
        """Check if an epic sync barrier has been formally approved in epic_phase_gates."""
        with self.store._connect(write=False) as conn:
            row = conn.execute(
                """
                SELECT gate_id, status FROM epic_phase_gates
                WHERE epic_id = ? AND phase = ? AND status = 'APPROVED'
                """,
                (epic_id, barrier_name),
            ).fetchone()
            return row is not None

    def assert_effort_unblocked(self, epic_id: str, effort_id: str) -> None:
        """Raise RuntimeError if an effort is blocked by an unapproved sync barrier."""
        with self.store._connect(write=False) as conn:
            row = conn.execute(
                """
                SELECT sync_barrier FROM epic_efforts
                WHERE epic_id = ? AND effort_id = ?
                """,
                (epic_id, effort_id),
            ).fetchone()
            if not row or not row["sync_barrier"]:
                return
            barrier = row["sync_barrier"]
            if not self.is_barrier_cleared(epic_id, barrier):
                raise RuntimeError(
                    f"Effort '{effort_id}' is blocked by unapproved sync barrier '{barrier}' in epic '{epic_id}'."
                )
