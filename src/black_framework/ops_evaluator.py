"""Continuous Runtime Evaluator, AST Anomaly Fingerprinting & Auto-Bug Triage (v1.1).

Pure Python stdlib engine consuming canonical `ops.*` runtime telemetry identically from:
1. Tier-2 IPC HTTP (`AURAGRID_LOCAL_URL` + `AURAGRID_IPC_TOKEN` `/cell/events/{topic}`),
2. Direct SMB-safe SQLite fallback (`.sprout/events/events.sqlite`), or
3. JSON / JSONL telemetry dumps (`--events-file`).

Maps stack frames onto `ArchitectureGraph` nodes to determine owning AST symbols and
blast radius, deduplicates anomalies by `fp:<16-hex>` fingerprint in `BlackStore`,
creates linked backlog items (and optional remote tracker issues), and enforces
`SUPERVISED` vs `BOUNDED_AUTONOMOUS` test-first remediation policies.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.graph import ArchitectureGraph, NodeKind, extract_repo_graph
from black_framework.integrations import (
    IntegrationConfigError,
    IntegrationTransportError,
    build_issue_provider,
)
from black_framework.store import BlackStore, _atomic_write_text, _slugify

logger = logging.getLogger(__name__)

OPS_TOPICS: tuple[str, ...] = (
    "ops.logs.error",
    "ops.lifecycle.crash",
    "ops.perf.anomaly",
    "ops.audit.security",
)
CONSUMER_ID = "auracode-ops"
VALID_TRIAGE_POLICIES = {"SUPERVISED", "BOUNDED_AUTONOMOUS"}

_HEX_FP_RE = re.compile(r"^fp:[0-9a-fA-F]{16}$")
_PY_TRACE_FRAME_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+),\s+in\s+([A-Za-z0-9_<>.]+)')


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _decode_envelope_payload(raw_item: dict[str, Any]) -> dict[str, Any] | None:
    """Decode either a raw ops.* payload dict or a /cell/events envelope with base64 payload."""
    if "topic" in raw_item and "provenance" in raw_item:
        return dict(raw_item)

    raw_payload = raw_item.get("payload")
    if raw_payload is None:
        raw_payload = raw_item.get("payload_b64")

    if isinstance(raw_payload, dict):
        decoded = dict(raw_payload)
    elif isinstance(raw_payload, str) and raw_payload.strip():
        txt = raw_payload.strip()
        if txt.startswith("{"):
            try:
                decoded = json.loads(txt)
            except json.JSONDecodeError:
                return None
        else:
            try:
                raw_bytes = base64.b64decode(txt.encode("ascii"), validate=False)
                decoded = json.loads(raw_bytes.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                return None
    else:
        return None

    if not isinstance(decoded, dict):
        return None
    if "topic" not in decoded and raw_item.get("topicId"):
        decoded["topic"] = raw_item["topicId"]
    if "timestamp" not in decoded and raw_item.get("timestamp"):
        decoded["timestamp"] = raw_item["timestamp"]
    return decoded


def _ipc_request_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> Any:
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "auracode-black-ops/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-IPC-Token"] = token
        headers["X-AuraGrid-IPC-Token"] = token
    body_bytes: bytes | None = None
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def fetch_events_from_ipc(
    ipc_url: str,
    ipc_token: str | None = None,
    *,
    topics: tuple[str, ...] = OPS_TOPICS,
    count: int = 100,
    consumer_id: str = CONSUMER_ID,
) -> list[dict[str, Any]]:
    """Consume canonical ops.* events from Tier-2 IPC HTTP and advance consumer markers."""
    base = ipc_url.rstrip("/")
    collected: list[dict[str, Any]] = []

    for topic in topics:
        topic_enc = urllib.parse.quote(topic, safe="")
        consumer_enc = urllib.parse.quote(consumer_id, safe="")
        marker_url = f"{base}/cell/events/markers/{consumer_enc}/{topic_enc}"

        after_seq = 0
        try:
            marker_data = _ipc_request_json(marker_url, method="GET", token=ipc_token)
            if isinstance(marker_data, dict) and marker_data.get("sequenceNumber") is not None:
                after_seq = max(0, int(marker_data["sequenceNumber"]))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                logger.debug("Marker lookup HTTP %s for %s", exc.code, topic)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.debug("Marker lookup failed for %s: %s", topic, exc)

        events_url = f"{base}/cell/events/{topic_enc}?after={after_seq}&count={int(count)}"
        try:
            raw_resp = _ipc_request_json(events_url, method="GET", token=ipc_token)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            raise RuntimeError(f"IPC HTTP {exc.code} reading {events_url}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"IPC connection error reading {events_url}: {exc}") from exc

        if isinstance(raw_resp, list):
            envelopes = raw_resp
        elif isinstance(raw_resp, dict):
            envelopes = raw_resp.get("events") or raw_resp.get("items") or []
        else:
            envelopes = []

        max_seq = after_seq
        for env in envelopes:
            if not isinstance(env, dict):
                continue
            seq_val = env.get("sequenceNumber")
            if isinstance(seq_val, int) and seq_val > max_seq:
                max_seq = seq_val
            decoded = _decode_envelope_payload(env)
            if decoded is not None:
                collected.append(decoded)

        if max_seq > after_seq:
            try:
                _ipc_request_json(
                    marker_url,
                    method="PUT",
                    token=ipc_token,
                    json_body={"sequenceNumber": max_seq},
                )
            except (urllib.error.URLError, OSError, ValueError) as exc:
                logger.debug("Failed advancing IPC marker for %s: %s", topic, exc)

    return collected


def fetch_events_from_sprout_sqlite(
    db_path: Path,
    *,
    topics: tuple[str, ...] = OPS_TOPICS,
    count: int = 200,
    consumer_id: str = CONSUMER_ID,
) -> list[dict[str, Any]]:
    """Consume ops.* events directly from `.sprout/events/events.sqlite` (SMB-safe TRUNCATE mode)."""
    resolved_db = Path(db_path).resolve()
    if not resolved_db.is_file():
        return []

    collected: list[dict[str, Any]] = []
    conn = sqlite3.connect(str(resolved_db), timeout=5.0, isolation_level="IMMEDIATE")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        if not mode_row or str(mode_row[0]).upper() != "TRUNCATE":
            conn.execute("PRAGMA journal_mode = TRUNCATE;")
        conn.execute("PRAGMA synchronous = FULL;")

        has_events = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
        ).fetchone()
        if not has_events:
            return []

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS markers (
                consumer_id TEXT NOT NULL,
                topic_id TEXT NOT NULL,
                sequence_number INTEGER NOT NULL,
                updated_at_utc TEXT NOT NULL,
                custom_state TEXT,
                PRIMARY KEY (consumer_id, topic_id)
            )
            """
        )

        for topic in topics:
            mrow = conn.execute(
                "SELECT sequence_number FROM markers WHERE consumer_id = ? AND topic_id = ?",
                (consumer_id, topic),
            ).fetchone()
            after_seq = int(mrow["sequence_number"]) if mrow is not None else 0

            rows = conn.execute(
                """
                SELECT event_id, topic_id, sequence_number, timestamp, source_node_id, event_type, payload_b64
                FROM events
                WHERE topic_id = ? AND sequence_number > ?
                ORDER BY sequence_number ASC
                LIMIT ?
                """,
                (topic, after_seq, int(count)),
            ).fetchall()

            max_seq = after_seq
            for r in rows:
                seq_num = int(r["sequence_number"])
                if seq_num > max_seq:
                    max_seq = seq_num
                decoded = _decode_envelope_payload(dict(r))
                if decoded is not None:
                    collected.append(decoded)

            if max_seq > after_seq:
                conn.execute(
                    """
                    INSERT INTO markers (consumer_id, topic_id, sequence_number, updated_at_utc, custom_state)
                    VALUES (?, ?, ?, ?, NULL)
                    ON CONFLICT(consumer_id, topic_id) DO UPDATE SET
                        sequence_number = excluded.sequence_number,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (consumer_id, topic, max_seq, _utc_now()),
                )

        conn.commit()
    finally:
        conn.close()

    return collected


def load_events_from_file(events_file: Path) -> list[dict[str, Any]]:
    """Load ops.* telemetry events from a JSON array, single JSON object, or JSONL file."""
    path = Path(events_file).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Events file not found: {path}")

    raw_text = path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []

    events: list[dict[str, Any]] = []
    if raw_text.startswith("["):
        arr = json.loads(raw_text)
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, dict):
                    dec = _decode_envelope_payload(item)
                    if dec is not None:
                        events.append(dec)
        return events

    if raw_text.startswith("{") and "\n{" not in raw_text:
        try:
            single = json.loads(raw_text)
            if isinstance(single, dict):
                if isinstance(single.get("events"), list):
                    for item in single["events"]:
                        if isinstance(item, dict):
                            dec = _decode_envelope_payload(item)
                            if dec is not None:
                                events.append(dec)
                    return events
                dec = _decode_envelope_payload(single)
                if dec is not None:
                    return [dec]
        except json.JSONDecodeError:
            pass

    for line in raw_text.splitlines():
        ln = line.strip()
        if not ln:
            continue
        obj = json.loads(ln)
        if isinstance(obj, dict):
            dec = _decode_envelope_payload(obj)
            if dec is not None:
                events.append(dec)
    return events


def _extract_candidate_frames(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized stack frames from structured `frames`, `stackTrace`, or `stderrTail`."""
    frames: list[dict[str, Any]] = []
    raw_frames = payload.get("frames")
    if isinstance(raw_frames, list):
        for fr in raw_frames:
            if isinstance(fr, dict) and fr.get("file") and fr.get("function"):
                frames.append(
                    {
                        "file": str(fr["file"]).replace("\\", "/"),
                        "line": fr.get("line"),
                        "function": str(fr["function"]),
                        "symbol": fr.get("symbol"),
                    }
                )

    text_blobs: list[str] = []
    if isinstance(payload.get("stackTrace"), str):
        text_blobs.append(str(payload["stackTrace"]))
    if isinstance(payload.get("stderrTail"), list):
        text_blobs.append("\n".join(str(x) for x in payload["stderrTail"]))

    for blob in text_blobs:
        for match in _PY_TRACE_FRAME_RE.finditer(blob):
            frames.append(
                {
                    "file": match.group(1).replace("\\", "/"),
                    "line": int(match.group(2)),
                    "function": match.group(3),
                    "symbol": None,
                }
            )
    return frames


def map_anomaly_to_ast_graph(
    payload: dict[str, Any],
    graph: ArchitectureGraph | None,
) -> dict[str, Any]:
    """Map telemetry frames/operation onto `ArchitectureGraph` to locate owning symbol & blast radius."""
    frames = _extract_candidate_frames(payload)
    operation = str(payload.get("operation") or "").strip()

    if graph is not None and len(graph.nodes()) > 0:
        symbol_nodes = graph.nodes(NodeKind.SYMBOL)
        module_nodes = graph.nodes(NodeKind.MODULE)

        # Inspect frames from innermost call site outward
        for fr in reversed(frames):
            f_path = fr["file"].lstrip("./")
            fn_name = fr["function"].split(".")[-1]
            explicit_sym = str(fr.get("symbol") or "").strip()

            for snode in symbol_nodes:
                s_path = (snode.path or "").replace("\\", "/")
                path_matches = bool(s_path and (f_path.endswith(s_path) or s_path.endswith(f_path)))
                sym_matches = (
                    (
                        explicit_sym
                        and (
                            snode.id == f"sym:{explicit_sym}"
                            or snode.id.endswith(f".{explicit_sym}")
                        )
                    )
                    or snode.name == fr["function"]
                    or snode.name.endswith(f".{fn_name}")
                    or snode.name == fn_name
                )
                if path_matches and sym_matches:
                    impacted = sorted(graph.find_reachable([snode.id], reverse=True) - {snode.id})
                    return {
                        "ast_symbol": snode.id.removeprefix("sym:"),
                        "node_id": snode.id,
                        "file_path": s_path,
                        "blast_radius_count": len(impacted),
                        "blast_radius": impacted[:15],
                    }

            for mnode in module_nodes:
                m_path = (mnode.path or "").replace("\\", "/")
                if m_path and (f_path.endswith(m_path) or m_path.endswith(f_path)):
                    impacted = sorted(graph.find_reachable([mnode.id], reverse=True) - {mnode.id})
                    qual = (
                        f"{mnode.name}.{fn_name}"
                        if fn_name and fn_name != "<module>"
                        else mnode.name
                    )
                    return {
                        "ast_symbol": qual,
                        "node_id": mnode.id,
                        "file_path": m_path,
                        "blast_radius_count": len(impacted),
                        "blast_radius": impacted[:15],
                    }

        if operation:
            op_tail = operation.split(".")[-1]
            for snode in symbol_nodes:
                if (
                    snode.id == f"sym:{operation}"
                    or snode.name == operation
                    or snode.name.endswith(f".{op_tail}")
                ):
                    impacted = sorted(graph.find_reachable([snode.id], reverse=True) - {snode.id})
                    return {
                        "ast_symbol": snode.id.removeprefix("sym:"),
                        "node_id": snode.id,
                        "file_path": snode.path or "",
                        "blast_radius_count": len(impacted),
                        "blast_radius": impacted[:15],
                    }

    if frames:
        inner = frames[-1]
        fallback_sym = str(inner.get("symbol") or f"{Path(inner['file']).stem}.{inner['function']}")
        return {
            "ast_symbol": fallback_sym,
            "node_id": "",
            "file_path": inner["file"],
            "blast_radius_count": 0,
            "blast_radius": [],
        }

    if operation:
        return {
            "ast_symbol": operation,
            "node_id": "",
            "file_path": "",
            "blast_radius_count": 0,
            "blast_radius": [],
        }

    logger_name = str(payload.get("logger") or "").strip()
    return {
        "ast_symbol": logger_name or "runtime.unmapped",
        "node_id": "",
        "file_path": "",
        "blast_radius_count": 0,
        "blast_radius": [],
    }


def compute_normalized_fingerprint(payload: dict[str, Any], ast_symbol: str) -> str:
    """Normalize or compute a deterministic `fp:<16-hex>` anomaly fingerprint."""
    raw_fp = str(payload.get("fingerprint") or "").strip()
    if _HEX_FP_RE.match(raw_fp):
        return raw_fp.lower()

    topic = str(payload.get("topic") or "ops.logs.error")
    prov = payload.get("provenance") if isinstance(payload.get("provenance"), dict) else {}
    app_id = str(prov.get("appId") or "app")

    if raw_fp:
        basis = f"{topic}|{app_id}|{raw_fp}"
    elif topic == "ops.lifecycle.crash":
        exit_code = payload.get("exitCode", -1)
        sig = payload.get("signal") or ""
        basis = f"{topic}|{app_id}|{ast_symbol}|exit={exit_code}|sig={sig}"
    elif topic == "ops.perf.anomaly":
        metric = payload.get("metric") or "latency_ms"
        op = payload.get("operation") or ast_symbol
        basis = f"{topic}|{app_id}|{metric}|{op}"
    else:
        exc_type = payload.get("exceptionType") or payload.get("level") or "ERROR"
        msg_head = re.sub(
            r"\b0x[0-9a-fA-F]+\b|\b\d{3,}\b", "<N>", str(payload.get("message") or "")
        )[:120]
        basis = f"{topic}|{app_id}|{ast_symbol}|{exc_type}|{msg_head}"

    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]
    return f"fp:{digest}"


def _classify_anomaly_metadata(
    payload: dict[str, Any], ast_symbol: str, fingerprint: str
) -> tuple[str, str, str, str]:
    """Return `(backlog_category, severity, title, summary)` for an ops telemetry event."""
    topic = str(payload.get("topic") or "ops.logs.error")
    prov = payload.get("provenance") if isinstance(payload.get("provenance"), dict) else {}
    app_id = str(prov.get("appId") or "unknown-app")
    tier = str(prov.get("runtimeTier") or "aurasprout")

    if topic == "ops.lifecycle.crash":
        exit_code = payload.get("exitCode", -1)
        restarts = payload.get("restartCount", 0)
        category = "runtime-crash"
        severity = "critical"
        title = f"[{fingerprint}] Crash in {app_id} ({ast_symbol}, exit={exit_code})"
        stderr_tail = payload.get("stderrTail") or []
        tail_line = str(stderr_tail[-1]) if isinstance(stderr_tail, list) and stderr_tail else ""
        summary = (
            f"Process crash on {tier} (exitCode={exit_code}, restartCount={restarts}). "
            f"Last stderr: {tail_line[:200]}"
        )
    elif topic == "ops.perf.anomaly":
        metric = str(payload.get("metric") or "latency_ms")
        observed = payload.get("observedValue", 0)
        threshold = payload.get("sloThreshold", 0)
        op = str(payload.get("operation") or ast_symbol)
        category = "perf-regression"
        severity = "high" if metric == "error_rate" else "medium"
        title = f"[{fingerprint}] SLO breach on {app_id}:{op} ({metric}={observed} > {threshold})"
        summary = (
            f"Performance anomaly on {tier}: {metric} observed={observed} exceeded "
            f"sloThreshold={threshold} in {op}."
        )
    elif topic == "ops.audit.security":
        category = "security-audit"
        raw_sev = str(payload.get("severity") or "critical").strip().lower()
        severity = (
            raw_sev if raw_sev in ("critical", "high", "medium", "low", "info") else "critical"
        )
        msg = str(payload.get("message") or "Security telemetry violation")
        cve_id = str(payload.get("cveId") or "").strip()
        ev_type = str(payload.get("eventType") or "").strip()
        prefix = f"[{ev_type or 'SECURITY'}{f' {cve_id}' if cve_id else ''}] "
        title = f"[{fingerprint}] Security anomaly in {app_id} ({ast_symbol})"
        summary = f"{prefix}{msg}"[:240]
    else:
        exc_type = str(payload.get("exceptionType") or "RuntimeError")
        msg = str(payload.get("message") or "Unhandled runtime error")
        category = "runtime-error"
        severity = "high"
        title = f"[{fingerprint}] {exc_type} in {app_id} ({ast_symbol})"
        summary = f"{exc_type}: {msg[:220]}"

    return category, severity, title, summary


def _build_test_first_remediation_plan(anomaly: dict[str, Any]) -> str:
    """Generate a deterministic test-first Task Group plan requiring a locked repro test first."""
    fp = anomaly["fingerprint"]
    sym = anomaly["ast_symbol"] or "target_module"
    topic = anomaly["topic"]
    app_id = anomaly["app_id"]
    commit_sha = anomaly["commit_sha"] or "HEAD"
    mvenv = anomaly["mvenv_digest"] or "unspecified"
    summary = anomaly["summary"]

    manifest_obj = {
        "schema_version": "1.0",
        "task_groups": [
            {
                "tg_id": "TG1",
                "wave": 0,
                "profile": "test-hardener",
                "produces": [f"repro_test:{fp}"],
                "consumes": [],
                "write_globs": ["tests/**"],
            },
            {
                "tg_id": "TG2",
                "wave": 1,
                "profile": "domain-builder",
                "produces": [f"remediation_fix:{fp}"],
                "consumes": [f"repro_test:{fp}"],
                "write_globs": ["src/**"],
            },
        ],
    }

    return (
        f"# Test-First Runtime Remediation Plan — {fp}\n\n"
        f"- **Anomaly ID:** `{anomaly['anomaly_id']}`\n"
        f"- **Topic:** `{topic}` | **App:** `{app_id}` (`{anomaly['runtime_tier']}`)\n"
        f"- **Owning AST Symbol:** `{sym}`\n"
        f"- **Commit SHA:** `{commit_sha}` | **MVenv Digest:** `{mvenv}`\n"
        f"- **Summary:** {summary}\n\n"
        f"```json black-manifest\n{json.dumps(manifest_obj, indent=2)}\n```\n\n"
        "### TG1: Author Failing Reproduction Test & Lock SHA-256 Manifest\n"
        "You are a **test-hardener**.\n"
        f"- **Produces:** `repro_test:{fp}`\n"
        "- **Consumes:** None\n\n"
        "#### T1.1: Reproduction Test Case\n"
        f"Write a deterministic reproduction test targeting `{sym}` that fails on `{fp}` "
        "and snapshot Rule 12/17 SHA-256 test locks before any production code edit.\n\n"
        "### TG2: Minimal Root-Cause Fix Under Rule 12/17 Test Lock\n"
        "You are a **domain-builder**.\n"
        f"- **Produces:** `remediation_fix:{fp}`\n"
        f"- **Consumes:** `repro_test:{fp}`\n\n"
        "#### T2.1: Bounded Remediation\n"
        f"Fix `{sym}` in `src/**` without modifying locked tests (`tests/**`), pass `black preflight`, "
        "and halt at the human `delivery-approval` Phase Gate (never auto-merge to `main`).\n"
    )


def _spawn_remediation_effort(
    store: BlackStore,
    anomaly: dict[str, Any],
    repos: list[str],
    *,
    autonomous: bool,
) -> str:
    """Create a linked test-first BLACK Effort + human delivery approval gate."""
    fp = anomaly["fingerprint"]
    eff_title = f"Ops Remediation {fp}: {anomaly['ast_symbol'] or anomaly['app_id']}"
    plan_md = _build_test_first_remediation_plan(anomaly)

    tmp_plan = (
        store.home / "projects" / anomaly["project_slug"] / f"ops_plan_{anomaly['anomaly_id']}.md"
    )
    _atomic_write_text(tmp_plan, plan_md)
    try:
        eff_res = store.init_effort(
            project_slug=anomaly["project_slug"],
            title=eff_title,
            repos=repos,
            plan_path=tmp_plan,
            charter_text=(
                f"# Runtime Anomaly Remediation Charter ({fp})\n\n"
                f"- **Anomaly:** `{anomaly['anomaly_id']}` (`{anomaly['topic']}`)\n"
                f"- **Governance Mode:** `{'BOUNDED_AUTONOMOUS' if autonomous else 'SUPERVISED_PROMOTED'}`\n"
                "- **Mandatory Guardrail:** Reproduction test MUST be locked in TG1 before TG2 edits `src/**`. "
                "Human approval on `delivery-approval` gate is required before landing to `main`.\n"
            ),
            phase="phase-0-repro-lock" if autonomous else "co-architect",
        )
    finally:
        tmp_plan.unlink(missing_ok=True)

    effort_id = str(eff_res["effort_id"])
    store.open_gate(
        effort_id,
        "delivery-approval",
        checklist=[
            f"TG1 reproduction test for {fp} verified failing pre-fix and SHA-256 locked",
            f"TG2 root-cause fix for {anomaly['ast_symbol']} passes black preflight & test suite",
            "Human Architect reviewed diff before merging to main",
        ],
    )
    if anomaly.get("backlog_item_id"):
        store.link_effort_artifact(
            effort_id,
            "backlog_item",
            str(anomaly["backlog_item_id"]),
            metadata={"fingerprint": fp, "anomaly_id": anomaly["anomaly_id"]},
        )
    return effort_id


def _resolve_default_sprout_db(repo_root: Path | None) -> Path | None:
    candidates: list[Path] = []
    for root_var in ("AURASPROUT_CELL_ROOT", "AURAGRID_CELL_ROOT"):
        val = os.environ.get(root_var, "").strip()
        if val:
            candidates.append(Path(val) / ".sprout" / "events" / "events.sqlite")
    env_sprout = os.environ.get("AURASPROUT_HOME", "").strip()
    if env_sprout:
        candidates.append(Path(env_sprout) / ".sprout" / "events" / "events.sqlite")
        candidates.append(Path(env_sprout) / "events" / "events.sqlite")
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app) / "AuraSprout"
            if local_app
            else Path.home() / "AppData" / "Local" / "AuraSprout"
        )
        candidates.append(base / ".sprout" / "events" / "events.sqlite")
    elif sys.platform == "darwin":
        candidates.append(
            Path.home()
            / "Library"
            / "Application Support"
            / "aurasprout"
            / ".sprout"
            / "events"
            / "events.sqlite"
        )
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = Path(xdg) / "aurasprout" if xdg else Path.home() / ".local" / "share" / "aurasprout"
        candidates.append(base / ".sprout" / "events" / "events.sqlite")
    if repo_root is not None:
        candidates.append(Path(repo_root).resolve() / ".sprout" / "events" / "events.sqlite")
    candidates.append(Path.home() / ".sprout" / "events" / "events.sqlite")
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def ingest_ops_telemetry(
    store: BlackStore,
    project_slug: str,
    *,
    repo_root: Path | str | None = None,
    ipc_url: str | None = None,
    ipc_token: str | None = None,
    sprout_db: Path | str | None = None,
    events_file: Path | str | None = None,
    raw_events: list[dict[str, Any]] | None = None,
    policy: str = "SUPERVISED",
    create_remote_issue: bool = False,
) -> dict[str, Any]:
    """Ingest, fingerprint, deduplicate, and triage canonical `ops.*` runtime telemetry."""
    norm_policy = (policy or "SUPERVISED").strip().upper()
    if norm_policy not in VALID_TRIAGE_POLICIES:
        raise ValueError(
            f"Invalid triage policy '{policy}'. Expected one of {sorted(VALID_TRIAGE_POLICIES)}"
        )

    p_slug = _slugify(project_slug)
    resolved_repo = Path(repo_root).resolve() if repo_root else None

    try:
        proj_cfg = store.get_project_config(p_slug)
    except KeyError:
        proj_cfg = store.configure_project(
            p_slug,
            repos=[str(resolved_repo)] if resolved_repo and resolved_repo.exists() else [],
        )

    proj_repos: list[str] = list(proj_cfg.get("repos") or [])
    if resolved_repo is None and proj_repos:
        first_repo = Path(proj_repos[0])
        if first_repo.is_dir():
            resolved_repo = first_repo

    # Collect raw telemetry events from configured source(s)
    events: list[dict[str, Any]] = []
    sources_used: list[str] = []

    if raw_events:
        for item in raw_events:
            if isinstance(item, dict):
                dec = _decode_envelope_payload(item)
                if dec is not None:
                    events.append(dec)
        sources_used.append("memory")

    if events_file is not None:
        events.extend(load_events_from_file(Path(events_file)))
        sources_used.append(f"file:{Path(events_file).name}")

    effective_ipc_url = (ipc_url or os.environ.get("AURAGRID_LOCAL_URL") or "").strip()
    effective_ipc_token = (ipc_token or os.environ.get("AURAGRID_IPC_TOKEN") or "").strip() or None
    ipc_ok = False
    if effective_ipc_url:
        try:
            ipc_events = fetch_events_from_ipc(effective_ipc_url, effective_ipc_token)
            events.extend(ipc_events)
            sources_used.append(f"ipc:{effective_ipc_url}")
            ipc_ok = True
        except RuntimeError as exc:
            logger.warning("IPC telemetry fetch failed, checking SQLite fallback: %s", exc)

    effective_db = (
        Path(sprout_db).resolve() if sprout_db else _resolve_default_sprout_db(resolved_repo)
    )
    if (
        effective_db is not None
        and effective_db.is_file()
        and (not effective_ipc_url or not ipc_ok)
    ):
        db_events = fetch_events_from_sprout_sqlite(effective_db)
        events.extend(db_events)
        sources_used.append(f"sqlite:{effective_db.name}")

    # Build AST ArchitectureGraph once per batch if repository is available
    repo_graph: ArchitectureGraph | None = None
    if resolved_repo is not None and resolved_repo.is_dir():
        try:
            repo_graph = extract_repo_graph(resolved_repo)
        except (OSError, ValueError):
            repo_graph = None

    new_anomalies: list[dict[str, Any]] = []
    updated_anomalies: list[dict[str, Any]] = []
    spawned_efforts: list[str] = []

    integrations_cfg = proj_cfg.get("integrations") or {}
    should_file_remote = create_remote_issue or bool(integrations_cfg.get("auto_issue_ops"))

    for ev in events:
        topic = str(ev.get("topic") or "")
        if topic not in OPS_TOPICS:
            continue

        prov = ev.get("provenance") if isinstance(ev.get("provenance"), dict) else {}
        app_id = str(prov.get("appId") or "")
        mas_id = str(prov.get("masId") or "")
        runtime_tier = str(prov.get("runtimeTier") or "aurasprout")
        version = str(prov.get("version") or "")
        commit_sha = str(prov.get("commitSha") or "")
        mvenv_digest = str(prov.get("mvenvDigest") or "")
        ev_ts = str(ev.get("timestamp") or _utc_now())

        ast_info = map_anomaly_to_ast_graph(ev, repo_graph)
        ast_symbol = str(ast_info["ast_symbol"])
        fingerprint = compute_normalized_fingerprint(ev, ast_symbol)
        category, severity, title, summary = _classify_anomaly_metadata(ev, ast_symbol, fingerprint)

        enriched_payload = dict(ev)
        enriched_payload["_ast_mapping"] = ast_info

        with store._connect(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM ops_anomalies WHERE project_slug = ? AND fingerprint = ?",
                (p_slug, fingerprint),
            ).fetchone()

            if existing is not None:
                new_count = int(existing["occurrence_count"]) + 1
                conn.execute(
                    """
                    UPDATE ops_anomalies
                    SET occurrence_count = ?,
                        last_seen_at = ?,
                        version = CASE WHEN ? != '' THEN ? ELSE version END,
                        commit_sha = CASE WHEN ? != '' THEN ? ELSE commit_sha END,
                        mvenv_digest = CASE WHEN ? != '' THEN ? ELSE mvenv_digest END,
                        last_payload_json = ?
                    WHERE anomaly_id = ?
                    """,
                    (
                        new_count,
                        ev_ts,
                        version,
                        version,
                        commit_sha,
                        commit_sha,
                        mvenv_digest,
                        mvenv_digest,
                        json.dumps(enriched_payload),
                        existing["anomaly_id"],
                    ),
                )
                updated_row = dict(existing)
                updated_row["occurrence_count"] = new_count
                updated_row["last_seen_at"] = ev_ts
                updated_anomalies.append(updated_row)
                continue

        # First occurrence of this fingerprint -> create deduplicated backlog item
        backlog_desc = (
            f"{summary} | runtimeTier={runtime_tier} commitSha={commit_sha or 'N/A'} "
            f"mvenvDigest={mvenv_digest or 'N/A'} astSymbol={ast_symbol}"
        )
        backlog_res = store.add_backlog_item(
            p_slug,
            title,
            category=category,
            severity=severity,
            source="ops-evaluator",
            description=backlog_desc,
            evidence={
                "fingerprint": fingerprint,
                "topic": topic,
                "appId": app_id,
                "masId": mas_id,
                "runtimeTier": runtime_tier,
                "commitSha": commit_sha,
                "mvenvDigest": mvenv_digest,
                "ast_mapping": ast_info,
            },
        )
        backlog_item_id = str(backlog_res["item_id"])

        remote_issue_ref: str | None = None
        if should_file_remote and integrations_cfg:
            try:
                issue_provider = build_issue_provider(integrations_cfg)
                created_issue = issue_provider.create_issue(
                    title=title,
                    body=backlog_desc,
                    labels=["ops-telemetry", category, runtime_tier],
                )
                remote_issue_ref = (
                    created_issue.url or f"{created_issue.provider}:{created_issue.issue_id}"
                )
            except (IntegrationConfigError, IntegrationTransportError) as exc:
                logger.warning(
                    "Optional remote issue creation skipped for %s: %s", fingerprint, exc
                )

        anomaly_id = f"ops_{uuid.uuid4().hex[:10]}"
        initial_status = (
            "AUTO_REMEDIATING" if norm_policy == "BOUNDED_AUTONOMOUS" else "PENDING_HUMAN"
        )
        anomaly_doc: dict[str, Any] = {
            "anomaly_id": anomaly_id,
            "project_slug": p_slug,
            "fingerprint": fingerprint,
            "topic": topic,
            "app_id": app_id,
            "mas_id": mas_id,
            "runtime_tier": runtime_tier,
            "version": version,
            "commit_sha": commit_sha,
            "mvenv_digest": mvenv_digest,
            "severity": severity,
            "title": title,
            "summary": summary,
            "ast_symbol": ast_symbol,
            "occurrence_count": 1,
            "triage_policy": norm_policy,
            "status": initial_status,
            "backlog_item_id": backlog_item_id,
            "remote_issue_ref": remote_issue_ref,
            "linked_effort_id": None,
            "first_seen_at": ev_ts,
            "last_seen_at": ev_ts,
        }

        if norm_policy == "BOUNDED_AUTONOMOUS":
            eff_id = _spawn_remediation_effort(
                store,
                anomaly_doc,
                repos=proj_repos or ([str(resolved_repo)] if resolved_repo else []),
                autonomous=True,
            )
            anomaly_doc["linked_effort_id"] = eff_id
            spawned_efforts.append(eff_id)
            with store._connect(write=True) as conn:
                conn.execute(
                    "UPDATE project_backlog SET status = 'IN_EFFORT', effort_id = ? WHERE item_id = ?",
                    (eff_id, backlog_item_id),
                )

        with store._connect(write=True) as conn:
            existing_tx = conn.execute(
                "SELECT * FROM ops_anomalies WHERE project_slug = ? AND fingerprint = ?",
                (p_slug, fingerprint),
            ).fetchone()
            if existing_tx is not None:
                new_count = int(existing_tx["occurrence_count"]) + 1
                conn.execute(
                    "UPDATE ops_anomalies SET occurrence_count = ?, last_seen_at = ? WHERE anomaly_id = ?",
                    (new_count, ev_ts, existing_tx["anomaly_id"]),
                )
                updated_row = dict(existing_tx)
                updated_row["occurrence_count"] = new_count
                updated_row["last_seen_at"] = ev_ts
                updated_anomalies.append(updated_row)
                continue
            conn.execute(
                """
                INSERT INTO ops_anomalies (
                    anomaly_id, project_slug, fingerprint, topic, app_id, mas_id,
                    runtime_tier, version, commit_sha, mvenv_digest, severity,
                    title, summary, ast_symbol, occurrence_count, triage_policy,
                    status, backlog_item_id, remote_issue_ref, linked_effort_id,
                    last_payload_json, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    anomaly_id,
                    p_slug,
                    fingerprint,
                    topic,
                    app_id,
                    mas_id,
                    runtime_tier,
                    version,
                    commit_sha,
                    mvenv_digest,
                    severity,
                    title,
                    summary,
                    ast_symbol,
                    norm_policy,
                    initial_status,
                    backlog_item_id,
                    remote_issue_ref,
                    anomaly_doc["linked_effort_id"],
                    json.dumps(enriched_payload),
                    ev_ts,
                    ev_ts,
                ),
            )
            store._append_event(
                conn,
                anomaly_doc["linked_effort_id"] or f"_project:{p_slug}",
                "ops.anomaly_ingested",
                "ops-evaluator",
                {
                    "anomaly_id": anomaly_id,
                    "fingerprint": fingerprint,
                    "topic": topic,
                    "ast_symbol": ast_symbol,
                    "status": initial_status,
                    "backlog_item_id": backlog_item_id,
                    "linked_effort_id": anomaly_doc["linked_effort_id"],
                },
            )

        new_anomalies.append(anomaly_doc)

    return {
        "project_slug": p_slug,
        "policy": norm_policy,
        "sources": sources_used,
        "events_processed": len(events),
        "new_anomalies_count": len(new_anomalies),
        "deduplicated_updates_count": len(updated_anomalies),
        "spawned_efforts": spawned_efforts,
        "new_anomalies": new_anomalies,
        "updated_anomalies": [
            {
                "anomaly_id": u["anomaly_id"],
                "fingerprint": u["fingerprint"],
                "occurrence_count": u["occurrence_count"],
            }
            for u in updated_anomalies
        ],
    }


def triage_ops_anomaly(
    store: BlackStore,
    anomaly_id: str,
    action: str,
    *,
    reviewer: str = "human-architect",
    notes: str = "",
) -> dict[str, Any]:
    """Supervisor action (`promote` | `dismiss` | `resolve`) on an ingested ops anomaly."""
    act = action.strip().lower()
    if act not in {"promote", "dismiss", "resolve"}:
        raise ValueError(f"Unsupported triage action '{action}'. Expected promote|dismiss|resolve.")

    anomaly = store.get_ops_anomaly(anomaly_id)
    if anomaly is None:
        raise KeyError(f"Unknown ops anomaly: {anomaly_id}")

    real_id = str(anomaly["anomaly_id"])
    p_slug = str(anomaly["project_slug"])
    now = _utc_now()
    linked_effort_id = anomaly.get("linked_effort_id")
    backlog_id = anomaly.get("backlog_item_id")

    if act == "promote":
        if not linked_effort_id:
            try:
                proj_cfg = store.get_project_config(p_slug)
                repos = list(proj_cfg.get("repos") or [])
            except KeyError:
                repos = []
            linked_effort_id = _spawn_remediation_effort(
                store,
                anomaly,
                repos=repos,
                autonomous=False,
            )
        new_status = "PROMOTED"
        with store._connect(write=True) as conn:
            conn.execute(
                "UPDATE ops_anomalies SET status = ?, linked_effort_id = ?, last_seen_at = ? WHERE anomaly_id = ?",
                (new_status, linked_effort_id, now, real_id),
            )
            if backlog_id:
                conn.execute(
                    "UPDATE project_backlog SET status = 'IN_EFFORT', effort_id = ? WHERE item_id = ?",
                    (linked_effort_id, backlog_id),
                )
            store._append_event(
                conn,
                linked_effort_id,
                "ops.anomaly_promoted",
                reviewer,
                {"anomaly_id": real_id, "fingerprint": anomaly["fingerprint"], "notes": notes},
            )
    elif act == "dismiss":
        new_status = "DISMISSED"
        if backlog_id:
            try:
                store.resolve_backlog_item(str(backlog_id), status="DISMISSED")
            except KeyError:
                pass
        with store._connect(write=True) as conn:
            conn.execute(
                "UPDATE ops_anomalies SET status = ?, last_seen_at = ? WHERE anomaly_id = ?",
                (new_status, now, real_id),
            )
            store._append_event(
                conn,
                linked_effort_id or f"_project:{p_slug}",
                "ops.anomaly_dismissed",
                reviewer,
                {"anomaly_id": real_id, "fingerprint": anomaly["fingerprint"], "notes": notes},
            )
    else:
        new_status = "RESOLVED"
        if backlog_id:
            try:
                store.resolve_backlog_item(str(backlog_id), status="RESOLVED")
            except KeyError:
                pass
        with store._connect(write=True) as conn:
            conn.execute(
                "UPDATE ops_anomalies SET status = ?, last_seen_at = ? WHERE anomaly_id = ?",
                (new_status, now, real_id),
            )
            store._append_event(
                conn,
                linked_effort_id or f"_project:{p_slug}",
                "ops.anomaly_resolved",
                reviewer,
                {"anomaly_id": real_id, "fingerprint": anomaly["fingerprint"], "notes": notes},
            )

    updated = store.get_ops_anomaly(real_id)
    return {
        "anomaly_id": real_id,
        "fingerprint": anomaly["fingerprint"],
        "action": act,
        "status": new_status,
        "linked_effort_id": linked_effort_id,
        "reviewer": reviewer,
        "notes": notes,
        "anomaly": updated,
    }
