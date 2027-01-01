"""Live loopback FastAPI route registration for the Dashboard Settings Page."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from agents_remember.application.settings.errors import SettingsServiceError
from agents_remember.application.settings.service import (
    get_settings_state,
    save_settings_patch,
    validate_settings_patch,
)
from agents_remember.cli import role_launch_routes
from agents_remember.cli.settings.catalog import (
    PaseoSettingsHostAdapter,
    build_settings_catalog_response,
)
from agents_remember.cli.settings.guards import (
    NO_STORE_HEADERS,
    SettingsGuardError,
    ensure_settings_ui_token,
    is_positive_same_origin,
    no_store_json,
    read_bounded_json,
    require_settings_write_guards,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.settings.ports import SettingsHostPort
from agents_remember.models.settings.requests import (
    SettingsCatalogRequestDTO,
    SettingsSaveRequestDTO,
    SettingsValidateRequestDTO,
)
from agents_remember.serving.read_disconnect import read_while_connected


def register_settings_routes(
    app: FastAPI,
    config: McpRuntimeConfig,
    *,
    host_adapter: SettingsHostPort | None = None,
) -> None:
    """Register live-only settings endpoints on ``app`` (never mounted in replay/sim mode)."""
    ensure_settings_ui_token(app)
    adapter: SettingsHostPort = host_adapter or PaseoSettingsHostAdapter()
    app.add_api_route(
        "/api/settings/state",
        _bind_state_endpoint(app, config, adapter),
        methods=["GET"],
    )
    app.add_api_route(
        "/api/settings/catalog",
        _bind_catalog_endpoint(config, adapter),
        methods=["POST"],
    )
    app.add_api_route(
        "/api/settings/user/validate",
        _bind_validate_endpoint(config, adapter),
        methods=["POST"],
    )
    app.add_api_route(
        "/api/settings/user",
        _bind_save_endpoint(app, config, adapter),
        methods=["POST"],
    )


def _bind_state_endpoint(app: FastAPI, config: McpRuntimeConfig, adapter: SettingsHostPort):
    async def endpoint(request: Request, repo: str | None = None) -> Response:
        same_origin, _ = is_positive_same_origin(request)
        token = ensure_settings_ui_token(app) if same_origin else None

        def produce() -> JSONResponse:
            try:
                dto = get_settings_state(config, adapter, repo_id=repo, write_token=token)
            except SettingsServiceError as error:
                return _service_error_response(error)
            return no_store_json(dto.model_dump(mode="json", by_alias=True))

        return await read_while_connected(request, produce)

    return endpoint


def _bind_catalog_endpoint(config: McpRuntimeConfig, adapter: SettingsHostPort):
    async def endpoint(request: Request) -> Response:
        try:
            raw = await read_bounded_json(request)
            body = SettingsCatalogRequestDTO.model_validate(raw)
        except SettingsGuardError as error:
            return _guard_error_response(error)
        except ValidationError as error:
            return _validation_error_response(error)

        if role_launch_routes._DISPATCH_LOCK.locked():
            busy = role_launch_routes.LaunchLockBusy().read_answer()
            busy.headers.update(NO_STORE_HEADERS)
            return busy

        def produce() -> JSONResponse:
            dto = build_settings_catalog_response(config, adapter, body)
            return no_store_json(dto.model_dump(mode="json", by_alias=True))

        return await read_while_connected(request, produce)

    return endpoint


def _bind_validate_endpoint(config: McpRuntimeConfig, adapter: SettingsHostPort):
    async def endpoint(request: Request) -> Response:
        try:
            raw = await read_bounded_json(request)
            body = SettingsValidateRequestDTO.model_validate(raw)
        except SettingsGuardError as error:
            return _guard_error_response(error)
        except ValidationError as error:
            return _validation_error_response(error)

        def produce() -> JSONResponse:
            try:
                dto = validate_settings_patch(config, adapter, body)
            except SettingsServiceError as error:
                return _service_error_response(error)
            return no_store_json(dto.model_dump(mode="json", by_alias=True))

        return await read_while_connected(request, produce)

    return endpoint


def _bind_save_endpoint(app: FastAPI, config: McpRuntimeConfig, adapter: SettingsHostPort):
    async def endpoint(request: Request) -> Response:
        try:
            token = require_settings_write_guards(request, app)
            raw = await read_bounded_json(request)
            body = SettingsSaveRequestDTO.model_validate(raw)
        except SettingsGuardError as error:
            return _guard_error_response(error)
        except ValidationError as error:
            return _validation_error_response(error)

        try:
            dto = await run_in_threadpool(
                save_settings_patch, config, adapter, body, write_token=token
            )
        except SettingsServiceError as error:
            return _service_error_response(error)
        return no_store_json(dto.model_dump(mode="json", by_alias=True))

    return endpoint


def _guard_error_response(error: SettingsGuardError) -> JSONResponse:
    return no_store_json(
        {"ok": False, "code": error.code, "detail": error.detail},
        status_code=error.status_code,
    )


def _service_error_response(error: SettingsServiceError) -> JSONResponse:
    body: dict[str, Any] = {
        "ok": False,
        "code": error.code,
        "detail": error.detail,
        **error.payload,
    }
    return no_store_json(body, status_code=error.status_code)


def _validation_error_response(error: ValidationError) -> JSONResponse:
    return no_store_json(
        {
            "ok": False,
            "code": "settings-invalid-request",
            "detail": "request payload failed strict schema validation",
            "errors": error.errors(include_url=False),
        },
        status_code=422,
    )
