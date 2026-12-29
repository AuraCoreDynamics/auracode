"""Tests for deterministic fleet introspection (engine, CLI, and MCP)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import types
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from auracode.cli import main
from auracode.engine import introspection
from auracode.engine.fleet_manager import FleetWorkspaceManager

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )


def _init_git_repo(path: Path, branch: str = "main", commit_msg: str = "init commit") -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", commit_msg)


def _make_fleet_mgr(tmp_path: Path, repo_paths: list[Path]) -> FleetWorkspaceManager:
    ws_file = tmp_path / "workspaces.json"
    ws_file.write_text(json.dumps([str(p.resolve()) for p in repo_paths]), encoding="utf-8")
    return FleetWorkspaceManager(persistence_file=ws_file)


def _collect_mcp_tools() -> dict[str, Any]:
    registered: dict[str, Any] = {}

    class FakeFastMCP:
        def __init__(self, name: str):
            self._name = name

        def tool(self):
            def decorator(fn):
                registered[fn.__name__] = fn
                return fn

            return decorator

    fake_mcp = types.ModuleType("mcp")
    fake_mcp_server = types.ModuleType("mcp.server")
    fake_mcp_server.FastMCP = FakeFastMCP  # type: ignore[attr-defined]

    saved = sys.modules.get("mcp")
    saved_srv = sys.modules.get("mcp.server")
    sys.modules["mcp"] = fake_mcp
    sys.modules["mcp.server"] = fake_mcp_server
    try:
        from auracode.mcp_server import create_mcp_server

        engine = MagicMock()
        server = create_mcp_server(engine)
        assert server is not None
    finally:
        if saved is not None:
            sys.modules["mcp"] = saved
        else:
            sys.modules.pop("mcp", None)
        if saved_srv is not None:
            sys.modules["mcp.server"] = saved_srv
        else:
            sys.modules.pop("mcp.server", None)

    return registered


# ---------------------------------------------------------------------------
# Tests: fleet_snapshot
# ---------------------------------------------------------------------------


class TestFleetSnapshot:
    def test_clean_dirty_ahead_behind_versions_and_hook(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Bare remote + repo_clean (with pyproject.toml + pre-push hook)
        remote = tmp_path / "remote.git"
        remote.mkdir()
        _git(remote, "init", "--bare", "-b", "main")

        repo_clean = tmp_path / "repo-clean"
        _init_git_repo(repo_clean, branch="main", commit_msg="feat: initial")
        (repo_clean / "pyproject.toml").write_text(
            '[project]\nname = "demo-clean"\nversion = "1.2.3"\n',
            encoding="utf-8",
        )
        _git(repo_clean, "add", "pyproject.toml")
        _git(repo_clean, "commit", "-m", "chore: add pyproject")
        _git(repo_clean, "remote", "add", "origin", str(remote))
        _git(repo_clean, "push", "-u", "origin", "main")

        # Install a pre-push hook
        hook = repo_clean / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        # Advance repo_clean by 2 commits ahead of origin/main
        for i in range(2):
            (repo_clean / f"ahead_{i}.txt").write_text(f"data {i}\n", encoding="utf-8")
            _git(repo_clean, "add", f"ahead_{i}.txt")
            _git(repo_clean, "commit", "-m", f"feat: ahead {i}")

        # 2. Clone from bare remote to create a behind repo, then advance remote via clean push
        repo_dirty = tmp_path / "repo-dirty"
        _init_git_repo(repo_dirty, branch="dev", commit_msg="feat: dev init")
        recipe_dir = repo_dirty / "recipe"
        recipe_dir.mkdir()
        (recipe_dir / "meta.yaml").write_text(
            '{% set name = "demo-recipe" %}\n'
            '{% set version = "0.5.99" %}\n'
            "package:\n"
            "  name: {{ name|lower }}\n"
            "  version: {{ version }}\n",
            encoding="utf-8",
        )
        _git(repo_dirty, "add", "recipe/meta.yaml")
        _git(repo_dirty, "commit", "-m", "chore: add recipe")

        # Create 5 dirty files to test max_dirty_files cap
        for i in range(5):
            (repo_dirty / f"dirty_{i}.txt").write_text("x\n", encoding="utf-8")

        # 3. Third repo behind its upstream
        repo_behind = tmp_path / "repo-behind"
        _git(tmp_path, "clone", str(remote), str(repo_behind))
        _git(repo_clean, "push", "origin", "main")
        _git(repo_behind, "fetch", "origin")

        mgr = _make_fleet_mgr(tmp_path, [repo_clean, repo_dirty, repo_behind])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)

        snap = introspection.fleet_snapshot(
            include_pypi=False,
            include_ci=False,
            max_dirty_files=3,
        )
        assert snap["count"] == 3
        by_name = {r["name"]: r for r in snap["repos"]}

        clean = by_name["repo-clean"]
        assert clean["exists"] is True
        assert clean["branch"] == "main"
        assert clean["dirty_count"] == 0
        assert clean["dirty_files"] == []
        assert clean["ahead"] == 0
        assert clean["behind"] == 0
        assert clean["has_pre_push_hook"] is True
        assert clean["local_version"] == "1.2.3"
        assert clean["head"]["subject"] == "feat: ahead 1"
        assert clean["pypi_version"] is None
        assert clean["last_ci"] is None

        dirty = by_name["repo-dirty"]
        assert dirty["branch"] == "dev"
        assert dirty["dirty_count"] == 5
        assert len(dirty["dirty_files"]) == 3
        assert dirty["has_pre_push_hook"] is False
        assert dirty["local_version"] == "0.5.99"

        behind = by_name["repo-behind"]
        assert behind["behind"] == 2
        assert behind["ahead"] == 0

        md = introspection.render_fleet_snapshot_markdown(snap)
        assert "| repo-clean |" in md
        assert "| repo-dirty |" in md
        assert "| repo-behind |" in md
        assert "1.2.3" in md
        assert "0.5.99" in md

    def test_pypi_and_gh_offline_and_404_fallbacks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_a = tmp_path / "pkg-404"
        repo_b = tmp_path / "pkg-offline"
        _init_git_repo(repo_a)
        _init_git_repo(repo_b)
        (repo_a / "pyproject.toml").write_text(
            '[project]\nname = "pkg-404"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (repo_b / "pyproject.toml").write_text(
            '[project]\nname = "pkg-offline"\nversion = "0.2.0"\n', encoding="utf-8"
        )

        mgr = _make_fleet_mgr(tmp_path, [repo_a, repo_b])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)
        monkeypatch.setattr(introspection.shutil, "which", lambda cmd: None)

        def fake_urlopen(req, timeout=4):
            if "pkg-404" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            raise urllib.error.URLError("network down")

        with patch.object(introspection.urllib.request, "urlopen", side_effect=fake_urlopen):
            snap = introspection.fleet_snapshot(include_pypi=True, include_ci=True)

        by_name = {r["name"]: r for r in snap["repos"]}
        assert by_name["pkg-404"]["pypi_version"] == "unpublished"
        assert by_name["pkg-offline"]["pypi_version"] == "offline"
        assert by_name["pkg-404"]["last_ci"]["status"] == "unavailable"

    def test_filter_by_name_and_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        r1 = tmp_path / "alpha"
        r2 = tmp_path / "beta"
        _init_git_repo(r1)
        _init_git_repo(r2)
        mgr = _make_fleet_mgr(tmp_path, [r1, r2])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)

        snap_name = introspection.fleet_snapshot(
            repos=["alpha"], include_pypi=False, include_ci=False
        )
        assert [r["name"] for r in snap_name["repos"]] == ["alpha"]

        snap_path = introspection.fleet_snapshot(
            repos=[str(r2)], include_pypi=False, include_ci=False
        )
        assert [r["name"] for r in snap_path["repos"]] == ["beta"]

    def test_gh_timeout_degrades_to_offline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "gh-timeout"
        _init_git_repo(repo)
        mgr = _make_fleet_mgr(tmp_path, [repo])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)
        monkeypatch.setattr(introspection.shutil, "which", lambda cmd: "gh")

        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "gh":
                raise subprocess.TimeoutExpired(cmd, timeout=5)
            return real_run(cmd, *args, **kwargs)

        with patch.object(introspection.subprocess, "run", side_effect=fake_run):
            snap = introspection.fleet_snapshot(include_pypi=False, include_ci=True)

        assert snap["repos"][0]["last_ci"]["status"] == "offline"


# ---------------------------------------------------------------------------
# Tests: fetch_ci_failed_logs
# ---------------------------------------------------------------------------


class TestFetchCiFailedLogs:
    def test_redacts_secrets_and_truncates_tail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "my-repo"
        repo.mkdir()
        monkeypatch.setattr(introspection.shutil, "which", lambda cmd: "gh")

        fake_runs = json.dumps(
            [
                {
                    "databaseId": 987654,
                    "workflowName": "CI Tests",
                    "headBranch": "main",
                    "createdAt": "2026-12-28T00:00:00Z",
                }
            ]
        )
        raw_lines = [f"line {i}" for i in range(100)]
        raw_lines[-2] = "Authorization: Bearer super_secret_bearer_token_12345"
        raw_lines[-1] = "api_key=sk-test1234567890abcdef"
        fake_log = "\n".join(raw_lines)

        def fake_run(cmd, *args, **kwargs):
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_runs, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_log, stderr="")

        with patch.object(introspection.subprocess, "run", side_effect=fake_run):
            res = introspection.fetch_ci_failed_logs(repo_path=str(repo), tail_lines=10)

        assert res["error"] is None
        assert res["run_id"] == "987654"
        assert res["workflow"] == "CI Tests"
        assert res["branch"] == "main"
        assert res["total_lines"] == 100
        assert res["truncated"] is True
        tail = res["log_tail"]
        assert len(tail.splitlines()) == 10
        assert "super_secret_bearer_token_12345" not in tail
        assert "sk-test1234567890abcdef" not in tail
        assert "[REDACTED]" in tail

    def test_missing_gh_returns_clean_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(introspection.shutil, "which", lambda cmd: None)
        res = introspection.fetch_ci_failed_logs(repo_path=str(tmp_path))
        assert res["error"] is not None
        assert "gh" in res["error"].lower()

    def test_no_failed_runs_returns_clean_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(introspection.shutil, "which", lambda cmd: "gh")

        def fake_run(cmd, *args, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

        with patch.object(introspection.subprocess, "run", side_effect=fake_run):
            res = introspection.fetch_ci_failed_logs(repo_path=str(tmp_path))

        assert res["error"] == "No failed CI runs found"


# ---------------------------------------------------------------------------
# Tests: get_latest_black_handoff
# ---------------------------------------------------------------------------


class TestGetLatestBlackHandoff:
    def test_picks_newest_redacts_and_lists_recent(self, tmp_path: Path) -> None:
        epics = tmp_path / "epics"
        h_dir_a = epics / "epic-a" / "handoffs"
        h_dir_b = epics / "epic-b" / "handoffs"
        h_dir_a.mkdir(parents=True)
        h_dir_b.mkdir(parents=True)

        created: list[Path] = []
        for idx in range(6):
            target_dir = h_dir_a if idx % 2 == 0 else h_dir_b
            p = target_dir / f"handoff_{idx}.json"
            payload = {
                "step": idx,
                "api_key": f"sk-secretvalue{idx:012d}",
                "note": f"Bearer tokenvalue{idx:012d}",
            }
            p.write_text(json.dumps(payload), encoding="utf-8")
            os.utime(p, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))
            created.append(p)

        res = introspection.get_latest_black_handoff(black_home=str(tmp_path))
        assert res["found"] is True
        assert res["epic"] == "epic-b"
        assert Path(res["handoff_path"]) == created[-1]
        assert len(res["recent_handoffs"]) == 5
        assert res["payload"]["step"] == 5
        assert res["payload"]["api_key"] == "[REDACTED]"
        assert "tokenvalue" not in res["payload"]["note"]
        assert "[REDACTED]" in res["payload"]["note"]

        # Filter by epic_slug
        filtered = introspection.get_latest_black_handoff(
            epic_slug="epic-a", black_home=str(tmp_path)
        )
        assert filtered["found"] is True
        assert filtered["epic"] == "epic-a"
        assert filtered["payload"]["step"] == 4

    def test_missing_dir_returns_not_found(self, tmp_path: Path) -> None:
        res = introspection.get_latest_black_handoff(black_home=str(tmp_path / "does-not-exist"))
        assert res["found"] is False
        assert res["payload"] is None
        assert res["recent_handoffs"] == []

    def test_max_bytes_truncation(self, tmp_path: Path) -> None:
        h_dir = tmp_path / "epics" / "big-epic" / "handoffs"
        h_dir.mkdir(parents=True)
        big = h_dir / "big.json"
        big.write_text(json.dumps({"blob": "x" * 2000}), encoding="utf-8")

        res = introspection.get_latest_black_handoff(black_home=str(tmp_path), max_bytes=300)
        assert res["found"] is True
        assert res["payload"]["_truncated"] is True
        assert res["payload"]["_original_bytes"] > 300


# ---------------------------------------------------------------------------
# Tests: build_fleet_context_pack
# ---------------------------------------------------------------------------


class TestBuildFleetContextPack:
    def test_integration_with_context_pack_and_redaction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "seam-repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "seam-repo"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (repo / "service_api.py").write_text(
            '"""Service seam module."""\n\n'
            'API_KEY = "sk-verysecret1234567890"\n\n'
            "def ping(host: str) -> bool:\n"
            '    """Check host connectivity."""\n'
            "    return True\n",
            encoding="utf-8",
        )

        mgr = _make_fleet_mgr(tmp_path, [repo])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)

        res = introspection.build_fleet_context_pack(
            repos=["seam-repo"],
            preset="seams",
            max_bytes=16000,
            fmt="markdown",
        )
        assert "error" not in res
        assert res["format"] == "markdown"
        assert res["preset"] == "seams"
        assert res["repos"] == [str(repo.resolve())]
        assert res["actual_bytes"] > 0
        assert "def ping(host: str) -> bool" in res["content"]
        assert "sk-verysecret1234567890" not in res["content"]


# ---------------------------------------------------------------------------
# Tests: CLI & MCP integration
# ---------------------------------------------------------------------------


class TestCliAndMcp:
    def test_cli_fleet_snapshot_offline_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "cli-repo"
        _init_git_repo(repo)
        mgr = _make_fleet_mgr(tmp_path, [repo])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)

        runner = CliRunner()
        res = runner.invoke(main, ["fleet", "snapshot", "--offline", "--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)
        assert data["count"] == 1
        assert data["repos"][0]["name"] == "cli-repo"

    def test_cli_unknown_subcommands_fail_fast(self) -> None:
        runner = CliRunner()

        res_bogus = runner.invoke(main, ["nonexistent-cmd"])
        assert res_bogus.exit_code == 2
        assert "No such command" in res_bogus.output

        res_pack = runner.invoke(main, ["pack", "--help"])
        assert res_pack.exit_code == 2
        assert "No such command" in res_pack.output

    def test_cli_bare_invocation_defaults_to_repl(self) -> None:
        runner = CliRunner()
        orig_cmd = main.commands["repl"]
        called = {"count": 0}

        def _fake_callback(*args, **kwargs):
            called["count"] += 1

        saved_cb = orig_cmd.callback
        orig_cmd.callback = _fake_callback
        try:
            res_bare = runner.invoke(main, [])
            res_flag = runner.invoke(main, ["--allow-write"])
        finally:
            orig_cmd.callback = saved_cb
        assert res_bare.exit_code == 0, res_bare.output
        assert res_flag.exit_code == 0, res_flag.output
        assert called["count"] == 2

    def test_cli_ci_logs_json(self, tmp_path: Path) -> None:
        runner = CliRunner()
        fake_res = {
            "repo": str(tmp_path),
            "run_id": "42",
            "workflow": "CI",
            "branch": "main",
            "total_lines": 1,
            "truncated": False,
            "log_tail": "boom",
            "error": None,
        }
        with patch.object(introspection, "fetch_ci_failed_logs", return_value=fake_res):
            res = runner.invoke(main, ["ci", "logs", "--repo", str(tmp_path), "--json"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["run_id"] == "42"

    async def test_mcp_tools_registered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools = _collect_mcp_tools()
        for expected in (
            "auracode_fleet_snapshot",
            "black_context_pack",
            "auracode_ci_failed_logs",
            "black_latest_handoff",
        ):
            assert expected in tools, f"Missing MCP tool: {expected}"

        repo = tmp_path / "mcp-repo"
        _init_git_repo(repo)
        mgr = _make_fleet_mgr(tmp_path, [repo])
        monkeypatch.setattr(introspection, "FleetWorkspaceManager", lambda: mgr)

        snap_json = await tools["auracode_fleet_snapshot"](include_pypi=False, include_ci=False)
        snap = json.loads(snap_json)
        assert snap["count"] == 1

        handoff_json = await tools["black_latest_handoff"](black_home=str(tmp_path / "empty"))
        assert json.loads(handoff_json)["found"] is False

    def test_mcp_stdio_roundtrip_no_hang_or_stdout_pollution(self, tmp_path: Path) -> None:
        """Real stdio JSON-RPC regression test ensuring subprocess calls never inherit stdin."""
        pytest.importorskip("mcp")

        repo = tmp_path / "stdio-repo"
        _init_git_repo(repo)
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "stdio-repo"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (repo / "service_api.py").write_text(
            'def health() -> bool:\n    """Return True."""\n    return True\n',
            encoding="utf-8",
        )
        black_home = tmp_path / "black_home"
        handoff_dir = black_home / "epics" / "demo" / "handoffs"
        handoff_dir.mkdir(parents=True)
        (handoff_dir / "latest.json").write_text(
            json.dumps({"status": "ok"}),
            encoding="utf-8",
        )

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.Popen(
            [sys.executable, "-m", "auracode.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=creationflags,
        )
        out_q: queue.Queue[str] = queue.Queue()
        err_lines: list[str] = []

        def _drain_stdout() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                out_q.put(line)

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                err_lines.append(line.rstrip())

        threading.Thread(target=_drain_stdout, daemon=True).start()
        threading.Thread(target=_drain_stderr, daemon=True).start()

        def _rpc(req_id: int, method: str, params: dict[str, Any], timeout: float = 12.0) -> dict:
            assert proc.stdin is not None
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            raw = out_q.get(timeout=timeout)
            parsed = json.loads(raw)
            assert parsed["id"] == req_id
            assert "error" not in parsed, f"RPC error for {method}: {parsed}"
            return parsed

        try:
            init_resp = _rpc(
                1,
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "1.0"},
                },
                timeout=15.0,
            )
            assert "serverInfo" in init_resp["result"]

            assert proc.stdin is not None
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            )
            proc.stdin.flush()

            tools_resp = _rpc(2, "tools/list", {}, timeout=10.0)
            names = {t["name"] for t in tools_resp["result"]["tools"]}
            for required in (
                "auracode_fleet_snapshot",
                "black_context_pack",
                "auracode_ci_failed_logs",
                "black_latest_handoff",
            ):
                assert required in names

            h_resp = _rpc(
                3,
                "tools/call",
                {"name": "black_latest_handoff", "arguments": {"black_home": str(black_home)}},
                timeout=10.0,
            )
            h_data = json.loads(h_resp["result"]["content"][0]["text"])
            assert h_data["found"] is True

            s_resp = _rpc(
                4,
                "tools/call",
                {
                    "name": "auracode_fleet_snapshot",
                    "arguments": {"include_pypi": False, "include_ci": False},
                },
                timeout=12.0,
            )
            s_data = json.loads(s_resp["result"]["content"][0]["text"])
            assert "repos" in s_data

            c_resp = _rpc(
                5,
                "tools/call",
                {
                    "name": "black_context_pack",
                    "arguments": {
                        "repos": [str(repo)],
                        "preset": "seams",
                        "max_bytes": 16000,
                    },
                },
                timeout=12.0,
            )
            c_data = json.loads(c_resp["result"]["content"][0]["text"])
            assert "def health() -> bool" in c_data["content"]

            assert out_q.empty(), "Unexpected extra stdout lines emitted by MCP server"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
