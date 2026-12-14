"""SQLite WAL state store for the AuraCode Issue-Curator MAS."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class CuratorStore:
    """Manages curator.db inside the resolved AuraSprout/AuraGrid app-level storage root."""

    def __init__(self, storage_root: Path | str) -> None:
        self.root = Path(storage_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "curator.db"
        self._init_schema()

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            if write:
                conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect(write=True) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitored_apps (
                    app_id TEXT PRIMARY KEY,
                    project_slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    version TEXT NOT NULL DEFAULT '',
                    deployment_state TEXT NOT NULL DEFAULT 'deployable',
                    auragrid_compatible INTEGER NOT NULL DEFAULT 1,
                    repository_url TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    install_path TEXT NOT NULL DEFAULT '',
                    services_json TEXT NOT NULL DEFAULT '[]',
                    discovery_source TEXT NOT NULL DEFAULT '',
                    last_polled_at TEXT,
                    issue_cursor TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pulled_issues (
                    issue_key TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    project_slug TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    issue_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    labels_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'open',
                    code_area TEXT NOT NULL DEFAULT '',
                    functional_area TEXT NOT NULL DEFAULT '',
                    backlog_item_id TEXT,
                    effort_id TEXT,
                    pulled_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS curator_runs (
                    run_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    apps_synced INTEGER NOT NULL DEFAULT 0,
                    issues_pulled INTEGER NOT NULL DEFAULT 0,
                    bugs_created INTEGER NOT NULL DEFAULT 0,
                    efforts_updated INTEGER NOT NULL DEFAULT 0,
                    efforts_merged INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'running',
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )

    def upsert_discovered_app(
        self,
        *,
        app_id: str,
        project_slug: str,
        name: str,
        version: str = "",
        deployment_state: str = "deployable",
        auragrid_compatible: bool = True,
        repository_url: str = "",
        source_path: str = "",
        install_path: str = "",
        services: list[dict[str, Any]] | None = None,
        discovery_source: str = "aurasprout",
    ) -> dict[str, Any]:
        now = _utc_now()
        services_json = json.dumps(services or [])
        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO monitored_apps (
                    app_id, project_slug, name, version, deployment_state,
                    auragrid_compatible, repository_url, source_path, install_path,
                    services_json, discovery_source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_id) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    name = excluded.name,
                    version = excluded.version,
                    deployment_state = excluded.deployment_state,
                    auragrid_compatible = excluded.auragrid_compatible,
                    repository_url = CASE
                        WHEN excluded.repository_url != '' THEN excluded.repository_url
                        ELSE monitored_apps.repository_url
                    END,
                    source_path = CASE
                        WHEN excluded.source_path != '' THEN excluded.source_path
                        ELSE monitored_apps.source_path
                    END,
                    install_path = CASE
                        WHEN excluded.install_path != '' THEN excluded.install_path
                        ELSE monitored_apps.install_path
                    END,
                    services_json = excluded.services_json,
                    discovery_source = excluded.discovery_source,
                    updated_at = excluded.updated_at
                """,
                (
                    app_id,
                    project_slug,
                    name,
                    version,
                    deployment_state,
                    1 if auragrid_compatible else 0,
                    repository_url,
                    source_path,
                    install_path,
                    services_json,
                    discovery_source,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM monitored_apps WHERE app_id = ?", (app_id,)
            ).fetchone()
        return dict(row) if row else {}

    def list_apps(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM monitored_apps ORDER BY app_id ASC").fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["auragrid_compatible"] = bool(item.get("auragrid_compatible"))
            item["services"] = json.loads(item.pop("services_json", "[]") or "[]")
            results.append(item)
        return results

    def get_app(self, app_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM monitored_apps WHERE app_id = ?", (app_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["auragrid_compatible"] = bool(item.get("auragrid_compatible"))
        item["services"] = json.loads(item.pop("services_json", "[]") or "[]")
        return item

    def update_poll_cursor(self, app_id: str, cursor: str) -> None:
        now = _utc_now()
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE monitored_apps
                SET last_polled_at = ?, issue_cursor = ?, updated_at = ?
                WHERE app_id = ?
                """,
                (now, cursor, now, app_id),
            )

    def upsert_pulled_issue(
        self,
        *,
        app_id: str,
        project_slug: str,
        provider: str,
        issue_id: str,
        title: str,
        description: str = "",
        url: str = "",
        labels: list[str] | None = None,
        status: str = "open",
        code_area: str = "",
        functional_area: str = "",
        backlog_item_id: str | None = None,
        effort_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        issue_key = f"{app_id}:{provider}:{issue_id}"
        now = _utc_now()
        labels_json = json.dumps(labels or [])
        with self._connect(write=True) as conn:
            existing = conn.execute(
                "SELECT issue_key, backlog_item_id, effort_id "
                "FROM pulled_issues WHERE issue_key = ?",
                (issue_key,),
            ).fetchone()
            is_new = existing is None
            effective_backlog_id = backlog_item_id or (
                existing["backlog_item_id"] if existing else None
            )
            effective_effort_id = effort_id or (existing["effort_id"] if existing else None)
            conn.execute(
                """
                INSERT INTO pulled_issues (
                    issue_key, app_id, project_slug, provider, issue_id,
                    title, description, url, labels_json, status,
                    code_area, functional_area, backlog_item_id, effort_id,
                    pulled_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue_key) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    url = excluded.url,
                    labels_json = excluded.labels_json,
                    status = excluded.status,
                    code_area = CASE
                        WHEN excluded.code_area != '' THEN excluded.code_area
                        ELSE pulled_issues.code_area
                    END,
                    functional_area = CASE
                        WHEN excluded.functional_area != '' THEN excluded.functional_area
                        ELSE pulled_issues.functional_area
                    END,
                    backlog_item_id = COALESCE(
                        excluded.backlog_item_id, pulled_issues.backlog_item_id
                    ),
                    effort_id = COALESCE(excluded.effort_id, pulled_issues.effort_id),
                    updated_at = excluded.updated_at
                """,
                (
                    issue_key,
                    app_id,
                    project_slug,
                    provider,
                    issue_id,
                    title,
                    description,
                    url,
                    labels_json,
                    status,
                    code_area,
                    functional_area,
                    effective_backlog_id,
                    effective_effort_id,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM pulled_issues WHERE issue_key = ?", (issue_key,)
            ).fetchone()
        return (self._hydrate_issue(row) if row else {}, is_new)

    def _hydrate_issue(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["labels"] = json.loads(item.pop("labels_json", "[]") or "[]")
        return item

    def list_issues(
        self,
        *,
        app_id: str | None = None,
        project_slug: str | None = None,
        unassigned_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if app_id:
            clauses.append("app_id = ?")
            params.append(app_id)
        if project_slug:
            clauses.append("project_slug = ?")
            params.append(project_slug)
        if unassigned_only:
            clauses.append("(effort_id IS NULL OR effort_id = '')")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM pulled_issues {where} ORDER BY pulled_at ASC",
                params,
            ).fetchall()
        return [self._hydrate_issue(r) for r in rows]

    def assign_issue_effort(
        self,
        issue_key: str,
        effort_id: str,
        *,
        code_area: str = "",
        functional_area: str = "",
    ) -> None:
        now = _utc_now()
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE pulled_issues
                SET effort_id = ?,
                    code_area = CASE WHEN ? != '' THEN ? ELSE code_area END,
                    functional_area = CASE WHEN ? != '' THEN ? ELSE functional_area END,
                    updated_at = ?
                WHERE issue_key = ?
                """,
                (effort_id, code_area, code_area, functional_area, functional_area, now, issue_key),
            )

    def reassign_effort_issues(self, old_effort_ids: list[str], new_effort_id: str) -> int:
        if not old_effort_ids:
            return 0
        now = _utc_now()
        placeholders = ",".join("?" for _ in old_effort_ids)
        with self._connect(write=True) as conn:
            cur = conn.execute(
                f"""
                UPDATE pulled_issues
                SET effort_id = ?, updated_at = ?
                WHERE effort_id IN ({placeholders})
                """,
                [new_effort_id, now, *old_effort_ids],
            )
            return int(cur.rowcount or 0)

    def record_run(
        self,
        *,
        apps_synced: int,
        issues_pulled: int,
        bugs_created: int,
        efforts_updated: int,
        efforts_merged: int,
        status: str = "completed",
        summary: dict[str, Any] | None = None,
    ) -> str:
        run_id = f"run_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO curator_runs (
                    run_id, started_at, finished_at, apps_synced, issues_pulled,
                    bugs_created, efforts_updated, efforts_merged, status, summary_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    now,
                    now,
                    apps_synced,
                    issues_pulled,
                    bugs_created,
                    efforts_updated,
                    efforts_merged,
                    status,
                    json.dumps(summary or {}),
                ),
            )
        return run_id

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM curator_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["summary"] = json.loads(item.pop("summary_json", "{}") or "{}")
            results.append(item)
        return results
