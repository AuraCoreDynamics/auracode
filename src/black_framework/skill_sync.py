#!/usr/bin/env python3
"""BLACK Framework AuraSprout Skill Sync Engine (v1.1).

Deterministic pure-stdlib utility that inspects AuraSprout's registered apps
(`installed_apps.json` and each app's `app.manifest.json` / `sourcePath`),
collects all declared skills, and syncs them into the active workspace and
discovered agentic harness / IDE skill directories.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def default_aurasprout_user_root(home_dir: Path | None = None) -> Path:
    """Resolve the default AuraSprout user data root."""
    env_home = os.environ.get("AURASPROUT_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    home = Path(home_dir).resolve() if home_dir else Path.home().resolve()
    if platform.system().lower() == "windows":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (home / "AppData" / "Local")
        return (base / "AuraSprout").resolve()
    return (home / ".aurasprout").resolve()


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or Windows NTFS junction/reparse point."""
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc) and is_junc():
        return True
    return False


def _remove_dest(dest: Path) -> None:
    """Safely remove an existing skill directory, symlink, or NTFS junction."""
    if not dest.exists() and not _is_reparse_or_symlink(dest):
        return
    if _is_reparse_or_symlink(dest):
        try:
            dest.rmdir()
        except OSError:
            dest.unlink(missing_ok=True)
    elif dest.is_dir():
        shutil.rmtree(dest)
    else:
        dest.unlink(missing_ok=True)


def _create_link_or_copy(src: Path, dest: Path, mode: str) -> str:
    """Sync src skill directory to dest using 'copy' or 'junction'."""
    effective_mode = mode
    if mode == "auto":
        # Antigravity's .agents/skills scanner skips symlinks/junctions; use real copies there.
        effective_mode = "copy" if dest.parent.parent.name == ".agents" else "junction"

    _remove_dest(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if effective_mode == "junction":
        if platform.system().lower() == "windows":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dest), str(src)],
                capture_output=True,
                text=True,
                shell=False,
            )
            if res.returncode == 0:
                return "junction"
        else:
            res = subprocess.run(
                ["ln", "-s", str(src), str(dest)],
                capture_output=True,
                text=True,
                shell=False,
            )
            if res.returncode == 0:
                return "symlink"

    shutil.copytree(src, dest)
    return "copy"


def _collect_skills_from_paths(
    base_dirs: list[Path],
    explicit_skill_paths: list[str] | tuple[str, ...] = (),
) -> tuple[dict[str, Path], str]:
    """Collect {skill_name: skill_dir} and optional manifest version from candidate roots."""
    skill_sources: dict[str, Path] = {}
    detected_version = ""

    for base in base_dirs:
        if not base.is_dir():
            continue
        manifest_path = base / "app.manifest.json"
        if manifest_path.is_file():
            try:
                mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(mdata, dict):
                    if not detected_version and mdata.get("version"):
                        detected_version = str(mdata["version"])
                    dist_skills = mdata.get("distribution", {}).get("skills", [])
                    if isinstance(dist_skills, list):
                        for rel in dist_skills:
                            sp = (base / str(rel)).resolve()
                            if sp.is_dir() and (sp / "SKILL.md").is_file():
                                skill_sources.setdefault(sp.name, sp)
            except (OSError, json.JSONDecodeError):
                pass
        skills_sub = base / "skills"
        if skills_sub.is_dir():
            for child in sorted(skills_sub.iterdir(), key=lambda p: p.name):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    skill_sources.setdefault(child.name, child.resolve())

    for reg_path in explicit_skill_paths:
        rp = Path(str(reg_path))
        if rp.is_dir() and (rp / "SKILL.md").is_file():
            resolved = rp.resolve()
            skill_sources.setdefault(resolved.name, resolved)

    return skill_sources, detected_version


def _venv_aurasprout_bundle_candidates(python_path: Path) -> list[Path]:
    """Return candidate bundled skill roots inside a standalone/venv interpreter."""
    candidates: list[Path] = []
    venv_root = python_path.parent.parent
    win_site = venv_root / "Lib" / "site-packages" / "aurasprout" / "_bundled"
    candidates.append(win_site)
    lib_dir = venv_root / "lib"
    if lib_dir.is_dir():
        for py_dir in sorted(lib_dir.glob("python*")):
            candidates.append(py_dir / "site-packages" / "aurasprout" / "_bundled")
    return [c for c in candidates if c.is_dir()]


def _aurasprout_package_candidates() -> tuple[list[Path], str]:
    """Inspect active environment's installed/editable aurasprout package for skills."""
    candidates: list[Path] = []
    version = ""
    try:
        spec = importlib.util.find_spec("aurasprout")
    except (ImportError, ValueError):
        spec = None
    if spec and spec.origin:
        pkg_dir = Path(spec.origin).resolve().parent
        for cand in (pkg_dir / "_bundled", *(pkg_dir.parents[1:2])):
            if cand.is_dir() and cand not in candidates:
                candidates.append(cand)
    try:
        version = importlib.metadata.version("aurasprout")
    except importlib.metadata.PackageNotFoundError:
        pass
    return candidates, version


def _discover_innate_aurasprout(
    root: Path,
    *,
    allow_package_fallback: bool,
) -> dict[str, Any] | None:
    """Resolve AuraSprout's innate skills without requiring explicit app attach."""
    base_dirs: list[Path] = []
    explicit_skills: list[str] = []
    receipt_file = root / "standalone_install.json"

    if receipt_file.is_file():
        try:
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            receipt = {}
        if isinstance(receipt, dict):
            install_dir = receipt.get("install_dir")
            if install_dir:
                p = Path(str(install_dir))
                if p.is_dir() and p not in base_dirs:
                    base_dirs.append(p)
            py_path = receipt.get("python_path")
            if py_path:
                for venv_cand in _venv_aurasprout_bundle_candidates(Path(str(py_path))):
                    if venv_cand not in base_dirs:
                        base_dirs.append(venv_cand)
            for item in receipt.get("registered_skills") or []:
                explicit_skills.append(str(item))

    pkg_version = ""
    if allow_package_fallback or receipt_file.is_file():
        pkg_cands, pkg_version = _aurasprout_package_candidates()
        for pc in pkg_cands:
            if pc not in base_dirs:
                base_dirs.append(pc)

    if not base_dirs and not explicit_skills:
        return None

    skill_sources, manifest_version = _collect_skills_from_paths(base_dirs, explicit_skills)
    if not skill_sources:
        return None

    return {
        "app_id": "aurasprout",
        "version": manifest_version or pkg_version,
        "skills": [
            {"name": name, "source": str(path)} for name, path in sorted(skill_sources.items())
        ],
    }


def _import_aurasprout_harness():
    """Return aurasprout.installer.harness if installed and provides sync_registered_skills."""
    try:
        from aurasprout.installer import harness as sprout_harness

        if callable(getattr(sprout_harness, "sync_registered_skills", None)):
            return sprout_harness
    except ImportError:
        return None
    return None


def discover_app_skills(
    user_root: Path | None = None,
    app_ids: list[str] | None = None,
) -> tuple[Path, list[dict[str, Any]]]:
    """Read AuraSprout installed_apps.json and innate AuraSprout skills per app."""
    sprout_harness = _import_aurasprout_harness()
    if sprout_harness is not None and callable(
        getattr(sprout_harness, "discover_app_skills", None)
    ):
        return sprout_harness.discover_app_skills(user_root=user_root, app_ids=app_ids)

    root = Path(user_root).resolve() if user_root else default_aurasprout_user_root()
    apps_file = root / "installed_apps.json"
    apps_map: dict[str, Any] = {}

    if apps_file.is_file():
        try:
            data = json.loads(apps_file.read_text(encoding="utf-8"))
            raw_apps = data.get("apps", {}) if isinstance(data, dict) else {}
            if isinstance(raw_apps, dict):
                apps_map = raw_apps
        except (OSError, json.JSONDecodeError):
            apps_map = {}

    filter_set = {a.strip().lower() for a in (app_ids or []) if a.strip()}
    discovered: list[dict[str, Any]] = []
    seen_app_ids: set[str] = set()

    for app_id, rec in apps_map.items():
        if not isinstance(rec, dict):
            continue
        if filter_set and app_id.lower() not in filter_set:
            continue

        base_dirs: list[Path] = []
        for key in ("sourcePath", "installPath"):
            val = rec.get(key)
            if val:
                p = Path(str(val))
                if p.is_dir() and p not in base_dirs:
                    base_dirs.append(p)

        skill_sources, manifest_version = _collect_skills_from_paths(
            base_dirs,
            [str(p) for p in (rec.get("registeredSkills", []) or [])],
        )

        if skill_sources:
            seen_app_ids.add(app_id.lower())
            discovered.append(
                {
                    "app_id": app_id,
                    "version": str(rec.get("version") or manifest_version or ""),
                    "skills": [
                        {"name": name, "source": str(path)}
                        for name, path in sorted(skill_sources.items())
                    ],
                }
            )

    if "aurasprout" not in seen_app_ids and (not filter_set or "aurasprout" in filter_set):
        innate_sprout = _discover_innate_aurasprout(
            root,
            allow_package_fallback=(user_root is None or "aurasprout" in filter_set),
        )
        if innate_sprout is not None:
            discovered.append(innate_sprout)

    return apps_file, discovered


def discover_harness_skill_roots(
    *,
    workspace_root: Path | None = None,
    home_dir: Path | None = None,
    target: str = "all",
) -> list[dict[str, str]]:
    """Discover workspace and/or user-home IDE/agentic harness skill directories."""
    sprout_harness = _import_aurasprout_harness()
    if sprout_harness is not None and callable(
        getattr(sprout_harness, "discover_harness_skill_roots", None)
    ):
        return sprout_harness.discover_harness_skill_roots(
            workspace_root=workspace_root,
            home_dir=home_dir,
            target=target,
        )

    roots: list[dict[str, str]] = []
    seen: set[Path] = set()

    def _add(label: str, path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append({"harness": label, "path": str(resolved)})

    if target in ("workspace", "all") and workspace_root is not None:
        ws = Path(workspace_root).resolve()
        _add("workspace-antigravity", ws / ".agents" / "skills")
        for label, rel in (
            ("workspace-claude", ws / ".claude" / "skills"),
            ("workspace-gemini", ws / ".gemini" / "skills"),
        ):
            if rel.parent.is_dir():
                _add(label, rel)

    if target in ("user", "all"):
        home = Path(home_dir).resolve() if home_dir else Path.home().resolve()
        candidates = (
            ("user-antigravity", home / ".gemini" / "antigravity" / "skills"),
            ("user-gemini-cli", home / ".gemini" / "config" / "skills"),
            ("user-agents", home / ".agents" / "skills"),
            ("user-claude", home / ".claude" / "skills"),
            ("user-codex", home / ".codex" / "skills"),
            ("user-cursor", home / ".cursor" / "skills"),
        )
        for label, skill_dir in candidates:
            if skill_dir.parent.is_dir():
                _add(label, skill_dir)

    return roots


def sync_registered_skills(
    *,
    user_root: Path | None = None,
    workspace_root: Path | None = None,
    home_dir: Path | None = None,
    app_ids: list[str] | None = None,
    target: str = "all",
    mode: str = "copy",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Sync AuraSprout-registered app skills into discovered harness skill roots."""
    sprout_harness = _import_aurasprout_harness()
    if sprout_harness is not None:
        return sprout_harness.sync_registered_skills(
            user_root=user_root,
            workspace_root=workspace_root,
            home_dir=home_dir,
            app_ids=app_ids,
            target=target,
            mode=mode,
            dry_run=dry_run,
        )

    apps_file, apps = discover_app_skills(user_root=user_root, app_ids=app_ids)
    ws = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
    harness_roots = discover_harness_skill_roots(
        workspace_root=ws,
        home_dir=home_dir,
        target=target,
    )

    synced: list[dict[str, str]] = []
    for app in apps:
        for skill in app["skills"]:
            src = Path(skill["source"])
            for hr in harness_roots:
                dest = Path(hr["path"]) / skill["name"]
                if dry_run:
                    actual_mode = (
                        "copy"
                        if (
                            mode == "copy"
                            or (mode == "auto" and dest.parent.parent.name == ".agents")
                        )
                        else "junction"
                    )
                else:
                    actual_mode = _create_link_or_copy(src, dest, mode)
                synced.append(
                    {
                        "app_id": app["app_id"],
                        "skill": skill["name"],
                        "harness": hr["harness"],
                        "source": str(src),
                        "dest": str(dest),
                        "mode": actual_mode,
                    }
                )

    return {
        "installed_apps_file": str(apps_file),
        "installed_apps_exists": apps_file.is_file(),
        "apps_matched": [a["app_id"] for a in apps],
        "harness_roots": harness_roots,
        "synced_count": len(synced),
        "dry_run": dry_run,
        "synced": synced,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BLACK Framework AuraSprout Skill Sync Engine (v1.1)"
    )
    parser.add_argument("--app", action="append", default=[], help="Filter by AuraSprout appId")
    parser.add_argument(
        "--target",
        choices=["workspace", "user", "all"],
        default="all",
        help="Target skill roots to update",
    )
    parser.add_argument(
        "--mode",
        choices=["copy", "junction", "auto"],
        default="copy",
        help="Sync mode ('copy' for Antigravity compatibility, 'junction', or 'auto')",
    )
    parser.add_argument("--workspace", type=Path, default=Path("."), help="Workspace root")
    parser.add_argument("--user-root", type=Path, default=None, help="AuraSprout user root")
    parser.add_argument("--dry-run", action="store_true", help="Plan without modifying files")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    result = sync_registered_skills(
        user_root=args.user_root,
        workspace_root=args.workspace,
        app_ids=args.app or None,
        target=args.target,
        mode=args.mode,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Synced {result['synced_count']} skill target(s) across "
            f"{len(result['apps_matched'])} app(s) (dry_run={result['dry_run']})."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
