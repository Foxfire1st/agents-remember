"""Same-origin proof, runtime per-daemon UI token, Content-Type, and body-size guards."""

from __future__ import annotations

import hmac
import json
import secrets
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import Scope

from agents_remember.errors import AgentsRememberError
from agents_remember.serving.write_guard import _header, _host_origin

SETTINGS_MAX_BODY_BYTES = 256 * 1024
SETTINGS_TOKEN_HEADER = "x-ar-settings-token"
NO_STORE_HEADERS = {"Cache-Control": "no-store"}


class SettingsGuardError(AgentsRememberError):
    """Typed HTTP refusal emitted by the settings transport guards."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def ensure_settings_ui_token(app: FastAPI) -> str:
    """Mint one 256-bit runtime UI token per live dashboard instance in memory only."""
    existing = getattr(app.state, "settings_ui_token", None)
    if isinstance(existing, str) and existing:
        return existing
    token = secrets.token_urlsafe(32)
    app.state.settings_ui_token = token
    return token


def is_positive_same_origin(request: Request) -> tuple[bool, str | None]:
    """Require positive same-origin browser proof on both token issuance and writes.

    Requires a ``Host`` header and either ``Sec-Fetch-Site: same-origin`` (with any present
    ``Origin`` also matching this dashboard origin) or, when ``Sec-Fetch-Site`` is absent,
    an exact ``Origin`` matching this dashboard origin. Missing headers, ``Origin: null``,
    and cross-origin values are rejected.
    """
    reason = _same_origin_refusal_reason(request.scope)
    return (reason is None), reason


def _same_origin_refusal_reason(scope: Scope) -> str | None:
    if not _header(scope, b"host"):
        return "missing-host"
    expected_origin = _host_origin(scope)
    site = _header(scope, b"sec-fetch-site")
    origin = _header(scope, b"origin")
    if site is not None:
        if site != "same-origin":
            return f"cross-site:{site}"
        return (
            "origin-mismatch"
            if origin is not None and (origin == "null" or origin != expected_origin)
            else None
        )
    if origin is None:
        return "missing-origin-headers"
    if origin == "null":
        return "null-origin"
    return None if origin == expected_origin else "foreign-origin"


def require_settings_write_guards(request: Request, app: FastAPI) -> str:
    """Enforce positive same-origin, JSON Content-Type, and runtime UI token on saves."""
    same_origin, reason = is_positive_same_origin(request)
    if not same_origin:
        raise SettingsGuardError(
            403,
            "settings-origin-refused",
            f"settings write refused: positive same-origin proof required ({reason})",
        )
    content_type = _header(request.scope, b"content-type") or ""
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise SettingsGuardError(
            415,
            "settings-content-type-refused",
            "settings write requires Content-Type: application/json",
        )
    expected_token = ensure_settings_ui_token(app)
    provided_token = _header(request.scope, SETTINGS_TOKEN_HEADER.encode("latin-1"))
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        raise SettingsGuardError(
            403,
            "settings-token-refused",
            "missing or invalid X-AR-Settings-Token header",
        )
    return expected_token


async def read_bounded_json(request: Request, *, max_bytes: int = SETTINGS_MAX_BODY_BYTES) -> Any:
    """Stream-read request body enforcing a hard byte ceiling before JSON parsing."""
    raw_length = _header(request.scope, b"content-length")
    if raw_length is not None:
        try:
            declared = int(raw_length)
        except ValueError as error:
            raise SettingsGuardError(
                400, "settings-invalid-content-length", "invalid Content-Length header"
            ) from error
        if declared > max_bytes:
            raise SettingsGuardError(
                413,
                "settings-payload-too-large",
                f"request body exceeds {max_bytes} byte limit",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise SettingsGuardError(
                413,
                "settings-payload-too-large",
                f"request body exceeds {max_bytes} byte limit",
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    if not raw_bytes.strip():
        return {}
    try:
        return json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SettingsGuardError(
            400, "settings-invalid-json", f"request body must be valid UTF-8 JSON: {error}"
        ) from error


def no_store_json(payload: dict[str, Any], *, status_code: int = 200) -> JSONResponse:
    """Return a JSONResponse with mandatory ``Cache-Control: no-store``."""
    return JSONResponse(payload, status_code=status_code, headers=dict(NO_STORE_HEADERS))
