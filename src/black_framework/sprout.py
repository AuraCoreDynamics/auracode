"""AuraSprout application deployment, packaging, manifest sync, and supervision integration for BLACK.

Provides optional but fully supported user-space deployment, zero-privilege installation,
.apkg archive generation (with SHA-256 integrity), and AuraSprout supervisor/catalog hooks.
Maintains zero required external runtime dependencies (pure standard library fallback).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

__all__ = [
    "SPROUT_MANIFEST_NAME",
    "SPROUT_APP_ID",
    "validate_manifest",
    "generate_default_manifest",
    "sync_manifest",
    "find_aurasprout",
    "package_black",
    "install_black",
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
        "src/black_framework/schemas/*.json",
        "src/black_framework/framework_registry.yaml",
        "src/black_framework/packs/*.md",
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
                    "scriptPath": "src/black_framework/cli.py",
                    "pythonExecutable": "python",
                    "arguments": "-m black_framework.cli ui --port 8765",
                    "managedVenv": "sprout-auracode",
                    "managedVenvName": "sprout-auracode",
                },
            }
        ],
        "guiEntryPoints": [
            {
                "name": "workbench",
                "context": "Python",
                "entryCommand": "python -m black_framework.cli ui --port {port}",
                "description": "Launch Unified AuraCode & BLACK Oversight Workbench",
            },
        ],
        "distribution": {
            "channels": ["stable"],
            "artifacts": artifacts_list,
            "skills": skills_list,
            "entrypointCommand": "python -m black_framework.cli ui --port {port}",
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

    # 4. Check registry for BLACK's installed record
    registry_file = u_root / "installed_apps.json"
    is_installed = False
    active_version: str | None = None
    install_record: dict[str, Any] | None = None

    if registry_file.is_file():
        try:
            reg_data = json.loads(registry_file.read_text(encoding="utf-8"))
            apps = reg_data.get("apps", {})
            if SPROUT_APP_ID in apps:
                is_installed = True
                install_record = apps[SPROUT_APP_ID]
                active_version = install_record.get("version")
        except (json.JSONDecodeError, OSError):
            pass

    # Also check app_dir active_version.json if present
    app_active_file = u_root / "apps" / SPROUT_APP_ID / "active_version.json"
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


def package_black(
    repo_root: Path | str = ".",
    out_dir: Path | str = "dist",
    channel: str = "stable",
    publish_dir: Path | str | None = None,
    archive_format: str = "zip",
    wheelhouse_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Package BLACK into a canonical .apkg distribution archive with SHA-256 verification."""
    root = Path(repo_root).resolve()
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    # 1. Ensure manifest is valid and synced
    valid, errors, manifest = validate_manifest(repo_root=root)
    if not valid:
        # Auto-sync manifest if missing or invalid
        _, manifest = sync_manifest(root)

    version = manifest.get("version", "1.0.0")
    app_id = manifest.get("appId", SPROUT_APP_ID)

    # 2. Check if AuraSprout CLI / runner is available to use native packaging
    sprout_info = find_aurasprout()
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
            # Fall back to native packaging below
            pass

    # 3. Deterministic native packaging fallback (pure standard library)
    staging = Path(tempfile.mkdtemp(prefix=f"black_sprout_pkg_{app_id}_"))
    try:
        src_dst = staging / "src"
        src_dst.mkdir(parents=True, exist_ok=True)
        _copy_clean_tree(root, src_dst)

        # Emit canonical app.manifest.json at archive root
        manifest_file = staging / SPROUT_MANIFEST_NAME
        manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        # Copy wheels if provided
        wheels_dst = staging / "wheels"
        if wheelhouse_dir:
            wh_path = Path(wheelhouse_dir).resolve()
            if wh_path.is_dir():
                wheels_dst.mkdir(parents=True, exist_ok=True)
                for whl in wh_path.glob("*.whl"):
                    shutil.copy2(whl, wheels_dst / whl.name)

        apkg_name = f"{app_id}-{version}.apkg"
        apkg_path = out / apkg_name
        if apkg_path.exists():
            apkg_path.unlink()

        with zipfile.ZipFile(apkg_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for dirpath, _, filenames in os.walk(staging):
                for fname in sorted(filenames):
                    f_full = Path(dirpath) / fname
                    rel = f_full.relative_to(staging)
                    zf.write(f_full, rel.as_posix())

        sha256_hex = _compute_sha256(apkg_path)
        size_bytes = apkg_path.stat().st_size

        # If publish_dir requested, copy package and update catalog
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
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def install_black(
    repo_root: Path | str = ".",
    editable: bool = True,
    create_shortcut: bool = True,
    port: int = 8765,
    mvenv: str | None = None,
) -> dict[str, Any]:
    """Deploy/install BLACK into local AuraSprout user-space."""
    root = Path(repo_root).resolve()
    sprout_info = find_aurasprout()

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
            return {"success": True, "details": data}
        except json.JSONDecodeError:
            return {"success": True, "output": res.stdout.strip()}
    except subprocess.CalledProcessError as exc:
        return {
            "success": False,
            "error": exc.stderr.strip() or exc.stdout.strip() or str(exc),
            "returncode": exc.returncode,
        }
    except OSError as exc:
        return {"success": False, "error": f"Failed to execute AuraSprout installer: {exc}"}


def get_deployment_status(repo_root: Path | str = ".") -> dict[str, Any]:
    """Inspect current AuraSprout deployment status for BLACK."""
    root = Path(repo_root).resolve()
    sprout_info = find_aurasprout()
    valid, errors, manifest = validate_manifest(repo_root=root)

    return {
        "appId": SPROUT_APP_ID,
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
