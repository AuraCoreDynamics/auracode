"""Self-improvement back-pressure loop for BLACK itself (manual WAL + automatic retro mining)."""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from black_framework.store import BlackStore, _utc_now

VALID_WAL_CATEGORIES = (
    "false-positive",
    "missing-gate",
    "pack-gap",
    "model-fitness",
    "workflow-friction",
)


def add_wal_entry(
    category: str,
    note: str,
    *,
    effort_id: str | None = None,
    target: str = "",
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Record manual Architect/agent feedback in both ~/.black/wal.md and black.db."""
    if category not in VALID_WAL_CATEGORIES:
        raise ValueError(
            f"Invalid WAL category '{category}'. Expected one of: {VALID_WAL_CATEGORIES}"
        )

    store = BlackStore(black_home)
    wal_id = f"wal_{uuid.uuid4().hex[:10]}"
    now = _utc_now()
    date_str = datetime.now(UTC).strftime("%Y-%m-%d")

    wal_md = store.home / "wal.md"
    if not wal_md.exists():
        wal_md.write_text("# BLACK Architect Write-Ahead Log (WAL)\n\n", encoding="utf-8")

    md_block = (
        f"---\n"
        f"## {date_str} [{wal_id}] ({category})"
        f"{f' — target: {target}' if target else ''}"
        f"{f' — effort: {effort_id}' if effort_id else ''}\n"
        f"Status: OPEN\n\n"
        f"{note.strip()}\n\n"
    )
    with wal_md.open("a", encoding="utf-8") as f:
        f.write(md_block)

    with store._connect(write=True) as conn:
        conn.execute(
            """
            INSERT INTO wal_entries (
                wal_id, effort_id, category, target, note, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (wal_id, effort_id, category, target, note.strip(), now),
        )
        store._append_event(
            conn,
            effort_id or "_framework",
            "wal.added",
            "architect",
            {"wal_id": wal_id, "category": category, "target": target},
        )

    return {
        "wal_id": wal_id,
        "category": category,
        "target": target,
        "status": "OPEN",
        "wal_md_path": str(wal_md),
    }


def list_wal_entries(
    *,
    status: str | None = None,
    black_home: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Query WAL feedback entries from black.db."""
    store = BlackStore(black_home)
    with store._connect(write=False) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM wal_entries WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM wal_entries ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def reconcile_wal_entry(
    wal_id: str,
    *,
    resolution: str = "",
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Mark a WAL entry RECONCILED in black.db and update ~/.black/wal.md."""
    store = BlackStore(black_home)
    now = _utc_now()
    with store._connect(write=True) as conn:
        row = conn.execute("SELECT * FROM wal_entries WHERE wal_id = ?", (wal_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown wal_id: {wal_id}")
        conn.execute(
            """
            UPDATE wal_entries
            SET status = 'RECONCILED', resolution = ?, reconciled_at = ?
            WHERE wal_id = ?
            """,
            (resolution, now, wal_id),
        )
        store._append_event(
            conn,
            row["effort_id"] or "_framework",
            "wal.reconciled",
            "architect",
            {"wal_id": wal_id, "resolution": resolution},
        )

    wal_md = store.home / "wal.md"
    if wal_md.is_file():
        txt = wal_md.read_text(encoding="utf-8")
        pat = rf"(## [^\n]+\[{re.escape(wal_id)}\][^\n]*\n)Status: OPEN"
        status_line = (
            f"Status: RECONCILED (Resolution: {resolution})" if resolution else "Status: RECONCILED"
        )
        new_txt = re.sub(pat, lambda m: m.group(1) + status_line, txt)
        if new_txt != txt:
            tmp_wal = wal_md.with_suffix(".md.tmp")
            tmp_wal.write_text(new_txt, encoding="utf-8")
            tmp_wal.replace(wal_md)

    return {"wal_id": wal_id, "status": "RECONCILED", "resolution": resolution}


def run_retrospective(
    *,
    effort_id: str | None = None,
    write_proposals: bool = False,
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Automatically mine black.db + bypass logs + WAL entries to propose BLACK improvements."""
    store = BlackStore(black_home)
    with store._connect(write=False) as conn:
        where_eff = "WHERE effort_id = ?" if effort_id else ""
        params = (effort_id,) if effort_id else ()

        failed_turns = conn.execute(
            f"SELECT tg_id, agent_profile, mode, COUNT(*) AS cnt FROM turns {where_eff} "
            f"{'AND' if where_eff else 'WHERE'} status IN ('FAILED', 'HALTED') "
            "GROUP BY tg_id, agent_profile, mode",
            params,
        ).fetchall()

        exc_rows = conn.execute(
            f"SELECT trigger, state, COUNT(*) AS cnt FROM design_exceptions {where_eff} GROUP BY trigger, state",
            params,
        ).fetchall()

        rejected_gates = conn.execute(
            f"SELECT phase_or_wave, COUNT(*) AS cnt FROM phase_gates {where_eff} "
            f"{'AND' if where_eff else 'WHERE'} status = 'REJECTED' GROUP BY phase_or_wave",
            params,
        ).fetchall()

        open_wal = conn.execute(
            "SELECT wal_id, category, target, note FROM wal_entries WHERE status = 'OPEN' ORDER BY created_at DESC"
        ).fetchall()

        ci_where = "WHERE matched_effort_id = ?" if effort_id else ""
        ci_rows = conn.execute(
            f"SELECT diagnostic_fingerprint, COUNT(*) AS cnt FROM ci_triage {ci_where} GROUP BY diagnostic_fingerprint",
            params,
        ).fetchall()

    bypass_file = store.home / "audit" / "bypass.jsonl"
    bypass_by_repo: Counter[str] = Counter()
    if bypass_file.is_file():
        for line in bypass_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                bypass_by_repo[str(rec.get("repo", "unknown"))] += 1
            except json.JSONDecodeError:
                pass

    proposals: list[dict[str, Any]] = []

    for r in failed_turns:
        if r["cnt"] >= 2:
            proposals.append(
                {
                    "signal_key": f"turn_failures:{r['agent_profile']}:{r['mode']}",
                    "category": "profile-or-pack-gap",
                    "severity": "high" if r["cnt"] >= 3 else "medium",
                    "summary": (
                        f"Profile '{r['agent_profile']}' ({r['mode']}) failed/halted "
                        f"{r['cnt']} times (last tg={r['tg_id']})."
                    ),
                    "evidence": dict(r),
                    "suggested_action": (
                        "Review recurring failure pattern in recent ExecutionRecords/ValidationResults "
                        "and tighten the matching pack or profile instructions."
                    ),
                }
            )

    for r in exc_rows:
        proposals.append(
            {
                "signal_key": f"exception_trigger:{r['trigger']}",
                "category": "architectural-friction",
                "severity": "high" if r["cnt"] >= 2 else "medium",
                "summary": f"DesignExceptionReport trigger '{r['trigger']}' occurred {r['cnt']} time(s).",
                "evidence": dict(r),
                "suggested_action": (
                    "Check whether Phase 0 contract checks or lint-plan rules should catch "
                    f"'{r['trigger']}' earlier before Phase 1 dispatch."
                ),
            }
        )

    for r in rejected_gates:
        proposals.append(
            {
                "signal_key": f"gate_rejected:{r['phase_or_wave']}",
                "category": "missing-gate-check",
                "severity": "high",
                "summary": f"Phase gate '{r['phase_or_wave']}' rejected {r['cnt']} time(s) by human reviewer.",
                "evidence": dict(r),
                "suggested_action": (
                    "Promote the human rejection reason into an automated preflight or redteam check."
                ),
            }
        )

    for repo, cnt in sorted(bypass_by_repo.items()):
        if cnt >= 2:
            proposals.append(
                {
                    "signal_key": f"hook_bypass:{repo}",
                    "category": "false-positive-or-friction",
                    "severity": "high" if cnt >= 3 else "medium",
                    "summary": f"Pre-push gate bypassed {cnt} times in '{repo}'.",
                    "evidence": {"repo": repo, "bypass_count": cnt},
                    "suggested_action": (
                        "Audit bypasses for false positives in preflight_audit.py or slow CI steps."
                    ),
                }
            )

    for w in open_wal:
        proposals.append(
            {
                "signal_key": f"wal:{w['wal_id']}",
                "category": f"wal:{w['category']}",
                "severity": "medium",
                "summary": f"Unreconciled WAL [{w['wal_id']}]: {w['note'][:120]}",
                "evidence": dict(w),
                "suggested_action": (
                    "Update BLACK docs/packs/registry/preflight and run `black wal reconcile`."
                ),
            }
        )

    for c in ci_rows:
        if c["cnt"] >= 2 or c["diagnostic_fingerprint"]:
            proposals.append(
                {
                    "signal_key": f"remote_ci_escape:{c['diagnostic_fingerprint'] or 'generic'}",
                    "category": "remote-ci-escape",
                    "severity": "high" if c["cnt"] >= 2 else "medium",
                    "summary": (
                        f"Remote CI failure (fingerprint={c['diagnostic_fingerprint'] or 'none'}) "
                        f"occurred {c['cnt']} time(s) after local workflow."
                    ),
                    "evidence": dict(c),
                    "suggested_action": (
                        "Add local preflight or ci-plan parity coverage for this remote CI failure class."
                    ),
                }
            )

    if write_proposals and proposals:
        now = _utc_now()
        with store._connect(write=True) as conn:
            written_count = 0
            for p in proposals:
                existing = conn.execute(
                    "SELECT proposal_id FROM retro_proposals WHERE signal_key = ? AND status = 'OPEN'",
                    (p["signal_key"],),
                ).fetchone()
                if existing:
                    p["proposal_id"] = existing["proposal_id"]
                    continue
                pid = f"prop_{uuid.uuid4().hex[:10]}"
                p["proposal_id"] = pid
                conn.execute(
                    """
                    INSERT INTO retro_proposals (
                        proposal_id, signal_key, category, severity, summary,
                        evidence_json, suggested_action, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                    """,
                    (
                        pid,
                        p["signal_key"],
                        p["category"],
                        p["severity"],
                        p["summary"],
                        json.dumps(p["evidence"]),
                        p["suggested_action"],
                        now,
                    ),
                )
                written_count += 1
            if written_count > 0:
                store._append_event(
                    conn,
                    effort_id or "_framework",
                    "retro.proposals_generated",
                    "black-retro",
                    {"count": written_count},
                )

    return {
        "effort_id": effort_id,
        "proposal_count": len(proposals),
        "proposals": proposals,
        "metrics": {
            "failed_turn_groups": len(failed_turns),
            "exception_triggers": len(exc_rows),
            "rejected_gates": len(rejected_gates),
            "open_wal_entries": len(open_wal),
            "total_hook_bypasses": sum(bypass_by_repo.values()),
        },
    }


def resolve_proposal(
    proposal_id: str,
    status: str = "ACCEPTED",
    *,
    black_home: Path | str | None = None,
) -> dict[str, Any]:
    """Accept or dismiss a retrospective improvement proposal."""
    if status not in {"ACCEPTED", "DISMISSED"}:
        raise ValueError(f"Invalid proposal status '{status}'. Expected ACCEPTED or DISMISSED.")
    store = BlackStore(black_home)
    now = _utc_now()
    backlog_item_id: str | None = None

    with store._connect(write=True) as conn:
        row = conn.execute(
            "SELECT * FROM retro_proposals WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown proposal_id: {proposal_id}")
        conn.execute(
            "UPDATE retro_proposals SET status = ?, resolved_at = ? WHERE proposal_id = ?",
            (status, now, proposal_id),
        )
        store._append_event(
            conn,
            "_framework",
            "retro.proposal_resolved",
            "architect",
            {"proposal_id": proposal_id, "status": status},
        )
        row_dict = dict(row)
        p_rows = conn.execute("SELECT slug FROM projects LIMIT 1").fetchall()
        p_slug = p_rows[0]["slug"] if p_rows else "_framework"

    if status == "ACCEPTED":
        # Gap #12: Auto-convert accepted proposal into project backlog debt
        try:
            store.get_project_config(p_slug)
        except KeyError:
            store.configure_project(p_slug, name="BLACK Framework Self-Improvement")

        b_item = store.add_backlog_item(
            p_slug,
            f"[Retro] {row_dict['summary'][:80]}",
            category="framework-improvement",
            severity=row_dict["severity"],
            source="retro-accepted",
            description=f"Signal: {row_dict['signal_key']}\nAction: {row_dict['suggested_action']}",
            evidence=json.loads(row_dict["evidence_json"] or "{}"),
        )
        backlog_item_id = b_item.get("item_id")

    res = {"proposal_id": proposal_id, "status": status}
    if backlog_item_id:
        res["backlog_item_id"] = backlog_item_id
    return res
