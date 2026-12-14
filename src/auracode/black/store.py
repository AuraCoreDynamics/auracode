"""Hybrid Filesystem + SQLite state store for BLACK human-AI teaming."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from auracode.black.taskgroup_linter import (
    _parse_plan_task_groups,
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _slugify(value: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip().lower()).strip("-.")
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-.")
    return cleaned or "default"


def resolve_black_home(black_home: Path | str | None = None) -> Path:
    """Resolve the BLACK state root directory (explicit arg > BLACK_HOME > ~/.black)."""
    if black_home is not None:
        return Path(black_home).expanduser().resolve()
    env_home = os.environ.get("BLACK_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".black").resolve()


def _is_shared_or_network_path(path: Path) -> bool:
    """Detect UNC/shared storage or explicit shared-FS override."""
    if os.environ.get("BLACK_STORAGE_MODE", "").strip().lower() == "shared":
        return True
    raw = str(path)
    return raw.startswith("\\\\") or raw.startswith("//")


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with bounded Windows/SMB PermissionError retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        last_err: PermissionError | None = None
        for attempt in range(8):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as exc:
                last_err = exc
                delay = min(0.08, 0.005 * (2**attempt)) + random.uniform(0.0, 0.005)
                time.sleep(delay)
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _file_digest_and_mtime(path: Path) -> tuple[str | None, int | None]:
    if not path.is_file():
        return None, None
    stat = path.stat()
    digest = sha256(path.read_bytes()).hexdigest()
    return digest, stat.st_mtime_ns


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    repos_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS efforts (
    effort_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    current_phase TEXT NOT NULL,
    current_wave INTEGER NOT NULL DEFAULT 0,
    effort_dir TEXT NOT NULL,
    plan_path TEXT,
    plan_sha256 TEXT,
    plan_mtime_ns INTEGER,
    charter_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);

CREATE TABLE IF NOT EXISTS task_groups (
    effort_id TEXT NOT NULL,
    tg_id TEXT NOT NULL,
    wave INTEGER NOT NULL DEFAULT 0,
    profile TEXT NOT NULL DEFAULT '',
    repo_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    worktree_path TEXT,
    base_sha TEXT,
    head_sha TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(effort_id, tg_id),
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);

CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    effort_id TEXT NOT NULL,
    tg_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    mode TEXT NOT NULL,
    agent_profile TEXT NOT NULL,
    agent_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    er_path TEXT,
    vr_path TEXT,
    transcript_path TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);

CREATE TABLE IF NOT EXISTS design_exceptions (
    report_id TEXT PRIMARY KEY,
    effort_id TEXT NOT NULL,
    tg_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    state TEXT NOT NULL,
    file_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);

CREATE TABLE IF NOT EXISTS phase_gates (
    gate_id TEXT PRIMARY KEY,
    effort_id TEXT NOT NULL,
    phase_or_wave TEXT NOT NULL,
    status TEXT NOT NULL,
    reviewer TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    effort_id TEXT NOT NULL,
    tg_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wal_entries (
    wal_id TEXT PRIMARY KEY,
    effort_id TEXT,
    category TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    resolution TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    reconciled_at TEXT
);

CREATE TABLE IF NOT EXISTS retro_proposals (
    proposal_id TEXT PRIMARY KEY,
    signal_key TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    suggested_action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS effort_links (
    link_id TEXT PRIMARY KEY,
    effort_id TEXT NOT NULL,
    link_type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);

CREATE TABLE IF NOT EXISTS ci_triage (
    triage_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    matched_effort_id TEXT,
    diagnostic_fingerprint TEXT NOT NULL DEFAULT '',
    diagnostic_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_issue_id TEXT,
    created_issue_url TEXT,
    spawned_effort_id TEXT,
    file_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(project_id, run_id),
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);

CREATE TABLE IF NOT EXISTS project_backlog (
    item_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    source TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'OPEN',
    effort_id TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);
CREATE TABLE IF NOT EXISTS architecture_graphs (
    graph_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    effort_id TEXT,
    snapshot_type TEXT NOT NULL,
    graph_sha TEXT NOT NULL,
    node_count INTEGER NOT NULL,
    edge_count INTEGER NOT NULL,
    graph_data JSON NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);
CREATE INDEX IF NOT EXISTS idx_arch_graphs_proj ON architecture_graphs(project_id, snapshot_type, created_at);

CREATE TABLE IF NOT EXISTS epics (
    epic_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PLANNING',
    lead_project_id TEXT,
    charter_md TEXT NOT NULL DEFAULT '',
    manifest_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY(lead_project_id) REFERENCES projects(project_id)
);

CREATE TABLE IF NOT EXISTS epic_efforts (
    epic_id TEXT NOT NULL,
    effort_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    dependency_order INTEGER DEFAULT 0,
    sync_barrier TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    PRIMARY KEY (epic_id, effort_id),
    FOREIGN KEY(epic_id) REFERENCES epics(epic_id) ON DELETE CASCADE,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id) ON DELETE CASCADE,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);

CREATE TABLE IF NOT EXISTS epic_phase_gates (
    gate_id TEXT PRIMARY KEY,
    epic_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    reviewer TEXT,
    checklist_json TEXT NOT NULL DEFAULT '[]',
    decided_at TEXT,
    FOREIGN KEY(epic_id) REFERENCES epics(epic_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_epic_efforts_epic ON epic_efforts(epic_id, dependency_order);
CREATE INDEX IF NOT EXISTS idx_epic_phase_gates_epic ON epic_phase_gates(epic_id, phase);

CREATE TABLE IF NOT EXISTS ops_anomalies (
    anomaly_id TEXT PRIMARY KEY,
    project_slug TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    topic TEXT NOT NULL,
    app_id TEXT NOT NULL DEFAULT '',
    mas_id TEXT NOT NULL DEFAULT '',
    runtime_tier TEXT NOT NULL DEFAULT 'aurasprout',
    version TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    mvenv_digest TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'high',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    ast_symbol TEXT NOT NULL DEFAULT '',
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    triage_policy TEXT NOT NULL DEFAULT 'SUPERVISED',
    status TEXT NOT NULL DEFAULT 'PENDING_HUMAN',
    backlog_item_id TEXT,
    remote_issue_ref TEXT,
    linked_effort_id TEXT,
    last_payload_json TEXT NOT NULL DEFAULT '{}',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE(project_slug, fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_ops_anomalies_proj_status
    ON ops_anomalies(project_slug, status, last_seen_at);

CREATE TABLE IF NOT EXISTS scope_amendments (
    amendment_id TEXT PRIMARY KEY,
    effort_id TEXT NOT NULL,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PROPOSED',
    workstreams_json TEXT NOT NULL DEFAULT '[]',
    affected_task_groups_json TEXT NOT NULL DEFAULT '[]',
    spawned_task_groups_json TEXT NOT NULL DEFAULT '[]',
    proposed_by TEXT NOT NULL DEFAULT 'co-architect',
    resolved_by TEXT,
    resolution_notes TEXT,
    file_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);
CREATE INDEX IF NOT EXISTS idx_scope_amendments_effort
    ON scope_amendments(effort_id, status, created_at);

CREATE TABLE IF NOT EXISTS decision_packets (
    packet_id TEXT PRIMARY KEY,
    effort_id TEXT NOT NULL,
    task_group_id TEXT,
    phase_id TEXT,
    trigger TEXT NOT NULL,
    summary TEXT NOT NULL,
    context_json TEXT NOT NULL DEFAULT '{}',
    options_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'OPEN',
    chosen_option TEXT,
    resolution_notes TEXT,
    file_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(effort_id) REFERENCES efforts(effort_id)
);
CREATE INDEX IF NOT EXISTS idx_decision_packets_effort
    ON decision_packets(effort_id, status, created_at);
"""


class BlackStore:
    """Hybrid filesystem + SQLite control-plane state manager for BLACK efforts."""

    def __init__(self, black_home: Path | str | None = None) -> None:
        self.home = resolve_black_home(black_home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "black.db"
        self.journal_mode = "TRUNCATE" if _is_shared_or_network_path(self.home) else "WAL"
        self._init_db()

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if write and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect(write=False) as conn:
            conn.execute(f"PRAGMA journal_mode = {self.journal_mode}")
            conn.executescript(_SCHEMA_SQL)

    def _append_event(
        self,
        conn: sqlite3.Connection,
        effort_id: str,
        event_type: str,
        actor: str,
        payload: dict[str, Any],
        tg_id: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO events (effort_id, tg_id, event_type, actor, payload_json, ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (effort_id, tg_id, event_type, actor, json.dumps(payload), _utc_now()),
        )

    def _effort_dir(self, project_slug: str, effort_id: str) -> Path:
        return self.home / "projects" / project_slug / "efforts" / effort_id

    def _get_effort_row(self, conn: sqlite3.Connection, effort_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM efforts WHERE effort_id = ?", (effort_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown effort_id: {effort_id}")
        return row

    def configure_project(
        self,
        project_slug: str,
        *,
        name: str | None = None,
        repos: list[str] | None = None,
        integrations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create or update project metadata and optional SCM/CI/Issue integrations."""
        p_slug = _slugify(project_slug)
        now = _utc_now()
        proj_dir = self.home / "projects" / p_slug
        proj_dir.mkdir(parents=True, exist_ok=True)
        proj_meta_path = proj_dir / "project.json"

        existing_meta: dict[str, Any] = {}
        if proj_meta_path.is_file():
            existing_meta = json.loads(proj_meta_path.read_text(encoding="utf-8"))

        repo_list = sorted(
            set(existing_meta.get("repos", [])) | {str(Path(r).resolve()) for r in (repos or [])}
        )
        merged_integrations = dict(existing_meta.get("integrations", {}))
        if integrations is not None:
            merged_integrations.update(integrations)

        meta = {
            "project_slug": p_slug,
            "slug": p_slug,
            "name": name or existing_meta.get("name") or p_slug,
            "repos": repo_list,
            "integrations": merged_integrations,
            "created_at": existing_meta.get("created_at", now),
            "updated_at": now,
        }
        _atomic_write_text(proj_meta_path, json.dumps(meta, indent=2))
        adr_path = proj_dir / "architecture_decisions.md"
        if not adr_path.exists():
            _atomic_write_text(adr_path, f"# Architecture Decisions — {meta['name']}\n\n")

        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT project_id FROM projects WHERE slug = ?",
                (p_slug,),
            ).fetchone()
            if row is None:
                project_id = f"proj_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO projects (project_id, slug, name, repos_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (project_id, p_slug, meta["name"], json.dumps(repo_list), now, now),
                )
            else:
                project_id = row["project_id"]
                conn.execute(
                    "UPDATE projects SET name = ?, repos_json = ?, updated_at = ? WHERE project_id = ?",
                    (meta["name"], json.dumps(repo_list), now, project_id),
                )
            meta["project_id"] = project_id

        return meta

    def get_project_config(self, project_slug: str) -> dict[str, Any]:
        """Load project.json and project_id for a configured project slug."""
        p_slug = _slugify(project_slug)
        proj_meta_path = self.home / "projects" / p_slug / "project.json"
        if not proj_meta_path.is_file():
            raise KeyError(f"Unknown project '{p_slug}' (not configured in {self.home})")
        meta = json.loads(proj_meta_path.read_text(encoding="utf-8"))
        with self._connect(write=False) as conn:
            row = conn.execute(
                "SELECT project_id FROM projects WHERE slug = ?",
                (p_slug,),
            ).fetchone()
        if row is not None:
            meta["project_id"] = row["project_id"]
        return meta

    def list_projects(self) -> list[dict[str, Any]]:
        """Return list of all configured projects."""
        with self._connect(write=False) as conn:
            rows = conn.execute(
                "SELECT project_id, slug, name, repos_json, created_at, updated_at FROM projects ORDER BY name"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_project(self, slug_or_id: str) -> dict[str, Any] | None:
        """Fetch project record by slug or project_id, loading metadata if available."""
        p_slug = _slugify(slug_or_id)
        with self._connect(write=False) as conn:
            row = conn.execute(
                "SELECT project_id, slug, name, repos_json, created_at, updated_at FROM projects WHERE slug = ? OR project_id = ?",
                (p_slug, slug_or_id),
            ).fetchone()
            if not row:
                return None
            res = dict(row)
            proj_meta_path = self.home / "projects" / res["slug"] / "project.json"
            if proj_meta_path.is_file():
                try:
                    meta = json.loads(proj_meta_path.read_text(encoding="utf-8"))
                    res.update(meta)
                except (json.JSONDecodeError, OSError):
                    pass
            return res

    def delete_project(self, project_slug_or_id: str, *, purge_disk: bool = True) -> dict[str, Any]:
        """Cascade-delete a project, all its efforts, task groups, turns, gates,
        WAL events, backlogs, architecture graphs, and associated on-disk artifacts.
        """
        p_slug = _slugify(project_slug_or_id)
        with self._connect(write=True) as conn:
            proj_row = conn.execute(
                "SELECT project_id, slug, name FROM projects WHERE slug = ? OR project_id = ?",
                (p_slug, project_slug_or_id),
            ).fetchone()
            if not proj_row:
                raise KeyError(f"Project '{project_slug_or_id}' not found in store")

            proj_id = proj_row["project_id"]
            slug = proj_row["slug"]

            effort_rows = conn.execute(
                "SELECT effort_id, effort_dir FROM efforts WHERE project_id = ?",
                (proj_id,),
            ).fetchall()
            effort_ids = [r["effort_id"] for r in effort_rows]
            effort_dirs = [r["effort_dir"] for r in effort_rows if r["effort_dir"]]

            counts: dict[str, int] = {}

            if effort_ids:
                placeholders = ",".join("?" for _ in effort_ids)
                for table in (
                    "turns",
                    "task_groups",
                    "phase_gates",
                    "design_exceptions",
                    "effort_links",
                    "wal_entries",
                    "events",
                    "epic_efforts",
                ):
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE effort_id IN ({placeholders})", effort_ids
                    )
                    counts[table] = cur.rowcount

            cur = conn.execute("DELETE FROM ci_triage WHERE project_id = ?", (proj_id,))
            counts["ci_triage"] = cur.rowcount

            cur = conn.execute("DELETE FROM ops_anomalies WHERE project_slug = ?", (slug,))
            counts["ops_anomalies"] = cur.rowcount

            cur = conn.execute(
                "DELETE FROM events WHERE effort_id IN (?, ?)",
                (f"_project:{slug}", f"_project:{proj_id}"),
            )
            counts["events"] = counts.get("events", 0) + cur.rowcount

            cur = conn.execute("DELETE FROM efforts WHERE project_id = ?", (proj_id,))
            counts["efforts"] = cur.rowcount

            cur = conn.execute("DELETE FROM project_backlog WHERE project_id = ?", (proj_id,))
            counts["project_backlog"] = cur.rowcount

            cur = conn.execute("DELETE FROM architecture_graphs WHERE project_id = ?", (proj_id,))
            counts["architecture_graphs"] = cur.rowcount

            lead_epic_rows = conn.execute(
                "SELECT epic_id FROM epics WHERE lead_project_id = ?",
                (proj_id,),
            ).fetchall()
            lead_epic_ids = [r["epic_id"] for r in lead_epic_rows]
            if lead_epic_ids:
                e_placeholders = ",".join("?" for _ in lead_epic_ids)
                conn.execute(
                    f"DELETE FROM epic_phase_gates WHERE epic_id IN ({e_placeholders})",
                    lead_epic_ids,
                )
                conn.execute(
                    f"DELETE FROM epic_efforts WHERE epic_id IN ({e_placeholders})", lead_epic_ids
                )
                conn.execute("DELETE FROM epics WHERE lead_project_id = ?", (proj_id,))
                counts["epics"] = len(lead_epic_ids)

            cur = conn.execute("DELETE FROM projects WHERE project_id = ?", (proj_id,))
            counts["projects"] = cur.rowcount

        if purge_disk:
            proj_disk_dir = self.home / "projects" / slug
            if proj_disk_dir.exists():
                shutil.rmtree(proj_disk_dir, ignore_errors=True)
            for edir in effort_dirs:
                p = Path(edir)
                if p.exists():
                    shutil.rmtree(p, ignore_errors=True)
            for eid in effort_ids:
                wt_dir = self.home / "worktrees" / eid
                if wt_dir.exists():
                    shutil.rmtree(wt_dir, ignore_errors=True)
                locks_dir = self.home / "locks"
                if locks_dir.is_dir():
                    for lock_p in locks_dir.glob(f"{eid}_*.json"):
                        try:
                            lock_p.unlink(missing_ok=True)
                        except OSError:
                            pass

        return {
            "project_id": proj_id,
            "slug": slug,
            "counts": counts,
        }

    def list_efforts(self, project_slug: str | None = None) -> list[dict[str, Any]]:
        """Return list of efforts with task groups and gates attached."""
        status = self.get_status(project_slug=project_slug)
        return status.get("efforts", [])

    def get_effort(self, effort_id: str) -> dict[str, Any] | None:
        """Fetch complete effort details, task groups, gates, and resume packet."""
        try:
            packet = self.build_resume_packet(effort_id)
            if packet and "effort" in packet:
                packet.setdefault("status", packet["effort"]["status"])
                packet.setdefault("title", packet["effort"]["title"])
                packet.setdefault("effort_id", packet["effort"]["effort_id"])
            return packet
        except (KeyError, OSError, ValueError):
            return None

    def link_effort_artifact(
        self,
        effort_id: str,
        link_type: str,
        external_id: str,
        *,
        url: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Attach a remote issue, CI run, commit, branch, or PR reference to an effort."""
        now = _utc_now()
        link_id = f"lnk_{uuid.uuid4().hex[:10]}"
        with self._connect(write=True) as conn:
            self._get_effort_row(conn, effort_id)
            conn.execute(
                """
                INSERT INTO effort_links (link_id, effort_id, link_type, external_id, url, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (link_id, effort_id, link_type, external_id, url, json.dumps(metadata or {}), now),
            )
            self._append_event(
                conn,
                effort_id,
                "effort.linked",
                "orchestrator",
                {"link_type": link_type, "external_id": external_id, "url": url},
            )
        return {
            "link_id": link_id,
            "effort_id": effort_id,
            "link_type": link_type,
            "external_id": external_id,
            "url": url,
        }

    def find_effort_by_commit_or_branch(
        self,
        project_slug: str,
        *,
        commit_sha: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any] | None:
        """Find the most recent effort in a project matching a commit SHA or branch."""
        p_slug = _slugify(project_slug)
        with self._connect(write=False) as conn:
            if commit_sha:
                row = conn.execute(
                    """
                    SELECT DISTINCT e.*
                    FROM efforts e
                    JOIN projects p ON p.project_id = e.project_id
                    LEFT JOIN task_groups tg ON tg.effort_id = e.effort_id
                    LEFT JOIN effort_links el ON el.effort_id = e.effort_id
                    WHERE p.slug = ?
                      AND (
                          tg.head_sha = ? OR tg.base_sha = ?
                          OR (el.link_type = 'commit' AND el.external_id = ?)
                      )
                    ORDER BY e.updated_at DESC LIMIT 1
                    """,
                    (p_slug, commit_sha, commit_sha, commit_sha),
                ).fetchone()
                if row is not None:
                    return dict(row)

            if branch:
                row = conn.execute(
                    """
                    SELECT DISTINCT e.*
                    FROM efforts e
                    JOIN projects p ON p.project_id = e.project_id
                    JOIN effort_links el ON el.effort_id = e.effort_id
                    WHERE p.slug = ? AND el.link_type = 'branch' AND el.external_id = ?
                    ORDER BY e.updated_at DESC LIMIT 1
                    """,
                    (p_slug, branch),
                ).fetchone()
                if row is not None:
                    return dict(row)
        return None

    def reopen_effort(
        self,
        effort_id: str,
        *,
        reason: str = "",
        phase: str = "ci-remediation",
        actor: str = "human",
    ) -> dict[str, Any]:
        """Re-open a completed or paused effort for follow-up remediation."""
        now = _utc_now()
        with self._connect(write=True) as conn:
            self._get_effort_row(conn, effort_id)
            conn.execute(
                "UPDATE efforts SET status = 'ACTIVE', current_phase = ?, updated_at = ? WHERE effort_id = ?",
                (phase, now, effort_id),
            )
            self._append_event(
                conn,
                effort_id,
                "effort.reopened",
                actor,
                {"phase": phase, "reason": reason},
            )
        return {"effort_id": effort_id, "status": "ACTIVE", "current_phase": phase}

    def close_effort(
        self,
        effort_id: str,
        *,
        status: str = "COMPLETED",
        actor: str = "orchestrator",
    ) -> dict[str, Any]:
        """Mark an effort COMPLETED or CLOSED after final gates/push."""
        now = _utc_now()
        with self._connect(write=True) as conn:
            self._get_effort_row(conn, effort_id)
            conn.execute(
                "UPDATE efforts SET status = ?, current_phase = 'completed', updated_at = ? WHERE effort_id = ?",
                (status, now, effort_id),
            )
            self._append_event(conn, effort_id, "effort.closed", actor, {"status": status})
        return {"effort_id": effort_id, "status": status}

    def init_effort(
        self,
        project_slug: str,
        title: str,
        *,
        project_name: str | None = None,
        repos: list[str] | None = None,
        effort_id: str | None = None,
        plan_path: Path | str | None = None,
        charter_text: str | None = None,
        phase: str = "co-architect",
    ) -> dict[str, Any]:
        """Create project + effort directory scaffolding and register them in black.db."""
        p_slug = _slugify(project_slug)
        now = _utc_now()
        date_prefix = datetime.now(UTC).strftime("%Y%m%d")
        e_slug = _slugify(title)
        eff_id = effort_id or f"{date_prefix}-{e_slug}-{uuid.uuid4().hex[:6]}"
        eff_dir = self._effort_dir(p_slug, eff_id)

        for sub in ("co_architect", "handoffs", "records", "exceptions", "gates", "transcripts"):
            (eff_dir / sub).mkdir(parents=True, exist_ok=True)

        proj_dir = self.home / "projects" / p_slug
        proj_meta_path = proj_dir / "project.json"
        repo_list = [str(Path(r).resolve()) for r in (repos or [])]
        if not proj_meta_path.exists():
            _atomic_write_text(
                proj_meta_path,
                json.dumps(
                    {
                        "project_slug": p_slug,
                        "name": project_name or p_slug,
                        "repos": repo_list,
                        "created_at": now,
                    },
                    indent=2,
                ),
            )
            adr_path = proj_dir / "architecture_decisions.md"
            if not adr_path.exists():
                _atomic_write_text(
                    adr_path, f"# Architecture Decisions — {project_name or p_slug}\n\n"
                )

        charter_path = eff_dir / "co_architect" / "charter.md"
        if not charter_path.exists():
            _atomic_write_text(
                charter_path,
                charter_text
                or f"# Effort Charter: {title}\n\n## Goals\n- Define scope and constraints.\n",
            )
        charter_sha, _ = _file_digest_and_mtime(charter_path)

        plan_dst = eff_dir / "plan.md"
        parsed_tgs: list[dict[str, Any]] = []
        plan_sha: str | None = None
        plan_mtime: int | None = None
        if plan_path is not None:
            src_plan = Path(plan_path).resolve()
            if not src_plan.is_file():
                raise FileNotFoundError(f"Plan file not found: {src_plan}")
            plan_text = src_plan.read_text(encoding="utf-8")
            _atomic_write_text(plan_dst, plan_text)
            plan_sha, plan_mtime = _file_digest_and_mtime(plan_dst)
            parsed_tgs = _parse_plan_task_groups(plan_text)

        with self._connect(write=True) as conn:
            proj_row = conn.execute(
                "SELECT project_id, repos_json FROM projects WHERE slug = ?",
                (p_slug,),
            ).fetchone()
            if proj_row is None:
                project_id = f"proj_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO projects (project_id, slug, name, repos_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (project_id, p_slug, project_name or p_slug, json.dumps(repo_list), now, now),
                )
            else:
                project_id = proj_row["project_id"]
                existing_repos = json.loads(proj_row["repos_json"])
                merged_repos = sorted(set(existing_repos) | set(repo_list))
                conn.execute(
                    "UPDATE projects SET repos_json = ?, updated_at = ? WHERE project_id = ?",
                    (json.dumps(merged_repos), now, project_id),
                )

            conn.execute(
                """
                INSERT INTO efforts (
                    effort_id, project_id, slug, title, status, current_phase, current_wave,
                    effort_dir, plan_path, plan_sha256, plan_mtime_ns, charter_sha256,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eff_id,
                    project_id,
                    e_slug,
                    title,
                    "ACTIVE",
                    phase,
                    str(eff_dir),
                    str(plan_dst) if plan_path is not None else None,
                    plan_sha,
                    plan_mtime,
                    charter_sha,
                    now,
                    now,
                ),
            )

            for tg in parsed_tgs:
                conn.execute(
                    """
                    INSERT INTO task_groups (
                        effort_id, tg_id, wave, profile, repo_id, status, attempt, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?)
                    """,
                    (eff_id, tg["tg_id"], tg["wave"], tg["profile"], tg["repo_id"], now),
                )

            self._append_event(
                conn,
                eff_id,
                "effort.initialized",
                "orchestrator",
                {
                    "project_slug": p_slug,
                    "title": title,
                    "phase": phase,
                    "task_groups": len(parsed_tgs),
                },
            )

        return {
            "effort_id": eff_id,
            "project_slug": p_slug,
            "effort_dir": str(eff_dir),
            "phase": phase,
            "task_groups": parsed_tgs,
        }

    def record_co_architect_decision(
        self,
        effort_id: str,
        topic: str,
        decision: str,
        *,
        rationale: str = "",
        actor: str = "co-architect",
    ) -> dict[str, Any]:
        """Append an in-the-loop Co-Architect decision and record an event."""
        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            eff_dir = Path(eff["effort_dir"])
            decisions_file = eff_dir / "co_architect" / "decisions.jsonl"
            decisions_file.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "id": f"dec_{uuid.uuid4().hex[:8]}",
                "ts": _utc_now(),
                "actor": actor,
                "topic": topic,
                "decision": decision,
                "rationale": rationale,
            }
            with decisions_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")

            conn.execute(
                "UPDATE efforts SET updated_at = ? WHERE effort_id = ?", (entry["ts"], effort_id)
            )
            self._append_event(conn, effort_id, "co_architect.decision", actor, entry)
        return entry

    def list_co_architect_decisions(self, effort_id: str | None = None) -> list[dict[str, Any]]:
        """List recorded Co-Architect decisions for an effort or globally."""
        decisions: list[dict[str, Any]] = []
        with self._connect(write=False) as conn:
            if effort_id:
                try:
                    eff = self._get_effort_row(conn, effort_id)
                    dec_file = Path(eff["effort_dir"]) / "co_architect" / "decisions.jsonl"
                    if dec_file.is_file():
                        for line in dec_file.read_text(encoding="utf-8").splitlines():
                            if line.strip():
                                decisions.append(json.loads(line))
                except (KeyError, OSError, json.JSONDecodeError):
                    pass
            else:
                rows = conn.execute("SELECT effort_dir FROM efforts").fetchall()
                for r in rows:
                    try:
                        dec_file = Path(r["effort_dir"]) / "co_architect" / "decisions.jsonl"
                        if dec_file.is_file():
                            for line in dec_file.read_text(encoding="utf-8").splitlines():
                                if line.strip():
                                    decisions.append(json.loads(line))
                    except (OSError, json.JSONDecodeError):
                        continue
        if not decisions:
            with self._connect(write=False) as conn:
                q = "SELECT payload_json FROM events WHERE event_type = 'co_architect.decision'"
                params: tuple[Any, ...] = ()
                if effort_id:
                    q += " AND effort_id = ?"
                    params = (effort_id,)
                q += " ORDER BY ts DESC"
                for r in conn.execute(q, params).fetchall():
                    try:
                        decisions.append(json.loads(r["payload_json"]))
                    except (json.JSONDecodeError, KeyError):
                        pass
        return decisions

    def append_event(
        self,
        effort_id: str,
        event_type: str,
        actor: str = "human",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append an event to black.db Write-Ahead Log events table."""
        now = _utc_now()
        data = payload or {}
        with self._connect(write=True) as conn:
            self._append_event(conn, effort_id, event_type, actor, data)
        return {
            "effort_id": effort_id,
            "event_type": event_type,
            "actor": actor,
            "payload": data,
            "ts": now,
        }

    def record_turn(
        self,
        effort_id: str,
        tg_id: str,
        attempt: int,
        execution_record: dict[str, Any],
        *,
        validation_result: dict[str, Any] | None = None,
        transcript_lines: list[str] | None = None,
        wave: int = 0,
        worktree_path: str | None = None,
        base_sha: str | None = None,
        head_sha: str | None = None,
    ) -> dict[str, Any]:
        """Persist immutable per-turn records (er/vr/transcript) and update black.db."""
        now = _utc_now()
        turn_id = f"{effort_id}:{tg_id}:{attempt}"

        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            eff_dir = Path(eff["effort_dir"])
            er_path = eff_dir / "records" / f"{tg_id}.{attempt}.er.json"
            _atomic_write_text(er_path, json.dumps(execution_record, indent=2))

            vr_path_str: str | None = None
            if validation_result is not None:
                vr_path = eff_dir / "records" / f"{tg_id}.{attempt}.vr.json"
                _atomic_write_text(vr_path, json.dumps(validation_result, indent=2))
                vr_path_str = str(vr_path)

            tx_path_str: str | None = None
            if transcript_lines is not None:
                tx_path = eff_dir / "transcripts" / f"{tg_id}.{attempt}.jsonl"
                _atomic_write_text(
                    tx_path, "\n".join(transcript_lines) + ("\n" if transcript_lines else "")
                )
                tx_path_str = str(tx_path)

            er_status = str(execution_record.get("status", "COMPLETED"))
            if validation_result is not None:
                tg_status = "PASSED" if validation_result.get("passed") else "FAILED"
            elif er_status == "HALTED_BACKPRESSURE":
                tg_status = "HALTED"
            elif er_status == "FAILED":
                tg_status = "FAILED"
            else:
                tg_status = "COMPLETED"

            mode = str(execution_record.get("mode", "initial-build"))
            profile = str(execution_record.get("agent_profile", "domain-builder"))
            model = str(execution_record.get("agent_model", ""))
            started_at = str(execution_record.get("dispatched_at") or now)
            completed_at = str(execution_record.get("completed_at") or now)

            conn.execute(
                """
                INSERT INTO task_groups (
                    effort_id, tg_id, wave, profile, status, attempt, worktree_path, base_sha, head_sha, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(effort_id, tg_id) DO UPDATE SET
                    status = excluded.status,
                    attempt = MAX(task_groups.attempt, excluded.attempt),
                    profile = CASE WHEN excluded.profile != '' THEN excluded.profile ELSE task_groups.profile END,
                    worktree_path = COALESCE(excluded.worktree_path, task_groups.worktree_path),
                    base_sha = COALESCE(excluded.base_sha, task_groups.base_sha),
                    head_sha = COALESCE(excluded.head_sha, task_groups.head_sha),
                    updated_at = excluded.updated_at
                """,
                (
                    effort_id,
                    tg_id,
                    wave,
                    profile,
                    tg_status,
                    attempt,
                    worktree_path,
                    base_sha,
                    head_sha,
                    now,
                ),
            )

            conn.execute(
                """
                INSERT OR REPLACE INTO turns (
                    turn_id, effort_id, tg_id, attempt, mode, agent_profile, agent_model,
                    status, er_path, vr_path, transcript_path, started_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn_id,
                    effort_id,
                    tg_id,
                    attempt,
                    mode,
                    profile,
                    model,
                    tg_status,
                    str(er_path),
                    vr_path_str,
                    tx_path_str,
                    started_at,
                    completed_at,
                ),
            )

            conn.execute(
                "UPDATE efforts SET current_phase = ?, current_wave = MAX(current_wave, ?), updated_at = ? WHERE effort_id = ?",
                (f"wave-{wave}", wave, now, effort_id),
            )
            self._append_event(
                conn,
                effort_id,
                "turn.recorded",
                profile,
                {
                    "attempt": attempt,
                    "status": tg_status,
                    "er_path": str(er_path),
                    "vr_path": vr_path_str,
                },
                tg_id=tg_id,
            )

        return {
            "turn_id": turn_id,
            "tg_status": tg_status,
            "er_path": str(er_path),
            "vr_path": vr_path_str,
            "transcript_path": tx_path_str,
        }

    def save_wave_handoff(
        self,
        effort_id: str,
        wave: int,
        summary: str,
        accepted_artifacts: list[str],
        *,
        deviations: list[str] | None = None,
        open_questions: list[str] | None = None,
    ) -> Path:
        """Write a compact wave_{n}.handoff.json checkpoint for low-token resume."""
        now = _utc_now()
        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            handoff_path = Path(eff["effort_dir"]) / "handoffs" / f"wave_{wave}.handoff.json"
            payload = {
                "schema_version": "2.4",
                "effort_id": effort_id,
                "wave": wave,
                "created_at": now,
                "summary": summary,
                "accepted_artifacts": list(accepted_artifacts),
                "deviations": list(deviations or []),
                "open_questions": list(open_questions or []),
            }
            _atomic_write_text(handoff_path, json.dumps(payload, indent=2))
            conn.execute(
                "UPDATE efforts SET current_wave = ?, updated_at = ? WHERE effort_id = ?",
                (wave, now, effort_id),
            )
            self._append_event(conn, effort_id, "wave.handoff", "orchestrator", payload)
        return handoff_path

    def emit_exception(
        self,
        effort_id: str,
        tg_id: str,
        trigger: str,
        conflicting_constraint: str,
        proposed_alternative: str,
        justification: str,
        *,
        affected_task_groups: list[str] | None = None,
        remediation_attempts_used: int = 0,
    ) -> dict[str, Any]:
        """Write a DesignExceptionReport (.der.json) and halt the Task Group / effort."""
        now = _utc_now()
        report_id = f"der_{uuid.uuid4().hex[:10]}"
        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            der_path = Path(eff["effort_dir"]) / "exceptions" / f"{report_id}.der.json"
            doc = {
                "report_id": report_id,
                "run_id": effort_id,
                "task_group_id": tg_id,
                "trigger": trigger,
                "state": "HALTED",
                "remediation_attempts_used": remediation_attempts_used,
                "conflicting_constraint": conflicting_constraint,
                "proposed_alternative": proposed_alternative,
                "functional_to_cost_justification": justification,
                "affected_task_groups": list(affected_task_groups or [tg_id]),
                "architect_resolution": None,
                "created_at": now,
            }
            from auracode.black.validators import validate_against_schema

            der_errs = validate_against_schema(doc, "der")
            if der_errs:
                raise ValueError(f"DesignExceptionReport validation failed: {'; '.join(der_errs)}")
            _atomic_write_text(der_path, json.dumps(doc, indent=2))

            conn.execute(
                """
                INSERT INTO design_exceptions (report_id, effort_id, tg_id, trigger, state, file_path, created_at)
                VALUES (?, ?, ?, ?, 'HALTED', ?, ?)
                """,
                (report_id, effort_id, tg_id, trigger, str(der_path), now),
            )
            conn.execute(
                """
                UPDATE task_groups SET status = 'HALTED', updated_at = ?
                WHERE effort_id = ? AND tg_id = ?
                """,
                (now, effort_id, tg_id),
            )
            conn.execute(
                "UPDATE efforts SET status = 'HALTED_EXCEPTION', updated_at = ? WHERE effort_id = ?",
                (now, effort_id),
            )
            self._append_event(
                conn,
                effort_id,
                "exception.halted",
                "orchestrator",
                {"report_id": report_id, "trigger": trigger, "file_path": str(der_path)},
                tg_id=tg_id,
            )
        return {"report_id": report_id, "file_path": str(der_path), "state": "HALTED"}

    def resolve_exception(
        self,
        report_id: str,
        decision: str,
        *,
        notes: str = "",
        waiver_added: str = "",
        actor: str = "human",
    ) -> dict[str, Any]:
        """Resolve an escalated DesignExceptionReport (OVERRIDE_APPROVED | PLAN_AMENDED | ABORTED)."""
        if decision not in {"OVERRIDE_APPROVED", "PLAN_AMENDED", "ABORTED"}:
            raise ValueError(f"Invalid exception decision: {decision}")

        now = _utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM design_exceptions WHERE report_id = ?", (report_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown report_id: {report_id}")

            der_path = Path(row["file_path"])
            doc = json.loads(der_path.read_text(encoding="utf-8"))
            new_state = "ABORTED" if decision == "ABORTED" else "RESUMED"
            doc["state"] = new_state
            doc["architect_resolution"] = {
                "decision": decision,
                "waiver_added": waiver_added,
                "notes": notes,
                "resolved_at": now,
            }
            _atomic_write_text(der_path, json.dumps(doc, indent=2))

            conn.execute(
                "UPDATE design_exceptions SET state = ?, resolved_at = ? WHERE report_id = ?",
                (new_state, now, report_id),
            )
            tg_status = "ABORTED" if decision == "ABORTED" else "PENDING"
            conn.execute(
                "UPDATE task_groups SET status = ?, updated_at = ? WHERE effort_id = ? AND tg_id = ?",
                (tg_status, now, row["effort_id"], row["tg_id"]),
            )
            eff_status = "ABORTED" if decision == "ABORTED" else "ACTIVE"
            conn.execute(
                "UPDATE efforts SET status = ?, updated_at = ? WHERE effort_id = ?",
                (eff_status, now, row["effort_id"]),
            )
            self._append_event(
                conn,
                row["effort_id"],
                "exception.resolved",
                actor,
                {"report_id": report_id, "decision": decision, "state": new_state},
                tg_id=row["tg_id"],
            )
        return {"report_id": report_id, "state": new_state, "decision": decision}

    def open_gate(
        self,
        effort_id: str,
        phase_or_wave: str,
        checklist: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create an on-the-loop Phase Gate checkpoint awaiting Architect approval."""
        now = _utc_now()
        gate_id = f"gate_{_slugify(phase_or_wave)}_{uuid.uuid4().hex[:6]}"
        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            gate_path = Path(eff["effort_dir"]) / "gates" / f"{_slugify(phase_or_wave)}.gate.json"

            # Gap #6: Automatically inject gate checklist items derived from active risk packs & TGs
            auto_items: list[str] = []
            eff_dir = Path(eff["effort_dir"])
            scoring_path = eff_dir / "scoring.json"
            plan_path_val = eff["plan_path"] if "plan_path" in eff.keys() else None
            if not scoring_path.is_file() and plan_path_val:
                cand = Path(plan_path_val).parent / "scoring.json"
                if cand.is_file():
                    scoring_path = cand

            if scoring_path.is_file():
                try:
                    sc_data = json.loads(scoring_path.read_text(encoding="utf-8"))
                    for pack in sc_data.get("activated_packs", []):
                        auto_items.append(f"Domain Rule Pack verified: {Path(pack).stem}")
                    if "cross-sovereignty" in sc_data.get("tags", []):
                        auto_items.append(
                            "Mock-free live wire conformance suite passed (Rule 11/20)"
                        )
                    for cat, findings in (sc_data.get("audit_findings") or {}).items():
                        if isinstance(findings, list):
                            for f in findings:
                                if isinstance(f, dict) and f.get("status") == "OPEN":
                                    desc = (
                                        f" - {f.get('description', '')}"
                                        if f.get("description")
                                        else ""
                                    )
                                    auto_items.append(
                                        f"Audit finding resolved: [{cat}] {f.get('target', '')}{desc}"
                                    )
                except (json.JSONDecodeError, OSError, KeyError):
                    pass

            w_match = re.search(r"wave[-_]?(\d+)", phase_or_wave, re.I)
            if w_match:
                wave_num = int(w_match.group(1))
                tg_rows = conn.execute(
                    "SELECT tg_id, status FROM task_groups WHERE effort_id = ? AND wave = ?",
                    (effort_id, wave_num),
                ).fetchall()
                for r in tg_rows:
                    auto_items.append(
                        f"Task Group {r['tg_id']} verification passed (status={r['status']})"
                    )

            merged_checklist: list[str] = []
            for item in checklist or []:
                if item not in merged_checklist:
                    merged_checklist.append(item)
            for item in auto_items:
                if item not in merged_checklist:
                    merged_checklist.append(item)

            doc = {
                "gate_id": gate_id,
                "effort_id": effort_id,
                "phase_or_wave": phase_or_wave,
                "status": "PENDING",
                "checklist": merged_checklist,
                "reviewer": "",
                "notes": "",
                "updated_at": now,
            }
            _atomic_write_text(gate_path, json.dumps(doc, indent=2))
            conn.execute(
                """
                INSERT INTO phase_gates (gate_id, effort_id, phase_or_wave, status, file_path, updated_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?)
                """,
                (gate_id, effort_id, phase_or_wave, str(gate_path), now),
            )
            conn.execute(
                "UPDATE efforts SET status = 'GATE_PENDING', updated_at = ? WHERE effort_id = ?",
                (now, effort_id),
            )
            self._append_event(
                conn,
                effort_id,
                "gate.opened",
                "orchestrator",
                {
                    "gate_id": gate_id,
                    "phase_or_wave": phase_or_wave,
                    "checklist_count": len(doc["checklist"]),
                },
            )
        return {"gate_id": gate_id, "file_path": str(gate_path), "status": "PENDING"}

    def resolve_gate(
        self,
        gate_id: str,
        approved: bool,
        *,
        reviewer: str = "human",
        notes: str = "",
    ) -> dict[str, Any]:
        """Approve or reject a pending Phase Gate."""
        now = _utc_now()
        new_status = "APPROVED" if approved else "REJECTED"
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM phase_gates WHERE gate_id = ?", (gate_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown gate_id: {gate_id}")

            gate_path = Path(row["file_path"])
            doc = json.loads(gate_path.read_text(encoding="utf-8"))
            doc["status"] = new_status
            doc["reviewer"] = reviewer
            doc["notes"] = notes
            doc["updated_at"] = now
            _atomic_write_text(gate_path, json.dumps(doc, indent=2))

            conn.execute(
                "UPDATE phase_gates SET status = ?, reviewer = ?, updated_at = ? WHERE gate_id = ?",
                (new_status, reviewer, now, gate_id),
            )
            eff_status = "ACTIVE" if approved else "GATE_REJECTED"
            conn.execute(
                "UPDATE efforts SET status = ?, updated_at = ? WHERE effort_id = ?",
                (eff_status, now, row["effort_id"]),
            )
            self._append_event(
                conn,
                row["effort_id"],
                "gate.resolved",
                reviewer,
                {"gate_id": gate_id, "status": new_status, "notes": notes},
            )
        return {"gate_id": gate_id, "status": new_status, "reviewer": reviewer}

    def list_phase_gates(self, effort_id: str | None = None) -> list[dict[str, Any]]:
        """List phase gates with their current status, reviewer, and checklist."""
        with self._connect(write=False) as conn:
            query = "SELECT gate_id, effort_id, phase_or_wave, status, reviewer, file_path, updated_at FROM phase_gates"
            params: tuple[Any, ...] = ()
            if effort_id:
                query += " WHERE effort_id = ?"
                params = (effort_id,)
            query += " ORDER BY updated_at DESC"
            rows = conn.execute(query, params).fetchall()
            gates = []
            for r in rows:
                g = dict(r)
                try:
                    fpath = Path(g["file_path"])
                    if fpath.is_file():
                        doc = json.loads(fpath.read_text(encoding="utf-8"))
                        g["checklist"] = doc.get("checklist", [])
                        g["notes"] = doc.get("notes", "")
                except (OSError, json.JSONDecodeError):
                    g["checklist"] = []
                    g["notes"] = ""
                gates.append(g)
            return gates

    def list_design_exceptions(self, effort_id: str | None = None) -> list[dict[str, Any]]:
        """List design exception reports."""
        with self._connect(write=False) as conn:
            q = "SELECT report_id, effort_id, tg_id, trigger, state, file_path, created_at, resolved_at FROM design_exceptions"
            params: tuple[Any, ...] = ()
            if effort_id:
                q += " WHERE effort_id = ?"
                params = (effort_id,)
            q += " ORDER BY created_at DESC"
            return [dict(r) for r in conn.execute(q, params).fetchall()]

    # ── Scope Amendments & Decision Packets (Mid-Flight Re-Weave) ────────

    def propose_amendment(
        self,
        effort_id: str,
        title: str,
        rationale: str,
        workstreams: list[dict[str, Any]],
        proposed_by: str = "co-architect",
    ) -> dict[str, Any]:
        """Propose a mid-flight scope amendment and persist its JSON artifact."""
        now = _utc_now()
        amendment_id = f"amd_{uuid.uuid4().hex[:10]}"
        doc: dict[str, Any] = {
            "amendment_id": amendment_id,
            "effort_id": effort_id,
            "title": title,
            "rationale": rationale,
            "status": "PROPOSED",
            "workstreams": list(workstreams),
            "affected_task_groups": [],
            "spawned_task_groups": [],
            "proposed_by": proposed_by,
            "resolved_by": None,
            "resolution_notes": None,
            "created_at": now,
            "resolved_at": None,
        }
        from auracode.black.validators import validate_against_schema

        errs = validate_against_schema(doc, "scope-amendment")
        if errs:
            raise ValueError(f"ScopeAmendmentProposal validation failed: {'; '.join(errs)}")

        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            artifact_path = Path(eff["effort_dir"]) / "handoffs" / f"{amendment_id}.amendment.json"
            _atomic_write_text(artifact_path, json.dumps(doc, indent=2))
            conn.execute(
                """
                INSERT INTO scope_amendments (
                    amendment_id, effort_id, title, rationale, status,
                    workstreams_json, affected_task_groups_json, spawned_task_groups_json,
                    proposed_by, resolved_by, resolution_notes, file_path, created_at, resolved_at
                )
                VALUES (?, ?, ?, ?, 'PROPOSED', ?, '[]', '[]', ?, NULL, NULL, ?, ?, NULL)
                """,
                (
                    amendment_id,
                    effort_id,
                    title,
                    rationale,
                    json.dumps(doc["workstreams"]),
                    proposed_by,
                    str(artifact_path),
                    now,
                ),
            )
            conn.execute("UPDATE efforts SET updated_at = ? WHERE effort_id = ?", (now, effort_id))
            self._append_event(
                conn,
                effort_id,
                "scope_amendment.proposed",
                proposed_by,
                {"amendment_id": amendment_id, "title": title, "file_path": str(artifact_path)},
            )
        return {**doc, "file_path": str(artifact_path)}

    def resolve_amendment(
        self,
        amendment_id: str,
        status: str,
        resolved_by: str = "co-architect",
        resolution_notes: str = "",
        affected_task_groups: list[str] | None = None,
        spawned_task_groups: list[str] | None = None,
    ) -> dict[str, Any]:
        """Resolve a scope amendment (APPROVED | INJECTED | REJECTED)."""
        valid_statuses = {"PROPOSED", "APPROVED", "INJECTED", "REJECTED"}
        if status not in valid_statuses:
            raise ValueError(
                f"Invalid amendment status '{status}'; expected one of {sorted(valid_statuses)}"
            )

        now = _utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM scope_amendments WHERE amendment_id = ?", (amendment_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown amendment_id: {amendment_id}")

            artifact_path = Path(row["file_path"])
            if artifact_path.is_file():
                doc = json.loads(artifact_path.read_text(encoding="utf-8"))
            else:
                doc = {
                    "amendment_id": row["amendment_id"],
                    "effort_id": row["effort_id"],
                    "title": row["title"],
                    "rationale": row["rationale"],
                    "status": row["status"],
                    "workstreams": json.loads(row["workstreams_json"]),
                    "affected_task_groups": json.loads(row["affected_task_groups_json"]),
                    "spawned_task_groups": json.loads(row["spawned_task_groups_json"]),
                    "proposed_by": row["proposed_by"],
                    "resolved_by": row["resolved_by"],
                    "resolution_notes": row["resolution_notes"],
                    "created_at": row["created_at"],
                    "resolved_at": row["resolved_at"],
                }

            eff_affected = (
                list(affected_task_groups)
                if affected_task_groups is not None
                else list(doc.get("affected_task_groups", []))
            )
            eff_spawned = (
                list(spawned_task_groups)
                if spawned_task_groups is not None
                else list(doc.get("spawned_task_groups", []))
            )
            doc["status"] = status
            doc["resolved_by"] = resolved_by
            doc["resolution_notes"] = resolution_notes
            doc["affected_task_groups"] = eff_affected
            doc["spawned_task_groups"] = eff_spawned
            doc["resolved_at"] = now

            from auracode.black.validators import validate_against_schema

            errs = validate_against_schema(doc, "scope-amendment")
            if errs:
                raise ValueError(f"ScopeAmendmentProposal validation failed: {'; '.join(errs)}")

            _atomic_write_text(artifact_path, json.dumps(doc, indent=2))
            conn.execute(
                """
                UPDATE scope_amendments
                SET status = ?, resolved_by = ?, resolution_notes = ?,
                    affected_task_groups_json = ?, spawned_task_groups_json = ?, resolved_at = ?
                WHERE amendment_id = ?
                """,
                (
                    status,
                    resolved_by,
                    resolution_notes,
                    json.dumps(eff_affected),
                    json.dumps(eff_spawned),
                    now,
                    amendment_id,
                ),
            )
            conn.execute(
                "UPDATE efforts SET updated_at = ? WHERE effort_id = ?", (now, row["effort_id"])
            )
            self._append_event(
                conn,
                row["effort_id"],
                f"scope_amendment.{status.lower()}",
                resolved_by,
                {
                    "amendment_id": amendment_id,
                    "status": status,
                    "affected_task_groups": eff_affected,
                    "spawned_task_groups": eff_spawned,
                },
            )
        return {**doc, "file_path": str(artifact_path)}

    def list_amendments(
        self, effort_id: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        """List scope amendments filtered optionally by effort_id and status."""
        clauses: list[str] = []
        params: list[Any] = []
        if effort_id:
            clauses.append("effort_id = ?")
            params.append(effort_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        q = "SELECT * FROM scope_amendments"
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY created_at DESC"
        with self._connect(write=False) as conn:
            rows = conn.execute(q, tuple(params)).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "amendment_id": r["amendment_id"],
                        "effort_id": r["effort_id"],
                        "title": r["title"],
                        "rationale": r["rationale"],
                        "status": r["status"],
                        "workstreams": json.loads(r["workstreams_json"]),
                        "affected_task_groups": json.loads(r["affected_task_groups_json"]),
                        "spawned_task_groups": json.loads(r["spawned_task_groups_json"]),
                        "proposed_by": r["proposed_by"],
                        "resolved_by": r["resolved_by"],
                        "resolution_notes": r["resolution_notes"],
                        "file_path": r["file_path"],
                        "created_at": r["created_at"],
                        "resolved_at": r["resolved_at"],
                    }
                )
            return out

    def open_decision_packet(
        self,
        effort_id: str,
        trigger: str,
        summary: str,
        options: list[dict[str, Any]],
        task_group_id: str | None = None,
        phase_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Open a structured Co-Architect DecisionPacket and persist its JSON artifact."""
        now = _utc_now()
        packet_id = f"pkt_{uuid.uuid4().hex[:10]}"
        doc: dict[str, Any] = {
            "packet_id": packet_id,
            "effort_id": effort_id,
            "task_group_id": task_group_id,
            "phase_id": phase_id,
            "trigger": trigger,
            "summary": summary,
            "context": dict(context or {}),
            "options": list(options),
            "status": "OPEN",
            "chosen_option": None,
            "resolution_notes": None,
            "created_at": now,
            "resolved_at": None,
        }
        from auracode.black.validators import validate_against_schema

        errs = validate_against_schema(doc, "decision-packet")
        if errs:
            raise ValueError(f"DecisionPacket validation failed: {'; '.join(errs)}")

        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            artifact_path = Path(eff["effort_dir"]) / "gates" / f"{packet_id}.decision_packet.json"
            _atomic_write_text(artifact_path, json.dumps(doc, indent=2))
            conn.execute(
                """
                INSERT INTO decision_packets (
                    packet_id, effort_id, task_group_id, phase_id, trigger, summary,
                    context_json, options_json, status, chosen_option, resolution_notes,
                    file_path, created_at, resolved_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', NULL, NULL, ?, ?, NULL)
                """,
                (
                    packet_id,
                    effort_id,
                    task_group_id,
                    phase_id,
                    trigger,
                    summary,
                    json.dumps(doc["context"]),
                    json.dumps(doc["options"]),
                    str(artifact_path),
                    now,
                ),
            )
            conn.execute("UPDATE efforts SET updated_at = ? WHERE effort_id = ?", (now, effort_id))
            self._append_event(
                conn,
                effort_id,
                "decision_packet.opened",
                "orchestrator",
                {
                    "packet_id": packet_id,
                    "trigger": trigger,
                    "summary": summary,
                    "file_path": str(artifact_path),
                },
                tg_id=task_group_id or "",
            )
        return {**doc, "file_path": str(artifact_path)}

    def resolve_decision_packet(
        self,
        packet_id: str,
        chosen_option: str | None,
        resolution_notes: str = "",
        status: str = "RESOLVED",
    ) -> dict[str, Any]:
        """Resolve or dismiss an open DecisionPacket."""
        if status not in {"RESOLVED", "DISMISSED"}:
            raise ValueError(
                f"Invalid DecisionPacket status '{status}'; expected RESOLVED or DISMISSED"
            )

        now = _utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM decision_packets WHERE packet_id = ?", (packet_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown packet_id: {packet_id}")

            artifact_path = Path(row["file_path"])
            if artifact_path.is_file():
                doc = json.loads(artifact_path.read_text(encoding="utf-8"))
            else:
                doc = {
                    "packet_id": row["packet_id"],
                    "effort_id": row["effort_id"],
                    "task_group_id": row["task_group_id"],
                    "phase_id": row["phase_id"],
                    "trigger": row["trigger"],
                    "summary": row["summary"],
                    "context": json.loads(row["context_json"]),
                    "options": json.loads(row["options_json"]),
                    "status": row["status"],
                    "chosen_option": row["chosen_option"],
                    "resolution_notes": row["resolution_notes"],
                    "created_at": row["created_at"],
                    "resolved_at": row["resolved_at"],
                }

            doc["status"] = status
            doc["chosen_option"] = chosen_option
            doc["resolution_notes"] = resolution_notes
            doc["resolved_at"] = now

            from auracode.black.validators import validate_against_schema

            errs = validate_against_schema(doc, "decision-packet")
            if errs:
                raise ValueError(f"DecisionPacket validation failed: {'; '.join(errs)}")

            _atomic_write_text(artifact_path, json.dumps(doc, indent=2))
            conn.execute(
                """
                UPDATE decision_packets
                SET status = ?, chosen_option = ?, resolution_notes = ?, resolved_at = ?
                WHERE packet_id = ?
                """,
                (status, chosen_option, resolution_notes, now, packet_id),
            )
            conn.execute(
                "UPDATE efforts SET updated_at = ? WHERE effort_id = ?", (now, row["effort_id"])
            )
            self._append_event(
                conn,
                row["effort_id"],
                f"decision_packet.{status.lower()}",
                "co-architect",
                {
                    "packet_id": packet_id,
                    "status": status,
                    "chosen_option": chosen_option,
                },
                tg_id=row["task_group_id"] or "",
            )
        return {**doc, "file_path": str(artifact_path)}

    def list_decision_packets(
        self, effort_id: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        """List DecisionPackets filtered optionally by effort_id and status."""
        clauses: list[str] = []
        params: list[Any] = []
        if effort_id:
            clauses.append("effort_id = ?")
            params.append(effort_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        q = "SELECT * FROM decision_packets"
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY created_at DESC"
        with self._connect(write=False) as conn:
            rows = conn.execute(q, tuple(params)).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "packet_id": r["packet_id"],
                        "effort_id": r["effort_id"],
                        "task_group_id": r["task_group_id"],
                        "phase_id": r["phase_id"],
                        "trigger": r["trigger"],
                        "summary": r["summary"],
                        "context": json.loads(r["context_json"]),
                        "options": json.loads(r["options_json"]),
                        "status": r["status"],
                        "chosen_option": r["chosen_option"],
                        "resolution_notes": r["resolution_notes"],
                        "file_path": r["file_path"],
                        "created_at": r["created_at"],
                        "resolved_at": r["resolved_at"],
                    }
                )
            return out

    def apply_plan_amendment(
        self,
        effort_id: str,
        plan_path: Path | str,
        updated_tgs: list[dict[str, Any]],
        spawned_tgs: list[dict[str, Any]],
        amendment_id: str,
    ) -> None:
        """Persist updated plan digest and PENDING/spawned task groups after mid-flight re-weave."""
        now = _utc_now()
        p = Path(plan_path)
        plan_sha, plan_mtime = _file_digest_and_mtime(p)
        with self._connect(write=True) as conn:
            self._get_effort_row(conn, effort_id)
            conn.execute(
                """
                UPDATE efforts
                SET plan_path = ?, plan_sha256 = ?, plan_mtime_ns = ?, updated_at = ?
                WHERE effort_id = ?
                """,
                (str(p), plan_sha, plan_mtime, now, effort_id),
            )
            for tg in updated_tgs:
                conn.execute(
                    """
                    UPDATE task_groups
                    SET wave = ?, profile = ?, updated_at = ?
                    WHERE effort_id = ? AND tg_id = ? AND status = 'PENDING'
                    """,
                    (
                        int(tg.get("wave", 0)),
                        str(tg.get("profile", "")),
                        now,
                        effort_id,
                        tg["tg_id"],
                    ),
                )
            for tg in spawned_tgs:
                conn.execute(
                    """
                    INSERT INTO task_groups (
                        effort_id, tg_id, wave, profile, repo_id, status, attempt, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?)
                    """,
                    (
                        effort_id,
                        tg["tg_id"],
                        int(tg.get("wave", 0)),
                        str(tg.get("profile", "domain-builder")),
                        str(tg.get("repo_id", "")),
                        now,
                    ),
                )
            self._append_event(
                conn,
                effort_id,
                "plan.amendment_injected",
                "planner",
                {
                    "amendment_id": amendment_id,
                    "updated_tgs": [t["tg_id"] for t in updated_tgs],
                    "spawned_tgs": [t["tg_id"] for t in spawned_tgs],
                },
            )

    def sync_human_edits(self, effort_id: str) -> dict[str, Any]:
        """Detect out-of-band human edits to plan.md or charter.md and re-index DAG tasks."""
        now = _utc_now()
        changed: list[str] = []
        with self._connect(write=True) as conn:
            eff = self._get_effort_row(conn, effort_id)
            eff_dir = Path(eff["effort_dir"])

            charter_path = eff_dir / "co_architect" / "charter.md"
            charter_sha, _ = _file_digest_and_mtime(charter_path)
            if charter_sha and charter_sha != eff["charter_sha256"]:
                changed.append("co_architect/charter.md")
                conn.execute(
                    "UPDATE efforts SET charter_sha256 = ?, updated_at = ? WHERE effort_id = ?",
                    (charter_sha, now, effort_id),
                )

            plan_path = Path(eff["plan_path"]) if eff["plan_path"] else (eff_dir / "plan.md")
            plan_sha, plan_mtime = _file_digest_and_mtime(plan_path)
            if plan_sha and plan_sha != eff["plan_sha256"]:
                changed.append("plan.md")
                plan_text = plan_path.read_text(encoding="utf-8")
                parsed_tgs = _parse_plan_task_groups(plan_text)
                for tg in parsed_tgs:
                    conn.execute(
                        """
                        INSERT INTO task_groups (
                            effort_id, tg_id, wave, profile, repo_id, status, attempt, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?)
                        ON CONFLICT(effort_id, tg_id) DO UPDATE SET
                            wave = excluded.wave,
                            profile = excluded.profile,
                            updated_at = excluded.updated_at
                        """,
                        (
                            eff_id := effort_id,
                            tg["tg_id"],
                            tg["wave"],
                            tg["profile"],
                            tg["repo_id"],
                            now,
                        ),
                    )
                    del eff_id
                conn.execute(
                    "UPDATE efforts SET plan_path = ?, plan_sha256 = ?, plan_mtime_ns = ?, updated_at = ? WHERE effort_id = ?",
                    (str(plan_path), plan_sha, plan_mtime, now, effort_id),
                )

            if changed:
                self._append_event(
                    conn,
                    effort_id,
                    "effort.synced_human_edits",
                    "human",
                    {"changed_files": changed},
                )
        return {"effort_id": effort_id, "changed_files": changed}

    def build_resume_packet(self, effort_id: str) -> dict[str, Any]:
        """Build a compact (~1-2KB) task-progression resume capsule without loading transcripts."""
        with self._connect(write=False) as conn:
            eff = self._get_effort_row(conn, effort_id)
            proj = conn.execute(
                "SELECT slug, name, repos_json FROM projects WHERE project_id = ?",
                (eff["project_id"],),
            ).fetchone()
            tgs = conn.execute(
                """
                SELECT tg_id, wave, profile, status, attempt, max_attempts, worktree_path, head_sha
                FROM task_groups WHERE effort_id = ? ORDER BY wave, tg_id
                """,
                (effort_id,),
            ).fetchall()
            open_exceptions = conn.execute(
                """
                SELECT report_id, tg_id, trigger, state, file_path
                FROM design_exceptions WHERE effort_id = ? AND state = 'HALTED'
                """,
                (effort_id,),
            ).fetchall()
            pending_gates = conn.execute(
                """
                SELECT gate_id, phase_or_wave, status, file_path
                FROM phase_gates WHERE effort_id = ? AND status = 'PENDING'
                """,
                (effort_id,),
            ).fetchall()
            transcript_rows = conn.execute(
                """
                SELECT tg_id, attempt, transcript_path
                FROM turns WHERE effort_id = ? AND transcript_path IS NOT NULL
                ORDER BY attempt DESC
                """,
                (effort_id,),
            ).fetchall()
            links_rows = conn.execute(
                """
                SELECT link_type, external_id, url
                FROM effort_links WHERE effort_id = ? ORDER BY created_at ASC
                """,
                (effort_id,),
            ).fetchall()
            pending_triages = conn.execute(
                """
                SELECT triage_id, run_id, commit_sha, branch, diagnostic_count, status, file_path
                FROM ci_triage WHERE matched_effort_id = ? AND status = 'PENDING_HUMAN'
                ORDER BY created_at DESC
                """,
                (effort_id,),
            ).fetchall()

        eff_dir = Path(eff["effort_dir"])
        decisions_file = eff_dir / "co_architect" / "decisions.jsonl"
        recent_decisions: list[dict[str, Any]] = []
        if decisions_file.is_file():
            for line in decisions_file.read_text(encoding="utf-8").splitlines()[-5:]:
                if line.strip():
                    try:
                        d = json.loads(line)
                        recent_decisions.append(
                            {"topic": d.get("topic"), "decision": d.get("decision")}
                        )
                    except json.JSONDecodeError:
                        pass

        handoffs_dir = eff_dir / "handoffs"
        latest_handoff: dict[str, Any] | None = None
        if handoffs_dir.is_dir():
            handoff_files = sorted(handoffs_dir.glob("wave_*.handoff.json"))
            if handoff_files:
                latest_handoff = json.loads(handoff_files[-1].read_text(encoding="utf-8"))

        tg_list = [dict(r) for r in tgs]
        if open_exceptions:
            next_action = f"resolve_exception:{open_exceptions[0]['report_id']}"
        elif pending_gates:
            next_action = f"resolve_gate:{pending_gates[0]['gate_id']}"
        else:
            pending_tgs = [t for t in tg_list if t["status"] in ("PENDING", "FAILED")]
            if pending_tgs:
                next_action = f"dispatch_tg:{pending_tgs[0]['tg_id']}"
            elif eff["current_phase"] == "co-architect":
                next_action = "finalize_co_architect_plan"
            else:
                next_action = "run_debt_harvest_or_close"

        return {
            "resume_mode": "task_progression_capsule",
            "project": {
                "slug": proj["slug"] if proj else "",
                "name": proj["name"] if proj else "",
                "repos": json.loads(proj["repos_json"]) if proj else [],
            },
            "effort": {
                "effort_id": eff["effort_id"],
                "title": eff["title"],
                "status": eff["status"],
                "current_phase": eff["current_phase"],
                "current_wave": eff["current_wave"],
                "effort_dir": eff["effort_dir"],
            },
            "task_groups": tg_list,
            "latest_wave_handoff": latest_handoff,
            "recent_co_architect_decisions": recent_decisions,
            "open_exceptions": [dict(r) for r in open_exceptions],
            "pending_gates": [dict(r) for r in pending_gates],
            "linked_artifacts": [dict(r) for r in links_rows],
            "pending_ci_triages": [dict(r) for r in pending_triages],
            "cold_transcript_index": {
                "count": len(transcript_rows),
                "paths": [r["transcript_path"] for r in transcript_rows],
                "loaded_into_resume": False,
            },
            "next_recommended_action": next_action,
        }

    def get_status(
        self,
        *,
        project_slug: str | None = None,
        effort_id: str | None = None,
    ) -> dict[str, Any]:
        """Return fast SQLite-backed status summary for CLI or GUI dashboards."""
        if effort_id:
            return self.build_resume_packet(effort_id)

        with self._connect(write=False) as conn:
            query = """
                SELECT e.effort_id, p.slug AS project_slug, e.title, e.status,
                       e.current_phase, e.current_wave, e.updated_at
                FROM efforts e
                JOIN projects p ON p.project_id = e.project_id
            """
            params: tuple[Any, ...] = ()
            if project_slug:
                query += " WHERE p.slug = ?"
                params = (_slugify(project_slug),)
            query += " ORDER BY e.updated_at DESC"

            efforts = [dict(r) for r in conn.execute(query, params).fetchall()]
            for eff in efforts:
                tg_rows = conn.execute(
                    "SELECT tg_id, wave, profile, status, attempt, updated_at FROM task_groups WHERE effort_id = ? ORDER BY wave, tg_id",
                    (eff["effort_id"],),
                ).fetchall()
                eff["task_groups"] = [dict(r) for r in tg_rows]
                gate_rows = conn.execute(
                    "SELECT gate_id, phase_or_wave AS phase, status, reviewer FROM phase_gates WHERE effort_id = ?",
                    (eff["effort_id"],),
                ).fetchall()
                eff["gates"] = [dict(r) for r in gate_rows]
            open_exceptions = conn.execute(
                "SELECT COUNT(*) AS c FROM design_exceptions WHERE state = 'HALTED'"
            ).fetchone()["c"]
            pending_gates = conn.execute(
                "SELECT COUNT(*) AS c FROM phase_gates WHERE status = 'PENDING'"
            ).fetchone()["c"]
            open_backlog = conn.execute(
                "SELECT COUNT(*) AS c FROM project_backlog WHERE status = 'OPEN'"
            ).fetchone()["c"]

        return {
            "black_home": str(self.home),
            "journal_mode": self.journal_mode,
            "efforts": efforts,
            "open_exceptions_count": open_exceptions,
            "pending_gates_count": pending_gates,
            "open_backlog_count": open_backlog,
        }

    # ------------------------------------------------------------------
    # Project Backlog (Import Disparities, Harvested Debt -> Efforts)
    # ------------------------------------------------------------------

    def _render_backlog_md(
        self, conn: sqlite3.Connection, project_id: str, project_slug: str
    ) -> None:
        rows = conn.execute(
            """
            SELECT item_id, source, severity, category, title, description, status, effort_id, created_at
            FROM project_backlog WHERE project_id = ?
            ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, created_at ASC
            """,
            (project_id,),
        ).fetchall()
        lines = [
            f"# Project Backlog — {project_slug}",
            "",
            "| ID | Status | Severity | Category | Title | Linked Effort |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for r in rows:
            lines.append(
                f"| `{r['item_id']}` | {r['status']} | {r['severity']} | {r['category']} "
                f"| {r['title'].replace('|', '/')} | `{r['effort_id'] or '-'}` |"
            )
        backlog_md = self.home / "projects" / project_slug / "backlog.md"
        _atomic_write_text(backlog_md, "\n".join(lines) + "\n")

    def add_backlog_item(
        self,
        project_slug: str,
        title: str,
        *,
        category: str = "doc-code-disparity",
        severity: str = "medium",
        source: str = "manual",
        description: str = "",
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a project-level backlog debt item in black.db and backlog.md."""
        p_slug = _slugify(project_slug)
        proj = self.get_project_config(p_slug)
        project_id = proj["project_id"]
        now = _utc_now()
        item_id = f"debt_{uuid.uuid4().hex[:10]}"

        with self._connect(write=True) as conn:
            # Gap #11: Deduplicate backlog debt items across repeated imports/runs
            existing = conn.execute(
                """
                SELECT item_id, description, evidence_json FROM project_backlog
                WHERE project_id = ? AND category = ? AND title = ? AND status = 'OPEN'
                """,
                (project_id, category, title),
            ).fetchone()
            if existing is not None:
                item_id = existing["item_id"]
                conn.execute(
                    """
                    UPDATE project_backlog
                    SET severity = ?, description = CASE WHEN ? != '' THEN ? ELSE description END,
                        evidence_json = ?, source = ?
                    WHERE item_id = ?
                    """,
                    (
                        severity.lower(),
                        description,
                        description,
                        json.dumps(evidence or {}),
                        source,
                        item_id,
                    ),
                )
                self._render_backlog_md(conn, project_id, p_slug)
                return {
                    "item_id": item_id,
                    "project_slug": p_slug,
                    "severity": severity.lower(),
                    "category": category,
                    "title": title,
                    "status": "OPEN",
                    "deduplicated": True,
                }

            conn.execute(
                """
                INSERT INTO project_backlog (
                    item_id, project_id, source, severity, category, title,
                    description, evidence_json, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    item_id,
                    project_id,
                    source,
                    severity.lower(),
                    category,
                    title,
                    description,
                    json.dumps(evidence or {}),
                    now,
                ),
            )
            self._render_backlog_md(conn, project_id, p_slug)
            self._append_event(
                conn,
                f"_project:{p_slug}",
                "backlog.added",
                source,
                {"item_id": item_id, "severity": severity, "category": category, "title": title},
            )

        return {
            "item_id": item_id,
            "project_slug": p_slug,
            "severity": severity.lower(),
            "category": category,
            "title": title,
            "status": "OPEN",
        }

    def list_backlog_items(
        self,
        project_slug: str,
        *,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List backlogged debt items for a project."""
        p_slug = _slugify(project_slug)
        proj = self.get_project_config(p_slug)
        with self._connect(write=False) as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM project_backlog
                    WHERE project_id = ? AND status = ?
                    ORDER BY created_at ASC
                    """,
                    (proj["project_id"], status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM project_backlog WHERE project_id = ? ORDER BY created_at ASC",
                    (proj["project_id"],),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["evidence"] = json.loads(item.pop("evidence_json", "{}") or "{}")
            out.append(item)
        return out

    def start_effort_from_backlog(
        self,
        project_slug: str,
        item_ids: list[str],
        *,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Convert one or more OPEN backlog items into an active BLACK effort."""
        if not item_ids:
            raise ValueError("At least one backlog item_id is required.")
        p_slug = _slugify(project_slug)
        proj = self.get_project_config(p_slug)
        project_id = proj["project_id"]

        with self._connect(write=False) as conn:
            items: list[dict[str, Any]] = []
            for iid in item_ids:
                row = conn.execute(
                    "SELECT * FROM project_backlog WHERE item_id = ? AND project_id = ?",
                    (iid, project_id),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Unknown backlog item '{iid}' in project '{p_slug}'")
                items.append(dict(row))

        derived_title = title or (
            items[0]["title"]
            if len(items) == 1
            else f"Backlog Remediation ({len(items)} items): {items[0]['title']}"
        )
        charter_lines = [f"# Effort Charter: {derived_title}", "", "## Backlogged Debt Items"]
        for it in items:
            charter_lines.append(
                f"- **{it['item_id']}** [{it['severity']}/{it['category']}]: {it['title']}"
            )
            if it["description"]:
                charter_lines.append(f"  - {it['description']}")

        eff_res = self.init_effort(
            project_slug=p_slug,
            title=derived_title,
            repos=proj.get("repos", []),
            charter_text="\n".join(charter_lines) + "\n",
            phase="co-architect",
        )
        eid = eff_res["effort_id"]

        with self._connect(write=True) as conn:
            for it in items:
                conn.execute(
                    "UPDATE project_backlog SET status = 'IN_EFFORT', effort_id = ? WHERE item_id = ?",
                    (eid, it["item_id"]),
                )
            self._render_backlog_md(conn, project_id, p_slug)

        for it in items:
            self.link_effort_artifact(
                eid, "backlog_item", it["item_id"], metadata={"category": it["category"]}
            )

        return {
            "effort_id": eid,
            "project_slug": p_slug,
            "title": derived_title,
            "effort_dir": eff_res["effort_dir"],
            "backlog_items": [it["item_id"] for it in items],
        }

    def resolve_backlog_item(
        self,
        item_id: str,
        *,
        status: str = "RESOLVED",
    ) -> dict[str, Any]:
        """Mark a backlog item RESOLVED or DISMISSED."""
        if status not in {"RESOLVED", "DISMISSED"}:
            raise ValueError("Status must be RESOLVED or DISMISSED.")
        now = _utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute(
                """
                SELECT b.*, p.slug AS project_slug
                FROM project_backlog b
                JOIN projects p ON p.project_id = b.project_id
                WHERE b.item_id = ?
                """,
                (item_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown backlog item: {item_id}")
            conn.execute(
                "UPDATE project_backlog SET status = ?, resolved_at = ? WHERE item_id = ?",
                (status, now, item_id),
            )
            self._render_backlog_md(conn, row["project_id"], row["project_slug"])
            self._append_event(
                conn,
                row["effort_id"] or f"_project:{row['project_slug']}",
                "backlog.resolved",
                "human",
                {"item_id": item_id, "status": status},
            )
        return {"item_id": item_id, "status": status}

    def list_ops_anomalies(
        self,
        *,
        project_slug: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List deduplicated runtime ops anomalies, optionally filtered by project or status."""
        clauses: list[str] = []
        params: list[Any] = []
        if project_slug:
            clauses.append("project_slug = ?")
            params.append(_slugify(project_slug))
        if status:
            clauses.append("status = ?")
            params.append(status.upper())

        query = "SELECT * FROM ops_anomalies"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY last_seen_at DESC, occurrence_count DESC"

        with self._connect(write=False) as conn:
            rows = conn.execute(query, tuple(params)).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["last_payload"] = json.loads(item.get("last_payload_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                item["last_payload"] = {}
            results.append(item)
        return results

    def get_ops_anomaly(self, anomaly_id: str) -> dict[str, Any] | None:
        """Fetch a single runtime ops anomaly record by anomaly_id or fingerprint."""
        with self._connect(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM ops_anomalies WHERE anomaly_id = ? OR fingerprint = ? LIMIT 1",
                (anomaly_id, anomaly_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        try:
            item["last_payload"] = json.loads(item.get("last_payload_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            item["last_payload"] = {}
        return item

    def poll_events(
        self,
        *,
        since_seq: int = 0,
        effort_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Cursor-based live event feed for GUIs and CLI watchers."""
        with self._connect(write=False) as conn:
            if effort_id:
                rows = conn.execute(
                    """
                    SELECT seq, effort_id, tg_id, event_type, actor, payload_json, ts
                    FROM events WHERE seq > ? AND effort_id = ?
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (since_seq, effort_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT seq, effort_id, tg_id, event_type, actor, payload_json, ts
                    FROM events WHERE seq > ?
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (since_seq, limit),
                ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item.pop("payload_json"))
            out.append(item)
        return out

    def save_graph_snapshot(
        self,
        project_id: str,
        snapshot_type: str,
        graph: Any,
        *,
        effort_id: str | None = None,
    ) -> str:
        """Persist an architecture graph snapshot to the SQLite store."""
        graph_data = graph.to_dict() if hasattr(graph, "to_dict") else dict(graph)
        graph_sha = (
            graph_data.get("graph_sha")
            or sha256(json.dumps(graph_data, sort_keys=True).encode("utf-8")).hexdigest()
        )
        node_count = len(graph_data.get("nodes", []))
        edge_count = len(graph_data.get("edges", []))
        now = datetime.now(UTC).isoformat()
        graph_id = f"graph_{uuid.uuid4().hex[:12]}"

        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO architecture_graphs (
                    graph_id, project_id, effort_id, snapshot_type,
                    graph_sha, node_count, edge_count, graph_data, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    graph_id,
                    project_id,
                    effort_id,
                    snapshot_type,
                    graph_sha,
                    node_count,
                    edge_count,
                    json.dumps(graph_data),
                    now,
                ),
            )
            self._append_event(
                conn,
                effort_id or f"_project:{project_id}",
                "graph.snapshot_saved",
                "system",
                {
                    "graph_id": graph_id,
                    "snapshot_type": snapshot_type,
                    "graph_sha": graph_sha,
                    "node_count": node_count,
                    "edge_count": edge_count,
                },
            )
        return graph_id

    def get_graph_snapshot(self, graph_id: str) -> dict[str, Any] | None:
        """Fetch a specific graph snapshot by ID."""
        with self._connect(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM architecture_graphs WHERE graph_id = ?",
                (graph_id,),
            ).fetchone()
            if not row:
                return None
            res = dict(row)
            res["graph_data"] = json.loads(res["graph_data"])
            return res

    def get_latest_graph_snapshot(
        self,
        project_id: str,
        *,
        snapshot_type: str | None = None,
        effort_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the most recent graph snapshot matching the criteria."""
        query = "SELECT * FROM architecture_graphs WHERE project_id = ?"
        params: list[Any] = [project_id]
        if snapshot_type:
            query += " AND snapshot_type = ?"
            params.append(snapshot_type)
        if effort_id:
            query += " AND effort_id = ?"
            params.append(effort_id)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT 1"

        with self._connect(write=False) as conn:
            row = conn.execute(query, tuple(params)).fetchone()
            if not row:
                return None
            res = dict(row)
            res["graph_data"] = json.loads(res["graph_data"])
            return res

    def list_graph_snapshots(
        self,
        project_id: str,
        *,
        snapshot_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List historical graph snapshots for a project."""
        query = "SELECT graph_id, project_id, effort_id, snapshot_type, graph_sha, node_count, edge_count, created_at FROM architecture_graphs WHERE project_id = ?"
        params: list[Any] = [project_id]
        if snapshot_type:
            query += " AND snapshot_type = ?"
            params.append(snapshot_type)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)

        with self._connect(write=False) as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Cross-Project Epic Orchestration & State Management
    # -------------------------------------------------------------------------

    def create_epic(
        self,
        slug: str,
        title: str,
        *,
        lead_project_slug: str | None = None,
        charter_md: str = "",
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new cross-project Epic, its directory scaffolding, and record in store."""
        e_slug = _slugify(slug)
        now = _utc_now()
        epic_id = f"epic_{e_slug}_{uuid.uuid4().hex[:6]}"

        epic_dir = self.home / "epics" / e_slug
        epic_dir.mkdir(parents=True, exist_ok=True)
        (epic_dir / "handoffs").mkdir(parents=True, exist_ok=True)

        charter_path = epic_dir / "charter.md"
        manifest_path = epic_dir / "manifest.json"

        if not charter_md:
            charter_md = f"# Epic Charter: {title}\n\n## Cross-Project Vision\n- Coordinate multi-repo deliverables across projects.\n"
        _atomic_write_text(charter_path, charter_md)

        manifest_data = manifest or {
            "schema_version": "2.5",
            "epic_id": epic_id,
            "slug": e_slug,
            "title": title,
            "status": "PLANNING",
            "lead_project": lead_project_slug or "",
            "member_projects": [lead_project_slug] if lead_project_slug else [],
            "sync_barriers": [],
            "efforts": [],
            "phase_gates": [],
        }
        _atomic_write_text(manifest_path, json.dumps(manifest_data, indent=2))

        with self._connect(write=True) as conn:
            lead_id = None
            if lead_project_slug:
                p_row = conn.execute(
                    "SELECT project_id FROM projects WHERE slug = ?", (lead_project_slug,)
                ).fetchone()
                if p_row:
                    lead_id = p_row["project_id"]

            conn.execute(
                """
                INSERT INTO epics (
                    epic_id, slug, title, status, lead_project_id, charter_md, manifest_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'PLANNING', ?, ?, ?, ?, ?)
                """,
                (epic_id, e_slug, title, lead_id, charter_md, json.dumps(manifest_data), now, now),
            )
            g_id = f"gate_epic_recon_{uuid.uuid4().hex[:6]}"
            conn.execute(
                """
                INSERT INTO epic_phase_gates (gate_id, epic_id, phase, status, reviewer, checklist_json)
                VALUES (?, ?, 'Phase -1 Recon', 'PENDING', 'epic-orchestrator', '[]')
                """,
                (g_id, epic_id),
            )
            self._append_event(
                conn,
                epic_id,
                "epic.created",
                "epic-orchestrator",
                {"slug": e_slug, "title": title, "lead_project": lead_project_slug},
            )

        res = self.get_epic(epic_id)
        if res is None:
            raise RuntimeError(f"Failed to retrieve newly created epic {epic_id}")
        return res

    def get_epic(self, epic_id_or_slug: str) -> dict[str, Any] | None:
        """Fetch epic by ID or slug."""
        e_slug = _slugify(epic_id_or_slug)
        with self._connect(write=False) as conn:
            row = conn.execute(
                """
                SELECT e.*, p.slug AS lead_project_slug, p.name AS lead_project_name
                FROM epics e
                LEFT JOIN projects p ON e.lead_project_id = p.project_id
                WHERE e.epic_id = ? OR e.slug = ? OR e.slug = ?
                """,
                (epic_id_or_slug, epic_id_or_slug, e_slug),
            ).fetchone()
            if not row:
                return None
            res = dict(row)
            try:
                res["manifest"] = json.loads(res["manifest_json"])
            except (json.JSONDecodeError, TypeError):
                res["manifest"] = {}
            return res

    def list_epics(self, status: str | None = None) -> list[dict[str, Any]]:
        """List all cross-project epics, optionally filtered by status."""
        query = """
            SELECT e.*, p.slug AS lead_project_slug, p.name AS lead_project_name
            FROM epics e
            LEFT JOIN projects p ON e.lead_project_id = p.project_id
        """
        params: list[Any] = []
        if status:
            query += " WHERE e.status = ?"
            params.append(status.upper())
        query += " ORDER BY e.updated_at DESC"

        with self._connect(write=False) as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["manifest"] = json.loads(item["manifest_json"])
                except (json.JSONDecodeError, TypeError):
                    item["manifest"] = {}
                results.append(item)
            return results

    def add_effort_to_epic(
        self,
        epic_id: str,
        effort_id: str,
        project_slug: str,
        *,
        dependency_order: int = 0,
        sync_barrier: str | None = None,
    ) -> None:
        """Link an effort from any project into a cross-project epic."""
        now = _utc_now()
        with self._connect(write=True) as conn:
            epic_row = conn.execute(
                "SELECT epic_id FROM epics WHERE epic_id = ? OR slug = ?", (epic_id, epic_id)
            ).fetchone()
            if not epic_row:
                raise ValueError(f"Epic not found: {epic_id}")
            real_epic_id = epic_row["epic_id"]

            p_row = conn.execute(
                "SELECT project_id FROM projects WHERE slug = ?", (project_slug,)
            ).fetchone()
            if not p_row:
                raise ValueError(f"Project not found: {project_slug}")
            project_id = p_row["project_id"]

            eff_row = conn.execute(
                "SELECT effort_id FROM efforts WHERE effort_id = ?", (effort_id,)
            ).fetchone()
            if not eff_row:
                raise ValueError(f"Effort not found: {effort_id}")

            conn.execute(
                """
                INSERT OR REPLACE INTO epic_efforts (
                    epic_id, effort_id, project_id, dependency_order, sync_barrier, status
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE')
                """,
                (real_epic_id, effort_id, project_id, dependency_order, sync_barrier),
            )
            conn.execute("UPDATE epics SET updated_at = ? WHERE epic_id = ?", (now, real_epic_id))
            self._append_event(
                conn,
                real_epic_id,
                "epic.effort_added",
                "epic-orchestrator",
                {
                    "effort_id": effort_id,
                    "project_slug": project_slug,
                    "order": dependency_order,
                    "sync_barrier": sync_barrier,
                },
            )

    def remove_effort_from_epic(self, epic_id: str, effort_id: str) -> None:
        """Unlink an effort from a cross-project epic."""
        now = _utc_now()
        with self._connect(write=True) as conn:
            conn.execute(
                "DELETE FROM epic_efforts WHERE (epic_id = ? OR epic_id IN (SELECT epic_id FROM epics WHERE slug = ?)) AND effort_id = ?",
                (epic_id, epic_id, effort_id),
            )
            conn.execute(
                "UPDATE epics SET updated_at = ? WHERE epic_id = ? OR slug = ?",
                (now, epic_id, epic_id),
            )

    def update_epic_status(self, epic_id: str, status: str) -> None:
        """Transition an epic status."""
        valid = {"PLANNING", "ACTIVE", "BLOCKED", "COMPLETED", "CANCELLED"}
        st = status.upper()
        if st not in valid:
            raise ValueError(f"Invalid epic status: {status}. Allowed: {sorted(valid)}")
        now = _utc_now()
        completed = now if st == "COMPLETED" else None

        with self._connect(write=True) as conn:
            conn.execute(
                "UPDATE epics SET status = ?, updated_at = ?, completed_at = COALESCE(?, completed_at) WHERE epic_id = ? OR slug = ?",
                (st, now, completed, epic_id, epic_id),
            )
            self._append_event(
                conn, epic_id, "epic.status_changed", "epic-orchestrator", {"status": st}
            )

    def get_epic_status(self, epic_id_or_slug: str) -> dict[str, Any]:
        """Aggregate cross-project status across all child efforts, task groups, and gates."""
        with self._connect(write=False) as conn:
            epic = self.get_epic(epic_id_or_slug)
            if not epic:
                return {}
            real_epic_id = epic["epic_id"]

            eff_rows = conn.execute(
                """
                SELECT ee.dependency_order, ee.sync_barrier, ee.status AS epic_link_status,
                       ef.effort_id, ef.title AS effort_title, ef.status AS effort_status, ef.current_phase, ef.current_wave,
                       p.slug AS project_slug, p.name AS project_name
                FROM epic_efforts ee
                JOIN efforts ef ON ee.effort_id = ef.effort_id
                JOIN projects p ON ee.project_id = p.project_id
                WHERE ee.epic_id = ?
                ORDER BY ee.dependency_order, p.slug, ef.effort_id
                """,
                (real_epic_id,),
            ).fetchall()

            efforts = []
            total_tgs = 0
            passed_tgs = 0

            for er in eff_rows:
                e_dict = dict(er)
                tg_rows = conn.execute(
                    "SELECT tg_id, wave, profile, status, attempt, updated_at FROM task_groups WHERE effort_id = ? ORDER BY wave, tg_id",
                    (e_dict["effort_id"],),
                ).fetchall()
                tgs = [dict(r) for r in tg_rows]
                e_dict["task_groups"] = tgs
                total_tgs += len(tgs)
                passed_tgs += sum(1 for t in tgs if t.get("status") in ("PASSED", "VERIFIED"))

                gates_rows = conn.execute(
                    "SELECT gate_id, phase_or_wave AS phase, status, reviewer FROM phase_gates WHERE effort_id = ?",
                    (e_dict["effort_id"],),
                ).fetchall()
                e_dict["gates"] = [dict(r) for r in gates_rows]
                efforts.append(e_dict)

            gate_rows = conn.execute(
                "SELECT gate_id, phase, status, reviewer, checklist_json, decided_at FROM epic_phase_gates WHERE epic_id = ?",
                (real_epic_id,),
            ).fetchall()
            epic_gates = []
            for g in gate_rows:
                gd = dict(g)
                try:
                    gd["checklist"] = json.loads(gd.get("checklist_json") or "[]")
                except (json.JSONDecodeError, TypeError):
                    gd["checklist"] = []
                epic_gates.append(gd)

            pct = int((passed_tgs / total_tgs) * 100) if total_tgs > 0 else 0
            return {
                "epic": epic,
                "efforts": efforts,
                "epic_gates": epic_gates,
                "metrics": {
                    "total_efforts": len(efforts),
                    "total_task_groups": total_tgs,
                    "passed_task_groups": passed_tgs,
                    "completion_pct": pct,
                    "pending_gates": sum(1 for g in epic_gates if g["status"] == "PENDING"),
                },
            }

    def create_epic_gate(
        self,
        epic_id: str,
        phase: str,
        reviewer: str = "epic-orchestrator",
        checklist: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a phase gate for a cross-project epic."""
        gate_id = f"gate_epic_{uuid.uuid4().hex[:6]}"
        with self._connect(write=True) as conn:
            epic_row = conn.execute(
                "SELECT epic_id FROM epics WHERE epic_id = ? OR slug = ?", (epic_id, epic_id)
            ).fetchone()
            if not epic_row:
                raise ValueError(f"Epic not found: {epic_id}")
            real_epic_id = epic_row["epic_id"]

            conn.execute(
                """
                INSERT INTO epic_phase_gates (gate_id, epic_id, phase, status, reviewer, checklist_json)
                VALUES (?, ?, ?, 'PENDING', ?, ?)
                """,
                (gate_id, real_epic_id, phase, reviewer, json.dumps(checklist or [])),
            )
            self._append_event(
                conn,
                real_epic_id,
                "epic.gate_created",
                reviewer,
                {"gate_id": gate_id, "phase": phase},
            )
            return {
                "gate_id": gate_id,
                "epic_id": real_epic_id,
                "phase": phase,
                "status": "PENDING",
            }

    def approve_epic_gate(
        self,
        gate_id: str,
        reviewer: str = "human-gate-keeper",
    ) -> dict[str, Any]:
        """Approve an epic phase gate."""
        now = _utc_now()
        with self._connect(write=True) as conn:
            gate = conn.execute(
                "SELECT * FROM epic_phase_gates WHERE gate_id = ?", (gate_id,)
            ).fetchone()
            if not gate:
                raise ValueError(f"Epic gate not found: {gate_id}")
            conn.execute(
                "UPDATE epic_phase_gates SET status = 'APPROVED', reviewer = ?, decided_at = ? WHERE gate_id = ?",
                (reviewer, now, gate_id),
            )
            self._append_event(
                conn,
                gate["epic_id"],
                "epic.gate_approved",
                reviewer,
                {"gate_id": gate_id, "phase": gate["phase"]},
            )
            return {
                "gate_id": gate_id,
                "status": "APPROVED",
                "reviewer": reviewer,
                "decided_at": now,
            }

    def delete_epic(self, epic_id_or_slug: str) -> dict[str, Any]:
        """Cascade-delete an epic, its phase gates, and effort links."""
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT epic_id, slug FROM epics WHERE epic_id = ? OR slug = ?",
                (epic_id_or_slug, epic_id_or_slug),
            ).fetchone()
            if not row:
                raise KeyError(f"Epic '{epic_id_or_slug}' not found in store")
            eid = row["epic_id"]
            conn.execute("DELETE FROM epic_phase_gates WHERE epic_id = ?", (eid,))
            conn.execute("DELETE FROM epic_efforts WHERE epic_id = ?", (eid,))
            conn.execute("DELETE FROM epics WHERE epic_id = ?", (eid,))
            return {"epic_id": eid, "slug": row["slug"]}
