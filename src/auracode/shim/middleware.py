"""Middleware for the shim server — error handling, logging, CORS."""

from __future__ import annotations

import json
import traceback
from collections.abc import Awaitable, Callable

import structlog
from aiohttp import web

log = structlog.get_logger()


@web.middleware
async def error_middleware(request: web.Request, handler) -> web.StreamResponse:
    """Catch unhandled exceptions and return OpenAI-style error JSON."""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except json.JSONDecodeError:
        return web.json_response(
            {
                "error": {
                    "message": "Invalid JSON in request body.",
                    "type": "invalid_request_error",
                    "code": "invalid_json",
                }
            },
            status=400,
        )
    except Exception as exc:
        log.error("shim.unhandled_error", error=str(exc), tb=traceback.format_exc())
        return web.json_response(
            {
                "error": {
                    "message": "Internal server error.",
                    "type": "server_error",
                    "code": "internal_error",
                }
            },
            status=500,
        )


@web.middleware
async def logging_middleware(request: web.Request, handler) -> web.StreamResponse:
    """Log every incoming request."""
    log.info("shim.request", method=request.method, path=request.path)
    response = await handler(request)
    log.info(
        "shim.response",
        method=request.method,
        path=request.path,
        status=response.status,
    )
    return response


def _is_loopback_origin(origin: str) -> bool:
    """Return True if *origin* parses as an HTTP(S) loopback URL."""
    import ipaddress
    from urllib.parse import urlsplit

    if not origin:
        return False
    parsed = urlsplit(origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_cors_handler(
    allowed_origin: str = "",
) -> Callable[[web.Request], Awaitable[web.Response]]:
    """Create a CORS preflight handler validating loopback or configured origin."""
    import os

    default_origin = allowed_origin or os.environ.get("AURACODE_CORS_ORIGIN", "")

    async def cors_handler(request: web.Request) -> web.Response:
        """Handle CORS preflight requests."""
        req_origin = (request.headers.get("Origin") or "").strip()
        origin_out = req_origin if _is_loopback_origin(req_origin) else default_origin
        headers = {
            "Vary": "Origin",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
        }
        if origin_out:
            headers["Access-Control-Allow-Origin"] = origin_out
        return web.Response(headers=headers)

    return cors_handler
