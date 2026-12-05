"""Tests for Wave 3 (W3A) Ops Runtime Evaluator & Wave 4 (W3B) Supervisory Oversight Workbench."""

from __future__ import annotations

import ast
import base64
import http.server
import json
import sqlite3
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from auracode.cli import main as auracode_cli_main
from black_framework.cli import main as black_cli_main
from black_framework.graph import extract_repo_graph
from black_framework.ops_evaluator import ingest_ops_telemetry, triage_ops_anomaly
from black_framework.parity import extract_doc_catalog
from black_framework.store import BlackStore
from black_framework.ui import OPENAPI_SPEC, generate_graph_html, start_ui_server_background


def _encode_b64_payload(payload: dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _build_sample_repo(repo_dir: Path) -> Path:
    src_dir = repo_dir / "src" / "demo_svc"
    src_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo-svc"\nversion = "1.0.0"\n\n[project.scripts]\ndemo-svc = "demo_svc.worker:main"\n',
        encoding="utf-8",
    )
    (src_dir / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (src_dir / "worker.py").write_text(
        "class OrderProcessor:\n"
        "    def process_batch(self, items: list[int]) -> int:\n"
        "        return sum(items)\n\n"
        "def run_pipeline(vals: list[int]) -> int:\n"
        "    proc = OrderProcessor()\n"
        "    return proc.process_batch(vals)\n",
        encoding="utf-8",
    )
    return repo_dir


def _sample_ops_events() -> list[dict[str, Any]]:
    return [
        {
            "topic": "ops.logs.error",
            "timestamp": "2026-11-24T20:00:00Z",
            "provenance": {
                "appId": "demo-svc",
                "masId": "demo-mas-1",
                "version": "1.0.0",
                "commitSha": "abcdef1234567890",
                "mvenvDigest": "sha256:9988776655443322",
                "nodeId": "node-alpha",
                "runtimeTier": "aurasprout",
            },
            "logger": "demo_svc.worker",
            "level": "ERROR",
            "message": "ZeroDivisionError while normalizing batch weights",
            "exceptionType": "ZeroDivisionError",
            "stackTrace": 'File "src/demo_svc/worker.py", line 3, in process_batch',
            "frames": [
                {
                    "file": "src/demo_svc/worker.py",
                    "line": 3,
                    "function": "process_batch",
                    "symbol": "OrderProcessor.process_batch",
                }
            ],
            "logTail": ["Starting batch", "ZeroDivisionError"],
            "fingerprint": "fp:0123456789abcdef",
        },
        {
            "topic": "ops.lifecycle.crash",
            "timestamp": "2026-11-24T20:01:00Z",
            "provenance": {
                "appId": "demo-svc",
                "masId": "demo-mas-1",
                "version": "1.0.0",
                "commitSha": "abcdef1234567890",
                "mvenvDigest": "sha256:9988776655443322",
                "nodeId": "node-grid-1",
                "runtimeTier": "auragrid",
            },
            "exitCode": 137,
            "signal": "SIGKILL",
            "restartCount": 2,
            "uptimeSeconds": 44.5,
            "stderrTail": [
                '  File "src/demo_svc/worker.py", line 7, in run_pipeline',
                "MemoryError: OOM killed",
            ],
            "fingerprint": "fp:fedcba9876543210",
        },
        {
            "topic": "ops.perf.anomaly",
            "timestamp": "2026-11-24T20:02:00Z",
            "provenance": {
                "appId": "demo-svc",
                "masId": "demo-mas-1",
                "version": "1.0.0",
                "commitSha": "abcdef1234567890",
                "mvenvDigest": "sha256:9988776655443322",
                "nodeId": "node-alpha",
                "runtimeTier": "aurasprout",
            },
            "metric": "latency_ms",
            "observedValue": 1850.0,
            "sloThreshold": 250.0,
            "operation": "OrderProcessor.process_batch",
            "fingerprint": "fp:1122334455667788",
        },
    ]


def test_ops_evaluator_is_pure_stdlib() -> None:
    """Verify src/black_framework/ops_evaluator.py has zero third-party top-level imports."""
    ops_file = Path(__file__).resolve().parents[2] / "src" / "black_framework" / "ops_evaluator.py"
    tree = ast.parse(ops_file.read_text(encoding="utf-8"))
    allowed_roots = set(sys.stdlib_module_names) | {"black_framework", "__future__"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] in allowed_roots


def test_ops_ingest_from_ipc_server_deduplication_and_promote(tmp_path: Path) -> None:
    """Verify Tier-2 IPC ingestion, marker advancement, AST mapping, deduplication, and promote."""
    repo_dir = _build_sample_repo(tmp_path / "repo")
    store = BlackStore(tmp_path / "black_home")
    events_by_topic: dict[str, list[dict[str, Any]]] = {}
    markers_state: dict[tuple[str, str], int] = {}

    for idx, ev in enumerate(_sample_ops_events(), start=1):
        t = ev["topic"]
        events_by_topic.setdefault(t, []).append(
            {
                "eventId": f"ev_{idx}",
                "topicId": t,
                "sequenceNumber": 1,
                "timestamp": ev["timestamp"],
                "sourceNodeId": "node-local",
                "payload": _encode_b64_payload(ev),
            }
        )

    class MockTier2IpcHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            assert self.headers.get("Authorization") == "Bearer test-ipc-token"
            parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/")]
            if len(parts) == 5 and parts[:3] == ["cell", "events", "markers"]:
                consumer, topic = parts[3], parts[4]
                seq = markers_state.get((consumer, topic))
                body = json.dumps({"topicId": topic, "consumerId": consumer, "sequenceNumber": seq})
            elif len(parts) == 3 and parts[:2] == ["cell", "events"]:
                topic = parts[2]
                qs = urllib.parse.parse_qs(parsed.query)
                after = int(qs.get("after", ["0"])[0])
                items = [
                    e for e in events_by_topic.get(topic, []) if int(e["sequenceNumber"]) > after
                ]
                body = json.dumps(items)
            else:
                self.send_error(404)
                return
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/")]
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if len(parts) == 5 and parts[:3] == ["cell", "events", "markers"]:
                markers_state[(parts[3], parts[4])] = int(payload["sequenceNumber"])
            raw = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            return

    ipc_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockTier2IpcHandler)
    ipc_thread = threading.Thread(target=ipc_server.serve_forever, daemon=True)
    ipc_thread.start()
    ipc_url = f"http://127.0.0.1:{ipc_server.server_port}"

    try:
        res1 = ingest_ops_telemetry(
            store,
            "demo-svc",
            repo_root=repo_dir,
            ipc_url=ipc_url,
            ipc_token="test-ipc-token",
            policy="SUPERVISED",
        )
        assert res1["events_processed"] == 3
        assert res1["new_anomalies_count"] == 3
        assert markers_state[("auracode-ops", "ops.logs.error")] == 1
        assert markers_state[("auracode-ops", "ops.lifecycle.crash")] == 1
        assert markers_state[("auracode-ops", "ops.perf.anomaly")] == 1

        # Add a second occurrence of fp:0123456789abcdef with sequenceNumber=2
        dup_ev = _sample_ops_events()[0]
        events_by_topic["ops.logs.error"].append(
            {
                "eventId": "ev_dup",
                "topicId": "ops.logs.error",
                "sequenceNumber": 2,
                "timestamp": "2026-11-24T20:05:00Z",
                "sourceNodeId": "node-local",
                "payload": _encode_b64_payload(dup_ev),
            }
        )
        res2 = ingest_ops_telemetry(
            store,
            "demo-svc",
            repo_root=repo_dir,
            ipc_url=ipc_url,
            ipc_token="test-ipc-token",
            policy="SUPERVISED",
        )
        assert res2["events_processed"] == 1
        assert res2["new_anomalies_count"] == 0
        assert res2["deduplicated_updates_count"] == 1
        assert markers_state[("auracode-ops", "ops.logs.error")] == 2
    finally:
        ipc_server.shutdown()

    anomalies = store.list_ops_anomalies(project_slug="demo-svc")
    assert len(anomalies) == 3
    err_anom = next(a for a in anomalies if a["fingerprint"] == "fp:0123456789abcdef")
    assert err_anom["occurrence_count"] == 2
    assert "OrderProcessor.process_batch" in err_anom["ast_symbol"]
    assert err_anom["status"] == "PENDING_HUMAN"

    # Backlog has exactly 3 items (no duplicate ticket created on second occurrence!)
    backlog = store.list_backlog_items("demo-svc")
    assert len(backlog) == 3

    # Promote anomaly -> spawns deterministic test-first Effort with TG1 + TG2 + delivery gate
    promoted = triage_ops_anomaly(store, err_anom["anomaly_id"], "promote", reviewer="lead-arch")
    assert promoted["status"] == "PROMOTED"
    eff_id = promoted["linked_effort_id"]
    assert eff_id is not None
    pkt = store.build_resume_packet(eff_id)
    tg_ids = [t["tg_id"] for t in pkt["task_groups"]]
    assert tg_ids == ["TG1", "TG2"]
    assert pkt["task_groups"][0]["profile"] == "test-hardener"
    assert len(pkt["pending_gates"]) >= 1


def test_ops_ingest_from_sprout_sqlite_and_bounded_autonomous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `.sprout/events/events.sqlite` fallback and BOUNDED_AUTONOMOUS auto-effort creation."""
    repo_dir = _build_sample_repo(tmp_path / "auto_repo")
    black_home = tmp_path / "black_auto"
    db_path = tmp_path / ".sprout" / "events" / "events.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = TRUNCATE;")
        conn.executescript(
            """
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                topic_id TEXT NOT NULL,
                sequence_number INTEGER NOT NULL,
                timestamp TEXT NOT NULL,
                source_node_id TEXT NOT NULL,
                event_type TEXT,
                payload_b64 TEXT NOT NULL,
                UNIQUE(topic_id, sequence_number)
            );
            CREATE TABLE markers (
                consumer_id TEXT NOT NULL,
                topic_id TEXT NOT NULL,
                sequence_number INTEGER NOT NULL,
                updated_at_utc TEXT NOT NULL,
                custom_state TEXT,
                PRIMARY KEY (consumer_id, topic_id)
            );
            """
        )
        crash_ev = _sample_ops_events()[1]
        conn.execute(
            """
            INSERT INTO events (event_id, topic_id, sequence_number, timestamp, source_node_id, event_type, payload_b64)
            VALUES ('e1', 'ops.lifecycle.crash', 1, '2026-11-24T20:01:00Z', 'node-1', 'crash', ?)
            """,
            (_encode_b64_payload(crash_ev),),
        )
        conn.commit()
    finally:
        conn.close()

    code = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "ops-ingest",
            "--project",
            "auto-proj",
            "--repo",
            str(repo_dir),
            "--sprout-db",
            str(db_path),
            "--policy",
            "BOUNDED_AUTONOMOUS",
            "--json",
        ]
    )
    assert code == 0
    ingest_out = json.loads(capsys.readouterr().out)
    assert ingest_out["new_anomalies_count"] == 1
    assert len(ingest_out["spawned_efforts"]) == 1

    code_list = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "ops-anomalies",
            "--project",
            "auto-proj",
            "--status",
            "AUTO_REMEDIATING",
            "--json",
        ]
    )
    assert code_list == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["count"] == 1
    anom_id = list_out["anomalies"][0]["anomaly_id"]

    code_res = black_cli_main(
        [
            "--black-home",
            str(black_home),
            "ops-triage",
            "--anomaly",
            anom_id,
            "--decision",
            "resolve",
            "--json",
        ]
    )
    assert code_res == 0
    triage_out = json.loads(capsys.readouterr().out)
    assert triage_out["status"] == "RESOLVED"


def test_parity_supports_custom_project_script_names(tmp_path: Path) -> None:
    """Verify parity.py recognizes `[project.scripts]` CLI names in sibling SKILL.md files."""
    repo_dir = _build_sample_repo(tmp_path / "sibling_proj")
    skill_dir = repo_dir / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "# Demo Skill\n\nRun `demo-svc start --json` and `demo-svc status --json`.\n",
        encoding="utf-8",
    )
    doc_cat = extract_doc_catalog(repo_dir, ["start", "status"])
    assert doc_cat["skill_command_coverage"]["start"] == ["skills/demo-skill/SKILL.md"]
    assert doc_cat["skill_command_coverage"]["status"] == ["skills/demo-skill/SKILL.md"]


def test_unified_workbench_html_openapi_and_ops_endpoints(tmp_path: Path) -> None:
    """Verify W3B branding, default cluster mode, #btn-spaghetti-mode, #nav-tab-ops, and REST API."""
    repo_dir = _build_sample_repo(tmp_path / "ui_repo")
    store = BlackStore(tmp_path / "ui_black_home")
    store.configure_project("ui-proj", repos=[str(repo_dir)])
    graph = extract_repo_graph(repo_dir)

    html = generate_graph_html(graph, store=store)
    assert "AuraCode | BLACK Oversight Workbench" in html
    assert "let currentZoomMode = 'clusters';" in html
    assert 'id="btn-spaghetti-mode"' in html
    assert 'id="cluster-focus-select"' in html
    assert 'id="nav-tab-ops"' in html

    for route in (
        "/api/ops/anomalies",
        "/api/ops/ingest",
        "/api/ops/triage",
        "/api/git/preflight",
        "/api/effort/create",
        "/api/epic/create",
        "/api/epic/add-effort",
    ):
        assert route in OPENAPI_SPEC["paths"]

    assert 'id="btn-header-new-effort"' in html
    assert 'id="btn-header-new-epic"' in html
    assert 'id="modal-new-effort"' in html
    assert 'id="modal-new-epic"' in html
    assert 'id="modal-attach-effort"' in html

    # Verify auracode ui --help exposes the unified oversight workbench options
    runner = CliRunner()
    help_res = runner.invoke(auracode_cli_main, ["ui", "--help"])
    assert help_res.exit_code == 0
    assert "Oversight Workbench" in help_res.output
    assert "--desktop" in help_res.output

    server, _, base_url = start_ui_server_background(graph, store=store)
    try:
        # 1. POST /api/ops/ingest with raw events
        ingest_req = urllib.request.Request(
            f"{base_url}/api/ops/ingest",
            data=json.dumps(
                {
                    "project": "ui-proj",
                    "repo_root": str(repo_dir),
                    "events": _sample_ops_events()[:2],
                    "policy": "SUPERVISED",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(ingest_req, timeout=10) as resp:
            ing_data = json.loads(resp.read().decode("utf-8"))
        assert ing_data["new_anomalies_count"] == 2

        # 2. GET /api/ops/anomalies
        with urllib.request.urlopen(
            f"{base_url}/api/ops/anomalies?project=ui-proj", timeout=10
        ) as resp:
            anom_data = json.loads(resp.read().decode("utf-8"))
        assert anom_data["count"] == 2
        assert anom_data["summary"]["pending_human"] == 2
        first_id = anom_data["anomalies"][0]["anomaly_id"]

        # 3. POST /api/ops/triage (promote)
        triage_req = urllib.request.Request(
            f"{base_url}/api/ops/triage",
            data=json.dumps({"anomaly_id": first_id, "action": "promote"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(triage_req, timeout=10) as resp:
            tr_data = json.loads(resp.read().decode("utf-8"))
        assert tr_data["status"] == "PROMOTED"
        assert tr_data["linked_effort_id"] is not None

        # 4. GET /api/git/preflight
        q_repo = urllib.parse.quote(str(repo_dir))
        with urllib.request.urlopen(
            f"{base_url}/api/git/preflight?repo={q_repo}&no_preflight=1", timeout=10
        ) as resp:
            git_data = json.loads(resp.read().decode("utf-8"))
        assert git_data["conflict_file_count"] == 0
        assert git_data["passed"] is True

        # 5. POST /api/epic/create
        epic_req = urllib.request.Request(
            f"{base_url}/api/epic/create",
            data=json.dumps(
                {
                    "slug": "test-epic-creation",
                    "title": "Test Cross-Project Epic",
                    "lead_project_slug": "ui-proj",
                    "charter_md": "Testing epic creation API",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(epic_req, timeout=10) as resp:
            epic_data = json.loads(resp.read().decode("utf-8"))
        assert epic_data["status"] == "CREATED"
        created_epic_id = epic_data["epic"]["epic_id"]
        assert created_epic_id.startswith("epic_test-epic-creation_")

        # 6. POST /api/effort/create
        effort_req = urllib.request.Request(
            f"{base_url}/api/effort/create",
            data=json.dumps(
                {
                    "project_slug": "ui-proj",
                    "title": "New Testing Effort",
                    "phase": "co-architect",
                    "charter_text": "Test effort initialization via API",
                    "epic_id": created_epic_id,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(effort_req, timeout=10) as resp:
            effort_data = json.loads(resp.read().decode("utf-8"))
        assert effort_data["status"] == "CREATED"
        created_eff_id = effort_data["effort"]["effort_id"]

        # 7. POST /api/epic/add-effort
        attach_req = urllib.request.Request(
            f"{base_url}/api/epic/add-effort",
            data=json.dumps(
                {
                    "epic_id": created_epic_id,
                    "effort_id": created_eff_id,
                    "project_slug": "ui-proj",
                    "dependency_order": 1,
                    "sync_barrier": "sb-test-barrier",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(attach_req, timeout=10) as resp:
            attach_data = json.loads(resp.read().decode("utf-8"))
        assert attach_data["status"] == "ATTACHED"
        assert attach_data["epic_id"] == created_epic_id

        # 8. POST /api/wizard/create (Outcome-driven intake)
        wiz_app_dir = tmp_path / "wiz_app"
        wiz_req = urllib.request.Request(
            f"{base_url}/api/wizard/create",
            data=json.dumps(
                {
                    "app_name": "Daily Notes",
                    "outcome": "Keep offline searchable notes on my computer.",
                    "interface": "web",
                    "audience": "personal",
                    "privacy": "offline",
                    "packaging": "auragrid",
                    "target_dir": str(wiz_app_dir),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(wiz_req, timeout=10) as resp:
            wiz_data = json.loads(resp.read().decode("utf-8"))
        assert wiz_data["status"] == "CREATED"
        assert wiz_data["project_slug"] == "daily-notes"
        assert (wiz_app_dir / "app.manifest.json").is_file()

        # 9. GET /api/deploy/targets & POST /api/deploy/execute (package)
        q_wiz = urllib.parse.quote(str(wiz_app_dir))
        with urllib.request.urlopen(
            f"{base_url}/api/deploy/targets?repo={q_wiz}&grid_url=http://127.0.0.1:9",
            timeout=10,
        ) as resp:
            targets_data = json.loads(resp.read().decode("utf-8"))
        assert targets_data["appId"] == "daily-notes"
        assert targets_data["manifestValid"] is True

        dep_req = urllib.request.Request(
            f"{base_url}/api/deploy/execute",
            data=json.dumps(
                {
                    "target": "package",
                    "repo_root": str(wiz_app_dir),
                    "out_dir": str(tmp_path / "wiz_dist"),
                    "channel": "stable",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(dep_req, timeout=10) as resp:
            dep_data = json.loads(resp.read().decode("utf-8"))
        assert dep_data["success"] is True
        assert dep_data["appId"] == "daily-notes"
    finally:
        server.shutdown()
