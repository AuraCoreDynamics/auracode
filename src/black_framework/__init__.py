"""BLACK Staff Engineer Agentic Orchestration & Verification Framework."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

__version__ = "1.0.0"


def get_package_root() -> Path:
    """Return the resolved filesystem path to the installed black_framework package."""
    return Path(str(resources.files("black_framework")))


def get_pack_path(pack_name: str) -> Path:
    """Return the path to a bundled Domain Rule Pack markdown file."""
    filename = pack_name if pack_name.endswith(".md") else f"{pack_name}.md"
    return get_package_root() / "packs" / filename


def get_schema_path(schema_name: str) -> Path:
    """Return the path to a bundled JSON Schema file."""
    filename = schema_name if schema_name.endswith(".schema.json") else f"{schema_name}.schema.json"
    return get_package_root() / "schemas" / filename


def get_registry_path() -> Path:
    """Return the path to framework_registry.yaml."""
    return get_package_root() / "framework_registry.yaml"


__all__ = [
    "__version__",
    "get_pack_path",
    "get_package_root",
    "get_registry_path",
    "get_schema_path",
]
