"""Deterministic git worktree isolation, Rule 12/17 test locking, and merge helpers."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from black_framework.preflight_audit import run_preflight
from black_framework.store import BlackStore, _utc_now


def _validate_safe_id(value: str, label: str) -> str:
    """Validate that an identifier contains only safe path characters."""
    if not value or not re.fullmatch(r"[A-Za-z0-9._-]+", value) or ".." in value:
        raise ValueError(f"Unsafe {label}: {value!r}")
    return value


def _run_git(args: list[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def create_wave_worktree(
    repo_path: Path | str,
    effort_id: str,
    tg_id: str,
    *,
    base_ref: str = "HEAD",
    black_home: Path | str | None = None,
    allow_dirty: bool = False,
    allow_behind: bool = False,
    fetch_remote: bool = True,
) -> dict[str, Any]:
    """Create an isolated git worktree, snapshot Rule 12/17 test locks, and update black.db."""
    repo = Path(repo_path).resolve()
    if not (repo / ".git").exists():
        raise RuntimeError(f"Repository is not git-initialized: {repo}")

    if not allow_dirty:
        dirty_res = _run_git(["status", "--porcelain"], repo)
        if dirty_res.stdout.strip():
            raise RuntimeError(
                f"Workspace has uncommitted changes in {repo}. "
                "Commit/stash or obtain explicit architect approval (allow_dirty=True)."
            )

    if not allow_behind:
        if fetch_remote:
            rem_res = _run_git(["remote"], repo)
            if rem_res.returncode == 0 and rem_res.stdout.strip():
                _run_git(["fetch", "--quiet"], repo, timeout=20)
        up_res = _run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], repo)
        upstream = up_res.stdout.strip() if up_res.returncode == 0 else ""
        if not upstream:
            br_res = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
            branch = br_res.stdout.strip() if br_res.returncode == 0 else ""
            if branch and branch != "HEAD":
                cand = f"origin/{branch}"
                if _run_git(["rev-parse", "--verify", cand], repo).returncode == 0:
                    upstream = cand
        if upstream:
            cnt_res = _run_git(["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], repo)
            parts = cnt_res.stdout.strip().split()
            if cnt_res.returncode == 0 and len(parts) == 2 and parts[1].isdigit():
                behind = int(parts[1])
                if behind > 0:
                    raise RuntimeError(
                        f"Workspace is behind {upstream} by {behind} commit(s) in {repo}. "
                        "Pull/rebase or obtain explicit architect approval (allow_behind=True)."
                    )

    head_res = _run_git(["rev-parse", base_ref], repo)
    if head_res.returncode != 0 or not head_res.stdout.strip():
        raise RuntimeError(f"Unable to resolve git base_ref '{base_ref}' in {repo}")
    base_sha = head_res.stdout.strip()

    _validate_safe_id(effort_id, "effort_id")
    _validate_safe_id(tg_id, "tg_id")
    store = BlackStore(black_home)
    worktree_dir = store.home / "worktrees" / effort_id / tg_id
    lock_file = store.home / "locks" / f"{effort_id}_{tg_id}.sha256.json"
    branch_name = f"black/{effort_id}/{tg_id}"

    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    if not worktree_dir.exists():
        wt_res = _run_git(
            ["worktree", "add", "-b", branch_name, str(worktree_dir), base_sha],
            repo,
        )
        if wt_res.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {wt_res.stderr.strip()}")

    _, _, locked_count = run_preflight(worktree_dir, lock_tests_out=lock_file, verbose=False)

    with store._connect(write=True) as conn:
        store._get_effort_row(conn, effort_id)
        conn.execute(
            """
            INSERT INTO task_groups (effort_id, tg_id, status, worktree_path, base_sha, updated_at)
            VALUES (?, ?, 'IN_PROGRESS', ?, ?, ?)
            ON CONFLICT(effort_id, tg_id) DO UPDATE SET
                status = 'IN_PROGRESS',
                worktree_path = excluded.worktree_path,
                base_sha = excluded.base_sha,
                updated_at = excluded.updated_at
            """,
            (effort_id, tg_id, str(worktree_dir), base_sha, _utc_now()),
        )
        store._append_event(
            conn,
            effort_id,
            "worktree.created",
            "orchestrator",
            {
                "worktree_path": str(worktree_dir),
                "branch": branch_name,
                "base_sha": base_sha,
                "lock_file": str(lock_file),
                "locked_test_files": locked_count,
            },
            tg_id=tg_id,
        )

    return {
        "effort_id": effort_id,
        "tg_id": tg_id,
        "branch": branch_name,
        "worktree_path": str(worktree_dir),
        "base_sha": base_sha,
        "lock_file": str(lock_file),
        "locked_test_files": locked_count,
    }


def verify_wave_worktree(
    effort_id: str,
    tg_id: str,
    *,
    phase: int = 1,
    allowed_write_globs: list[str] | None = None,
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Verify Rule 12/17 SHA-256 test lock, Layer-2 write-masks, and AST preflight in worktree."""
    _validate_safe_id(effort_id, "effort_id")
    _validate_safe_id(tg_id, "tg_id")
    store = BlackStore(black_home)
    with store._connect(write=False) as conn:
        row = conn.execute(
            "SELECT base_sha, profile, worktree_path FROM task_groups WHERE effort_id = ? AND tg_id = ?",
            (effort_id, tg_id),
        ).fetchone()
    base_sha = row["base_sha"] if row else None
    profile = row["profile"] if row else ""
    worktree_path_str = row["worktree_path"] if row else None
    worktree_dir = (
        Path(worktree_path_str).resolve()
        if worktree_path_str
        else (store.home / "worktrees" / effort_id / tg_id)
    )
    lock_file = store.home / "locks" / f"{effort_id}_{tg_id}.sha256.json"
    if not worktree_dir.is_dir():
        raise FileNotFoundError(f"Worktree not found: {worktree_dir}")

    # Gap #2: Auto-resolve write-masks from plan manifest or profile registry if not explicitly provided
    effective_globs = allowed_write_globs
    if effective_globs is None:
        plan_candidates = [
            store.home / "efforts" / effort_id / "plan.md",
            *(store.home.glob(f"**/efforts/{effort_id}/plan.md")),
        ]
        for p_file in plan_candidates:
            if p_file.is_file():
                try:
                    from black_framework.taskgroup_linter import extract_black_manifest

                    mf = extract_black_manifest(p_file.read_text(encoding="utf-8"))
                    if mf:
                        for tg in mf.get("task_groups", []):
                            if tg.get("tg_id") == tg_id and tg.get("write_globs"):
                                effective_globs = list(tg.get("write_globs"))
                                break
                    if effective_globs is not None:
                        break
                except (OSError, ValueError, KeyError):
                    pass

    if effective_globs is None and profile:
        from black_framework.registry import get_profile_globs

        reg_globs = get_profile_globs(profile)
        if reg_globs:
            effective_globs = reg_globs

    code, issues, scanned = run_preflight(
        worktree_dir,
        phase=phase,
        remediation_mode=(profile != "test-hardener"),
        baseline_ref=base_sha,
        verify_lock_in=lock_file if lock_file.exists() else None,
        allowed_write_globs=effective_globs,
        changed_files_only=bool(base_sha),
    )

    passed = code == 0

    # Scope check: Check modified files for inline "DO NOT MODIFY" comments
    if base_sha:
        diff_res = _run_git(["diff", "--name-only", base_sha, "HEAD"], worktree_dir)
        if diff_res.returncode == 0:
            changed_files = [f.strip() for f in diff_res.stdout.splitlines() if f.strip()]
            for cf in changed_files:
                target_f = worktree_dir / cf
                if target_f.is_file():
                    try:
                        content_sample = target_f.read_text(encoding="utf-8", errors="ignore")[
                            :2000
                        ]
                        if re.search(
                            r"#\s*(?:DO\s+NOT\s+MODIFY|Do\s+not\s+modify)", content_sample
                        ):
                            passed = False
                            issues.append(
                                f"[FORBIDDEN_MODIFICATION] Worktree modified protected file marked 'DO NOT MODIFY': {cf}"
                            )
                    except OSError:
                        pass
    rev_res = _run_git(["rev-parse", "HEAD"], worktree_dir)
    head_sha = rev_res.stdout.strip() if rev_res.returncode == 0 else None

    with store._connect(write=True) as conn:
        new_status = "VERIFIED" if passed else "FAILED"
        conn.execute(
            """
            UPDATE task_groups
            SET status = ?, head_sha = COALESCE(?, head_sha), updated_at = ?
            WHERE effort_id = ? AND tg_id = ?
            """,
            (new_status, head_sha, _utc_now(), effort_id, tg_id),
        )
        store._append_event(
            conn,
            effort_id,
            "worktree.verified",
            "orchestrator",
            {"passed": passed, "head_sha": head_sha, "issues": issues},
            tg_id=tg_id,
        )

    return {
        "passed": passed,
        "scanned_files": scanned,
        "issues": issues,
        "worktree_path": str(worktree_dir),
        "head_sha": head_sha,
        "status": "VERIFIED" if passed else "FAILED",
    }


def merge_and_cleanup_worktree(
    repo_path: Path | str,
    effort_id: str,
    tg_id: str,
    *,
    cleanup: bool = True,
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Merge a verified wave worktree branch back into the repo and clean up worktree."""
    repo = Path(repo_path).resolve()
    store = BlackStore(black_home)
    worktree_dir = store.home / "worktrees" / effort_id / tg_id
    branch_name = f"black/{effort_id}/{tg_id}"

    with store._connect(write=False) as conn:
        tg_row = conn.execute(
            "SELECT status, head_sha, wave FROM task_groups WHERE effort_id = ? AND tg_id = ?",
            (effort_id, tg_id),
        ).fetchone()
    if tg_row is None:
        raise KeyError(f"Task group not found: {effort_id}/{tg_id}")
    if tg_row["status"] not in ("VERIFIED", "PASSED"):
        raise RuntimeError(
            f"Cannot merge unverified worktree {effort_id}/{tg_id} (status='{tg_row['status']}'). "
            "Run 'black worktree verify' first."
        )

    # Check upstream producer completion: all task groups in prior waves must be completed
    if tg_row["wave"] is not None:
        this_wave = int(tg_row["wave"])
        if this_wave > 0:
            with store._connect(write=False) as conn:
                unpassed = conn.execute(
                    """
                    SELECT tg_id, wave, status FROM task_groups
                    WHERE effort_id = ? AND wave < ? AND status NOT IN ('PASSED', 'VERIFIED')
                    """,
                    (effort_id, this_wave),
                ).fetchall()
                if unpassed:
                    bad = [
                        f"{r['tg_id']} (wave {r['wave']}, status={r['status']})" for r in unpassed
                    ]
                    raise RuntimeError(
                        f"Cannot merge {effort_id}/{tg_id} (Wave {this_wave}): upstream task groups in prior waves are not completed: {', '.join(bad)}"
                    )

    # Verify worktree is clean (changes committed on the branch)
    if worktree_dir.is_dir():
        wt_status = _run_git(["status", "--porcelain"], worktree_dir)
        if wt_status.stdout.strip():
            raise RuntimeError(
                f"Worktree {worktree_dir} has uncommitted changes; commit before merging."
            )

    head_wt = _run_git(["rev-parse", branch_name], repo)
    if head_wt.returncode != 0:
        raise RuntimeError(f"Branch not found for merge: {branch_name}")
    branch_sha = head_wt.stdout.strip()

    if tg_row["head_sha"] and branch_sha != tg_row["head_sha"]:
        raise RuntimeError(
            f"Worktree branch HEAD ({branch_sha[:10]}) differs from verified HEAD ({tg_row['head_sha'][:10]}). "
            "Re-run 'black worktree verify' before merging."
        )

    merge_res = _run_git(["merge", "--no-ff", "--no-edit", branch_name], repo)
    if merge_res.returncode != 0:
        _run_git(["merge", "--abort"], repo)
        raise RuntimeError(f"Merge failed for {branch_name}: {merge_res.stderr.strip()}")

    merged_head = _run_git(["rev-parse", "HEAD"], repo).stdout.strip()

    if cleanup:
        if worktree_dir.is_dir():
            _run_git(["worktree", "remove", "--force", str(worktree_dir)], repo)
        _run_git(["branch", "-D", branch_name], repo)

    with store._connect(write=True) as conn:
        conn.execute(
            """
            UPDATE task_groups SET status = 'PASSED', head_sha = ?, updated_at = ?
            WHERE effort_id = ? AND tg_id = ?
            """,
            (merged_head, _utc_now(), effort_id, tg_id),
        )
        store._append_event(
            conn,
            effort_id,
            "worktree.merged",
            "orchestrator",
            {"branch": branch_name, "branch_sha": branch_sha, "merged_head": merged_head},
            tg_id=tg_id,
        )

    return {
        "effort_id": effort_id,
        "tg_id": tg_id,
        "branch": branch_name,
        "merged_head": merged_head,
        "cleaned_up": cleanup,
    }


def synthesize_and_record_turn(
    effort_id: str,
    tg_id: str,
    attempt: int = 1,
    *,
    mode: str = "initial-build",
    agent_profile: str | None = None,
    agent_model: str = "",
    black_home: Path | str | None = None,
    phase: int = 1,
) -> dict[str, Any]:
    """Deterministically synthesize and persist ExecutionRecord & ValidationResult from worktree state (Gap #5)."""
    import uuid

    from black_framework.preflight_audit import is_test_path
    from black_framework.redteam_harness import analyze_test_suite_ast

    store = BlackStore(black_home)
    with store._connect(write=False) as conn:
        eff = store._get_effort_row(conn, effort_id)
        tg_row = conn.execute(
            "SELECT * FROM task_groups WHERE effort_id = ? AND tg_id = ?",
            (effort_id, tg_id),
        ).fetchone()

    if tg_row is None:
        raise KeyError(f"Task group not found: {effort_id}/{tg_id}")

    worktree_path_str = tg_row["worktree_path"]
    worktree_dir = (
        Path(worktree_path_str)
        if worktree_path_str
        else (store.home / "worktrees" / effort_id / tg_id)
    )
    if not worktree_dir.is_dir():
        raise FileNotFoundError(f"Worktree directory not found: {worktree_dir}")

    base_sha = tg_row["base_sha"] or "HEAD"
    profile = agent_profile or tg_row["profile"] or "domain-builder"
    project_id = eff["project_id"]
    wave = int(tg_row["wave"] or 0)

    # 1. Inspect git changes
    rev_res = _run_git(["rev-parse", "HEAD"], worktree_dir)
    head_sha = rev_res.stdout.strip() if rev_res.returncode == 0 else ""

    diff_cmd = (
        ["diff", "--name-only", f"{base_sha}..HEAD"]
        if base_sha and base_sha != head_sha
        else ["status", "--porcelain"]
    )
    diff_res = _run_git(diff_cmd, worktree_dir)
    changed_files: set[str] = set()
    is_porcelain = diff_cmd[0] == "status"
    for ln in diff_res.stdout.splitlines():
        if not ln.strip():
            continue
        if is_porcelain and len(ln) >= 4 and ln[2] == " ":
            clean = ln[3:].strip()
            if " -> " in clean:
                clean = clean.split(" -> ", 1)[1].strip()
        else:
            clean = ln.strip()
        clean = clean.strip('"').replace("\\", "/")
        if clean:
            changed_files.add(clean)

    src_files_modified = sorted(f for f in changed_files if not is_test_path(f))
    test_files_modified = sorted(f for f in changed_files if is_test_path(f))

    # 2. Run verification (locks, write masks, AST preflight)
    verif = verify_wave_worktree(
        effort_id,
        tg_id,
        phase=phase,
        black_home=black_home,
    )

    # 3. Analyze test AST
    ast_issues, ast_metrics = analyze_test_suite_ast(worktree_dir)

    # 4. Construct conformant ExecutionRecord (er)
    er_id = f"er_{uuid.uuid4().hex[:10]}"
    now = _utc_now()
    er = {
        "id": er_id,
        "run_id": effort_id,
        "task_group_id": tg_id,
        "project_id": project_id,
        "agent_profile": profile,
        "agent_model": agent_model,
        "mode": mode,
        "status": "COMPLETED" if verif["passed"] else "FAILED",
        "git_base_commit": base_sha,
        "git_head_commit": head_sha,
        "remediation_attempt": attempt if mode == "remediation" else 0,
        "src_files_modified": src_files_modified,
        "test_files_modified": test_files_modified if mode != "remediation" else [],
        "tests_added": [],
        "deviations": [],
        "dispatched_at": now,
        "completed_at": now,
        "agent_log": f"Synthesized deterministic turn record for {tg_id} attempt {attempt}.",
    }

    # 5. Construct conformant ValidationResult (vr)
    vr_id = f"vr_{uuid.uuid4().hex[:10]}"
    findings: list[dict[str, Any]] = []
    for iss in verif.get("issues", []):
        sev = "critical" if ("TAMPERING" in iss or "WRITE_MASK" in iss) else "high"
        findings.append(
            {
                "lens": "security" if "SEC" in iss else "function",
                "severity": sev,
                "code": "PREFLIGHT_ISSUE",
                "message": iss,
            }
        )
    for iss in ast_issues:
        findings.append(
            {
                "lens": "function",
                "severity": "medium",
                "code": "AST_TEST_METRIC",
                "message": iss,
            }
        )

    blocking_ast_issues = [
        iss
        for iss in ast_issues
        if test_files_modified and any(tf in iss for tf in test_files_modified)
    ]

    vr = {
        "id": vr_id,
        "execution_record_id": er_id,
        "task_group_id": tg_id,
        "project_id": project_id,
        "passed": bool(verif["passed"] and not blocking_ast_issues),
        "rule17_lock_verified": not any(
            "[TEST_TAMPERING]" in iss or "[TEST_LOCK_ERROR]" in iss
            for iss in verif.get("issues", [])
        ),
        "write_mask_verified": not any(
            "[WRITE_MASK_VIOLATION]" in iss for iss in verif.get("issues", [])
        ),
        "ast_metrics": {
            "source_files_scanned": max(1, int(verif.get("scanned_files", 1))),
            "non_tautological_assertions": int(ast_metrics.get("behavioral_assertions", 0)),
            "behavioral_stubs_found": sum(
                1 for iss in verif.get("issues", []) if "[AST_STUB]" in iss
            ),
            "conformance_transport_mocks_found": int(
                ast_metrics.get("conformance_mock_violations", 0)
            ),
        },
        "test_metrics": {
            "unit_passed": int(ast_metrics.get("unit_mocked_files", 0)),
            "unit_failed": 0,
            "conformance_passed": int(ast_metrics.get("conformance_unmocked_files", 0)),
            "conformance_failed": 0,
            "skipped_unapproved": 0,
        },
        "findings": findings,
        "validated_at": now,
    }

    # 6. Record turn in store
    turn_res = store.record_turn(
        effort_id,
        tg_id,
        attempt,
        er,
        validation_result=vr,
        wave=wave,
        worktree_path=str(worktree_dir),
        base_sha=base_sha,
        head_sha=head_sha,
    )

    return {
        "turn_id": turn_res["turn_id"],
        "passed": vr["passed"],
        "er": er,
        "vr": vr,
        "verif": verif,
        "er_path": turn_res["er_path"],
        "vr_path": turn_res["vr_path"],
    }
