"""Live loopback conformance tests for BLACK CI/CD suite & piecemeal integrations."""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework.cicd import (
    create_effort_from_issues,
    expire_pending_triages,
    ingest_ci_failure,
    post_effort_update,
    resolve_ci_triage,
)
from black_framework.cli import main
from black_framework.feedback import run_retrospective
from black_framework.integrations import (
    build_ci_provider,
    build_issue_provider,
    build_scm_provider,
    resolve_project_integrations,
)
from black_framework.store import BlackStore


class _FakeRemoteState:
    def __init__(self) -> None:
        self.created_issues: list[dict] = []
        self.comments: list[dict] = []
        self.next_issue_id = 500


def _start_mock_remote_server(state: _FakeRemoteState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, code: int, payload: object) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, code: int, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/repos/acme/app/issues/42":
                self._send_json(
                    200,
                    {
                        "number": 42,
                        "title": "Fix race condition in cache",
                        "body": "Concurrent readers see stale key.",
                        "html_url": "https://example.test/acme/app/issues/42",
                        "state": "open",
                        "labels": [{"name": "bug"}],
                    },
                )
                return
            if self.path == "/repos/acme/app/actions/runs/9001":
                self._send_json(
                    200,
                    {
                        "id": 9001,
                        "status": "completed",
                        "conclusion": "failure",
                        "head_branch": "main",
                        "head_sha": "deadbeef1234",
                        "html_url": "https://example.test/acme/app/actions/runs/9001",
                    },
                )
                return
            if self.path == "/repos/acme/app/actions/runs/9001/logs":
                self._send_text(
                    200,
                    "src/cache.py:18:1: F401 'os' imported but unused\n"
                    "FAILED tests/test_cache.py::test_concurrent_read\n",
                )
                return
            if self.path == "/repos/acme/app/actions/runs/9002":
                self._send_json(
                    200,
                    {
                        "id": 9002,
                        "status": "completed",
                        "conclusion": "failure",
                        "head_branch": "feature/other",
                        "head_sha": "cafebabe9999",
                        "html_url": "https://example.test/acme/app/actions/runs/9002",
                    },
                )
                return
            if self.path == "/repos/acme/app/actions/runs/9002/logs":
                self._send_text(200, "FAILED tests/test_auth.py::test_token_expiry\n")
                return
            if self.path == "/job/app-ci/77/api/json":
                self._send_json(
                    200,
                    {
                        "id": "77",
                        "building": False,
                        "result": "FAILURE",
                        "url": "https://ci.example.test/job/app-ci/77",
                        "actions": [
                            {
                                "lastBuiltRevision": {
                                    "SHA1": "abc123",
                                    "branch": [{"name": "refs/remotes/origin/main"}],
                                }
                            }
                        ],
                    },
                )
                return
            if self.path == "/job/app-ci/77/consoleText":
                self._send_text(
                    200,
                    "Core/Worker.cs(22,5): error CS0103: The name 'MissingSym' does not exist\n",
                )
                return
            if self.path == "/issues/301.json":
                self._send_json(
                    200,
                    {
                        "issue": {
                            "id": 301,
                            "subject": "Redmine ticket 301",
                            "description": "Handle empty payload",
                            "status": {"name": "New"},
                        }
                    },
                )
                return
            self._send_json(404, {"error": f"Unhandled GET {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw)

            if self.path == "/repos/acme/app/issues":
                num = state.next_issue_id
                state.next_issue_id += 1
                rec = {
                    "number": num,
                    "title": payload["title"],
                    "body": payload["body"],
                    "html_url": f"https://example.test/acme/app/issues/{num}",
                    "state": "open",
                }
                state.created_issues.append(rec)
                self._send_json(201, rec)
                return

            if self.path.endswith("/comments"):
                state.comments.append({"path": self.path, "body": payload.get("body", "")})
                self._send_json(201, {"id": len(state.comments)})
                return

            if self.path == "/issues.json":
                num = state.next_issue_id
                state.next_issue_id += 1
                iss = payload["issue"]
                rec = {
                    "issue": {
                        "id": num,
                        "subject": iss["subject"],
                        "description": iss["description"],
                    }
                }
                state.created_issues.append(rec["issue"])
                self._send_json(201, rec)
                return

            self._send_json(404, {"error": f"Unhandled POST {self.path}"})

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}"


def test_suite_and_piecemeal_config_resolution() -> None:
    """Verify aggregate suite expansion and mixed piecemeal provider instantiation."""
    gh = resolve_project_integrations({"suite": "github", "repo": "acme/app"})
    assert gh["scm"]["provider"] == "github"
    assert gh["ci"]["provider"] == "github_actions"
    assert gh["issues"]["provider"] == "github_issues"

    atl = resolve_project_integrations({"suite": "atlassian", "repo": "acme/app"})
    assert atl["scm"]["provider"] == "bitbucket"
    assert atl["ci"]["provider"] == "bitbucket_pipelines"
    assert atl["issues"]["provider"] == "jira"

    mixed = {
        "scm": {"provider": "github", "repo": "acme/app"},
        "ci": {"provider": "jenkins", "base_url": "https://ci.example", "job": "app-ci"},
        "issues": {
            "provider": "redmine",
            "base_url": "https://issues.example",
            "project_key": "app",
        },
    }
    assert build_scm_provider(mixed).provider_name == "github"
    assert build_ci_provider(mixed).provider_name == "jenkins"
    assert build_issue_provider(mixed).provider_name == "redmine"


def test_effort_from_issue_ci_ingest_reopen_auto_issue_and_notify(tmp_path: Path, capsys) -> None:
    """Verify live HTTP round-trips for issue-seeded efforts, CI reopen triage, and auto-issue."""
    state = _FakeRemoteState()
    server, url = _start_mock_remote_server(state)
    bhome = tmp_path / "bhome"

    try:
        # 1. Configure project with GitHub suite pointing at live loopback server
        assert (
            main(
                [
                    "--black-home",
                    str(bhome),
                    "project",
                    "configure",
                    "--project",
                    "acme-app",
                    "--suite",
                    "github",
                    "--repo-slug",
                    "acme/app",
                    "--base-url",
                    url,
                    "--json",
                ]
            )
            == 0
        )
        capsys.readouterr()

        # 2. Entry point A: Start effort directly from remote issue #42
        eff_res = create_effort_from_issues("acme-app", ["42"], black_home=bhome)
        eid = eff_res["effort_id"]
        assert eff_res["title"] == "Fix race condition in cache"
        charter = (Path(eff_res["effort_dir"]) / "co_architect" / "charter.md").read_text(
            encoding="utf-8"
        )
        assert "Concurrent readers see stale key." in charter

        # Simulate work done and pushed at commit deadbeef1234, then effort completed
        store = BlackStore(bhome)
        store.record_turn(
            eid,
            "TG1",
            1,
            {
                "id": "er_1",
                "task_group_id": "TG1",
                "agent_profile": "domain-builder",
                "mode": "initial-build",
                "status": "COMPLETED",
                "src_files_modified": ["src/cache.py"],
                "test_files_modified": [],
                "deviations": [],
            },
            validation_result={"id": "vr_1", "passed": True},
            head_sha="deadbeef1234",
        )
        store.close_effort(eid)

        # 3. Entry point B1: CI run 9001 fails on commit deadbeef1234 -> PENDING_HUMAN triage
        triage = ingest_ci_failure("acme-app", "9001", black_home=bhome)
        assert triage["status"] == "PENDING_HUMAN"
        assert triage["matched_effort_id"] == eid
        assert triage["diagnostic_count"] == 2

        # Idempotent re-ingest returns deduplicated triage without duplicate issue/record
        triage_dup = ingest_ci_failure("acme-app", "9001", black_home=bhome)
        assert triage_dup["deduplicated"] is True
        assert triage_dup["triage_id"] == triage["triage_id"]

        # Human decides to REOPEN existing effort -> effort becomes ACTIVE in ci-remediation
        reopened = resolve_ci_triage(triage["triage_id"], "reopen", black_home=bhome)
        assert reopened["status"] == "REOPENED"
        pkt = store.build_resume_packet(eid)
        assert pkt["effort"]["status"] == "ACTIVE"
        assert pkt["effort"]["current_phase"] == "ci-remediation"
        assert (Path(eff_res["effort_dir"]) / "ci_failures" / "9001.json").is_file()

        # 4. Entry point B2: CI run 9002 fails with no matching effort -> auto-creates remote issue
        auto_res = ingest_ci_failure("acme-app", "9002", black_home=bhome)
        assert auto_res["status"] == "ISSUE_CREATED"
        assert auto_res["created_issue_id"] == "500"
        assert len(state.created_issues) == 1
        assert "test_token_expiry" in state.created_issues[0]["body"]

        # 5. Notify linked issue #42 with effort summary
        notify_res = post_effort_update(eid, black_home=bhome)
        assert notify_res["commented_issues"] == ["42"]
        assert len(state.comments) == 1

        # 6. Verify mixed piecemeal providers (Jenkins CI + Redmine issues) + expiry auto-issue
        store.configure_project(
            "mixed-app",
            integrations={
                "scm": {"provider": "github", "repo": "acme/app", "base_url": url},
                "ci": {"provider": "jenkins", "base_url": url, "job": "app-ci"},
                "issues": {"provider": "redmine", "base_url": url, "project_key": "mixed"},
            },
        )
        redmine_eff = create_effort_from_issues("mixed-app", ["301"], black_home=bhome)
        m_eid = redmine_eff["effort_id"]
        store.link_effort_artifact(m_eid, "commit", "abc123")
        store.close_effort(m_eid)

        jenkins_triage = ingest_ci_failure("mixed-app", "77", black_home=bhome)
        assert jenkins_triage["status"] == "PENDING_HUMAN"
        assert jenkins_triage["diagnostic_count"] == 1

        # Simulate stale PENDING_HUMAN triage expiring -> auto-creates Redmine issue #501
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        with store._connect(write=True) as conn:
            conn.execute(
                "UPDATE ci_triage SET created_at = ? WHERE triage_id = ?",
                (old_ts, jenkins_triage["triage_id"]),
            )
        expired = expire_pending_triages(max_age_hours=24.0, black_home=bhome)
        assert len(expired) == 1
        assert expired[0]["status"] == "ISSUE_CREATED"
        assert expired[0]["created_issue_id"] == "501"

        # 7. Retro mines remote CI escapes automatically
        retro = run_retrospective(black_home=bhome)
        assert any(p["category"] == "remote-ci-escape" for p in retro["proposals"])
    finally:
        server.shutdown()
        server.server_close()
