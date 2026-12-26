"""Deterministic JSON Schema validator for BLACK framework artifacts (stdlib-only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from auracode.black import get_schema_path

_KIND_TO_SCHEMA = {
    "taskgroup": "taskgroup.schema.json",
    "manifest": "taskgroup.schema.json",
    "scoring": "scoring.schema.json",
    "er": "execution-record.schema.json",
    "execution-record": "execution-record.schema.json",
    "vr": "validation-result.schema.json",
    "validation-result": "validation-result.schema.json",
    "der": "design-exception-report.schema.json",
    "design-exception-report": "design-exception-report.schema.json",
    "scope-amendment": "scope-amendment.schema.json",
    "amendment": "scope-amendment.schema.json",
    "decision-packet": "decision-packet.schema.json",
    "packet": "decision-packet.schema.json",
    "context-pack": "context_pack.v1.schema.json",
    "context_pack": "context_pack.v1.schema.json",
}


def _type_matches(value: Any, expected: str | list[str]) -> bool:
    allowed = [expected] if isinstance(expected, str) else expected
    for t in allowed:
        if t == "null" and value is None:
            return True
        if t == "boolean" and isinstance(value, bool):
            return True
        if t == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if t == "number" and isinstance(value, int | float) and not isinstance(value, bool):
            return True
        if t == "string" and isinstance(value, str):
            return True
        if t == "array" and isinstance(value, list):
            return True
        if t == "object" and isinstance(value, dict):
            return True
    return False


def _resolve_ref(ref: str, root_schema: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        return {}
    parts = ref[2:].split("/")
    curr: Any = root_schema
    for p in parts:
        if isinstance(curr, dict) and p in curr:
            curr = curr[p]
        else:
            return {}
    return curr if isinstance(curr, dict) else {}


def _validate_node(
    value: Any,
    schema: dict[str, Any],
    path: str,
    errors: list[str],
    root_schema: dict[str, Any] | None = None,
) -> None:
    root = root_schema or schema

    if "$ref" in schema:
        resolved = _resolve_ref(schema["$ref"], root)
        if not resolved:
            errors.append(f"{path}: unable to resolve $ref '{schema['$ref']}'")
            return
        _validate_node(value, resolved, path, errors, root)
        return

    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        valid_count = 0
        for sub in schema["oneOf"]:
            if isinstance(sub, dict):
                sub_errs: list[str] = []
                _validate_node(value, sub, path, sub_errs, root)
                if not sub_errs:
                    valid_count += 1
        if valid_count != 1:
            errors.append(f"{path}: matched {valid_count} subschemas of oneOf (expected exactly 1)")
        return

    expected_type = schema.get("type")
    if expected_type is not None and not _type_matches(value, expected_type):
        errors.append(f"{path}: expected type {expected_type}, got {type(value).__name__}")
        return

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in allowed enum {schema['enum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string length {len(value)} < minLength {schema['minLength']}")

    if isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: value {value} > maximum {schema['maximum']}")

    if isinstance(value, dict):
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{path}.{req}: missing required field")

        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value.keys()) - set(props.keys()))
            for k in extra:
                errors.append(f"{path}.{k}: additional property is not allowed")

        for k, v in value.items():
            if k in props and isinstance(props[k], dict):
                _validate_node(v, props[k], f"{path}.{k}", errors, root)

    elif isinstance(value, list):
        if schema.get("uniqueItems") is True:
            seen: list[Any] = []
            for item in value:
                if item in seen:
                    errors.append(f"{path}: array items must be unique")
                    break
                seen.append(item)

        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                _validate_node(item, item_schema, f"{path}[{idx}]", errors, root)


def validate_against_schema(data: dict[str, Any], kind: str) -> list[str]:
    """Validate a Python dict against one of BLACK's bundled JSON schemas."""
    schema_file = _KIND_TO_SCHEMA.get(kind.lower())
    if schema_file is None:
        raise ValueError(
            f"Unknown schema kind '{kind}'. Expected one of: {sorted(_KIND_TO_SCHEMA)}"
        )

    schema_path = get_schema_path(schema_file)
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    _validate_node(data, schema, "$", errors, schema)
    return errors


def validate_json_file(file_path: Path | str, kind: str) -> tuple[bool, list[str]]:
    """Load a JSON file and validate it against the requested BLACK schema."""
    p = Path(file_path)
    if not p.is_file():
        return False, [f"File not found: {p}"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        return False, [f"Invalid JSON in {p}: {exc}"]
    if not isinstance(data, dict):
        return False, [f"Expected JSON object at root of {p}"]
    errors = validate_against_schema(data, kind)
    return (len(errors) == 0), errors
