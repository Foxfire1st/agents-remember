"""Strict request wire DTOs for the settings API endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SettingsPatchOperationDTO(BaseModel):
    """One typed ``set`` or ``remove`` operation against an allowlisted JSON path."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    op: Literal["set", "remove"]
    path: list[str] = Field(min_length=1)
    value: Any = None

    @model_validator(mode="after")
    def _validate_value_presence(self) -> SettingsPatchOperationDTO:
        if any(not isinstance(part, str) or not part.strip() for part in self.path):
            raise ValueError("operation path segments must be non-empty strings")
        if self.op == "set" and self.value is None:
            raise ValueError("op='set' requires a non-null value; use op='remove' to clear")
        if self.op == "remove" and self.value is not None:
            raise ValueError("op='remove' must not carry a value")
        return self


class SettingsValidateRequestDTO(BaseModel):
    """Dry-run validation request for ``POST /api/settings/user/validate``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_etag: str | None = Field(default=None, alias="expectedEtag")
    operations: list[SettingsPatchOperationDTO]
    repo_id: str | None = Field(default=None, alias="repoId")


class SettingsSaveRequestDTO(BaseModel):
    """Validated atomic save request for ``POST /api/settings/user`` (no bypass flags)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_etag: str | None = Field(default=None, alias="expectedEtag")
    operations: list[SettingsPatchOperationDTO]
    repo_id: str | None = Field(default=None, alias="repoId")


class SettingsCatalogRequestDTO(BaseModel):
    """Scope-free dynamic catalog request for ``POST /api/settings/catalog``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    saved_only: bool = Field(default=False, alias="savedOnly")
    refresh: bool = False
    agent_id: str | None = Field(default=None, alias="agentId")
    model_id: str | None = Field(default=None, alias="modelId")
