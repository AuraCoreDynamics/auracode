"""Tests for AuraCode v2.0 FMoE-First routing profiles, embedded backend, and failover."""

from __future__ import annotations

import asyncio
import importlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from auracode.grid.failover import FailoverBackend
from auracode.models.fmoe import (
    FabricTelemetrySnapshot,
    LaneDispatchContext,
    LanePriority,
    RouteBudgetProfile,
)
from auracode.models.request import RequestIntent
from auracode.routing.base import BaseRouterBackend, RouteResult
from auracode.routing.profiles import (
    CodingProfilePreset,
    apply_coding_profile,
    list_coding_profiles,
    resolve_coding_profile,
)


def _import_embedded():
    import auracode.routing.embedded as mod

    importlib.reload(mod)
    return mod.EmbeddedRouterBackend


# ---------------------------------------------------------------------------
# 1. Coding strategy profiles
# ---------------------------------------------------------------------------


class TestCodingProfiles:
    def test_list_coding_profiles_returns_all_five(self):
        profiles = list_coding_profiles()
        names = [p.name for p in profiles]
        assert names == [
            "monolithic",
            "free-tier-burst",
            "hybrid-local-first",
            "sovereign-ddil",
            "auragrid-fleet",
        ]
        assert all(isinstance(p, CodingProfilePreset) for p in profiles)

    def test_preset_is_frozen(self):
        preset = resolve_coding_profile("monolithic")
        with pytest.raises(ValidationError):
            preset.fmoe_route_profile = "standard"  # type: ignore[misc]

    def test_standard_alias_resolves_to_hybrid_local_first(self):
        standard = resolve_coding_profile("standard")
        hybrid = resolve_coding_profile("hybrid-local-first")
        assert standard == hybrid
        assert standard.fmoe_route_profile == "standard"
        assert standard.prefer_local is True

    def test_monolithic_and_sovereign_ddil_settings(self):
        mono = resolve_coding_profile("monolithic")
        assert mono.fmoe_route_profile == "monolithic"
        assert mono.max_parallel_lanes == 1

        ddil = resolve_coding_profile("sovereign-ddil")
        assert ddil.allow_cloud is False
        assert ddil.sovereignty_enforcement == "enforce"
        assert ddil.prefer_local is True

        burst = resolve_coding_profile("free-tier-burst")
        assert burst.rate_limits.get("persist_cooldowns") is True

        fleet = resolve_coding_profile("auragrid-fleet")
        assert fleet.max_parallel_lanes == 8
        assert fleet.rate_limits.get("replica_count") == 4

    def test_unknown_profile_raises(self):
        with pytest.raises(ValueError, match="Unknown coding profile"):
            resolve_coding_profile("nonexistent-profile")

    def test_apply_coding_profile_updates_config_loader(self):
        loader = MagicMock()
        loader.config = {"models": {}, "roles": {"coder": ["m1"]}}
        preset = apply_coding_profile(loader, "monolithic")
        assert preset.name == "monolithic"
        assert loader.config["fmoe"]["route_profile"] == "monolithic"
        assert loader.config["sovereignty"]["allow_cloud"] is True
        assert loader.config["rate_limits"]["enabled"] is True


# ---------------------------------------------------------------------------
# 2. EmbeddedRouterBackend.negotiate_budget & compaction_bias
# ---------------------------------------------------------------------------


class TestNegotiateBudget:
    @pytest.mark.parametrize(
        ("available", "headroom", "expected_bias"),
        [
            (16_000, 0.9, "micro_slice"),
            (8_000, 1.0, "micro_slice"),
            (16_001, 0.8, "balanced"),
            (128_000, 0.49, "balanced"),
            (128_000, 0.50, "mega_context"),
            (200_000, 0.75, "mega_context"),
        ],
    )
    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_compaction_bias_thresholds(
        self, _patch_aurarouter, available, headroom, expected_bias
    ):
        mocks = _patch_aurarouter
        mocks["fabric"].negotiate_budget = MagicMock(
            return_value={
                "available_input_budget": available,
                "effective_context_limit": available + 2048,
                "remaining_input_headroom": available,
                "per_lane_input_budget": available,
                "headroom_score": headroom,
                "recommended_concurrency_slots": 2,
                "is_cloud": True,
                "unbounded": False,
                "fits_budget": True,
            }
        )
        cls = _import_embedded()
        backend = cls()
        profile = await backend.negotiate_budget(role="coding", estimated_tokens=1000)
        assert isinstance(profile, RouteBudgetProfile)
        assert profile.compaction_bias == expected_bias
        assert profile.available_input_budget == available


# ---------------------------------------------------------------------------
# 3. Monolithic SLM bypass in get_fabric_telemetry
# ---------------------------------------------------------------------------


class TestFabricTelemetryMonolithic:
    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_monolithic_forces_slm_pool_disabled(self, _patch_aurarouter):
        mocks = _patch_aurarouter
        mocks["config_loader"].config["fmoe"] = {"route_profile": "monolithic"}
        mocks["config_loader"].get_fmoe_config = MagicMock(
            return_value={"route_profile": "monolithic"}
        )
        mocks["fabric"].get_fabric_telemetry = MagicMock(
            return_value={
                "local_models_available": 3,
                "cloud_models_available": 2,
                "slm_available": True,
                "slots": {"available_slots": 4, "recommended_concurrency": 4},
            }
        )

        cls = _import_embedded()
        backend = cls()
        telemetry = await backend.get_fabric_telemetry()
        assert isinstance(telemetry, FabricTelemetrySnapshot)
        assert telemetry.route_profile == "monolithic"
        assert telemetry.slm_pool_available is False
        assert telemetry.slm_idle_slots == 0
        assert telemetry.cloud_available is True

    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_standard_preserves_slm_pool_availability(self, _patch_aurarouter):
        mocks = _patch_aurarouter
        mocks["config_loader"].get_fmoe_config = MagicMock(
            return_value={"route_profile": "standard"}
        )
        mocks["fabric"].get_fabric_telemetry = MagicMock(
            return_value={
                "local_models_available": 2,
                "cloud_models_available": 1,
                "slm_available": True,
                "slots": {"available_slots": 3, "recommended_concurrency": 3},
            }
        )

        cls = _import_embedded()
        backend = cls()
        telemetry = await backend.get_fabric_telemetry()
        assert telemetry.route_profile == "standard"
        assert telemetry.slm_pool_available is True
        assert telemetry.slm_idle_slots == 3


# ---------------------------------------------------------------------------
# 4. BACKGROUND_SIDECAR local-only isolation & cancel_event & lane threading
# ---------------------------------------------------------------------------


class TestDispatchLane:
    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_background_sidecar_skips_when_no_local_models(self, _patch_aurarouter):
        mocks = _patch_aurarouter
        mocks["fabric"].get_local_chain = MagicMock(return_value=[])

        cls = _import_embedded()
        backend = cls()
        lane_ctx = LaneDispatchContext(
            lane_priority=LanePriority.BACKGROUND_SIDECAR,
            allow_cloud_sidecar=False,
            phase_id="sidecar-summary",
        )
        result = await backend.dispatch_lane(
            prompt="Summarize diff",
            intent=RequestIntent.EXPLAIN_CODE,
            lane_context=lane_ctx,
        )

        assert result.model_used == "skipped"
        assert result.metadata["skipped"] is True
        assert result.metadata["reason"] == "no_local_models_for_background_sidecar"
        assert len(result.degradations) == 1
        assert result.degradations[0].capability == "background_sidecar"
        mocks["fabric"].execute.assert_not_called()

    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_background_sidecar_uses_chain_override_when_local_available(
        self, _patch_aurarouter
    ):
        mocks = _patch_aurarouter
        mocks["fabric"].get_local_chain = MagicMock(return_value=["local-slm"])

        cls = _import_embedded()
        backend = cls()
        lane_ctx = LaneDispatchContext(
            lane_priority=LanePriority.BACKGROUND_SIDECAR,
            allow_cloud_sidecar=False,
            system_prefix="You are a concise reviewer.",
            static_prefix_chars=27,
            focus_symbols=("foo", "bar"),
        )
        result = await backend.dispatch_lane(
            prompt="Check style",
            intent=RequestIntent.REVIEW,
            lane_context=lane_ctx,
        )

        assert result.content == "generated code"
        mocks["fabric"].execute.assert_called_once()
        kwargs = mocks["fabric"].execute.call_args.kwargs
        assert kwargs["chain_override"] == ["local-slm"]
        assert kwargs["lane_context"]["system_prefix"] == "You are a concise reviewer."
        assert kwargs["options"]["system_prefix"] == "You are a concise reviewer."
        assert kwargs["options"]["static_prefix_chars"] == 27
        assert kwargs["options"]["focus_symbols"] == ["foo", "bar"]

    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_cancel_event_prevents_dispatch(self, _patch_aurarouter):
        mocks = _patch_aurarouter
        cls = _import_embedded()
        backend = cls()

        ev = asyncio.Event()
        ev.set()
        result = await backend.dispatch_lane(
            prompt="Write code",
            intent=RequestIntent.GENERATE_CODE,
            cancel_event=ev,
        )

        assert result.model_used == "cancelled"
        assert result.metadata["skipped"] is True
        assert result.metadata["reason"] == "cancelled_pre_dispatch"
        mocks["fabric"].execute.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Role fallback (coder -> coding, slm_fast / slm_sidecar -> router)
# ---------------------------------------------------------------------------


class TestRoleFallback:
    @pytest.mark.usefixtures("_patch_aurarouter")
    async def test_coder_falls_back_to_coding_when_coder_empty(self, _patch_aurarouter):
        mocks = _patch_aurarouter
        roles = {"coding": ["local-coder"], "reasoning": ["cloud-reasoning"]}
        mocks["config_loader"].get_role_chain = MagicMock(
            side_effect=lambda r: list(roles.get(r, []))
        )

        cls = _import_embedded()
        backend = cls()
        await backend.route("Write helper", RequestIntent.GENERATE_CODE)

        call_args = mocks["fabric"].execute.call_args
        assert call_args[0][0] == "coding"

    @pytest.mark.usefixtures("_patch_aurarouter")
    def test_slm_roles_fall_back_to_router(self, _patch_aurarouter):
        mocks = _patch_aurarouter
        roles = {"router": ["local-coder"]}
        mocks["config_loader"].get_role_chain = MagicMock(
            side_effect=lambda r: list(roles.get(r, []))
        )

        cls = _import_embedded()
        backend = cls()
        assert backend._resolve_role("slm_fast") == "router"
        assert backend._resolve_role("slm_sidecar") == "router"


# ---------------------------------------------------------------------------
# 6. FailoverBackend forwarding
# ---------------------------------------------------------------------------


class TestFailoverForwarding:
    async def test_failover_forwards_budget_telemetry_and_lane_dispatch(self):
        primary = MagicMock(spec=BaseRouterBackend)
        fallback = MagicMock(spec=BaseRouterBackend)

        primary.health_check = AsyncMock(return_value=True)
        expected_budget = RouteBudgetProfile(
            available_input_budget=64_000,
            effective_context_limit=128_000,
            remaining_input_headroom=60_000,
            per_lane_input_budget=32_000,
            headroom_score=0.9,
            compaction_bias="balanced",
        )
        primary.negotiate_budget = AsyncMock(return_value=expected_budget)
        expected_telemetry = FabricTelemetrySnapshot(
            route_profile="auragrid-fleet",
            slm_pool_available=False,
            cloud_available=True,
            cloud_models_count=2,
        )
        primary.get_fabric_telemetry = AsyncMock(return_value=expected_telemetry)
        expected_result = RouteResult(content="grid ok", model_used="grid-1")
        primary.dispatch_lane = AsyncMock(return_value=expected_result)

        fallback_result = RouteResult(content="local ok", model_used="local-1")
        fallback.dispatch_lane = AsyncMock(return_value=fallback_result)
        fallback.negotiate_budget = AsyncMock(return_value=expected_budget)
        fallback.get_fabric_telemetry = AsyncMock(return_value=expected_telemetry)

        failover = FailoverBackend(primary=primary, fallback=fallback)

        assert await failover.negotiate_budget("coding", 1000) == expected_budget
        primary.negotiate_budget.assert_awaited_once()

        assert await failover.get_fabric_telemetry() == expected_telemetry
        primary.get_fabric_telemetry.assert_awaited_once()

        fg_lane = LaneDispatchContext(lane_priority=LanePriority.CRITICAL_FOREGROUND)
        res = await failover.dispatch_lane("Refactor", RequestIntent.REFACTOR, lane_context=fg_lane)
        assert res == expected_result
        primary.dispatch_lane.assert_awaited_once()

        # BACKGROUND_SIDECAR with allow_cloud_sidecar=False must route to local fallback
        bg_lane = LaneDispatchContext(
            lane_priority=LanePriority.BACKGROUND_SIDECAR,
            allow_cloud_sidecar=False,
        )
        bg_res = await failover.dispatch_lane(
            "Sidecar", RequestIntent.EXPLAIN_CODE, lane_context=bg_lane
        )
        assert bg_res == fallback_result
        fallback.dispatch_lane.assert_awaited_once()

    async def test_failover_falls_back_when_primary_unhealthy(self):
        primary = MagicMock(spec=BaseRouterBackend)
        fallback = MagicMock(spec=BaseRouterBackend)
        primary.health_check = AsyncMock(return_value=False)

        fb_budget = RouteBudgetProfile(
            available_input_budget=12_000,
            effective_context_limit=16_000,
            remaining_input_headroom=10_000,
            per_lane_input_budget=12_000,
            headroom_score=0.75,
            compaction_bias="micro_slice",
        )
        fb_telemetry = FabricTelemetrySnapshot(
            route_profile="hybrid-local-first",
            slm_pool_available=True,
            slm_idle_slots=2,
        )
        fallback.negotiate_budget = AsyncMock(return_value=fb_budget)
        fallback.get_fabric_telemetry = AsyncMock(return_value=fb_telemetry)
        fallback.dispatch_lane = AsyncMock(
            return_value=RouteResult(content="local", model_used="local-slm")
        )

        failover = FailoverBackend(primary=primary, fallback=fallback)
        assert await failover.negotiate_budget() == fb_budget
        assert await failover.get_fabric_telemetry() == fb_telemetry
        res = await failover.dispatch_lane("Edit", RequestIntent.EDIT_CODE)
        assert res.model_used == "local-slm"
