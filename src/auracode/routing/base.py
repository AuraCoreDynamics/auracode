"""Abstract base class for router backends."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel, ConfigDict

from auracode.models.context import SessionContext
from auracode.models.fmoe import (
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    RouteBudgetProfile,
)
from auracode.models.request import RequestIntent, TokenUsage


class ModelBackendNotConfiguredError(RuntimeError):
    """Raised when an operation requires a model backend, but none is configured (HTTP 503)."""

    def __init__(
        self,
        message: str = (
            "HTTP 503 Service Unavailable: No routing backend configured. "
            "Install AuraRouter or configure a grid endpoint."
        ),
    ) -> None:
        super().__init__(message)
        self.status_code = 503


class ModelInfo(BaseModel):
    """Descriptor for a model available through a router backend."""

    model_config = ConfigDict(frozen=True)

    model_id: str
    provider: str
    tags: list[str] = []


class ServiceInfo(BaseModel):
    """Descriptor for an MCP service in the catalog."""

    model_config = ConfigDict(frozen=True)

    service_id: str
    display_name: str
    description: str = ""
    provider: str = ""
    endpoint: str = ""
    tools: list[str] = []
    status: str = "registered"


class AnalyzerInfo(BaseModel):
    """Descriptor for a route analyzer in the catalog."""

    model_config = ConfigDict(frozen=True)

    analyzer_id: str
    display_name: str
    description: str = ""
    kind: str = ""
    provider: str = ""
    capabilities: list[str] = []
    is_active: bool = False


class BackendCapability(BaseModel):
    """Describes a single capability a backend supports."""

    model_config = ConfigDict(frozen=True)

    capability_id: str
    supported: bool = True
    description: str = ""


class RouteResult(BaseModel):
    """The outcome of a single routing + inference call."""

    model_config = ConfigDict(frozen=True)

    content: str
    model_used: str
    usage: TokenUsage | None = None
    metadata: dict[str, Any] = {}
    degradations: list[Any] = []
    routing_context: dict[str, Any] | None = None  # _aura_routing_context from TG4


class BaseRouterBackend(ABC):
    """ABC for backends that select a model and execute inference."""

    def __init__(self) -> None:
        self._last_stream_result: RouteResult | None = None

    @abstractmethod
    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        """Route a prompt to an appropriate model and return the result."""
        ...

    @abstractmethod
    async def list_models(self) -> list[ModelInfo]:
        """Return all models currently available through this backend."""
        ...

    @abstractmethod
    async def health_check(self) -> bool:
        """Return True if the backend is reachable and operational."""
        ...

    # ── Streaming (default falls back to non-streaming) ────────────

    async def route_stream(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """Yield response tokens incrementally.

        The default implementation calls :meth:`route` and yields the
        complete response as a single chunk.  Backends that support true
        streaming should override this method.
        """
        result = await self.route(prompt, intent, context, options)
        # Stash metadata for retrieval after streaming completes.
        self._last_stream_result = result
        yield result.content

    def get_last_stream_result(self) -> RouteResult | None:
        """Return the RouteResult from the most recent stream, if available."""
        return getattr(self, "_last_stream_result", None)

    # ── Optional catalog methods (default implementations) ────────────

    async def list_services(self) -> list[ServiceInfo]:
        """Return all services currently available through this backend."""
        return []

    async def list_analyzers(self) -> list[AnalyzerInfo]:
        """Return all route analyzers currently available through this backend."""
        return []

    async def get_active_analyzer(self) -> AnalyzerInfo | None:
        """Return the currently active route analyzer, or None."""
        for analyzer in await self.list_analyzers():
            if analyzer.is_active:
                return analyzer
        return None

    async def set_active_analyzer(self, analyzer_id: str | None) -> bool:
        """Set the active route analyzer. Returns True on success."""
        return False

    async def get_capabilities(self) -> list[BackendCapability]:
        """Return capabilities supported by this backend."""
        return []

    async def catalog_summary(self) -> dict[str, int]:
        """Return a summary of catalog counts."""
        models = await self.list_models()
        services = await self.list_services()
        analyzers = await self.list_analyzers()
        return {"models": len(models), "services": len(services), "analyzers": len(analyzers)}

    # ── FMoE-First v2.0 negotiation & lane dispatch (default fallbacks) ────

    async def negotiate_budget(
        self,
        role: str = "coding",
        estimated_tokens: int = 0,
        context_limit: int | None = None,
    ) -> RouteBudgetProfile:
        """Return a normalized budget profile for the requested role."""
        limit = context_limit or 100_000
        available = max(0, limit - max(0, estimated_tokens))
        headroom = available / limit if limit > 0 else 0.0
        bias: str
        if available <= 16_000:
            bias = "micro_slice"
        elif available >= 128_000 and headroom >= 0.5:
            bias = "mega_context"
        else:
            bias = "balanced"
        return RouteBudgetProfile(
            available_input_budget=available,
            effective_context_limit=limit,
            remaining_input_headroom=available,
            per_lane_input_budget=available,
            headroom_score=headroom,
            recommended_concurrency_slots=1,
            is_cloud=False,
            unbounded=False,
            fits_budget=estimated_tokens <= limit,
            route_profile="standard",
            compaction_bias=bias,  # type: ignore[arg-type]
        )

    async def get_fabric_telemetry(self) -> FabricTelemetrySnapshot:
        """Return live fabric telemetry snapshot (default fallback)."""
        models = await self.list_models()
        return FabricTelemetrySnapshot(
            route_profile="standard",
            slm_pool_available=False,
            slm_idle_slots=0,
            cloud_available=False,
            local_models_count=len(models),
            cloud_models_count=0,
            recommended_concurrency_slots=1,
        )

    async def dispatch_lane(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        lane_context: LaneDispatchContext | None = None,
        options: dict[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> RouteResult:
        """Dispatch a lane-aware prompt, honoring cooperative cancellation."""
        if cancel_event is not None and cancel_event.is_set():
            return RouteResult(
                content="",
                model_used="cancelled",
                metadata={
                    "skipped": True,
                    "reason": "cancelled_pre_dispatch",
                    "lane_context": lane_context.model_dump() if lane_context else None,
                },
            )
        merged_options = dict(options or {})
        if lane_context is not None:
            merged_options.setdefault("lane_context", lane_context.model_dump())
            if lane_context.system_prefix is not None:
                merged_options.setdefault("system_prefix", lane_context.system_prefix)
            if lane_context.static_prefix_chars:
                merged_options.setdefault("static_prefix_chars", lane_context.static_prefix_chars)
            if lane_context.focus_symbols:
                merged_options.setdefault("focus_symbols", list(lane_context.focus_symbols))
        return await self.route(prompt, intent, context, merged_options)
