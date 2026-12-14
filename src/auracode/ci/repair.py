"""Closed-loop autonomous repair engine delegating to ``auracode.black.repair_guard``."""

from __future__ import annotations

import subprocess
from pathlib import Path

from auracode.black.repair_guard import (
    BannedSuppressionError,
    OscillationDetectedError,
    RepairGuard,
)
from auracode.ci.diagnostics import DiagnosticExtractor


class RepairEngine(RepairGuard):
    """Orchestrates bounded, closed-loop code repair on isolated git worktrees."""

    def __init__(self, extractor: DiagnosticExtractor | None = None) -> None:
        super().__init__(extractor=extractor or DiagnosticExtractor())

    def create_isolated_worktree(
        self,
        repo_path: Path | str,
        commit_sha: str,
        worktree_dir: Path | str,
    ) -> str:
        """Create an isolated git worktree without modifying the working directory or branch.

        Refuses if branch already exists; NEVER uses -B force reset.
        """
        repo = Path(repo_path).resolve()
        worktree = Path(worktree_dir).resolve()
        short_sha = commit_sha[:8] if len(commit_sha) >= 8 else commit_sha

        attempt = 1
        branch_name = f"auracode/repair/{short_sha}-{attempt}"
        while self._branch_exists(repo, branch_name):
            attempt += 1
            branch_name = f"auracode/repair/{short_sha}-{attempt}"

        res = subprocess.run(
            ["git", "worktree", "add", "-b", branch_name, str(worktree), commit_sha],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to create isolated repair worktree: {res.stderr.strip()}")

        return branch_name

    def compute_commit_trailers(
        self,
        iteration: int,
        fencing_token: int,
        node_id: str,
        diagnostic: str = "",
        model: str = "auracode-repair-v1",
        prompt_sha256: str = "",
        attestation: str = "",
    ) -> str:
        """Construct conventional git trailers recording autonomous repair provenance (A4.6)."""
        trailers = [
            f"Repair-Diagnostic: {diagnostic or 'auto-repair'}",
            f"Model: {model}",
            f"Prompt-Sha256: {prompt_sha256}",
            f"Verified-By: {node_id}",
            f"Repair-Attestation: {attestation}",
            f"Aura-Repair-Iteration: {iteration}",
            f"Aura-Repair-Fencing-Token: {fencing_token}",
            f"Aura-Repair-Node: {node_id}",
        ]
        return "\n".join(trailers)


__all__ = [
    "BannedSuppressionError",
    "OscillationDetectedError",
    "RepairEngine",
]
