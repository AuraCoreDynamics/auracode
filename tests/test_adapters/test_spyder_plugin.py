"""Tests for the upgraded Spyder IDE plugin and AuraSeed mvenv switcher."""

from __future__ import annotations

import os
from pathlib import Path

from auracode.adapters.spyder_bridge import (
    SpyderAuraCodeBridge,
    SpyderAuraCodePlugin,
)


def test_spyder_bridge_basics(tmp_path: Path):
    sample_file = tmp_path / "geo_processor.py"
    sample_file.write_text(
        "class GeoRaster:\n    def process_tile(self, x: int):\n        return x * 2\n",
        encoding="utf-8",
    )

    bridge = SpyderAuraCodeBridge(workspace_root=tmp_path)
    map_text = bridge.get_repo_map()
    assert "GeoRaster" in map_text
    assert "process_tile" in map_text

    # Verify launch_ui returns cockpit URL
    url = bridge.launch_ui(host="localhost", port=8741)
    assert "http://localhost:8741/ui" in url


def test_spyder_mvenv_discovery_and_switching(tmp_path: Path, monkeypatch):
    mvenv_dir = tmp_path / "auramist_geo"
    mvenv_dir.mkdir(parents=True)
    scripts_dir = mvenv_dir / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    py_exe = scripts_dir / ("python.exe" if os.name == "nt" else "python")
    py_exe.write_text("", encoding="utf-8")

    meta_file = mvenv_dir / ".mvenv.json"
    meta_file.write_text(
        '{"name": "auramist_geo", "python_version": "3.11.8", '
        '"packages": ["rasterio", "voxelvault"]}',
        encoding="utf-8",
    )

    monkeypatch.setenv("AURASEED_MVENV_ROOT", str(tmp_path))

    bridge = SpyderAuraCodeBridge(workspace_root=tmp_path)
    mvenvs = bridge.get_mvenvs()
    assert len(mvenvs) >= 1
    geo_mvenv = next((m for m in mvenvs if m["name"] == "auramist_geo"), None)
    assert geo_mvenv is not None
    assert geo_mvenv["python_version"] == "3.11.8"

    # Test switching to the mvenv
    switch_res = bridge.switch_mvenv("auramist_geo")
    assert switch_res["success"] is True
    assert os.environ.get("AURASEED_ACTIVE_MVENV") == "auramist_geo"
    assert os.environ.get("VIRTUAL_ENV") == str(mvenv_dir)

    # Also verify camelCase .mvenv.json metadata (AuraSeed canonical format)
    camel_dir = tmp_path / "camel_geo"
    (camel_dir / ("Scripts" if os.name == "nt" else "bin")).mkdir(parents=True)
    (
        camel_dir
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    ).write_text("", encoding="utf-8")
    (camel_dir / ".mvenv.json").write_text(
        '{"name": "camel_geo", "pythonVersion": "3.13.5", '
        '"packages": ["numpy", "scipy"], "sizeBytes": 12345}',
        encoding="utf-8",
    )
    mvenvs2 = bridge.get_mvenvs()
    camel_rec = next((m for m in mvenvs2 if m["name"] == "camel_geo"), None)
    assert camel_rec is not None
    assert camel_rec["python_version"] == "3.13.5"

    # Switching to nonexistent mvenv returns error
    fail_res = bridge.switch_mvenv("nonexistent_mvenv")
    assert fail_res["success"] is False


def test_spyder_plugin_instantiation(tmp_path: Path):
    plugin = SpyderAuraCodePlugin(workspace_root=str(tmp_path))
    assert plugin.NAME == "auracode"
    assert plugin.bridge is not None
    assert plugin.widget is not None
    if hasattr(plugin.widget, "tabs"):
        assert plugin.widget.tabs.count() == 4
        tab_names = [plugin.widget.tabs.tabText(i) for i in range(4)]
        assert "AuraCode" in tab_names
        assert "Repo-Map" in tab_names
        assert "AuraSeed mvenv" in tab_names
        assert "AuraGrid" in tab_names
