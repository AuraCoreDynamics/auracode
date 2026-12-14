"""Extensible PhaseRunner, PhaseRegistry, and StagingBuffer for AuraCode v2.0."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import structlog

from auracode.models.fmoe import (
    CompactedContextSlice,
    ExecutionPlan,
    FabricTelemetrySnapshot,
    LanePriority,
    PhaseSpec,
    RouteBudgetProfile,
)
from auracode.models.request import (
    DegradationNotice,
    EngineRequest,
    EngineResponse,
    ExecutionPolicy,
)

log = structlog.get_logger()


class PhaseStage(StrEnum):
    """Execution lifecycle stage for a registered phase plugin."""

    PHASE_0 = "phase_0"
    PHASE_1 = "phase_1"
    PHASE_2 = "phase_2"
    PHASE_2_SIDECAR = "phase_2_sidecar"
    PHASE_3 = "phase_3"
    PHASE_4 = "phase_4"


class PhaseMode(StrEnum):
    """Failure and concurrency semantics for a phase plugin."""

    BLOCKING = "blocking"
    SOFT_BLOCKING = "soft_blocking"
    BACKGROUND = "background"


class WriteAuthority(StrEnum):
    """Filesystem write authority granted to a phase plugin."""

    NONE = "none"
    STAGING_ONLY = "staging_only"
    WORKSPACE = "workspace"


@dataclass(frozen=True)
class StagedArtifact:
    """In-memory sidecar artifact keyed to a symbol body_sha256."""

    artifact_id: str
    phase_id: str
    target_symbol: str
    expected_body_sha256: str
    kind: str
    content: str
    created_at: str


class StagingBuffer:
    """Thread-safe staging store for non-blocking background sidecars."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._artifacts: dict[str, StagedArtifact] = {}

    def stage(
        self,
        *,
        phase_id: str,
        target_symbol: str,
        expected_body_sha256: str,
        kind: str,
        content: str,
    ) -> StagedArtifact:
        """Store a staged artifact keyed to the target symbol's body SHA-256."""
        art = StagedArtifact(
            artifact_id=f"stg_{uuid.uuid4().hex[:10]}",
            phase_id=phase_id,
            target_symbol=target_symbol,
            expected_body_sha256=expected_body_sha256,
            kind=kind,
            content=content,
            created_at=datetime.now(UTC).isoformat(),
        )
        with self._lock:
            self._artifacts[art.artifact_id] = art
        return art

    def list_all(self) -> list[StagedArtifact]:
        """Return all staged artifacts."""
        with self._lock:
            return list(self._artifacts.values())

    def list_valid(self, current_symbol_hashes: dict[str, str]) -> list[StagedArtifact]:
        """Return staged artifacts whose target symbol SHA-256 still matches."""
        with self._lock:
            valid: list[StagedArtifact] = []
            for art in self._artifacts.values():
                if not art.expected_body_sha256:
                    valid.append(art)
                elif current_symbol_hashes.get(art.target_symbol) == art.expected_body_sha256:
                    valid.append(art)
            return valid

    def invalidate_mutated(self, current_symbol_hashes: dict[str, str]) -> list[str]:
        """Drop artifacts whose target symbol was mutated or deleted; return dropped IDs."""
        dropped: list[str] = []
        with self._lock:
            for art_id, art in list(self._artifacts.items()):
                if not art.expected_body_sha256:
                    continue
                curr = current_symbol_hashes.get(art.target_symbol)
                if curr != art.expected_body_sha256:
                    del self._artifacts[art_id]
                    dropped.append(art_id)
        return dropped

    def clear(self) -> None:
        """Remove all staged artifacts."""
        with self._lock:
            self._artifacts.clear()


@dataclass(frozen=True)
class PhasePluginSpec:
    """Registration metadata for a PhaseRunner plugin."""

    phase_id: str
    stage: PhaseStage
    mode: PhaseMode = PhaseMode.BLOCKING
    requires_router_role: str | None = None
    write_authority: WriteAuthority = WriteAuthority.NONE
    cancel_on_symbol_mutation: bool = False
    default_timeout_s: float = 15.0


@dataclass
class PhaseResult:
    """Structured outcome from executing a single phase."""

    phase_id: str
    stage: PhaseStage
    mode: PhaseMode
    status: str = "passed"
    duration_ms: int = 0
    degraded: bool = False
    error: str | None = None
    findings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class PhaseContext:
    """Mutable per-run context shared across Phase 0-4 plugins."""

    request: EngineRequest
    policy: ExecutionPolicy
    plan: ExecutionPlan
    budget: RouteBudgetProfile
    telemetry: FabricTelemetrySnapshot
    router: Any = None
    workspace_root: Path = field(default_factory=lambda: Path(".").resolve())
    effort_id: str | None = None
    tg_id: str | None = None
    compactor: Any = None
    graph_cache: Any = None
    black_store: Any = None
    compacted_slice: CompactedContextSlice | None = None
    enrichment_notes: list[str] = field(default_factory=list)
    primary_response: EngineResponse | None = None
    modified_files: list[str] = field(default_factory=list)
    symbol_hashes: dict[str, str] = field(default_factory=dict)
    staging: StagingBuffer = field(default_factory=StagingBuffer)
    degradations: list[DegradationNotice] = field(default_factory=list)
    phase_telemetry: list[dict[str, Any]] = field(default_factory=list)
    cancel_events: dict[str, asyncio.Event] = field(default_factory=dict)
    background_tasks: dict[str, asyncio.Task[PhaseResult]] = field(default_factory=dict)

    def plan_spec_for(self, phase_id: str) -> PhaseSpec | None:
        """Look up PhaseSpec in the active ExecutionPlan."""
        for spec in self.plan.phases:
            if spec.phase_id == phase_id:
                return spec
        return None


PhaseHandler = Callable[[PhaseContext], Awaitable[PhaseResult]]


class PhaseRegistry:
    """Registry mapping PhasePluginSpec -> async PhaseHandler."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[PhasePluginSpec, PhaseHandler]] = {}

    def register(self, spec: PhasePluginSpec, handler: PhaseHandler) -> None:
        """Register or replace a phase plugin."""
        self._entries[spec.phase_id] = (spec, handler)

    def unregister(self, phase_id: str) -> None:
        """Remove a phase plugin if registered."""
        self._entries.pop(phase_id, None)

    def list_specs(self, stage: PhaseStage | None = None) -> list[PhasePluginSpec]:
        """Return registered specs, optionally filtered by stage."""
        specs = [spec for spec, _ in self._entries.values()]
        if stage is not None:
            return [s for s in specs if s.stage == stage]
        return specs

    def get(self, phase_id: str) -> tuple[PhasePluginSpec, PhaseHandler] | None:
        """Return (spec, handler) for phase_id if registered."""
        return self._entries.get(phase_id)


class PhaseRunner:
    """Executes registered Phase 0-4 plugins according to an ExecutionPlan."""

    def __init__(self, registry: PhaseRegistry | None = None) -> None:
        if registry is None:
            from auracode.engine.phases import register_builtin_phases

            registry = PhaseRegistry()
            register_builtin_phases(registry)
        self.registry = registry

    async def run_stage(self, stage: PhaseStage, ctx: PhaseContext) -> list[PhaseResult]:
        """Execute all enabled phases registered for the given stage."""
        results: list[PhaseResult] = []
        for plugin_spec in self.registry.list_specs(stage):
            entry = self.registry.get(plugin_spec.phase_id)
            if entry is None:
                continue
            _, handler = entry

            plan_spec = ctx.plan_spec_for(plugin_spec.phase_id)
            if plan_spec is not None and not plan_spec.enabled:
                reason = ",".join(plan_spec.reason_codes) or "disabled_by_plan"
                self._record_telemetry(
                    ctx,
                    PhaseResult(
                        phase_id=plugin_spec.phase_id,
                        stage=stage,
                        mode=plugin_spec.mode,
                        status="skipped",
                        duration_ms=0,
                        degraded=bool(plugin_spec.requires_router_role),
                    ),
                )
                if plugin_spec.requires_router_role:
                    ctx.degradations.append(
                        DegradationNotice(
                            capability=plugin_spec.phase_id,
                            requested=plugin_spec.requires_router_role,
                            actual="skipped",
                            reason=reason,
                        )
                    )
                continue

            timeout_s = max(
                0.05,
                float(
                    plan_spec.timeout_seconds
                    if plan_spec and plan_spec.timeout_seconds is not None
                    else plugin_spec.default_timeout_s
                ),
            )
            mode = PhaseMode(plan_spec.blocking_mode) if plan_spec is not None else plugin_spec.mode

            if mode == PhaseMode.BACKGROUND:
                cancel_ev = asyncio.Event()
                ctx.cancel_events[plugin_spec.phase_id] = cancel_ev
                task = asyncio.create_task(
                    self._run_single(plugin_spec, mode, timeout_s, handler, ctx)
                )
                ctx.background_tasks[plugin_spec.phase_id] = task
                res = PhaseResult(
                    phase_id=plugin_spec.phase_id,
                    stage=stage,
                    mode=mode,
                    status="launched_background",
                )
                self._record_telemetry(ctx, res)
                results.append(res)
            else:
                res = await self._run_single(plugin_spec, mode, timeout_s, handler, ctx)
                self._record_telemetry(ctx, res)
                results.append(res)

        return results

    async def _run_single(
        self,
        spec: PhasePluginSpec,
        mode: PhaseMode,
        timeout_s: float,
        handler: PhaseHandler,
        ctx: PhaseContext,
    ) -> PhaseResult:
        t0 = time.perf_counter()
        try:
            res = await asyncio.wait_for(handler(ctx), timeout=timeout_s)
            dur_ms = max(0, int((time.perf_counter() - t0) * 1000))
            res.duration_ms = max(0, res.duration_ms or dur_ms)
            return res
        except TimeoutError:
            dur_ms = max(0, int((time.perf_counter() - t0) * 1000))
            if mode == PhaseMode.BLOCKING:
                raise
            ctx.degradations.append(
                DegradationNotice(
                    capability=spec.phase_id,
                    requested=spec.requires_router_role or spec.phase_id,
                    actual="timed_out",
                    reason=f"timeout_after_{timeout_s:.2f}s",
                )
            )
            return PhaseResult(
                phase_id=spec.phase_id,
                stage=spec.stage,
                mode=mode,
                status="timed_out",
                duration_ms=dur_ms,
                degraded=True,
                error=f"Timed out after {timeout_s:.2f}s",
            )
        except asyncio.CancelledError:
            dur_ms = max(0, int((time.perf_counter() - t0) * 1000))
            return PhaseResult(
                phase_id=spec.phase_id,
                stage=spec.stage,
                mode=mode,
                status="cancelled",
                duration_ms=dur_ms,
                degraded=True,
                error="cancelled",
            )
        except Exception as exc:
            dur_ms = max(0, int((time.perf_counter() - t0) * 1000))
            if mode == PhaseMode.BLOCKING:
                raise
            ctx.degradations.append(
                DegradationNotice(
                    capability=spec.phase_id,
                    requested=spec.requires_router_role or spec.phase_id,
                    actual="degraded",
                    reason=str(exc),
                )
            )
            return PhaseResult(
                phase_id=spec.phase_id,
                stage=spec.stage,
                mode=mode,
                status="degraded",
                duration_ms=dur_ms,
                degraded=True,
                error=str(exc),
            )

    async def cancel_sidecars(self, ctx: PhaseContext, reason: str = "symbol_mutated") -> list[str]:
        """Set all background cancel events, cancel pending tasks, and record telemetry."""
        cancelled_ids: list[str] = []
        for phase_id, ev in ctx.cancel_events.items():
            ev.set()
            cancelled_ids.append(phase_id)

        for phase_id, task in list(ctx.background_tasks.items()):
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            ctx.phase_telemetry.append(
                {
                    "phase_id": phase_id,
                    "stage": PhaseStage.PHASE_2_SIDECAR.value,
                    "mode": PhaseMode.BACKGROUND.value,
                    "status": "cancelled",
                    "duration_ms": 0,
                    "degraded": True,
                    "error": reason,
                }
            )
        if cancelled_ids:
            ctx.degradations.append(
                DegradationNotice(
                    capability="p2_sidecar",
                    requested=LanePriority.BACKGROUND_SIDECAR.value,
                    actual="cancelled",
                    reason=reason,
                )
            )
        return cancelled_ids

    @staticmethod
    def _record_telemetry(ctx: PhaseContext, res: PhaseResult) -> None:
        ctx.phase_telemetry.append(
            {
                "phase_id": res.phase_id,
                "stage": res.stage.value,
                "mode": res.mode.value,
                "status": res.status,
                "duration_ms": max(0, res.duration_ms),
                "degraded": res.degraded,
                "error": res.error,
                "findings": res.findings,
            }
        )
