"""Scope-free Paseo catalog and read-only liveness adapter for the settings routes."""

from __future__ import annotations

from typing import Any

from agents_remember.application.settings.readonly_reader import read_user_settings_readonly
from agents_remember.cli.paseo_catalog import (
    is_role_launch_provider_offered,
    launcher_catalog,
    launcher_catalog_question,
    saved_launcher_catalog,
)
from agents_remember.cli.paseo_catalog_features import launcher_model_options
from agents_remember.cli.pipeline.options import (
    build_curator_pipeline_agent_option,
    pipeline_model_options_payload,
)
from agents_remember.errors import HostCallFailure
from agents_remember.kernel._agentic_settings_core import (
    CURATOR_PIPELINE_HARNESS,
    AgenticSettingsError,
)
from agents_remember.kernel.agentic_settings import validate_agentic_settings_layers
from agents_remember.kernel.primitives.runtime_config import ConfigError, McpRuntimeConfig
from agents_remember.kernel.primitives.user_settings_location import (
    UserSettingsLocationError,
    require_user_settings_path,
)
from agents_remember.models.host.port import host_port
from agents_remember.models.settings.ports import CatalogSnapshot, HostLiveness, SettingsHostPort
from agents_remember.models.settings.requests import SettingsCatalogRequestDTO
from agents_remember.models.settings.responses import SettingsCatalogResponseDTO


class PaseoSettingsHostAdapter:
    """Read-only host liveness and scope-free Paseo catalog adapter (never bootstraps host)."""

    def check_liveness(self, config: McpRuntimeConfig) -> HostLiveness:
        """Verify fresh live host reachability via ``host_port().runtime_server_id`` only."""
        try:
            server_id = host_port().runtime_server_id(config)
        except (HostCallFailure, ConfigError, OSError, ValueError) as error:
            return HostLiveness(online=False, server_id=None, detail=str(error))
        if not server_id:
            return HostLiveness(
                online=False,
                server_id=None,
                detail="host returned no runtime server id",
            )
        return HostLiveness(online=True, server_id=server_id, detail=None)

    def read_role_profiles(
        self, config: McpRuntimeConfig
    ) -> tuple[tuple[dict[str, Any], ...], str | None]:
        """Read host role profiles from the active catalog operation or host bridge."""
        try:
            result = host_port().read_role_profiles(config)
        except (HostCallFailure, ConfigError, OSError, ValueError):
            return (), None
        profiles = tuple(dict(item) for item in result.profiles if isinstance(item, dict))
        return profiles, result.read_at

    def read_catalog(
        self,
        config: McpRuntimeConfig,
        *,
        saved_only: bool = False,
        refresh: bool = False,
    ) -> CatalogSnapshot:
        """Read saved or live scope-free catalog without ever invoking cold bootstrap."""
        with launcher_catalog_question():
            if saved_only:
                return self._read_saved(config, error=None)
            try:
                catalog = launcher_catalog(config, refresh=refresh)
            except (HostCallFailure, ConfigError) as error:
                return self._read_saved(config, error=str(error))
            agents = tuple(
                dict(agent)
                for agent in catalog.agents
                if is_role_launch_provider_offered(str(agent.get("id") or ""))
            )
            profiles, read_at = self.read_role_profiles(config)
            discovery = dict(catalog.discovery)
            error_text = discovery.get("error") if isinstance(discovery.get("error"), str) else None
            host_online = discovery.get("source") == "fresh" and not error_text
            return CatalogSnapshot(
                agents=agents,
                discovery=discovery,
                origin=catalog.origin,
                role_profiles=profiles,
                role_profiles_read_at=read_at,
                host_online=host_online,
                error=error_text,
            )

    def read_model_options(
        self, config: McpRuntimeConfig, agent_id: str, model_id: str
    ) -> dict[str, Any] | None:
        """Read selected-model features/serviceTiers without fanning out over all models."""
        if agent_id == CURATOR_PIPELINE_HARNESS:
            return pipeline_model_options_payload(agent_id, model_id)
        try:
            return launcher_model_options(
                config, agent_id, model_id, host_port().catalog_scope(config)
            )
        except (HostCallFailure, ConfigError):
            return None

    def _read_saved(self, config: McpRuntimeConfig, *, error: str | None) -> CatalogSnapshot:
        try:
            saved = saved_launcher_catalog(config)
        except (HostCallFailure, ConfigError) as saved_error:
            detail = error or str(saved_error)
            return CatalogSnapshot(
                agents=(),
                discovery={"source": "unknown", "readAt": None, "error": detail},
                origin="paseo:offline",
                role_profiles=(),
                role_profiles_read_at=None,
                host_online=False,
                error=detail,
            )
        agents = tuple(
            dict(agent)
            for agent in saved.agents
            if is_role_launch_provider_offered(str(agent.get("id") or ""))
        )
        discovery = dict(saved.discovery)
        if error:
            discovery["error"] = error
        return CatalogSnapshot(
            agents=agents,
            discovery=discovery,
            origin=saved.origin,
            role_profiles=(),
            role_profiles_read_at=None,
            host_online=False,
            error=error,
        )


def build_settings_catalog_response(
    config: McpRuntimeConfig,
    adapter: SettingsHostPort,
    request: SettingsCatalogRequestDTO,
) -> SettingsCatalogResponseDTO:
    """Build the scope-free ``POST /api/settings/catalog`` response payload."""
    with launcher_catalog_question():
        if request.agent_id is not None and request.model_id is not None:
            return _selected_model_catalog_response(config, adapter, request)
        snapshot = adapter.read_catalog(
            config, saved_only=request.saved_only, refresh=request.refresh
        )
        host_online = snapshot.host_online
        pipeline_agent = _curator_pipeline_option(config, paseo_available=host_online)
        agents = [dict(agent) for agent in snapshot.agents]
        if pipeline_agent is not None:
            agents.append({**pipeline_agent, "curatorOnly": True})
        return SettingsCatalogResponseDTO(
            ok=True,
            hostOnline=host_online,
            agents=agents,
            curatorPipelineAgent=pipeline_agent,
            roleProfiles=[dict(profile) for profile in snapshot.role_profiles],
            roleProfilesReadAt=snapshot.role_profiles_read_at,
            catalogOrigin=snapshot.origin,
            catalogDiscovery=dict(snapshot.discovery),
            modelOptions=None,
            error=snapshot.error,
        )


def _selected_model_catalog_response(
    config: McpRuntimeConfig,
    adapter: SettingsHostPort,
    request: SettingsCatalogRequestDTO,
) -> SettingsCatalogResponseDTO:
    agent_id = request.agent_id or ""
    model_id = request.model_id or ""
    options = adapter.read_model_options(config, agent_id, model_id)
    if options is None:
        return SettingsCatalogResponseDTO(
            ok=True,
            hostOnline=False,
            agents=[],
            catalogOrigin="paseo:offline",
            catalogDiscovery={"source": "unknown", "readAt": None},
            modelOptions=None,
            error=f"Host could not supply model options for {agent_id}/{model_id}.",
        )
    discovery = (
        dict(options.get("discovery", {})) if isinstance(options.get("discovery"), dict) else {}
    )
    host_online, origin, error_text = _selected_model_status(discovery, agent_id, model_id)
    return SettingsCatalogResponseDTO(
        ok=True,
        hostOnline=host_online,
        agents=[],
        catalogOrigin=origin,
        catalogDiscovery=discovery,
        modelOptions=options,
        error=error_text,
    )


def _selected_model_status(
    discovery: dict[str, Any], agent_id: str, model_id: str
) -> tuple[bool, str, str | None]:
    parts = [
        part
        for key in ("features", "serviceTiers")
        if isinstance((part := discovery.get(key)), dict)
    ]
    errors = [err for part in parts if isinstance((err := part.get("error")), str) and err.strip()]
    sources = [str(part.get("source")) for part in parts if part.get("source") is not None]
    host_online = not errors and (not sources or all(source == "fresh" for source in sources))
    if host_online:
        return True, "paseo:selected-model", None
    origin = "paseo:saved" if "saved" in sources else "paseo:offline"
    detail = (
        errors[0]
        if errors
        else f"Host could not supply fresh model options for {agent_id}/{model_id}."
    )
    return False, origin, detail


def _curator_pipeline_option(
    config: McpRuntimeConfig, *, paseo_available: bool
) -> dict[str, Any] | None:
    try:
        target_path = require_user_settings_path(config.coordination_root)
        snapshot = read_user_settings_readonly(target_path)
        if snapshot.load_error is not None:
            return None
        settings = validate_agentic_settings_layers(
            snapshot.document if snapshot.exists else None,
            target_path,
            emit_alias_warnings=False,
        )
    except (AgenticSettingsError, UserSettingsLocationError, OSError, ValueError):
        return None
    return build_curator_pipeline_agent_option(settings, paseo_available=paseo_available)
