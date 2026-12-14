"""AuraSprout application deployment, packaging, manifest sync, and supervision integration for BLACK.

Provides optional but fully supported user-space deployment, zero-privilege installation,
.apkg archive generation (with SHA-256 integrity), and AuraSprout supervisor/catalog hooks.
Maintains zero required external runtime dependencies (pure standard library fallback).
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

__all__ = [
    "SPROUT_MANIFEST_NAME",
    "SPROUT_APP_ID",
    "validate_manifest",
    "generate_default_manifest",
    "scaffold_app_manifest",
    "sync_manifest",
    "find_aurasprout",
    "package_app",
    "package_black",
    "install_app",
    "install_black",
    "deploy_to_auragrid",
    "push_to_catalog",
    "get_deploy_targets",
    "get_deployment_status",
    "get_sprout_env",
    "check_sprout_deployment",
]

SPROUT_MANIFEST_NAME = "app.manifest.json"
SPROUT_APP_ID = "auracode"


def _read_project_version(repo_root: Path) -> tuple[str, str, str]:
    """Read name, version, and description from pyproject.toml."""
    import tomllib

    pyproject_path = repo_root / "pyproject.toml"
    name = "auracode"
    version = "1.0.0"
    description = "Unified terminal-native AI coding assistant, deterministic BLACK execution & architecture graph engine, and supervisory oversight workbench."

    if pyproject_path.is_file():
        try:
            parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project = parsed.get("project", {})
            if isinstance(project, dict):
                name = str(project.get("name") or name)
                version = str(project.get("version") or version)
                description = str(project.get("description") or description)
        except (OSError, tomllib.TOMLDecodeError):
            pass

    return name, version, description


def generate_default_manifest(repo_root: Path | str = ".") -> dict[str, Any]:
    """Generate canonical app.manifest.json dictionary for BLACK."""
    root = Path(repo_root).resolve()
    _, version, description = _read_project_version(root)

    # Discover skills
    skills_dir = root / "skills"
    skills_list: list[str] = []
    if skills_dir.is_dir():
        for item in sorted(skills_dir.iterdir()):
            if item.is_dir() and (item / "SKILL.md").is_file():
                skills_list.append(f"skills/{item.name}")

    if not skills_list:
        skills_list = [
            "skills/black-orchestrator",
            "skills/black-epic-orchestrator",
            "skills/black-plan-and-score",
            "skills/black-preflight-and-redteam",
            "skills/black-ci-and-repair",
        ]

    # Discover schema artifacts
    artifacts_list = [
        "src/auracode/black/schemas/*.json",
        "src/auracode/black/framework_registry.yaml",
        "src/auracode/black/packs/*.md",
    ]

    manifest: dict[str, Any] = {
        "$schema": "https://auragrid.io/schemas/app.manifest.schema.json",
        "appId": SPROUT_APP_ID,
        "name": "AuraCode - Unified DevSecOps & BLACK Deterministic Engineering Plane",
        "version": version,
        "description": description,
        "websiteUrl": "https://github.com/AuraCoreDynamics/auracode",
        "repositoryUrl": "https://github.com/AuraCoreDynamics/auracode.git",
        "services": [
            {
                "masId": "auracode-workbench",
                "displayName": "AuraCode & BLACK Supervisory Oversight Workbench",
                "mode": "LocalOnly",
                "runtime": "Python",
                "pythonConfig": {
                    "scriptPath": "src/auracode/black/cli.py",
                    "pythonExecutable": "python",
                    "arguments": "-m black_framework.cli ui --port 8765",
                    "managedVenv": "sprout-auracode",
                    "managedVenvName": "sprout-auracode",
                },
            },
            {
                "masId": "auracode-issue-curator",
                "displayName": "AuraCode Issue-Curator & Effort Aggregation MAS",
                "mode": "CellSingleton",
                "runtime": "Python",
                "pythonConfig": {
                    "scriptPath": "src/auracode/curator/mas.py",
                    "pythonExecutable": "python",
                    "arguments": "-m auracode.curator.mas",
                    "managedVenv": "sprout-auracode",
                    "managedVenvName": "sprout-auracode",
                },
            },
        ],
        "guiEntryPoints": [
            {
                "name": "workbench",
                "context": "Python",
                "entryCommand": "python -m auracode.black.cli ui --port {port}",
                "description": "Launch Unified AuraCode & BLACK Oversight Workbench",
            },
        ],
        "distribution": {
            "channels": ["stable"],
            "artifacts": artifacts_list,
            "skills": skills_list,
            "entrypointCommand": "python -m auracode.black.cli ui --port {port}",
            "defaultPort": 8765,
            "createDesktopShortcut": True,
            "createLaunchers": True,
            "tags": [
                "auracode",
                "black",
                "deterministic",
                "dag",
                "architecture-graph",
                "preflight",
                "sbom",
                "workbench",
                "control-plane",
            ],
        },
    }
    return manifest


def validate_manifest(
    manifest_path_or_data: Path | dict[str, Any] | None = None,
    repo_root: Path | str = ".",
) -> tuple[bool, list[str], dict[str, Any]]:
    """Validate app.manifest.json structure, required fields, and referenced artifacts."""
    root = Path(repo_root).resolve()
    errors: list[str] = []
    data: dict[str, Any] = {}

    if isinstance(manifest_path_or_data, dict):
        data = manifest_path_or_data
    else:
        manifest_path = (
            Path(manifest_path_or_data) if manifest_path_or_data else root / SPROUT_MANIFEST_NAME
        )
        if not manifest_path.is_file():
            return False, [f"Manifest file not found: {manifest_path}"], {}
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            return False, [f"Failed to read/parse manifest: {exc}"], {}

    # Required top-level fields
    app_id = data.get("appId")
    if not app_id or not isinstance(app_id, str):
        errors.append("Manifest missing required string 'appId'")
    elif not app_id.replace("-", "").replace("_", "").replace(".", "").isalnum():
        errors.append(
            f"Invalid appId '{app_id}': must be alphanumeric with dots, hyphens, or underscores"
        )

    if not data.get("name") or not isinstance(data.get("name"), str):
        errors.append("Manifest missing required string 'name'")

    if not data.get("version") or not isinstance(data.get("version"), str):
        errors.append("Manifest missing required string 'version'")

    services = data.get("services")
    if not isinstance(services, list) or len(services) == 0:
        errors.append("Manifest 'services' must be a non-empty list of MAS service definitions")
    else:
        for idx, svc in enumerate(services):
            if not isinstance(svc, dict):
                errors.append(f"Service at index {idx} must be a dictionary")
                continue
            if not svc.get("masId"):
                errors.append(f"Service at index {idx} missing required 'masId'")
            if svc.get("mode") not in ("LocalOnly", "CellSingleton", "Distributed"):
                errors.append(f"Service '{svc.get('masId')}' has invalid mode: {svc.get('mode')}")
            if svc.get("runtime") not in (
                "Python",
                "Container",
                "CSharp",
                "PowerShell",
                "Wasm",
                "WrappedTask",
            ):
                errors.append(
                    f"Service '{svc.get('masId')}' has unsupported runtime: {svc.get('runtime')}"
                )

    dist = data.get("distribution")
    if not isinstance(dist, dict):
        errors.append("Manifest 'distribution' must be a dictionary")
    else:
        if not dist.get("channels") or not isinstance(dist.get("channels"), list):
            errors.append("Distribution missing 'channels' list")
        if not dist.get("entrypointCommand"):
            errors.append("Distribution missing required 'entrypointCommand'")

    # Try optional aurasprout validator if aurasprout library is installed in environment
    try:
        import importlib

        models_mod = importlib.import_module("aurasprout.catalog.models")
        app_manifest_cls = getattr(models_mod, "AppManifest", None)
        if app_manifest_cls:
            app_manifest_cls.from_dict(data)
    except (ImportError, AttributeError):
        pass
    except (ValueError, KeyError, TypeError) as exc:
        errors.append(f"AuraSprout schema validation error: {exc}")

    return len(errors) == 0, errors, data


def sync_manifest(repo_root: Path | str = ".") -> tuple[Path, dict[str, Any]]:
    """Synchronize app.manifest.json at repo root with pyproject.toml and discovered assets."""
    root = Path(repo_root).resolve()
    manifest_path = root / SPROUT_MANIFEST_NAME
    manifest_data = generate_default_manifest(root)
    manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")
    return manifest_path, manifest_data


def _slugify_app_id(raw: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_.") else "-" for ch in raw.strip().lower())
    cleaned = cleaned.strip("-_.")
    return cleaned or "aura-app"


def _detect_entry_script(root: Path) -> str:
    for cand in ("app.py", "main.py", "server.py", "src/app.py", "src/main.py"):
        if (root / cand).is_file():
            return cand
    return "app.py"


def scaffold_app_manifest(
    repo_root: Path | str = ".",
    *,
    app_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    runtime: str = "Python",
    mode: str = "LocalOnly",
    script_path: str | None = None,
    port: int = 8765,
    managed_venv: str | None = None,
    write: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """Generate and optionally write a valid auragrid-api app.manifest.json for any user app."""
    root = Path(repo_root).resolve()
    pkg_name, version, pkg_desc = _read_project_version(root)
    resolved_id = _slugify_app_id(
        app_id or (pkg_name if (root / "pyproject.toml").is_file() else root.name)
    )
    resolved_name = name or resolved_id.replace("-", " ").replace("_", " ").title()
    resolved_desc = description or pkg_desc or f"{resolved_name} application"
    resolved_script = script_path or _detect_entry_script(root)
    resolved_venv = managed_venv or f"sprout-{resolved_id}"
    valid_mode = mode if mode in ("LocalOnly", "CellSingleton", "Distributed") else "LocalOnly"
    valid_runtime = (
        runtime
        if runtime in ("Python", "Container", "CSharp", "PowerShell", "Wasm", "WrappedTask")
        else "Python"
    )

    manifest: dict[str, Any] = {
        "$schema": "https://auragrid.io/schemas/app.manifest.schema.json",
        "appId": resolved_id,
        "name": resolved_name,
        "version": version,
        "description": resolved_desc,
        "services": [
            {
                "masId": f"{resolved_id}-service",
                "displayName": resolved_name,
                "mode": valid_mode,
                "runtime": valid_runtime,
                "pythonConfig": {
                    "scriptPath": resolved_script,
                    "pythonExecutable": "python",
                    "arguments": f"--port {int(port)}",
                    "managedVenv": resolved_venv,
                    "managedVenvName": resolved_venv,
                },
            }
        ],
        "guiEntryPoints": [
            {
                "name": "main",
                "context": valid_runtime,
                "entryCommand": f"python {resolved_script} --port {{port}}",
                "description": f"Launch {resolved_name}",
            }
        ],
        "distribution": {
            "channels": ["stable"],
            "entrypointCommand": f"python {resolved_script} --port {{port}}",
            "defaultPort": int(port),
            "createDesktopShortcut": True,
            "createLaunchers": True,
        },
    }
    manifest_path = root / SPROUT_MANIFEST_NAME
    if write:
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest_path, manifest


def _resolve_sprout_user_root() -> Path:
    """Resolve AuraSprout user data root directory across OS platforms."""
    env_root = os.environ.get("AURASPROUT_HOME")
    if env_root:
        return Path(env_root).resolve()

    system = platform.system()
    if system == "Windows":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "AuraSprout"
        return Path.home() / "AppData" / "Local" / "AuraSprout"
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "aurasprout"
    return (
        Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "aurasprout"
    )


def find_aurasprout(
    cell_root: Path | str | None = None,
    user_root: Path | str | None = None,
    app_id: str = SPROUT_APP_ID,
) -> dict[str, Any]:
    """Discover available AuraSprout runners, executables, bootstrappers, and installed state."""
    u_root = Path(user_root).resolve() if user_root else _resolve_sprout_user_root()
    c_root = Path(cell_root).resolve() if cell_root else None

    runner_type: str | None = None
    runner_path: str | None = None
    runner_cmd: list[str] = []

    # 1. Check if 'aurasprout' executable is on PATH or in standalone bin
    exe = shutil.which("aurasprout")
    if not exe:
        for cand_exe in (
            u_root / "standalone" / "bin" / "aurasprout.bat",
            u_root / "standalone" / "bin" / "aurasprout.ps1",
            u_root / "standalone" / "bin" / "aurasprout",
        ):
            if cand_exe.is_file():
                exe = str(cand_exe)
                break
    if exe:
        runner_type = "cli"
        runner_path = exe
        if exe.endswith(".ps1"):
            runner_cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe]
        else:
            runner_cmd = [exe]

    # 2. Check sibling repositories or dev directory for bootstrapper
    if not runner_type:
        candidates = [
            Path("C:/projects/auracore/aurasprout"),
            Path("c:/dev/aurasprout"),
            Path("../aurasprout"),
            Path("../../aurasprout"),
        ]
        for cand in candidates:
            cand = cand.resolve()
            if platform.system() == "Windows":
                ps1 = cand / "aurasprout.ps1"
                if ps1.is_file():
                    runner_type = "ps1"
                    runner_path = str(ps1)
                    runner_cmd = [
                        "powershell",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(ps1),
                    ]
                    break
            else:
                sh = cand / "aurasprout.sh"
                if sh.is_file():
                    runner_type = "sh"
                    runner_path = str(sh)
                    runner_cmd = ["bash", str(sh)]
                    break

    # 3. Check if aurasprout is importable via python
    if not runner_type:
        try:
            import importlib.util

            if importlib.util.find_spec("aurasprout") is not None:
                runner_type = "module"
                runner_path = sys.executable
                runner_cmd = [sys.executable, "-m", "aurasprout"]
        except (ImportError, ValueError):
            pass

    # 4. Check registry for target app's installed record
    registry_file = u_root / "installed_apps.json"
    is_installed = False
    active_version: str | None = None
    install_record: dict[str, Any] | None = None

    if registry_file.is_file():
        try:
            reg_data = json.loads(registry_file.read_text(encoding="utf-8"))
            apps = reg_data.get("apps", {})
            if app_id in apps:
                is_installed = True
                install_record = apps[app_id]
                active_version = install_record.get("version")
        except (json.JSONDecodeError, OSError):
            pass

    # Also check app_dir active_version.json if present
    app_active_file = u_root / "apps" / app_id / "active_version.json"
    if app_active_file.is_file() and not active_version:
        try:
            act_data = json.loads(app_active_file.read_text(encoding="utf-8"))
            active_version = act_data.get("activeVersion")
            is_installed = True
        except (json.JSONDecodeError, OSError):
            pass

    return {
        "available": runner_type is not None,
        "runner_type": runner_type,
        "runner_path": runner_path,
        "runner_cmd": runner_cmd,
        "user_root": str(u_root),
        "cell_root": str(c_root) if c_root else None,
        "installed": is_installed,
        "active_version": active_version,
        "record": install_record,
    }


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _copy_clean_tree(src: Path, dst: Path) -> None:
    ignore = shutil.ignore_patterns(
        "__pycache__",
        "*.pyc",
        ".git",
        ".github",
        ".venv",
        "venv",
        ".bootstrapped_python",
        "*.egg-info",
        "dist",
        "build",
        ".pytest_cache",
        ".ruff_cache",
        ".sprout",
        ".agents",
        "app_data",
        "dist_test",
    )
    shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)


def _build_deterministic_archive(
    root: Path,
    manifest: dict[str, Any],
    out_path: Path,
    wheelhouse_dir: Path | str | None = None,
) -> tuple[str, int]:
    """Create a deterministic ZIP-based .apkg/.agp archive and return (sha256, size_bytes)."""
    app_id = str(manifest.get("appId") or "aura-app")
    staging = Path(tempfile.mkdtemp(prefix=f"black_pkg_{app_id}_"))
    try:
        src_dst = staging / "src"
        src_dst.mkdir(parents=True, exist_ok=True)
        _copy_clean_tree(root, src_dst)

        manifest_file = staging / SPROUT_MANIFEST_NAME
        manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        if wheelhouse_dir:
            wh_path = Path(wheelhouse_dir).resolve()
            if wh_path.is_dir():
                wheels_dst = staging / "wheels"
                wheels_dst.mkdir(parents=True, exist_ok=True)
                for whl in sorted(wh_path.glob("*.whl")):
                    shutil.copy2(whl, wheels_dst / whl.name)

        if out_path.exists():
            out_path.unlink()

        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for dirpath, _, filenames in os.walk(staging):
                for fname in sorted(filenames):
                    f_full = Path(dirpath) / fname
                    rel = f_full.relative_to(staging)
                    zf.write(f_full, rel.as_posix())

        return _compute_sha256(out_path), out_path.stat().st_size
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def package_app(
    repo_root: Path | str = ".",
    out_dir: Path | str = "dist",
    channel: str = "stable",
    publish_dir: Path | str | None = None,
    archive_format: str = "zip",
    wheelhouse_dir: Path | str | None = None,
    *,
    is_black_self: bool = False,
) -> dict[str, Any]:
    """Package any application into a canonical .apkg distribution archive with SHA-256."""
    root = Path(repo_root).resolve()
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    valid, _errors, manifest = validate_manifest(repo_root=root)
    if not valid:
        if is_black_self or (
            (root / "src" / "auracode" / "black").is_dir()
            or (root / "src" / "black_framework").is_dir()
        ):
            _, manifest = sync_manifest(root)
        else:
            _, manifest = scaffold_app_manifest(root, write=True)

    version = str(manifest.get("version", "1.0.0"))
    app_id = str(
        manifest.get("appId", SPROUT_APP_ID if is_black_self else _slugify_app_id(root.name))
    )

    sprout_info = find_aurasprout(app_id=app_id)
    if sprout_info["available"] and sprout_info["runner_cmd"]:
        cmd = list(sprout_info["runner_cmd"])
        cmd.extend(
            [
                "package",
                str(root),
                "--out",
                str(out),
                "--format",
                archive_format,
                "--channel",
                channel,
                "--json",
            ]
        )
        if wheelhouse_dir:
            cmd.extend(["--wheelhouse", str(Path(wheelhouse_dir).resolve())])
        if publish_dir:
            cmd.extend(["--publish", str(Path(publish_dir).resolve())])

        try:
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            try:
                data = json.loads(res.stdout.strip())
                data["method"] = "aurasprout_runner"
                return data
            except json.JSONDecodeError:
                pass
        except (subprocess.SubprocessError, OSError):
            pass

    apkg_name = f"{app_id}-{version}.apkg"
    apkg_path = out / apkg_name
    sha256_hex, size_bytes = _build_deterministic_archive(
        root, manifest, apkg_path, wheelhouse_dir=wheelhouse_dir
    )

    published_path: str | None = None
    if publish_dir:
        pub = Path(publish_dir).resolve()
        pub_apps = pub / "apps" / app_id
        pub_apps.mkdir(parents=True, exist_ok=True)
        target_pkg = pub_apps / apkg_name
        shutil.copy2(apkg_path, target_pkg)
        published_path = str(target_pkg)

    return {
        "appId": app_id,
        "version": version,
        "packagePath": str(apkg_path),
        "sha256": sha256_hex,
        "sizeBytes": size_bytes,
        "publishedTo": published_path,
        "method": "native_deterministic",
    }


def package_black(
    repo_root: Path | str = ".",
    out_dir: Path | str = "dist",
    channel: str = "stable",
    publish_dir: Path | str | None = None,
    archive_format: str = "zip",
    wheelhouse_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Package BLACK into a canonical .apkg distribution archive with SHA-256 verification."""
    return package_app(
        repo_root=repo_root,
        out_dir=out_dir,
        channel=channel,
        publish_dir=publish_dir,
        archive_format=archive_format,
        wheelhouse_dir=wheelhouse_dir,
        is_black_self=True,
    )


def install_app(
    repo_root: Path | str = ".",
    editable: bool = True,
    create_shortcut: bool = True,
    port: int = 8765,
    mvenv: str | None = None,
) -> dict[str, Any]:
    """Deploy/install an application into local AuraSprout user-space."""
    root = Path(repo_root).resolve()
    valid, _errors, manifest = validate_manifest(repo_root=root)
    if not valid and not (root / SPROUT_MANIFEST_NAME).is_file():
        if (root / "src" / "auracode" / "black").is_dir() or (
            root / "src" / "black_framework"
        ).is_dir():
            _, manifest = sync_manifest(root)
        else:
            _, manifest = scaffold_app_manifest(root, port=port, managed_venv=mvenv, write=True)

    app_id = str(manifest.get("appId") or _slugify_app_id(root.name))
    sprout_info = find_aurasprout(app_id=app_id)

    if not sprout_info["available"]:
        return {
            "success": False,
            "error": (
                "AuraSprout runner or bootstrapper not found on system.\n"
                "To deploy via AuraSprout, clone or install aurasprout from:\n"
                "  https://github.com/AuraCoreDynamics/aurasprout\n"
                "or run './aurasprout.ps1 self-install' in the sibling aurasprout repo."
            ),
            "sprout_info": sprout_info,
        }

    cmd = list(sprout_info["runner_cmd"])
    cmd.extend(["install", str(root), "--port", str(port), "--json"])
    if editable:
        cmd.append("--editable")
    if create_shortcut:
        cmd.append("--shortcut")
    if mvenv:
        cmd.extend(["--mvenv", mvenv])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        try:
            data = json.loads(res.stdout.strip())
            return {"success": True, "appId": app_id, "details": data}
        except json.JSONDecodeError:
            return {"success": True, "appId": app_id, "output": res.stdout.strip()}
    except subprocess.CalledProcessError as exc:
        return {
            "success": False,
            "appId": app_id,
            "error": exc.stderr.strip() or exc.stdout.strip() or str(exc),
            "returncode": exc.returncode,
        }
    except OSError as exc:
        return {
            "success": False,
            "appId": app_id,
            "error": f"Failed to execute AuraSprout installer: {exc}",
        }


def install_black(
    repo_root: Path | str = ".",
    editable: bool = True,
    create_shortcut: bool = True,
    port: int = 8765,
    mvenv: str | None = None,
) -> dict[str, Any]:
    """Deploy/install BLACK into local AuraSprout user-space."""
    return install_app(
        repo_root=repo_root,
        editable=editable,
        create_shortcut=create_shortcut,
        port=port,
        mvenv=mvenv,
    )


def _resolve_auragrid_url(grid_url: str | None = None) -> str:
    raw = grid_url or os.environ.get("AURAGRID_NODE_URL") or "http://node-local:7077"
    return raw.strip().rstrip("/")


def deploy_to_auragrid(
    repo_root: Path | str = ".",
    *,
    grid_url: str | None = None,
    package_path: Path | str | None = None,
    reconcile: bool = True,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Package (.agp) and upload/deploy an application to a local or remote AuraGrid node."""
    root = Path(repo_root).resolve()
    target_url = _resolve_auragrid_url(grid_url)

    valid, errors, manifest = validate_manifest(repo_root=root)
    if not valid:
        if (root / "src" / "auracode" / "black").is_dir() or (
            root / "src" / "black_framework"
        ).is_dir():
            _, manifest = sync_manifest(root)
        elif not (root / SPROUT_MANIFEST_NAME).is_file():
            _, manifest = scaffold_app_manifest(root, write=True)
        else:
            return {
                "success": False,
                "target": "auragrid",
                "gridUrl": target_url,
                "error": f"Invalid manifest: {'; '.join(errors)}",
            }

    app_id = str(manifest.get("appId") or _slugify_app_id(root.name))
    version = str(manifest.get("version") or "1.0.0")

    temp_dir: Path | None = None
    try:
        if package_path:
            pkg = Path(package_path).resolve()
            if not pkg.is_file():
                return {
                    "success": False,
                    "target": "auragrid",
                    "gridUrl": target_url,
                    "appId": app_id,
                    "error": f"Package file not found: {pkg}",
                }
            sha256_hex = _compute_sha256(pkg)
        else:
            temp_dir = Path(tempfile.mkdtemp(prefix=f"black_agp_{app_id}_"))
            pkg = temp_dir / f"{app_id}-{version}.agp"
            sha256_hex, _ = _build_deterministic_archive(root, manifest, pkg)

        payload = pkg.read_bytes()
        req = urllib.request.Request(
            f"{target_url}/api/catalog/upload",
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/octet-stream",
                "X-Deploy-Immediately": "true" if reconcile else "false",
                "X-Filename": pkg.name,
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw_body = resp.read().decode("utf-8", errors="replace")
            try:
                parsed_resp: Any = json.loads(raw_body) if raw_body else {}
            except json.JSONDecodeError:
                parsed_resp = raw_body
            return {
                "success": status in (200, 201, 202),
                "target": "auragrid",
                "gridUrl": target_url,
                "appId": app_id,
                "version": version,
                "sha256": sha256_hex,
                "httpStatus": status,
                "reconcile": reconcile,
                "response": parsed_resp,
            }
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {
            "success": False,
            "target": "auragrid",
            "gridUrl": target_url,
            "appId": app_id,
            "httpStatus": exc.code,
            "error": err_body or str(exc),
        }
    except (urllib.error.URLError, OSError) as exc:
        return {
            "success": False,
            "target": "auragrid",
            "gridUrl": target_url,
            "appId": app_id,
            "error": f"Could not reach AuraGrid node at {target_url}: {exc}",
        }
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _push_http_stdlib(
    server_url: str,
    apkg_path: Path,
    *,
    token: str | None = None,
    channel: str = "stable",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Push an .apkg to an AuraSprout HTTP catalog server using pure Python stdlib."""
    parsed = urllib.parse.urlsplit(server_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid catalog server URL: {server_url!r}")
    base_url = f"{parsed.scheme}://{parsed.netloc}"

    resolved_token = (
        token or parsed.fragment or os.environ.get("AURASPROUT_UI_TOKEN") or ""
    ).strip()
    if not resolved_token:
        raise ValueError(
            "Bootstrap token required to push to remote AuraSprout catalog "
            "(pass --token, include #<token> in URL, or set AURASPROUT_UI_TOKEN)"
        )

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    auth_req = urllib.request.Request(
        f"{base_url}/api/v1/auth/session",
        data=json.dumps({"token": resolved_token}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with opener.open(auth_req, timeout=timeout) as auth_resp:
        auth_data = json.loads(auth_resp.read().decode("utf-8"))
        csrf_token = str(auth_data.get("csrfToken") or "")

    qs = urllib.parse.urlencode({"channel": channel, "filename": apkg_path.name})
    pub_req = urllib.request.Request(
        f"{base_url}/api/v1/catalog/publish?{qs}",
        data=apkg_path.read_bytes(),
        method="POST",
        headers={
            "Content-Type": "application/octet-stream",
            "X-CSRF-Token": csrf_token,
            "X-Filename": apkg_path.name,
        },
    )
    with opener.open(pub_req, timeout=timeout) as pub_resp:
        result = json.loads(pub_resp.read().decode("utf-8"))
        if isinstance(result, dict):
            result.setdefault("catalogUrl", f"{base_url}/catalog")
        return result


def push_to_catalog(
    repo_root: Path | str = ".",
    *,
    catalog_url: str | None = None,
    catalog_dir: Path | str | None = None,
    token: str | None = None,
    token_file: Path | str | None = None,
    channel: str = "stable",
    out_dir: Path | str = "dist",
    git_remote: str | None = None,
    git_branch: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Push/publish an application package to a remote HTTP, Git, or directory catalog."""
    root = Path(repo_root).resolve()
    pkg_info = package_app(
        repo_root=root, out_dir=out_dir, channel=channel, publish_dir=catalog_dir
    )
    apkg_path = Path(pkg_info["packagePath"])
    app_id = str(pkg_info.get("appId") or _slugify_app_id(root.name))
    sprout_info = find_aurasprout(app_id=app_id)

    if catalog_url:
        resolved_token = token
        if not resolved_token and token_file:
            tf = Path(token_file).resolve()
            if tf.is_file():
                raw = tf.read_text(encoding="utf-8").strip()
                if raw.startswith("{"):
                    try:
                        parsed_tok = json.loads(raw)
                        raw = str(parsed_tok.get("token") or raw)
                    except json.JSONDecodeError:
                        pass
                resolved_token = raw.strip()

        if sprout_info["available"] and sprout_info["runner_cmd"]:
            cmd = list(sprout_info["runner_cmd"]) + [
                "catalog",
                "push",
                str(apkg_path),
                "--server",
                catalog_url,
                "--channel",
                channel,
                "--json",
            ]
            if resolved_token:
                cmd.extend(["--token", resolved_token])
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, check=True)
                data = json.loads(res.stdout.strip())
                return {
                    "success": True,
                    "target": "remote_http_catalog",
                    "method": "aurasprout_runner",
                    "package": pkg_info,
                    "response": data,
                }
            except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
                # Fall through to pure-stdlib HTTP push only if subprocess failed to launch
                if isinstance(exc, subprocess.CalledProcessError):
                    return {
                        "success": False,
                        "target": "remote_http_catalog",
                        "error": exc.stderr.strip() or exc.stdout.strip() or str(exc),
                        "package": pkg_info,
                    }

        try:
            data = _push_http_stdlib(catalog_url, apkg_path, token=resolved_token, channel=channel)
            return {
                "success": True,
                "target": "remote_http_catalog",
                "method": "native_http",
                "package": pkg_info,
                "response": data,
            }
        except (urllib.error.URLError, ValueError, OSError, json.JSONDecodeError) as exc:
            return {
                "success": False,
                "target": "remote_http_catalog",
                "error": str(exc),
                "package": pkg_info,
            }

    if catalog_dir and git_remote:
        if sprout_info["available"] and sprout_info["runner_cmd"]:
            cmd = list(sprout_info["runner_cmd"]) + [
                "catalog",
                "git-push",
                "--catalog-dir",
                str(Path(catalog_dir).resolve()),
                "--remote",
                git_remote,
                "--json",
            ]
            if git_branch:
                cmd.extend(["--branch", git_branch])
            if message:
                cmd.extend(["--message", message])
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, check=True)
                return {
                    "success": True,
                    "target": "git_catalog",
                    "package": pkg_info,
                    "response": json.loads(res.stdout.strip()),
                }
            except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
                return {"success": False, "target": "git_catalog", "error": str(exc)}

    return {
        "success": True,
        "target": "local_catalog" if catalog_dir else "package_only",
        "package": pkg_info,
    }


def _probe_auragrid_node(grid_url: str, timeout: float = 1.5) -> dict[str, Any]:
    """Quick non-blocking probe of an AuraGrid node's /api/status endpoint."""
    try:
        req = urllib.request.Request(f"{grid_url}/api/status", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {"reachable": True, "url": grid_url, "status": data}
    except (urllib.error.URLError, ValueError, OSError, json.JSONDecodeError) as exc:
        return {"reachable": False, "url": grid_url, "error": str(exc)}


def get_deploy_targets(
    repo_root: Path | str = ".",
    grid_url: str | None = None,
) -> dict[str, Any]:
    """Inspect local runtimes (AuraSprout, AuraGrid) and configured catalog sources."""
    root = Path(repo_root).resolve()
    valid, errors, manifest = validate_manifest(repo_root=root)
    app_id = str(manifest.get("appId") or _slugify_app_id(root.name))
    sprout_info = find_aurasprout(app_id=app_id)
    resolved_grid = _resolve_auragrid_url(grid_url)

    catalog_sources: list[dict[str, Any]] = []
    u_root = Path(sprout_info["user_root"])
    sources_file = u_root / "catalog_sources.json"
    if sources_file.is_file():
        try:
            raw_sources = json.loads(sources_file.read_text(encoding="utf-8"))
            if isinstance(raw_sources, dict) and isinstance(raw_sources.get("sources"), list):
                catalog_sources = raw_sources["sources"]
            elif isinstance(raw_sources, list):
                catalog_sources = raw_sources
        except (json.JSONDecodeError, OSError):
            pass

    return {
        "repoRoot": str(root),
        "appId": app_id,
        "manifestExists": (root / SPROUT_MANIFEST_NAME).is_file(),
        "manifestValid": valid,
        "manifestErrors": errors,
        "manifestVersion": manifest.get("version"),
        "localAuraSprout": {
            "available": sprout_info["available"],
            "runnerType": sprout_info["runner_type"],
            "installed": sprout_info["installed"],
            "activeVersion": sprout_info["active_version"],
            "userRoot": sprout_info["user_root"],
        },
        "localAuraGrid": _probe_auragrid_node(resolved_grid),
        "catalogSources": catalog_sources,
    }


def get_deployment_status(repo_root: Path | str = ".") -> dict[str, Any]:
    """Inspect current AuraSprout deployment status for a repository."""
    root = Path(repo_root).resolve()
    valid, errors, manifest = validate_manifest(repo_root=root)
    is_black_self = (
        (root / "src" / "auracode" / "black").is_dir()
        or (root / "src" / "black_framework").is_dir()
    ) or not manifest.get("appId")
    app_id = str(
        manifest.get("appId") or (SPROUT_APP_ID if is_black_self else _slugify_app_id(root.name))
    )
    sprout_info = find_aurasprout(app_id=app_id)

    return {
        "appId": app_id,
        "manifestValid": valid,
        "manifestErrors": errors,
        "manifestVersion": manifest.get("version"),
        "aurasproutAvailable": sprout_info["available"],
        "aurasproutRunner": sprout_info["runner_type"],
        "aurasproutUserRoot": sprout_info["user_root"],
        "installed": sprout_info["installed"],
        "activeVersion": sprout_info["active_version"],
        "installRecord": sprout_info["record"],
    }


def get_sprout_env() -> dict[str, Any]:
    """Inspect environment variables if running supervised under AuraSprout / AuraGrid."""
    return {
        "supervised": "AURAGRID_NODE_ID" in os.environ or "AURASPROUT_UI_PORT" in os.environ,
        "node_id": os.environ.get("AURAGRID_NODE_ID"),
        "ipc_token": os.environ.get("AURAGRID_IPC_TOKEN"),
        "sprout_home": os.environ.get("AURASPROUT_HOME"),
        "cell_root": os.environ.get("AURASPROUT_CELL_ROOT") or os.environ.get("AURAGRID_CELL_ROOT"),
        "ui_port": os.environ.get("AURASPROUT_UI_PORT"),
    }


def check_sprout_deployment(
    repo_root: Path | str = ".",
    repair: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Doctor health check for optional AuraSprout deployment readiness."""
    root = Path(repo_root).resolve()
    valid, errors, manifest = validate_manifest(repo_root=root)
    repairs_applied: list[str] = []

    if not valid and repair:
        sync_manifest(root)
        valid, errors, manifest = validate_manifest(repo_root=root)
        repairs_applied.append(f"Synchronized {SPROUT_MANIFEST_NAME} from pyproject.toml")

    sprout_info = find_aurasprout()
    detail = ""

    if valid:
        v = manifest.get("version", "unknown")
        detail = f"Manifest OK (v{v})"
        if sprout_info["available"]:
            runner = sprout_info["runner_type"]
            if sprout_info["installed"]:
                act = sprout_info["active_version"] or v
                detail += f", AuraSprout active (deployed v{act} via {runner})"
            else:
                detail += f", AuraSprout runner detected ({runner}) — ready for 'black deploy'"
        else:
            detail += ", AuraSprout host not detected (optional deployment target)"
    else:
        detail = f"Manifest issues: {'; '.join(errors[:2])}"

    payload = {
        "valid": valid,
        "errors": errors,
        "sprout_info": sprout_info,
        "repairs_applied": repairs_applied,
    }
    return valid, detail, payload
