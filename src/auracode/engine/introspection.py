"""Deterministic, zero-LLM, secret-redacted fleet introspection for AuraCode."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auracode.black.context_pack import (
    _redact_obj,
    build_context_pack,
    redact_secrets,
    render_context_pack,
)
from auracode.engine.fleet_manager import FleetWorkspaceManager

GIT_TIMEOUT_SECONDS = 4
PYPI_TIMEOUT_SECONDS = 4
GH_TIMEOUT_SECONDS = 5
MAX_WORKERS = 8
_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_JINJA_SET_RE = re.compile(
    r"""\{%-?\s*set\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["']([^"']+)["']\s*-?%\}"""
)
_JINJA_VAR_RE = re.compile(r"""\{\{\s*([A-Za-z_][A-Za-z0-9_]*)(?:\|[A-Za-z_]+)?\s*\}\}""")
_YAML_PKG_SECTION_RE = re.compile(r"^package\s*:\s*\r?\n((?:[ \t]+.+\r?\n?)+)", re.MULTILINE)
_YAML_FIELD_RE = re.compile(r"""^[ \t]+(name|version)\s*:\s*["']?([^"'\r\n#]+?)["']?\s*$""", re.M)

_CONTEXT_PACK_FMT_MAP = {
    "markdown": "md",
    "md": "md",
    "json": "json",
    "txt": "txt",
    "text": "txt",
}


def _norm_path_key(path: Path | str) -> str:
    """Normalize a path string for reliable equality matching across OSes."""
    resolved = str(Path(path).expanduser().resolve())
    return resolved.lower() if os.name == "nt" else resolved


def _load_registered_paths(fleet_manager: FleetWorkspaceManager | None = None) -> list[Path]:
    """Load registered workspace paths from FleetWorkspaceManager, falling back to cwd."""
    try:
        mgr = fleet_manager or FleetWorkspaceManager()
        raw_paths = mgr.list_paths()
        paths = [Path(p).resolve() for p in raw_paths]
        if paths:
            return paths
    except Exception:
        pass
    return [Path.cwd().resolve()]


def _filter_workspaces(
    registered: list[Path],
    repos: list[str] | None = None,
) -> list[Path]:
    """Filter registered workspace paths by name or path."""
    if not repos:
        return list(registered)

    by_name: dict[str, list[Path]] = {}
    by_path: dict[str, Path] = {}
    for ws in registered:
        by_name.setdefault(ws.name.lower(), []).append(ws)
        by_path[_norm_path_key(ws)] = ws

    selected: list[Path] = []
    seen: set[str] = set()
    for target in repos:
        raw = target.strip()
        if not raw:
            continue
        matches: list[Path] = []
        norm = _norm_path_key(raw)
        if norm in by_path:
            matches.append(by_path[norm])
        elif raw.lower() in by_name:
            matches.extend(by_name[raw.lower()])
        for m in matches:
            key = _norm_path_key(m)
            if key not in seen:
                seen.add(key)
                selected.append(m)
    return selected


def _resolve_single_repo(
    repo_path: str | None = None,
    fleet_manager: FleetWorkspaceManager | None = None,
) -> Path:
    """Resolve a workspace name, explicit path, or cwd to an absolute Path."""
    if not repo_path or not repo_path.strip():
        return Path.cwd().resolve()

    raw = repo_path.strip()
    registered = _load_registered_paths(fleet_manager)
    for ws in registered:
        if ws.name.lower() == raw.lower():
            return ws
    return Path(raw).expanduser().resolve()


def _parse_local_package_meta(repo_path: Path) -> tuple[str | None, str | None]:
    """Extract (package_name, local_version) from pyproject.toml or recipe/meta.yaml."""
    if not repo_path.is_dir():
        return None, None

    pkg_name: str | None = None
    version: str | None = None

    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
            project = data.get("project") if isinstance(data, dict) else None
            if isinstance(project, dict):
                raw_name = project.get("name")
                raw_ver = project.get("version")
                if isinstance(raw_name, str) and raw_name.strip():
                    pkg_name = raw_name.strip()
                if isinstance(raw_ver, str) and raw_ver.strip():
                    version = raw_ver.strip()
        except Exception:
            pass

    if version is None or pkg_name is None:
        meta_yaml = repo_path / "recipe" / "meta.yaml"
        if meta_yaml.is_file():
            try:
                text = meta_yaml.read_text(encoding="utf-8", errors="replace")
                vars_map = {m.group(1): m.group(2).strip() for m in _JINJA_SET_RE.finditer(text)}

                def _resolve_jinja(val: str) -> str:
                    return _JINJA_VAR_RE.sub(
                        lambda m: vars_map.get(m.group(1), m.group(0)), val
                    ).strip()

                sec_match = _YAML_PKG_SECTION_RE.search(text)
                if sec_match:
                    for fm in _YAML_FIELD_RE.finditer(sec_match.group(1)):
                        field, raw_val = fm.group(1), fm.group(2).strip()
                        resolved = _resolve_jinja(raw_val)
                        if "{{" in resolved or "}}" in resolved:
                            continue
                        if field == "name" and pkg_name is None and resolved:
                            pkg_name = resolved
                        elif field == "version" and version is None and resolved:
                            version = resolved

                if version is None and "version" in vars_map:
                    version = vars_map["version"]
                if pkg_name is None and "name" in vars_map:
                    pkg_name = vars_map["name"]
            except Exception:
                pass

    return pkg_name, version


def _run_git(repo_path: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a git command with a short timeout, returning None on error/timeout."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_path),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            creationflags=_SUBPROCESS_FLAGS,
            check=False,
        )
    except Exception:
        return None


def _inspect_git_state(repo_path: Path, max_dirty_files: int) -> dict[str, Any]:
    """Collect deterministic git status metadata for a single repository."""
    state: dict[str, Any] = {
        "branch": None,
        "dirty_count": 0,
        "dirty_files": [],
        "ahead": None,
        "behind": None,
        "head": None,
        "has_pre_push_hook": False,
    }
    if not repo_path.is_dir() or not (repo_path / ".git").exists():
        return state

    # Branch
    br_res = _run_git(repo_path, ["branch", "--show-current"])
    if br_res is not None and br_res.returncode == 0:
        branch = br_res.stdout.strip()
        if not branch:
            ab_res = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
            branch = ab_res.stdout.strip() if (ab_res and ab_res.returncode == 0) else "HEAD"
        state["branch"] = branch

    # Dirty files
    st_res = _run_git(repo_path, ["status", "--porcelain"])
    if st_res is not None and st_res.returncode == 0:
        lines = [line.rstrip("\r\n") for line in st_res.stdout.splitlines() if line.strip()]
        state["dirty_count"] = len(lines)
        limit = max(0, max_dirty_files)
        state["dirty_files"] = lines[:limit] if limit > 0 else []

    # Ahead / behind upstream
    ab_cnt = _run_git(repo_path, ["rev-list", "--left-right", "--count", "@{u}...HEAD"])
    if ab_cnt is not None and ab_cnt.returncode == 0:
        parts = ab_cnt.stdout.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            state["behind"] = int(parts[0])
            state["ahead"] = int(parts[1])

    # HEAD commit info
    log_res = _run_git(repo_path, ["log", "-1", "--format=%h%x00%cI%x00%s"])
    if log_res is not None and log_res.returncode == 0 and log_res.stdout.strip():
        fields = log_res.stdout.strip().split("\x00", 2)
        if len(fields) == 3:
            state["head"] = {
                "sha": fields[0],
                "date": fields[1],
                "subject": fields[2],
            }

    # Pre-push hook detection (supports standard repos and git worktrees)
    hook_res = _run_git(repo_path, ["rev-parse", "--git-path", "hooks/pre-push"])
    if hook_res is not None and hook_res.returncode == 0 and hook_res.stdout.strip():
        hook_path = Path(hook_res.stdout.strip())
        if not hook_path.is_absolute():
            hook_path = (repo_path / hook_path).resolve()
        state["has_pre_push_hook"] = hook_path.is_file()
    else:
        state["has_pre_push_hook"] = (repo_path / ".git" / "hooks" / "pre-push").is_file()

    return state


def _fetch_pypi_version(package_name: str) -> str:
    """Query PyPI JSON API with a 4s timeout, degrading cleanly when offline."""
    encoded = urllib.parse.quote(package_name, safe="-_.")
    url = f"https://pypi.org/pypi/{encoded}/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=PYPI_TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            version = payload.get("info", {}).get("version")
            return str(version) if version else "unavailable"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return "unpublished"
        return "unavailable"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return "offline"
    except Exception:
        return "offline"


def _fetch_last_ci(repo_path: Path) -> dict[str, Any]:
    """Fetch the latest GitHub Actions run via gh CLI with a 5s timeout."""
    gh_exe = shutil.which("gh")
    if not gh_exe:
        return {"status": "unavailable", "reason": "gh CLI not found in PATH"}
    if not repo_path.is_dir() or not (repo_path / ".git").exists():
        return {"status": "unavailable", "reason": "not a git repository"}

    try:
        res = subprocess.run(
            [
                gh_exe,
                "run",
                "list",
                "-L",
                "1",
                "--json",
                "workflowName,status,conclusion,headBranch,databaseId,createdAt",
            ],
            cwd=str(repo_path),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
            creationflags=_SUBPROCESS_FLAGS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "offline", "reason": "gh run list timed out"}
    except Exception as exc:
        msg, _ = redact_secrets(str(exc))
        return {"status": "unavailable", "reason": msg}

    if res.returncode != 0:
        err_text = (res.stderr or res.stdout or "gh run list failed").strip()
        err_text, _ = redact_secrets(err_text)
        return {"status": "unavailable", "reason": err_text}

    try:
        runs = json.loads(res.stdout or "[]")
    except json.JSONDecodeError:
        return {"status": "unavailable", "reason": "invalid JSON from gh CLI"}

    if not isinstance(runs, list) or not runs:
        return {"status": "none"}

    latest = runs[0] if isinstance(runs[0], dict) else {}
    run_id = latest.get("databaseId")
    return {
        "workflow": latest.get("workflowName"),
        "status": latest.get("status"),
        "conclusion": latest.get("conclusion"),
        "branch": latest.get("headBranch"),
        "run_id": str(run_id) if run_id is not None else None,
        "created_at": latest.get("createdAt"),
    }


def _snapshot_single_repo(
    repo_path: Path,
    *,
    include_pypi: bool,
    include_ci: bool,
    max_dirty_files: int,
) -> dict[str, Any]:
    """Build the introspection snapshot record for one repository."""
    exists = repo_path.is_dir()
    git_state = _inspect_git_state(repo_path, max_dirty_files=max_dirty_files)
    pkg_name, local_version = _parse_local_package_meta(repo_path)

    pypi_version: str | None = None
    if include_pypi:
        if exists:
            pypi_version = _fetch_pypi_version(pkg_name or repo_path.name)
        else:
            pypi_version = "unavailable"

    last_ci: dict[str, Any] | None = None
    if include_ci:
        if exists:
            last_ci = _fetch_last_ci(repo_path)
        else:
            last_ci = {"status": "unavailable", "reason": "repository path does not exist"}

    return {
        "name": repo_path.name,
        "path": str(repo_path),
        "exists": exists,
        "branch": git_state["branch"],
        "dirty_count": git_state["dirty_count"],
        "dirty_files": git_state["dirty_files"],
        "ahead": git_state["ahead"],
        "behind": git_state["behind"],
        "head": git_state["head"],
        "has_pre_push_hook": git_state["has_pre_push_hook"],
        "local_version": local_version,
        "pypi_version": pypi_version,
        "last_ci": last_ci,
    }


def fleet_snapshot(
    repos: list[str] | None = None,
    include_pypi: bool = True,
    include_ci: bool = True,
    max_dirty_files: int = 20,
) -> dict[str, Any]:
    """Capture a concurrent, deterministic status snapshot across registered fleet repos."""
    registered = _load_registered_paths()
    targets = _filter_workspaces(registered, repos)

    repo_results: list[dict[str, Any]] = []
    if targets:
        workers = min(MAX_WORKERS, len(targets))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            repo_results = list(
                pool.map(
                    lambda p: _snapshot_single_repo(
                        p,
                        include_pypi=include_pypi,
                        include_ci=include_ci,
                        max_dirty_files=max_dirty_files,
                    ),
                    targets,
                )
            )

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "count": len(repo_results),
        "include_pypi": include_pypi,
        "include_ci": include_ci,
        "repos": repo_results,
    }


def _escape_md_cell(val: str) -> str:
    return val.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def render_fleet_snapshot_markdown(snapshot: dict[str, Any]) -> str:
    """Render a fleet_snapshot dict into a compact Markdown table."""
    repos = snapshot.get("repos", [])
    if not repos:
        return "No matching workspaces found."

    lines = [
        "| Repo | Branch | Dirty | Sync | Head | Hook | Local | PyPI | CI |",
        "| --- | --- | ---: | --- | --- | :---: | --- | --- | --- |",
    ]
    for r in repos:
        name = _escape_md_cell(str(r.get("name", "")))
        if not r.get("exists", False):
            lines.append(f"| {name} | missing | - | - | - | - | - | - | - |")
            continue

        branch = _escape_md_cell(str(r.get("branch") or "-"))
        dirty = str(r.get("dirty_count", 0))

        ahead = r.get("ahead")
        behind = r.get("behind")
        if ahead is None and behind is None:
            sync = "-"
        else:
            sync = f"+{ahead or 0}/-{behind or 0}"

        head = r.get("head")
        if isinstance(head, dict) and head.get("sha"):
            subj = _escape_md_cell(str(head.get("subject") or ""))
            if len(subj) > 36:
                subj = subj[:33] + "..."
            head_cell = f"`{head['sha']}` {subj}".strip()
        else:
            head_cell = "-"

        hook = "yes" if r.get("has_pre_push_hook") else "no"
        local_ver = _escape_md_cell(str(r.get("local_version") or "-"))
        pypi_ver = _escape_md_cell(str(r.get("pypi_version") or "-"))

        last_ci = r.get("last_ci")
        if isinstance(last_ci, dict):
            conclusion = last_ci.get("conclusion")
            status = last_ci.get("status")
            ci_cell = _escape_md_cell(str(conclusion or status or "-"))
        else:
            ci_cell = "-"

        lines.append(
            f"| {name} | {branch} | {dirty} | {sync} | {head_cell} | {hook} | "
            f"{local_ver} | {pypi_ver} | {ci_cell} |"
        )

    return "\n".join(lines)


def fetch_ci_failed_logs(
    repo_path: str | None = None,
    run_id: str | None = None,
    tail_lines: int = 80,
) -> dict[str, Any]:
    """Fetch secret-redacted trailing failure logs for a GitHub Actions run."""
    resolved = _resolve_single_repo(repo_path)
    result: dict[str, Any] = {
        "repo": str(resolved),
        "run_id": str(run_id) if run_id is not None else None,
        "workflow": None,
        "branch": None,
        "total_lines": 0,
        "truncated": False,
        "log_tail": "",
        "error": None,
    }

    if not resolved.is_dir():
        result["error"] = f"Repository directory does not exist: {resolved}"
        return result

    gh_exe = shutil.which("gh")
    if not gh_exe:
        result["error"] = "gh CLI not found in PATH"
        return result

    target_run_id = str(run_id).strip() if run_id else None
    if not target_run_id:
        try:
            list_res = subprocess.run(
                [
                    gh_exe,
                    "run",
                    "list",
                    "--status",
                    "failure",
                    "-L",
                    "1",
                    "--json",
                    "databaseId,workflowName,headBranch,createdAt",
                ],
                cwd=str(resolved),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=GH_TIMEOUT_SECONDS,
                creationflags=_SUBPROCESS_FLAGS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result["error"] = "offline: gh run list timed out"
            return result
        except Exception as exc:
            err, _ = redact_secrets(str(exc))
            result["error"] = err
            return result

        if list_res.returncode != 0:
            raw_err = (list_res.stderr or list_res.stdout or "gh run list failed").strip()
            result["error"], _ = redact_secrets(raw_err)
            return result

        try:
            runs = json.loads(list_res.stdout or "[]")
        except json.JSONDecodeError:
            result["error"] = "Invalid JSON returned by gh run list"
            return result

        if not isinstance(runs, list) or not runs:
            result["error"] = "No failed CI runs found"
            return result

        latest = runs[0] if isinstance(runs[0], dict) else {}
        db_id = latest.get("databaseId")
        if db_id is None:
            result["error"] = "Latest failed CI run missing databaseId"
            return result
        target_run_id = str(db_id)
        result["run_id"] = target_run_id
        wf = latest.get("workflowName")
        br = latest.get("headBranch")
        result["workflow"] = redact_secrets(str(wf))[0] if wf is not None else None
        result["branch"] = redact_secrets(str(br))[0] if br is not None else None

    try:
        view_res = subprocess.run(
            [gh_exe, "run", "view", target_run_id, "--log-failed"],
            cwd=str(resolved),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
            creationflags=_SUBPROCESS_FLAGS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result["error"] = "offline: gh run view timed out"
        return result
    except Exception as exc:
        err, _ = redact_secrets(str(exc))
        result["error"] = err
        return result

    if view_res.returncode != 0:
        raw_err = (view_res.stderr or view_res.stdout or "gh run view failed").strip()
        result["error"], _ = redact_secrets(raw_err)
        return result

    raw_log = view_res.stdout or ""
    redacted_log, _ = redact_secrets(raw_log)
    lines = redacted_log.splitlines()
    total = len(lines)
    result["total_lines"] = total

    keep = max(0, tail_lines)
    if keep == 0:
        kept_lines: list[str] = []
        result["truncated"] = total > 0
    elif total > keep:
        kept_lines = lines[-keep:]
        result["truncated"] = True
    else:
        kept_lines = lines
        result["truncated"] = False

    result["log_tail"] = "\n".join(kept_lines)
    return result


def get_latest_black_handoff(
    epic_slug: str | None = None,
    black_home: str | None = None,
    max_bytes: int = 16000,
) -> dict[str, Any]:
    """Find, parse, redact, and return the most recently modified BLACK epic handoff JSON."""
    home_raw = black_home or os.environ.get("BLACK_HOME") or str(Path.home() / ".black")
    home_path = Path(home_raw).expanduser().resolve()
    epics_dir = home_path / "epics"

    empty_resp: dict[str, Any] = {
        "found": False,
        "epic": epic_slug,
        "handoff_path": None,
        "modified_at": None,
        "payload": None,
        "recent_handoffs": [],
    }

    if not epics_dir.is_dir():
        return empty_resp

    pattern = f"{epic_slug}/handoffs/*.json" if epic_slug else "*/handoffs/*.json"
    candidates: list[tuple[float, str, Path]] = []
    try:
        for p in epics_dir.glob(pattern):
            if p.is_file():
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                candidates.append((mtime, str(p), p))
    except OSError:
        return empty_resp

    if not candidates:
        return empty_resp

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    recent_handoffs = [str(item[2]) for item in candidates[:5]]
    newest_mtime, _, newest_path = candidates[0]
    epic_name = newest_path.parent.parent.name
    modified_at = datetime.fromtimestamp(newest_mtime, tz=UTC).isoformat()

    raw_text = ""
    try:
        raw_text = newest_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        err, _ = redact_secrets(str(exc))
        return {
            "found": True,
            "epic": epic_name,
            "handoff_path": str(newest_path),
            "modified_at": modified_at,
            "payload": {"_read_error": err},
            "recent_handoffs": recent_handoffs,
        }

    try:
        parsed = json.loads(raw_text)
        redacted_payload, _ = _redact_obj(parsed)
    except json.JSONDecodeError as exc:
        redacted_text, _ = redact_secrets(raw_text)
        redacted_payload = {"_parse_error": str(exc), "preview": redacted_text}

    serialized = json.dumps(redacted_payload, ensure_ascii=False)
    encoded = serialized.encode("utf-8")
    if max_bytes >= 0 and len(encoded) > max_bytes:
        keep = max(0, max_bytes - 160)
        preview = encoded[:keep].decode("utf-8", errors="ignore")
        redacted_payload = {
            "_truncated": True,
            "_original_bytes": len(encoded),
            "_max_bytes": max_bytes,
            "preview": preview,
        }

    return {
        "found": True,
        "epic": epic_name,
        "handoff_path": str(newest_path),
        "modified_at": modified_at,
        "payload": redacted_payload,
        "recent_handoffs": recent_handoffs,
    }


def build_fleet_context_pack(
    repos: list[str] | None = None,
    preset: str = "seams",
    max_bytes: int = 32000,
    fmt: str = "markdown",
    globs: list[str] | None = None,
) -> dict[str, Any]:
    """Build a secret-redacted context pack across registered fleet workspaces."""
    cp_fmt = _CONTEXT_PACK_FMT_MAP.get(fmt.lower())
    if cp_fmt is None:
        return {
            "repos": list(repos or []),
            "preset": preset,
            "format": fmt,
            "actual_bytes": 0,
            "truncated": False,
            "content": "",
            "error": f"Unsupported format '{fmt}'. Expected one of: markdown, md, json, txt.",
        }

    registered = _load_registered_paths()
    if repos:
        by_name: dict[str, list[Path]] = {}
        by_path: dict[str, Path] = {}
        for ws in registered:
            by_name.setdefault(ws.name.lower(), []).append(ws)
            by_path[_norm_path_key(ws)] = ws

        repo_paths: list[Path] = []
        seen: set[str] = set()
        for entry in repos:
            raw = entry.strip()
            if not raw:
                continue
            matches: list[Path] = []
            norm = _norm_path_key(raw)
            if norm in by_path:
                matches.append(by_path[norm])
            elif raw.lower() in by_name:
                matches.extend(by_name[raw.lower()])
            else:
                explicit = Path(raw).expanduser().resolve()
                if explicit.is_dir():
                    matches.append(explicit)
            for m in matches:
                key = _norm_path_key(m)
                if key not in seen:
                    seen.add(key)
                    repo_paths.append(m)
    else:
        repo_paths = list(registered)

    if not repo_paths:
        return {
            "repos": [],
            "preset": preset,
            "format": fmt,
            "actual_bytes": 0,
            "truncated": False,
            "content": "",
            "error": "No matching repositories found.",
        }

    try:
        pack = build_context_pack(
            repo_paths,
            include_globs=globs,
            preset=preset,  # type: ignore[arg-type]
            max_bytes=max_bytes,
            redact=True,
            fmt=cp_fmt,  # type: ignore[arg-type]
        )
        rendered = render_context_pack(pack, cp_fmt)  # type: ignore[arg-type]
        redacted_content, _ = redact_secrets(rendered)
    except Exception as exc:
        err, _ = redact_secrets(str(exc))
        return {
            "repos": [str(p) for p in repo_paths],
            "preset": preset,
            "format": fmt,
            "actual_bytes": 0,
            "truncated": False,
            "content": "",
            "error": err,
        }

    return {
        "repos": [str(p) for p in repo_paths],
        "preset": preset,
        "format": fmt,
        "actual_bytes": pack.get("actual_bytes", len(redacted_content.encode("utf-8"))),
        "truncated": bool(pack.get("truncated", False)),
        "content": redacted_content,
    }


__all__ = [
    "build_fleet_context_pack",
    "fetch_ci_failed_logs",
    "fleet_snapshot",
    "get_latest_black_handoff",
    "render_fleet_snapshot_markdown",
]
