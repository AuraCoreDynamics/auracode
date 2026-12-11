"""Tests for AuraCode Issue-Curator MAS, AuraSprout sync, aggregation, and DAG sweep."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from black_framework.integrations import GitHubProvider, RemoteIssue
from black_framework.planner import compute_plan_waves
from black_framework.store import BlackStore, _parse_plan_task_groups

from auracode.curator.aggregator import aggregate_issues_to_efforts, run_cross_effort_sweep
from auracode.curator.config import (
    AUTO_EFFORT_MARKER,
    AUTO_EFFORT_PREFIX,
    CuratorConfig,
    MonitoredAppConfig,
    load_curator_config,
    resolve_curator_storage_root,
    save_curator_config,
)
from auracode.curator.discovery import sync_with_aurasprout
from auracode.curator.mas import run_curator_cycle
from auracode.curator.poller import poll_all_apps
from auracode.curator.store import CuratorStore


class _FakeIssueProvider:
    def __init__(self, issues: list[RemoteIssue]) -> None:
        self._issues = issues

    @property
    def provider_name(self) -> str:
        return "github"

    def list_issues(
        self, state: str = "open", since: str | None = None, limit: int = 50
    ) -> list[RemoteIssue]:
        return self._issues[:limit]


def test_app_manifest_declares_issue_curator_mas() -> None:
    manifest_path = Path(__file__).resolve().parents[1] / "app.manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    services = {s["masId"]: s for s in data.get("services", [])}
    assert "auracode-issue-curator" in services
    svc = services["auracode-issue-curator"]
    assert svc["mode"] == "CellSingleton"
    assert svc["runtime"] == "Python"
    assert "auracode.curator.mas" in svc["pythonConfig"]["arguments"]


def test_aurasprout_ipc_app_base_path_and_cell_apps(tmp_path: Path) -> None:
    aurasprout_src = Path(__file__).resolve().parents[2] / "aurasprout" / "src"
    if not aurasprout_src.is_dir():
        pytest.skip("aurasprout sibling repo not present")
    sys.path.insert(0, str(aurasprout_src))
    from aurasprout.contracts.paths import SproutPaths
    from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
    from aurasprout.ipc.server import IpcBridgeServer, IpcBridgeState

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "sprout_user")
    paths.ensure_cell_layout()
    reg = InstalledAppsRegistry(paths=paths)
    reg.register(
        InstalledAppRecord(
            app_id="demo-grid-app",
            name="Demo Grid App",
            version="1.2.0",
            install_path=str(tmp_path / "install"),
            repository_url="https://github.com/AuraCoreDynamics/demo-grid-app.git",
        )
    )

    bridge = IpcBridgeServer(paths=paths, ipc_token="test-token")
    bridge.start()
    try:
        ipc_url = bridge.base_url
        res = resolve_curator_storage_root(
            app_id="auracode", ipc_url=ipc_url, ipc_token="test-token"
        )
        assert res.source == "auragrid-ipc"
        assert res.grid_base_path == paths.cell_root
        assert res.app_base_path == paths.app_data_dir("auracode")
        assert res.app_base_path.is_dir()

        c_store = CuratorStore(res.app_base_path)
        cfg = load_curator_config(res.app_base_path)
        sync_res = sync_with_aurasprout(
            c_store,
            cfg,
            res.app_base_path,
            ipc_url=ipc_url,
            ipc_token="test-token",
            aurasprout_root=paths.user_root,
        )
        assert sync_res["apps_discovered"] == 1
        assert sync_res["deployed_count"] == 1
        assert "demo-grid-app" in cfg.apps
        assert cfg.apps["demo-grid-app"].repo_slug == "AuraCoreDynamics/demo-grid-app"
    finally:
        bridge.stop()


def test_poll_aggregate_vision_update_and_cross_effort_sweep(tmp_path: Path) -> None:
    storage_root = tmp_path / "curator_data"
    black_home = tmp_path / "black_home"
    c_store = CuratorStore(storage_root)
    b_store = BlackStore(black_home)

    cfg = CuratorConfig(
        apps={
            "demo-app": MonitoredAppConfig(
                app_id="demo-app",
                project_slug="demo-app",
                repo_slug="org/demo-app",
                provider="github",
                aurarouter_route="issue-aggregation",
                aurarouter_role="architect",
            )
        }
    )
    save_curator_config(storage_root, cfg)

    # 1. Poll two issues in different areas first, verify stored as bugs and aggregated into gated auto- efforts
    issues_batch_1 = [
        RemoteIssue(
            issue_id="101",
            title="Auth token refresh race condition",
            description="Token refresh fails under concurrent requests",
            url="https://github.com/org/demo-app/issues/101",
            labels=["bug", "auth"],
        ),
        RemoteIssue(
            issue_id="102",
            title="Storage cache eviction leak",
            description="Cache entries are never evicted from storage",
            url="https://github.com/org/demo-app/issues/102",
            labels=["bug", "storage"],
        ),
    ]
    poll_res = poll_all_apps(
        cfg, c_store, b_store, providers_by_app={"demo-app": _FakeIssueProvider(issues_batch_1)}
    )
    assert poll_res["issues_pulled"] == 2
    assert poll_res["bugs_created"] == 2

    backlog = b_store.list_backlog_items("demo-app")
    assert len(backlog) == 2
    assert all(item["category"] == "bug" for item in backlog)

    def _router_classify(route: str, role: str, prompt: str) -> dict[str, Any] | None:
        if "Update the effort vision" in prompt:
            return {"vision_summary": "Updated vision from AuraRouter route."}
        if "Auth token" in prompt:
            return {"code_area": "auth", "functional_area": "session-auth"}
        if "Storage cache" in prompt:
            return {"code_area": "storage", "functional_area": "cache-storage"}
        return None

    agg1 = aggregate_issues_to_efforts(cfg, c_store, b_store, router_fn=_router_classify)
    assert agg1["issues_aggregated"] == 2
    assert agg1["efforts_created"] == 2

    efforts = b_store.list_efforts(project_slug="demo-app")
    assert len(efforts) == 2
    for eff in efforts:
        assert eff["effort_id"].startswith(AUTO_EFFORT_PREFIX)
        assert eff["current_wave"] == 0
        eff_detail = b_store.get_effort(eff["effort_id"])
        assert eff_detail is not None
        eff_dir = Path(eff_detail["effort"]["effort_dir"])
        assert AUTO_EFFORT_MARKER in (eff_dir / "plan.md").read_text(encoding="utf-8")
        assert "Updated vision from AuraRouter route." in (eff_dir / "vision.md").read_text(
            encoding="utf-8"
        )
        assert any(
            (g.get("phase_or_wave") or g.get("phase")) == "execution"
            and g.get("status") == "PENDING"
            for g in eff["gates"]
        )

    # 2. Pull a 3rd issue in 'auth' -> should aggregate into the existing auth effort and update its vision
    issues_batch_2 = [
        RemoteIssue(
            issue_id="103",
            title="Auth session expiry off by one",
            description="Auth token expires 1s early",
            url="https://github.com/org/demo-app/issues/103",
            labels=["bug", "auth"],
        )
    ]
    poll_all_apps(
        cfg, c_store, b_store, providers_by_app={"demo-app": _FakeIssueProvider(issues_batch_2)}
    )
    agg2 = aggregate_issues_to_efforts(cfg, c_store, b_store, router_fn=_router_classify)
    assert agg2["efforts_created"] == 0
    assert agg2["efforts_updated"] == 1

    # 3. Cross-effort sweep: AuraRouter recommends merging auth + storage efforts into a single DAG
    def _router_merge(route: str, role: str, prompt: str) -> dict[str, Any] | None:
        if "Decide if these two non-executed efforts should merge" in prompt:
            return {"merge": True}
        if "Update the effort vision" in prompt:
            return {"vision_summary": "Consolidated cross-effort vision."}
        return None

    sweep = run_cross_effort_sweep(cfg, c_store, b_store, router_fn=_router_merge)
    assert sweep["efforts_merged"] == 1
    assert len(sweep["merge_groups"]) == 1

    primary_id = sweep["merge_groups"][0]["primary_effort_id"]
    primary_eff = b_store.get_effort(primary_id)
    assert primary_eff is not None
    plan_path = Path(primary_eff["effort"]["effort_dir"]) / "plan.md"
    plan_text = plan_path.read_text(encoding="utf-8")
    tgs = _parse_plan_task_groups(plan_text)
    assert len(tgs) >= 2
    dag_info = compute_plan_waves(plan_path)
    assert len(dag_info.get("waves", [])) >= 1
    primary_gates = b_store.list_phase_gates(primary_id)
    assert any(
        (g.get("phase_or_wave") or g.get("phase")) == "execution"
        and g.get("status") == "PENDING"
        for g in primary_gates
    )

    superseded_id = sweep["merge_groups"][0]["merged_effort_ids"][0]
    assert b_store.get_effort(superseded_id)["status"] == "MERGED"


def test_github_provider_list_issues_filters_pull_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_payload = [
        {"number": 10, "title": "Real bug", "body": "oops", "state": "open", "labels": []},
        {
            "number": 11,
            "title": "PR masquerading as issue",
            "body": "pr",
            "state": "open",
            "labels": [],
            "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/11"},
        },
    ]
    monkeypatch.setattr(
        "black_framework.integrations._request_json",
        lambda *args, **kwargs: sample_payload,
    )
    prov = GitHubProvider({"repo": "org/repo"})
    issues = prov.list_issues()
    assert len(issues) == 1
    assert issues[0].issue_id == "10"


def test_run_curator_cycle_end_to_end(tmp_path: Path) -> None:
    storage_root = tmp_path / "curator_data"
    black_home = tmp_path / "black_home"
    sprout_root = tmp_path / "sprout"
    (sprout_root / "catalog").mkdir(parents=True, exist_ok=True)
    (sprout_root / "catalog" / "catalog.json").write_text(
        json.dumps(
            {
                "apps": {
                    "sample-app": {
                        "appId": "sample-app",
                        "displayName": "Sample App",
                        "latestVersion": "0.1.0",
                        "repositoryUrl": "https://github.com/org/sample-app.git",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    res = run_curator_cycle(
        storage_root=storage_root,
        black_home=black_home,
        aurasprout_root=sprout_root,
        providers_by_app={
            "sample-app": _FakeIssueProvider(
                [RemoteIssue(issue_id="1", title="Crash on startup", description="boom")]
            )
        },
    )
    assert res["sync"]["apps_discovered"] == 1
    assert res["sync"]["deployable_count"] == 1
    assert res["poll"]["issues_pulled"] == 1
    assert res["poll"]["bugs_created"] == 1
    assert res["aggregate"]["efforts_created"] == 1
