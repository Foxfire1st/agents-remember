"""Allowlist-only read-only projection of ``agents-remember-settings.json``.

Reads raw installation JSON and projects only explicitly allowlisted keys so provider
``env`` values, commands, headers, and arbitrary extra fields never leave the backend.
"""

from __future__ import annotations

import json
from typing import Any

from agents_remember.kernel.primitives.runtime_config import (
    DEFAULT_DASHBOARD_PORT,
    TOOL_LOG_ENCLOSURE_MAX_BYTES_DEFAULT,
    TOOL_LOG_KEEP_DAYS_DEFAULT,
    TOOL_LOG_MAX_BYTES_DEFAULT,
    McpRuntimeConfig,
)
from agents_remember.models.settings.responses import (
    AppSettingsDashboardDTO,
    AppSettingsEmbedEntryDTO,
    AppSettingsPaseoRuntimeDTO,
    AppSettingsProjectionDTO,
    AppSettingsProviderDTO,
    AppSettingsToolLogDTO,
)


def project_app_settings(config: McpRuntimeConfig) -> AppSettingsProjectionDTO:
    """Project read-only allowlisted installation settings with zero secret leakage."""
    raw = _read_raw_app_json(config)
    coordination_root = _str_or(raw.get("coordinationRoot"), config.coordination_root.as_posix())
    workspace_root = _str_or(raw.get("workspaceRoot"), config.workspace_root.as_posix())
    raw_repos = raw.get("repositories")
    repositories = (
        sorted(str(repo_id) for repo_id in raw_repos)
        if isinstance(raw_repos, dict)
        else list(config.allowed_repo_ids)
    )
    return AppSettingsProjectionDTO(
        configPath=config.config_path.as_posix(),
        coordinationRoot=coordination_root,
        workspaceRoot=workspace_root,
        repositories=repositories,
        dashboard=_project_dashboard(raw.get("dashboard"), config),
        toolLog=_project_tool_log(raw.get("toolLog"), config),
        paseoRuntime=_project_paseo_runtime(raw.get("paseoRuntime")),
        redacted=True,
    )


def _read_raw_app_json(config: McpRuntimeConfig) -> dict[str, Any]:
    path = config.config_path
    try:
        if not path.is_file():
            return {}
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _project_dashboard(raw: Any, config: McpRuntimeConfig) -> AppSettingsDashboardDTO:
    block = raw if isinstance(raw, dict) else {}
    auto_start = block.get("autoStart")
    port = block.get("port")
    return AppSettingsDashboardDTO(
        autoStart=auto_start if isinstance(auto_start, bool) else config.dashboard.auto_start,
        port=(
            port
            if isinstance(port, int) and not isinstance(port, bool)
            else (config.dashboard.port or DEFAULT_DASHBOARD_PORT)
        ),
    )


def _project_tool_log(raw: Any, config: McpRuntimeConfig) -> AppSettingsToolLogDTO:
    block = raw if isinstance(raw, dict) else {}
    return AppSettingsToolLogDTO(
        keepDays=_int_or(
            block.get("keepDays"),
            config.tool_log.keep_days or TOOL_LOG_KEEP_DAYS_DEFAULT,
        ),
        maxBytes=_int_or(
            block.get("maxBytes"),
            config.tool_log.max_bytes or TOOL_LOG_MAX_BYTES_DEFAULT,
        ),
        enclosureMaxBytes=_int_or(
            block.get("enclosureMaxBytes"),
            config.tool_log.enclosure_max_bytes or TOOL_LOG_ENCLOSURE_MAX_BYTES_DEFAULT,
        ),
    )


def _project_paseo_runtime(raw: Any) -> AppSettingsPaseoRuntimeDTO | None:
    if not isinstance(raw, dict):
        return None
    embed_entries: list[AppSettingsEmbedEntryDTO] = []
    raw_embed = raw.get("embed")
    if isinstance(raw_embed, list):
        for item in raw_embed:
            if not isinstance(item, dict):
                continue
            origin = item.get("dashboardOrigin")
            frame = item.get("frameBaseUrl")
            if isinstance(origin, str) and isinstance(frame, str):
                embed_entries.append(
                    AppSettingsEmbedEntryDTO(dashboardOrigin=origin, frameBaseUrl=frame)
                )

    providers: dict[str, AppSettingsProviderDTO] = {}
    raw_providers = raw.get("providers")
    if isinstance(raw_providers, dict):
        for provider_id, entry in sorted(raw_providers.items()):
            if not isinstance(provider_id, str) or not provider_id:
                continue
            env_block = entry.get("env") if isinstance(entry, dict) else None
            env_keys = sorted(str(key) for key in env_block) if isinstance(env_block, dict) else []
            providers[provider_id] = AppSettingsProviderDTO(envKeys=env_keys, redacted=True)

    return AppSettingsPaseoRuntimeDTO(
        installPrefix=_optional_str(raw.get("installPrefix")),
        home=_optional_str(raw.get("home")),
        listen=_optional_str(raw.get("listen")),
        embed=embed_entries,
        providers=providers,
        redacted=True,
    )


def _str_or(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and value else fallback


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _int_or(value: Any, fallback: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return fallback
