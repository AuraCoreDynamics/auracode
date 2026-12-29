"""Deterministic Code-vs-Docs Capability Catalog & WAL Parity Scanner (v1.2).

Extracts a structured Code Capability Catalog (AST CLI commands, modules, schemas,
packs, test function counts, version declarations, and root script hygiene) and
compares it against a Documentation & Skill Claim Catalog (quantitative claims,
module map tables, numbered summary tables, skill command coverage, and WAL entries).
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auracode.black.preflight_audit import discover_source_files, discover_test_files
from auracode.black.store import BlackStore, _atomic_write_text, _slugify

_VERSION_TAG_RE = re.compile(r"\bv(\d+\.\d+(?:\.\d+)?)\b", re.IGNORECASE)
_SCHEMA_VERSION_RE = re.compile(
    r"""^\s*schema_version:\s*["']?(\d+\.\d+(?:\.\d+)?)["']?""", re.MULTILINE
)
_CLI_COUNT_CLAIM_RE = re.compile(r"\b(\d+)-command\s+`?[A-Za-z0-9_-]+`?\s+CLI\b", re.IGNORECASE)
_SCHEMA_COUNT_CLAIM_RE = re.compile(r"\b(\d+)\s+JSON\s+Schemas\b", re.IGNORECASE)
_TEST_BADGE_CLAIM_RE = re.compile(
    r"(?:Tests:\s*(\d+)\s*Passed|tests-(\d+)%20passed)",
    re.IGNORECASE,
)
_SUMMARY_ROW_NUM_RE = re.compile(r"^\s*\|\s*\*\*(\d+)\*\*\s*\|", re.MULTILINE)
_DETAIL_HEADING_NUM_RE = re.compile(r"^###\s+(\d+)\.\s+(.+)$", re.MULTILINE)
_MODULE_TOKEN_RE = re.compile(r"\b([a-zA-Z0-9_]+\.py)\b")
_SCHEMA_TOKEN_RE = re.compile(r"\b([a-zA-Z0-9_.-]+\.schema\.json)\b")


def _extract_cli_commands_from_ast(cli_file: Path, repo_root: Path) -> list[dict[str, Any]]:
    """Extract subcommands registered via sub.add_parser(...) in a CLI Python file."""
    if not cli_file.is_file():
        return []
    rel = cli_file.relative_to(repo_root).as_posix()
    text = cli_file.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return []

    child_parser_vars: set[str] = set()
    nested_subparser_vars: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            target_var = node.targets[0].id
            if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
                if node.value.func.attr == "add_parser":
                    child_parser_vars.add(target_var)
                elif (
                    node.value.func.attr == "add_subparsers"
                    and isinstance(node.value.func.value, ast.Name)
                    and node.value.func.value.id in child_parser_vars
                ):
                    nested_subparser_vars.add(target_var)

    commands: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "add_parser" and node.args:
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id in nested_subparser_vars
                ):
                    continue
                first_arg = node.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    cmd_name = first_arg.value.strip()
                    if not cmd_name or cmd_name in seen:
                        continue
                    seen.add(cmd_name)
                    help_text = ""
                    for kw in node.keywords:
                        if (
                            kw.arg == "help"
                            and isinstance(kw.value, ast.Constant)
                            and isinstance(kw.value.value, str)
                        ):
                            help_text = kw.value.value.strip()
                    is_internal = cmd_name == "hook-dispatch" or help_text.lower().startswith(
                        "internal "
                    )
                    commands.append(
                        {
                            "name": cmd_name,
                            "file": rel,
                            "line": node.lineno,
                            "help": help_text,
                            "is_internal": is_internal,
                        }
                    )
    return sorted(commands, key=lambda c: c["name"])


def _count_ast_test_functions(repo_root: Path) -> dict[str, Any]:
    """Count all test_* functions/methods across the repository's test suite via AST."""
    test_files = discover_test_files(repo_root)
    total_funcs = 0
    per_file: list[dict[str, Any]] = []

    for tf in test_files:
        rel = tf.relative_to(repo_root).as_posix()
        if tf.suffix.lower() != ".py":
            continue
        text = tf.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError:
            continue
        count = sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
        )
        total_funcs += count
        per_file.append({"file": rel, "test_count": count})

    return {
        "test_file_count": len(test_files),
        "test_function_count": total_funcs,
        "files": per_file,
    }


def _find_canonical_version(repo_root: Path) -> tuple[str, dict[str, str]]:
    """Determine canonical package version from pyproject.toml, app.manifest.json, and __init__.py."""
    sources: dict[str, str] = {}
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            ver = str(data.get("project", {}).get("version", "")).strip()
            if ver:
                sources["pyproject.toml"] = ver
        except (tomllib.TOMLDecodeError, OSError, ValueError):
            pass

    app_manifest = repo_root / "app.manifest.json"
    if app_manifest.is_file():
        try:
            data = json.loads(app_manifest.read_text(encoding="utf-8"))
            ver = str(data.get("version", "")).strip()
            if ver:
                sources["app.manifest.json"] = ver
        except (json.JSONDecodeError, OSError, ValueError):
            pass

    for init_file in (
        sorted((repo_root / "src").glob("*/__init__.py")) if (repo_root / "src").is_dir() else []
    ):
        rel = init_file.relative_to(repo_root).as_posix()
        text = init_file.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"""__version__\s*=\s*["']([^"']+)["']""", text)
        if m:
            sources[rel] = m.group(1).strip()

    canonical = sources.get("pyproject.toml") or next(iter(sources.values()), "")
    return canonical, sources


def _scan_version_declarations(repo_root: Path, canonical_version: str) -> list[dict[str, Any]]:
    """Scan Python module docstrings, argparse descriptions, and registry YAML for version drift."""
    if not canonical_version:
        return []
    parts = canonical_version.split(".")
    major_minor = ".".join(parts[:2]) if len(parts) >= 2 else canonical_version
    drifts: list[dict[str, Any]] = []

    src_dir = repo_root / "src"
    if not src_dir.is_dir():
        return drifts

    for reg_yaml in sorted(src_dir.rglob("framework_registry.yaml")):
        rel = reg_yaml.relative_to(repo_root).as_posix()
        text = reg_yaml.read_text(encoding="utf-8", errors="ignore")
        first_line = text.splitlines()[0] if text.splitlines() else ""
        m_hdr = _VERSION_TAG_RE.search(first_line)
        m_schema = _SCHEMA_VERSION_RE.search(text)
        found_versions: list[str] = []
        if m_hdr and not m_hdr.group(1).startswith(major_minor):
            found_versions.append(f"header=v{m_hdr.group(1)}")
        if m_schema and not m_schema.group(1).startswith(major_minor):
            found_versions.append(f"schema_version={m_schema.group(1)}")
        if found_versions:
            drifts.append(
                {
                    "file": rel,
                    "line": 1,
                    "found": ", ".join(found_versions),
                    "expected": f"v{major_minor} / {canonical_version}",
                }
            )

    for py_file in sorted(src_dir.rglob("*.py")):
        rel = py_file.relative_to(repo_root).as_posix()
        text = py_file.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError:
            continue

        # Check module docstring
        doc = ast.get_docstring(tree, clean=False) or ""
        if doc:
            for m in _VERSION_TAG_RE.finditer(doc):
                ver_found = m.group(1)
                if not ver_found.startswith(major_minor):
                    drifts.append(
                        {
                            "file": rel,
                            "line": 1,
                            "found": f"docstring v{ver_found}",
                            "expected": f"v{major_minor}",
                        }
                    )

        # Check ArgumentParser description
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else ""
                )
                if fn_name == "ArgumentParser":
                    for kw in node.keywords:
                        if (
                            kw.arg == "description"
                            and isinstance(kw.value, ast.Constant)
                            and isinstance(kw.value.value, str)
                        ):
                            for m in _VERSION_TAG_RE.finditer(kw.value.value):
                                ver_found = m.group(1)
                                if not ver_found.startswith(major_minor):
                                    drifts.append(
                                        {
                                            "file": rel,
                                            "line": node.lineno,
                                            "found": f"ArgumentParser description v{ver_found}",
                                            "expected": f"v{major_minor}",
                                        }
                                    )

    return drifts


def _find_root_duplicate_scripts(repo_root: Path, pkg_modules: list[str]) -> list[dict[str, Any]]:
    """Detect root-level .py scripts that shadow/duplicate src/<pkg>/*.py modules or are untracked."""
    untracked: set[str] = set()
    if (repo_root / ".git").exists():
        try:
            res = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if line.startswith("?? "):
                        untracked.add(line[3:].strip())
        except (subprocess.SubprocessError, OSError):
            pass

    pkg_stems = {Path(m).stem: m for m in pkg_modules}
    findings: list[dict[str, Any]] = []
    for root_py in sorted(repo_root.glob("*.py")):
        name = root_py.name
        stem = root_py.stem
        matched_mod = None
        for p_stem, p_mod in pkg_stems.items():
            if stem == p_stem or stem.endswith(f"_{p_stem}"):
                matched_mod = p_mod
                break
        is_untracked = name in untracked
        if matched_mod or is_untracked:
            findings.append(
                {
                    "file": name,
                    "is_untracked": is_untracked,
                    "duplicates_module": matched_mod,
                }
            )
    return findings


def extract_code_catalog(repo_root: Path) -> dict[str, Any]:
    """Extract deterministic Code Capability Catalog from repository source, AST, schemas, and tests."""
    repo = repo_root.resolve()
    canonical_version, version_sources = _find_canonical_version(repo)

    cli_commands: list[dict[str, Any]] = []
    for cli_candidate in sorted(repo.rglob("cli.py")):
        rel_parts = cli_candidate.relative_to(repo).parts
        if any(p.startswith(".") or p in ("tests", "build", "dist") for p in rel_parts):
            continue
        cli_commands.extend(_extract_cli_commands_from_ast(cli_candidate, repo))

    source_modules: list[str] = []
    src_dir = repo / "src"
    if src_dir.is_dir():
        for py_file in sorted(src_dir.rglob("*.py")):
            if py_file.name in ("__init__.py", "__main__.py"):
                continue
            source_modules.append(py_file.name)

    schemas = sorted(
        p.name
        for p in repo.rglob("*.schema.json")
        if not any(
            part.startswith(".") or part in ("build", "dist") for part in p.relative_to(repo).parts
        )
    )
    packs = sorted(p.name for p in (repo / "src").rglob("packs/*.md")) if src_dir.is_dir() else []

    skills = (
        sorted(p.parent.name for p in (repo / "skills").glob("*/SKILL.md"))
        if (repo / "skills").is_dir()
        else []
    )

    test_stats = _count_ast_test_functions(repo)
    version_drifts = _scan_version_declarations(repo, canonical_version)
    root_duplicates = _find_root_duplicate_scripts(repo, source_modules)

    return {
        "canonical_version": canonical_version,
        "version_sources": version_sources,
        "cli_command_count": len(cli_commands),
        "cli_commands": cli_commands,
        "user_facing_cli_commands": [c["name"] for c in cli_commands if not c["is_internal"]],
        "source_module_count": len(source_modules),
        "source_modules": sorted(set(source_modules)),
        "schema_count": len(schemas),
        "schemas": schemas,
        "pack_count": len(packs),
        "packs": packs,
        "skill_count": len(skills),
        "skills": skills,
        "tests": test_stats,
        "version_drifts": version_drifts,
        "root_duplicate_scripts": root_duplicates,
        "total_source_files": len(discover_source_files(repo)),
    }


def _extract_skill_manifest(repo_root: Path) -> dict[str, Any]:
    """Read `.agents/skills.json` and return normalized registered skill names."""
    manifest_rel = ".agents/skills.json"
    manifest_path = repo_root / ".agents" / "skills.json"
    if not manifest_path.is_file():
        return {
            "exists": False,
            "path": manifest_rel,
            "registered_skills": [],
            "parse_error": None,
        }
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        return {
            "exists": True,
            "path": manifest_rel,
            "registered_skills": [],
            "parse_error": str(exc),
        }

    if not isinstance(data, dict):
        return {
            "exists": True,
            "path": manifest_rel,
            "registered_skills": [],
            "parse_error": "Expected top-level JSON object in .agents/skills.json",
        }

    registered: set[str] = set()
    entries = data.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_path = str(entry.get("path", "")).replace("\\", "/").strip("/")
            if raw_path.startswith("./"):
                raw_path = raw_path[2:]
            inc = entry.get("include_only")
            if raw_path == "skills" and isinstance(inc, list):
                for name in inc:
                    if isinstance(name, str) and name.strip():
                        registered.add(name.strip())
            elif raw_path.startswith("skills/"):
                parts = raw_path.split("/")
                if len(parts) >= 2 and parts[1]:
                    registered.add(parts[1])

    return {
        "exists": True,
        "path": manifest_rel,
        "registered_skills": sorted(registered),
        "parse_error": None,
    }


def extract_doc_catalog(repo_root: Path, known_cli_commands: list[str]) -> dict[str, Any]:
    """Extract Documentation & Skill Claim Catalog from markdown docs and skills/*/SKILL.md."""
    repo = repo_root.resolve()
    doc_files: list[Path] = []
    for top_md in sorted(repo.glob("*.md")):
        doc_files.append(top_md)
    for sub_dir in ("docs", "rules", "skills"):
        d = repo / sub_dir
        if d.is_dir():
            for md in sorted(d.rglob("*.md")):
                if md not in doc_files:
                    doc_files.append(md)

    cli_count_claims: list[dict[str, Any]] = []
    schema_count_claims: list[dict[str, Any]] = []
    schema_inventory_claims: list[dict[str, Any]] = []
    test_badge_claims: list[dict[str, Any]] = []
    module_map_claims: list[dict[str, Any]] = []
    numbered_gap_tables: list[dict[str, Any]] = []
    documented_gap_modules: set[str] = set()

    for md_path in doc_files:
        rel = md_path.relative_to(repo).as_posix()
        text = md_path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()

        for lineno, line in enumerate(lines, 1):
            m_cli = _CLI_COUNT_CLAIM_RE.search(line)
            if m_cli:
                cli_count_claims.append(
                    {
                        "file": rel,
                        "line": lineno,
                        "claimed_count": int(m_cli.group(1)),
                        "excerpt": line.strip(),
                    }
                )
            m_sch = _SCHEMA_COUNT_CLAIM_RE.search(line)
            if m_sch:
                schema_count_claims.append(
                    {
                        "file": rel,
                        "line": lineno,
                        "claimed_count": int(m_sch.group(1)),
                        "excerpt": line.strip(),
                    }
                )
            if "JSON Schemas" in line and ".schema.json" in line:
                listed_schemas = sorted(set(_SCHEMA_TOKEN_RE.findall(line)))
                if listed_schemas:
                    schema_inventory_claims.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "listed_schemas": listed_schemas,
                            "excerpt": line.strip(),
                        }
                    )
            m_tst = _TEST_BADGE_CLAIM_RE.search(line)
            if m_tst:
                val = int(m_tst.group(1) or m_tst.group(2))
                test_badge_claims.append(
                    {
                        "file": rel,
                        "line": lineno,
                        "claimed_count": val,
                        "excerpt": line.strip(),
                    }
                )

        # Check Architecture & Module Map table if present
        if "## Architecture & Module Map" in text:
            sec = text.split("## Architecture & Module Map", 1)[1].split("\n## ", 1)[0]
            mapped_mods = sorted(set(_MODULE_TOKEN_RE.findall(sec)))
            module_map_claims.append(
                {
                    "file": rel,
                    "mapped_modules": mapped_mods,
                }
            )

        # Check numbered summary table vs numbered ### N. detail headings (e.g. DETERMINISTIC_GAPS.md)
        summary_nums = {int(m.group(1)) for m in _SUMMARY_ROW_NUM_RE.finditer(text)}
        detail_headings = [
            (int(m.group(1)), m.group(2).strip()) for m in _DETAIL_HEADING_NUM_RE.finditer(text)
        ]
        if summary_nums and detail_headings:
            detail_nums = {num for num, _ in detail_headings}
            missing_in_summary = sorted(detail_nums - summary_nums)
            missing_in_details = sorted(summary_nums - detail_nums)
            for mod_tok in _MODULE_TOKEN_RE.findall(text):
                documented_gap_modules.add(mod_tok)
            numbered_gap_tables.append(
                {
                    "file": rel,
                    "summary_numbers": sorted(summary_nums),
                    "detail_numbers": sorted(detail_nums),
                    "missing_in_summary": missing_in_summary,
                    "missing_in_details": missing_in_details,
                    "detail_headings": {num: title for num, title in detail_headings},
                }
            )

    # Extract CLI commands referenced in skills/*/SKILL.md (supports project.scripts + black)
    cli_script_names: set[str] = {"black"}
    pyproject_file = repo / "pyproject.toml"
    if pyproject_file.is_file():
        try:
            pyproj_data = tomllib.loads(pyproject_file.read_text(encoding="utf-8"))
            scripts_tbl = pyproj_data.get("project", {}).get("scripts", {})
            if isinstance(scripts_tbl, dict):
                for s_name in scripts_tbl:
                    if isinstance(s_name, str) and s_name.strip():
                        cli_script_names.add(s_name.strip())
        except (tomllib.TOMLDecodeError, OSError, ValueError):
            pass

    cli_prefix_alt = "|".join(re.escape(n) for n in sorted(cli_script_names))
    skill_cmd_map: dict[str, list[str]] = {cmd: [] for cmd in known_cli_commands}
    skills_dir = repo / "skills"
    if skills_dir.is_dir():
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            rel = skill_md.relative_to(repo).as_posix()
            txt = skill_md.read_text(encoding="utf-8", errors="ignore")
            for cmd in known_cli_commands:
                pat = re.compile(rf"\b(?:{cli_prefix_alt})\s+{re.escape(cmd)}\b")
                if pat.search(txt):
                    skill_cmd_map[cmd].append(rel)

    return {
        "doc_files": [p.relative_to(repo).as_posix() for p in doc_files],
        "cli_count_claims": cli_count_claims,
        "schema_count_claims": schema_count_claims,
        "schema_inventory_claims": schema_inventory_claims,
        "test_badge_claims": test_badge_claims,
        "module_map_claims": module_map_claims,
        "numbered_gap_tables": numbered_gap_tables,
        "documented_gap_modules": sorted(documented_gap_modules),
        "skill_command_coverage": skill_cmd_map,
        "skill_manifest": _extract_skill_manifest(repo),
    }


def scan_code_doc_parity(
    repo_root: Path | str,
    *,
    project_slug: str | None = None,
    black_home: Path | str | None = None,
    persist_catalog: bool = True,
) -> dict[str, Any]:
    """Compare Code Capability Catalog against Documentation & Skill Claim Catalog and WAL entries."""
    repo = Path(repo_root).expanduser().resolve()
    code_cat = extract_code_catalog(repo)
    doc_cat = extract_doc_catalog(repo, code_cat["user_facing_cli_commands"])
    disparities: list[dict[str, Any]] = []

    # 1. CLI Command Count Disparities
    actual_cli_count = code_cat["cli_command_count"]
    for claim in doc_cat["cli_count_claims"]:
        if claim["claimed_count"] != actual_cli_count:
            disparities.append(
                {
                    "title": f"CLI subcommand count disparity in {claim['file']}:{claim['line']} (claims {claim['claimed_count']}, code defines {actual_cli_count})",
                    "severity": "high",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{claim['file']}:{claim['line']} claims '{claim['claimed_count']}-command black CLI'",
                    "code_reality": f"src/auracode/black/cli.py registers {actual_cli_count} subcommands: {', '.join(c['name'] for c in code_cat['cli_commands'])}",
                    "description": (
                        f"{claim['file']}:{claim['line']} states a {claim['claimed_count']}-command CLI, "
                        f"but AST inspection of cli.py found {actual_cli_count} registered subcommands."
                    ),
                    "evidence": {
                        "doc_file": claim["file"],
                        "line": claim["line"],
                        "claimed_count": claim["claimed_count"],
                        "actual_count": actual_cli_count,
                        "cli_commands": [c["name"] for c in code_cat["cli_commands"]],
                    },
                }
            )

    # 2. Bundled JSON Schemas Count & Inventory Disparities
    actual_schemas = code_cat["schemas"]
    actual_schema_count = code_cat["schema_count"]
    for claim in doc_cat["schema_count_claims"]:
        if claim["claimed_count"] != actual_schema_count:
            disparities.append(
                {
                    "title": f"JSON Schema count disparity in {claim['file']}:{claim['line']} (claims {claim['claimed_count']} JSON Schemas, code bundles {actual_schema_count})",
                    "severity": "high",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{claim['file']}:{claim['line']} claims '{claim['claimed_count']} JSON Schemas'",
                    "code_reality": f"Bundled schemas ({actual_schema_count}): {', '.join(actual_schemas)}",
                    "description": (
                        f"{claim['file']}:{claim['line']} claims {claim['claimed_count']} JSON Schemas, "
                        f"but {actual_schema_count} schema files exist on disk and in framework_registry.yaml."
                    ),
                    "evidence": {
                        "doc_file": claim["file"],
                        "line": claim["line"],
                        "claimed_count": claim["claimed_count"],
                        "actual_count": actual_schema_count,
                        "actual_schemas": actual_schemas,
                    },
                }
            )

    for inv in doc_cat["schema_inventory_claims"]:
        missing_schemas = sorted(set(actual_schemas) - set(inv["listed_schemas"]))
        if missing_schemas:
            disparities.append(
                {
                    "title": f"JSON Schema inventory in {inv['file']}:{inv['line']} omits {', '.join(missing_schemas)}",
                    "severity": "medium",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{inv['file']}:{inv['line']} lists schemas: {', '.join(inv['listed_schemas'])}",
                    "code_reality": f"Missing bundled schema(s): {', '.join(missing_schemas)}",
                    "description": (
                        f"Schema list in {inv['file']}:{inv['line']} omits {', '.join(missing_schemas)} "
                        f"present in src/black_framework/schemas/."
                    ),
                    "evidence": {
                        "doc_file": inv["file"],
                        "line": inv["line"],
                        "listed_schemas": inv["listed_schemas"],
                        "missing_schemas": missing_schemas,
                    },
                }
            )

    # 3. Test Suite Count Badge Disparities
    actual_test_count = code_cat["tests"]["test_function_count"]
    for claim in doc_cat["test_badge_claims"]:
        if claim["claimed_count"] != actual_test_count:
            disparities.append(
                {
                    "title": f"Test suite count badge disparity in {claim['file']}:{claim['line']} (badge claims {claim['claimed_count']} passed, test suite has {actual_test_count} tests)",
                    "severity": "medium",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{claim['file']}:{claim['line']} badge claims {claim['claimed_count']} tests passed",
                    "code_reality": f"AST test discovery found {actual_test_count} test_* functions across {code_cat['tests']['test_file_count']} test modules",
                    "description": (
                        f"Test badge in {claim['file']}:{claim['line']} displays {claim['claimed_count']} passed tests, "
                        f"whereas the test suite contains {actual_test_count} test functions."
                    ),
                    "evidence": {
                        "doc_file": claim["file"],
                        "line": claim["line"],
                        "claimed_test_count": claim["claimed_count"],
                        "actual_test_count": actual_test_count,
                    },
                }
            )

    # 4. Module & Registry Version Header Drift
    if code_cat["version_drifts"]:
        by_file: dict[str, list[str]] = {}
        for d in code_cat["version_drifts"]:
            by_file.setdefault(d["file"], []).append(f"line {d['line']} ({d['found']})")
        drift_files_str = ", ".join(sorted(by_file.keys()))
        disparities.append(
            {
                "title": f"Version header drift across {len(by_file)} files ({drift_files_str}) vs canonical v{code_cat['canonical_version']}",
                "severity": "medium",
                "category": "version-drift",
                "doc_claim": f"Canonical package version is {code_cat['canonical_version']} (pyproject.toml, BLACK.md, README.md)",
                "code_reality": "; ".join(
                    f"{f}: {', '.join(locs)}" for f, locs in sorted(by_file.items())
                ),
                "description": (
                    f"Canonical framework version is {code_cat['canonical_version']}, but stale version headers "
                    f"remain in: {'; '.join(f'{f} ({", ".join(locs)})' for f, locs in sorted(by_file.items()))}."
                ),
                "evidence": {
                    "canonical_version": code_cat["canonical_version"],
                    "drifts": code_cat["version_drifts"],
                },
            }
        )

    # 5. Companion Skill (skills/*/SKILL.md) CLI Command Coverage Gaps
    skill_cov = doc_cat["skill_command_coverage"]
    if code_cat["skills"]:
        undocumented_cmds = sorted(cmd for cmd, files in skill_cov.items() if not files)
        if undocumented_cmds:
            disparities.append(
                {
                    "title": f"Companion skills (skills/*/SKILL.md) omit {len(undocumented_cmds)} CLI commands: {', '.join(undocumented_cmds)}",
                    "severity": "medium",
                    "category": "skill-coverage-gap",
                    "doc_claim": "Conversational front-end skills in skills/*/SKILL.md expose all user-facing black CLI workflows",
                    "code_reality": f"Commands registered in cli.py but absent from all skills/*/SKILL.md: {', '.join(undocumented_cmds)}",
                    "description": (
                        f"The following user-facing CLI subcommands in cli.py are not documented in any "
                        f"skills/*/SKILL.md workflow table: {', '.join(undocumented_cmds)}."
                    ),
                    "evidence": {
                        "undocumented_commands": undocumented_cmds,
                        "skills_scanned": code_cat["skills"],
                    },
                }
            )

    # 6. Architecture & Module Map Table Omissions
    actual_modules = set(code_cat["source_modules"])
    for mmap in doc_cat["module_map_claims"]:
        mapped = set(mmap["mapped_modules"])
        unmapped = sorted(actual_modules - mapped)
        if unmapped:
            disparities.append(
                {
                    "title": f"Architecture & Module Map in {mmap['file']} omits {len(unmapped)} production module(s): {', '.join(unmapped)}",
                    "severity": "high",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{mmap['file']} Architecture & Module Map lists {len(mapped)} modules",
                    "code_reality": f"Production module(s) in src/ missing from {mmap['file']} module map: {', '.join(unmapped)}",
                    "description": (
                        f"The Architecture & Module Map table in {mmap['file']} omits implemented source module(s): "
                        f"{', '.join(unmapped)}."
                    ),
                    "evidence": {
                        "doc_file": mmap["file"],
                        "unmapped_modules": unmapped,
                        "mapped_modules": sorted(mapped),
                    },
                }
            )

    # 7. Status Summary Table vs Detailed Headings Disparity (e.g. DETERMINISTIC_GAPS.md)
    for ng in doc_cat["numbered_gap_tables"]:
        if ng["missing_in_summary"]:
            missing_desc = ", ".join(
                f"#{n} ({ng['detail_headings'].get(n, '')})" for n in ng["missing_in_summary"]
            )
            disparities.append(
                {
                    "title": f"Status Summary table in {ng['file']} omits detailed section(s): {missing_desc}",
                    "severity": "medium",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{ng['file']} Status Summary table lists items #{ng['summary_numbers'][0]}..#{ng['summary_numbers'][-1]}",
                    "code_reality": f"{ng['file']} has detailed heading(s) missing from the summary table: {missing_desc}",
                    "description": (
                        f"In {ng['file']}, detailed section(s) {missing_desc} exist in the body but are missing "
                        f"from the top Status Summary table."
                    ),
                    "evidence": ng,
                }
            )

    # Check if newly added deterministic capabilities (e.g. parity.py) are documented in DETERMINISTIC_GAPS.md and README.md
    if (repo / "DETERMINISTIC_GAPS.md").is_file() and "parity.py" in actual_modules:
        gaps_text = (repo / "DETERMINISTIC_GAPS.md").read_text(encoding="utf-8", errors="ignore")
        readme_text = (
            (repo / "README.md").read_text(encoding="utf-8", errors="ignore")
            if (repo / "README.md").is_file()
            else ""
        )
        missing_targets: list[str] = []
        if "parity.py" not in gaps_text:
            missing_targets.append("DETERMINISTIC_GAPS.md")
        if "black parity" not in readme_text:
            missing_targets.append("README.md")
        if missing_targets:
            disparities.append(
                {
                    "title": f"Newly added capability 'parity.py' / 'black parity' is missing documentation in {', '.join(missing_targets)}",
                    "severity": "high",
                    "category": "doc-code-disparity",
                    "doc_claim": f"{', '.join(missing_targets)} should document all deterministic capabilities and CLI workflows",
                    "code_reality": "src/auracode/black/parity.py and CLI subcommand 'black parity' are implemented in code but not yet documented in "
                    + ", ".join(missing_targets),
                    "description": (
                        f"The deterministic Code-vs-Docs Capability Catalog & Parity scanner (`src/black_framework/parity.py` "
                        f"and `black parity`) is active in code but not yet documented in {', '.join(missing_targets)}."
                    ),
                    "evidence": {
                        "module": "src/auracode/black/parity.py",
                        "cli_command": "parity",
                        "missing_in_docs": missing_targets,
                    },
                }
            )

    # 8. Untracked / Duplicate Root Prototype Scripts
    if code_cat["root_duplicate_scripts"]:
        files_list = [d["file"] for d in code_cat["root_duplicate_scripts"]]
        disparities.append(
            {
                "title": f"Untracked/duplicate root prototype scripts shadowing package modules: {', '.join(files_list)}",
                "severity": "medium",
                "category": "repo-hygiene",
                "doc_claim": "Canonical executable modules reside in src/black_framework/ as declared in pyproject.toml",
                "code_reality": "; ".join(
                    f"{d['file']} (untracked={d['is_untracked']}, shadows src/black_framework/{d['duplicates_module']})"
                    for d in code_cat["root_duplicate_scripts"]
                ),
                "description": (
                    f"Root directory contains standalone prototype script(s) ({', '.join(files_list)}) "
                    f"that duplicate legacy subsets of src/black_framework/ modules."
                ),
                "evidence": {
                    "root_duplicate_scripts": code_cat["root_duplicate_scripts"],
                },
            }
        )

    # 8b. Skill-Manifest Parity Gate (.agents/skills.json vs skills/*/SKILL.md)
    skill_manifest = doc_cat.get("skill_manifest") or {}
    if skill_manifest.get("exists"):
        manifest_path = skill_manifest.get("path", ".agents/skills.json")
        if skill_manifest.get("parse_error"):
            disparities.append(
                {
                    "title": f"Skill manifest {manifest_path} is invalid JSON: {skill_manifest['parse_error']}",
                    "severity": "high",
                    "category": "skill-manifest-disparity",
                    "doc_claim": f"{manifest_path} must be a valid JSON skill manifest",
                    "code_reality": f"Failed parsing {manifest_path}: {skill_manifest['parse_error']}",
                    "description": f"Could not parse {manifest_path}: {skill_manifest['parse_error']}",
                    "evidence": {
                        "manifest_path": manifest_path,
                        "parse_error": skill_manifest["parse_error"],
                    },
                }
            )
        else:
            disk_skills = set(code_cat["skills"])
            reg_skills = set(skill_manifest.get("registered_skills", []))
            unregistered = sorted(disk_skills - reg_skills)
            phantom = sorted(reg_skills - disk_skills)
            if unregistered:
                disparities.append(
                    {
                        "title": (
                            f"Skill manifest {manifest_path} omits {len(unregistered)} "
                            f"skill(s) on disk: {', '.join(unregistered)}"
                        ),
                        "severity": "high",
                        "category": "skill-manifest-disparity",
                        "doc_claim": f"{manifest_path} registers {len(reg_skills)} skill(s): {', '.join(sorted(reg_skills))}",
                        "code_reality": f"skills/*/SKILL.md on disk contains unregistered skill(s): {', '.join(unregistered)}",
                        "description": (
                            f"Skill director(ies) with SKILL.md exist on disk under skills/ but are not "
                            f"listed in {manifest_path}: {', '.join(unregistered)}."
                        ),
                        "evidence": {
                            "manifest_path": manifest_path,
                            "unregistered_skills": unregistered,
                            "disk_skills": sorted(disk_skills),
                            "registered_skills": sorted(reg_skills),
                        },
                    }
                )
            if phantom:
                disparities.append(
                    {
                        "title": (
                            f"Skill manifest {manifest_path} lists {len(phantom)} "
                            f"phantom skill(s) missing on disk: {', '.join(phantom)}"
                        ),
                        "severity": "high",
                        "category": "skill-manifest-disparity",
                        "doc_claim": f"{manifest_path} lists skill(s): {', '.join(phantom)}",
                        "code_reality": f"No matching skills/<name>/SKILL.md exists on disk for: {', '.join(phantom)}",
                        "description": (
                            f"{manifest_path} references skill(s) that do not exist as "
                            f"skills/<name>/SKILL.md on disk: {', '.join(phantom)}."
                        ),
                        "evidence": {
                            "manifest_path": manifest_path,
                            "phantom_skills": phantom,
                            "disk_skills": sorted(disk_skills),
                            "registered_skills": sorted(reg_skills),
                        },
                    }
                )

    # 9. Reconcile against Open WAL entries in black.db if present
    store = BlackStore(black_home)
    p_slug = _slugify(project_slug or repo.name)
    open_wal_claims: list[dict[str, Any]] = []
    try:
        with store._connect(write=False) as conn:
            rows = conn.execute(
                "SELECT wal_id, category, target, note, created_at FROM wal_entries WHERE status = 'OPEN' ORDER BY created_at DESC"
            ).fetchall()
            open_wal_claims = [dict(r) for r in rows]
    except Exception as exc:
        raise RuntimeError(f"Failed querying WAL entries during parity check: {exc}") from exc

    catalog_path_str = ""
    if persist_catalog:
        cat_dir = store.home / "projects" / p_slug
        cat_dir.mkdir(parents=True, exist_ok=True)
        cat_path = cat_dir / "catalog.json"
        payload = {
            "generated_at": datetime.now(UTC).isoformat(),
            "project_slug": p_slug,
            "repo_root": str(repo),
            "code_catalog": code_cat,
            "doc_catalog": doc_cat,
            "open_wal_claims": open_wal_claims,
            "disparities_count": len(disparities),
            "disparities": disparities,
        }
        _atomic_write_text(cat_path, json.dumps(payload, indent=2) + "\n")
        catalog_path_str = str(cat_path)

    return {
        "project_slug": p_slug,
        "repo_root": str(repo),
        "catalog_path": catalog_path_str,
        "code_catalog": code_cat,
        "doc_catalog": doc_cat,
        "open_wal_claims": open_wal_claims,
        "disparities_count": len(disparities),
        "disparities": disparities,
    }
