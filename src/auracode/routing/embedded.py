"""Embedded AuraRouter backend for AuraCode."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from typing import Any

import structlog

from auracode.models.context import SessionContext
from auracode.models.fmoe import (
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    LanePriority,
    RouteBudgetProfile,
)
from auracode.models.request import (
    DegradationNotice,
    ExecutionMode,
    RequestIntent,
    RoutingPreference,
)
from auracode.routing.artifacts import execute_modifications, parse_artifact_payload
from auracode.routing.base import (
    AnalyzerInfo,
    BackendCapability,
    BaseRouterBackend,
    ModelInfo,
    RouteResult,
    ServiceInfo,
)
from auracode.routing.intent_map import (
    build_context_prompt,
    build_file_constraints,
    map_intent_to_capabilities,
    map_intent_to_role,
    resolve_role_with_fallback,
)
from auracode.routing.profiles import apply_coding_profile

log = structlog.get_logger()

ACTIONABLE_INTENTS = {
    RequestIntent.EDIT_CODE,
    RequestIntent.GENERATE_CODE,
    RequestIntent.REFACTOR,
    RequestIntent.CROSS_FILE_EDIT,
}


_CODE_INTENTS = ACTIONABLE_INTENTS | {
    RequestIntent.COMPLETE_CODE,
    RequestIntent.GENERATE_TESTS,
    RequestIntent.REMEDIATE,
}


class EmbeddedRouterBackend(BaseRouterBackend):
    """Wraps AuraRouter's ``ComputeFabric`` as an AuraCode routing backend.

    All AuraRouter types are imported lazily so that the module can be loaded
    even when AuraRouter is not installed (tests mock the imports).
    """

    def __init__(
        self,
        config_path: str | None = None,
        route_profile: str | None = None,
    ) -> None:
        super().__init__()
        from aurarouter.config import ConfigLoader
        from aurarouter.fabric import ComputeFabric

        self._config_loader = ConfigLoader(config_path=config_path)
        self._route_profile_override = route_profile
        if route_profile is not None:
            apply_coding_profile(self._config_loader, route_profile)
        self._fabric = ComputeFabric(config=self._config_loader)
        self._last_route_options: dict[str, Any] = {}

    def _resolve_role(self, role: str) -> str:
        """Resolve role name with ``coder -> coding`` and SLM fallbacks."""
        return resolve_role_with_fallback(role, self._config_loader.get_role_chain)

    def _get_route_profile(self) -> str:
        """Read active ``route_profile`` from ConfigLoader or override."""
        if hasattr(self._config_loader, "get_fmoe_config"):
            try:
                fmoe_cfg = self._config_loader.get_fmoe_config()
                if isinstance(fmoe_cfg, dict) and isinstance(fmoe_cfg.get("route_profile"), str):
                    return fmoe_cfg["route_profile"]
            except Exception:
                log.debug("routing.embedded.get_fmoe_config_error", exc_info=True)
        if hasattr(self._config_loader, "get_route_profile"):
            try:
                rp = self._config_loader.get_route_profile()
                if isinstance(rp, str) and rp:
                    return rp
            except Exception:
                log.debug("routing.embedded.get_route_profile_error", exc_info=True)
        raw_cfg = getattr(self._config_loader, "config", None)
        if isinstance(raw_cfg, dict):
            fmoe_raw = raw_cfg.get("fmoe")
            if isinstance(fmoe_raw, dict) and isinstance(fmoe_raw.get("route_profile"), str):
                return fmoe_raw["route_profile"]
        return self._route_profile_override or "standard"

    # ------------------------------------------------------------------ #
    # Routing hints
    # ------------------------------------------------------------------ #

    def _extract_languages(self, context: SessionContext | None) -> list[str]:
        """Extract unique programming languages from session files."""
        if context is None:
            return []
        seen: set[str] = set()
        for f in context.files:
            if f.language and f.language not in seen:
                seen.add(f.language)
        return sorted(seen)  # deterministic ordering

    def _build_route_options(
        self,
        intent: RequestIntent,
        context: SessionContext | None,
        caller_options: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build the routing options payload.

        Serializes typed execution policy, intent semantics, capability
        requests, and context hints into a stable backend payload.
        Caller-provided options take precedence on key collision.
        """
        opts: dict[str, Any] = {
            "intent": intent.value,
            "routing_hints": self._extract_languages(context),
            "file_constraints": build_file_constraints(context),
            "requested_capabilities": map_intent_to_capabilities(intent),
        }

        # Inject typed policy if present in caller options (set by engine).
        if caller_options and "_execution_policy" in caller_options:
            opts["execution_policy"] = caller_options["_execution_policy"]

        # Deterministic-first bias: repeatable temperature/seed & code preference
        # unless explicitly disabled or overridden by caller_options.
        det_enabled = True
        policy_cfg = (caller_options or {}).get("_execution_policy")
        if isinstance(policy_cfg, dict) and "deterministic_first" in policy_cfg:
            det_enabled = bool(policy_cfg["deterministic_first"])

        if caller_options:
            opts.update(caller_options)

        if det_enabled and opts.get("deterministic_first", True):
            opts.setdefault("deterministic_first", True)
            opts.setdefault("deterministic", True)
            opts.setdefault("temperature", 0.0)
            if intent in _CODE_INTENTS:
                opts.setdefault("prefer_deterministic_code", True)
        return opts

    def _check_capability_support(
        self,
        requested_mode: ExecutionMode,
        requested_routing: RoutingPreference,
        policy_dict: dict | None = None,
    ) -> list[DegradationNotice]:
        """Check if the configured fabric supports the requested capabilities.

        Returns a list of degradation notices for unsupported features.
        """
        degradations: list[DegradationNotice] = []

        # The embedded backend always runs locally.
        if requested_routing in (
            RoutingPreference.REQUIRE_GRID,
            RoutingPreference.REQUIRE_VERIFIED,
        ):
            degradations.append(
                DegradationNotice(
                    capability="routing",
                    requested=requested_routing.value,
                    actual=RoutingPreference.PREFER_LOCAL.value,
                    reason=(
                        "Embedded backend executes locally; grid/verified routing not available."
                    ),
                )
            )

        # Check if fabric supports streaming for speculative mode.
        if requested_mode == ExecutionMode.SPECULATIVE:
            if not hasattr(self._fabric, "execute_speculative"):
                degradations.append(
                    DegradationNotice(
                        capability="execution_mode",
                        requested="speculative",
                        actual="standard",
                        reason="Fabric does not support speculative execution.",
                    )
                )

        if requested_mode == ExecutionMode.MONOLOGUE:
            if not hasattr(self._fabric, "execute_monologue"):
                degradations.append(
                    DegradationNotice(
                        capability="execution_mode",
                        requested="monologue",
                        actual="standard",
                        reason="Fabric does not support monologue execution.",
                    )
                )

        # Sovereignty enforcement: if enforce + no cloud allowed, flag if
        # the fabric uses cloud providers.
        if policy_dict:
            sov = policy_dict.get("sovereignty", {})
            enforcement = sov.get("enforcement", "none")
            allow_cloud = sov.get("allow_cloud", True)
            if enforcement == "enforce" and not allow_cloud:
                # Embedded backend is local — this is satisfied.
                pass  # Local execution complies with no-cloud policy.

            # Retrieval enforcement
            ret = policy_dict.get("retrieval", {})
            ret_mode = ret.get("mode", "disabled")
            if ret_mode == "required":
                # Embedded backend doesn't have native RAG — degrade.
                degradations.append(
                    DegradationNotice(
                        capability="retrieval",
                        requested="required",
                        actual="disabled",
                        reason="Embedded backend does not support retrieval augmentation.",
                    )
                )

        return degradations

    @staticmethod
    def _routing_hints_prefix(route_options: dict[str, Any]) -> str:
        """Format route options as a structured prefix block for the prompt."""
        hints = route_options.get("routing_hints", [])
        intent_val = route_options.get("intent", "")
        if not hints and not intent_val:
            return ""
        import json

        block = json.dumps(
            {"intent": intent_val, "routing_hints": hints},
            separators=(",", ":"),
        )
        return f"[ROUTE_OPTIONS]{block}[/ROUTE_OPTIONS]\n"

    # ------------------------------------------------------------------ #
    # BaseRouterBackend interface
    # ------------------------------------------------------------------ #

    async def route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> RouteResult:
        return await self._execute_route(
            prompt=prompt,
            intent=intent,
            context=context,
            options=options,
            lane_context=None,
            cancel_event=None,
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
        """Dispatch a lane-aware prompt over ComputeFabric with isolation & cancellation."""
        return await self._execute_route(
            prompt=prompt,
            intent=intent,
            context=context,
            options=options,
            lane_context=lane_context,
            cancel_event=cancel_event,
        )

    async def _execute_route(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
        lane_context: LaneDispatchContext | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> RouteResult:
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

        role = self._resolve_role(map_intent_to_role(intent))

        merged_caller_options = dict(options or {})
        lane_ctx_dict: dict[str, Any] | None = None
        if lane_context is not None:
            lane_ctx_dict = lane_context.model_dump()
            merged_caller_options.setdefault("lane_context", lane_ctx_dict)
            if lane_context.system_prefix is not None:
                merged_caller_options.setdefault("system_prefix", lane_context.system_prefix)
            if lane_context.static_prefix_chars:
                merged_caller_options.setdefault(
                    "static_prefix_chars", lane_context.static_prefix_chars
                )
            if lane_context.focus_symbols:
                merged_caller_options.setdefault("focus_symbols", list(lane_context.focus_symbols))

        # Enforce BACKGROUND_SIDECAR local-only isolation
        chain_override: list[str] | None = None
        if (
            lane_context is not None
            and lane_context.lane_priority == LanePriority.BACKGROUND_SIDECAR
            and not lane_context.allow_cloud_sidecar
        ):
            local_chain = (
                list(self._fabric.get_local_chain(role))
                if hasattr(self._fabric, "get_local_chain")
                else []
            )
            if not local_chain:
                return RouteResult(
                    content="",
                    model_used="skipped",
                    metadata={
                        "skipped": True,
                        "reason": "no_local_models_for_background_sidecar",
                        "role": role,
                        "lane_context": lane_ctx_dict,
                    },
                    degradations=[
                        DegradationNotice(
                            capability="background_sidecar",
                            requested="local_only",
                            actual="skipped",
                            reason=(
                                f"No local models available for role '{role}' "
                                "with allow_cloud_sidecar=False."
                            ),
                        )
                    ],
                )
            chain_override = local_chain

        route_options = self._build_route_options(intent, context, merged_caller_options)
        self._last_route_options = route_options

        # Capability negotiation: check requested mode/routing against fabric.
        policy_dict = (
            route_options.get("execution_policy") or route_options.get("_execution_policy") or {}
        )
        requested_mode = (
            ExecutionMode(policy_dict.get("mode", "standard"))
            if policy_dict
            else ExecutionMode.STANDARD
        )
        requested_routing = (
            RoutingPreference(policy_dict.get("routing", "auto"))
            if policy_dict
            else RoutingPreference.AUTO
        )
        degradations = self._check_capability_support(
            requested_mode, requested_routing, policy_dict
        )

        if degradations:
            log.info(
                "embedded.capability_degradation",
                degradations=[d.model_dump() for d in degradations],
            )

        context_prefix = build_context_prompt(context)
        hints_prefix = self._routing_hints_prefix(route_options)
        full_prompt = hints_prefix + context_prefix + prompt

        exec_kwargs: dict[str, Any] = {"options": route_options}
        try:
            sig = inspect.signature(self._fabric.execute)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if chain_override is not None and ("chain_override" in params or has_var_kw):
                exec_kwargs["chain_override"] = chain_override
            if lane_ctx_dict is not None and ("lane_context" in params or has_var_kw):
                exec_kwargs["lane_context"] = lane_ctx_dict
        except (TypeError, ValueError):
            if chain_override is not None:
                exec_kwargs["chain_override"] = chain_override
            if lane_ctx_dict is not None:
                exec_kwargs["lane_context"] = lane_ctx_dict

        fabric_result = await asyncio.to_thread(
            self._fabric.execute,
            role,
            full_prompt,
            **exec_kwargs,
        )

        if fabric_result is None:
            raise RuntimeError(f"All models failed for role '{role}' — no response from fabric.")

        # fabric.execute() returns GenerateResult or str — normalise to str
        result_text = fabric_result.text if hasattr(fabric_result, "text") else str(fabric_result)
        model_used = (
            fabric_result.model_id
            if hasattr(fabric_result, "model_id") and fabric_result.model_id
            else (self._config_loader.get_role_chain(role) or ["unknown"])[0]
        )

        # Extract _aura_routing_context from GenerateResult if present (TG4).
        routing_context: dict | None = None
        if hasattr(fabric_result, "routing_context") and fabric_result.routing_context is not None:
            rc = fabric_result.routing_context
            routing_context = {
                "strategy": getattr(rc, "strategy", None),
                "confidence_score": getattr(rc, "confidence_score", None),
                "complexity_score": getattr(rc, "complexity_score", None),
                "selected_route": getattr(rc, "selected_route", None),
                "analyzer_chain": list(getattr(rc, "analyzer_chain", [])),
                "intent": getattr(rc, "intent", None),
                "hard_routed": getattr(rc, "hard_routed", False),
                "simulated_cost_avoided": getattr(rc, "simulated_cost_avoided", 0.0),
                # ZReach/RAG extensions
                "retrieval_used": getattr(rc, "retrieval_used", False),
                "sources": list(getattr(rc, "sources", [])),
                "author_id": getattr(rc, "author_id", None),
                "project_id": getattr(rc, "project_id", None),
            }
            # Hard-route degradation detection: flag if local-only and response is degraded.
            if routing_context.get("hard_routed") and (not result_text or len(result_text) < 10):
                degradations.append(
                    DegradationNotice(
                        capability="hard_routing",
                        requested="local_only",
                        actual="local_degraded",
                        reason="Hard-routed response may be lower quality than cloud alternative.",
                    )
                )
                log.warning("embedded.hard_route_degraded", routing_context=routing_context)

        route_result = RouteResult(
            content=result_text,
            model_used=model_used,
            metadata={
                "analyzer_used": self._get_active_analyzer_id(),
                "deterministic_first": bool(route_options.get("deterministic_first", True)),
            },
            degradations=degradations,
            routing_context=routing_context,
        )

        # --- Artifact execution for actionable intents ----------------
        defer_artifacts = bool((options or {}).get("_defer_artifact_execution"))
        allow_write = (options or {}).get("permissions", {}).get("allow_file_write", True)
        if intent in ACTIONABLE_INTENTS and route_result and not defer_artifacts and allow_write:
            payload = parse_artifact_payload(route_result.content)
            if payload and payload.modifications:
                working_dir = context.working_directory if context else "."
                results = execute_modifications(payload, working_dir)

                upstream_trace = route_result.metadata.get("execution_trace", [])
                executor_trace: list[str] = []
                for r in results:
                    if r.success:
                        executor_trace.append(
                            f"Executor: {r.file_path} {r.modification_type} applied"
                        )
                    else:
                        executor_trace.append(f"Executor: {r.file_path} FAILED — {r.error}")
                any_failed = any(not r.success for r in results)
                if any_failed:
                    executor_trace.append("Executor: ROLLBACK — all files restored")
                full_trace = upstream_trace + executor_trace

                route_result = RouteResult(
                    content=route_result.content,
                    model_used=route_result.model_used,
                    usage=route_result.usage,
                    metadata={
                        **route_result.metadata,
                        "artifact_execution": [
                            {"file": r.file_path, "ok": r.success, "error": r.error}
                            for r in results
                        ],
                        "execution_trace": full_trace,
                    },
                    degradations=route_result.degradations,
                    routing_context=route_result.routing_context,
                )

        return route_result

    async def list_models(self) -> list[ModelInfo]:
        model_ids = self._config_loader.get_all_model_ids()
        models: list[ModelInfo] = []
        for mid in model_ids:
            cfg = self._config_loader.get_model_config(mid)
            models.append(
                ModelInfo(
                    model_id=mid,
                    provider=cfg.get("provider", "unknown"),
                    tags=cfg.get("tags", []),
                )
            )
        return models

    async def health_check(self) -> bool:
        try:
            return (
                self._config_loader is not None
                and self._fabric is not None
                and bool(self._config_loader.config)
            )
        except Exception:
            log.debug("routing.embedded.health_check_error", exc_info=True)
            return False

    def _get_active_analyzer_id(self) -> str | None:
        """Return the active analyzer ID from the config loader, or None."""
        try:
            return self._config_loader.get_active_analyzer()
        except Exception:
            log.debug("routing.embedded._get_active_analyzer_id_error", exc_info=True)
            return None

    async def negotiate_budget(
        self,
        role: str = "coding",
        estimated_tokens: int = 0,
        context_limit: int | None = None,
    ) -> RouteBudgetProfile:
        """Negotiate input budget with ``ComputeFabric`` and derive ``compaction_bias``."""
        resolved_role = self._resolve_role(role)
        route_profile = self._get_route_profile()

        raw: dict[str, Any] | None = None
        if hasattr(self._fabric, "negotiate_budget"):
            try:
                res = await asyncio.to_thread(
                    self._fabric.negotiate_budget,
                    resolved_role,
                    requested_input_tokens=estimated_tokens,
                )
                if isinstance(res, dict):
                    raw = res
            except Exception:
                log.debug("routing.embedded.negotiate_budget_error", exc_info=True)

        if raw is None:
            fallback = await super().negotiate_budget(
                role=resolved_role,
                estimated_tokens=estimated_tokens,
                context_limit=context_limit,
            )
            return fallback.model_copy(update={"route_profile": route_profile})

        available = int(raw.get("available_input_budget", 0))
        headroom = float(raw.get("headroom_score", 1.0))
        if available <= 16_000:
            bias = "micro_slice"
        elif available >= 128_000 and headroom >= 0.5:
            bias = "mega_context"
        else:
            bias = "balanced"

        return RouteBudgetProfile(
            available_input_budget=available,
            effective_context_limit=int(
                raw.get("effective_context_limit", context_limit or available)
            ),
            remaining_input_headroom=int(raw.get("remaining_input_headroom", available)),
            per_lane_input_budget=int(raw.get("per_lane_input_budget", available)),
            headroom_score=headroom,
            recommended_concurrency_slots=int(raw.get("recommended_concurrency_slots", 1)),
            is_cloud=bool(raw.get("is_cloud", False)),
            unbounded=bool(raw.get("unbounded", False)),
            fits_budget=bool(raw.get("fits_budget", True)),
            route_profile=route_profile,
            compaction_bias=bias,  # type: ignore[arg-type]
        )

    async def get_fabric_telemetry(self) -> FabricTelemetrySnapshot:
        """Return live ``ComputeFabric`` telemetry, enforcing ``monolithic`` SLM bypass."""
        route_profile = self._get_route_profile()
        raw: dict[str, Any] | None = None
        if hasattr(self._fabric, "get_fabric_telemetry"):
            try:
                res = await asyncio.to_thread(self._fabric.get_fabric_telemetry)
                if isinstance(res, dict):
                    raw = res
            except Exception:
                log.debug("routing.embedded.get_fabric_telemetry_error", exc_info=True)

        if raw is None:
            fallback = await super().get_fabric_telemetry()
            if route_profile == "monolithic":
                return fallback.model_copy(
                    update={
                        "route_profile": route_profile,
                        "slm_pool_available": False,
                        "slm_idle_slots": 0,
                    }
                )
            return fallback.model_copy(update={"route_profile": route_profile})

        local_count = int(raw.get("local_models_available", raw.get("local_models_count", 0)))
        cloud_count = int(raw.get("cloud_models_available", raw.get("cloud_models_count", 0)))
        slots = raw.get("slots") if isinstance(raw.get("slots"), dict) else {}
        slm_idle = int(slots.get("available_slots", 0))
        rec_slots = int(slots.get("recommended_concurrency", max(1, slm_idle)))
        slm_available = bool(raw.get("slm_available", local_count > 0))

        if route_profile == "monolithic":
            slm_available = False
            slm_idle = 0

        return FabricTelemetrySnapshot(
            route_profile=route_profile,
            slm_pool_available=slm_available,
            slm_idle_slots=slm_idle,
            cloud_available=cloud_count > 0,
            local_models_count=local_count,
            cloud_models_count=cloud_count,
            recommended_concurrency_slots=max(1, rec_slots),
            metadata=dict(raw),
        )

    async def get_capabilities(self) -> list[BackendCapability]:
        """Return capabilities supported by the embedded fabric."""
        caps = [
            BackendCapability(capability_id="code_generation", supported=True),
            BackendCapability(capability_id="reasoning", supported=True),
            BackendCapability(
                capability_id="streaming", supported=hasattr(self._fabric, "execute_stream")
            ),
            BackendCapability(
                capability_id="speculative", supported=hasattr(self._fabric, "execute_speculative")
            ),
            BackendCapability(
                capability_id="monologue", supported=hasattr(self._fabric, "execute_monologue")
            ),
            BackendCapability(capability_id="local_execution", supported=True),
            BackendCapability(capability_id="grid_execution", supported=False),
        ]
        return caps

    # ------------------------------------------------------------------ #
    # Streaming
    # ------------------------------------------------------------------ #

    async def route_stream(
        self,
        prompt: str,
        intent: RequestIntent,
        context: SessionContext | None = None,
        options: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """Stream response tokens from the fabric.

        Tries ``execute_stream`` first (generator-based streaming).  If the
        fabric does not support streaming yet, falls back to ``execute`` and
        yields the complete response as a single chunk.

        Stores a :class:`RouteResult` in ``_last_stream_result`` so callers
        can retrieve metadata after the stream is exhausted.
        """
        role = map_intent_to_role(intent)
        route_options = self._build_route_options(intent, context, options)
        context_prefix = build_context_prompt(context)
        hints_prefix = self._routing_hints_prefix(route_options)
        full_prompt = hints_prefix + context_prefix + prompt

        # Attempt true streaming via execute_stream.
        if hasattr(self._fabric, "execute_stream"):
            try:
                import inspect

                sig = inspect.signature(self._fabric.execute_stream)
                if "options" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    stream = self._fabric.execute_stream(role, full_prompt, options=route_options)
                else:
                    stream = self._fabric.execute_stream(role, full_prompt)

                collected: list[str] = []
                if hasattr(stream, "__aiter__"):
                    async for chunk in stream:
                        collected.append(chunk)
                        yield chunk
                else:
                    # execute_stream may be sync iterator — run chunks in thread.
                    sentinel = object()
                    it = iter(stream)
                    while True:
                        chunk = await asyncio.to_thread(next, it, sentinel)
                        if chunk is sentinel:
                            break
                        collected.append(chunk)
                        yield chunk
                # Store metadata after stream is exhausted.
                model_used = (self._config_loader.get_role_chain(role) or ["unknown"])[0]
                self._last_stream_result = RouteResult(
                    content="".join(collected),
                    model_used=model_used,
                    metadata={"analyzer_used": self._get_active_analyzer_id()},
                )
                return
            except Exception:
                log.debug("routing.embedded.route_stream_error", exc_info=True)
                log.debug(
                    "embedded.stream_fallback", reason="execute_stream failed, using execute()"
                )

        # Fallback: non-streaming execute.
        fabric_result = await asyncio.to_thread(
            self._fabric.execute,
            role,
            full_prompt,
            options=route_options,
        )
        if fabric_result is None:
            raise RuntimeError(f"All models failed for role '{role}' — no response from fabric.")
        result_text = fabric_result.text if hasattr(fabric_result, "text") else str(fabric_result)
        model_used = (
            fabric_result.model_id
            if hasattr(fabric_result, "model_id") and fabric_result.model_id
            else (self._config_loader.get_role_chain(role) or ["unknown"])[0]
        )
        self._last_stream_result = RouteResult(
            content=result_text,
            model_used=model_used,
            metadata={"analyzer_used": self._get_active_analyzer_id()},
        )
        yield result_text

    # ------------------------------------------------------------------ #
    # Catalog methods
    # ------------------------------------------------------------------ #

    async def list_services(self) -> list[ServiceInfo]:
        """Query AuraRouter catalog for services."""
        try:
            entries = self._config_loader.catalog_list(kind="service")
            result: list[ServiceInfo] = []
            for sid in entries:
                data = self._config_loader.catalog_get(sid)
                if data:
                    result.append(
                        ServiceInfo(
                            service_id=sid,
                            display_name=data.get("display_name", sid),
                            description=data.get("description", ""),
                            provider=data.get("provider", ""),
                            endpoint=data.get("endpoint", ""),
                            tools=data.get("tools", []),
                            status=data.get("status", "registered"),
                        )
                    )
            return result
        except Exception:
            log.debug("routing.embedded.list_services_error", exc_info=True)
            return []

    async def list_analyzers(self) -> list[AnalyzerInfo]:
        """Query AuraRouter catalog for analyzers."""
        try:
            active_id = self._config_loader.get_active_analyzer()
            entries = self._config_loader.catalog_list(kind="analyzer")
            result: list[AnalyzerInfo] = []
            for aid in entries:
                data = self._config_loader.catalog_get(aid)
                if data:
                    result.append(
                        AnalyzerInfo(
                            analyzer_id=aid,
                            display_name=data.get("display_name", aid),
                            description=data.get("description", ""),
                            kind=data.get("analyzer_kind", ""),
                            provider=data.get("provider", ""),
                            capabilities=data.get("capabilities", []),
                            is_active=(aid == active_id),
                        )
                    )
            return result
        except Exception:
            log.debug("routing.embedded.list_analyzers_error", exc_info=True)
            return []

    async def get_active_analyzer(self) -> AnalyzerInfo | None:
        """Get the active analyzer."""
        try:
            active_id = self._config_loader.get_active_analyzer()
            if not active_id:
                return None
            data = self._config_loader.catalog_get(active_id)
            if not data:
                return None
            return AnalyzerInfo(
                analyzer_id=active_id,
                display_name=data.get("display_name", active_id),
                description=data.get("description", ""),
                kind=data.get("analyzer_kind", ""),
                provider=data.get("provider", ""),
                capabilities=data.get("capabilities", []),
                is_active=True,
            )
        except Exception:
            log.debug("routing.embedded.get_active_analyzer_error", exc_info=True)
            return None

    async def set_active_analyzer(self, analyzer_id: str | None) -> bool:
        """Set the active analyzer in AuraRouter config."""
        try:
            self._config_loader.set_active_analyzer(analyzer_id)
            return True
        except Exception:
            log.debug("routing.embedded.set_active_analyzer_error", exc_info=True)
            return False
