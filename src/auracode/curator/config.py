"""Configuration and AuraGrid/AuraSprout app-level storage resolution for Issue-Curator MAS."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from black_framework.skill_sync import default_aurasprout_user_root

AUTO_EFFORT_PREFIX = "auto-"
AUTO_EFFORT_MARKER = "<!-- auto-generated: auracode-issue-curator -->"
DEFAULT_APP_ID = "auracode"
DEFAULT_MAS_ID = "auracode-issue-curator"


@dataclass(frozen=True)
class StorageResolution:
    """Resolved app-level storage and grid base paths."""

    app_base_path: Path
    grid_base_path: Path | None
    source: str


@dataclass
class MonitoredAppConfig:
    """Per-app repository and issue-monitoring configuration."""

    app_id: str
    project_slug: str
    repo_slug: str = ""
    provider: str = "github"
    base_url: str = ""
    token_env: str = "GITHUB_TOKEN"
    repository_url: str = ""
    source_path: str = ""
    enabled: bool = True
    auragrid_compatible: bool = True
    poll_interval_seconds: int = 300
    aurarouter_route: str = "issue-aggregation"
    aurarouter_role: str = "architect"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MonitoredAppConfig:
        return cls(
            app_id=str(data.get("app_id") or data.get("appId") or ""),
            project_slug=str(data.get("project_slug") or data.get("app_id") or ""),
            repo_slug=str(data.get("repo_slug") or ""),
            provider=str(data.get("provider") or "github"),
            base_url=str(data.get("base_url") or ""),
            token_env=str(data.get("token_env") or "GITHUB_TOKEN"),
            repository_url=str(data.get("repository_url") or ""),
            source_path=str(data.get("source_path") or ""),
            enabled=bool(data.get("enabled", True)),
            auragrid_compatible=bool(data.get("auragrid_compatible", True)),
            poll_interval_seconds=int(data.get("poll_interval_seconds") or 300),
            aurarouter_route=str(data.get("aurarouter_route") or "issue-aggregation"),
            aurarouter_role=str(data.get("aurarouter_role") or "architect"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CuratorConfig:
    """AuraCode-managed configuration for the Issue-Curator MAS."""

    poll_interval_seconds: int = 300
    aurarouter_route: str = "issue-aggregation"
    aurarouter_role: str = "architect"
    aurarouter_url: str = ""
    auto_discover_auragrid_apps: bool = True
    auto_merge_sweep: bool = True
    similarity_threshold: float = 0.35
    merge_similarity_threshold: float = 0.40
    apps: dict[str, MonitoredAppConfig] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CuratorConfig:
        raw_apps = data.get("apps") or {}
        apps: dict[str, MonitoredAppConfig] = {}
        if isinstance(raw_apps, dict):
            for key, val in raw_apps.items():
                if isinstance(val, dict):
                    item = MonitoredAppConfig.from_dict({"app_id": key, **val})
                    if item.app_id:
                        apps[item.app_id] = item
        return cls(
            poll_interval_seconds=int(data.get("poll_interval_seconds") or 300),
            aurarouter_route=str(data.get("aurarouter_route") or "issue-aggregation"),
            aurarouter_role=str(data.get("aurarouter_role") or "architect"),
            aurarouter_url=str(data.get("aurarouter_url") or ""),
            auto_discover_auragrid_apps=bool(data.get("auto_discover_auragrid_apps", True)),
            auto_merge_sweep=bool(data.get("auto_merge_sweep", True)),
            similarity_threshold=float(data.get("similarity_threshold", 0.35)),
            merge_similarity_threshold=float(data.get("merge_similarity_threshold", 0.40)),
            apps=apps,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "poll_interval_seconds": self.poll_interval_seconds,
            "aurarouter_route": self.aurarouter_route,
            "aurarouter_role": self.aurarouter_role,
            "aurarouter_url": self.aurarouter_url,
            "auto_discover_auragrid_apps": self.auto_discover_auragrid_apps,
            "auto_merge_sweep": self.auto_merge_sweep,
            "similarity_threshold": self.similarity_threshold,
            "merge_similarity_threshold": self.merge_similarity_threshold,
            "apps": {k: v.to_dict() for k, v in sorted(self.apps.items())},
        }


def ipc_get_json(
    path: str,
    *,
    ipc_url: str | None = None,
    ipc_token: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Query AuraGrid/AuraSprout Tier-2 IPC endpoint, returning parsed JSON or None."""
    base = (ipc_url or os.environ.get("AURAGRID_LOCAL_URL", "")).strip().rstrip("/")
    if not base:
        return None
    token = (ipc_token or os.environ.get("AURAGRID_IPC_TOKEN", "")).strip()
    headers = {"Accept": "application/json"}
    if token:
        headers["X-AuraGrid-IPC-Token"] = token
    req = urllib.request.Request(f"{base}{path}", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else None
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
    ):
        return None


def resolve_curator_storage_root(
    *,
    app_id: str = DEFAULT_APP_ID,
    ipc_url: str | None = None,
    ipc_token: str | None = None,
    override_root: Path | str | None = None,
) -> StorageResolution:
    """Resolve app-level storage root via auragrid-api IPC or AuraSprout user root."""
    if override_root is not None:
        root = Path(override_root).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        return StorageResolution(app_base_path=root, grid_base_path=None, source="override")

    qs = urllib.parse.urlencode({"appId": app_id})
    ipc_data = ipc_get_json(
        f"/cell/storage/app-base-path?{qs}",
        ipc_url=ipc_url,
        ipc_token=ipc_token,
    )
    if ipc_data and ipc_data.get("appBasePath"):
        app_root = Path(str(ipc_data["appBasePath"])).expanduser().resolve()
        app_root.mkdir(parents=True, exist_ok=True)
        grid_raw = ipc_data.get("gridBasePath")
        grid_root = Path(str(grid_raw)).expanduser().resolve() if grid_raw else None
        return StorageResolution(
            app_base_path=app_root,
            grid_base_path=grid_root,
            source="auragrid-ipc",
        )

    sprout_root = default_aurasprout_user_root()
    app_root = (sprout_root / "app_data" / app_id).resolve()
    app_root.mkdir(parents=True, exist_ok=True)
    return StorageResolution(
        app_base_path=app_root,
        grid_base_path=sprout_root,
        source="aurasprout-local",
    )


def config_file_path(storage_root: Path) -> Path:
    return Path(storage_root).resolve() / "curator_config.json"


def load_curator_config(storage_root: Path) -> CuratorConfig:
    """Load AuraCode-managed curator_config.json, creating defaults if absent."""
    cfg_path = config_file_path(storage_root)
    if not cfg_path.is_file():
        cfg = CuratorConfig()
        save_curator_config(storage_root, cfg)
        return cfg
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return CuratorConfig.from_dict(data if isinstance(data, dict) else {})
    except (OSError, json.JSONDecodeError):
        return CuratorConfig()


def save_curator_config(storage_root: Path, config: CuratorConfig) -> Path:
    """Persist AuraCode-managed curator_config.json atomically."""
    cfg_path = config_file_path(storage_root)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(config.to_dict(), indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(cfg_path)
    return cfg_path
