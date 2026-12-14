"""Application configuration model."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, model_validator


class AgentPermissions(BaseModel):
    """Local execution permissions for agentic tasks."""

    allow_file_write: bool = False
    allow_shell_commands: bool = False
    allow_destructive_shell_commands: bool = False


class AuraCodeConfig(BaseModel):
    """Top-level configuration for the AuraCode engine."""

    router_config_path: str | None = None
    default_adapter: str = "opencode"
    log_level: str = "INFO"
    grid_endpoint: str | None = None
    grid_failover_to_local: bool = True
    local_context_limit: int = 100_000
    adapters: dict[str, dict[str, Any]] = {}
    permissions: AgentPermissions = AgentPermissions()
    # Grid TLS/PKI (TG4)
    grid_tls_cert: str | None = None
    grid_tls_key: str | None = None
    grid_ca_cert: str | None = None
    grid_server_name: str | None = None
    grid_default_routing: str = "auto"
    # Catalog registration (TG5) — None disables; set to AuraRouter URL to enable.
    aurarouter_url: str | None = None
    # Sovereignty/retrieval defaults (TG7)
    default_sovereignty_enforcement: str = "none"
    default_sensitivity_label: str | None = None
    default_retrieval_mode: str = "disabled"
    default_execution_mode: str = "standard"
    # Deterministic-first code generation & repeatable execution bias
    deterministic_first: bool = True
    deterministic_temperature: float = 0.0
    deterministic_seed: int | None = 42
    cors_allowed_origins: str = ""
    auraxlm_endpoint: str | None = None
    mas_endpoint: str | None = None
    workspaces: list[str] = []
    auth_token: str | None = None
    grid_storage_mirrors_path: str | None = None
    # FMoE-First v2.0 strategy preset & per-phase timeouts
    route_profile: str = "standard"
    phase_timeouts: dict[str, float] = {}

    @model_validator(mode="after")
    def _validate_pki_paths(self) -> AuraCodeConfig:
        """Verify configured PKI cert/key paths exist and contain valid PEM."""
        for field_name in ("grid_ca_cert", "grid_tls_cert", "grid_tls_key"):
            value: str | None = getattr(self, field_name)
            if value is not None:
                p = Path(value)
                if not p.exists():
                    raise ValueError(f"{field_name} path does not exist: {value!r}")
                try:
                    header = p.read_text(encoding="utf-8")[:64]
                except Exception as exc:
                    raise ValueError(f"{field_name} is not readable: {exc}") from exc
                if "-----BEGIN " not in header:
                    raise ValueError(
                        f"{field_name} does not appear to be a valid PEM file: {value!r}"
                    )
        return self
