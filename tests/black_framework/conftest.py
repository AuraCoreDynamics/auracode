"""Pytest configuration for migrated black_framework test suite."""

from __future__ import annotations

import importlib.util

collect_ignore: list[str] = []
if importlib.util.find_spec("selenium") is None:
    collect_ignore.append("test_gui_component.py")
