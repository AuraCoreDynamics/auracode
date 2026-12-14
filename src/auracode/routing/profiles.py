"""Coding strategy profiles for AuraCode v2.0 FMoE-First Unification.

Maps the 5 AuraCode coding strategy presets (plus ``standard`` alias) onto
AuraRouter ``ConfigLoader`` configuration sections (``fmoe.route_profile``,
``roles``, ``rate_limits``, ``sovereignty``).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class CodingProfilePreset(BaseModel):
    """Frozen coding strategy preset that translates onto AuraRouter config."""

    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    fmoe_route_profile: Literal["standard", "monolithic"] = "standard"
    prefer_local: bool = False
    max_parallel_lanes: int = 1
    allow_cloud: bool = True
    sovereignty_enforcement: Literal["none", "warn", "enforce"] = "none"
    roles: dict[str, list[str]] = {}
    rate_limits: dict[str, Any] = {}
    sovereignty: dict[str, Any] = {}

    def to_aurarouter_config(self) -> dict[str, Any]:
        """Translate this preset into AuraRouter config sections."""
        return {
            "fmoe": {
                "route_profile": self.fmoe_route_profile,
                "prefer_local": self.prefer_local,
                "max_parallel_lanes": self.max_parallel_lanes,
                "telemetry_enabled": True,
            },
            "roles": {role: list(chain) for role, chain in self.roles.items()},
            "rate_limits": dict(self.rate_limits),
            "sovereignty": dict(self.sovereignty),
        }


_PRESETS: tuple[CodingProfilePreset, ...] = (
    CodingProfilePreset(
        name="monolithic",
        description=(
            "Single-model monolithic routing; disables SLM pool and parallel "
            "sidecar fan-out in favor of direct primary model execution."
        ),
        fmoe_route_profile="monolithic",
        prefer_local=False,
        max_parallel_lanes=1,
        allow_cloud=True,
        sovereignty_enforcement="none",
        roles={},
        rate_limits={
            "enabled": True,
            "default_warning_threshold": 0.80,
            "replica_count": 1,
        },
        sovereignty={
            "enforcement": "none",
            "allow_cloud": True,
        },
    ),
    CodingProfilePreset(
        name="free-tier-burst",
        description=(
            "Rate-limit-aware burst routing across free-tier cloud endpoints "
            "and local SLMs with cooldown persistence."
        ),
        fmoe_route_profile="standard",
        prefer_local=False,
        max_parallel_lanes=2,
        allow_cloud=True,
        sovereignty_enforcement="none",
        roles={},
        rate_limits={
            "enabled": True,
            "default_warning_threshold": 0.65,
            "replica_count": 1,
            "persist_cooldowns": True,
        },
        sovereignty={
            "enforcement": "none",
            "allow_cloud": True,
        },
    ),
    CodingProfilePreset(
        name="hybrid-local-first",
        description=(
            "Default hybrid FMoE routing: prefers local SLM pool for sidecars "
            "and triage while escalating complex coding/reasoning to cloud."
        ),
        fmoe_route_profile="standard",
        prefer_local=True,
        max_parallel_lanes=4,
        allow_cloud=True,
        sovereignty_enforcement="none",
        roles={},
        rate_limits={
            "enabled": True,
            "default_warning_threshold": 0.80,
            "replica_count": 1,
        },
        sovereignty={
            "enforcement": "none",
            "allow_cloud": True,
        },
    ),
    CodingProfilePreset(
        name="sovereign-ddil",
        description=(
            "Denied, Disrupted, Intermittent, and Limited (DDIL) sovereign "
            "local-only mode with strict zero-cloud enforcement."
        ),
        fmoe_route_profile="standard",
        prefer_local=True,
        max_parallel_lanes=2,
        allow_cloud=False,
        sovereignty_enforcement="enforce",
        roles={},
        rate_limits={
            "enabled": True,
            "default_warning_threshold": 0.90,
            "replica_count": 1,
        },
        sovereignty={
            "enforcement": "enforce",
            "allow_cloud": False,
        },
    ),
    CodingProfilePreset(
        name="auragrid-fleet",
        description=(
            "High-concurrency AuraGrid fleet orchestration across distributed "
            "cluster replicas and parallel FMoE lanes."
        ),
        fmoe_route_profile="standard",
        prefer_local=False,
        max_parallel_lanes=8,
        allow_cloud=True,
        sovereignty_enforcement="none",
        roles={},
        rate_limits={
            "enabled": True,
            "default_warning_threshold": 0.85,
            "replica_count": 4,
        },
        sovereignty={
            "enforcement": "none",
            "allow_cloud": True,
        },
    ),
)

_PRESET_MAP: dict[str, CodingProfilePreset] = {p.name: p for p in _PRESETS}

_ALIASES: dict[str, str] = {
    "standard": "hybrid-local-first",
    "default": "hybrid-local-first",
}


def list_coding_profiles() -> list[CodingProfilePreset]:
    """Return all supported AuraCode coding strategy presets."""
    return list(_PRESETS)


def resolve_coding_profile(name: str) -> CodingProfilePreset:
    """Resolve a preset name or alias (e.g. ``standard``) to a ``CodingProfilePreset``.

    Raises ``ValueError`` if *name* is not a recognized preset or alias.
    """
    normalized = (name or "").strip().lower().replace("_", "-")
    if not normalized:
        normalized = "standard"
    canonical = _ALIASES.get(normalized, normalized)
    preset = _PRESET_MAP.get(canonical)
    if preset is None:
        valid = ", ".join(sorted([*_PRESET_MAP.keys(), *_ALIASES.keys()]))
        raise ValueError(f"Unknown coding profile {name!r}. Valid profiles: {valid}")
    return preset


def apply_coding_profile(
    config_loader: Any,
    profile: str | CodingProfilePreset,
) -> CodingProfilePreset:
    """Apply a coding profile onto an AuraRouter ``ConfigLoader`` instance."""
    preset = resolve_coding_profile(profile) if isinstance(profile, str) else profile
    cfg = getattr(config_loader, "config", None)
    if not isinstance(cfg, dict):
        return preset

    patch = preset.to_aurarouter_config()

    existing_fmoe = cfg.get("fmoe")
    merged_fmoe = dict(existing_fmoe) if isinstance(existing_fmoe, dict) else {}
    merged_fmoe.update(patch["fmoe"])
    cfg["fmoe"] = merged_fmoe

    existing_rl = cfg.get("rate_limits")
    merged_rl = dict(existing_rl) if isinstance(existing_rl, dict) else {}
    merged_rl.update(patch["rate_limits"])
    cfg["rate_limits"] = merged_rl

    existing_sov = cfg.get("sovereignty")
    merged_sov = dict(existing_sov) if isinstance(existing_sov, dict) else {}
    merged_sov.update(patch["sovereignty"])
    cfg["sovereignty"] = merged_sov

    if patch["roles"]:
        existing_roles = cfg.get("roles")
        merged_roles = dict(existing_roles) if isinstance(existing_roles, dict) else {}
        for role, chain in patch["roles"].items():
            if role not in merged_roles:
                merged_roles[role] = list(chain)
        cfg["roles"] = merged_roles

    return preset
