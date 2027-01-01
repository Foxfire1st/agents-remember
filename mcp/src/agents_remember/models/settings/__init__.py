"""Strict wire DTOs and host ports for the Dashboard Settings Page."""

from __future__ import annotations

from agents_remember.models.settings.ports import (
    CatalogSnapshot,
    HostLiveness,
    SettingsHostPort,
)
from agents_remember.models.settings.requests import (
    SettingsCatalogRequestDTO,
    SettingsPatchOperationDTO,
    SettingsSaveRequestDTO,
    SettingsValidateRequestDTO,
)
from agents_remember.models.settings.responses import (
    AppSettingsDashboardDTO,
    AppSettingsEmbedEntryDTO,
    AppSettingsPaseoRuntimeDTO,
    AppSettingsProjectionDTO,
    AppSettingsProviderDTO,
    AppSettingsToolLogDTO,
    DeferredExtraArgsConflictDTO,
    DependentClearDTO,
    ProtectionRestoreErrorDTO,
    SettingsCatalogResponseDTO,
    SettingsIssueDTO,
    SettingsProtectionDTO,
    SettingsSaveResponseDTO,
    SettingsStateResponseDTO,
    SettingsValidateResponseDTO,
)

__all__ = [
    "AppSettingsDashboardDTO",
    "AppSettingsEmbedEntryDTO",
    "AppSettingsPaseoRuntimeDTO",
    "AppSettingsProjectionDTO",
    "AppSettingsProviderDTO",
    "AppSettingsToolLogDTO",
    "CatalogSnapshot",
    "DeferredExtraArgsConflictDTO",
    "DependentClearDTO",
    "HostLiveness",
    "ProtectionRestoreErrorDTO",
    "SettingsCatalogRequestDTO",
    "SettingsCatalogResponseDTO",
    "SettingsHostPort",
    "SettingsIssueDTO",
    "SettingsPatchOperationDTO",
    "SettingsProtectionDTO",
    "SettingsSaveRequestDTO",
    "SettingsSaveResponseDTO",
    "SettingsStateResponseDTO",
    "SettingsValidateRequestDTO",
    "SettingsValidateResponseDTO",
]
