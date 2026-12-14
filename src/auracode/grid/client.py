"""gRPC-based routing backend that delegates to AuraGrid."""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from typing import Any

from auracode.grid.messages import (
    GridResponse,
    HealthStatus,
    ModelEntry,
    ModelList,
)
from auracode.grid.serializer import (
    engine_request_to_grid,
    grid_response_to_route_result,
)
from auracode.models.context import SessionContext
from auracode.models.fmoe import (
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    RouteBudgetProfile,
)
from auracode.models.request import RequestIntent
from auracode.routing.base import BaseRouterBackend, ModelInfo, RouteResult

logger = logging.getLogger(__name__)


class GridConnectionError(Exception):
    """Raised when the grid endpoint is unreachable."""


class GridRpcError(Exception):
    """Raised when a gRPC call returns an error status."""


class GridDelegateBackend(BaseRouterBackend):
    """Router backend that delegates inference to an AuraGrid cluster via gRPC.

    Parameters
    ----------
    endpoint:
        ``host:port`` of the AuraGrid gRPC service.
    timeout:
        Per-call timeout in seconds (default 30).
    tls_cert:
        Path to a client TLS certificate (mTLS).
    tls_key:
        Path to the client private key (mTLS).
    ca_cert:
        Path to a CA certificate for server verification.
    """

    def __init__(
        self,
        endpoint: str,
        timeout: float = 30.0,
        tls_cert: str | None = None,
        tls_key: str | None = None,
        ca_cert: str | None = None,
        server_name: str | None = None,
    ) -> None:
        super().__init__()
        self._endpoint = endpoint
        self._timeout = timeout
        self._tls_cert = tls_cert
        self._tls_key = tls_key
        self._ca_cert = ca_cert
        self._server_name = server_name
        self._channel: Any = None
        self._stub: Any = None

    # ------------------------------------------------------------------
    # Channel management
    # ------------------------------------------------------------------

    def _ensure_channel(self) -> None:
        """Lazily create a gRPC channel and stub.

        This imports ``grpc`` at call-time so the rest of the module stays
        importable without grpcio installed (pure-Python message classes are
        used for serialisation).
        """
        if self._channel is not None:
            return

        try:
            import grpc  # type: ignore[import-untyped]
            import grpc.aio  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "grpcio is required for GridDelegateBackend. "
                "Install it with: pip install auracode[grid]"
            ) from exc

        if self._ca_cert or (self._tls_cert and self._tls_key):
            # Load CA certificate for server verification (custom CA or system default)
            root_certificates: bytes | None = None
            if self._ca_cert:
                try:
                    with open(self._ca_cert, "rb") as f:
                        root_certificates = f.read()
                except OSError as exc:
                    from auracode.errors import AuraError

                    raise GridConnectionError(
                        AuraError(
                            error_code=4010,
                            category="auth",
                            message="Failed to load grid CA certificate",
                            detail=str(exc),
                            source_project="auracode",
                        ).model_dump_json()
                    ) from exc

            # Load client cert + key for mTLS when both are provided
            private_key: bytes | None = None
            certificate_chain: bytes | None = None
            if self._tls_cert and self._tls_key:
                try:
                    with open(self._tls_cert, "rb") as f:
                        certificate_chain = f.read()
                    with open(self._tls_key, "rb") as f:
                        private_key = f.read()
                except OSError as exc:
                    from auracode.errors import AuraError

                    raise GridConnectionError(
                        AuraError(
                            error_code=4010,
                            category="auth",
                            message="Failed to load grid client certificate or key",
                            detail=str(exc),
                            source_project="auracode",
                        ).model_dump_json()
                    ) from exc

            creds = grpc.ssl_channel_credentials(
                root_certificates=root_certificates,
                private_key=private_key,
                certificate_chain=certificate_chain,
            )
            options: list[tuple[str, str]] = []
            if self._server_name:
                options.append(("grpc.ssl_target_name_override", self._server_name))
            if options:
                self._channel = grpc.aio.secure_channel(self._endpoint, creds, options=options)
            else:
                self._channel = grpc.aio.secure_channel(self._endpoint, creds)
        else:
            self._channel = grpc.aio.insecure_channel(self._endpoint)

        try:
            from auracode.grid._generated import (
                auracode_grid_pb2_grpc,  # type: ignore[import-untyped]
            )
        except ImportError:
            # Generated stubs not available — stub will remain as the channel
            # so that existing mock-based tests keep working.
            self._stub = self._channel
            return

        self._stub = auracode_grid_pb2_grpc.AuraCodeGridStub(self._channel)

    def _require_channel(self) -> None:
        """Ensure the gRPC channel is open, raising if it cannot be created."""
        self._ensure_channel()
        if self._channel is None:
            raise GridConnectionError(f"Failed to establish gRPC channel to {self._endpoint}")

    # ------------------------------------------------------------------
    # BaseRouterBackend interface
    # ------------------------------------------------------------------

    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        """Serialize to GridRequest, call Execute, return RouteResult."""
        self._require_channel()
        request_id = uuid.uuid4().hex
        grid_req = engine_request_to_grid(
            request_id=request_id,
            prompt=prompt,
            intent=intent,
            context=context,
            options=options,
        )

        grid_resp = await self._call_execute(grid_req)

        if grid_resp.error:
            raise GridRpcError(grid_resp.error)

        return grid_response_to_route_result(grid_resp)

    async def list_models(self) -> list[ModelInfo]:
        """Call ListModels on the grid and return ModelInfo list."""
        self._require_channel()
        model_list = await self._call_list_models()
        return [
            ModelInfo(
                model_id=entry.model_id,
                provider=entry.provider,
                tags=list(entry.tags),
            )
            for entry in model_list.models
        ]

    async def health_check(self) -> bool:
        """Call HealthCheck on the grid endpoint."""
        self._require_channel()
        try:
            status = await self._call_health_check()
            return status.healthy
        except Exception:
            logger.debug("grid.client.health_check_error", exc_info=True)
            logger.debug("Grid health check failed", exc_info=True)
            return False

    async def negotiate_budget(
        self,
        role: str = "coding",
        estimated_tokens: int = 0,
        context_limit: int | None = None,
    ) -> RouteBudgetProfile:
        """Return a grid-aware budget profile (cloud-backed default when no RPC)."""
        return await super().negotiate_budget(
            role=role,
            estimated_tokens=estimated_tokens,
            context_limit=context_limit,
        )

    async def get_fabric_telemetry(self) -> FabricTelemetrySnapshot:
        """Return grid fabric telemetry snapshot."""
        try:
            models = await self.list_models() if self._channel is not None else []
        except Exception:
            logger.debug("grid.client.get_fabric_telemetry_error", exc_info=True)
            models = []
        return FabricTelemetrySnapshot(
            route_profile="auragrid-fleet",
            slm_pool_available=False,
            slm_idle_slots=0,
            cloud_available=bool(models),
            local_models_count=0,
            cloud_models_count=len(models),
            recommended_concurrency_slots=max(1, len(models)),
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
        """Forward lane-aware dispatch across the grid gRPC backend."""
        return await super().dispatch_lane(
            prompt=prompt,
            intent=intent,
            context=context,
            lane_context=lane_context,
            options=options,
            cancel_event=cancel_event,
        )

    def close(self) -> None:
        """Close the underlying gRPC channel."""
        if self._channel is not None:
            ch = self._channel
            self._channel = None
            self._stub = None
            res = ch.close()
            if inspect.isawaitable(res):
                try:
                    loop = asyncio.get_running_loop()
                    task = loop.create_task(res)
                    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                except RuntimeError:
                    asyncio.run(res)

    async def aclose(self) -> None:
        """Asynchronously close the underlying gRPC channel."""
        if self._channel is not None:
            ch = self._channel
            self._channel = None
            self._stub = None
            res = ch.close()
            if inspect.isawaitable(res):
                await res

    # ------------------------------------------------------------------
    # Internal RPC helpers — thin wrappers that are easy to mock
    # ------------------------------------------------------------------

    async def _call_execute(self, grid_request: Any) -> GridResponse:
        """Invoke the Execute RPC.  Override or mock in tests."""
        self._ensure_channel()
        from auracode.grid._generated import auracode_grid_pb2  # type: ignore[import-untyped]

        proto_req = auracode_grid_pb2.GridRequest(
            request_id=grid_request.request_id,
            intent=grid_request.intent,
            prompt=grid_request.prompt,
            context_json=grid_request.context_json,
            options=grid_request.options,
        )
        proto_resp = await self._stub.Execute(proto_req, timeout=self._timeout)
        return GridResponse(
            request_id=proto_resp.request_id,
            content=proto_resp.content,
            model_used=proto_resp.model_used,
            prompt_tokens=proto_resp.prompt_tokens,
            completion_tokens=proto_resp.completion_tokens,
            error=proto_resp.error,
        )

    async def _call_list_models(self) -> ModelList:
        """Invoke the ListModels RPC."""
        self._ensure_channel()
        from auracode.grid._generated import auracode_grid_pb2  # type: ignore[import-untyped]

        proto_resp = await self._stub.ListModels(auracode_grid_pb2.Empty(), timeout=self._timeout)
        return ModelList(
            models=[
                ModelEntry(
                    model_id=m.model_id,
                    provider=m.provider,
                    tags=list(m.tags),
                )
                for m in proto_resp.models
            ]
        )

    async def _call_health_check(self) -> HealthStatus:
        """Invoke the HealthCheck RPC."""
        self._ensure_channel()
        from auracode.grid._generated import auracode_grid_pb2  # type: ignore[import-untyped]

        proto_resp = await self._stub.HealthCheck(auracode_grid_pb2.Empty(), timeout=self._timeout)
        return HealthStatus(
            healthy=proto_resp.healthy,
            version=proto_resp.version,
        )
