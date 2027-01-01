"""Strict response wire DTOs for the settings API endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class SettingsProtectionDTO(BaseModel):
    """Read-only filesystem permission posture of the user settings file and folder."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    user_path: str = Field(alias="userPath")
    file_exists: bool = Field(alias="fileExists")
    file_open: bool = Field(alias="fileOpen")
    folder_open: bool = Field(alias="folderOpen")
    close_command: str = Field(alias="closeCommand")
    edit_command: str = Field(alias="editCommand")


class ProtectionRestoreErrorDTO(BaseModel):
    """Explicit report emitted when save succeeded but directory re-lock failed."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    message: str
    current_mode: str = Field(alias="currentMode")
    expected_mode: str = Field(alias="expectedMode")
    close_command: str = Field(alias="closeCommand")


class SettingsIssueDTO(BaseModel):
    """One field-level or catalog-level validation error or warning."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    path: str
    code: str
    message: str
    severity: Literal["error", "warning"] = "error"


class DeferredExtraArgsConflictDTO(BaseModel):
    """Actionable conflict when a role holds hidden Claude ``extraArgs`` off Claude."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    path: str
    role: str
    level: str | None = None
    target_harness: str = Field(alias="targetHarness")
    flag_names: list[str] = Field(alias="flagNames")
    code: Literal["deferred-extra-args-incompatible"] = "deferred-extra-args-incompatible"
    message: str


class DependentClearDTO(BaseModel):
    """Dependent field invalidated by a harness or model change."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    path: str
    reason: str


class AppSettingsProviderDTO(BaseModel):
    """Allowlist-redacted provider summary exposing environment variable names only."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    env_keys: list[str] = Field(alias="envKeys")
    redacted: Literal[True] = True


class AppSettingsEmbedEntryDTO(BaseModel):
    """Allowlisted Paseo embed entry."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    dashboard_origin: str = Field(alias="dashboardOrigin")
    frame_base_url: str = Field(alias="frameBaseUrl")


class AppSettingsPaseoRuntimeDTO(BaseModel):
    """Allowlist-redacted projection of ``paseoRuntime`` from installation settings."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    install_prefix: str | None = Field(default=None, alias="installPrefix")
    home: str | None = None
    listen: str | None = None
    embed: list[AppSettingsEmbedEntryDTO] = Field(default_factory=list)
    providers: dict[str, AppSettingsProviderDTO] = Field(default_factory=dict)
    redacted: Literal[True] = True


class AppSettingsDashboardDTO(BaseModel):
    """Allowlisted dashboard section from installation settings."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    auto_start: bool = Field(alias="autoStart")
    port: int


class AppSettingsToolLogDTO(BaseModel):
    """Allowlisted toolLog section from installation settings."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    keep_days: int = Field(alias="keepDays")
    max_bytes: int = Field(alias="maxBytes")
    enclosure_max_bytes: int = Field(alias="enclosureMaxBytes")


class AppSettingsProjectionDTO(BaseModel):
    """Read-only allowlist projection of ``agents-remember-settings.json``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    config_path: str = Field(alias="configPath")
    coordination_root: str = Field(alias="coordinationRoot")
    workspace_root: str = Field(alias="workspaceRoot")
    repositories: list[str] = Field(default_factory=list)
    dashboard: AppSettingsDashboardDTO
    tool_log: AppSettingsToolLogDTO = Field(alias="toolLog")
    paseo_runtime: AppSettingsPaseoRuntimeDTO | None = Field(default=None, alias="paseoRuntime")
    redacted: Literal[True] = True


class SettingsStateResponseDTO(BaseModel):
    """Payload for ``GET /api/settings/state``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ok: bool = True
    user_path: str = Field(alias="userPath")
    file_exists: bool = Field(alias="fileExists")
    etag: str | None = None
    host_online: bool = Field(alias="hostOnline")
    host_status_detail: str | None = Field(default=None, alias="hostStatusDetail")
    protection: SettingsProtectionDTO
    settings: dict[str, Any]
    preserved_extra_args: dict[str, Any] = Field(alias="preservedExtraArgs")
    preserved_top_level_keys: list[str] = Field(alias="preservedTopLevelKeys")
    preserved_deferred_keys: list[str] = Field(default_factory=list, alias="preservedDeferredKeys")
    unused_keys: list[str] = Field(alias="unusedKeys")
    load_error: str | None = Field(default=None, alias="loadError")
    repo_id: str | None = Field(default=None, alias="repoId")
    available_repos: list[str] = Field(default_factory=list, alias="availableRepos")
    provenance: dict[str, Any] = Field(default_factory=dict)
    app_settings: AppSettingsProjectionDTO = Field(alias="appSettings")
    write_token: str | None = Field(default=None, alias="writeToken")


class SettingsValidateResponseDTO(BaseModel):
    """Payload for ``POST /api/settings/user/validate``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ok: bool = True
    valid: bool
    host_online: bool = Field(alias="hostOnline")
    field_errors: list[SettingsIssueDTO] = Field(default_factory=list, alias="fieldErrors")
    catalog_errors: list[SettingsIssueDTO] = Field(default_factory=list, alias="catalogErrors")
    catalog_warnings: list[SettingsIssueDTO] = Field(default_factory=list, alias="catalogWarnings")
    dependent_clears: list[DependentClearDTO] = Field(default_factory=list, alias="dependentClears")
    deferred_extra_args_conflicts: list[DeferredExtraArgsConflictDTO] = Field(
        default_factory=list, alias="deferredExtraArgsConflicts"
    )
    diff_text: str = Field(default="", alias="diffText")
    changed_paths: list[str] = Field(default_factory=list, alias="changedPaths")


class SettingsSaveResponseDTO(BaseModel):
    """Payload for ``POST /api/settings/user``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ok: bool = True
    saved: bool = True
    etag: str
    state: SettingsStateResponseDTO
    durability_warning: str | None = Field(default=None, alias="durabilityWarning")
    protection_restore_error: ProtectionRestoreErrorDTO | None = Field(
        default=None, alias="protectionRestoreError"
    )


class SettingsCatalogResponseDTO(BaseModel):
    """Payload for ``POST /api/settings/catalog``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ok: bool = True
    host_online: bool = Field(alias="hostOnline")
    agents: list[dict[str, Any]] = Field(default_factory=list)
    curator_pipeline_agent: dict[str, Any] | None = Field(
        default=None, alias="curatorPipelineAgent"
    )
    role_profiles: list[dict[str, Any]] = Field(default_factory=list, alias="roleProfiles")
    role_profiles_read_at: str | None = Field(default=None, alias="roleProfilesReadAt")
    catalog_origin: str = Field(alias="catalogOrigin")
    catalog_discovery: dict[str, Any] = Field(default_factory=dict, alias="catalogDiscovery")
    model_options: dict[str, Any] | None = Field(default=None, alias="modelOptions")
    error: str | None = None
