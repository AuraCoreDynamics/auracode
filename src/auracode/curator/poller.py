"""Issue polling and BLACK bug ingestion for AuraCode Issue-Curator MAS."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from black_framework.integrations import (
    IntegrationConfigError,
    IntegrationTransportError,
    RemoteIssue,
    build_issue_provider,
)
from black_framework.store import BlackStore

from auracode.curator.config import CuratorConfig, MonitoredAppConfig
from auracode.curator.store import CuratorStore

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _ensure_black_project(black_store: BlackStore, app_cfg: MonitoredAppConfig) -> None:
    """Ensure the monitored app's project exists in BlackStore with issue integration configured."""
    try:
        black_store.get_project_config(app_cfg.project_slug)
        return
    except KeyError:
        pass

    repos = [app_cfg.source_path] if app_cfg.source_path else []
    issues_cfg: dict[str, Any] = {
        "provider": (
            "github_issues"
            if app_cfg.provider == "github"
            else ("gitlab_issues" if app_cfg.provider == "gitlab" else app_cfg.provider)
        ),
        "token_env": app_cfg.token_env,
    }
    if app_cfg.repo_slug:
        issues_cfg["repo"] = app_cfg.repo_slug
    if app_cfg.base_url:
        issues_cfg["base_url"] = app_cfg.base_url

    black_store.configure_project(
        app_cfg.project_slug,
        name=app_cfg.app_id,
        repos=repos,
        integrations={"issues": issues_cfg},
    )


def _issue_severity(issue: RemoteIssue) -> str:
    lowered = {lb.lower() for lb in issue.labels}
    if lowered & {"critical", "p0", "sev-1", "security"}:
        return "critical"
    if lowered & {"high", "p1", "sev-2", "bug"}:
        return "high"
    return "medium"


def poll_app_issues(
    app_cfg: MonitoredAppConfig,
    curator_store: CuratorStore,
    black_store: BlackStore,
    *,
    provider_override: Any | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Pull open issues for a configured app and store each as a BLACK bug item."""
    if not app_cfg.enabled:
        return {"app_id": app_cfg.app_id, "skipped": True, "reason": "disabled", "issues_pulled": 0}

    _ensure_black_project(black_store, app_cfg)

    app_row = curator_store.get_app(app_cfg.app_id)
    since_cursor = app_row.get("issue_cursor") if app_row else None

    if provider_override is not None:
        provider = provider_override
    else:
        cfg_dict: dict[str, Any] = {
            "provider": app_cfg.provider,
            "repo": app_cfg.repo_slug,
            "token_env": app_cfg.token_env,
        }
        if app_cfg.base_url:
            cfg_dict["base_url"] = app_cfg.base_url
        try:
            provider = build_issue_provider(cfg_dict)
        except IntegrationConfigError as exc:
            return {
                "app_id": app_cfg.app_id,
                "skipped": True,
                "reason": str(exc),
                "issues_pulled": 0,
            }

    try:
        remote_issues: list[RemoteIssue] = provider.list_issues(
            state="open", since=since_cursor, limit=limit
        )
    except IntegrationTransportError as exc:
        logger.warning("Issue poll failed for %s: %s", app_cfg.app_id, exc)
        return {
            "app_id": app_cfg.app_id,
            "skipped": False,
            "error": str(exc),
            "issues_pulled": 0,
            "bugs_created": 0,
        }

    bugs_created = 0
    pulled_keys: list[str] = []
    for issue in remote_issues:
        bug_title = f"[{app_cfg.app_id}#{issue.issue_id}] {issue.title}".strip()
        backlog_item = black_store.add_backlog_item(
            app_cfg.project_slug,
            bug_title,
            category="bug",
            severity=_issue_severity(issue),
            source=f"remote_issue:{app_cfg.provider}:{issue.issue_id}",
            description=issue.description,
            evidence={
                "app_id": app_cfg.app_id,
                "provider": app_cfg.provider,
                "issue_id": issue.issue_id,
                "url": issue.url,
                "labels": list(issue.labels),
            },
        )
        stored, is_new = curator_store.upsert_pulled_issue(
            app_id=app_cfg.app_id,
            project_slug=app_cfg.project_slug,
            provider=app_cfg.provider,
            issue_id=issue.issue_id,
            title=issue.title,
            description=issue.description,
            url=issue.url,
            labels=list(issue.labels),
            status=str(issue.status),
            backlog_item_id=str(backlog_item.get("item_id") or ""),
        )
        if is_new:
            bugs_created += 1
        if stored.get("issue_key"):
            pulled_keys.append(str(stored["issue_key"]))

    curator_store.update_poll_cursor(app_cfg.app_id, _utc_now())
    return {
        "app_id": app_cfg.app_id,
        "project_slug": app_cfg.project_slug,
        "skipped": False,
        "issues_pulled": len(remote_issues),
        "bugs_created": bugs_created,
        "issue_keys": pulled_keys,
    }


def poll_all_apps(
    config: CuratorConfig,
    curator_store: CuratorStore,
    black_store: BlackStore,
    *,
    providers_by_app: dict[str, Any] | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Poll issues across all enabled configured apps."""
    per_app: list[dict[str, Any]] = []
    total_pulled = 0
    total_bugs = 0
    for app_id, app_cfg in sorted(config.apps.items()):
        override = (providers_by_app or {}).get(app_id)
        res = poll_app_issues(
            app_cfg,
            curator_store,
            black_store,
            provider_override=override,
            limit=limit,
        )
        per_app.append(res)
        total_pulled += int(res.get("issues_pulled") or 0)
        total_bugs += int(res.get("bugs_created") or 0)

    return {
        "apps_polled": len(per_app),
        "issues_pulled": total_pulled,
        "bugs_created": total_bugs,
        "results": per_app,
    }
