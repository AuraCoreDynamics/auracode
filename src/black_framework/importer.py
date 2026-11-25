"""Import existing codebases into BLACK: metadata, vision.md, router intent, and backlog debt."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import tomllib
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.debt import _scan_repo_debt
from black_framework.discovery import invoke_router_task
from black_framework.parity import scan_code_doc_parity
from black_framework.preflight_audit import discover_source_files, discover_test_files
from black_framework.store import BlackStore, _atomic_write_text, _slugify

_REMOTE_GITHUB_RE = re.compile(r"github\.com[:/](?P<slug>[^/]+/[^/.]+?)(?:\.git)?$", re.I)
_REMOTE_GITLAB_RE = re.compile(r"gitlab\.com[:/](?P<slug>.+?)(?:\.git)?$", re.I)
_REMOTE_BITBUCKET_RE = re.compile(r"bitbucket\.org[:/](?P<slug>[^/]+/[^/.]+?)(?:\.git)?$", re.I)
_BACKTICK_PATH_RE = re.compile(
    r"`((?:src|tests|docs|scripts)/[A-Za-z0-9_.\-/]+\.(?:py|ts|js|cs|md|json|ya?ml))`"
)

_ROUTER_VISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["vision_summary", "derived_intents", "disparities"],
    "properties": {
        "vision_summary": {"type": "string"},
        "derived_intents": {"type": "array", "items": {"type": "string"}},
        "architecture_highlights": {"type": "array", "items": {"type": "string"}},
        "disparities": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "severity", "doc_claim", "code_reality"],
                "properties": {
                    "title": {"type": "string"},
                    "severity": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                    "doc_claim": {"type": "string"},
                    "code_reality": {"type": "string"},
                },
            },
        },
    },
}


def _run_git(args: list[str], cwd: Path) -> str:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except (subprocess.SubprocessError, OSError):
        return ""


def _parse_remote_integration(remote_url: str, repo: Path) -> dict[str, Any]:
    """Infer aggregate suite & repo slug from .git remote origin URL + CI files."""
    if not remote_url:
        if (repo / ".github" / "workflows").is_dir():
            return {"ci": {"provider": "github_actions"}}
        if (repo / ".gitlab-ci.yml").is_file():
            return {"ci": {"provider": "gitlab_ci"}}
        return {}

    m_gh = _REMOTE_GITHUB_RE.search(remote_url)
    if m_gh:
        return {"suite": "github", "repo": m_gh.group("slug")}
    m_gl = _REMOTE_GITLAB_RE.search(remote_url)
    if m_gl:
        return {"suite": "gitlab", "repo": m_gl.group("slug")}
    m_bb = _REMOTE_BITBUCKET_RE.search(remote_url)
    if m_bb:
        return {"suite": "atlassian", "repo": m_bb.group("slug")}
    return {}


def _inspect_git(repo: Path) -> dict[str, Any]:
    if not (repo / ".git").exists():
        return {
            "is_git": False,
            "remote_url": "",
            "branch": "",
            "head_sha": "",
            "recent_commits": [],
        }

    remote_url = _run_git(["remote", "get-url", "origin"], repo)
    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    head_sha = _run_git(["rev-parse", "HEAD"], repo)
    log_raw = _run_git(["log", "-n", "10", "--oneline"], repo)
    recent_commits = [ln.strip() for ln in log_raw.splitlines() if ln.strip()]
    return {
        "is_git": True,
        "remote_url": remote_url,
        "branch": branch,
        "head_sha": head_sha,
        "recent_commits": recent_commits,
        "inferred_integrations": _parse_remote_integration(remote_url, repo),
    }


def _inspect_manifests(repo: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": "",
        "version": "",
        "description": "",
        "dependencies": [],
        "scripts": {},
        "manifest_files": [],
    }

    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        info["manifest_files"].append("pyproject.toml")
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            proj = data.get("project", {})
            if isinstance(proj, dict):
                info["name"] = str(proj.get("name") or info["name"])
                info["version"] = str(proj.get("version") or info["version"])
                info["description"] = str(proj.get("description") or info["description"])
                deps = proj.get("dependencies", [])
                if isinstance(deps, list):
                    info["dependencies"].extend(str(d) for d in deps)
                scripts = proj.get("scripts", {})
                if isinstance(scripts, dict):
                    info["scripts"].update({str(k): str(v) for k, v in scripts.items()})
        except (tomllib.TOMLDecodeError, OSError, ValueError):
            pass

    pkg_json = repo / "package.json"
    if pkg_json.is_file():
        info["manifest_files"].append("package.json")
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
            info["name"] = info["name"] or str(data.get("name") or "")
            info["version"] = info["version"] or str(data.get("version") or "")
            info["description"] = info["description"] or str(data.get("description") or "")
            deps = data.get("dependencies") or {}
            if isinstance(deps, dict):
                info["dependencies"].extend(str(k) for k in deps.keys())
        except (json.JSONDecodeError, OSError, ValueError):
            pass

    for csproj in sorted(repo.glob("*.csproj")):
        info["manifest_files"].append(csproj.name)
        try:
            tree = ET.parse(csproj)
            for pkg in tree.findall(".//PackageReference"):
                inc = pkg.attrib.get("Include")
                if inc:
                    info["dependencies"].append(inc)
        except (ET.ParseError, OSError, ValueError):
            pass

    req_txt = repo / "requirements.txt"
    if req_txt.is_file():
        info["manifest_files"].append("requirements.txt")
        for line in req_txt.read_text(encoding="utf-8", errors="ignore").splitlines():
            clean = line.strip()
            if clean and not clean.startswith("#"):
                info["dependencies"].append(clean)

    info["dependencies"] = sorted(set(info["dependencies"]))
    return info


def _extract_code_ast_summary(repo: Path) -> dict[str, Any]:
    modules: list[dict[str, Any]] = []
    symbol_index: dict[str, set[str]] = {}
    all_files = discover_source_files(repo)

    for src in all_files:
        rel = src.relative_to(repo).as_posix()
        if src.suffix.lower() != ".py":
            modules.append({"file": rel, "classes": [], "functions": []})
            continue
        text = src.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError:
            continue

        classes: list[str] = []
        funcs: list[str] = []
        syms: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes.append(node.name)
                syms.add(node.name)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if not node.name.startswith("_"):
                    funcs.append(node.name)
                syms.add(node.name)
        symbol_index[rel] = syms
        modules.append({"file": rel, "classes": classes, "functions": funcs})

    return {
        "source_file_count": len(all_files),
        "test_file_count": len(discover_test_files(repo)),
        "modules": modules,
        "symbol_index": symbol_index,
        "ast_debt": _scan_repo_debt(repo),
    }


def _collect_docs(repo: Path, max_chars: int = 8000) -> dict[str, Any]:
    doc_paths: list[Path] = []
    for name in (
        "README.md",
        "BLACK.md",
        "DETERMINISTIC_GAPS.md",
        "VISION.md",
        "ARCHITECTURE.md",
        "CLAUDE.md",
        "GEMINI.md",
    ):
        p = repo / name
        if p.is_file():
            doc_paths.append(p)
    docs_dir = repo / "docs"
    if docs_dir.is_dir():
        for p in sorted(docs_dir.rglob("*.md")):
            if p not in doc_paths:
                doc_paths.append(p)

    snippets: list[dict[str, str]] = []
    referenced_paths: list[tuple[str, str]] = []
    budget = max_chars
    for p in doc_paths:
        rel = p.relative_to(repo).as_posix()
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for m in _BACKTICK_PATH_RE.findall(txt):
            referenced_paths.append((rel, m))
        if budget > 0:
            excerpt = txt[: min(len(txt), budget)]
            snippets.append({"file": rel, "excerpt": excerpt})
            budget -= len(excerpt)

    return {
        "doc_files": [p.relative_to(repo).as_posix() for p in doc_paths],
        "snippets": snippets,
        "referenced_paths": referenced_paths,
    }


def _resolve_python_target_exists(
    repo: Path, target: str, symbol_index: dict[str, set[str]]
) -> bool:
    if ":" not in target:
        return True
    mod_path, attr = target.split(":", 1)
    mod_rel = mod_path.strip().replace(".", "/")
    attr_name = attr.split(".")[0].strip()

    candidates = [
        f"{mod_rel}.py",
        f"src/{mod_rel}.py",
        f"{mod_rel}/__init__.py",
        f"src/{mod_rel}/__init__.py",
    ]
    for cand in candidates:
        if (repo / cand).is_file():
            syms = symbol_index.get(cand, set())
            if not syms or attr_name in syms:
                return True
            return False
    return False


def _detect_deterministic_disparities(
    repo: Path,
    manifests: dict[str, Any],
    ast_summary: dict[str, Any],
    docs: dict[str, Any],
) -> list[dict[str, Any]]:
    disparities: list[dict[str, Any]] = []
    symbol_index: dict[str, set[str]] = ast_summary["symbol_index"]

    # 1. Broken [project.scripts] entrypoints
    for script_name, target in manifests.get("scripts", {}).items():
        if not _resolve_python_target_exists(repo, target, symbol_index):
            disparities.append(
                {
                    "title": f"Broken script entrypoint '{script_name}' -> '{target}'",
                    "severity": "high",
                    "category": "doc-code-disparity",
                    "description": f"pyproject.toml declares script '{script_name} = {target}', but target module/symbol was not found.",
                    "evidence": {"script": script_name, "target": target},
                }
            )

    # 2. Documentation references pointing to missing repository paths
    seen_missing: set[str] = set()
    for doc_file, ref_path in docs.get("referenced_paths", []):
        if ref_path in seen_missing:
            continue
        if not (repo / ref_path).exists():
            seen_missing.add(ref_path)
            disparities.append(
                {
                    "title": f"Doc '{doc_file}' references missing path '{ref_path}'",
                    "severity": "medium",
                    "category": "doc-code-disparity",
                    "description": f"Documentation file '{doc_file}' cites `{ref_path}`, which does not exist in the repository.",
                    "evidence": {"doc_file": doc_file, "missing_path": ref_path},
                }
            )

    # 3. Missing tests
    if ast_summary["test_file_count"] == 0 and ast_summary["source_file_count"] > 0:
        disparities.append(
            {
                "title": "Repository has 0 test files",
                "severity": "high",
                "category": "missing-test",
                "description": f"Imported repo '{repo.name}' contains {ast_summary['source_file_count']} source files and 0 test files.",
                "evidence": {"source_file_count": ast_summary["source_file_count"]},
            }
        )

    # 4. Existing AST behavioral stubs and inline task markers
    for finding in ast_summary.get("ast_debt", []):
        disparities.append(
            {
                "title": f"{finding['kind']} in {finding['file']}:{finding['line']}",
                "severity": finding["severity"],
                "category": finding["kind"],
                "description": finding["detail"],
                "evidence": finding,
            }
        )

    return disparities


def _parse_router_json(raw_text: str) -> dict[str, Any] | None:
    txt = raw_text.strip()
    if not txt:
        return None
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.DOTALL).strip()
    try:
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", txt, flags=re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def import_project(
    repo_paths: list[Path | str],
    *,
    project_slug: str | None = None,
    project_name: str | None = None,
    endpoint: str | None = None,
    use_router: bool = True,
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Import existing codebase(s) into BLACK, derive vision/intent, and backlog disparities."""
    if not repo_paths:
        raise ValueError("At least one repo path is required.")

    resolved_repos = [Path(r).expanduser().resolve() for r in repo_paths]
    for rp in resolved_repos:
        if not rp.is_dir():
            raise FileNotFoundError(f"Repository directory not found: {rp}")

    primary = resolved_repos[0]
    manifests = _inspect_manifests(primary)
    git_info = _inspect_git(primary)
    p_slug = _slugify(project_slug or manifests.get("name") or primary.name)
    p_name = project_name or manifests.get("name") or primary.name

    per_repo_reports: list[dict[str, Any]] = []
    all_disparities: list[dict[str, Any]] = []
    prompt_context_blocks: list[str] = []
    primary_catalog_path = ""

    for rp in resolved_repos:
        m = _inspect_manifests(rp)
        g = _inspect_git(rp)
        a = _extract_code_ast_summary(rp)
        d = _collect_docs(rp)
        disps = _detect_deterministic_disparities(rp, m, a, d)
        parity_rep = scan_code_doc_parity(
            rp,
            project_slug=p_slug,
            black_home=black_home,
            persist_catalog=True,
        )
        if not primary_catalog_path:
            primary_catalog_path = parity_rep.get("catalog_path", "")
        all_disparities.extend(disps)
        all_disparities.extend(parity_rep.get("disparities", []))

        mod_preview = [
            {
                "file": mod["file"],
                "classes": mod["classes"][:10],
                "functions": mod["functions"][:15],
            }
            for mod in a["modules"][:30]
        ]
        repo_fact = {
            "repo": rp.name,
            "manifest": {
                "name": m["name"],
                "version": m["version"],
                "description": m["description"],
                "scripts": m["scripts"],
                "dependencies": m["dependencies"][:25],
            },
            "git": {
                "branch": g["branch"],
                "remote_url": g["remote_url"],
                "recent_commits": g["recent_commits"][:5],
            },
            "code_modules": mod_preview,
            "docs": d["snippets"],
        }
        prompt_context_blocks.append(json.dumps(repo_fact, indent=2))
        per_repo_reports.append(
            {
                "path": str(rp),
                "manifests": m["manifest_files"],
                "source_files": a["source_file_count"],
                "test_files": a["test_file_count"],
                "git": g,
            }
        )

    router_result: dict[str, Any] = {"used": False, "reason": "Router disabled"}
    derived: dict[str, Any] | None = None
    if use_router:
        task_prompt = (
            "Analyze the direct codebase structure (manifests, AST symbols, git commits) alongside "
            "the repository documentation. Derive: (1) a concise vision_summary reflecting actual "
            "system intent, (2) derived_intents tags, (3) architecture_highlights, and (4) any "
            "semantic disparities where documentation claims diverge from implemented code."
        )
        router_result = invoke_router_task(
            task_prompt,
            context="\n\n".join(prompt_context_blocks)[:16_000],
            endpoint=endpoint,
            intent="architecture_trace",
            response_format="json",
            response_schema=_ROUTER_VISION_SCHEMA,
        )
        if router_result.get("used"):
            derived = _parse_router_json(str(router_result.get("raw_text", "")))
            if derived and isinstance(derived.get("disparities"), list):
                for item in derived["disparities"]:
                    if isinstance(item, dict) and item.get("title"):
                        all_disparities.append(
                            {
                                "title": str(item["title"]),
                                "severity": str(item.get("severity", "medium")).lower(),
                                "category": "doc-code-disparity",
                                "description": (
                                    f"Doc claim: {item.get('doc_claim', '')} | "
                                    f"Code reality: {item.get('code_reality', '')}"
                                ).strip(" |"),
                                "evidence": {"source": "router_derivation", **item},
                            }
                        )

    store = BlackStore(black_home)
    inferred_integrations = git_info.get("inferred_integrations") or None
    existing_integrations: dict[str, Any] = {}
    try:
        existing_integrations = store.get_project_config(p_slug).get("integrations", {})
    except KeyError:
        pass

    proj_meta = store.configure_project(
        p_slug,
        name=p_name,
        repos=[str(r) for r in resolved_repos],
        integrations=None if existing_integrations else inferred_integrations,
    )

    vision_lines = [
        f"# Project Vision — {p_name}",
        "",
        f"- **Project Slug:** `{p_slug}`",
        f"- **Imported At:** {datetime.now(UTC).isoformat()}",
        f"- **Version:** `{manifests.get('version') or 'unversioned'}`",
        f"- **Router Intent Derivation:** {'active (' + str(router_result.get('endpoint', '')) + ')' if router_result.get('used') else 'offline (direct code + docs facts)'}",
        "",
        "## Vision & Purpose",
        (
            derived.get("vision_summary")
            if derived and derived.get("vision_summary")
            else manifests.get("description") or f"Imported codebase for {p_name}."
        ),
        "",
    ]
    if derived and derived.get("derived_intents"):
        vision_lines.append("## Derived Intents & Capabilities")
        for intent_item in derived["derived_intents"]:
            vision_lines.append(f"- {intent_item}")
        vision_lines.append("")

    if derived and derived.get("architecture_highlights"):
        vision_lines.append("## Architecture Highlights")
        for hl in derived["architecture_highlights"]:
            vision_lines.append(f"- {hl}")
        vision_lines.append("")

    vision_lines.append("## Imported Repositories & Dependencies")
    for rep in per_repo_reports:
        vision_lines.append(
            f"- `{rep['path']}` (branch=`{rep['git'].get('branch') or 'n/a'}`, "
            f"src={rep['source_files']}, tests={rep['test_files']})"
        )
    if manifests.get("dependencies"):
        vision_lines.append("")
        vision_lines.append("### Declared Dependencies")
        for dep in manifests["dependencies"][:30]:
            vision_lines.append(f"- `{dep}`")

    vision_path = store.home / "projects" / p_slug / "vision.md"
    _atomic_write_text(vision_path, "\n".join(vision_lines) + "\n")

    added_backlog: list[dict[str, Any]] = []
    for disp in all_disparities:
        added_backlog.append(
            store.add_backlog_item(
                p_slug,
                disp["title"],
                category=disp.get("category", "doc-code-disparity"),
                severity=disp.get("severity", "medium"),
                source="project-import",
                description=disp.get("description", ""),
                evidence=disp.get("evidence"),
            )
        )

    # Deterministically extract and persist base architecture & SBOM graph
    from black_framework.graph import build_codebase_graph

    base_graph = build_codebase_graph(primary)
    graph_id = store.save_graph_snapshot(
        proj_meta["project_id"],
        snapshot_type="BASE",
        graph=base_graph,
    )

    return {
        "project_slug": p_slug,
        "name": p_name,
        "project_id": proj_meta["project_id"],
        "base_graph_id": graph_id,
        "graph_sha": base_graph.compute_hash(),
        "graph_node_count": len(base_graph.nodes()),
        "graph_edge_count": len(base_graph.edges()),
        "vision_path": str(vision_path),
        "catalog_path": primary_catalog_path,
        "integrations": proj_meta.get("integrations", {}),
        "router_derivation": {
            "used": bool(router_result.get("used")),
            "transport": router_result.get("transport"),
            "derived_intents": (derived or {}).get("derived_intents", []),
        },
        "repos": per_repo_reports,
        "backlog_items_created": len(added_backlog),
        "backlog_items": added_backlog,
    }
