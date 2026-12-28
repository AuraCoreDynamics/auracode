"""Unit tests for black_framework.skill_sync and 'black sync-skills'."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from black_framework.cli import main
from black_framework.skill_sync import sync_registered_skills


def _setup_mock_sprout_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    user_root = tmp_path / "AuraSprout"
    user_root.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)

    app_a = tmp_path / "repos" / "app-a"
    (app_a / "skills" / "alpha-skill").mkdir(parents=True)
    (app_a / "skills" / "alpha-skill" / "SKILL.md").write_text("---\nname: alpha-skill\n---\n")
    (app_a / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "app-a",
                "version": "1.0.0",
                "distribution": {"skills": ["skills/alpha-skill"]},
            }
        ),
        encoding="utf-8",
    )

    app_b = tmp_path / "repos" / "app-b"
    (app_b / "skills" / "beta-skill").mkdir(parents=True)
    (app_b / "skills" / "beta-skill" / "SKILL.md").write_text("---\nname: beta-skill\n---\n")

    (user_root / "installed_apps.json").write_text(
        json.dumps(
            {
                "apps": {
                    "app-a": {"version": "1.0.0", "sourcePath": str(app_a)},
                    "app-b": {
                        "version": "2.0.0",
                        "registeredSkills": [str(app_b / "skills" / "beta-skill")],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return user_root, ws, home


def test_sync_registered_skills_all_and_filtered(tmp_path: Path) -> None:
    user_root, ws, home = _setup_mock_sprout_env(tmp_path)

    res = sync_registered_skills(
        user_root=user_root,
        workspace_root=ws,
        home_dir=home,
        target="all",
        mode="copy",
    )
    assert res["installed_apps_exists"] is True
    assert set(res["apps_matched"]) == {"app-a", "app-b"}
    assert (ws / ".agents" / "skills" / "alpha-skill" / "SKILL.md").is_file()
    assert (ws / ".agents" / "skills" / "beta-skill" / "SKILL.md").is_file()
    assert (home / ".claude" / "skills" / "alpha-skill" / "SKILL.md").is_file()

    # Dry-run with single-app filter does not modify disk
    res_dry = sync_registered_skills(
        user_root=user_root,
        workspace_root=tmp_path / "clean_ws",
        home_dir=home,
        app_ids=["app-a"],
        target="workspace",
        dry_run=True,
    )
    assert res_dry["apps_matched"] == ["app-a"]
    assert res_dry["synced_count"] == 1
    assert not (tmp_path / "clean_ws" / ".agents").exists()


def test_cli_sync_skills_json(tmp_path: Path, capsys) -> None:
    user_root, ws, _ = _setup_mock_sprout_env(tmp_path)
    rc = main(
        [
            "sync-skills",
            "--user-root",
            str(user_root),
            "--workspace",
            str(ws),
            "--target",
            "workspace",
            "--app",
            "app-a",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["apps_matched"] == ["app-a"]
    assert (ws / ".agents" / "skills" / "alpha-skill" / "SKILL.md").is_file()


def test_sync_innate_aurasprout_from_standalone_receipt_wheel_layout(tmp_path: Path) -> None:
    user_root = tmp_path / "AuraSprout"
    user_root.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()

    standalone_dir = tmp_path / "standalone_venv"
    bundled_skill = (
        standalone_dir
        / "Lib"
        / "site-packages"
        / "aurasprout"
        / "_bundled"
        / "skills"
        / "aurasprout-demo-sandbox"
    )
    bundled_skill.mkdir(parents=True)
    (bundled_skill / "SKILL.md").write_text(
        "---\nname: aurasprout-demo-sandbox\n---\n", encoding="utf-8"
    )
    bundled_manifest = standalone_dir / "Lib" / "site-packages" / "aurasprout" / "_bundled"
    (bundled_manifest / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "aurasprout",
                "version": "0.2.0",
                "distribution": {"skills": ["skills/aurasprout-demo-sandbox"]},
            }
        ),
        encoding="utf-8",
    )
    py_exe = standalone_dir / "Scripts" / "python.exe"
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("", encoding="utf-8")

    # Even WITHOUT installed_apps.json, standalone_install.json resolves bundled skills
    (user_root / "standalone_install.json").write_text(
        json.dumps(
            {
                "install_dir": str(standalone_dir),
                "python_path": str(py_exe),
            }
        ),
        encoding="utf-8",
    )

    res = sync_registered_skills(
        user_root=user_root,
        workspace_root=ws,
        target="workspace",
        mode="copy",
    )
    assert res["installed_apps_exists"] is False
    assert res["apps_matched"] == ["aurasprout"]
    assert (ws / ".agents" / "skills" / "aurasprout-demo-sandbox" / "SKILL.md").is_file()


def test_sync_innate_aurasprout_from_active_package_fallback(tmp_path: Path, monkeypatch) -> None:
    user_root = tmp_path / "EmptyAuraSprout"
    user_root.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()

    expected_skills = (
        "aurasprout",
        "aurasprout-catalog",
        "aurasprout-demo-sandbox",
        "aurasprout-deploy-app",
    )
    pkg_dir = tmp_path / "fake_site_packages" / "aurasprout"
    pkg_dir.mkdir(parents=True)
    fake_init = pkg_dir / "__init__.py"
    fake_init.write_text("", encoding="utf-8")

    bundled_dir = pkg_dir / "_bundled"
    bundled_dir.mkdir()
    for skill_name in expected_skills:
        skill_dir = bundled_dir / "skills" / skill_name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"---\nname: {skill_name}\n---\n", encoding="utf-8")
    (bundled_dir / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "aurasprout",
                "version": "0.4.1",
                "distribution": {"skills": [f"skills/{name}" for name in expected_skills]},
            }
        ),
        encoding="utf-8",
    )

    real_find_spec = importlib.util.find_spec
    fake_spec = importlib.util.spec_from_file_location(
        "aurasprout",
        fake_init,
        submodule_search_locations=[str(pkg_dir)],
    )
    assert fake_spec is not None

    def _patched_find_spec(name: str, package: str | None = None):
        if name == "aurasprout":
            return fake_spec
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _patched_find_spec)

    res = sync_registered_skills(
        user_root=user_root,
        workspace_root=ws,
        app_ids=["aurasprout"],
        target="workspace",
        mode="copy",
    )
    assert res["apps_matched"] == ["aurasprout"]
    for skill_name in expected_skills:
        assert (ws / ".agents" / "skills" / skill_name / "SKILL.md").is_file()
