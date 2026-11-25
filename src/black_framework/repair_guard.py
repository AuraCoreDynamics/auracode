"""Closed-loop repair guardrails: patch hygiene, oscillation bounds, and worktree helpers."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from black_framework.diagnostics import DiagnosticExtractor

_BANNED_SUPPRESSION_PATTERNS = [
    "# noqa",
    "# ruff: noqa",
    "# pragma: no cover",
    "#pragma warning disable",
    "# pragma warning disable",
    "[suppressmessage",
    "<nowarn>",
    "<warningsnotaserrors>",
    "<treatwarningsaserrors>false",
    "# type: ignore",
    "# nosec",
    "#nullable disable",
    "# nullable disable",
    "@pytest.mark.skip",
    "@pytest.mark.xfail",
    "pytest.skip(",
    "pytest.mark.xfail",
    "@unittest.skip",
    "[fact(skip",
    "[theory(skip",
    "[ignore",
]

_RESTRICTED_PATH_PATTERNS = [
    ".github/workflows",
    ".gitlab-ci.yml",
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "directory.build.props",
    "directory.build.targets",
    "directory.packages.props",
    ".editorconfig",
    ".pre-commit-config.yaml",
    "setup.cfg",
    "tox.ini",
    "conftest.py",
    "global.json",
    ".csproj",
]


class BannedSuppressionError(Exception):
    """Raised when a repair patch tries to game verification via suppressions or config edits."""


class OscillationDetectedError(Exception):
    """Raised when a remediation loop repeats an earlier diagnostic fingerprint."""


class RepairGuard:
    """Enforces anti-gaming hygiene, convergence bounds, and isolated repair worktrees."""

    def __init__(self, extractor: DiagnosticExtractor | None = None) -> None:
        self.extractor = extractor or DiagnosticExtractor()

    def validate_patch_hygiene(self, patch_diff: str) -> None:
        """Inspect a unified diff for banned suppressions, structural hunks, or restricted edits."""
        lines = patch_diff.splitlines()

        for line in lines:
            lower = line.lower().strip()
            if (
                lower.startswith("rename from ")
                or lower.startswith("rename to ")
                or lower.startswith("deleted file mode ")
                or lower.startswith("git binary patch")
                or lower.startswith("old mode ")
                or lower.startswith("new mode ")
            ):
                raise BannedSuppressionError(
                    f"Patch rejected: structural hunk '{line.strip()}' is forbidden."
                )

        for line in lines:
            if line.startswith("+") and not line.startswith("+++"):
                line_lower = line[1:].lower()
                for pattern in _BANNED_SUPPRESSION_PATTERNS:
                    if pattern in line_lower:
                        raise BannedSuppressionError(
                            f"Patch rejected: introduces banned suppression token '{pattern}'"
                        )

        for line in lines:
            if line.startswith("+++ b/") or line.startswith("--- a/"):
                line_lower = line.lower()
                for restricted in _RESTRICTED_PATH_PATTERNS:
                    if restricted in line_lower:
                        raise BannedSuppressionError(
                            "Patch rejected: unauthorized modification of "
                            f"restricted path or CI workflow '{restricted}'"
                        )

    def run_deterministic_fixers(self, repo_path: Path | str) -> bool:
        """Run fast deterministic format/lint fixers and detect changes via git status."""
        repo = Path(repo_path).resolve()

        if shutil.which("ruff"):
            try:
                subprocess.run(
                    ["ruff", "check", "--fix", "."],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                subprocess.run(
                    ["ruff", "format", "."],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            except (subprocess.SubprocessError, OSError):
                pass

        if shutil.which("dotnet") and any(repo.glob("*.sln*")):
            try:
                subprocess.run(
                    ["dotnet", "format"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
            except (subprocess.SubprocessError, OSError):
                pass

        try:
            status_proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            return bool(status_proc.stdout.strip())
        except (subprocess.SubprocessError, OSError):
            return False

    def create_isolated_worktree(
        self,
        repo_path: Path | str,
        commit_sha: str,
        worktree_dir: Path | str,
    ) -> str:
        """Create an isolated git worktree on a fresh repair branch without force resets."""
        repo = Path(repo_path).resolve()
        worktree = Path(worktree_dir).resolve()
        short_sha = commit_sha[:8] if len(commit_sha) >= 8 else commit_sha

        attempt = 1
        branch_name = f"black/repair/{short_sha}-{attempt}"
        while self._branch_exists(repo, branch_name):
            attempt += 1
            branch_name = f"black/repair/{short_sha}-{attempt}"

        res = subprocess.run(
            ["git", "worktree", "add", "-b", branch_name, str(worktree), commit_sha],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to create isolated repair worktree: {res.stderr.strip()}")

        return branch_name

    def cleanup_worktree(
        self,
        repo_path: Path | str,
        worktree_dir: Path | str,
        delete_branch: bool = False,
        branch_name: str | None = None,
    ) -> None:
        """Remove an isolated repair worktree and optionally delete its temporary branch."""
        repo = Path(repo_path).resolve()
        worktree = Path(worktree_dir).resolve()

        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree)],
            cwd=repo,
            capture_output=True,
            timeout=30,
            check=False,
        )

        if delete_branch and branch_name:
            subprocess.run(
                ["git", "branch", "-D", branch_name],
                cwd=repo,
                capture_output=True,
                timeout=15,
                check=False,
            )

    @staticmethod
    def _branch_exists(repo: Path, branch_name: str) -> bool:
        res = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch_name}"],
            cwd=repo,
            capture_output=True,
            timeout=15,
            check=False,
        )
        return res.returncode == 0

    @staticmethod
    def compute_commit_trailers(
        iteration: int,
        node_id: str,
        diagnostic: str = "",
        model: str = "",
        prompt_sha256: str = "",
        attestation: str = "",
    ) -> str:
        """Construct git commit trailers recording autonomous repair provenance."""
        trailers = [
            f"Repair-Diagnostic: {diagnostic or 'auto-repair'}",
            f"Model: {model or 'unspecified'}",
            f"Prompt-Sha256: {prompt_sha256}",
            f"Verified-By: {node_id}",
            f"Repair-Attestation: {attestation}",
            f"Black-Repair-Iteration: {iteration}",
        ]
        return "\n".join(trailers)

    @staticmethod
    def verify_bounds(
        iteration: int,
        current_fingerprint: str,
        current_count: int,
        fingerprint_history: list[str],
        count_history: list[int],
        max_iterations: int = 3,
    ) -> None:
        """Enforce max iteration cap, monotonic error-count reduction, and oscillation guard."""
        if iteration > max_iterations:
            raise ValueError(
                f"Repair loop aborted: exceeded max iteration limit ({max_iterations})"
            )

        if current_fingerprint in fingerprint_history:
            raise OscillationDetectedError(
                f"Repair loop aborted: oscillation detected to state '{current_fingerprint}'"
            )

        if count_history and current_count >= count_history[-1]:
            raise ValueError(
                "Repair loop aborted: diagnostic count did not decrease "
                f"({current_count} >= {count_history[-1]})"
            )
