"""Live loopback FastAPI routes and scope-free Paseo catalog adapter for settings."""

from __future__ import annotations

from agents_remember.cli.settings.catalog import (
    PaseoSettingsHostAdapter,
    build_settings_catalog_response,
)
from agents_remember.cli.settings.guards import (
    SETTINGS_MAX_BODY_BYTES,
    SETTINGS_TOKEN_HEADER,
    SettingsGuardError,
    ensure_settings_ui_token,
    is_positive_same_origin,
    no_store_json,
    read_bounded_json,
    require_settings_write_guards,
)
from agents_remember.cli.settings.routes import register_settings_routes

__all__ = [
    "SETTINGS_MAX_BODY_BYTES",
    "SETTINGS_TOKEN_HEADER",
    "PaseoSettingsHostAdapter",
    "SettingsGuardError",
    "build_settings_catalog_response",
    "ensure_settings_ui_token",
    "is_positive_same_origin",
    "no_store_json",
    "read_bounded_json",
    "register_settings_routes",
    "require_settings_write_guards",
]
