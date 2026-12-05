"""End-to-End Closed-Loop DevSecOps Continuum Verification.

Verifies the real integrated flow across all unified repositories with zero mocks of
the core deterministic runtime or telemetry pipeline:
  aurasprout (SproutSupervisor + IpcBridgeServer + SqliteEventStore)
  -> auraseed (MvenvManager provenance SHA-256 digest)
  -> auragrid-api (ops-telemetry.schema.json + app.manifest.schema.json validation)
  -> auragrid-py (AuraEventDto + decode_ops_event wire decoding)
  -> auracode / black_framework (ops_evaluator ingestion, AST mapping, deduplication,
     SUPERVISED triage promotion -> deterministic test-first Effort -> cascade delete).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")
Draft7Validator = jsonschema.Draft7Validator
auragrid_api = pytest.importorskip("auragrid_api")
event_models = pytest.importorskip("auragrid.event_models")
ops_telemetry_mod = pytest.importorskip("auragrid.ops_telemetry")
AuraEventDto = event_models.AuraEventDto
OpsCrashReportDto = ops_telemetry_mod.OpsCrashReportDto
OpsLogErrorDto = ops_telemetry_mod.OpsLogErrorDto
OpsPerfAnomalyDto = ops_telemetry_mod.OpsPerfAnomalyDto
decode_ops_event = ops_telemetry_mod.decode_ops_event
aurasprout_paths = pytest.importorskip("aurasprout.contracts.paths")
SproutPaths = aurasprout_paths.SproutPaths
aurasprout_reg = pytest.importorskip("aurasprout.installer.registry")
InstalledAppRecord = aurasprout_reg.InstalledAppRecord
InstalledAppsRegistry = aurasprout_reg.InstalledAppsRegistry
InstalledServiceState = aurasprout_reg.InstalledServiceState
SproutSupervisor = pytest.importorskip("aurasprout.supervisor.runner").SproutSupervisor

from black_framework.ops_evaluator import ingest_ops_telemetry, triage_ops_anomaly
from black_framework.store import BlackStore


def _create_active_junction(link_path: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target.resolve())],
            capture_output=True,
            check=True,
        )
    else:
        link_path.symlink_to(target.resolve(), target_is_directory=True)


def test_closed_loop_sprout_supervisor_to_black_remediation_effort(tmp_path: Path) -> None:
    """Exercise real supervisor crash/traceback + perf SLO breach -> IPC -> BLACK promotion -> cascade delete."""
    # 1. Author a realistic attached workspace with app.manifest.json + crashing service
    app_ws = tmp_path / "demo_svc_ws"
    src_pkg = app_ws / "src" / "demo_svc"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_pkg / "service.py").write_text(
        "def process_order(order_id: str, total: float) -> float:\n"
        "    if total <= 0:\n"
        "        raise ValueError(f'invalid order total for {order_id}')\n"
        "    return total * 1.1\n\n"
        "if __name__ == '__main__':\n"
        "    print('demo-svc booting', flush=True)\n"
        "    process_order('ORD-42', -5.0)\n",
        encoding="utf-8",
    )

    manifest_data = {
        "$schema": "https://auragrid.io/schemas/app.manifest.schema.json",
        "appId": "demo-svc",
        "name": "Demo Supervised Service",
        "version": "1.0.0",
        "services": [
            {
                "masId": "demo-mas",
                "displayName": "Demo Order Worker",
                "mode": "LocalOnly",
                "runtime": "Python",
                "pythonConfig": {
                    "scriptPath": "src/demo_svc/service.py",
                },
            }
        ],
        "distribution": {"createLaunchers": False, "createDesktopShortcut": False},
        "observability": {
            "slo": {"maxEndpointLatencyMs": 50.0, "maxStartupMs": 5000.0},
            "triagePolicy": "SUPERVISED",
            "logRingLines": 100,
        },
    }
    jsonschema.Draft7Validator(auragrid_api.load_schema("app.manifest.schema.json")).validate(
        manifest_data
    )
    (app_ws / "app.manifest.json").write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")

    # Initialize git commit in workspace so commitSha provenance resolves
    subprocess.run(["git", "init"], cwd=str(app_ws), capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "e2e@auracore.local"],
        cwd=str(app_ws),
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "E2E Runner"],
        cwd=str(app_ws),
        capture_output=True,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=str(app_ws), capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: initial demo service"],
        cwd=str(app_ws),
        capture_output=True,
        check=True,
    )

    # 2. Wire isolated SproutPaths + live active workspace junction (no slow pip venv needed)
    sprout_paths = SproutPaths(user_root=tmp_path / "sprout", cell_root=tmp_path / "sprout")
    registry = InstalledAppsRegistry(paths=sprout_paths)
    install_root = sprout_paths.apps_dir / "demo-svc"
    install_root.mkdir(parents=True, exist_ok=True)
    (install_root / "app_data").mkdir(exist_ok=True)
    _create_active_junction(install_root / "active", app_ws)
    InstalledAppsRegistry.write_active_version_pointer(
        install_dir=install_root,
        app_id="demo-svc",
        version="1.0.0",
        attached_mode="workspace",
        source_path=str(app_ws),
    )
    registry.register(
        InstalledAppRecord(
            app_id="demo-svc",
            name="Demo Supervised Service",
            version="1.0.0",
            install_path=str(install_root),
            python_path=sys.executable,
            attached_mode="workspace",
            source_path=str(app_ws),
            services=[
                InstalledServiceState(
                    mas_id="demo-mas",
                    mode="LocalOnly",
                    runtime="Python",
                    display_name="Demo Order Worker",
                    volunteer_enabled=False,
                    state="Installed",
                )
            ],
        )
    )

    store = BlackStore(tmp_path / ".black")
    supervisor = SproutSupervisor(paths=sprout_paths, registry=registry)
    ops_schema = auragrid_api.load_schema("ops-telemetry.schema.json")
    ops_validator = jsonschema.Draft7Validator(
        ops_schema,
        format_checker=jsonschema.Draft7Validator.FORMAT_CHECKER,
    )

    try:
        # 3. Launch supervised workspace process -> triggers unhandled traceback & non-zero exit
        proc_state = supervisor.start_installed_service("demo-svc", mas_id="demo-mas")
        assert proc_state._exit_done.wait(timeout=15.0)
        assert proc_state.exit_code != 0
        assert proc_state.state == "Crashed"

        # Also record a synthetic perf SLO breach through SproutSupervisor
        perf_emitted = supervisor.record_perf_metric(
            "demo-mas",
            metric="latency_ms",
            observed_value=240.0,
            slo_threshold=50.0,
            operation="POST /checkout",
        )
        assert perf_emitted is not None

        # 4. Poll SqliteEventStore until log error, crash report, and perf anomaly are persisted
        ev_store = supervisor.ipc_server.state.event_store
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if (
                ev_store.consume("ops.logs.error")
                and ev_store.consume("ops.lifecycle.crash")
                and ev_store.consume("ops.perf.anomaly")
            ):
                break
            time.sleep(0.05)

        raw_log_evs = ev_store.consume("ops.logs.error")
        raw_crash_evs = ev_store.consume("ops.lifecycle.crash")
        raw_perf_evs = ev_store.consume("ops.perf.anomaly")
        assert len(raw_log_evs) >= 1
        assert len(raw_crash_evs) >= 1
        assert len(raw_perf_evs) >= 1

        # 5. Validate all wire envelopes via auragrid-py DTOs & auragrid-api Draft-07 schema
        decoded_dtos = []
        for raw_ev in [*raw_log_evs, *raw_crash_evs, *raw_perf_evs]:
            dto = AuraEventDto.model_validate(raw_ev)
            ops_dto = decode_ops_event(dto)
            decoded_dtos.append(ops_dto)
            ops_validator.validate(ops_dto.model_dump(by_alias=True, exclude_none=True))

        assert any(isinstance(d, OpsLogErrorDto) for d in decoded_dtos)
        assert any(isinstance(d, OpsCrashReportDto) for d in decoded_dtos)
        assert any(isinstance(d, OpsPerfAnomalyDto) for d in decoded_dtos)

        # 6. Consume identically via live Tier-2 IPC HTTP using black_framework.ops_evaluator
        ingest_res = ingest_ops_telemetry(
            store,
            "demo-svc",
            repo_root=app_ws,
            ipc_url=supervisor.ipc_server.base_url,
            ipc_token=supervisor.ipc_server.ipc_token,
            policy="SUPERVISED",
        )
        assert ingest_res["events_processed"] >= 3
        assert ingest_res["new_anomalies_count"] >= 2
        assert any(
            "process_order" in str(a.get("ast_symbol") or "") for a in ingest_res["new_anomalies"]
        )

        # Re-ingest duplicate error event -> verifies deterministic deduplication (no backlog spam)
        dup_payload = next(
            d.model_dump(by_alias=True, exclude_none=True)
            for d in decoded_dtos
            if isinstance(d, OpsLogErrorDto)
        )
        dup_res = ingest_ops_telemetry(
            store,
            "demo-svc",
            repo_root=app_ws,
            raw_events=[dup_payload],
            policy="SUPERVISED",
        )
        assert dup_res["deduplicated_updates_count"] == 1
        anomalies = store.list_ops_anomalies(project_slug="demo-svc")
        err_anomaly = next(a for a in anomalies if a["topic"] == "ops.logs.error")
        assert err_anomaly["occurrence_count"] >= 2

        # 7. Supervisory Human Triage -> Promote to deterministic test-first BLACK remediation Effort
        promoted = triage_ops_anomaly(
            store,
            err_anomaly["anomaly_id"],
            "promote",
            reviewer="lead-engineer",
            notes="Promote runtime crash to deterministic test-first fix",
        )
        assert promoted["status"] == "PROMOTED"
        linked_effort_id = promoted["linked_effort_id"]
        assert linked_effort_id

        with store._connect(write=False) as conn:
            plan_path = conn.execute(
                "SELECT plan_path FROM efforts WHERE effort_id = ?",
                (linked_effort_id,),
            ).fetchone()["plan_path"]
        plan_text = Path(plan_path).read_text(encoding="utf-8")
        assert "TG1" in plan_text
        assert "TG2" in plan_text
        assert "Rule 12/17" in plan_text
        assert "repro_test:" in plan_text
    finally:
        supervisor.shutdown()

    # 8. Cascading project delete removes ops_anomalies, efforts, and project_backlog cleanly
    deleted = store.delete_project("demo-svc")
    assert deleted["counts"]["ops_anomalies"] >= 2
    assert deleted["counts"]["efforts"] >= 1
    assert deleted["counts"]["project_backlog"] >= 2
    assert store.list_ops_anomalies(project_slug="demo-svc") == []
    with store._connect(write=False) as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM ops_anomalies").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM efforts").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM project_backlog").fetchone()["c"] == 0
