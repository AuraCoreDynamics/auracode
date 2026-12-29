"""Phase -1 deterministic repository reconnaissance (`seam_inventory.json`)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auracode.black.discovery import DiscoveryError, discover_catalog
from auracode.black.preflight_audit import EXCLUDED_DIRS, discover_test_files
from auracode.black.redteam_harness import TRANSPORT_MOCK_TOKENS
from auracode.black.store import BlackStore, _atomic_write_text


def _git_info(repo: Path, *, fetch_remote: bool = True) -> dict[str, Any]:
    if not (repo / ".git").exists():
        return {
            "is_git": False,
            "branch": None,
            "head_sha": None,
            "dirty": False,
            "dirty_count": 0,
            "upstream": None,
            "ahead_count": 0,
            "behind_count": 0,
            "behind_origin": False,
            "clean_and_synced": True,
        }

    def _run(args: list[str], timeout: int = 15) -> str:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            res = subprocess.run(
                args,
                cwd=str(repo),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creationflags,
                check=False,
            )
            return res.stdout.strip() if res.returncode == 0 else ""
        except (subprocess.SubprocessError, OSError):
            return ""

    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"]) or None
    head_sha = _run(["git", "rev-parse", "HEAD"]) or None
    status_out = _run(["git", "status", "--porcelain"])
    dirty_lines = [ln for ln in status_out.splitlines() if ln.strip()]

    if fetch_remote and _run(["git", "remote"]):
        _run(["git", "fetch", "--quiet"], timeout=20)

    upstream = _run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]) or None
    if not upstream and branch and branch != "HEAD":
        cand = f"origin/{branch}"
        if _run(["git", "rev-parse", "--verify", cand]):
            upstream = cand

    ahead_count = 0
    behind_count = 0
    if upstream:
        counts = _run(["git", "rev-list", "--left-right", "--count", f"HEAD...{upstream}"])
        parts = counts.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            ahead_count = int(parts[0])
            behind_count = int(parts[1])

    dirty = bool(dirty_lines)
    return {
        "is_git": True,
        "branch": branch,
        "head_sha": head_sha,
        "dirty": dirty,
        "dirty_count": len(dirty_lines),
        "upstream": upstream,
        "ahead_count": ahead_count,
        "behind_count": behind_count,
        "behind_origin": behind_count > 0,
        "clean_and_synced": (not dirty) and (behind_count == 0),
    }


def _scan_repo(repo_path: Path) -> dict[str, Any]:
    repo = repo_path.resolve()
    if not repo.exists():
        return {"path": str(repo), "exists": False}

    manifests: list[str] = []
    openapi_specs: list[str] = []
    storage_signals: set[str] = set()

    for p in sorted(repo.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(repo).parts
        if any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel_parts):
            continue
        rel = p.relative_to(repo).as_posix()
        if p.name in ("pyproject.toml", "package.json", "requirements.txt") or p.suffix.lower() in (
            ".csproj",
            ".slnx",
            ".sln",
        ):
            manifests.append(rel)
        if "openapi" in p.name.lower() and p.suffix.lower() == ".json":
            openapi_specs.append(rel)
        if p.suffix.lower() in (".py", ".cs", ".ts", ".js"):
            txt = p.read_text(encoding="utf-8", errors="ignore")
            low = txt.lower()
            if "sqlite3" in low:
                storage_signals.add("sqlite")
            if "lancedb" in low:
                storage_signals.add("lancedb")
            if "duckdb" in low:
                storage_signals.add("duckdb")
            if "journal_mode" in low and "wal" in low:
                storage_signals.add("sqlite-wal")

    test_files = discover_test_files(repo)
    mocked_unit_count = 0
    live_wire_count = 0
    for tf in test_files:
        rel = tf.relative_to(repo).as_posix().lower()
        txt = tf.read_text(encoding="utf-8", errors="ignore")
        has_mock = any(tok in txt for tok in TRANSPORT_MOCK_TOKENS)
        if (
            "conformance/" in rel
            or "adversarial/" in rel
            or tf.name.lower().startswith("test_live_")
        ):
            if not has_mock:
                live_wire_count += 1
            else:
                mocked_unit_count += 1
        elif has_mock:
            mocked_unit_count += 1

    return {
        "path": str(repo),
        "exists": True,
        "git": _git_info(repo),
        "build_manifests": manifests,
        "openapi_specs": openapi_specs,
        "storage_concurrency_signals": sorted(storage_signals),
        "test_inventory": {
            "total_test_files": len(test_files),
            "mocked_unit_files": mocked_unit_count,
            "live_wire_conformance_files": live_wire_count,
        },
    }


def build_seam_inventory(
    repo_paths: list[Path | str],
    *,
    effort_id: str | None = None,
    black_home: Path | str | None = None,
    discovery_endpoint: str | None = None,
) -> dict[str, Any]:
    """Generate deterministic Phase -1 seam_inventory.json across target repositories."""
    repos_report = [_scan_repo(Path(p)) for p in repo_paths]
    discovery_summary: dict[str, Any]
    try:
        discovery_summary = discover_catalog(endpoint=discovery_endpoint)
    except DiscoveryError as exc:
        discovery_summary = {"configured": True, "error": str(exc)}

    inventory: dict[str, Any] = {
        "schema_version": "2.4",
        "generated_at": datetime.now(UTC).isoformat(),
        "repos": repos_report,
        "discovery": discovery_summary,
    }

    if effort_id:
        store = BlackStore(black_home)
        with store._connect(write=True) as conn:
            eff = store._get_effort_row(conn, effort_id)
            out_path = Path(eff["effort_dir"]) / "seam_inventory.json"
            _atomic_write_text(out_path, json.dumps(inventory, indent=2))
            store._append_event(
                conn,
                effort_id,
                "phase_minus_1.seam_inventory",
                "orchestrator",
                {"repo_count": len(repos_report), "path": str(out_path)},
            )
        inventory["saved_to"] = str(out_path)

    return inventory
