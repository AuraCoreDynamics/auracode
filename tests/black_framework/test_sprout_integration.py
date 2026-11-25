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
    assert data["version"] == "1.0.0"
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
    assert result["version"] == "1.0.0"
    pkg_path = Path(result["packagePath"])
    assert pkg_path.is_file()
    assert pkg_path.name in ("auracode-1.0.0.apkg", "auracode-1.0.0.zip")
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
