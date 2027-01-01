"""Application-layer settings state, dry-run validation, and dirfd-hardened atomic writer."""

from __future__ import annotations

from agents_remember.application.settings.app_projection import project_app_settings
from agents_remember.application.settings.catalog_validation import (
    CatalogValidationOutcome,
    validate_against_catalog,
)
from agents_remember.application.settings.curator_validation import (
    validate_candidate_curator_profiles,
)
from agents_remember.application.settings.dirfd_writer import (
    DirfdWriteOutcome,
    atomic_write_user_settings,
)
from agents_remember.application.settings.errors import SettingsServiceError
from agents_remember.application.settings.locks import (
    ar_state_home,
    settings_lock_path,
    settings_write_lock,
)
from agents_remember.application.settings.provenance import build_settings_provenance
from agents_remember.application.settings.readonly_reader import (
    ReadonlySettingsSnapshot,
    read_user_settings_readonly,
)
from agents_remember.application.settings.service import (
    get_settings_state,
    save_settings_patch,
    validate_settings_patch,
)

__all__ = [
    "CatalogValidationOutcome",
    "DirfdWriteOutcome",
    "ReadonlySettingsSnapshot",
    "SettingsServiceError",
    "ar_state_home",
    "atomic_write_user_settings",
    "build_settings_provenance",
    "get_settings_state",
    "project_app_settings",
    "read_user_settings_readonly",
    "save_settings_patch",
    "settings_lock_path",
    "settings_write_lock",
    "validate_against_catalog",
    "validate_candidate_curator_profiles",
    "validate_settings_patch",
]
