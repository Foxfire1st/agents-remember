"""Regression tests for inherited-model catalog validation, corrupt repo layers, and selected-model failures."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.settings.errors import SettingsServiceError
from agents_remember.application.settings.service import (
    get_settings_state,
    save_settings_patch,
    validate_settings_patch,
)
from agents_remember.cli import paseo_bridge, paseo_catalog_reader
from agents_remember.cli.paseo_bridge import PaseoBridgeFailure, paseo_catalog_scope
from agents_remember.cli.paseo_catalog_store import (
    catalog_store_path,
    merge_selected_parts,
)
from agents_remember.cli.settings.catalog import (
    PaseoSettingsHostAdapter,
    build_settings_catalog_response,
)
from agents_remember.errors import HostCallFailure
from agents_remember.kernel.primitives.runtime_config import (
    DashboardSettings,
    McpRuntimeConfig,
    RepositoryScope,
)
from agents_remember.models.settings.ports import CatalogSnapshot, HostLiveness
from agents_remember.models.settings.requests import (
    SettingsCatalogRequestDTO,
    SettingsPatchOperationDTO,
    SettingsSaveRequestDTO,
    SettingsValidateRequestDTO,
)
from test_paseo_bridge import started_runtime


@pytest.fixture(autouse=True)
def _isolated_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", (tmp_path / "xdg-state").as_posix())


def _codex_agents() -> tuple[dict[str, Any], ...]:
    return (
        {
            "id": "codex",
            "label": "Codex",
            "modelsKnown": True,
            "modesKnown": True,
            "models": [
                {
                    "id": "gpt-5",
                    "label": "GPT-5",
                    "efforts": [
                        {"id": "low", "label": "Low"},
                        {"id": "high", "label": "High"},
                    ],
                    "features": [
                        {
                            "id": "service_tier",
                            "type": "choice",
                            "options": [{"id": "fast", "label": "Fast"}],
                        },
                        {"id": "fast_mode", "type": "toggle"},
                    ],
                    "discovery": {
                        "efforts": {"source": "fresh"},
                        "features": {"source": "fresh"},
                        "serviceTiers": {"source": "fresh"},
                    },
                },
                {
                    "id": "gpt-5-mini",
                    "label": "GPT-5 Mini",
                    "efforts": [{"id": "low", "label": "Low"}],
                    "features": [],
                    "discovery": {
                        "efforts": {"source": "fresh"},
                        "features": {"source": "fresh"},
                        "serviceTiers": {"source": "fresh"},
                    },
                },
            ],
            "modes": [{"id": "auto", "label": "Auto"}],
        },
    )


class _AdapterStub:
    def __init__(self, *, profile_error: Exception | None = None) -> None:
        self._profile_error = profile_error

    def check_liveness(self, config: McpRuntimeConfig) -> HostLiveness:
        del config
        return HostLiveness(online=True, server_id="srv-1")

    def read_catalog(
        self,
        config: McpRuntimeConfig,
        *,
        saved_only: bool = False,
        refresh: bool = False,
    ) -> CatalogSnapshot:
        del config, saved_only, refresh
        return CatalogSnapshot(
            agents=_codex_agents(),
            discovery={"source": "fresh", "readAt": "2026-12-31T00:00:00Z"},
            origin="paseo:live",
            host_online=True,
        )

    def read_model_options(
        self, config: McpRuntimeConfig, agent_id: str, model_id: str
    ) -> dict[str, Any] | None:
        del config, agent_id, model_id
        return None

    def read_role_profiles(
        self, config: McpRuntimeConfig
    ) -> tuple[tuple[dict[str, Any], ...], str | None]:
        del config
        if self._profile_error is not None:
            raise self._profile_error
        return (), None


def _config_with_repo(tmp_path: Path, repo_text: str | None = None) -> McpRuntimeConfig:
    coord = tmp_path / "coordination"
    coord.mkdir(parents=True, exist_ok=True)
    repo_root = tmp_path / "projects" / "demo"
    repo_root.mkdir(parents=True, exist_ok=True)
    if repo_text is not None:
        repo_settings = repo_root / "system" / "settings.json"
        repo_settings.parent.mkdir(parents=True, exist_ok=True)
        repo_settings.write_text(repo_text, encoding="utf-8")
    cfg_path = tmp_path / "mcp" / "agents-remember-settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "coordinationRoot": coord.as_posix(),
                "workspaceRoot": (tmp_path / "projects").as_posix(),
                "repositories": {"demo": {"path": repo_root.as_posix()}},
                "dashboard": {"autoStart": False, "port": 9123},
            }
        ),
        encoding="utf-8",
    )
    return McpRuntimeConfig(
        config_path=cfg_path,
        coordination_root=coord,
        workspace_root=tmp_path / "projects",
        transcript_root=tmp_path / "transcripts",
        dashboard=DashboardSettings(auto_start=False, port=9123),
        repositories={"demo": RepositoryScope(repo_id="demo", path=repo_root)},
    )


def test_inherited_effective_model_change_blocks_stale_level_and_step_up_fields(
    tmp_path: Path,
) -> None:
    config = _config_with_repo(tmp_path)
    target = user_settings_path_for_write()
    target.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "orchestration": {
            "roles": {
                "worker": {
                    "harness": "codex",
                    "model": "gpt-5",
                    "stepUp": {
                        "effort": "high",
                        "notes": "Escalate carefully on retry.",
                    },
                }
            },
            "rolesPerLevel": {
                "leaf": {
                    "worker": {
                        "effort": "high",
                        "serviceTier": "fast",
                        "featureValues": {"fast_mode": True},
                    }
                }
            },
        }
    }
    raw = (json.dumps(initial, indent=2) + "\n").encode("utf-8")
    target.write_bytes(raw)
    etag = hashlib.sha256(raw).hexdigest()
    adapter = _AdapterStub()

    ops = [
        SettingsPatchOperationDTO(
            op="set",
            path=["orchestration", "roles", "worker", "model"],
            value="gpt-5-mini",
        )
    ]
    preview = validate_settings_patch(
        config, adapter, SettingsValidateRequestDTO(expectedEtag=etag, operations=ops)
    )
    assert preview.valid is False
    error_paths = {(item.path, item.code) for item in preview.catalog_errors}
    assert ("orchestration.rolesPerLevel.leaf.worker.effort", "effort-not-offered") in error_paths
    assert (
        "orchestration.rolesPerLevel.leaf.worker.serviceTier",
        "service-tier-not-offered",
    ) in error_paths
    assert (
        "orchestration.rolesPerLevel.leaf.worker.featureValues.fast_mode",
        "feature-not-offered",
    ) in error_paths
    assert ("orchestration.roles.worker.stepUp.effort", "effort-not-offered") in error_paths

    clear_paths = {item.path for item in preview.dependent_clears}
    assert {
        "orchestration.rolesPerLevel.leaf.worker.effort",
        "orchestration.rolesPerLevel.leaf.worker.serviceTier",
        "orchestration.rolesPerLevel.leaf.worker.featureValues.fast_mode",
        "orchestration.roles.worker.stepUp.effort",
    } <= clear_paths

    # Save must also refuse (422) rather than writing an invalid inherited combination.
    with pytest.raises(SettingsServiceError) as refused:
        save_settings_patch(
            config, adapter, SettingsSaveRequestDTO(expectedEtag=etag, operations=ops)
        )
    assert refused.value.status_code == 422
    assert refused.value.code == "settings-validation-failed"
    assert target.read_bytes() == raw


def test_corrupt_selected_repo_settings_layer_is_surfaced_on_state_validate_and_save(
    tmp_path: Path,
) -> None:
    config = _config_with_repo(tmp_path, repo_text="{not valid json")
    target = user_settings_path_for_write()
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = b'{"orchestration": {"roleMessageLimit": 1000}}\n'
    target.write_bytes(raw)
    etag = hashlib.sha256(raw).hexdigest()
    adapter = _AdapterStub()

    state = get_settings_state(config, adapter, repo_id="demo")
    assert state.load_error is not None
    assert "system/settings.json" in state.load_error
    assert state.provenance["repoOverrides"]["source"] is not None
    assert state.provenance["repoOverrides"]["error"] == state.load_error

    ops = [
        SettingsPatchOperationDTO(
            op="set",
            path=["orchestration", "roleMessageLimit"],
            value=1200,
        )
    ]
    preview = validate_settings_patch(
        config,
        adapter,
        SettingsValidateRequestDTO(expectedEtag=etag, operations=ops, repoId="demo"),
    )
    assert preview.valid is False
    assert any(err.code == "repo-settings-corrupt" for err in preview.field_errors)

    with pytest.raises(SettingsServiceError) as save_refused:
        save_settings_patch(
            config,
            adapter,
            SettingsSaveRequestDTO(expectedEtag=etag, operations=ops, repoId="demo"),
        )
    assert save_refused.value.status_code == 422
    assert target.read_bytes() == raw


def test_selected_model_catalog_bridge_failure_reports_offline_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = started_runtime(tmp_path)
    adapter = PaseoSettingsHostAdapter()

    def failing_bridge(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise PaseoBridgeFailure("bridge_down", "daemon connection refused")

    monkeypatch.setattr(paseo_catalog_reader, "bridge_call", failing_bridge)

    # 1. No saved selected-model data -> offline with explicit error.
    offline = build_settings_catalog_response(
        config,
        adapter,
        SettingsCatalogRequestDTO(agentId="codex", modelId="gpt-5"),
    )
    assert offline.host_online is False
    assert offline.catalog_origin == "paseo:offline"
    assert offline.error is not None
    assert "daemon connection refused" in offline.error

    # 2. With saved selected-model parts -> hostOnline still False, origin paseo:saved, error preserved.
    saved_path = catalog_store_path(paseo_bridge.require_bridge_runtime(config).home)
    merge_selected_parts(
        saved_path,
        paseo_catalog_scope(config),
        ("codex", "gpt-5"),
        {
            "selectedFeatures": {
                "provider": "codex",
                "model": "gpt-5",
                "features": [{"id": "fast_mode", "type": "toggle"}],
                "serviceTiers": [{"id": "fast", "label": "Fast"}],
            },
            "readAt": "2026-12-30T00:00:00+00:00",
        },
        None,
    )
    degraded = build_settings_catalog_response(
        config,
        adapter,
        SettingsCatalogRequestDTO(agentId="codex", modelId="gpt-5"),
    )
    assert degraded.host_online is False
    assert degraded.catalog_origin == "paseo:saved"
    assert degraded.error is not None
    assert "daemon connection refused" in degraded.error
    assert degraded.model_options is not None


def test_safe_host_profiles_catches_typed_errors_and_surfaces_unexpected_exceptions(
    tmp_path: Path,
) -> None:
    config = _config_with_repo(tmp_path)

    # Typed HostCallFailure is handled cleanly without crashing settings state.
    typed_state = get_settings_state(
        config, _AdapterStub(profile_error=HostCallFailure("host_offline", "offline"))
    )
    assert typed_state.ok is True
    assert typed_state.provenance["hostProfiles"]["roles"] == {}

    # Unexpected runtime bugs must not be swallowed by a broad except Exception.
    with pytest.raises(RuntimeError, match="unexpected adapter bug"):
        get_settings_state(
            config, _AdapterStub(profile_error=RuntimeError("unexpected adapter bug"))
        )
