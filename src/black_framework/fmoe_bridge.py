"""Deterministic FMoE Routing, Git Preflight/Conflict/Commit & Bounded Remediation Bridge (v1.1).

Pure Python stdlib implementation providing 100% functional parity between
external harnesses invoking `black <subcommand> --json` and native AuraCode subsystems.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import shlex
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.preflight_audit import (
    EXCLUDED_DIRS,
    check_test_immutability,
    is_test_path,
    run_preflight,
)
from black_framework.repair_guard import BannedSuppressionError, RepairGuard
from black_framework.store import BlackStore
from black_framework.validators import validate_against_schema

logger = logging.getLogger(__name__)

_CONFLICT_START_RE = re.compile(r"^<{7}\s*(.*)$")
_CONFLICT_BASE_RE = re.compile(r"^\|{7}\s*(.*)$")
_CONFLICT_MID_RE = re.compile(r"^={7}$")
_CONFLICT_END_RE = re.compile(r"^>{7}\s*(.*)$")

INTENT_ROLE_TABLE: dict[str, str] = {
    "generate_code": "coder",
    "edit_code": "coder",
    "complete_code": "coder",
    "explain_code": "reasoning",
    "review": "reasoning",
    "chat": "reasoning",
    "plan": "reasoning",
    "refactor": "coder",
    "review_diff": "reasoning",
    "security_review": "reasoning",
    "generate_tests": "coder",
    "cross_file_edit": "coder",
    "architecture_trace": "reasoning",
    "ops_triage": "reasoning",
    "remediate": "coder",
}

INTENT_CAPABILITY_TABLE: dict[str, list[str]] = {
    "generate_code": ["code_generation"],
    "edit_code": ["code_generation", "diff_aware"],
    "complete_code": ["code_completion", "low_latency"],
    "explain_code": ["reasoning", "context_analysis"],
    "review": ["reasoning", "security_analysis"],
    "chat": ["reasoning"],
    "plan": ["reasoning", "architecture"],
    "refactor": ["code_generation", "diff_aware", "cross_file"],
    "review_diff": ["reasoning", "diff_aware"],
    "security_review": ["reasoning", "security_analysis"],
    "generate_tests": ["code_generation", "test_aware"],
    "cross_file_edit": ["code_generation", "cross_file"],
    "architecture_trace": ["reasoning", "architecture", "cross_file"],
    "ops_triage": ["reasoning", "context_analysis", "diagnostics"],
    "remediate": ["code_generation", "diff_aware", "test_aware"],
}

_COMPLEXITY_DEFAULT_SCORES: dict[str, int] = {
    "low": 25,
    "medium": 50,
    "high": 75,
    "critical": 95,
}

_PROMPT_INTENT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"\b(triage|incident|ci\s+fail|pipeline\s+fail|outage|alert|diagnos)\w*\b", re.I
        ),
        "ops_triage",
    ),
    (
        re.compile(r"\b(remediat|self-heal|fix\s+failing|repair\s+test|regression)\w*\b", re.I),
        "remediate",
    ),
    (
        re.compile(
            r"\b(security\s+review|vulnerability|cve|exploit|xss|injection|audit\s+sec)\w*\b", re.I
        ),
        "security_review",
    ),
    (
        re.compile(r"\b(review\s+diff|pr\s+diff|pull\s+request\s+diff|staged\s+diff)\b", re.I),
        "review_diff",
    ),
    (
        re.compile(
            r"\b(architecture\s+trace|dependency\s+graph|call\s+graph|trace\s+architecture)\b", re.I
        ),
        "architecture_trace",
    ),
    (re.compile(r"\b(plan|roadmap|decompose|design\s+doc|charter)\b", re.I), "plan"),
    (
        re.compile(r"\b(unit\s+test|pytest|test\s+suite|generate\s+test|coverage)\w*\b", re.I),
        "generate_tests",
    ),
    (re.compile(r"\b(refactor|restructure|extract\s+method|decouple)\w*\b", re.I), "refactor"),
    (re.compile(r"\b(across\s+files|multi-file|cross-file|rewire)\b", re.I), "cross_file_edit"),
    (re.compile(r"\b(review|critique|inspect\s+code)\b", re.I), "review"),
    (re.compile(r"\b(explain|walk\s+through|what\s+does|how\s+does)\b", re.I), "explain_code"),
    (re.compile(r"\b(complete|autocomplete|inline\s+completion)\b", re.I), "complete_code"),
    (re.compile(r"\b(edit|modify|update|patch|fix)\b", re.I), "edit_code"),
]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _run_git_cmd(args: list[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _classify_prompt_heuristic(prompt: str) -> str:
    text = prompt.strip()
    if not text:
        return "generate_code"
    for pattern, intent in _PROMPT_INTENT_PATTERNS:
        if pattern.search(text):
            return intent
    return "generate_code"


def map_black_scoring_to_policy(
    scoring_data: dict[str, Any],
    tg_id: str | None = None,
    sovereignty: str = "auto",
) -> dict[str, Any]:
    """Deterministically map a BLACK scoring.json payload + optional TG ID to FMoE policy."""
    groups = scoring_data.get("per_task_group") or scoring_data.get("task_groups") or []
    tg_entry: dict[str, Any] = {}
    resolved_tg_id = tg_id

    if isinstance(groups, list) and groups:
        if tg_id:
            for item in groups:
                if isinstance(item, dict) and (
                    item.get("group_id") == tg_id or item.get("tg_id") == tg_id
                ):
                    tg_entry = item
                    break
        if not tg_entry and tg_id is None and isinstance(groups[0], dict):
            tg_entry = groups[0]
            resolved_tg_id = str(tg_entry.get("group_id") or tg_entry.get("tg_id") or "")

    complexity = str(
        tg_entry.get("complexity") or scoring_data.get("overall_complexity") or "medium"
    ).lower()
    if complexity not in _COMPLEXITY_DEFAULT_SCORES:
        complexity = "medium"

    raw_score = tg_entry.get("score", scoring_data.get("score"))
    score = (
        int(raw_score)
        if isinstance(raw_score, int | float)
        else _COMPLEXITY_DEFAULT_SCORES[complexity]
    )
    if score >= 85 and "complexity" not in tg_entry and "overall_complexity" not in scoring_data:
        complexity = "critical"
    elif score >= 70 and "complexity" not in tg_entry and "overall_complexity" not in scoring_data:
        complexity = "high"

    flags_set: set[str] = set()
    for key in ("risk_flags", "tags", "boundaries"):
        for src in (tg_entry, scoring_data):
            vals = src.get(key)
            if isinstance(vals, list):
                for v in vals:
                    if isinstance(v, str) and v.strip():
                        flags_set.add(v.strip().lower())
    risk_flags = sorted(flags_set)

    profile = str(
        tg_entry.get("recommended_profile")
        or scoring_data.get("recommended_profile")
        or "domain-builder"
    ).lower()

    security_profile = str(
        tg_entry.get("security_profile")
        or scoring_data.get("security_profile")
        or (
            "strict"
            if (
                "security" in flags_set
                or "security-sensitive" in flags_set
                or profile == "sovereignty-specialist"
            )
            else "standard"
        )
    ).lower()

    sov_raw = (
        sovereignty
        if sovereignty and sovereignty != "auto"
        else str(tg_entry.get("sovereignty") or scoring_data.get("sovereignty") or "auto")
    ).lower()

    # Intent resolution
    mode_hint = str(tg_entry.get("mode") or scoring_data.get("mode") or "").lower()
    if mode_hint == "remediation" or "remediation" in flags_set:
        intent = "remediate"
    elif profile in ("debt-harvester",) or "ops-triage" in flags_set or "ci-failure" in flags_set:
        intent = "ops_triage"
    elif (
        profile == "adversarial-qa-assessor"
        or "security" in flags_set
        or security_profile == "strict"
        and "audit" in flags_set
    ):
        intent = "security_review"
    elif profile == "test-hardener":
        intent = "generate_tests"
    elif profile == "refactoring-surgeon":
        intent = "refactor"
    elif profile in ("scoring-analyst", "contract-architect"):
        intent = "plan"
    elif (
        profile == "cross-boundary-ui-and-wire-synchronizer"
        or "cross-sovereignty" in flags_set
        or "ui-boundary" in flags_set
    ):
        intent = "cross_file_edit"
    else:
        intent = "generate_code"

    # Execution mode
    if complexity == "critical" or score >= 85:
        execution_mode = "monologue"
    elif complexity == "high" or score >= 70:
        execution_mode = "speculative"
    else:
        execution_mode = "standard"

    # Sovereignty & Routing Preference
    if (
        sov_raw in ("enforce", "strict", "local", "airgapped")
        or profile == "sovereignty-specialist"
        or security_profile == "strict"
    ):
        sovereignty_enforcement = "enforce"
        allow_cloud = False
        routing_preference = "require_grid" if "grid" in sov_raw else "require_local"
    elif (
        sov_raw == "warn" or "cross-sovereignty" in flags_set or complexity in ("high", "critical")
    ):
        sovereignty_enforcement = "warn"
        allow_cloud = True
        routing_preference = "require_verified" if complexity == "critical" else "prefer_local"
    elif sov_raw == "none":
        sovereignty_enforcement = "none"
        allow_cloud = True
        routing_preference = "auto"
    else:
        sovereignty_enforcement = "none"
        allow_cloud = True
        routing_preference = "auto"

    # Retrieval policy
    if complexity == "critical":
        retrieval_mode = "required"
    elif complexity in ("medium", "high") or "cross-sovereignty" in flags_set:
        retrieval_mode = "auto"
    else:
        retrieval_mode = "disabled"

    raw_budget = tg_entry.get("max_attempts", scoring_data.get("max_attempts", 3))
    retry_budget = max(1, min(3, int(raw_budget))) if isinstance(raw_budget, int) else 3

    sensitivity_label = tg_entry.get("sensitivity_label") or scoring_data.get("sensitivity_label")
    if not sensitivity_label and sovereignty_enforcement == "enforce":
        sensitivity_label = "RESTRICTED"

    role = INTENT_ROLE_TABLE.get(intent, "reasoning")
    capabilities = list(INTENT_CAPABILITY_TABLE.get(intent, ["reasoning"]))

    return {
        "tg_id": resolved_tg_id,
        "intent": intent,
        "role": role,
        "capabilities": capabilities,
        "execution_mode": execution_mode,
        "routing_preference": routing_preference,
        "sovereignty_enforcement": sovereignty_enforcement,
        "sensitivity_label": sensitivity_label,
        "audit_labels": risk_flags,
        "allow_cloud": allow_cloud,
        "retrieval_mode": retrieval_mode,
        "require_citations": complexity == "critical",
        "retry_budget": retry_budget,
        "complexity": complexity,
        "score": score,
        "recommended_profile": profile,
        "security_profile": security_profile,
        "risk_flags": risk_flags,
    }


def classify_and_route(
    prompt: str | None = None,
    scoring_path: Path | None = None,
    tg_id: str | None = None,
    sovereignty: str = "auto",
) -> dict[str, Any]:
    """Classify prompt/scoring Task Group into deterministic FMoE intent, role & execution policy."""
    scoring_data: dict[str, Any] | None = None
    if scoring_path is not None:
        sp = Path(scoring_path).resolve()
        if not sp.is_file():
            raise FileNotFoundError(f"Scoring file not found: {sp}")
        loaded = json.loads(sp.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            scoring_data = loaded

    if scoring_data is not None:
        policy_info = map_black_scoring_to_policy(
            scoring_data,
            tg_id=tg_id,
            sovereignty=sovereignty,
        )
        if prompt and prompt.strip():
            prompt_intent = _classify_prompt_heuristic(prompt)
            if prompt_intent != "generate_code":
                policy_info["intent"] = prompt_intent
                policy_info["role"] = INTENT_ROLE_TABLE.get(prompt_intent, policy_info["role"])
                policy_info["capabilities"] = list(
                    INTENT_CAPABILITY_TABLE.get(prompt_intent, policy_info["capabilities"])
                )
            policy_info["source"] = "scoring+prompt"
        else:
            policy_info["source"] = "scoring"
        return policy_info

    intent = _classify_prompt_heuristic(prompt or "")
    role = INTENT_ROLE_TABLE.get(intent, "reasoning")
    capabilities = list(INTENT_CAPABILITY_TABLE.get(intent, ["reasoning"]))

    sov_norm = (sovereignty or "auto").lower()
    if sov_norm in ("enforce", "strict", "local"):
        sov_enf = "enforce"
        allow_cloud = False
        routing_pref = "require_local"
    elif sov_norm == "warn":
        sov_enf = "warn"
        allow_cloud = True
        routing_pref = "prefer_local"
    else:
        sov_enf = "none"
        allow_cloud = True
        routing_pref = "auto"

    exec_mode = "monologue" if intent in ("plan", "architecture_trace") else "standard"
    retrieval_mode = (
        "auto"
        if intent
        in ("explain_code", "review", "security_review", "ops_triage", "architecture_trace")
        else "disabled"
    )

    return {
        "tg_id": tg_id,
        "intent": intent,
        "role": role,
        "capabilities": capabilities,
        "execution_mode": exec_mode,
        "routing_preference": routing_pref,
        "sovereignty_enforcement": sov_enf,
        "sensitivity_label": "RESTRICTED" if sov_enf == "enforce" else None,
        "audit_labels": [],
        "allow_cloud": allow_cloud,
        "retrieval_mode": retrieval_mode,
        "require_citations": False,
        "retry_budget": 3,
        "complexity": "medium",
        "score": 50,
        "recommended_profile": "domain-builder" if role == "coder" else "scoring-analyst",
        "security_profile": "strict" if intent == "security_review" else "standard",
        "risk_flags": [],
        "source": "prompt_heuristic",
    }


def _parse_conflict_blocks_stdlib(text: str) -> list[dict[str, Any]]:
    """Parse standard 2-way and diff3 3-way Git conflict markers matching ConflictMarkerParser."""
    lines = text.splitlines(keepends=True)
    blocks: list[dict[str, Any]] = []

    in_conflict = False
    in_base = False
    in_theirs = False
    start_line = 0
    ours_label = ""
    theirs_label = ""
    ours_lines: list[str] = []
    base_lines: list[str] = []
    theirs_lines: list[str] = []

    for idx, line in enumerate(lines, start=1):
        stripped = line.rstrip("\r\n")
        if not in_conflict:
            m_start = _CONFLICT_START_RE.match(stripped)
            if m_start:
                in_conflict = True
                start_line = idx
                ours_label = m_start.group(1).strip()
                ours_lines.clear()
                base_lines.clear()
                theirs_lines.clear()
                in_base = False
                in_theirs = False
            continue

        m_base = _CONFLICT_BASE_RE.match(stripped)
        if m_base and not in_theirs:
            in_base = True
            continue

        if _CONFLICT_MID_RE.match(stripped):
            in_base = False
            in_theirs = True
            continue

        m_end = _CONFLICT_END_RE.match(stripped)
        if m_end and in_theirs:
            theirs_label = m_end.group(1).strip()
            blocks.append(
                {
                    "start_line": start_line,
                    "end_line": idx,
                    "ours_label": ours_label,
                    "ours_content": "".join(ours_lines),
                    "theirs_label": theirs_label,
                    "theirs_content": "".join(theirs_lines),
                    "base_content": "".join(base_lines) if base_lines else None,
                }
            )
            in_conflict = False
            in_base = False
            in_theirs = False
            continue

        if in_theirs:
            theirs_lines.append(line)
        elif in_base:
            base_lines.append(line)
        else:
            ours_lines.append(line)

    return blocks


def scan_git_preflight_and_conflicts(
    repo_root: Path,
    check_preflight: bool = True,
) -> dict[str, Any]:
    """Scan repository for Git conflict markers, git status/branch/HEAD, and AST preflight."""
    repo = Path(repo_root).resolve()
    conflicted_files: list[str] = []
    conflict_blocks: dict[str, list[dict[str, Any]]] = {}
    total_blocks = 0

    if repo.is_dir():
        for p in sorted(repo.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(repo).parts
            if any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel_parts):
                continue
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                content = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            if "<<<<<<<" in content and "=======" in content and ">>>>>>>" in content:
                blocks = _parse_conflict_blocks_stdlib(content)
                if blocks:
                    rel_posix = p.relative_to(repo).as_posix()
                    conflicted_files.append(rel_posix)
                    conflict_blocks[rel_posix] = blocks
                    total_blocks += len(blocks)

    is_git = False
    branch = ""
    head_sha = ""
    dirty_files: list[str] = []

    if repo.is_dir():
        try:
            chk = _run_git_cmd(["rev-parse", "--is-inside-work-tree"], repo, timeout=10)
            is_git = chk.returncode == 0 and chk.stdout.strip().lower() == "true"
        except (subprocess.SubprocessError, OSError):
            is_git = False

    if is_git:
        br_res = _run_git_cmd(["rev-parse", "--abbrev-ref", "HEAD"], repo, timeout=10)
        if br_res.returncode == 0:
            branch = br_res.stdout.strip()
        sha_res = _run_git_cmd(["rev-parse", "HEAD"], repo, timeout=10)
        if sha_res.returncode == 0:
            head_sha = sha_res.stdout.strip()
        st_res = _run_git_cmd(["status", "--porcelain"], repo, timeout=15)
        if st_res.returncode == 0:
            for ln in st_res.stdout.splitlines():
                if len(ln) > 3:
                    dirty_files.append(ln[3:].strip().replace("\\", "/"))

    preflight_passed = True
    preflight_scanned = 0
    preflight_errors: list[str] = []
    preflight_warnings: list[str] = []

    if check_preflight and repo.is_dir():
        pf_code, pf_issues, pf_count = run_preflight(repo, phase=1, verbose=False)
        preflight_scanned = pf_count
        preflight_errors = [i for i in pf_issues if not i.startswith("[WARNING]")]
        preflight_warnings = [i for i in pf_issues if i.startswith("[WARNING]")]
        preflight_passed = pf_code == 0 and len(preflight_errors) == 0

    passed = (len(conflicted_files) == 0) and preflight_passed
    return {
        "repo_root": str(repo),
        "passed": passed,
        "is_git_repo": is_git,
        "branch": branch,
        "head_sha": head_sha,
        "dirty_files": dirty_files,
        "conflict_file_count": len(conflicted_files),
        "conflict_block_count": total_blocks,
        "conflicted_files": conflicted_files,
        "conflict_blocks": conflict_blocks,
        "preflight_checked": check_preflight,
        "preflight_passed": preflight_passed,
        "preflight_scanned_files": preflight_scanned,
        "preflight_errors": preflight_errors,
        "preflight_warnings": preflight_warnings,
    }


def _extract_python_symbols(file_path: Path) -> list[str]:
    if not file_path.is_file() or file_path.suffix.lower() != ".py":
        return []
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="ignore"))
    except (SyntaxError, OSError):
        return []
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if not node.name.startswith("_"):
                symbols.append(node.name)
    return symbols[:8]


def _derive_scope(changed_paths: list[str]) -> str:
    if not changed_paths:
        return "repo"
    scopes: list[str] = []
    for rel in changed_paths:
        parts = Path(rel).parts
        if len(parts) >= 3 and parts[0] == "src":
            if len(parts) >= 4:
                scopes.append(parts[2].replace("_", "-"))
            else:
                scopes.append(Path(parts[-1]).stem.replace("_", "-"))
        elif len(parts) >= 2 and parts[0] in ("tests", "skills", "docs"):
            scopes.append(Path(parts[1]).stem.replace("test_", "").replace("_", "-"))
        else:
            scopes.append(Path(parts[-1]).stem.replace("_", "-"))

    unique_scopes = sorted(set(s for s in scopes if s))
    if not unique_scopes:
        return "repo"
    if len(unique_scopes) == 1:
        return unique_scopes[0][:20]
    # Check top-level package commonality
    pkgs = {
        Path(p).parts[1]
        for p in changed_paths
        if len(Path(p).parts) >= 2 and Path(p).parts[0] == "src"
    }
    if len(pkgs) == 1:
        return next(iter(pkgs)).replace("_", "-")[:20]
    return unique_scopes[0][:20]


def synthesize_conventional_commit(
    repo_root: Path,
    staged_only: bool = True,
) -> dict[str, Any]:
    """Deterministically synthesize a Conventional Commit message & impact summary from git diff."""
    repo = Path(repo_root).resolve()
    status_entries: list[tuple[str, str]] = []
    diff_text = ""

    if staged_only:
        ns_res = _run_git_cmd(["diff", "--cached", "--name-status"], repo)
        diff_res = _run_git_cmd(["diff", "--cached"], repo)
        diff_text = diff_res.stdout
        for ln in ns_res.stdout.splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2:
                status_entries.append((parts[0][0], parts[-1].strip().replace("\\", "/")))
    else:
        head_chk = _run_git_cmd(["rev-parse", "--verify", "HEAD"], repo)
        if head_chk.returncode == 0:
            ns_res = _run_git_cmd(["diff", "HEAD", "--name-status"], repo)
            diff_res = _run_git_cmd(["diff", "HEAD"], repo)
            diff_text = diff_res.stdout
            for ln in ns_res.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 2:
                    status_entries.append((parts[0][0], parts[-1].strip().replace("\\", "/")))
        else:
            ns_res = _run_git_cmd(["diff", "--cached", "--name-status"], repo)
            diff_res = _run_git_cmd(["diff", "--cached"], repo)
            diff_text = diff_res.stdout
            for ln in ns_res.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 2:
                    status_entries.append((parts[0][0], parts[-1].strip().replace("\\", "/")))

        untracked_res = _run_git_cmd(["ls-files", "--others", "--exclude-standard"], repo)
        known_paths = {p for _, p in status_entries}
        for ln in untracked_res.stdout.splitlines():
            rel = ln.strip().replace("\\", "/")
            if rel and rel not in known_paths:
                status_entries.append(("A", rel))

    if not status_entries and not diff_text.strip():
        return {
            "repo_root": str(repo),
            "staged_only": staged_only,
            "has_changes": False,
            "type": "chore",
            "scope": "repo",
            "subject": "no changes detected",
            "message": "",
            "changed_files": [],
            "impact_summary": {
                "files_changed": 0,
                "insertions": 0,
                "deletions": 0,
                "src_files": [],
                "test_files": [],
                "doc_files": [],
                "ast_symbols": [],
            },
        }

    changed_files = [p for _, p in status_entries]
    statuses = {st for st, _ in status_entries}
    src_files: list[str] = []
    test_files: list[str] = []
    doc_files: list[str] = []
    config_files: list[str] = []
    ast_symbols: list[str] = []

    for _, rel in status_entries:
        lower = rel.lower()
        if is_test_path(rel):
            test_files.append(rel)
        elif lower.endswith(".md") or lower.startswith("docs/"):
            doc_files.append(rel)
        elif lower.endswith((".toml", ".yaml", ".yml", ".json", ".ini", ".cfg")):
            config_files.append(rel)
        else:
            src_files.append(rel)
            for sym in _extract_python_symbols(repo / rel):
                if sym not in ast_symbols:
                    ast_symbols.append(sym)

    insertions = sum(
        1 for ln in diff_text.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    )
    deletions = sum(
        1 for ln in diff_text.splitlines() if ln.startswith("-") and not ln.startswith("---")
    )

    added_defs = re.findall(
        r"^\+\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", diff_text, re.M
    )
    public_added_defs = [d for d in added_defs if not d.startswith("_")]

    if src_files:
        if "A" in statuses or public_added_defs:
            commit_type = "feat"
        elif re.search(r"\b(fix|bug|error|exception|guard|resolve)\b", diff_text, re.I):
            commit_type = "fix"
        else:
            commit_type = "refactor"
    elif test_files and not doc_files and not config_files:
        commit_type = "test"
    elif doc_files and not test_files and not config_files:
        commit_type = "docs"
    else:
        commit_type = "chore"

    scope = _derive_scope(src_files or test_files or doc_files or changed_files)

    if public_added_defs:
        primary = ", ".join(public_added_defs[:2])
        action_phrase = f"add {primary}"
    elif src_files:
        stems = ", ".join(Path(f).stem for f in src_files[:2])
        verb = (
            "implement" if commit_type == "feat" else ("fix" if commit_type == "fix" else "update")
        )
        action_phrase = f"{verb} {stems}"
    elif test_files:
        stems = ", ".join(Path(f).stem for f in test_files[:2])
        action_phrase = f"cover {stems}"
    elif doc_files:
        stems = ", ".join(Path(f).name for f in doc_files[:2])
        action_phrase = f"update {stems}"
    else:
        action_phrase = f"update {len(changed_files)} file(s)"

    prefix = f"{commit_type}({scope}): "
    max_subj_len = max(20, 71 - len(prefix))
    subject = action_phrase[:max_subj_len].rstrip(", ")
    header = f"{prefix}{subject}"

    body_lines = [
        f"- Files changed: {len(changed_files)} (+{insertions} / -{deletions} lines)",
    ]
    if src_files:
        body_lines.append(f"- Source modules: {', '.join(src_files[:5])}")
    if test_files:
        body_lines.append(f"- Test suites: {', '.join(test_files[:5])}")
    if doc_files:
        body_lines.append(f"- Documentation: {', '.join(doc_files[:5])}")
    if ast_symbols:
        body_lines.append(f"- Symbols: {', '.join(ast_symbols[:6])}")

    full_message = header + "\n\n" + "\n".join(body_lines)
    return {
        "repo_root": str(repo),
        "staged_only": staged_only,
        "has_changes": True,
        "type": commit_type,
        "scope": scope,
        "subject": subject,
        "header": header,
        "message": full_message,
        "changed_files": changed_files,
        "impact_summary": {
            "files_changed": len(changed_files),
            "insertions": insertions,
            "deletions": deletions,
            "src_files": src_files,
            "test_files": test_files,
            "doc_files": doc_files,
            "ast_symbols": ast_symbols,
        },
    }


def _has_unquoted_shell_operator(command: str) -> bool:
    in_single = False
    in_double = False
    idx = 0
    length = len(command)
    while idx < length:
        ch = command[idx]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if command[idx : idx + 2] in ("&&", "||"):
                return True
            if ch in ("|", ">", "<"):
                return True
            if ch == ";" and sys.platform != "win32":
                return True
        idx += 1
    return False


def execute_command_safe(
    command: str,
    cwd: Path,
    timeout: int = 120,
) -> tuple[int, str, str]:
    """Execute a verification command without shell=True across Windows and POSIX."""
    has_shell_ops = _has_unquoted_shell_operator(command)
    if sys.platform == "win32":
        if has_shell_ops:
            args = ["cmd.exe", "/d", "/s", "/c", f'"{command}"']
        else:
            raw_tokens = shlex.split(command, posix=False)
            args = [
                tok[1:-1] if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"' else tok
                for tok in raw_tokens
            ]
    else:
        if has_shell_ops:
            args = ["sh", "-c", command]
        else:
            args = shlex.split(command, posix=True)

    if not args:
        return 1, "", "Empty verification command"

    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"Verification command timed out after {timeout}s"
    except OSError as exc:
        return -1, "", str(exc)


def build_turn_records(
    *,
    effort_id: str,
    tg_id: str,
    project_id: str,
    attempt: int,
    passed: bool,
    mode: str = "remediation",
    agent_profile: str = "domain-builder",
    agent_model: str = "",
    base_sha: str = "",
    head_sha: str = "",
    src_files_modified: list[str] | None = None,
    test_files_modified: list[str] | None = None,
    scanned_files: int = 1,
    rule17_lock_verified: bool = True,
    write_mask_verified: bool = True,
    diagnostic_messages: list[str] | None = None,
    agent_log: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Construct schema-validated ExecutionRecord and ValidationResult dicts."""
    now = _utc_now()
    er_id = f"er_{uuid.uuid4().hex[:10]}"
    vr_id = f"vr_{uuid.uuid4().hex[:10]}"
    clamped_attempt = min(3, max(0, attempt)) if mode == "remediation" else 0

    er: dict[str, Any] = {
        "id": er_id,
        "run_id": effort_id,
        "task_group_id": tg_id,
        "project_id": project_id,
        "agent_profile": agent_profile,
        "agent_model": agent_model,
        "mode": mode,
        "status": "COMPLETED" if passed else "FAILED",
        "git_base_commit": base_sha,
        "git_head_commit": head_sha,
        "remediation_attempt": clamped_attempt,
        "src_files_modified": list(src_files_modified or []),
        "test_files_modified": [] if mode == "remediation" else list(test_files_modified or []),
        "tests_added": [],
        "deviations": [],
        "dispatched_at": now,
        "completed_at": now,
        "agent_log": agent_log or f"Deterministic turn {attempt} ({mode})",
    }

    findings: list[dict[str, Any]] = []
    for msg in diagnostic_messages or []:
        is_crit = any(
            k in msg for k in ("TAMPERING", "LOCK_ERROR", "BANNED_SUPPRESSION", "SECURITY")
        )
        findings.append(
            {
                "lens": "security" if "SECURITY" in msg else "function",
                "severity": "critical" if is_crit else "high",
                "code": "REMEDIATION_GATE_FAILURE",
                "message": msg[:500],
            }
        )

    vr: dict[str, Any] = {
        "id": vr_id,
        "execution_record_id": er_id,
        "task_group_id": tg_id,
        "project_id": project_id,
        "passed": passed,
        "rule17_lock_verified": rule17_lock_verified,
        "write_mask_verified": write_mask_verified,
        "ast_metrics": {
            "source_files_scanned": max(1, scanned_files),
            "non_tautological_assertions": 0,
            "behavioral_stubs_found": sum(
                1 for m in (diagnostic_messages or []) if "[AST_STUB]" in m
            ),
            "conformance_transport_mocks_found": 0,
        },
        "test_metrics": {
            "unit_passed": 1 if passed else 0,
            "unit_failed": 0 if passed else 1,
            "conformance_passed": 0,
            "conformance_failed": 0,
            "skipped_unapproved": 0,
        },
        "findings": findings,
        "validated_at": now,
    }

    er_errs = validate_against_schema(er, "er")
    if er_errs:
        raise ValueError(f"ExecutionRecord schema violation: {'; '.join(er_errs)}")
    vr_errs = validate_against_schema(vr, "vr")
    if vr_errs:
        raise ValueError(f"ValidationResult schema violation: {'; '.join(vr_errs)}")
    return er, vr


def run_bounded_remediation_check(
    store: BlackStore,
    effort_id: str,
    tg_id: str,
    verify_cmd: str,
    repo_root: Path,
    max_attempts: int = 3,
    attempt: int = 1,
) -> dict[str, Any]:
    """Verify repair budget, patch hygiene, Rule 12/17 test locks, verify_cmd & AST preflight."""
    repo = Path(repo_root).resolve()
    bounded_max = max(1, min(3, max_attempts))
    diagnostics: list[str] = []
    hygiene_issues: list[str] = []
    lock_issues: list[str] = []
    preflight_errors: list[str] = []

    if attempt > bounded_max:
        diagnostics.append(
            f"[BUDGET_EXCEEDED] Remediation attempt {attempt} exceeds max_attempts={bounded_max}"
        )

    # Resolve effort project_id & git state
    with store._connect(write=False) as conn:
        eff = store._get_effort_row(conn, effort_id)
        project_id = str(eff["project_id"])

    head_sha = ""
    changed_src: list[str] = []
    changed_tests: list[str] = []
    guard = RepairGuard()

    git_chk = _run_git_cmd(["rev-parse", "--is-inside-work-tree"], repo, timeout=10)
    if git_chk.returncode == 0 and git_chk.stdout.strip().lower() == "true":
        rev = _run_git_cmd(["rev-parse", "HEAD"], repo, timeout=10)
        if rev.returncode == 0:
            head_sha = rev.stdout.strip()
        diff_proc = _run_git_cmd(["diff"], repo, timeout=15)
        if diff_proc.stdout.strip():
            try:
                guard.validate_patch_hygiene(diff_proc.stdout)
            except BannedSuppressionError as exc:
                msg = f"[BANNED_SUPPRESSION] {exc}"
                hygiene_issues.append(msg)
                diagnostics.append(msg)
        st_proc = _run_git_cmd(["status", "--porcelain"], repo, timeout=15)
        for ln in st_proc.stdout.splitlines():
            if len(ln) > 3:
                rel = ln[3:].strip().replace("\\", "/")
                if is_test_path(rel):
                    changed_tests.append(rel)
                else:
                    changed_src.append(rel)

    # Rule 12/17 lock check if lock manifest exists
    lock_file = store.home / "locks" / f"{effort_id}_{tg_id}.sha256.json"
    if lock_file.is_file():
        lock_issues = check_test_immutability(repo, lock_manifest_path=lock_file)
        diagnostics.extend(lock_issues)

    # Run verification command
    cmd_code, cmd_out, cmd_err = execute_command_safe(verify_cmd, cwd=repo)
    if cmd_code != 0:
        tail = (cmd_err or cmd_out).strip()[-400:]
        diagnostics.append(f"[VERIFY_CMD_FAILED] `{verify_cmd}` exited with {cmd_code}: {tail}")

    # Run AST preflight if source files exist
    pf_scanned = 0
    pf_code, pf_issues, pf_scanned = run_preflight(
        repo,
        phase=1,
        remediation_mode=lock_file.is_file(),
        verify_lock_in=lock_file if lock_file.is_file() else None,
        verbose=False,
    )
    if pf_scanned == 0 and any("[ZERO_FILES]" in i for i in pf_issues):
        # Empty scratch directories without source files are not AST failures if verify_cmd decides
        pf_blocking = []
    else:
        pf_blocking = [i for i in pf_issues if not i.startswith("[WARNING]")]
    preflight_errors.extend(pf_blocking)
    for err in pf_blocking:
        if err not in diagnostics:
            diagnostics.append(err)

    passed = (
        attempt <= bounded_max
        and cmd_code == 0
        and len(hygiene_issues) == 0
        and len(lock_issues) == 0
        and len(preflight_errors) == 0
    )

    er, vr = build_turn_records(
        effort_id=effort_id,
        tg_id=tg_id,
        project_id=project_id,
        attempt=attempt,
        passed=passed,
        mode="remediation",
        base_sha=head_sha,
        head_sha=head_sha,
        src_files_modified=sorted(set(changed_src)),
        test_files_modified=sorted(set(changed_tests)),
        scanned_files=max(1, pf_scanned),
        rule17_lock_verified=(len(lock_issues) == 0),
        write_mask_verified=not any("[WRITE_MASK_VIOLATION]" in d for d in diagnostics),
        diagnostic_messages=diagnostics,
        agent_log=f"Bounded remediation check attempt {attempt}/{bounded_max} for `{verify_cmd}`",
    )

    turn_record = store.record_turn(
        effort_id,
        tg_id,
        attempt,
        er,
        validation_result=vr,
        worktree_path=str(repo),
        base_sha=head_sha or None,
        head_sha=head_sha or None,
    )

    design_exception: dict[str, Any] | None = None
    budget_exhausted = (not passed) and (attempt >= bounded_max)
    if budget_exhausted:
        summary_diag = "; ".join(diagnostics[:3]) or f"Verification command `{verify_cmd}` failed."
        design_exception = store.emit_exception(
            effort_id=effort_id,
            tg_id=tg_id,
            trigger="REMEDIATION_BUDGET_EXHAUSTED_3_ATTEMPTS",
            conflicting_constraint=f"Bounded {bounded_max}-attempt remediation gate failed: {summary_diag[:300]}",
            proposed_alternative="Escalate to Co-Architect for plan amendment or targeted decomposition.",
            justification=(
                f"Task Group {tg_id} exhausted {attempt}/{bounded_max} deterministic remediation attempts "
                f"without clearing verification & AST preflight gates."
            ),
            remediation_attempts_used=min(3, max(0, attempt)),
        )

    return {
        "effort_id": effort_id,
        "tg_id": tg_id,
        "repo_root": str(repo),
        "passed": passed,
        "attempt": attempt,
        "max_attempts": bounded_max,
        "budget_exhausted": budget_exhausted,
        "command_exit_code": cmd_code,
        "command_stdout": cmd_out[-2000:],
        "command_stderr": cmd_err[-2000:],
        "hygiene_issues": hygiene_issues,
        "lock_issues": lock_issues,
        "preflight_errors": preflight_errors,
        "diagnostics": diagnostics,
        "turn_record": turn_record,
        "design_exception": design_exception,
    }
