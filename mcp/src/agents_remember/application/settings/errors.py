"""Typed errors for application-layer settings read, validation, and atomic write flows."""

from __future__ import annotations

from typing import Any

from agents_remember.errors import AgentsRememberError


class SettingsServiceError(AgentsRememberError):
    """Refusal raised by the settings service with explicit HTTP status and error code."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.payload = payload or {}
