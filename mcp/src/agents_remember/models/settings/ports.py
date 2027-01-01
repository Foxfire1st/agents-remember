"""Typed host-adapter port consumed by ``application.settings`` without importing ``cli``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig


@dataclass(frozen=True, slots=True)
class HostLiveness:
    """Fresh read-only liveness observation derived from ``runtime_server_id``."""

    online: bool
    server_id: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """Scope-free provider catalog and host role profiles supplied by the host adapter."""

    agents: tuple[dict[str, Any], ...] = ()
    discovery: dict[str, Any] = field(default_factory=dict)
    origin: str = "unknown"
    role_profiles: tuple[dict[str, Any], ...] = ()
    role_profiles_read_at: str | None = None
    host_online: bool = False
    error: str | None = None


class SettingsHostPort(Protocol):
    """Port through which ``application.settings`` queries liveness, catalog, and profiles."""

    def check_liveness(self, config: McpRuntimeConfig) -> HostLiveness: ...

    def read_catalog(
        self,
        config: McpRuntimeConfig,
        *,
        saved_only: bool = False,
        refresh: bool = False,
    ) -> CatalogSnapshot: ...

    def read_model_options(
        self, config: McpRuntimeConfig, agent_id: str, model_id: str
    ) -> dict[str, Any] | None: ...

    def read_role_profiles(
        self, config: McpRuntimeConfig
    ) -> tuple[tuple[dict[str, Any], ...], str | None]: ...
