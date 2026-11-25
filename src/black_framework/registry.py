"""Declarative registry loader and doc-to-tool parity verifier."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from black_framework import get_package_root, get_registry_path
from black_framework.redteam_harness import TAG_TO_PACK


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    return [part.strip().strip("\"'") for part in inner.split(",") if part.strip()]


def _parse_registry_yaml_fallback(text: str) -> dict[str, Any]:
    """Minimal deterministic parser for framework_registry.yaml when PyYAML is absent."""
    data: dict[str, Any] = {}
    current_top: str | None = None
    current_item: dict[str, Any] | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip()
            current_item = None
            if not val:
                current_top = key
                data[key] = {} if key == "schemas" else []
            else:
                current_top = None
                data[key] = val.strip("\"'")
            continue

        if current_top is None:
            continue

        if current_top == "schemas" and indent >= 2 and ":" in stripped:
            k, v = stripped.split(":", 1)
            data["schemas"][k.strip()] = v.strip().strip("\"'")
            continue

        if isinstance(data.get(current_top), list):
            if stripped.startswith("- "):
                current_item = {}
                data[current_top].append(current_item)
                rest = stripped[2:].strip()
                if ":" in rest:
                    k, v = rest.split(":", 1)
                    v_clean = v.strip()
                    current_item[k.strip()] = (
                        _parse_inline_list(v_clean)
                        if v_clean.startswith("[") and v_clean.endswith("]")
                        else v_clean.strip("\"'")
                    )
            elif current_item is not None and ":" in stripped:
                k, v = stripped.split(":", 1)
                v_clean = v.strip()
                if v_clean in ("true", "false"):
                    current_item[k.strip()] = v_clean == "true"
                elif v_clean.startswith("[") and v_clean.endswith("]"):
                    current_item[k.strip()] = _parse_inline_list(v_clean)
                else:
                    current_item[k.strip()] = v_clean.strip("\"'")

    return data


def load_registry() -> dict[str, Any]:
    """Load framework_registry.yaml using PyYAML if installed or the built-in parser."""
    text = get_registry_path().read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-untyped]

        loaded = yaml.safe_load(text)
        if isinstance(loaded, dict):
            return loaded
    except ImportError:
        pass
    return _parse_registry_yaml_fallback(text)


def get_profile_globs(profile: str) -> list[str]:
    """Return allowed write globs for an agent profile from framework_registry.yaml."""
    registry = load_registry()
    for p in registry.get("profiles", []):
        if p.get("slug") == profile:
            return list(p.get("allowed_write_globs", []))
    return []


def resolve_packs_for_tags(tags: list[str] | set[str]) -> list[dict[str, str]]:
    """Deterministically resolve matching Domain Rule Packs and lenses for risk tags."""
    registry = load_registry()
    tag_set = {str(t).strip() for t in tags if str(t).strip()}
    pkg_root = get_package_root()
    matched: list[dict[str, str]] = []
    for pack in registry.get("domain_rule_packs", []):
        pack_tags = set(pack.get("trigger_tags", []))
        overlap = sorted(tag_set & pack_tags)
        if overlap:
            rel_path = str(pack.get("path", ""))
            matched.append(
                {
                    "id": str(pack.get("id", "")),
                    "path": str(pkg_root / rel_path),
                    "rel_path": rel_path,
                    "validation_lens": str(pack.get("validation_lens", "function")),
                    "matched_tags": ", ".join(overlap),
                }
            )
    return matched


def verify_registry_parity(framework_root: Path | None = None) -> list[str]:
    """Verify zero drift across framework_registry.yaml, packs, schemas, and code."""
    issues: list[str] = []
    registry = load_registry()
    pkg_root = get_package_root()
    _ = framework_root or pkg_root.parent.parent

    # 1. Verify schemas exist and parse
    for schema_key, rel_path in registry.get("schemas", {}).items():
        schema_file = pkg_root / str(rel_path)
        if not schema_file.is_file():
            issues.append(f"[REGISTRY_DRIFT] Missing schema '{schema_key}': {rel_path}")
        else:
            try:
                json.loads(schema_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                issues.append(f"[REGISTRY_DRIFT] Invalid JSON in '{rel_path}': {exc}")

    # 2. Verify domain rule packs exist and TAG_TO_PACK matches registry trigger_tags
    registry_tag_map: dict[str, str] = {}
    for pack in registry.get("domain_rule_packs", []):
        rel_path = str(pack.get("path", ""))
        pack_file = pkg_root / rel_path
        if not pack_file.is_file():
            issues.append(f"[REGISTRY_DRIFT] Missing pack file: {rel_path}")
        for tag in pack.get("trigger_tags", []):
            registry_tag_map[str(tag)] = rel_path

    for tag, expected_pack in sorted(registry_tag_map.items()):
        actual_pack = TAG_TO_PACK.get(tag)
        if actual_pack != expected_pack:
            issues.append(
                f"[REGISTRY_DRIFT] TAG_TO_PACK[{tag!r}] is {actual_pack!r}, expected {expected_pack!r}"
            )
    for tag in sorted(set(TAG_TO_PACK.keys()) - set(registry_tag_map.keys())):
        issues.append(f"[REGISTRY_DRIFT] TAG_TO_PACK contains unregistered tag {tag!r}")

    # 3. Verify all registered profiles define slug, title, phase, and non-empty allowed_write_globs
    seen_slugs: set[str] = set()
    for prof in registry.get("profiles", []):
        slug = str(prof.get("slug", "")).strip()
        if not slug:
            issues.append("[REGISTRY_DRIFT] Profile entry missing slug")
            continue
        if slug in seen_slugs:
            issues.append(f"[REGISTRY_DRIFT] Duplicate profile slug: {slug}")
        seen_slugs.add(slug)
        if not str(prof.get("title", "")).strip():
            issues.append(f"[REGISTRY_DRIFT] Profile '{slug}' missing title")
        if not str(prof.get("phase", "")).strip():
            issues.append(f"[REGISTRY_DRIFT] Profile '{slug}' missing phase")
        if not prof.get("allowed_write_globs"):
            issues.append(f"[REGISTRY_DRIFT] Profile '{slug}' missing allowed_write_globs")

    return issues
