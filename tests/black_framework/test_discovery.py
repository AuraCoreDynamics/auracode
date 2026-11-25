"""Live loopback conformance tests for BLACK generic router catalog discovery."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework.discovery import DiscoveryError, discover_catalog

_FIXTURE_CATALOG = [
    {"artifact_id": "skill-deploy", "kind": "skill", "display_name": "Deploy Skill"},
    {"artifact_id": "svc-search", "kind": "service", "display_name": "Search MCP"},
    {"artifact_id": "local-coder", "kind": "model", "display_name": "Local Coder"},
    {"artifact_id": "triage", "kind": "analyzer", "display_name": "Intent Triage"},
]


def _start_test_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}"


def test_discover_unconfigured_returns_clean_empty(monkeypatch) -> None:
    """When no endpoint is configured, discovery reports configured=False cleanly."""
    monkeypatch.delenv("BLACK_DISCOVERY_URL", raising=False)
    monkeypatch.delenv("AURAROUTER_URL", raising=False)
    res = discover_catalog()
    assert res["configured"] is False
    assert res["skills"] == []
    assert res["mcp_services"] == []


def test_discover_rest_endpoint_live() -> None:
    """Verify live REST /api/catalog/list discovery categorizes skills, MCP services, and models."""

    class RestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(_FIXTURE_CATALOG).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, url = _start_test_server(RestHandler)
    try:
        res = discover_catalog(endpoint=url)
        assert res["configured"] is True
        assert [s["artifact_id"] for s in res["skills"]] == ["skill-deploy"]
        assert [s["artifact_id"] for s in res["mcp_services"]] == ["svc-search"]
        assert [m["artifact_id"] for m in res["models"]] == ["local-coder"]
        assert [a["artifact_id"] for a in res["analyzers"]] == ["triage"]
    finally:
        server.shutdown()
        server.server_close()


def test_discover_mcp_jsonrpc_fallback_live() -> None:
    """Verify fallback to MCP JSON-RPC 2.0 POST /mcp/message when REST route returns 404."""

    class McpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            body = b'{"error": "not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            rpc_out = {
                "jsonrpc": "2.0",
                "id": "black-discover",
                "result": {"content": [{"type": "text", "text": json.dumps(_FIXTURE_CATALOG)}]},
            }
            body = json.dumps(rpc_out).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, url = _start_test_server(McpHandler)
    try:
        res = discover_catalog(endpoint=url, kind="skill")
        assert res["configured"] is True
        assert len(res["skills"]) == 1
        assert res["mcp_services"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_discover_unreachable_raises_explicit_error() -> None:
    """Explicit endpoint that fails to connect raises DiscoveryError (never silent success)."""
    with pytest.raises(DiscoveryError):
        discover_catalog(endpoint="http://127.0.0.1:1", timeout=0.5)
