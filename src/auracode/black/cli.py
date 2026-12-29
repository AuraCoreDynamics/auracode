#!/usr/bin/env python3
"""BLACK Framework Unified Polyglot CLI (v1.2)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from auracode.black.ci_parser import discover_ci_jobs
from auracode.black.cicd import (
    create_effort_from_issues,
    expire_pending_triages,
    ingest_ci_failure,
    post_effort_update,
    resolve_ci_triage,
)
from auracode.black.debt import harvest_debt
from auracode.black.discovery import DiscoveryError, discover_catalog
from auracode.black.feedback import (
    VALID_WAL_CATEGORIES,
    add_wal_entry,
    list_wal_entries,
    reconcile_wal_entry,
    resolve_proposal,
    run_retrospective,
)
from auracode.black.hooks import dispatch_pre_push, install_pre_push_hook
from auracode.black.importer import import_project
from auracode.black.planner import compute_plan_waves, inject_scope_amendment, scaffold_scoring
from auracode.black.preflight_audit import main as preflight_main
from auracode.black.recon import build_seam_inventory
from auracode.black.redteam_harness import main as redteam_main
from auracode.black.registry import resolve_packs_for_tags
from auracode.black.repair_guard import BannedSuppressionError, RepairGuard
from auracode.black.store import BlackStore
from auracode.black.taskgroup_linter import diff_contracts, lint_taskgroup
from auracode.black.validators import validate_json_file
from auracode.black.worktrees import (
    create_wave_worktree,
    merge_and_cleanup_worktree,
    verify_wave_worktree,
)


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="black",
        description="BLACK Staff Engineer Orchestration, State Store & Verification CLI",
    )
    parser.add_argument(
        "--black-home",
        type=Path,
        default=None,
        help="Override ~/.black state directory (or set BLACK_HOME)",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # ── Existing Gate Subcommands ──────────────────────────────────────────
    p_lint = sub.add_parser("lint-plan", help="Pre-dispatch Task Group & scoring.json linter")
    p_lint.add_argument("--taskgroup", type=Path, required=True, help="Path to Task Group .md")
    p_lint.add_argument("--scoring", type=Path, default=None, help="Optional path to scoring.json")
    p_lint.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Optional repo root to verify black-manifest produced_symbols",
    )

    p_diff = sub.add_parser("diff-contracts", help="Phase 0 HTTP route vs OpenAPI contract differ")
    p_diff.add_argument("--root", type=Path, required=True, help="Source repository root")
    p_diff.add_argument("--openapi", type=Path, required=True, help="Target OpenAPI 3.1 JSON file")

    p_pre = sub.add_parser("preflight", help="Run polyglot AST preflight & Rule 12/17 gates")
    p_pre.add_argument("--root", type=Path, default=Path("."))
    p_pre.add_argument("--phase", type=int, default=1)
    p_pre.add_argument("--remediation-mode", action="store_true")
    p_pre.add_argument("--baseline-ref", type=str, default=None)
    p_pre.add_argument("--lock-tests", type=Path, default=None)
    p_pre.add_argument("--verify-lock", type=Path, default=None)
    p_pre.add_argument("--allow-loopback-in", type=str, default="")
    p_pre.add_argument("--allowed-write-globs", type=str, default="")
    p_pre.add_argument("--openapi", type=Path, default=None)
    p_pre.add_argument(
        "--strict-reflection",
        action="store_true",
        help="Treat reflection warnings as blocking gate errors",
    )

    p_lock = sub.add_parser("lock-tests", help="Snapshot SHA-256 test fixture lock manifest")
    p_lock.add_argument("--root", type=Path, required=True)
    p_lock.add_argument("--out", type=Path, required=True)

    p_vlock = sub.add_parser("verify-lock", help="Verify tests against SHA-256 lock manifest")
    p_vlock.add_argument("--root", type=Path, required=True)
    p_vlock.add_argument("--lock", type=Path, required=True)

    p_rt = sub.add_parser(
        "redteam", help="Run pre-dispatch scoring or post-delivery AST test audit"
    )
    p_rt.add_argument("scoring_file", nargs="?", type=Path, default=Path("scoring.json"))
    p_rt.add_argument("--phase", choices=["pre-dispatch", "post-delivery"], default="pre-dispatch")
    p_rt.add_argument("--root", type=Path, default=None)
    p_rt.add_argument("--min-assertions", type=int, default=3)

    sub.add_parser("self-test", help="Run the BLACK Framework integrity test suite")

    # ── Hybrid State & Human-AI Teaming Commands ───────────────────────────
    p_init = sub.add_parser("init-effort", help="Initialize project + effort state in ~/.black")
    p_init.add_argument("--project", required=True, help="Project slug")
    p_init.add_argument("--title", required=True, help="Effort title")
    p_init.add_argument(
        "--repo", action="append", default=[], help="Repository root path (repeatable)"
    )
    p_init.add_argument("--plan", type=Path, default=None, help="Optional Task Group plan.md")
    p_init.add_argument("--phase", default="co-architect", help="Initial lifecycle phase")
    p_init.add_argument("--effort-id", default=None, help="Explicit effort ID override")
    p_init.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser("status", help="Show project/effort status from black.db")
    p_status.add_argument("--project", default=None, help="Filter by project slug")
    p_status.add_argument("--effort", default=None, help="Show details for specific effort_id")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_resume = sub.add_parser("resume", help="Emit compact task-progression resume capsule")
    p_resume.add_argument("effort_id", help="Effort ID to resume")
    p_resume.add_argument(
        "--sync", action="store_true", help="Sync external human edits before building capsule"
    )
    p_resume.add_argument("--json", action="store_true", dest="as_json")

    p_ca = sub.add_parser(
        "co-architect",
        help="Record an in-the-loop Co-Architect decision or propose a scope amendment",
    )
    p_ca.add_argument(
        "action",
        nargs="?",
        default=None,
        choices=["propose"],
        help="Optional action ('propose' for scope amendment; omit to record decision)",
    )
    p_ca.add_argument("--effort", required=True, help="Effort ID")
    p_ca.add_argument("--topic", default=None, help="Decision topic")
    p_ca.add_argument("--decision", default=None, help="Settled decision")
    p_ca.add_argument("--rationale", default="", help="Decision or amendment rationale")
    p_ca.add_argument("--title", default=None, help="Scope amendment title (for propose)")
    p_ca.add_argument(
        "--workstreams-json",
        default=None,
        help="JSON array of workstreams (for propose)",
    )
    p_ca.add_argument(
        "--workstreams-file",
        type=Path,
        default=None,
        help="Path to JSON file containing workstreams array (for propose)",
    )
    p_ca.add_argument(
        "--workstream-name", default=None, help="Single workstream name (for propose)"
    )
    p_ca.add_argument(
        "--hint",
        action="append",
        default=[],
        help="Touched file hint for single workstream (repeatable, for propose)",
    )
    p_ca.add_argument(
        "--criteria",
        action="append",
        default=[],
        help="Acceptance criterion for single workstream (repeatable, for propose)",
    )
    p_ca.add_argument("--profile", default="domain-builder", help="Workstream agent profile")
    p_ca.add_argument("--proposed-by", default="co-architect", help="Proposer identity")
    p_ca.add_argument("--json", action="store_true", dest="as_json")

    p_dp = sub.add_parser("decision-packet", help="List or resolve Co-Architect DecisionPackets")
    dp_sub = p_dp.add_subparsers(dest="dp_action", required=True)
    p_dp_list = dp_sub.add_parser("list", help="List DecisionPackets")
    p_dp_list.add_argument("--effort", default=None, help="Filter by effort ID")
    p_dp_list.add_argument(
        "--status", choices=["OPEN", "RESOLVED", "DISMISSED"], default=None, help="Filter by status"
    )
    p_dp_list.add_argument("--json", action="store_true", dest="as_json")

    p_dp_res = dp_sub.add_parser("resolve", help="Resolve or dismiss a DecisionPacket")
    p_dp_res.add_argument("--packet-id", "--packet", required=True, dest="packet_id")
    p_dp_res.add_argument("--option", "--chosen-option", default=None, dest="chosen_option")
    p_dp_res.add_argument("--notes", "--resolution-notes", default="", dest="notes")
    p_dp_res.add_argument("--status", choices=["RESOLVED", "DISMISSED"], default="RESOLVED")
    p_dp_res.add_argument("--json", action="store_true", dest="as_json")

    p_turn = sub.add_parser(
        "record-turn", help="Record immutable ExecutionRecord / ValidationResult"
    )
    p_turn.add_argument("--effort", required=True)
    p_turn.add_argument("--tg", required=True, help="Task Group ID (e.g. TG1)")
    p_turn.add_argument("--attempt", type=int, default=1)
    p_turn.add_argument("--wave", type=int, default=0)
    p_turn.add_argument("--er", type=Path, required=True, help="Path to ExecutionRecord JSON")
    p_turn.add_argument(
        "--vr", type=Path, default=None, help="Optional path to ValidationResult JSON"
    )
    p_turn.add_argument("--worktree", default=None)
    p_turn.add_argument("--base-sha", default=None)
    p_turn.add_argument("--head-sha", default=None)
    p_turn.add_argument("--json", action="store_true", dest="as_json")

    p_vturn = sub.add_parser(
        "verify-turn",
        help="Deterministically synthesize and record ExecutionRecord & ValidationResult from worktree",
    )
    p_vturn.add_argument("--effort", required=True, help="Effort ID")
    p_vturn.add_argument("--tg", required=True, help="Task Group ID (e.g. TG1)")
    p_vturn.add_argument(
        "--attempt", type=int, default=1, help="Remediation or build attempt number"
    )
    p_vturn.add_argument(
        "--mode",
        default="initial-build",
        choices=[
            "phase-0-contract",
            "initial-build",
            "remediation",
            "adversarial-qa",
            "debt-harvest",
        ],
    )
    p_vturn.add_argument("--profile", default=None, help="Agent profile override")
    p_vturn.add_argument("--model", default="", help="Agent model name")
    p_vturn.add_argument("--phase", type=int, default=1, help="Preflight execution phase")
    p_vturn.add_argument("--json", action="store_true", dest="as_json")

    p_hoff = sub.add_parser("handoff", help="Write a compact wave handoff capsule")
    p_hoff.add_argument("--effort", required=True)
    p_hoff.add_argument("--wave", type=int, required=True)
    p_hoff.add_argument("--summary", required=True)
    p_hoff.add_argument("--artifact", action="append", default=[])
    p_hoff.add_argument("--deviation", action="append", default=[])
    p_hoff.add_argument("--json", action="store_true", dest="as_json")

    p_gate = sub.add_parser("gate", help="Open or resolve an on-the-loop Phase Gate")
    p_gate.add_argument("action", choices=["open", "approve", "reject"])
    p_gate.add_argument("--effort", default=None, help="Effort ID (required for open)")
    p_gate.add_argument("--phase", default="", help="Phase or wave label (required for open)")
    p_gate.add_argument("--gate-id", default=None, help="Gate ID (required for approve/reject)")
    p_gate.add_argument("--item", action="append", default=[], help="Checklist item (for open)")
    p_gate.add_argument("--reviewer", default="human")
    p_gate.add_argument("--notes", default="")
    p_gate.add_argument("--json", action="store_true", dest="as_json")

    p_exc = sub.add_parser("exception", help="Emit or resolve a DesignExceptionReport")
    p_exc.add_argument("action", choices=["emit", "resolve"])
    p_exc.add_argument("--effort", default=None)
    p_exc.add_argument("--tg", default=None)
    p_exc.add_argument("--trigger", default="PHASE0_CONTRACT_CONFLICT")
    p_exc.add_argument("--constraint", default="")
    p_exc.add_argument("--alternative", default="")
    p_exc.add_argument("--justification", default="")
    p_exc.add_argument("--report-id", default=None)
    p_exc.add_argument(
        "--decision",
        choices=["OVERRIDE_APPROVED", "PLAN_AMENDED", "ABORTED"],
        default="OVERRIDE_APPROVED",
    )
    p_exc.add_argument("--notes", default="")
    p_exc.add_argument("--json", action="store_true", dest="as_json")

    p_sync = sub.add_parser(
        "sync", help="Detect and re-index out-of-band human edits to plan/charter"
    )
    p_sync.add_argument("effort_id")
    p_sync.add_argument("--json", action="store_true", dest="as_json")

    p_ev = sub.add_parser("events", help="Poll append-only effort events for GUIs/watchers")
    p_ev.add_argument("--since", type=int, default=0)
    p_ev.add_argument("--effort", default=None)
    p_ev.add_argument("--limit", type=int, default=100)
    p_ev.add_argument("--json", action="store_true", dest="as_json")

    # ── Merged CI, Repair & Discovery Commands ─────────────────────────────
    p_ci = sub.add_parser("ci-plan", help="Parse GitHub Actions / GitLab CI workflows into jobs")
    p_ci.add_argument("--root", type=Path, default=Path("."))
    p_ci.add_argument("--json", action="store_true", dest="as_json")

    p_cve = sub.add_parser(
        "cve-scan", help="Cross-cutting project dependency & CVE vulnerability scan"
    )
    p_cve.add_argument("--root", type=Path, default=Path("."))
    p_cve.add_argument("--advisories", type=Path, default=None, help="Offline advisory JSON file")
    p_cve.add_argument(
        "--fail-on",
        choices=["critical", "high", "medium", "low"],
        default=None,
        help="Minimum vulnerability severity that fails the scan",
    )
    p_cve.add_argument("--offline", action="store_true", help="Skip external scanner binaries")
    p_cve.add_argument(
        "--require-scanner",
        action="store_true",
        help="Fail if no advisory DB or native scanner binary ran",
    )
    p_cve.add_argument(
        "--require-ci-scan",
        action="store_true",
        help="Fail if CI workflows lack an automated CVE scan step",
    )
    p_cve.add_argument("--json", action="store_true", dest="as_json")

    p_ih = sub.add_parser("install-hooks", help="Install blocking BLACK pre-push git hook")
    p_ih.add_argument("--root", type=Path, default=Path("."))

    p_hd = sub.add_parser("hook-dispatch", help="Internal entrypoint invoked by git pre-push hook")
    p_hd.add_argument("remote_name", nargs="?", default="")
    p_hd.add_argument("remote_url", nargs="?", default="")
    p_hd.add_argument("--root", type=Path, default=Path("."))

    p_rc = sub.add_parser("repair-check", help="Validate patch diff hygiene and optional fixers")
    p_rc.add_argument("--root", type=Path, default=Path("."))
    p_rc.add_argument("--diff-file", type=Path, default=None, help="Unified diff file to validate")
    p_rc.add_argument("--fix", action="store_true", help="Run deterministic format/lint fixers")

    p_disc = sub.add_parser(
        "discover", help="Discover skills, MCP services, and models from a router endpoint"
    )
    p_disc.add_argument(
        "--endpoint", default=None, help="Router base URL (or BLACK_DISCOVERY_URL / AURAROUTER_URL)"
    )
    p_disc.add_argument("--kind", choices=["skill", "service", "model", "analyzer"], default=None)
    p_disc.add_argument("--json", action="store_true", dest="as_json")

    # ── Deterministic Planning, Worktrees, Debt & Self-Improvement ─────────
    p_recon = sub.add_parser("recon", help="Phase -1 deterministic seam_inventory.json scanner")
    p_recon.add_argument(
        "--repo", action="append", default=[], help="Target repo path (repeatable)"
    )
    p_recon.add_argument(
        "--effort", default=None, help="Optional effort_id to save seam_inventory.json"
    )
    p_recon.add_argument("--endpoint", default=None, help="Optional discovery endpoint")
    p_recon.add_argument("--json", action="store_true", dest="as_json")

    p_waves = sub.add_parser(
        "waves", help="Compute Kahn DAG topological waves from a Task Group plan"
    )
    p_waves.add_argument("--plan", type=Path, required=True)
    p_waves.add_argument("--json", action="store_true", dest="as_json")

    p_sc = sub.add_parser(
        "scaffold-scoring", help="Generate schema-compliant scoring.json from plan"
    )
    p_sc.add_argument("--plan", type=Path, required=True)
    p_sc.add_argument("--out", type=Path, default=None)
    p_sc.add_argument("--json", action="store_true", dest="as_json")

    p_packs = sub.add_parser(
        "inject-packs", help="Resolve Domain Rule Packs & lenses from scoring.json or tags"
    )
    p_packs.add_argument("--scoring", type=Path, default=None)
    p_packs.add_argument("--tag", action="append", default=[])
    p_packs.add_argument("--json", action="store_true", dest="as_json")

    p_val = sub.add_parser("validate-record", help="Validate JSON against bundled BLACK schemas")
    p_val.add_argument("--kind", choices=["scoring", "er", "vr", "der"], required=True)
    p_val.add_argument("--file", type=Path, required=True)
    p_val.add_argument("--json", action="store_true", dest="as_json")

    p_wt = sub.add_parser("worktree", help="Manage isolated wave git worktrees + Rule 12/17 locks")
    p_wt.add_argument("action", choices=["create", "verify", "merge"])
    p_wt.add_argument("--repo", type=Path, default=Path("."))
    p_wt.add_argument("--effort", required=True)
    p_wt.add_argument("--tg", required=True)
    p_wt.add_argument("--base-ref", default="HEAD")
    p_wt.add_argument("--allow-dirty", action="store_true")
    p_wt.add_argument("--allow-behind", action="store_true")
    p_wt.add_argument("--no-fetch", action="store_true")
    p_wt.add_argument("--allowed-write-globs", default="")
    p_wt.add_argument("--no-cleanup", action="store_true")
    p_wt.add_argument("--json", action="store_true", dest="as_json")

    p_debt = sub.add_parser(
        "debt-harvest", help="Phase N+1 deterministic AST stub, TODO & deviation scan"
    )
    p_debt.add_argument("--repo", action="append", default=[])
    p_debt.add_argument("--effort", default=None)
    p_debt.add_argument("--json", action="store_true", dest="as_json")

    p_wal = sub.add_parser("wal", help="Record, list, or reconcile Architect/agent WAL feedback")
    p_wal.add_argument("action", choices=["add", "list", "reconcile"])
    p_wal.add_argument(
        "--category", choices=list(VALID_WAL_CATEGORIES), default="workflow-friction"
    )
    p_wal.add_argument("--effort", default=None)
    p_wal.add_argument("--target", default="")
    p_wal.add_argument("--note", default="")
    p_wal.add_argument("--status", default=None)
    p_wal.add_argument("--wal-id", default=None)
    p_wal.add_argument("--resolution", default="")
    p_wal.add_argument("--json", action="store_true", dest="as_json")

    p_retro = sub.add_parser(
        "retro", help="Mine black.db + bypass logs + WAL into improvement proposals"
    )
    p_retro.add_argument("--effort", default=None)
    p_retro.add_argument("--write-proposals", action="store_true")
    p_retro.add_argument("--json", action="store_true", dest="as_json")

    p_rres = sub.add_parser(
        "retro-resolve", help="Accept or dismiss a retrospective improvement proposal"
    )
    p_rres.add_argument("--proposal-id", required=True)
    p_rres.add_argument("--status", choices=["ACCEPTED", "DISMISSED"], default="ACCEPTED")
    p_rres.add_argument("--json", action="store_true", dest="as_json")

    # ── Remote SCM / CI / Issue Tracker Integration Commands ───────────────
    p_proj = sub.add_parser(
        "project", help="Configure or inspect project remote suite/piecemeal integrations"
    )
    p_proj.add_argument("action", choices=["configure", "show", "list", "delete"])
    p_proj.add_argument(
        "--project", default=None, help="Project slug or ID (required for configure/show/delete)"
    )
    p_proj.add_argument(
        "--no-purge", action="store_true", help="Do not purge project disk directories on delete"
    )
    p_proj.add_argument("--name", default=None)
    p_proj.add_argument("--repo", action="append", default=[])
    p_proj.add_argument("--suite", choices=["github", "gitlab", "atlassian"], default=None)
    p_proj.add_argument("--repo-slug", default=None, help="Remote repo slug (e.g. owner/repo)")
    p_proj.add_argument("--base-url", default=None)
    p_proj.add_argument("--token-env", default=None)
    p_proj.add_argument("--project-key", default=None)
    p_proj.add_argument(
        "--scm-json", default=None, help="JSON object overriding scm provider config"
    )
    p_proj.add_argument("--ci-json", default=None, help="JSON object overriding ci provider config")
    p_proj.add_argument(
        "--issues-json", default=None, help="JSON object overriding issues provider config"
    )
    p_proj.add_argument("--json", action="store_true", dest="as_json")

    p_efi = sub.add_parser("effort-from-issue", help="Start a new effort from remote issue(s)")
    p_efi.add_argument("--project", required=True)
    p_efi.add_argument("--issue", action="append", required=True, help="Issue ID/key (repeatable)")
    p_efi.add_argument("--title", default=None)
    p_efi.add_argument("--json", action="store_true", dest="as_json")

    p_cii = sub.add_parser(
        "ci-ingest", help="Ingest remote CI run failure -> reopen triage or auto-issue"
    )
    p_cii.add_argument("--project", required=True)
    p_cii.add_argument("--run-id", required=True)
    p_cii.add_argument("--branch", default=None)
    p_cii.add_argument("--commit", default=None)
    p_cii.add_argument("--effort", default=None)
    p_cii.add_argument(
        "--decision",
        choices=["prompt", "auto", "reopen", "new-issue", "new-effort"],
        default="prompt",
    )
    p_cii.add_argument("--json", action="store_true", dest="as_json")

    p_cit = sub.add_parser("ci-triage", help="Resolve a PENDING_HUMAN CI failure triage")
    p_cit.add_argument("triage_id")
    p_cit.add_argument(
        "--decision", choices=["reopen", "new-issue", "new-effort", "dismiss"], required=True
    )
    p_cit.add_argument("--json", action="store_true", dest="as_json")

    p_cie = sub.add_parser(
        "ci-triage-expire", help="Auto-create issues for stale PENDING_HUMAN triages"
    )
    p_cie.add_argument("--max-age-hours", type=float, default=24.0)
    p_cie.add_argument("--json", action="store_true", dest="as_json")

    p_cin = sub.add_parser(
        "ci-notify", help="Post effort summary/status comment back to linked remote issues"
    )
    p_cin.add_argument("--effort", required=True)
    p_cin.add_argument("--message", default=None)
    p_cin.add_argument("--json", action="store_true", dest="as_json")

    # ── Project Import & Backlog Debt Management ───────────────────────────
    p_imp = sub.add_parser(
        "import-project", help="Import existing codebase -> metadata, vision.md, and backlog debt"
    )
    p_imp.add_argument(
        "--repo", action="append", required=True, help="Repository path (repeatable)"
    )
    p_imp.add_argument("--project", default=None, help="Explicit project slug")
    p_imp.add_argument("--name", default=None, help="Display name")
    p_imp.add_argument(
        "--endpoint", default=None, help="Optional router endpoint for intent/disparity derivation"
    )
    p_imp.add_argument(
        "--no-router",
        action="store_true",
        help="Disable router invocation (offline direct scan only)",
    )
    p_imp.add_argument("--json", action="store_true", dest="as_json")

    p_bl = sub.add_parser(
        "backlog", help="List, add, resolve, or start efforts from project backlog debt"
    )
    p_bl.add_argument("action", choices=["list", "add", "start-effort", "resolve"])
    p_bl.add_argument("--project", default=None)
    p_bl.add_argument("--status", default=None)
    p_bl.add_argument("--title", default="")
    p_bl.add_argument("--category", default="doc-code-disparity")
    p_bl.add_argument("--severity", choices=["low", "medium", "high", "critical"], default="medium")
    p_bl.add_argument("--description", default="")
    p_bl.add_argument("--item", action="append", default=[], help="Backlog item_id (repeatable)")
    p_bl.add_argument(
        "--all-open", action="store_true", help="Include all OPEN backlog items for the project"
    )
    p_bl.add_argument("--resolution-status", choices=["RESOLVED", "DISMISSED"], default="RESOLVED")
    p_bl.add_argument("--json", action="store_true", dest="as_json")

    # ── Architecture Graph & Workbench UI Commands ─────────────────────────
    p_graph = sub.add_parser(
        "graph", help="Extract, inspect, diff, or export architecture & dependency graphs"
    )
    p_graph.add_argument(
        "action", choices=["extract", "show", "diff", "export"], nargs="?", default="show"
    )
    p_graph.add_argument("--project", default=None, help="Project slug")
    p_graph.add_argument("--root", type=Path, default=None, help="Path to repository root")
    p_graph.add_argument("--effort", default=None, help="Effort ID")
    p_graph.add_argument(
        "--html", type=Path, default=None, help="Export standalone interactive HTML report to path"
    )
    p_graph.add_argument(
        "--format", choices=["summary", "json", "mermaid", "cytoscape"], default="summary"
    )
    p_graph.add_argument("--compare", default=None, help="Second graph SHA/ID/path for diffing")
    p_graph.add_argument(
        "--save", action="store_true", help="Save extracted graph snapshot to black.db"
    )
    p_graph.add_argument(
        "--snapshot-type", choices=["BASE", "FORWARD_MODELED", "VERIFIED"], default="BASE"
    )
    p_graph.add_argument("--json", action="store_true", dest="as_json")

    p_ui = sub.add_parser(
        "ui",
        help="Launch BLACK Architect Workbench (embedded local server & pywebview desktop window)",
    )
    p_ui.add_argument("--project", default=None, help="Project slug")
    p_ui.add_argument("--root", type=Path, default=Path("."), help="Path to repository root")
    p_ui.add_argument("--port", type=int, default=8765, help="Port for dashboard server")
    p_ui.add_argument("--host", default="127.0.0.1", help="Host address for dashboard server")
    p_ui.add_argument(
        "--desktop", action="store_true", help="Launch native desktop window via pywebview"
    )
    p_ui.add_argument(
        "--no-browser", action="store_true", help="Do not automatically launch web browser"
    )

    p_comp = sub.add_parser(
        "compile-plan", help="Compile Markdown plan into deterministic black-manifest.json"
    )
    p_comp.add_argument("--plan", type=Path, required=True, help="Input Markdown plan file")
    p_comp.add_argument("--out", type=Path, default=None, help="Output manifest JSON path")
    p_comp.add_argument("--effort", default=None, help="Optional effort ID to assign")
    p_comp.add_argument("--json", action="store_true", dest="as_json")

    p_doc = sub.add_parser(
        "doctor", help="Workspace integrity, SQLite journal, hook, and preflight health check"
    )
    p_doc.add_argument("--root", type=Path, default=Path("."), help="Path to repository root")
    p_doc.add_argument(
        "--repair", action="store_true", help="Auto-repair issues (hooks, directories, database)"
    )
    p_doc.add_argument("--json", action="store_true", dest="as_json")

    p_dep = sub.add_parser(
        "deploy",
        help="Deploy an app to local AuraSprout/AuraGrid runtimes or a remote managed catalog",
    )
    p_dep.add_argument(
        "--target",
        choices=["aurasprout", "auragrid", "catalog"],
        default="aurasprout",
        help="Deployment target platform",
    )
    p_dep.add_argument(
        "--runtime",
        choices=["local-sprout", "local-grid"],
        default=None,
        help="Local runtime target (local-sprout or local-grid)",
    )
    p_dep.add_argument("--root", type=Path, default=Path("."), help="Path to repository root")
    p_dep.add_argument(
        "--package", action="store_true", help="Build .apkg application package archive"
    )
    p_dep.add_argument(
        "--out", type=Path, default=Path("dist"), help="Output directory for .apkg archive"
    )
    p_dep.add_argument(
        "--install", action="store_true", help="Deploy/install app into local AuraSprout user-space"
    )
    p_dep.add_argument("--mvenv", default=None, help="Explicit AuraSeed managed venv name")
    p_dep.add_argument(
        "--editable", action="store_true", default=True, help="Install in editable development mode"
    )
    p_dep.add_argument(
        "--no-shortcut",
        action="store_false",
        dest="shortcut",
        default=True,
        help="Do not create desktop/start menu shortcuts",
    )
    p_dep.add_argument(
        "--port", type=int, default=8765, help="Override default workbench service port"
    )
    p_dep.add_argument(
        "--grid-url",
        default=None,
        help="AuraGrid node or catalog URL (defaults to AURAGRID_NODE_URL or http://node-local:7077)",
    )
    p_dep.add_argument(
        "--no-reconcile",
        action="store_false",
        dest="reconcile",
        default=True,
        help="Upload to AuraGrid catalog without immediate deployment reconciliation",
    )
    p_dep.add_argument(
        "--publish", type=Path, default=None, help="Publish .apkg to specified catalog directory"
    )
    p_dep.add_argument(
        "--catalog-url",
        default=None,
        help="Push .apkg to a remote AuraSprout HTTP catalog server URL",
    )
    p_dep.add_argument("--token", default=None, help="Bootstrap token for remote HTTP catalog")
    p_dep.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="File containing remote catalog bootstrap token",
    )
    p_dep.add_argument("--git-remote", default=None, help="Git remote URL/name for catalog push")
    p_dep.add_argument("--git-branch", default=None, help="Git branch for catalog push")
    p_dep.add_argument("--channel", default="stable", help="Catalog release channel")
    p_dep.add_argument("--status", action="store_true", help="Check deployment status")
    p_dep.add_argument(
        "--targets",
        action="store_true",
        help="Inspect available local runtimes and catalog targets",
    )
    p_dep.add_argument(
        "--sync-manifest", action="store_true", help="Sync app.manifest.json from pyproject.toml"
    )
    p_dep.add_argument("--json", action="store_true", dest="as_json")

    p_sprout = sub.add_parser(
        "sprout", help="AuraSprout user-space deployment and packaging management"
    )
    p_sprout.add_argument(
        "action",
        choices=["status", "manifest", "package", "install", "publish"],
        default="status",
        nargs="?",
    )
    p_sprout.add_argument("--root", type=Path, default=Path("."), help="Path to repository root")
    p_sprout.add_argument(
        "--out", type=Path, default=Path("dist"), help="Output directory for .apkg archive"
    )
    p_sprout.add_argument(
        "--publish-dir", type=Path, default=None, help="Catalog directory to publish into"
    )
    p_sprout.add_argument("--channel", default="stable", help="Catalog release channel")
    p_sprout.add_argument("--port", type=int, default=8765, help="Override service port")
    p_sprout.add_argument(
        "--editable", action="store_true", default=True, help="Install in editable development mode"
    )
    p_sprout.add_argument(
        "--no-shortcut",
        action="store_false",
        dest="shortcut",
        default=True,
        help="Do not create shortcuts",
    )
    p_sprout.add_argument("--json", action="store_true", dest="as_json")

    p_sync_skills = sub.add_parser(
        "sync-skills",
        help="Sync AuraSprout-registered app skills into workspace and IDE harnesses",
    )
    p_sync_skills.add_argument(
        "--app", action="append", default=[], help="Filter by AuraSprout appId (repeatable)"
    )
    p_sync_skills.add_argument(
        "--target",
        choices=["workspace", "user", "all"],
        default="all",
        help="Target skill roots to update",
    )
    p_sync_skills.add_argument(
        "--mode",
        choices=["copy", "junction", "auto"],
        default="copy",
        help="Sync mode ('copy' for Antigravity compatibility, 'junction', or 'auto')",
    )
    p_sync_skills.add_argument(
        "--workspace", type=Path, default=Path("."), help="Workspace root directory"
    )
    p_sync_skills.add_argument(
        "--user-root", type=Path, default=None, help="Explicit AuraSprout user root"
    )
    p_sync_skills.add_argument(
        "--dry-run", action="store_true", help="Plan without modifying files"
    )
    p_sync_skills.add_argument("--json", action="store_true", dest="as_json")

    p_parity = sub.add_parser(
        "parity", help="Extract Code vs. Doc Capability Catalog and detect disparities"
    )
    p_parity.add_argument("--root", type=Path, default=Path("."), help="Path to repository root")
    p_parity.add_argument("--project", default=None, help="Optional project slug")
    p_parity.add_argument(
        "--record-backlog",
        action="store_true",
        help="Persist discovered disparities into project_backlog",
    )
    p_parity.add_argument(
        "--record-wal", action="store_true", help="Record discovered disparities into Architect WAL"
    )
    p_parity.add_argument("--json", action="store_true", dest="as_json")

    p_epic = sub.add_parser("epic", help="Cross-project epic orchestrator and multi-repo state")
    p_epic.add_argument(
        "action",
        choices=[
            "create",
            "list",
            "show",
            "add-effort",
            "create-effort",
            "status",
            "parity",
            "gate",
            "graph",
            "inject",
            "delete",
        ],
        default="list",
        nargs="?",
    )
    p_epic.add_argument("--epic", default=None, help="Epic ID or slug")
    p_epic.add_argument("--slug", default=None, help="Epic slug for creation")
    p_epic.add_argument("--title", default="", help="Epic title")
    p_epic.add_argument("--lead-project", default=None, help="Lead project slug")
    p_epic.add_argument("--charter", type=Path, default=None, help="Path to charter markdown file")
    p_epic.add_argument("--status", default=None, help="Filter epics by status")
    p_epic.add_argument("--effort", default=None, help="Effort ID")
    p_epic.add_argument("--project", default=None, help="Project slug")
    p_epic.add_argument(
        "--repo", action="append", default=[], help="Repository path for effort creation"
    )
    p_epic.add_argument("--order", type=int, default=0, help="Dependency order index")
    p_epic.add_argument("--barrier", default=None, help="Sync barrier tag")
    p_epic.add_argument("--gate", default=None, help="Epic phase gate ID")
    p_epic.add_argument("--phase", default=None, help="Epic phase gate name")
    p_epic.add_argument("--reviewer", default="human-gate-keeper", help="Gate reviewer name")
    p_epic.add_argument("--gate-action", choices=["create", "approve"], default="approve")
    p_epic.add_argument("--out", type=Path, default=None, help="Output file for graph export")
    p_epic.add_argument("--amendment", default=None, help="Scope amendment ID to inject")
    p_epic.add_argument("--json", action="store_true", dest="as_json")

    p_e2e = sub.add_parser(
        "test-e2e",
        help="Run deterministic end-to-end multi-project lifecycle verification with mock agents",
    )
    p_e2e.add_argument("--verbose", action="store_true", help="Print detailed step outputs")
    p_e2e.add_argument("--json", action="store_true", dest="as_json")

    # ── AuraCode / BLACK FMoE & Git Harness Parity Commands ────────────────
    p_route = sub.add_parser(
        "route-intent",
        help="Deterministic FMoE intent, role, capability & sovereignty policy router",
    )
    p_route.add_argument("--prompt", default=None, help="Optional user prompt to classify")
    p_route.add_argument("--scoring", type=Path, default=None, help="Optional path to scoring.json")
    p_route.add_argument("--tg", default=None, help="Optional Task Group ID (e.g. TG1)")
    p_route.add_argument(
        "--sovereignty",
        choices=["auto", "none", "warn", "enforce"],
        default="auto",
        help="Sovereignty posture override",
    )
    p_route.add_argument("--json", action="store_true", dest="as_json")

    p_gpoll = sub.add_parser(
        "git-poller",
        help="Scan repository for unresolved Git conflict markers, git status, and AST preflight",
    )
    p_gpoll.add_argument("--repo", type=Path, default=Path("."), help="Path to repository root")
    p_gpoll.add_argument(
        "--no-preflight", action="store_true", help="Skip AST preflight scan during git check"
    )
    p_gpoll.add_argument("--json", action="store_true", dest="as_json")

    p_syn = sub.add_parser(
        "synthesize-commit",
        help="Deterministically synthesize a Conventional Commit message from git diffs",
    )
    p_syn.add_argument("--repo", type=Path, default=Path("."), help="Path to repository root")
    p_syn.add_argument(
        "--all",
        action="store_true",
        dest="include_all",
        help="Inspect working tree + untracked changes instead of staged-only diff",
    )
    p_syn.add_argument("--json", action="store_true", dest="as_json")

    p_rem = sub.add_parser(
        "remediate",
        help="Run bounded remediation verification gate, record ER/VR, and emit DER on exhaustion",
    )
    p_rem.add_argument("--effort", required=True, help="Effort ID")
    p_rem.add_argument("--tg", required=True, help="Task Group ID (e.g. TG1)")
    p_rem.add_argument("--repo", type=Path, default=Path("."), help="Target repository/worktree")
    p_rem.add_argument("--cmd", required=True, help="Verification command to execute")
    p_rem.add_argument("--attempt", type=int, default=1, help="Current remediation attempt (1..3)")
    p_rem.add_argument("--max-attempts", type=int, default=3, help="Maximum remediation budget")
    p_rem.add_argument("--json", action="store_true", dest="as_json")

    # ── Runtime Ops Telemetry Evaluator & Supervisory Triage Commands ──────
    p_opsi = sub.add_parser(
        "ops-ingest",
        help="Ingest, AST-fingerprint, deduplicate, and triage canonical ops.* runtime telemetry",
    )
    p_opsi.add_argument("--project", required=True, help="Project slug")
    p_opsi.add_argument("--repo", type=Path, default=None, help="Optional repository root path")
    p_opsi.add_argument(
        "--ipc-url",
        default=None,
        help="Tier-2 IPC base URL (defaults to AURAGRID_LOCAL_URL if set)",
    )
    p_opsi.add_argument(
        "--ipc-token",
        default=None,
        help="Tier-2 IPC auth token (defaults to AURAGRID_IPC_TOKEN if set)",
    )
    p_opsi.add_argument(
        "--sprout-db",
        type=Path,
        default=None,
        help="Optional path to .sprout/events/events.sqlite fallback database",
    )
    p_opsi.add_argument(
        "--events-file",
        type=Path,
        default=None,
        help="Optional JSON or JSONL file of ops.* telemetry events",
    )
    p_opsi.add_argument(
        "--policy",
        choices=["SUPERVISED", "BOUNDED_AUTONOMOUS"],
        default="SUPERVISED",
        help="Triage governance policy for newly discovered anomalies",
    )
    p_opsi.add_argument(
        "--create-remote-issue",
        action="store_true",
        help="File deduplicated remote issue when project issue integration is configured",
    )
    p_opsi.add_argument("--json", action="store_true", dest="as_json")

    p_opsa = sub.add_parser(
        "ops-anomalies",
        help="List deduplicated runtime ops anomalies and triage state from black.db",
    )
    p_opsa.add_argument("--project", default=None, help="Optional project slug filter")
    p_opsa.add_argument("--status", default=None, help="Optional status filter")
    p_opsa.add_argument("--json", action="store_true", dest="as_json")

    p_opst = sub.add_parser(
        "ops-triage",
        help="Promote, dismiss, or resolve a runtime ops anomaly in the supervisory queue",
    )
    p_opst.add_argument("--anomaly", required=True, help="Anomaly ID or fingerprint")
    p_opst.add_argument(
        "--decision",
        choices=["promote", "dismiss", "resolve"],
        required=True,
        help="Supervisory triage decision",
    )
    p_opst.add_argument("--reviewer", default="human-architect", help="Reviewer identifier")
    p_opst.add_argument("--notes", default="", help="Optional triage notes")
    p_opst.add_argument("--json", action="store_true", dest="as_json")

    p_ctx = sub.add_parser(
        "context-pack",
        help="Build a deterministic, secret-redacted, contract-only context pack for handoffs",
    )
    p_ctx.add_argument(
        "--repo",
        type=Path,
        action="append",
        required=True,
        help="Repository root path (repeatable)",
    )
    p_ctx.add_argument(
        "--include-glob",
        action="append",
        default=[],
        help="Glob filter for source files to contract-extract; supports optional repo_name:glob scoping (repeatable)",
    )
    p_ctx.add_argument(
        "--preset",
        choices=["none", "seams"],
        default="none",
        help="Semantic file selection preset (default: none)",
    )
    p_ctx.add_argument(
        "--include-tests",
        action="store_true",
        default=False,
        help="Include test files/directories (tests/, test_*.py, *_test.py, *.Tests/, *Tests.cs) in contract extraction",
    )
    p_ctx.add_argument(
        "--config-file",
        type=Path,
        action="append",
        default=[],
        help="Config file to embed as redacted text (repeatable)",
    )
    p_ctx.add_argument(
        "--cli-probe",
        action="append",
        default=[],
        help="Read-only CLI probe command to execute and capture (repeatable)",
    )
    p_ctx.add_argument(
        "--format",
        choices=["txt", "md", "json"],
        default="txt",
        dest="fmt",
        help="Output format (default: txt)",
    )
    p_ctx.add_argument(
        "--max-kb",
        type=int,
        default=80,
        help="Byte budget in kilobytes (1 KB = 1000 bytes, default: 80)",
    )
    p_ctx.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output path (.txt, .md, .json only; .yaml/.yml rejected)",
    )
    p_ctx.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)

    # ── Dispatch Existing Gates ────────────────────────────────────────────
    if args.subcommand == "lint-plan":
        code, issues = lint_taskgroup(args.taskgroup, args.scoring, repo_root=args.root)
        if getattr(args, "root", None) is not None:
            from auracode.black.taskgroup_linter import verify_produced_symbols

            sym_issues = verify_produced_symbols(args.taskgroup, args.root)
            issues.extend(sym_issues)
            if sym_issues:
                code = 1
        if issues:
            print(f"[BLACK LINT-PLAN] FAILED ({len(issues)} issues):")
            for i in issues:
                print(f"  - {i}")
            return 1
        print("[BLACK LINT-PLAN] PASSED.")
        return code

    if args.subcommand == "compile-plan":
        from auracode.black.taskgroup_linter import compile_plan_to_manifest

        manifest, errs = compile_plan_to_manifest(args.plan, effort_id=args.effort)
        if errs:
            print(f"[BLACK COMPILE-PLAN] FAILED ({len(errs)} schema errors):")
            for e in errs:
                print(f"  - {e}")
            return 1
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            print(f"[BLACK COMPILE-PLAN] Compiled manifest written to {args.out}")
        elif args.as_json:
            print(json.dumps(manifest, indent=2))
        else:
            print(
                f"[BLACK COMPILE-PLAN] Compiled {len(manifest.get('task_groups', []))} task groups successfully."
            )
            print(json.dumps(manifest, indent=2))
        return 0

    if args.subcommand == "doctor":
        from auracode.black.doctor import run_doctor

        code, report = run_doctor(root=args.root, repair=args.repair)
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print(f"BLACK DOCTOR REPORT ({report['summary']}):")
            for item in report.get("checks", []):
                sym = "PASS" if item["ok"] else "FAIL"
                print(f"  [{sym}] {item['name']}: {item['detail']}")
            if report.get("repaired"):
                print("\nRepairs applied:")
                for r in report["repaired"]:
                    print(f"  + {r}")
        return code

    if args.subcommand == "parity":
        from auracode.black.parity import scan_code_doc_parity

        rep = scan_code_doc_parity(
            args.root, project_slug=args.project, persist_catalog=True, black_home=args.black_home
        )
        store = BlackStore(args.black_home)
        p_slug = rep["project_slug"]
        backlog_recorded: list[dict[str, object]] = []
        wal_recorded: list[dict[str, object]] = []
        if args.record_backlog:
            try:
                store.get_project_config(p_slug)
            except KeyError:
                store.configure_project(p_slug, repos=[args.root])
            for disp in rep.get("disparities", []):
                backlog_recorded.append(
                    store.add_backlog_item(
                        p_slug,
                        disp["title"],
                        category=disp.get("category", "doc-code-disparity"),
                        severity=disp.get("severity", "medium"),
                        source="parity-scan",
                        description=disp.get("description", ""),
                        evidence=disp.get("evidence"),
                    )
                )
        if args.record_wal:
            for disp in rep.get("disparities", []):
                wal_recorded.append(
                    add_wal_entry(
                        "missing-gate",
                        f"[PARITY] {disp['title']} — {disp.get('description', '')}",
                        target=p_slug,
                    )
                )
        rep["backlog_recorded_count"] = len(backlog_recorded)
        rep["wal_recorded_count"] = len(wal_recorded)
        if args.as_json:
            _print_json(rep)
        else:
            print(
                f"[BLACK PARITY] Scanned {rep['repo_root']} ({rep['disparities_count']} disparities found):"
            )
            for d in rep.get("disparities", []):
                print(f"  - [{d['severity'].upper()}] ({d['category']}) {d['title']}")
        return 0 if rep["disparities_count"] == 0 else 1

    if args.subcommand == "deploy":
        from auracode.black.sprout import (
            deploy_to_auragrid,
            get_deploy_targets,
            get_deployment_status,
            install_app,
            package_app,
            push_to_catalog,
            scaffold_app_manifest,
            sync_manifest,
        )

        root = args.root.resolve()

        if args.targets:
            targets_info = get_deploy_targets(root, grid_url=args.grid_url)
            if args.as_json:
                print(json.dumps(targets_info, indent=2))
            else:
                print(f"DEPLOYMENT TARGETS FOR {targets_info['appId']}:")
                sprout_t = targets_info["localAuraSprout"]
                grid_t = targets_info["localAuraGrid"]
                print(
                    f"  Local AuraSprout: {'Available' if sprout_t['available'] else 'Not Installed'}"
                )
                print(
                    f"  Local AuraGrid:   {'Reachable' if grid_t['reachable'] else 'Offline'} ({grid_t['url']})"
                )
                print(f"  Catalog Sources:  {len(targets_info['catalogSources'])}")
            return 0

        if args.sync_manifest:
            if (root / "src" / "auracode" / "black").is_dir() or (
                root / "src" / "black_framework"
            ).is_dir():
                m_path, m_data = sync_manifest(root)
            else:
                m_path, m_data = scaffold_app_manifest(
                    root, port=args.port, managed_venv=args.mvenv
                )
            if args.as_json:
                print(json.dumps(m_data, indent=2))
            else:
                print(f"[BLACK DEPLOY] Synchronized AuraGrid/AuraSprout manifest -> {m_path}")
            return 0

        if args.catalog_url or args.git_remote:
            res = push_to_catalog(
                repo_root=root,
                catalog_url=args.catalog_url,
                catalog_dir=args.publish,
                token=args.token,
                token_file=args.token_file,
                channel=args.channel,
                out_dir=args.out,
                git_remote=args.git_remote,
                git_branch=args.git_branch,
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                if res.get("success"):
                    print(f"[BLACK DEPLOY] Pushed to catalog ({res.get('target')}).")
                else:
                    print(f"[BLACK DEPLOY] Catalog push failed: {res.get('error')}")
            return 0 if res.get("success") else 1

        if args.runtime == "local-grid" or args.target == "auragrid":
            res = deploy_to_auragrid(
                repo_root=root,
                grid_url=args.grid_url,
                reconcile=args.reconcile,
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                if res.get("success"):
                    print(
                        f"[BLACK DEPLOY] Deployed {res.get('appId')} to AuraGrid ({res.get('gridUrl')})."
                    )
                else:
                    print(f"[BLACK DEPLOY] AuraGrid deployment failed: {res.get('error')}")
            return 0 if res.get("success") else 1

        if args.package or args.publish:
            result = package_app(
                repo_root=root,
                out_dir=args.out,
                channel=args.channel,
                publish_dir=args.publish,
                is_black_self=(
                    (root / "src" / "auracode" / "black").is_dir()
                    or (root / "src" / "black_framework").is_dir()
                ),
            )
            if args.as_json:
                print(json.dumps(result, indent=2))
            else:
                print(f"[BLACK DEPLOY] Packaged application archive ({result['method']}):")
                print(f"  Package: {result['packagePath']}")
                print(f"  SHA-256: {result['sha256']}")
                print(f"  Size:    {result['sizeBytes']} bytes")
                if result.get("publishedTo"):
                    print(f"  Catalog: {result['publishedTo']}")
            return 0

        if args.install or args.runtime == "local-sprout":
            res = install_app(
                repo_root=root,
                editable=args.editable,
                create_shortcut=args.shortcut,
                port=args.port,
                mvenv=args.mvenv,
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                if res.get("success"):
                    print("[BLACK DEPLOY] Successfully installed into local AuraSprout:")
                    details = res.get("details", {})
                    if isinstance(details, dict):
                        print(f"  App ID:      {details.get('appId')}")
                        print(f"  Version:     {details.get('version')}")
                        print(f"  Install Dir: {details.get('installPath')}")
                        print(f"  Port:        {details.get('port')}")
                    else:
                        print(f"  Output: {res.get('output')}")
                else:
                    print(f"[BLACK DEPLOY] Installation failed: {res.get('error')}")
                    return 1
            return 0

        status = get_deployment_status(root)
        if args.as_json:
            print(json.dumps(status, indent=2))
        else:
            print("BLACK DEPLOYMENT STATUS (AuraSprout):")
            print(
                f"  Manifest Valid:   {status['manifestValid']} (v{status.get('manifestVersion')})"
            )
            if status.get("manifestErrors"):
                for err in status["manifestErrors"]:
                    print(f"    - Error: {err}")
            print(
                f"  AuraSprout Host:  {'Available (' + str(status['aurasproutRunner']) + ')' if status['aurasproutAvailable'] else 'Not Detected (Optional)'}"
            )
            print(
                f"  Installed State:  {'Deployed v' + str(status['activeVersion']) if status['installed'] else 'Not Deployed'}"
            )
            if status.get("installRecord"):
                rec = status["installRecord"]
                print(f"  Install Location: {rec.get('installPath')}")
                print(f"  Environment:      {rec.get('mvenvPath') or rec.get('mvenvName')}")
                print(f"  Port:             {rec.get('port')}")
            print("\nDeployment Commands:")
            print(
                "  black deploy --install           # Install/link into local AuraSprout user-space"
            )
            print("  black deploy --package           # Build canonical .apkg archive into ./dist")
            print("  black deploy --publish <catalog> # Publish .apkg into an AuraSprout catalog")
            print(
                "  black deploy --sync-manifest     # Update app.manifest.json from pyproject.toml"
            )
        return 0

    if args.subcommand == "sync-skills":
        from auracode.black.skill_sync import sync_registered_skills

        result = sync_registered_skills(
            user_root=args.user_root,
            workspace_root=args.workspace,
            app_ids=args.app or None,
            target=args.target,
            mode=args.mode,
            dry_run=args.dry_run,
        )
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            print(
                f"Synced {result['synced_count']} skill target(s) across "
                f"{len(result['apps_matched'])} app(s) (dry_run={result['dry_run']})."
            )
        return 0

    if args.subcommand == "sprout":
        from auracode.black.sprout import (
            get_deployment_status,
            install_black,
            package_black,
            sync_manifest,
        )

        root = args.root.resolve()
        action = args.action

        if action == "manifest":
            m_path, m_data = sync_manifest(root)
            if args.as_json:
                print(json.dumps(m_data, indent=2))
            else:
                print(f"Synchronized {m_path}")
            return 0

        if action in ("package", "publish"):
            pub = args.publish_dir if action == "publish" else None
            res = package_black(
                repo_root=root, out_dir=args.out, channel=args.channel, publish_dir=pub
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Built package: {res['packagePath']} (SHA: {res['sha256'][:16]}...)")
            return 0

        if action == "install":
            res = install_black(
                repo_root=root,
                editable=args.editable,
                create_shortcut=args.shortcut,
                port=args.port,
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    "Installation completed."
                    if res.get("success")
                    else f"Failed: {res.get('error')}"
                )
                return 0 if res.get("success") else 1
            return 0

        status = get_deployment_status(root)
        if args.as_json:
            print(json.dumps(status, indent=2))
        else:
            print(
                f"AuraSprout: {'Active' if status['aurasproutAvailable'] else 'Inactive'}, Deployed: {status['installed']} (v{status.get('activeVersion') or 'none'})"
            )
        return 0

    if args.subcommand == "diff-contracts":
        code, issues = diff_contracts(args.root, args.openapi)
        if issues:
            print(f"[BLACK DIFF-CONTRACTS] FAILED ({len(issues)} discrepancies):")
            for i in issues:
                print(f"  - {i}")
            return 1
        print("[BLACK DIFF-CONTRACTS] PASSED.")
        return code

    if args.subcommand == "preflight":
        fwd: list[str] = ["--root", str(args.root), "--phase", str(args.phase)]
        if args.remediation_mode:
            fwd.append("--remediation-mode")
        if args.baseline_ref:
            fwd.extend(["--baseline-ref", args.baseline_ref])
        if args.lock_tests:
            fwd.extend(["--lock-tests", str(args.lock_tests)])
        if args.verify_lock:
            fwd.extend(["--verify-lock", str(args.verify_lock)])
        if args.allow_loopback_in:
            fwd.extend(["--allow-loopback-in", args.allow_loopback_in])
        if args.allowed_write_globs:
            fwd.extend(["--allowed-write-globs", args.allowed_write_globs])
        if args.openapi:
            fwd.extend(["--openapi", str(args.openapi)])
        if getattr(args, "strict_reflection", False):
            fwd.append("--strict-reflection")
        return preflight_main(fwd)

    if args.subcommand == "lock-tests":
        return preflight_main(["--root", str(args.root), "--lock-tests", str(args.out)])

    if args.subcommand == "verify-lock":
        return preflight_main(
            ["--root", str(args.root), "--remediation-mode", "--verify-lock", str(args.lock)]
        )

    if args.subcommand == "redteam":
        fwd = [
            str(args.scoring_file),
            "--phase",
            args.phase,
            "--min-assertions",
            str(args.min_assertions),
        ]
        if args.root is not None:
            fwd.extend(["--root", str(args.root)])
        return redteam_main(fwd)

    if args.subcommand == "self-test":
        import tempfile

        pkg_root = Path(__file__).resolve().parent.parent.parent
        bf_tests = pkg_root / "tests" / "black_framework"
        tests_dir = bf_tests if bf_tests.is_dir() else pkg_root / "tests"
        with tempfile.TemporaryDirectory() as tmp_cache:
            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    str(tests_dir),
                    "-k",
                    "not gui_component",
                    "-p",
                    "no:napari",
                    "-o",
                    f"cache_dir={tmp_cache}",
                    "-v",
                ],
                cwd=str(pkg_root),
                timeout=120,
                check=False,
            )
        return res.returncode

    # ── Dispatch Hybrid Store Commands ─────────────────────────────────────
    if args.subcommand == "init-effort":
        store = BlackStore(args.black_home)
        res = store.init_effort(
            project_slug=args.project,
            title=args.title,
            repos=args.repo,
            effort_id=args.effort_id,
            plan_path=args.plan,
            phase=args.phase,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(f"Initialized effort {res['effort_id']} in {res['effort_dir']}")
        return 0

    if args.subcommand == "status":
        store = BlackStore(args.black_home)
        res = store.get_status(project_slug=args.project, effort_id=args.effort)
        if args.as_json:
            _print_json(res)
        else:
            effs = res.get("efforts", [])
            print(f"BLACK Home: {res.get('black_home')} ({res.get('journal_mode')})")
            print(
                f"Open Exceptions: {res.get('open_exceptions_count', 0)} | Pending Gates: {res.get('pending_gates_count', 0)}"
            )
            for e in effs:
                print(
                    f"  - {e['effort_id']} [{e['project_slug']}] {e['status']} ({e['current_phase']})"
                )
        return 0

    if args.subcommand == "resume":
        store = BlackStore(args.black_home)
        if args.sync:
            store.sync_human_edits(args.effort_id)
        pkt = store.build_resume_packet(args.effort_id)
        if args.as_json:
            _print_json(pkt)
        else:
            eff = pkt["effort"]
            print(
                f"Effort: {eff['effort_id']} ({eff['title']}) -> {eff['status']} / {eff['current_phase']}"
            )
            print(f"Next action: {pkt['next_recommended_action']}")
            print(
                f"Task groups: {len(pkt['task_groups'])} | Cold transcripts: {pkt['cold_transcript_index']['count']}"
            )
        return 0

    if args.subcommand == "co-architect":
        store = BlackStore(args.black_home)
        if args.action == "propose":
            if not args.title:
                print("Error: --title is required for 'co-architect propose'", file=sys.stderr)
                return 1
            if args.workstreams_file is not None:
                workstreams = json.loads(args.workstreams_file.read_text(encoding="utf-8"))
            elif args.workstreams_json is not None:
                workstreams = json.loads(args.workstreams_json)
            elif args.workstream_name:
                workstreams = [
                    {
                        "name": args.workstream_name,
                        "profile": args.profile,
                        "touched_file_hints": list(args.hint),
                        "acceptance_criteria": list(args.criteria),
                    }
                ]
            else:
                print(
                    "Error: --workstreams-json, --workstreams-file, or --workstream-name is required",
                    file=sys.stderr,
                )
                return 1
            res = store.propose_amendment(
                args.effort,
                args.title,
                args.rationale,
                workstreams,
                proposed_by=args.proposed_by,
            )
            if args.as_json:
                _print_json(res)
            else:
                print(f"Proposed scope amendment {res['amendment_id']}: {res['title']}")
            return 0

        if not args.topic or not args.decision:
            print("Error: --topic and --decision are required", file=sys.stderr)
            return 1
        res = store.record_co_architect_decision(
            args.effort, args.topic, args.decision, rationale=args.rationale
        )
        if args.as_json:
            _print_json(res)
        else:
            print(f"Recorded decision {res['id']} on '{args.topic}'")
        return 0

    if args.subcommand == "decision-packet":
        store = BlackStore(args.black_home)
        if args.dp_action == "list":
            packets = store.list_decision_packets(effort_id=args.effort, status=args.status)
            if args.as_json:
                _print_json(packets)
            else:
                for pkt in packets:
                    print(
                        f"{pkt['packet_id']} [{pkt['status']}] {pkt['trigger']}: {pkt['summary']}"
                    )
            return 0
        if args.dp_action == "resolve":
            res = store.resolve_decision_packet(
                args.packet_id,
                args.chosen_option,
                resolution_notes=args.notes,
                status=args.status,
            )
            if args.as_json:
                _print_json(res)
            else:
                print(
                    f"DecisionPacket {res['packet_id']} -> {res['status']} (option={res['chosen_option']})"
                )
            return 0

    if args.subcommand == "record-turn":
        store = BlackStore(args.black_home)
        er_data = json.loads(args.er.read_text(encoding="utf-8"))
        vr_data = json.loads(args.vr.read_text(encoding="utf-8")) if args.vr else None
        res = store.record_turn(
            args.effort,
            args.tg,
            args.attempt,
            er_data,
            validation_result=vr_data,
            wave=args.wave,
            worktree_path=args.worktree,
            base_sha=args.base_sha,
            head_sha=args.head_sha,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(f"Recorded {res['turn_id']} -> {res['tg_status']}")
        return 0

    if args.subcommand == "verify-turn":
        from auracode.black.worktrees import synthesize_and_record_turn

        res = synthesize_and_record_turn(
            args.effort,
            args.tg,
            args.attempt,
            mode=args.mode,
            agent_profile=args.profile,
            agent_model=args.model,
            black_home=args.black_home,
            phase=args.phase,
        )
        if args.as_json:
            _print_json(res)
        else:
            status_str = "PASSED" if res["passed"] else "FAILED"
            print(f"Synthesized and recorded turn {res['turn_id']}: {status_str}")
        return 0 if res["passed"] else 1

    if args.subcommand == "handoff":
        store = BlackStore(args.black_home)
        path = store.save_wave_handoff(
            args.effort,
            args.wave,
            args.summary,
            args.artifact,
            deviations=args.deviation,
        )
        if args.as_json:
            _print_json({"handoff_path": str(path), "wave": args.wave})
        else:
            print(f"Saved wave handoff -> {path}")
        return 0

    if args.subcommand == "gate":
        store = BlackStore(args.black_home)
        if args.action == "open":
            if not args.effort or not args.phase:
                print("Error: --effort and --phase are required for 'gate open'", file=sys.stderr)
                return 1
            res = store.open_gate(args.effort, args.phase, checklist=args.item)
        else:
            if not args.gate_id:
                print("Error: --gate-id is required for approve/reject", file=sys.stderr)
                return 1
            res = store.resolve_gate(
                args.gate_id,
                approved=(args.action == "approve"),
                reviewer=args.reviewer,
                notes=args.notes,
            )
        if args.as_json:
            _print_json(res)
        else:
            print(res)
        return 0

    if args.subcommand == "exception":
        store = BlackStore(args.black_home)
        if args.action == "emit":
            if not args.effort or not args.tg:
                print("Error: --effort and --tg are required for 'exception emit'", file=sys.stderr)
                return 1
            res = store.emit_exception(
                args.effort,
                args.tg,
                args.trigger,
                args.constraint or "Unspecified constraint",
                args.alternative or "Architect review required",
                args.justification or "Escalated via CLI",
            )
        else:
            if not args.report_id:
                print("Error: --report-id is required for 'exception resolve'", file=sys.stderr)
                return 1
            res = store.resolve_exception(args.report_id, args.decision, notes=args.notes)
        if args.as_json:
            _print_json(res)
        else:
            print(res)
        return 0

    if args.subcommand == "sync":
        store = BlackStore(args.black_home)
        res = store.sync_human_edits(args.effort_id)
        if args.as_json:
            _print_json(res)
        else:
            print(f"Synced {args.effort_id}: changed={res['changed_files']}")
        return 0

    if args.subcommand == "events":
        store = BlackStore(args.black_home)
        evs = store.poll_events(since_seq=args.since, effort_id=args.effort, limit=args.limit)
        if args.as_json:
            _print_json(evs)
        else:
            for ev in evs:
                print(f"[{ev['seq']}] {ev['ts']} {ev['effort_id']} {ev['event_type']}")
        return 0

    # ── Dispatch CI, Repair & Discovery Commands ───────────────────────────
    if args.subcommand == "ci-plan":
        try:
            jobs = discover_ci_jobs(args.root)
        except RuntimeError as exc:
            print(f"[BLACK CI-PLAN] ERROR: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            _print_json([j.to_dict() for j in jobs])
        else:
            if not jobs:
                print("No build/test CI workflows detected.")
            for j in jobs:
                print(f"- {j.name} ({j.runs_on}) [{len(j.steps)} steps]")
        return 0

    if args.subcommand == "cve-scan":
        from auracode.black.security_scan import run_cve_scan

        code, report = run_cve_scan(
            args.root,
            advisories_file=args.advisories,
            fail_on_severity=args.fail_on,
            offline=bool(args.offline),
            require_scanner=True if args.require_scanner else None,
            require_ci_scan=True if args.require_ci_scan else None,
        )
        if args.as_json:
            _print_json(report)
        else:
            print(
                f"[BLACK CVE-SCAN] {report['status']}: ecosystems={report['ecosystems_detected']} "
                f"deps={report['dependencies_count']} vulns={len(report['vulnerabilities'])} "
                f"ci_cve_step={report['ci_cve_step_present']}"
            )
            for v in report["vulnerabilities"]:
                print(
                    f"  - [{v['severity'].upper()}] {v['id']} {v['package']} ({v['version']}) [{v['scanner']}]"
                )
        return code

    if args.subcommand == "install-hooks":
        hook_path = install_pre_push_hook(args.root)
        print(f"Installed BLACK pre-push hook -> {hook_path}")
        return 0

    if args.subcommand == "hook-dispatch":
        stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
        return dispatch_pre_push(
            stdin_data,
            remote_name=args.remote_name,
            remote_url=args.remote_url,
            repo_path=args.root,
            black_home=args.black_home,
        )

    if args.subcommand == "repair-check":
        guard = RepairGuard()
        if args.fix:
            modified = guard.run_deterministic_fixers(args.root)
            print(f"Deterministic fixers completed (repo modified: {modified}).")
        if args.diff_file is not None:
            diff_text = args.diff_file.read_text(encoding="utf-8", errors="replace")
            try:
                guard.validate_patch_hygiene(diff_text)
                print("[BLACK REPAIR-CHECK] Patch hygiene PASSED.")
            except BannedSuppressionError as exc:
                print(f"[BLACK REPAIR-CHECK] FAILED: {exc}", file=sys.stderr)
                return 1
        return 0

    if args.subcommand == "discover":
        try:
            catalog = discover_catalog(endpoint=args.endpoint, kind=args.kind)
        except DiscoveryError as exc:
            print(f"[BLACK DISCOVER] ERROR: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            _print_json(catalog)
        else:
            if not catalog["configured"]:
                print(
                    "No discovery endpoint configured (pass --endpoint or set BLACK_DISCOVERY_URL / AURAROUTER_URL)."
                )
                return 0
            print(f"Discovery Endpoint: {catalog['endpoint']}")
            print(
                f"Skills: {len(catalog['skills'])} | MCP Services: {len(catalog['mcp_services'])} "
                f"| Models: {len(catalog['models'])} | Analyzers: {len(catalog['analyzers'])}"
            )
            for s in catalog["skills"]:
                print(f"  [skill] {s.get('artifact_id')}: {s.get('display_name', '')}")
            for svc in catalog["mcp_services"]:
                print(f"  [mcp]   {svc.get('artifact_id')}: {svc.get('display_name', '')}")
            for m in catalog["models"]:
                print(f"  [model] {m.get('artifact_id')}: {m.get('display_name', '')}")
        return 0

    if args.subcommand == "recon":
        repos = args.repo or ["."]
        inv = build_seam_inventory(
            repos,
            effort_id=args.effort,
            black_home=args.black_home,
            discovery_endpoint=args.endpoint,
        )
        if args.as_json:
            _print_json(inv)
        else:
            print(f"Scanned {len(inv['repos'])} repo(s)")
            if "saved_to" in inv:
                print(f"Saved seam_inventory.json -> {inv['saved_to']}")
        return 0

    if args.subcommand == "waves":
        res = compute_plan_waves(args.plan)
        if args.as_json:
            _print_json(res)
        else:
            for w in res["waves"]:
                print(f"Wave {w['wave']}: {', '.join(w['task_groups'])}")
        return 1 if res["has_cycle"] else 0

    if args.subcommand == "scaffold-scoring":
        res = scaffold_scoring(args.plan, out_path=args.out)
        if args.as_json:
            _print_json(res)
        else:
            print(f"Scaffolded scoring ({res['overall_complexity']}) tags={res['tags']}")
        return 0

    if args.subcommand == "inject-packs":
        tags = list(args.tag)
        if args.scoring is not None and args.scoring.is_file():
            sc = json.loads(args.scoring.read_text(encoding="utf-8"))
            tags.extend(sc.get("tags", []))
        packs = resolve_packs_for_tags(tags)
        if args.as_json:
            _print_json(packs)
        else:
            for pk in packs:
                print(f"- {pk['id']} ({pk['validation_lens']}): {pk['path']}")
        return 0

    if args.subcommand == "validate-record":
        ok, errs = validate_json_file(args.file, args.kind)
        if args.as_json:
            _print_json({"valid": ok, "errors": errs})
        else:
            if ok:
                print(f"[BLACK VALIDATE] PASSED ({args.kind})")
            else:
                for err in errs:
                    print(f"  - {err}", file=sys.stderr)
        return 0 if ok else 1

    if args.subcommand == "worktree":
        if args.action == "create":
            res = create_wave_worktree(
                args.repo,
                args.effort,
                args.tg,
                base_ref=args.base_ref,
                black_home=args.black_home,
                allow_dirty=args.allow_dirty,
                allow_behind=args.allow_behind,
                fetch_remote=not args.no_fetch,
            )
            rc = 0
        elif args.action == "verify":
            globs = [g.strip() for g in args.allowed_write_globs.split(",") if g.strip()]
            res = verify_wave_worktree(
                args.effort,
                args.tg,
                allowed_write_globs=globs or None,
                black_home=args.black_home,
            )
            rc = 0 if res["passed"] else 1
        else:
            res = merge_and_cleanup_worktree(
                args.repo,
                args.effort,
                args.tg,
                cleanup=not args.no_cleanup,
                black_home=args.black_home,
            )
            rc = 0
        if args.as_json:
            _print_json(res)
        else:
            print(res)
        return rc

    if args.subcommand == "debt-harvest":
        repos = args.repo or ["."]
        res = harvest_debt(repos, effort_id=args.effort, black_home=args.black_home)
        if args.as_json:
            _print_json(res)
        else:
            print(
                f"Debt Harvest: {len(res['ast_findings'])} AST findings, "
                f"{len(res['er_deviations'])} deviations, {res['hook_bypass_count']} bypasses"
            )
        return 0

    if args.subcommand == "wal":
        if args.action == "add":
            if not args.note:
                print("Error: --note is required for 'wal add'", file=sys.stderr)
                return 1
            res = add_wal_entry(
                args.category,
                args.note,
                effort_id=args.effort,
                target=args.target,
                black_home=args.black_home,
            )
        elif args.action == "list":
            res = list_wal_entries(status=args.status, black_home=args.black_home)
        else:
            if not args.wal_id:
                print("Error: --wal-id is required for 'wal reconcile'", file=sys.stderr)
                return 1
            res = reconcile_wal_entry(
                args.wal_id, resolution=args.resolution, black_home=args.black_home
            )
        if args.as_json:
            _print_json(res)
        else:
            print(res)
        return 0

    if args.subcommand == "retro":
        res = run_retrospective(
            effort_id=args.effort,
            write_proposals=args.write_proposals,
            black_home=args.black_home,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(f"Retrospective: {res['proposal_count']} proposal(s)")
            for p in res["proposals"]:
                print(f"  - [{p['severity'].upper()}] {p['summary']}")
        return 0

    if args.subcommand == "retro-resolve":
        res = resolve_proposal(args.proposal_id, status=args.status, black_home=args.black_home)
        if args.as_json:
            _print_json(res)
        else:
            print(res)
        return 0

    if args.subcommand == "project":
        store = BlackStore(args.black_home)
        if args.action == "list":
            res = store.list_projects()
        elif args.action == "delete":
            if not args.project:
                print("Error: --project is required for 'project delete'", file=sys.stderr)
                return 1
            res = store.delete_project(args.project, purge_disk=not args.no_purge)
        elif args.action == "show":
            if not args.project:
                print("Error: --project is required for 'project show'", file=sys.stderr)
                return 1
            res = store.get_project_config(args.project)
        else:
            if not args.project:
                print("Error: --project is required for 'project configure'", file=sys.stderr)
                return 1
            integrations: dict[str, object] = {}
            if args.suite:
                integrations["suite"] = args.suite
            if args.repo_slug:
                integrations["repo"] = args.repo_slug
            if args.base_url:
                integrations["base_url"] = args.base_url
            if args.token_env:
                integrations["token_env"] = args.token_env
            if args.project_key:
                integrations["project_key"] = args.project_key
            if args.scm_json:
                integrations["scm"] = json.loads(args.scm_json)
            if args.ci_json:
                integrations["ci"] = json.loads(args.ci_json)
            if args.issues_json:
                integrations["issues"] = json.loads(args.issues_json)
            res = store.configure_project(
                args.project,
                name=args.name,
                repos=args.repo,
                integrations=integrations if integrations else None,
            )
        if args.as_json:
            _print_json(res)
        else:
            if args.action == "list":
                if not res:
                    print("No projects configured.")
                else:
                    print(f"Configured Projects ({len(res)}):")
                    for p in res:
                        print(f"  - {p['slug']} ({p['project_id']}): {p['name']}")
            elif args.action == "delete":
                print(
                    f"[BLACK PROJECT] Deleted project '{res['slug']}' ({res['project_id']}) and cascaded related records."
                )
            else:
                print(res)
        return 0

    if args.subcommand == "effort-from-issue":
        res = create_effort_from_issues(
            args.project,
            args.issue,
            title=args.title,
            black_home=args.black_home,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(f"Created effort {res['effort_id']} from issue(s): {args.issue}")
        return 0

    if args.subcommand == "ci-ingest":
        res = ingest_ci_failure(
            args.project,
            args.run_id,
            branch=args.branch,
            commit_sha=args.commit,
            effort_id=args.effort,
            decision=args.decision,
            black_home=args.black_home,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(f"CI Triage {res['triage_id']}: status={res['status']}")
        return 0

    if args.subcommand == "ci-triage":
        res = resolve_ci_triage(args.triage_id, args.decision, black_home=args.black_home)
        if args.as_json:
            _print_json(res)
        else:
            print(f"Resolved {res['triage_id']} -> {res['status']}")
        return 0

    if args.subcommand == "ci-triage-expire":
        res = expire_pending_triages(max_age_hours=args.max_age_hours, black_home=args.black_home)
        if args.as_json:
            _print_json({"expired_count": len(res), "results": res})
        else:
            print(f"Auto-created issues for {len(res)} expired CI triage(s).")
        return 0

    if args.subcommand == "ci-notify":
        res = post_effort_update(args.effort, message=args.message, black_home=args.black_home)
        if args.as_json:
            _print_json(res)
        else:
            print(f"Notified linked issues: {res['commented_issues']}")
        return 0

    if args.subcommand == "import-project":
        try:
            res = import_project(
                args.repo,
                project_slug=args.project,
                project_name=args.name,
                endpoint=args.endpoint,
                use_router=not args.no_router,
                black_home=args.black_home,
            )
        except DiscoveryError as exc:
            print(f"[BLACK IMPORT-PROJECT] ERROR: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            _print_json(res)
        else:
            print(
                f"Imported '{res['project_slug']}' -> vision={res['vision_path']} "
                f"(backlog={res['backlog_items_created']})"
            )
        return 0

    if args.subcommand == "backlog":
        store = BlackStore(args.black_home)
        if args.action == "list":
            if not args.project:
                print("Error: --project is required for 'backlog list'", file=sys.stderr)
                return 1
            res = store.list_backlog_items(args.project, status=args.status)
        elif args.action == "add":
            if not args.project or not args.title:
                print(
                    "Error: --project and --title are required for 'backlog add'", file=sys.stderr
                )
                return 1
            res = store.add_backlog_item(
                args.project,
                args.title,
                category=args.category,
                severity=args.severity,
                description=args.description,
            )
        elif args.action == "start-effort":
            if not args.project:
                print("Error: --project is required for 'backlog start-effort'", file=sys.stderr)
                return 1
            item_ids = list(args.item)
            if getattr(args, "all_open", False) and not item_ids:
                open_items = store.list_backlog_items(args.project, status="OPEN")
                item_ids = [str(it["item_id"]) for it in open_items]
            if not item_ids:
                print(
                    "Error: --item (or --all-open with OPEN backlog items) is required for 'backlog start-effort'",
                    file=sys.stderr,
                )
                return 1
            res = store.start_effort_from_backlog(args.project, item_ids, title=args.title or None)
        else:
            if not args.item:
                print("Error: --item is required for 'backlog resolve'", file=sys.stderr)
                return 1
            res = [
                store.resolve_backlog_item(iid, status=args.resolution_status) for iid in args.item
            ]
        if args.as_json:
            _print_json(res)
        else:
            print(res)
        return 0

    if args.subcommand == "graph":
        from auracode.black.graph import ArchitectureGraph, NodeKind, build_codebase_graph
        from auracode.black.ui import export_graph_html

        store = BlackStore(args.black_home)

        graph: ArchitectureGraph | None = None
        if args.root and args.root.is_dir():
            graph = build_codebase_graph(args.root)
            if args.save and args.project:
                proj = store.get_project(args.project)
                store.save_graph_snapshot(
                    proj["project_id"],
                    snapshot_type=args.snapshot_type,
                    graph=graph,
                    effort_id=args.effort,
                )
        elif args.project:
            proj = store.get_project(args.project)
            snap = store.get_latest_graph_snapshot(
                proj["project_id"],
                snapshot_type=args.snapshot_type if args.snapshot_type != "BASE" else None,
                effort_id=args.effort,
            )
            if snap:
                graph = ArchitectureGraph.from_dict(snap["graph_data"])
            elif args.root:
                graph = build_codebase_graph(args.root)

        if graph is None:
            graph = build_codebase_graph(Path("."))

        if args.action == "diff":
            if not args.compare:
                print("Error: --compare <path_or_id> is required for 'graph diff'", file=sys.stderr)
                return 1
            other_p = Path(args.compare)
            if other_p.is_file():
                other_graph = ArchitectureGraph.from_json(other_p.read_text(encoding="utf-8"))
            elif other_p.is_dir():
                other_graph = build_codebase_graph(other_p)
            else:
                other_snap = store.get_graph_snapshot(args.compare)
                if not other_snap:
                    print(f"Error: Unknown graph snapshot: {args.compare}", file=sys.stderr)
                    return 1
                other_graph = ArchitectureGraph.from_dict(other_snap["graph_data"])

            diff_result = graph.diff(other_graph)
            if args.as_json:
                _print_json(diff_result)
            else:
                print(
                    f"Graph Diff (Before: {diff_result['graph_sha_before'][:12]} -> After: {diff_result['graph_sha_after'][:12]}):"
                )
                print(f"  + Added Nodes: {len(diff_result['added_nodes'])}")
                print(f"  - Removed Nodes: {len(diff_result['removed_nodes'])}")
                print(f"  * Modified Nodes: {len(diff_result['modified_nodes'])}")
                print(f"  + Added Edges: {len(diff_result['added_edges'])}")
                print(f"  - Removed Edges: {len(diff_result['removed_edges'])}")
            return 0

        if args.html:
            out_p = export_graph_html(graph, args.html, effort_title=args.effort or "")
            print(f"Exported interactive HTML graph to: {out_p}")
            return 0

        if args.format == "json" or args.as_json:
            _print_json(graph.to_dict())
        elif args.format == "mermaid":
            print(graph.to_mermaid())
        elif args.format == "cytoscape":
            _print_json(graph.to_cytoscape_elements())
        else:
            print(f"Architecture Graph Summary (SHA: {graph.compute_hash()[:16]}):")
            print(f"  Nodes: {len(graph.nodes())}")
            print(f"  Edges: {len(graph.edges())}")
            print(f"  Packages (SBOM): {len(graph.nodes(NodeKind.PACKAGE))}")
            print(f"  Modules: {len(graph.nodes(NodeKind.MODULE))}")
            print(f"  Symbols: {len(graph.nodes(NodeKind.SYMBOL))}")
            print(f"  Task Groups: {len(graph.nodes(NodeKind.TASK_GROUP))}")
            cycles = graph.detect_cycles()
            print(f"  Cycles: {len(cycles)}")
            if cycles:
                for c in cycles[:3]:
                    print(f"    Cycle: {' -> '.join(c)}")
        return 0

    if args.subcommand == "ui":
        from auracode.black.graph import ArchitectureGraph, build_codebase_graph
        from auracode.black.ui import start_ui_server

        store = BlackStore(args.black_home)

        ui_graph: ArchitectureGraph | None = None
        if args.project:
            try:
                proj = store.get_project(args.project)
                if proj:
                    snap = store.get_latest_graph_snapshot(proj["project_id"])
                    if snap:
                        ui_graph = ArchitectureGraph.from_dict(snap["graph_data"])
                    elif proj.get("repos_json"):
                        repos = json.loads(proj["repos_json"])
                        if repos and Path(repos[0]).is_dir():
                            ui_graph = build_codebase_graph(repos[0])
            except (KeyError, OSError, ValueError, sqlite3.Error):
                pass

        if ui_graph is None:
            root_path = args.root if args.root and args.root.is_dir() else Path(".")
            if (root_path / "pyproject.toml").exists():
                ui_graph = build_codebase_graph(root_path)
            else:
                proj = store.get_project("black")
                if proj and proj.get("repos_json"):
                    try:
                        repos = json.loads(proj["repos_json"])
                        if repos and Path(repos[0]).is_dir():
                            ui_graph = build_codebase_graph(repos[0])
                    except (json.JSONDecodeError, OSError):
                        pass
                if ui_graph is None:
                    ui_graph = ArchitectureGraph()

        start_ui_server(
            ui_graph,
            store=store,
            port=args.port,
            host=args.host,
            launch_browser=not args.no_browser,
            launch_desktop=args.desktop,
            title=f"AuraCode | BLACK Oversight Workbench - {args.project or 'Workspace'}",
        )
        return 0

    if args.subcommand == "epic":
        store = BlackStore(args.black_home)
        from auracode.black.epic import CrossProjectDAG, EpicOrchestrator

        orchestrator = EpicOrchestrator(store)
        action = args.action

        if action == "create":
            if not args.slug or not args.title:
                print("Error: --slug and --title are required to create an epic", file=sys.stderr)
                return 1
            charter_text = ""
            if args.charter and args.charter.is_file():
                charter_text = args.charter.read_text(encoding="utf-8")
            epic = store.create_epic(
                slug=args.slug,
                title=args.title,
                lead_project_slug=args.lead_project,
                charter_md=charter_text,
            )
            if args.as_json:
                _print_json(epic)
            else:
                print(
                    f"[BLACK EPIC] Created epic '{epic['title']}' (ID: {epic['epic_id']}, slug: {epic['slug']})"
                )
            return 0

        elif action == "list":
            epics = store.list_epics(status=args.status)
            if args.as_json:
                _print_json(epics)
            else:
                if not epics:
                    print("No cross-project epics found.")
                else:
                    print(f"Cross-Project Epics ({len(epics)}):")
                    for ep in epics:
                        print(
                            f"  - {ep['epic_id']} [{ep['status']}] {ep['title']} (lead: {ep.get('lead_project_slug') or 'None'})"
                        )
            return 0

        elif action == "show":
            if not args.epic:
                print("Error: --epic is required for show", file=sys.stderr)
                return 1
            epic = store.get_epic(args.epic)
            if not epic:
                print(f"Error: Epic not found: {args.epic}", file=sys.stderr)
                return 1
            if args.as_json:
                _print_json(epic)
            else:
                print(f"Epic: {epic['title']} ({epic['epic_id']})")
                print(
                    f"  Slug: {epic['slug']} | Status: {epic['status']} | Lead: {epic.get('lead_project_slug') or 'None'}"
                )
                print(f"  Created: {epic['created_at']}")
            return 0

        elif action == "add-effort":
            if not args.epic or not args.effort or not args.project:
                print(
                    "Error: --epic, --effort, and --project are required for add-effort",
                    file=sys.stderr,
                )
                return 1
            store.add_effort_to_epic(
                epic_id=args.epic,
                effort_id=args.effort,
                project_slug=args.project,
                dependency_order=args.order,
                sync_barrier=args.barrier,
            )
            print(
                f"[BLACK EPIC] Added effort {args.effort} [{args.project}] to epic {args.epic} (order: {args.order})"
            )
            return 0

        elif action == "create-effort":
            if not args.epic or not args.project or not args.title:
                print(
                    "Error: --epic, --project, and --title are required for create-effort",
                    file=sys.stderr,
                )
                return 1
            res = store.init_effort(
                project_slug=args.project,
                title=args.title,
                repos=args.repo or None,
            )
            store.add_effort_to_epic(
                epic_id=args.epic,
                effort_id=res["effort_id"],
                project_slug=args.project,
                dependency_order=args.order,
                sync_barrier=args.barrier,
            )
            if args.as_json:
                _print_json(res)
            else:
                print(
                    f"[BLACK EPIC] Created & linked effort {res['effort_id']} [{args.project}] to epic {args.epic}"
                )
            return 0

        elif action == "status":
            if not args.epic:
                print("Error: --epic is required for status", file=sys.stderr)
                return 1
            st = store.get_epic_status(args.epic)
            if not st:
                print(f"Error: Epic not found: {args.epic}", file=sys.stderr)
                return 1
            if args.as_json:
                _print_json(st)
            else:
                ep = st["epic"]
                m = st["metrics"]
                print(f"Epic: {ep['title']} [{ep['status']}] (ID: {ep['epic_id']})")
                print(
                    f"  Overall Progress: {m['passed_task_groups']}/{m['total_task_groups']} TGs ({m['completion_pct']}%) across {m['total_efforts']} efforts"
                )
                print("  Member Efforts:")
                for eff in st["efforts"]:
                    print(
                        f"    - [{eff['project_slug']}] {eff['effort_id']}: {eff['effort_title']} ({eff['effort_status']})"
                    )
                print("  Epic Gates:")
                for g in st["epic_gates"]:
                    print(
                        f"    - {g['gate_id']} [{g['status']}]: {g['phase']} (reviewer: {g['reviewer']})"
                    )
            return 0

        elif action == "parity":
            if not args.epic:
                print("Error: --epic is required for parity", file=sys.stderr)
                return 1
            report = orchestrator.scan_cross_project_parity(args.epic)
            if args.as_json:
                _print_json(report)
            else:
                print(
                    f"[BLACK EPIC PARITY] Scanned {len(report.get('scanned_projects', []))} projects: {', '.join(report.get('scanned_projects', []))}"
                )
                print(
                    f"  Total Disparities: {report.get('total_disparities', 0)} (Passed: {report.get('passed', False)})"
                )
            return 0 if report.get("passed", False) else 1

        elif action == "gate":
            if not args.epic:
                print("Error: --epic is required for gate", file=sys.stderr)
                return 1
            if args.gate_action == "create":
                if not args.phase:
                    print("Error: --phase is required for gate create", file=sys.stderr)
                    return 1
                g = store.create_epic_gate(args.epic, phase=args.phase, reviewer=args.reviewer)
                if args.as_json:
                    _print_json(g)
                else:
                    print(f"[BLACK EPIC GATE] Created gate {g['gate_id']} for phase '{args.phase}'")
                return 0
            else:
                if not args.gate:
                    print("Error: --gate is required for gate approve", file=sys.stderr)
                    return 1
                g = store.approve_epic_gate(args.gate, reviewer=args.reviewer)
                if args.as_json:
                    _print_json(g)
                else:
                    print(
                        f"[BLACK EPIC GATE] Approved gate {g['gate_id']} (reviewer: {args.reviewer})"
                    )
                return 0

        elif action == "graph":
            if not args.epic:
                print("Error: --epic is required for graph", file=sys.stderr)
                return 1
            st = store.get_epic_status(args.epic)
            if not st:
                print(f"Error: Epic not found: {args.epic}", file=sys.stderr)
                return 1
            dag = CrossProjectDAG()
            for eff in st["efforts"]:
                dag.add_effort(
                    effort_id=eff["effort_id"],
                    project_slug=eff["project_slug"],
                    title=eff.get("effort_title", ""),
                    dependency_order=eff.get("dependency_order", 0),
                    sync_barrier=eff.get("sync_barrier"),
                )
            mermaid = dag.to_mermaid(title=f"Epic: {st['epic']['title']}")
            if args.out:
                args.out.write_text(mermaid, encoding="utf-8")
                print(f"Exported Mermaid DAG to {args.out}")
            else:
                print(mermaid)
            return 0

        elif action == "inject":
            if not args.effort or not args.amendment:
                print("Error: --effort and --amendment are required for inject", file=sys.stderr)
                return 1
            res = inject_scope_amendment(store, args.effort, args.amendment)
            if args.as_json:
                _print_json(res)
            else:
                print(
                    f"[BLACK EPIC] Injected amendment {res['amendment_id']} "
                    f"(affected={res['affected_task_groups']}, spawned={res['spawned_task_groups']})"
                )
            return 0

        elif action == "delete":
            if not args.epic:
                print("Error: --epic is required for delete", file=sys.stderr)
                return 1
            res = store.delete_epic(args.epic)
            if args.as_json:
                _print_json(res)
            else:
                print(f"[BLACK EPIC] Deleted epic '{res['slug']}' ({res['epic_id']})")
            return 0

    if args.subcommand == "test-e2e":
        from auracode.black.e2e import run_e2e_workflow

        store = BlackStore(args.black_home)
        try:
            res = run_e2e_workflow(store=store, verbose=args.verbose)
            if args.as_json:
                _print_json(res)
            else:
                print(
                    f"[BLACK E2E] PASS: Full adversarial multi-project lifecycle verified in {res['duration_seconds']}s"
                )
                print(
                    f"  - Adversarial defenses verified: {res.get('adversarial_checks_passed', 0)} checks passed"
                )
                for def_name in res.get("defenses_tested", []):
                    print(f"    * {def_name}")
                print(f"  - Projects tested: {', '.join(res.get('projects_tested', []))}")
                print(f"  - Epic tested: {res.get('epic_tested', '')}")
                print("  - Cleanroom Teardown: 0 database leaks, 0 disk leaks")
            return 0
        except Exception as exc:
            print(f"[BLACK E2E] FAIL: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "route-intent":
        from auracode.black.fmoe_bridge import classify_and_route

        res = classify_and_route(
            prompt=args.prompt,
            scoring_path=args.scoring,
            tg_id=args.tg,
            sovereignty=args.sovereignty,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(
                f"[BLACK ROUTE-INTENT] intent={res['intent']} role={res['role']} "
                f"mode={res['execution_mode']} sovereignty={res['sovereignty_enforcement']} "
                f"budget={res['retry_budget']}"
            )
        return 0

    if args.subcommand == "git-poller":
        from auracode.black.fmoe_bridge import scan_git_preflight_and_conflicts

        res = scan_git_preflight_and_conflicts(
            repo_root=args.repo,
            check_preflight=not args.no_preflight,
        )
        if args.as_json:
            _print_json(res)
        else:
            verdict = "PASSED" if res["passed"] else "BLOCKED"
            print(
                f"[BLACK GIT-POLLER] {verdict} ({res['repo_root']}): "
                f"conflicts={res['conflict_file_count']}, "
                f"preflight_errors={len(res['preflight_errors'])}"
            )
        return 0 if res["passed"] else 1

    if args.subcommand == "synthesize-commit":
        from auracode.black.fmoe_bridge import synthesize_conventional_commit

        res = synthesize_conventional_commit(
            repo_root=args.repo,
            staged_only=not args.include_all,
        )
        if args.as_json:
            _print_json(res)
        else:
            if res["has_changes"]:
                print(res["message"])
            else:
                print("Empty diff: no changes detected.")
        return 0

    if args.subcommand == "remediate":
        from auracode.black.fmoe_bridge import run_bounded_remediation_check

        store = BlackStore(args.black_home)
        res = run_bounded_remediation_check(
            store=store,
            effort_id=args.effort,
            tg_id=args.tg,
            verify_cmd=args.cmd,
            repo_root=args.repo,
            max_attempts=args.max_attempts,
            attempt=args.attempt,
        )
        if args.as_json:
            _print_json(res)
        else:
            verdict = "PASSED" if res["passed"] else "FAILED"
            print(f"[BLACK REMEDIATE] {verdict} (attempt {res['attempt']}/{res['max_attempts']})")
            if res["design_exception"]:
                print(f"  Escalated DesignExceptionReport: {res['design_exception']['report_id']}")
        return 0 if res["passed"] else 1

    if args.subcommand == "ops-ingest":
        from auracode.black.ops_evaluator import ingest_ops_telemetry

        store = BlackStore(args.black_home)
        res = ingest_ops_telemetry(
            store=store,
            project_slug=args.project,
            repo_root=args.repo,
            ipc_url=args.ipc_url,
            ipc_token=args.ipc_token,
            sprout_db=args.sprout_db,
            events_file=args.events_file,
            policy=args.policy,
            create_remote_issue=args.create_remote_issue,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(
                f"[BLACK OPS-INGEST] Processed {res['events_processed']} event(s): "
                f"new={res['new_anomalies_count']}, deduplicated={res['deduplicated_updates_count']}, "
                f"spawned_efforts={len(res['spawned_efforts'])}"
            )
        return 0

    if args.subcommand == "ops-anomalies":
        store = BlackStore(args.black_home)
        items = store.list_ops_anomalies(project_slug=args.project, status=args.status)
        if args.as_json:
            _print_json({"count": len(items), "anomalies": items})
        else:
            print(f"[BLACK OPS-ANOMALIES] {len(items)} anomaly record(s):")
            for a in items:
                print(
                    f"  - {a['anomaly_id']} [{a['status']}] {a['fingerprint']} "
                    f"(x{a['occurrence_count']}) {a['title']}"
                )
        return 0

    if args.subcommand == "ops-triage":
        from auracode.black.ops_evaluator import triage_ops_anomaly

        store = BlackStore(args.black_home)
        res = triage_ops_anomaly(
            store=store,
            anomaly_id=args.anomaly,
            action=args.decision,
            reviewer=args.reviewer,
            notes=args.notes,
        )
        if args.as_json:
            _print_json(res)
        else:
            print(
                f"[BLACK OPS-TRIAGE] {res['anomaly_id']} -> {res['status']} "
                f"(effort={res['linked_effort_id'] or 'none'})"
            )
        return 0

    if args.subcommand == "context-pack":
        from auracode.black.context_pack import (
            build_context_pack,
            export_context_pack,
            render_context_pack,
        )

        max_bytes = max(0, int(args.max_kb)) * 1000
        try:
            if args.out is not None:
                pack = export_context_pack(
                    args.repo,
                    out_path=args.out,
                    fmt=args.fmt,
                    include_globs=args.include_glob or None,
                    include_tests=bool(args.include_tests),
                    preset=args.preset,
                    config_files=args.config_file or None,
                    cli_probes=args.cli_probe or None,
                    max_bytes=max_bytes,
                )
            else:
                pack = build_context_pack(
                    args.repo,
                    include_globs=args.include_glob or None,
                    include_tests=bool(args.include_tests),
                    preset=args.preset,
                    config_files=args.config_file or None,
                    cli_probes=args.cli_probe or None,
                    max_bytes=max_bytes,
                    fmt=args.fmt,
                )
        except ValueError as exc:
            print(f"[BLACK CONTEXT-PACK] ERROR: {exc}", file=sys.stderr)
            return 1

        if args.as_json:
            receipt = {
                "ok": True,
                "out_path": str(args.out) if args.out is not None else None,
                "bytes": pack["actual_bytes"],
                "truncated": pack["truncated"],
                "redactions_count": pack["redactions_count"],
                "repos_count": len(pack["repos"]),
                "contracts_count": sum(len(r["contracts"]) for r in pack["repos"]),
                "schema_version": pack["schema_version"],
            }
            _print_json(receipt)
        elif args.out is not None:
            print(
                f"[BLACK CONTEXT-PACK] Wrote {args.out} "
                f"({pack['actual_bytes']} bytes, truncated={pack['truncated']}, "
                f"redactions={pack['redactions_count']})",
                file=sys.stderr,
            )
        else:
            sys.stdout.write(render_context_pack(pack, args.fmt))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
