"""BLACK Framework Workspace Integrity, Health Check & Self-Repair Engine (black doctor).

Verifies state store integrity, SQLite journal modes, git pre-push hooks, schema registries,
and preflight health, with automated self-repair capabilities.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from black_framework.hooks import install_pre_push_hook, verify_hook_installed
from black_framework.preflight_audit import run_preflight
from black_framework.store import BlackStore, resolve_black_home


def run_doctor(
    root: Path | str = ".",
    repair: bool = False,
    black_home: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run full system health checks on workspace and state store."""
    repo_root = Path(root).resolve()
    checks: list[dict[str, Any]] = []
    repairs_applied: list[str] = []
    overall_ok = True

    # 1. Python Environment Check
    py_ver = sys.version_info
    py_ok = py_ver.major == 3 and py_ver.minor >= 11
    checks.append(
        {
            "name": "Python Environment",
            "ok": py_ok,
            "detail": f"Python {py_ver.major}.{py_ver.minor}.{py_ver.micro} (>=3.11 required)",
        }
    )
    if not py_ok:
        overall_ok = False

    # 2. State Store & Database Integrity
    store_home = resolve_black_home(black_home)
    db_path = store_home / "black.db"
    store_ok = True
    db_detail = f"Store home at {store_home}"

    if not store_home.is_dir():
        if repair:
            store_home.mkdir(parents=True, exist_ok=True)
            repairs_applied.append(f"Created state store directory: {store_home}")
        else:
            store_ok = False
            db_detail += " (directory missing)"

    if db_path.is_file():
        conn = None
        try:
            conn = sqlite3.connect(str(db_path))
            cur = conn.cursor()
            cur.execute("PRAGMA integrity_check")
            row = cur.fetchone()
            cur.execute("PRAGMA journal_mode")
            j_mode = cur.fetchone()[0]
            if row and row[0] == "ok":
                db_detail += f" — SQLite integrity OK (journal_mode={j_mode})"
            else:
                store_ok = False
                db_detail += f" — SQLite integrity issue: {row}"
        except (sqlite3.Error, OSError) as exc:
            store_ok = False
            db_detail += f" — SQLite error: {exc}"
        finally:
            if conn is not None:
                conn.close()
    else:
        # Initialize store if repair is requested or note ready for init
        if repair:
            try:
                BlackStore(store_home)
                repairs_applied.append(f"Initialized SQLite state store at {db_path}")
                db_detail += " (initialized)"
            except (sqlite3.Error, OSError) as exc:
                store_ok = False
                db_detail += f" (init failed: {exc})"
        else:
            db_detail += " (black.db not yet created; will initialize on first effort)"

    checks.append(
        {
            "name": "State Store (black.db)",
            "ok": store_ok,
            "detail": db_detail,
        }
    )
    if not store_ok:
        overall_ok = False

    # 3. Git Repository & Pre-Push Hook
    git_dir = repo_root / ".git"
    git_ok = git_dir.is_dir()
    hook_installed = False

    if git_ok:
        hook_installed = verify_hook_installed(repo_root)
        if not hook_installed and repair:
            try:
                install_pre_push_hook(repo_root)
                hook_installed = True
                repairs_applied.append("Installed blocking BLACK pre-push hook")
            except (subprocess.SubprocessError, OSError):
                pass
        hook_detail = (
            "Installed & active"
            if hook_installed
            else "Not installed (Run 'black doctor --repair' or 'black install-hooks')"
        )
        checks.append(
            {
                "name": "Git Pre-Push Hook",
                "ok": hook_installed,
                "detail": hook_detail,
            }
        )
        if not hook_installed and not repair:
            # Advisory rather than fatal if just checking a non-git folder
            pass
    else:
        checks.append(
            {
                "name": "Git Repository",
                "ok": True,
                "detail": f"No .git found at {repo_root} (standalone mode)",
            }
        )

    # 4. Bundled Schema Registry
    from black_framework.registry import load_registry

    registry_ok = True
    reg_detail = "Schemas and profile definitions loaded"
    try:
        reg = load_registry()
        profiles = reg.get("profiles", [])
        profiles_count = len(profiles) if isinstance(profiles, list | dict) else 0
        reg_detail += f" ({profiles_count} profiles active)"
    except (OSError, ValueError, KeyError) as exc:
        registry_ok = False
        reg_detail = f"Registry load error: {exc}"
        overall_ok = False

    checks.append(
        {
            "name": "Framework Registry",
            "ok": registry_ok,
            "detail": reg_detail,
        }
    )

    # 5. Preflight Scan
    pf_code, pf_issues, scanned_count = run_preflight(repo_root)
    blocking_errs = [i for i in pf_issues if not i.startswith("[WARNING]")]
    pf_ok = len(blocking_errs) == 0
    checks.append(
        {
            "name": "Polyglot Preflight & Security",
            "ok": pf_ok,
            "detail": f"Scanned {scanned_count} files ({len(blocking_errs)} blocking errors, {len(pf_issues) - len(blocking_errs)} warnings)",
        }
    )
    if not pf_ok:
        overall_ok = False

    # 6. AuraSprout Deployment (Optional)
    from black_framework.sprout import check_sprout_deployment

    sprout_ok, sprout_detail, sprout_payload = check_sprout_deployment(repo_root, repair=repair)
    if sprout_payload.get("repairs_applied"):
        repairs_applied.extend(sprout_payload["repairs_applied"])
    checks.append(
        {
            "name": "AuraSprout Deployment (Optional)",
            "ok": sprout_ok,
            "detail": sprout_detail,
        }
    )

    # 7. Code-vs-Docs Capability Catalog Parity (Advisory)
    from black_framework.parity import scan_code_doc_parity

    parity_rep = scan_code_doc_parity(repo_root, persist_catalog=False)
    disp_cnt = parity_rep.get("disparities_count", 0)
    cat_info = parity_rep.get("code_catalog", {})
    parity_detail = (
        f"{cat_info.get('cli_command_count', 0)} CLI commands, "
        f"{cat_info.get('source_module_count', 0)} modules, "
        f"{cat_info.get('schema_count', 0)} schemas, "
        f"{cat_info.get('tests', {}).get('test_function_count', 0)} tests — "
        f"{disp_cnt} code-vs-doc disparities detected (run 'black parity --json' to inspect)"
    )
    checks.append(
        {
            "name": "Code-vs-Docs Capability Catalog",
            "ok": True,
            "detail": parity_detail,
            "disparities_count": disp_cnt,
        }
    )

    # 8. Cross-Cutting Dependency & CVE Hygiene (KI-002)
    from black_framework.security_scan import run_cve_scan

    cve_code, cve_rep = run_cve_scan(repo_root, offline=True)
    cve_ok = cve_code == 0
    ecosystems_str = ", ".join(cve_rep["ecosystems_detected"]) or "none"
    ci_note = "CI CVE step active" if cve_rep["ci_cve_step_present"] else "no CI CVE step detected"
    cve_detail = (
        f"ecosystems=[{ecosystems_str}], deps={cve_rep['dependencies_count']}, "
        f"vulns={len(cve_rep['vulnerabilities'])}, {ci_note}"
    )
    checks.append(
        {
            "name": "Dependency & CVE Hygiene",
            "ok": cve_ok,
            "detail": cve_detail,
        }
    )
    if not cve_ok:
        overall_ok = False

    summary = "ALL SYSTEMS NOMINAL" if overall_ok else "ISSUES DETECTED"
    code = 0 if overall_ok else 1

    report = {
        "status": "PASS" if overall_ok else "FAIL",
        "summary": summary,
        "repo_root": str(repo_root),
        "black_home": str(store_home),
        "checks": checks,
        "repaired": repairs_applied,
    }

    return code, report
