"""Product-agnostic catalog discovery client for external routers (HTTP / MCP JSON-RPC)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class DiscoveryError(RuntimeError):
    """Raised when a configured discovery endpoint is unreachable or returns invalid data."""


def resolve_discovery_endpoint(explicit_endpoint: str | None = None) -> str | None:
    """Resolve optional router discovery URL from argument or environment."""
    raw = (
        explicit_endpoint
        or os.environ.get("BLACK_DISCOVERY_URL")
        or os.environ.get("AURAROUTER_URL")
        or ""
    ).strip()
    return raw.rstrip("/") if raw else None


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> Any:
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data_bytes is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def _extract_mcp_catalog_items(rpc_response: dict[str, Any]) -> list[dict[str, Any]] | None:
    result = rpc_response.get("result")
    if not isinstance(result, dict):
        return None
    if isinstance(result.get("data"), list):
        return result["data"]
    content = result.get("content")
    if isinstance(content, list) and content:
        text = content[0].get("text", "")
        if text:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
    return None


def discover_catalog(
    endpoint: str | None = None,
    kind: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Query an optional router catalog for skills, MCP services, models, and analyzers.

    Returns a normalized summary dict. Never fails silently when an explicit
    endpoint is configured and unreachable: raises :class:`DiscoveryError`.
    When no endpoint is configured, returns ``configured=False`` with empty lists.
    """
    resolved = resolve_discovery_endpoint(endpoint)
    if not resolved:
        return {
            "configured": False,
            "endpoint": None,
            "skills": [],
            "mcp_services": [],
            "models": [],
            "analyzers": [],
            "other": [],
            "raw_count": 0,
        }

    items: list[dict[str, Any]] | None = None
    last_err: Exception | None = None

    # 1. Try REST catalog list (/api/catalog/list)
    query = f"?kind={urllib.parse.quote(kind)}" if kind else ""
    try:
        rest_data = _http_json(f"{resolved}/api/catalog/list{query}", method="GET", timeout=timeout)
        if isinstance(rest_data, list):
            items = rest_data
        elif isinstance(rest_data, dict) and isinstance(rest_data.get("artifacts"), list):
            items = rest_data["artifacts"]
    except (urllib.error.URLError, json.JSONDecodeError, OSError, TimeoutError, ValueError) as exc:
        last_err = exc

    # 2. Fallback: MCP JSON-RPC 2.0 (POST /mcp/message -> tools/call aurarouter.catalog.list)
    if items is None:
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": "black-discover",
            "method": "tools/call",
            "params": {
                "name": "aurarouter.catalog.list",
                "arguments": {"kind": kind or ""},
            },
        }
        try:
            rpc_resp = _http_json(
                f"{resolved}/mcp/message",
                method="POST",
                payload=rpc_payload,
                timeout=timeout,
            )
            if isinstance(rpc_resp, dict):
                items = _extract_mcp_catalog_items(rpc_resp)
        except (
            urllib.error.URLError,
            json.JSONDecodeError,
            OSError,
            TimeoutError,
            ValueError,
        ) as exc:
            last_err = exc

    if items is None:
        raise DiscoveryError(f"Failed to query discovery catalog at '{resolved}': {last_err}")

    skills: list[dict[str, Any]] = []
    mcp_services: list[dict[str, Any]] = []
    models: list[dict[str, Any]] = []
    analyzers: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        item_kind = str(item.get("kind", "")).lower()
        if kind and item_kind != kind.lower():
            continue
        if item_kind == "skill":
            skills.append(item)
        elif item_kind == "service":
            mcp_services.append(item)
        elif item_kind == "model":
            models.append(item)
        elif item_kind == "analyzer":
            analyzers.append(item)
        else:
            other.append(item)

    return {
        "configured": True,
        "endpoint": resolved,
        "skills": skills,
        "mcp_services": mcp_services,
        "models": models,
        "analyzers": analyzers,
        "other": other,
        "raw_count": len(skills) + len(mcp_services) + len(models) + len(analyzers) + len(other),
    }


def invoke_router_task(
    task: str,
    *,
    context: str = "",
    endpoint: str | None = None,
    intent: str = "architecture_trace",
    response_format: str = "json",
    response_schema: dict[str, Any] | None = None,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Invoke a configured router endpoint (MCP `route_task` or OpenAI `/v1/chat/completions`).

    Returns ``{"used": False, "reason": ...}`` when no endpoint is configured.
    Raises :class:`DiscoveryError` if an explicit/configured endpoint fails.
    """
    resolved = resolve_discovery_endpoint(endpoint)
    if not resolved:
        return {"used": False, "reason": "No router endpoint configured", "raw_text": ""}

    last_err: Exception | None = None

    # 1. Primary: MCP JSON-RPC 2.0 tools/call -> route_task
    rpc_args: dict[str, Any] = {
        "task": task,
        "context": context,
        "format": response_format,
        "intent": intent,
    }
    if response_schema is not None:
        rpc_args["response_schema"] = response_schema

    try:
        rpc_resp = _http_json(
            f"{resolved}/mcp/message",
            method="POST",
            payload={
                "jsonrpc": "2.0",
                "id": "black-route-task",
                "method": "tools/call",
                "params": {"name": "route_task", "arguments": rpc_args},
            },
            timeout=timeout,
        )
        if isinstance(rpc_resp, dict) and isinstance(rpc_resp.get("result"), dict):
            res = rpc_resp["result"]
            if isinstance(res.get("data"), dict | str):
                raw = res["data"] if isinstance(res["data"], str) else json.dumps(res["data"])
                return {"used": True, "endpoint": resolved, "transport": "mcp", "raw_text": raw}
            content = res.get("content")
            if isinstance(content, list) and content:
                raw = str(content[0].get("text", ""))
                return {"used": True, "endpoint": resolved, "transport": "mcp", "raw_text": raw}
    except (urllib.error.URLError, json.JSONDecodeError, OSError, TimeoutError, ValueError) as exc:
        last_err = exc

    # 2. Fallback: OpenAI-compatible POST /v1/chat/completions
    try:
        user_msg = f"{context}\n\n{task}".strip() if context else task
        oa_resp = _http_json(
            f"{resolved}/v1/chat/completions",
            method="POST",
            payload={
                "model": "auto",
                "messages": [{"role": "user", "content": user_msg}],
                "temperature": 0.1,
            },
            timeout=timeout,
        )
        choices = oa_resp.get("choices", []) if isinstance(oa_resp, dict) else []
        if choices:
            raw = str((choices[0].get("message") or {}).get("content", ""))
            return {"used": True, "endpoint": resolved, "transport": "openai", "raw_text": raw}
    except (urllib.error.URLError, json.JSONDecodeError, OSError, TimeoutError, ValueError) as exc:
        last_err = exc

    raise DiscoveryError(f"Router task invocation failed at '{resolved}': {last_err}")
