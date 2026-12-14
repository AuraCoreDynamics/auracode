"""Compatibility shim forwarding ``black_framework`` to ``auracode.black``."""

from __future__ import annotations

import importlib
from typing import Any

from auracode.black import (
    __version__,
    get_pack_path,
    get_package_root,
    get_registry_path,
    get_schema_path,
)

__all__ = [
    "__version__",
    "get_pack_path",
    "get_package_root",
    "get_registry_path",
    "get_schema_path",
]


def __getattr__(name: str) -> Any:
    return getattr(importlib.import_module("auracode.black"), name)
