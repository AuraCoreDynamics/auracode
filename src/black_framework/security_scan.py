"""Cross-cutting dependency & CVE vulnerability scanner for BLACK Framework (KI-002).

Pure Python standard library. Discovers project ecosystems and declared dependencies
from project configuration files (`pyproject.toml`, `requirements*.txt`, `*.csproj`,
`Directory.Packages.props`, `package.json`, `package-lock.json`), reads optional
per-project security policies from `.black-security.json` or `[tool.black.security]`,
validates CI CVE coverage, checks optional offline advisory databases, and invokes
installed native scanners (`pip-audit`, `dotnet`, `npm`, `trivy`) when available.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
    "unknown": 0,
}

_EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
    "bin",
    "obj",
}

_PY_DEP_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(.*)$")
_PY_VER_SPEC_RE = re.compile(r"(==|~=|>=|<=|!=|>|<)\s*([A-Za-z0-9_.+-]+)")
_CI_CVE_KEYWORDS = (
    "trivy",
    "pip-audit",
    "pip_audit",
    "grype",
    "osv-scanner",
    "npm audit",
    "dotnet list",
    "--vulnerable",
    "cve-scan",
    "codeql",
)


def _normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def _normalize_severity(raw: str | None) -> str:
    val = str(raw or "unknown").strip().lower()
    if val in ("critical", "high", "medium", "low"):
        return val
    if val in ("moderate",):
        return "medium"
    return "unknown"


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    cleaned = raw.strip().lstrip("vV")
    nums = [int(m) for m in re.findall(r"\d+", cleaned.split("+", 1)[0].split("-", 1)[0])]
    return tuple(nums) if nums else (0,)


def _spec_potentially_vulnerable(
    spec: str, fixed_version: str | None, affected_versions: list[str] | None
) -> bool:
    """Evaluate deterministically whether a dependency constraint permits a vulnerable version."""
    spec_str = (spec or "").strip()
    if affected_versions:
        exact = _PY_VER_SPEC_RE.search(spec_str)
        if exact and exact.group(1) == "==":
            return exact.group(2) in affected_versions
        if not spec_str:
            return True

    if not fixed_version:
        return True

    fixed_t = _parse_version_tuple(fixed_version)
    specs = _PY_VER_SPEC_RE.findall(spec_str)
    if not specs:
        return True

    for op, ver in specs:
        ver_t = _parse_version_tuple(ver)
        if op == "==":
            return ver_t < fixed_t
        if op in (">=", ">") and ver_t >= fixed_t:
            return False
        if op == "~=" and ver_t >= fixed_t:
            return False
    return True


def load_security_policy(repo_root: Path) -> tuple[dict[str, Any], str]:
    """Load per-project security policy from `.black-security.json` or `[tool.black.security]`."""
    policy: dict[str, Any] = {
        "fail_on_severity": "high",
        "ignore_ids": [],
        "offline_advisories_file": None,
        "require_scanner": False,
        "require_ci_scan": False,
    }
    source = "default"

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            sec = data.get("tool", {}).get("black", {}).get("security")
            if isinstance(sec, dict):
                policy.update(sec)
                source = "pyproject.toml:[tool.black.security]"
        except (OSError, tomllib.TOMLDecodeError):
            pass

    cfg_file = repo_root / ".black-security.json"
    if cfg_file.is_file():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                policy.update(data)
                source = ".black-security.json"
        except (OSError, json.JSONDecodeError):
            pass

    policy["fail_on_severity"] = _normalize_severity(policy.get("fail_on_severity", "high"))
    if policy["fail_on_severity"] == "unknown":
        policy["fail_on_severity"] = "high"
    policy["ignore_ids"] = [
        str(i).strip() for i in (policy.get("ignore_ids") or []) if str(i).strip()
    ]
    return policy, source


def discover_project_dependencies(repo_root: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Discover ecosystems and declared dependencies across Python, .NET, and Node configs."""
    ecosystems: set[str] = set()
    deps: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(eco: str, name: str, spec: str, source: str) -> None:
        ecosystems.add(eco)
        key = (eco, _normalize_pkg_name(name), spec.strip())
        if key not in seen:
            seen.add(key)
            deps.append(
                {
                    "ecosystem": eco,
                    "name": name.strip(),
                    "spec": spec.strip(),
                    "source": source,
                }
            )

    def _add_py_req(raw: str, source: str) -> None:
        cleaned = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if not cleaned or cleaned.startswith("-"):
            return
        m = _PY_DEP_RE.match(cleaned)
        if m:
            _add("python", m.group(1), m.group(2), source)

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        ecosystems.add("python")
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            proj = data.get("project", {})
            for raw in proj.get("dependencies", []) or []:
                if isinstance(raw, str):
                    _add_py_req(raw, "pyproject.toml")
            for group, items in (proj.get("optional-dependencies") or {}).items():
                if isinstance(items, list):
                    for raw in items:
                        if isinstance(raw, str):
                            _add_py_req(raw, f"pyproject.toml[{group}]")
        except (OSError, tomllib.TOMLDecodeError):
            pass

    for req_file in sorted(repo_root.glob("requirements*.txt")):
        ecosystems.add("python")
        try:
            for line in req_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                _add_py_req(line, req_file.name)
        except OSError:
            pass

    for p in sorted(repo_root.rglob("*")):
        if not p.is_file() or any(
            part in _EXCLUDED_DIRS for part in p.relative_to(repo_root).parts
        ):
            continue
        if p.suffix.lower() == ".csproj" or p.name == "Directory.Packages.props":
            ecosystems.add("dotnet")
            try:
                root_xml = ET.fromstring(p.read_text(encoding="utf-8", errors="ignore"))
                rel = p.relative_to(repo_root).as_posix()
                for elem in root_xml.iter():
                    tag = elem.tag.rsplit("}", 1)[-1]
                    if tag in ("PackageReference", "PackageVersion"):
                        pkg = elem.attrib.get("Include") or elem.attrib.get("Update")
                        ver = elem.attrib.get("Version") or ""
                        if pkg:
                            _add("dotnet", pkg, f"=={ver}" if ver else "", rel)
            except (ET.ParseError, OSError):
                pass
        elif p.name == "package.json":
            ecosystems.add("node")
            try:
                pkg_json = json.loads(p.read_text(encoding="utf-8"))
                rel = p.relative_to(repo_root).as_posix()
                for sec_name in ("dependencies", "devDependencies"):
                    sec = pkg_json.get(sec_name)
                    if isinstance(sec, dict):
                        for name, ver in sec.items():
                            _add("node", str(name), str(ver), f"{rel}:{sec_name}")
            except (json.JSONDecodeError, OSError):
                pass

    return sorted(ecosystems), deps


def detect_ci_cve_step(repo_root: Path) -> bool:
    """Return True if any CI workflow configures a CVE/vulnerability scanning step."""
    candidates: list[Path] = []
    wf_dir = repo_root / ".github" / "workflows"
    if wf_dir.is_dir():
        candidates.extend(sorted(wf_dir.glob("*.yml")))
        candidates.extend(sorted(wf_dir.glob("*.yaml")))
    gitlab = repo_root / ".gitlab-ci.yml"
    if gitlab.is_file():
        candidates.append(gitlab)

    for wf in candidates:
        try:
            text = wf.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        if "aquasecurity/trivy-action@0.28.0" in text:
            continue
        if any(kw in text for kw in _CI_CVE_KEYWORDS):
            return True
    return False


def _scan_offline_advisories(
    deps: list[dict[str, str]], advisories_file: Path
) -> list[dict[str, Any]]:
    raw = json.loads(advisories_file.read_text(encoding="utf-8"))
    records = raw.get("advisories", raw) if isinstance(raw, dict) else raw
    if not isinstance(records, list):
        raise ValueError(f"Invalid advisories schema in {advisories_file}")

    findings: list[dict[str, Any]] = []
    for adv in records:
        if not isinstance(adv, dict):
            continue
        adv_pkg = _normalize_pkg_name(str(adv.get("package", "")))
        adv_eco = str(adv.get("ecosystem", "")).strip().lower()
        adv_id = str(adv.get("id") or adv.get("cve") or "UNKNOWN-ADV").strip()
        sev = _normalize_severity(adv.get("severity"))
        fixed = adv.get("fixed_version") or adv.get("fixedVersion")
        affected = adv.get("affected_versions") or adv.get("affectedVersions")
        summary = str(adv.get("summary") or "").strip()

        for dep in deps:
            if _normalize_pkg_name(dep["name"]) != adv_pkg:
                continue
            if adv_eco and dep["ecosystem"] != adv_eco:
                continue
            if _spec_potentially_vulnerable(
                dep["spec"],
                str(fixed) if fixed else None,
                [str(v) for v in affected] if isinstance(affected, list) else None,
            ):
                findings.append(
                    {
                        "id": adv_id,
                        "package": dep["name"],
                        "version": dep["spec"] or "*",
                        "fixed_version": str(fixed) if fixed else None,
                        "severity": sev,
                        "ecosystem": dep["ecosystem"],
                        "scanner": "offline-advisory-db",
                        "summary": summary,
                    }
                )
    return findings


def _run_trivy_scan(repo_root: Path) -> tuple[bool, list[dict[str, Any]], str | None]:
    trivy_bin = shutil.which("trivy")
    if not trivy_bin:
        return False, [], None
    proc = subprocess.run(
        [trivy_bin, "fs", "--format", "json", "--quiet", str(repo_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if not proc.stdout.strip():
        return True, [], proc.stderr.strip() or None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return True, [], f"trivy JSON parse error: {exc}"

    findings: list[dict[str, Any]] = []
    for res in payload.get("Results") or []:
        eco = str(res.get("Type") or "unknown")
        for vuln in res.get("Vulnerabilities") or []:
            findings.append(
                {
                    "id": str(vuln.get("VulnerabilityID") or "UNKNOWN"),
                    "package": str(vuln.get("PkgName") or ""),
                    "version": str(vuln.get("InstalledVersion") or ""),
                    "fixed_version": vuln.get("FixedVersion"),
                    "severity": _normalize_severity(vuln.get("Severity")),
                    "ecosystem": eco,
                    "scanner": "trivy",
                    "summary": str(vuln.get("Title") or vuln.get("Description") or "")[:240],
                }
            )
    return True, findings, None


def _run_pip_audit_scan(repo_root: Path) -> tuple[bool, list[dict[str, Any]], str | None]:
    pip_audit_bin = shutil.which("pip-audit")
    cmd_base: list[str] | None = [pip_audit_bin] if pip_audit_bin else None
    if cmd_base is None:
        probe = subprocess.run(
            [sys.executable, "-m", "pip_audit", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if probe.returncode == 0:
            cmd_base = [sys.executable, "-m", "pip_audit"]
    if cmd_base is None:
        return False, [], None

    req_file = repo_root / "requirements.txt"
    cmd = [*cmd_base, "--format", "json"]
    if req_file.is_file():
        cmd.extend(["-r", str(req_file)])

    proc = subprocess.run(
        cmd, cwd=str(repo_root), capture_output=True, text=True, timeout=120, check=False
    )
    if not proc.stdout.strip():
        return True, [], proc.stderr.strip() or None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return True, [], f"pip-audit JSON parse error: {exc}"

    findings: list[dict[str, Any]] = []
    deps = payload.get("dependencies", []) if isinstance(payload, dict) else payload
    if isinstance(deps, list):
        for dep in deps:
            if not isinstance(dep, dict):
                continue
            for vuln in dep.get("vulns") or []:
                fix_vers = vuln.get("fix_versions") or []
                findings.append(
                    {
                        "id": str(vuln.get("id") or "UNKNOWN"),
                        "package": str(dep.get("name") or ""),
                        "version": str(dep.get("version") or ""),
                        "fixed_version": str(fix_vers[0]) if fix_vers else None,
                        "severity": _normalize_severity(vuln.get("severity") or "high"),
                        "ecosystem": "python",
                        "scanner": "pip-audit",
                        "summary": str(vuln.get("description") or "")[:240],
                    }
                )
    return True, findings, None


def _run_dotnet_scan(repo_root: Path) -> tuple[bool, list[dict[str, Any]], str | None]:
    dotnet_bin = shutil.which("dotnet")
    if not dotnet_bin:
        return False, [], None
    targets = (
        sorted(repo_root.glob("*.sln"))
        or sorted(repo_root.glob("*.slnx"))
        or sorted(repo_root.rglob("*.csproj"))
    )
    if not targets:
        return False, [], None
    proc = subprocess.run(
        [dotnet_bin, "list", str(targets[0]), "package", "--vulnerable", "--format", "json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if not proc.stdout.strip():
        return True, [], proc.stderr.strip() or None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return True, [], f"dotnet list JSON parse error: {exc}"

    findings: list[dict[str, Any]] = []
    for proj in payload.get("projects") or []:
        for fw in proj.get("frameworks") or []:
            for pkg_list_key in ("topLevelPackages", "transitivePackages"):
                for pkg in fw.get(pkg_list_key) or []:
                    for vuln in pkg.get("vulnerabilities") or []:
                        findings.append(
                            {
                                "id": str(
                                    vuln.get("advisoryurl") or vuln.get("id") or "DOTNET-ADV"
                                ),
                                "package": str(pkg.get("id") or ""),
                                "version": str(pkg.get("resolvedVersion") or ""),
                                "fixed_version": None,
                                "severity": _normalize_severity(vuln.get("severity")),
                                "ecosystem": "dotnet",
                                "scanner": "dotnet-list-vulnerable",
                                "summary": str(vuln.get("advisoryurl") or ""),
                            }
                        )
    return True, findings, None


def _run_npm_audit_scan(repo_root: Path) -> tuple[bool, list[dict[str, Any]], str | None]:
    npm_bin = shutil.which("npm")
    if not npm_bin or not (repo_root / "package-lock.json").is_file():
        return False, [], None
    proc = subprocess.run(
        [npm_bin, "audit", "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if not proc.stdout.strip():
        return True, [], proc.stderr.strip() or None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return True, [], f"npm audit JSON parse error: {exc}"

    findings: list[dict[str, Any]] = []
    for pkg_name, vuln_obj in (payload.get("vulnerabilities") or {}).items():
        if not isinstance(vuln_obj, dict):
            continue
        findings.append(
            {
                "id": str(vuln_obj.get("name") or pkg_name),
                "package": str(pkg_name),
                "version": str(vuln_obj.get("range") or ""),
                "fixed_version": None,
                "severity": _normalize_severity(vuln_obj.get("severity")),
                "ecosystem": "node",
                "scanner": "npm-audit",
                "summary": "",
            }
        )
    return True, findings, None


def run_cve_scan(
    root: Path | str = ".",
    *,
    advisories_file: Path | str | None = None,
    fail_on_severity: str | None = None,
    offline: bool = False,
    require_scanner: bool | None = None,
    require_ci_scan: bool | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run cross-cutting dependency & CVE vulnerability checks for a repository."""
    repo_root = Path(root).expanduser().resolve()
    policy, config_source = load_security_policy(repo_root)
    effective_threshold = _normalize_severity(fail_on_severity or policy["fail_on_severity"])
    if effective_threshold == "unknown":
        effective_threshold = "high"

    req_scanner = bool(policy["require_scanner"]) if require_scanner is None else require_scanner
    req_ci = bool(policy["require_ci_scan"]) if require_ci_scan is None else require_ci_scan

    ecosystems, deps = discover_project_dependencies(repo_root)
    ci_cve_present = detect_ci_cve_step(repo_root)

    scanners_run: list[str] = []
    scanners_missing: list[str] = []
    scanner_errors: list[str] = []
    raw_findings: list[dict[str, Any]] = []

    adv_path_raw = (
        advisories_file
        or os.environ.get("BLACK_ADVISORY_DB")
        or policy.get("offline_advisories_file")
    )
    if adv_path_raw:
        adv_path = Path(adv_path_raw)
        if not adv_path.is_absolute():
            adv_path = (repo_root / adv_path).resolve()
        if adv_path.is_file():
            scanners_run.append("offline-advisory-db")
            raw_findings.extend(_scan_offline_advisories(deps, adv_path))
        else:
            scanner_errors.append(f"Advisory file not found: {adv_path}")

    if not offline:
        trivy_ok, trivy_vulns, trivy_err = _run_trivy_scan(repo_root)
        if trivy_ok:
            scanners_run.append("trivy")
            raw_findings.extend(trivy_vulns)
            if trivy_err:
                scanner_errors.append(trivy_err)
        else:
            scanners_missing.append("trivy")

        if "python" in ecosystems:
            pa_ok, pa_vulns, pa_err = _run_pip_audit_scan(repo_root)
            if pa_ok:
                scanners_run.append("pip-audit")
                raw_findings.extend(pa_vulns)
                if pa_err:
                    scanner_errors.append(pa_err)
            else:
                scanners_missing.append("pip-audit")

        if "dotnet" in ecosystems:
            dn_ok, dn_vulns, dn_err = _run_dotnet_scan(repo_root)
            if dn_ok:
                scanners_run.append("dotnet-list-vulnerable")
                raw_findings.extend(dn_vulns)
                if dn_err:
                    scanner_errors.append(dn_err)
            else:
                scanners_missing.append("dotnet-list-vulnerable")

        if "node" in ecosystems:
            nm_ok, nm_vulns, nm_err = _run_npm_audit_scan(repo_root)
            if nm_ok:
                scanners_run.append("npm-audit")
                raw_findings.extend(nm_vulns)
                if nm_err:
                    scanner_errors.append(nm_err)
            else:
                scanners_missing.append("npm-audit")

    ignore_set = {i.upper() for i in policy["ignore_ids"]}
    active_vulns: list[dict[str, Any]] = []
    ignored_vulns: list[dict[str, Any]] = []
    for item in raw_findings:
        if str(item.get("id", "")).upper() in ignore_set:
            ignored_vulns.append(item)
        else:
            active_vulns.append(item)

    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "unknown": 0}
    for v in active_vulns:
        sev = _normalize_severity(v.get("severity"))
        counts[sev] = counts.get(sev, 0) + 1

    threshold_rank = SEVERITY_RANK[effective_threshold]
    failing_vulns = [
        v
        for v in active_vulns
        if SEVERITY_RANK[_normalize_severity(v.get("severity"))] >= threshold_rank
    ]

    passed = len(failing_vulns) == 0
    if req_scanner and not scanners_run:
        passed = False
    if req_ci and not ci_cve_present:
        passed = False
    if scanner_errors and (req_scanner or advisories_file is not None):
        passed = False

    report = {
        "status": "PASS" if passed else "FAIL",
        "repo_root": str(repo_root),
        "config_source": config_source,
        "fail_on_severity": effective_threshold,
        "ecosystems_detected": ecosystems,
        "dependencies_count": len(deps),
        "dependencies": deps,
        "ci_cve_step_present": ci_cve_present,
        "scanners_run": scanners_run,
        "scanners_missing": scanners_missing,
        "scanner_errors": scanner_errors,
        "vulnerabilities": active_vulns,
        "ignored_vulnerabilities": ignored_vulns,
        "summary_counts": counts,
    }
    return (0 if passed else 1), report
