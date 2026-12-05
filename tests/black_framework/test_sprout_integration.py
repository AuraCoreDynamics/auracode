"""Tests for BLACK Framework AuraSprout deployment, packaging, and supervisor integration."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from black_framework.cli import main
from black_framework.doctor import run_doctor
from black_framework.sprout import (
    SPROUT_APP_ID,
    find_aurasprout,
    get_sprout_env,
    package_black,
    sync_manifest,
    validate_manifest,
)


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def test_manifest_validation(repo_root: Path):
    """Verify app.manifest.json exists and satisfies all canonical AuraSprout requirements."""
    manifest_file = repo_root / "app.manifest.json"
    assert manifest_file.is_file(), "app.manifest.json must exist at repository root"

    valid, errors, data = validate_manifest(manifest_file, repo_root=repo_root)
    assert valid, f"Manifest validation failed: {errors}"
    assert data["appId"] == "auracode"
    assert data["appId"] == SPROUT_APP_ID
    assert data["version"] == "1.1.0"
    assert len(data["services"]) >= 1
    assert data["services"][0]["masId"] == "auracode-workbench"
    assert data["services"][0]["mode"] == "LocalOnly"
    assert "channels" in data["distribution"]
    assert "stable" in data["distribution"]["channels"]


def test_manifest_sync(tmp_path: Path):
    """Test sync_manifest regenerates canonical manifest from pyproject.toml."""
    # Create dummy project
    pyproj = tmp_path / "pyproject.toml"
    pyproj.write_text(
        '[project]\nname = "black-framework"\nversion = "2.9.9"\ndescription = "Test"\n',
        encoding="utf-8",
    )
    m_path, m_data = sync_manifest(tmp_path)
    assert m_path.is_file()
    assert m_data["version"] == "2.9.9"
    assert m_data["appId"] == SPROUT_APP_ID


def test_find_aurasprout():
    """Verify AuraSprout discovery returns structured runtime info without crashing."""
    info = find_aurasprout()
    assert isinstance(info, dict)
    assert "available" in info
    assert "user_root" in info
    assert "installed" in info
    assert isinstance(info["installed"], bool)


def test_package_black_deterministic(repo_root: Path, tmp_path: Path):
    """Verify package_black creates a valid .apkg archive with SHA-256 integrity."""
    out_dir = tmp_path / "dist"
    result = package_black(repo_root=repo_root, out_dir=out_dir, channel="stable")

    assert result["appId"] == "auracode"
    assert result["appId"] == SPROUT_APP_ID
    assert result["version"] == "1.1.0"
    pkg_path = Path(result["packagePath"])
    assert pkg_path.is_file()
    assert pkg_path.name in ("auracode-1.1.0.apkg", "auracode-1.1.0.zip")
    assert result["sizeBytes"] > 0
    assert len(result["sha256"]) == 64

    # Verify internal structure of .apkg
    with zipfile.ZipFile(pkg_path, "r") as zf:
        namelist = zf.namelist()
        assert "app.manifest.json" in namelist
        assert any("black_framework" in n for n in namelist)


def test_cli_deploy_status(repo_root: Path, capsys: pytest.CaptureFixture[str]):
    """Verify 'black deploy --status --json' emits valid deployment status JSON."""
    code = main(["deploy", "--root", str(repo_root), "--status", "--json"])
    assert code == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["appId"] == SPROUT_APP_ID
    assert data["manifestValid"] is True
    assert "aurasproutAvailable" in data


def test_cli_sprout_status(repo_root: Path, capsys: pytest.CaptureFixture[str]):
    """Verify 'black sprout status --json' emits valid status JSON."""
    code = main(["sprout", "status", "--root", str(repo_root), "--json"])
    assert code == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["manifestValid"] is True


def test_doctor_includes_sprout_check(repo_root: Path):
    """Verify 'black doctor' includes the optional AuraSprout deployment check."""
    _, report = run_doctor(root=repo_root)
    checks = report.get("checks", [])
    names = [c["name"] for c in checks]
    assert "AuraSprout Deployment (Optional)" in names

    sprout_check = next(c for c in checks if c["name"] == "AuraSprout Deployment (Optional)")
    assert sprout_check["ok"] is True
    assert "Manifest OK" in sprout_check["detail"]


def test_get_sprout_env():
    """Verify supervisor environment variable detection."""
    env = get_sprout_env()
    assert isinstance(env, dict)
    assert "supervised" in env


def test_scaffold_app_manifest_and_deploy_targets(tmp_path: Path):
    """Verify generic app manifest scaffolding and deploy target inspection."""
    from black_framework.sprout import get_deploy_targets, scaffold_app_manifest

    app_dir = tmp_path / "inventory-helper"
    app_dir.mkdir()
    (app_dir / "app.py").write_text("print('ready')\n", encoding="utf-8")

    m_path, m_data = scaffold_app_manifest(
        app_dir,
        name="Inventory Helper",
        description="Track inventory offline",
        mode="LocalOnly",
    )
    assert m_path.is_file()
    assert m_data["appId"] == "inventory-helper"
    valid, errors, _ = validate_manifest(m_path, repo_root=app_dir)
    assert valid, f"Scaffolded manifest invalid: {errors}"

    targets = get_deploy_targets(app_dir, grid_url="http://127.0.0.1:9")
    assert targets["appId"] == "inventory-helper"
    assert targets["manifestValid"] is True
    assert "localAuraSprout" in targets
    assert targets["localAuraGrid"]["reachable"] is False


def test_deploy_to_auragrid_and_remote_http_catalog(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """Verify deterministic .agp upload to AuraGrid and .apkg push to AuraSprout HTTP catalog."""
    import http.server
    import threading

    from black_framework.sprout import deploy_to_auragrid, push_to_catalog, scaffold_app_manifest

    app_dir = tmp_path / "demo-widget"
    app_dir.mkdir()
    (app_dir / "app.py").write_text("print('widget')\n", encoding="utf-8")
    scaffold_app_manifest(app_dir, app_id="demo-widget", name="Demo Widget")

    received: dict[str, object] = {}

    class MockDeployHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if self.path == "/api/catalog/upload":
                received["grid_bytes"] = len(body)
                received["reconcile"] = self.headers.get("X-Deploy-Immediately")
                raw = json.dumps({"deployed": True, "appId": "demo-widget"}).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/api/v1/auth/session":
                raw = json.dumps({"csrfToken": "csrf-123"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "session=abc; Path=/")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path.startswith("/api/v1/catalog/publish"):
                received["catalog_csrf"] = self.headers.get("X-CSRF-Token")
                received["catalog_bytes"] = len(body)
                raw = json.dumps({"appId": "demo-widget", "latestVersion": "1.0.0"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_error(404)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockDeployHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        grid_res = deploy_to_auragrid(app_dir, grid_url=base_url, reconcile=True)
        assert grid_res["success"] is True
        assert grid_res["httpStatus"] == 202
        assert received["reconcile"] == "true"
        assert int(received["grid_bytes"]) > 0

        cat_res = push_to_catalog(
            app_dir,
            catalog_url=base_url,
            token="boot-tok",
            channel="stable",
            out_dir=tmp_path / "dist",
        )
        assert cat_res["success"] is True
        assert cat_res["response"]["appId"] == "demo-widget"

        code = main(
            [
                "deploy",
                "--root",
                str(app_dir),
                "--runtime",
                "local-grid",
                "--grid-url",
                base_url,
                "--json",
            ]
        )
        assert code == 0
        cli_out = json.loads(capsys.readouterr().out)
        assert cli_out["success"] is True
    finally:
        srv.shutdown()
