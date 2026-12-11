"""AuraSprout & AuraGrid application discovery and sync for Issue-Curator MAS."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from black_framework.skill_sync import default_aurasprout_user_root
from black_framework.store import _slugify

from auracode.curator.config import (
    CuratorConfig,
    MonitoredAppConfig,
    ipc_get_json,
    save_curator_config,
)
from auracode.curator.store import CuratorStore


@dataclass
class DiscoveredApp:
    """Normalized deployed or deployable application discovered via AuraSprout/AuraGrid."""

    app_id: str
    name: str
    version: str = ""
    repository_url: str = ""
    source_path: str = ""
    install_path: str = ""
    deployment_state: str = "deployable"
    services: list[dict[str, Any]] = field(default_factory=list)
    auragrid_compatible: bool = True
    discovery_source: str = "aurasprout"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def infer_repo_provider_and_slug(repository_url: str | None) -> tuple[str, str]:
    """Infer issue provider and owner/repo slug from a git repository URL."""
    raw = (repository_url or "").strip()
    if not raw:
        return ("github", "")

    cleaned = raw.removesuffix(".git").rstrip("/")
    # Handle SSH git@host:owner/repo
    ssh_match = re.match(r"^git@([^:]+):(.+)$", cleaned)
    if ssh_match:
        host = ssh_match.group(1).lower()
        slug = ssh_match.group(2).strip("/")
    else:
        # Handle https://host/owner/repo
        http_match = re.match(r"^https?://([^/]+)/(.+)$", cleaned)
        if not http_match:
            return ("github", "")
        host = http_match.group(1).lower()
        slug = http_match.group(2).strip("/")

    if "gitlab" in host:
        return ("gitlab", slug)
    return ("github", slug)


def _is_auragrid_compatible(services: list[dict[str, Any]], source_path: str) -> bool:
    if services:
        return True
    if source_path:
        manifest = Path(source_path) / "app.manifest.json"
        if manifest.is_file():
            return True
    return True


def _discover_from_ipc(ipc_url: str | None, ipc_token: str | None) -> list[DiscoveredApp]:
    data = ipc_get_json("/cell/apps", ipc_url=ipc_url, ipc_token=ipc_token)
    if not data or not isinstance(data.get("apps"), list):
        return []
    results: list[DiscoveredApp] = []
    for raw in data["apps"]:
        if not isinstance(raw, dict):
            continue
        app_id = str(raw.get("appId") or raw.get("app_id") or "").strip()
        if not app_id:
            continue
        services = list(raw.get("services") or [])
        source_path = str(raw.get("sourcePath") or "")
        results.append(
            DiscoveredApp(
                app_id=app_id,
                name=str(raw.get("name") or app_id),
                version=str(raw.get("version") or ""),
                repository_url=str(raw.get("repositoryUrl") or ""),
                source_path=source_path,
                install_path=str(raw.get("installPath") or ""),
                deployment_state=str(raw.get("deploymentState") or "deployable"),
                services=services,
                auragrid_compatible=_is_auragrid_compatible(services, source_path),
                discovery_source="auragrid-ipc",
            )
        )
    return results


def _discover_from_local_aurasprout(aurasprout_root: Path | None = None) -> list[DiscoveredApp]:
    root = Path(aurasprout_root).resolve() if aurasprout_root else default_aurasprout_user_root()
    apps_by_id: dict[str, DiscoveredApp] = {}

    # 1. Deployed apps in installed_apps.json
    installed_file = root / "installed_apps.json"
    if installed_file.is_file():
        try:
            data = json.loads(installed_file.read_text(encoding="utf-8"))
            raw_apps = data.get("apps") if isinstance(data, dict) else data
            items = raw_apps.values() if isinstance(raw_apps, dict) else (raw_apps or [])
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                app_id = str(entry.get("appId") or entry.get("app_id") or "").strip()
                if not app_id:
                    continue
                services = list(entry.get("services") or [])
                source_path = str(entry.get("sourcePath") or entry.get("source_path") or "")
                apps_by_id[app_id] = DiscoveredApp(
                    app_id=app_id,
                    name=str(entry.get("name") or app_id),
                    version=str(entry.get("version") or ""),
                    repository_url=str(
                        entry.get("repositoryUrl") or entry.get("repository_url") or ""
                    ),
                    source_path=source_path,
                    install_path=str(entry.get("installPath") or entry.get("install_dir") or ""),
                    deployment_state="deployed",
                    services=services,
                    auragrid_compatible=_is_auragrid_compatible(services, source_path),
                    discovery_source="aurasprout-installed",
                )
        except (OSError, json.JSONDecodeError):
            pass

    # 2. Deployable apps in local catalog/catalog.json
    catalog_file = root / "catalog" / "catalog.json"
    if catalog_file.is_file():
        try:
            cat_data = json.loads(catalog_file.read_text(encoding="utf-8"))
            cat_apps = cat_data.get("apps") if isinstance(cat_data, dict) else {}
            if isinstance(cat_apps, dict):
                for key, entry in cat_apps.items():
                    if not isinstance(entry, dict):
                        continue
                    app_id = str(entry.get("appId") or entry.get("app_id") or key).strip()
                    if not app_id:
                        continue
                    repo_url = str(
                        entry.get("repositoryUrl") or entry.get("repository_url") or ""
                    )
                    if app_id in apps_by_id:
                        if not apps_by_id[app_id].repository_url and repo_url:
                            apps_by_id[app_id].repository_url = repo_url
                        continue
                    apps_by_id[app_id] = DiscoveredApp(
                        app_id=app_id,
                        name=str(entry.get("displayName") or entry.get("name") or app_id),
                        version=str(entry.get("latestVersion") or ""),
                        repository_url=repo_url,
                        deployment_state="deployable",
                        auragrid_compatible=True,
                        discovery_source="aurasprout-catalog",
                    )
        except (OSError, json.JSONDecodeError):
            pass

    return list(apps_by_id.values())


def sync_with_aurasprout(
    curator_store: CuratorStore,
    config: CuratorConfig,
    storage_root: Path,
    *,
    ipc_url: str | None = None,
    ipc_token: str | None = None,
    aurasprout_root: Path | None = None,
) -> dict[str, Any]:
    """Sync deployed & deployable apps from AuraSprout (standalone and inside AuraGrid)."""
    merged: dict[str, DiscoveredApp] = {}

    for app in _discover_from_local_aurasprout(aurasprout_root):
        merged[app.app_id] = app

    # AuraGrid IPC overrides/augments local state when running inside a cell
    for app in _discover_from_ipc(ipc_url, ipc_token):
        if app.app_id in merged:
            existing = merged[app.app_id]
            if not app.repository_url and existing.repository_url:
                app.repository_url = existing.repository_url
            if not app.source_path and existing.source_path:
                app.source_path = existing.source_path
        merged[app.app_id] = app

    config_changed = False
    synced: list[dict[str, Any]] = []
    for app in sorted(merged.values(), key=lambda a: a.app_id):
        p_slug = _slugify(app.app_id)
        rec = curator_store.upsert_discovered_app(
            app_id=app.app_id,
            project_slug=p_slug,
            name=app.name,
            version=app.version,
            deployment_state=app.deployment_state,
            auragrid_compatible=app.auragrid_compatible,
            repository_url=app.repository_url,
            source_path=app.source_path,
            install_path=app.install_path,
            services=app.services,
            discovery_source=app.discovery_source,
        )
        synced.append(rec)

        if (
            config.auto_discover_auragrid_apps
            and app.auragrid_compatible
            and app.repository_url
            and app.app_id not in config.apps
        ):
            provider, repo_slug = infer_repo_provider_and_slug(app.repository_url)
            if repo_slug:
                token_env = "GITLAB_TOKEN" if provider == "gitlab" else "GITHUB_TOKEN"
                config.apps[app.app_id] = MonitoredAppConfig(
                    app_id=app.app_id,
                    project_slug=p_slug,
                    repo_slug=repo_slug,
                    provider=provider,
                    token_env=token_env,
                    repository_url=app.repository_url,
                    source_path=app.source_path,
                    enabled=True,
                    auragrid_compatible=app.auragrid_compatible,
                    aurarouter_route=config.aurarouter_route,
                    aurarouter_role=config.aurarouter_role,
                )
                config_changed = True

    if config_changed:
        save_curator_config(storage_root, config)

    return {
        "apps_discovered": len(synced),
        "deployed_count": sum(1 for a in merged.values() if a.deployment_state == "deployed"),
        "deployable_count": sum(1 for a in merged.values() if a.deployment_state == "deployable"),
        "config_updated": config_changed,
        "apps": synced,
    }

